import io
import json
import logging
import re
import time
import zipfile
from typing import Any, Dict, List, Optional, Tuple

import folium
import requests
from fastapi import FastAPI, File, HTTPException, UploadFile
from fastapi.middleware.cors import CORSMiddleware
from fitparse import FitFile
from pydantic import BaseModel

# Configuração de log estruturado (ideal para Google Cloud Logging)
logging.basicConfig(level=logging.INFO, format="%(message)s")
logger = logging.getLogger("runtag")

app = FastAPI(title="RunTag API", version="1.1.0")

app.add_middleware(
    CORSMiddleware,
    allow_origins=["*"],
    allow_credentials=True,
    allow_methods=["*"],
    allow_headers=["*"],
)

SEMICIRCLES_TO_DEGREES = 180.0 / (2**31)

TAG_MAP = {
    1: {"key": "pothole", "en": "Pothole", "pt": "Buraco", "color": "orange", "icon": "exclamation-triangle"},
    2: {"key": "overgrown", "en": "Overgrown", "pt": "Mato", "color": "green", "icon": "leaf"},
    3: {"key": "lost_animal", "en": "Lost Animal", "pt": "Animal perdido", "color": "blue", "icon": "paw"},
    4: {"key": "danger", "en": "Danger", "pt": "Perigo", "color": "red", "icon": "warning"},
}


class UrlRequest(BaseModel):
    url: str


def log_usage(mode: str, event_count: int, elapsed_s: float, categories: Dict[str, int]) -> None:
    logger.info(
        json.dumps(
            {
                "event": "map_generated",
                "mode": mode,
                "event_count": event_count,
                "elapsed_s": round(elapsed_s, 2),
                "categories": categories,
            }
        )
    )


def extract_activity_id(url: str) -> str:
    match = re.search(r"/activity/(\d+)", url)
    if not match:
        raise HTTPException(
            status_code=400,
            detail="URL inválida do Garmin Connect. Certifique-se de colar o link completo da atividade.",
        )
    return match.group(1)


def download_garmin_fit_bytes(activity_id: str) -> bytes:
    """Baixa o arquivo original (.zip ou .fit) de uma atividade pública do Garmin Connect."""
    download_url = f"https://connect.garmin.com/modern/proxy/download-service/files/activity/{activity_id}"
    headers = {
        "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36",
        "Accept": "*/*",
    }
    try:
        resp = requests.get(download_url, headers=headers, timeout=25)
    except requests.RequestException as exc:
        raise HTTPException(status_code=502, detail=f"Erro ao conectar ao Garmin Connect: {exc}")

    if resp.status_code != 200 or not resp.content:
        raise HTTPException(
            status_code=400,
            detail=(
                "Não foi possível baixar a atividade pelo link. "
                "Verifique se a privacidade está como 'Todos (Público)' ou faça upload do arquivo .FIT / .ZIP."
            ),
        )
    return resp.content


def extract_fit_from_bytes(raw_bytes: bytes) -> bytes:
    """Se for ZIP, extrai o primeiro arquivo .fit interno; caso contrário, retorna os bytes direto."""
    if raw_bytes[:2] == b"PK":
        with zipfile.ZipFile(io.BytesIO(raw_bytes)) as zf:
            fit_names = [n for n in zf.namelist() if n.lower().endswith(".fit")]
            if not fit_names:
                raise HTTPException(status_code=400, detail="Nenhum arquivo .FIT encontrado dentro do .ZIP.")
            return zf.read(fit_names[0])
    return raw_bytes


def normalize_tag_value(val: Any) -> Optional[Dict[str, str]]:
    if val is None:
        return None
    if isinstance(val, (int, float)) and int(val) in TAG_MAP:
        return TAG_MAP[int(val)]
    text = str(val).strip().lower()
    if not text or text in ("0", "none", "null"):
        return None
    if "pothole" in text or "buraco" in text:
        return TAG_MAP[1]
    if "overgrown" in text or "mato" in text:
        return TAG_MAP[2]
    if "animal" in text or "lost" in text or "perdido" in text:
        return TAG_MAP[3]
    if "danger" in text or "perigo" in text:
        return TAG_MAP[4]
    return {"key": text, "en": str(val), "pt": str(val), "color": "purple", "icon": "info-sign"}


def parse_fit_data(fit_bytes: bytes) -> Tuple[List[List[float]], List[Dict[str, Any]]]:
    """Extrai a rota completa [lat, lon] e os eventos marcados pelo RunTag."""
    try:
        fitfile = FitFile(io.BytesIO(fit_bytes))
    except Exception as exc:
        raise HTTPException(status_code=400, detail=f"Arquivo .FIT inválido ou corrompido: {exc}")

    route: List[List[float]] = []
    events: List[Dict[str, Any]] = []
    last_tag_sig: Optional[Tuple[str, float, float]] = None

    for record in fitfile.get_messages("record"):
        values = {field.name: field.value for field in record}

        lat_raw = values.get("position_lat")
        lon_raw = values.get("position_long")
        if lat_raw is None or lon_raw is None:
            continue

        lat = round(lat_raw * SEMICIRCLES_TO_DEGREES, 6)
        lon = round(lon_raw * SEMICIRCLES_TO_DEGREES, 6)
        route.append([lat, lon])

        # Procura campos customizados do RunTag (FitContributor)
        tag_val = None
        for k, v in values.items():
            k_lower = str(k).lower()
            if any(token in k_lower for token in ("runtag", "tag", "event_type", "hazard", "marker")):
                if v not in (None, 0, "", "0"):
                    tag_val = v
                    break

        tag_info = normalize_tag_value(tag_val)
        if tag_info:
            sig = (tag_info["key"], lat, lon)
            if sig == last_tag_sig:
                continue
            last_tag_sig = sig

            dist_m = values.get("distance") or 0.0
            ts = values.get("timestamp")
            time_str = ts.strftime("%H:%M:%S") if hasattr(ts, "strftime") else ""

            events.append(
                {
                    "id": len(events) + 1,
                    "key": tag_info["key"],
                    "en": tag_info["en"],
                    "pt": tag_info["pt"],
                    "color": tag_info["color"],
                    "icon": tag_info["icon"],
                    "lat": lat,
                    "lon": lon,
                    "km": round(float(dist_m) / 1000.0, 2),
                    "time": time_str,
                }
            )

    if not route:
        raise HTTPException(status_code=400, detail="Nenhuma coordenada GPS encontrada na atividade.")

    return route, events


def build_folium_map(route: List[List[float]], events: List[Dict[str, Any]]) -> str:
    center = route[len(route) // 2]
    m = folium.Map(location=center, zoom_start=14, tiles=None)

    folium.TileLayer(
        tiles="https://server.arcgisonline.com/ArcGIS/rest/services/World_Imagery/MapServer/tile/{z}/{y}/{x}",
        attr="Esri",
        name="Satellite",
        overlay=False,
        control=True,
    ).add_to(m)

    folium.TileLayer("OpenStreetMap", name="Street Map", overlay=False, control=True).add_to(m)

    folium.PolyLine(route, color="#3b82f6", weight=4, opacity=0.85).add_to(m)

    # Início e fim
    folium.Marker(
        route[0],
        tooltip="Start",
        icon=folium.Icon(color="darkgreen", icon="play", prefix="fa"),
    ).add_to(m)
    folium.Marker(
        route[-1],
        tooltip="Finish",
        icon=folium.Icon(color="black", icon="flag-checkered", prefix="fa"),
    ).add_to(m)

    for ev in events:
        gmaps = f"https://www.google.com/maps?q={ev['lat']},{ev['lon']}"
        popup_html = (
            f"<b>#{ev['id']} {ev['en']} / {ev['pt']}</b><br>"
            f"KM: {ev['km']} km<br>"
            f"Time: {ev['time']}<br>"
            f"<a href='{gmaps}' target='_blank'>Open in Google Maps</a>"
        )
        folium.Marker(
            location=[ev["lat"], ev["lon"]],
            popup=folium.Popup(popup_html, max_width=240),
            tooltip=f"#{ev['id']} {ev['en']} ({ev['km']} km)",
            icon=folium.Icon(color=ev["color"], icon=ev["icon"], prefix="fa"),
        ).add_to(m)

    folium.LayerControl(position="topright").add_to(m)
    m.fit_bounds(route)
    return m.get_root().render()


def build_response(route: List[List[float]], events: List[Dict[str, Any]], activity_id: str, start_ts: float, mode: str):
    map_html = build_folium_map(route, events)
    elapsed = round(time.time() - start_ts, 2)

    cat_counts: Dict[str, int] = {}
    for ev in events:
        cat_counts[ev["key"]] = cat_counts.get(ev["key"], 0) + 1

    log_usage(mode=mode, event_count=len(events), elapsed_s=elapsed, categories=cat_counts)

    return {
        "activity_id": activity_id,
        "events": events,
        "route": route,
        "html": map_html,
        "elapsed_s": elapsed,
    }


@app.get("/health")
def health():
    return {"status": "ok", "service": "runtag-api"}


@app.post("/api/load-url")
def load_from_url(payload: UrlRequest):
    start_ts = time.time()
    activity_id = extract_activity_id(payload.url.strip())
    raw_bytes = download_garmin_fit_bytes(activity_id)
    fit_bytes = extract_fit_from_bytes(raw_bytes)
    route, events = parse_fit_data(fit_bytes)
    return build_response(route, events, activity_id, start_ts, mode="url")


@app.post("/api/load-file")
async def load_from_file(file: UploadFile = File(...)):
    start_ts = time.time()
    if not file.filename or not file.filename.lower().endswith((".fit", ".zip")):
        raise HTTPException(status_code=400, detail="Envie um arquivo .FIT ou .ZIP válido.")
    raw_bytes = await file.read()
    fit_bytes = extract_fit_from_bytes(raw_bytes)
    route, events = parse_fit_data(fit_bytes)
    activity_id = re.sub(r"\.(fit|zip)$", "", file.filename, flags=re.IGNORECASE)
    return build_response(route, events, activity_id, start_ts, mode="file")
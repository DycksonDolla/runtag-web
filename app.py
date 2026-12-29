import gc
import io
import math
import re
import struct
import threading
import zipfile
from datetime import datetime, timezone, timedelta
from pathlib import Path
from urllib.parse import urlparse, parse_qs

import folium
from fastapi import FastAPI, File, HTTPException, Query, UploadFile
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import HTMLResponse, JSONResponse
from playwright.sync_api import sync_playwright

try:
    from fitparse import FitFile  # type: ignore
except ImportError:  # pragma: no cover
    FitFile = None

import logging

logging.basicConfig(level=logging.INFO)
logger = logging.getLogger("runtag")


app = FastAPI()

app.add_middleware(
    CORSMiddleware,
    allow_origins=["*"],
    allow_methods=["GET", "POST"],
    allow_headers=["*"],
)

BRT = timezone(timedelta(hours=-3))
SEMICIRCLES_TO_DEG = 180.0 / (2**31)

TAGS_CONFIG = {
    1: {"pt": "Buraco", "en": "Pothole",   "cor": "orange", "hex": "#f97316", "icone": "exclamation-sign"},
    2: {"pt": "Mato",   "en": "Overgrown", "cor": "green",  "hex": "#22c55e", "icone": "leaf"},
    3: {"pt": "Animal", "en": "Animal",    "cor": "blue",   "hex": "#3b82f6", "icone": "paw"},
    4: {"pt": "Perigo", "en": "Danger",    "cor": "red",    "hex": "#ef4444", "icone": "warning-sign"},
}

MAP_STRINGS = {
    "pt": {
        "streets": "Google Ruas",
        "satellite": "Google Satélite",
        "esri": "Esri Satélite",
        "route": "Percurso RunTag",
        "start": "Início da Corrida",
        "end": "Fim da Corrida",
        "distance": "Distância",
        "time": "Horário",
        "coord": "Coord",
        "open_maps": "Abrir no Google Maps",
    },
    "en": {
        "streets": "Google Streets",
        "satellite": "Google Satellite",
        "esri": "Esri Satellite",
        "route": "RunTag Route",
        "start": "Run Start",
        "end": "Run Finish",
        "distance": "Distance",
        "time": "Time",
        "coord": "Coords",
        "open_maps": "Open in Google Maps",
    },
}

ERROR_STRINGS = {
    "pt": {
        "private": "Atividade privada ou indisponível. No Garmin Connect, altere a privacidade da atividade para 'Todos' e tente novamente.",
        "timeout": "Não foi possível carregar os dados da atividade a tempo. Verifique se o link está correto e se a atividade está pública ('Todos').",
        "invalid_file": "Envie um arquivo válido com extensão .fit ou .zip.",
        "empty_zip": "O arquivo .zip não contém nenhum arquivo .fit válido.",
        "no_gps": "Nenhum ponto de GPS encontrado no arquivo .FIT.",
        "fit_parse": "Não foi possível ler o arquivo .FIT. Verifique se ele não está corrompido.",
    },
    "en": {
        "private": "Private or unavailable activity. In Garmin Connect, set the activity privacy to 'Everyone' and try again.",
        "timeout": "Could not load activity data in time. Check if the link is valid and the activity privacy is set to 'Everyone'.",
        "invalid_file": "Please upload a valid .fit or .zip file.",
        "empty_zip": "The .zip archive does not contain any valid .fit file.",
        "no_gps": "No GPS points found in the .FIT file.",
        "fit_parse": "Could not parse the .FIT file. Check if it is not corrupted.",
    },
}

_browser_lock = threading.Lock()


def _normalizar_lang(lang: str) -> str:
    return "en" if lang == "en" else "pt"


def extrair_info_url(texto: str) -> tuple[str, str, dict]:
    url_match = re.search(r"https?://\S+", texto)
    if not url_match:
        raise ValueError("Nenhuma URL válida encontrada no texto colado.")
    url_limpa = url_match.group(0)

    match = re.search(r"/activity/(\d+)", url_limpa)
    if not match:
        raise ValueError("URL inválida. Não foi possível encontrar o ID da atividade.")

    activity_id = match.group(1)
    parsed = urlparse(url_limpa)
    query_params = {k: v[0] for k, v in parse_qs(parsed.query).items()}
    return url_limpa, activity_id, query_params


def baixar_details_json(url_original: str, activity_id: str, lang: str = "pt") -> dict:
    lang = _normalizar_lang(lang)
    dados_capturados = {}
    chamadas_api = []
    acesso_negado = False
    motivo_negado = ""

    # Normaliza /app/activity/ para /modern/activity/ (mais estável no web)
    url_navegacao = f"https://connect.garmin.com/modern/activity/{activity_id}"

    def interceptar_resposta(response):
        nonlocal acesso_negado, motivo_negado
        url = response.url
        if "activity" in url and ("details" in url or "gc-api" in url or "activity-service" in url):
            chamadas_api.append(f"{response.status} {url.split('?')[0]}")
            if response.status in (401, 403):
                acesso_negado = True
                motivo_negado = f"HTTP {response.status} em {url.split('?')[0]}"
            elif "details" in url and response.status == 200:
                try:
                    dados_capturados["json"] = response.json()
                except Exception as exc:
                    logger.error("[GARMIN_DEBUG] Erro ao ler JSON de %s: %s", url, exc)

    with _browser_lock:
        url_final = ""
        titulo_final = ""
        try:
            with sync_playwright() as p:
                browser = p.chromium.launch(
                    headless=True,
                    args=[
                        "--no-sandbox",
                        "--disable-setuid-sandbox",
                        "--disable-dev-shm-usage",
                        "--disable-gpu",
                        "--disable-extensions",
                        "--disable-blink-features=AutomationControlled",
                    ],
                )
                try:
                    context = browser.new_context(
                        user_agent=(
                            "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
                            "AppleWebKit/537.36 (KHTML, like Gecko) "
                            "Chrome/131.0.0.0 Safari/537.36"
                        ),
                        locale="pt-BR",
                        viewport={"width": 800, "height": 600},
                    )
                    context.add_init_script(
                        "Object.defineProperty(navigator, 'webdriver', {get: () => undefined})"
                    )

                    page = context.new_page()

                    page.route(
                        "**/*",
                        lambda route: route.abort()
                        if route.request.resource_type in ("image", "media", "font")
                        or any(d in route.request.url for d in ("mapbox", "tile.", "google-analytics", "doubleclick"))
                        else route.continue_(),
                    )
                    page.on("response", interceptar_resposta)

                    page.goto(url_navegacao, wait_until="domcontentloaded", timeout=60000)

                    for i in range(80):
                        if "json" in dados_capturados:
                            break
                        if acesso_negado:
                            break
                        url_atual = page.url.lower()
                        if "sso.garmin.com" in url_atual or "/signin" in url_atual:
                            acesso_negado = True
                            motivo_negado = f"Redirecionado para login: {page.url}"
                            break
                        # Aumentado de 16 (8s) para 36 (18s)
                        if i >= 36 and not chamadas_api and page.title().strip() == "Garmin Connect":
                            acesso_negado = True
                            motivo_negado = "Sem chamadas de API apos 18s (possivel bloqueio ou SPA travada)"
                            break
                        page.wait_for_timeout(500)

                    url_final = page.url
                    titulo_final = page.title()
                finally:
                    browser.close()
        finally:
            gc.collect()

    if acesso_negado or "json" not in dados_capturados:
        logger.error(
            "[GARMIN_DEBUG] Falha atividade %s | Motivo: %s | URL final: %s | Title: %s | Chamadas API: %s",
            activity_id,
            motivo_negado or "Timeout sem JSON",
            url_final,
            titulo_final,
            chamadas_api,
        )

    if acesso_negado:
        raise PermissionError(ERROR_STRINGS[lang]["private"])

    if "json" not in dados_capturados:
        raise RuntimeError(ERROR_STRINGS[lang]["timeout"])

    return dados_capturados["json"]

def encontrar_indices(metric_descriptors: list) -> dict:
    indices = {"lat": None, "lon": None, "dist": None, "time": None, "tag": None}
    for desc in metric_descriptors:
        key = desc.get("key", "")
        idx = desc.get("metricsIndex")
        if key == "directLatitude":
            indices["lat"] = idx
        elif key == "directLongitude":
            indices["lon"] = idx
        elif key == "sumDistance":
            indices["dist"] = idx
        elif key == "directTimestamp":
            indices["time"] = idx
        elif key == "connectIQDeveloperField00" or desc.get("developerFieldNumber") == 0:
            indices["tag"] = idx
    return indices


def _montar_tag(tag_id: int, lat: float, lon: float, dist_m: float, ts_dt: datetime | None) -> dict:
    info = TAGS_CONFIG.get(
        tag_id,
        {"pt": f"Tag {tag_id}", "en": f"Tag {tag_id}", "cor": "purple", "hex": "#a855f7", "icone": "info-sign"},
    )
    horario = ts_dt.astimezone(BRT).strftime("%H:%M:%S") if ts_dt else "-"
    return {
        "id": tag_id,
        "name_pt": info["pt"],
        "name_en": info["en"],
        "color": info["hex"],
        "lat": round(lat, 6),
        "lon": round(lon, 6),
        "dist_km": round((dist_m or 0.0) / 1000.0, 2),
        "horario": horario,
        "maps_url": f"https://www.google.com/maps?q={lat:.6f},{lon:.6f}",
    }


def extrair_rota_e_tags(dados: dict):
    descriptors = dados.get("metricDescriptors", [])
    detail_metrics = dados.get("activityDetailMetrics", [])
    idx = encontrar_indices(descriptors)

    if idx["lat"] is None or idx["lon"] is None:
        raise ValueError("Coordenadas (directLatitude/directLongitude) não encontradas no JSON.")

    rota = []
    tags = []
    ultimo_tag_id = 0

    for item in detail_metrics:
        metrics = item.get("metrics", [])
        if not metrics:
            continue

        lat = metrics[idx["lat"]] if idx["lat"] < len(metrics) else None
        lon = metrics[idx["lon"]] if idx["lon"] < len(metrics) else None
        if lat is None or lon is None:
            continue

        rota.append((lat, lon))

        if idx["tag"] is not None and idx["tag"] < len(metrics):
            raw_tag = metrics[idx["tag"]]
            tag_id = int(raw_tag) if raw_tag is not None else 0

            if tag_id > 0 and tag_id != ultimo_tag_id:
                dist_m = (
                    metrics[idx["dist"]]
                    if (idx["dist"] is not None and idx["dist"] < len(metrics) and metrics[idx["dist"]] is not None)
                    else 0
                )
                ts_ms = (
                    metrics[idx["time"]]
                    if (idx["time"] is not None and idx["time"] < len(metrics))
                    else None
                )
                ts_dt = datetime.fromtimestamp(ts_ms / 1000, tz=timezone.utc) if ts_ms else None
                tags.append(_montar_tag(tag_id, lat, lon, dist_m, ts_dt))

            ultimo_tag_id = tag_id

    return rota, tags


def extrair_fit_bytes_de_upload(filename: str, content: bytes, lang: str = "pt") -> tuple[str, bytes]:
    lang = _normalizar_lang(lang)
    lower = (filename or "").lower()
    stem = Path(filename or "atividade").stem or "atividade"

    if lower.endswith(".fit"):
        return stem, content

    if lower.endswith(".zip"):
        try:
            with zipfile.ZipFile(io.BytesIO(content)) as zf:
                fit_names = [
                    name for name in zf.namelist()
                    if not name.endswith("/") and name.lower().endswith(".fit")
                ]
                if not fit_names:
                    raise ValueError(ERROR_STRINGS[lang]["empty_zip"])
                chosen = fit_names[0]
                return Path(chosen).stem or stem, zf.read(chosen)
        except zipfile.BadZipFile as exc:
            raise ValueError(ERROR_STRINGS[lang]["invalid_file"]) from exc

    raise ValueError(ERROR_STRINGS[lang]["invalid_file"])


def _converter_coord_fit(val) -> float | None:
    if val is None:
        return None
    fval = float(val)
    if math.isnan(fval) or math.isinf(fval):
        return None
    if abs(fval) > 180.0:
        fval = fval * SEMICIRCLES_TO_DEG
    if not (-90.0 <= fval <= 90.0) and abs(val) > 180.0:
        return None
    return fval


def _extrair_tag_id_record(fields: dict) -> int:
    for key, val in fields.items():
        if val is None:
            continue
        k_low = str(key).lower()
        if "runtag" in k_low or "marker" in k_low or "developer_field_0" in k_low or k_low == "field_0":
            try:
                tag_id = int(val)
                if tag_id > 0:
                    return tag_id
            except (TypeError, ValueError):
                pass
    return 0


def extrair_rota_e_tags_fit(fit_bytes: bytes, lang: str = "pt"):
    lang = _normalizar_lang(lang)
    if FitFile is None:
        raise RuntimeError("Dependência 'fitparse' não instalada no servidor.")

    try:
        fitfile = FitFile(io.BytesIO(fit_bytes))
        records = list(fitfile.get_messages("record"))
    except Exception as exc:
        raise ValueError(ERROR_STRINGS[lang]["fit_parse"]) from exc

    rota = []
    tags = []
    ultimo_tag_id = 0
    ultimo_lat = None
    ultimo_lon = None
    ultimo_dist = 0.0
    ultimo_ts = None

    for rec in records:
        fields = {}
        for field in rec:
            fields[field.name] = field.value

        lat = _converter_coord_fit(fields.get("position_lat"))
        lon = _converter_coord_fit(fields.get("position_long"))
        dist_m = fields.get("distance")
        ts = fields.get("timestamp")

        if isinstance(ts, datetime):
            ts_dt = ts.replace(tzinfo=timezone.utc) if ts.tzinfo is None else ts
            ultimo_ts = ts_dt
        else:
            ts_dt = ultimo_ts

        if dist_m is not None:
            try:
                ultimo_dist = float(dist_m)
            except (TypeError, ValueError):
                pass

        if lat is not None and lon is not None and (-90.0 <= lat <= 90.0) and (-180.0 <= lon <= 180.0):
            rota.append((lat, lon))
            ultimo_lat, ultimo_lon = lat, lon

        tag_id = _extrair_tag_id_record(fields)
        if tag_id > 0 and tag_id != ultimo_tag_id:
            ev_lat = lat if lat is not None else ultimo_lat
            ev_lon = lon if lon is not None else ultimo_lon
            if ev_lat is not None and ev_lon is not None:
                tags.append(_montar_tag(tag_id, ev_lat, ev_lon, ultimo_dist, ts_dt))
        ultimo_tag_id = tag_id

    if not rota:
        raise ValueError(ERROR_STRINGS[lang]["no_gps"])

    return rota, tags


def gerar_mapa_html(rota, tags, lang: str = "pt") -> str:
    if not rota:
        raise ValueError("Nenhum ponto de GPS encontrado na atividade.")

    lang = _normalizar_lang(lang)
    s = MAP_STRINGS[lang]

    mapa = folium.Map(location=rota[0], zoom_start=17, max_zoom=22, tiles=None)

    folium.TileLayer(
        tiles="https://mt1.google.com/vt/lyrs=m&x={x}&y={y}&z={z}",
        attr="Google Maps",
        name=s["streets"],
        max_zoom=22,
        max_native_zoom=21,
    ).add_to(mapa)

    folium.TileLayer(
        tiles="https://mt1.google.com/vt/lyrs=y&x={x}&y={y}&z={z}",
        attr="Google Satellite",
        name=s["satellite"],
        max_zoom=22,
        max_native_zoom=20,
    ).add_to(mapa)

    folium.TileLayer(
        tiles="https://server.arcgisonline.com/ArcGIS/rest/services/World_Imagery/MapServer/tile/{z}/{y}/{x}",
        attr="Esri",
        name=s["esri"],
        max_zoom=22,
        max_native_zoom=19,
    ).add_to(mapa)

    folium.PolyLine(
        locations=rota,
        color="#1f77b4",
        weight=4,
        opacity=0.85,
        tooltip=s["route"],
    ).add_to(mapa)

    folium.Marker(
        location=rota[0],
        popup=s["start"],
        icon=folium.Icon(color="darkgreen", icon="play"),
    ).add_to(mapa)

    folium.Marker(
        location=rota[-1],
        popup=s["end"],
        icon=folium.Icon(color="black", icon="stop"),
    ).add_to(mapa)

    for tag in tags:
        info = TAGS_CONFIG.get(
            tag["id"],
            {"pt": f"Tag {tag['id']}", "en": f"Tag {tag['id']}", "cor": "purple", "icone": "info-sign"},
        )
        nome = info[lang]
        popup_html = (
            f"<b>{nome}</b><br>"
            f"{s['distance']}: {tag['dist_km']:.2f} km<br>"
            f"{s['time']}: {tag['horario']}<br>"
            f"{s['coord']}: {tag['lat']:.6f}, {tag['lon']:.6f}<br>"
            f"<a href='{tag['maps_url']}' target='_blank' rel='noopener'>{s['open_maps']} ↗</a>"
        )
        folium.Marker(
            location=(tag["lat"], tag["lon"]),
            popup=folium.Popup(popup_html, max_width=240),
            tooltip=f"{nome} ({tag['dist_km']:.2f} km)",
            icon=folium.Icon(color=info["cor"], icon=info["icone"]),
        ).add_to(mapa)

    folium.LayerControl().add_to(mapa)
    mapa.fit_bounds(rota)
    return mapa.get_root().render()


@app.get("/health")
def health():
    return {"status": "ok"}


@app.get("/mapa", response_class=HTMLResponse)
def gerar_mapa(
    url: str = Query(..., description="URL da atividade no Garmin Connect"),
    lang: str = Query("pt", description="Idioma: pt ou en"),
):
    try:
        url_limpa, activity_id, _ = extrair_info_url(url)
        dados = baixar_details_json(url_limpa, activity_id, lang=lang)
        rota, tags = extrair_rota_e_tags(dados)
        return HTMLResponse(content=gerar_mapa_html(rota, tags, lang=lang), status_code=200)
    except Exception as e:
        return HTMLResponse(
            content=f"<p style='font-family:sans-serif;color:#ef4444;padding:16px'><b>Erro:</b> {str(e)}</p>",
            status_code=500,
        )


@app.get("/api/atividade")
def obter_atividade(
    url: str = Query(..., description="URL da atividade no Garmin Connect"),
    lang: str = Query("pt", description="Idioma: pt ou en"),
):
    try:
        url_limpa, activity_id, _ = extrair_info_url(url)
        dados = baixar_details_json(url_limpa, activity_id, lang=lang)
        rota, tags = extrair_rota_e_tags(dados)
        html = gerar_mapa_html(rota, tags, lang=lang)
        return JSONResponse(
            content={
                "activity_id": activity_id,
                "events": tags,
                "html": html,
            },
            status_code=200,
        )
    except Exception as e:
        return JSONResponse(content={"error": str(e)}, status_code=500)


@app.post("/api/upload-fit")
async def upload_fit(
    file: UploadFile = File(...),
    lang: str = Query("pt", description="Idioma: pt ou en"),
):
    lang_norm = _normalizar_lang(lang)
    try:
        content = await file.read()
        if not content:
            raise ValueError(ERROR_STRINGS[lang_norm]["invalid_file"])

        activity_id, fit_bytes = extrair_fit_bytes_de_upload(file.filename or "", content, lang=lang_norm)
        rota, tags = extrair_rota_e_tags_fit(fit_bytes, lang=lang_norm)
        html = gerar_mapa_html(rota, tags, lang=lang_norm)

        return JSONResponse(
            content={
                "activity_id": activity_id,
                "events": tags,
                "html": html,
            },
            status_code=200,
        )
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e))
    except Exception as e:
        return JSONResponse(content={"error": str(e)}, status_code=500)
import gc
import re
import threading
from datetime import datetime, timezone, timedelta
from urllib.parse import urlparse, parse_qs

import folium
from fastapi import FastAPI, Query
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import HTMLResponse
from playwright.sync_api import sync_playwright

app = FastAPI()

app.add_middleware(
    CORSMiddleware,
    allow_origins=["*"],
    allow_methods=["GET"],
    allow_headers=["*"],
)

BRT = timezone(timedelta(hours=-3))

TAGS_CONFIG = {
    1: {"nome": "Buraco", "cor": "orange", "icone": "exclamation-sign"},
    2: {"nome": "Mato",   "cor": "green",  "icone": "leaf"},
    3: {"nome": "Animal", "cor": "blue",   "icone": "paw"},
    4: {"nome": "Perigo", "cor": "red",    "icone": "warning-sign"},
}

_browser_lock = threading.Lock()


def extrair_info_url(texto: str) -> tuple[str, str, dict]:
    # Extrai apenas o link https://... caso venha com texto do app da Garmin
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


def baixar_details_json(url_original: str, activity_id: str) -> dict:
    dados_capturados = {}
    chamadas_api = []

    def interceptar_resposta(response):
        url = response.url
        if "activity" in url and ("details" in url or "gc-api" in url or "activity-service" in url):
            chamadas_api.append(f"{response.status} {url.split('?')[0]}")
            if "details" in url and response.status == 200:
                try:
                    dados_capturados["json"] = response.json()
                except Exception:
                    pass

    with _browser_lock:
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

                    # Bloqueia apenas mídia pesada e tiles de mapa (mantém JS e CSS)
                    page.route(
                        "**/*",
                        lambda route: route.abort()
                        if route.request.resource_type in ("image", "media", "font")
                        or any(d in route.request.url for d in ("mapbox", "tile.", "google-analytics", "doubleclick"))
                        else route.continue_(),
                    )
                    page.on("response", interceptar_resposta)

                    page.goto(url_original, wait_until="domcontentloaded", timeout=60000)

                    # Aguarda até 40s (80 x 500ms) pela chegada do JSON 'details'
                    for _ in range(80):
                        if "json" in dados_capturados:
                            break
                        page.wait_for_timeout(500)

                    titulo = page.title()
                finally:
                    browser.close()
        finally:
            gc.collect()

    if "json" not in dados_capturados:
        raise RuntimeError(
            f"JSON 'details' não capturado em 40s. "
            f"Título: '{titulo}' | APIs vistas: {chamadas_api[:10]}"
        )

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
                horario = datetime.fromtimestamp(ts_ms / 1000, tz=BRT).strftime("%H:%M:%S") if ts_ms else "-"

                tags.append({
                    "id": tag_id,
                    "lat": lat,
                    "lon": lon,
                    "dist_km": dist_m / 1000.0,
                    "horario": horario,
                })

            ultimo_tag_id = tag_id

    return rota, tags


def gerar_mapa_html(rota, tags) -> str:
    if not rota:
        raise ValueError("Nenhum ponto de GPS encontrado na atividade.")

    mapa = folium.Map(location=rota[0], zoom_start=17, max_zoom=22, tiles=None)

    folium.TileLayer(
        tiles="https://mt1.google.com/vt/lyrs=m&x={x}&y={y}&z={z}",
        attr="Google Maps",
        name="Google Ruas",
        max_zoom=22,
        max_native_zoom=21,
    ).add_to(mapa)

    folium.TileLayer(
        tiles="https://mt1.google.com/vt/lyrs=y&x={x}&y={y}&z={z}",
        attr="Google Satellite",
        name="Google Satélite",
        max_zoom=22,
        max_native_zoom=20,
    ).add_to(mapa)

    folium.TileLayer(
        tiles="https://server.arcgisonline.com/ArcGIS/rest/services/World_Imagery/MapServer/tile/{z}/{y}/{x}",
        attr="Esri",
        name="Esri Satélite",
        max_zoom=22,
        max_native_zoom=19,
    ).add_to(mapa)

    folium.PolyLine(
        locations=rota,
        color="#1f77b4",
        weight=4,
        opacity=0.85,
        tooltip="Percurso RunTag",
    ).add_to(mapa)

    folium.Marker(
        location=rota[0],
        popup="Início da Corrida",
        icon=folium.Icon(color="darkgreen", icon="play"),
    ).add_to(mapa)

    folium.Marker(
        location=rota[-1],
        popup="Fim da Corrida",
        icon=folium.Icon(color="black", icon="stop"),
    ).add_to(mapa)

    for tag in tags:
        info = TAGS_CONFIG.get(
            tag["id"],
            {"nome": f"Tag {tag['id']}", "cor": "purple", "icone": "info-sign"},
        )
        popup_html = (
            f"<b>{info['nome']}</b><br>"
            f"Distância: {tag['dist_km']:.2f} km<br>"
            f"Horário: {tag['horario']}<br>"
            f"Coord: {tag['lat']:.6f}, {tag['lon']:.6f}"
        )
        folium.Marker(
            location=(tag["lat"], tag["lon"]),
            popup=folium.Popup(popup_html, max_width=220),
            tooltip=f"{info['nome']} ({tag['dist_km']:.2f} km)",
            icon=folium.Icon(color=info["cor"], icon=info["icone"]),
        ).add_to(mapa)

    folium.LayerControl().add_to(mapa)
    mapa.fit_bounds(rota)
    return mapa.get_root().render()


@app.get("/health")
def health():
    return {"status": "ok"}


@app.get("/mapa", response_class=HTMLResponse)
def gerar_mapa(url: str = Query(..., description="URL da atividade no Garmin Connect")):
    try:
        url_limpa, activity_id, _ = extrair_info_url(url)
        dados = baixar_details_json(url_limpa, activity_id)
        rota, tags = extrair_rota_e_tags(dados)
        return HTMLResponse(content=gerar_mapa_html(rota, tags), status_code=200)
    except Exception as e:
        return HTMLResponse(
            content=f"<p style='font-family:sans-serif;color:#ef4444;padding:16px'><b>Erro:</b> {str(e)}</p>",
            status_code=500,
        )
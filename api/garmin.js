module.exports = async (req, res) => {
  res.setHeader("Access-Control-Allow-Origin", "*");
  res.setHeader("Content-Type", "application/json");

  const { url } = req.query;
  if (!url) {
    return res.status(400).json({ error: "Informe o link da atividade do Garmin Connect." });
  }

  const rawUrl = String(url);
  const match = rawUrl.match(/activity\/(\d+)/);
  if (!match) {
    return res.status(400).json({ error: "Link inválido. Cole o link completo da atividade do Garmin Connect." });
  }

  const activityId = match[1];
  const shareMatch = rawUrl.match(/share_unique_id=([^&]+)/);
  const shareParam = shareMatch ? `&share_unique_id=${encodeURIComponent(shareMatch[1])}` : "";

  const headers = {
    "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/124.0.0.0 Safari/537.36",
    "Accept": "application/json, text/plain, */*",
    "Accept-Language": "pt-BR,pt;q=0.9,en;q=0.8",
    "Referer": `https://connect.garmin.com/modern/activity/${activityId}`,
    "Origin": "https://connect.garmin.com",
    "NK": "NT",
    "X-app-ver": "4.77.1.0"
  };

  try {
    const detailsUrl = `https://connect.garmin.com/modern/proxy/activity-service/activity/${activityId}/details?maxChartSize=4000&maxPolylineSize=4000${shareParam}`;
    const response = await fetch(detailsUrl, { headers });

    if (!response.ok) {
      const bodyText = await response.text();
      const isCloudflare = bodyText.includes("Cloudflare") || bodyText.includes("cf-browser-verification") || bodyText.includes("Just a moment");

      return res.status(response.status).json({
        error: isCloudflare
          ? `Bloqueio Cloudflare (HTTP ${response.status}): a Garmin bloqueou o IP do servidor da Vercel.`
          : `Erro Garmin (HTTP ${response.status}). Verifique se a atividade está como 'Todos' (Pública).`,
        snippet: bodyText.slice(0, 200)
      });
    }

    const data = await response.json();

    const polyline = (data.geoPolylineDTO?.polyline || [])
      .filter(p => typeof p.lat === "number" && typeof p.lon === "number")
      .map(p => [p.lat, p.lon]);

    const descriptors = data.metricDescriptors || [];
    const findIdx = (predicate) => {
      const found = descriptors.find(predicate);
      return found ? found.metricsIndex : -1;
    };

    const latIdx = findIdx(d => d.key === "directLatitude");
    const lonIdx = findIdx(d => d.key === "directLongitude");
    const tagIdx = findIdx(d =>
      (d.key && d.key.toLowerCase().includes("runtag_marker")) ||
      (d.appID && d.key && d.key.toLowerCase().includes("marker"))
    );

    const tags = [];
    let lastTagId = 0;

    if (latIdx !== -1 && lonIdx !== -1 && tagIdx !== -1) {
      const rows = data.activityDetailMetrics || [];
      for (const row of rows) {
        const m = row.metrics || [];
        const tagId = m[tagIdx];
        const lat = m[latIdx];
        const lon = m[lonIdx];

        if (tagId && tagId > 0 && lat && lon) {
          if (tagId !== lastTagId) {
            tags.push({ tagId: Math.round(tagId), lat, lon });
          }
          lastTagId = tagId;
        } else {
          lastTagId = 0;
        }
      }
    }

    return res.status(200).json({
      activityId,
      polyline,
      tags,
      debugKeys: tagIdx === -1 ? descriptors.map(d => d.key) : undefined
    });
  } catch (err) {
    return res.status(500).json({ error: "Falha interna ao processar a atividade.", detail: err.message });
  }
};
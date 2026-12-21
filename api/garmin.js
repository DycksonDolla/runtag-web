module.exports = async (req, res) => {
  res.setHeader("Access-Control-Allow-Origin", "*");
  res.setHeader("Content-Type", "application/json");

  const { url } = req.query;
  if (!url) {
    return res.status(400).json({ error: "Informe o link da atividade do Garmin Connect." });
  }

  // Extrai o ID numérico de links como:
  // https://connect.garmin.com/modern/activity/12345678901
  const match = String(url).match(/activity\/(\d+)/);
  if (!match) {
    return res.status(400).json({ error: "Link inválido. Cole o link completo da atividade do Garmin Connect." });
  }

  const activityId = match[1];
  const headers = {
    "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/124.0.0.0 Safari/537.36",
    "Accept": "application/json, text/plain, */*",
    "Referer": `https://connect.garmin.com/modern/activity/${activityId}`,
    "NK": "NT"
  };

  try {
    const detailsUrl = `https://connect.garmin.com/gc-api/activity-service/activity/${activityId}/details?maxChartSize=4000&maxPolylineSize=4000`;
    const response = await fetch(detailsUrl, { headers });

    if (response.status === 401 || response.status === 403) {
      return res.status(403).json({
        error: "Acesso negado pela Garmin. Verifique se a privacidade da atividade está definida como 'Todos' (Pública)."
      });
    }

    if (!response.ok) {
      return res.status(response.status).json({
        error: `Erro ao consultar a Garmin (HTTP ${response.status}).`
      });
    }

    const data = await response.json();

    // 1. Extrai a rota (polyline)
    const polyline = (data.geoPolylineDTO?.polyline || [])
      .filter(p => typeof p.lat === "number" && typeof p.lon === "number")
      .map(p => [p.lat, p.lon]);

    // 2. Localiza os índices de Latitude, Longitude e do campo customizado runtag_marker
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

    // 3. Extrai os pontos onde runtag_marker > 0 (removendo repetições consecutivas do mesmo clique)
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
      // Útil para depuração no primeiro teste caso a Garmin renomeie a chave do campo CIQ
      debugKeys: tagIdx === -1 ? descriptors.map(d => d.key) : undefined
    });
  } catch (err) {
    return res.status(500).json({ error: "Falha interna ao processar a atividade.", detail: err.message });
  }
};
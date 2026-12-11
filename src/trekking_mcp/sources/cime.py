from __future__ import annotations

from trekking_mcp.geo import distanza_km
from trekking_mcp.models import Localita


def seleziona_cime(
    candidati: list[Localita],
    *,
    lat: float,
    lon: float,
    raggio_km: float,
    limite: int,
    quota_minima_m: int | None,
) -> list[Localita]:
    scelti: list[Localita] = []
    for loc in candidati:
        if loc.tipo != "peak":
            continue
        d = distanza_km(lat, lon, loc.coord.lat, loc.coord.lon)
        if d > raggio_km:
            continue
        if quota_minima_m is not None and (loc.quota_m is None or loc.quota_m < quota_minima_m):
            continue
        scelti.append(loc.model_copy(update={"distanza_km": round(d, 1)}))

    def chiave(c: Localita) -> tuple[bool, int, float]:
        senza_quota = c.quota_m is None
        return (senza_quota, -(c.quota_m or 0), c.distanza_km or 0.0)

    scelti.sort(key=chiave)
    return scelti[: max(0, limite)]

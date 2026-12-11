from trekking_mcp.models import Coord, Localita
from trekking_mcp.sources.cime import seleziona_cime


def _loc(nome: str, *, lat: float, lon: float, tipo: str = "peak", quota: int | None = 2000) -> Localita:
    return Localita(nome=nome, tipo=tipo, coord=Coord(lat=lat, lon=lon), quota_m=quota)


def test_seleziona_solo_peak_nel_raggio_e_ordina_per_quota():
    centro_lat, centro_lon = 45.57, 8.09
    candidati = [
        _loc("Bassa", lat=45.58, lon=8.09, quota=1500),
        _loc("Alta", lat=45.575, lon=8.09, quota=2300),
        _loc("Paese", lat=45.575, lon=8.09, tipo="village", quota=None),
        _loc("Lontana", lat=46.5, lon=9.0, quota=3000),
    ]
    out = seleziona_cime(candidati, lat=centro_lat, lon=centro_lon, raggio_km=20, limite=10, quota_minima_m=None)
    assert [c.nome for c in out] == ["Alta", "Bassa"]
    assert out[0].distanza_km is not None and out[0].distanza_km < out[1].distanza_km


def test_quota_minima_e_limite():
    candidati = [
        _loc("A", lat=45.57, lon=8.09, quota=1000),
        _loc("B", lat=45.571, lon=8.09, quota=2000),
        _loc("C", lat=45.572, lon=8.09, quota=2500),
    ]
    out = seleziona_cime(candidati, lat=45.57, lon=8.09, raggio_km=5, limite=1, quota_minima_m=1800)
    assert [c.nome for c in out] == ["C"]


def test_quota_none_dopo_quelle_con_quota():
    candidati = [
        _loc("Senza", lat=45.57, lon=8.09, quota=None),
        _loc("Con", lat=45.571, lon=8.09, quota=1800),
    ]
    out = seleziona_cime(candidati, lat=45.57, lon=8.09, raggio_km=5, limite=10, quota_minima_m=None)
    assert [c.nome for c in out] == ["Con", "Senza"]

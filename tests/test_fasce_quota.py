from trekking_mcp.models import Coord, FasciaQuota, Localita, Sentiero
from trekking_mcp.sources.fasce_quota import (
    fascia_da_quota,
    seleziona_cime_per_fasce,
    seleziona_sentieri_per_fasce,
)


def _cima(nome: str, *, lat: float, lon: float, quota: int | None) -> Localita:
    return Localita(nome=nome, tipo="peak", coord=Coord(lat=lat, lon=lon), quota_m=quota)


def _sentiero(
    ref: str,
    *,
    lat: float,
    lon: float,
    quota_max: int | None = None,
) -> Sentiero:
    return Sentiero(
        osm_relation_id=hash(ref) % 10_000_000,
        ref=ref,
        nome=None,
        da=None,
        a=None,
        operatore=None,
        rete="lwn",
        sac_scale=None,
        difficolta_cai="sconosciuta",
        visibilita=None,
        lunghezza_km=3.0,
        quota_massima_m=quota_max,
        centro=Coord(lat=lat, lon=lon),
        distanza_km=None,
        profilo=None,
        osm_url=f"https://www.openstreetmap.org/relation/{hash(ref) % 10_000_000}",
    )


def test_fascia_da_quota_soglie():
    assert fascia_da_quota(999) is FasciaQuota.COLLINA
    assert fascia_da_quota(1000) is FasciaQuota.MEDIA_MONTAGNA
    assert fascia_da_quota(1999) is FasciaQuota.MEDIA_MONTAGNA
    assert fascia_da_quota(2000) is FasciaQuota.ALTA_MONTAGNA
    assert fascia_da_quota(2999) is FasciaQuota.ALTA_MONTAGNA
    assert fascia_da_quota(3000) is FasciaQuota.ALTA_QUOTA
    assert fascia_da_quota(None) is None


def test_seleziona_cime_per_fasce_stile_biella():
    """Collina vicina + cime alte piu' lontane: tutte le fasce popolate nel raggio ampio."""
    centro_lat, centro_lon = 45.57, 8.09
    candidati = [
        _cima("Bric", lat=45.59, lon=8.01, quota=828),
        _cima("Cavajone", lat=45.65, lon=8.07, quota=1293),
        _cima("Mucrone", lat=45.62, lon=7.94, quota=2335),
        _cima("Tre Vescovi", lat=45.68, lon=7.88, quota=2501),
        _cima("AltaQuota", lat=45.70, lon=7.75, quota=3100),
        _cima("Paese", lat=45.58, lon=8.09, quota=None),
    ]

    fasce, flat, _quotate = seleziona_cime_per_fasce(
        candidati,
        lat=centro_lat,
        lon=centro_lon,
        raggio_km=40,
        limite=10,
        quota_minima_m=None,
        sentieri=[],
    )
    ids = {f.id: f for f in fasce}
    assert [c.nome for c in ids[FasciaQuota.COLLINA].cime] == ["Bric"]
    assert "Cavajone" in [c.nome for c in ids[FasciaQuota.MEDIA_MONTAGNA].cime]
    assert "Mucrone" in [c.nome for c in ids[FasciaQuota.ALTA_MONTAGNA].cime]
    assert any(c.quota_m and c.quota_m >= 3000 for c in ids[FasciaQuota.ALTA_QUOTA].cime)
    assert all(c.nome != "Paese" for c in flat)
    assert len(flat) == sum(len(f.cime) for f in fasce)


def test_raggio_stretto_fasce_alte_vuote():
    candidati = [
        _cima("Bric", lat=45.59, lon=8.01, quota=828),
        _cima("Mucrone", lat=45.62, lon=7.94, quota=2335),
    ]
    fasce, _flat, _quotate = seleziona_cime_per_fasce(
        candidati,
        lat=45.57,
        lon=8.09,
        raggio_km=8,
        limite=10,
        quota_minima_m=None,
        sentieri=[],
    )
    ids = {f.id: f for f in fasce}
    assert ids[FasciaQuota.COLLINA].cime
    assert ids[FasciaQuota.ALTA_MONTAGNA].cime == []
    assert ids[FasciaQuota.ALTA_QUOTA].cime == []


def test_collegata_precede_orfana_anche_se_piu_lontana():
    centro_lat, centro_lon = 45.57, 8.09
    collegata = _cima("Mucrone", lat=45.62, lon=7.94, quota=2335)
    orfana = _cima("OrfanaAlta", lat=45.58, lon=8.05, quota=2400)
    sentieri = [_sentiero("D24", lat=45.621, lon=7.941, quota_max=2400)]

    fasce, flat, _ = seleziona_cime_per_fasce(
        [collegata, orfana],
        lat=centro_lat,
        lon=centro_lon,
        raggio_km=20,
        limite=10,
        quota_minima_m=None,
        sentieri=sentieri,
    )
    nomi_alta = [c.nome for c in next(f for f in fasce if f.id == FasciaQuota.ALTA_MONTAGNA).cime]
    assert nomi_alta[0] == "Mucrone"
    assert "OrfanaAlta" in nomi_alta
    assert nomi_alta.index("Mucrone") < nomi_alta.index("OrfanaAlta")


def test_tra_collegate_vince_la_piu_vicina_anche_se_piu_bassa():
    centro_lat, centro_lon = 45.57, 8.09
    vicina = _cima("Mucrone", lat=45.62, lon=7.94, quota=2335)
    lontana = _cima("CornoFinto", lat=45.70, lon=7.85, quota=2900)
    sentieri = [
        _sentiero("NEAR", lat=45.621, lon=7.941),
        _sentiero("FAR", lat=45.701, lon=7.851),
    ]
    fasce, _flat, _ = seleziona_cime_per_fasce(
        [vicina, lontana],
        lat=centro_lat,
        lon=centro_lon,
        raggio_km=40,
        limite=10,
        quota_minima_m=None,
        sentieri=sentieri,
    )
    nomi = [c.nome for c in next(f for f in fasce if f.id == FasciaQuota.ALTA_MONTAGNA).cime]
    assert nomi[0] == "Mucrone"
    assert nomi.index("Mucrone") < nomi.index("CornoFinto")


def test_sentieri_per_quota_massima_e_vicinanza_cima():
    from trekking_mcp.sources.cime import seleziona_cime

    cime = seleziona_cime(
        [
            _cima("Mucrone", lat=45.62, lon=7.94, quota=2335),
            _cima("Bric", lat=45.59, lon=8.01, quota=828),
        ],
        lat=45.57,
        lon=8.09,
        raggio_km=40,
        limite=10,
        quota_minima_m=None,
    )
    sentieri = [
        _sentiero("HIGH", lat=45.61, lon=7.95, quota_max=2400),
        _sentiero("LOW", lat=45.58, lon=8.02, quota_max=900),
        _sentiero("NEAR_MUC", lat=45.621, lon=7.941, quota_max=None),  # vicino Mucrone
        _sentiero("ORPHAN", lat=45.40, lon=8.30, quota_max=None),  # lontano da cime
    ]
    fasce, flat = seleziona_sentieri_per_fasce(
        sentieri,
        cime=cime,
        lat=45.57,
        lon=8.09,
        limite=20,
    )
    ids = {f.id: f for f in fasce}
    assert any(s.ref == "HIGH" for s in ids[FasciaQuota.ALTA_MONTAGNA].sentieri)
    assert any(s.ref == "LOW" for s in ids[FasciaQuota.COLLINA].sentieri)
    assert any(s.ref == "NEAR_MUC" for s in ids[FasciaQuota.ALTA_MONTAGNA].sentieri)
    assert all(s.ref != "ORPHAN" for f in fasce for s in f.sentieri)
    assert any(s.ref == "ORPHAN" for s in flat)

from urllib.parse import parse_qs

import respx

from trekking_mcp.models import Coord, Sentiero
from trekking_mcp.sources import overpass
from trekking_mcp.tools import sentieri as tool_sentieri


def _sentiero(osm_id: int, ref: str | None, lat: float, lon: float) -> Sentiero:
    return Sentiero(
        osm_relation_id=osm_id,
        ref=ref,
        centro=Coord(lat=lat, lon=lon),
        osm_url=f"https://www.openstreetmap.org/relation/{osm_id}",
    )


def test_ordina_sentieri_a_parita_di_importanza_tiene_i_piu_vicini():
    lontani_prima = [
        _sentiero(1, "Z99", 46.0, 8.5),  # lontano
        _sentiero(2, "A01", 45.58, 8.06),  # vicino
        _sentiero(3, "B02", 45.575, 8.055),  # vicinissimo
    ]
    esito = tool_sentieri.ordina_sentieri(lontani_prima, lat=45.57, lon=8.05, limite=2)
    assert [s.osm_relation_id for s in esito] == [3, 2]
    assert esito[0].distanza_km is not None
    assert esito[0].distanza_km <= esito[1].distanza_km
    assert esito[0].distanza_km == round(esito[0].distanza_km, 1)


def test_ordina_sentieri_tiene_la_distanza_dal_tracciato():
    passa_qui = _sentiero(1, "GTA", 45.70, 8.10).model_copy(update={"distanza_km": 0.0})
    esito = tool_sentieri.ordina_sentieri([passa_qui], lat=45.57, lon=8.05, limite=5)
    assert esito[0].distanza_km == 0.0, "la distanza dal tracciato non va sovrascritta col centroide"


async def test_leggi_geometria_fa_una_sola_query(httpx2_mock: respx.Router, risorse):
    rotta = httpx2_mock.post(url__startswith="https://overpass-api.de").respond(
        200,
        json={
            "elements": [
                {
                    "type": "relation",
                    "id": 42,
                    "tags": {"ref": "X"},
                    "members": [{"type": "node", "ref": 1, "role": ""}],
                }
            ]
        },
    )
    esito = await overpass.leggi_geometria(risorse, 42)
    assert esito is not None
    sentiero, punti = esito
    assert sentiero.osm_relation_id == 42
    assert punti == []
    assert rotta.call_count == 1

    body = rotta.calls[0].request.content
    if isinstance(body, bytes):
        body = body.decode()
    ql = parse_qs(body)["data"][0]
    assert "out tags geom" in ql


async def test_leggi_geometria_con_way_resta_una_query(httpx2_mock: respx.Router, risorse):
    rotta = httpx2_mock.post(url__startswith="https://overpass-api.de").respond(
        200,
        json={
            "elements": [
                {
                    "type": "relation",
                    "id": 7,
                    "tags": {"ref": "103"},
                    "members": [
                        {
                            "type": "way",
                            "geometry": [
                                {"lat": 45.0, "lon": 7.0},
                                {"lat": 45.01, "lon": 7.01},
                            ],
                        }
                    ],
                }
            ]
        },
    )

    esito = await overpass.leggi_geometria(risorse, 7)

    assert esito is not None
    sentiero, punti = esito
    assert sentiero.ref == "103"
    assert len(punti) == 2
    assert rotta.call_count == 1, "il caso comune non deve pagare due round-trip"


async def _no_attendi() -> None:
    return None


def test_testo_da_toponimo_usa_ultima_parola_significativa():
    from trekking_mcp.tools.sentieri import testo_da_toponimo

    assert testo_da_toponimo("Monte Mucrone") == "Mucrone"
    assert testo_da_toponimo("Mucrone") == "Mucrone"
    assert testo_da_toponimo("Rifugio Gastaldi") == "Gastaldi"
    assert testo_da_toponimo("Monte Colle Grande") == "Grande"
    assert testo_da_toponimo("  passo  Gavia  ") == "Gavia"
    assert testo_da_toponimo("") == ""
    assert testo_da_toponimo("Passo") == "Passo"


async def test_esegui_sentieri_verso_localita(httpx2_mock: respx.Router, monkeypatch, risorse):

    from trekking_mcp.tools.sentieri import esegui_sentieri_verso_localita

    monkeypatch.setattr(risorse.nominatim, "attendi", _no_attendi)
    httpx2_mock.get(url__startswith="https://nominatim.openstreetmap.org").respond(
        200,
        json=[
            {
                "lat": "45.61",
                "lon": "7.95",
                "type": "peak",
                "display_name": "Monte Mucrone",
                "osm_type": "node",
                "osm_id": 1,
                "extratags": {"ele": "2335"},
            }
        ],
    )
    rotta_overpass = httpx2_mock.post(url__startswith="https://overpass-api.de").respond(
        200,
        json={
            "elements": [
                {
                    "type": "relation",
                    "id": 100,
                    "tags": {"ref": "C19", "name": "verso Mucrone", "network": "lwn"},
                    "center": {"lat": 45.60, "lon": 7.96},
                },
                {
                    "type": "relation",
                    "id": 101,
                    "tags": {"ref": "GTA", "name": "GTA: Oropa - Rifugio Coda", "network": "nwn"},
                    "center": {"lat": 45.62, "lon": 7.93},
                },
                {
                    "type": "relation",
                    "id": 102,
                    "tags": {"ref": "D99", "network": "lwn"},
                    "center": {"lat": 45.61, "lon": 7.95},
                },
                {
                    "type": "node",
                    "id": 50,
                    "lat": 45.60,
                    "lon": 7.96,
                    "tags": {"tourism": "alpine_hut", "name": "Rifugio"},
                },
            ]
        },
    )

    class _Ctx:
        async def elicit(self, message, schema):
            raise AssertionError("elicit non atteso con match Nominatim")

    out = await esegui_sentieri_verso_localita(
        risorse,
        ctx=_Ctx(),  # type: ignore[arg-type]
        nome="Monte Mucrone",
        vicino_a_lat=45.57,
        vicino_a_lon=8.05,
        raggio_km=5,
        limite=15,
        includi_ricoveri=True,
    )
    assert out.localita.nome == "Monte Mucrone"
    assert [s.ref for s in out.sentieri] == ["GTA", "C19", "D99"], "itinerario nazionale prima dei raccordi"
    assert all(s.distanza_km is not None for s in out.sentieri)
    assert all(s.distanza_partenza_km is not None for s in out.sentieri)
    assert len(out.ricoveri) == 1
    assert rotta_overpass.call_count == 1, "sentieri e ricoveri in un solo round-trip"


async def test_esegui_sentieri_verso_overpass_giu_restituisce_localita(monkeypatch, risorse):
    from trekking_mcp.errors import FonteNonDisponibile
    from trekking_mcp.models import Coord, Localita
    from trekking_mcp.tools.sentieri import esegui_sentieri_verso_localita

    async def _geo(*args, **kwargs):
        return [Localita(nome="Monte Rosso", tipo="peak", coord=Coord(lat=45.63, lon=7.93), quota_m=2374, osm_url=None)]

    async def _boom(*args, **kwargs):
        raise FonteNonDisponibile("overpass", "HTTP 504")

    monkeypatch.setattr("trekking_mcp.tools.sentieri.nominatim.cerca", _geo)
    monkeypatch.setattr("trekking_mcp.tools.sentieri.overpass.cerca_sentieri_attorno_e_ricoveri", _boom)

    out = await esegui_sentieri_verso_localita(risorse, nome="Monte Rosso")
    assert out.localita.nome == "Monte Rosso"
    assert out.sentieri == []
    assert out.avvisi and "overpass" in out.avvisi[0].casefold()

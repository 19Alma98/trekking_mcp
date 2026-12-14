import pytest

from trekking_mcp.errors import FonteNonDisponibile, NonTrovato, ParametriNonValidi
from trekking_mcp.models import Coord, Sentiero
from trekking_mcp.server import crea_server
from trekking_mcp.tools.esplora import RAGGIO_KM_DEFAULT, esegui_esplora_zona


@pytest.fixture
def mcp():
    return crea_server()


@pytest.mark.asyncio
async def test_esplora_richiede_centro(risorse):
    with pytest.raises(ParametriNonValidi):
        await esegui_esplora_zona(risorse)


@pytest.mark.asyncio
async def test_esplora_con_coordinate_aggrega_cime_sentieri(monkeypatch, risorse):
    async def _luoghi(*_a, **_k):
        return {
            "elements": [
                {
                    "type": "node",
                    "id": 1,
                    "lat": 45.62,
                    "lon": 7.94,
                    "tags": {"name": "Monte Mucrone", "natural": "peak", "ele": "2335"},
                }
            ]
        }

    async def _sentieri(*_a, **_k):
        return [
            Sentiero(
                osm_relation_id=1,
                ref="D24",
                nome="verso croce",
                da=None,
                a=None,
                operatore=None,
                rete="lwn",
                sac_scale=None,
                difficolta_cai="sconosciuta",
                visibilita=None,
                lunghezza_km=2.3,
                centro=Coord(lat=45.62, lon=7.94),
                distanza_km=None,
                profilo=None,
                osm_url="https://www.openstreetmap.org/relation/1",
            )
        ]

    async def _ricoveri(*_a, **_k):
        return []

    monkeypatch.setattr("trekking_mcp.tools.esplora.overpass.da_supabase_o_overpass", _luoghi)
    monkeypatch.setattr("trekking_mcp.tools.esplora.overpass.cerca_sentieri_attorno", _sentieri)
    monkeypatch.setattr("trekking_mcp.tools.esplora.overpass.cerca_ricoveri", _ricoveri)

    out = await esegui_esplora_zona(risorse, lat=45.57, lon=8.09, raggio_km=40, limite_cime=5)
    assert out.centro.coord.lat == 45.57
    assert out.raggio_km_usato == 40
    assert "fasce" not in out.model_dump()
    assert out.cime[0].nome == "Monte Mucrone"
    assert out.cime[0].quota_m == 2335
    assert out.sentieri[0].ref == "D24"
    assert out.avvisi == []


@pytest.mark.asyncio
async def test_esplora_nome_nominatim_vuoto_non_trovato(monkeypatch, risorse):
    async def _vuoto(*_a, **_k):
        return []

    monkeypatch.setattr("trekking_mcp.tools.esplora.nominatim.cerca", _vuoto)

    with pytest.raises(NonTrovato):
        await esegui_esplora_zona(risorse, nome="XyzzyInesistente")


@pytest.mark.asyncio
async def test_esplora_includi_ricoveri_false_non_chiama_cerca_ricoveri(monkeypatch, risorse):
    chiamate_ricoveri = 0

    async def _luoghi(*_a, **_k):
        return {"elements": []}

    async def _sentieri(*_a, **_k):
        return []

    async def _ricoveri(*_a, **_k):
        nonlocal chiamate_ricoveri
        chiamate_ricoveri += 1
        raise AssertionError("cerca_ricoveri non doveva essere chiamato")

    monkeypatch.setattr("trekking_mcp.tools.esplora.overpass.da_supabase_o_overpass", _luoghi)
    monkeypatch.setattr("trekking_mcp.tools.esplora.overpass.cerca_sentieri_attorno", _sentieri)
    monkeypatch.setattr("trekking_mcp.tools.esplora.overpass.cerca_ricoveri", _ricoveri)

    out = await esegui_esplora_zona(risorse, lat=45.57, lon=8.09, includi_ricoveri=False)
    assert chiamate_ricoveri == 0
    assert out.ricoveri == []


@pytest.mark.asyncio
async def test_esplora_gamba_cime_usa_osm_cime_nel_riquadro(monkeypatch, risorse):
    chiamate: list[tuple[str, dict]] = []

    async def _rpc(_risorse, funzione, argomenti, ql, **_kw):
        chiamate.append((funzione, dict(argomenti)))
        assert "natural" in ql and "peak" in ql
        assert "saddle" not in ql  # query dedicata cime, non tutti i TIPI_LUOGO
        return {"elements": []}

    async def _sentieri(*_a, **_k):
        return []

    monkeypatch.setattr("trekking_mcp.tools.esplora.overpass.da_supabase_o_overpass", _rpc)
    monkeypatch.setattr("trekking_mcp.tools.esplora.overpass.cerca_sentieri_attorno", _sentieri)

    await esegui_esplora_zona(risorse, lat=45.57, lon=8.09, includi_ricoveri=False)
    assert chiamate, "attesa almeno una chiamata RPC/overpass per le cime"
    assert chiamate[0][0] == "osm_cime_nel_riquadro"
    assert set(chiamate[0][1]) >= {"sud", "ovest", "nord", "est", "limite"}


@pytest.mark.asyncio
async def test_esplora_gamba_cime_giu_avviso_sentieri_ok(monkeypatch, risorse):
    async def _boom(*_a, **_k):
        raise FonteNonDisponibile("overpass", "HTTP 504")

    async def _sentieri(*_a, **_k):
        return [
            Sentiero(
                osm_relation_id=2,
                ref="E12",
                nome="sentiero ok",
                da=None,
                a=None,
                operatore=None,
                rete="lwn",
                sac_scale=None,
                difficolta_cai="sconosciuta",
                visibilita=None,
                lunghezza_km=1.0,
                centro=Coord(lat=45.58, lon=8.10),
                distanza_km=None,
                profilo=None,
                osm_url="https://www.openstreetmap.org/relation/2",
            )
        ]

    monkeypatch.setattr("trekking_mcp.tools.esplora.overpass.da_supabase_o_overpass", _boom)
    monkeypatch.setattr("trekking_mcp.tools.esplora.overpass.cerca_sentieri_attorno", _sentieri)

    out = await esegui_esplora_zona(risorse, lat=45.57, lon=8.09, includi_ricoveri=False)
    assert out.cime == []
    assert len(out.avvisi) >= 1
    assert len(out.sentieri) == 1
    assert out.sentieri[0].ref == "E12"


@pytest.mark.asyncio
async def test_esplora_gamba_sentieri_giu_avviso(monkeypatch, risorse):
    async def _luoghi(*_a, **_k):
        return {"elements": []}

    async def _boom(*_a, **_k):
        raise FonteNonDisponibile("overpass", "HTTP 504")

    monkeypatch.setattr("trekking_mcp.tools.esplora.overpass.da_supabase_o_overpass", _luoghi)
    monkeypatch.setattr("trekking_mcp.tools.esplora.overpass.cerca_sentieri_attorno", _boom)
    monkeypatch.setattr("trekking_mcp.tools.esplora.overpass.cerca_ricoveri", _boom)

    out = await esegui_esplora_zona(risorse, lat=45.57, lon=8.09, includi_ricoveri=True)
    assert out.sentieri == []
    assert out.ricoveri == []
    assert len(out.avvisi) >= 1


@pytest.mark.asyncio
async def test_esplora_raggio_stretto_esclude_cime_lontane(monkeypatch, risorse):
    async def _luoghi(*_a, **_k):
        return {
            "elements": [
                {
                    "type": "node",
                    "id": 1,
                    "lat": 45.59,
                    "lon": 8.01,
                    "tags": {"name": "Bric", "natural": "peak", "ele": "828"},
                },
                {
                    "type": "node",
                    "id": 2,
                    "lat": 45.62,
                    "lon": 7.94,
                    "tags": {"name": "Monte Mucrone", "natural": "peak", "ele": "2335"},
                },
            ]
        }

    async def _sentieri(*_a, **_k):
        return []

    monkeypatch.setattr("trekking_mcp.tools.esplora.overpass.da_supabase_o_overpass", _luoghi)
    monkeypatch.setattr("trekking_mcp.tools.esplora.overpass.cerca_sentieri_attorno", _sentieri)

    out = await esegui_esplora_zona(risorse, lat=45.57, lon=8.09, raggio_km=8, includi_ricoveri=False)
    nomi = {c.nome for c in out.cime}
    assert "Bric" in nomi
    assert "Monte Mucrone" not in nomi
    assert out.raggio_km_usato == 8


@pytest.mark.asyncio
async def test_tool_esplora_zona_e_registrato(mcp):
    nomi = {t.name for t in await mcp.list_tools()}
    assert "esplora_zona" in nomi
    tool = next(t for t in await mcp.list_tools() if t.name == "esplora_zona")
    assert tool.name == "esplora_zona"
    assert tool.description
    assert "catene" in (tool.description or "").casefold() or "esplor" in (tool.description or "").casefold()
    assert "fasce" not in (tool.description or "").casefold()
    props = tool.input_schema.get("properties", {})
    assert RAGGIO_KM_DEFAULT == 20.0
    assert props["raggio_km"]["default"] == 20.0
    assert "40" not in (tool.description or "")
    assert "40" not in (props["raggio_km"].get("description") or "")
    assert "20" in (props["raggio_km"].get("description") or "")


@pytest.mark.asyncio
async def test_esplora_preferisce_mucrone_collegato_entro_20km(monkeypatch, risorse):
    async def _luoghi(*_a, **_k):
        return {
            "elements": [
                {
                    "type": "node",
                    "id": 1,
                    "lat": 45.59,
                    "lon": 8.01,
                    "tags": {"name": "Bric", "natural": "peak", "ele": "828"},
                },
                {
                    "type": "node",
                    "id": 2,
                    "lat": 45.62,
                    "lon": 7.94,
                    "tags": {"name": "Monte Mucrone", "natural": "peak", "ele": "2335"},
                },
                {
                    "type": "node",
                    "id": 3,
                    "lat": 45.70,
                    "lon": 7.85,
                    "tags": {"name": "CornoFinto", "natural": "peak", "ele": "2900"},
                },
            ]
        }

    async def _sentieri(*_a, **_k):
        return [
            Sentiero(
                osm_relation_id=1,
                ref="D24",
                nome=None,
                da=None,
                a=None,
                operatore=None,
                rete="lwn",
                sac_scale=None,
                difficolta_cai="sconosciuta",
                visibilita=None,
                lunghezza_km=2.0,
                quota_massima_m=2400,
                centro=Coord(lat=45.621, lon=7.941),
                distanza_km=None,
                profilo=None,
                osm_url="https://www.openstreetmap.org/relation/1",
            )
        ]

    monkeypatch.setattr("trekking_mcp.tools.esplora.overpass.da_supabase_o_overpass", _luoghi)
    monkeypatch.setattr("trekking_mcp.tools.esplora.overpass.cerca_sentieri_attorno", _sentieri)

    out = await esegui_esplora_zona(risorse, lat=45.57, lon=8.09, raggio_km=20, limite_cime=10, includi_ricoveri=False)
    assert out.raggio_km_usato == 20
    nomi = [c.nome for c in out.cime]
    assert "Monte Mucrone" in nomi
    assert "CornoFinto" not in nomi


@pytest.mark.asyncio
async def test_esplora_cime_bilanciate_in_lista_piatta(monkeypatch, risorse):
    async def _luoghi(*_a, **_k):
        return {
            "elements": [
                {
                    "type": "node",
                    "id": 1,
                    "lat": 45.59,
                    "lon": 8.01,
                    "tags": {"name": "Bric", "natural": "peak", "ele": "828"},
                },
                {
                    "type": "node",
                    "id": 2,
                    "lat": 45.62,
                    "lon": 7.94,
                    "tags": {"name": "Monte Mucrone", "natural": "peak", "ele": "2335"},
                },
            ]
        }

    async def _sentieri(*_a, **_k):
        return []

    monkeypatch.setattr("trekking_mcp.tools.esplora.overpass.da_supabase_o_overpass", _luoghi)
    monkeypatch.setattr("trekking_mcp.tools.esplora.overpass.cerca_sentieri_attorno", _sentieri)

    out = await esegui_esplora_zona(risorse, lat=45.57, lon=8.09, raggio_km=40, limite_cime=10, includi_ricoveri=False)
    quote = {c.nome: c.quota_m for c in out.cime}
    assert quote.get("Bric") == 828
    assert quote.get("Monte Mucrone") == 2335
    assert "fasce" not in out.model_dump()

"""Supabase come fonte veloce, Overpass come riserva."""

from __future__ import annotations

import json
from dataclasses import replace
from urllib.parse import parse_qs

import httpx
import pytest
import respx

from trekking_mcp.config import Config
from trekking_mcp.models import Coord
from trekking_mcp.sources import overpass
from trekking_mcp.sources.luoghi_simili import cerca_simili_nel_raggio

URL = "https://progetto.supabase.co"
CHIAVE = "sb_publishable_prova"
RPC = f"{URL}/rest/v1/rpc"
OVERPASS = "https://overpass-api.de/api/interpreter"

SENTIERO = {
    "type": "relation",
    "id": 100,
    "tags": {"ref": "C19", "name": "verso Mucrone", "sac_scale": "hiking"},
    "center": {"lat": 45.60, "lon": 7.96},
}
RIFUGIO = {"type": "node", "id": 50, "lat": 45.61, "lon": 7.95, "tags": {"tourism": "alpine_hut", "name": "Rifugio"}}


@pytest.fixture
def con_supabase(risorse_con):
    return risorse_con(supabase_url=URL, supabase_chiave=CHIAVE)


async def _cerca(risorse):
    return await overpass.cerca_sentieri(risorse, sud=45.5, ovest=7.8, nord=45.7, est=8.0, testo="Mucrone")


def _corpo(rotta: respx.Route, indice: int = 0) -> dict[str, object]:
    return json.loads(rotta.calls[indice].request.content)


def test_config_letta_da_variabili_namespaced(monkeypatch):
    monkeypatch.setenv("TREKKING_MCP_SUPABASE_URL", f" {URL}/ ")
    monkeypatch.setenv("TREKKING_MCP_SUPABASE_KEY", CHIAVE)
    config = Config()
    assert config.supabase_url == URL
    assert config.supabase_attivo


def test_senza_url_o_chiave_supabase_e_spento():
    assert not Config().supabase_attivo
    assert not replace(Config(), supabase_url=URL).supabase_attivo
    assert not replace(Config(), supabase_chiave=CHIAVE).supabase_attivo


def test_risorse_senza_config_non_creano_il_client(risorse, con_supabase):
    assert risorse.supabase is None
    assert con_supabase.supabase is not None


async def test_cerca_sentieri_usa_supabase_e_non_overpass(httpx2_mock: respx.Router, con_supabase):
    rotta = httpx2_mock.post(f"{RPC}/osm_cerca_sentieri").respond(200, json={"elements": [SENTIERO]})

    esito = await _cerca(con_supabase)

    assert [s.ref for s in esito] == ["C19"]
    richiesta = rotta.calls[0].request
    assert richiesta.headers["apikey"] == CHIAVE
    assert "authorization" not in richiesta.headers, "le chiavi publishable vanno solo in apikey"
    assert _corpo(rotta) == {
        "sud": 45.5,
        "ovest": 7.8,
        "nord": 45.7,
        "est": 8.0,
        "ref": None,
        "operatore": None,
        "testo": "Mucrone",
    }


async def test_supabase_giu_ricade_su_overpass_e_poi_lo_salta(httpx2_mock: respx.Router, con_supabase):
    supa = httpx2_mock.post(f"{RPC}/osm_cerca_sentieri").respond(503)
    over = httpx2_mock.post(OVERPASS).respond(200, json={"elements": [SENTIERO]})

    assert len(await _cerca(con_supabase)) == 1
    await overpass.cerca_sentieri(con_supabase, sud=46.0, ovest=8.0, nord=46.5, est=8.5)

    assert supa.call_count == 1, "dopo un errore Supabase va sospeso, non riprovato a ogni chiamata"
    assert over.call_count == 2
    assert con_supabase.metriche.istantanea().fonti["supabase"].errori == 1


async def test_supabase_timeout_ricade_su_overpass(httpx2_mock: respx.Router, con_supabase):
    import httpx2

    httpx2_mock.post(f"{RPC}/osm_cerca_sentieri").mock(side_effect=httpx2.ConnectTimeout("lento"))
    over = httpx2_mock.post(OVERPASS).respond(200, json={"elements": [SENTIERO]})

    assert len(await _cerca(con_supabase)) == 1
    assert over.call_count == 1


async def test_schema_non_caricato_ricade_su_overpass(httpx2_mock: respx.Router, con_supabase):
    httpx2_mock.post(f"{RPC}/osm_cerca_sentieri").respond(
        404, json={"code": "42P01", "message": 'relation "osm.sentieri" does not exist'}
    )
    over = httpx2_mock.post(OVERPASS).respond(200, json={"elements": []})

    assert await _cerca(con_supabase) == []
    assert over.call_count == 1


async def test_risposta_inattesa_ricade_su_overpass(httpx2_mock: respx.Router, con_supabase):
    httpx2_mock.post(f"{RPC}/osm_cerca_sentieri").respond(200, json=[{"non": "previsto"}])
    over = httpx2_mock.post(OVERPASS).respond(200, json={"elements": [SENTIERO]})

    assert len(await _cerca(con_supabase)) == 1
    assert over.call_count == 1


async def test_ricerca_vuota_su_supabase_non_va_su_overpass(httpx2_mock: respx.Router, con_supabase):
    httpx2_mock.post(f"{RPC}/osm_cerca_sentieri").respond(200, json={"elements": []})

    # Nessuna rotta Overpass: se il codice ci provasse, respx fallirebbe.
    assert await _cerca(con_supabase) == []


async def test_sentiero_assente_dall_estratto_si_cerca_su_overpass(httpx2_mock: respx.Router, con_supabase):
    supa = httpx2_mock.post(f"{RPC}/osm_leggi_sentiero").respond(200, json={"elements": []})
    over = httpx2_mock.post(OVERPASS).respond(200, json={"elements": [SENTIERO]})

    esito = await overpass.leggi_sentiero(con_supabase, 100)

    assert esito is not None and esito.ref == "C19"
    assert _corpo(supa) == {"relation_id": 100}
    assert over.call_count == 1


async def test_leggi_geometria_da_supabase(httpx2_mock: respx.Router, con_supabase):
    relazione = {
        **SENTIERO,
        "members": [
            {"type": "way", "ref": 0, "role": "", "geometry": [{"lat": 45.0, "lon": 7.0}, {"lat": 45.01, "lon": 7.01}]},
            {
                "type": "way",
                "ref": 0,
                "role": "",
                "geometry": [{"lat": 45.02, "lon": 7.02}, {"lat": 45.01, "lon": 7.01}],
            },
        ],
    }
    httpx2_mock.post(f"{RPC}/osm_leggi_geometria").respond(200, json={"elements": [relazione]})

    esito = await overpass.leggi_geometria(con_supabase, 100)

    assert esito is not None
    sentiero, punti = esito
    assert sentiero.osm_relation_id == 100
    assert [(p.lat, p.lon) for p in punti] == [(45.0, 7.0), (45.01, 7.01), (45.02, 7.02)]


async def test_sentieri_e_ricoveri_due_rpc(httpx2_mock: respx.Router, con_supabase):
    passante = {**SENTIERO, "distanza_m": 120, "distanza_partenza_m": 2400}
    sentieri = httpx2_mock.post(f"{RPC}/osm_sentieri_attorno").respond(200, json={"elements": [passante]})
    ricoveri = httpx2_mock.post(f"{RPC}/osm_cerca_ricoveri").respond(200, json={"elements": [RIFUGIO]})

    trovati, rifugi = await overpass.cerca_sentieri_attorno_e_ricoveri(
        con_supabase,
        lat=45.6,
        lon=7.9,
        raggio_sentieri_m=500,
        raggio_ricoveri_m=5000,
        partenza=Coord(lat=45.57, lon=8.05),
    )

    assert [s.ref for s in trovati] == ["C19"]
    assert trovati[0].distanza_km == 0.1, "distanza dal tracciato, non dal centroide"
    assert trovati[0].distanza_partenza_km == 2.4
    assert [r.nome for r in rifugi] == ["Rifugio"]
    assert _corpo(ricoveri) == {"lat": 45.6, "lon": 7.9, "raggio_m": 5000}
    corpo = _corpo(sentieri)
    assert corpo["raggio_m"] == 500
    assert corpo["testo"] is None, "il toponimo non deve filtrare i sentieri che passano dalla meta"
    assert (corpo["partenza_lat"], corpo["partenza_lon"]) == (45.57, 8.05)


async def test_sentieri_e_ricoveri_se_una_rpc_fallisce_usa_overpass(httpx2_mock: respx.Router, con_supabase):
    httpx2_mock.post(f"{RPC}/osm_sentieri_attorno").respond(200, json={"elements": [SENTIERO]})
    httpx2_mock.post(f"{RPC}/osm_cerca_ricoveri").respond(500)
    over = httpx2_mock.post(OVERPASS).respond(200, json={"elements": [SENTIERO, RIFUGIO]})

    trovati, rifugi = await overpass.cerca_sentieri_attorno_e_ricoveri(
        con_supabase, lat=45.6, lon=7.9, raggio_sentieri_m=500, raggio_ricoveri_m=5000
    )

    assert len(trovati) == 1 and len(rifugi) == 1
    assert over.call_count == 1
    ql = parse_qs(over.calls[0].request.content.decode())["data"][0]
    assert 'relation["route"="hiking"]["type"="route"](around:500,45.6,7.9);' in ql


async def test_luoghi_simili_da_supabase(httpx2_mock: respx.Router, con_supabase):
    cima = {"type": "node", "id": 5, "lat": 45.61, "lon": 7.95, "tags": {"name": "Monte Mucrone", "natural": "peak"}}
    rotta = httpx2_mock.post(f"{RPC}/osm_luoghi_nel_riquadro").respond(200, json={"elements": [cima]})

    simili = await cerca_simili_nel_raggio(con_supabase, "Mucone", lat=45.57, lon=8.05, raggio_km=30)

    assert [s.nome for s in simili] == ["Monte Mucrone"]
    assert _corpo(rotta)["limite"] == 500


async def test_la_cache_vale_anche_per_supabase(httpx2_mock: respx.Router, con_supabase):
    rotta = httpx2_mock.post(f"{RPC}/osm_cerca_sentieri").mock(
        side_effect=[httpx.Response(200, json={"elements": [SENTIERO]})]
    )

    for _ in range(3):
        await _cerca(con_supabase)

    assert rotta.call_count == 1

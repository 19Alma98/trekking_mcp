"""Server Overpass di riserva: quando si cambia server, e quando no."""

from __future__ import annotations

from dataclasses import replace

import httpx
import httpx2
import pytest
import respx

from trekking_mcp.config import Config
from trekking_mcp.constants import OVERPASS_RISERVE_DEFAULT, OVERPASS_URL_DEFAULT
from trekking_mcp.errors import FonteNonDisponibile
from trekking_mcp.sources import overpass

PRINCIPALE = "https://overpass-api.de/api/interpreter"
RISERVA_1 = "https://riserva-uno.example/api/interpreter"
RISERVA_2 = "https://riserva-due.example/api/interpreter"

RELAZIONE = {"elements": [{"type": "relation", "id": 1, "tags": {"ref": "1"}, "center": {"lat": 45.1, "lon": 7.1}}]}


@pytest.fixture
def con_riserve(risorse_con):
    return risorse_con(overpass_riserve=(RISERVA_1, RISERVA_2))


@pytest.fixture
def senza_attese(monkeypatch):
    """Registra le pause di backoff invece di farle: il failover non deve averne."""
    pause: list[float] = []

    async def _sleep(secondi: float) -> None:
        pause.append(secondi)

    monkeypatch.setattr("trekking_mcp.sources.http.asyncio.sleep", _sleep)
    return pause


async def _cerca(risorse):
    return await overpass.cerca_sentieri(risorse, sud=45.0, ovest=7.0, nord=45.5, est=7.5)


def test_config_riserve_di_default_e_disattivabili(monkeypatch):
    monkeypatch.delenv("OVERPASS_RISERVE", raising=False)
    assert Config().overpass_urls == (OVERPASS_URL_DEFAULT, *OVERPASS_RISERVE_DEFAULT)

    monkeypatch.setenv("OVERPASS_RISERVE", "")
    assert Config().overpass_urls == (OVERPASS_URL_DEFAULT,)


def test_config_riserve_senza_duplicati_ne_principale():
    config = replace(Config(), overpass_riserve=(RISERVA_1, OVERPASS_URL_DEFAULT, RISERVA_1, ""))
    assert config.overpass_riserve == (RISERVA_1,)


async def test_principale_giu_risponde_la_riserva_senza_backoff(httpx2_mock: respx.Router, con_riserve, senza_attese):
    principale = httpx2_mock.post(PRINCIPALE).respond(504)
    riserva = httpx2_mock.post(RISERVA_1).respond(200, json=RELAZIONE)

    esito = await _cerca(con_riserve)

    assert [s.ref for s in esito] == ["1"]
    assert principale.call_count == 1
    assert riserva.call_count == 1
    assert senza_attese == [], "passare a un altro server non deve costare un backoff"
    assert con_riserve.metriche.istantanea().fonti["overpass"].failover == 1


async def test_timeout_del_principale_passa_alla_riserva(httpx2_mock: respx.Router, con_riserve, senza_attese):
    httpx2_mock.post(PRINCIPALE).mock(side_effect=httpx2.ReadTimeout("lento"))
    riserva = httpx2_mock.post(RISERVA_1).respond(200, json=RELAZIONE)

    assert len(await _cerca(con_riserve)) == 1
    assert riserva.call_count == 1


async def test_server_fallito_finisce_in_fondo_alla_fila(httpx2_mock: respx.Router, con_riserve, senza_attese):
    principale = httpx2_mock.post(PRINCIPALE).respond(429)
    riserva = httpx2_mock.post(RISERVA_1).respond(200, json=RELAZIONE)

    await _cerca(con_riserve)
    await overpass.cerca_sentieri(con_riserve, sud=46.0, ovest=8.0, nord=46.5, est=8.5)

    assert principale.call_count == 1, "la seconda query non deve ripagare il server appena fallito"
    assert riserva.call_count == 2


async def test_la_cache_vale_qualunque_server_abbia_risposto(httpx2_mock: respx.Router, con_riserve, senza_attese):
    httpx2_mock.post(PRINCIPALE).respond(503)
    riserva = httpx2_mock.post(RISERVA_1).respond(200, json=RELAZIONE)

    for _ in range(3):
        await _cerca(con_riserve)

    assert riserva.call_count == 1


async def test_errore_400_non_passa_alle_riserve(httpx2_mock: respx.Router, con_riserve, senza_attese):
    principale = httpx2_mock.post(PRINCIPALE).respond(400)

    with pytest.raises(FonteNonDisponibile):
        await _cerca(con_riserve)

    # Nessuna rotta per le riserve: se il codice ci provasse, respx fallirebbe.
    assert principale.call_count == 1


async def test_tutti_giu_ogni_server_provato_una_volta(httpx2_mock: respx.Router, con_riserve, senza_attese):
    rotte = [httpx2_mock.post(u).respond(504) for u in (PRINCIPALE, RISERVA_1, RISERVA_2)]

    with pytest.raises(FonteNonDisponibile):
        await _cerca(con_riserve)

    assert [r.call_count for r in rotte] == [1, 1, 1]
    assert senza_attese == []


async def test_retry_after_lungo_su_un_server_non_blocca_le_riserve(
    httpx2_mock: respx.Router, con_riserve, senza_attese
):
    httpx2_mock.post(PRINCIPALE).respond(429, headers={"Retry-After": "3600"})
    riserva = httpx2_mock.post(RISERVA_1).respond(200, json=RELAZIONE)

    assert len(await _cerca(con_riserve)) == 1
    assert riserva.call_count == 1


async def test_senza_riserve_il_comportamento_resta_quello_di_prima(httpx2_mock: respx.Router, risorse, senza_attese):
    principale = httpx2_mock.post(PRINCIPALE).mock(
        side_effect=[httpx.Response(504), httpx.Response(200, json=RELAZIONE)]
    )

    assert len(await _cerca(risorse)) == 1
    assert principale.call_count == 2
    assert len(senza_attese) == 1, "con un solo server l'errore si ripaga con un backoff"

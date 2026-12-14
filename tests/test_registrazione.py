import ast
import pathlib

import pytest
from mcp import Client
from mcp.server.mcpserver.exceptions import ToolError

from trekking_mcp.errors import ErroreSentieri, FonteNonDisponibile, NonTrovato, ParametriNonValidi
from trekking_mcp.server import crea_server
from trekking_mcp.tools.registrazione import gestisci_errori

TOOL_DIR = pathlib.Path(__file__).resolve().parent.parent / "src" / "trekking_mcp" / "tools"


@pytest.mark.parametrize(
    ("errore", "atteso"),
    [
        (FonteNonDisponibile("overpass", "HTTP 503"), "non e' al momento raggiungibile"),
        (NonTrovato("sentiero", "999"), "Nessun risultato"),
        (NonTrovato("zona", "X", alternative=["IT-21-AO-01"]), "IT-21-AO-01"),
        (ParametriNonValidi("raggio incoerente"), "raggio incoerente"),
    ],
)
async def test_un_errore_previsto_diventa_un_messaggio_leggibile(errore: ErroreSentieri, atteso: str):
    @gestisci_errori
    async def fallisce() -> None:
        raise errore

    with pytest.raises(ToolError) as sollevato:
        await fallisce()

    assert atteso in str(sollevato.value)
    assert sollevato.value.__cause__ is errore


async def test_un_errore_imprevisto_non_viene_mascherato():

    @gestisci_errori
    async def esplode() -> None:
        raise ZeroDivisionError("bug vero")

    with pytest.raises(ZeroDivisionError):
        await esplode()


async def test_il_valore_di_ritorno_passa_intatto():
    @gestisci_errori
    async def ok() -> str:
        return "valore"

    assert await ok() == "valore"


async def test_il_client_riceve_il_messaggio_non_il_traceback(monkeypatch, risorse):

    async def _giu(*args: object, **kwargs: object) -> None:
        raise FonteNonDisponibile("overpass", "HTTP 503")

    monkeypatch.setattr("trekking_mcp.tools.sentieri.overpass.cerca_sentieri_attorno", _giu)

    async with Client(crea_server(risorse=risorse)) as client:
        esito = await client.call_tool("cerca_sentieri", {"lat": 45.5, "lon": 7.5})

    assert esito.is_error, "l'errore deve arrivare come risultato is_error, non come crash"
    testo = "".join(c.text for c in esito.content if getattr(c, "text", None))
    assert "overpass" in testo
    assert "riprovare" in testo
    assert "Traceback" not in testo


async def test_una_zona_inesistente_suggerisce_quelle_valide(monkeypatch, risorse):

    async def _mancante(*args: object, **kwargs: object) -> None:
        raise NonTrovato("zona valanghe", "IT-99", alternative=["IT-21-AO-01", "IT-21-AO-02"])

    monkeypatch.setattr("trekking_mcp.tools.condizioni.caaml.leggi_bollettino", _mancante)

    async with Client(crea_server(risorse=risorse)) as client:
        esito = await client.call_tool("bollettino_valanghe", {"zona_id": "IT-99"})

    assert esito.is_error
    testo = "".join(c.text for c in esito.content if getattr(c, "text", None))
    assert "IT-21-AO-01" in testo


async def test_dettaglio_sentiero_assente_e_non_trovato(monkeypatch, risorse):

    async def _assente(*args: object, **kwargs: object) -> None:
        return None

    monkeypatch.setattr("trekking_mcp.tools.sentieri.overpass.leggi_sentiero", _assente)

    async with Client(crea_server(risorse=risorse)) as client:
        esito = await client.call_tool("dettaglio_sentiero", {"osm_relation_id": 999001})

    assert esito.is_error
    testo = "".join(c.text for c in esito.content if getattr(c, "text", None))
    assert "Nessun risultato" in testo
    assert "999001" in testo


async def test_resource_bollettino_usa_messaggio_utente(monkeypatch, risorse):

    async def _mancante(*args: object, **kwargs: object) -> None:
        raise NonTrovato("zona valanghe", "IT-99", alternative=["IT-21-AO-01"])

    monkeypatch.setattr("trekking_mcp.resources.caaml.leggi_bollettino", _mancante)

    async with Client(crea_server(risorse=risorse)) as client:
        with pytest.raises(Exception) as sollevato:
            await client.read_resource("bollettino://aineva/IT-99")

    testo = str(sollevato.value)
    assert "IT-21-AO-01" in testo
    assert "Valori validi" in testo
    assert "Nessun risultato" in testo


def _moduli_tool() -> list[pathlib.Path]:
    return [f for f in TOOL_DIR.glob("*.py") if f.name not in {"__init__.py", "registrazione.py"}]


def test_nessun_tool_si_registra_scavalcando_extended_tool():
    colpevoli = []
    for percorso in _moduli_tool():
        for nodo in ast.walk(ast.parse(percorso.read_text(encoding="utf-8"))):
            if not isinstance(nodo, ast.Call):
                continue
            fn = nodo.func
            if isinstance(fn, ast.Attribute) and fn.attr == "tool" and isinstance(fn.value, ast.Name):
                colpevoli.append(f"{percorso.name}:{nodo.lineno}")

    assert colpevoli == [], f"usa extended_tool() invece di mcp.tool() in: {', '.join(colpevoli)}"


async def test_ogni_tool_registrato_traduce_gli_errori():
    mcp = crea_server()
    nomi = [t.name for t in await mcp.list_tools()]

    assert nomi, "nessun tool registrato"
    for nome in nomi:
        fn = mcp._tool_manager.get_tool(nome).fn  # type: ignore[attr-defined]
        assert getattr(fn, "errori_tradotti", False), f"{nome}: registrato senza gestisci_errori"

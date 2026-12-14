import re
from pathlib import Path

import pytest

from trekking_mcp.server import crea_server

README = Path(__file__).resolve().parent.parent / "README.md"

TOOL_ATTESI = {
    "cerca_sentieri",
    "dettaglio_sentiero",
    "cerca_ricoveri",
    "sentieri_verso_localita",
    "zona_valanghe_da_coordinate",
    "cerca_localita",
    "profilo_altimetrico",
    "bollettino_valanghe",
    "meteo_quota",
    "valuta_gita",
    "esplora_zona",
}


@pytest.fixture
def mcp():
    return crea_server()


async def test_tool_registrati(mcp):
    nomi = {t.name for t in await mcp.list_tools()}
    assert nomi == TOOL_ATTESI


async def test_ogni_tool_ha_descrizione_e_output_schema(mcp):
    for t in await mcp.list_tools():
        assert t.description and len(t.description) > 40, f"{t.name}: descrizione assente o troppo scarna"
        assert t.output_schema is not None, f"{t.name}: manca outputSchema"


async def test_parametro_elicitato_non_e_nello_schema(mcp):
    valuta = next(t for t in await mcp.list_tools() if t.name == "valuta_gita")
    argomenti = set(valuta.input_schema.get("properties", {}))

    assert "profilo" not in argomenti
    assert "osm_relation_id" in argomenti


async def test_tool_marcati_read_only(mcp):
    for t in await mcp.list_tools():
        assert t.annotations is not None, f"{t.name}: annotations assenti"
        assert t.annotations.read_only_hint is True, f"{t.name}: non marcato readOnly"


async def test_resource_e_template(mcp):
    uri = {str(r.uri) for r in await mcp.list_resources()}
    template = {r.uri_template for r in await mcp.list_resource_templates()}

    assert "scala://pericolo-valanghe" in uri
    assert "scala://difficolta-escursionistica" in uri
    assert "metriche://fonti" in uri
    assert "bollettino://{provider}/{zona_id}" in template


async def test_valuta_gita_non_calcola_il_profilo_per_default(mcp):
    valuta = next(t for t in await mcp.list_tools() if t.name == "valuta_gita")
    con_profilo = valuta.input_schema["properties"]["con_profilo"]

    assert con_profilo["default"] is False


async def test_le_resource_statiche_sono_leggibili(mcp):
    for uri in ("scala://pericolo-valanghe", "scala://difficolta-escursionistica"):
        contenuti = list(await mcp.read_resource(uri))
        assert contenuti and len(contenuti[0].content) > 500


async def test_prompt_registrati(mcp):
    nomi = {p.name for p in await mcp.list_prompts()}
    assert nomi == {"prepara_gita", "spiega_bollettino"}


async def test_il_prompt_vieta_il_verdetto(mcp):
    risultato = await mcp.get_prompt("prepara_gita", {"sentiero": "103", "data": "2026-02-01"})
    testo = " ".join(str(m.content) for m in risultato.messages).lower()

    assert "verdetto" in testo
    assert "fonti" in testo


@pytest.mark.parametrize(
    ("zona_id", "uri"),
    [
        ("IT-21-AO-01", "bollettino://aineva/IT-21-AO-01"),
        ("CH-7121", "bollettino://slf/CH-7121"),
    ],
)
async def test_spiega_bollettino_deduce_il_provider_dalla_zona(mcp, zona_id, uri):
    risultato = await mcp.get_prompt("spiega_bollettino", {"zona_id": zona_id})
    testo = " ".join(str(m.content) for m in risultato.messages)
    assert uri in testo
    assert "bollettino://aineva/CH-" not in testo


async def test_le_istruzioni_dichiarano_le_fonti(mcp):
    assert mcp.instructions
    for atteso in ("OpenStreetMap", "AINEVA", "CAAML"):
        assert atteso in mcp.instructions


async def test_le_istruzioni_preferiscono_sentieri_verso_localita(mcp):
    assert "sentieri_verso_localita" in mcp.instructions


async def test_le_istruzioni_preferiscono_esplora_zona(mcp):
    assert "esplora_zona" in (mcp.instructions or "")


async def test_le_istruzioni_varieta_quota_senza_jargon_fasce(mcp):
    testo = (mcp.instructions or "").casefold()
    assert "fasce" not in testo
    assert "esplora_zona" in testo
    assert "quota" in testo
    # non confondere ambiente di quota con difficoltà
    assert "facile" in testo or "difficolta" in testo or "difficoltà" in testo
    # linguaggio verso utente
    assert "non disponibile" in testo or "non indicato" in testo


async def test_le_istruzioni_comunicano_raggio_esplora(mcp):
    testo = (mcp.instructions or "").casefold()
    assert "esplora_zona" in testo
    assert "20" in testo
    assert "raggio" in testo
    # obbligo di dire all'utente il range usato
    assert "raggio_km_usato" in testo or ("entro" in testo and "km" in testo)


async def test_le_istruzioni_spiegano_supabase_e_parallelismo(mcp):
    testo = (mcp.instructions or "").casefold()
    assert "supabase" in testo
    assert "fallback" in testo or "paralle" in testo


async def test_istruzioni_sconsigliano_filtro_operatore_cai(mcp):
    testo = (mcp.instructions or "").casefold()
    assert "operatore" in testo or "operator" in testo
    assert "cai" in testo


async def test_le_istruzioni_spiegano_i_campi_osm_incompleti(mcp):
    testo = (mcp.instructions or "").lower()
    assert "sconosciuta" in testo
    assert "lunghezza_km" in testo or "lunghezza" in testo


async def test_le_istruzioni_spiegano_metriche_precomputate(mcp):
    testo = (mcp.instructions or "").casefold()
    assert "dislivello" in testo
    assert "profilo_altimetrico" in (mcp.instructions or "")
    assert "non disponibile" in testo or "precomput" in testo


async def test_le_istruzioni_indirizzano_ai_tool_di_lookup(mcp):
    assert "zona_valanghe_da_coordinate" in mcp.instructions
    assert "cerca_localita" in mcp.instructions


async def test_istruzioni_valanghe_non_sempre(mcp):
    testo = (mcp.instructions or "").casefold()
    assert "includi_valanghe" in testo or "stagione" in testo
    assert "avvisi" in testo or "fallback" in testo or "riprova" in testo


async def test_cerca_sentieri_description_preferisce_compositi(mcp):
    tool = next(t for t in await mcp.list_tools() if t.name == "cerca_sentieri")
    testo = (tool.description or "").casefold()
    assert "esplora_zona" in testo
    assert "query overpass: non chiamare in parallelo" not in testo


async def test_cerca_sentieri_description_spiega_osm_incompleto(mcp):
    tool = next(t for t in await mcp.list_tools() if t.name == "cerca_sentieri")
    testo = (tool.description or "").lower()
    assert "sconosciuta" in testo
    assert "lunghezza" in testo
    assert "precomput" in testo or "cache" in testo


async def test_prepara_gita_preferisce_sentieri_verso_localita(mcp):
    risultato = await mcp.get_prompt("prepara_gita", {"sentiero": "103", "data": "2026-02-01"})
    testo = " ".join(str(m.content) for m in risultato.messages)
    assert "sentieri_verso_localita" in testo


async def test_dettaglio_sentiero_description_sconsiglia_ridondanza(mcp):
    dettaglio = next(t for t in await mcp.list_tools() if t.name == "dettaglio_sentiero")
    testo = (dettaglio.description or "").lower()
    assert "cerca_sentieri" in testo
    assert "necessario" in testo or "solo se" in testo


async def test_cerca_localita_espone_raggio_km_non_scelta_geocode(mcp):
    tool = next(t for t in await mcp.list_tools() if t.name == "cerca_localita")
    props = tool.input_schema.get("properties", {})
    assert "raggio_km" in props
    assert "azione" not in props
    assert "nuovo_raggio_km" not in props


async def test_sentieri_verso_localita_espone_raggio_geocode_km(mcp):
    tool = next(t for t in await mcp.list_tools() if t.name == "sentieri_verso_localita")
    props = tool.input_schema.get("properties", {})
    assert "raggio_geocode_km" in props
    assert "raggio_km" in props
    assert "azione" not in props
    assert "nuovo_raggio_km" not in props


def test_il_readme_documenta_tutti_i_tool():
    documentati = set(re.findall(r"^\| `([a-z_]+)` \|", README.read_text(encoding="utf-8"), re.MULTILINE))
    registrati = TOOL_ATTESI

    assert documentati == registrati, (
        f"non documentati: {sorted(registrati - documentati)}; "
        f"documentati ma inesistenti: {sorted(documentati - registrati)}"
    )


# --- identita' del server ----------------------------------------------------


async def test_il_server_si_presenta_con_sito_e_icona(mcp):
    """`website_url` e `icons` sono come un client sceglie e mostra un server."""
    assert str(mcp.website_url) == "https://github.com/19Alma98/trekking_mcp"

    icone = mcp.icons or []
    assert len(icone) == 1
    assert icone[0].mime_type == "image/svg+xml"


def test_l_icona_e_autoconsistente():
    """Data URI, non un link: niente hosting da tenere in piedi, funziona offline."""
    from trekking_mcp.server import ICONA

    assert ICONA.src.startswith("data:image/svg+xml,")
    # Il tetto e' arbitrario ma serve: un'icona non deve diventare un payload.
    assert len(ICONA.src) < 2048, "icona troppo pesante per un data URI inline"

from __future__ import annotations

import logging
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager

from mcp.server.mcpserver import MCPServer, RequestStateSecurity
from mcp_types import Icon
from starlette.requests import Request
from starlette.responses import JSONResponse

from trekking_mcp import __version__, completamenti, prompts, resources
from trekking_mcp.cache import CACHE_HINTS, FreschezzaPerResource
from trekking_mcp.config import Config
from trekking_mcp.constants import SITO
from trekking_mcp.rate_limit import RateLimitInbound
from trekking_mcp.risorse import Risorse
from trekking_mcp.tools import condizioni, esplora, gita, luoghi, sentieri

log = logging.getLogger(__name__)

ICONA = Icon(
    src=(
        "data:image/svg+xml,%3Csvg%20xmlns%3D%22http%3A%2F%2Fwww.w3.org%2F2000%2Fsvg%22%20viewBox%3D%220%200%2024%2024%22%20fill%3D%22none%22%20stroke%3D%22currentColor%22%20stroke-width%3D%222%22%20stroke-linecap%3D%22round%22%20stroke-linejoin%3D%22round%22%3E%3Cpath%20d%3D%22M3%2020h18L14%206l-3.5%207L8%2010z%22%2F%3E%3Cpath%20d%3D%22m12.2%2010.6%201.8-1.2%201.6%201%22%2F%3E%3C%2Fsvg%3E"
    ),
    mime_type="image/svg+xml",
    sizes=["any"],
)

ISTRUZIONI = """Server per l'escursionismo sul territorio italiano.

Fonti: sentieri e ricoveri da OpenStreetMap (relation route=hiking, numerazione
CAI mappata dalla community), bollettini valanghe in CAAML v6 da AINEVA e SLF,
meteo e modello di elevazione da Open-Meteo, perimetri delle zone valanghe
dal progetto EAWS Regions, geocoding da Nominatim.

Regole d'uso:
- I dati valanghivi provengono da documenti ufficiali di sicurezza. Riportali,
  non interpretarli, e rimanda sempre alla fonte.
- Non emettere verdetti sulla fattibilita' di un'uscita. Fornisci i fatti.
- Per una zona valanghe usa `zona_valanghe_da_coordinate` invece di indovinare
  l'identificativo; per un toponimo isolato usa `cerca_localita`.
- Esplorazione di una zona / "trekking vicino a X" / "una cima qui": preferisci
  `esplora_zona` in una sola chiamata. Evita catene di cerca_localita +
  cerca_sentieri + piu sentieri_verso_localita in esplorazione.
- Se l'utente non vincola difficolta' o quota: usa `esplora_zona` e proponi
  varieta' di ambienti usando le quote nei risultati (`cime[].quota_m`, quote
  sentiero se presenti): un'idea piu' bassa e una piu' alta solo se presenti.
  Non dire che un ambito di quota e' "vuoto". Le quote descrivono l'ambiente,
  NON la difficolta' escursionistica: non chiamarle facile/medio/difficile.
  Per la difficolta' usa `difficolta_cai` / `sac_scale` / dislivello quando
  presenti; se mancano, dillo all'utente ("non indicato su OSM" / "non
  disponibile").
- `esplora_zona` usa di default un raggio di 20 km (max 50). Dopo la chiamata,
  comunica sempre all'utente il range usato (`raggio_km_usato`) e il centro
  (nome o coordinate di `centro`), es. "cerco entro 20 km da Biella". Se
  l'utente vuole solo zona locale/urbana, richiama con `raggio_km` piu' basso
  (es. 10-15). Se vuole un'area piu' ampia o solo quote alte, alza `raggio_km`
  oppure usa `quota_minima_m` / privilegia le cime con quota piu' alta nei
  risultati.
- Destinazione nominata ("verso il Mucrone"): preferisci `sentieri_verso_localita`
  (con coordinate di partenza in vicino_a_* se le hai). Poi eventualmente
  `valuta_gita` o `profilo_altimetrico` sul ref scelto; `profilo_altimetrico`
  preferisce il profilo gia' in cache Supabase se presente.
- Nelle liste (`esplora_zona`, `cerca_sentieri`, `sentieri_verso_localita`) i
  sentieri possono includere `lunghezza_km`, dislivello e quote precomputati
  quando disponibili; altrimenti i campi restano null. All'utente presenta i
  null come "non disponibile", senza parlare di cache o Overpass. Per confronti
  di impegno in salita usa `dislivello_salita_m` (indipendente dal verso OSM),
  non solo `dislivello_positivo_m`.
- Fonti OSM: se configurato, il server usa un database Supabase e Overpass resta
  solo come fallback. Non trattare Overpass come fonte primaria.
- Parallelismo: con Supabase tipicamente puoi parallelizzare letture OSM. Se una
  risposta riporta avvisi di degradazione o fallback, serializza e preferisci i
  compositi. Meteo, zona valanghe e bollettino si possono parallelizzare con OSM.
- La copertura OSM non e' uniforme: l'assenza di un sentiero non significa che
  non esista; difficolta' `sconosciuta` e `lunghezza_km` null (o dislivello
  assente) non significano facile, corto o piano — dati mancanti, non valori
  rassicuranti.
- Non filtrare con operatore=CAI di default: su OSM molti sentieri CAI non hanno
  il tag operator; un filtro vuoto non significa che non esistano. Usalo solo se
  l'utente chiede esplicitamente un ente.
- `valuta_gita` non richiede sempre il bollettino valanghe: in estate (giu-set) o
  fuori copertura EAWS lo salta, salvo includi_valanghe=true o zona_valanghe
  esplicita. Non inventare zone.
- Se un composito (`esplora_zona`, `sentieri_verso_localita`) restituisce avvisi e
  liste vuote, la localita'/centro e' comunque valido: riprova piu' tardi; il
  server gestisce gia' il fallback delle fonti.
"""


def crea_server(config: Config | None = None, *, risorse: Risorse | None = None) -> MCPServer[Risorse]:
    """Costruisce il server con le sue dipendenze.

    Le `Risorse` si creano qui e si passano a ogni `registra()`: e' l'unico
    punto in cui il grafo delle dipendenze e' visibile.
    """
    if risorse is None:
        risorse = Risorse.crea(config)
    stato = RequestStateSecurity(keys=list(risorse.config.state_keys)) if risorse.config.state_keys else None

    @asynccontextmanager
    async def lifespan(_: MCPServer[Risorse]) -> AsyncIterator[Risorse]:
        """Apre e chiude il pool HTTP; un solo pool per server."""
        await risorse.avvia()
        log.info("trekking-mcp avviato")
        try:
            yield risorse
        finally:
            await risorse.chiudi()
            log.info("fonti esterne: %s", risorse.metriche.riga_di_log())
            log.info("trekking-mcp chiuso")

    mcp: MCPServer[Risorse] = MCPServer(
        name="trekking-mcp",
        title="Sentieri e condizioni di montagna",
        version=__version__,
        instructions=ISTRUZIONI,
        website_url=SITO,
        icons=[ICONA],
        lifespan=lifespan,
        # Gli elenchi sono statici per tutta la vita del processo; le resource
        # hanno freschezze diverse fra loro e le distingue il middleware.
        # Vedi cache.py.
        cache_hints=CACHE_HINTS,
        request_state_security=stato,
        middleware=[
            RateLimitInbound(risorse.config, risorse.metriche),
            FreschezzaPerResource(risorse.config),
        ],
    )

    esplora.registra(mcp, risorse)
    sentieri.registra(mcp, risorse)
    luoghi.registra(mcp, risorse)
    condizioni.registra(mcp, risorse)
    gita.registra(mcp, risorse)
    resources.registra(mcp, risorse)
    prompts.registra(mcp)
    completamenti.registra(mcp, risorse)

    @mcp.custom_route("/health", methods=["GET"])  # type: ignore[untyped-decorator]
    async def health(_request: Request) -> JSONResponse:
        return JSONResponse({"status": "ok", "version": __version__})

    return mcp

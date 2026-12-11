"""Adapter per il database Supabase con l'estratto OSM italiano.

Il database (schema, funzioni RPC e caricamento notturno in `supabase/` e
`scripts/carica_osm.py`) contiene gli stessi dati che il server chiede a
Overpass, filtrati da un estratto Geofabrik. Le funzioni RPC rispondono con la
forma di Overpass (`{"elements": [...]}`), quindi a valle non cambia nulla: si
riusano `sentiero_da_relation`, `ricovero_da_element`, `polilinea`.

Supabase e' la via veloce, Overpass resta la fonte di riserva. Ogni errore
(timeout, progetto in pausa, schema non ancora caricato, risposta strana) fa
restituire `None` al chiamante, che passa a Overpass; e per qualche minuto
Supabase viene saltato del tutto, cosi' un progetto in pausa non costa un
timeout a ogni chiamata.

Dati (c) contributori OpenStreetMap, licenza ODbL.
"""

from __future__ import annotations

import logging
import time
from collections.abc import Mapping
from typing import Any, cast

from trekking_mcp.config import Config
from trekking_mcp.constants import SUPABASE_SOSPENSIONE_S
from trekking_mcp.errors import FonteNonDisponibile
from trekking_mcp.payloads import OverpassResponse
from trekking_mcp.sources.http import ClientHttp

log = logging.getLogger(__name__)

FONTE = "supabase"


class Supabase:
    """Client delle funzioni RPC `osm_*`, con sospensione dopo un errore."""

    def __init__(self, config: Config, http: ClientHttp) -> None:
        self._config = config
        self._http = http
        self._sospeso_fino = 0.0

    @property
    def disponibile(self) -> bool:
        return time.monotonic() >= self._sospeso_fino

    def sospendi(self, secondi: float = SUPABASE_SOSPENSIONE_S) -> None:
        self._sospeso_fino = time.monotonic() + secondi

    async def rpc(self, funzione: str, argomenti: Mapping[str, Any]) -> OverpassResponse | None:
        """Chiama `public.<funzione>`; `None` se Supabase non e' utilizzabile ora."""
        if not self.disponibile:
            return None
        try:
            dati = await self._http.json(
                "POST",
                f"{self._config.supabase_url}/rest/v1/rpc/{funzione}",
                fonte=FONTE,
                ttl_s=self._config.ttl_overpass_s,
                max_retry=1,
                timeout=self._config.supabase_timeout_s,
                # Le chiavi publishable vanno solo in `apikey`: in Authorization
                # il gateway le rifiuterebbe come JWT non valido. Le anon legacy
                # funzionano allo stesso modo.
                headers={"apikey": self._config.supabase_chiave},
                json=dict(argomenti),
            )
        except FonteNonDisponibile as exc:
            log.warning("supabase non disponibile (%s): uso Overpass per %.0fs", exc, SUPABASE_SOSPENSIONE_S)
            self.sospendi()
            return None

        if not isinstance(dati, dict) or not isinstance(dati.get("elements"), list):
            log.warning("supabase: risposta inattesa da %s, uso Overpass", funzione)
            self.sospendi()
            return None
        return cast(OverpassResponse, dati)

    async def rpc_json(self, funzione: str, argomenti: Mapping[str, Any]) -> Any | None:
        """RPC che restituisce un oggetto JSON arbitrario (non solo Overpass elements)."""
        if not self.disponibile:
            return None
        try:
            dati = await self._http.json(
                "POST",
                f"{self._config.supabase_url}/rest/v1/rpc/{funzione}",
                fonte=FONTE,
                ttl_s=self._config.ttl_overpass_s,
                max_retry=1,
                timeout=self._config.supabase_timeout_s,
                headers={"apikey": self._config.supabase_chiave},
                json=dict(argomenti),
            )
        except FonteNonDisponibile as exc:
            log.warning("supabase non disponibile (%s): salto %s", exc, funzione)
            self.sospendi()
            return None
        return dati

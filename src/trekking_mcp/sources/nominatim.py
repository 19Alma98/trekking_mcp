"""Ricerca per toponimo (geocoding) via Nominatim."""

from __future__ import annotations

import asyncio
import logging
import time
from typing import TYPE_CHECKING, cast

from trekking_mcp.constants import LINGUA_DEFAULT, RIQUADRO_ITALIA
from trekking_mcp.constants import TIPI_UTILI_NOMINATIM as TIPI_UTILI
from trekking_mcp.geo import distanza_km, riquadro_intorno
from trekking_mcp.models import Coord, Localita
from trekking_mcp.payloads import NominatimExtratags, NominatimResult

if TYPE_CHECKING:
    from trekking_mcp.risorse import Risorse

log = logging.getLogger(__name__)


class Limitatore:
    """Garantisce un intervallo minimo fra richieste consecutive.

    Si usa anche come context manager asincrono (`guardia` di `ClientHttp.json`):
    cosi' l'intervallo si paga solo per le richieste che escono davvero in
    rete, non per le risposte servite dalla cache.
    """

    def __init__(self, intervallo_s: float) -> None:
        self._intervallo = intervallo_s
        self._ultima = 0.0
        self._lock = asyncio.Lock()

    async def attendi(self) -> None:
        async with self._lock:
            trascorso = time.monotonic() - self._ultima
            if trascorso < self._intervallo:
                await asyncio.sleep(self._intervallo - trascorso)
            self._ultima = time.monotonic()

    async def __aenter__(self) -> None:
        await self.attendi()

    async def __aexit__(self, *_: object) -> None:
        return None


def _quota(extratags: NominatimExtratags | None) -> int | None:
    if not extratags:
        return None
    for chiave in ("ele", "ele:m"):
        if valore := extratags.get(chiave):
            try:
                return int(float(str(valore).replace("m", "").strip()))
            except ValueError:
                continue
    return None


def _viewbox(lat: float, lon: float, raggio_km: float) -> str:
    """Nominatim: left,top,right,bottom = ovest,nord,est,sud."""
    sud, ovest, nord, est = riquadro_intorno(lat, lon, raggio_km)
    return f"{ovest},{nord},{est},{sud}"


async def cerca(
    risorse: Risorse,
    nome: str,
    *,
    limite: int = 5,
    solo_montagna: bool = True,
    lat: float | None = None,
    lon: float | None = None,
    raggio_km: float = 30,
) -> list[Localita]:
    """Cerca un toponimo e restituisce i candidati piu' plausibili."""
    contestuale = lat is not None and lon is not None
    if contestuale:
        viewbox = _viewbox(cast(float, lat), cast(float, lon), raggio_km)
        bounded = 1
    else:
        ovest, sud, est, nord = RIQUADRO_ITALIA
        viewbox = f"{ovest},{nord},{est},{sud}"
        bounded = 0

    grezzo = await risorse.http.json(
        "GET",
        risorse.config.nominatim_url,
        fonte="nominatim",
        ttl_s=risorse.config.ttl_nominatim_s,
        guardia=risorse.nominatim,
        params={
            "q": nome,
            "format": "jsonv2",
            "limit": max(limite * 3, 10),
            "extratags": 1,
            "countrycodes": "it,ch,fr,at,si",
            "viewbox": viewbox,
            "bounded": bounded,
            "accept-language": LINGUA_DEFAULT,
        },
    )
    voci = cast(list[NominatimResult], grezzo) if isinstance(grezzo, list) else []

    def _filtra(*, solo_montagna_eff: bool) -> list[Localita]:
        risultati: list[Localita] = []
        for voce in voci:
            tipo = voce.get("type")
            if solo_montagna_eff and tipo not in TIPI_UTILI:
                continue
            try:
                coord = Coord(lat=float(voce["lat"]), lon=float(voce["lon"]))
            except (KeyError, ValueError):
                continue
            osm_tipo, osm_id = voce.get("osm_type"), voce.get("osm_id")
            loc = Localita(
                nome=voce.get("display_name") or nome,
                tipo=tipo,
                coord=coord,
                quota_m=_quota(voce.get("extratags")),
                osm_url=(f"https://www.openstreetmap.org/{osm_tipo}/{osm_id}" if osm_tipo and osm_id else None),
            )
            if contestuale:
                assert lat is not None and lon is not None
                if distanza_km(lat, lon, loc.coord.lat, loc.coord.lon) > raggio_km:
                    continue
            risultati.append(loc)
        if contestuale:
            assert lat is not None and lon is not None
            risultati.sort(key=lambda loc: distanza_km(lat, lon, loc.coord.lat, loc.coord.lon))
        return risultati[:limite]

    # Il ripiego senza filtro sui tipi riusa la stessa risposta: la richiesta
    # sarebbe identica, e rifarla costava un secondo di rate limit per nulla.
    risultati = _filtra(solo_montagna_eff=solo_montagna)
    if not risultati and solo_montagna:
        risultati = _filtra(solo_montagna_eff=False)
    return risultati

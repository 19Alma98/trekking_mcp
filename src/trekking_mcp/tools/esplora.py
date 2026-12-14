from __future__ import annotations

import asyncio
from typing import Annotated

from mcp.server.mcpserver import MCPServer
from pydantic import Field

from trekking_mcp.errors import FonteNonDisponibile, NonTrovato, ParametriNonValidi, esigi_coppia_coord
from trekking_mcp.geo import riquadro_intorno
from trekking_mcp.models import Coord, EsploraZona, Localita, Ricovero, Sentiero
from trekking_mcp.risorse import Risorse
from trekking_mcp.sources import nominatim, overpass
from trekking_mcp.sources.fasce_quota import (
    seleziona_cime_per_fasce,
    seleziona_sentieri_per_fasce,
    unisci_fasce_cime_sentieri,
)
from trekking_mcp.sources.luoghi_simili import localita_da_elemento, query_luoghi_bbox
from trekking_mcp.tools.registrazione import extended_tool

RAGGIO_KM_DEFAULT = 40.0


async def esegui_esplora_zona(
    risorse: Risorse,
    *,
    lat: float | None = None,
    lon: float | None = None,
    nome: str | None = None,
    raggio_km: float = RAGGIO_KM_DEFAULT,
    limite_cime: int = 10,
    limite_sentieri: int = 20,
    includi_ricoveri: bool = True,
    quota_minima_m: int | None = None,
) -> EsploraZona:
    esigi_coppia_coord(lat, lon)
    nome_pulito = nome.strip() if nome else None
    if lat is None and not nome_pulito:
        raise ParametriNonValidi("servono lat/lon oppure nome")

    if nome_pulito:
        candidati = await nominatim.cerca(risorse, nome_pulito, limite=1, lat=lat, lon=lon)
        if not candidati:
            raise NonTrovato("localita'", nome_pulito)
        centro = candidati[0]
    else:
        assert lat is not None and lon is not None
        centro = Localita(
            nome=f"{lat:.5f}, {lon:.5f}",
            tipo=None,
            coord=Coord(lat=lat, lon=lon),
        )

    clat, clon = centro.coord.lat, centro.coord.lon
    sud, ovest, nord, est = riquadro_intorno(clat, clon, raggio_km)

    async def gamba_cime() -> tuple[list[Localita], str | None]:
        try:
            dati = await overpass.da_supabase_o_overpass(
                risorse,
                "osm_luoghi_nel_riquadro",
                {
                    "sud": sud,
                    "ovest": ovest,
                    "nord": nord,
                    "est": est,
                    "limite": 500,
                },
                query_luoghi_bbox(risorse.config, sud, ovest, nord, est),
            )
        except FonteNonDisponibile as exc:
            return [], exc.messaggio_utente()
        grezzi: list[Localita] = []
        for el in dati.get("elements", []):
            loc = localita_da_elemento(el)
            if loc is not None:
                grezzi.append(loc)
        return grezzi, None

    async def gamba_sentieri() -> tuple[list[Sentiero], str | None]:
        try:
            grezzi = await overpass.cerca_sentieri(risorse, sud=sud, ovest=ovest, nord=nord, est=est)
        except FonteNonDisponibile as exc:
            return [], exc.messaggio_utente()
        return grezzi, None

    async def gamba_ricoveri() -> tuple[list[Ricovero], str | None]:
        if not includi_ricoveri:
            return [], None
        try:
            return await overpass.cerca_ricoveri(risorse, lat=clat, lon=clon, raggio_m=int(raggio_km * 1000)), None
        except FonteNonDisponibile as exc:
            return [], exc.messaggio_utente()

    (grezzi_cime, a1), (grezzi_sentieri, a2), (ricoveri, a3) = await asyncio.gather(
        gamba_cime(), gamba_sentieri(), gamba_ricoveri()
    )
    avvisi = [a for a in (a1, a2, a3) if a]

    fasce_cime, cime, quotate = seleziona_cime_per_fasce(
        grezzi_cime,
        lat=clat,
        lon=clon,
        raggio_km=raggio_km,
        limite=limite_cime,
        quota_minima_m=quota_minima_m,
    )
    fasce_sentieri, sentieri = seleziona_sentieri_per_fasce(
        grezzi_sentieri,
        cime=quotate,
        lat=clat,
        lon=clon,
        limite=limite_sentieri,
    )
    fasce = unisci_fasce_cime_sentieri(fasce_cime, fasce_sentieri)

    return EsploraZona(
        centro=centro,
        raggio_km_usato=raggio_km,
        cime=cime,
        sentieri=sentieri,
        ricoveri=ricoveri,
        fasce=fasce,
        avvisi=avvisi,
    )


def registra(mcp: MCPServer, risorse: Risorse) -> None:
    @extended_tool(
        mcp,
        name="esplora_zona",
        title="Esplora cime e sentieri intorno a un punto",
        description=(
            "Punto di ingresso per esplorare una zona (cime, sentieri, rifugi) intorno a "
            "coordinate o a un toponimo, in una sola chiamata. Preferisci questo a catene di "
            "cerca_localita + cerca_sentieri + sentieri_verso_localita quando l'utente chiede "
            "un trekking vicino a un posto o una cima generica nella zona. "
            "Restituisce anche `fasce` per ambiente di quota (collina / media montagna / "
            "alta montagna / alta quota): non e' difficolta' CAI/SAC. "
            "Default `raggio_km` 40 (max 50); per restare su citta'/collina passa un raggio "
            "piu' basso (es. 10-15). Non calcola il profilo a runtime ne' il meteo: espone "
            "aggregati gia' in cache (lunghezza, dislivello, quote) quando disponibili; "
            'per filtri tipo ">= 700 m di salita" preferisci `dislivello_salita_m`. '
            "Dopo aver scelto un ref usa profilo_altimetrico (cache-first) o valuta_gita. "
            "`lunghezza_km` e dislivello null restano possibili (cache incompleta o solo "
            "Overpass); non interpretarli come corto o piano. `difficolta_cai=sconosciuta` "
            "indica tag assente, non facilita'."
        ),
    )
    async def esplora_zona(
        lat: Annotated[
            float | None,
            Field(description="Latitudine del centro (con lon)", ge=-90, le=90),
        ] = None,
        lon: Annotated[
            float | None,
            Field(description="Longitudine del centro (con lat)", ge=-180, le=180),
        ] = None,
        nome: Annotated[
            str | None,
            Field(description="Toponimo della zona, es. 'Biella'", min_length=2),
        ] = None,
        raggio_km: Annotated[
            float,
            Field(
                description=(
                    "Raggio massimo di ricerca in km (default 40, max 50). "
                    "Per restringere a zona urbana/collinare passa un valore piu' basso (es. 10-15)."
                ),
                gt=0,
                le=50,
            ),
        ] = RAGGIO_KM_DEFAULT,
        limite_cime: Annotated[
            int,
            Field(description="Numero massimo di cime nel risultato", ge=1, le=50),
        ] = 10,
        limite_sentieri: Annotated[
            int,
            Field(description="Numero massimo di sentieri nel risultato", ge=1, le=100),
        ] = 20,
        includi_ricoveri: Annotated[
            bool,
            Field(description="Includi rifugi, bivacchi e ripari nella zona"),
        ] = True,
        quota_minima_m: Annotated[
            int | None,
            Field(description="Filtra cime sotto questa quota", ge=0, le=5000),
        ] = None,
    ) -> EsploraZona:
        return await esegui_esplora_zona(
            risorse,
            lat=lat,
            lon=lon,
            nome=nome,
            raggio_km=raggio_km,
            limite_cime=limite_cime,
            limite_sentieri=limite_sentieri,
            includi_ricoveri=includi_ricoveri,
            quota_minima_m=quota_minima_m,
        )

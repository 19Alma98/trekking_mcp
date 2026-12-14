from __future__ import annotations

import logging
from typing import Annotated

from mcp.server.mcpserver import MCPServer
from mcp.server.mcpserver.context import Context
from pydantic import Field

from trekking_mcp.errors import FonteNonDisponibile, NonTrovato, ParametriNonValidi, esigi_coppia_coord
from trekking_mcp.geo import distanza_km
from trekking_mcp.models import Coord, DifficoltaCAI, Ricovero, SentieriVersoLocalita, Sentiero
from trekking_mcp.risorse import Risorse
from trekking_mcp.sources import nominatim, overpass
from trekking_mcp.sources.fasce_quota import con_distanza
from trekking_mcp.sources.rilevanza import ordina_per_rilevanza
from trekking_mcp.tools.geocode_risolvi import risolvi_localita
from trekking_mcp.tools.registrazione import extended_tool
from trekking_mcp.toponimi import testo_da_toponimo

log = logging.getLogger(__name__)


RAGGIO_PASSAGGIO_M_DEFAULT = 500
# Sotto questo numero di sentieri che passano dalla meta si allarga a `raggio_km`
# (meta geocodificata al centro di un paese, toponimo areale, mappatura rada).
MINIMO_SENTIERI_PASSANTI = 3


async def esegui_sentieri_verso_localita(
    risorse: Risorse,
    *,
    nome: str,
    ctx: Context | None = None,
    vicino_a_lat: float | None = None,
    vicino_a_lon: float | None = None,
    raggio_km: float = 5,
    raggio_geocode_km: float = 30,
    raggio_passaggio_m: int = RAGGIO_PASSAGGIO_M_DEFAULT,
    limite: int = 15,
    includi_ricoveri: bool = True,
) -> SentieriVersoLocalita:
    """Sentieri che PASSANO dalla localita', ordinati per rilevanza.

    Il toponimo non filtra piu': un sentiero che sale al Mucrone puo' chiamarsi
    "GTA: Oropa - Rifugio Coda". Il nome conta solo come bonus nell'ordinamento.
    """
    esigi_coppia_coord(vicino_a_lat, vicino_a_lon, nome_lat="vicino_a_lat", nome_lon="vicino_a_lon")
    if vicino_a_lat is not None and vicino_a_lon is not None:
        if ctx is None:
            raise ParametriNonValidi("ctx e' obbligatorio quando vicino_a_lat/lon sono impostati")
        candidati = await risolvi_localita(
            risorse,
            ctx,
            nome,
            lat=vicino_a_lat,
            lon=vicino_a_lon,
            raggio_km=raggio_geocode_km,
            limite=1,
        )
    else:
        candidati = await nominatim.cerca(risorse, nome, limite=1, lat=vicino_a_lat, lon=vicino_a_lon)
    if not candidati:
        raise NonTrovato("localita'", nome)
    localita = candidati[0]
    lat, lon = localita.coord.lat, localita.coord.lon
    partenza = (
        Coord(lat=vicino_a_lat, lon=vicino_a_lon) if vicino_a_lat is not None and vicino_a_lon is not None else None
    )
    raggio_largo_m = int(raggio_km * 1000)
    raggio_stretto_m = min(raggio_passaggio_m, raggio_largo_m)
    ricoveri: list[Ricovero] = []
    try:
        if includi_ricoveri:
            grezzi, ricoveri = await overpass.cerca_sentieri_attorno_e_ricoveri(
                risorse,
                lat=lat,
                lon=lon,
                raggio_sentieri_m=raggio_stretto_m,
                raggio_ricoveri_m=raggio_largo_m,
                partenza=partenza,
            )
        else:
            grezzi = await overpass.cerca_sentieri_attorno(
                risorse, lat=lat, lon=lon, raggio_m=raggio_stretto_m, partenza=partenza
            )
        if len(grezzi) < MINIMO_SENTIERI_PASSANTI and raggio_largo_m > raggio_stretto_m:
            larghi = await overpass.cerca_sentieri_attorno(
                risorse, lat=lat, lon=lon, raggio_m=raggio_largo_m, partenza=partenza
            )
            gia = {s.osm_relation_id for s in grezzi}
            grezzi = grezzi + [s for s in larghi if s.osm_relation_id not in gia]
    except FonteNonDisponibile as exc:
        return SentieriVersoLocalita(
            localita=localita,
            sentieri=[],
            ricoveri=[],
            avvisi=[exc.messaggio_utente()],
        )
    sentieri = ordina_sentieri(
        grezzi, lat=lat, lon=lon, limite=limite, testo=testo_da_toponimo(nome), partenza=partenza
    )
    return SentieriVersoLocalita(localita=localita, sentieri=sentieri, ricoveri=ricoveri, avvisi=[])


def ordina_sentieri(
    risultati: list[Sentiero],
    *,
    lat: float,
    lon: float,
    limite: int,
    testo: str | None = None,
    partenza: Coord | None = None,
) -> list[Sentiero]:
    """Completa le distanze mancanti (dal centroide) e ordina per rilevanza.

    Le distanze dal tracciato, se la fonte le ha date (Supabase), restano quelle.
    """
    arricchiti = con_distanza(risultati, lat=lat, lon=lon)
    if partenza is not None:
        arricchiti = [
            s.model_copy(
                update={
                    "distanza_partenza_km": round(
                        distanza_km(partenza.lat, partenza.lon, s.centro.lat, s.centro.lon), 1
                    )
                }
            )
            if s.distanza_partenza_km is None and s.centro is not None
            else s
            for s in arricchiti
        ]
    return ordina_per_rilevanza(arricchiti, testo=testo)[:limite]


def registra(mcp: MCPServer, risorse: Risorse) -> None:
    @extended_tool(
        mcp,
        name="cerca_sentieri",
        title="Cerca sentieri escursionistici",
        description=(
            "Cerca sentieri escursionistici il cui tracciato passa entro un raggio da un punto. "
            "Default raggio 5 km (alzabile fino a 50). Risultati ordinati per rilevanza "
            "(itinerari nazionali/regionali e numerati prima, poi vicinanza): `distanza_km` "
            "e' la distanza minima del tracciato dal punto. "
            "`testo` filtra name/from/to/description: e' restrittivo (molti sentieri non "
            "nominano la meta), per una destinazione usa sentieri_verso_localita. "
            "Il numero del sentiero va in `ref` (es. '103'). "
            "Fonte: relation OSM route=hiking. "
            "`lunghezza_km`, dislivello e quote possono essere precomputati da cache Supabase; "
            'per filtri tipo ">= 700 m di salita" preferisci `dislivello_salita_m`. '
            "`null` resta possibile (cache incompleta o solo Overpass). "
            "`difficolta_cai=sconosciuta` e `lunghezza_km` null non significano facile o corto. "
            "In esplorazione di una zona preferisci esplora_zona; per una destinazione "
            "per nome preferisci sentieri_verso_localita."
        ),
    )
    async def cerca_sentieri(
        lat: Annotated[float, Field(description="Latitudine del centro ricerca", ge=-90, le=90)],
        lon: Annotated[float, Field(description="Longitudine del centro ricerca", ge=-180, le=180)],
        raggio_km: Annotated[float, Field(description="Raggio di ricerca in km (default 5, max 50)", gt=0, le=50)] = 5,
        ref: Annotated[str | None, Field(description="Numero esatto del sentiero, es. '103'")] = None,
        operatore: Annotated[
            str | None,
            Field(
                description=(
                    "Filtro sull'ente (tag OSM operator), es. 'CAI'. "
                    "Molti sentieri CAI non hanno il tag: se 0 risultati, ritenta senza operatore."
                )
            ),
        ] = None,
        testo: Annotated[
            str | None,
            Field(description="Filtro testuale su name/from/to/description, es. 'Mucrone'"),
        ] = None,
        difficolta_max: Annotated[
            DifficoltaCAI | None, Field(description="Scarta i sentieri piu' difficili di questo grado")
        ] = None,
        limite: Annotated[int, Field(description="Numero massimo di risultati", ge=1, le=100)] = 25,
    ) -> list[Sentiero]:
        log.info("sentieri entro %skm da %.4f,%.4f", raggio_km, lat, lon)

        risultati = await overpass.cerca_sentieri_attorno(
            risorse, lat=lat, lon=lon, raggio_m=int(raggio_km * 1000), ref=ref, operatore=operatore, testo=testo
        )

        if difficolta_max is not None:
            ordine = [DifficoltaCAI.T, DifficoltaCAI.E, DifficoltaCAI.EE, DifficoltaCAI.EEA]
            if difficolta_max in ordine:
                soglia = ordine.index(difficolta_max)
                risultati = [
                    s
                    for s in risultati
                    if s.difficolta_cai == DifficoltaCAI.SCONOSCIUTA
                    or (s.difficolta_cai in ordine and ordine.index(s.difficolta_cai) <= soglia)
                ]

        return ordina_sentieri(risultati, lat=lat, lon=lon, limite=limite, testo=testo)

    @extended_tool(
        mcp,
        name="dettaglio_sentiero",
        title="Dettaglio di un sentiero",
        description=(
            "Restituisce i dati di un sentiero dato l'ID della relation OSM. "
            "Necessario solo se non hai gia' i campi da cerca_sentieri: non richiama "
            "dati diversi dalle liste equivalenti. "
            "`lunghezza_km`, dislivello e quote possono essere precomputati da cache; "
            'per filtri tipo ">= 700 m di salita" preferisci `dislivello_salita_m`. '
            "`null` resta possibile. `difficolta_cai=sconosciuta` e `lunghezza_km` null "
            "non significano facile o corto."
        ),
    )
    async def dettaglio_sentiero(
        osm_relation_id: Annotated[int, Field(description="ID della relation OSM", gt=0)],
    ) -> Sentiero:
        esito = await overpass.leggi_sentiero(risorse, osm_relation_id)
        if esito is None:
            raise NonTrovato("sentiero", str(osm_relation_id))
        return esito

    @extended_tool(
        mcp,
        name="cerca_ricoveri",
        title="Cerca rifugi e bivacchi",
        description=(
            "Cerca rifugi gestiti, bivacchi e ripari entro un raggio da un punto. "
            "I dati su posti letto e contatti dipendono dalla mappatura OSM e possono mancare. "
            "In esplorazione preferisci esplora_zona (include i ricoveri)."
        ),
    )
    async def cerca_ricoveri(
        lat: Annotated[float, Field(ge=-90, le=90)],
        lon: Annotated[float, Field(ge=-180, le=180)],
        raggio_km: Annotated[float, Field(description="Raggio in km", gt=0, le=30)] = 5,
    ) -> list[Ricovero]:
        return await overpass.cerca_ricoveri(risorse, lat=lat, lon=lon, raggio_m=int(raggio_km * 1000))

    @extended_tool(
        mcp,
        name="sentieri_verso_localita",
        title="Sentieri verso un luogo per nome",
        description=(
            "Punto di ingresso quando l'utente chiede come arrivare a un luogo per nome: "
            "geocoding + ricerca sentieri (e rifugi) in una sola chiamata. "
            "Con vicino_a_lat/lon usa raggio_geocode_km (default 30) per il geocoding; "
            "Restituisce i sentieri il cui tracciato PASSA dalla localita' (entro "
            "raggio_passaggio_m, default 500 m), anche se non la nominano, ordinati per "
            "rilevanza (GTA/Sentiero Italia e altri itinerari nazionali o regionali prima dei "
            "raccordi locali); con vicino_a_* preferisce quelli che passano anche dalla "
            "partenza (`distanza_partenza_km`). raggio_km (default 5) vale per i ricoveri "
            "e come allargamento se pochi sentieri passano dalla localita'. "
            "Preferisci questo a una catena di cerca_localita + cerca_sentieri. "
            "`lunghezza_km`, dislivello e quote possono essere precomputati da cache; "
            'per filtri tipo ">= 700 m di salita" preferisci `dislivello_salita_m`. '
            "`null` resta possibile (cache incompleta o solo Overpass). "
            "`difficolta_cai=sconosciuta` e `lunghezza_km` null non significano facile o corto. "
            "Se le fonti OSM degradano dopo il geocoding, restituisce la localita' con sentieri "
            "vuoti e avvisi (non e' un errore di toponimo). Per esplorare una zona senza "
            "destinazione fissa preferisci esplora_zona."
        ),
    )
    async def sentieri_verso_localita(
        ctx: Context,
        nome: Annotated[str, Field(description="Toponimo, es. 'Mucrone' o 'Monte Mucrone'", min_length=2)],
        vicino_a_lat: Annotated[
            float | None, Field(description="Lat di contesto (es. partenza)", ge=-90, le=90)
        ] = None,
        vicino_a_lon: Annotated[
            float | None, Field(description="Lon di contesto (es. partenza)", ge=-180, le=180)
        ] = None,
        raggio_km: Annotated[
            float,
            Field(
                description=(
                    "Raggio per i ricoveri e, se pochi sentieri passano dalla localita', "
                    "raggio allargato per i sentieri"
                ),
                gt=0,
                le=50,
            ),
        ] = 5,
        raggio_passaggio_m: Annotated[
            int,
            Field(
                description="Il tracciato deve passare entro questi metri dalla localita' (default 500)",
                ge=50,
                le=5000,
            ),
        ] = RAGGIO_PASSAGGIO_M_DEFAULT,
        raggio_geocode_km: Annotated[
            float,
            Field(
                description="Raggio max (km) per geocoding se vicino_a_lat/lon sono impostati",
                gt=0,
                le=200,
            ),
        ] = 30,
        limite: Annotated[int, Field(ge=1, le=100)] = 15,
        includi_ricoveri: Annotated[bool, Field(description="Includi rifugi/bivacchi vicini")] = True,
    ) -> SentieriVersoLocalita:
        return await esegui_sentieri_verso_localita(
            risorse,
            ctx=ctx,
            nome=nome,
            vicino_a_lat=vicino_a_lat,
            vicino_a_lon=vicino_a_lon,
            raggio_km=raggio_km,
            raggio_geocode_km=raggio_geocode_km,
            raggio_passaggio_m=raggio_passaggio_m,
            limite=limite,
            includi_ricoveri=includi_ricoveri,
        )

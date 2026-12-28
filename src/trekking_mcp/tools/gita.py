from __future__ import annotations

import asyncio
import logging
from datetime import date
from typing import Annotated, Literal

from mcp.server.mcpserver import MCPServer
from mcp.server.mcpserver.context import Context
from mcp.server.mcpserver.resolve import Elicit, Resolve
from pydantic import BaseModel, Field

from trekking_mcp.constants import (
    ATTRIBUZIONE_EAWS,
    ATTRIBUZIONE_ELEVAZIONE,
    ATTRIBUZIONE_METEO,
    ATTRIBUZIONE_OVERPASS,
)
from trekking_mcp.errors import ErroreSentieri, FonteNonDisponibile, NonTrovato
from trekking_mcp.geo import distanza_km
from trekking_mcp.models import (
    Bollettino,
    Coord,
    DifficoltaCAI,
    GradoPericolo,
    MeteoQuota,
    ProfiloAltimetrico,
    Ricovero,
    SegnaleAttenzione,
    Sentiero,
    ValutazioneGita,
    ZonaValanghe,
)
from trekking_mcp.risorse import Risorse
from trekking_mcp.sources import caaml, eaws, elevation, meteo, overpass
from trekking_mcp.tools.registrazione import extended_tool
from trekking_mcp.valanghe_rilevanza import rilevanza_valanghe

log = logging.getLogger(__name__)


# I quattro gradi CAI dichiarabili: `DifficoltaCAI` meno SCONOSCIUTA, che non e'
# una risposta che un utente possa dare. `test_elicitation.py` tiene allineati
# i due elenchi.
DifficoltaDichiarata = Literal["T", "E", "EE", "EEA"]


class ProfiloUscita(BaseModel):
    """Cosa serve sapere sull'utente, e che il modello non puo' dedurre.

    Lo schema di elicitation ammette solo campi primitivi e piatti: niente
    oggetti annidati. E' un vincolo del protocollo, non una scelta di stile.

    `difficolta_max` e' un `Literal` e non una stringa libera: i quattro valori
    ammessi arrivano al client come `enum` nel JSON Schema, quindi la scelta si
    presenta come tale e una risposta fuori scala viene respinta dalla
    validazione invece di arrivare fino a `_segnali`. Un `StrEnum` non andrebbe
    bene: Pydantic lo rende come `$ref`, che le versioni piu' vecchie dell'SDK
    ammesse (`mcp>=2.0`) rifiutano.
    """

    difficolta_max: DifficoltaDichiarata = Field(
        description="Difficolta' massima che ti senti di affrontare: T, E, EE o EEA",
        default="E",
    )
    attrezzatura_artva: bool = Field(
        description="Il gruppo ha ARTVA, pala e sonda, e sa usarli?",
        default=False,
    )
    persone: int = Field(description="Quante persone nel gruppo", default=2, ge=1, le=30)


def chiedi_profilo() -> Elicit[ProfiloUscita]:
    """Resolver: chiede il profilo al client prima di eseguire il tool."""
    return Elicit(
        "Per contestualizzare i dati della gita servono un paio di informazioni sul gruppo.",
        ProfiloUscita,
    )


def _segnali(
    difficolta: DifficoltaCAI,
    profilo: ProfiloUscita,
    bollettino: Bollettino | None,
    previsioni: list[MeteoQuota],
    profilo_alt: ProfiloAltimetrico | None = None,
    *,
    lunghezza_km: float | None = None,
    visibilita: str | None = None,
) -> list[SegnaleAttenzione]:
    """Genera segnali di attenzione da regole esplicite e verificabili.

    Nessun modello, nessuna euristica opaca: sono soglie scritte a mano che si
    possono leggere, discutere e testare. Per un dominio di sicurezza e' l'unica
    scelta difendibile.
    """
    segnali: list[SegnaleAttenzione] = []
    ordine = [DifficoltaCAI.T, DifficoltaCAI.E, DifficoltaCAI.EE, DifficoltaCAI.EEA]
    grado: GradoPericolo | None = None

    if difficolta == DifficoltaCAI.SCONOSCIUTA:
        messaggio = "Difficolta' non mappata in OSM: verificare su una guida o carta prima di partire."
        if visibilita:
            messaggio += f" Visibilita' traccia OSM (`trail_visibility`): {visibilita}."
        segnali.append(
            SegnaleAttenzione(
                categoria="difficolta",
                severita="info",
                messaggio=messaggio,
            )
        )
    elif difficolta in ordine and ordine.index(difficolta) > ordine.index(DifficoltaCAI(profilo.difficolta_max)):
        segnali.append(
            SegnaleAttenzione(
                categoria="difficolta",
                severita="critico",
                messaggio=(
                    f"Il sentiero e' classificato {difficolta.value}, "
                    f"sopra il livello dichiarato ({profilo.difficolta_max})."
                ),
            )
        )

    if lunghezza_km is None and profilo_alt is None:
        segnali.append(
            SegnaleAttenzione(
                categoria="dati",
                severita="info",
                messaggio=(
                    "Lunghezza non presente nei tag OSM: non dedurre che il percorso sia "
                    "corto. Se servono km reali, usa profilo_altimetrico o "
                    "valuta_gita(con_profilo=true)."
                ),
            )
        )

    if profilo_alt is not None and profilo_alt.dislivello_salita_m >= 1200:
        segnali.append(
            SegnaleAttenzione(
                categoria="logistica",
                severita="info",
                messaggio=(
                    f"Dislivello di salita di {profilo_alt.dislivello_salita_m} m "
                    f"(indipendente dal verso OSM) su {profilo_alt.lunghezza_km} km: "
                    f"uscita impegnativa sul piano fisico."
                ),
            )
        )

    if bollettino is not None:
        grado = bollettino.grado_massimo

    if bollettino is not None and grado is None:
        segnali.append(
            SegnaleAttenzione(
                categoria="valanghe",
                severita="attenzione",
                messaggio=(
                    "Il bollettino non riporta un grado di pericolo interpretabile: "
                    "leggere il documento originale, non dedurne l'assenza di pericolo."
                ),
            )
        )
    elif grado is not None:
        if grado >= GradoPericolo.MARCATO:
            segnali.append(
                SegnaleAttenzione(
                    categoria="valanghe",
                    severita="critico" if grado >= GradoPericolo.FORTE else "attenzione",
                    messaggio=f"Pericolo valanghe {int(grado)} ({grado.etichetta}). Leggere il bollettino integrale.",
                )
            )
        if grado >= GradoPericolo.MODERATO and not profilo.attrezzatura_artva:
            segnali.append(
                SegnaleAttenzione(
                    categoria="valanghe",
                    severita="attenzione",
                    messaggio="Pericolo valanghe non trascurabile e gruppo senza ARTVA/pala/sonda dichiarati.",
                )
            )

    if previsioni:
        raffica = max((p.raffica_kmh or 0) for p in previsioni)
        if raffica >= 60:
            segnali.append(
                SegnaleAttenzione(
                    categoria="meteo", severita="attenzione", messaggio=f"Raffiche fino a {raffica:.0f} km/h."
                )
            )
        neve = sum((p.neve_cm or 0) for p in previsioni)
        if neve >= 5:
            segnali.append(
                SegnaleAttenzione(
                    categoria="meteo",
                    severita="attenzione",
                    messaggio=f"Neve fresca prevista: {neve:.0f} cm nella finestra considerata.",
                )
            )

    return segnali


def registra(mcp: MCPServer, risorse: Risorse) -> None:
    @extended_tool(
        mcp,
        name="valuta_gita",
        title="Raccogli le condizioni per una gita",
        description=(
            "Dato un sentiero e una data, raccoglie in un colpo solo: dati del sentiero, "
            "rifugi e bivacchi vicini, meteo di quota e, quando rilevante, bollettino "
            "valanghe della zona (in estate o con includi_valanghe=false puo' essere omesso). "
            "Restituisce fatti normalizzati e segnali di attenzione, NON un verdetto "
            "vai/non-vai: la decisione resta a chi va in montagna."
        ),
    )
    async def valuta_gita(
        ctx: Context,
        osm_relation_id: Annotated[int, Field(description="Relation OSM del sentiero", gt=0)],
        profilo: Annotated[ProfiloUscita, Resolve(chiedi_profilo)],
        data: Annotated[str | None, Field(description="Data ISO YYYY-MM-DD; default oggi")] = None,
        zona_valanghe: Annotated[
            str | None,
            Field(description="Zona del bollettino. Se assente viene dedotta dalle coordinate del sentiero."),
        ] = None,
        includi_valanghe: Annotated[
            bool | None,
            Field(
                description=(
                    "Se true forza zona e bollettino anche in estate; se false li esclude salvo "
                    "zona_valanghe esplicita (id passato: tenta sempre il bollettino). Se omesso "
                    "il server salta giu-set per stagione estiva, altrimenti tenta lookup EAWS e "
                    "bollettino. Fuori copertura EAWS non e' uno skip: la lookup viene eseguita e, "
                    "se fallisce, compare un segnale valanghe di severita' attenzione."
                )
            ),
        ] = None,
        con_profilo: Annotated[
            bool,
            Field(
                description=(
                    "Calcola dislivello e lunghezza reali scaricando la geometria completa. "
                    "Molto piu' lento (geometria completa): attivalo solo se il dislivello "
                    "serve davvero."
                )
            ),
        ] = False,
        quota_riferimento_m: Annotated[int, Field(description="Quota per il meteo", ge=0, le=5000)] = 2000,
    ) -> ValutazioneGita:
        giorno = data or date.today().isoformat()

        passi = 6 if con_profilo else 5
        await ctx.report_progress(0, passi, "Carico il sentiero")

        punti: list[Coord] = []
        sentiero: Sentiero
        if con_profilo:
            esito = await overpass.leggi_geometria(risorse, osm_relation_id)
            if esito is None:
                raise NonTrovato("sentiero", str(osm_relation_id))
            sentiero, punti = esito
        else:
            trovato = await overpass.leggi_sentiero(risorse, osm_relation_id)
            if trovato is None:
                raise NonTrovato("sentiero", str(osm_relation_id))
            sentiero = trovato

        fonti = [ATTRIBUZIONE_OVERPASS, ATTRIBUZIONE_METEO]
        buchi: list[SegnaleAttenzione] = []

        if sentiero.centro is None and punti:
            sentiero = sentiero.model_copy(
                update={
                    "centro": Coord(
                        lat=sum(c.lat for c in punti) / len(punti),
                        lon=sum(c.lon for c in punti) / len(punti),
                    )
                }
            )

        if con_profilo and len(punti) >= 2:
            await ctx.report_progress(1, passi, "Calcolo il dislivello")
            try:
                profilo_alt = await elevation.profilo(risorse, punti)
                sentiero = sentiero.model_copy(update={"profilo": profilo_alt})
                fonti.append(ATTRIBUZIONE_ELEVAZIONE)
            except ErroreSentieri as exc:
                log.warning("profilo altimetrico non calcolato: %s", exc)
                buchi.append(
                    SegnaleAttenzione(
                        categoria="dati",
                        severita="info",
                        messaggio="Dislivello non calcolato: la fonte di elevazione non ha risposto.",
                    )
                )
        elif con_profilo:
            buchi.append(
                SegnaleAttenzione(
                    categoria="dati",
                    severita="info",
                    messaggio=(
                        "La relation non ha way con geometria utilizzabile: dislivello e "
                        "lunghezza reali non disponibili."
                    ),
                )
            )

        if sentiero.centro is None:
            buchi.append(
                SegnaleAttenzione(
                    categoria="dati",
                    severita="attenzione",
                    messaggio=(
                        "La relation OSM non ha una posizione utilizzabile: rifugi, zona valanghe e "
                        "meteo non sono stati raccolti. I campi vuoti non significano che non ci sia "
                        "nulla. Riprova con con_profilo=true, che ricava il centro dalla geometria."
                    ),
                )
            )

        decisione = rilevanza_valanghe(giorno=date.fromisoformat(giorno), includi_valanghe=includi_valanghe)
        vuole_valanghe = True if zona_valanghe is not None else decisione.includi
        centro = sentiero.centro

        # Ricoveri (Overpass), zona + bollettino (EAWS, AINEVA/SLF) e meteo
        # (Open-Meteo) sono indipendenti fra loro: dipendono solo dal centro del
        # sentiero. In parallelo la gita costa quanto la fonte piu' lenta, non la
        # somma delle quattro. Ogni ramo raccoglie i propri buchi e le proprie
        # fonti, ricomposti poi nell'ordine fisso: l'output resta deterministico.
        completati = 1 if con_profilo else 0

        async def _avanza(messaggio: str) -> None:
            nonlocal completati
            completati += 1
            await ctx.report_progress(1 + completati, passi, messaggio)

        async def _ricoveri() -> tuple[list[Ricovero], list[SegnaleAttenzione]]:
            if centro is None:
                return [], []
            try:
                trovati = await overpass.cerca_ricoveri(risorse, lat=centro.lat, lon=centro.lon, raggio_m=5000)
            except FonteNonDisponibile as exc:
                log.warning("ricoveri non disponibili: %s", exc)
                return [], [
                    SegnaleAttenzione(
                        categoria="dati",
                        severita="attenzione",
                        messaggio=(
                            "Rifugi/bivacchi non recuperati: Overpass non raggiungibile. "
                            "I campi vuoti non significano assenza di ricoveri."
                        ),
                    )
                ]
            finally:
                await _avanza("Rifugi e bivacchi")
            trovati.sort(key=lambda r: distanza_km(centro.lat, centro.lon, r.coord.lat, r.coord.lon))
            return trovati[:10], []

        async def _valanghe() -> tuple[ZonaValanghe | None, Bollettino | None, list[SegnaleAttenzione], list[str]]:
            buchi_v: list[SegnaleAttenzione] = []
            fonti_v: list[str] = []
            zona: ZonaValanghe | None = None
            bollettino: Bollettino | None = None
            id_zona = zona_valanghe
            if not vuole_valanghe:
                buchi_v.append(
                    SegnaleAttenzione(
                        categoria="valanghe",
                        severita="info",
                        messaggio=(
                            "Bollettino valanghe non richiesto per la data (stagione estiva). "
                            "Passa includi_valanghe=true per forzarlo."
                            if decisione.motivo == "stagione"
                            else "Bollettino valanghe escluso dal chiamante (includi_valanghe=false)."
                        ),
                    )
                )
            elif id_zona is not None:
                regione = await eaws.zona_da_id(risorse.eaws, id_zona)
                zona = ZonaValanghe(
                    id_zona=id_zona,
                    nome=regione.nome if regione else None,
                    coord_richiesta=None,
                )
                if regione is not None:
                    fonti_v.append(ATTRIBUZIONE_EAWS)
            elif centro is not None:
                try:
                    regione = await eaws.zona_da_coordinate(risorse.eaws, centro.lat, centro.lon)
                    id_zona = regione.id_zona
                    zona = ZonaValanghe(id_zona=regione.id_zona, nome=regione.nome, coord_richiesta=centro)
                    fonti_v.append(ATTRIBUZIONE_EAWS)
                except ErroreSentieri as exc:
                    log.warning("zona valanghe non determinata: %s", exc)
                    buchi_v.append(
                        SegnaleAttenzione(
                            categoria="valanghe",
                            severita="attenzione",
                            messaggio=(
                                "Zona valanghe non determinata per questo punto: nessun bollettino "
                                "associato. Consultare il servizio valanghe regionale."
                            ),
                        )
                    )

            if vuole_valanghe and id_zona:
                try:
                    provider = caaml.provider_per_zona(id_zona)
                    bollettino = await caaml.leggi_bollettino(risorse, zona_id=id_zona, provider=provider)
                    fonti_v.append(caaml.PROVIDER[provider]["attribuzione"])
                except ErroreSentieri as exc:
                    log.warning("bollettino non disponibile: %s", exc)
                if bollettino is None:
                    buchi_v.append(
                        SegnaleAttenzione(
                            categoria="valanghe",
                            severita="attenzione",
                            messaggio="Bollettino non recuperato: consultare il sito ufficiale prima di partire.",
                        )
                    )
            await _avanza("Zona e bollettino valanghe")
            return zona, bollettino, buchi_v, fonti_v

        async def _meteo() -> list[MeteoQuota]:
            if centro is None:
                return []
            try:
                return await meteo.previsione(
                    risorse,
                    lat=centro.lat,
                    lon=centro.lon,
                    quota_m=quota_riferimento_m,
                    data=giorno,
                )
            finally:
                await _avanza("Meteo di quota")

        await ctx.report_progress(1 + completati, passi, "Raccolgo rifugi, valanghe e meteo in parallelo")
        async with asyncio.TaskGroup() as gruppo:
            t_ricoveri = gruppo.create_task(_ricoveri())
            t_valanghe = gruppo.create_task(_valanghe())
            t_meteo = gruppo.create_task(_meteo())

        ricoveri, buchi_ricoveri = t_ricoveri.result()
        zona, bollettino, buchi_valanghe, fonti_valanghe = t_valanghe.result()
        previsioni = t_meteo.result()
        buchi.extend(buchi_ricoveri)
        fonti.extend(fonti_valanghe)

        segnali = _segnali(
            sentiero.difficolta_cai,
            profilo,
            bollettino,
            previsioni,
            sentiero.profilo,
            lunghezza_km=sentiero.lunghezza_km,
            visibilita=sentiero.visibilita,
        )
        segnali.extend(buchi)
        segnali.extend(buchi_valanghe)

        await ctx.report_progress(passi, passi, "Fatto")
        return ValutazioneGita(
            sentiero=sentiero,
            data=giorno,
            zona_valanghe=zona,
            ricoveri_vicini=ricoveri,
            bollettino=bollettino,
            meteo=previsioni,
            segnali=segnali,
            fonti=fonti,
        )

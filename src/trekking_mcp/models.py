from __future__ import annotations

from datetime import datetime
from enum import IntEnum, StrEnum

from pydantic import BaseModel, ConfigDict, Field, computed_field


def dislivelli_indipendenti_verso(positivo: int | None, negativo: int | None) -> tuple[int | None, int | None]:
    """Salita e lavoro verticale indipendenti dal verso OSM.

    Restituisce ``(dislivello_salita_m, dislivello_totale_verso_m)``.
    Se manca P o N non inventa valori.
    """
    if positivo is None or negativo is None:
        return None, None
    return max(positivo, negativo), positivo + negativo


class SacScale(StrEnum):
    """Valori del tag OSM `sac_scale`."""

    T1 = "hiking"
    T2 = "mountain_hiking"
    T3 = "demanding_mountain_hiking"
    T4 = "alpine_hiking"
    T5 = "demanding_alpine_hiking"
    T6 = "difficult_alpine_hiking"


class DifficoltaCAI(StrEnum):
    """Scala escursionistica CAI."""

    T = "T"  # Turistico
    E = "E"  # Escursionistico
    EE = "EE"  # Escursionisti Esperti
    EEA = "EEA"  # Escursionisti Esperti con Attrezzatura
    SCONOSCIUTA = "sconosciuta"


# Corrispondenza indicativa SAC -> CAI
SAC_TO_CAI: dict[SacScale, DifficoltaCAI] = {
    SacScale.T1: DifficoltaCAI.T,
    SacScale.T2: DifficoltaCAI.E,
    SacScale.T3: DifficoltaCAI.EE,
    SacScale.T4: DifficoltaCAI.EE,
    SacScale.T5: DifficoltaCAI.EEA,
    SacScale.T6: DifficoltaCAI.EEA,
}


class Coord(BaseModel):
    lat: float = Field(ge=-90, le=90)
    lon: float = Field(ge=-180, le=180)


class Sentiero(BaseModel):
    """Un percorso escursionistico, da una relation OSM `route=hiking`."""

    model_config = ConfigDict(json_schema_mode_override="serialization")

    osm_relation_id: int
    ref: str | None = Field(default=None, description="Numero del sentiero, es. '103'")
    nome: str | None = None
    da: str | None = Field(default=None, description="Punto di partenza (tag `from`)")
    a: str | None = Field(default=None, description="Punto di arrivo (tag `to`)")
    operatore: str | None = Field(default=None, description="Es. 'CAI Torino'")
    rete: str | None = Field(default=None, description="Tag `network`: lwn/rwn/nwn/iwn")
    sac_scale: SacScale | None = Field(
        default=None,
        description="Tag OSM sac_scale; null = non mappato (assente o fuori standard)",
    )
    difficolta_cai: DifficoltaCAI = Field(
        default=DifficoltaCAI.SCONOSCIUTA,
        description=(
            "Scala CAI derivata da sac_scale. `sconosciuta` = tag OSM assente o non mappato; "
            "non implica che il sentiero sia facile"
        ),
    )
    visibilita: str | None = Field(default=None, description="Tag `trail_visibility`")
    lunghezza_km: float | None = Field(
        default=None,
        description=(
            "Lunghezza in km: preferenza valore precomputato (profilo/geometria DEM), "
            "poi tag OSM `distance`; null = sconosciuta, non 0"
        ),
    )
    dislivello_positivo_m: int | None = Field(
        default=None,
        description="Dislivello positivo precomputato (m); null = non in cache",
    )
    dislivello_negativo_m: int | None = Field(
        default=None,
        description="Dislivello negativo precomputato (m); null = non in cache",
    )

    @computed_field(  # type: ignore[prop-decorator]
        description=(
            "Dislivello nel verso in salita (max di positivo e negativo); "
            "indipendente dal verso OSM; usare per confronti di impegno in salita; "
            "null se manca positivo o negativo in cache"
        )
    )
    @property
    def dislivello_salita_m(self) -> int | None:
        salita, _ = dislivelli_indipendenti_verso(self.dislivello_positivo_m, self.dislivello_negativo_m)
        return salita

    @computed_field(  # type: ignore[prop-decorator]
        description=(
            "Somma salita+discesa nel verso mappato (= nel verso opposto); null se manca positivo o negativo in cache"
        )
    )
    @property
    def dislivello_totale_verso_m(self) -> int | None:
        _, totale = dislivelli_indipendenti_verso(self.dislivello_positivo_m, self.dislivello_negativo_m)
        return totale

    quota_minima_m: int | None = Field(
        default=None,
        description="Quota minima precomputata (m); null = non in cache",
    )
    quota_massima_m: int | None = Field(
        default=None,
        description="Quota massima precomputata (m); null = non in cache",
    )
    centro: Coord | None = Field(default=None, description="Centroide approssimato")
    distanza_km: float | None = Field(
        default=None,
        description=(
            "Distanza minima del tracciato dal punto di ricerca (0 = ci passa); "
            "se il tracciato non e' disponibile, distanza del centroide"
        ),
    )
    distanza_partenza_km: float | None = Field(
        default=None,
        description=(
            "Solo in sentieri_verso_localita con vicino_a_*: distanza minima del tracciato "
            "dal punto di partenza (0 = ci passa)"
        ),
    )
    profilo: ProfiloAltimetrico | None = Field(
        default=None, description="Popolato solo su richiesta esplicita: richiede una query piu' pesante"
    )
    osm_url: str


class PuntoQuotato(BaseModel):
    coord: Coord
    quota_m: float


class ProfiloAltimetrico(BaseModel):
    """Profilo di un percorso: quote campionate e dislivelli cumulati."""

    model_config = ConfigDict(json_schema_mode_override="serialization")

    punti: list[PuntoQuotato] = Field(
        default_factory=list,
        description="Campione dei punti quotati, diradato per restare leggibile: vedi `punti_quotati`",
    )
    lunghezza_km: float
    dislivello_positivo_m: int
    dislivello_negativo_m: int
    quota_minima_m: int | None = None
    quota_massima_m: int | None = None
    punti_quotati: int | None = Field(
        default=None,
        description=(
            "Punti su cui sono calcolati dislivelli e quote estreme. Puo' essere maggiore "
            "di len(punti): la risposta ne mostra un sottoinsieme, gli aggregati usano tutti."
        ),
    )
    passo_effettivo_m: int | None = Field(
        default=None,
        description=(
            "Distanza media fra i punti quotati. Puo' essere maggiore del `passo_m` chiesto: "
            "su un percorso lungo il campionamento viene diradato per non moltiplicare le richieste."
        ),
    )

    @computed_field(  # type: ignore[prop-decorator]
        description=(
            "Dislivello nel verso in salita (max di positivo e negativo); "
            "indipendente dal verso OSM; usare per confronti di impegno in salita"
        )
    )
    @property
    def dislivello_salita_m(self) -> int:
        salita, _ = dislivelli_indipendenti_verso(self.dislivello_positivo_m, self.dislivello_negativo_m)
        assert salita is not None
        return salita

    @computed_field(  # type: ignore[prop-decorator]
        description=(
            "Somma salita+discesa nel verso mappato (= nel verso opposto); lavoro verticale one-way inclusi saliscendi"
        )
    )
    @property
    def dislivello_totale_verso_m(self) -> int:
        _, totale = dislivelli_indipendenti_verso(self.dislivello_positivo_m, self.dislivello_negativo_m)
        assert totale is not None
        return totale


class ZonaValanghe(BaseModel):
    """Micro-regione EAWS: da un punto, o da un id gia' noto."""

    id_zona: str
    nome: str | None = None
    coord_richiesta: Coord | None = Field(
        default=None,
        description=(
            "Punto da cui la zona e' stata dedotta. Assente se l'id e' stato "
            "passato direttamente (niente coordinata da inventare)."
        ),
    )
    fonte: str = "EAWS Regions"


class Localita(BaseModel):
    """Risultato di una ricerca per toponimo."""

    nome: str
    tipo: str | None = Field(default=None, description="Es. peak, village, alpine_hut")
    coord: Coord
    quota_m: int | None = None
    osm_url: str | None = None
    distanza_km: float | None = Field(
        default=None,
        description="Distanza dal punto query, se calcolata dal tool",
    )


class TipoRicovero(StrEnum):
    RIFUGIO = "rifugio_gestito"  # tourism=alpine_hut
    BIVACCO = "bivacco"  # tourism=wilderness_hut
    RIPARO = "riparo"  # amenity=shelter


class Ricovero(BaseModel):
    """Rifugio, bivacco o riparo."""

    osm_id: int
    nome: str | None = None
    tipo: TipoRicovero
    quota_m: int | None = None
    coord: Coord
    posti_letto: int | None = Field(
        default=None,
        description="Posti letto da OSM; null se la mappatura non li riporta",
    )
    telefono: str | None = Field(
        default=None,
        description="Telefono da OSM; null se assente nella mappatura",
    )
    sito_web: str | None = Field(
        default=None,
        description="Sito web da OSM; null se assente nella mappatura",
    )
    osm_url: str


class SentieriVersoLocalita(BaseModel):
    """Risposta del tool composito geocode + sentieri (+ ricoveri)."""

    localita: Localita
    sentieri: list[Sentiero]
    ricoveri: list[Ricovero] = Field(default_factory=list)
    avvisi: list[str] = Field(default_factory=list)


class FasciaQuota(StrEnum):
    """Ambiente di quota per l'esplorazione (non e' difficolta' CAI/SAC)."""

    COLLINA = "collina"  # < 1000 m
    MEDIA_MONTAGNA = "media_montagna"  # 1000-1999 m
    ALTA_MONTAGNA = "alta_montagna"  # 2000-2999 m
    ALTA_QUOTA = "alta_quota"  # >= 3000 m


SOGLIE_FASCE_QUOTA_M: tuple[tuple[FasciaQuota, int, int | None], ...] = (
    (FasciaQuota.COLLINA, 0, 1000),
    (FasciaQuota.MEDIA_MONTAGNA, 1000, 2000),
    (FasciaQuota.ALTA_MONTAGNA, 2000, 3000),
    (FasciaQuota.ALTA_QUOTA, 3000, None),
)

ETICHETTE_FASCIA_QUOTA: dict[FasciaQuota, str] = {
    FasciaQuota.COLLINA: "Collina (< 1000 m)",
    FasciaQuota.MEDIA_MONTAGNA: "Media montagna (1000-1999 m)",
    FasciaQuota.ALTA_MONTAGNA: "Alta montagna (2000-2999 m)",
    FasciaQuota.ALTA_QUOTA: "Alta quota (>= 3000 m)",
}


class FasciaEsplorazione(BaseModel):
    """Sottoinsieme di cime/sentieri in una fascia di quota (ambiente, non difficolta')."""

    id: FasciaQuota
    etichetta: str
    quota_da_m: int = Field(description="Limite inferiore inclusivo della fascia (m)")
    quota_a_m: int | None = Field(
        default=None,
        description="Limite superiore esclusivo (m); null = senza tetto (alta quota)",
    )
    cime: list[Localita] = Field(default_factory=list)
    sentieri: list[Sentiero] = Field(default_factory=list)


class EsploraZona(BaseModel):
    """Risposta del tool composito: cime + sentieri (+ ricoveri) intorno a un punto."""

    centro: Localita
    raggio_km_usato: float = Field(
        description="Raggio di ricerca effettivamente applicato (tetto duro della query)",
    )
    cime: list[Localita] = Field(
        default_factory=list,
        description="Cime campionate nel raggio, bilanciate per ambiente di quota",
    )
    sentieri: list[Sentiero] = Field(
        default_factory=list,
        description="Sentieri campionati nel raggio (bilanciati per quota quando assegnabili)",
    )
    ricoveri: list[Ricovero] = Field(default_factory=list)
    avvisi: list[str] = Field(default_factory=list)


class GradoPericolo(IntEnum):
    """Scala europea unificata del pericolo valanghe (EAWS), 5 gradi."""

    DEBOLE = 1
    MODERATO = 2
    MARCATO = 3
    FORTE = 4
    MOLTO_FORTE = 5

    @property
    def etichetta(self) -> str:
        return {1: "Debole", 2: "Moderato", 3: "Marcato", 4: "Forte", 5: "Molto forte"}[self.value]


class ValutazionePericolo(BaseModel):
    grado: GradoPericolo
    etichetta: str
    quota_limite_m: int | None = Field(
        default=None, description="Quota di separazione, se il grado varia con l'altitudine"
    )
    sopra_quota: bool | None = Field(default=None, description="True se questo grado vale sopra `quota_limite_m`")


class ProblemaValanghivo(BaseModel):
    """Uno dei problemi tipici EAWS (neve ventata, strati deboli persistenti, ...)."""

    tipo: str
    esposizioni: list[str] = Field(default_factory=list, description="Settori: N, NE, E, ...")
    quota_min_m: int | None = None
    quota_max_m: int | None = None


class Bollettino(BaseModel):
    """Bollettino valanghe normalizzato da CAAML v6 (profilo EAWS)."""

    id_bollettino: str
    zona_id: str
    zona_nome: str | None = None
    valido_da: datetime
    valido_fino: datetime
    valutazioni: list[ValutazionePericolo]
    problemi: list[ProblemaValanghivo] = Field(default_factory=list)
    sintesi: str | None = Field(
        default=None, description="Testo libero del previsore (`highlights`/`avalancheActivity`)"
    )
    innevamento: str | None = None
    fonte: str = Field(description="Provider: aineva | slf")
    fonte_url: str
    avvertenza: str = Field(
        default=(
            "Il bollettino valanghe e' un documento ufficiale di sicurezza. Questo strumento "
            "ne espone i dati ma NON sostituisce la lettura del bollettino originale, la "
            "valutazione sul posto ne' una formazione adeguata."
        )
    )

    @property
    def grado_massimo(self) -> GradoPericolo | None:
        """Il grado piu' alto fra le valutazioni, o `None` se non ce n'e' nessuna."""
        return max((v.grado for v in self.valutazioni), default=None)


class MeteoQuota(BaseModel):
    """Previsione puntuale corretta per l'elevazione."""

    coord: Coord
    quota_m: int
    istante: datetime
    temperatura_c: float | None = None
    vento_kmh: float | None = None
    raffica_kmh: float | None = None
    direzione_vento_gradi: int | None = None
    precipitazioni_mm: float | None = None
    neve_cm: float | None = None
    copertura_nuvolosa_pct: int | None = None
    zero_termico_m: int | None = None


class SegnaleAttenzione(BaseModel):
    categoria: str = Field(description="valanghe | meteo | difficolta | logistica | dati")
    messaggio: str
    severita: str = Field(description="info | attenzione | critico")


class ValutazioneGita(BaseModel):
    """Output composito: mette insieme sentiero, ricoveri, bollettino e meteo.

    Deliberatamente NON emette un verdetto vai/non-vai. Restituisce i fatti
    normalizzati e i segnali di attenzione; la decisione resta all'utente.
    """

    sentiero: Sentiero
    data: str
    zona_valanghe: ZonaValanghe | None = None
    ricoveri_vicini: list[Ricovero] = Field(default_factory=list)
    bollettino: Bollettino | None = None
    meteo: list[MeteoQuota] = Field(default_factory=list)
    segnali: list[SegnaleAttenzione] = Field(default_factory=list)
    fonti: list[str] = Field(default_factory=list)
    avvertenza: str = Field(
        default=(
            "Sintesi automatica da dati aperti, priva di validazione umana. Non e' una "
            "consulenza e non sostituisce il bollettino ufficiale ne' il giudizio di chi "
            "conosce il terreno."
        )
    )

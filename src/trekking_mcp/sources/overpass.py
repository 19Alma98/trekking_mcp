"""Adapter per Overpass API (OpenStreetMap).

I sentieri numerati italiani sono mappati come relation `route=hiking`, con il
numero nel tag `ref` e l'ente nel tag `operator` (es. "CAI Torino"). Il numero
NON sta nel tag `name`: e' una convenzione esplicita del wiki OSM italiano, ed
e' il motivo per cui qui si cerca su `ref` e non su `name`.

Dati (c) contributori OpenStreetMap, licenza ODbL. L'attribuzione e' obbligatoria
e viene propagata nei campi `fonti` degli output.
"""

from __future__ import annotations

import asyncio
import re
from typing import TYPE_CHECKING, cast

from trekking_mcp.config import Config
from trekking_mcp.constants import OVERPASS_MARGINE_TIMEOUT_S, OVERPASS_TESTO_MAX_LEN
from trekking_mcp.models import (
    SAC_TO_CAI,
    Coord,
    DifficoltaCAI,
    ProfiloAltimetrico,
    PuntoQuotato,
    Ricovero,
    SacScale,
    Sentiero,
    TipoRicovero,
)
from trekking_mcp.payloads import OverpassElement, OverpassResponse

if TYPE_CHECKING:
    from trekking_mcp.risorse import Risorse


_DISTANCE_TAG = re.compile(
    r"^([\d]+(?:[.,][\d]+)?)\s*(km|m|mi|miles?)?$",
    re.IGNORECASE,
)


def _lunghezza_km_da_tag(raw: str | None) -> float | None:
    """Parse del tag OSM `distance` in km. Numero nudo = km; non parsabile → None."""
    if raw is None:
        return None
    m = _DISTANCE_TAG.match(raw.strip())
    if not m:
        return None
    valore = float(m.group(1).replace(",", "."))
    unita = (m.group(2) or "km").lower()
    if unita == "m":
        return valore / 1000.0
    if unita.startswith("mi"):
        return valore * 1.609344
    return valore


def escape(valore: str) -> str:
    """Neutralizza i caratteri che romperebbero la sintassi QL.

    Overpass non ha query parametrizzate, quindi l'escaping e' a carico nostro:
    e' l'equivalente locale della prevenzione da injection.
    """
    return valore.replace("\\", "\\\\").replace('"', '\\"').replace("\n", " ")


def intestazione(config: Config) -> str:
    """Il preambolo di ogni query QL: formato di uscita e timeout.

    Una funzione e non una costante perche' il timeout viene dal `Config`, e
    perche' era duplicata in `luoghi_simili` — due copie della stessa stringa che
    potevano divergere sul valore che conta.
    """
    secondi = max(1, int(config.overpass_timeout_s) - OVERPASS_MARGINE_TIMEOUT_S)
    return f"[out:json][timeout:{secondi}];"


def bbox(sud: float, ovest: float, nord: float, est: float) -> str:
    """Riquadro nell'ordine che vuole Overpass: sud,ovest,nord,est."""
    return f"{sud},{ovest},{nord},{est}"


def sentiero_da_relation(rel: OverpassElement) -> Sentiero:
    """Una relation `route=hiking` nel modello `Sentiero`."""
    tags: dict[str, str] = rel.get("tags", {})

    sac = None
    if raw := tags.get("sac_scale"):
        try:
            sac = SacScale(raw)
        except ValueError:
            # `sac_scale` fuori standard: si scarta il valore, non la relation.
            sac = None

    centro = None
    if c := rel.get("center"):
        centro = Coord(lat=c["lat"], lon=c["lon"])

    agg = rel.get("profilo_aggregato") or {}
    lunghezza = agg.get("lunghezza_km")
    if lunghezza is None:
        lunghezza = _lunghezza_km_da_tag(tags.get("distance"))

    distanza_km = _km_da_metri(rel.get("distanza_m"))
    distanza_partenza_km = _km_da_metri(rel.get("distanza_partenza_m"))

    return Sentiero(
        osm_relation_id=rel["id"],
        ref=tags.get("ref"),
        nome=tags.get("name"),
        da=tags.get("from"),
        a=tags.get("to"),
        operatore=tags.get("operator"),
        rete=tags.get("network"),
        sac_scale=sac,
        difficolta_cai=SAC_TO_CAI.get(sac, DifficoltaCAI.SCONOSCIUTA) if sac else DifficoltaCAI.SCONOSCIUTA,
        visibilita=tags.get("trail_visibility"),
        lunghezza_km=lunghezza,
        dislivello_positivo_m=agg.get("dislivello_positivo_m"),
        dislivello_negativo_m=agg.get("dislivello_negativo_m"),
        quota_minima_m=agg.get("quota_minima_m"),
        quota_massima_m=agg.get("quota_massima_m"),
        centro=centro,
        distanza_km=distanza_km,
        distanza_partenza_km=distanza_partenza_km,
        osm_url=f"https://www.openstreetmap.org/relation/{rel['id']}",
    )


def _km_da_metri(valore: object) -> float | None:
    if isinstance(valore, bool) or not isinstance(valore, int | float):
        return None
    return round(float(valore) / 1000.0, 1)


def ricovero_da_element(el: OverpassElement) -> Ricovero | None:
    """Un nodo o una way di rifugio, bivacco o riparo nel modello `Ricovero`.

    Restituisce `None` se l'elemento ha tag ma non ha coordinate utilizzabili:
    Overpass a volte restituisce way senza `center` se la query non lo chiede.
    """
    tags: dict[str, str] = el.get("tags", {})

    if tags.get("tourism") == "alpine_hut":
        tipo = TipoRicovero.RIFUGIO
    elif tags.get("tourism") == "wilderness_hut":
        tipo = TipoRicovero.BIVACCO
    else:
        tipo = TipoRicovero.RIPARO

    if "lat" in el and "lon" in el:
        lat, lon = el["lat"], el["lon"]
    elif "center" in el:
        lat, lon = el["center"]["lat"], el["center"]["lon"]
    else:
        return None

    def _int(chiave: str) -> int | None:
        try:
            return int(float(tags[chiave]))
        except (KeyError, ValueError):
            return None

    return Ricovero(
        osm_id=el["id"],
        nome=tags.get("name"),
        tipo=tipo,
        quota_m=_int("ele"),
        coord=Coord(lat=lat, lon=lon),
        posti_letto=_int("beds") or _int("capacity"),
        telefono=tags.get("phone") or tags.get("contact:phone"),
        sito_web=tags.get("website") or tags.get("contact:website"),
        osm_url=f"https://www.openstreetmap.org/{el.get('type', 'node')}/{el['id']}",
    )


def pattern_operatore(operatore: str) -> str:
    """Normalizza alias comuni prima della regex case-insensitive Overpass."""
    if operatore.strip().casefold() == "cai":
        return r"C\.?A\.?I\.?"
    return operatore


def _escape_regex(valore: str) -> str:
    """Escape PCRE/regex per valore utente, poi escape sintassi QL."""
    return escape(re.escape(valore[:OVERPASS_TESTO_MAX_LEN]))


def _selettore_sentieri(
    *,
    sud: float,
    ovest: float,
    nord: float,
    est: float,
    ref: str | None = None,
    operatore: str | None = None,
    testo: str | None = None,
) -> str:
    filtri = ['["route"="hiking"]', '["type"="route"]']
    if ref:
        filtri.append(f'["ref"="{escape(ref)}"]')
    if operatore:
        filtri.append(f'["operator"~"{escape(pattern_operatore(operatore))}",i]')
    if testo and testo.strip():
        filtri.append(f'[~"^(name|from|to|description)$"~"{_escape_regex(testo.strip())}",i]')
    return f"relation{''.join(filtri)}({bbox(sud, ovest, nord, est)});"


def _selettori_ricoveri(*, lat: float, lon: float, raggio_m: int) -> str:
    return (
        f'node["tourism"~"^(alpine_hut|wilderness_hut)$"](around:{raggio_m},{lat},{lon});'
        + f'way["tourism"~"^(alpine_hut|wilderness_hut)$"](around:{raggio_m},{lat},{lon});'
        + f'node["amenity"="shelter"]["shelter_type"="basic_hut"](around:{raggio_m},{lat},{lon});'
    )


def query_sentieri(
    config: Config,
    *,
    sud: float,
    ovest: float,
    nord: float,
    est: float,
    ref: str | None = None,
    operatore: str | None = None,
    testo: str | None = None,
) -> str:
    """Costruisce la query QL per le relation escursionistiche in un riquadro."""
    selettore = _selettore_sentieri(sud=sud, ovest=ovest, nord=nord, est=est, ref=ref, operatore=operatore, testo=testo)
    return intestazione(config) + selettore + "out tags center;"


def _selettore_sentieri_attorno(
    *,
    lat: float,
    lon: float,
    raggio_m: int,
    ref: str | None = None,
    operatore: str | None = None,
    testo: str | None = None,
) -> str:
    """Relation escursionistiche con almeno un membro entro `raggio_m` dal punto."""
    filtri = ['["route"="hiking"]', '["type"="route"]']
    if ref:
        filtri.append(f'["ref"="{escape(ref)}"]')
    if operatore:
        filtri.append(f'["operator"~"{escape(pattern_operatore(operatore))}",i]')
    if testo and testo.strip():
        filtri.append(f'[~"^(name|from|to|description)$"~"{_escape_regex(testo.strip())}",i]')
    return f"relation{''.join(filtri)}(around:{raggio_m},{lat},{lon});"


def query_sentieri_attorno(
    config: Config,
    *,
    lat: float,
    lon: float,
    raggio_m: int,
    ref: str | None = None,
    operatore: str | None = None,
    testo: str | None = None,
) -> str:
    """Riserva Overpass di `osm_sentieri_attorno` (senza distanza dal tracciato)."""
    selettore = _selettore_sentieri_attorno(
        lat=lat, lon=lon, raggio_m=raggio_m, ref=ref, operatore=operatore, testo=testo
    )
    return intestazione(config) + selettore + "out tags center;"


def query_ricoveri(config: Config, *, lat: float, lon: float, raggio_m: int) -> str:
    """Rifugi gestiti, bivacchi e ripari entro un raggio."""
    return (
        intestazione(config)
        + "("
        + _selettori_ricoveri(lat=lat, lon=lon, raggio_m=raggio_m)
        + ");"
        + "out tags center;"
    )


def query_relation(config: Config, osm_relation_id: int) -> str:
    return intestazione(config) + f"relation({osm_relation_id});" + "out tags center;"


def ha_membri_way(elemento: OverpassElement) -> bool:
    return any(m.get("type") == "way" for m in (elemento.get("members") or []))


def query_geometria(config: Config, osm_relation_id: int) -> str:
    """Relation con la geometria completa dei membri.

    `out geom` restituisce ogni vertice di ogni way: per un sentiero alpino
    sono facilmente migliaia di punti e centinaia di KB. Va usata solo quando
    serve davvero il profilo, mai nelle ricerche.
    """
    return intestazione(config) + f"relation({osm_relation_id});" + "out tags geom;"


def polilinea(elemento: OverpassElement) -> list[Coord]:
    """Concatena i membri way di una relation in una polilinea unica.

    Le way di una relation escursionistica **non sono garantite in ordine ne'
    orientate coerentemente**: e' normale trovare un tratto percorso al
    contrario. Qui si ricuce confrontando gli estremi e si inverte il tratto
    quando serve. Senza questo passaggio il profilo altimetrico risulta un
    dente di sega privo di senso.
    """
    tratti: list[list[Coord]] = []
    for membro in elemento.get("members") or []:
        if membro.get("type") != "way" or not membro.get("geometry"):
            continue
        punti = [Coord(lat=p["lat"], lon=p["lon"]) for p in membro["geometry"] if "lat" in p]
        if len(punti) >= 2:
            tratti.append(punti)

    if not tratti:
        return []

    percorso = tratti.pop(0)
    while tratti:
        coda = percorso[-1]
        indice, inverti, migliore = 0, False, float("inf")
        for i, tratto in enumerate(tratti):
            for candidato, va_invertito in ((tratto[0], False), (tratto[-1], True)):
                d = (candidato.lat - coda.lat) ** 2 + (candidato.lon - coda.lon) ** 2
                if d < migliore:
                    indice, inverti, migliore = i, va_invertito, d

        tratto = tratti.pop(indice)
        if inverti:
            tratto.reverse()
        percorso.extend(tratto[1:] if tratto[0] == coda else tratto)

    return percorso


async def esegui(risorse: Risorse, ql: str, *, ttl_s: int | None = None) -> OverpassResponse:
    """Esegue una query QL, passando ai server di riserva se il principale non risponde.

    Il semaforo Overpass vale solo per le richieste in rete: un cache hit non
    resta in coda dietro una query lenta di un altro tool. La chiave di cache e'
    quella del server principale, qualunque server abbia risposto.
    """
    return cast(
        OverpassResponse,
        await risorse.http.json(
            "POST",
            risorse.config.overpass_url,
            fonte="overpass",
            ttl_s=ttl_s if ttl_s is not None else risorse.config.ttl_overpass_s,
            max_retry=2,
            guardia=risorse.overpass,
            riserve=risorse.config.overpass_riserve,
            timeout=risorse.config.overpass_timeout_s,
            data={"data": ql},
        ),
    )


async def da_supabase_o_overpass(
    risorse: Risorse,
    funzione: str,
    argomenti: dict[str, object],
    ql: str,
    *,
    vuoto_va_su_overpass: bool = False,
) -> OverpassResponse:
    """Chiede prima al database Supabase (se configurato), poi a Overpass.

    Le funzioni RPC di Supabase rispondono con la stessa forma di Overpass, quindi
    il chiamante non sa chi ha risposto. `vuoto_va_su_overpass` serve alle letture
    per id: un sentiero creato oggi non e' ancora nell'estratto di stanotte, e un
    risultato vuoto li' non vuol dire che non esista.
    """
    if risorse.supabase is not None:
        dati = await risorse.supabase.rpc(funzione, argomenti)
        if dati is not None and (dati.get("elements") or not vuoto_va_su_overpass):
            return dati
    return await esegui(risorse, ql)


async def cerca_sentieri(
    risorse: Risorse,
    *,
    sud: float,
    ovest: float,
    nord: float,
    est: float,
    ref: str | None = None,
    operatore: str | None = None,
    testo: str | None = None,
) -> list[Sentiero]:
    dati = await da_supabase_o_overpass(
        risorse,
        "osm_cerca_sentieri",
        {"sud": sud, "ovest": ovest, "nord": nord, "est": est, "ref": ref, "operatore": operatore, "testo": testo},
        query_sentieri(
            risorse.config, sud=sud, ovest=ovest, nord=nord, est=est, ref=ref, operatore=operatore, testo=testo
        ),
    )
    return [sentiero_da_relation(el) for el in dati.get("elements", []) if el.get("type") == "relation"]


def _argomenti_attorno(
    *,
    lat: float,
    lon: float,
    raggio_m: int,
    ref: str | None,
    operatore: str | None,
    testo: str | None,
    partenza: Coord | None,
) -> dict[str, object]:
    return {
        "lat": lat,
        "lon": lon,
        "raggio_m": raggio_m,
        "ref": ref,
        "operatore": operatore,
        "testo": testo,
        "partenza_lat": partenza.lat if partenza else None,
        "partenza_lon": partenza.lon if partenza else None,
    }


def _sentieri(dati: OverpassResponse) -> list[Sentiero]:
    return [sentiero_da_relation(el) for el in dati.get("elements", []) if el.get("type") == "relation"]


async def cerca_sentieri_attorno(
    risorse: Risorse,
    *,
    lat: float,
    lon: float,
    raggio_m: int,
    ref: str | None = None,
    operatore: str | None = None,
    testo: str | None = None,
    partenza: Coord | None = None,
) -> list[Sentiero]:
    """Sentieri il cui tracciato passa entro `raggio_m` dal punto.

    Da Supabase arriva anche `distanza_km` dal tracciato (e `distanza_partenza_km`
    se si passa `partenza`); da Overpass restano None e il chiamante ripiega sul
    centroide.
    """
    dati = await da_supabase_o_overpass(
        risorse,
        "osm_sentieri_attorno",
        _argomenti_attorno(
            lat=lat, lon=lon, raggio_m=raggio_m, ref=ref, operatore=operatore, testo=testo, partenza=partenza
        ),
        query_sentieri_attorno(
            risorse.config, lat=lat, lon=lon, raggio_m=raggio_m, ref=ref, operatore=operatore, testo=testo
        ),
    )
    return _sentieri(dati)


async def cerca_ricoveri(risorse: Risorse, *, lat: float, lon: float, raggio_m: int) -> list[Ricovero]:
    dati = await da_supabase_o_overpass(
        risorse,
        "osm_cerca_ricoveri",
        {"lat": lat, "lon": lon, "raggio_m": raggio_m},
        query_ricoveri(risorse.config, lat=lat, lon=lon, raggio_m=raggio_m),
    )
    return _ricoveri(dati)


def _ricoveri(dati: OverpassResponse) -> list[Ricovero]:
    return [r for el in dati.get("elements", []) if el.get("tags") and (r := ricovero_da_element(el)) is not None]


async def cerca_sentieri_attorno_e_ricoveri(
    risorse: Risorse,
    *,
    lat: float,
    lon: float,
    raggio_sentieri_m: int,
    raggio_ricoveri_m: int,
    partenza: Coord | None = None,
) -> tuple[list[Sentiero], list[Ricovero]]:
    """Sentieri che passano vicino al punto e ricoveri nel raggio.

    Due RPC Supabase in parallelo, o una sola query Overpass: Overpass e' la fonte
    lenta (e serializzata dal semaforo), due query in fila pagherebbero due volte
    coda e round-trip.
    """
    if risorse.supabase is not None:
        da_sentieri, da_ricoveri = await asyncio.gather(
            risorse.supabase.rpc(
                "osm_sentieri_attorno",
                _argomenti_attorno(
                    lat=lat,
                    lon=lon,
                    raggio_m=raggio_sentieri_m,
                    ref=None,
                    operatore=None,
                    testo=None,
                    partenza=partenza,
                ),
            ),
            risorse.supabase.rpc("osm_cerca_ricoveri", {"lat": lat, "lon": lon, "raggio_m": raggio_ricoveri_m}),
        )
        if da_sentieri is not None and da_ricoveri is not None:
            return _sentieri(da_sentieri), _ricoveri(da_ricoveri)

    dati = await esegui(
        risorse,
        intestazione(risorse.config)
        + "("
        + _selettore_sentieri_attorno(lat=lat, lon=lon, raggio_m=raggio_sentieri_m)
        + _selettori_ricoveri(lat=lat, lon=lon, raggio_m=raggio_ricoveri_m)
        + ");"
        + "out tags center;",
    )
    sentieri: list[Sentiero] = []
    ricoveri: list[Ricovero] = []
    for el in dati.get("elements", []):
        if el.get("type") == "relation":
            sentieri.append(sentiero_da_relation(el))
        elif el.get("tags") and (r := ricovero_da_element(el)) is not None:
            ricoveri.append(r)
    return sentieri, ricoveri


async def leggi_sentiero(risorse: Risorse, osm_relation_id: int) -> Sentiero | None:
    dati = await da_supabase_o_overpass(
        risorse,
        "osm_leggi_sentiero",
        {"relation_id": osm_relation_id},
        query_relation(risorse.config, osm_relation_id),
        vuoto_va_su_overpass=True,
    )
    elementi = [el for el in dati.get("elements", []) if el.get("type") == "relation"]
    return sentiero_da_relation(elementi[0]) if elementi else None


async def leggi_geometria(risorse: Risorse, osm_relation_id: int) -> tuple[Sentiero, list[Coord]] | None:
    """Sentiero piu' la sua polilinea, in una sola chiamata.

    Da Supabase il tracciato arriva semplificato in fase di caricamento (10 m di
    tolleranza): il profilo altimetrico campiona comunque ogni 100 m, quindi il
    dislivello non cambia in modo apprezzabile.
    """
    dati = await da_supabase_o_overpass(
        risorse,
        "osm_leggi_geometria",
        {"relation_id": osm_relation_id},
        query_geometria(risorse.config, osm_relation_id),
        vuoto_va_su_overpass=True,
    )
    relazioni = [el for el in dati.get("elements", []) if el.get("type") == "relation"]
    if not relazioni:
        return None

    relazione = relazioni[0]
    if not ha_membri_way(relazione):
        return sentiero_da_relation(relazione), []
    return sentiero_da_relation(relazione), polilinea(relazione)


def _int_cache_campo(dati: dict[str, object], chiave: str) -> int | None:
    if chiave not in dati:
        return None
    valore = dati[chiave]
    if isinstance(valore, bool) or not isinstance(valore, (int, float, str)):
        return None
    try:
        return int(valore)
    except ValueError:
        return None


async def leggi_profilo(risorse: Risorse, osm_relation_id: int) -> ProfiloAltimetrico | None:
    if risorse.supabase is None:
        return None
    dati = await risorse.supabase.rpc_json("osm_leggi_profilo", {"relation_id": osm_relation_id})
    if not isinstance(dati, dict) or dati.get("lunghezza_km") is None:
        return None
    dislivello_positivo_m = _int_cache_campo(dati, "dislivello_positivo_m")
    dislivello_negativo_m = _int_cache_campo(dati, "dislivello_negativo_m")
    if dislivello_positivo_m is None or dislivello_negativo_m is None:
        return None
    punti_raw = dati.get("punti") or []
    punti = [
        PuntoQuotato(coord=Coord(lat=p["lat"], lon=p["lon"]), quota_m=float(p["quota_m"]))
        for p in punti_raw
        if isinstance(p, dict) and "lat" in p and "lon" in p and "quota_m" in p
    ]
    if len(punti) < 2:
        return None
    return ProfiloAltimetrico(
        punti=punti,
        lunghezza_km=float(dati["lunghezza_km"]),
        dislivello_positivo_m=dislivello_positivo_m,
        dislivello_negativo_m=dislivello_negativo_m,
        quota_minima_m=dati.get("quota_minima_m"),
        quota_massima_m=dati.get("quota_massima_m"),
        punti_quotati=dati.get("punti_quotati"),
        passo_effettivo_m=dati.get("passo_effettivo_m"),
    )

from __future__ import annotations

from trekking_mcp.geo import distanza_km
from trekking_mcp.models import (
    ETICHETTE_FASCIA_QUOTA,
    SOGLIE_FASCE_QUOTA_M,
    FasciaEsplorazione,
    FasciaQuota,
    Localita,
    Sentiero,
)
from trekking_mcp.sources.cime import seleziona_cime
from trekking_mcp.sources.rilevanza import chiave_rilevanza

_RAGGIO_ASSEGNAZIONE_SENTIERO_KM = 5.0


def fascia_da_quota(quota_m: int | None) -> FasciaQuota | None:
    if quota_m is None:
        return None
    for fascia, da, a in SOGLIE_FASCE_QUOTA_M:
        if quota_m < da:
            continue
        if a is None or quota_m < a:
            return fascia
    return None


def _limite_per_fascia(limite_totale: int) -> int:
    return max(2, limite_totale // 4)


def _fasce_vuote() -> list[FasciaEsplorazione]:
    return [
        FasciaEsplorazione(
            id=fascia,
            etichetta=ETICHETTE_FASCIA_QUOTA[fascia],
            quota_da_m=da,
            quota_a_m=a,
        )
        for fascia, da, a in SOGLIE_FASCE_QUOTA_M
    ]


def _cima_ha_sentiero_vicino(cima: Localita, sentieri: list[Sentiero]) -> bool:
    for s in sentieri:
        if s.centro is None:
            continue
        if distanza_km(cima.coord.lat, cima.coord.lon, s.centro.lat, s.centro.lon) <= _RAGGIO_ASSEGNAZIONE_SENTIERO_KM:
            return True
    return False


def _chiave_cima_esplorazione(c: Localita, *, collegata: bool) -> tuple[int, float, int]:
    return (
        0 if collegata else 1,
        c.distanza_km if c.distanza_km is not None else 0.0,
        -(c.quota_m or 0),
    )


def seleziona_cime_per_fasce(
    candidati: list[Localita],
    *,
    lat: float,
    lon: float,
    raggio_km: float,
    limite: int,
    quota_minima_m: int | None,
    sentieri: list[Sentiero] | None = None,
) -> tuple[list[FasciaEsplorazione], list[Localita], list[Localita]]:
    """Campiona cime per fascia; flat = unione campioni; terzo = tutte le cime quotate nel raggio."""
    nel_raggio = seleziona_cime(
        candidati,
        lat=lat,
        lon=lon,
        raggio_km=raggio_km,
        limite=10_000,
        quota_minima_m=quota_minima_m,
    )
    quotate = [c for c in nel_raggio if c.quota_m is not None]
    sentieri_eff = sentieri or []
    collegamento = {id(c): _cima_ha_sentiero_vicino(c, sentieri_eff) for c in quotate}
    buckets: dict[FasciaQuota, list[Localita]] = {f: [] for f, _, _ in SOGLIE_FASCE_QUOTA_M}
    for cima in quotate:
        fascia = fascia_da_quota(cima.quota_m)
        if fascia is None:
            continue
        buckets[fascia].append(cima)

    per_fascia = _limite_per_fascia(limite)
    fasce = _fasce_vuote()
    flat: list[Localita] = []
    for fascia_out in fasce:
        candidati_f = sorted(
            buckets[fascia_out.id],
            key=lambda c: _chiave_cima_esplorazione(c, collegata=collegamento[id(c)]),
        )
        scelti = candidati_f[:per_fascia]
        fascia_out.cime = scelti
        flat.extend(scelti)

    if len(flat) > limite:
        # Preferisci le fasce piu' alte: ritaglia dalle fasce basse.
        ordine = [
            FasciaQuota.ALTA_QUOTA,
            FasciaQuota.ALTA_MONTAGNA,
            FasciaQuota.MEDIA_MONTAGNA,
            FasciaQuota.COLLINA,
        ]
        tenuti: list[Localita] = []
        per_id = {f.id: list(f.cime) for f in fasce}
        for fid in ordine:
            for c in per_id[fid]:
                if len(tenuti) >= limite:
                    break
                tenuti.append(c)
            if len(tenuti) >= limite:
                break
        ids_tenuti = {id(c) for c in tenuti}
        for f in fasce:
            f.cime = [c for c in f.cime if id(c) in ids_tenuti]
        flat = tenuti

    return fasce, flat, quotate


def con_distanza(sentieri: list[Sentiero], *, lat: float, lon: float) -> list[Sentiero]:
    """Tiene la distanza dal tracciato se la fonte l'ha data, altrimenti usa il centroide."""
    out: list[Sentiero] = []
    for s in sentieri:
        if s.distanza_km is not None or s.centro is None:
            out.append(s)
        else:
            d = round(distanza_km(lat, lon, s.centro.lat, s.centro.lon), 1)
            out.append(s.model_copy(update={"distanza_km": d}))
    return out


def _assegna_fascia_sentiero(s: Sentiero, cime: list[Localita]) -> FasciaQuota | None:
    diretta = fascia_da_quota(s.quota_massima_m)
    if diretta is not None:
        return diretta
    if s.centro is None:
        return None
    migliore: tuple[float, FasciaQuota] | None = None
    for cima in cime:
        if cima.quota_m is None:
            continue
        fascia = fascia_da_quota(cima.quota_m)
        if fascia is None:
            continue
        d = distanza_km(s.centro.lat, s.centro.lon, cima.coord.lat, cima.coord.lon)
        if d > _RAGGIO_ASSEGNAZIONE_SENTIERO_KM:
            continue
        if migliore is None or d < migliore[0]:
            migliore = (d, fascia)
    return migliore[1] if migliore else None


def seleziona_sentieri_per_fasce(
    candidati: list[Sentiero],
    *,
    cime: list[Localita],
    lat: float,
    lon: float,
    limite: int,
) -> tuple[list[FasciaEsplorazione], list[Sentiero]]:
    """Assegna sentieri alle fasce (quota_massima o cima vicina); orphan solo nel flat.

    In ogni fascia i sentieri sono ordinati per rilevanza (rete, numerazione,
    distanza), non solo per vicinanza: vedi `sources/rilevanza.py`.
    """
    arricchiti = con_distanza(candidati, lat=lat, lon=lon)

    buckets: dict[FasciaQuota, list[Sentiero]] = {f: [] for f, _, _ in SOGLIE_FASCE_QUOTA_M}
    orfani: list[Sentiero] = []
    for s in arricchiti:
        fascia = _assegna_fascia_sentiero(s, cime)
        if fascia is None:
            orfani.append(s)
        else:
            buckets[fascia].append(s)

    per_fascia = _limite_per_fascia(limite)
    fasce = _fasce_vuote()
    flat: list[Sentiero] = []
    for fascia_out in fasce:
        scelti = sorted(buckets[fascia_out.id], key=chiave_rilevanza)[:per_fascia]
        fascia_out.sentieri = scelti
        flat.extend(scelti)

    orfani_ord = sorted(orfani, key=chiave_rilevanza)
    for s in orfani_ord:
        if len(flat) >= limite:
            break
        flat.append(s)

    if len(flat) > limite:
        flat = flat[:limite]

    return fasce, flat


def unisci_fasce_cime_sentieri(
    fasce_cime: list[FasciaEsplorazione],
    fasce_sentieri: list[FasciaEsplorazione],
) -> list[FasciaEsplorazione]:
    """Combina cime e sentieri gia' campionati nelle stesse fasce (stesso ordine)."""
    by_sent = {f.id: f for f in fasce_sentieri}
    out: list[FasciaEsplorazione] = []
    for fc in fasce_cime:
        fs = by_sent.get(fc.id)
        out.append(
            FasciaEsplorazione(
                id=fc.id,
                etichetta=fc.etichetta,
                quota_da_m=fc.quota_da_m,
                quota_a_m=fc.quota_a_m,
                cime=list(fc.cime),
                sentieri=list(fs.sentieri) if fs else [],
            )
        )
    return out

"""Ordinamento dei sentieri per rilevanza, non solo per vicinanza.

OSM non dice quali sentieri sono "famosi". Ordinare solo per distanza fa vincere
i tratti brevi e minori vicino al punto di ricerca: nel Biellese, intorno a
Oropa, i raccordi locali passavano davanti al GTA o al Sentiero Italia, che
sono il modo classico per salire al Mucrone.

Qui si usano i segnali che i tag OSM danno davvero:

- `network`: iwn/nwn (itinerari internazionali e nazionali, es. GTA, Sentiero
  Italia) > rwn (regionali) > lwn (locali);
- `ref` presente: sentiero numerato e segnato;
- nome o estremi `from`/`to` presenti: itinerario descritto;
- il toponimo cercato compare nei tag (bonus, non filtro).

La distanza resta nel punteggio: ogni `KM_PER_PUNTO` km dal punto di ricerca
(e dalla partenza, se nota) costano un punto di importanza.
"""

from __future__ import annotations

from collections.abc import Sequence

from trekking_mcp.models import Sentiero

PESO_RETE: dict[str, float] = {"iwn": 3.0, "nwn": 3.0, "rwn": 2.0, "lwn": 1.0}
PESO_REF = 1.0
PESO_DESCRITTO = 0.5
PESO_TESTO = 1.0
KM_PER_PUNTO = 5.0


def importanza(s: Sentiero, *, testo: str | None = None) -> float:
    """Punteggio dai soli tag, indipendente dal punto di ricerca."""
    punti = PESO_RETE.get((s.rete or "").strip().casefold(), 0.0)
    if s.ref:
        punti += PESO_REF
    if s.nome or (s.da and s.a):
        punti += PESO_DESCRITTO
    if testo and testo.strip():
        ago = testo.strip().casefold()
        if any(ago in campo.casefold() for campo in (s.nome, s.da, s.a) if campo):
            punti += PESO_TESTO
    return punti


def punteggio(s: Sentiero, *, testo: str | None = None) -> float:
    """Importanza meno la penalita' di distanza (dal punto e dalla partenza)."""
    penalita = 0.0
    if s.distanza_km is not None:
        penalita += s.distanza_km / KM_PER_PUNTO
    if s.distanza_partenza_km is not None:
        penalita += s.distanza_partenza_km / KM_PER_PUNTO
    return importanza(s, testo=testo) - penalita


def chiave_rilevanza(s: Sentiero, *, testo: str | None = None) -> tuple[bool, float, float, bool, str]:
    """Chiave di `sorted`: prima i piu' rilevanti, a parita' i piu' vicini."""
    senza_distanza = s.distanza_km is None
    return (
        senza_distanza,
        -round(punteggio(s, testo=testo), 3),
        s.distanza_km if s.distanza_km is not None else 0.0,
        s.ref is None,
        s.ref or "",
    )


def ordina_per_rilevanza(sentieri: Sequence[Sentiero], *, testo: str | None = None) -> list[Sentiero]:
    return sorted(sentieri, key=lambda s: chiave_rilevanza(s, testo=testo))

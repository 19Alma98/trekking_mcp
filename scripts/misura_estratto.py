#!/usr/bin/env python3
# /// script
# requires-python = ">=3.11"
# dependencies = ["osmium>=4.0", "psycopg[binary]>=3.2"]
# ///
"""Misura quanto pesano, in Postgres/PostGIS, i dati OSM che servono al server.

Domanda a cui risponde: se sentieri, ricoveri e luoghi stessero in un database
(es. Supabase, piano gratuito da 500 MB), quanto spazio occuperebbero? Con e
senza tracciati, con tracciati completi o semplificati.

Non fa parte del server e non gira in CI: lo lancia il workflow
`.github/workflows/misura-estratto.yml`. In locale servono `osmium` (CLI) e un
Postgres con PostGIS e pg_trgm::

    osmium tags-filter italy.osm.pbf r/route=hiking -o sentieri.osm.pbf
    osmium tags-filter italy.osm.pbf \\
        nw/tourism=alpine_hut,wilderness_hut n/amenity=shelter \\
        nw/natural=peak,saddle nw/place=village,hamlet,town,locality,isolated_dwelling \\
        -o punti.osm.pbf
    uv run scripts/misura_estratto.py --sentieri sentieri.osm.pbf --punti punti.osm.pbf \\
        --originale italy.osm.pbf --dsn postgresql://postgres:postgres@localhost/postgres

Lo schema ricalca i campi che il server legge oggi da Overpass (`sources/overpass.py`,
`sources/luoghi_simili.py`), con gli indici che servirebbero alle stesse query:
le dimensioni includono quindi anche gli indici, non solo i dati.

Dati (c) contributori OpenStreetMap, licenza ODbL.
"""

from __future__ import annotations

import argparse
import json
import os
import sys
import time
from array import array
from collections.abc import Iterator
from pathlib import Path
from typing import Any

import osmium
import psycopg

TIPI_RICOVERO = {"alpine_hut", "wilderness_hut"}
TIPI_LUOGO = {
    "natural": {"peak", "saddle"},
    "tourism": {"alpine_hut", "wilderness_hut"},
    "place": {"village", "hamlet", "town", "locality", "isolated_dwelling"},
}
METRI_PER_GRADO = 111_320.0

SCHEMA = """
DROP TABLE IF EXISTS sentieri, sentieri_tracciato, sentieri_tracciato_semplificato, ricoveri, luoghi;
CREATE EXTENSION IF NOT EXISTS postgis;
CREATE EXTENSION IF NOT EXISTS pg_trgm;

CREATE TABLE sentieri (
    osm_id bigint PRIMARY KEY,
    ref text, nome text, da text, a text, operatore text, rete text,
    sac_scale text, visibilita text, distanza text, descrizione text,
    centro geometry(Point, 4326)
);
CREATE TABLE sentieri_tracciato (
    osm_id bigint PRIMARY KEY,
    geom geometry(MultiLineString, 4326) NOT NULL
);
CREATE TABLE ricoveri (
    osm_tipo char(1) NOT NULL, osm_id bigint NOT NULL,
    nome text, tipo text NOT NULL, quota text, posti text, telefono text, sito text,
    geom geometry(Point, 4326) NOT NULL,
    PRIMARY KEY (osm_tipo, osm_id)
);
CREATE TABLE luoghi (
    osm_tipo char(1) NOT NULL, osm_id bigint NOT NULL,
    nome text NOT NULL, tipo text NOT NULL, quota text,
    geom geometry(Point, 4326) NOT NULL,
    PRIMARY KEY (osm_tipo, osm_id)
);
"""

INDICI = """
CREATE INDEX ON sentieri USING gist (centro);
CREATE INDEX ON sentieri (ref);
CREATE INDEX ON sentieri USING gin (nome gin_trgm_ops);
CREATE INDEX ON sentieri_tracciato USING gist (geom);
CREATE INDEX ON sentieri_tracciato_semplificato USING gist (geom);
CREATE INDEX ON ricoveri USING gist (geom);
CREATE INDEX ON luoghi USING gist (geom);
CREATE INDEX ON luoghi USING gin (nome gin_trgm_ops);
"""

TABELLE = ("sentieri", "sentieri_tracciato", "sentieri_tracciato_semplificato", "ricoveri", "luoghi")


def _copy_valore(valore: object) -> str:
    """Un campo nel formato testo di COPY."""
    if valore is None:
        return r"\N"
    testo = str(valore)
    return testo.replace("\\", "\\\\").replace("\t", "\\t").replace("\n", "\\n").replace("\r", "\\r")


def _riga(*valori: object) -> str:
    return "\t".join(_copy_valore(v) for v in valori) + "\n"


def _punto(lon: float, lat: float) -> str:
    return f"SRID=4326;POINT({lon:.7f} {lat:.7f})"


def leggi_sentieri(percorso: Path) -> tuple[list[str], list[str], dict[str, int]]:
    """Relation `route=hiking` e geometria delle loro way, in un solo passaggio.

    Nel PBF le way vengono prima delle relation: si tengono in memoria le
    coordinate di tutte le way del file filtrato (che contiene solo quelle
    referenziate dai sentieri), poi si compone il tracciato di ogni relation.
    """
    coord_way: dict[int, array[float]] = {}
    righe_sentieri: list[str] = []
    righe_tracciati: list[str] = []
    stat = {"relation": 0, "relation_con_tracciato": 0, "way": 0, "superroute": 0}

    for obj in osmium.FileProcessor(str(percorso)).with_locations():
        if obj.is_way():
            punti = array("d")
            for nodo in obj.nodes:
                if nodo.location.valid():
                    punti.append(nodo.location.lon)
                    punti.append(nodo.location.lat)
            if len(punti) >= 4:
                coord_way[obj.id] = punti
                stat["way"] += 1
        elif obj.is_relation():
            tags = obj.tags
            if tags.get("route") != "hiking" or tags.get("type") != "route":
                continue
            stat["relation"] += 1
            righe_sentieri.append(
                _riga(
                    obj.id,
                    tags.get("ref"),
                    tags.get("name"),
                    tags.get("from"),
                    tags.get("to"),
                    tags.get("operator"),
                    tags.get("network"),
                    tags.get("sac_scale"),
                    tags.get("trail_visibility"),
                    tags.get("distance"),
                    tags.get("description"),
                    None,
                )
            )
            linee = []
            for membro in obj.members:
                if membro.type == "r":
                    stat["superroute"] += 1
                if membro.type != "w" or membro.ref not in coord_way:
                    continue
                c = coord_way[membro.ref]
                linee.append("(" + ",".join(f"{c[i]:.7f} {c[i + 1]:.7f}" for i in range(0, len(c), 2)) + ")")
            if linee:
                stat["relation_con_tracciato"] += 1
                righe_tracciati.append(_riga(obj.id, "SRID=4326;MULTILINESTRING(" + ",".join(linee) + ")"))

    return righe_sentieri, righe_tracciati, stat


def _centro(obj: Any) -> tuple[float, float] | None:
    if obj.is_node():
        if not obj.location.valid():
            return None
        return obj.location.lon, obj.location.lat
    validi = [(n.location.lon, n.location.lat) for n in obj.nodes if n.location.valid()]
    if not validi:
        return None
    return sum(p[0] for p in validi) / len(validi), sum(p[1] for p in validi) / len(validi)


def _tipo_luogo(tags: Any) -> str | None:
    for chiave, valori in TIPI_LUOGO.items():
        valore = tags.get(chiave)
        if valore in valori:
            return str(valore)
    return None


def leggi_punti(percorso: Path) -> tuple[list[str], list[str], dict[str, int]]:
    """Ricoveri (come `query_ricoveri`) e luoghi nominabili (come `query_luoghi_bbox`)."""
    ricoveri: list[str] = []
    luoghi: list[str] = []
    stat = {"ricoveri": 0, "luoghi": 0}

    for obj in osmium.FileProcessor(str(percorso)).with_locations():
        if not (obj.is_node() or obj.is_way()):
            continue
        tags = obj.tags
        if not len(tags):
            continue
        osm_tipo = "n" if obj.is_node() else "w"

        turismo = tags.get("tourism")
        e_ricovero = turismo in TIPI_RICOVERO or (
            obj.is_node() and tags.get("amenity") == "shelter" and tags.get("shelter_type") == "basic_hut"
        )
        tipo_luogo = _tipo_luogo(tags)
        if not e_ricovero and not (tipo_luogo and tags.get("name")):
            continue

        centro = _centro(obj)
        if centro is None:
            continue
        geom = _punto(*centro)

        if e_ricovero:
            stat["ricoveri"] += 1
            ricoveri.append(
                _riga(
                    osm_tipo,
                    obj.id,
                    tags.get("name"),
                    turismo if turismo in TIPI_RICOVERO else "shelter",
                    tags.get("ele"),
                    tags.get("beds") or tags.get("capacity"),
                    tags.get("phone") or tags.get("contact:phone"),
                    tags.get("website") or tags.get("contact:website"),
                    geom,
                )
            )
        if tipo_luogo and tags.get("name"):
            stat["luoghi"] += 1
            luoghi.append(_riga(osm_tipo, obj.id, tags.get("name"), tipo_luogo, tags.get("ele"), geom))

    return ricoveri, luoghi, stat


def _blocchi(righe: list[str], dimensione: int = 5000) -> Iterator[str]:
    for i in range(0, len(righe), dimensione):
        yield "".join(righe[i : i + dimensione])


def carica(conn: psycopg.Connection[Any], tabella: str, colonne: str, righe: list[str]) -> None:
    with conn.cursor() as cur, cur.copy(f"COPY {tabella} ({colonne}) FROM STDIN") as copia:
        for blocco in _blocchi(righe):
            copia.write(blocco)


def _mb(byte: int) -> float:
    return round(byte / (1024 * 1024), 1)


def misura(conn: psycopg.Connection[Any]) -> dict[str, dict[str, float | int]]:
    esito: dict[str, dict[str, float | int]] = {}
    with conn.cursor() as cur:
        for tabella in TABELLE:
            cur.execute(
                "SELECT count(*), pg_relation_size(%s::regclass), pg_total_relation_size(%s::regclass), "
                "pg_indexes_size(%s::regclass) FROM " + tabella,
                (tabella, tabella, tabella),
            )
            righe, dati, totale, indici = cur.fetchone()  # type: ignore[misc]
            esito[tabella] = {
                "righe": righe,
                "dati_mb": _mb(dati),
                "indici_mb": _mb(indici),
                "totale_mb": _mb(totale),
            }
        for tabella in ("sentieri_tracciato", "sentieri_tracciato_semplificato"):
            cur.execute(f"SELECT coalesce(sum(ST_NPoints(geom)), 0) FROM {tabella}")
            esito[tabella]["vertici"] = int(cur.fetchone()[0])  # type: ignore[index]
        cur.execute("SELECT round(coalesce(sum(ST_Length(geom::geography)), 0) / 1000) FROM sentieri_tracciato")
        esito["sentieri_tracciato"]["km_totali"] = int(cur.fetchone()[0])  # type: ignore[index]
    return esito


def scenari(tabelle: dict[str, dict[str, float | int]]) -> dict[str, float]:
    def somma(*nomi: str) -> float:
        return round(sum(float(tabelle[n]["totale_mb"]) for n in nomi), 1)

    base = ("sentieri", "ricoveri")
    return {
        "sentieri + ricoveri (senza tracciati)": somma(*base),
        "sentieri + ricoveri + luoghi": somma(*base, "luoghi"),
        "+ luoghi + tracciati semplificati": somma(*base, "luoghi", "sentieri_tracciato_semplificato"),
        "+ luoghi + tracciati completi": somma(*base, "luoghi", "sentieri_tracciato"),
        "sentieri + ricoveri + tracciati semplificati (senza luoghi)": somma(*base, "sentieri_tracciato_semplificato"),
    }


def rapporto_markdown(report: dict[str, Any]) -> str:
    righe = [
        "## Misura estratto OSM",
        "",
        f"Regione: `{report['regione']}` · tolleranza semplificazione: {report['tolleranza_m']} m · "
        f"durata: {report['durata_s']} s",
        "",
        "### File PBF",
        "",
        "| File | MB |",
        "|---|---:|",
        *(f"| {nome} | {mb} |" for nome, mb in report["pbf_mb"].items()),
        "",
        "### Tabelle (dati + indici)",
        "",
        "| Tabella | Righe | Dati MB | Indici MB | Totale MB | Vertici |",
        "|---|---:|---:|---:|---:|---:|",
    ]
    for nome, t in report["tabelle"].items():
        righe.append(
            f"| {nome} | {t['righe']} | {t['dati_mb']} | {t['indici_mb']} | {t['totale_mb']} | {t.get('vertici', '')} |"
        )
    righe += [
        "",
        f"Lunghezza totale dei tracciati: **{report['tabelle']['sentieri_tracciato']['km_totali']} km** "
        f"(le way condivise da piu' sentieri contano una volta per sentiero).",
        "",
        "### Scenari",
        "",
        "| Contenuto | MB |",
        "|---|---:|",
        *(f"| {nome} | {mb} |" for nome, mb in report["scenari_mb"].items()),
        "",
        f"Statistiche di lettura: `{json.dumps(report['statistiche'])}`",
        "",
        "Supabase aggiunge al conteggio dello spazio anche i propri schemi di sistema e il WAL: "
        "considerare un margine rispetto ai 500 MB del piano gratuito.",
    ]
    return "\n".join(righe) + "\n"


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--sentieri", type=Path, required=True, help="PBF filtrato con r/route=hiking")
    parser.add_argument("--punti", type=Path, required=True, help="PBF filtrato con ricoveri e luoghi")
    parser.add_argument("--originale", type=Path, help="PBF di partenza, solo per riportarne la dimensione")
    parser.add_argument("--dsn", default=os.getenv("DATABASE_URL", "postgresql://postgres:postgres@localhost/postgres"))
    parser.add_argument("--regione", default="europe/italy")
    parser.add_argument("--tolleranza-m", type=float, default=5.0, help="Tolleranza di semplificazione (metri)")
    parser.add_argument("--json", type=Path, help="Dove scrivere il report JSON")
    parser.add_argument("--markdown", type=Path, help="Dove scrivere il report Markdown")
    args = parser.parse_args()

    avvio = time.monotonic()
    pbf = {"sentieri": args.sentieri, "punti": args.punti}
    if args.originale:
        pbf = {"originale": args.originale, **pbf}

    print("lettura sentieri...", file=sys.stderr)
    righe_sentieri, righe_tracciati, stat_sentieri = leggi_sentieri(args.sentieri)
    print(f"  {stat_sentieri}", file=sys.stderr)
    print("lettura ricoveri e luoghi...", file=sys.stderr)
    righe_ricoveri, righe_luoghi, stat_punti = leggi_punti(args.punti)
    print(f"  {stat_punti}", file=sys.stderr)

    with psycopg.connect(args.dsn, autocommit=True) as conn:
        conn.execute(SCHEMA)
        print("caricamento...", file=sys.stderr)
        carica(
            conn,
            "sentieri",
            "osm_id, ref, nome, da, a, operatore, rete, sac_scale, visibilita, distanza, descrizione, centro",
            righe_sentieri,
        )
        carica(conn, "sentieri_tracciato", "osm_id, geom", righe_tracciati)
        carica(conn, "ricoveri", "osm_tipo, osm_id, nome, tipo, quota, posti, telefono, sito, geom", righe_ricoveri)
        carica(conn, "luoghi", "osm_tipo, osm_id, nome, tipo, quota, geom", righe_luoghi)

        # Centro come lo restituisce Overpass con `out center`: il centro del riquadro.
        conn.execute(
            "UPDATE sentieri s SET centro = ST_Centroid(ST_Envelope(t.geom)) "
            "FROM sentieri_tracciato t WHERE t.osm_id = s.osm_id"
        )
        gradi = args.tolleranza_m / METRI_PER_GRADO
        conn.execute(
            "CREATE TABLE sentieri_tracciato_semplificato AS "
            "SELECT osm_id, ST_Multi(ST_SimplifyPreserveTopology(geom, %s))::geometry(MultiLineString, 4326) AS geom "
            "FROM sentieri_tracciato",
            (gradi,),
        )
        conn.execute("ALTER TABLE sentieri_tracciato_semplificato ADD PRIMARY KEY (osm_id)")
        print("indici...", file=sys.stderr)
        conn.execute(INDICI)
        for tabella in TABELLE:
            conn.execute(f"VACUUM (FULL, ANALYZE) {tabella}")
        tabelle = misura(conn)

    report: dict[str, Any] = {
        "regione": args.regione,
        "tolleranza_m": args.tolleranza_m,
        "durata_s": round(time.monotonic() - avvio),
        "pbf_mb": {nome: _mb(p.stat().st_size) for nome, p in pbf.items()},
        "tabelle": tabelle,
        "scenari_mb": scenari(tabelle),
        "statistiche": {**stat_sentieri, **stat_punti},
    }
    testo = rapporto_markdown(report)
    print(testo)
    if args.json:
        args.json.write_text(json.dumps(report, indent=2, ensure_ascii=False), encoding="utf-8")
    if args.markdown:
        args.markdown.write_text(testo, encoding="utf-8")
    if sommario := os.getenv("GITHUB_STEP_SUMMARY"):
        with open(sommario, "a", encoding="utf-8") as f:
            f.write(testo)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

#!/usr/bin/env python3
# /// script
# requires-python = ">=3.11"
# dependencies = ["osmium>=4.0", "psycopg[binary]>=3.2"]
# ///
"""Carica sentieri, ricoveri e luoghi OSM in Postgres/PostGIS (Supabase).

Lo lancia ogni giorno `.github/workflows/carica-osm.yml`; in locale::

    osmium tags-filter italy.osm.pbf r/route=hiking -o sentieri.osm.pbf
    osmium tags-filter italy.osm.pbf \\
        nw/tourism=alpine_hut,wilderness_hut n/amenity=shelter \\
        nw/natural=peak,saddle nw/place=village,hamlet,town,locality,isolated_dwelling \\
        -o punti.osm.pbf
    DATABASE_URL=postgresql://... uv run scripts/carica_osm.py \\
        --sentieri sentieri.osm.pbf --punti punti.osm.pbf

Come funziona, e perche':

- **Scambio di schema.** Tutto viene caricato in `osm_nuovo`; solo alla fine,
  in una transazione, `osm` diventa `osm_vecchio` e `osm_nuovo` diventa `osm`.
  Chi interroga vede sempre o i dati di ieri o quelli di oggi, mai una via di
  mezzo. Le funzioni RPC (migrazione in `supabase/migrations/`) risolvono i
  nomi `osm.*` a ogni chiamata, quindi seguono lo scambio da sole.
- **Tracciati semplificati in caricamento.** I tracciati completi non toccano
  mai le tabelle definitive: arrivano a blocchi in una tabella temporanea,
  vengono semplificati (`--tolleranza-m`, in metri, su proiezione ETRS89-LAEA)
  e la tabella temporanea si svuota. Cosi' il picco di spazio resta quello
  dei dati semplificati, che conta per i 500 MB del piano gratuito.
- **Controllo prima dello scambio.** Se i sentieri nuovi sono molto meno di
  quelli in uso (estratto troncato, filtro sbagliato) lo scambio non avviene,
  salvo `--forza`.
- **Tag, non colonne.** Ogni elemento conserva i tag che il server legge, in
  `jsonb` con le chiavi OSM originali: le funzioni RPC restituiscono JSON con
  la forma di Overpass, e il server riusa i convertitori che ha gia'.

Per la connessione da GitHub Actions usare la stringa del **Session pooler** di
Supabase: la connessione diretta e' solo IPv6, che i runner non hanno.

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
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import osmium
import psycopg

SCHEMA_NUOVO = "osm_nuovo"
SCHEMA_ATTIVO = "osm"
SCHEMA_VECCHIO = "osm_vecchio"

TAG_SENTIERO = ("ref", "name", "from", "to", "operator", "network", "sac_scale", "trail_visibility", "distance")
TAG_DESCRIZIONE = "description"
TAG_RICOVERO = (
    "tourism",
    "amenity",
    "shelter_type",
    "name",
    "ele",
    "beds",
    "capacity",
    "phone",
    "contact:phone",
    "website",
    "contact:website",
)
TAG_LUOGO = ("name", "natural", "tourism", "place", "ele", "ele:m")

TIPI_RICOVERO = {"alpine_hut", "wilderness_hut"}
TIPI_LUOGO = {
    "natural": {"peak", "saddle"},
    "tourism": {"alpine_hut", "wilderness_hut"},
    "place": {"village", "hamlet", "town", "locality", "isolated_dwelling"},
}

DESCRIZIONE_MAX = 500
BLOCCO_TRACCIATI = 2000
QUOTA_MINIMA_DEFAULT = 0.9

TABELLE = f"""
DROP SCHEMA IF EXISTS {SCHEMA_NUOVO} CASCADE;
CREATE SCHEMA {SCHEMA_NUOVO};
SET search_path TO {SCHEMA_NUOVO}, extensions, public;

CREATE TABLE sentieri (
    osm_id bigint PRIMARY KEY,
    tags jsonb NOT NULL,
    centro geometry(Point, 4326),
    lunghezza_m double precision
);
CREATE TABLE sentieri_tracciato (
    osm_id bigint PRIMARY KEY,
    geom geometry(MultiLineString, 4326) NOT NULL
);
CREATE TABLE ricoveri (
    osm_tipo char(1) NOT NULL,
    osm_id bigint NOT NULL,
    tags jsonb NOT NULL,
    geom geometry(Point, 4326) NOT NULL,
    PRIMARY KEY (osm_tipo, osm_id)
);
CREATE TABLE luoghi (
    osm_tipo char(1) NOT NULL,
    osm_id bigint NOT NULL,
    tags jsonb NOT NULL,
    geom geometry(Point, 4326) NOT NULL,
    PRIMARY KEY (osm_tipo, osm_id)
);
CREATE TABLE meta (
    chiave text PRIMARY KEY,
    valore jsonb NOT NULL
);
CREATE TEMP TABLE tracciato_grezzo (
    osm_id bigint NOT NULL,
    geom geometry(MultiLineString, 4326) NOT NULL
);
"""

INDICI = f"""
SET search_path TO {SCHEMA_NUOVO}, extensions, public;
CREATE INDEX sentieri_ref ON sentieri ((tags ->> 'ref'));
CREATE INDEX sentieri_centro ON sentieri USING gist (centro);
CREATE INDEX sentieri_tracciato_geom ON sentieri_tracciato USING gist (geom);
CREATE INDEX ricoveri_geog ON ricoveri USING gist ((geom::geography));
CREATE INDEX luoghi_geom ON luoghi USING gist (geom);
GRANT USAGE ON SCHEMA {SCHEMA_NUOVO} TO anon, authenticated;
GRANT SELECT ON ALL TABLES IN SCHEMA {SCHEMA_NUOVO} TO anon, authenticated;
"""


def log(messaggio: str) -> None:
    print(f"[{datetime.now(UTC):%H:%M:%S}] {messaggio}", file=sys.stderr, flush=True)


def _copy_valore(valore: object) -> str:
    """Un campo nel formato testo di COPY."""
    if valore is None:
        return r"\N"
    testo = str(valore)
    return testo.replace("\\", "\\\\").replace("\t", "\\t").replace("\n", "\\n").replace("\r", "\\r")


def _riga(*valori: object) -> str:
    return "\t".join(_copy_valore(v) for v in valori) + "\n"


def _tags(tags: Any, chiavi: tuple[str, ...]) -> str:
    scelti = {k: tags.get(k) for k in chiavi if tags.get(k) is not None}
    return json.dumps(scelti, ensure_ascii=False, separators=(",", ":"))


def _punto(lon: float, lat: float) -> str:
    return f"SRID=4326;POINT({lon:.7f} {lat:.7f})"


def leggi_sentieri(percorso: Path) -> tuple[list[str], list[str], dict[str, int]]:
    """Relation `route=hiking` (righe per `sentieri`) e loro tracciati completi (EWKT).

    Nel PBF le way precedono le relation: si tengono le coordinate delle way del
    file filtrato, che contiene solo quelle referenziate dai sentieri.
    """
    coord_way: dict[int, array[float]] = {}
    sentieri: list[str] = []
    tracciati: list[str] = []
    stat = {"sentieri": 0, "sentieri_con_tracciato": 0}

    for obj in osmium.FileProcessor(str(percorso)).with_locations():
        if obj.is_way():
            punti = array("d")
            for nodo in obj.nodes:
                if nodo.location.valid():
                    punti.append(nodo.location.lon)
                    punti.append(nodo.location.lat)
            if len(punti) >= 4:
                coord_way[obj.id] = punti
        elif obj.is_relation():
            tags = obj.tags
            if tags.get("route") != "hiking" or tags.get("type") != "route":
                continue
            stat["sentieri"] += 1
            scelti = {k: tags.get(k) for k in TAG_SENTIERO if tags.get(k) is not None}
            if descrizione := tags.get(TAG_DESCRIZIONE):
                scelti[TAG_DESCRIZIONE] = descrizione[:DESCRIZIONE_MAX]
            sentieri.append(_riga(obj.id, json.dumps(scelti, ensure_ascii=False, separators=(",", ":"))))

            linee = []
            for membro in obj.members:
                if membro.type != "w" or membro.ref not in coord_way:
                    continue
                c = coord_way[membro.ref]
                linee.append("(" + ",".join(f"{c[i]:.7f} {c[i + 1]:.7f}" for i in range(0, len(c), 2)) + ")")
            if linee:
                stat["sentieri_con_tracciato"] += 1
                tracciati.append(_riga(obj.id, "SRID=4326;MULTILINESTRING(" + ",".join(linee) + ")"))

    return sentieri, tracciati, stat


def _centro(obj: Any) -> tuple[float, float] | None:
    if obj.is_node():
        return (obj.location.lon, obj.location.lat) if obj.location.valid() else None
    validi = [(n.location.lon, n.location.lat) for n in obj.nodes if n.location.valid()]
    if not validi:
        return None
    return sum(p[0] for p in validi) / len(validi), sum(p[1] for p in validi) / len(validi)


def _e_luogo(tags: Any) -> bool:
    if not tags.get("name"):
        return False
    return any(tags.get(chiave) in valori for chiave, valori in TIPI_LUOGO.items())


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
        e_ricovero = tags.get("tourism") in TIPI_RICOVERO or (
            obj.is_node() and tags.get("amenity") == "shelter" and tags.get("shelter_type") == "basic_hut"
        )
        e_luogo = _e_luogo(tags)
        if not (e_ricovero or e_luogo):
            continue
        centro = _centro(obj)
        if centro is None:
            continue
        osm_tipo = "n" if obj.is_node() else "w"
        geom = _punto(*centro)
        if e_ricovero:
            stat["ricoveri"] += 1
            ricoveri.append(_riga(osm_tipo, obj.id, _tags(tags, TAG_RICOVERO), geom))
        if e_luogo:
            stat["luoghi"] += 1
            luoghi.append(_riga(osm_tipo, obj.id, _tags(tags, TAG_LUOGO), geom))

    return ricoveri, luoghi, stat


def data_estratto(percorso: Path) -> str | None:
    """Timestamp di replica scritto da Geofabrik nell'header del PBF, se c'e'."""
    try:
        lettore = osmium.io.Reader(str(percorso), osmium.osm.osm_entity_bits.NOTHING)
        try:
            valore = lettore.header().get("osmosis_replication_timestamp")
        finally:
            lettore.close()
    except Exception:
        return None
    return valore or None


def _blocchi(righe: list[str], dimensione: int) -> Iterator[list[str]]:
    for i in range(0, len(righe), dimensione):
        yield righe[i : i + dimensione]


def copia(conn: psycopg.Connection[Any], tabella: str, colonne: str, righe: list[str]) -> None:
    with conn.cursor() as cur, cur.copy(f"COPY {tabella} ({colonne}) FROM STDIN") as flusso:
        for blocco in _blocchi(righe, 5000):
            flusso.write("".join(blocco))


def carica_tracciati(conn: psycopg.Connection[Any], tracciati: list[str], tolleranza_m: float) -> None:
    """Tracciati a blocchi: grezzi nella tabella temporanea, semplificati nella definitiva."""
    for numero, blocco in enumerate(_blocchi(tracciati, BLOCCO_TRACCIATI), start=1):
        copia(conn, "tracciato_grezzo", "osm_id, geom", blocco)
        conn.execute(
            """
            INSERT INTO sentieri_tracciato (osm_id, geom)
            SELECT osm_id,
                   ST_Multi(ST_SnapToGrid(
                       ST_Transform(ST_SimplifyPreserveTopology(ST_Transform(geom, 3035), %s), 4326),
                       0.0000001
                   ))
            FROM tracciato_grezzo
            """,
            (tolleranza_m,),
        )
        # Centro come lo restituisce Overpass con `out center`: il centro del
        # riquadro, calcolato sul tracciato completo.
        conn.execute(
            """
            UPDATE sentieri s SET centro = ST_SnapToGrid(ST_Centroid(ST_Envelope(g.geom)), 0.0000001)
            FROM tracciato_grezzo g WHERE g.osm_id = s.osm_id
            """
        )
        conn.execute("TRUNCATE tracciato_grezzo")
        if numero % 5 == 0:
            log(f"  tracciati: {numero * BLOCCO_TRACCIATI} / {len(tracciati)}")


def conteggi_attivi(conn: psycopg.Connection[Any]) -> dict[str, int] | None:
    """Conteggi dei dati in uso, letti da `osm.meta`; None al primo caricamento."""
    esiste = conn.execute("SELECT to_regclass(%s)", (f"{SCHEMA_ATTIVO}.meta",)).fetchone()
    if not esiste or esiste[0] is None:
        return None
    riga = conn.execute(f"SELECT valore FROM {SCHEMA_ATTIVO}.meta WHERE chiave = 'conteggi'").fetchone()
    return dict(riga[0]) if riga else None


def scambia(conn: psycopg.Connection[Any]) -> None:
    """`osm_nuovo` diventa `osm` in una transazione; il vecchio schema si elimina dopo."""
    with conn.transaction():
        conn.execute("SET LOCAL lock_timeout = '30s'")
        conn.execute(f"DROP SCHEMA IF EXISTS {SCHEMA_VECCHIO} CASCADE")
        attivo = conn.execute("SELECT 1 FROM pg_namespace WHERE nspname = %s", (SCHEMA_ATTIVO,)).fetchone()
        if attivo:
            conn.execute(f"ALTER SCHEMA {SCHEMA_ATTIVO} RENAME TO {SCHEMA_VECCHIO}")
        conn.execute(f"ALTER SCHEMA {SCHEMA_NUOVO} RENAME TO {SCHEMA_ATTIVO}")
    conn.execute(f"DROP SCHEMA IF EXISTS {SCHEMA_VECCHIO} CASCADE")


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--sentieri", type=Path, required=True, help="PBF filtrato con r/route=hiking")
    parser.add_argument("--punti", type=Path, required=True, help="PBF filtrato con ricoveri e luoghi")
    parser.add_argument("--dsn", default=os.getenv("DATABASE_URL"), help="Default: $DATABASE_URL")
    parser.add_argument("--regione", default="europe/italy", help="Solo per i metadati")
    parser.add_argument("--tolleranza-m", type=float, default=10.0, help="Semplificazione dei tracciati, in metri")
    parser.add_argument(
        "--quota-minima",
        type=float,
        default=QUOTA_MINIMA_DEFAULT,
        help="Non scambiare se i sentieri nuovi sono meno di questa frazione di quelli in uso",
    )
    parser.add_argument("--forza", action="store_true", help="Scambia anche se il controllo dei conteggi fallisce")
    parser.add_argument("--senza-scambio", action="store_true", help="Carica in osm_nuovo e si ferma (per prove)")
    args = parser.parse_args()
    if not args.dsn:
        parser.error("serve --dsn o DATABASE_URL")

    avvio = time.monotonic()
    log("lettura sentieri...")
    sentieri, tracciati, stat_sentieri = leggi_sentieri(args.sentieri)
    log(f"  {stat_sentieri}")
    log("lettura ricoveri e luoghi...")
    ricoveri, luoghi, stat_punti = leggi_punti(args.punti)
    log(f"  {stat_punti}")
    conteggi = {**stat_sentieri, **stat_punti}

    with psycopg.connect(args.dsn, autocommit=True) as conn:
        conn.execute("SET statement_timeout = 0")
        precedenti = conteggi_attivi(conn)
        if precedenti and not args.forza:
            prima = precedenti.get("sentieri", 0)
            if prima and conteggi["sentieri"] < prima * args.quota_minima:
                log(f"ERRORE: {conteggi['sentieri']} sentieri contro {prima} in uso: non carico (usa --forza)")
                return 2

        log(f"creazione di {SCHEMA_NUOVO}...")
        conn.execute(TABELLE)
        log("caricamento sentieri, ricoveri, luoghi...")
        copia(conn, "sentieri", "osm_id, tags", sentieri)
        copia(conn, "ricoveri", "osm_tipo, osm_id, tags, geom", ricoveri)
        copia(conn, "luoghi", "osm_tipo, osm_id, tags, geom", luoghi)
        log(f"caricamento tracciati (tolleranza {args.tolleranza_m} m)...")
        carica_tracciati(conn, tracciati, args.tolleranza_m)
        log("calcolo lunghezza_m dai tracciati...")
        conn.execute(
            """
            UPDATE sentieri s
            SET lunghezza_m = ST_Length(t.geom::geography)
            FROM sentieri_tracciato t
            WHERE t.osm_id = s.osm_id
            """
        )
        con_lunghezza = conn.execute("SELECT count(*) FROM sentieri WHERE lunghezza_m IS NOT NULL").fetchone()[0]
        log(f"  sentieri con lunghezza_m: {con_lunghezza}")
        conn.execute("DROP TABLE tracciato_grezzo")

        meta = {
            "regione": args.regione,
            "estratto_del": data_estratto(args.punti),
            "caricato_il": datetime.now(UTC).isoformat(timespec="seconds"),
            "tolleranza_m": args.tolleranza_m,
            "conteggi": conteggi,
            "fonte": "Geofabrik / OpenStreetMap",
            "attribuzione": "(c) contributori OpenStreetMap, dati disponibili con licenza ODbL",
            "licenza": "ODbL-1.0",
        }
        copia(conn, "meta", "chiave, valore", [_riga(k, json.dumps(v, ensure_ascii=False)) for k, v in meta.items()])

        log("indici e statistiche...")
        conn.execute(INDICI)
        for tabella in ("sentieri", "sentieri_tracciato", "ricoveri", "luoghi", "meta"):
            conn.execute(f"ANALYZE {SCHEMA_NUOVO}.{tabella}")

        dimensione = conn.execute(
            "SELECT sum(pg_total_relation_size(c.oid)) FROM pg_class c "
            "JOIN pg_namespace n ON n.oid = c.relnamespace WHERE n.nspname = %s AND c.relkind = 'r'",
            (SCHEMA_NUOVO,),
        ).fetchone()
        mb = round((dimensione[0] or 0) / (1024 * 1024), 1) if dimensione else 0.0
        log(f"dimensione di {SCHEMA_NUOVO}: {mb} MB")

        if args.senza_scambio:
            log(f"--senza-scambio: dati lasciati in {SCHEMA_NUOVO}")
        else:
            log("scambio degli schemi...")
            scambia(conn)

    log(f"fatto in {round(time.monotonic() - avvio)} s: {json.dumps(conteggi)}")
    if sommario := os.getenv("GITHUB_STEP_SUMMARY"):
        with open(sommario, "a", encoding="utf-8") as f:
            f.write(
                f"## Caricamento OSM\n\nEstratto: `{meta['estratto_del']}` · dimensione: {mb} MB · "
                f"tolleranza: {args.tolleranza_m} m\n\n```json\n{json.dumps(conteggi, indent=2)}\n```\n"
            )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

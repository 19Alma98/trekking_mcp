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

- **Solo le novita'.** Ogni riga ha un'`impronta` (hash dei dati letti da OSM).
  Si mandano al database le impronte dell'estratto, il database dice quali
  righe sono nuove, cambiate o sparite, e si scrivono solo quelle, in una
  transazione su `osm`. Ogni caricamento lascia una riga in
  `osm_cache.caricamenti` (sequenza e data dell'estratto, righe toccate).
- **Caricamento completo quando serve.** Al primo giro, con `--completo`, se
  cambiano regione, tolleranza o `VERSIONE_DATI`, o se le righe diverse sono
  troppe (`QUOTA_INCREMENTALE_MAX`), si ricarica tutto con lo scambio di schema.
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
import hashlib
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

# Da incrementare quando cambia il modo in cui i dati letti diventano righe
# (colonne, semplificazione, centro, lunghezza): le impronte non lo vedono, e
# serve un caricamento completo.
VERSIONE_DATI = 1
# Oltre questa frazione di righe diverse conviene ricaricare tutto: un
# incrementale enorme lascerebbe le tabelle gonfie di righe morte.
QUOTA_INCREMENTALE_MAX = 0.3

COLONNE = {
    "sentieri": "osm_id, tags, impronta",
    "ricoveri": "osm_tipo, osm_id, tags, geom, impronta",
    "luoghi": "osm_tipo, osm_id, tags, geom, impronta",
}
CHIAVI = {"sentieri": ("osm_id",), "ricoveri": ("osm_tipo", "osm_id"), "luoghi": ("osm_tipo", "osm_id")}

REGISTRO = """
CREATE SCHEMA IF NOT EXISTS osm_cache;
CREATE TABLE IF NOT EXISTS osm_cache.caricamenti (
    id bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    regione text NOT NULL,
    sequenza bigint,
    estratto_del timestamptz,
    caricato_il timestamptz NOT NULL DEFAULT now(),
    modo text NOT NULL,
    differenze jsonb,
    conteggi jsonb NOT NULL
);
"""

TABELLE = f"""
DROP SCHEMA IF EXISTS {SCHEMA_NUOVO} CASCADE;
CREATE SCHEMA {SCHEMA_NUOVO};
SET search_path TO {SCHEMA_NUOVO}, extensions, public;

CREATE TABLE sentieri (
    osm_id bigint PRIMARY KEY,
    tags jsonb NOT NULL,
    centro geometry(Point, 4326),
    lunghezza_m double precision,
    impronta bigint NOT NULL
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
    impronta bigint NOT NULL,
    PRIMARY KEY (osm_tipo, osm_id)
);
CREATE TABLE luoghi (
    osm_tipo char(1) NOT NULL,
    osm_id bigint NOT NULL,
    tags jsonb NOT NULL,
    geom geometry(Point, 4326) NOT NULL,
    impronta bigint NOT NULL,
    PRIMARY KEY (osm_tipo, osm_id)
);
CREATE TABLE meta (
    chiave text PRIMARY KEY,
    valore jsonb NOT NULL
);
"""

TRACCIATO_GREZZO = """
CREATE TEMP TABLE tracciato_grezzo (
    osm_id bigint NOT NULL,
    geom geometry(MultiLineString, 4326) NOT NULL
)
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


def _chiave(riga: str, colonne: int) -> str:
    """Le prime `colonne` di una riga COPY: la chiave primaria."""
    return "\t".join(riga.split("\t", colonne)[:colonne])


def _con_impronta(riga: str, altro: str = "") -> str:
    """Aggiunge in coda alla riga l'hash a 64 bit del suo contenuto (e di `altro`)."""
    digest = hashlib.blake2b((riga + altro).encode(), digest_size=8).digest()
    return f"{riga[:-1]}\t{int.from_bytes(digest, 'big', signed=True)}\n"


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

            linee = []
            tracciato = ""
            for membro in obj.members:
                if membro.type != "w" or membro.ref not in coord_way:
                    continue
                c = coord_way[membro.ref]
                linee.append("(" + ",".join(f"{c[i]:.7f} {c[i + 1]:.7f}" for i in range(0, len(c), 2)) + ")")
            if linee:
                stat["sentieri_con_tracciato"] += 1
                tracciato = _riga(obj.id, "SRID=4326;MULTILINESTRING(" + ",".join(linee) + ")")
                tracciati.append(tracciato)
            # L'impronta copre anche il tracciato completo: basta un nodo spostato.
            riga = _riga(obj.id, json.dumps(scelti, ensure_ascii=False, separators=(",", ":")))
            sentieri.append(_con_impronta(riga, tracciato))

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
            ricoveri.append(_con_impronta(_riga(osm_tipo, obj.id, _tags(tags, TAG_RICOVERO), geom)))
        if e_luogo:
            stat["luoghi"] += 1
            luoghi.append(_con_impronta(_riga(osm_tipo, obj.id, _tags(tags, TAG_LUOGO), geom)))

    return ricoveri, luoghi, stat


def replica_estratto(percorso: Path) -> tuple[str | None, int | None]:
    """Data e numero di sequenza di replica scritti da Geofabrik nell'header del PBF, se ci sono."""
    try:
        lettore = osmium.io.Reader(str(percorso), osmium.osm.osm_entity_bits.NOTHING)
        try:
            testata = lettore.header()
            data = testata.get("osmosis_replication_timestamp")
            sequenza = testata.get("osmosis_replication_sequence_number")
        finally:
            lettore.close()
    except Exception:
        return None, None
    return data or None, int(sequenza) if sequenza else None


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
        conn.execute(
            """
            UPDATE sentieri s SET lunghezza_m = ST_Length(t.geom::geography)
            FROM sentieri_tracciato t JOIN tracciato_grezzo g USING (osm_id)
            WHERE t.osm_id = s.osm_id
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


def motivo_completo(conn: psycopg.Connection[Any], regione: str, tolleranza_m: float) -> str | None:
    """Perche' non si puo' partire dai dati in uso; None se l'incrementale va bene."""
    colonne = conn.execute(
        "SELECT count(*) FROM information_schema.columns "
        "WHERE table_schema = %s AND column_name = 'impronta' AND table_name = ANY(%s)",
        (SCHEMA_ATTIVO, list(CHIAVI)),
    ).fetchone()
    if not colonne or colonne[0] != len(CHIAVI):
        return "dati in uso assenti o senza impronte"
    in_uso = dict(conn.execute(f"SELECT chiave, valore FROM {SCHEMA_ATTIVO}.meta").fetchall())
    attesi = {"regione": regione, "tolleranza_m": tolleranza_m, "versione_dati": VERSIONE_DATI}
    diversi = [chiave for chiave, valore in attesi.items() if in_uso.get(chiave) != valore]
    return f"cambiato: {', '.join(diversi)}" if diversi else None


def trova_differenze(conn: psycopg.Connection[Any], tabella: str, righe: list[str]) -> dict[str, set[str]]:
    """Confronta le impronte dell'estratto con quelle in uso.

    Lascia nella tabella temporanea `da_togliere_<tabella>` le chiavi da eliminare
    (sparite o cambiate) e restituisce le chiavi nuove, cambiate e sparite.
    """
    chiavi = CHIAVI[tabella]
    lista = ", ".join(chiavi)
    n = len(chiavi)
    conn.execute(
        f"CREATE TEMP TABLE impronte_{tabella} ON COMMIT DROP AS "
        f"SELECT {lista}, impronta FROM {SCHEMA_ATTIVO}.{tabella} WITH NO DATA"
    )
    impronte = [_chiave(riga, n) + "\t" + riga.rsplit("\t", 1)[1] for riga in righe]
    copia(conn, f"impronte_{tabella}", f"{lista}, impronta", impronte)
    conn.execute(f"ANALYZE impronte_{tabella}")

    esito: dict[str, set[str]] = {"nuovi": set(), "modificati": set(), "eliminati": set()}
    diverse = conn.execute(
        f"SELECT {lista}, CASE WHEN v.impronta IS NULL THEN 'nuovi' "
        f"WHEN n.impronta IS NULL THEN 'eliminati' ELSE 'modificati' END "
        f"FROM {SCHEMA_ATTIVO}.{tabella} v FULL JOIN impronte_{tabella} n USING ({lista}) "
        f"WHERE v.impronta IS DISTINCT FROM n.impronta"
    )
    for *chiave, tipo in diverse:
        esito[tipo].add("\t".join(str(c) for c in chiave))

    conn.execute(
        f"CREATE TEMP TABLE da_togliere_{tabella} ON COMMIT DROP AS "
        f"SELECT {lista} FROM {SCHEMA_ATTIVO}.{tabella} WITH NO DATA"
    )
    togliere = sorted(esito["modificati"] | esito["eliminati"])
    copia(conn, f"da_togliere_{tabella}", lista, [chiave + "\n" for chiave in togliere])
    return esito


def carica_differenze(
    conn: psycopg.Connection[Any],
    righe: dict[str, list[str]],
    tracciati: list[str],
    meta: dict[str, Any],
) -> dict[str, dict[str, int]] | None:
    """Applica a `osm` solo le righe diverse, in una transazione.

    None, senza aver scritto nulla, se le differenze sono troppe per l'incrementale.
    """
    with conn.transaction():
        conn.execute("SET LOCAL lock_timeout = '30s'")
        differenze = {tabella: trova_differenze(conn, tabella, righe[tabella]) for tabella in CHIAVI}
        conteggio = {t: {tipo: len(chiavi) for tipo, chiavi in d.items()} for t, d in differenze.items()}
        log(f"  {json.dumps(conteggio)}")
        for tabella, diff in conteggio.items():
            if sum(diff.values()) > QUOTA_INCREMENTALE_MAX * max(len(righe[tabella]), 1):
                log(f"  troppe differenze in {tabella}")
                return None

        conn.execute(f"SET LOCAL search_path TO {SCHEMA_ATTIVO}, extensions, public")
        for tabella, bersagli in (
            ("sentieri", ("sentieri_tracciato", "sentieri")),
            ("ricoveri", ("ricoveri",)),
            ("luoghi", ("luoghi",)),
        ):
            uguali = " AND ".join(f"b.{c} = d.{c}" for c in CHIAVI[tabella])
            for bersaglio in bersagli:
                conn.execute(f"DELETE FROM {bersaglio} b USING da_togliere_{tabella} d WHERE {uguali}")
            scrivere = differenze[tabella]["nuovi"] | differenze[tabella]["modificati"]
            n = len(CHIAVI[tabella])
            copia(conn, tabella, COLONNE[tabella], [r for r in righe[tabella] if _chiave(r, n) in scrivere])
            if tabella == "sentieri":
                carica_tracciati(conn, [r for r in tracciati if _chiave(r, 1) in scrivere], meta["tolleranza_m"])
        conn.execute("DELETE FROM meta")
        scrivi_meta(conn, meta)
        registra(conn, meta, "incrementale", conteggio)
    return conteggio


def carica_tutto(
    conn: psycopg.Connection[Any],
    righe: dict[str, list[str]],
    tracciati: list[str],
    meta: dict[str, Any],
    *,
    scambio: bool,
) -> None:
    """Ricarica tutto in `osm_nuovo` e, se `scambio`, lo mette al posto di `osm`."""
    log(f"creazione di {SCHEMA_NUOVO}...")
    conn.execute(TABELLE)
    log("caricamento sentieri, ricoveri, luoghi...")
    for tabella in CHIAVI:
        copia(conn, tabella, COLONNE[tabella], righe[tabella])
    log(f"caricamento tracciati (tolleranza {meta['tolleranza_m']} m)...")
    carica_tracciati(conn, tracciati, meta["tolleranza_m"])
    scrivi_meta(conn, meta)

    log("indici e statistiche...")
    conn.execute(INDICI)
    for tabella in ("sentieri", "sentieri_tracciato", "ricoveri", "luoghi", "meta"):
        conn.execute(f"ANALYZE {SCHEMA_NUOVO}.{tabella}")

    if scambio:
        log("scambio degli schemi...")
        scambia(conn, meta)
    else:
        log(f"--senza-scambio: dati lasciati in {SCHEMA_NUOVO}")


def scrivi_meta(conn: psycopg.Connection[Any], meta: dict[str, Any]) -> None:
    copia(conn, "meta", "chiave, valore", [_riga(k, json.dumps(v, ensure_ascii=False)) for k, v in meta.items()])


def registra(
    conn: psycopg.Connection[Any], meta: dict[str, Any], modo: str, differenze: dict[str, dict[str, int]] | None
) -> None:
    """Una riga in `osm_cache.caricamenti`, nella stessa transazione dei dati."""
    conn.execute(
        "INSERT INTO osm_cache.caricamenti (regione, sequenza, estratto_del, modo, differenze, conteggi) "
        "VALUES (%s, %s, %s, %s, %s, %s)",
        (
            meta["regione"],
            meta["sequenza"],
            meta["estratto_del"],
            modo,
            json.dumps(differenze) if differenze else None,
            json.dumps(meta["conteggi"]),
        ),
    )


def scambia(conn: psycopg.Connection[Any], meta: dict[str, Any]) -> None:
    """`osm_nuovo` diventa `osm` in una transazione; il vecchio schema si elimina dopo."""
    with conn.transaction():
        conn.execute("SET LOCAL lock_timeout = '30s'")
        conn.execute(f"DROP SCHEMA IF EXISTS {SCHEMA_VECCHIO} CASCADE")
        attivo = conn.execute("SELECT 1 FROM pg_namespace WHERE nspname = %s", (SCHEMA_ATTIVO,)).fetchone()
        if attivo:
            conn.execute(f"ALTER SCHEMA {SCHEMA_ATTIVO} RENAME TO {SCHEMA_VECCHIO}")
        conn.execute(f"ALTER SCHEMA {SCHEMA_NUOVO} RENAME TO {SCHEMA_ATTIVO}")
        registra(conn, meta, "completo", None)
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
    parser.add_argument("--completo", action="store_true", help="Ricarica tutto invece delle sole differenze")
    parser.add_argument("--senza-scambio", action="store_true", help="Carica tutto in osm_nuovo e si ferma (per prove)")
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

        estratto_del, sequenza = replica_estratto(args.punti)
        meta = {
            "regione": args.regione,
            "estratto_del": estratto_del,
            "sequenza": sequenza,
            "caricato_il": datetime.now(UTC).isoformat(timespec="seconds"),
            "tolleranza_m": args.tolleranza_m,
            "versione_dati": VERSIONE_DATI,
            "conteggi": conteggi,
            "fonte": "Geofabrik / OpenStreetMap",
            "attribuzione": "(c) contributori OpenStreetMap, dati disponibili con licenza ODbL",
            "licenza": "ODbL-1.0",
        }
        righe = {"sentieri": sentieri, "ricoveri": ricoveri, "luoghi": luoghi}
        conn.execute(REGISTRO)
        conn.execute("SET search_path TO extensions, public")
        conn.execute(TRACCIATO_GREZZO)

        differenze = None
        if args.completo or args.senza_scambio:
            motivo = "richiesto"
        else:
            motivo = motivo_completo(conn, args.regione, args.tolleranza_m)
        if motivo is None:
            log("ricerca delle differenze...")
            differenze = carica_differenze(conn, righe, tracciati, meta)
            if differenze is None:
                motivo = "troppe differenze"
        if motivo is not None:
            log(f"caricamento completo ({motivo})")
            carica_tutto(conn, righe, tracciati, meta, scambio=not args.senza_scambio)

        dimensione = conn.execute(
            "SELECT sum(pg_total_relation_size(c.oid)) FROM pg_class c "
            "JOIN pg_namespace n ON n.oid = c.relnamespace WHERE n.nspname = %s AND c.relkind = 'r'",
            (SCHEMA_NUOVO if args.senza_scambio else SCHEMA_ATTIVO,),
        ).fetchone()
        mb = round((dimensione[0] or 0) / (1024 * 1024), 1) if dimensione else 0.0
        log(f"dimensione dei dati: {mb} MB")

    modo = f"completo ({motivo})" if motivo else "incrementale"
    log(f"fatto in {round(time.monotonic() - avvio)} s: {json.dumps(conteggi)}")
    if sommario := os.getenv("GITHUB_STEP_SUMMARY"):
        with open(sommario, "a", encoding="utf-8") as f:
            f.write(
                f"## Caricamento OSM\n\nEstratto: `{meta['estratto_del']}` · dimensione: {mb} MB · "
                f"tolleranza: {args.tolleranza_m} m · modo: {modo}\n\n"
                f"```json\n{json.dumps({'conteggi': conteggi, 'differenze': differenze}, indent=2)}\n```\n"
            )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

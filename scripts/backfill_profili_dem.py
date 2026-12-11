#!/usr/bin/env python3
# /// script
# requires-python = ">=3.11"
# dependencies = [
#   "trekking-mcp",
#   "psycopg[binary]>=3.2",
#   "rasterio>=1.4",
# ]
#
# [tool.uv.sources]
# trekking-mcp = { path = "..", editable = true }
# ///
"""Backfill profili altimetrici da Copernicus GLO-90 (locale, senza Open-Meteo).

Scarica i tile necessari in una cartella temporanea, campiona i sentieri
candidati, scrive `osm_cache.sentieri_profilo`, poi elimina i tile.

Esempio (un giro)::

    DATABASE_URL=postgresql://... uv run scripts/backfill_profili_dem.py --limite 5000

Esempio (ripete a blocchi finche' la coda e' vuota)::

    DATABASE_URL=postgresql://... uv run scripts/backfill_profili_dem.py \\
      --limite 5000 --ripeti --max-giri 20

I tile si accumulano nella stessa cartella tra un giro e l'altro (niente
re-download dei file gia' presenti).
"""

from __future__ import annotations

import argparse
import logging
import os
import shutil
import tempfile
from pathlib import Path

import psycopg

from trekking_mcp.jobs.dem_copernicus import DemLocale, scarica_riquadro
from trekking_mcp.jobs.profilo_batch import (
    SQL_CANDIDATI,
    bbox_da_geojson_candidati,
    esegui_batch_dem_locale,
)

log = logging.getLogger(__name__)


def _candidati(dsn: str, limite: int) -> list[tuple[object, ...]]:
    with psycopg.connect(dsn, autocommit=True) as conn:
        conn.execute("SET statement_timeout = 0")
        return list(conn.execute(SQL_CANDIDATI, (limite,)).fetchall())


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--dsn", default=os.getenv("DATABASE_URL"), help="Default: $DATABASE_URL")
    parser.add_argument(
        "--limite",
        type=int,
        default=5000,
        help="Massimo sentieri per giro (default 5000)",
    )
    parser.add_argument(
        "--ripeti",
        action="store_true",
        help="Ripeti i giri finche' non restano candidati (o --max-giri)",
    )
    parser.add_argument(
        "--max-giri",
        type=int,
        default=20,
        help="Tetto ai giri con --ripeti (default 20; evita loop infiniti in CI)",
    )
    parser.add_argument("--dry-run", action="store_true", help="Elenca candidati senza scaricare ne' scrivere")
    parser.add_argument(
        "--mantieni-tile",
        action="store_true",
        help="Non cancellare la cartella DEM a fine run (debug)",
    )
    parser.add_argument(
        "--dir-dem",
        type=Path,
        default=None,
        help="Cartella tile (default: temp dedicata, cancellata a fine run)",
    )
    args = parser.parse_args()
    if not args.dsn:
        parser.error("serve --dsn o DATABASE_URL")
    if args.limite < 1:
        parser.error("--limite deve essere >= 1")
    if args.max_giri < 1:
        parser.error("--max-giri deve essere >= 1")

    logging.basicConfig(level=logging.INFO, format="%(message)s")

    if args.dry_run:
        return esegui_batch_dem_locale(args.dsn, dem=None, limite=args.limite, dry_run=True)

    proprietario_temp = args.dir_dem is None
    cartella = args.dir_dem or Path(tempfile.mkdtemp(prefix="trekking-dem-glo90-"))
    cartella.mkdir(parents=True, exist_ok=True)
    log.info("cartella DEM: %s", cartella)

    max_giri = args.max_giri if args.ripeti else 1
    codice = 0
    try:
        with DemLocale(cartella) as dem:
            for giro in range(1, max_giri + 1):
                righe = _candidati(args.dsn, args.limite)
                if not righe:
                    log.info("coda vuota dopo %s giri", giro - 1)
                    break

                bbox = bbox_da_geojson_candidati(righe)
                if bbox is None:
                    log.error("impossibile calcolare il bbox dai candidati")
                    return 1
                sud, ovest, nord, est = bbox
                sud, ovest, nord, est = sud - 0.1, ovest - 0.1, nord + 0.1, est + 0.1
                log.info(
                    "giro %s/%s: %s candidati, bbox sud=%.3f ovest=%.3f nord=%.3f est=%.3f",
                    giro,
                    max_giri,
                    len(righe),
                    sud,
                    ovest,
                    nord,
                    est,
                )

                tiff = scarica_riquadro(cartella, sud=sud, ovest=ovest, nord=nord, est=est)
                if not tiff:
                    log.error("nessun tile scaricato: controlla rete/bbox")
                    return 1

                codice = esegui_batch_dem_locale(args.dsn, dem, limite=args.limite, dry_run=False)
                if codice != 0:
                    return codice
                if not args.ripeti:
                    break
            else:
                if args.ripeti and _candidati(args.dsn, 1):
                    log.warning(
                        "raggiunto --max-giri=%s con candidati ancora in coda (prossimo run del workflow riprendera')",
                        args.max_giri,
                    )
        return codice
    finally:
        if proprietario_temp and not args.mantieni_tile:
            shutil.rmtree(cartella, ignore_errors=True)
            log.info("cartella DEM rimossa")
        elif args.mantieni_tile:
            log.info("tile lasciati in %s (--mantieni-tile)", cartella)


if __name__ == "__main__":
    raise SystemExit(main())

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
"""Backfill one-shot dei profili altimetrici da Copernicus GLO-90 (locale).

Scarica i tile necessari in una cartella temporanea, campiona i sentieri
candidati, scrive `osm_cache.sentieri_profilo`, poi elimina i tile.

Esempio::

    DATABASE_URL=postgresql://... uv run scripts/backfill_profili_dem.py --limite 50

Per l'Italia intera (primo riempimento) omettere ``--limite`` o usare un valore alto.
I tile si scaricano solo per il bbox dei candidati di questo run (non tutta
Italia se il limite e' piccolo).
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


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--dsn", default=os.getenv("DATABASE_URL"), help="Default: $DATABASE_URL")
    parser.add_argument(
        "--limite",
        type=int,
        default=500,
        help="Massimo sentieri in questo run (default 500; alza per il backfill completo)",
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

    logging.basicConfig(level=logging.INFO, format="%(message)s")

    with psycopg.connect(args.dsn, autocommit=True) as conn:
        conn.execute("SET statement_timeout = 0")
        righe = conn.execute(SQL_CANDIDATI, (args.limite,)).fetchall()

    if not righe:
        log.info("nessun candidato: niente da scaricare")
        return 0

    bbox = bbox_da_geojson_candidati(righe)
    if bbox is None:
        log.error("impossibile calcolare il bbox dai candidati")
        return 1
    sud, ovest, nord, est = bbox
    # Margine di 0.1° cosi' i punti sul bordo tile non cadono fuori.
    sud, ovest, nord, est = sud - 0.1, ovest - 0.1, nord + 0.1, est + 0.1
    log.info("bbox candidati: sud=%.3f ovest=%.3f nord=%.3f est=%.3f (%s sentieri)", sud, ovest, nord, est, len(righe))

    if args.dry_run:
        return esegui_batch_dem_locale(args.dsn, dem=None, limite=args.limite, dry_run=True)

    proprietario_temp = args.dir_dem is None
    cartella = args.dir_dem or Path(tempfile.mkdtemp(prefix="trekking-dem-glo90-"))
    cartella.mkdir(parents=True, exist_ok=True)
    log.info("cartella DEM: %s", cartella)

    try:
        tiff = scarica_riquadro(cartella, sud=sud, ovest=ovest, nord=nord, est=est)
        if not tiff:
            log.error("nessun tile scaricato: controlla rete/bbox")
            return 1
        log.info("tile pronti: %s", len(tiff))
        with DemLocale(cartella) as dem:
            return esegui_batch_dem_locale(args.dsn, dem, limite=args.limite, dry_run=False)
    finally:
        if proprietario_temp and not args.mantieni_tile:
            shutil.rmtree(cartella, ignore_errors=True)
            log.info("cartella DEM rimossa")
        elif args.mantieni_tile:
            log.info("tile lasciati in %s (--mantieni-tile)", cartella)


if __name__ == "__main__":
    raise SystemExit(main())

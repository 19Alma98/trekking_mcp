#!/usr/bin/env python3
# /// script
# requires-python = ">=3.11"
# dependencies = [
#   "trekking-mcp",
#   "psycopg[binary]>=3.2",
# ]
#
# [tool.uv.sources]
# trekking-mcp = { path = "..", editable = true }
# ///
"""Precomputa profili altimetrici DEM in `osm_cache.sentieri_profilo`.

Dopo il caricamento OSM notturno, aggiorna i sentieri senza profilo o con
profilo piu' vecchio di `osm.meta.caricato_il`. Usa Open-Meteo come il server MCP.

In locale::

    DATABASE_URL=postgresql://... uv run scripts/profilo_batch.py --limite 500 --paralleli 2

Il workflow `.github/workflows/carica-osm.yml` lo lancia con `continue-on-error: true`
per non far fallire il carico OSM se Open-Meteo limita le richieste.

Lo script PEP 723 installa il pacchetto locale (`trekking-mcp`) oltre a psycopg:
senza la source path, `uv run` crea un env isolato e l'import del job fallisce.
"""

from __future__ import annotations

import argparse
import os

from trekking_mcp.jobs.profilo_batch import esegui_batch


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--dsn", default=os.getenv("DATABASE_URL"), help="Default: $DATABASE_URL")
    parser.add_argument("--limite", type=int, default=500, help="Massimo sentieri da elaborare in questa esecuzione")
    parser.add_argument(
        "--paralleli",
        type=int,
        default=2,
        help="Richieste DEM concorrenti verso Open-Meteo (default basso per rate limit)",
    )
    parser.add_argument("--dry-run", action="store_true", help="Elenca i candidati senza quotare ne' scrivere")
    args = parser.parse_args()
    if not args.dsn:
        parser.error("serve --dsn o DATABASE_URL")
    if args.limite < 1:
        parser.error("--limite deve essere >= 1")
    if args.paralleli < 1:
        parser.error("--paralleli deve essere >= 1")
    return esegui_batch(args.dsn, limite=args.limite, paralleli=args.paralleli, dry_run=args.dry_run)


if __name__ == "__main__":
    raise SystemExit(main())

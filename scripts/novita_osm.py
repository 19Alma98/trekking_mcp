#!/usr/bin/env python3
# /// script
# requires-python = ">=3.11"
# dependencies = ["psycopg[binary]>=3.2"]
# ///
"""Dice se Geofabrik ha pubblicato qualcosa dopo l'ultimo caricamento riuscito.

Confronta la sequenza di `<regione>-updates/state.txt` con l'ultima registrata in
`osm_cache.caricamenti` e scrive `novita=true|false` in `$GITHUB_OUTPUT`. Nel
dubbio (tabella assente, rete giu', sequenza mancante) risponde `true`: un giro
in piu' costa poco, un aggiornamento perso no.
"""

from __future__ import annotations

import argparse
import os
import re
import urllib.request


def sequenza_da_stato(testo: str) -> int | None:
    trovata = re.search(r"^sequenceNumber=(\d+)\s*$", testo, re.MULTILINE)
    return int(trovata[1]) if trovata else None


def ci_sono_novita(pubblicata: int | None, caricata: int | None) -> bool:
    return pubblicata is None or caricata is None or pubblicata > caricata


def sequenza_pubblicata(regione: str) -> int | None:
    url = f"https://download.geofabrik.de/{regione}-updates/state.txt"
    try:
        with urllib.request.urlopen(url, timeout=30) as risposta:
            return sequenza_da_stato(risposta.read().decode())
    except OSError as e:
        print(f"stato Geofabrik non leggibile: {e}")
        return None


def sequenza_caricata(dsn: str, regione: str) -> int | None:
    import psycopg

    try:
        with psycopg.connect(dsn) as conn:
            riga = conn.execute(
                "SELECT sequenza FROM osm_cache.caricamenti WHERE regione = %s ORDER BY id DESC LIMIT 1", (regione,)
            ).fetchone()
    except psycopg.Error as e:
        print(f"registro dei caricamenti non leggibile: {type(e).__name__}")
        return None
    return riga[0] if riga else None


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--dsn", default=os.getenv("DATABASE_URL"), help="Default: $DATABASE_URL")
    parser.add_argument("--regione", default="europe/italy")
    args = parser.parse_args()
    if not args.dsn:
        parser.error("serve --dsn o DATABASE_URL")

    pubblicata = sequenza_pubblicata(args.regione)
    caricata = sequenza_caricata(args.dsn, args.regione)
    novita = ci_sono_novita(pubblicata, caricata)
    print(f"sequenza pubblicata: {pubblicata}, caricata: {caricata}, novita: {novita}")
    if uscita := os.getenv("GITHUB_OUTPUT"):
        with open(uscita, "a", encoding="utf-8") as f:
            f.write(f"novita={'true' if novita else 'false'}\n")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

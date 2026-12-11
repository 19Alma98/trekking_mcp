"""Precomputa profili altimetrici in `osm_cache.sentieri_profilo`."""

from __future__ import annotations

import asyncio
import json
import logging
import os
from datetime import UTC, datetime
from typing import Any

from trekking_mcp.errors import FonteNonDisponibile
from trekking_mcp.models import Coord, ProfiloAltimetrico
from trekking_mcp.risorse import Risorse
from trekking_mcp.sources import elevation

log = logging.getLogger(__name__)

# Solo sentieri senza riga in cache. Un nuovo carico OSM non invalida i profili
# esistenti: il DEM non cambia con lo swap, e ricalcolare ~35k ogni notte e'
# inutile. I profili orfani (osm_id spariti) li toglie SQL_CLEANUP_ORFANI.
SQL_CANDIDATI = """
SELECT s.osm_id, ST_AsGeoJSON(t.geom) AS geo
FROM osm.sentieri s
JOIN osm.sentieri_tracciato t ON t.osm_id = s.osm_id
LEFT JOIN osm_cache.sentieri_profilo p ON p.osm_id = s.osm_id
WHERE p.osm_id IS NULL
LIMIT %s
"""

SQL_UPSERT = """
INSERT INTO osm_cache.sentieri_profilo (
    osm_id, lunghezza_km, dislivello_positivo_m, dislivello_negativo_m,
    quota_minima_m, quota_massima_m, passo_effettivo_m, punti_quotati,
    punti, calcolato_il, fonte
) VALUES (
    %(osm_id)s, %(lunghezza_km)s, %(dislivello_positivo_m)s, %(dislivello_negativo_m)s,
    %(quota_minima_m)s, %(quota_massima_m)s, %(passo_effettivo_m)s, %(punti_quotati)s,
    %(punti)s, %(calcolato_il)s, %(fonte)s
)
ON CONFLICT (osm_id) DO UPDATE SET
    lunghezza_km = EXCLUDED.lunghezza_km,
    dislivello_positivo_m = EXCLUDED.dislivello_positivo_m,
    dislivello_negativo_m = EXCLUDED.dislivello_negativo_m,
    quota_minima_m = EXCLUDED.quota_minima_m,
    quota_massima_m = EXCLUDED.quota_massima_m,
    passo_effettivo_m = EXCLUDED.passo_effettivo_m,
    punti_quotati = EXCLUDED.punti_quotati,
    punti = EXCLUDED.punti,
    calcolato_il = EXCLUDED.calcolato_il,
    fonte = EXCLUDED.fonte
"""

SQL_CLEANUP_ORFANI = """
DELETE FROM osm_cache.sentieri_profilo p
WHERE NOT EXISTS (SELECT 1 FROM osm.sentieri s WHERE s.osm_id = p.osm_id)
"""


def riga_da_profilo(
    osm_id: int,
    profilo: ProfiloAltimetrico,
    *,
    fonte: str = "open-meteo",
    calcolato_il: datetime | None = None,
) -> dict[str, Any]:
    """Converte un `ProfiloAltimetrico` nella riga da upsert in Postgres."""
    istante = calcolato_il or datetime.now(UTC)
    punti = [{"lat": p.coord.lat, "lon": p.coord.lon, "quota_m": p.quota_m} for p in profilo.punti]
    return {
        "osm_id": osm_id,
        "lunghezza_km": profilo.lunghezza_km,
        "dislivello_positivo_m": profilo.dislivello_positivo_m,
        "dislivello_negativo_m": profilo.dislivello_negativo_m,
        "quota_minima_m": profilo.quota_minima_m,
        "quota_massima_m": profilo.quota_massima_m,
        "passo_effettivo_m": profilo.passo_effettivo_m,
        "punti_quotati": profilo.punti_quotati,
        "punti": punti,
        "calcolato_il": istante,
        "fonte": fonte,
    }


def coords_da_geojson(geo: str | dict[str, Any]) -> list[Coord]:
    """Estrae vertici da GeoJSON LineString o MultiLineString (ordine WGS84 lon,lat)."""
    oggetto = json.loads(geo) if isinstance(geo, str) else geo
    tipo = oggetto.get("type")
    coordinate = oggetto.get("coordinates") or []
    segmenti: list[list[list[float]]]
    if tipo == "LineString":
        segmenti = [coordinate]
    elif tipo == "MultiLineString":
        segmenti = coordinate
    else:
        raise ValueError(f"geometria GeoJSON non supportata: {tipo!r}")

    punti: list[Coord] = []
    for segmento in segmenti:
        for lon, lat, *_ in segmento:
            punti.append(Coord(lat=float(lat), lon=float(lon)))
    return punti


async def _calcola_profilo(
    risorse: Risorse,
    osm_id: int,
    geo: str,
    semaforo: asyncio.Semaphore,
    fonte: str,
) -> tuple[int, dict[str, Any] | None, str | None]:
    async with semaforo:
        try:
            vertici = coords_da_geojson(geo)
        except ValueError as exc:
            return osm_id, None, str(exc)
        if len(vertici) < 2:
            return osm_id, None, "tracciato con meno di due punti"
        try:
            profilo = await elevation.profilo(risorse, vertici)
        except FonteNonDisponibile as exc:
            return osm_id, None, f"DEM: {exc.dettaglio or exc.fonte}"
        return osm_id, riga_da_profilo(osm_id, profilo, fonte=fonte), None


async def esegui_batch_async(
    conn: Any,
    *,
    limite: int,
    paralleli: int,
    dry_run: bool = False,
    fonte: str = "open-meteo",
) -> tuple[int, int, int]:
    """Elabora fino a `limite` candidati; ritorna (ok, fail, saltati)."""
    import psycopg
    from psycopg.types.json import Json

    assert isinstance(conn, psycopg.Connection)
    righe = conn.execute(SQL_CANDIDATI, (limite,)).fetchall()
    if not righe:
        log.info("nessun candidato da aggiornare")
        if not dry_run:
            rimossi = conn.execute(SQL_CLEANUP_ORFANI).rowcount
            if rimossi:
                log.info("rimossi %s profili orfani", rimossi)
        return 0, 0, 0

    log.info("candidati: %s (limite %s, paralleli %s)", len(righe), limite, paralleli)
    if dry_run:
        for osm_id, _ in righe:
            log.info("  [dry-run] osm_id=%s", osm_id)
        return 0, 0, len(righe)

    risorse = Risorse.crea()
    await risorse.avvia()
    semaforo = asyncio.Semaphore(max(1, paralleli))
    try:
        esiti = await asyncio.gather(
            *(_calcola_profilo(risorse, int(osm_id), geo, semaforo, fonte) for osm_id, geo in righe)
        )
    finally:
        await risorse.chiudi()

    ok = fail = saltati = 0
    for osm_id, riga, errore in esiti:
        if riga is not None:
            conn.execute(SQL_UPSERT, {**riga, "punti": Json(riga["punti"])})
            ok += 1
            log.debug("ok osm_id=%s", osm_id)
        elif errore and errore.startswith("DEM:"):
            fail += 1
            log.warning("fail osm_id=%s: %s", osm_id, errore)
        else:
            saltati += 1
            log.warning("saltato osm_id=%s: %s", osm_id, errore)

    rimossi = conn.execute(SQL_CLEANUP_ORFANI).rowcount
    if rimossi:
        log.info("rimossi %s profili orfani", rimossi)
    log.info("riepilogo: ok=%s fail=%s saltati=%s", ok, fail, saltati)
    return ok, fail, saltati


def _scrivi_riepilogo(ok: int, fail: int, saltati: int, *, limite: int, paralleli: int, titolo: str) -> None:
    if sommario := os.getenv("GITHUB_STEP_SUMMARY"):
        with open(sommario, "a", encoding="utf-8") as f:
            f.write(
                f"## {titolo}\n\n"
                f"ok: **{ok}** · fail DEM: **{fail}** · saltati: **{saltati}** · "
                f"limite: {limite} · paralleli: {paralleli}\n\n"
            )


def esegui_batch(
    dsn: str,
    *,
    limite: int = 500,
    paralleli: int = 2,
    dry_run: bool = False,
) -> int:
    """Entry sincrona: 0 se DB ok (anche con fail DEM parziali), altrimenti != 0."""
    import psycopg

    logging.basicConfig(level=logging.INFO, format="%(message)s")
    try:
        with psycopg.connect(dsn, autocommit=True) as conn:
            conn.execute("SET statement_timeout = 0")
            ok, fail, saltati = asyncio.run(
                esegui_batch_async(conn, limite=limite, paralleli=paralleli, dry_run=dry_run)
            )
    except psycopg.Error as exc:
        log.error("errore database: %s", exc)
        return 1

    _scrivi_riepilogo(ok, fail, saltati, limite=limite, paralleli=paralleli, titolo="Profili altimetrici (batch)")
    return 0


def esegui_batch_dem_locale(
    dsn: str,
    dem: Any | None,
    *,
    limite: int = 500,
    dry_run: bool = False,
    fonte: str = "copernicus-glo90",
) -> int:
    """Come `esegui_batch`, ma le quote arrivano da un `DemLocale` (niente HTTP)."""
    import psycopg
    from psycopg.types.json import Json

    from trekking_mcp.sources.elevation import campiona, profilo_da_elevazioni

    if not dry_run and dem is None:
        raise ValueError("serve un DemLocale se non e' --dry-run")

    logging.basicConfig(level=logging.INFO, format="%(message)s")
    try:
        with psycopg.connect(dsn, autocommit=True) as conn:
            conn.execute("SET statement_timeout = 0")
            righe = conn.execute(SQL_CANDIDATI, (limite,)).fetchall()
            if not righe:
                log.info("nessun candidato da aggiornare")
                if not dry_run:
                    rimossi = conn.execute(SQL_CLEANUP_ORFANI).rowcount
                    if rimossi:
                        log.info("rimossi %s profili orfani", rimossi)
                _scrivi_riepilogo(0, 0, 0, limite=limite, paralleli=1, titolo="Profili DEM locale")
                return 0

            log.info("candidati DEM locale: %s (limite %s)", len(righe), limite)
            if dry_run:
                for osm_id, _ in righe:
                    log.info("  [dry-run] osm_id=%s", osm_id)
                return 0

            assert dem is not None
            ok = fail = saltati = 0
            for osm_id, geo in righe:
                try:
                    vertici = coords_da_geojson(geo)
                except ValueError as exc:
                    saltati += 1
                    log.warning("saltato osm_id=%s: %s", osm_id, exc)
                    continue
                if len(vertici) < 2:
                    saltati += 1
                    log.warning("saltato osm_id=%s: tracciato con meno di due punti", osm_id)
                    continue
                try:
                    campionati = campiona(vertici)
                    elevazioni = dem.quote(campionati)
                    profilo = profilo_da_elevazioni(vertici, campionati, elevazioni, fonte=fonte)
                except FonteNonDisponibile as exc:
                    fail += 1
                    log.warning("fail osm_id=%s: DEM: %s", osm_id, exc.dettaglio or exc.fonte)
                    continue
                riga = riga_da_profilo(int(osm_id), profilo, fonte=fonte)
                conn.execute(SQL_UPSERT, {**riga, "punti": Json(riga["punti"])})
                ok += 1
                log.debug("ok osm_id=%s", osm_id)

            rimossi = conn.execute(SQL_CLEANUP_ORFANI).rowcount
            if rimossi:
                log.info("rimossi %s profili orfani", rimossi)
            log.info("riepilogo: ok=%s fail=%s saltati=%s", ok, fail, saltati)
            _scrivi_riepilogo(ok, fail, saltati, limite=limite, paralleli=1, titolo="Profili DEM locale")
    except psycopg.Error as exc:
        log.error("errore database: %s", exc)
        return 1
    return 0


def bbox_da_geojson_candidati(righe: list[tuple[Any, ...]]) -> tuple[float, float, float, float] | None:
    """(sud, ovest, nord, est) dai vertici dei candidati; None se vuoto/invalidi."""
    sud = ovest = nord = est = None
    for _, geo in righe:
        try:
            vertici = coords_da_geojson(geo)
        except ValueError:
            continue
        for p in vertici:
            sud = p.lat if sud is None else min(sud, p.lat)
            nord = p.lat if nord is None else max(nord, p.lat)
            ovest = p.lon if ovest is None else min(ovest, p.lon)
            est = p.lon if est is None else max(est, p.lon)
    if sud is None or ovest is None or nord is None or est is None:
        return None
    return sud, ovest, nord, est

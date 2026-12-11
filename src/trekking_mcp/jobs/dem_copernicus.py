"""Copernicus DEM GLO-90: nomi tile, download S3 anonimo, campionamento locale."""

from __future__ import annotations

import contextlib
import logging
import math
import urllib.error
import urllib.request
from pathlib import Path

from trekking_mcp.models import Coord

log = logging.getLogger(__name__)

BUCKET_BASE = "https://copernicus-dem-90m.s3.amazonaws.com"
# GLO-90: nella path AWS la risoluzione e' 30 arc-secondi.
RISOLUZIONE_ARCSEC = "30"

# Bbox di default: Italia continentale + isole principali (gradi interi inclusivi).
ITALIA_SUD = 35
ITALIA_NORD = 47
ITALIA_OVEST = 6
ITALIA_EST = 19


def nome_cartella_tile(lat: float, lon: float) -> str:
    """Cartella S3 del tile 1x1 grado che contiene (lat, lon)."""
    lat_i = math.floor(lat)
    lon_i = math.floor(lon)
    ns = "N" if lat_i >= 0 else "S"
    ew = "E" if lon_i >= 0 else "W"
    return f"Copernicus_DSM_COG_{RISOLUZIONE_ARCSEC}_{ns}{abs(lat_i):02d}_00_{ew}{abs(lon_i):03d}_00_DEM"


def tiles_nel_riquadro(*, sud: float, ovest: float, nord: float, est: float) -> list[str]:
    """Elenco unico di cartelle tile che coprono il riquadro (angoli inclusivi)."""
    if nord < sud or est < ovest:
        raise ValueError("riquadro non valido: nord<sud o est<ovest")
    lat_da = math.floor(sud)
    lat_a = math.floor(nord)
    lon_da = math.floor(ovest)
    lon_a = math.floor(est)
    tiles: list[str] = []
    for lat_i in range(lat_da, lat_a + 1):
        for lon_i in range(lon_da, lon_a + 1):
            tiles.append(nome_cartella_tile(float(lat_i), float(lon_i)))
    return tiles


def url_tiff_tile(cartella: str) -> str:
    return f"{BUCKET_BASE}/{cartella}/{cartella}.tif"


def scarica_tile(cartella: str, destinazione: Path, *, timeout_s: float = 120.0) -> Path | None:
    """Scarica un COG in `destinazione` (file .tif). None se il tile non esiste (oceano)."""
    destinazione.parent.mkdir(parents=True, exist_ok=True)
    url = url_tiff_tile(cartella)
    try:
        with urllib.request.urlopen(url, timeout=timeout_s) as risposta:
            destinazione.write_bytes(risposta.read())
    except urllib.error.HTTPError as exc:
        if exc.code == 404:
            log.debug("tile assente (404): %s", cartella)
            return None
        raise
    log.debug("scaricato %s (%s bytes)", cartella, destinazione.stat().st_size)
    return destinazione


def scarica_riquadro(
    cartella: Path,
    *,
    sud: float = ITALIA_SUD,
    ovest: float = ITALIA_OVEST,
    nord: float = ITALIA_NORD,
    est: float = ITALIA_EST,
) -> list[Path]:
    """Scarica i tile del riquadro; salta i 404. Ritorna i path dei GeoTIFF presenti."""
    richiesti = tiles_nel_riquadro(sud=sud, ovest=ovest, nord=nord, est=est)
    scaricati: list[Path] = []
    assenti = 0
    for nome in richiesti:
        percorso = cartella / f"{nome}.tif"
        if percorso.is_file() and percorso.stat().st_size > 0:
            scaricati.append(percorso)
            continue
        esito = scarica_tile(nome, percorso)
        if esito is not None:
            scaricati.append(esito)
        else:
            assenti += 1
    log.info("tile DEM: %s pronti su %s richiesti (%s assenti/404)", len(scaricati), len(richiesti), assenti)
    return scaricati


class DemLocale:
    """Campiona quote da GeoTIFF GLO-90 in una cartella (un file per tile)."""

    def __init__(self, cartella: Path) -> None:
        self._cartella = cartella
        self._aperti: dict[str, object] = {}

    def chiudi(self) -> None:
        for ds in self._aperti.values():
            with contextlib.suppress(Exception):
                ds.close()  # type: ignore[attr-defined]
        self._aperti.clear()

    def __enter__(self) -> DemLocale:
        return self

    def __exit__(self, *args: object) -> None:
        self.chiudi()

    def _dataset(self, cartella_tile: str) -> object | None:
        esistente = self._aperti.get(cartella_tile)
        if esistente is not None:
            return esistente
        import rasterio

        percorso = self._cartella / f"{cartella_tile}.tif"
        if not percorso.is_file():
            return None
        ds: object = rasterio.open(percorso)
        self._aperti[cartella_tile] = ds
        return ds

    def quote(self, punti: list[Coord]) -> list[float | None]:
        """Quota in metri per ogni punto; None se fuori copertura o nodata."""
        esiti: list[float | None] = []
        for punto in punti:
            cartella = nome_cartella_tile(punto.lat, punto.lon)
            ds = self._dataset(cartella)
            if ds is None:
                esiti.append(None)
                continue
            # rasterio.sample: (x, y) = (lon, lat) in EPSG:4326
            valore = next(ds.sample([(punto.lon, punto.lat)]))  # type: ignore[attr-defined]
            grezzo = float(valore[0])
            if grezzo != grezzo:  # NaN
                esiti.append(None)
            else:
                esiti.append(grezzo)
        return esiti

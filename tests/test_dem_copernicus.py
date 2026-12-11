"""Tile Copernicus GLO-90 e campionamento locale (senza rete)."""

from __future__ import annotations

from pathlib import Path

import pytest

from trekking_mcp.models import Coord


def test_nome_cartella_tile_glo90():
    from trekking_mcp.jobs.dem_copernicus import nome_cartella_tile

    assert nome_cartella_tile(45.2, 8.7) == "Copernicus_DSM_COG_30_N45_00_E008_00_DEM"
    assert nome_cartella_tile(46.9, 7.1) == "Copernicus_DSM_COG_30_N46_00_E007_00_DEM"
    assert nome_cartella_tile(36.0, 6.0) == "Copernicus_DSM_COG_30_N36_00_E006_00_DEM"


def test_tiles_nel_riquadro_copre_angoli():
    from trekking_mcp.jobs.dem_copernicus import tiles_nel_riquadro

    tiles = tiles_nel_riquadro(sud=45.1, ovest=8.2, nord=46.8, est=9.9)
    assert "Copernicus_DSM_COG_30_N45_00_E008_00_DEM" in tiles
    assert "Copernicus_DSM_COG_30_N46_00_E009_00_DEM" in tiles
    assert len(tiles) == 4  # N45-46 x E008-009


def test_url_tiff_tile():
    from trekking_mcp.jobs.dem_copernicus import url_tiff_tile

    cartella = "Copernicus_DSM_COG_30_N45_00_E008_00_DEM"
    assert url_tiff_tile(cartella).endswith(f"/{cartella}/{cartella}.tif")


def test_quote_da_geotiff_sintetico(tmp_path: Path):
    rasterio = pytest.importorskip("rasterio")
    np = pytest.importorskip("numpy")
    from rasterio.transform import from_origin

    from trekking_mcp.jobs.dem_copernicus import DemLocale

    # File con il nome atteso dal reader (stem = cartella tile).
    percorso = tmp_path / "Copernicus_DSM_COG_30_N45_00_E008_00_DEM.tif"
    larghezza = altezza = 10
    transform = from_origin(8.0, 46.0, 0.1, 0.1)  # lon, lat nord-ovest; pixel 0.1°
    data = np.full((altezza, larghezza), 1234.0, dtype=np.float32)
    with rasterio.open(
        percorso,
        "w",
        driver="GTiff",
        height=altezza,
        width=larghezza,
        count=1,
        dtype="float32",
        crs="EPSG:4326",
        transform=transform,
    ) as dst:
        dst.write(data, 1)

    dem = DemLocale(tmp_path)
    # Punto dentro il raster: lon 8.05, lat 45.95
    quote = dem.quote([Coord(lat=45.95, lon=8.05), Coord(lat=0.0, lon=0.0)])
    assert quote[0] == pytest.approx(1234.0)
    assert quote[1] is None


def test_profilo_da_elevazioni_sincrona():
    from trekking_mcp.sources.elevation import profilo_da_elevazioni

    punti = [Coord(lat=45.0, lon=7.0), Coord(lat=45.01, lon=7.0)]
    campionati = list(punti)
    elevazioni = [1000.0, 1100.0]
    profilo = profilo_da_elevazioni(punti, campionati, elevazioni)
    assert profilo.dislivello_positivo_m >= 0
    assert profilo.quota_minima_m == 1000
    assert profilo.quota_massima_m == 1100
    assert profilo.punti_quotati == 2

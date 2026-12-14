from trekking_mcp.jobs.profilo_batch import SQL_CANDIDATI, riga_da_profilo
from trekking_mcp.models import Coord, ProfiloAltimetrico, PuntoQuotato


def test_candidati_solo_senza_profilo():
    """Un nuovo caricato_il non deve rimettere in coda tutta la cache."""
    assert "caricato_il" not in SQL_CANDIDATI
    assert "calcolato_il <" not in SQL_CANDIDATI
    assert "p.osm_id IS NULL" in SQL_CANDIDATI


def test_riga_profilo_da_aggregati():
    profilo = ProfiloAltimetrico(
        punti=[PuntoQuotato(coord=Coord(lat=45.0, lon=7.0), quota_m=1000)],
        lunghezza_km=3.2,
        dislivello_positivo_m=100,
        dislivello_negativo_m=90,
        quota_minima_m=900,
        quota_massima_m=1000,
        punti_quotati=1,
        passo_effettivo_m=100,
    )
    riga = riga_da_profilo(123, profilo, fonte="open-meteo")
    assert riga["osm_id"] == 123
    assert riga["dislivello_positivo_m"] == 100
    assert riga["dislivello_negativo_m"] == 90
    assert "dislivello_salita_m" not in riga
    assert "dislivello_totale_verso_m" not in riga
    assert isinstance(riga["punti"], list)
    assert riga["punti"][0]["lat"] == 45.0
    assert riga["punti"][0]["quota_m"] == 1000


def test_coords_da_linestring_geojson():
    from trekking_mcp.jobs.profilo_batch import coords_da_geojson

    geo = '{"type":"LineString","coordinates":[[7.0,45.0],[7.1,45.1]]}'
    punti = coords_da_geojson(geo)
    assert len(punti) == 2
    assert punti[0].lat == 45.0 and punti[0].lon == 7.0

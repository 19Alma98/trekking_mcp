import pytest

from trekking_mcp.sources import overpass

URL = "https://progetto.supabase.co"
CHIAVE = "sb_publishable_prova"


@pytest.fixture
def con_supabase(risorse_con):
    return risorse_con(supabase_url=URL, supabase_chiave=CHIAVE)


@pytest.fixture
def risorse(con_supabase):
    return con_supabase


@pytest.mark.asyncio
async def test_leggi_profilo_da_supabase(monkeypatch, risorse):
    async def fake_rpc_json(funzione, argomenti):
        assert funzione == "osm_leggi_profilo"
        assert argomenti["relation_id"] == 42
        return {
            "osm_relation_id": 42,
            "lunghezza_km": 5.5,
            "dislivello_positivo_m": 400,
            "dislivello_negativo_m": 390,
            "quota_minima_m": 700,
            "quota_massima_m": 1100,
            "passo_effettivo_m": 100,
            "punti_quotati": 3,
            "punti": [
                {"lat": 45.0, "lon": 7.0, "quota_m": 700},
                {"lat": 45.01, "lon": 7.01, "quota_m": 1100},
                {"lat": 45.02, "lon": 7.02, "quota_m": 710},
            ],
            "fonte": "open-meteo",
        }

    assert risorse.supabase is not None
    monkeypatch.setattr(risorse.supabase, "rpc_json", fake_rpc_json)

    profilo = await overpass.leggi_profilo(risorse, 42)
    assert profilo is not None
    assert profilo.lunghezza_km == pytest.approx(5.5)
    assert profilo.dislivello_positivo_m == 400
    assert len(profilo.punti) == 3


@pytest.mark.asyncio
async def test_leggi_profilo_assente_restituisce_none(monkeypatch, risorse):
    async def fake_rpc_json(funzione, argomenti):
        return None

    assert risorse.supabase is not None
    monkeypatch.setattr(risorse.supabase, "rpc_json", fake_rpc_json)
    assert await overpass.leggi_profilo(risorse, 99) is None


def _payload_profilo_base(**override):
    base = {
        "osm_relation_id": 42,
        "lunghezza_km": 5.5,
        "dislivello_positivo_m": 400,
        "dislivello_negativo_m": 390,
        "quota_minima_m": 700,
        "quota_massima_m": 1100,
        "passo_effettivo_m": 100,
        "punti_quotati": 2,
        "punti": [
            {"lat": 45.0, "lon": 7.0, "quota_m": 700},
            {"lat": 45.01, "lon": 7.01, "quota_m": 1100},
        ],
        "fonte": "open-meteo",
    }
    base.update(override)
    return base


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "dislivello_positivo_m,dislivello_negativo_m",
    [
        (None, 390),
        (400, None),
        ("n/a", 390),
        (400, "bad"),
    ],
)
async def test_leggi_profilo_dislivello_incompleto_none(
    monkeypatch, risorse, dislivello_positivo_m, dislivello_negativo_m
):
    async def fake_rpc_json(funzione, argomenti):
        return _payload_profilo_base(
            dislivello_positivo_m=dislivello_positivo_m,
            dislivello_negativo_m=dislivello_negativo_m,
        )

    assert risorse.supabase is not None
    monkeypatch.setattr(risorse.supabase, "rpc_json", fake_rpc_json)
    assert await overpass.leggi_profilo(risorse, 42) is None


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "punti",
    [
        [],
        [{"lat": 45.0, "lon": 7.0, "quota_m": 700}],
        [{"lat": 45.0, "lon": 7.0}],  # punto incompleto, filtrato
    ],
)
async def test_leggi_profilo_pochi_punti_none(monkeypatch, risorse, punti):
    async def fake_rpc_json(funzione, argomenti):
        return _payload_profilo_base(punti=punti)

    assert risorse.supabase is not None
    monkeypatch.setattr(risorse.supabase, "rpc_json", fake_rpc_json)
    assert await overpass.leggi_profilo(risorse, 42) is None

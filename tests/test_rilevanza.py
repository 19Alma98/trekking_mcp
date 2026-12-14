"""Ordinamento per rilevanza dei sentieri e ricerca per passaggio dalla meta."""

from __future__ import annotations

from trekking_mcp.models import Coord, Localita, Sentiero
from trekking_mcp.sources.overpass import sentiero_da_relation
from trekking_mcp.sources.rilevanza import importanza, ordina_per_rilevanza
from trekking_mcp.tools.sentieri import esegui_sentieri_verso_localita

# Risposta reale di `osm_sentieri_attorno` intorno alla Bocchetta del Lago
# (sopra Oropa, verso il Mucrone), piu' il C19 che prima usciva per primo.
VICINO_MUCRONE = [
    {"id": 3161823, "tags": {"ref": "GTA", "name": "GTA: Oropa - Rifugio Coda", "from": "Oropa",
                             "to": "Rifugio Coda", "network": "nwn"}, "distanza_m": 1},
    {"id": 7669986, "tags": {"ref": "SI", "from": "Rifugio Coda", "to": "Santuario di Oropa",
                             "network": "nwn"}, "distanza_m": 1},
    {"id": 2283308, "tags": {"ref": "D13", "name": "D13 - Delubro - Oropa Sport", "from": "Delubro",
                             "to": "Oropa Sport, bivio BIAD13-BIAD24", "network": "lwn"}, "distanza_m": 1},
    {"id": 5459078, "tags": {"name": "Itinerario Processione Fontainemore Oropa", "network": "lwn"},
     "distanza_m": 1},
    {"id": 9733603, "tags": {"ref": "D32", "from": "Bivio BIAD13-BIAD32",
                             "to": "Monte Tovo, bivio BIAD14-BIAD32", "network": "lwn"}, "distanza_m": 88},
    {"id": 11246892, "tags": {"ref": "D32B", "from": "Rifugio Rosazza, bivio BIAD13-BIAD32B",
                              "to": "Alpe Trotta, bivio BIAD32-BIAD32B", "network": "lwn"}, "distanza_m": 234},
    {"id": 100, "tags": {"ref": "C19", "name": "verso Mucrone", "network": "lwn"}, "distanza_m": 300},
]  # fmt: skip


def _sentieri() -> list[Sentiero]:
    return [sentiero_da_relation({"type": "relation", **el}) for el in VICINO_MUCRONE]  # type: ignore[typeddict-item]


def test_gli_itinerari_nazionali_vengono_prima_dei_raccordi():
    ordinati = ordina_per_rilevanza(_sentieri(), testo="Mucrone")
    assert [s.ref for s in ordinati[:2]] == ["GTA", "SI"]
    assert ordinati[0].distanza_km == 0.0


def test_il_toponimo_nel_nome_e_un_bonus_non_un_filtro():
    c19 = next(s for s in _sentieri() if s.ref == "C19")
    assert importanza(c19, testo="Mucrone") > importanza(c19)
    ordinati = ordina_per_rilevanza(_sentieri(), testo="Mucrone")
    assert len(ordinati) == len(VICINO_MUCRONE), "nessun sentiero scartato perche' non nomina la meta"


def test_la_distanza_pesa_a_parita_di_importanza():
    vicino = Sentiero(osm_relation_id=1, ref="A", rete="lwn", distanza_km=0.5, osm_url="u")
    lontano = Sentiero(osm_relation_id=2, ref="B", rete="lwn", distanza_km=8.0, osm_url="u")
    assert [s.osm_relation_id for s in ordina_per_rilevanza([lontano, vicino])] == [1, 2]


def test_passare_dalla_partenza_conta():
    da_oropa = Sentiero(osm_relation_id=1, ref="X", rete="lwn", distanza_km=0.0, distanza_partenza_km=0.0, osm_url="u")
    altrove = Sentiero(osm_relation_id=2, ref="Y", rete="lwn", distanza_km=0.0, distanza_partenza_km=9.0, osm_url="u")
    assert [s.osm_relation_id for s in ordina_per_rilevanza([altrove, da_oropa])] == [1, 2]


async def test_verso_localita_allarga_se_pochi_sentieri_passano_dalla_meta(monkeypatch, risorse):
    chiamate: list[int] = []

    async def _geo(*_a, **_k):
        return [Localita(nome="Monte Mucrone", tipo="peak", coord=Coord(lat=45.635, lon=7.955))]

    async def _attorno(_risorse, *, raggio_m, **_k):
        chiamate.append(raggio_m)
        if raggio_m <= 500:
            return [Sentiero(osm_relation_id=1, ref="C19", rete="lwn", distanza_km=0.0, osm_url="u")]
        return [
            Sentiero(osm_relation_id=1, ref="C19", rete="lwn", distanza_km=0.0, osm_url="u"),
            Sentiero(osm_relation_id=2, ref="GTA", rete="nwn", distanza_km=0.8, osm_url="u"),
        ]

    monkeypatch.setattr("trekking_mcp.tools.sentieri.nominatim.cerca", _geo)
    monkeypatch.setattr("trekking_mcp.tools.sentieri.overpass.cerca_sentieri_attorno", _attorno)

    out = await esegui_sentieri_verso_localita(risorse, nome="Monte Mucrone", includi_ricoveri=False)

    assert chiamate == [500, 5000]
    assert [s.ref for s in out.sentieri] == ["GTA", "C19"], "senza duplicati, il nazionale prima"


async def test_esplora_cerca_i_sentieri_per_tracciato(monkeypatch, risorse):
    from trekking_mcp.tools.esplora import esegui_esplora_zona

    argomenti: dict[str, object] = {}

    async def _attorno(_risorse, **kwargs):
        argomenti.update(kwargs)
        return []

    async def _vuoto(*_a, **_k):
        return {"elements": []}

    async def _nessuno(*_a, **_k):
        return []

    monkeypatch.setattr("trekking_mcp.tools.esplora.overpass.cerca_sentieri_attorno", _attorno)
    monkeypatch.setattr("trekking_mcp.tools.esplora.overpass.da_supabase_o_overpass", _vuoto)
    monkeypatch.setattr("trekking_mcp.tools.esplora.overpass.cerca_ricoveri", _nessuno)

    await esegui_esplora_zona(risorse, lat=45.566, lon=8.054, raggio_km=20)

    assert argomenti == {"lat": 45.566, "lon": 8.054, "raggio_m": 20000}

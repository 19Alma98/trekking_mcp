import importlib.util
from pathlib import Path

import pytest

_spec = importlib.util.spec_from_file_location("novita_osm", Path(__file__).parent.parent / "scripts" / "novita_osm.py")
assert _spec and _spec.loader
novita_osm = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(novita_osm)


def test_sequenza_da_stato():
    stato = "# commento\ntimestamp=2026-12-21T21\\:20\\:50Z\nsequenceNumber=4650\n"
    assert novita_osm.sequenza_da_stato(stato) == 4650
    assert novita_osm.sequenza_da_stato("<html>errore</html>") is None


@pytest.mark.parametrize(
    ("pubblicata", "caricata", "attese"),
    [(11, 10, True), (10, 10, False), (None, 10, True), (10, None, True)],
)
def test_nel_dubbio_si_carica(pubblicata, caricata, attese):
    assert novita_osm.ci_sono_novita(pubblicata, caricata) is attese

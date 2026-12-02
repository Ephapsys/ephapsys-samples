"""train_language.py stops the SDK heartbeat however the run ends (issue #204).

Run: pytest modulators/language/tests/test_heartbeat_cleanup.py (needs the ephapsys SDK installed).
"""
import importlib.util
from pathlib import Path

import pytest

_PATH = Path(__file__).resolve().parents[1] / "train_language.py"


@pytest.fixture()
def tl():
    spec = importlib.util.spec_from_file_location("train_language_under_test", _PATH)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


class _Client:
    def __init__(self):
        self.stopped = 0
        self.progress = []

    def stop_heartbeat(self):
        self.stopped += 1

    def set_heartbeat_progress(self, step=None, phase=None):
        self.progress.append((step, phase))


@pytest.mark.parametrize("outcome", [None, RuntimeError, KeyboardInterrupt, SystemExit])
def test_main_stops_heartbeat_on_every_exit(tl, monkeypatch, outcome):
    client = _Client()

    def fake_main():
        tl._HEARTBEAT_CLIENT[0] = client
        if outcome is not None:
            raise outcome()

    monkeypatch.setattr(tl, "_main", fake_main)
    if outcome is None:
        tl.main()
    else:
        with pytest.raises(outcome):
            tl.main()
    assert client.stopped == 1


def test_helpers_are_noops_without_a_heartbeat_capable_sdk(tl):
    tl._HEARTBEAT_CLIENT[0] = object()  # an older SDK client
    tl.stop_heartbeat()
    tl.heartbeat_progress(step=1, phase_name="training")


def test_phase_tags_the_heartbeat(tl):
    client = _Client()
    tl._HEARTBEAT_CLIENT[0] = client
    tl.phase("Loading model")
    tl.heartbeat_progress(step=3)
    assert client.progress == [(None, "Loading model"), (3, None)]

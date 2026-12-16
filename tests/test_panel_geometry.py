import importlib.util
import json
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
RUN_HUB = ROOT / "packaging" / "run_hub.py"


def _load_run_hub():
    spec = importlib.util.spec_from_file_location("run_hub_panel_geometry_test", RUN_HUB)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


@pytest.fixture
def mod(tmp_path, monkeypatch):
    m = _load_run_hub()
    monkeypatch.setattr(m, "PANEL_GEOMETRY_FILE", str(tmp_path / "panel_window.json"))
    monkeypatch.setattr(m, "_log", lambda *a, **k: None)
    monkeypatch.setattr(m, "_work_area", lambda: (0, 0, 1920, 1080))
    monkeypatch.setattr(m, "_virtual_screen", lambda: (0, 0, 1920, 1080))
    return m


def test_default_is_centered_when_no_saved_geometry(mod):
    assert mod._panel_geometry() == (160, 43, 1600, 993)
    assert not Path(mod.PANEL_GEOMETRY_FILE).exists()


def test_saved_geometry_is_restored(mod):
    assert mod._save_panel_geometry((120, 90, 1200, 800)) is True
    assert mod._panel_geometry() == (120, 90, 1200, 800)
    data = json.loads(Path(mod.PANEL_GEOMETRY_FILE).read_text(encoding="utf-8"))
    assert data == {"x": 120, "y": 90, "w": 1200, "h": 800}


def test_invalid_or_corrupt_saved_geometry_falls_back(mod):
    path = Path(mod.PANEL_GEOMETRY_FILE)
    path.write_text(json.dumps({"x": -5000, "y": 10, "w": 1000, "h": 700}),
                    encoding="utf-8")
    assert mod._load_panel_geometry() is None
    assert mod._panel_geometry() == (160, 43, 1600, 993)

    path.write_text("{not-json", encoding="utf-8")
    assert mod._load_panel_geometry() is None

    # too small
    assert mod._fit_panel_rect(0, 0, 300, 200) is None
    # title bar pushed off the bottom
    assert mod._fit_panel_rect(0, 1080, 800, 600) is None


def test_resolution_shrink_clamps_saved_geometry(mod, monkeypatch):
    assert mod._save_panel_geometry((300, 100, 1500, 900)) is True
    monkeypatch.setattr(mod, "_virtual_screen", lambda: (0, 0, 1280, 720))
    monkeypatch.setattr(mod, "_work_area", lambda: (0, 0, 1280, 720))
    assert mod._load_panel_geometry() == (0, 0, 1280, 720)


def test_remember_panel_geometry_persists_visible_rect(mod, monkeypatch):
    monkeypatch.setattr(mod, "_visible_rect", lambda _hwnd: (50, 60, 1000, 700))
    mod._remember_panel_geometry(object())
    assert mod._load_panel_geometry() == (50, 60, 1000, 700)

    # minimized/offscreen rects are rejected and keep the previous file
    monkeypatch.setattr(mod, "_visible_rect", lambda _hwnd: (-32000, -32000, 160, 28))
    mod._remember_panel_geometry(object())
    assert mod._load_panel_geometry() == (50, 60, 1000, 700)


def test_save_is_atomic_and_keeps_old_file_on_failure(mod, monkeypatch):
    assert mod._save_panel_geometry((100, 100, 900, 600)) is True
    before = Path(mod.PANEL_GEOMETRY_FILE).read_text(encoding="utf-8")

    def boom(_src, _dst):
        raise OSError("replace failed")

    monkeypatch.setattr(mod.os, "replace", boom)
    assert mod._save_panel_geometry((200, 200, 1000, 700)) is False

    path = Path(mod.PANEL_GEOMETRY_FILE)
    assert path.read_text(encoding="utf-8") == before
    leftovers = [p.name for p in path.parent.iterdir() if ".tmp-" in p.name]
    assert leftovers == []

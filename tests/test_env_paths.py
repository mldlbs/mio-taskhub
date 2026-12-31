import os
import subprocess
import sys
from pathlib import Path

import pytest

from mio_taskhub.env_paths import EnvPathError, env_path


def test_env_path_default_and_absolute(tmp_path, monkeypatch):
    monkeypatch.delenv("MIO_X_PATH", raising=False)
    assert env_path("MIO_X_PATH", tmp_path / "d") == tmp_path / "d"
    monkeypatch.setenv("MIO_X_PATH", str(tmp_path / "x"))
    assert env_path("MIO_X_PATH", tmp_path / "d") == tmp_path / "x"


def test_env_path_rejects_relative(monkeypatch):
    monkeypatch.setenv("MIO_X_PATH", "relative/path")
    with pytest.raises(EnvPathError):
        env_path("MIO_X_PATH", "/tmp/d")


def test_materials_dir_rejects_relative(tmp_path, monkeypatch):
    from mio_taskhub.materials.pipeline import materials_dir
    monkeypatch.setenv("MIO_MATERIALS_DIR", "relative-materials")
    with pytest.raises(EnvPathError):
        materials_dir()
    monkeypatch.setenv("MIO_MATERIALS_DIR", str(tmp_path / "m"))
    assert materials_dir() == tmp_path / "m"


def test_db_module_fails_closed_on_relative_path(tmp_path):
    env = os.environ.copy()
    env["MIO_TASKHUB_DB"] = "relative-taskhub.db"
    env["PYTHONPATH"] = str(Path(__file__).resolve().parents[1])
    proc = subprocess.run(
        [sys.executable, "-c", "import mio_taskhub.db"],
        cwd=tmp_path, env=env, capture_output=True, text=True, check=False)
    assert proc.returncode != 0
    assert "MIO_TASKHUB_DB" in (proc.stderr + proc.stdout)
    assert not (tmp_path / "relative-taskhub.db").exists()

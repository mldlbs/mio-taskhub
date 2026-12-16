import os

import pytest

from mio_taskhub.atomic import atomic_write_bytes, atomic_write_json, atomic_write_text


def test_atomic_write_text_replaces_and_leaves_no_tmp(tmp_path):
    target = tmp_path / "sub" / "state.json"
    atomic_write_text(target, "one")
    assert target.read_text(encoding="utf-8") == "one"
    atomic_write_text(target, "two")
    assert target.read_text(encoding="utf-8") == "two"
    leftovers = [p.name for p in target.parent.iterdir() if ".tmp-" in p.name]
    assert leftovers == []


def test_atomic_write_json_roundtrip(tmp_path):
    target = tmp_path / "state.json"
    atomic_write_json(target, {"a": 1, "b": "中文"})
    import json
    assert json.loads(target.read_text(encoding="utf-8")) == {"a": 1, "b": "中文"}


def test_atomic_write_keeps_old_file_when_replace_fails(tmp_path, monkeypatch):
    target = tmp_path / "state.txt"
    atomic_write_text(target, "old")

    def boom(src, dst):
        raise OSError("replace failed")

    monkeypatch.setattr(os, "replace", boom)
    with pytest.raises(OSError):
        atomic_write_text(target, "new")
    assert target.read_text(encoding="utf-8") == "old"
    assert [p.name for p in tmp_path.iterdir() if ".tmp-" in p.name] == []


def test_atomic_write_permissions_on_posix(tmp_path):
    if os.name == "nt":
        pytest.skip("POSIX permissions")
    target = tmp_path / "secret.txt"
    atomic_write_bytes(target, b"x", mode=0o600)
    assert (target.stat().st_mode & 0o777) == 0o600

from __future__ import annotations

import os
import subprocess
import sys
from pathlib import Path

import pytest

from mio_taskhub.verification_executor import (
    VerificationError,
    VerificationProfile,
    capture_workspace_snapshot,
    execute_profile,
    _git,
)


def _repo(tmp_path: Path) -> Path:
    root = tmp_path / "repo"
    root.mkdir()
    subprocess.run(["git", "init", "-q", str(root)], check=True)
    subprocess.run(["git", "-C", str(root), "config", "user.email", "test@example.invalid"], check=True)
    subprocess.run(["git", "-C", str(root), "config", "user.name", "Test"], check=True)
    (root / ".gitignore").write_text("*.ignored\n", encoding="utf-8")
    (root / "tracked.txt").write_text("base\n", encoding="utf-8")
    subprocess.run(["git", "-C", str(root), "add", ".gitignore", "tracked.txt"], check=True)
    subprocess.run(["git", "-C", str(root), "commit", "-qm", "base"], check=True)
    return root


def _profile(*args: str, timeout: int = 10, output_limit: int = 128) -> VerificationProfile:
    return VerificationProfile(
        profile_id="test-profile",
        argv=(sys.executable, *args),
        timeout_seconds=timeout,
        max_output_bytes=output_limit,
    )


def test_snapshot_changes_for_tracked_and_untracked_files(tmp_path: Path):
    root = _repo(tmp_path)
    before = capture_workspace_snapshot(root)
    (root / "tracked.txt").write_text("changed\n", encoding="utf-8")
    tracked_changed = capture_workspace_snapshot(root)
    assert tracked_changed.fingerprint != before.fingerprint

    (root / "new.txt").write_text("new\n", encoding="utf-8")
    untracked_added = capture_workspace_snapshot(root)
    assert untracked_added.fingerprint != tracked_changed.fingerprint


def test_snapshot_includes_executable_mode_changes(tmp_path: Path):
    if os.name != "posix":
        pytest.skip("POSIX executable mode semantics")
    root = _repo(tmp_path)
    before = capture_workspace_snapshot(root)
    (root / "tracked.txt").chmod(0o755)
    after = capture_workspace_snapshot(root)
    assert after.fingerprint != before.fingerprint


def test_snapshot_records_deleted_tracked_files(tmp_path: Path):
    root = _repo(tmp_path)
    before = capture_workspace_snapshot(root)
    (root / "tracked.txt").unlink()
    after = capture_workspace_snapshot(root)
    assert after.fingerprint != before.fingerprint


def test_snapshot_includes_ignored_untracked_files(tmp_path: Path):
    root = _repo(tmp_path)
    before = capture_workspace_snapshot(root)
    (root / "secret.ignored").write_text("ignored\\n", encoding="utf-8")
    after = capture_workspace_snapshot(root)
    assert after.fingerprint != before.fingerprint
    assert after.ignored_files_excluded is False


def test_snapshot_includes_git_index_state(tmp_path: Path):
    root = _repo(tmp_path)
    (root / "tracked.txt").write_text("staged candidate\\n", encoding="utf-8")
    before = capture_workspace_snapshot(root)
    subprocess.run(["git", "-C", str(root), "add", "tracked.txt"], check=True)
    after = capture_workspace_snapshot(root)
    assert after.fingerprint != before.fingerprint

def test_snapshot_excludes_only_explicit_generated_paths(tmp_path: Path):
    root = _repo(tmp_path)
    before = capture_workspace_snapshot(root, exclude_paths=(".pytest_cache",))
    cache = root / ".pytest_cache"
    cache.mkdir()
    (cache / "lastfailed").write_text("generated", encoding="utf-8")
    after = capture_workspace_snapshot(root, exclude_paths=(".pytest_cache",))
    assert after.fingerprint == before.fingerprint


def test_snapshot_refuses_to_exclude_tracked_files(tmp_path: Path):
    root = _repo(tmp_path)
    with pytest.raises(VerificationError, match="snapshot_exclude_contains_tracked_file"):
        capture_workspace_snapshot(root, exclude_paths=("tracked.txt",))


def test_profile_rejects_unsafe_snapshot_exclusion():
    profile = VerificationProfile(
        profile_id="bad-exclude",
        argv=(sys.executable, "-V"),
        snapshot_excludes=("../outside",),
    )
    with pytest.raises(VerificationError, match="profile_snapshot_exclude_invalid"):
        profile.validate()


def test_executor_uses_profile_exclusions_for_generated_output(tmp_path: Path):
    root = _repo(tmp_path)
    profile = VerificationProfile(
        profile_id="test-cache-output",
        argv=(
            sys.executable,
            "-c",
            (
                "from pathlib import Path; "
                "Path('.pytest_cache').mkdir(); "
                "Path('.pytest_cache/cache').write_text('generated')"
            ),
        ),
        snapshot_excludes=(".pytest_cache",),
    )
    result = execute_profile(root, profile)
    assert result.status == "passed"


def test_snapshot_rejects_hostile_index_path(tmp_path: Path, monkeypatch):
    root = _repo(tmp_path)
    real_git = _git

    def fake_git(workspace, *args):
        if args == ("ls-files", "--cached", "-z"):
            return "../outside.txt" + chr(0)
        if args == ("ls-files", "--others", "-z"):
            return ""
        return real_git(workspace, *args)

    monkeypatch.setattr("mio_taskhub.verification_executor._git", fake_git)
    with pytest.raises(VerificationError, match="snapshot_path_escape"):
        capture_workspace_snapshot(root)

def test_snapshot_fails_closed_on_symlink(tmp_path: Path):
    root = _repo(tmp_path)
    target = tmp_path / "outside.txt"
    target.write_text("outside", encoding="utf-8")
    link = root / "outside-link"
    try:
        link.symlink_to(target)
    except (OSError, NotImplementedError):
        pytest.skip("symlink creation is unavailable on this platform")
    with pytest.raises(VerificationError, match="snapshot_symlink_not_allowed"):
        capture_workspace_snapshot(root)


def test_profile_success_and_bounded_output(tmp_path: Path):
    root = _repo(tmp_path)
    result = execute_profile(root, _profile("-c", "print('x' * 1000)", output_limit=32))
    assert result.status == "passed"
    assert result.exit_code == 0
    assert len(result.stdout_excerpt.encode("utf-8")) <= 32
    assert len(result.stdout_digest) == 64


def test_nonzero_exit_is_not_passed(tmp_path: Path):
    root = _repo(tmp_path)
    result = execute_profile(root, _profile("-c", "raise SystemExit(7)"))
    assert result.status == "failed"
    assert result.exit_code == 7
    assert result.failure_code == "command_nonzero_exit"


def test_timeout_is_not_passed(tmp_path: Path):
    root = _repo(tmp_path)
    result = execute_profile(root, _profile("-c", "import time; time.sleep(5)", timeout=1))
    assert result.status == "timed_out"
    assert result.failure_code == "command_timeout"


def test_workspace_change_during_execution_makes_result_stale(tmp_path: Path):
    root = _repo(tmp_path)
    result = execute_profile(
        root,
        _profile("-c", "from pathlib import Path; Path('generated.txt').write_text('changed')"),
    )
    assert result.status == "stale"
    assert result.failure_code == "workspace_changed_during_verification"


def test_executor_cleans_up_posix_descendants(tmp_path: Path):
    if os.name == "nt":
        pytest.skip("Windows process-tree cleanup requires separate Job Object support")
    root = _repo(tmp_path)
    result = execute_profile(
        root,
        _profile(
            "-c",
            "import subprocess, sys; subprocess.Popen([sys.executable, '-c', 'import time; time.sleep(30)'])",
        ),
    )
    assert result.status == "passed"
    assert result.exit_code == 0


def test_profile_rejects_relative_executable(tmp_path: Path):
    _repo(tmp_path)
    profile = VerificationProfile(profile_id="bad", argv=("python", "-V"))
    with pytest.raises(VerificationError, match="profile_executable_must_be_absolute_file"):
        profile.validate()

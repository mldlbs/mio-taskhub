"""Independent, fail-closed verification primitives.

This module is deliberately not wired into task completion or an API yet.
Profiles must be trusted, server-owned configuration; never construct them from
an Agent request. It is not an OS sandbox for untrusted repository code.
"""
from __future__ import annotations

import hashlib
import json
import os
import signal
import stat
import subprocess
import threading
import time
import uuid
from dataclasses import asdict, dataclass
from pathlib import Path
from typing import Mapping


MAX_SNAPSHOT_FILES = 20_000
MAX_SNAPSHOT_FILE_BYTES = 64 * 1024 * 1024
MAX_SNAPSHOT_TOTAL_BYTES = 512 * 1024 * 1024
MAX_CAPTURE_BYTES = 256 * 1024
READ_CHUNK_BYTES = 64 * 1024
DEFAULT_TIMEOUT_SECONDS = 600


class VerificationError(RuntimeError):
    """A fail-closed validation or execution error."""


@dataclass(frozen=True)
class WorkspaceSnapshot:
    root: str
    head: str
    fingerprint: str
    file_count: int
    total_bytes: int
    ignored_files_excluded: bool = False

    def as_dict(self) -> dict[str, object]:
        return asdict(self)


@dataclass(frozen=True)
class VerificationProfile:
    """Trusted server-side command profile; never accept this object from a client."""

    profile_id: str
    argv: tuple[str, ...]
    timeout_seconds: int = DEFAULT_TIMEOUT_SECONDS
    env: Mapping[str, str] | None = None
    max_output_bytes: int = MAX_CAPTURE_BYTES
    # Exact trusted paths for generated outputs only; never accept from an Agent.
    snapshot_excludes: tuple[str, ...] = ()

    def validate(self) -> None:
        if (
            not isinstance(self.profile_id, str)
            or not self.profile_id
            or not isinstance(self.argv, (tuple, list))
            or not self.argv
            or any(not isinstance(item, str) or not item for item in self.argv)
        ):
            raise VerificationError("profile_invalid")
        executable = Path(self.argv[0])
        if not executable.is_absolute() or not executable.is_file():
            raise VerificationError("profile_executable_must_be_absolute_file")
        if (
            isinstance(self.timeout_seconds, bool)
            or not isinstance(self.timeout_seconds, int)
            or not 1 <= self.timeout_seconds <= 3600
        ):
            raise VerificationError("profile_timeout_out_of_range")
        if (
            isinstance(self.max_output_bytes, bool)
            or not isinstance(self.max_output_bytes, int)
            or not 0 <= self.max_output_bytes <= MAX_CAPTURE_BYTES
        ):
            raise VerificationError("profile_output_limit_out_of_range")
        if not isinstance(self.snapshot_excludes, (tuple, list)):
            raise VerificationError("profile_snapshot_exclude_invalid")
        for relative in self.snapshot_excludes:
            if not isinstance(relative, str):
                raise VerificationError("profile_snapshot_exclude_invalid")
            parts = relative.split("/")
            if (
                not relative
                or relative.startswith("/")
                or "\\" in relative
                or ":" in parts[0]
                or any(part in ("", ".", "..") for part in parts)
            ):
                raise VerificationError("profile_snapshot_exclude_invalid")
        if self.env is not None and not isinstance(self.env, Mapping):
            raise VerificationError("profile_env_invalid")
        for key, value in (self.env or {}).items():
            if (
                not isinstance(key, str)
                or not isinstance(value, str)
                or not key
                or "=" in key
                or "\x00" in key
                or "\x00" in value
            ):
                raise VerificationError("profile_env_invalid")


@dataclass(frozen=True)
class VerificationResult:
    execution_id: str
    profile_id: str
    status: str
    exit_code: int | None
    snapshot_before: str
    snapshot_after: str
    stdout_digest: str
    stderr_digest: str
    stdout_excerpt: str
    stderr_excerpt: str
    duration_ms: int
    failure_code: str = ""


def _git(root: Path, *args: str) -> str:
    try:
        proc = subprocess.run(
            ["git", *args],
            cwd=str(root),
            stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            check=False,
            timeout=10,
            shell=False,
        )
    except (OSError, subprocess.TimeoutExpired) as exc:
        raise VerificationError("snapshot_git_unavailable") from exc
    if proc.returncode:
        raise VerificationError("snapshot_git_failed")
    return proc.stdout.decode("utf-8", "surrogateescape")


def _safe_workspace(workspace: str | os.PathLike[str]) -> Path:
    if not workspace:
        raise VerificationError("workspace_missing")
    try:
        root = Path(workspace).resolve(strict=True)
    except (OSError, RuntimeError) as exc:
        raise VerificationError("workspace_unresolvable") from exc
    if not root.is_dir():
        raise VerificationError("workspace_not_directory")
    top = Path(_git(root, "rev-parse", "--show-toplevel").strip()).resolve(strict=True)
    if top != root:
        raise VerificationError("workspace_must_be_repository_root")
    return root


def _entry_digest(root: Path, relative: str, *, tracked: bool) -> tuple[str, int]:
    # Reject hostile index paths before touching the filesystem. Backslashes and
    # drive prefixes are rejected too because this code also runs on Windows.
    parts = relative.split("/")
    if (
        not relative
        or relative.startswith("/")
        or "\\" in relative
        or ":" in parts[0]
        or any(part in ("", ".", "..") for part in parts)
    ):
        raise VerificationError("snapshot_path_escape")
    candidate = root.joinpath(*parts)
    try:
        info = candidate.lstat()
    except FileNotFoundError as exc:
        if tracked:
            return hashlib.sha256(b"DELETED").hexdigest(), 0
        raise VerificationError("snapshot_file_unreadable") from exc
    except OSError as exc:
        raise VerificationError("snapshot_file_unreadable") from exc
    if stat.S_ISLNK(info.st_mode):
        raise VerificationError("snapshot_symlink_not_allowed")
    if not stat.S_ISREG(info.st_mode):
        raise VerificationError("snapshot_non_regular_file")
    try:
        resolved = candidate.resolve(strict=True)
        resolved.relative_to(root)
    except (OSError, ValueError, RuntimeError) as exc:
        raise VerificationError("snapshot_path_escape") from exc
    if info.st_size > MAX_SNAPSHOT_FILE_BYTES:
        raise VerificationError("snapshot_file_too_large")

    digest = hashlib.sha256()
    # Executable-bit changes alter how a candidate is run even when bytes match.
    digest.update(str(stat.S_IMODE(info.st_mode)).encode("ascii"))
    digest.update(b"\x00")
    size = 0
    try:
        with candidate.open("rb") as stream:
            while chunk := stream.read(1024 * 1024):
                size += len(chunk)
                if size > MAX_SNAPSHOT_FILE_BYTES:
                    raise VerificationError("snapshot_file_too_large")
                digest.update(chunk)
    except OSError as exc:
        raise VerificationError("snapshot_file_unreadable") from exc
    return digest.hexdigest(), size


def capture_workspace_snapshot(
    workspace: str | os.PathLike[str],
    *,
    exclude_paths: tuple[str, ...] = (),
) -> WorkspaceSnapshot:
    """Fingerprint HEAD, Git index, tracked files, and all untracked files.

    Ignored and non-ignored untracked files are both included. Any incomplete
    scan, symlink, limit breach or git error raises VerificationError; callers
    must never translate it into a pass.
    """
    root = _safe_workspace(workspace)
    head = _git(root, "rev-parse", "HEAD").strip()
    tracked = _git(root, "ls-files", "--cached", "-z")
    # Include ignored files too: trusted commands may read them. Excluding them
    # would make the before/after fingerprint incomplete; limits fail closed.
    untracked = _git(root, "ls-files", "--others", "-z")
    index_state = _git(root, "ls-files", "--stage", "-z")
    tracked_paths = {item for item in tracked.split("\x00") if item}
    untracked_paths = {item for item in untracked.split("\x00") if item}
    excluded = set(exclude_paths)
    for relative in tracked_paths:
        if any(relative == item or relative.startswith(item + "/") for item in excluded):
            raise VerificationError("snapshot_exclude_contains_tracked_file")
    included_untracked = {
        relative for relative in untracked_paths
        if not any(relative == item or relative.startswith(item + "/") for item in excluded)
    }
    paths = tracked_paths | included_untracked
    if len(paths) > MAX_SNAPSHOT_FILES:
        raise VerificationError("snapshot_file_count_limit")
    digest = hashlib.sha256()
    digest.update(head.encode("ascii", "strict"))
    digest.update(b"\x00")
    digest.update(index_state.encode("utf-8", "surrogateescape"))
    digest.update(b"\x00")
    for relative in sorted(excluded):
        digest.update(relative.encode("utf-8", "surrogateescape"))
        digest.update(b"\x00")
    total_bytes = 0
    for relative in sorted(paths):
        file_digest, size = _entry_digest(root, relative, tracked=relative in tracked_paths)
        total_bytes += size
        if total_bytes > MAX_SNAPSHOT_TOTAL_BYTES:
            raise VerificationError("snapshot_total_size_limit")
        digest.update(relative.encode("utf-8", "surrogateescape"))
        digest.update(b"\x00")
        digest.update(file_digest.encode("ascii"))
        digest.update(b"\x00")
    return WorkspaceSnapshot(
        root=str(root),
        head=head,
        fingerprint=digest.hexdigest(),
        file_count=len(paths),
        total_bytes=total_bytes,
    )


class _BoundedCapture:
    def __init__(self, stream, limit: int):
        self.stream = stream
        self.limit = limit
        self.digest = hashlib.sha256()
        self.kept = bytearray()
        self.thread = threading.Thread(target=self._drain, daemon=True)

    def start(self) -> None:
        self.thread.start()

    def _drain(self) -> None:
        while chunk := self.stream.read(READ_CHUNK_BYTES):
            self.digest.update(chunk)
            remaining = self.limit - len(self.kept)
            if remaining > 0:
                self.kept.extend(chunk[:remaining])

    def finish(self) -> tuple[str, str, bool]:
        # Never let a failed process-tree cleanup hang the API worker forever.
        self.thread.join(timeout=5)
        return self.digest.hexdigest(), self.kept.decode("utf-8", "replace"), not self.thread.is_alive()


def _minimal_environment(profile_env: Mapping[str, str] | None) -> dict[str, str]:
    # Preserve only platform necessities; never inherit API/agent credentials.
    allowed = ("PATH", "SYSTEMROOT", "WINDIR", "TEMP", "TMP")
    env = {key: os.environ[key] for key in allowed if key in os.environ}
    env.update(dict(profile_env or {}))
    return env


def _kill_process_tree(proc: subprocess.Popen) -> None:
    if os.name == "nt":
        system_root = os.environ.get("SYSTEMROOT", r"C:\Windows")
        taskkill = Path(system_root) / "System32" / "taskkill.exe"
        if not taskkill.is_file():
            proc.kill()
            raise VerificationError("process_tree_kill_unavailable")
        subprocess.run(
            [str(taskkill), "/PID", str(proc.pid), "/T", "/F"],
            stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            timeout=10,
            check=False,
            shell=False,
        )
    else:
        try:
            os.killpg(proc.pid, signal.SIGKILL)
        except ProcessLookupError:
            pass


def execute_profile(
    workspace: str | os.PathLike[str],
    profile: VerificationProfile,
) -> VerificationResult:
    """Run one trusted profile and bind the result to stable before/after snapshots."""
    profile.validate()
    before = capture_workspace_snapshot(workspace, exclude_paths=profile.snapshot_excludes)
    execution_id = str(uuid.uuid4())
    started = time.monotonic()
    proc = None
    out_capture = err_capture = None
    status = "start_error"
    failure_code = ""
    exit_code = None
    try:
        kwargs: dict[str, object] = {}
        if os.name == "nt":
            kwargs["creationflags"] = getattr(subprocess, "CREATE_NEW_PROCESS_GROUP", 0)
        else:
            kwargs["start_new_session"] = True
        proc = subprocess.Popen(
            list(profile.argv),
            cwd=before.root,
            stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            shell=False,
            close_fds=True,
            env=_minimal_environment(profile.env),
            **kwargs,
        )
        assert proc.stdout is not None and proc.stderr is not None
        out_capture = _BoundedCapture(proc.stdout, profile.max_output_bytes)
        err_capture = _BoundedCapture(proc.stderr, profile.max_output_bytes)
        out_capture.start()
        err_capture.start()
        try:
            exit_code = proc.wait(timeout=profile.timeout_seconds)
            # On POSIX, kill any descendants left in this dedicated process group.
            # The group ID is the child PID because start_new_session=True.
            if os.name != "nt":
                try:
                    os.killpg(proc.pid, signal.SIGKILL)
                except ProcessLookupError:
                    pass
            status = "passed" if exit_code == 0 else "failed"
            if exit_code != 0:
                failure_code = "command_nonzero_exit"
        except subprocess.TimeoutExpired:
            _kill_process_tree(proc)
            proc.wait(timeout=10)
            status = "timed_out"
            failure_code = "command_timeout"
        stdout_digest, stdout_excerpt, stdout_complete = out_capture.finish()
        stderr_digest, stderr_excerpt, stderr_complete = err_capture.finish()
        if not (stdout_complete and stderr_complete):
            status = "failed"
            failure_code = "output_capture_incomplete"
    except Exception as exc:
        failure_code = exc.args[0] if isinstance(exc, VerificationError) and exc.args else "process_start_error"
        if proc is not None and proc.poll() is None:
            try:
                _kill_process_tree(proc)
                proc.wait(timeout=10)
            except Exception:
                failure_code = "process_cleanup_failed"
        if out_capture is not None:
            stdout_digest, stdout_excerpt, stdout_complete = out_capture.finish()
        else:
            stdout_digest, stdout_excerpt, stdout_complete = hashlib.sha256(b"").hexdigest(), "", True
        if err_capture is not None:
            stderr_digest, stderr_excerpt, stderr_complete = err_capture.finish()
        else:
            stderr_digest, stderr_excerpt, stderr_complete = hashlib.sha256(b"").hexdigest(), "", True
        if not (stdout_complete and stderr_complete):
            failure_code = "output_capture_incomplete"

    try:
        after = capture_workspace_snapshot(before.root, exclude_paths=profile.snapshot_excludes)
    except VerificationError:
        after_fingerprint = ""
        status = "stale"
        failure_code = "snapshot_after_failed"
    else:
        after_fingerprint = after.fingerprint
        if after.fingerprint != before.fingerprint:
            status = "stale"
            failure_code = "workspace_changed_during_verification"

    if status == "passed" and (exit_code != 0 or not after_fingerprint):
        status = "failed"
        failure_code = failure_code or "verification_result_incomplete"

    return VerificationResult(
        execution_id=execution_id,
        profile_id=profile.profile_id,
        status=status,
        exit_code=exit_code,
        snapshot_before=before.fingerprint,
        snapshot_after=after_fingerprint,
        stdout_digest=stdout_digest,
        stderr_digest=stderr_digest,
        stdout_excerpt=stdout_excerpt,
        stderr_excerpt=stderr_excerpt,
        duration_ms=int((time.monotonic() - started) * 1000),
        failure_code=failure_code,
    )


def result_digest(result: VerificationResult, profile_fingerprint: str) -> str:
    """Canonical digest for persistence/attestation by a later integration layer."""
    payload = asdict(result)
    payload["profile_fingerprint"] = profile_fingerprint
    encoded = json.dumps(payload, sort_keys=True, separators=(",", ":"), ensure_ascii=False)
    return hashlib.sha256(encoded.encode("utf-8")).hexdigest()

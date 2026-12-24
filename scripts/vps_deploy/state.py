"""Stack-scoped deployment state under the registry-owned deployment root.

<root>/
  lock                              exclusive stack operation lock
  active.json                       authoritative active release record (commit point)
  active-manifest.json              copy of the active immutable manifest
  previous.json / previous-manifest.json   last superseded successful release
  manifests/<deployment-id>.json    write-once canonical manifest copies
  releases/<deployment-id>/<attempt>/   staged Compose files, overrides, request
  history/deployments.jsonl         append-only sanitized records
  runtime/generations.override.json derived runtime-secret generation labels
  stack.env                         optional operator-owned, non-secret interpolation values
"""

from __future__ import annotations

import json
import os
import re
import secrets
import stat
import sys
import time
from collections.abc import Callable, Mapping
from contextlib import suppress
from dataclasses import dataclass
from datetime import datetime
from typing import Any

from toolkit_common import compact_timestamp, dump_json, is_integer, is_record, iso_timestamp, parse_json_strict, read_text, utc_now

from .contract import DEPLOYMENT_ID, DeployError, fail, matches

_POSIX = sys.platform != "win32"
_OPEN_FLAGS = getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_BINARY", 0)
_ATTEMPT = re.compile(r"[0-9]{8}T[0-9]{6}Z-[a-f0-9]{8}")
_RELEASE_PATH = re.compile(rf"releases/{DEPLOYMENT_ID.pattern}/{_ATTEMPT.pattern}")
_ROOT_MISSING = "deployment root does not exist; provision it before deploying"


@dataclass(frozen=True)
class StackLock:
    waited: bool
    path: str

    def release(self) -> None:
        with suppress(FileNotFoundError):
            os.unlink(self.path)


@dataclass(frozen=True)
class StagedRelease:
    attempt: str
    path: str
    relative: str


def _read_boot_id() -> str:
    try:
        return read_text("/proc/sys/kernel/random/boot_id").strip()
    except OSError:
        return ""


def _process_alive(pid: int) -> bool:
    if not _POSIX:
        return True  # os.kill(pid, 0) would send Ctrl+C on Windows; assume a live holder
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    except OverflowError:
        return False
    return True


def _write(descriptor: int, content: str) -> None:
    with os.fdopen(descriptor, "wb") as handle:
        handle.write(content.encode("utf-8"))
        handle.flush()
        os.fsync(handle.fileno())


def _sync_directory(path: str) -> None:
    if not _POSIX:
        return
    descriptor = os.open(path, os.O_RDONLY | getattr(os, "O_DIRECTORY", 0))
    try:
        os.fsync(descriptor)
    finally:
        os.close(descriptor)


def _lstat_optional(path: str) -> os.stat_result | None:
    try:
        return os.lstat(path)
    except FileNotFoundError:
        return None


class StackState:
    def __init__(
        self, root: str, *, expected_uid: int | None = 0 if _POSIX else None, now: Callable[[], datetime] = utc_now,
        random: Callable[[], str] = lambda: secrets.token_hex(4), sleep: Callable[[float], None] = time.sleep, pid: int | None = None,
        boot_id: Callable[[], str] = _read_boot_id, process_alive: Callable[[int], bool] = _process_alive,
    ) -> None:
        """`expected_uid=None` disables ownership checks for unprivileged test fixtures."""
        self.root = root
        self._expected_uid = expected_uid
        self._now = now
        self._random = random
        self._sleep = sleep
        self._pid = os.getpid() if pid is None else pid
        self._boot_id = boot_id
        self._process_alive = process_alive

    def path(self, *parts: str) -> str:
        return os.path.join(self.root, *parts)

    def _unsafe(self, info: os.stat_result) -> bool:
        return _POSIX and self._expected_uid is not None and (info.st_uid != self._expected_uid or bool(info.st_mode & 0o022))

    def verify_root(self) -> None:
        """The root is a provisioning prerequisite: it must exist, be a real directory chain and be root-controlled."""
        chain = [self.root]
        if _POSIX:
            segments = [segment for segment in self.root.split("/") if segment]
            chain = ["/" + "/".join(segments[: index + 1]) for index in range(len(segments))]
        for current in chain:
            try:
                info = os.lstat(current)
            except OSError as error:
                raise DeployError("configuration", _ROOT_MISSING) from error
            if not stat.S_ISDIR(info.st_mode):
                fail("configuration", "deployment root path must be real directories without symbolic links")
        if self._unsafe(os.lstat(self.root)):
            fail("configuration", "deployment root must be owned by root and not group/world writable")

    def ensure_layout(self) -> None:
        self.verify_root()
        for name in ("manifests", "releases", "history", "runtime"):
            self._ensure_directory(self.path(name))

    def _ensure_directory(self, path: str) -> None:
        with suppress(FileExistsError):
            os.mkdir(path, 0o750)
        info = os.lstat(path)
        if not stat.S_ISDIR(info.st_mode):
            fail("filesystem", "deployment state directory is not a real directory")
        if self._unsafe(info):
            fail("filesystem", "deployment state directory has unsafe ownership or permissions")

    def acquire_lock(self, *, timeout_seconds: float, operation: str, deployment_id: str = "") -> StackLock:
        """Take the exclusive stack lock.

        A live holder makes later operations wait (bounded); a holder from a
        previous boot or a dead process is reclaimed.
        """
        path = self.path("lock")
        deadline = time.monotonic() + timeout_seconds
        owner = dump_json({
            "pid": self._pid, "bootId": self._boot_id(), "operation": operation, "deploymentId": deployment_id,
            "acquiredAt": iso_timestamp(self._now()),
        })
        waited = False
        while True:
            try:
                _write(os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL | _OPEN_FLAGS, 0o600), f"{owner}\n")
                return StackLock(waited, path)
            except FileExistsError:
                pass
            except OSError as error:
                raise DeployError("lock", "cannot create the stack lock") from error
            if self._is_stale(path):
                with suppress(FileNotFoundError):
                    os.unlink(path)
                continue
            if time.monotonic() >= deadline:
                fail("lock", f"another operation holds the stack lock; gave up after {timeout_seconds} seconds")
            waited = True
            self._sleep(1)

    def _is_stale(self, path: str) -> bool:
        try:
            if not stat.S_ISREG(os.lstat(path).st_mode):
                fail("lock", "stack lock is not a regular file")
            owner = json.loads(read_text(path))
        except (FileNotFoundError, ValueError):
            return False
        if not is_record(owner) or not is_integer(owner.get("pid")) or owner["pid"] <= 0:
            return False
        boot_id = self._boot_id()
        if owner.get("bootId") and boot_id and owner["bootId"] != boot_id:
            return True
        return not self._process_alive(owner["pid"])

    def _read_json(self, name: str) -> Any:
        path = self.path(name)
        info = _lstat_optional(path)
        if info is None:
            return None
        if not stat.S_ISREG(info.st_mode):
            fail("filesystem", f"{name} is not a regular file")
        try:
            return parse_json_strict(read_text(path), name)
        except (OSError, ValueError) as error:
            raise DeployError("filesystem", f"{name} is corrupt; repair deployment state before deploying") from error

    def read_active(self) -> Any:
        return self._read_json("active.json")

    def read_previous(self) -> Any:
        return self._read_json("previous.json")

    def create_release(self, deployment_id: str) -> StagedRelease:
        if not matches(DEPLOYMENT_ID, deployment_id):
            fail("internal", "invalid deployment id")
        attempt = f"{compact_timestamp(self._now())}-{self._random()}"
        if not matches(_ATTEMPT, attempt):
            fail("internal", "invalid release attempt identifier")
        parent = self.path("releases", deployment_id)
        self._ensure_directory(parent)
        path = os.path.join(parent, attempt)
        os.mkdir(path, 0o750)
        return StagedRelease(attempt, path, f"releases/{deployment_id}/{attempt}")

    def release_path(self, relative: Any) -> str:
        if not matches(_RELEASE_PATH, relative):
            fail("filesystem", "recorded release path is invalid")
        return self.path(*relative.split("/"))

    def write_exclusive(self, path: str, content: str, mode: int = 0o440) -> None:
        _write(os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL | _OPEN_FLAGS, mode), content)

    def _write_atomic(self, path: str, content: str, mode: int = 0o640) -> None:
        """Atomic replace through an exclusive temporary file in the same directory."""
        directory = os.path.dirname(path)
        temporary = os.path.join(directory, f".tmp-{self._pid}-{self._random()}")
        self.write_exclusive(temporary, content, mode)
        try:
            if not _POSIX and os.path.exists(path):
                os.chmod(path, 0o644)  # Windows refuses to replace a read-only target
            os.replace(temporary, path)
        except OSError:
            with suppress(OSError):
                os.unlink(temporary)
            raise
        _sync_directory(directory)

    def store_manifest(self, deployment_id: str, canonical: str) -> bool:
        """Write-once manifest copy; returns False when it already existed.

        Re-deploying an id requires byte-identical canonical content.
        """
        path = self.path("manifests", f"{deployment_id}.json")
        try:
            self.write_exclusive(path, f"{canonical}\n", 0o444)
            _sync_directory(os.path.dirname(path))
            return True
        except FileExistsError:
            pass
        if not stat.S_ISREG(os.lstat(path).st_mode):
            fail("filesystem", "recorded manifest copy is not a regular file")
        if read_text(path).removesuffix("\n") != canonical:
            fail("validation", "a different manifest was already recorded for this deployment-id; deployment ids are immutable")
        return False

    def commit_active(self, record: Mapping[str, Any], canonical_manifest: str) -> None:
        """Commit a healthy release. active.json is the commit point and is written last but one."""
        active = self.read_active()
        if active is not None:
            self._write_atomic(self.path("previous.json"), f"{dump_json(active)}\n")
            with suppress(FileNotFoundError):
                self._write_atomic(self.path("previous-manifest.json"), read_text(self.path("active-manifest.json")))
        self._write_atomic(self.path("active.json"), f"{dump_json(record)}\n")
        self._write_atomic(self.path("active-manifest.json"), f"{canonical_manifest}\n", 0o444)

    def append_history(self, record: Mapping[str, Any]) -> None:
        self._ensure_directory(self.path("history"))
        flags = os.O_WRONLY | os.O_CREAT | os.O_APPEND | _OPEN_FLAGS
        _write(os.open(self.path("history", "deployments.jsonl"), flags, 0o640), f"{dump_json(record)}\n")

    def write_generations_override(self, content: Mapping[str, Any]) -> str:
        path = self.path("runtime", "generations.override.json")
        self._write_atomic(path, f"{dump_json(content)}\n")
        return path

    def stack_environment_file(self) -> str | None:
        path = self.path("stack.env")
        info = _lstat_optional(path)
        if info is None:
            return None
        if not stat.S_ISREG(info.st_mode):
            fail("configuration", "stack.env must be a regular non-symlink file")
        if self._unsafe(info):
            fail("configuration", "stack.env must be root-owned and not group/world writable")
        return path

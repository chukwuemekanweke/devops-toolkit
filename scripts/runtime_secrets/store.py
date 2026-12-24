"""Atomic key-per-file secret generations below a service-owned tmpfs directory."""

from __future__ import annotations

import os
import re
import secrets
import shutil
import stat
import sys
from collections.abc import Callable, Iterable, Iterator, Mapping
from contextlib import contextmanager, suppress
from datetime import datetime
from typing import Any

from toolkit_common import compact_timestamp, dump_json, iso_timestamp, read_text, utc_now, write_text

from .config import SECRET_NAME, Instance
from .errors import ExitCode, RuntimeSecretsError, fail

_POSIX = sys.platform != "win32"
_GENERATION = re.compile(r"gen-[0-9]{8}T[0-9]{6}Z-[a-f0-9]{8}")
_POINTERS = ("current", "previous", "pending")


def assert_safe_ancestors(path: str) -> None:
    current = os.path.dirname(os.path.abspath(path))
    for _ in range(3):
        try:
            info = os.lstat(current)
        except OSError as error:
            raise RuntimeSecretsError("filesystem", "Provisioned output parent is missing", ExitCode.FILESYSTEM) from error
        if not stat.S_ISDIR(info.st_mode):
            fail("filesystem", "Output path parent is unsafe", ExitCode.FILESYSTEM)
        if _POSIX and (info.st_uid != 0 or info.st_mode & 0o022):
            fail("filesystem", "Output path parents must be root-owned and not group/world writable", ExitCode.FILESYSTEM)
        current = os.path.dirname(current)


class GenerationStore:
    def __init__(
        self, instance: Instance, *, now: Callable[[], datetime] = utc_now, random: Callable[[], str] = lambda: secrets.token_hex(4),
        before_publish: Callable[[str, str], None] = lambda generation, path: None,
        validate_ancestors: Callable[[str], None] = assert_safe_ancestors,
    ) -> None:
        self._instance = instance
        self.output: str = instance["outputDirectory"]
        self._now = now
        self._random = random
        self._before_publish = before_publish
        self._validate_ancestors = validate_ancestors

    # --- lifecycle operations -------------------------------------------------

    def render(self, values: Mapping[str, str]) -> dict[str, Any]:
        with self._lock() as base:
            if self._pointer("pending", base):
                fail("conflict", "A pending generation already exists", ExitCode.CONFLICT)
            generation = f"gen-{compact_timestamp(self._now())}-{self._random()}"
            _validate_generation_name(generation)
            path = os.path.join(base, generation)
            os.mkdir(path, 0o700)
            try:
                for name in sorted(values):
                    if not SECRET_NAME.fullmatch(name) or name.startswith("DOPPLER_"):
                        fail("validation", "Secret map contains an unsafe key", ExitCode.VALIDATION)
                    self._write_exclusive(os.path.join(path, name), values[name])
                metadata = dump_json({
                    "version": 1,
                    "generation": generation,
                    "createdAt": iso_timestamp(self._now()),
                    "application": self._instance["application"],
                    "environment": self._instance["environment"],
                    "service": self._instance["service"],
                    "dopplerProject": self._instance["expectedDopplerProject"],
                    "dopplerConfig": self._instance["expectedDopplerConfig"],
                    "keyCount": len(values),
                    "healthVerified": False,
                })
                self._write_exclusive(os.path.join(path, ".metadata.json"), f"{metadata}\n")
                if _POSIX:
                    os.chown(path, os.getuid(), self._instance["serviceGroupId"])
                os.chmod(path, 0o550)
                self._before_publish(generation, path)
                self._replace_pointer("pending", generation, base)
            except BaseException:
                _remove_generation(path)
                raise
            return {"operation": "render", "generation": generation, "pointer": "pending", "keyCount": len(values)}

    def activate(self) -> dict[str, Any]:
        with self._lock() as base:
            pending = self._require_pointer("pending", base)
            current = self._pointer("current", base)
            self._assert_generation(pending, base)
            if current:
                self._replace_pointer("previous", current, base)
            self._replace_pointer("current", pending, base)
            os.unlink(os.path.join(base, "pending"))
            return {"operation": "activate", "generation": pending, "previous": current, "healthVerified": False}

    def discard(self) -> dict[str, Any]:
        with self._lock() as base:
            pending = self._require_pointer("pending", base)
            if pending in (self._pointer("current", base), self._pointer("previous", base)):
                fail("conflict", "Pending generation is retained by another pointer", ExitCode.CONFLICT)
            os.unlink(os.path.join(base, "pending"))
            return {"operation": "discard", "generation": pending, "retainedUntilPrune": True}

    def restore(self) -> dict[str, Any]:
        with self._lock() as base:
            previous = self._require_pointer("previous", base)
            current = self._require_pointer("current", base)
            if previous == current:
                fail("conflict", "Previous and current refer to the same generation", ExitCode.CONFLICT)
            self._assert_generation(previous, base)
            self._replace_pointer("previous", current, base)
            self._replace_pointer("current", previous, base)
            return {"operation": "restore", "generation": previous, "previous": current, "healthVerified": False}

    def prune(self, eligible: Iterable[str]) -> dict[str, Any]:
        with self._lock() as base:
            retained = {self._pointer(name, base) for name in _POINTERS}
            removed: list[str] = []
            for generation in dict.fromkeys(eligible):
                _validate_generation_name(generation)
                if generation in retained:
                    fail("conflict", f"Generation '{generation}' is retained by a pointer", ExitCode.CONFLICT)
                self._assert_generation(generation, base)
                _remove_generation(os.path.join(base, generation))
                removed.append(generation)
            return {"operation": "prune", "removed": sorted(removed)}

    def status(self) -> dict[str, Any]:
        with self._opened() as base:
            pointers = {name: self._pointer(name, base) for name in _POINTERS}
            with os.scandir(base) as entries:
                generations = sorted(entry.name for entry in entries if entry.is_dir(follow_symlinks=False) and _GENERATION.fullmatch(entry.name))
            return {"operation": "status", **pointers, "generations": generations}

    # --- directory and lock -----------------------------------------------------

    @contextmanager
    def _opened(self) -> Iterator[str]:
        """Yield the validated output directory, addressed through an open descriptor on Linux.

        Using /proc/self/fd means that replacing the directory after validation
        cannot redirect later operations.
        """
        failure = ExitCode.FILESYSTEM
        self._validate_ancestors(self.output)
        created = False
        try:
            os.mkdir(self.output, 0o700)
            created = True
        except FileExistsError:
            pass
        info = os.lstat(self.output)
        if not stat.S_ISDIR(info.st_mode):
            fail("filesystem", "service output directory may not be a symlink or file", failure)
        if not _POSIX:
            yield self.output
            return
        group = self._instance["serviceGroupId"]
        if created:
            os.chown(self.output, os.getuid(), group)
            os.chmod(self.output, 0o700)
            info = os.lstat(self.output)
        if stat.S_IMODE(info.st_mode) & 0o777 != 0o700:
            fail("filesystem", "Service output directory has unsafe permissions", failure)
        if info.st_uid != os.getuid() or info.st_gid != group:
            fail("filesystem", "Service output directory has incorrect ownership", failure)
        descriptor = os.open(self.output, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
        try:
            opened = os.fstat(descriptor)
            if (opened.st_dev, opened.st_ino) != (info.st_dev, info.st_ino):
                fail("filesystem", "Service output directory changed during validation", failure)
            yield f"/proc/self/fd/{descriptor}"
        finally:
            os.close(descriptor)

    @contextmanager
    def _lock(self) -> Iterator[str]:
        with self._opened() as base:
            path = os.path.join(base, ".operation-lock")
            try:
                _acquire_lock(path)
            except FileExistsError:
                fail("conflict", "Another runtime-secrets operation is active", ExitCode.CONFLICT)
            except OSError as error:
                raise RuntimeSecretsError("filesystem", "Cannot acquire the service operation lock", ExitCode.FILESYSTEM) from error
            try:
                yield base
            finally:
                shutil.rmtree(path, ignore_errors=True)

    # --- pointers and generations -------------------------------------------------

    def _pointer(self, name: str, base: str) -> str | None:
        path = os.path.join(base, name)
        try:
            info = os.lstat(path)
        except FileNotFoundError:
            return None
        if not stat.S_ISLNK(info.st_mode):
            fail("filesystem", f"{name} is not a symbolic link", ExitCode.FILESYSTEM)
        target = os.readlink(path)
        _validate_generation_name(target)
        return target

    def _require_pointer(self, name: str, base: str) -> str:
        value = self._pointer(name, base)
        if value is None:
            fail("conflict", f"No {name} generation exists", ExitCode.CONFLICT)
        return value

    def _assert_generation(self, name: str, base: str) -> None:
        _validate_generation_name(name)
        path = os.path.join(base, name)
        try:
            info = os.lstat(path)
        except OSError as error:
            raise RuntimeSecretsError("filesystem", f"Generation '{name}' does not exist", ExitCode.FILESYSTEM) from error
        if not stat.S_ISDIR(info.st_mode):
            fail("filesystem", f"Generation '{name}' is not a real directory", ExitCode.FILESYSTEM)
        try:
            metadata = read_text(os.path.join(path, ".metadata.json"))
        except OSError as error:
            raise RuntimeSecretsError("filesystem", f"Generation '{name}' is incomplete", ExitCode.FILESYSTEM) from error
        if f'"generation":"{name}"' not in metadata:
            fail("filesystem", f"Generation '{name}' metadata is invalid", ExitCode.FILESYSTEM)

    def _replace_pointer(self, name: str, generation: str, base: str) -> None:
        self._assert_generation(generation, base)
        temporary = os.path.join(base, f".{name}-{os.getpid()}-{self._random()}")
        os.symlink(generation, temporary, target_is_directory=True)
        try:
            os.replace(temporary, os.path.join(base, name))
        except OSError as error:
            with suppress(OSError):
                os.unlink(temporary)
            raise RuntimeSecretsError("filesystem", f"Cannot publish {name} pointer", ExitCode.FILESYSTEM) from error

    def _write_exclusive(self, path: str, value: str, mode: int = 0o440) -> None:
        flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_BINARY", 0)
        try:
            with os.fdopen(os.open(path, flags, mode), "wb") as handle:
                handle.write(value.encode("utf-8"))
                handle.flush()
                os.fsync(handle.fileno())
                if _POSIX:
                    os.fchown(handle.fileno(), os.getuid(), self._instance["serviceGroupId"])
                    os.fchmod(handle.fileno(), mode)
        except OSError as error:
            message = f"Cannot create generation file '{os.path.basename(path)}'"
            raise RuntimeSecretsError("filesystem", message, ExitCode.FILESYSTEM) from error


def _validate_generation_name(value: str) -> None:
    if not _GENERATION.fullmatch(value):
        fail("filesystem", "Invalid generation identifier", ExitCode.FILESYSTEM)


def _remove_generation(path: str) -> None:
    # Published generations are immutable (0550). Explicit removal first grants
    # the owning runtime-secrets process permission to unlink their contents.
    os.chmod(path, 0o700)
    if not _POSIX:
        for name in os.listdir(path):
            os.chmod(os.path.join(path, name), 0o600)
    shutil.rmtree(path)


def _acquire_lock(path: str) -> None:
    try:
        _create_lock(path)
    except FileExistsError:
        try:
            pid = int(read_text(os.path.join(path, "owner")))
        except (OSError, ValueError):
            pid = 0
        if pid <= 0 or _process_exists(pid):
            raise
        shutil.rmtree(path, ignore_errors=True)
        _create_lock(path)


def _create_lock(path: str) -> None:
    os.mkdir(path, 0o700)
    write_text(os.path.join(path, "owner"), f"{os.getpid()}\n", exclusive=True, mode=0o600)


def _process_exists(pid: int) -> bool:
    if not _POSIX:
        return True  # os.kill(pid, 0) would send Ctrl+C on Windows; assume a live holder
    try:
        os.kill(pid, 0)
    except (ProcessLookupError, OverflowError):
        return False
    except PermissionError:
        return True
    return True

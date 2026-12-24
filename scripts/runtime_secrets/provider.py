"""Doppler CLI adapter: one bounded download per attempt, no files and no fallback."""

from __future__ import annotations

import os
import re
import subprocess
import threading
import time
from collections.abc import Callable
from typing import IO, Any

from toolkit_common import read_text

from .config import Instance
from .errors import ExitCode, RuntimeSecretsError, fail
from .strict_json import parse_strict_json

_STDERR_LIMIT = 8192
_ARGUMENTS = ("secrets", "download", "--no-file", "--no-fallback", "--format", "json")


class ProviderProcessError(Exception):
    def __init__(self, message: str, *, transient: bool, authentication: bool) -> None:
        super().__init__(message)
        self.transient = transient
        self.authentication = authentication


Download = Callable[[Instance, str], str]


def retrieve_doppler(
    instance: Instance, credential_path: str | None, *, download: Download | None = None, sleep: Callable[[float], None] = time.sleep,
) -> Any:
    if not credential_path:
        fail("authentication", "Doppler credential path is missing", ExitCode.AUTH)
    try:
        token = read_text(credential_path)
    except OSError as error:
        raise RuntimeSecretsError("authentication", "Doppler service token is unavailable", ExitCode.AUTH) from error
    token = re.sub(r"\r?\n\Z", "", token)
    if not token or any(char in token for char in "\n\r\0"):
        fail("authentication", "Doppler service token credential is invalid", ExitCode.AUTH)
    attempts = instance["providerRetries"] + 1
    for attempt in range(attempts):
        try:
            text = (download or run_download)(instance, token)
        except ProviderProcessError as error:
            if error.transient and attempt + 1 < attempts:
                sleep(0.25 * 2**attempt)
                continue
            if error.authentication:
                raise RuntimeSecretsError("authentication", "Doppler rejected the service token", ExitCode.AUTH) from error
            raise RuntimeSecretsError("provider", "Doppler retrieval failed", ExitCode.PROVIDER) from error
        return parse_strict_json(text, "Doppler payload", instance["maxPayloadBytes"])
    raise AssertionError("unreachable: at least one attempt always runs")


def _drain(stream: IO[bytes], captured: bytearray) -> None:
    while chunk := stream.read(4096):
        captured += chunk[: max(0, _STDERR_LIMIT - len(captured))]


def run_download(instance: Instance, token: str) -> str:
    environment = {
        "PATH": os.environ.get("PATH", "/usr/local/bin:/usr/bin:/bin"),
        "HOME": os.environ.get("HOME", "/run/runtime-secrets-home"),
        "TMPDIR": os.environ.get("TMPDIR", "/tmp"),
        "DOPPLER_TOKEN": token,
        "NO_COLOR": "1",
    }
    try:
        child = subprocess.Popen(
            [instance["dopplerExecutable"], *_ARGUMENTS], env=environment, bufsize=0,
            stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
        )
    except OSError:
        raise ProviderProcessError("spawn", transient=True, authentication=False) from None
    assert child.stdout is not None and child.stderr is not None
    expired = threading.Event()

    def expire() -> None:
        expired.set()
        child.kill()

    timer = threading.Timer(instance["providerTimeoutSeconds"], expire)
    timer.daemon = True
    timer.start()
    stdout, stderr = bytearray(), bytearray()
    reader = threading.Thread(target=_drain, args=(child.stderr, stderr), daemon=True)
    reader.start()
    try:
        while chunk := child.stdout.read(65536):
            stdout += chunk
            if len(stdout) > instance["maxPayloadBytes"]:
                fail("validation", "Doppler payload exceeds configured limit", ExitCode.VALIDATION)
        code = child.wait()
        reader.join(1)
    finally:
        timer.cancel()
        if child.poll() is None:
            child.kill()
            child.wait()
    if expired.is_set():
        raise ProviderProcessError("timeout", transient=True, authentication=False)
    if code == 0:
        return bytes(stdout).decode("utf-8", "replace")
    authentication, transient = classify_provider_failure(bytes(stderr).decode("utf-8", "replace"))
    raise ProviderProcessError(f"exit-{code}", transient=transient, authentication=authentication)


def classify_provider_failure(summary: str) -> tuple[bool, bool]:
    """Return (authentication, transient)."""
    text = summary.lower()
    authentication = re.search(r"401|403|unauthorized|forbidden|invalid token|invalid auth|revoked", text) is not None
    transient = re.search(r"429|rate limit|timeout|timed out|connection|network|502|503|504", text) is not None
    return authentication, transient and not authentication

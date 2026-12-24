"""Docker and Docker Compose adapter.

Commands run without a shell, with an explicit scrubbed environment, bounded
captured output and timeouts. Raw command output is never relayed: callers
receive exit codes and parsed data.
"""

from __future__ import annotations

import base64
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
import threading
from collections.abc import Callable, Iterable, Mapping, Sequence
from dataclasses import dataclass, field
from typing import IO, Any

from toolkit_common import WHITESPACE, dump_json, is_integer, is_record, to_text, write_text

from .contract import fail, printable

_SAFE_PATH = "/usr/local/sbin:/usr/local/bin:/usr/sbin:/usr/bin:/sbin:/bin"
_STDERR_LIMIT = 64 * 1024


@dataclass(frozen=True)
class CommandResult:
    code: int
    timed_out: bool = False
    stdout: str = ""
    stderr: str = ""

    @property
    def ok(self) -> bool:
        return self.code == 0 and not self.timed_out


RunCommand = Callable[..., CommandResult]


def _drain(stream: IO[bytes], limit: int, captured: bytearray) -> None:
    """Read to end of file so the child never blocks, keeping only `limit` bytes."""
    try:
        while chunk := stream.read(65536):
            captured += chunk[: max(0, limit - len(captured))]
    except (OSError, ValueError):
        pass


def run_command(
    command: str, args: Sequence[str], *, env: Mapping[str, str] | None = None, timeout_seconds: float = 120, max_output: int = 4 * 1024 * 1024,
) -> CommandResult:
    try:
        child = subprocess.Popen(
            [command, *args], env={"PATH": _SAFE_PATH, "LANG": "C.UTF-8", **(env or {})},
            stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.PIPE, bufsize=0,
        )
    except OSError:
        return CommandResult(127)
    assert child.stdout is not None and child.stderr is not None
    stdout, stderr = bytearray(), bytearray()
    readers = [
        threading.Thread(target=_drain, args=(child.stdout, max_output, stdout), daemon=True),
        threading.Thread(target=_drain, args=(child.stderr, _STDERR_LIMIT, stderr), daemon=True),
    ]
    for reader in readers:
        reader.start()
    timed_out = False
    try:
        child.wait(timeout_seconds)
    except subprocess.TimeoutExpired:
        timed_out = True
        child.kill()
        child.wait()
    # A surviving grandchild can hold the pipes open; never wait for it indefinitely.
    for reader in readers:
        reader.join(10)
    code = child.returncode if child.returncode >= 0 else 128
    return CommandResult(code, timed_out, bytes(stdout).decode("utf-8", "replace"), bytes(stderr).decode("utf-8", "replace"))


def _lines(text: Any) -> list[str]:
    stripped = (line.strip(WHITESPACE) for line in to_text(text).replace("\r\n", "\n").split("\n"))
    return [line for line in stripped if line]


def summarize_diagnostic(text: Any) -> str:
    """Single-line, bounded, redacted summary of a command diagnostic."""
    line = next(iter(_lines(text)), "")
    line = re.sub(r"([A-Za-z0-9_]*(?:PASSWORD|SECRET|TOKEN|KEY)[A-Za-z0-9_]*)=\S+", r"\1=[redacted]", line, flags=re.IGNORECASE)
    return printable(line)


@dataclass(frozen=True)
class Project:
    name: str
    directory: str
    files: list[str] = field(default_factory=list)
    env_file: str | None = None


@dataclass(frozen=True)
class UpResult:
    ok: bool
    timed_out: bool = False
    diagnostic: str = ""


@dataclass(frozen=True)
class OneShotResult:
    timed_out: bool
    created: bool
    exit_code: int | None
    running: bool
    command_code: int | None


@dataclass(frozen=True)
class ContainerState:
    id: str
    service: str
    state: str
    health: str
    exit_code: int | None = None
    one_off: bool = False
    restart_count: int | None = None


class DockerCompose:
    def __init__(self, *, run: RunCommand = run_command, temporary_root: str | None = None, docker: str = "docker") -> None:
        self._run_command = run
        self._temporary_root = temporary_root or (tempfile.gettempdir() if sys.platform == "win32" else "/run")
        self._docker = docker
        self._docker_config: str | None = None

    def _run(self, args: Sequence[str], **options: Any) -> CommandResult:
        env = {"HOME": self._temporary_root}
        if self._docker_config:
            env = {"DOCKER_CONFIG": self._docker_config, "HOME": self._docker_config}
        return self._run_command(self._docker, list(args), env=env, **options)

    def use_credentials(self, username: str, token: str) -> None:
        """Store pull-only registry credentials in a private temporary Docker client configuration.

        It lives on tmpfs under /run on the host. The token never appears in
        process arguments, environment variables or the root user's persistent
        Docker configuration, and `forget_credentials` removes the directory.
        """
        self.forget_credentials()
        directory = tempfile.mkdtemp(prefix="vps-deploy-registry-", dir=self._temporary_root)  # created 0700
        self._docker_config = directory
        auth = base64.b64encode(f"{username}:{token}".encode()).decode("ascii")
        content = dump_json({"auths": {"https://index.docker.io/v1/": {"auth": auth}}})
        write_text(os.path.join(directory, "config.json"), content, exclusive=True, mode=0o600)

    def forget_credentials(self) -> None:
        directory, self._docker_config = self._docker_config, None
        if directory:
            shutil.rmtree(directory, ignore_errors=True)

    def pull(self, reference: str) -> bool:
        return self._run(["pull", "--quiet", reference], timeout_seconds=900).ok

    def image_user(self, reference: str) -> str:
        result = self._run(["image", "inspect", "--format", "{{json .Config.User}}", reference])
        if result.code != 0:
            fail("pull", f"image {printable(reference)} is not available locally after pull")
        try:
            return to_text(json.loads(result.stdout))
        except ValueError:
            return ""

    @staticmethod
    def _compose_args(project: Project, *, all_profiles: bool = False) -> list[str]:
        args = ["compose", *(["--profile", "*"] if all_profiles else []), "--project-name", project.name, "--project-directory", project.directory]
        if project.env_file:
            args += ["--env-file", project.env_file]
        for file in project.files:
            args += ["--file", file]
        return args

    def config(self, project: Project, *, all_profiles: bool = False) -> Any:
        result = self._run([*self._compose_args(project, all_profiles=all_profiles), "config", "--format", "json"])
        if not result.ok:
            fail("compose", f"docker compose config rejected the configuration: {summarize_diagnostic(result.stderr) or 'no diagnostic'}")
        try:
            return json.loads(result.stdout)
        except ValueError:
            fail("compose", "docker compose config produced unreadable output")

    def up(self, project: Project, services: Iterable[str], *, pull: str = "never", remove_orphans: bool = False) -> UpResult:
        args = [*self._compose_args(project), "up", "--detach", "--no-build", "--pull", pull, "--quiet-pull"]
        if remove_orphans:
            args.append("--remove-orphans")
        result = self._run([*args, *services], timeout_seconds=900)
        errors = [line for line in _lines(result.stderr) if "error" in line.lower()]
        return UpResult(result.ok, result.timed_out, summarize_diagnostic(errors[0] if errors else ""))

    def stop(self, project: Project) -> bool:
        return self._run([*self._compose_args(project), "stop"], timeout_seconds=300).code == 0

    def run_one_shot(self, project: Project, service: str, container_name: str, *, timeout_seconds: float) -> OneShotResult:
        """Run the one-shot migration service attached; the container is kept for diagnostics until cleanup.

        Success evidence is the container's own recorded termination state, never
        the CLI exit code or a health status: `exit_code` is set only when the
        container exists and has stopped. `created=False` means the migrator never
        started (for example a dependency failed to start).
        """
        args = [*self._compose_args(project), "run", "--no-TTY", "--name", container_name, "--quiet-pull", service]
        result = self._run(args, timeout_seconds=timeout_seconds, max_output=1)
        if result.timed_out:
            self._run(["kill", container_name], timeout_seconds=60)
        inspect = self._run(["container", "inspect", "--format", "{{json .State}}", container_name])
        state: Any = None
        if inspect.code == 0:
            try:
                state = json.loads(inspect.stdout)
            except ValueError:
                state = None
        if not is_record(state):
            state = None
        running = bool(state and state.get("Running"))
        exit_code = state.get("ExitCode") if state and not running else None
        return OneShotResult(
            timed_out=result.timed_out, created=state is not None, exit_code=exit_code if is_integer(exit_code) else None, running=running,
            command_code=None if result.timed_out else result.code,
        )

    def remove_container(self, name: str) -> bool:
        return self._run(["container", "rm", "--force", name]).code == 0

    def one_shot_containers(self, project_name: str, service: str, *, running: bool = False) -> list[str]:
        """One-off containers of a service; `running=True` lists only those still executing."""
        args = [
            "container", "ls", "--all", "--quiet",
            "--filter", f"label=com.docker.compose.project={project_name}",
            "--filter", f"label=com.docker.compose.service={service}",
            "--filter", "label=com.docker.compose.oneoff=True",
        ]
        if running:
            args += ["--filter", "status=running"]
        result = self._run(args)
        if result.code != 0:
            if running:
                fail("migration", "could not determine whether an earlier migration container is still running")
            return []
        return result.stdout.split()

    def ps(self, project_name: str) -> list[ContainerState] | None:
        """Container state for a project, normalized from `docker compose ps --format json`.

        Each entry carries the container's Docker restart count so health
        verification can detect a container that terminated and was restarted.
        """
        result = self._run(["compose", "--project-name", project_name, "ps", "--all", "--format", "json"])
        if result.code != 0:
            return None
        entries = parse_compose_ps(result.stdout)
        ids = [entry.id for entry in entries if re.fullmatch(r"[a-f0-9]{12,64}", entry.id)]
        if not ids:
            return entries
        inspect = self._run(["container", "inspect", "--format", "{{.Id}} {{.RestartCount}}", *ids])
        counts = parse_restart_counts(inspect.stdout)
        return [ContainerState(**{**entry.__dict__, "restart_count": _restart_count(counts, entry.id)}) for entry in entries]

    def generation_labels(self, project_name: str, label: str) -> list[tuple[str, str]] | None:
        """(service, generation) recorded on every container (running or stopped) of a project."""
        result = self._run([
            "container", "ls", "--all", "--filter", f"label=com.docker.compose.project={project_name}",
            "--format", f'{{{{.Label "com.docker.compose.service"}}}} {{{{.Label "{label}"}}}}',
        ])
        if result.code != 0:
            return None
        rows = [line.split() for line in _lines(result.stdout)]
        return [(row[0], row[1]) for row in rows if len(row) == 2]


def parse_restart_counts(text: Any) -> dict[str, int]:
    found = (re.fullmatch(r"([a-f0-9]{64}) ([0-9]{1,9})", line) for line in _lines(text))
    return {match.group(1): int(match.group(2)) for match in found if match}


def _restart_count(counts: Mapping[str, int], identifier: str) -> int | None:
    if not identifier:
        return None
    return next((count for full, count in counts.items() if full.startswith(identifier)), None)


def parse_compose_ps(text: Any) -> list[ContainerState]:
    """Compose prints either one JSON array or one JSON object per line."""
    trimmed = to_text(text).strip(WHITESPACE)
    entries = json.loads(trimmed) if trimmed.startswith("[") else [json.loads(line) for line in _lines(trimmed)]
    result: list[ContainerState] = []
    for entry in entries:
        if not is_record(entry):
            continue
        labels, exit_code = entry.get("Labels"), entry.get("ExitCode")
        result.append(ContainerState(
            id=to_text(entry.get("ID")),
            service=to_text(entry.get("Service")),
            state=to_text(entry.get("State")).lower(),
            health=to_text(entry.get("Health")).lower(),
            exit_code=exit_code if is_integer(exit_code) else None,
            one_off=isinstance(labels, str) and "com.docker.compose.oneoff=True" in labels.split(","),
        ))
    return result

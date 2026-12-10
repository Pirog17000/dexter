import json
import os
import platform
import signal
import subprocess
import time
from collections.abc import Callable
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from urllib.parse import urlsplit

import keyring

from dexter_client.config import (
    API_SCHEME,
    DEFAULT_OWN_URL,
    KEYCHAIN_ACCOUNT,
    KEYCHAIN_SERVICE,
    LOCAL_HOST,
    LOCAL_PORT,
    LOCAL_SERVER_POLL_S,
    MLX_DEVICE,
    MLX_MIN_MACOS,
    RUNS_HERE,
    SELF_HOSTED_SCHEMES,
    SERVER_PYTHON,
    SERVER_SOURCE,
    SETUP_FILE,
    STOP_WITHIN_S,
    USAGE_FILE,
    UV_VARIABLE,
)
from vla_client.session import (
    EndpointSource,
    FixedEndpoint,
    HostedApi,
    HostedApiEndpoint,
    ProbeResult,
    probe_server,
)

Probe = Callable[[str, str | None], ProbeResult]


@dataclass(frozen=True)
class ServerAddress:

    url: str
    key: str | None

    def __post_init__(self) -> None:
        if not self.url.startswith((*SELF_HOSTED_SCHEMES, API_SCHEME)):
            raise ValueError(
                f"The server URL must start with ws://, wss:// or https://, got {self.url!r}. "
                "Use ws:// or wss:// for your own server and https:// for the hosted API."
            )
        if not urlsplit(self.url).hostname:
            raise ValueError(f"The server URL {self.url!r} names no host.")
        if self.hosted and not self.key:
            raise ValueError("A server URL that starts with https:// needs a key. Set DEXTER_API_KEY.")

    @property
    def hosted(self) -> bool:
        return self.url.startswith(API_SCHEME)

    def endpoint(self, api: HostedApi | None) -> EndpointSource:
        if not self.hosted:
            return FixedEndpoint(self.url, self.key or None)
        if api is None:
            raise ValueError("A hosted address needs an API client")
        return HostedApiEndpoint(api, None)


class SavedSetup:
    def __init__(self, folder: Path) -> None:
        self.path = folder / SETUP_FILE

    def load(self) -> ServerAddress | None:
        if not self.path.exists():
            return None
        try:
            url = json.loads(self.path.read_text())["url"]
            return ServerAddress(url, keyring.get_password(KEYCHAIN_SERVICE, KEYCHAIN_ACCOUNT))
        except (ValueError, KeyError, TypeError) as error:
            raise ValueError(f"The saved setup in {self.path} is broken: {error!r}.") from error

    def runs_here(self) -> bool:
        if not self.path.exists():
            return False
        return json.loads(self.path.read_text()).get(RUNS_HERE) is True

    def save(self, address: ServerAddress, *, runs_here: bool = False) -> None:
        if address.key is None:
            if keyring.get_password(KEYCHAIN_SERVICE, KEYCHAIN_ACCOUNT) is not None:
                keyring.delete_password(KEYCHAIN_SERVICE, KEYCHAIN_ACCOUNT)
        else:
            keyring.set_password(KEYCHAIN_SERVICE, KEYCHAIN_ACCOUNT, address.key)
        self.path.parent.mkdir(parents=True, exist_ok=True)
        fields = {"url": address.url, RUNS_HERE: True} if runs_here else {"url": address.url}
        self.path.write_text(json.dumps(fields))


class Usage:
    def __init__(self, folder: Path) -> None:
        self.path = folder / USAGE_FILE

    def load(self) -> tuple[int, bool]:
        if not self.path.exists():
            return 0, False
        try:
            fields = json.loads(self.path.read_text())
            played, settled = fields["pointers_played"], fields["waitlist_settled"]
        except (ValueError, KeyError, TypeError) as error:
            raise ValueError(f"The usage file {self.path} is broken: {error!r}.") from error
        if not isinstance(played, int) or isinstance(played, bool) or not isinstance(settled, bool):
            raise ValueError(f"The usage file {self.path} is broken: {fields!r}.")
        return played, settled

    def pointers_played(self) -> int:
        return self.load()[0]

    def waitlist_settled(self) -> bool:
        return self.load()[1]

    def add_pointers(self, count: int) -> None:
        played, settled = self.load()
        self.write(played + count, settled=settled)

    def settle_waitlist(self) -> None:
        self.write(self.pointers_played(), settled=True)

    def write(self, played: int, *, settled: bool) -> None:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self.path.write_text(json.dumps({"pointers_played": played, "waitlist_settled": settled}))


class LocalServerError(Exception):
    pass


def runs_mlx() -> bool:
    if platform.system() != "Darwin" or platform.machine() != "arm64":
        return False
    return int(platform.mac_ver()[0].split(".")[0]) >= MLX_MIN_MACOS


def server_source(version: str) -> str:
    return SERVER_SOURCE.format(version=version)


def server_command(source: str) -> list[str]:
    uv = os.environ.get(UV_VARIABLE)
    if uv is None:
        raise LocalServerError(
            "This Mac needs the MCP to run under uv, which names itself in the UV variable. "
            "Install the plugin, or start the MCP with uvx as the README shows."
        )
    return [
        uv,
        "tool",
        "run",
        "--python",
        SERVER_PYTHON,
        "--from",
        source,
        "dexter-server",
        "serve",
        "--host",
        LOCAL_HOST,
        "--port",
        str(LOCAL_PORT),
        "--device",
        MLX_DEVICE,
    ]


def stamp() -> str:
    return datetime.now(UTC).strftime("%Y%m%dT%H%M%SZ")


class LocalServer:
    def __init__(
        self,
        command: list[str],
        logs: Path,
        probe: Probe = probe_server,
        url: str = DEFAULT_OWN_URL,
    ) -> None:
        self.command = command
        self.logs = logs
        self.probe = probe
        self.url = url
        self.process: subprocess.Popen | None = None
        self.log_path: Path | None = None

    def ensure_running(self, within_s: float, on_wait: Callable[[float], None]) -> None:
        if self.process is None and self.probe(self.url, None).found:
            return
        if self.process is None or self.process.poll() is not None:
            self.start()
        self.wait_ready(within_s, on_wait)

    def start(self) -> None:
        self.logs.mkdir(parents=True, exist_ok=True)
        self.log_path = self.logs / f"dexter-server-{stamp()}.log"
        with open(self.log_path, "wb") as out:
            self.process = subprocess.Popen(
                self.command,
                stdin=subprocess.DEVNULL,
                stdout=out,
                stderr=subprocess.STDOUT,
                start_new_session=True,
            )

    def wait_ready(self, within_s: float, on_wait: Callable[[float], None]) -> None:
        assert self.process is not None
        started = time.monotonic()
        while True:
            code = self.process.poll()
            if code is not None:
                raise LocalServerError(
                    f"The Dexter-1 server on this Mac stopped with code {code}. Its log is {self.log_path}."
                )
            if self.probe(self.url, None).found:
                return
            waited = time.monotonic() - started
            if waited > within_s:
                self.close()
                raise LocalServerError(
                    f"The Dexter-1 server on this Mac did not answer within {within_s:.0f} s. Its log is {self.log_path}."
                )
            on_wait(waited)
            time.sleep(LOCAL_SERVER_POLL_S)

    def close(self) -> None:
        if self.process is None or self.process.poll() is not None:
            return
        os.killpg(self.process.pid, signal.SIGTERM)
        try:
            self.process.wait(STOP_WITHIN_S)
        except subprocess.TimeoutExpired:
            os.killpg(self.process.pid, signal.SIGKILL)
            self.process.wait()

import json
import logging
import subprocess
import sys
from collections.abc import Callable, Sequence
from dataclasses import dataclass
from enum import Enum

from ApplicationServices import (
    AXIsProcessTrusted,
    AXIsProcessTrustedWithOptions,
    kAXTrustedCheckOptionPrompt,
)
from Quartz import CGPreflightScreenCaptureAccess, CGRequestScreenCaptureAccess

from dexter_client.config import (
    APP_SUFFIX,
    NO_RESTART_TEXT,
    PROBE_MODULE,
    PS_TIMEOUT_S,
    PYOBJC_IMPORT_AND_EXIT_S,
    RECONNECT_TEXT,
)

log = logging.getLogger(__name__)


class Permission(Enum):
    SCREEN_RECORDING = "Screen Recording"
    ACCESSIBILITY = "Accessibility"

    @property
    def pane_url(self) -> str:
        names = {
            Permission.SCREEN_RECORDING: "Privacy_ScreenCapture",
            Permission.ACCESSIBILITY: "Privacy_Accessibility",
        }
        return f"x-apple.systempreferences:com.apple.preference.security?{names[self]}"


class PermissionMissing(Exception):
    pass


@dataclass(frozen=True)
class ProcessInfo:
    parent_pid: int
    command: str


ProcessLookup = Callable[[int], ProcessInfo]


def lookup_process(pid: int) -> ProcessInfo:
    out = subprocess.run(
        ["ps", "-o", "ppid=,command=", "-p", str(pid)],
        capture_output=True,
        text=True,
        check=True,
        timeout=PS_TIMEOUT_S,
    ).stdout.strip()
    parent, _, command = out.partition(" ")
    return ProcessInfo(int(parent), command.strip())


def app_name_of(command: str) -> str | None:
    for part in command.split("/"):
        if part.endswith(APP_SUFFIX):
            return part.removesuffix(APP_SUFFIX)
    return None


def find_launcher_app(pid: int, lookup: ProcessLookup = lookup_process) -> str | None:
    while pid > 1:
        info = lookup(pid)
        name = app_name_of(info.command)
        if name is not None:
            return name
        pid = info.parent_pid
    return None


class MacPermissions:
    def __init__(self, probe_command: Sequence[str] = (sys.executable, "-m", PROBE_MODULE)) -> None:
        self.probe_command = tuple(probe_command)

    def missing(self) -> list[Permission]:
        try:
            done = subprocess.run(
                self.probe_command,
                capture_output=True,
                text=True,
                timeout=PYOBJC_IMPORT_AND_EXIT_S,
                check=False,
            )
        except subprocess.TimeoutExpired as error:
            raise RuntimeError(f"The permission check did not answer within {PYOBJC_IMPORT_AND_EXIT_S:g} s.") from error
        if done.returncode != 0:
            raise RuntimeError(f"The permission check failed with exit code {done.returncode}: {done.stderr.strip()}")
        granted = json.loads(done.stdout)
        return [permission for permission in Permission if not granted[permission.value]]

    def request(self, permission: Permission) -> None:
        if permission is Permission.SCREEN_RECORDING:
            CGRequestScreenCaptureAccess()
        else:
            AXIsProcessTrustedWithOptions({kAXTrustedCheckOptionPrompt: True})

    def open_pane(self, permission: Permission) -> None:
        subprocess.run(["open", permission.pane_url], check=True, timeout=PS_TIMEOUT_S)

    def require_trusted_here(self) -> None:
        if not AXIsProcessTrusted():
            raise PermissionMissing(RECONNECT_TEXT)


def app_target(app: str | None) -> str:
    return f"the app {app}" if app is not None else "the app that started this MCP, such as your terminal or Claude"


def refusal_text(missing: Sequence[Permission], app: str | None) -> str:
    names = " and ".join(permission.value for permission in missing)
    target = app_target(app)
    return (
        f"{names} {'is' if len(missing) == 1 else 'are'} off for {target}. I opened System Settings. "
        f"Switch {names} on for {target}. {NO_RESTART_TEXT} Then call act again."
    )


def main() -> None:
    granted = {
        Permission.SCREEN_RECORDING.value: bool(CGPreflightScreenCaptureAccess()),
        Permission.ACCESSIBILITY.value: bool(AXIsProcessTrusted()),
    }
    sys.stdout.write(json.dumps(granted) + "\n")


if __name__ == "__main__":
    main()

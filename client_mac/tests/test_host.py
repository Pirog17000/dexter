import json
import signal
import subprocess
import sys
import textwrap

import pytest
from fakes import FakeBackend
from helpers import wait_until
from memory_keyring import memory_keyring

from dexter_client.config import HOSTED_URL, KEYCHAIN_ACCOUNT, KEYCHAIN_SERVICE, SETUP_FILE
from dexter_client.permissions import (
    MacPermissions,
    Permission,
    PermissionMissing,
    ProcessInfo,
    find_launcher_app,
    refusal_text,
)
from dexter_client.player import Change, Pointer, Step
from dexter_client.session import KeyRefusedError, ScreenBusy, ScreenLock
from dexter_client.setup import LocalServer, LocalServerError, SavedSetup, ServerAddress, server_command
from vla_client.session import (
    FixedEndpoint,
    HostedApi,
    HostedApiEndpoint,
    Phase,
    ProbeOutcome,
    ProbeResult,
    Refused,
    SessionState,
)


def failing_backend():
    class Failing(FakeBackend):
        def new_session(self):
            session = super().new_session()
            session.open_error = RuntimeError("no capture")
            return session

    return Failing()


def test_open_takes_the_lock_and_a_second_open_is_refused(host, backend, lock):
    host.open()
    assert lock.fd is not None
    with pytest.raises(Refused, match="call close first"):
        host.open()
    with pytest.raises(ScreenBusy):
        ScreenLock(lock.path.parent).acquire()
    assert len(backend.sessions) == 1


def test_close_frees_the_lock_even_when_the_session_close_raises(host, backend, lock):
    assert host.close() is None
    host.open()

    def broken_close():
        raise OSError("api unreachable")

    backend.sessions[0].close = broken_close
    with pytest.raises(OSError, match="api unreachable"):
        host.close()
    assert lock.fd is None
    ScreenLock(lock.path.parent).acquire()


def test_a_failed_open_frees_the_lock_and_stops_the_mouse_watch(host, lock):
    host.backend = failing_backend()
    with pytest.raises(RuntimeError, match="no capture"):
        host.open()
    assert lock.fd is None
    assert host.backend.sessions[0].close_count == 1
    assert host.backend.watches[0].stop_count == 1


def test_a_lost_session_frees_the_lock_and_the_next_open_replaces_it(host, backend, lock):
    host.open()
    backend.sessions[0].set_state(SessionState(Phase.FAILED, "idle time passed"))
    assert wait_until(lambda: lock.fd is None)
    with pytest.raises(Refused, match="idle time passed.*Call close, then act"):
        host.player_for_act()
    host.close()
    player, opened = host.player_for_act()
    assert opened
    assert len(backend.sessions) == 2
    assert lock.fd is not None


def test_a_missing_permission_or_a_refused_key_refuses_before_the_lock(host, permissions, key, lock):
    permissions.error = PermissionMissing("Screen Recording is off for iTerm")
    with pytest.raises(PermissionMissing):
        host.open()
    permissions.error = None
    key.mark_refused()
    with pytest.raises(KeyRefusedError, match="DEXTER_API_KEY"):
        host.open()
    assert lock.fd is None


def test_keepalive_and_the_mouse_watch_follow_the_session(host, backend, lock):
    host.keepalive()
    host.open()
    host.keepalive()
    assert backend.sessions[0].calls.count("keepalive") == 1
    assert len(backend.watches) == 1
    host.close()
    assert backend.watches[0].stop_count >= 1
    backend.watch_error = RuntimeError("macOS refused the event tap")
    with pytest.raises(RuntimeError, match="event tap"):
        host.open()
    assert lock.fd is None
    assert len(backend.sessions) == 1


def test_a_takeover_frees_everything_and_a_new_open_works(host, backend, lock):
    host.open()
    session = backend.sessions[0]
    session.ready()
    session.block_play = True
    host.player_for_act()[0].steer(Change((Step("s1", Pointer("Drag it")),)))
    assert session.play_started.wait(5)
    backend.watches[0].move(100.0, backend.takeover_s)
    assert wait_until(lambda: lock.fd is None)
    with pytest.raises(Refused, match="the user took control of the mouse. Ask the user"):
        host.player_for_act()
    host.close()
    host.open()
    assert lock.fd is not None
    assert len(backend.watches) == 2


HOLDER_SCRIPT = textwrap.dedent(
    """
    import sys, time
    from pathlib import Path
    from dexter_client.session import ScreenLock
    lock = ScreenLock(Path(sys.argv[1]))
    lock.acquire()
    print("held", flush=True)
    time.sleep(60)
    """
)








def start_holder(directory) -> subprocess.Popen:
    process = subprocess.Popen([sys.executable, "-c", HOLDER_SCRIPT, str(directory)], stdout=subprocess.PIPE, text=True)
    assert process.stdout.readline().strip() == "held"
    return process


def test_the_lock_is_free_after_kill_9_of_the_holder(tmp_path):
    holder = start_holder(tmp_path)
    with pytest.raises(ScreenBusy) as refusal:
        ScreenLock(tmp_path).acquire()
    assert f"process {holder.pid}, started " in str(refusal.value)
    holder.send_signal(signal.SIGKILL)
    holder.wait(timeout=10)
    ScreenLock(tmp_path).acquire()


CHAIN = {
    500: ProcessInfo(400, "/Users/me/.cache/uv/python3.13 -m dexter_mcp"),
    400: ProcessInfo(300, "uvx --from git+https://x dexter-mcp"),
    300: ProcessInfo(200, "/Applications/iTerm.app/Contents/MacOS/iTerm2 --server login"),
    200: ProcessInfo(1, "/sbin/launchd"),
}


def test_the_launcher_app_is_the_first_app_bundle_up_the_parents():
    assert find_launcher_app(500, CHAIN.__getitem__) == "iTerm"


def probe_command(script: str) -> list[str]:
    return [sys.executable, "-c", script]


def test_the_probe_answer_lists_the_missing_permissions_in_order():
    answer = json.dumps({"Screen Recording": False, "Accessibility": False})
    assert MacPermissions(probe_command(f"print({answer!r})")).missing() == [
        Permission.SCREEN_RECORDING,
        Permission.ACCESSIBILITY,
    ]


def test_a_failed_probe_raises_with_its_stderr():
    with pytest.raises(RuntimeError, match="exit code 3: broken"):
        MacPermissions(probe_command("import sys; sys.stderr.write('broken'); sys.exit(3)")).missing()


def test_a_probe_that_never_answers_raises(monkeypatch):
    monkeypatch.setattr("dexter_client.permissions.PYOBJC_IMPORT_AND_EXIT_S", 0.05)
    with pytest.raises(RuntimeError, match="did not answer"):
        MacPermissions(probe_command("import time; time.sleep(5)")).missing()


def test_the_refusal_lists_every_missing_permission_and_asks_for_no_restart():
    text = refusal_text([Permission.SCREEN_RECORDING, Permission.ACCESSIBILITY], "iTerm")
    assert text.startswith("Screen Recording and Accessibility are off for the app iTerm.")
    assert "choose Later. Dexter-1 needs no restart." in text
    assert text.endswith("Then call act again.")


__all__ = ["memory_keyring"]
KEYCHAIN_ITEM = (KEYCHAIN_SERVICE, KEYCHAIN_ACCOUNT)


def test_nothing_saved_loads_as_none(tmp_path, memory_keyring):
    assert SavedSetup(tmp_path).load() is None


def test_the_url_goes_to_the_file_and_the_key_to_the_keychain(tmp_path, memory_keyring):
    SavedSetup(tmp_path / "Dexter").save(ServerAddress(HOSTED_URL, "secret"))
    assert json.loads((tmp_path / "Dexter" / SETUP_FILE).read_text()) == {"url": HOSTED_URL}
    assert memory_keyring.items == {KEYCHAIN_ITEM: "secret"}
    assert SavedSetup(tmp_path / "Dexter").load() == ServerAddress(HOSTED_URL, "secret")


def test_a_setup_on_this_mac_is_marked_and_a_later_setup_clears_the_mark(tmp_path, memory_keyring):
    saved = SavedSetup(tmp_path)
    assert saved.runs_here() is False
    saved.save(ServerAddress("ws://127.0.0.1:8765/ws", None), runs_here=True)
    assert saved.runs_here() is True
    assert saved.load() == ServerAddress("ws://127.0.0.1:8765/ws", None)
    saved.save(ServerAddress(HOSTED_URL, "secret"))
    assert saved.runs_here() is False


@pytest.mark.parametrize("url", ["ws://127.0.0.1:8765/ws", "wss://dexter.example.org/ws"])
@pytest.mark.parametrize("key", [None, "secret"])
def test_a_websocket_url_is_reached_straight_with_or_without_a_key(url, key):
    endpoint = ServerAddress(url, key).endpoint(None)
    assert isinstance(endpoint, FixedEndpoint)
    assert (url, key) == endpoint.endpoint()


def test_an_https_url_books_a_session_through_the_api_it_is_given():
    api = HostedApi("https://api.example.org", "secret")
    endpoint = ServerAddress("https://api.example.org", "secret").endpoint(api)
    assert isinstance(endpoint, HostedApiEndpoint)
    assert endpoint.model is None
    assert endpoint.api is api


@pytest.mark.parametrize("url", ["http://127.0.0.1:8765", "ftp://host", "127.0.0.1:8765", ""])
def test_any_other_scheme_fails(url):
    with pytest.raises(ValueError, match="ws://"):
        ServerAddress(url, "secret")


@pytest.mark.parametrize("key", [None, ""])
def test_an_https_url_without_a_key_fails(key):
    with pytest.raises(ValueError, match="DEXTER_API_KEY"):
        ServerAddress("https://api.example.org", key)


FOUND = ProbeResult(ProbeOutcome.FOUND, "a Dexter-1 server answers")
NOTHING = ProbeResult(ProbeOutcome.NONE, "nothing answers there")
LONG_RUNNING = [sys.executable, "-c", "import time; time.sleep(60)"]
FAILING = [sys.executable, "-c", "import sys; print('no model'); sys.exit(3)"]


class ProbeAfter:
    def __init__(self, misses: int) -> None:
        self.misses = misses
        self.calls = 0

    def __call__(self, url: str, key: str | None) -> ProbeResult:
        self.calls += 1
        return FOUND if self.calls > self.misses else NOTHING


@pytest.fixture(autouse=True)
def quick_polls(monkeypatch):
    monkeypatch.setattr("dexter_client.setup.LOCAL_SERVER_POLL_S", 0.01)


def test_the_server_starts_and_is_ready_when_the_probe_finds_it(tmp_path):
    waits = []
    server = LocalServer(LONG_RUNNING, tmp_path, probe=ProbeAfter(3))
    server.ensure_running(30, waits.append)
    assert server.process is not None
    assert server.process.poll() is None
    assert len(waits) == 2
    server.close()
    assert server.process.poll() is not None


def test_a_server_that_exits_fails_loud_with_its_log(tmp_path):
    server = LocalServer(FAILING, tmp_path, probe=ProbeAfter(1000))
    with pytest.raises(LocalServerError, match="stopped with code 3") as error:
        server.ensure_running(30, lambda _waited: None)
    assert server.log_path is not None
    assert str(server.log_path) in str(error.value)
    assert "no model" in server.log_path.read_text()


def test_a_server_that_never_answers_is_stopped_at_the_deadline(tmp_path):
    server = LocalServer(LONG_RUNNING, tmp_path, probe=ProbeAfter(10**6))
    with pytest.raises(LocalServerError, match="did not answer within 0 s"):
        server.ensure_running(0.2, lambda _waited: None)
    assert server.process is not None
    assert server.process.poll() is not None


def test_the_command_fails_loud_without_uv(monkeypatch):
    monkeypatch.delenv("UV", raising=False)
    with pytest.raises(LocalServerError, match="run under uv"):
        server_command("git+https://example.org/dexter-1@v1#subdirectory=server")


def test_the_first_act_opens_and_later_acts_reuse_the_session(host, backend):
    assert not host.held()
    first, opened = host.player_for_act()
    assert opened
    assert host.held()
    again, opened = host.player_for_act()
    assert not opened
    assert again is first
    assert len(backend.sessions) == 1

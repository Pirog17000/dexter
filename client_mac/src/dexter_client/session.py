import fcntl
import importlib.metadata
import logging
import os
import threading
import time
from collections.abc import Callable
from contextlib import ExitStack
from dataclasses import dataclass
from datetime import UTC, datetime
from functools import reduce
from pathlib import Path
from typing import Protocol

import httpx
import Quartz

from dexter_client.config import (
    DISTRIBUTION,
    HOLDER_SEPARATOR,
    KEY_REFUSED_TEXT,
    LOCK_FILE_NAME,
    START_TIMEOUT_S,
    STOP_JOIN_S,
    TAP_DISABLED_EVENTS,
    WATCHED_EVENTS,
)
from dexter_client.mouse import MacMouse, RawMouse
from dexter_client.player import Player
from dexter_client.setup import ServerAddress
from vla_client.mac import MacDesktop, SckFrameSource
from vla_client.screen import WindowInfo
from vla_client.session import (
    HostedApi,
    KeyRefused,
    Refused,
    Session,
    SessionState,
    ThinSession,
)
from vla_protocol import Platform, Rect

log = logging.getLogger(__name__)

UserMouseHandler = Callable[[float], None]


@dataclass(frozen=True)
class Holder:
    pid: int
    started_at: str


class ScreenBusy(Exception):

    def __init__(self, holder: Holder | None) -> None:
        if holder is None:
            super().__init__("Another VLA session holds the screen. Its holder did not write its process id yet.")
        else:
            super().__init__(
                f"Another VLA session holds the screen: process {holder.pid}, started {holder.started_at}. "
                "Close that session first."
            )


def read_holder(fd: int) -> Holder | None:
    text = os.pread(fd, 256, 0).decode(errors="replace").strip()
    pid, _, started_at = text.partition(HOLDER_SEPARATOR)
    if not pid.isdigit() or not started_at:
        return None
    return Holder(int(pid), started_at)


class ScreenLock:

    def __init__(self, directory: Path) -> None:
        self.path = directory / LOCK_FILE_NAME
        self.fd: int | None = None
        self.guard = threading.Lock()

    def acquire(self) -> None:
        if self.fd is not None:
            raise RuntimeError("this process already holds the screen lock")
        self.path.parent.mkdir(parents=True, exist_ok=True)
        fd = os.open(self.path, os.O_RDWR | os.O_CREAT, 0o600)
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            holder = read_holder(fd)
            os.close(fd)
            raise ScreenBusy(holder) from None
        except BaseException:
            os.close(fd)
            raise
        self.fd = fd
        self.write_holder(fd)

    def write_holder(self, fd: int) -> None:
        started_at = datetime.now(UTC).isoformat(timespec="seconds")
        os.ftruncate(fd, 0)
        os.pwrite(fd, f"{os.getpid()}{HOLDER_SEPARATOR}{started_at}".encode(), 0)

    def release(self) -> None:
        with self.guard:
            fd, self.fd = self.fd, None
        if fd is not None:
            os.ftruncate(fd, 0)
            os.close(fd)


class KeyRefusedError(Exception):

    def __init__(self) -> None:
        super().__init__(KEY_REFUSED_TEXT)


class KeyStatus:

    def __init__(self) -> None:
        self.refused = False

    def mark_refused(self) -> None:
        self.refused = True

    def require(self) -> None:
        if self.refused:
            raise KeyRefusedError


class UserMouseWatch(Protocol):
    def stop(self) -> None: ...


class Backend(Protocol):

    takeover_s: float
    mouse: RawMouse

    def displays(self) -> tuple[Rect, ...]: ...

    def windows(self) -> tuple[WindowInfo, ...]: ...

    def new_session(self) -> Session: ...

    def watch_user_mouse(self, on_user_mouse: Callable[[float], None]) -> UserMouseWatch: ...


class MacUserMouse:
    def __init__(self, on_user_mouse: UserMouseHandler) -> None:
        self.on_user_mouse = on_user_mouse
        self.own_pid = os.getpid()
        self.ready = threading.Event()
        self.lock = threading.Lock()
        self.tap = None
        self.loop = None
        self.stopped = False
        self.thread = threading.Thread(target=self.run, name="user-mouse", daemon=True)

    def start(self) -> None:
        self.thread.start()
        if not self.ready.wait(START_TIMEOUT_S):
            raise RuntimeError(f"the mouse watch did not start within {START_TIMEOUT_S:g} s")
        if self.tap is None:
            raise RuntimeError("macOS refused the event tap that tells the user's mouse from the model's")

    def run(self) -> None:
        mask = reduce(lambda bits, event: bits | Quartz.CGEventMaskBit(event), WATCHED_EVENTS, 0)
        tap = Quartz.CGEventTapCreate(
            Quartz.kCGSessionEventTap,
            Quartz.kCGHeadInsertEventTap,
            Quartz.kCGEventTapOptionListenOnly,
            mask,
            self.seen,
            None,
        )
        if tap is None:
            self.ready.set()
            return
        loop = Quartz.CFRunLoopGetCurrent()
        Quartz.CFRunLoopAddSource(
            loop,
            Quartz.CFMachPortCreateRunLoopSource(None, tap, 0),
            Quartz.kCFRunLoopCommonModes,
        )
        Quartz.CGEventTapEnable(tap, True)
        with self.lock:
            self.tap, self.loop = tap, loop
            stopped = self.stopped
        self.ready.set()
        if stopped:
            close_tap(tap, loop)
            return
        Quartz.CFRunLoopRun()

    def seen(self, proxy, event_type: int, event, refcon):
        if event_type in TAP_DISABLED_EVENTS:
            Quartz.CGEventTapEnable(self.tap, True)
        elif Quartz.CGEventGetIntegerValueField(event, Quartz.kCGEventSourceUnixProcessID) != self.own_pid:
            self.on_user_mouse(time.monotonic())
        return event

    def stop(self) -> None:
        with self.lock:
            if self.stopped:
                return
            self.stopped = True
            tap, loop = self.tap, self.loop
        if tap is not None:
            close_tap(tap, loop)
        if self.thread.is_alive():
            self.thread.join(STOP_JOIN_S)
            if self.thread.is_alive():
                raise RuntimeError(f"the mouse watch did not stop within {STOP_JOIN_S:g} s")


def close_tap(tap, loop) -> None:
    Quartz.CGEventTapEnable(tap, False)
    Quartz.CFMachPortInvalidate(tap)
    Quartz.CFRunLoopStop(loop)


@dataclass(frozen=True)
class Live:
    session: Session
    watch: UserMouseWatch
    player: Player


class SessionHost:

    def __init__(
        self,
        backend: Backend,
        lock: ScreenLock,
        check_permissions: Callable[[], None],
        key: KeyStatus,
    ) -> None:
        self.backend = backend
        self.lock = lock
        self.check_permissions = check_permissions
        self.key = key
        self.lifecycle = threading.RLock()
        self.guard = threading.Lock()
        self.live: Live | None = None
        self.ended: SessionState | None = None

    def open(self) -> Player:
        with self.lifecycle:
            self.key.require()
            if self.held():
                raise Refused("a session is held; call close first")
            self.check_permissions()
            self.lock.acquire()
            session, watch = self.start_session()
            player = Player(
                session,
                self.backend.mouse,
                self.backend,
                lambda state: self.on_ended(session, watch, state),
                self.backend.takeover_s,
            )
            with self.guard:
                self.live = Live(session, watch, player)
                self.ended = None
            return player

    def held(self) -> bool:
        with self.guard:
            return self.live is not None

    def player_for_act(self) -> tuple[Player, bool]:
        with self.lifecycle:
            with self.guard:
                live, ended = self.live, self.ended
            if live is None:
                return self.open(), True
            if ended is not None:
                news = "".join(f"\nnews: {line}" for line in live.player.unshown_news())
                raise Refused(f"the session ended ({ended.shown()}). Call close, then act to start a new session{news}")
            return live.player, False

    def start_session(self) -> tuple[Session, UserMouseWatch]:
        session: Session | None = None
        watch: UserMouseWatch | None = None
        try:
            watch = self.backend.watch_user_mouse(self.user_mouse)
            session = self.backend.new_session()
            session.open()
            return session, watch
        except BaseException:
            self.free(session, watch)
            raise

    def free(self, session: Session | None, watch: UserMouseWatch | None) -> None:
        with ExitStack() as frees:
            frees.callback(self.lock.release)
            if session is not None:
                frees.callback(session.close)
            if watch is not None:
                frees.callback(watch.stop)

    def user_mouse(self, at: float) -> None:
        with self.guard:
            live = self.live
        if live is not None:
            live.player.user_mouse(at)

    def on_ended(self, session: Session, watch: UserMouseWatch, state: SessionState) -> None:
        with self.guard:
            self.ended = state
        log.info("The session ended: %s", state.shown())
        self.free(session, watch)

    def close(self) -> int | None:
        with self.lifecycle:
            live = self.live
            if live is None:
                return None
            live.player.request_stop()
            try:
                self.free(live.session, live.watch)
            finally:
                live.player.shutdown()
                with self.guard:
                    self.live = None
                    self.ended = None
            return live.player.played_pointer_count()

    def ended_state(self) -> SessionState | None:
        with self.guard:
            return self.ended

    def keepalive(self) -> None:
        with self.guard:
            live, ended = self.live, self.ended
        if live is not None and ended is None:
            live.session.keepalive()


class KeyWatchingApi(HostedApi):

    def __init__(
        self,
        base_url: str,
        key: str,
        status: KeyStatus,
        transport: httpx.BaseTransport | None = None,
    ):
        super().__init__(base_url, key, transport)
        self.status = status

    def call(self, method: str, path: str, **kwargs) -> dict:
        try:
            return super().call(method, path, **kwargs)
        except KeyRefused:
            self.status.mark_refused()
            raise


class LiveBackend:

    def __init__(self, address: ServerAddress, key: KeyStatus, takeover_s: float) -> None:
        self.address = address
        self.api = KeyWatchingApi(address.url, address.key, key) if address.hosted else None
        self.desktop = MacDesktop()
        self.mouse = MacMouse()
        self.key = key
        self.takeover_s = takeover_s

    def displays(self) -> tuple[Rect, ...]:
        return self.desktop.display_rects()

    def windows(self) -> tuple[WindowInfo, ...]:
        return self.desktop.list_windows()

    def watch_user_mouse(self, on_user_mouse: UserMouseHandler) -> MacUserMouse:
        watch = MacUserMouse(on_user_mouse)
        watch.start()
        return watch

    def new_session(self) -> Session:
        return ThinSession(
            self.address.endpoint(self.api),
            self.desktop,
            SckFrameSource(),
            Platform.MACOS,
            importlib.metadata.version(DISTRIBUTION),
        )

import io
import threading
from dataclasses import dataclass, field

from PIL import Image

from vla_client.screen import CaptureRestart, ScreenPoint, WindowInfo
from vla_client.session import EndRule, Phase, PointerEnd, PointerHow, Refused, SessionState
from vla_protocol import Rect

DISPLAY = Rect(0, 0, 1512, 982)
NOTES = WindowInfo(7, "Notes", "", Rect(10, 20, 600, 400))


def jpeg_of(width: int, height: int) -> bytes:
    buffer = io.BytesIO()
    Image.new("RGB", (width, height), "white").save(buffer, format="JPEG")
    return buffer.getvalue()


class FakeSession:
    def __init__(self) -> None:
        self.current = SessionState(Phase.OPENING, "waiting for a worker")
        self.calls: list[str] = []
        self.close_count = 0
        self.open_error: Exception | None = None
        self.lock = threading.Lock()
        self.play_started = threading.Event()
        self.release_play = threading.Event()
        self.block_play = False
        self.end_rules: list[EndRule] = []
        self.ends_with = PointerHow.RELEASED
        self.pointer_error: Exception | None = None
        self.stop_error: Exception | None = None
        self.frame_views: list[Rect] = []
        self.restarts: list[CaptureRestart] = []

    def set_state(self, state: SessionState) -> None:
        with self.lock:
            self.current = state

    def ready(self) -> None:
        self.set_state(SessionState(Phase.READY, model="default-model"))

    def open(self) -> None:
        if self.open_error is not None:
            raise self.open_error
        self.calls.append("open")

    def close(self) -> None:
        self.close_count += 1
        self.calls.append("close")
        with self.lock:
            if self.current.phase not in (Phase.FAILED, Phase.CLOSED):
                self.current = SessionState(Phase.CLOSED)

    def state(self) -> SessionState:
        with self.lock:
            return self.current

    def play_pointer(self, instruction, view, timeout_s, stopped, end_rule=EndRule.RELEASE) -> PointerEnd:
        self.end_rules.append(end_rule)
        if self.state().phase is not Phase.READY:
            raise Refused("not ready")
        self.calls.append(f"pointer:{instruction}")
        if self.pointer_error is not None:
            raise self.pointer_error
        self.play_started.set()
        if self.block_play:
            stopped.wait(5)
            if not stopped.is_set():
                raise RuntimeError("the test never stopped the pointer")
            if self.stop_error is not None:
                raise self.stop_error
            return PointerEnd(PointerHow.STOPPED, 0.1)
        return PointerEnd(self.ends_with, 0.5)

    def send_keys(self, keys) -> None:
        self.calls.append(f"keys:{'+'.join(keys)}")

    def type_text(self, text) -> None:
        self.calls.append(f"type:{text}")

    def scroll(self, x, y, notches) -> None:
        self.calls.append(f"scroll:{notches} at ({x}, {y})")

    def frame(self, view: Rect) -> bytes:
        self.frame_views.append(view)
        return jpeg_of(view.w, view.h)

    def keepalive(self) -> None:
        self.calls.append("keepalive")

    def capture_restarts(self) -> tuple[CaptureRestart, ...]:
        with self.lock:
            return tuple(self.restarts)

    def restart_capture(self, restart: CaptureRestart) -> None:
        with self.lock:
            self.restarts.append(restart)


class Permissions:
    def __init__(self) -> None:
        self.error: Exception | None = None

    def check(self) -> None:
        if self.error is not None:
            raise self.error


class FakeUserMouse:
    def __init__(self, on_user_mouse) -> None:
        self.on_user_mouse = on_user_mouse
        self.stop_count = 0

    def start(self) -> None:
        pass

    def stop(self) -> None:
        self.stop_count += 1

    def move(self, start: float, seconds: float, every_s: float = 0.02) -> None:
        for i in range(round(seconds / every_s) + 1):
            self.on_user_mouse(start + i * every_s)


class FakeMouse:
    def __init__(self) -> None:
        self.calls: list[str] = []

    def move(self, to: ScreenPoint) -> None:
        self.calls.append(f"move:({to.x}, {to.y})")

    def click(self, at: ScreenPoint, button: str, count: int) -> None:
        self.calls.append(f"click:{button} {count} at ({at.x}, {at.y})")

    def drag(self, start: ScreenPoint, end: ScreenPoint) -> None:
        self.calls.append(f"drag:({start.x}, {start.y}) to ({end.x}, {end.y})")


@dataclass
class FakeBackend:
    sessions: list[FakeSession] = field(default_factory=list)
    watches: list[FakeUserMouse] = field(default_factory=list)
    watch_error: Exception | None = None
    takeover_s: float = 1.0
    display: Rect = DISPLAY
    mouse: FakeMouse = field(default_factory=FakeMouse)

    def displays(self) -> tuple[Rect, ...]:
        return (self.display,)

    def windows(self) -> tuple[WindowInfo, ...]:
        return (NOTES,)

    def watch_user_mouse(self, on_user_mouse) -> FakeUserMouse:
        if self.watch_error is not None:
            raise self.watch_error
        watch = FakeUserMouse(on_user_mouse)
        self.watches.append(watch)
        return watch

    def new_session(self) -> FakeSession:
        session = FakeSession()
        self.sessions.append(session)
        return session

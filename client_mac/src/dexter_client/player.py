import io
import logging
import math
import threading
import time
from collections.abc import Callable
from dataclasses import dataclass, fields
from enum import Enum
from typing import ClassVar, Protocol

from PIL import Image

from dexter_client.config import (
    HAND_STOPPED_GAP_S,
    IMAGE_MAX_SIDE,
    IMAGE_MAX_TOKENS,
    IMAGE_TOKEN_SIDE,
    MAX_POINTER_TIMEOUT_S,
    MAX_WAIT_S,
    OPENING_PHASES,
    PLAYER_POLL_S,
    SHOWN_SIDE,
    SHUTDOWN_JOIN_S,
    TOOK_CONTROL,
)
from dexter_client.mouse import ButtonName, RawMouse
from vla_client.screen import JPEG_QUALITY, ScreenPoint, WindowInfo
from vla_client.session import (
    ENDED_PHASES,
    LIVE_PHASES,
    EndRule,
    Phase,
    PointerEnd,
    Refused,
    Session,
    SessionState,
    View,
)
from vla_protocol import Rect

log = logging.getLogger(__name__)


class Screen(Protocol):
    def displays(self) -> tuple[Rect, ...]: ...

    def windows(self) -> tuple[WindowInfo, ...]: ...


@dataclass(frozen=True)
class FramePlace:
    rect: Rect
    width: int
    height: int

    def point(self, x: int, y: int) -> ScreenPoint:
        if not (0 <= x < self.width and 0 <= y < self.height):
            raise ValueError(f"({x}, {y}) is outside the last frame, which is {self.width}x{self.height} pixels")
        return ScreenPoint(
            self.rect.x + min(round(x * self.rect.w / self.width), self.rect.w - 1),
            self.rect.y + min(round(y * self.rect.h / self.height), self.rect.h - 1),
        )


@dataclass(frozen=True)
class Shown:
    jpeg: bytes
    width: int
    height: int


def fits_image_limits(width: int, height: int) -> bool:
    tiles_w = math.ceil(width / IMAGE_TOKEN_SIDE)
    tiles_h = math.ceil(height / IMAGE_TOKEN_SIDE)
    return max(tiles_w, tiles_h) * IMAGE_TOKEN_SIDE <= IMAGE_MAX_SIDE and tiles_w * tiles_h <= IMAGE_MAX_TOKENS


def largest_fitting(width: int, height: int) -> tuple[int, int]:
    if height > width:
        tall_h, tall_w = largest_fitting(height, width)
        return tall_w, tall_h
    aspect = width / height
    low, high = 1, width
    while low + 1 < high:
        middle = (low + high) // 2
        if fits_image_limits(middle, max(round(middle / aspect), 1)):
            low = middle
        else:
            high = middle
    return low, max(round(low / aspect), 1)


def shown_size(width: int, height: int) -> tuple[int, int]:
    long_side = max(width, height)
    if long_side < SHOWN_SIDE:
        factor = SHOWN_SIDE / long_side
        return round(width * factor), round(height * factor)
    if fits_image_limits(width, height):
        return width, height
    return largest_fitting(width, height)


def fitted(jpeg: bytes) -> Shown:
    image = Image.open(io.BytesIO(jpeg))
    size = shown_size(image.width, image.height)
    if size == image.size:
        return Shown(jpeg, image.width, image.height)
    buffer = io.BytesIO()
    image.resize(size, Image.Resampling.LANCZOS).save(buffer, format="JPEG", quality=JPEG_QUALITY)
    return Shown(buffer.getvalue(), *size)


def require_wait(wait_s: float) -> None:
    if not 0 <= wait_s <= MAX_WAIT_S:
        raise ValueError(f"wait_s must be between 0 and {MAX_WAIT_S:g}")


def news_line(state: SessionState) -> str:
    if state.phase is not Phase.READY:
        return state.shown()
    return (
        "session ready, model not named by this server"
        if state.model is None
        else f"session ready, model {state.model}"
    )


def pointer_line(end: PointerEnd) -> str:
    return f"{end.how.value} after {end.seconds:g} s"


def shown_value(value: object) -> str:
    return repr(value.value) if isinstance(value, Enum) else repr(value)


@dataclass(frozen=True)
class Action:

    tool: ClassVar[str]

    def shown(self) -> str:
        kept = [
            f"{f.name}={shown_value(getattr(self, f.name))}" for f in fields(self) if getattr(self, f.name) != f.default
        ]
        return " ".join([self.tool, *kept])

    def run(self, session: Session, mouse: RawMouse, stopped: threading.Event) -> str:
        raise NotImplementedError


@dataclass(frozen=True)
class Pointer(Action):
    instruction: str
    view: View | None = None
    timeout_s: float = 15.0
    end: EndRule = EndRule.RELEASE
    tool: ClassVar[str] = "pointer"

    def __post_init__(self) -> None:
        if not 0 < self.timeout_s <= MAX_POINTER_TIMEOUT_S:
            raise ValueError(f"timeout_s must be above 0 and at most {MAX_POINTER_TIMEOUT_S:g}")

    def play(self, session: Session, stopped: threading.Event) -> PointerEnd:
        return session.play_pointer(self.instruction, self.view, self.timeout_s, stopped, self.end)

    def run(self, session: Session, mouse: RawMouse, stopped: threading.Event) -> str:
        return pointer_line(self.play(session, stopped))


@dataclass(frozen=True)
class Key(Action):
    keys: list[str]
    tool: ClassVar[str] = "key"

    def run(self, session: Session, mouse: RawMouse, stopped: threading.Event) -> str:
        session.send_keys(self.keys)
        return f"pressed {'+'.join(self.keys)}"


@dataclass(frozen=True)
class Type(Action):
    text: str
    tool: ClassVar[str] = "type"

    def run(self, session: Session, mouse: RawMouse, stopped: threading.Event) -> str:
        session.type_text(self.text)
        return f"typed {self.text!r}"


@dataclass(frozen=True)
class Scroll(Action):
    at: ScreenPoint
    notches: int
    tool: ClassVar[str] = "scroll"

    def shown(self) -> str:
        return f"scroll {self.notches} notches at screen point ({self.at.x}, {self.at.y})"

    def run(self, session: Session, mouse: RawMouse, stopped: threading.Event) -> str:
        session.scroll(self.at.x, self.at.y, self.notches)
        return "scrolled"


@dataclass(frozen=True)
class Click(Action):
    at: ScreenPoint
    button: ButtonName = "left"
    count: int = 1
    tool: ClassVar[str] = "click"

    def shown(self) -> str:
        times = "" if self.count == 1 else f" {self.count} times"
        return f"click {self.button}{times} at screen point ({self.at.x}, {self.at.y})"

    def run(self, session: Session, mouse: RawMouse, stopped: threading.Event) -> str:
        mouse.click(self.at, self.button, self.count)
        return "clicked"


@dataclass(frozen=True)
class Drag(Action):
    start: ScreenPoint
    end: ScreenPoint
    tool: ClassVar[str] = "drag"

    def shown(self) -> str:
        return f"drag from screen point ({self.start.x}, {self.start.y}) to ({self.end.x}, {self.end.y})"

    def run(self, session: Session, mouse: RawMouse, stopped: threading.Event) -> str:
        mouse.drag(self.start, self.end)
        return "dragged"


@dataclass(frozen=True)
class Move(Action):
    to: ScreenPoint
    tool: ClassVar[str] = "move"

    def shown(self) -> str:
        return f"move to screen point ({self.to.x}, {self.to.y})"

    def run(self, session: Session, mouse: RawMouse, stopped: threading.Event) -> str:
        mouse.move(self.to)
        return "moved"


@dataclass(frozen=True)
class Wait(Action):
    seconds: float
    tool: ClassVar[str] = "wait"

    def __post_init__(self) -> None:
        if not 0 <= self.seconds <= MAX_WAIT_S:
            raise ValueError(f"seconds must be between 0 and {MAX_WAIT_S:g}")

    def run(self, session: Session, mouse: RawMouse, stopped: threading.Event) -> str:
        if stopped.wait(self.seconds):
            return "stopped"
        return f"waited {self.seconds:g} s"


@dataclass(frozen=True)
class Step:
    id: str
    action: Action

    def shown(self) -> str:
        return f"{self.id} {self.action.shown()}"


@dataclass(frozen=True)
class Change:
    set: tuple[Step, ...] = ()
    remove: tuple[str, ...] = ()

    def __bool__(self) -> bool:
        return bool(self.set or self.remove)


@dataclass(frozen=True)
class Batch:
    queued: tuple[Step, ...]
    playing: Step | None
    ended: tuple[Step, ...]

    def ids(self) -> set[str]:
        known = {step.id for step in (*self.queued, *self.ended)}
        return known if self.playing is None else known | {self.playing.id}

    def started(self) -> set[str]:
        started = {step.id for step in self.ended} | ({self.playing.id} if self.playing else set())
        return started - {step.id for step in self.queued}

    def why_started(self, step_id: str) -> str:
        return "it is playing now" if self.playing is not None and step_id == self.playing.id else "it already ended"


def require_change(batch: Batch, change: Change) -> None:
    known = batch.ids()
    for step_id in change.remove:
        if step_id not in known:
            raise ValueError(f"remove names {step_id!r}, which is not an action of this session")
    ids = [step.id for step in change.set]
    if len(ids) != len(set(ids)):
        raise ValueError("two actions of one act have the same id")


def refused_lines(batch: Batch, change: Change) -> list[str]:
    started = batch.started()
    lines = [f"remove {i}: {batch.why_started(i)}" for i in change.remove if i in started]
    lines += [
        f"set {s.id}: {batch.why_started(s.id)}. Give it a new id to play it again" for s in change.set if s.id in started
    ]
    return lines


def merge(batch: Batch, change: Change) -> tuple[list[Step], list[str]]:
    require_change(batch, change)
    started = batch.started()
    placed = [s for s in change.set if s.id not in started]
    removed = {i for i in change.remove if i not in started}
    return placed_steps(batch.queued, removed, placed), refused_lines(batch, change)


def placed_steps(queued: tuple[Step, ...], removed: set[str], placed: list[Step]) -> list[Step]:
    placed_ids = {step.id for step in placed}
    kept: list[Step] = []
    waiting = placed
    for step in queued:
        if step.id in placed_ids:
            kept, waiting = kept + waiting, []
        elif step.id not in removed:
            kept.append(step)
    return kept + waiting


@dataclass(frozen=True)
class Report:
    state: SessionState
    news: tuple[str, ...]
    playing: str | None
    playing_s: float | None
    queue: tuple[str, ...]
    held: str | None
    frame: bytes | None
    frame_error: str | None = None
    frame_place: FramePlace | None = None


EndedHandler = Callable[[SessionState], None]


class Player:

    def __init__(
        self,
        session: Session,
        mouse: RawMouse,
        screen: Screen,
        on_ended: EndedHandler,
        takeover_s: float,
    ) -> None:
        self.session = session
        self.mouse = mouse
        self.screen = screen
        self.place: FramePlace | None = None
        self.on_ended = on_ended
        self.takeover_s = takeover_s
        self.streak_start: float | None = None
        self.last_user_mouse = 0.0
        self.took_control = False
        self.cond = threading.Condition()
        self.report_lock = threading.Lock()
        self.queue: list[Step] = []
        self.ended: list[Step] = []
        self.pointers_played = 0
        self.news: list[str] = []
        self.playing: Step | None = None
        self.started = 0.0
        self.stopped = threading.Event()
        self.held: str | None = None
        self.quit = False
        self.ended_sent = False
        self.seen = session.state()
        self.restarts_seen = len(session.capture_restarts())
        self.thread = threading.Thread(target=self.run, name="batch-player", daemon=True)
        self.thread.start()

    def steer(self, change: Change, *, stop: bool = False) -> None:
        with self.cond:
            if stop:
                self.queue.clear()
                self.stopped.set()
            batch = Batch(tuple(self.queue), self.playing, tuple(self.ended))
            self.queue[:], refused = merge(batch, change)
            self.news += [f"refused: {line}" for line in refused]
            if stop or change:
                self.held = None
            self.cond.notify_all()

    def last_place(self) -> FramePlace | None:
        with self.cond:
            return self.place

    def wait_news(self, wait_s: float) -> None:
        require_wait(wait_s)
        deadline = time.monotonic() + wait_s
        with self.cond:
            self.observe_state()
            while not self.news and not self.quit and self.news_can_come():
                left = deadline - time.monotonic()
                if left <= 0:
                    return
                self.cond.wait(min(left, PLAYER_POLL_S))
                self.observe_state()

    def take_report(self, watch: View | None = None) -> Report:
        with self.report_lock:
            with self.cond:
                self.observe_state()
                news, state = tuple(self.news), self.seen
                playing, playing_s = self.playing_now()
                queue = tuple(step.shown() for step in self.queue)
                held = self.held
            live = state.phase in LIVE_PHASES
            shown, frame_error = self.frame(watch) if live else (None, None)
            with self.cond:
                del self.news[: len(news)]
                if shown is not None:
                    self.place = shown[1]
            if shown is None:
                return Report(state, news, playing, playing_s, queue, held, None, frame_error)
            return Report(state, news, playing, playing_s, queue, held, shown[0].jpeg, frame_error, shown[1])

    def frame(self, view: View | None) -> tuple[tuple[Shown, FramePlace] | None, str | None]:
        try:
            rect = self.view_rect(view)
            shown = fitted(self.session.frame(rect))
            return (shown, FramePlace(rect, shown.width, shown.height)), None
        except Refused as error:
            if view is None:
                return None, f"Refused: {error}"
            frame, failure = self.frame(None)
            note = f"no frame of {view}, so this is the main display: {error}"
            return frame, note if failure is None else f"{note}; {failure}"
        except Exception as error:  # noqa: BLE001
            return None, f"{type(error).__name__}: {error}"

    def view_rect(self, view: View | None) -> Rect:
        if isinstance(view, Rect):
            return view
        if view is None:
            return self.screen.displays()[0]
        windows = self.screen.windows()
        for window in windows:
            if window.id == view:
                return window.rect
        listed = "; ".join(f"{window.id}: {window.label}" for window in windows)
        raise Refused(f"window {view} is not visible; visible windows: {listed}")

    def user_mouse(self, at: float) -> None:
        with self.cond:
            if self.took_control:
                return
            if not self.batch_active():
                self.streak_start = None
                return
            if self.streak_start is None or at - self.last_user_mouse > HAND_STOPPED_GAP_S:
                self.streak_start = at
            self.last_user_mouse = at
            if at - self.streak_start >= self.takeover_s:
                self.took_control = True
                self.queue.clear()
                self.stopped.set()
                self.cond.notify_all()

    def request_stop(self) -> None:
        with self.cond:
            self.quit = True
            self.stopped.set()
            self.cond.notify_all()

    def played_pointer_count(self) -> int:
        with self.cond:
            return self.pointers_played

    def shutdown(self) -> None:
        self.request_stop()
        self.thread.join(SHUTDOWN_JOIN_S)
        if self.thread.is_alive():
            raise RuntimeError(f"the playing action did not end within {SHUTDOWN_JOIN_S:g} s")

    def news_can_come(self) -> bool:
        return self.seen.phase in OPENING_PHASES or self.batch_active()

    def batch_active(self) -> bool:
        if self.playing is not None:
            return True
        return bool(self.queue) and self.held is None and self.seen.phase is Phase.READY

    def playing_now(self) -> tuple[str | None, float | None]:
        if self.playing is None:
            return None, None
        return self.playing.shown(), time.monotonic() - self.started

    def unshown_news(self) -> list[str]:
        with self.cond:
            self.observe_state()
            news, self.news = self.news, []
            return news

    def observe_state(self) -> None:
        restarts = self.session.capture_restarts()
        if len(restarts) > self.restarts_seen:
            self.news += [restart.shown() for restart in restarts[self.restarts_seen :]]
            self.restarts_seen = len(restarts)
            self.cond.notify_all()
        state = self.session.state()
        if state != self.seen:
            self.seen = state
            self.news.append(news_line(state))
            if state.phase in ENDED_PHASES and self.queue:
                self.news.append(f"queued steps did not play: {', '.join(step.id for step in self.queue)}")
                self.queue.clear()
            self.cond.notify_all()

    def run(self) -> None:
        while (item := self.next_item()) is not None:
            if isinstance(item, SessionState):
                self.on_ended(item)
            else:
                self.play(item)

    def next_item(self) -> Step | SessionState | None:
        with self.cond:
            while not self.quit:
                self.observe_state()
                if self.took_control and not self.ended_sent:
                    self.ended_sent = True
                    self.news.append(TOOK_CONTROL.shown())
                    return TOOK_CONTROL
                if self.seen.phase in ENDED_PHASES and not self.ended_sent:
                    self.ended_sent = True
                    return self.seen
                if self.queue and self.held is None and self.seen.phase is Phase.READY:
                    return self.begin(self.queue.pop(0))
                self.cond.wait(PLAYER_POLL_S)
        return None

    def begin(self, step: Step) -> Step:
        log.info("step %s starts", step.shown())
        self.playing = step
        self.started = time.monotonic()
        self.stopped = threading.Event()
        return step

    def play(self, step: Step) -> None:
        try:
            self.session.keepalive()
            result = self.run_action(step.action)
        except Refused as error:
            self.finish(step, f"refused: {error}", failed=True)
        except Exception as error:  # noqa: BLE001
            self.finish(step, f"failed: {error}", failed=True)
        else:
            self.finish(step, result, failed=False)

    def run_action(self, action: Action) -> str:
        if not isinstance(action, Pointer):
            return action.run(self.session, self.mouse, self.stopped)
        end = action.play(self.session, self.stopped)
        return pointer_line(end)

    def finish(self, step: Step, result: str, *, failed: bool) -> None:
        log.info("step %s ends: %s", step.id, result)
        with self.cond:
            self.playing = None
            self.ended.append(step)
            if isinstance(step.action, Pointer) and not failed:
                self.pointers_played += 1
            if failed and self.stopped.is_set():
                result = f"stopped, {result}"
            elif failed:
                self.queue.insert(0, step)
                self.held = f"{step.id} {result}"
                result += f"; the batch is held at {step.id}"
            self.news.append(f"{step.shown()}: {result}")
            self.observe_state()
            self.cond.notify_all()

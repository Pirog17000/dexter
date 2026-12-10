import base64
import logging
from collections.abc import Awaitable, Callable
from typing import Annotated, Literal

import anyio
from pydantic import BaseModel, Field

from dexter_client.config import MAX_CLICK_COUNT, MAX_WAIT_S
from dexter_client.player import (
    Action,
    Change,
    Click,
    Drag,
    FramePlace,
    Key,
    Move,
    Player,
    Pointer,
    Report,
    Scroll,
    Step,
    Type,
    Wait,
    require_wait,
)
from dexter_client.session import Backend, KeyStatus, SessionHost
from dexter_mcp.config import (
    DEFAULT_WAIT_S,
    ID_PATTERN,
    KEYS_DESCRIPTION,
    NO_FRAME,
    OPENING_TAKES_NO_ACTIONS,
    PIXEL_X,
    PIXEL_Y,
    WATCH_DESCRIPTION,
)
from mcp import types
from vla_client.screen import WindowInfo
from vla_client.session import LIVE_PHASES, EndRule, Refused, View
from vla_protocol import Rect

log = logging.getLogger(__name__)


class Area(BaseModel):
    x: int = Field(description="Left edge in screen points.")
    y: int = Field(description="Top edge in screen points.")
    w: int = Field(description="Width in screen points.")
    h: int = Field(description="Height in screen points.")

    def rect(self) -> Rect:
        return Rect(self.x, self.y, self.w, self.h)


def as_view(view: int | Area | None) -> View | None:
    return view.rect() if isinstance(view, Area) else view


def require_place(place: FramePlace | None) -> FramePlace:
    if place is None:
        raise Refused(NO_FRAME)
    return place


class StepSpec(BaseModel):
    id: str = Field(
        pattern=ID_PATTERN,
        description="Names the action for later steering. A queued id rewrites that action; a new id adds one.",
    )

    def action(self, place: FramePlace | None) -> Action:
        raise NotImplementedError

    def step(self, place: FramePlace | None) -> Step:
        return Step(self.id, self.action(place))


class PointerSpec(StepSpec):
    tool: Literal["pointer"] = Field(
        description="The VLA model plays one instruction until the first button release or timeout_s."
    )
    instruction: str
    view: int | Area | None = Field(
        default=None, description="What the model sees: a window number or a screen area. The main display when omitted."
    )
    timeout_s: float = 15.0
    end: Literal["release", "status"] = "release"

    def action(self, place: FramePlace | None) -> Action:
        return Pointer(self.instruction, as_view(self.view), self.timeout_s, EndRule(self.end))


class ClickSpec(StepSpec):
    tool: Literal["click"] = Field(description="Click at a pixel of the last frame.")
    x: int = Field(description=PIXEL_X)
    y: int = Field(description=PIXEL_Y)
    button: Literal["left", "right"] = "left"
    count: int = Field(default=1, ge=1, le=MAX_CLICK_COUNT, description="2 for a double click, 3 for a triple click.")

    def action(self, place: FramePlace | None) -> Action:
        return Click(require_place(place).point(self.x, self.y), self.button, self.count)


class DragSpec(StepSpec):
    tool: Literal["drag"] = Field(description="Hold the left button at one pixel of the last frame and let go at another.")
    x: int = Field(description=PIXEL_X)
    y: int = Field(description=PIXEL_Y)
    to_x: int = Field(description="End x in pixels of the last frame.")
    to_y: int = Field(description="End y in pixels of the last frame.")

    def action(self, place: FramePlace | None) -> Action:
        frame = require_place(place)
        return Drag(frame.point(self.x, self.y), frame.point(self.to_x, self.to_y))


class MoveSpec(StepSpec):
    tool: Literal["move"] = Field(description="Move the pointer to a pixel of the last frame, such as to show a tooltip.")
    x: int = Field(description=PIXEL_X)
    y: int = Field(description=PIXEL_Y)

    def action(self, place: FramePlace | None) -> Action:
        return Move(require_place(place).point(self.x, self.y))


class ScrollSpec(StepSpec):
    tool: Literal["scroll"] = Field(description="Turn the wheel at a pixel of the last frame.")
    x: int = Field(description=PIXEL_X)
    y: int = Field(description=PIXEL_Y)
    notches: int = Field(description="Wheel notches. Negative scrolls down.")

    def action(self, place: FramePlace | None) -> Action:
        return Scroll(require_place(place).point(self.x, self.y), self.notches)


class TypeSpec(StepSpec):
    tool: Literal["type"] = Field(description="Type text into the app in front.")
    text: str

    def action(self, place: FramePlace | None) -> Action:
        return Type(self.text)


class KeySpec(StepSpec):
    tool: Literal["key"] = Field(description="Press keys together into the app in front.")
    keys: list[str] = Field(description=KEYS_DESCRIPTION)

    def action(self, place: FramePlace | None) -> Action:
        return Key(self.keys)


class WaitSpec(StepSpec):
    tool: Literal["wait"] = Field(description="Hold the batch for some seconds.")
    seconds: float

    def action(self, place: FramePlace | None) -> Action:
        return Wait(self.seconds)


ActionSpec = Annotated[
    PointerSpec | ClickSpec | DragSpec | MoveSpec | ScrollSpec | TypeSpec | KeySpec | WaitSpec,
    Field(discriminator="tool"),
]


class ActArgs(BaseModel):
    actions: list[ActionSpec] = Field(
        default_factory=list,
        description="Play in the order listed, from the place of the first queued id among them, or after the queue.",
    )
    remove: list[str] = Field(default_factory=list, description="Queued ids to drop.")
    stop: bool = Field(default=False, description="Empty the queue and stop the playing action, before the change.")
    wait_s: float = Field(
        default=DEFAULT_WAIT_S,
        description=f"Return after this many seconds, at most {MAX_WAIT_S:g}.",
    )
    watch: int | Area | None = Field(default=None, description=WATCH_DESCRIPTION)


class NoArgs(BaseModel):
    pass


Handler = Callable[[dict], Awaitable[list[types.ContentBlock]]]


def text_block(text: str) -> types.TextContent:
    return types.TextContent(type="text", text=text)


def image_block(jpeg: bytes) -> types.ImageContent:
    return types.ImageContent(type="image", data=base64.b64encode(jpeg).decode(), mimeType="image/jpeg")


def describe_rect(rect: Rect) -> str:
    return f"{rect.w}x{rect.h} at ({rect.x}, {rect.y})"


def describe_targets(displays: tuple[Rect, ...], windows: tuple[WindowInfo, ...]) -> str:
    lines = [f"display {i}: {describe_rect(rect)}" for i, rect in enumerate(displays)]
    lines += [f"window {w.id}: {w.label} {describe_rect(w.rect)}" for w in windows]
    return "\n".join(lines)


def frame_lines(report: Report) -> list[str]:
    lines = [] if report.frame_error is None else [f"no frame: {report.frame_error}"]
    place = report.frame_place
    if place is None:
        return [*lines, "x and y of click, drag, move and scroll still refer to the last frame you got"]
    return [
        *lines,
        f"frame: {place.width}x{place.height} pixels showing {describe_rect(place.rect)} in screen points. x and y of "
        "click, drag, move and scroll are pixels of this frame",
    ]


def build_content(report: Report, extra: str | None = None) -> list[types.ContentBlock]:
    lines = [report.state.shown()]
    lines += [f"news: {item}" for item in report.news]
    if report.playing is None:
        lines.append("playing: nothing")
    else:
        lines.append(f"playing: {report.playing} for {report.playing_s:.1f} s")
    lines += [f"queued: {item}" for item in report.queue]
    if report.held is not None and report.state.phase in LIVE_PHASES:
        lines.append(f"held: {report.held}. The next act with actions or remove plays on from the head of the queue.")
    lines += frame_lines(report)
    if extra is not None:
        lines.append(extra)
    blocks: list[types.ContentBlock] = [text_block("\n".join(lines))]
    if report.frame is not None:
        blocks.append(image_block(report.frame))
    return blocks


async def await_report(player: Player, wait_s: float, watch: View | None) -> Report:
    await anyio.to_thread.run_sync(player.wait_news, wait_s, abandon_on_cancel=True)
    return await anyio.to_thread.run_sync(player.take_report, watch)


def tool_definition(name: str, description: str, args: type[BaseModel], *, read_only: bool) -> types.Tool:
    return types.Tool(
        name=name,
        description=description,
        inputSchema=args.model_json_schema(),
        annotations=types.ToolAnnotations(readOnlyHint=read_only),
    )


TOOL_DEFINITIONS = (
    tool_definition(
        "act",
        "Open the session when none is held, then queue, rewrite or remove actions by id, and return at the first news "
        "or after wait_s with the news and the newest frame. With no actions and no remove it only waits. The batch "
        "plays on after it returns.",
        ActArgs,
        read_only=False,
    ),
    tool_definition("close", "End the session and free the screen.", NoArgs, read_only=False),
)
SESSION_TOOL_NAMES = frozenset(tool.name for tool in TOOL_DEFINITIONS)
SETUP_TOOL = tool_definition(
    "setup",
    "Ask the user in forms where Dexter-1 runs: the Steelman hosted API with an API key, or their own server. A user "
    "with no key for the hosted API can join the waitlist for the Dexter-1 4B API there. Save the answer and connect to "
    "it. The first act runs it when Dexter-1 is not set up. Call it again for a new key, a new server or the waitlist.",
    NoArgs,
    read_only=False,
)


class SessionTools:
    def __init__(self, host: SessionHost, backend: Backend, key: KeyStatus, on_closed: Callable[[int], None]) -> None:
        self.host = host
        self.backend = backend
        self.key = key
        self.on_closed = on_closed
        self.handlers: dict[str, Handler] = {"act": self.act, "close": self.close_session}

    async def call(self, name: str, arguments: dict) -> list[types.ContentBlock]:
        if name != "close":
            self.key.require()
            await anyio.to_thread.run_sync(self.host.keepalive)
        return await self.handlers[name](arguments)

    async def act(self, arguments: dict) -> list[types.ContentBlock]:
        args = ActArgs.model_validate(arguments)
        log.info(
            "act received: actions %s, remove %s, stop %s", [spec.id for spec in args.actions], args.remove, args.stop
        )
        require_wait(args.wait_s)
        if not self.host.held() and args.actions:
            raise Refused(OPENING_TAKES_NO_ACTIONS)
        player, opened = await anyio.to_thread.run_sync(self.host.player_for_act)
        place = player.last_place()
        change = Change(tuple(spec.step(place) for spec in args.actions), tuple(args.remove))
        if change or args.stop:
            player.steer(change, stop=args.stop)
        report = await await_report(player, args.wait_s, as_view(args.watch))
        if not opened:
            return build_content(report)
        displays = await anyio.to_thread.run_sync(self.backend.displays)
        windows = await anyio.to_thread.run_sync(self.backend.windows)
        return build_content(report, describe_targets(displays, windows))

    async def close_session(self, arguments: dict) -> list[types.ContentBlock]:
        NoArgs.model_validate(arguments)
        ended = self.host.ended_state()
        played = await anyio.to_thread.run_sync(self.host.close)
        if played is None:
            return [text_block("no session was open")]
        await anyio.to_thread.run_sync(self.on_closed, played)
        suffix = "" if ended is None else f" ({ended.shown()})"
        return [text_block(f"session closed{suffix}")]

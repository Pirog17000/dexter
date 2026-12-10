import base64
import io
import os
import re
import socket
import subprocess
import sys
import threading
from importlib.metadata import version
from pathlib import Path

import anyio
import pytest
from fakes import DISPLAY, NOTES
from helpers import images_of, text_of, wait_until
from mcp.client.stdio import stdio_client
from PIL import Image

from dexter_client.config import Settings
from dexter_client.player import Report
from dexter_client.session import KeyRefusedError
from dexter_mcp.config import INSTRUCTIONS, NAMED_KEYS
from dexter_mcp.tools import TOOL_DEFINITIONS, PointerSpec, SessionTools, build_content
from mcp import ClientSession, StdioServerParameters
from vla_client.mac import resolve_key
from vla_client.screen import CaptureRestart
from vla_client.session import ActionFailed, EndRule, Phase, Refused, SessionState
from vla_protocol import Rect

SKILL = Path(__file__).parents[2] / "plugin" / "skills" / "plan-with-the-vla" / "SKILL.md"


def call(tools: SessionTools, name: str, arguments: dict | None = None):
    return anyio.run(tools.call, name, arguments or {})


def act(tools: SessionTools, **arguments):
    return call(tools, "act", {"wait_s": 0, **arguments})


def ready_session(tools: SessionTools, backend):
    act(tools)
    session = backend.sessions[0]
    session.ready()
    act(tools)
    return session


def test_the_instructions_name_the_tool_surface():
    text = " ".join(INSTRUCTIONS.split())
    assert "0.8b" not in INSTRUCTIONS.lower()
    assert "browser" not in INSTRUCTIONS.lower()
    assert "vla_" not in INSTRUCTIONS
    assert 'The news "session ready" names the model' in text
    assert "Give every action an id that is new in the session." in text
    assert "Use the pointer first." in text
    assert "took control" in text
    assert [tool.name for tool in TOOL_DEFINITIONS] == ["act", "close"]


def test_the_first_act_opens_a_session_and_lists_the_targets_once(tools, backend):
    blocks = act(tools)
    text = text_of(blocks)
    assert "session opening: waiting for a worker" in text
    assert "display 0: 1512x982 at (0, 0)" in text
    assert "window 7: Notes 600x400 at (10, 20)" in text
    assert "frame: 1512x982 pixels showing 1512x982 at (0, 0) in screen points" in text
    assert len(images_of(blocks)) == 1
    assert "window 7" not in text_of(act(tools))
    assert len(backend.sessions) == 1


@pytest.mark.parametrize(
    "action",
    [{"id": "s1", "tool": "pointer", "instruction": "Click Save"}, {"id": "s1", "tool": "click", "x": 1, "y": 1}],
)
def test_the_opening_act_refuses_actions_and_opens_nothing(tools, backend, action):
    with pytest.raises(Refused, match="takes no actions"):
        act(tools, actions=[action])
    assert backend.sessions == []


def test_a_pointer_action_sent_while_opening_plays_at_ready(tools, backend):
    act(tools)
    text = text_of(act(tools, actions=[{"id": "s1", "tool": "pointer", "instruction": "Click Save"}]))
    assert "queued: s1 pointer instruction='Click Save'" in text
    session = backend.sessions[0]
    assert "pointer:Click Save" not in session.calls
    threading.Timer(0.2, session.ready).start()
    assert "news: session ready, model default-model" in text_of(call(tools, "act", {"wait_s": 5}))
    assert wait_until(lambda: "pointer:Click Save" in session.calls)


def test_a_session_that_fails_while_opening_lists_the_steps_that_did_not_play(tools, backend):
    act(tools)
    session = backend.sessions[0]
    actions = [{"id": "s1", "tool": "pointer", "instruction": "Click Save"}, {"id": "s2", "tool": "type", "text": "hi"}]
    threading.Timer(0.2, lambda: session.set_state(SessionState(Phase.FAILED, "no worker"))).start()
    text = text_of(call(tools, "act", {"actions": actions, "wait_s": 5}))
    assert "news: queued steps did not play: s1, s2" in text
    assert not [c for c in session.calls if c.startswith(("pointer:", "type:"))]


def test_typing_and_a_shortcut_play_back_to_back(tools, backend):
    session = ready_session(tools, backend)
    actions = [{"id": "s1", "tool": "type", "text": "hello"}, {"id": "s2", "tool": "key", "keys": ["cmd", "a"]}]
    act(tools, actions=actions)
    assert wait_until(lambda: "keys:cmd+a" in session.calls)
    assert session.calls.index("type:hello") < session.calls.index("keys:cmd+a")


def test_raw_actions_take_pixels_of_the_last_frame(tools, backend):
    ready_session(tools, backend)
    act(tools, watch=7)
    actions = [
        {"id": "s1", "tool": "click", "x": 0, "y": 0, "count": 2},
        {"id": "s2", "tool": "drag", "x": 640, "y": 426, "to_x": 1279, "to_y": 852},
        {"id": "s3", "tool": "move", "x": 640, "y": 0},
    ]
    act(tools, actions=actions)
    mouse = backend.mouse
    assert wait_until(lambda: len(mouse.calls) == 3)
    assert ["click:left 2 at (10, 20)", "drag:(310, 220) to (609, 419)", "move:(310, 20)"] == mouse.calls


def test_a_large_display_is_shrunk_and_its_pixels_still_land_on_the_right_point(tools, backend):
    backend.display = Rect(0, 0, 3008, 1692)
    ready_session(tools, backend)
    text = text_of(act(tools))
    assert "frame: 2576x1449 pixels showing 3008x1692 at (0, 0)" in text
    act(tools, actions=[{"id": "s1", "tool": "click", "x": 1288, "y": 724}])
    assert wait_until(lambda: backend.mouse.calls == ["click:left 1 at (1504, 845)"])


def test_a_pixel_outside_the_last_frame_is_refused_and_changes_nothing(tools, backend):
    session = ready_session(tools, backend)
    actions = [{"id": "s1", "tool": "type", "text": "x"}, {"id": "s2", "tool": "click", "x": DISPLAY.w, "y": 1}]
    with pytest.raises(ValueError, match="1512x982"):
        act(tools, actions=actions)
    assert "type:x" not in session.calls


def test_a_queued_raw_action_shows_its_screen_point(tools, backend):
    session = ready_session(tools, backend)
    session.block_play = True
    actions = [
        {"id": "s1", "tool": "pointer", "instruction": "Drag it"},
        {"id": "s2", "tool": "click", "x": 100, "y": 50, "button": "right"},
    ]
    assert "queued: s2 click right at screen point (100, 50)" in text_of(act(tools, actions=actions))
    act(tools, stop=True)


def test_a_failed_action_holds_until_an_act_with_a_change(tools, backend):
    session = ready_session(tools, backend)
    session.pointer_error = RuntimeError("no answer")
    actions = [{"id": "s1", "tool": "pointer", "instruction": "Click"}, {"id": "s2", "tool": "type", "text": "later"}]
    act(tools, actions=actions)
    assert wait_until(lambda: "held: s1" in text_of(act(tools)))
    assert "The next act with actions or remove plays on from the head of the queue." in text_of(act(tools))
    assert "type:later" not in session.calls
    act(tools, remove=["s1"])
    assert wait_until(lambda: "type:later" in session.calls)


def test_stop_empties_the_queue_and_stops_the_playing_action(tools, backend):
    session = ready_session(tools, backend)
    session.block_play = True
    actions = [{"id": "s1", "tool": "pointer", "instruction": "Drag it"}, {"id": "s2", "tool": "type", "text": "b"}]
    act(tools, actions=actions)
    assert session.play_started.wait(5)
    act(tools, stop=True)
    assert wait_until(lambda: "playing: nothing" in text_of(act(tools)))
    assert "type:b" not in session.calls


def test_bad_arguments_are_refused(tools, backend):
    ready_session(tools, backend)
    with pytest.raises(ValueError, match="wait_s"):
        call(tools, "act", {"wait_s": 21})
    with pytest.raises(ValueError, match="id"):
        act(tools, actions=[{"tool": "type", "text": "x"}])
    with pytest.raises(ValueError, match="count"):
        act(tools, actions=[{"id": "s1", "tool": "click", "x": 1, "y": 1, "count": 4}])


def test_close_frees_and_a_later_act_opens_a_new_session(tools, backend, lock):
    act(tools)
    assert text_of(call(tools, "close")) == "session closed"
    assert lock.fd is None
    assert text_of(call(tools, "close")) == "no session was open"
    act(tools)
    assert len(backend.sessions) == 2


def test_close_counts_only_the_pointer_actions_that_played(tools, backend, closed_counts):
    session = ready_session(tools, backend)
    actions = [{"id": "s1", "tool": "pointer", "instruction": "Click Save"}, {"id": "s2", "tool": "type", "text": "hi"}]
    act(tools, actions=actions)
    assert wait_until(lambda: "type:hi" in session.calls)
    session.pointer_error = RuntimeError("no answer")
    act(tools, actions=[{"id": "s3", "tool": "pointer", "instruction": "Click Open"}])
    assert wait_until(lambda: "pointer:Click Open" in session.calls)
    call(tools, "close")
    call(tools, "close")
    assert closed_counts == [1]


def test_an_ended_session_is_refused_until_close(tools, backend, lock):
    act(tools)
    backend.sessions[0].set_state(SessionState(Phase.FAILED, "idle time passed"))
    assert wait_until(lambda: lock.fd is None)
    with pytest.raises(Refused, match="idle time passed.*Call close, then act"):
        act(tools)
    assert text_of(call(tools, "close")) == "session closed (session failed: idle time passed)"
    act(tools)
    assert len(backend.sessions) == 2


def test_a_refused_key_fails_act_and_close_still_frees(tools, key, lock):
    act(tools)
    key.mark_refused()
    with pytest.raises(KeyRefusedError, match="Call setup"):
        act(tools)
    assert text_of(call(tools, "close")) == "session closed"
    assert lock.fd is None


def test_every_act_keeps_the_session_alive_and_close_does_not(tools, backend):
    act(tools)
    session = backend.sessions[0]
    before = session.calls.count("keepalive")
    act(tools)
    assert before + 1 == session.calls.count("keepalive")
    call(tools, "close")
    assert before + 1 == session.calls.count("keepalive")


def test_act_shows_the_area_it_watches_enlarged(tools, backend):
    session = ready_session(tools, backend)
    blocks = act(tools, watch={"x": 10, "y": 20, "w": 120, "h": 40})
    assert Rect(10, 20, 120, 40) == session.frame_views[-1]
    (image,) = images_of(blocks)
    assert 1280 == Image.open(io.BytesIO(base64.b64decode(image.data))).size[0]
    assert "frame: 1280x427 pixels showing 120x40 at (10, 20)" in text_of(blocks)
    act(tools, watch=7)
    assert NOTES.rect == session.frame_views[-1]


def test_a_pointer_spec_ends_on_the_release_unless_it_says_status():
    spec = {"id": "s1", "tool": "pointer", "instruction": "Click Save"}
    assert EndRule.RELEASE is PointerSpec(**spec).action(None).end
    assert EndRule.STATUS is PointerSpec(**spec, end="status").action(None).end
    with pytest.raises(ValueError, match="end"):
        PointerSpec(**spec, end="manual")


def test_every_key_name_the_texts_give_is_one_the_keyboard_takes():
    quoted = re.findall(r'\["([^\]]+)"\]', INSTRUCTIONS + SKILL.read_text())
    names = {name for group in quoted for name in re.split(r'",\s*"', group)}
    assert names
    for name in names | set(NAMED_KEYS):
        resolve_key(name)


INITIALIZE_WITHIN_S = 10.0
START_FAILS_WITHIN_S = 30.0
TOOLS = ["act", "close", "setup"]


async def initialize_with(env: dict[str, str], home: str):
    params = StdioServerParameters(command=sys.executable, args=["-m", "dexter_mcp"], env={**env, "HOME": home})
    async with stdio_client(params) as (read_stream, write_stream):
        async with ClientSession(read_stream, write_stream) as client:
            with anyio.fail_after(INITIALIZE_WITHIN_S):
                init = await client.initialize()
                tools = await client.list_tools()
    return init, tools


async def initialize_against(server_url: str, home: str):
    return await initialize_with({"DEXTER_API_KEY": "any-key", "DEXTER_SERVER_URL": server_url}, home)


def listening_address(scheme: str) -> tuple[socket.socket, str]:
    silent = socket.socket()
    silent.bind(("127.0.0.1", 0))
    silent.listen()
    silent.setblocking(False)
    return silent, f"{scheme}://127.0.0.1:{silent.getsockname()[1]}"


def start_without_initialize(env: dict[str, str], home) -> subprocess.CompletedProcess:
    full_env = {**env, "HOME": str(home), "PATH": os.environ["PATH"]}
    return subprocess.run(
        [sys.executable, "-m", "dexter_mcp"],
        env=full_env,
        capture_output=True,
        text=True,
        timeout=START_FAILS_WITHIN_S,
        check=False,
    )


@pytest.mark.parametrize("scheme", ["ws", "https"])
def test_iv8_initialize_answers_while_the_server_accepts_connections_and_never_replies(tmp_path, scheme):
    silent, server_url = listening_address(scheme)
    with silent:
        init, tools = anyio.run(initialize_against, server_url, str(tmp_path))
        with pytest.raises(BlockingIOError):
            silent.accept()
    assert ("dexter", version("dexter-mcp")) == (init.serverInfo.name, init.serverInfo.version)
    assert [tool.name for tool in tools.tools] == TOOLS


def test_a_bad_server_url_stops_the_start_with_the_reason(tmp_path):
    result = start_without_initialize({"DEXTER_SERVER_URL": "http://127.0.0.1:1"}, tmp_path)
    assert result.returncode != 0
    assert "ws://" in result.stderr


def test_without_a_server_url_or_a_saved_setup_the_mcp_starts_and_lists_the_tools(tmp_path):
    _, tools = anyio.run(initialize_with, {}, str(tmp_path))
    assert [tool.name for tool in tools.tools] == TOOLS
    assert not (tmp_path / "Library" / "Application Support" / "Dexter" / "server.json").exists()


async def setup_with(env: dict[str, str], home: str) -> str:
    params = StdioServerParameters(command=sys.executable, args=["-m", "dexter_mcp"], env={**env, "HOME": home})
    async with stdio_client(params) as (read_stream, write_stream):
        async with ClientSession(read_stream, write_stream) as client:
            with anyio.fail_after(INITIALIZE_WITHIN_S):
                await client.initialize()
                result = await client.call_tool("setup", {})
    return "\n".join(block.text for block in result.content if block.type == "text")


def broken_saved_setup(home) -> None:
    folder = home / "Library" / "Application Support" / "Dexter"
    folder.mkdir(parents=True)
    (folder / "server.json").write_text("not json")


def test_the_environment_wins_over_the_saved_setup(tmp_path):
    broken_saved_setup(tmp_path)
    text = anyio.run(setup_with, {"DEXTER_SERVER_URL": "ws://127.0.0.1:1/ws"}, str(tmp_path))
    assert "so setup is off" in text


@pytest.fixture(autouse=True)
def clean_env(monkeypatch):
    for name in ("DEXTER_SERVER_URL", "DEXTER_API_KEY", "DEXTER_DEBUG_FRAMES"):
        monkeypatch.delenv(name, raising=False)


@pytest.mark.parametrize(
    ("env", "url", "key"),
    [
        ({}, None, None),
        ({"DEXTER_SERVER_URL": ""}, None, None),
        (
            {"DEXTER_SERVER_URL": "ws://127.0.0.1:8765/ws", "DEXTER_API_KEY": "secret"},
            "ws://127.0.0.1:8765/ws",
            "secret",
        ),
        ({"DEXTER_SERVER_URL": "ws://127.0.0.1:8765/ws", "DEXTER_API_KEY": ""}, "ws://127.0.0.1:8765/ws", None),
    ],
)
def test_the_url_and_the_key_come_from_the_environment(monkeypatch, env, url, key):
    for name, value in env.items():
        monkeypatch.setenv(name, value)
    settings = Settings(_env_file=None)
    assert (settings.server_url, settings.api_key) == (url, key)


def test_a_capture_restart_is_news_and_the_pointer_action_it_broke_holds(tools, backend):
    session = ready_session(tools, backend)
    session.restart_capture(CaptureRestart("macOS ended the stream", 0.8, ended_by_system=True))
    assert "news: screen capture restarted after macOS ended it, in 0.8 s" in text_of(act(tools))
    session.pointer_error = ActionFailed("screen capture restarted after macOS ended it")
    texts = [text_of(act(tools, actions=[{"id": "s1", "tool": "pointer", "instruction": "Click Save"}]))]

    def held() -> bool:
        texts.append(text_of(act(tools)))
        return "held: s1" in texts[-1]

    assert wait_until(held)
    assert "failed: screen capture restarted after macOS ended it; the batch is held at s1" in "\n".join(texts)


def test_the_news_of_a_session_that_ended_between_acts_comes_with_the_refusal(tools, backend, lock):
    session = ready_session(tools, backend)
    session.set_state(SessionState(Phase.FAILED, "screen capture lost: Screen Recording is off"))
    assert wait_until(lambda: lock.fd is None)
    with pytest.raises(Refused) as refused:
        act(tools)
    assert "Call close, then act to start a new session\nnews: session failed: screen capture lost: Screen Recording is off" in str(refused.value)


def test_a_session_that_ended_shows_no_hold():
    report = Report(SessionState(Phase.FAILED, "screen capture lost: x"), (), None, None, ("s1",), "s1 failed", None)
    text = text_of(build_content(report))
    assert "held:" not in text
    live = Report(SessionState(Phase.READY), (), None, None, ("s1",), "s1 failed", None)
    assert "held: s1 failed" in text_of(build_content(live))

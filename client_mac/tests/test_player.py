import io

import pytest
import Quartz
from fakes import DISPLAY, NOTES, FakeBackend, FakeSession, FakeUserMouse, jpeg_of
from helpers import wait_until
from PIL import Image

from dexter_client.config import DRAG_STEPS, HAND_STOPPED_GAP_S, IMAGE_MAX_SIDE, SHOWN_SIDE, TOOK_CONTROL
from dexter_client.mouse import MacMouse
from dexter_client.player import (
    Action,
    Batch,
    Change,
    Click,
    FramePlace,
    Player,
    Pointer,
    Scroll,
    Step,
    Type,
    Wait,
    fits_image_limits,
    fitted,
    merge,
    news_line,
    shown_size,
)
from vla_client.screen import ScreenPoint
from vla_client.session import EndRule, Phase, PointerHow, SessionState
from vla_protocol import Rect

TAKEOVER_S = 1.0


@pytest.fixture
def session() -> FakeSession:
    opened = FakeSession()
    return opened


@pytest.fixture
def backend() -> FakeBackend:
    return FakeBackend()


@pytest.fixture
def player(session, backend):
    ended: list[SessionState] = []
    made = Player(session, backend.mouse, backend, ended.append, TAKEOVER_S)
    yield made, ended
    made.shutdown()


def steps(*actions: Action, start: int = 1) -> tuple[Step, ...]:
    return tuple(Step(f"s{start + index}", action) for index, action in enumerate(actions))


def add(made: Player, *actions: Action, start: int = 1) -> None:
    made.steer(Change(steps(*actions, start=start)))


def play_out(made: Player) -> None:
    assert wait_until(lambda: made.playing is None and not made.queue)


def typed(session: FakeSession) -> list[str]:
    return [call for call in session.calls if call.startswith("type:")]


def test_actions_play_in_order_once_the_session_is_ready(session, player):
    made, _ = player
    add(made, Type("a"), Pointer("Click Save"), Type("b"))
    assert "type:a" not in session.calls
    session.ready()
    assert wait_until(lambda: "type:b" in session.calls)
    assert ["type:a", "type:b"] == typed(session)


def test_stop_stops_the_pointer_and_drops_the_queue_before_the_change(session, player):
    session.ready()
    session.block_play = True
    made, _ = player
    add(made, Pointer("Drag it"), Type("b"))
    assert session.play_started.wait(5)
    made.steer(Change(steps(Type("c"), start=3)), stop=True)
    play_out(made)
    assert "type:c" in session.calls
    assert "type:b" not in session.calls
    assert any("stopped" in line for line in made.take_report().news)


def test_a_step_that_fails_after_a_stop_does_not_hold(session, player):
    session.ready()
    session.block_play = True
    session.stop_error = RuntimeError("stopped mid drag")
    made, _ = player
    add(made, Pointer("Drag it"))
    assert session.play_started.wait(5)
    made.steer(Change(), stop=True)
    play_out(made)
    assert made.held is None
    assert "s1 pointer instruction='Drag it': stopped, failed: stopped mid drag" in made.take_report().news


def test_session_news_is_reported_once(session, player):
    made, ended = player
    assert "session ready, model sm-a" == news_line(SessionState(Phase.READY, model="sm-a"))
    assert "session ready, model not named by this server" == news_line(SessionState(Phase.READY))
    session.ready()
    made.wait_news(0)
    made.take_report()
    session.set_state(SessionState(Phase.RECONNECTING, "attempt 1"))
    made.wait_news(2)
    assert made.take_report().news == ("session reconnecting: attempt 1",)
    session.set_state(SessionState(Phase.FAILED, "lost"))
    assert wait_until(lambda: len(ended) == 1)
    made.shutdown()
    assert len(ended) == 1


def test_a_failed_action_holds_until_a_change_and_plays_again_by_its_id(session, player):
    session.ready()
    session.pointer_error = RuntimeError("no answer for 10 s")
    made, _ = player
    add(made, Type("a"), Pointer("Click"), Type("later"))
    assert wait_until(lambda: made.held is not None)
    report = made.take_report()
    assert any(line.endswith("failed: no answer for 10 s; the batch is held at s2") for line in report.news)
    made.steer(Change())
    assert made.held is not None
    session.pointer_error = None
    made.steer(Change((Step("s2", Pointer("Click")),)))
    assert wait_until(lambda: "type:later" in session.calls)
    assert 2 == session.calls.count("pointer:Click")


def test_a_removed_failed_action_lets_the_rest_play(session, player):
    session.ready()
    session.pointer_error = RuntimeError("no answer")
    made, _ = player
    add(made, Pointer("Click"), Type("later"))
    assert wait_until(lambda: made.held is not None)
    made.steer(Change(remove=("s1",)))
    assert wait_until(lambda: "type:later" in session.calls)
    assert 1 == session.calls.count("pointer:Click")


def test_a_change_to_an_ended_action_is_refused_with_the_new_id_hint(session, player):
    session.ready()
    made, _ = player
    add(made, Type("a"))
    play_out(made)
    made.take_report()
    made.steer(Change((Step("s1", Type("again")), Step("s4", Type("c"))), remove=("s1",)))
    play_out(made)
    news = made.take_report().news
    assert "refused: remove s1: it already ended" in news
    assert "refused: set s1: it already ended. Give it a new id to play it again" in news
    assert "type:c" in session.calls
    assert "type:again" not in session.calls


def test_raw_actions_play_in_the_batch_at_screen_points(session, player, backend):
    session.ready()
    made, _ = player
    add(made, Click(ScreenPoint(10, 20), "right", 2), Type("x"), Scroll(ScreenPoint(30, 40), -3))
    play_out(made)
    assert ["click:right 2 at (10, 20)"] == backend.mouse.calls
    assert ["type:x", "scroll:-3 at (30, 40)"] == [c for c in session.calls if c.startswith(("type:", "scroll:"))]
    assert "s1 click right 2 times at screen point (10, 20): clicked" in made.take_report().news


def test_the_report_shows_the_watch_and_keeps_the_place_of_its_frame(session, player):
    session.ready()
    made, _ = player
    report = made.take_report(7)
    assert NOTES.rect == session.frame_views[-1]
    assert report.frame_place == made.last_place()
    assert (SHOWN_SIDE, round(400 * SHOWN_SIDE / 600)) == Image.open(io.BytesIO(report.frame)).size
    assert made.take_report().frame_place == FramePlace(DISPLAY, DISPLAY.w, DISPLAY.h)
    report = made.take_report(9)
    assert report.frame_error.startswith("no frame of 9, so this is the main display: window 9 is not visible")
    assert "7: Notes" in report.frame_error


def test_a_frame_pixel_maps_to_its_screen_point():
    place = FramePlace(Rect(100, 50, 600, 400), 1280, 853)
    assert ScreenPoint(100, 50) == place.point(0, 0)
    assert ScreenPoint(400, 250) == place.point(640, 426)
    assert ScreenPoint(699, 449) == place.point(1279, 852)
    with pytest.raises(ValueError, match="1280x853 pixels"):
        place.point(1280, 10)


def test_frames_fit_the_image_limits():
    assert (SHOWN_SIDE, 512) == shown_size(100, 40)
    assert (DISPLAY.w, DISPLAY.h) == shown_size(DISPLAY.w, DISPLAY.h)
    wide = shown_size(3008, 1692)
    assert wide[0] <= IMAGE_MAX_SIDE
    assert fits_image_limits(*wide)
    assert not fits_image_limits(wide[0] + 28, wide[1] + 28)
    assert shown_size(1692, 3008) == wide[::-1]
    assert (2576, 1449) == Image.open(io.BytesIO(fitted(jpeg_of(3008, 1692)).jpeg)).size


def test_a_session_that_ends_before_ready_does_not_play_the_queue(session, player):
    made, ended = player
    add(made, Pointer("Click Save"), Type("a"))
    session.set_state(SessionState(Phase.FAILED, "no worker"))
    assert wait_until(lambda: bool(ended))
    report = made.take_report()
    assert report.queue == ()
    assert "queued steps did not play: s1, s2" in report.news
    assert not [call for call in session.calls if call.startswith(("pointer:", "type:"))]


def test_a_second_of_user_mouse_takes_control_and_a_short_wiggle_does_not(session, player):
    session.ready()
    session.block_play = True
    made, ended = player
    add(made, Pointer("Drag it"), Type("after"))
    assert session.play_started.wait(5)
    mouse = FakeUserMouse(made.user_mouse)
    mouse.move(100.0, TAKEOVER_S / 2)
    mouse.move(100.0 + TAKEOVER_S / 2 + HAND_STOPPED_GAP_S * 2, TAKEOVER_S / 2)
    assert not made.took_control
    mouse.move(200.0, TAKEOVER_S)
    assert wait_until(lambda: ended == [TOOK_CONTROL])
    assert TOOK_CONTROL.shown() in made.take_report().news
    assert "type:after" not in session.calls


def test_mouse_motion_counts_only_while_a_batch_is_playing(session, player):
    session.ready()
    made, ended = player
    mouse = FakeUserMouse(made.user_mouse)
    mouse.move(100.0, TAKEOVER_S * 2)
    add(made, Wait(10))
    assert wait_until(lambda: made.playing is not None)
    mouse.move(100.0, TAKEOVER_S * 0.4)
    assert not made.took_control
    mouse.move(100.4, TAKEOVER_S)
    assert wait_until(lambda: ended == [TOOK_CONTROL])


@pytest.mark.parametrize(
    ("end", "how"),
    [(EndRule.RELEASE, PointerHow.RELEASED), (EndRule.STATUS, PointerHow.COMPLETE)],
)
def test_a_pointer_uses_the_end_rule_it_was_given(session, player, end, how):
    session.ready()
    session.ends_with = how
    made, _ = player
    add(made, Pointer("Click the card", end=end))
    play_out(made)
    assert [end] == session.end_rules
    news = [line for line in made.take_report().news if " pointer " in line]
    assert how.value in news[0]


def step(step_id: str, text: str | None = None) -> Step:
    return Step(step_id, Type(text or step_id))


def ids(steps: list[Step]) -> list[str]:
    return [s.id for s in steps]


def test_new_ids_go_after_the_queue():
    queue, refused = merge(Batch((step("a"), step("b")), None, ()), Change((step("c"), step("d"))))
    assert ["a", "b", "c", "d"] == ids(queue)
    assert [] == refused


def test_a_queued_id_is_rewritten_in_place_and_new_ids_listed_with_it_follow_it():
    queue, _ = merge(Batch((step("a"), step("b"), step("c")), None, ()), Change((step("x"), step("b", "new b"))))
    assert ["a", "x", "b", "c"] == ids(queue)
    assert Type("new b") == queue[2].action


def recorded(fail_on: int | None = None) -> tuple[MacMouse, list]:
    events: list = []

    def post(event) -> None:
        if fail_on is not None and len(events) == fail_on:
            events.append(None)
            raise RuntimeError("post failed")
        events.append(event)

    return MacMouse(post, lambda seconds: None), events


def kind(event) -> int:
    return Quartz.CGEventGetType(event)


def click_state(event) -> int:
    return Quartz.CGEventGetIntegerValueField(event, Quartz.kCGMouseEventClickState)


def place(event) -> tuple[int, int]:
    location = Quartz.CGEventGetLocation(event)
    return round(location.x), round(location.y)


def test_a_double_click_counts_its_clicks_so_macos_sees_a_double_click():
    mouse, events = recorded()
    mouse.click(ScreenPoint(40, 50), "left", 2)
    down, up = Quartz.kCGEventLeftMouseDown, Quartz.kCGEventLeftMouseUp
    assert [Quartz.kCGEventMouseMoved, down, up, down, up] == [kind(e) for e in events]
    assert [1, 1, 2, 2] == [click_state(e) for e in events[1:]]
    assert {(40, 50)} == {place(e) for e in events}


def test_a_right_click_uses_the_right_button_events():
    mouse, events = recorded()
    mouse.click(ScreenPoint(1, 2), "right", 1)
    assert [Quartz.kCGEventRightMouseDown, Quartz.kCGEventRightMouseUp] == [kind(e) for e in events[1:]]


def test_a_click_count_out_of_range_posts_nothing():
    mouse, events = recorded()
    with pytest.raises(ValueError, match="between 1 and 3"):
        mouse.click(ScreenPoint(1, 2), "left", 4)
    assert events == []


def test_a_drag_holds_the_left_button_along_the_path_and_lets_go_at_the_end():
    mouse, events = recorded()
    mouse.drag(ScreenPoint(0, 0), ScreenPoint(100, 40))
    kinds = [kind(e) for e in events]
    assert [Quartz.kCGEventMouseMoved, Quartz.kCGEventLeftMouseDown] == kinds[:2]
    assert [Quartz.kCGEventLeftMouseDragged] * DRAG_STEPS == kinds[2:-1]
    assert Quartz.kCGEventLeftMouseUp == kinds[-1]
    assert (100, 40) == place(events[-1])
    assert (100, 40) == place(events[-2])


def test_a_drag_lets_go_of_the_button_when_a_move_fails():
    mouse, events = recorded(fail_on=3)
    with pytest.raises(RuntimeError, match="post failed"):
        mouse.drag(ScreenPoint(0, 0), ScreenPoint(100, 40))
    assert Quartz.kCGEventLeftMouseUp == kind(events[-1])
    assert place(events[2]) == place(events[-1])


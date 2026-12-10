import json
import os
import time

import anyio
import httpx
import pytest
from fake_permissions import FakeMacPermissions
from fakes import FakeBackend
from helpers import text_of, wait_until
from mcp.shared.memory import create_connected_server_and_client_session
from memory_keyring import memory_keyring

from dexter_client.config import DEFAULT_OWN_URL, HOSTED_URL, LOG_RETENTION_S, SETUP_FILE, USAGE_FILE, WAITLIST_URL
from dexter_client.permissions import Permission
from dexter_client.setup import SavedSetup, ServerAddress, Usage
from dexter_mcp.config import HAVE_KEY_CHOICE, NO_THANKS_CHOICE, OWN_CHOICE, WAITLIST_OFFER_AFTER_POINTERS
from dexter_mcp.server import THIS_MAC_DONE, App, build_server, delete_old_files, delete_older_than
from dexter_mcp.setup import CANCELLED, HOSTED_CHOICE, JOIN_CHOICE, THIS_MAC_CHOICE, WaitlistError, join_waitlist
from mcp import types
from vla_client.session import KeyRefused, Phase, ProbeOutcome, ProbeResult, SessionState

__all__ = ["memory_keyring"]
OTHER_URL = "ws://gpu.example.org:8765/ws"
CANCEL = "cancel"
FOUND = ProbeResult(ProbeOutcome.FOUND, "a Dexter-1 server answers")
KEY_NEEDED = ProbeResult(ProbeOutcome.KEY_REFUSED, "a Dexter-1 server answers and refuses the key")
NOTHING = ProbeResult(ProbeOutcome.NONE, "nothing answers there: refused")


class Servers:
    def __init__(self, answers: dict[tuple[str, str | None], ProbeResult]) -> None:
        self.answers = answers
        self.probed: list[tuple[str, str | None]] = []

    def probe(self, url: str, key: str | None) -> ProbeResult:
        self.probed.append((url, key))
        return self.answers.get((url, key), NOTHING)


class HostedApi:
    def __init__(self, good_key: str = "good") -> None:
        self.good_key = good_key
        self.checked: list[str] = []

    def check(self, key: str) -> None:
        self.checked.append(key)
        if key != self.good_key:
            raise KeyRefused("wrong key", 401)


class Waitlist:
    def __init__(self, errors: list[str] | None = None) -> None:
        self.errors = list(errors or [])
        self.sent: list[tuple[str, str, str]] = []

    def join(self, name: str, work_email: str, use_case: str) -> None:
        if self.errors:
            raise WaitlistError(self.errors.pop(0))
        self.sent.append((name, work_email, use_case))


HAVE_KEY = {"access": HAVE_KEY_CHOICE}
NO_KEY = {"access": JOIN_CHOICE}
JOIN = {"waitlist": JOIN_CHOICE}
NO_THANKS = {"waitlist": NO_THANKS_CHOICE}
PERSON = {"name": " Ada ", "work_email": " ada@example.com ", "use_case": " Test it "}


LOCAL_START_S = 42.0


class FakeLocalServer:
    def __init__(self) -> None:
        self.made_count = 0
        self.ensured: list[float] = []
        self.closed = 0

    def made(self) -> "FakeLocalServer":
        self.made_count += 1
        return self

    def ensure_running(self, within_s: float, on_wait) -> None:
        self.ensured.append(within_s)

    def close(self) -> None:
        self.closed += 1


class User:
    def __init__(self, answers: list) -> None:
        self.answers = list(answers)
        self.messages: list[str] = []
        self.schemas: list[dict] = []

    async def answer(self, context, params: types.ElicitRequestParams) -> types.ElicitResult:
        self.messages.append(params.message)
        self.schemas.append(params.requestedSchema)
        answer = self.answers.pop(0)
        if answer == CANCEL:
            return types.ElicitResult(action="cancel")
        return types.ElicitResult(action="accept", content=answer)


class Built:
    def __init__(
        self,
        tmp_path,
        servers: Servers,
        hosted: HostedApi,
        address: ServerAddress | None = None,
        env_fixed=False,
        waitlist: Waitlist | None = None,
        local: "FakeLocalServer | None" = None,
        runs_here=False,
    ):
        self.waitlist = waitlist or Waitlist()
        self.addresses: list[ServerAddress] = []
        self.backends: list[FakeBackend] = []
        self.saved = SavedSetup(tmp_path / "support")
        self.app = App(
            self.make_backend,
            tmp_path / "support",
            tmp_path / "logs",
            address,
            saved=None if env_fixed else self.saved,
            permissions=FakeMacPermissions(),
            probe=servers.probe,
            check_key=hosted.check,
            join=self.waitlist.join,
            make_local=None if local is None else local.made,
            local_start_s=LOCAL_START_S,
            runs_here=runs_here,
        )

    def make_backend(self, address: ServerAddress, key) -> FakeBackend:
        self.addresses.append(address)
        self.backends.append(FakeBackend())
        return self.backends[-1]

    def ready(self) -> None:
        self.backends[-1].sessions[-1].ready()

    def call(self, user: User | None, *calls) -> list[types.CallToolResult]:
        async def run():
            callback = None if user is None else user.answer
            async with create_connected_server_and_client_session(
                build_server(self.app), elicitation_callback=callback
            ) as client:
                results = []
                for step in calls:
                    if callable(step):
                        step()
                    else:
                        results.append(await client.call_tool(*step))
                return results

        return anyio.run(run)


def server_file(tmp_path) -> dict:
    return json.loads((tmp_path / "support" / SETUP_FILE).read_text())


def test_hosted_asks_only_for_the_key_and_uses_the_hosted_url(tmp_path, memory_keyring):
    hosted = HostedApi()
    built = Built(tmp_path, Servers({}), hosted)
    user = User([{"server": HOSTED_CHOICE}, HAVE_KEY, {"key": " good "}])
    (result,) = built.call(user, ("act", {"wait_s": 0}))
    assert not result.isError, text_of(result.content)
    assert "Dexter-1 is set up with the Steelman hosted API." in text_of(result.content)
    assert "session opening" in text_of(result.content)
    assert hosted.checked == ["good"]
    assert server_file(tmp_path) == {"url": HOSTED_URL}
    assert list(memory_keyring.items.values()) == ["good"]
    assert built.addresses == [ServerAddress(HOSTED_URL, "good")]


def test_a_refused_hosted_key_is_asked_again_with_the_reason(tmp_path, memory_keyring):
    hosted = HostedApi()
    built = Built(tmp_path, Servers({}), hosted)
    user = User([{"server": HOSTED_CHOICE}, HAVE_KEY, {"key": "bad"}, {"key": ""}, {"key": "good"}])
    (result,) = built.call(user, ("setup", {}))
    assert text_of(result.content) == "Dexter-1 is set up with the Steelman hosted API."
    assert hosted.checked == ["bad", "good"]
    assert user.messages[3].startswith("The Steelman API refused this key.")
    assert user.messages[4].startswith("The key is empty.")


def test_a_server_found_at_the_default_url_is_offered_and_taken(tmp_path, memory_keyring):
    servers = Servers({(DEFAULT_OWN_URL, None): FOUND})
    built = Built(tmp_path, servers, HostedApi())
    user = User([{"server": OWN_CHOICE}, {"connect": True}])
    (result,) = built.call(user, ("setup", {}))
    assert text_of(result.content) == f"Dexter-1 is set up with your own server at {DEFAULT_OWN_URL}."
    assert DEFAULT_OWN_URL in user.messages[1]
    assert server_file(tmp_path) == {"url": DEFAULT_OWN_URL}
    assert memory_keyring.items == {}




def test_nothing_at_the_default_url_goes_to_the_url_form_with_the_reason(tmp_path, memory_keyring):
    servers = Servers({(OTHER_URL, None): FOUND})
    built = Built(tmp_path, servers, HostedApi())
    user = User(
        [
            {"server": OWN_CHOICE},
            {"url": HOSTED_URL},
            {"url": "ws://nothing.example.org/ws"},
            {"url": OTHER_URL},
        ]
    )
    (result,) = built.call(user, ("setup", {}))
    assert text_of(result.content) == f"Dexter-1 is set up with your own server at {OTHER_URL}."
    assert user.messages[1].startswith(f"No Dexter-1 server answers at {DEFAULT_OWN_URL}")
    assert "does not start with ws:// or wss://" in user.messages[2]
    assert user.messages[3].startswith("No Dexter-1 server answers at ws://nothing.example.org/ws")
    assert servers.probed == [
        (DEFAULT_OWN_URL, None),
        ("ws://nothing.example.org/ws", None),
        (OTHER_URL, None),
    ]




def test_a_cancel_saves_nothing_and_keeps_the_old_setup(tmp_path, memory_keyring):
    old = ServerAddress(OTHER_URL, None)
    built = Built(tmp_path, Servers({}), HostedApi(), address=old)
    user = User([{"server": HOSTED_CHOICE}, HAVE_KEY, CANCEL])
    (result,) = built.call(user, ("setup", {}))
    assert result.isError
    assert text_of(result.content) == CANCELLED
    assert not (tmp_path / "support" / SETUP_FILE).exists()
    assert memory_keyring.items == {}
    assert built.addresses == [old]








def test_a_client_without_forms_is_told_to_set_the_environment(tmp_path, memory_keyring):
    built = Built(tmp_path, Servers({}), HostedApi())
    (result,) = built.call(None, ("act", {"wait_s": 0}))
    assert result.isError
    assert "DEXTER_SERVER_URL" in text_of(result.content)






def test_two_first_calls_at_once_run_one_setup(tmp_path, memory_keyring):
    built = Built(tmp_path, Servers({(DEFAULT_OWN_URL, None): FOUND}), HostedApi())
    user = User([{"server": OWN_CHOICE}, {"connect": True}])
    results: dict[str, types.CallToolResult] = {}

    async def run():
        async with create_connected_server_and_client_session(
            build_server(built.app), elicitation_callback=user.answer
        ) as client:

            async def one(label: str) -> None:
                results[label] = await client.call_tool("act", {"wait_s": 0})

            async with anyio.create_task_group() as tasks:
                tasks.start_soon(one, "first")
                tasks.start_soon(one, "second")

    anyio.run(run)
    assert len(user.messages) == 2
    assert built.addresses == [ServerAddress(DEFAULT_OWN_URL, None)]
    assert not results["first"].isError
    assert not results["second"].isError
    setup_texts = [name for name, result in results.items() if "Dexter-1 is set up" in text_of(result.content)]
    assert len(setup_texts) == 1


def test_setup_asks_where_the_model_runs_first_and_sends_nothing_to_the_waitlist(tmp_path, memory_keyring):
    waitlist = Waitlist()
    built = Built(tmp_path, Servers({(DEFAULT_OWN_URL, None): FOUND}), HostedApi(), waitlist=waitlist)
    user = User([{"server": OWN_CHOICE}, {"connect": True}])
    (result,) = built.call(user, ("setup", {}))
    assert user.messages[0] == (
        "Set up Dexter-1. Where does the Dexter-1 model run? Pick 'My own server' or 'Steelman hosted API, Dexter-1 4B'."
    )
    assert user.schemas[0]["properties"]["server"]["default"] == OWN_CHOICE
    assert waitlist.sent == []
    assert text_of(result.content) == f"Dexter-1 is set up with your own server at {DEFAULT_OWN_URL}."
    assert not (tmp_path / "support" / USAGE_FILE).exists()


def test_hosted_with_no_key_joins_the_waitlist_and_asks_where_the_model_runs_again(tmp_path, memory_keyring):
    waitlist = Waitlist(errors=["Try later."])
    built = Built(tmp_path, Servers({(DEFAULT_OWN_URL, None): FOUND}), HostedApi(), waitlist=waitlist)
    user = User([{"server": HOSTED_CHOICE}, NO_KEY, PERSON, PERSON, {"server": OWN_CHOICE}, {"connect": True}])
    (result,) = built.call(user, ("setup", {}))
    assert waitlist.sent == [("Ada", "ada@example.com", "Test it")]
    assert user.messages[1].endswith("Do you have a key? Pick 'I have a key' or 'Join the waitlist'.")
    assert user.schemas[1]["properties"]["access"]["default"] == HAVE_KEY_CHOICE
    assert user.messages[2].startswith("Tell us who you are.")
    assert user.messages[3].startswith("Try later.")
    assert user.messages[4].startswith("Request sent. We will reply to ada@example.com. Until then, pick another server.")
    assert "Where does the Dexter-1 model run?" in user.messages[4]
    assert text_of(result.content).startswith(f"Dexter-1 is set up with your own server at {DEFAULT_OWN_URL}.")
    assert "We will reply to ada@example.com." in text_of(result.content)
    assert Usage(tmp_path / "support").waitlist_settled()


def test_a_cancel_after_joining_in_setup_still_settles_the_waitlist(tmp_path, memory_keyring):
    built = Built(tmp_path, Servers({}), HostedApi())
    user = User([{"server": HOSTED_CHOICE}, NO_KEY, PERSON, CANCEL])
    (result,) = built.call(user, ("setup", {}))
    assert text_of(result.content) == CANCELLED
    assert Usage(tmp_path / "support").waitlist_settled()


def pointer(step_id: str) -> tuple[str, dict]:
    return ("act", {"wait_s": 5, "actions": [{"id": step_id, "tool": "pointer", "instruction": "Click Save"}]})


def played_session(built: "Built", *step_ids: str) -> list:
    return [("act", {"wait_s": 0}), built.ready, *(pointer(step_id) for step_id in step_ids), ("close", {})]


def own_server(tmp_path, waitlist: Waitlist | None = None) -> "Built":
    return Built(tmp_path, Servers({}), HostedApi(), address=ServerAddress(OTHER_URL, None), waitlist=waitlist)


def test_closes_add_up_the_pointer_actions_and_ask_nothing_below_the_threshold(tmp_path):
    built = own_server(tmp_path)
    user = User([])
    built.call(user, *played_session(built, "a1", "a2"), *played_session(built, "b1"))
    assert Usage(tmp_path / "support").pointers_played() == 3
    assert user.messages == []


def test_the_first_close_at_the_threshold_offers_the_waitlist_and_joining_sends_it(tmp_path):
    Usage(tmp_path / "support").add_pointers(WAITLIST_OFFER_AFTER_POINTERS - 1)
    waitlist = Waitlist()
    built = own_server(tmp_path, waitlist)
    user = User([JOIN, PERSON])
    *_, closed = built.call(user, *played_session(built, "a1"))
    assert user.messages[0] == (
        "You have tried Dexter-1. Steelman runs a waitlist for the bigger Dexter-1 4B API. Join it? "
        "Pick 'Join the waitlist' or 'No thanks'."
    )
    assert user.schemas[0]["properties"]["waitlist"]["default"] == JOIN_CHOICE
    assert waitlist.sent == [("Ada", "ada@example.com", "Test it")]
    assert text_of(closed.content) == (
        "session closed\nThe user joined the waitlist for the Dexter-1 4B API. We will reply to ada@example.com."
    )
    assert Usage(tmp_path / "support").waitlist_settled()


def test_no_thanks_settles_the_offer_and_later_closes_ask_nothing(tmp_path):
    Usage(tmp_path / "support").add_pointers(WAITLIST_OFFER_AFTER_POINTERS)
    waitlist = Waitlist()
    built = own_server(tmp_path, waitlist)
    user = User([NO_THANKS])
    first, second = built.call(user, ("act", {"wait_s": 0}), ("close", {}), ("act", {"wait_s": 0}), ("close", {}))[1::2]
    assert text_of(first.content) == "session closed"
    assert text_of(second.content) == "session closed"
    assert len(user.messages) == 1
    assert waitlist.sent == []


def test_a_closed_offer_form_still_closes_and_asks_at_the_next_close(tmp_path):
    Usage(tmp_path / "support").add_pointers(WAITLIST_OFFER_AFTER_POINTERS)
    built = own_server(tmp_path)
    user = User([CANCEL, NO_THANKS])
    first, second = built.call(user, ("act", {"wait_s": 0}), ("close", {}), ("act", {"wait_s": 0}), ("close", {}))[1::2]
    assert not first.isError
    assert text_of(first.content) == "session closed"
    assert len(user.messages) == 2
    assert Usage(tmp_path / "support").waitlist_settled()


def test_a_hosted_setup_or_a_client_without_forms_never_gets_the_offer(tmp_path):
    Usage(tmp_path / "support").add_pointers(WAITLIST_OFFER_AFTER_POINTERS)
    hosted = Built(tmp_path, Servers({}), HostedApi(), address=ServerAddress(HOSTED_URL, "good"))
    user = User([])
    _, closed = hosted.call(user, ("act", {"wait_s": 0}), ("close", {}))
    assert text_of(closed.content) == "session closed"
    _, closed = own_server(tmp_path).call(None, ("act", {"wait_s": 0}), ("close", {}))
    assert text_of(closed.content) == "session closed"
    assert user.messages == []
    assert not Usage(tmp_path / "support").waitlist_settled()


def test_a_close_with_no_session_or_after_the_session_ended_asks_nothing(tmp_path):
    Usage(tmp_path / "support").add_pointers(WAITLIST_OFFER_AFTER_POINTERS)
    built = own_server(tmp_path)
    user = User([])

    def end_session() -> None:
        built.backends[-1].sessions[-1].set_state(SessionState(Phase.FAILED, "idle time passed"))
        assert wait_until(lambda: built.app.host.ended_state() is not None)

    nothing, _, _, ended = built.call(
        user, ("close", {}), ("act", {"wait_s": 0}), built.ready, pointer("a1"), end_session, ("close", {})
    )
    assert text_of(nothing.content) == "no session was open"
    assert text_of(ended.content).startswith("session closed")
    assert user.messages == []
    assert Usage(tmp_path / "support").pointers_played() == WAITLIST_OFFER_AFTER_POINTERS + 1


def test_a_session_still_held_at_a_new_setup_keeps_its_pointer_count(tmp_path, memory_keyring):
    built = own_server(tmp_path)
    user = User([{"server": OWN_CHOICE}, {"url": OTHER_URL}])
    built.call(user, ("act", {"wait_s": 0}), built.ready, pointer("a1"), ("setup", {}))
    assert Usage(tmp_path / "support").pointers_played() == 1


def test_a_broken_usage_file_fails_loud(tmp_path):
    (tmp_path / USAGE_FILE).write_text(json.dumps({"pointers_played": "many", "waitlist_settled": False}))
    with pytest.raises(ValueError, match="usage file .* is broken"):
        Usage(tmp_path).pointers_played()


def test_this_mac_is_saved_and_the_first_act_starts_the_local_server(tmp_path, memory_keyring):
    local = FakeLocalServer()
    built = Built(tmp_path, Servers({}), HostedApi(), local=local)
    user = User([{"server": THIS_MAC_CHOICE}])
    setup, opened = built.call(user, ("setup", {}), ("act", {"wait_s": 0}))
    assert text_of(setup.content) == THIS_MAC_DONE
    assert user.schemas[0]["properties"]["server"]["enum"] == [THIS_MAC_CHOICE, OWN_CHOICE, HOSTED_CHOICE]
    assert user.schemas[0]["properties"]["server"]["default"] == THIS_MAC_CHOICE
    assert not opened.isError, text_of(opened.content)
    assert server_file(tmp_path) == {"url": DEFAULT_OWN_URL, "runs_here": True}
    assert built.addresses == [ServerAddress(DEFAULT_OWN_URL, None)]
    assert local.ensured == [LOCAL_START_S]

SCREEN = Permission.SCREEN_RECORDING
ACCESS = Permission.ACCESSIBILITY
ADDRESS = ServerAddress("ws://127.0.0.1:8765/ws", None)
CANCEL = "cancel"


class PermissionUser:
    def __init__(self, permissions: FakeMacPermissions, answers: list) -> None:
        self.permissions = permissions
        self.answers = list(answers)
        self.messages: list[str] = []

    async def answer(self, context, params: types.ElicitRequestParams) -> types.ElicitResult:
        self.messages.append(params.message)
        answer = self.answers.pop(0)
        if answer == CANCEL:
            return types.ElicitResult(action="cancel")
        switched, flipped = answer
        if flipped is not None:
            self.permissions.switch_on(flipped)
        return types.ElicitResult(action="accept", content={"switched_on": switched})


def open_with(tmp_path, permissions: FakeMacPermissions, user: PermissionUser | None) -> types.CallToolResult:
    app = App(
        lambda address, key: FakeBackend(),
        tmp_path / "support",
        tmp_path / "logs",
        ADDRESS,
        saved=SavedSetup(tmp_path / "support"),
        permissions=permissions,
        find_app=lambda: "Terminal",
    )

    async def run():
        async with create_connected_server_and_client_session(
            build_server(app),
            elicitation_callback=None if user is None else user.answer,
        ) as client:
            result = await client.call_tool("act", {"wait_s": 0})
            await client.call_tool("close", {})
            return result

    return anyio.run(run)


def test_both_on_asks_nothing_and_opens(tmp_path):
    permissions = FakeMacPermissions()
    user = PermissionUser(permissions, [])
    result = open_with(tmp_path, permissions, user)
    assert not result.isError, text_of(result.content)
    assert user.messages == []
    assert permissions.calls == ["probe"]


def test_both_off_walks_through_screen_recording_then_accessibility_and_opens(tmp_path):
    permissions = FakeMacPermissions({SCREEN, ACCESS})
    user = PermissionUser(permissions, [(True, SCREEN), (True, ACCESS)])
    result = open_with(tmp_path, permissions, user)
    assert not result.isError, text_of(result.content)
    assert "session" in text_of(result.content)
    assert permissions.calls == [
        "probe",
        "request SCREEN_RECORDING",
        "open SCREEN_RECORDING",
        "probe",
        "request ACCESSIBILITY",
        "open ACCESSIBILITY",
        "probe",
    ]
    assert user.messages[0].startswith("Dexter-1 needs Screen Recording for the app Terminal.")
    assert "choose Later. Dexter-1 needs no restart." in user.messages[0]
    assert user.messages[1].startswith("Dexter-1 needs Accessibility for the app Terminal.")
    assert "Quit & Reopen" not in user.messages[1]


def test_no_fails_with_every_permission_still_to_switch_on(tmp_path):
    permissions = FakeMacPermissions({SCREEN, ACCESS})
    user = PermissionUser(permissions, [(False, None)])
    result = open_with(tmp_path, permissions, user)
    assert result.isError
    assert text_of(result.content).startswith("Screen Recording and Accessibility are off for the app Terminal.")


def test_a_client_without_forms_hears_every_missing_permission_at_once(tmp_path):
    permissions = FakeMacPermissions({SCREEN, ACCESS})
    result = open_with(tmp_path, permissions, None)
    assert result.isError
    text = text_of(result.content)
    assert text.startswith("Screen Recording and Accessibility are off for the app Terminal.")
    assert "restart" not in text.replace("needs no restart", "")
    assert permissions.calls == [
        "probe",
        "request SCREEN_RECORDING",
        "request ACCESSIBILITY",
        "open SCREEN_RECORDING",
    ]


def test_a_request_posts_the_three_fields_as_json():
    seen: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        return httpx.Response(200, json={"message": "ok"})

    join_waitlist("Ada", "ada@example.com", "Test it", httpx.MockTransport(handler))
    (request,) = seen
    assert str(request.url) == WAITLIST_URL
    assert json.loads(request.content) == {
        "name": "Ada",
        "work_email": "ada@example.com",
        "use_case": "Test it",
    }


@pytest.mark.parametrize("status", [400, 429, 502, 503])
def test_an_error_answer_raises_with_the_server_text(status):
    transport = httpx.MockTransport(lambda request: httpx.Response(status, json={"error": "Try later."}))
    with pytest.raises(WaitlistError, match="Try later."):
        join_waitlist("Ada", "ada@example.com", "Test it", transport)


def test_an_answer_without_an_error_field_raises_with_the_status():
    transport = httpx.MockTransport(lambda request: httpx.Response(500, text="boom"))
    with pytest.raises(WaitlistError, match="500"):
        join_waitlist("Ada", "ada@example.com", "Test it", transport)


def test_a_network_error_raises_a_plain_message():
    def refuse(request: httpx.Request) -> httpx.Response:
        raise httpx.ConnectError("down")

    with pytest.raises(WaitlistError, match="did not answer"):
        join_waitlist("Ada", "ada@example.com", "Test it", httpx.MockTransport(refuse))


def age(path, seconds: float) -> None:
    old = time.time() - seconds
    os.utime(path, (old, old))


def test_old_files_and_folders_are_deleted_by_age(tmp_path):
    old_file, new_file = tmp_path / "old.log", tmp_path / "new.log"
    old_dir = tmp_path / "old-dir"
    old_dir.mkdir()
    (old_dir / "inner.log").write_text("x")
    old_file.write_text("x")
    new_file.write_text("x")
    for path in (old_file, old_dir / "inner.log", old_dir):
        age(path, 1000)
    gone = delete_older_than(tmp_path, 500, time.time())
    assert sorted([old_dir, old_file]) == sorted(gone)
    assert [new_file] == list(tmp_path.iterdir())


def test_logs_older_than_the_retention_are_deleted_and_newer_ones_kept(tmp_path):
    old_log, new_log = tmp_path / "old.log", tmp_path / "new.log"
    for path in (old_log, new_log):
        path.write_text("x")
    age(old_log, LOG_RETENTION_S + 60)
    age(new_log, LOG_RETENTION_S - 60)
    assert [old_log] == delete_old_files(tmp_path)
    assert [new_log] == list(tmp_path.iterdir())


def test_the_retention_is_seven_days():
    assert LOG_RETENTION_S == 7 * 24 * 3600

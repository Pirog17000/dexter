from collections.abc import Awaitable, Callable
from typing import Protocol

import anyio
import httpx

from dexter_client.config import (
    DEFAULT_OWN_URL,
    HOSTED_URL,
    NO_RESTART_TEXT,
    SELF_HOSTED_SCHEMES,
    WAITLIST_TIMEOUT_S,
    WAITLIST_URL,
)
from dexter_client.permissions import (
    Permission,
    PermissionMissing,
    app_target,
    refusal_text,
)
from dexter_client.setup import ServerAddress
from dexter_mcp.config import (
    CANCELLED,
    CHOICE_TEXT,
    CONNECT_FORM,
    EMPTY_FIELD,
    EMPTY_KEY,
    HOSTED_ACCESS_FORM,
    HOSTED_ACCESS_TEXT,
    HOSTED_CHOICE,
    HOSTED_KEY_TEXT,
    JOIN_CHOICE,
    KEY_FORM,
    OWN_CHOICE,
    SWITCHED_FORM,
    THIS_MAC_CHOICE,
    URL_FORM,
    URL_TEXT,
    WAITLIST_FORM,
    WAITLIST_OFFER_FORM,
    WAITLIST_OFFER_TEXT,
    WAITLIST_TEXT,
)
from vla_client.session import HostedApi, KeyRefused, ProbeOutcome, ProbeResult

Ask = Callable[[str, dict], Awaitable[dict]]


class FormClosed(Exception):
    pass


def with_note(note: str | None, text: str) -> str:
    return text if note is None else f"{note}\n\n{text}"


class AppPermissions(Protocol):
    def missing(self) -> list[Permission]: ...

    def request(self, permission: Permission) -> None: ...

    def open_pane(self, permission: Permission) -> None: ...

    def require_trusted_here(self) -> None: ...


def switch_text(permission: Permission, app: str | None) -> str:
    target = app_target(app)
    text = (
        f"Dexter-1 needs {permission.value} for {target}. I opened System Settings at {permission.value}. "
        f"Switch it on for {target}, then press Done here."
    )
    if permission is Permission.SCREEN_RECORDING:
        text += f" {NO_RESTART_TEXT}"
    return text


class PermissionGuide:
    def __init__(self, permissions: AppPermissions, find_app: Callable[[], str | None]) -> None:
        self.permissions = permissions
        self.find_app = find_app

    async def run(self, ask: Ask | None) -> None:
        missing = await anyio.to_thread.run_sync(self.permissions.missing)
        if not missing:
            return
        app = await anyio.to_thread.run_sync(self.find_app)
        if ask is None:
            for permission in missing:
                self.permissions.request(permission)
            await anyio.to_thread.run_sync(self.permissions.open_pane, missing[0])
            raise PermissionMissing(refusal_text(missing, app))
        for index, permission in enumerate(missing):
            self.permissions.request(permission)
            await anyio.to_thread.run_sync(self.permissions.open_pane, permission)
            await self.wait_for(permission, app, ask, missing[index:])

    async def wait_for(self, permission: Permission, app: str | None, ask: Ask, remaining: list[Permission]) -> None:
        note = None
        while True:
            try:
                answer = await ask(with_note(note, switch_text(permission, app)), SWITCHED_FORM)
            except FormClosed as error:
                raise PermissionMissing(refusal_text(remaining, app)) from error
            if not answer["switched_on"]:
                raise PermissionMissing(refusal_text(remaining, app))
            if permission not in await anyio.to_thread.run_sync(self.permissions.missing):
                return
            note = f"{permission.value} is still off for {app_target(app)}."


class WaitlistError(Exception):
    pass


def join_waitlist(name: str, work_email: str, use_case: str, transport: httpx.BaseTransport | None = None) -> None:
    payload = {"name": name, "work_email": work_email, "use_case": use_case}
    try:
        with httpx.Client(timeout=WAITLIST_TIMEOUT_S, transport=transport) as client:
            response = client.post(WAITLIST_URL, json=payload)
    except httpx.HTTPError as error:
        raise WaitlistError("The waitlist did not answer. Check your network and try again.") from error
    if response.is_success:
        return
    try:
        message = response.json()["error"]
    except (ValueError, KeyError, TypeError) as error:
        raise WaitlistError(f"The waitlist answered with status {response.status_code}.") from error
    raise WaitlistError(str(message))


Probe = Callable[[str, str | None], ProbeResult]
CheckHostedKey = Callable[[str], None]
JoinWaitlist = Callable[[str, str, str], None]


async def ask_to_join(ask: Ask, join: JoinWaitlist) -> str:
    note = None
    while True:
        answer = await ask(with_note(note, WAITLIST_TEXT), WAITLIST_FORM)
        name, email, use_case = (answer[field].strip() for field in ("name", "work_email", "use_case"))
        if not (name and email and use_case):
            note = EMPTY_FIELD
            continue
        try:
            await anyio.to_thread.run_sync(join, name, email, use_case)
        except WaitlistError as error:
            note = str(error)
            continue
        return email


async def offer_waitlist(ask: Ask, join: JoinWaitlist) -> str | None:
    answer = await ask(WAITLIST_OFFER_TEXT, WAITLIST_OFFER_FORM)
    if answer["waitlist"] != JOIN_CHOICE:
        return None
    return await ask_to_join(ask, join)


class SetupCancelled(Exception):
    def __init__(self) -> None:
        super().__init__(CANCELLED)


def check_hosted_key(key: str) -> None:
    HostedApi(HOSTED_URL, key).models()


def choice_text(choices: list[str]) -> str:
    named = ", ".join(repr(choice) for choice in choices[:-1])
    return f"{CHOICE_TEXT} Pick {named} or {choices[-1]!r}."


class SetupFlow:
    def __init__(
        self, ask: Ask, probe: Probe, check_key: CheckHostedKey, join: JoinWaitlist, *, offer_this_mac: bool
    ) -> None:
        self.ask = ask
        self.probe = probe
        self.check_key = check_key
        self.join = join
        self.choices = [THIS_MAC_CHOICE, OWN_CHOICE, HOSTED_CHOICE] if offer_this_mac else [OWN_CHOICE, HOSTED_CHOICE]
        self.requested_email: str | None = None
        self.runs_here = False

    async def run(self, note: str | None = None) -> ServerAddress:
        where = {
            "type": "object",
            "properties": {
                "server": {
                    "type": "string",
                    "title": "Where Dexter-1 runs",
                    "enum": self.choices,
                    "default": self.choices[0],
                }
            },
            "required": ["server"],
        }
        while True:
            answer = await self.ask(with_note(note, choice_text(self.choices)), where)
            if answer["server"] == THIS_MAC_CHOICE:
                self.runs_here = True
                return ServerAddress(DEFAULT_OWN_URL, None)
            if answer["server"] != HOSTED_CHOICE:
                return await self.own()
            access = await self.ask(HOSTED_ACCESS_TEXT, HOSTED_ACCESS_FORM)
            if access["access"] != JOIN_CHOICE:
                return await self.hosted()
            self.requested_email = await ask_to_join(self.ask, self.join)
            note = f"Request sent. We will reply to {self.requested_email}. Until then, pick another server."

    async def hosted(self) -> ServerAddress:
        note = None
        while True:
            key = (await self.ask(with_note(note, HOSTED_KEY_TEXT), KEY_FORM))["key"].strip()
            if not key:
                note = EMPTY_KEY
                continue
            try:
                await anyio.to_thread.run_sync(self.check_key, key)
            except KeyRefused:
                note = "The Steelman API refused this key."
                continue
            return ServerAddress(HOSTED_URL, key)

    async def own(self) -> ServerAddress:
        result = await self.run_probe(DEFAULT_OWN_URL, None)
        if result.found or result.outcome is ProbeOutcome.KEY_REFUSED:
            offer = f"A Dexter-1 server runs at {DEFAULT_OWN_URL}. Connect to it?"
            if (await self.ask(offer, CONNECT_FORM))["connect"]:
                return await self.connect(DEFAULT_OWN_URL, result)
            return await self.typed_url(None)
        return await self.typed_url(f"No Dexter-1 server answers at {DEFAULT_OWN_URL}: {result.detail}.")

    async def typed_url(self, note: str | None) -> ServerAddress:
        while True:
            url = (await self.ask(with_note(note, URL_TEXT), URL_FORM))["url"].strip()
            if not url.startswith(SELF_HOSTED_SCHEMES):
                note = f"{url!r} does not start with ws:// or wss://. For the hosted API, pick {HOSTED_CHOICE!r}."
                continue
            try:
                ServerAddress(url, None)
            except ValueError as error:
                note = str(error)
                continue
            result = await self.run_probe(url, None)
            if result.found or result.outcome is ProbeOutcome.KEY_REFUSED:
                return await self.connect(url, result)
            note = f"No Dexter-1 server answers at {url}: {result.detail}."

    async def connect(self, url: str, result: ProbeResult) -> ServerAddress:
        if result.found:
            return ServerAddress(url, None)
        note = None
        while True:
            text = f"The Dexter-1 server at {url} needs a key. Enter the key it was started with."
            key = (await self.ask(with_note(note, text), KEY_FORM))["key"].strip()
            if not key:
                note = EMPTY_KEY
                continue
            keyed = await self.run_probe(url, key)
            if keyed.found:
                return ServerAddress(url, key)
            note = "The server refused this key." if keyed.outcome is ProbeOutcome.KEY_REFUSED else keyed.detail

    async def run_probe(self, url: str, key: str | None) -> ProbeResult:
        return await anyio.to_thread.run_sync(self.probe, url, key)

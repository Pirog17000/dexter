import atexit
import importlib.metadata
import logging
import os
import shutil
import time
from collections.abc import AsyncIterator, Callable
from contextlib import asynccontextmanager
from pathlib import Path

import anyio
from mcp.server.lowlevel import Server
from mcp.server.stdio import stdio_server
from mcp.shared.context import RequestContext

from dexter_client.config import LOG_RETENTION_S
from dexter_client.permissions import MacPermissions, find_launcher_app
from dexter_client.session import Backend, KeyStatus, ScreenLock, SessionHost
from dexter_client.setup import LocalServer, SavedSetup, ServerAddress, Usage
from dexter_mcp.config import (
    DISTRIBUTION,
    INSTRUCTIONS,
    NO_FORMS,
    SERVER_NAME,
    SETUP_FROM_ENVIRONMENT,
    THIS_MAC_DONE,
    THIS_MAC_UNSUPPORTED,
    WAITLIST_OFFER_AFTER_POINTERS,
)
from dexter_mcp.setup import (
    AppPermissions,
    Ask,
    CheckHostedKey,
    FormClosed,
    JoinWaitlist,
    PermissionGuide,
    Probe,
    SetupCancelled,
    SetupFlow,
    check_hosted_key,
    join_waitlist,
    offer_waitlist,
)
from dexter_mcp.tools import (
    SESSION_TOOL_NAMES,
    SETUP_TOOL,
    TOOL_DEFINITIONS,
    SessionTools,
    text_block,
)
from mcp import types
from vla_client.session import probe_server

log = logging.getLogger(__name__)

BackendFactory = Callable[[ServerAddress, KeyStatus], Backend]
LocalServerFactory = Callable[[], LocalServer]


def log_local_wait(waited_s: float) -> None:
    log.info("Waiting for the Dexter-1 server on this Mac, %.0f s so far", waited_s)


def launcher_app() -> str | None:
    return find_launcher_app(os.getpid())


def form_asker(context: RequestContext) -> Ask | None:
    client = context.session.client_params
    if client is None or client.capabilities.elicitation is None:
        return None

    async def ask(message: str, schema: dict) -> dict:
        result = await context.session.elicit_form(message, schema, related_request_id=context.request_id)
        if result.action != "accept" or result.content is None:
            raise FormClosed
        return result.content

    return ask


class App:
    def __init__(
        self,
        make_backend: BackendFactory,
        app_support: Path,
        logs: Path,
        address: ServerAddress | None,
        saved: SavedSetup | None,
        permissions: AppPermissions | None = None,
        find_app: Callable[[], str | None] | None = None,
        setup_note: str | None = None,
        probe: Probe = probe_server,
        check_key: CheckHostedKey = check_hosted_key,
        join: JoinWaitlist = join_waitlist,
        *,
        make_local: LocalServerFactory | None = None,
        local_start_s: float = 0.0,
        runs_here: bool = False,
    ) -> None:
        self.make_backend = make_backend
        self.app_support = app_support
        self.usage = Usage(app_support)
        self.hosted = False
        self.logs = logs
        self.saved = saved
        self.permissions = permissions or MacPermissions()
        self.guide = PermissionGuide(self.permissions, find_app or launcher_app)
        self.setup_note = setup_note
        self.probe = probe
        self.check_key = check_key
        self.join = join
        self.make_local = make_local
        self.local_start_s = local_start_s
        self.local: LocalServer | None = None
        self.host: SessionHost | None = None
        self.tools: SessionTools | None = None
        self.setup_lock = anyio.Lock()
        if address is not None:
            self.configure(address, runs_here=runs_here)

    def configure(self, address: ServerAddress, *, runs_here: bool) -> None:
        self.close()
        if runs_here:
            if self.make_local is None:
                raise ValueError(THIS_MAC_UNSUPPORTED)
            self.local = self.make_local()
        self.hosted = address.hosted
        key = KeyStatus()
        backend = self.make_backend(address, key)
        self.host = SessionHost(
            backend,
            ScreenLock(self.app_support),
            self.permissions.require_trusted_here,
            key,
        )
        self.tools = SessionTools(self.host, backend, key, self.count_pointers)

    def count_pointers(self, count: int) -> None:
        if count:
            self.usage.add_pointers(count)

    def close(self) -> None:
        if self.host is not None:
            played = self.host.close()
            if played is not None:
                self.count_pointers(played)
        if self.local is not None:
            self.local.close()
            self.local = None

    def tool_list(self) -> list[types.Tool]:
        return [*TOOL_DEFINITIONS, SETUP_TOOL]

    async def call_tool(
        self, name: str, arguments: dict, ask: Ask | None
    ) -> list[types.ContentBlock] | types.CallToolResult:
        if name == SETUP_TOOL.name:
            async with self.setup_lock:
                return [text_block(await self.set_up(ask))]
        if name not in SESSION_TOOL_NAMES:
            raise ValueError(f"Unknown tool: {name}")
        done = None
        if self.tools is None:
            if name == "close":
                return [text_block("no session was open")]
            async with self.setup_lock:
                done = None if self.tools is not None else await self.set_up(ask)
        assert self.tools is not None
        if name == "act" and not self.tools.host.held():
            await self.guide.run(ask)
            if self.local is not None:
                await anyio.to_thread.run_sync(self.local.ensure_running, self.local_start_s, log_local_wait)
        deliberate_close = name == "close" and self.tools.host.held() and self.tools.host.ended_state() is None
        result = await self.tools.call(name, arguments)
        if deliberate_close and ask is not None:
            result = [*result, *await self.offer_waitlist(ask)]
        return result if done is None else [text_block(done), *result]

    async def offer_waitlist(self, ask: Ask) -> list[types.ContentBlock]:
        if self.hosted or await anyio.to_thread.run_sync(self.usage.waitlist_settled):
            return []
        if await anyio.to_thread.run_sync(self.usage.pointers_played) < WAITLIST_OFFER_AFTER_POINTERS:
            return []
        try:
            email = await offer_waitlist(ask, self.join)
        except FormClosed:
            return []
        await anyio.to_thread.run_sync(self.usage.settle_waitlist)
        if email is None:
            return []
        return [text_block(f"The user joined the waitlist for the Dexter-1 4B API. We will reply to {email}.")]

    async def set_up(self, ask: Ask | None) -> str:
        if self.saved is None:
            raise ValueError(SETUP_FROM_ENVIRONMENT)
        if ask is None:
            raise ValueError(NO_FORMS if self.setup_note is None else f"{self.setup_note} {NO_FORMS}")
        flow = SetupFlow(
            ask,
            self.probe,
            self.check_key,
            self.join,
            offer_this_mac=self.make_local is not None,
        )
        try:
            address = await flow.run(self.setup_note)
        except FormClosed as error:
            raise SetupCancelled from error
        finally:
            if flow.requested_email is not None:
                await anyio.to_thread.run_sync(self.usage.settle_waitlist)
        self.saved.save(address, runs_here=flow.runs_here)
        self.setup_note = None
        await anyio.to_thread.run_sync(lambda: self.configure(address, runs_here=flow.runs_here))
        if flow.runs_here:
            done = THIS_MAC_DONE
        elif address.hosted:
            done = "Dexter-1 is set up with the Steelman hosted API."
        else:
            done = f"Dexter-1 is set up with your own server at {address.url}."
        if flow.requested_email is not None:
            done += f" Your waitlist request was sent. We will reply to {flow.requested_email}."
        return done


def delete_older_than(directory: Path, max_age_s: float, now: float) -> list[Path]:
    gone: list[Path] = []
    if not directory.exists():
        return gone
    for entry in sorted(directory.iterdir()):
        if now - newest_change(entry) > max_age_s:
            remove(entry)
            gone.append(entry)
    return gone


def newest_change(entry: Path) -> float:
    if entry.is_file():
        return entry.stat().st_mtime
    times = [path.stat().st_mtime for path in entry.rglob("*")]
    return max([entry.stat().st_mtime, *times])


def remove(entry: Path) -> None:
    if entry.is_file():
        entry.unlink()
        return
    shutil.rmtree(entry)


def delete_old_files(logs: Path) -> list[Path]:
    return delete_older_than(logs, LOG_RETENTION_S, time.time())


async def clean_old_files(app: App) -> None:
    try:
        await anyio.to_thread.run_sync(delete_old_files, app.logs)
    except Exception:
        log.exception("Deleting old logs failed")


@asynccontextmanager
async def app_lifespan(app: App) -> AsyncIterator[None]:
    async with anyio.create_task_group() as tasks:
        tasks.start_soon(clean_old_files, app)
        try:
            yield
        finally:
            tasks.cancel_scope.cancel()
            with anyio.CancelScope(shield=True):
                await anyio.to_thread.run_sync(app.close)


def build_server(app: App) -> Server:
    server = Server(
        SERVER_NAME,
        version=importlib.metadata.version(DISTRIBUTION),
        instructions=INSTRUCTIONS,
        lifespan=lambda _server: app_lifespan(app),
    )

    @server.list_tools()
    async def list_tools() -> list[types.Tool]:
        return app.tool_list()

    @server.call_tool(validate_input=False)
    async def call_tool(name: str, arguments: dict) -> list[types.ContentBlock] | types.CallToolResult:
        return await app.call_tool(name, arguments, form_asker(server.request_context))

    return server


async def serve(app: App) -> None:
    atexit.register(app.close)
    server = build_server(app)
    options = server.create_initialization_options()
    async with stdio_server() as (read_stream, write_stream):
        await server.run(read_stream, write_stream, options)

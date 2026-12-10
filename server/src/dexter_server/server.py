import asyncio
import hmac
import logging
import os
import signal
import sys
from collections.abc import Callable
from pathlib import Path
from urllib.parse import urlsplit

import click
from websockets.asyncio.server import ServerConnection
from websockets.asyncio.server import serve as listen
from websockets.exceptions import ConnectionClosed
from websockets.http11 import Request
from websockets.protocol import State

from dexter_server.config import (
    BUSY,
    CAPTURE_SIZES,
    CLOSE_TIMEOUT_S,
    KEY_VARIABLE,
    LOG_FORMAT,
    MAX_MESSAGE_BYTES,
    MLX_DEVICE,
    NOT_FOUND,
    PING_S,
    SESSION_OVER,
    WEBSOCKET_ROUTE,
    WRONG_KEY,
)
from dexter_server.runner import ModelDirError, ModelRunner, Runner, download_model_dir
from dexter_server.session import Connection, build_thin_config

log = logging.getLogger(__name__)
process_log = logging.getLogger("dexter_server")


def is_websocket_route(request: Request) -> bool:
    parts = urlsplit(request.path)
    return parts.path == WEBSOCKET_ROUTE and not parts.query


def read_bearer(request: Request) -> str | None:
    headers = request.headers.get_all("Authorization")
    if len(headers) != 1:
        return None
    scheme, _, token = headers[0].partition(" ")
    return token if scheme == "Bearer" and token else None


def key_matches(offered: str | None, key: str) -> bool:
    return offered is not None and hmac.compare_digest(offered.encode(), key.encode())


class SessionServer:
    def __init__(self, runner: Runner, key: str | None):
        if key == "":
            raise ValueError("the key must be None or a non-empty string")
        self.runner = runner
        self.key = key
        self.thin_config = build_thin_config(runner.checkpoint)
        self.checked_sizes: set[tuple[int, int]] = set()
        self.occupant: ServerConnection | None = None
        self.clients: set[ServerConnection] = set()
        self.stopped: asyncio.Future[None] = asyncio.get_running_loop().create_future()

    def stop(self) -> None:
        if not self.stopped.done():
            self.stopped.set_result(None)

    async def run(self, host: str, port: int, on_open: Callable[[], None]) -> None:
        async with listen(
            self.take_client,
            host,
            port,
            compression=None,
            max_size=MAX_MESSAGE_BYTES,
            ping_interval=PING_S,
            ping_timeout=PING_S,
            close_timeout=CLOSE_TIMEOUT_S,
        ):
            on_open()
            await self.stopped
            await asyncio.gather(
                *(
                    ws.close(SESSION_OVER, "the server is stopping")
                    for ws in list(self.clients)
                )
            )

    async def take_client(self, ws: ServerConnection) -> None:
        refusal = self.refusal_for(ws)
        if refusal is not None:
            await ws.close(*refusal)
            return
        self.occupant = ws
        self.clients.add(ws)
        try:
            await self.serve_client(ws)
        finally:
            self.clients.discard(ws)
            if self.occupant is ws:
                self.occupant = None

    async def serve_client(self, ws: ServerConnection) -> None:
        try:
            first = await ws.recv(decode=False)
        except ConnectionClosed:
            return
        connection = Connection(ws, self.runner, self.thin_config, self.checked_sizes)
        await connection.serve(first)

    def refusal_for(self, ws: ServerConnection) -> tuple[int, str] | None:
        assert ws.request is not None
        if self.key is not None and not (
            is_websocket_route(ws.request)
            and key_matches(read_bearer(ws.request), self.key)
        ):
            return WRONG_KEY, "wrong or missing key"
        if not is_websocket_route(ws.request):
            return NOT_FOUND, f"the server speaks on {WEBSOCKET_ROUTE} only"
        if self.stopped.done():
            return SESSION_OVER, "the server is stopping"
        if self.occupant is not None and self.occupant.state is State.OPEN:
            return BUSY, "another client is connected to this server"
        return None


def read_key() -> str | None:
    key = os.environ.get(KEY_VARIABLE)
    if key == "":
        raise click.ClickException(
            f"{KEY_VARIABLE} is empty. Unset it to serve without a key."
        )
    return key


def stop_on_signals(loop: asyncio.AbstractEventLoop, stop: Callable[[], None]) -> None:
    for stop_signal in (signal.SIGTERM, signal.SIGINT):
        try:
            loop.add_signal_handler(stop_signal, stop)
        except NotImplementedError:
            # The event loops of Windows have no add_signal_handler. A plain handler
            # runs in the main thread between bytecodes, so it hands the stop over.
            signal.signal(stop_signal, lambda *_: loop.call_soon_threadsafe(stop))


async def serve_until_stopped(
    runner: Runner, key: str | None, host: str, port: int
) -> None:
    server = SessionServer(runner, key)
    stop_on_signals(asyncio.get_running_loop(), server.stop)
    keyed = "with a key" if key else "without a key"
    await server.run(
        host,
        port,
        lambda: process_log.info(
            "serving on ws://%s:%d%s, %s", host, port, WEBSOCKET_ROUTE, keyed
        ),
    )


def load_runner(model_dir: Path, device: str) -> Runner:
    if device != MLX_DEVICE:
        return ModelRunner.load(model_dir, device, CAPTURE_SIZES)
    import mlx.core as mx  # noqa: PLC0415

    from dexter_server.mlx_runner import MlxRunner  # noqa: PLC0415

    return MlxRunner.load(model_dir, mx.bfloat16, CAPTURE_SIZES)


@click.group()
def main() -> None:
    logging.basicConfig(
        level=logging.INFO, stream=sys.stderr, format=LOG_FORMAT, force=True
    )
    logging.getLogger("websockets").setLevel(logging.WARNING)


@main.command()
@click.option("--host", required=True)
@click.option("--port", required=True, type=click.IntRange(1, 65535))
@click.option(
    "--device",
    required=True,
    help=f"A torch device such as cuda:0, or {MLX_DEVICE} for Apple silicon.",
)
def serve(host: str, port: int, device: str) -> None:
    key = read_key()
    try:
        runner = load_runner(download_model_dir(), device)
    except ModelDirError as error:
        raise click.ClickException(str(error)) from error
    process_log.info("loaded the model on %s", device)
    asyncio.run(serve_until_stopped(runner, key, host, port))


if __name__ == "__main__":
    main()

import importlib.metadata
import logging
import os
import sys
from datetime import UTC, datetime
from pathlib import Path

import anyio

from dexter_client.config import LOG_FORMAT, Settings, app_support_dir, logs_dir
from dexter_client.session import KeyStatus, LiveBackend
from dexter_client.setup import (
    LocalServer,
    SavedSetup,
    ServerAddress,
    runs_mlx,
    server_command,
    server_source,
)
from dexter_mcp.config import LOGGER_NAMES
from dexter_mcp.server import DISTRIBUTION, App, serve


def configure_process_log(directory: Path, logger_names: tuple[str, ...]) -> Path:
    directory.mkdir(parents=True, exist_ok=True)
    stamp = datetime.now(UTC).strftime("%Y%m%dT%H%M%SZ")
    path = directory / f"dexter-mcp-{stamp}-{os.getpid()}.log"
    file_handler = logging.FileHandler(path)
    stderr_handler = logging.StreamHandler(sys.stderr)
    stderr_handler.setLevel(logging.WARNING)
    for handler in (file_handler, stderr_handler):
        handler.setFormatter(logging.Formatter(LOG_FORMAT))
    for name in logger_names:
        logger = logging.getLogger(name)
        logger.setLevel(logging.INFO)
        for handler in (file_handler, stderr_handler):
            logger.addHandler(handler)
    return path


def main() -> None:
    log = logging.getLogger(__name__)
    log_path = configure_process_log(logs_dir(), LOGGER_NAMES)
    log.info("Log file %s", log_path)
    settings = Settings()

    def make_backend(address: ServerAddress, key: KeyStatus) -> LiveBackend:
        return LiveBackend(address, key, settings.takeover_s)

    def make_local() -> LocalServer:
        version = importlib.metadata.version(DISTRIBUTION)
        command = server_command(settings.local_server_from or server_source(version))
        return LocalServer(command, logs_dir())

    if settings.server_url is not None:
        try:
            address = ServerAddress(settings.server_url, settings.api_key)
        except ValueError as error:
            raise SystemExit(str(error)) from error
        app = App(make_backend, app_support_dir(), logs_dir(), address, saved=None)
    else:
        saved = SavedSetup(app_support_dir())
        setup_note = None
        try:
            address = saved.load()
        except ValueError as error:
            log.error("%s", error)
            address, setup_note = None, str(error)
        app = App(
            make_backend,
            app_support_dir(),
            logs_dir(),
            address,
            saved=saved,
            setup_note=setup_note,
            make_local=make_local if runs_mlx() else None,
            local_start_s=settings.local_start_s,
            runs_here=saved.runs_here() if address is not None else False,
        )
    anyio.run(serve, app)


if __name__ == "__main__":
    main()

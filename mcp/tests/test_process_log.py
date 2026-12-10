import logging

from dexter_mcp.__main__ import configure_process_log
from dexter_mcp.config import LOGGER_NAMES


def test_a_warning_from_the_vla_client_lands_in_the_log_file(tmp_path):
    path = configure_process_log(tmp_path, LOGGER_NAMES)
    try:
        logging.getLogger("vla_client.session").warning("frame 7 was not sent, the send queue is full")
        for name in LOGGER_NAMES:
            for handler in logging.getLogger(name).handlers:
                handler.flush()
        assert "frame 7 was not sent" in path.read_text()
    finally:
        for name in LOGGER_NAMES:
            logger = logging.getLogger(name)
            for handler in list(logger.handlers):
                logger.removeHandler(handler)
                handler.close()

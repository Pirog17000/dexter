import time
from collections.abc import Callable


def wait_until(condition: Callable[[], bool], timeout_s: float = 5.0) -> bool:
    deadline = time.monotonic() + timeout_s
    while time.monotonic() < deadline:
        if condition():
            return True
        time.sleep(0.01)
    return condition()


def text_of(blocks) -> str:
    return "\n".join(block.text for block in blocks if block.type == "text")


def images_of(blocks) -> list:
    return [block for block in blocks if block.type == "image"]

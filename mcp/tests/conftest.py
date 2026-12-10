import pytest

from dexter_mcp.tools import SessionTools

pytest_plugins = ["hostlib"]


@pytest.fixture
def closed_counts() -> list[int]:
    return []


@pytest.fixture
def tools(host, backend, key, closed_counts) -> SessionTools:
    return SessionTools(host, backend, key, closed_counts.append)

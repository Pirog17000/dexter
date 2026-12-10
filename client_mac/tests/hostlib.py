import pytest
from fakes import FakeBackend, Permissions

from dexter_client.session import KeyStatus, ScreenLock, SessionHost


@pytest.fixture
def backend() -> FakeBackend:
    return FakeBackend()


@pytest.fixture
def permissions() -> Permissions:
    return Permissions()


@pytest.fixture
def key() -> KeyStatus:
    return KeyStatus()


@pytest.fixture
def lock(tmp_path) -> ScreenLock:
    return ScreenLock(tmp_path / "support")


@pytest.fixture
def host(backend, lock, permissions, key):
    session_host = SessionHost(backend, lock, permissions.check, key)
    yield session_host
    session_host.close()

from dexter_client.config import RECONNECT_TEXT
from dexter_client.permissions import Permission, PermissionMissing


class FakeMacPermissions:
    def __init__(self, off: set[Permission] | None = None, trusted_here: bool = True) -> None:
        self.off = set() if off is None else set(off)
        self.trusted_here = trusted_here
        self.calls: list[str] = []

    def missing(self) -> list[Permission]:
        self.calls.append("probe")
        return [permission for permission in Permission if permission in self.off]

    def request(self, permission: Permission) -> None:
        self.calls.append(f"request {permission.name}")

    def open_pane(self, permission: Permission) -> None:
        self.calls.append(f"open {permission.name}")

    def require_trusted_here(self) -> None:
        if not self.trusted_here:
            raise PermissionMissing(RECONNECT_TEXT)

    def switch_on(self, permission: Permission) -> None:
        self.off.discard(permission)

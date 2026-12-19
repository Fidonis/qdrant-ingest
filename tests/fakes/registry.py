"""A connection registry answered from a fixed mapping."""

from collections.abc import Mapping

from catalog.connect import RegistryCredential, RegistryError


class FakeRegistry:
    """Records every read, refuses unknown accounts like a registry would."""

    def __init__(self, accounts: Mapping[str, RegistryCredential]) -> None:
        self._accounts = dict(accounts)
        self.reads: list[tuple[str, str]] = []

    def fetch(self, account: str, *, correlation_id: str) -> RegistryCredential:
        self.reads.append((account, correlation_id))
        credential = self._accounts.get(account)
        if credential is None:
            raise RegistryError(f"registry refused account '{account}': CONNECT-NOT-ALLOWED")
        return credential

"""Identity after authentication. No principal confers permissions by itself."""
from dataclasses import dataclass
from typing import Protocol


class VerifiedDriver(Protocol):
    driver: str


@dataclass(frozen=True)
class Principal:
    issuer: str
    subject: str

    @property
    def id(self) -> str:
        return f"{self.issuer}:{self.subject}"


def resolve(*, browser: bool = False, peer: str | None = None, relay: str = "",
            driver: VerifiedDriver | None = None) -> Principal:
    """Use only verified server-side evidence. An agent outranks a presented cookie."""
    if peer:
        return Principal("peer", peer)
    if driver is not None:
        return Principal("driver", driver.driver)
    if relay:
        if peer is None:
            raise ValueError("unverified relay origin")
        return Principal("relay", relay)
    if browser:
        return Principal("browser", "owner")
    return Principal("local", "unknown" if peer is None else "unattributed")

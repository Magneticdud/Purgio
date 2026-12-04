"""Analisi dei metadati: messaggi più grandi e raggruppamento per corrispondente."""

from __future__ import annotations

from collections.abc import Iterable
from dataclasses import dataclass, field

from purgio.core.models import Direction, MessageInfo


@dataclass
class Correspondent:
    address: str
    messages: list[MessageInfo] = field(default_factory=list)

    @property
    def total_size(self) -> int:
        return sum(m.size for m in self.messages)

    @property
    def received(self) -> int:
        return sum(1 for m in self.messages if m.direction is Direction.RECEIVED)

    @property
    def sent(self) -> int:
        return sum(1 for m in self.messages if m.direction is Direction.SENT)

    @property
    def unread_received(self) -> int:
        return sum(1 for m in self.messages if m.direction is Direction.RECEIVED and not m.seen)

    @property
    def domain(self) -> str:
        return self.address.rpartition("@")[2]


def largest(messages: Iterable[MessageInfo], limit: int = 50) -> list[MessageInfo]:
    return sorted(messages, key=lambda m: m.size, reverse=True)[:limit]


def by_correspondent(
    messages: Iterable[MessageInfo], own_addresses: Iterable[str] = ()
) -> list[Correspondent]:
    """Raggruppa per indirizzo, ordinando per spazio occupato.

    Un messaggio inviato a più destinatari compare sotto ognuno di loro: la
    somma delle dimensioni dei gruppi può quindi superare il totale reale.
    """
    own = {a.lower() for a in own_addresses}
    groups: dict[str, Correspondent] = {}
    for msg in messages:
        for addr in {a.lower() for a in msg.correspondents}:
            if not addr or addr in own:
                continue
            groups.setdefault(addr, Correspondent(addr)).messages.append(msg)
    return sorted(groups.values(), key=lambda c: c.total_size, reverse=True)


def human_size(n: int) -> str:
    size = float(n)
    for unit in ("B", "KB", "MB", "GB"):
        if size < 1024 or unit == "GB":
            return f"{size:.0f} {unit}" if unit == "B" else f"{size:.1f} {unit}"
        size /= 1024
    raise AssertionError("unreachable")

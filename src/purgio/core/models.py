"""Strutture dati indipendenti dal backend di posta."""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime
from enum import Enum


class Direction(Enum):
    RECEIVED = "received"  # INBOX: conta il mittente
    SENT = "sent"  # Inviata: contano i destinatari


@dataclass(frozen=True)
class MessageInfo:
    """Metadati di un messaggio: niente corpo, solo ciò che serve a decidere."""

    folder: str
    uid: int
    uidvalidity: int
    direction: Direction
    date: datetime
    size: int
    subject: str
    sender: str
    recipients: tuple[str, ...] = ()
    flags: frozenset[str] = field(default_factory=frozenset)
    message_id: str = ""
    # tutti gli indirizzi del From (di solito uno solo; ``sender`` è il primo)
    senders: tuple[str, ...] = ()

    @property
    def flagged(self) -> bool:
        return "\\Flagged" in self.flags

    @property
    def seen(self) -> bool:
        return "\\Seen" in self.flags

    @property
    def correspondents(self) -> tuple[str, ...]:
        """Gli indirizzi "dall'altra parte": mittente se ricevuta, destinatari se inviata."""
        if self.direction is Direction.RECEIVED:
            if self.senders:
                return self.senders
            return (self.sender,) if self.sender else ()
        return self.recipients

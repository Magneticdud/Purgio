"""Interfaccia del backend di posta.

Oggi esiste solo IMAP; l'interfaccia permette di aggiungerne altri (es. API Zoho)
senza toccare analisi, regole e GUI.
"""

from __future__ import annotations

from collections.abc import Iterator, Sequence
from datetime import date
from typing import Protocol

from purgio.core.models import Direction, MessageInfo


class MailBackend(Protocol):
    def folder_for(self, direction: Direction) -> str | None:
        """Nome della cartella da analizzare (INBOX o Inviata), None se non trovata."""
        ...

    def scan(self, direction: Direction, since: date | None) -> list[MessageInfo]:
        """Metadati dei messaggi dal giorno `since` in poi (tutti se None). Sola lettura."""
        ...

    def fetch_raw(self, folder: str, uids: Sequence[int]) -> Iterator[tuple[int, bytes]]:
        """Messaggi completi (RFC 5322) come coppie (uid, byte). Sola lettura."""
        ...

    def close(self) -> None: ...

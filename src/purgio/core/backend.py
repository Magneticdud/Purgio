"""Interfaccia del backend di posta.

Oggi esiste solo IMAP; l'interfaccia permette di aggiungerne altri (es. API Zoho)
senza toccare analisi, regole e GUI.
"""

from __future__ import annotations

from collections.abc import Iterable, Iterator, Sequence
from datetime import date, datetime
from typing import Protocol

from purgio.core.models import Direction, MessageInfo


class MoveError(RuntimeError):
    """Uno spostamento rifiutato prima di toccare la casella (UIDVALIDITY, capacità...)."""


class MoveRejected(RuntimeError):
    """Spostamento fallito, con eventuali UID dall'esito parziale o incerto."""

    def __init__(self, reason: str, uncertain: Sequence[int] = ()):
        if uncertain:
            reason += f" (UID da verificare: {', '.join(map(str, uncertain))})"
        super().__init__(reason)
        self.uncertain = frozenset(uncertain)


class FolderError(RuntimeError):
    """Una cartella che il server non lascia aprire (inesistente, senza permessi...)."""


class AppendError(RuntimeError):
    """Il server ha rifiutato di aggiungere un messaggio (cartella inesistente, quota...)."""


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

    def trash_folder(self) -> str | None:
        """Nome del Cestino, None se non trovato."""
        ...

    def move(self, folder: str, uidvalidity: int, uids: Sequence[int], dest: str) -> list[int]:
        """Sposta i messaggi in `dest` e restituisce gli UID spostati davvero.

        Deve rifiutarsi (MoveError) se l'UIDVALIDITY di `folder` non è più `uidvalidity`.
        """
        ...

    def find_by_message_id(
        self, folder: str, message_ids: Iterable[str]
    ) -> tuple[int, dict[str, list[tuple[int, int]]]]:
        """UIDVALIDITY di `folder` e, per Message-ID, le coppie (uid, dimensione). Sola lettura.

        FolderError se la cartella non si può aprire.
        """
        ...

    def append(
        self, folder: str, raw: bytes, flags: Sequence[str] = (), when: datetime | None = None
    ) -> None:
        """Aggiunge un messaggio completo a `folder`, con flag e INTERNALDATE."""
        ...

    def close(self) -> None: ...

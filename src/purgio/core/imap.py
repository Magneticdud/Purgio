"""Backend IMAP. In questa fase è solo lettura: le cartelle vengono aperte in readonly."""

from __future__ import annotations

import contextlib
from collections.abc import Iterator, Sequence
from datetime import date, datetime
from email.header import decode_header, make_header

from imapclient import IMAPClient
from imapclient.response_types import Address, Envelope

from purgio.core.models import Direction, MessageInfo

FETCH_BATCH = 500
FETCH_ITEMS = [b"ENVELOPE", b"RFC822.SIZE", b"INTERNALDATE", b"FLAGS"]

# Usati solo se il server non annuncia SPECIAL-USE (RFC 6154).
SENT_FALLBACK_NAMES = ("Sent", "Sent Items", "Sent Messages", "Inviata", "Posta inviata", "Inviati")


class ImapBackend:
    def __init__(self, host: str, username: str, password: str, port: int = 993) -> None:
        self.client = IMAPClient(host, port=port, ssl=True)
        self.client.login(username, password)
        self.username = username

    def close(self) -> None:
        # La connessione può essere già caduta: chiudere non deve mai fallire.
        with contextlib.suppress(Exception):
            self.client.logout()

    def folder_for(self, direction: Direction) -> str | None:
        if direction is Direction.RECEIVED:
            return "INBOX"
        found = self.client.find_special_folder(b"\\Sent")
        if found:
            return found
        names = {name for _flags, _delim, name in self.client.list_folders()}
        lower = {n.lower(): n for n in names}
        for candidate in SENT_FALLBACK_NAMES:
            if candidate.lower() in lower:
                return lower[candidate.lower()]
        return None

    def scan(self, direction: Direction, since: date) -> list[MessageInfo]:
        folder = self.folder_for(direction)
        if folder is None:
            return []
        info = self.client.select_folder(folder, readonly=True)
        uidvalidity = int(info[b"UIDVALIDITY"])
        uids = self.client.search(["SINCE", since])
        result: list[MessageInfo] = []
        for chunk in _chunks(uids, FETCH_BATCH):
            for uid, data in self.client.fetch(chunk, FETCH_ITEMS).items():
                result.append(_to_message(folder, uid, uidvalidity, direction, data))
        return result


def _chunks(seq: Sequence[int], size: int) -> Iterator[Sequence[int]]:
    for i in range(0, len(seq), size):
        yield seq[i : i + size]


def _to_message(
    folder: str, uid: int, uidvalidity: int, direction: Direction, data: dict
) -> MessageInfo:
    env: Envelope | None = data.get(b"ENVELOPE")
    date_ = data.get(b"INTERNALDATE") or (env.date if env else None) or datetime.min
    return MessageInfo(
        folder=folder,
        uid=uid,
        uidvalidity=uidvalidity,
        direction=direction,
        date=date_,
        size=int(data.get(b"RFC822.SIZE", 0)),
        subject=decode_mime(env.subject) if env else "",
        sender=_first_address(env.from_) if env else "",
        recipients=_addresses((env.to or ()) + (env.cc or ()) + (env.bcc or ())) if env else (),
        flags=frozenset(_text(f) for f in data.get(b"FLAGS", ())),
        message_id=_text(env.message_id) if env and env.message_id else "",
    )


def _text(value: bytes | str) -> str:
    return value.decode("utf-8", "replace") if isinstance(value, bytes) else value


def decode_mime(value: bytes | str | None) -> str:
    """Decodifica gli encoded-word RFC 2047 (=?UTF-8?B?...?=)."""
    if not value:
        return ""
    raw = _text(value)
    try:
        return str(make_header(decode_header(raw)))
    except (UnicodeDecodeError, LookupError, ValueError):
        return raw


def _address(addr: Address) -> str:
    if not addr.mailbox or not addr.host:  # gruppi RFC 2822 o indirizzi malformati
        return ""
    return f"{_text(addr.mailbox)}@{_text(addr.host)}".lower()


def _addresses(addrs: Sequence[Address] | None) -> tuple[str, ...]:
    out = [a for a in (_address(x) for x in addrs or ()) if a]
    return tuple(dict.fromkeys(out))


def _first_address(addrs: Sequence[Address] | None) -> str:
    found = _addresses(addrs)
    return found[0] if found else ""

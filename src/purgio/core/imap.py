"""Backend IMAP.

Le letture aprono le cartelle in readonly. Le scritture sono la creazione delle cartelle annuali,
`move` (Cestino, archivio e annullamento) e `append` (ripristino dal backup).
"""

from __future__ import annotations

import contextlib
import time
from collections.abc import Iterable, Iterator, Sequence
from datetime import date, datetime
from email.header import decode_header, make_header

from imapclient import IMAPClient
from imapclient.response_types import Address, Envelope

from purgio.core.backend import AppendError, FolderError, MoveError, MoveRejected
from purgio.core.models import Direction, MessageInfo

FETCH_BATCH = 500
RETRIES = 2
RETRY_DELAY = 2.0  # secondi
FETCH_ITEMS = [b"ENVELOPE", b"RFC822.SIZE", b"INTERNALDATE", b"FLAGS"]

# Usati solo se il server non annuncia SPECIAL-USE (RFC 6154).
TRASH_FALLBACK_NAMES = ("Trash", "Cestino", "Deleted Items", "Deleted Messages", "Bin")
SENT_FALLBACK_NAMES = ("Sent", "Sent Items", "Sent Messages", "Inviata", "Posta inviata", "Inviati")


class ImapBackend:
    def __init__(
        self,
        host: str,
        username: str,
        password: str,
        port: int = 993,
        *,
        client: IMAPClient | None = None,
    ) -> None:
        if client is None:
            client = IMAPClient(host, port=port, ssl=True)
            client.login(username, password)
        self.client = client
        self.username = username
        # UID che il server si è rifiutato di restituire anche da soli, per cartella.
        self.skipped: dict[str, list[int]] = {}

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

    def scan(self, direction: Direction, since: date | None) -> list[MessageInfo]:
        folder = self.folder_for(direction)
        if folder is None:
            return []
        info = self.client.select_folder(folder, readonly=True)
        uidvalidity = int(info[b"UIDVALIDITY"])
        uids = self.client.search(["SINCE", since] if since else ["ALL"])
        result: list[MessageInfo] = []
        for chunk in _chunks(uids, FETCH_BATCH):
            for uid, data in self._fetch(folder, chunk, FETCH_ITEMS).items():
                result.append(_to_message(folder, uid, uidvalidity, direction, data))
        return result

    def _select_readonly(self, folder: str) -> dict:
        try:
            return self.client.select_folder(folder, readonly=True)
        except IMAPClient.AbortError:
            raise  # connessione caduta
        except IMAPClient.Error as e:
            raise FolderError(f"cartella {folder} non accessibile: {e}") from e

    def fetch_raw(self, folder: str, uids: Sequence[int]) -> Iterator[tuple[int, bytes]]:
        """Messaggi completi così come sono sul server. BODY.PEEK non tocca il flag \\Seen."""
        self._select_readonly(folder)
        data = self._fetch(folder, list(uids), [b"BODY.PEEK[]"])
        for uid in uids:
            raw = data.get(uid, {}).get(b"BODY[]")
            if raw is not None:
                yield uid, raw

    def archive_separator(self) -> str:
        for _, delimiter, name in self.client.list_folders():
            if name.upper() == "INBOX" and delimiter:
                return _text(delimiter)
        raise FolderError("Il server non indica un separatore per le sottocartelle")

    def ensure_archive(self, destination: str) -> None:
        for folder in ("Archivio", destination):
            if not self.client.folder_exists(folder):
                self.client.create_folder(folder)

    def trash_folder(self) -> str | None:
        found = self.client.find_special_folder(b"\\Trash")
        if found:
            return found
        names = {name.lower(): name for _f, _d, name in self.client.list_folders()}
        for candidate in TRASH_FALLBACK_NAMES:
            if candidate.lower() in names:
                return names[candidate.lower()]
        return None

    def move(self, folder: str, uidvalidity: int, uids: Sequence[int], dest: str) -> list[int]:
        """Sposta i messaggi in `dest`. Restituisce gli UID che non sono più in `folder`.

        Si rifiuta di agire se l'UIDVALIDITY è cambiato dalla scansione: vorrebbe dire
        che gli UID non indicano più gli stessi messaggi.
        """
        if not uids:
            return []
        info = self.client.select_folder(folder, readonly=False)
        if int(info[b"UIDVALIDITY"]) != uidvalidity:
            raise MoveError(f"UIDVALIDITY di {folder} cambiato: rifai la scansione")
        uids = list(uids)
        move = self.client.has_capability("MOVE")
        if not move and not self.client.has_capability("UIDPLUS"):
            raise MoveError("il server non supporta né MOVE né UIDPLUS")
        try:
            if move:
                self.client.move(uids, dest)
            else:
                self.client.copy(uids, dest)
        except IMAPClient.AbortError:
            raise
        except IMAPClient.Error as e:
            reason = f"{folder} → {dest}: {e}"
            if not move:
                raise MoveRejected(reason) from e
            # MOVE può fallire dopo aver spostato parte del gruppo. L'assenza
            # dalla sorgente non prova da sola l'identità in destinazione.
            try:
                missing = self._missing_uids(uids)
            except IMAPClient.AbortError:
                raise
            except IMAPClient.Error as check:
                raise MoveRejected(f"{reason}, verifica fallita: {check}", uids) from e
            if missing:
                reason += ", MOVE parziale possibile, UID assenti in origine"
            raise MoveRejected(reason, missing) from e
        try:
            if not move:
                self.client.delete_messages(uids)
                self.client.uid_expunge(uids)
            return self._missing_uids(uids)
        except IMAPClient.AbortError:
            raise
        except IMAPClient.Error as e:
            step = "MOVE riuscito" if move else "COPY riuscita"
            raise MoveRejected(
                f"{folder} → {dest}: {step}, rimozione in origine non confermata: {e}", uids
            ) from e

    def _missing_uids(self, uids: list[int]) -> list[int]:
        still_there = set(self.client.search(["UID", ",".join(map(str, uids))]))
        return [u for u in uids if u not in still_there]

    def find_by_message_id(
        self, folder: str, message_ids: Iterable[str]
    ) -> tuple[int, dict[str, list[tuple[int, int]]]]:
        """UIDVALIDITY di `folder` e, per ogni Message-ID presente, le coppie (uid, dimensione).

        Sola lettura. La ricerca HEADER del server è per sottostringa: il Message-ID viene
        poi confrontato esattamente con quello dell'ENVELOPE. FolderError se la cartella
        non si può aprire (es. inesistente).
        """
        info = self._select_readonly(folder)
        uidvalidity = int(info[b"UIDVALIDITY"])
        wanted = {m for m in message_ids if m}
        uids: set[int] = set()
        for mid in sorted(wanted):
            try:
                uids.update(self.client.search(["HEADER", "Message-ID", mid]))
            except IMAPClient.AbortError:
                raise  # connessione caduta
            except UnicodeError:
                continue  # Message-ID non ASCII: imapclient non lo invia, risulta non trovato
            except IMAPClient.Error:
                continue  # ricerca rifiutata dal server: risulta non trovato
        found: dict[str, list[tuple[int, int]]] = {}
        if uids:
            data = self._fetch(folder, sorted(uids), [b"ENVELOPE", b"RFC822.SIZE"])
            for uid in sorted(data):
                env = data[uid].get(b"ENVELOPE")
                mid = _text(env.message_id) if env and env.message_id else ""
                if mid in wanted:
                    found.setdefault(mid, []).append((uid, int(data[uid].get(b"RFC822.SIZE", 0))))
        return uidvalidity, found

    def append(
        self, folder: str, raw: bytes, flags: Sequence[str] = (), when: datetime | None = None
    ) -> None:
        """Aggiunge un messaggio a `folder` con i flag e la data (INTERNALDATE) indicati."""
        if when is not None and when.tzinfo is None:
            # imapclient userebbe il fuso di oggi: con l'ora legale sbaglierebbe di un'ora.
            when = when.astimezone()
        try:
            self.client.append(folder, raw, flags=tuple(flags), msg_time=when)
        except IMAPClient.AbortError:
            raise
        except IMAPClient.Error as e:
            raise AppendError(str(e)) from e

    def _fetch(self, folder: str, uids: Sequence[int], items: list[bytes]) -> dict:
        """FETCH tollerante: riprova, poi divide il blocco per isolare il messaggio rotto.

        Alcuni server (Zoho compreso) fanno fallire l'intero UID FETCH se anche un solo
        messaggio dà problemi, ad esempio perché è stato cancellato nel frattempo.
        """
        for attempt in range(RETRIES):
            try:
                return self.client.fetch(list(uids), items)
            except IMAPClient.AbortError:
                raise  # connessione caduta: dividere il blocco non servirebbe
            except IMAPClient.Error:
                if attempt + 1 < RETRIES:
                    time.sleep(RETRY_DELAY * (attempt + 1))
        if len(uids) == 1:
            self.skipped.setdefault(folder, []).append(uids[0])
            return {}
        mid = len(uids) // 2
        return self._fetch(folder, uids[:mid], items) | self._fetch(folder, uids[mid:], items)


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
        senders=_addresses(env.from_) if env else (),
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

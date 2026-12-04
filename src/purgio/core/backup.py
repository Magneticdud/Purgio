"""Backup locale dei messaggi come file .eml, con indice SQLite.

Regole che non vanno mai rotte:
- nell'archivio si scrive e basta: Purgio non cancella né sovrascrive mai un .eml;
- un messaggio conta come salvato solo dopo che il file è stato riletto e il suo
  SHA-256 coincide con quello dei byte scaricati;
- l'indice sta sul PC, non sulla share (SQLite su SMB/NFS rischia problemi di lock),
  e si può ricostruire dai file.
"""

from __future__ import annotations

import hashlib
import json
import os
import re
import sqlite3
from collections.abc import Callable, Iterable, Iterator
from dataclasses import dataclass
from datetime import UTC, date, datetime
from email import policy
from email.parser import BytesParser
from itertools import groupby
from pathlib import Path

from purgio.core.backend import MailBackend
from purgio.core.models import Direction, MessageInfo

# Quanti byte chiedere al server per volta: abbastanza per pochi round trip,
# abbastanza pochi da non tenere in memoria troppi allegati da 50 MB.
FETCH_BUDGET = 64 * 1024 * 1024

SCHEMA = """
CREATE TABLE IF NOT EXISTS messages (
    id           INTEGER PRIMARY KEY,
    folder       TEXT    NOT NULL,
    uidvalidity  INTEGER NOT NULL,
    uid          INTEGER NOT NULL,
    sha256       TEXT    NOT NULL,
    path         TEXT    NOT NULL,   -- relativo alla radice dell'archivio
    message_id   TEXT,
    date         TEXT,
    sender       TEXT,
    recipients   TEXT,               -- JSON
    subject      TEXT,
    size         INTEGER,
    attachments  TEXT,               -- JSON: nomi dei file allegati
    backed_up_at TEXT    NOT NULL,
    UNIQUE (folder, uidvalidity, uid)
);
CREATE INDEX IF NOT EXISTS messages_sender ON messages(sender);
CREATE INDEX IF NOT EXISTS messages_message_id ON messages(message_id);
-- Registro di ogni spostamento fatto da Purgio: serve per annullare e per sapere
-- che fine ha fatto un messaggio.
CREATE TABLE IF NOT EXISTS moves (
    id           INTEGER PRIMARY KEY,
    run_id       TEXT    NOT NULL,
    folder       TEXT    NOT NULL,
    uidvalidity  INTEGER NOT NULL,
    uid          INTEGER NOT NULL,
    message_id   TEXT,
    sha256       TEXT    NOT NULL,
    dest         TEXT    NOT NULL,
    size         INTEGER,
    moved_at     TEXT    NOT NULL
);
"""


class BackupError(RuntimeError):
    pass


def slug(text: str) -> str:
    """Nome sicuro per file e cartelle, anche su share SMB."""
    cleaned = re.sub(r"[^\w.@+-]+", "_", text, flags=re.UNICODE).strip("._")
    return cleaned or "_"


class Archive:
    def __init__(self, root: Path, account: str, index_path: Path) -> None:
        self.root = root
        self.account_dir = root / slug(account)
        index_path.parent.mkdir(parents=True, exist_ok=True)
        self.db = sqlite3.connect(index_path)
        self.db.executescript(SCHEMA)

    def close(self) -> None:
        self.db.close()

    def has(self, msg: MessageInfo) -> bool:
        row = self.db.execute(
            "SELECT 1 FROM messages WHERE folder=? AND uidvalidity=? AND uid=?",
            (msg.folder, msg.uidvalidity, msg.uid),
        ).fetchone()
        return row is not None

    def verified(self, msg: MessageInfo) -> str | None:
        """SHA-256 della copia in archivio se esiste e coincide ancora, altrimenti None."""
        row = self.db.execute(
            "SELECT sha256, path FROM messages WHERE folder=? AND uidvalidity=? AND uid=?",
            (msg.folder, msg.uidvalidity, msg.uid),
        ).fetchone()
        if row is None:
            return None
        digest, rel = row
        try:
            _verify(self.root / rel, digest)
        except (OSError, BackupError):
            return None
        return digest

    def record_move(self, run_id: str, msg: MessageInfo, digest: str, dest: str) -> None:
        self.db.execute(
            """INSERT INTO moves (run_id, folder, uidvalidity, uid, message_id, sha256,
                   dest, size, moved_at) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)""",
            (
                run_id,
                msg.folder,
                msg.uidvalidity,
                msg.uid,
                msg.message_id,
                digest,
                dest,
                msg.size,
                datetime.now(UTC).isoformat(timespec="seconds"),
            ),
        )
        self.db.commit()

    def target_path(self, msg: MessageInfo, digest: str) -> Path:
        d = msg.date
        return (
            self.account_dir
            / slug(msg.folder)
            / f"{d:%Y}"
            / f"{d:%Y-%m-%d_%H%M%S}_{digest[:16]}.eml"
        )

    def store(self, msg: MessageInfo, raw: bytes) -> Path:
        digest = hashlib.sha256(raw).hexdigest()
        path = self.target_path(msg, digest)
        if path.exists():
            # Stesso contenuto già salvato (il nome contiene l'hash): basta verificarlo.
            _verify(path, digest)
        else:
            _write_atomic(path, raw)
            _verify(path, digest)
        self.db.execute(
            """INSERT INTO messages (folder, uidvalidity, uid, sha256, path, message_id,
                   date, sender, recipients, subject, size, attachments, backed_up_at)
               VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
            (
                msg.folder,
                msg.uidvalidity,
                msg.uid,
                digest,
                str(path.relative_to(self.root)),
                msg.message_id,
                msg.date.isoformat(),
                msg.sender,
                json.dumps(list(msg.recipients)),
                msg.subject,
                len(raw),
                json.dumps(attachment_names(raw), ensure_ascii=False),
                datetime.now(UTC).isoformat(timespec="seconds"),
            ),
        )
        self.db.commit()
        return path


def _write_atomic(path: Path, raw: bytes) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(path.name + ".part")
    with open(tmp, "wb") as f:
        f.write(raw)
        f.flush()
        os.fsync(f.fileno())
    # Niente sovrascritture: se nel frattempo il file è comparso, ci pensa _verify.
    if path.exists():
        tmp.unlink()
        return
    os.replace(tmp, path)


def _verify(path: Path, digest: str) -> None:
    h = hashlib.sha256()
    with open(path, "rb") as f:
        for block in iter(lambda: f.read(1 << 20), b""):
            h.update(block)
    if h.hexdigest() != digest:
        raise BackupError(f"verifica fallita per {path}: il file non coincide con il messaggio")


def attachment_names(raw: bytes) -> list[str]:
    try:
        msg = BytesParser(policy=policy.default).parsebytes(raw)
        return [n for part in msg.walk() if (n := part.get_filename())]
    except Exception:  # noqa: BLE001 - un messaggio malformato non deve fermare il backup
        return []


@dataclass
class BackupStats:
    scanned: int = 0
    already: int = 0
    saved: int = 0
    saved_bytes: int = 0
    missing: int = 0  # non restituiti dal server (cancellati nel frattempo o illeggibili)


def _batches(msgs: Iterable[MessageInfo], budget: int) -> Iterator[list[MessageInfo]]:
    batch: list[MessageInfo] = []
    size = 0
    for m in msgs:
        if batch and size + m.size > budget:
            yield batch
            batch, size = [], 0
        batch.append(m)
        size += m.size
    if batch:
        yield batch


def run_backup(
    backend: MailBackend,
    archive: Archive,
    directions: Iterable[Direction] = (Direction.RECEIVED, Direction.SENT),
    since: date | None = None,
    limit: int | None = None,
    progress: Callable[[BackupStats, int], None] | None = None,
) -> BackupStats:
    """Scansiona le cartelle e salva tutto ciò che non è ancora in archivio."""
    messages = [m for d in directions for m in backend.scan(d, since)]
    return backup_messages(backend, archive, messages, limit, progress)


def backup_messages(
    backend: MailBackend,
    archive: Archive,
    messages: Iterable[MessageInfo],
    limit: int | None = None,
    progress: Callable[[BackupStats, int], None] | None = None,
) -> BackupStats:
    """Salva i messaggi indicati (già scansionati) che non sono ancora in archivio."""
    stats = BackupStats()
    todo: list[MessageInfo] = []
    for m in messages:
        stats.scanned += 1
        if archive.has(m):
            stats.already += 1
        else:
            todo.append(m)
    todo.sort(key=lambda m: (m.folder, m.date))
    if limit is not None:
        todo = todo[:limit]

    for folder, group in groupby(todo, key=lambda m: m.folder):
        for batch in _batches(group, FETCH_BUDGET):
            by_uid = {m.uid: m for m in batch}
            got = 0
            for uid, raw in backend.fetch_raw(folder, list(by_uid)):
                archive.store(by_uid[uid], raw)
                got += 1
                stats.saved_bytes += len(raw)
            stats.saved += got
            stats.missing += len(by_uid) - got
            if progress:
                progress(stats, len(todo))
    return stats

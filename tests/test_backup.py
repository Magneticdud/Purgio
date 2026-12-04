import json
from datetime import datetime

import pytest

from purgio.core import backup as backup_mod
from purgio.core.backup import Archive, BackupError, attachment_names, run_backup, slug
from purgio.core.models import Direction, MessageInfo

RAW_WITH_ATTACHMENT = (
    b"From: Tizio <tizio@example.com>\r\n"
    b"To: me@example.com\r\n"
    b"Subject: da stampare\r\n"
    b"MIME-Version: 1.0\r\n"
    b'Content-Type: multipart/mixed; boundary="X"\r\n'
    b"\r\n"
    b"--X\r\nContent-Type: text/plain\r\n\r\nciao\r\n"
    b"--X\r\nContent-Type: application/pdf\r\n"
    b'Content-Disposition: attachment; filename="tesi.pdf"\r\n\r\nPDFDATA\r\n'
    b"--X--\r\n"
)


def info(uid, folder="INBOX", direction=Direction.RECEIVED, size=100, day=1):
    return MessageInfo(
        folder=folder,
        uid=uid,
        uidvalidity=7,
        direction=direction,
        date=datetime(2025, 3, day, 10, 30),
        size=size,
        subject=f"m{uid}",
        sender="tizio@example.com",
        message_id=f"<{uid}@example.com>",
    )


class FakeBackend:
    def __init__(self, messages, raws, vanished=()):
        self.messages = messages
        self.raws = raws
        self.vanished = set(vanished)
        self.fetch_calls = []

    def folder_for(self, direction):
        return "INBOX" if direction is Direction.RECEIVED else "Sent"

    def scan(self, direction, since):
        return [m for m in self.messages if m.direction is direction]

    def fetch_raw(self, folder, uids):
        self.fetch_calls.append((folder, list(uids)))
        for uid in uids:
            if uid not in self.vanished:
                yield uid, self.raws[(folder, uid)]

    def close(self):
        pass


@pytest.fixture
def archive(tmp_path):
    a = Archive(tmp_path / "nas", "me@example.com@imap.example.com", tmp_path / "idx.sqlite3")
    yield a
    a.close()


def test_backup_saves_verifies_and_indexes(archive):
    msgs = [info(1), info(2, "Sent", Direction.SENT)]
    raws = {("INBOX", 1): RAW_WITH_ATTACHMENT, ("Sent", 2): b"Subject: x\r\n\r\nbody"}
    stats = run_backup(FakeBackend(msgs, raws), archive)

    assert (stats.scanned, stats.saved, stats.already) == (2, 2, 0)
    files = sorted(p.relative_to(archive.root) for p in archive.root.rglob("*.eml"))
    assert len(files) == 2
    assert all(str(f).startswith("me@example.com@imap.example.com/") for f in files)
    assert any("/INBOX/2025/2025-03-01_103000_" in str(f) for f in files)
    assert not list(archive.root.rglob("*.part"))

    path, attachments = archive.db.execute(
        "SELECT path, attachments FROM messages WHERE uid=1"
    ).fetchone()
    assert (archive.root / path).read_bytes() == RAW_WITH_ATTACHMENT
    assert json.loads(attachments) == ["tesi.pdf"]


def test_backup_is_incremental(archive):
    msgs = [info(1), info(2)]
    raws = {("INBOX", 1): b"a", ("INBOX", 2): b"b"}
    run_backup(FakeBackend(msgs, raws), archive)

    msgs.append(info(3))
    raws[("INBOX", 3)] = b"c"
    backend = FakeBackend(msgs, raws)
    stats = run_backup(backend, archive)

    assert (stats.saved, stats.already) == (1, 2)
    assert backend.fetch_calls == [("INBOX", [3])]


def test_vanished_messages_are_counted_not_indexed(archive):
    msgs = [info(1), info(2)]
    raws = {("INBOX", 1): b"a", ("INBOX", 2): b"b"}
    stats = run_backup(FakeBackend(msgs, raws, vanished=[2]), archive)
    assert (stats.saved, stats.missing) == (1, 1)
    assert not archive.has(msgs[1])


def test_batches_respect_budget(archive, monkeypatch):
    monkeypatch.setattr(backup_mod, "FETCH_BUDGET", 250)
    msgs = [info(i, size=100, day=i) for i in range(1, 6)]
    raws = {("INBOX", i): bytes([i]) for i in range(1, 6)}
    backend = FakeBackend(msgs, raws)
    run_backup(backend, archive)
    assert [uids for _f, uids in backend.fetch_calls] == [[1, 2], [3, 4], [5]]


def test_limit(archive):
    msgs = [info(i, day=i) for i in range(1, 4)]
    raws = {("INBOX", i): bytes([i]) for i in range(1, 4)}
    stats = run_backup(FakeBackend(msgs, raws), archive, limit=2)
    assert stats.saved == 2


def test_existing_file_is_never_overwritten(archive):
    msg = info(1)
    raw = b"original"
    import hashlib

    path = archive.target_path(msg, hashlib.sha256(raw).hexdigest())
    path.parent.mkdir(parents=True)
    path.write_bytes(b"tampered")  # stesso nome, contenuto diverso
    with pytest.raises(BackupError):
        archive.store(msg, raw)
    assert path.read_bytes() == b"tampered"
    assert not archive.has(msg)


def test_slug():
    assert slug("Posta inviata/2025") == "Posta_inviata_2025"
    assert slug("../..") == "_"


def test_attachment_names_on_garbage():
    assert attachment_names(b"\xff\xfe not an email") == []

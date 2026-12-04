from datetime import datetime

import pytest

from purgio.core.backup import Archive
from purgio.core.cleanup import Criteria, move_to_trash, protection_reason, select_candidates
from purgio.core.models import Direction, MessageInfo

MB = 1024 * 1024
NOW = datetime(2026, 12, 4)


def msg(uid, size_mb, date=datetime(2024, 1, 1), subject="scan", flags=(), folder="INBOX"):
    return MessageInfo(
        folder=folder,
        uid=uid,
        uidvalidity=1,
        direction=Direction.RECEIVED,
        date=date,
        size=int(size_mb * MB),
        subject=subject,
        sender="c@example.com",
        flags=frozenset(flags),
        message_id=f"<{uid}@x>",
    )


def test_select_filters_size_and_age_and_sorts():
    msgs = [
        msg(1, 30),
        msg(2, 50),
        msg(3, 5),  # troppo piccolo
        msg(4, 80, date=datetime(2026, 11, 1)),  # troppo recente
    ]
    sel = select_candidates(msgs, Criteria(min_size=20 * MB, older_than_days=365), NOW)
    assert [m.uid for m in sel.candidates] == [2, 1]


def test_select_stops_at_target():
    msgs = [msg(i, 30) for i in range(1, 6)]
    sel = select_candidates(
        msgs, Criteria(min_size=MB, older_than_days=30, target_bytes=70 * MB), NOW
    )
    assert len(sel.candidates) == 3  # 30+30 < 70, al terzo si supera


def test_protected_messages_are_kept_and_reported():
    msgs = [
        msg(1, 40, subject="Fattura n. 12"),
        msg(2, 40, flags=["\\Flagged"]),
        msg(3, 40, subject="specifiche di stampa"),  # "pec" dentro una parola: non protetto
    ]
    sel = select_candidates(msgs, Criteria(min_size=MB, older_than_days=30), NOW)
    assert [m.uid for m in sel.candidates] == [3]
    assert sorted(r for _m, r in sel.protected) == ["con stella", "oggetto contiene «fattura»"]


def test_protection_reason_none():
    assert protection_reason(msg(1, 1, subject="tesi da stampare"), ["fattura"]) is None


class FakeBackend:
    def __init__(self, refuse=()):
        self.refuse = set(refuse)
        self.moves = []

    def fetch_raw(self, folder, uids):
        for uid in uids:
            yield uid, f"raw {folder} {uid}".encode()

    def move(self, folder, uidvalidity, uids, dest):
        self.moves.append((folder, list(uids), dest))
        return [u for u in uids if u not in self.refuse]


@pytest.fixture
def archive(tmp_path):
    a = Archive(tmp_path / "nas", "acct", tmp_path / "idx.sqlite3")
    yield a
    a.close()


def test_only_verified_messages_are_moved(archive):
    saved, not_saved, tampered = msg(1, 30), msg(2, 30), msg(3, 30)
    archive.store(saved, b"one")
    path = archive.store(tampered, b"three")
    path.write_bytes(b"corrupted")  # la copia non coincide più

    backend = FakeBackend()
    res = move_to_trash(backend, archive, [saved, not_saved, tampered], "Cestino", "run1")

    assert [m.uid for m in res.moved] == [1]
    assert sorted(m.uid for m in res.unverified) == [2, 3]
    assert backend.moves == [("INBOX", [1], "Cestino")]
    rows = archive.db.execute("SELECT run_id, uid, dest FROM moves").fetchall()
    assert rows == [("run1", 1, "Cestino")]


def test_messages_the_server_did_not_move_are_not_journaled(archive):
    a, b = msg(1, 30), msg(2, 30)
    archive.store(a, b"a")
    archive.store(b, b"b")
    res = move_to_trash(FakeBackend(refuse=[2]), archive, [a, b], "Cestino", "run1")
    assert [m.uid for m in res.moved] == [1]
    assert [m.uid for m in res.not_moved] == [2]
    assert archive.db.execute("SELECT count(*) FROM moves").fetchone() == (1,)


def test_moves_are_grouped_per_folder(archive):
    a, b = msg(1, 30), msg(1, 30, folder="Inviato")
    archive.store(a, b"a")
    archive.store(b, b"b")
    backend = FakeBackend()
    move_to_trash(backend, archive, [a, b], "Cestino", "r")
    assert sorted(f for f, _u, _d in backend.moves) == ["INBOX", "Inviato"]

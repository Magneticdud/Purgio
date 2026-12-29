"""undo / restore / runs contro un server IMAP finto, con e senza MOVE e UIDPLUS.

Il backend è il vero `ImapBackend`: solo l'IMAPClient sotto è finto, così si prova anche
la scelta tra MOVE, COPY + UID EXPUNGE e il rifiuto quando il server non ha nessuno dei due.
"""

import json
import re
import sqlite3
from datetime import datetime
from email import message_from_bytes
from email.utils import parseaddr

import pytest
from imapclient.imapclient import _normalise_search_criteria
from imapclient.response_types import Address, Envelope

from purgio import cli
from purgio.core import imap as imap_mod
from purgio.core.backup import Archive, backup_messages
from purgio.core.cleanup import move_to_trash
from purgio.core.imap import ImapBackend
from purgio.core.models import Direction
from purgio.core.restore import (
    items_for_files,
    items_for_run,
    restore_items,
    undo_run,
)

TRASH = "Cestino"
WHEN = datetime(2024, 5, 6, 7, 8, 9)


def raw_msg(n, mid=None, size=0):
    mid = mid if mid is not None else f"<m{n}@example.com>"
    head = f"From: Tizio <tizio@example.com>\r\nTo: me@example.com\r\nSubject: m{n}\r\n"
    if mid:
        head += f"Message-ID: {mid}\r\n"
    return (head + "\r\n" + "x" * size + f"corpo {n}\r\n").encode()


def header_mid(raw):
    """Il Message-ID così com'è nei byte (anche non ASCII, come lo darebbe il server)."""
    found = re.search(rb"^Message-ID: (.*?)\r?$", raw, re.MULTILINE)
    return found.group(1).decode() if found else ""


def envelope(raw):
    msg = message_from_bytes(raw)
    _name, addr = parseaddr(msg["From"])
    box, host = addr.split("@")
    mid = header_mid(raw)
    return Envelope(
        None,
        msg["Subject"].encode(),
        (Address(None, None, box.encode(), host.encode()),),
        None,
        None,
        (),
        (),
        (),
        None,
        mid.encode() if mid else None,
    )


class FakeIMAPClient:
    """Una casella in memoria con quel tanto di IMAP che serve a Purgio."""

    def __init__(self, capabilities=("MOVE", "UIDPLUS")):
        self.capabilities = set(capabilities)
        self.folders = {}
        for name in ("INBOX", "Sent", TRASH):
            self.create(name)
        self.selected = None
        self.appends = []
        self.commands = []
        self.on_select = None  # aggancio per simulare un UIDVALIDITY che cambia

    def create(self, name, uidvalidity=1):
        self.folders[name] = {"uidvalidity": uidvalidity, "next": 1, "msgs": {}}

    def add(self, folder, raw, flags=(), when=WHEN):
        f = self.folders[folder]
        uid = f["next"]
        f["next"] += 1
        f["msgs"][uid] = {"raw": raw, "flags": set(flags), "date": when}
        return uid

    def contents(self, folder):
        return sorted(m["raw"] for m in self.folders[folder]["msgs"].values())

    # --- API di IMAPClient usata da ImapBackend ---
    def has_capability(self, cap):
        return cap in self.capabilities

    def find_special_folder(self, flag):
        return {b"\\Sent": "Sent", b"\\Trash": TRASH}.get(flag)

    def list_folders(self):
        return [((), b"/", name) for name in self.folders]

    def select_folder(self, folder, readonly=False):
        if self.on_select:
            self.on_select(folder, readonly)
        if folder not in self.folders:
            raise imap_mod.IMAPClient.Error(f"select failed: {folder} does not exist")
        self.selected = folder
        return {b"UIDVALIDITY": self.folders[folder]["uidvalidity"]}

    def _msgs(self):
        return self.folders[self.selected]["msgs"]

    def search(self, criteria):
        _normalise_search_criteria(criteria)  # come imapclient: es. niente non ASCII
        msgs = self._msgs()
        if criteria[0] == "UID":
            wanted = {int(u) for u in criteria[1].split(",")}
            return sorted(u for u in msgs if u in wanted)
        if criteria[0] == "HEADER":
            _h, header, value = criteria
            assert header == "Message-ID"
            out = []
            for uid, m in msgs.items():
                got = header_mid(m["raw"])
                if value.lower() in got.lower():  # come i server: sottostringa
                    out.append(uid)
            return sorted(out)
        return sorted(msgs)  # ALL / SINCE

    def fetch(self, uids, items):
        out = {}
        for uid in uids:
            m = self._msgs().get(uid)
            if m is None:
                continue
            out[uid] = {
                b"ENVELOPE": envelope(m["raw"]),
                b"RFC822.SIZE": len(m["raw"]),
                b"INTERNALDATE": m["date"],
                b"FLAGS": tuple(f.encode() for f in sorted(m["flags"])),
                b"BODY[]": m["raw"],
            }
        return out

    def _copy_to(self, uids, dest):
        for uid in uids:
            m = self._msgs()[uid]
            self.add(dest, m["raw"], m["flags"] - {"\\Deleted"}, m["date"])

    def move(self, uids, dest):
        assert "MOVE" in self.capabilities
        self.commands.append(("MOVE", self.selected, list(uids), dest))
        self._copy_to(uids, dest)
        for uid in uids:
            del self._msgs()[uid]

    def copy(self, uids, dest):
        self.commands.append(("COPY", self.selected, list(uids), dest))
        self._copy_to(uids, dest)

    def delete_messages(self, uids):
        for uid in uids:
            self._msgs()[uid]["flags"].add("\\Deleted")

    def uid_expunge(self, uids):
        assert "UIDPLUS" in self.capabilities
        for uid in uids:
            if "\\Deleted" in self._msgs()[uid]["flags"]:
                del self._msgs()[uid]

    def append(self, folder, msg, flags=(), msg_time=None):
        if folder not in self.folders:
            raise imap_mod.IMAPClient.Error(f"APPEND failed: {folder} does not exist")
        self.appends.append((folder, msg, tuple(flags), msg_time))
        self.add(folder, msg, flags, msg_time or datetime(2026, 12, 4))
        return b"OK"

    def logout(self):
        pass


@pytest.fixture
def archive(tmp_path):
    a = Archive(tmp_path / "nas", "me@example.com@imap.example.com", tmp_path / "idx.sqlite3")
    yield a
    a.close()


def make_backend(client):
    return ImapBackend("imap.example.com", "me@example.com", "", client=client)


def trash_run(archive, client, run_id="20261204-100000", direction=Direction.RECEIVED):
    """Come `purgio trash --yes`: scansione, backup verificato e spostamento nel Cestino."""
    backend = make_backend(client)
    messages = backend.scan(direction, None)
    backup_messages(backend, archive, messages)
    with_all_caps = client.capabilities
    client.capabilities = {"MOVE"}  # il trash di partenza va sempre a buon fine
    res = move_to_trash(backend, archive, messages, TRASH, run_id)
    client.capabilities = with_all_caps
    client.commands.clear()
    return res


CAPS = {
    "MOVE": ("MOVE",),
    "UIDPLUS": ("UIDPLUS",),
    "MOVE+UIDPLUS": ("MOVE", "UIDPLUS"),
}


@pytest.mark.parametrize("caps", CAPS.values(), ids=CAPS.keys())
def test_undo_brings_messages_back_from_trash(archive, caps):
    client = FakeIMAPClient(caps)
    raws = [raw_msg(1), raw_msg(2)]
    client.add("INBOX", raws[0], {"\\Seen"})
    client.add("INBOX", raws[1])
    trash_run(archive, client)
    assert client.contents("INBOX") == []

    res = undo_run(make_backend(client), archive, "20261204-100000", "undo-1")

    assert res.error is None
    assert len(res.restored) == 2
    assert client.contents("INBOX") == sorted(raws)
    assert client.contents(TRASH) == []
    assert client.appends == []  # dal Cestino si sposta, non si ricarica
    verb = "MOVE" if "MOVE" in caps else "COPY"
    assert {c[0] for c in client.commands} == {verb}
    # MOVE/COPY conservano flag e data
    flags = sorted(sorted(m["flags"]) for m in client.folders["INBOX"]["msgs"].values())
    assert flags == [[], ["\\Seen"]]
    [run] = archive.runs()
    assert (run.count, run.restored) == (2, 2)


def test_undo_without_move_or_uidplus_touches_nothing(archive):
    client = FakeIMAPClient(())
    client.add("INBOX", raw_msg(1))
    trash_run(archive, client)

    res = undo_run(make_backend(client), archive, "20261204-100000", "undo-1")

    assert res.restored == []
    assert "MOVE" in res.error and "UIDPLUS" in res.error
    assert client.contents(TRASH) == [raw_msg(1)]
    assert client.contents("INBOX") == []
    assert client.commands == []
    assert archive.restored_move_ids() == set()


def test_restore_works_without_move_or_uidplus(archive):
    client = FakeIMAPClient(())
    client.add("INBOX", raw_msg(1), {"\\Seen", "$Forwarded"}, datetime(2023, 1, 2, 3, 4, 5))
    trash_run(archive, client)
    client.folders[TRASH]["msgs"].clear()  # Cestino svuotato

    items, problems = items_for_run(archive, "20261204-100000")
    res = restore_items(make_backend(client), archive, items, "restore-1")

    assert problems == []
    assert len(res.restored) == 1
    assert client.contents("INBOX") == [raw_msg(1)]
    [(folder, _raw, flags, when)] = client.appends
    assert folder == "INBOX"
    assert sorted(flags) == ["$Forwarded", "\\Seen"]
    assert when == datetime(2023, 1, 2, 3, 4, 5).astimezone()  # fuso di quel giorno


def test_undo_twice_does_not_duplicate(archive):
    client = FakeIMAPClient()
    client.add("INBOX", raw_msg(1))
    trash_run(archive, client)
    backend = make_backend(client)
    undo_run(backend, archive, "20261204-100000", "undo-1")
    client.add(TRASH, raw_msg(1))  # una copia identica finita di nuovo nel Cestino
    client.commands.clear()

    res = undo_run(backend, archive, "20261204-100000", "undo-2")

    assert res.restored == []
    assert len(res.already_undone) == 1
    assert client.commands == []
    assert client.contents("INBOX") == [raw_msg(1)]


def test_undo_leaves_messages_already_in_origin(archive):
    client = FakeIMAPClient()
    client.add("INBOX", raw_msg(1))
    client.add("INBOX", raw_msg(2))
    trash_run(archive, client)
    client.add("INBOX", raw_msg(1))  # rimesso a mano dall'utente

    res = undo_run(make_backend(client), archive, "20261204-100000", "undo-1")

    assert [m.message_id for m in res.already_there] == ["<m1@example.com>"]
    assert [m.message_id for m in res.restored] == ["<m2@example.com>"]
    assert client.contents("INBOX") == sorted([raw_msg(1), raw_msg(2)])
    assert client.contents(TRASH) == [raw_msg(1)]  # la copia nel Cestino resta lì
    [run] = archive.runs()
    assert run.restored == 1  # quello rimasto nel Cestino non conta come rimesso a posto


def test_undo_stops_if_trash_uidvalidity_changes(archive):
    client = FakeIMAPClient()
    client.add("INBOX", raw_msg(1))
    trash_run(archive, client)

    def bump(folder, readonly):
        if folder == TRASH and not readonly:  # tra la ricerca e lo spostamento
            client.folders[TRASH]["uidvalidity"] += 1

    client.on_select = bump
    res = undo_run(make_backend(client), archive, "20261204-100000", "undo-1")

    assert "UIDVALIDITY" in res.error
    assert res.restored == []
    assert client.contents(TRASH) == [raw_msg(1)]
    assert client.commands == []

    client.on_select = None  # rilanciato con l'UIDVALIDITY nuovo, va a buon fine
    res = undo_run(make_backend(client), archive, "20261204-100000", "undo-2")
    assert res.error is None and len(res.restored) == 1


def test_undo_with_changed_origin_uidvalidity_still_works(archive):
    client = FakeIMAPClient()
    client.add("INBOX", raw_msg(1))
    trash_run(archive, client)
    client.folders["INBOX"]["uidvalidity"] = 99  # la cartella d'origine è stata ricreata

    res = undo_run(make_backend(client), archive, "20261204-100000", "undo-1")

    assert len(res.restored) == 1  # si cerca per Message-ID, non per UID
    assert client.contents("INBOX") == [raw_msg(1)]


def test_undo_matches_size_and_does_not_reuse_a_trash_copy(archive):
    client = FakeIMAPClient()
    client.add("INBOX", raw_msg(1))
    client.add("INBOX", raw_msg(2, mid="<m1@example.com>"))  # stesso Message-ID, altro corpo
    trash_run(archive, client)
    client.add(TRASH, raw_msg(3, mid="<m1@example.com>", size=500))  # estraneo, altra dimensione

    res = undo_run(make_backend(client), archive, "20261204-100000", "undo-1")

    assert len(res.restored) == 2
    assert client.contents("INBOX") == sorted([raw_msg(1), raw_msg(2, mid="<m1@example.com>")])
    assert client.contents(TRASH) == [raw_msg(3, mid="<m1@example.com>", size=500)]


def test_undo_sends_each_message_back_to_its_own_folder(archive):
    client = FakeIMAPClient()
    shared = raw_msg(1)  # mandato a se stessi: stesso messaggio in INBOX e in Inviata
    client.add("INBOX", shared)
    client.add("Sent", shared)
    backend = make_backend(client)
    msgs = backend.scan(Direction.RECEIVED, None) + backend.scan(Direction.SENT, None)
    backup_messages(backend, archive, msgs)
    move_to_trash(backend, archive, msgs, TRASH, "r1")

    res = undo_run(backend, archive, "r1", "undo-1")

    assert len(res.restored) == 2
    assert client.contents("INBOX") == [shared]
    assert client.contents("Sent") == [shared]
    assert client.contents(TRASH) == []


def test_undo_reports_messages_no_longer_in_trash(archive):
    client = FakeIMAPClient()
    client.add("INBOX", raw_msg(1))
    client.add("INBOX", raw_msg(2, mid=""))  # senza Message-ID: non si può cercare
    trash_run(archive, client)
    client.folders[TRASH]["msgs"].pop(1)  # il primo è stato eliminato dal Cestino

    res = undo_run(make_backend(client), archive, "20261204-100000", "undo-1")

    assert len(res.not_found) == 1
    assert len(res.unsearchable) == 1
    assert res.restored == []
    assert client.commands == []


def test_restore_does_not_duplicate(archive):
    client = FakeIMAPClient()
    client.add("INBOX", raw_msg(1))
    client.add("INBOX", raw_msg(2))
    client.add("INBOX", raw_msg(3, mid=""))
    trash_run(archive, client)
    for f in client.folders.values():
        f["msgs"].clear()
    client.add("INBOX", raw_msg(1))  # già tornato per altre vie
    backend = make_backend(client)

    items, _ = items_for_run(archive, "20261204-100000")
    res = restore_items(backend, archive, items + items, "restore-1")  # anche input doppio

    assert len(res.restored) == 2
    assert len(res.already_there) == 1
    assert client.contents("INBOX") == sorted([raw_msg(1), raw_msg(2), raw_msg(3, mid="")])

    # secondo giro: niente di nuovo, nemmeno il messaggio senza Message-ID
    client.appends.clear()
    res = restore_items(backend, archive, items, "restore-2")
    assert (len(res.already_restored), len(res.already_there)) == (2, 1)
    assert client.appends == []


def test_restore_after_undo_is_a_no_op(archive):
    client = FakeIMAPClient()
    client.add("INBOX", raw_msg(1))
    trash_run(archive, client)
    backend = make_backend(client)
    undo_run(backend, archive, "20261204-100000", "undo-1")

    items, _ = items_for_run(archive, "20261204-100000")
    res = restore_items(backend, archive, items, "restore-1")
    assert len(res.already_restored) == 1
    assert client.appends == []


def test_restore_refuses_tampered_files(archive):
    client = FakeIMAPClient()
    client.add("INBOX", raw_msg(1))
    trash_run(archive, client)
    client.folders[TRASH]["msgs"].clear()
    items, _ = items_for_run(archive, "20261204-100000")
    items[0].path.write_bytes(b"altro")

    res = restore_items(make_backend(client), archive, items, "restore-1")

    assert res.restored == []
    assert "hash" in res.invalid[0][1]
    assert client.appends == []


def test_restore_files_by_path(archive, tmp_path):
    client = FakeIMAPClient()
    client.add("INBOX", raw_msg(1), {"\\Seen"})
    trash_run(archive, client)
    client.folders[TRASH]["msgs"].clear()
    [eml] = archive.root.rglob("*.eml")
    outside = tmp_path / "fuori.eml"
    outside.write_bytes(
        b"Message-ID: <fuori@x>\r\nDate: Tue, 02 Jan 2024 10:00:00 +0100\r\n\r\nciao\r\n"
    )

    items, problems = items_for_files(archive, [eml, outside])
    assert [i.path for i in items] == [eml]
    assert problems[0][0] == outside

    items, problems = items_for_files(archive, [eml, outside], folder="INBOX")
    assert problems == []
    res = restore_items(make_backend(client), archive, items, "restore-1")
    assert len(res.restored) == 2
    by_folder = {(f, raw): (flags, when) for f, raw, flags, when in client.appends}
    assert by_folder[("INBOX", raw_msg(1))] == (("\\Seen",), WHEN.astimezone())
    flags, when = by_folder[("INBOX", outside.read_bytes())]
    assert flags == () and when.isoformat() == "2024-01-02T10:00:00+01:00"


def test_old_index_gets_flags_column(tmp_path):
    db = sqlite3.connect(tmp_path / "idx.sqlite3")
    db.execute(
        """CREATE TABLE messages (id INTEGER PRIMARY KEY, folder TEXT NOT NULL,
           uidvalidity INTEGER NOT NULL, uid INTEGER NOT NULL, sha256 TEXT NOT NULL,
           path TEXT NOT NULL, message_id TEXT, date TEXT, sender TEXT, recipients TEXT,
           subject TEXT, size INTEGER, attachments TEXT, backed_up_at TEXT NOT NULL,
           UNIQUE (folder, uidvalidity, uid))"""
    )
    db.execute(
        "INSERT INTO messages VALUES (1, 'INBOX', 1, 1, 'h', 'a.eml', '<a@x>', "
        "'2024-01-01T00:00:00', '', '[]', '', 1, '[]', 'ora')"
    )
    db.commit()
    db.close()
    a = Archive(tmp_path / "nas", "acct", tmp_path / "idx.sqlite3")
    entry = a.entry("INBOX", 1, 1)
    assert entry["flags"] is None
    a.close()


def test_runs_summary(archive):
    client = FakeIMAPClient()
    client.add("INBOX", raw_msg(1, size=1000))
    trash_run(archive, client, run_id="r1")
    client.add("INBOX", raw_msg(2))
    client.add("INBOX", raw_msg(3))
    trash_run(archive, client, run_id="r2")

    runs = {r.run_id: r for r in archive.runs()}
    assert (runs["r1"].count, runs["r2"].count) == (1, 2)
    assert runs["r1"].size == len(raw_msg(1, size=1000))
    assert runs["r1"].folders == ["INBOX"] and runs["r1"].dests == [TRASH]
    flags = archive.db.execute("SELECT flags FROM messages").fetchall()
    assert all(json.loads(f) == [] for (f,) in flags)


# --- riga di comando ---


@pytest.fixture
def cli_env(archive, tmp_path, monkeypatch):
    client = FakeIMAPClient()
    # il comando chiude l'archivio: ogni chiamata ne apre uno nuovo sullo stesso indice
    monkeypatch.setattr(
        cli,
        "open_archive",
        lambda args: Archive(
            archive.root, "me@example.com@imap.example.com", tmp_path / "idx.sqlite3"
        ),
    )
    monkeypatch.setenv("PURGIO_PASSWORD", "x")
    monkeypatch.setattr(imap_mod, "ImapBackend", lambda *a, **k: make_backend(client))
    return client


ACCOUNT = ["--host", "imap.example.com", "--user", "me@example.com", "--to", "/nas"]


def test_cli_runs_and_undo(archive, cli_env, capsys):
    client = cli_env
    client.add("INBOX", raw_msg(1))
    trash_run(archive, client, run_id="r1")

    assert cli.main(["runs", *ACCOUNT]) == 0
    assert "r1" in capsys.readouterr().out

    assert cli.main(["undo", "r1", *ACCOUNT]) == 0  # anteprima
    assert "Anteprima" in capsys.readouterr().out
    assert client.contents("INBOX") == []

    assert cli.main(["undo", "r1", *ACCOUNT, "--yes"]) == 0
    assert "1 messaggi riportati" in capsys.readouterr().out
    assert client.contents("INBOX") == [raw_msg(1)]

    assert cli.main(["runs", *ACCOUNT]) == 0
    assert "annullata" in capsys.readouterr().out
    assert cli.main(["undo", "nessuna", *ACCOUNT]) == 1


def test_cli_restore(archive, cli_env, capsys):
    client = cli_env
    client.add("INBOX", raw_msg(1))
    trash_run(archive, client, run_id="r1")
    client.folders[TRASH]["msgs"].clear()

    assert cli.main(["restore", *ACCOUNT]) == 2  # né --run né file
    assert cli.main(["restore", "--run", "r1", *ACCOUNT, "--yes"]) == 0
    assert "1 messaggi ricaricati" in capsys.readouterr().out
    assert client.contents("INBOX") == [raw_msg(1)]
    assert cli.main(["restore", "--run", "r1", *ACCOUNT, "--yes"]) == 0
    assert "già rimessi a posto" in capsys.readouterr().out
    assert client.contents("INBOX") == [raw_msg(1)]


def test_message_trashed_again_can_be_restored_again(archive):
    client = FakeIMAPClient()
    client.add("INBOX", raw_msg(1))
    trash_run(archive, client, run_id="r1")
    backend = make_backend(client)
    undo_run(backend, archive, "r1", "undo-1")
    trash_run(archive, client, run_id="r2")  # stesso messaggio, cestinato di nuovo
    client.folders[TRASH]["msgs"].clear()

    items, _ = items_for_run(archive, "r2")
    res = restore_items(backend, archive, items, "restore-1")

    assert len(res.restored) == 1
    assert client.contents("INBOX") == [raw_msg(1)]


def test_identical_copies_in_a_run_are_all_journaled(archive):
    client = FakeIMAPClient()
    client.add("INBOX", raw_msg(1))
    client.add("INBOX", raw_msg(1))  # doppia consegna: stessi byte, due UID
    trash_run(archive, client)
    client.folders[TRASH]["msgs"].clear()

    items, _ = items_for_run(archive, "20261204-100000")
    res = restore_items(make_backend(client), archive, items, "restore-1")

    assert len(client.appends) == 1  # il doppione non viene ricreato
    assert len(res.restored) == 1
    [run] = archive.runs()
    assert run.restored == 2


def test_undo_counts_copies_already_in_origin(archive):
    client = FakeIMAPClient()
    client.add("INBOX", raw_msg(1))
    client.add("INBOX", raw_msg(1))
    trash_run(archive, client)
    client.add("INBOX", raw_msg(1))  # ne è tornata una sola

    res = undo_run(make_backend(client), archive, "20261204-100000", "undo-1")

    assert (len(res.already_there), len(res.restored)) == (1, 1)
    assert client.contents("INBOX") == [raw_msg(1)] * 2
    assert client.contents(TRASH) == [raw_msg(1)]


def test_append_refused_by_server_is_reported_and_not_journaled(archive):
    client = FakeIMAPClient()
    client.add("INBOX", raw_msg(1))
    client.add("INBOX", raw_msg(2))
    trash_run(archive, client)
    client.folders[TRASH]["msgs"].clear()
    real_append = client.append

    def append(folder, msg, flags=(), msg_time=None):
        if b"m1" in msg:
            raise imap_mod.IMAPClient.Error("APPEND failed: quota")
        return real_append(folder, msg, flags, msg_time)

    client.append = append
    items, _ = items_for_run(archive, "20261204-100000")
    res = restore_items(make_backend(client), archive, items, "restore-1")

    assert len(res.restored) == 1
    assert "quota" in res.invalid[0][1]
    [run] = archive.runs()
    assert run.restored == 1


def test_refused_search_counts_as_not_found(archive):
    client = FakeIMAPClient()
    client.add("INBOX", raw_msg(1))
    trash_run(archive, client)
    real_search = client.search

    def search(criteria):
        if criteria[0] == "HEADER":
            raise imap_mod.IMAPClient.Error("BAD charset")
        return real_search(criteria)

    client.search = search
    res = undo_run(make_backend(client), archive, "20261204-100000", "undo-1")
    assert len(res.not_found) == 1
    assert client.commands == []


def test_undo_ignores_a_different_message_with_the_same_message_id(archive):
    client = FakeIMAPClient()
    client.add("INBOX", raw_msg(1, size=5000))
    trash_run(archive, client)
    # un altro messaggio con lo stesso Message-ID ma contenuto diverso (es. dalla lista)
    other = raw_msg(2, mid="<m1@example.com>")
    client.add("INBOX", other)

    res = undo_run(make_backend(client), archive, "20261204-100000", "undo-1")

    assert (len(res.restored), len(res.already_there)) == (1, 0)
    assert client.contents("INBOX") == sorted([raw_msg(1, size=5000), other])
    assert client.contents(TRASH) == []


def test_restore_ignores_a_different_message_with_the_same_message_id(archive):
    client = FakeIMAPClient()
    client.add("INBOX", raw_msg(1, size=5000))
    trash_run(archive, client)
    client.folders[TRASH]["msgs"].clear()
    other = raw_msg(2, mid="<m1@example.com>")
    client.add("INBOX", other)

    items, _ = items_for_run(archive, "20261204-100000")
    res = restore_items(make_backend(client), archive, items, "restore-1")

    assert (len(res.restored), len(res.already_there)) == (1, 0)
    assert client.contents("INBOX") == sorted([raw_msg(1, size=5000), other])


def test_non_ascii_message_id_is_unsearchable(archive):
    client = FakeIMAPClient()
    client.add("INBOX", raw_msg(1, mid="<\u00e8@example.com>"))
    client.add("INBOX", raw_msg(2))
    trash_run(archive, client)

    res = undo_run(make_backend(client), archive, "20261204-100000", "undo-1")

    assert [m.message_id for m in res.unsearchable] == ["<\u00e8@example.com>"]
    assert [m.message_id for m in res.restored] == ["<m2@example.com>"]


def test_restore_to_a_missing_folder_is_reported(archive, cli_env, capsys):
    client = cli_env
    client.add("INBOX", raw_msg(1))
    trash_run(archive, client, run_id="r1")
    client.folders[TRASH]["msgs"].clear()

    assert cli.main(["restore", "--run", "r1", "--folder", "Nessuna", *ACCOUNT, "--yes"]) == 1
    err = capsys.readouterr().err
    assert "Nessuna" in err and "rifiutato dal server" in err
    assert client.appends == []
    assert archive.restored_move_ids() == set()


def test_undo_with_missing_origin_folder_is_reported(archive, cli_env, capsys):
    client = cli_env
    client.add("INBOX", raw_msg(1))
    client.add("Sent", raw_msg(2))
    trash_run(archive, client, run_id="r1")
    trash_run(archive, client, run_id="r1", direction=Direction.SENT)
    del client.folders["Sent"]  # la cartella d'origine non esiste più

    assert cli.main(["undo", "r1", *ACCOUNT, "--yes"]) == 1
    captured = capsys.readouterr()
    assert "Sent" in captured.err and "non accessibile" in captured.err
    assert "1 messaggi riportati" in captured.out
    assert client.contents("INBOX") == [raw_msg(1)]
    assert client.contents(TRASH) == [raw_msg(2)]  # resta nel Cestino, nessun traceback


@pytest.mark.parametrize("command", ["move", "copy"])
def test_undo_rejected_group(archive, cli_env, capsys, command):
    client = cli_env
    client.add("INBOX", raw_msg(1))
    client.add("Sent", raw_msg(2))
    trash_run(archive, client, "r1")
    trash_run(archive, client, "r1", Direction.SENT)
    if command == "copy":
        client.capabilities = {"UIDPLUS"}
    original = getattr(client, command)

    def reject(uids, dest):
        if dest == "INBOX":
            raise imap_mod.IMAPClient.Error("quota exceeded")
        return original(uids, dest)

    setattr(client, command, reject)
    assert cli.main(["undo", "r1", *ACCOUNT, "--yes"]) == 1
    output = capsys.readouterr()
    assert "quota exceeded" in output.err
    assert "1 non spostati" in output.out
    assert client.contents("Sent") == [raw_msg(2)]
    assert client.contents(TRASH) == [raw_msg(1)]
    assert archive.runs()[0].restored == 1


def test_cli_unsearchable(archive, cli_env, capsys):
    for mid in ("", "<è@example.com>"):
        cli_env.add("INBOX", raw_msg(1, mid))
    trash_run(archive, cli_env, "r1")
    assert cli.main(["undo", "r1", *ACCOUNT, "--yes"]) == 0
    out = capsys.readouterr().out
    assert "2 senza Message-ID cercabile" in out
    assert "restore --run r1" in out
    assert "svuotato?" not in out


@pytest.mark.parametrize("offset", [0, 100])
def test_restore_partial_copies(archive, offset):
    client = FakeIMAPClient()
    for _ in range(2):
        client.add("INBOX", raw_msg(1))
    trash_run(archive, client, "r1")
    client.add("INBOX", raw_msg(1))
    fetch = client.fetch

    def approximate(uids, items):
        data = fetch(uids, items)
        for row in data.values():
            row[b"RFC822.SIZE"] += offset
        return data

    client.fetch = approximate
    items, _ = items_for_run(archive, "r1")
    res = restore_items(make_backend(client), archive, items, "restore")
    assert res.already_there == items
    assert not client.appends


def test_restore_same_size_collision_for_group(archive):
    client = FakeIMAPClient()
    for _ in range(2):
        client.add("INBOX", raw_msg(1))
    trash_run(archive, client, "r1")
    client.add("INBOX", raw_msg(2, mid="<m1@example.com>"))
    items, _ = items_for_run(archive, "r1")
    res = restore_items(make_backend(client), archive, items, "restore")
    assert len(res.restored) == 1
    assert raw_msg(1) in client.contents("INBOX")


def test_restore_folder_lost_before_hash_check(archive):
    client = FakeIMAPClient()
    client.add("INBOX", raw_msg(1))
    trash_run(archive, client, "r1")
    client.add("INBOX", raw_msg(1, size=1))

    def disappear(folder, readonly):

        def reject(folder, readonly):
            raise imap_mod.IMAPClient.Error("access denied")

        client.on_select = reject

    client.on_select = disappear
    items, _ = items_for_run(archive, "r1")
    res = restore_items(make_backend(client), archive, items, "restore")
    assert "access denied" in res.invalid[0][1]
    assert not client.appends


@pytest.mark.parametrize("undo", [False, True])
@pytest.mark.parametrize("failure", ["move", "delete_messages", "uid_expunge", "search"])
def test_partial_move_is_not_journaled(archive, undo, failure):
    client = FakeIMAPClient()
    backend = make_backend(client)
    for n in (1, 2):
        client.add("INBOX", raw_msg(n))
    if undo:
        trash_run(archive, client, "r1")
    else:
        messages = backend.scan(Direction.RECEIVED, None)
        backup_messages(backend, archive, messages)

    if failure in ("move", "search"):
        move = client.move

        def partial(uids, dest):
            move(uids[:1], dest)
            raise imap_mod.IMAPClient.Error("MOVE failed")

        client.move = partial
        if failure == "search":
            search = client.search

            def reject_uid(criteria):
                if criteria[0] == "UID":
                    raise imap_mod.IMAPClient.Error("SEARCH failed")
                return search(criteria)

            client.search = reject_uid
    else:
        client.capabilities = {"UIDPLUS"}

        def reject(uids):
            raise imap_mod.IMAPClient.Error("cleanup failed")

        setattr(client, failure, reject)

    if undo:
        result = undo_run(backend, archive, "r1", "undo")
        assert not result.restored and not archive.restored_move_ids()
        errors = result.folder_errors
    else:
        result = move_to_trash(backend, archive, messages, TRASH, "r1")
        assert not result.moved and not archive.moves("r1")
        errors = result.errors
    assert "failed" in errors[0]
    if failure == "move":
        assert [m.uid for m in result.uncertain] == [1]
        assert [m.uid for m in result.not_moved] == [2]
    else:
        assert len(result.uncertain) == 2 and not result.not_moved
        if failure == "search":
            assert "SEARCH failed" in errors[0] and "MOVE failed" in errors[0]
        else:
            assert "COPY riuscita" in errors[0]
            assert len(client.contents(TRASH)) == len(client.contents("INBOX")) == 2


def test_restore_singleton_collision_after_duplicate_group(archive):
    client = FakeIMAPClient()
    a = raw_msg(1)
    b = raw_msg(2, mid=header_mid(a))
    assert len(a) == len(b)
    for raw in (a, a, b):
        client.add("INBOX", raw)
    trash_run(archive, client, "r1")
    for _ in range(2):
        client.add("INBOX", a)
    items, _ = items_for_run(archive, "r1")
    result = restore_items(make_backend(client), archive, items, "restore")
    assert len(result.restored) == 1
    assert client.contents("INBOX") == sorted([a, a, b])

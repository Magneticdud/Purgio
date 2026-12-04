"""Scan, backup, trash e undo contro un server IMAP vero (in CI: GreenMail).

Questi test vengono SALTATI se il server non risponde, quindi in locale `uv run pytest` non
richiede nulla. Per provarli:

    docker run --rm -p 3143:3143 \
        -e GREENMAIL_OPTS='-Dgreenmail.setup.test.imap -Dgreenmail.hostname=0.0.0.0 \
        -Dgreenmail.users=purgio:secret@localhost' greenmail/standalone:2.1.3
    uv run pytest -m integration -v

Variabili d'ambiente (tra parentesi il valore predefinito):
PURGIO_TEST_IMAP_HOST (127.0.0.1), PURGIO_TEST_IMAP_PORT (3143), PURGIO_TEST_IMAP_USER
(purgio), PURGIO_TEST_IMAP_PASSWORD (secret), PURGIO_TEST_IMAP_SSL (0: 1 per IMAPS),
PURGIO_TEST_IMAP_REQUIRED (0: con 1 il server mancante fa fallire i test invece di saltarli).
Il server deve avere la casella di prova: i test SVUOTANO INBOX, Sent e Trash.
Protezioni: un host non di loopback viene rifiutato salvo PURGIO_TEST_IMAP_ALLOW_REMOTE=1, e
se una cartella contiene messaggi il cui Message-ID non finisce in `@purgio.test` (cioè non
creati da questi test) la fixture fallisce senza cancellare niente.
"""

from __future__ import annotations

import contextlib
import ipaddress
import os
from datetime import datetime, timedelta

import pytest
from imapclient import IMAPClient

from purgio.core import imap as imap_module
from purgio.core.backend import MoveError
from purgio.core.backup import Archive, backup_messages
from purgio.core.cleanup import Criteria, move_to_trash, select_candidates
from purgio.core.imap import ImapBackend
from purgio.core.models import Direction
from purgio.core.restore import items_for_run, restore_items, undo_run
from purgio.core.rules import Rules, build_plan

pytestmark = pytest.mark.integration

HOST = os.environ.get("PURGIO_TEST_IMAP_HOST", "127.0.0.1")
PORT = int(os.environ.get("PURGIO_TEST_IMAP_PORT", "3143"))
USER = os.environ.get("PURGIO_TEST_IMAP_USER", "purgio")
PASSWORD = os.environ.get("PURGIO_TEST_IMAP_PASSWORD", "secret")
SSL = os.environ.get("PURGIO_TEST_IMAP_SSL", "0") not in ("0", "", "false", "no")

# In CI il server c'è sempre: se non risponde il test deve fallire, non essere saltato.
REQUIRED = os.environ.get("PURGIO_TEST_IMAP_REQUIRED", "0") not in ("0", "", "false", "no")

ALLOW_REMOTE = os.environ.get("PURGIO_TEST_IMAP_ALLOW_REMOTE", "0") not in ("0", "", "false", "no")
TEST_DOMAIN = "@purgio.test"

FOLDERS = ("INBOX", "Sent", "Trash")
OLD = datetime(2020, 1, 2, 3, 4, 5).astimezone()
BODY = "x" * 2000


def raw_msg(n: int, subject: str | None = None, sender: str | None = None) -> bytes:
    return (
        f"From: Tizio <{sender or f'tizio{n}@example.com'}>\r\n"
        "To: purgio@localhost\r\n"
        f"Subject: {subject or f'prova {n}'}\r\n"
        f"Message-ID: <it{n}@purgio.test>\r\n"
        "\r\n"
        f"{BODY} corpo {n}\r\n"
    ).encode()


def _is_loopback(host: str) -> bool:
    if host == "localhost":
        return True
    try:
        return ipaddress.ip_address(host).is_loopback
    except ValueError:
        return False


def _connect() -> IMAPClient:
    client = IMAPClient(HOST, port=PORT, ssl=SSL, timeout=15)
    client.login(USER, PASSWORD)
    return client


def _empty(client: IMAPClient, folder: str) -> None:
    client.select_folder(folder)
    uids = client.search(["ALL"])
    if uids:
        client.delete_messages(uids)
        client.expunge()


def _check_only_test_messages(client: IMAPClient, folder: str) -> None:
    """Fallisce se la cartella contiene qualcosa che non è stato creato dai test."""
    client.select_folder(folder, readonly=True)
    uids = client.search(["ALL"])
    data = client.fetch(uids, [b"ENVELOPE"]) if uids else {}
    foreign = []
    for uid, d in data.items():
        mid = d[b"ENVELOPE"].message_id
        if not (mid or b"").decode(errors="replace").endswith(f"{TEST_DOMAIN}>"):
            foreign.append((uid, mid))
    if foreign:
        pytest.fail(
            f"la cartella {folder!r} contiene messaggi non creati dai test "
            f"(Message-ID senza {TEST_DOMAIN}): {foreign[:3]}. Non la svuoto."
        )


@pytest.fixture(autouse=True)
def no_retry_delay(monkeypatch):
    """Le attese di _fetch tra un tentativo e l'altro non servono ai test."""
    monkeypatch.setattr(imap_module, "RETRY_DELAY", 0)


@pytest.fixture
def client():
    if not _is_loopback(HOST) and not ALLOW_REMOTE:
        pytest.fail(
            f"host {HOST!r} non di loopback: i test svuotano INBOX, Sent e Trash. "
            "Per usarlo davvero imposta PURGIO_TEST_IMAP_ALLOW_REMOTE=1."
        )
    try:
        c = _connect()
    except Exception as e:  # noqa: BLE001 - qualunque problema di rete/login: niente server
        if REQUIRED:
            pytest.fail(f"server IMAP di prova richiesto ma non raggiungibile: {e}")
        pytest.skip(f"server IMAP di prova non raggiungibile ({HOST}:{PORT}): {e}")
    existing = {name for _f, _d, name in c.list_folders()}
    for folder in FOLDERS:
        if folder in existing:
            _check_only_test_messages(c, folder)
    for folder in FOLDERS:
        if folder not in existing:
            c.create_folder(folder)
        _empty(c, folder)
    yield c
    for folder in FOLDERS:
        _empty(c, folder)
    c.logout()


def hide_capabilities(client: IMAPClient, *hidden: str) -> None:
    """Fa credere a Purgio che il server non abbia certe estensioni (MOVE, UIDPLUS)."""
    real = client.has_capability
    client.has_capability = lambda cap: False if cap.upper() in hidden else real(cap)


@pytest.fixture
def backend(client):
    b = ImapBackend(HOST, USER, PASSWORD, PORT, client=client)
    yield b
    # il logout lo fa la fixture `client`


@pytest.fixture
def archive(tmp_path):
    a = Archive(tmp_path / "nas", f"{USER}@{HOST}", tmp_path / "idx.sqlite3")
    yield a
    a.close()


def add(client: IMAPClient, folder: str, raw: bytes, flags=(), when=OLD) -> None:
    client.append(folder, raw, flags=flags, msg_time=when)


def mids(client: IMAPClient, folder: str) -> list[str]:
    client.select_folder(folder, readonly=True)
    uids = client.search(["ALL"])
    data = client.fetch(uids, [b"ENVELOPE"]) if uids else {}
    return sorted(d[b"ENVELOPE"].message_id.decode() for d in data.values())


def flags_of(client: IMAPClient, folder: str) -> list[tuple[bytes, ...]]:
    """FLAGS di tutti i messaggi, come li vede il server."""
    client.select_folder(folder, readonly=True)
    return sorted(tuple(f) for f in client.get_flags(client.search(["ALL"])).values())


def require(client: IMAPClient, cap: str) -> None:
    """Capability mancante: in CI (REQUIRED) è un fallimento, altrimenti si salta."""
    if client.has_capability(cap):
        return
    if REQUIRED:
        pytest.fail(f"il server di prova non annuncia {cap}")
    pytest.skip(f"il server non annuncia {cap}")


def trash_all(backend, archive, run_id="run1"):
    msgs = backend.scan(Direction.RECEIVED, None)
    backup_messages(backend, archive, msgs)
    sel = select_candidates(msgs, Criteria(min_size=1000, older_than_days=30))
    return msgs, sel, move_to_trash(backend, archive, sel.candidates, "Trash", run_id)


def test_scan_reads_metadata_without_marking_seen(client, backend):
    add(client, "INBOX", raw_msg(1), flags=["\\Flagged"])
    add(client, "INBOX", raw_msg(2))
    add(client, "Sent", raw_msg(3))
    received = backend.scan(Direction.RECEIVED, None)
    sent = backend.scan(Direction.SENT, None)
    assert sorted(m.message_id for m in received) == ["<it1@purgio.test>", "<it2@purgio.test>"]
    assert [m.message_id for m in sent] == ["<it3@purgio.test>"]
    first = next(m for m in received if m.message_id == "<it1@purgio.test>")
    assert first.flagged
    assert first.size >= len(BODY)
    assert first.sender == "tizio1@example.com"
    assert first.date.year == 2020
    assert all(not m.seen for m in received)
    assert backend.scan(Direction.RECEIVED, OLD.date() + timedelta(days=10)) == []
    assert backend.trash_folder() == "Trash"


@pytest.mark.parametrize("hidden", [(), ("MOVE",)], ids=["nativo", "copy+uid-expunge"])
def test_scan_backup_trash_undo(client, backend, archive, hidden):
    if hidden:
        require(client, "UIDPLUS")  # il ripiego COPY + UID EXPUNGE ne ha bisogno
    else:
        require(client, "MOVE")  # la variante nativa deve usare davvero MOVE
    hide_capabilities(client, *hidden)
    if not hidden:
        assert client.has_capability("MOVE")
    for n in (1, 2, 3):
        add(client, "INBOX", raw_msg(n))
    add(client, "INBOX", raw_msg(4, "Fattura 4"))  # protetto dal filtro sull'oggetto

    msgs = backend.scan(Direction.RECEIVED, None)
    backup_messages(backend, archive, msgs)
    # il backup scarica i corpi con BODY.PEEK: sul server nessun \\Seen
    assert all(b"\\Seen" not in f for f in flags_of(client, "INBOX"))
    sel = select_candidates(msgs, Criteria(min_size=1000, older_than_days=30))
    result = move_to_trash(backend, archive, sel.candidates, "Trash", "run1")
    assert len(msgs) == 4
    assert len(sel.candidates) == 3 and len(sel.protected) == 1
    assert len(result.moved) == 3 and not result.unverified and not result.not_moved
    assert mids(client, "INBOX") == ["<it4@purgio.test>"]
    assert mids(client, "Trash") == [f"<it{n}@purgio.test>" for n in (1, 2, 3)]
    # ogni messaggio spostato ha la copia verificata in archivio
    assert all(archive.verified(m) for m in result.moved)

    undone = undo_run(backend, archive, "run1", "undo1")
    assert len(undone.restored) == 3 and undone.error is None
    assert not undone.not_found and not undone.not_moved
    assert mids(client, "INBOX") == [f"<it{n}@purgio.test>" for n in (1, 2, 3, 4)]
    assert mids(client, "Trash") == []

    # un secondo undo non trova più nulla da fare
    again = undo_run(backend, archive, "run1", "undo2")
    assert not again.restored and len(again.already_undone) == 3


def test_trash_refused_without_move_and_uidplus(client, backend, archive):
    hide_capabilities(client, "MOVE", "UIDPLUS")
    add(client, "INBOX", raw_msg(1))
    msgs = backend.scan(Direction.RECEIVED, None)
    backup_messages(backend, archive, msgs)
    with pytest.raises(MoveError):
        move_to_trash(backend, archive, msgs, "Trash", "run1")
    assert mids(client, "INBOX") == ["<it1@purgio.test>"]
    assert mids(client, "Trash") == []


def test_uidvalidity_mismatch_moves_nothing(client, backend):
    """UIDVALIDITY diverso da quello della scansione: non si sposta nulla.

    Si cancella e ricrea davvero una cartella dedicata. GreenMail però usa i secondi
    epoch come UIDVALIDITY, quindi entro lo stesso secondo restituisce di solito lo
    stesso valore: in quel caso (il più frequente in CI) si ripiega su un valore
    inventato, e il test prova il confronto di Purgio con la SELECT, non il cambio
    reale lato server.
    """
    folder = "PurgioUV"
    if client.folder_exists(folder):  # resto di una run interrotta su un server persistente
        client.delete_folder(folder)
    client.create_folder(folder)
    try:
        add(client, folder, raw_msg(1))
        old = client.select_folder(folder, readonly=True)[b"UIDVALIDITY"]
        uid = client.search(["ALL"])[0]
        client.delete_folder(folder)
        client.create_folder(folder)
        add(client, folder, raw_msg(1))
        new = client.select_folder(folder, readonly=True)[b"UIDVALIDITY"]
        stale = old if new != old else new + 1  # vecchio valore (o, se uguale, uno inventato)
        with pytest.raises(MoveError, match="UIDVALIDITY"):
            backend.move(folder, stale, [uid], "Trash")
        assert mids(client, folder) == ["<it1@purgio.test>"]
        assert mids(client, "Trash") == []
    finally:
        with contextlib.suppress(Exception):  # non coprire l'errore del test
            client.delete_folder(folder)


def test_message_deleted_between_scan_and_backup_fetch(client, backend, archive):
    """Messaggio cancellato dopo la scansione e prima del FETCH del backup.

    Non riproduce il caso Zoho (intero UID FETCH che fallisce con un UID sparito): la
    divisione del blocco è coperta da tests/test_analysis.py. Qui si verifica che il
    messaggio sparito venga contato come mancante e mai spostato senza copia.
    """
    for n in (1, 2, 3):
        add(client, "INBOX", raw_msg(n))
    msgs = backend.scan(Direction.RECEIVED, None)
    gone = next(m for m in msgs if m.message_id == "<it2@purgio.test>")
    client.select_folder("INBOX")
    client.delete_messages([gone.uid])
    client.expunge()

    stats = backup_messages(backend, archive, msgs)
    assert stats.saved == 2 and stats.missing == 1
    assert not archive.has(gone)

    # senza copia in archivio il messaggio sparito non viene nemmeno proposto allo spostamento
    result = move_to_trash(backend, archive, msgs, "Trash", "run1")
    assert len(result.moved) + len(result.unverified) + len(result.not_moved) == 3
    assert gone in result.unverified
    assert mids(client, "Trash") == ["<it1@purgio.test>", "<it3@purgio.test>"]


def test_restore_from_backup_after_trash_emptied(client, backend, archive):
    add(client, "INBOX", raw_msg(1), flags=["\\Answered", "\\Seen"])
    _msgs, _sel, result = trash_all(backend, archive)
    assert len(result.moved) == 1
    _empty(client, "Trash")  # il Cestino viene svuotato: undo non trova più niente
    undone = undo_run(backend, archive, "run1", "undo1")
    assert len(undone.not_found) == 1 and not undone.restored

    items, problems = items_for_run(archive, "run1")
    assert not problems
    restored = restore_items(backend, archive, items, "restore1")
    assert len(restored.restored) == 1 and not restored.invalid
    assert mids(client, "INBOX") == ["<it1@purgio.test>"]
    (again,) = backend.scan(Direction.RECEIVED, None)
    assert {"\\Answered", "\\Seen"} <= set(again.flags)
    assert again.date.year == 2020  # INTERNALDATE conservata


def test_rules_whitelist_redlist_and_protections(client, backend, archive):
    """Le regole scelgono cosa spostare; lista bianca, stella e parole protette restano."""
    add(client, "INBOX", raw_msg(1, sender="capo@cliente.example"))  # lista bianca
    add(client, "INBOX", raw_msg(2, sender="news@shop.example"), when=datetime.now().astimezone())
    add(client, "INBOX", raw_msg(3, "Il tuo ordine", sender="news@shop.example"))  # protetto
    add(client, "INBOX", raw_msg(4, sender="news@shop.example"), flags=["\\Flagged"])
    add(client, "INBOX", raw_msg(5))  # regola base
    rules = Rules(
        min_size=1000,
        older_than_days=30,
        whitelist=("*@cliente.example",),
        redlist=("news@shop.example",),
    )
    msgs = backend.scan(Direction.RECEIVED, None)
    plan = build_plan(msgs, rules)
    assert sorted(m.message_id for m in plan.candidates) == [
        "<it2@purgio.test>",  # recente, ma in lista rossa
        "<it5@purgio.test>",
    ]
    assert len(plan.kept) == 1 and len(plan.protected) == 2

    backup_messages(backend, archive, plan.candidates)
    result = move_to_trash(backend, archive, plan.candidates, "Trash", "run1")
    assert len(result.moved) == 2 and not result.unverified and not result.not_moved
    assert mids(client, "INBOX") == [f"<it{n}@purgio.test>" for n in (1, 3, 4)]
    assert mids(client, "Trash") == ["<it2@purgio.test>", "<it5@purgio.test>"]

from datetime import date, datetime

from imapclient.response_types import Address, Envelope

from purgio.cli import months_ago
from purgio.core.analysis import by_correspondent, human_size, largest
from purgio.core.imap import _to_message, decode_mime
from purgio.core.models import Direction, MessageInfo


def msg(uid, size, direction=Direction.RECEIVED, sender="", recipients=(), flags=()):
    return MessageInfo(
        folder="INBOX",
        uid=uid,
        uidvalidity=1,
        direction=direction,
        date=datetime(2026, 1, 1),
        size=size,
        subject=f"m{uid}",
        sender=sender,
        recipients=tuple(recipients),
        flags=frozenset(flags),
    )


def test_largest_orders_by_size():
    msgs = [msg(1, 10), msg(2, 300), msg(3, 50)]
    assert [m.uid for m in largest(msgs, 2)] == [2, 3]


def test_by_correspondent_merges_received_and_sent():
    msgs = [
        msg(1, 100, sender="tizio@example.com"),
        msg(2, 200, sender="TIZIO@example.com", flags=["\\Seen"]),
        msg(3, 50, Direction.SENT, recipients=["tizio@example.com", "me@example.com"]),
        msg(4, 1000, sender="caio@example.com"),
    ]
    groups = by_correspondent(msgs, own_addresses=["me@example.com"])
    assert [g.address for g in groups] == ["caio@example.com", "tizio@example.com"]
    tizio = groups[1]
    assert (tizio.total_size, tizio.received, tizio.sent, tizio.unread_received) == (350, 2, 1, 1)
    assert tizio.domain == "example.com"


def test_human_size():
    assert human_size(512) == "512 B"
    assert human_size(1536) == "1.5 KB"
    assert human_size(5 * 1024**3) == "5.0 GB"


def test_months_ago_clamps_day():
    assert months_ago(6, date(2026, 12, 4)) == date(2026, 6, 4)
    assert months_ago(1, date(2026, 3, 31)) == date(2026, 2, 28)
    assert months_ago(13, date(2026, 1, 15)) == date(2024, 12, 15)


def test_decode_mime():
    assert decode_mime(b"=?UTF-8?B?Q2lhbyDDqA==?=") == "Ciao è"
    assert decode_mime(None) == ""


def test_to_message_from_envelope():
    env = Envelope(
        date=datetime(2026, 5, 1),
        subject=b"Fattura",
        from_=(Address(b"Tizio", None, b"Tizio", b"Example.com"),),
        sender=None,
        reply_to=None,
        to=(Address(None, None, b"me", b"example.com"),),
        cc=None,
        bcc=None,
        in_reply_to=None,
        message_id=b"<abc@example.com>",
    )
    data = {
        b"ENVELOPE": env,
        b"RFC822.SIZE": 4096,
        b"INTERNALDATE": datetime(2026, 5, 2),
        b"FLAGS": (b"\\Seen", b"\\Flagged"),
    }
    m = _to_message("INBOX", 7, 42, Direction.RECEIVED, data)
    assert m.sender == "tizio@example.com"
    assert m.recipients == ("me@example.com",)
    assert m.flagged and m.seen
    assert m.size == 4096
    assert m.message_id == "<abc@example.com>"
    assert m.correspondents == ("tizio@example.com",)


def test_to_message_keeps_every_from_address():
    """Con più indirizzi nel From contano tutti (la lista bianca deve vederli)."""
    env = Envelope(
        date=datetime(2026, 5, 1),
        subject=b"x",
        from_=(
            Address(None, None, b"news", b"red.it"),
            Address(None, None, b"Capo", b"Cliente.it"),
        ),
        sender=None,
        reply_to=None,
        to=None,
        cc=None,
        bcc=None,
        in_reply_to=None,
        message_id=None,
    )
    m = _to_message("INBOX", 1, 1, Direction.RECEIVED, {b"ENVELOPE": env})
    assert m.sender == "news@red.it"
    assert m.correspondents == ("news@red.it", "capo@cliente.it")


class FlakyClient:
    """Simula Zoho: il FETCH fallisce per intero se il blocco contiene l'UID 13."""

    def __init__(self, bad=13):
        self.bad = bad
        self.calls = 0

    def fetch(self, uids, items):
        from imapclient import IMAPClient

        self.calls += 1
        if self.bad in uids:
            raise IMAPClient.Error("UID FETCH failed")
        return {u: {b"RFC822.SIZE": u} for u in uids}


def test_fetch_isolates_bad_message(monkeypatch):
    from purgio.core import imap

    monkeypatch.setattr(imap, "RETRY_DELAY", 0)
    backend = imap.ImapBackend.__new__(imap.ImapBackend)
    backend.client = FlakyClient()
    backend.skipped = {}
    got = backend._fetch("INBOX", list(range(1, 21)), [b"RFC822.SIZE"])
    assert sorted(got) == [u for u in range(1, 21) if u != 13]
    assert backend.skipped == {"INBOX": [13]}


def test_fetch_does_not_split_on_disconnect(monkeypatch):
    import pytest
    from imapclient import IMAPClient

    from purgio.core import imap

    class Dead:
        def fetch(self, uids, items):
            raise IMAPClient.AbortError("socket closed")

    backend = imap.ImapBackend.__new__(imap.ImapBackend)
    backend.client = Dead()
    backend.skipped = {}
    with pytest.raises(IMAPClient.AbortError):
        backend._fetch("INBOX", [1, 2, 3], [b"RFC822.SIZE"])

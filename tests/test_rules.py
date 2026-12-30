"""Regole di pulizia: lista bianca/rossa, scadenze per corrispondente, protezioni, plan."""

from datetime import datetime

import pytest

from purgio import cli
from purgio.core.cleanup import Criteria, select_candidates
from purgio.core.models import Direction, MessageInfo
from purgio.core.rules import (
    Rules,
    build_plan,
    group_plan,
    is_generic_domain,
    normalize_pattern,
)

MB = 1024 * 1024
NOW = datetime(2026, 12, 4)
OLD = datetime(2024, 1, 1)
RECENT = datetime(2026, 11, 20)


def msg(
    uid,
    size_mb=30,
    sender="c@example.com",
    date=OLD,
    subject="scan",
    flags=(),
    direction=Direction.RECEIVED,
    recipients=(),
    folder="INBOX",
):
    return MessageInfo(
        folder=folder,
        uid=uid,
        uidvalidity=1,
        direction=direction,
        date=date,
        size=int(size_mb * MB),
        subject=subject,
        sender=sender,
        recipients=tuple(recipients),
        flags=frozenset(flags),
        message_id=f"<{uid}@x>",
    )


def uids(plan):
    return sorted(m.uid for m in plan.candidates)


# --- pattern e indice delle regole ---


@pytest.mark.parametrize(
    ("raw", "norm"),
    [("Capo@Example.COM", "capo@example.com"), (" *@Cliente.it ", "*@cliente.it")],
)
def test_normalize_pattern(raw, norm):
    assert normalize_pattern(raw) == norm


@pytest.mark.parametrize(
    "bad", ["example.com", "@example.com", "*@*.example.com", "a*@example.com", "a b@x.it", "a@x"]
)
def test_normalize_pattern_rejects_typos(bad):
    with pytest.raises(ValueError):
        normalize_pattern(bad)


def test_exact_address_wins_over_domain():
    rules = Rules(whitelist=("*@cliente.it",), redlist=("noreply@cliente.it",))
    assert rules.rule_for("NoReply@cliente.it").kind.value == "redlist"
    assert rules.rule_for("mario@cliente.it").kind.value == "whitelist"
    assert rules.rule_for("mario@altro.it") is None
    assert rules.rule_for("mario@sub.cliente.it") is None  # niente sottodomini impliciti


def test_same_pattern_in_two_lists_is_an_error():
    with pytest.raises(ValueError, match="sia in"):
        Rules(whitelist=("a@x.it",), redlist=("A@x.it",))


# --- regola base: senza regole è identica a select_candidates ---


def test_without_rules_matches_select_candidates():
    msgs = [
        msg(1, 30),
        msg(2, 50),
        msg(3, 5),  # troppo piccolo
        msg(4, 80, date=RECENT),  # troppo recente
        msg(5, 40, subject="Fattura n. 12"),
        msg(6, 40, flags=["\\Flagged"]),
        msg(7, 25),
    ]
    for target in (None, 60 * MB):
        crit = Criteria(min_size=20 * MB, older_than_days=365, target_bytes=target)
        sel = select_candidates(msgs, crit, NOW)
        plan = build_plan(msgs, Rules(), NOW, target_bytes=target)
        assert [m.uid for m in plan.candidates] == [m.uid for m in sel.candidates]
        assert plan.protected == sel.protected
        assert all(p.reason == "regola base" and not p.by_rule for p in plan.to_trash)


# --- lista bianca ---


def test_whitelist_address_and_domain_are_never_proposed():
    msgs = [
        msg(1, sender="capo@ditta.it"),
        msg(2, sender="mario@cliente.it"),
        msg(3, sender="altro@example.com"),
    ]
    rules = Rules(whitelist=("Capo@ditta.it", "*@cliente.it"))
    plan = build_plan(msgs, rules, NOW)
    assert uids(plan) == [3]
    assert sorted(p for _m, p in plan.kept) == ["*@cliente.it", "capo@ditta.it"]


def test_whitelist_wins_on_sent_mail_with_any_whitelisted_recipient():
    m = msg(
        1,
        direction=Direction.SENT,
        sender="io@me.it",
        recipients=("news@shop.example", "capo@ditta.it"),
    )
    rules = Rules(whitelist=("capo@ditta.it",), redlist=("news@shop.example",))
    plan = build_plan([m], rules, NOW)
    assert plan.candidates == [] and len(plan.kept) == 1


# --- lista rossa ---


def test_redlist_ignores_size_and_age_but_not_protections():
    msgs = [
        msg(1, 0.01, sender="news@shop.example", date=RECENT),  # piccolo e recente: va
        msg(2, 0.01, sender="news@shop.example", subject="Il tuo ordine è partito"),
        msg(3, 0.01, sender="news@shop.example", flags=["\\Flagged"]),
        msg(4, 0.01, sender="x@notifiche.example"),
    ]
    rules = Rules(redlist=("news@shop.example", "*@notifiche.example"))
    plan = build_plan(msgs, rules, NOW)
    assert uids(plan) == [1, 4]
    assert all(p.by_rule for p in plan.to_trash)
    assert plan.to_trash[0].reason.startswith("lista rossa")
    assert sorted(r for _m, r in plan.protected) == ["con stella", "oggetto contiene «ordine»"]


def test_configurable_keywords_protect_rule_matches_too():
    rules = Rules(redlist=("*@shop.example",), keywords=("rogito",))
    msgs = [
        msg(1, sender="a@shop.example", subject="Rogito"),
        msg(2, sender="a@shop.example", subject="Fattura"),  # non più protetta
    ]
    plan = build_plan(msgs, rules, NOW)
    assert uids(plan) == [2]
    assert [r for _m, r in plan.protected] == ["oggetto contiene «rogito»"]


def test_redlist_counts_toward_target_and_is_always_included():
    msgs = [msg(1, 50, sender="news@shop.example"), msg(2, 30), msg(3, 20)]
    rules = Rules(min_size=MB, redlist=("news@shop.example",))
    plan = build_plan(msgs, rules, NOW, target_bytes=60 * MB)
    assert uids(plan) == [1, 2]  # 50 dalla lista rossa, poi 30 → oltre i 60


def test_mixed_recipients_redlist_and_unknown_fall_back_to_base_rule():
    small = msg(
        1,
        0.01,
        direction=Direction.SENT,
        sender="io@me.it",
        recipients=("news@shop.example", "tizio@altro.example"),
    )
    plan = build_plan([small], Rules(redlist=("news@shop.example",)), NOW)
    assert plan.candidates == []  # tizio non ha regole: decide la regola base, troppo piccolo


def test_own_address_does_not_block_rules():
    m = msg(
        1,
        0.01,
        direction=Direction.SENT,
        sender="io@me.it",
        recipients=("io@me.it", "news@shop.example"),
    )
    plan = build_plan([m], Rules(redlist=("news@shop.example",)), NOW, own_addresses=["IO@me.it"])
    assert uids(plan) == [1]


# --- elimina dopo X giorni / tieni solo le ultime N ---


def test_delete_after_days_replaces_base_rule():
    msgs = [
        msg(1, 0.01, sender="bot@notifiche.example", date=datetime(2026, 10, 1)),  # 64 giorni
        msg(2, 0.01, sender="bot@notifiche.example", date=RECENT),
        msg(3, 50, sender="arch@studio.example", date=datetime(2025, 6, 1)),  # base: sì
        msg(4, 50, sender="arch@studio.example", date=datetime(2025, 6, 1)),
    ]
    rules = Rules(delete_after_days={"*@notifiche.example": 30, "arch@studio.example": 730})
    plan = build_plan(msgs[:2], rules, NOW)
    assert uids(plan) == [1]
    assert plan.to_trash[0].reason == "più vecchio di 30 giorni (*@notifiche.example)"
    # una regola che dice "non ancora" protegge anche dalla regola base
    assert build_plan(msgs[2:], rules, NOW).candidates == []
    assert uids(build_plan(msgs[2:], Rules(), NOW)) == [3, 4]


def test_keep_last_keeps_newest_n_per_correspondent():
    msgs = [
        msg(i, 0.01, sender="report@fornitore.example", date=datetime(2026, i, 1))
        for i in range(1, 8)
    ]
    msgs.append(msg(99, 0.01, sender="altro@fornitore.example", date=datetime(2020, 1, 1)))
    plan = build_plan(msgs, Rules(keep_last={"report@fornitore.example": 3}), NOW)
    assert uids(plan) == [1, 2, 3, 4]  # tenuti 5, 6, 7; "altro" non ha la regola


def test_keep_last_domain_counts_per_address():
    msgs = [
        msg(1, 0.01, sender="a@f.example", date=datetime(2026, 1, 1)),
        msg(2, 0.01, sender="a@f.example", date=datetime(2026, 2, 1)),
        msg(3, 0.01, sender="b@f.example", date=datetime(2026, 1, 1)),
    ]
    plan = build_plan(msgs, Rules(keep_last={"*@f.example": 1}), NOW)
    assert uids(plan) == [1]


# --- raggruppamento dell'anteprima ---


def test_generic_domains():
    assert is_generic_domain("gmail.com") and is_generic_domain("Yahoo.it")
    assert is_generic_domain("hotmail.co.uk") and is_generic_domain("libero.it")
    assert not is_generic_domain("ditta.it") and not is_generic_domain("live-events.com")
    assert not is_generic_domain("outlook.azienda.it") and not is_generic_domain("live.ditta.com")
    assert is_generic_domain("yahoo.com.br")


def test_group_plan_by_domain_or_address_sorted_by_size():
    msgs = [
        msg(1, 30, sender="a@ditta.it"),
        msg(2, 30, sender="b@ditta.it"),
        msg(3, 50, sender="tizio@gmail.com"),
        msg(4, 20, sender="caio@gmail.com"),
        msg(5, 25, direction=Direction.SENT, sender="io@me.it", recipients=("x@z.example",)),
    ]
    plan = build_plan(msgs, Rules(), NOW, own_addresses=["io@me.it"])
    groups = group_plan(plan.to_trash, own_addresses=["io@me.it"])
    assert [(g.key, g.by_domain, len(g.items)) for g in groups] == [
        ("ditta.it", True, 2),
        ("tizio@gmail.com", False, 1),
        ("z.example", True, 1),
        ("caio@gmail.com", False, 1),
    ]
    assert sum(g.size for g in groups) == plan.total  # ogni messaggio in un solo gruppo


# --- CLI: plan è solo anteprima, trash applica le regole ---


class FakeBackend:
    instances: list = []

    def __init__(self, messages, trash="Cestino"):
        self.messages = messages
        self.trash = trash
        self.moves = []
        self.skipped = {}
        self.closed = False

    def scan(self, direction, since):
        return [m for m in self.messages if m.direction is direction]

    def folder_for(self, direction):
        return "INBOX" if direction is Direction.RECEIVED else "Sent"

    def fetch_raw(self, folder, uids):
        for uid in uids:
            yield uid, f"raw {folder} {uid}".encode()

    def trash_folder(self):
        return self.trash

    def move(self, folder, uidvalidity, uids, dest):
        self.moves.append((folder, list(uids), dest))
        return list(uids)

    def append(self, *a, **k):  # pragma: no cover - non deve mai essere chiamato
        raise AssertionError("append inatteso")

    def close(self):
        self.closed = True


CONFIG = """
[account.lavoro]
host = "imap.example"
user = "io@me.it"
archive = "{archive}"

[rules]
min_size_mb = 10
older_than_days = 30
whitelist = ["*@cliente.it"]
redlist = ["news@shop.example"]
add_protected_keywords = ["rogito"]
"""


@pytest.fixture
def setup(tmp_path, monkeypatch):
    archive = tmp_path / "nas"
    archive.mkdir()
    config = tmp_path / "config.toml"
    config.write_text(CONFIG.format(archive=archive))
    monkeypatch.setenv("PURGIO_PASSWORD", "x")
    monkeypatch.setenv("XDG_DATA_HOME", str(tmp_path / "data"))
    messages = [
        msg(1, 50, sender="mario@cliente.it"),  # lista bianca
        msg(2, 0.01, sender="news@shop.example", date=RECENT),  # lista rossa
        msg(3, 15, sender="tizio@gmail.com"),  # regola base del file (≥10 MB, >30 gg)
        msg(4, 15, sender="tizio@gmail.com", subject="Rogito casa"),  # parola aggiunta
        msg(5, 15, sender="tizio@gmail.com", subject="Fattura"),  # parola predefinita
        msg(6, 15, sender="tizio@gmail.com", flags=["\\Flagged"]),
        msg(7, 5, sender="tizio@gmail.com"),  # sotto i 10 MB
    ]
    backend = FakeBackend(messages)
    monkeypatch.setattr("purgio.core.imap.ImapBackend", lambda *a, **k: backend)
    return config, backend


def test_plan_is_preview_only(setup, capsys):
    config, backend = setup
    assert cli.main(["plan", "--config", str(config)]) == 0
    out = capsys.readouterr().out
    assert backend.moves == [] and backend.closed
    assert "2 messaggi → Cestino" in out
    assert "tizio@gmail.com" in out and "shop.example" in out
    assert "In lista bianca, mai proposti: 1" in out
    assert "Protetti, non verranno toccati: 3" in out
    assert "nessuna modifica" in out


def test_plan_cli_options_override_file(setup, capsys):
    config, _backend = setup
    assert cli.main(["plan", "--config", str(config), "--min-size-mb", "1"]) == 0
    assert "3 messaggi → Cestino" in capsys.readouterr().out  # anche il 7 (5 MB)


def test_plan_has_no_yes_option(setup):
    config, _backend = setup
    with pytest.raises(SystemExit):
        cli.main(["plan", "--config", str(config), "--yes"])


def test_trash_without_yes_moves_nothing(setup, capsys):
    config, backend = setup
    assert cli.main(["trash", "--config", str(config)]) == 0
    assert backend.moves == []
    assert "[lista rossa (news@shop.example)]" in capsys.readouterr().out


def test_trash_yes_applies_rules_and_keeps_protections(setup):
    config, backend = setup
    assert cli.main(["trash", "--config", str(config), "--yes"]) == 0
    assert backend.moves == [("INBOX", [2, 3], "Cestino")]


def test_rules_read_even_when_cli_is_complete(setup, tmp_path):
    """--host/--user/--to tutti dati: per trash il file va letto lo stesso (lista bianca)."""
    config, backend = setup
    args = ["trash", "--config", str(config), "--host", "imap.example", "--user", "io@me.it"]
    args += ["--to", str(tmp_path / "nas"), "--yes"]
    assert cli.main(args) == 0
    assert backend.moves == [("INBOX", [2, 3], "Cestino")]


def test_broken_config_stops_trash_even_with_complete_cli(setup, tmp_path, capsys):
    config, backend = setup
    config.write_text(config.read_text() + "\n[[[")
    args = ["trash", "--config", str(config), "--host", "h", "--user", "u"]
    args += ["--to", str(tmp_path / "nas"), "--yes"]
    assert cli.main(args) == 2
    assert "TOML non valido" in capsys.readouterr().err
    assert backend.moves == []


# --- correzioni dalla review della PR #27 ---


def test_keep_last_counts_received_and_sent_separately():
    """Le risposte inviate più recenti non devono far cestinare tutti i report ricevuti."""
    me = "io@me.it"
    received = [
        msg(i, 0.01, sender="report@f.example", date=datetime(2026, i, 1)) for i in (1, 2, 3)
    ]
    sent = [
        msg(
            10 + i,
            0.01,
            sender=me,
            direction=Direction.SENT,
            recipients=("report@f.example",),
            date=datetime(2026, 5 + i, 1),
            folder="Sent",
        )
        for i in (1, 2)
    ]
    plan = build_plan(
        received + sent, Rules(keep_last={"report@f.example": 2}), NOW, own_addresses=[me]
    )
    assert uids(plan) == [1]  # restano gli ultimi 2 ricevuti (2, 3) e le 2 inviate


@pytest.mark.parametrize("protection", ["star", "keyword"])
def test_protections_hold_on_keep_last_and_delete_after(protection):
    kw = {"flags": ["\\Flagged"]} if protection == "star" else {"subject": "Fattura marzo"}
    msgs = [
        msg(1, 0.01, sender="r@keep.example", date=datetime(2026, 1, 1), **kw),
        msg(2, 0.01, sender="r@keep.example", date=datetime(2026, 2, 1)),
        msg(3, 0.01, sender="r@keep.example", date=datetime(2026, 3, 1)),
        msg(4, 0.01, sender="bot@old.example", date=datetime(2025, 1, 1), **kw),
        msg(5, 0.01, sender="bot@old.example", date=datetime(2025, 1, 2)),
    ]
    rules = Rules(keep_last={"r@keep.example": 1}, delete_after_days={"*@old.example": 30})
    plan = build_plan(msgs, rules, NOW)
    assert uids(plan) == [2, 5]
    assert sorted(m.uid for m, _r in plan.protected) == [1, 4]


@pytest.mark.parametrize(
    ("keyword", "subject"),
    [
        ("c++", "Corso C++ avanzato"),
        ("#urgente", "Re: #urgente rinnovo"),
        ("(riservato)", "Bilancio (riservato)"),
        ("€", "Rimborso 30 €"),
        ("€", "Rimborso 30€"),
    ],
)
def test_keywords_with_symbols_protect(keyword, subject):
    m = msg(1, 50, sender="news@shop.example", subject=subject)
    plan = build_plan([m], Rules(redlist=("news@shop.example",), keywords=(keyword,)), NOW)
    assert plan.candidates == []
    assert plan.protected[0][1] == f"oggetto contiene «{keyword}»"


def test_keyword_boundaries_still_hold_for_words():
    m = msg(1, 50, subject="Ordinetto di prova")  # "ordine" non è una parola intera qui
    assert uids(build_plan([m], Rules(keywords=("ordine",)), NOW)) == [1]


def test_whitelist_wins_on_any_from_address():
    m = MessageInfo(
        folder="INBOX",
        uid=1,
        uidvalidity=1,
        direction=Direction.RECEIVED,
        date=OLD,
        size=50 * MB,
        subject="scan",
        sender="news@red.it",
        senders=("news@red.it", "capo@cliente.it"),
    )
    rules = Rules(whitelist=("*@cliente.it",), redlist=("news@red.it",))
    plan = build_plan([m], rules, NOW)
    assert plan.candidates == [] and plan.kept[0][1] == "*@cliente.it"


def test_group_of_sent_mail_prefers_company_recipient_in_header_order():
    m = msg(
        1,
        30,
        direction=Direction.SENT,
        sender="io@me.it",
        recipients=("zeta@ditta.it", "amico@gmail.com", "alfa@altra.example"),
    )
    plan = build_plan([m], Rules(), NOW, own_addresses=["io@me.it"])
    groups = group_plan(plan.to_trash, own_addresses=["io@me.it"])
    # non il CC Gmail (primo in ordine alfabetico) né l'ultimo: il primo destinatario aziendale
    assert [(g.key, g.by_domain) for g in groups] == [("ditta.it", True)]
    only_generic = msg(2, 30, direction=Direction.SENT, recipients=("b@gmail.com", "a@libero.it"))
    plan = build_plan([only_generic], Rules(), NOW)
    assert [g.key for g in group_plan(plan.to_trash)] == ["b@gmail.com"]


def test_older_than_days_from_cli_is_validated(setup, capsys):
    config, _backend = setup
    with pytest.raises(SystemExit):
        cli.main(["plan", "--config", str(config), "--older-than-days", "1000000"])
    assert "36500" in capsys.readouterr().err


def test_target_gb_help_says_it_limits_only_the_base_rule(capsys):
    with pytest.raises(SystemExit):
        cli.main(["trash", "--help"])
    out = " ".join(capsys.readouterr().out.split())
    assert "lista rossa" in out and "solo la regola base" in out


def test_plan_and_trash_say_which_rules_they_use(setup, capsys, tmp_path):
    config, _backend = setup
    assert cli.main(["plan", "--config", str(config)]) == 0
    assert "Regole: solo [rules]" in capsys.readouterr().out  # «lavoro» non ha regole proprie
    config.write_text(config.read_text() + '\n[account.lavoro.rules]\nredlist = ["x@y.it"]\n')
    assert cli.main(["trash", "--config", str(config)]) == 0
    assert "Regole: [rules] + account «lavoro»" in capsys.readouterr().out
    # un'altra casella: le regole di «lavoro» non la seguono, e lo dice
    other = ["--user", "altro@me.it", "--host", "imap.example", "--to", str(tmp_path / "nas")]
    assert cli.main(["trash", "--config", str(config), *other]) == 0
    assert "Regole: solo [rules] (nessun account" in capsys.readouterr().out
    assert cli.main(["plan", "--config", str(config), "--user", "altro@me.it"]) == 0
    assert "Regole: solo [rules] (nessun account" in capsys.readouterr().out


def test_annual_groups():
    from purgio.core.rules import annual_groups

    rules = Rules(whitelist=("*@example.com", "*@other.it"))
    a = msg(1, size_mb=1)
    b = msg(2, direction=Direction.SENT, recipients=["a@EXAMPLE.com"], date=datetime(2025, 5, 1))
    messages = [
        a,
        b,
        msg(3, flags=[r"\Flagged"]),
        msg(4, subject="fattura"),
        msg(5, date=RECENT),
        msg(6, sender="a@other.it"),
        msg(7, date=datetime.min),
    ]
    assert annual_groups(messages, rules, "*@example.com", RECENT, "me@local.it") == {
        2024: [a],
        2025: [b],
    }


def test_archive_cli(tmp_path, monkeypatch):
    from unittest.mock import Mock, call

    from purgio.core.imap import ImapBackend

    config = tmp_path / "config.toml"
    config.write_text(
        '[account.a]\nhost="imap.test"\nuser="me@test.it"\n'
        '[account.a.rules]\nwhitelist=["*@example.com"]\n'
    )
    client = Mock()
    client.list_folders.return_value = [([], b".", "INBOX")]
    client.folder_exists.side_effect = [True, False]
    backend = ImapBackend("host", "user", "pw", client=client)
    backend.scan = Mock(side_effect=[[msg(1)], [], [msg(1)], []])
    backend.move = Mock(return_value=[1])
    archive = Mock()
    archive.has.return_value = True
    archive.verified.return_value = "digest"
    monkeypatch.setattr(cli, "open_archive", lambda args: archive)
    monkeypatch.setattr(cli, "get_password", lambda *args: "pw")
    monkeypatch.setattr("purgio.core.imap.ImapBackend", lambda *args, **kwargs: backend)
    args = ["archive", "--config", str(config), "--older-than-days", "0", "--domain", "example.com"]
    assert cli.main(args) == 0
    client.create_folder.assert_not_called()
    backend.move.assert_not_called()
    assert cli.main(args + ["--yes", "--to", str(tmp_path)]) == 0
    assert client.create_folder.call_args_list == [call("Archivio.2024")]
    backend.move.assert_called_once_with("INBOX", 1, [1], "Archivio.2024")
    assert archive.record_move.call_args.args[-1] == "Archivio.2024"

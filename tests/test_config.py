"""Configurazione account: risoluzione, precedenza della riga di comando, errori."""

import pytest

from purgio import cli
from purgio.config import ConfigError, default_config_path, load_accounts, resolve

TWO = """
[account.lavoro]
host = "imappro.zoho.eu"
user = "a@example.com"
archive = "/mnt/nas/posta"
port = 143

[account.casa]
host = "imap.example.org"
user = "b@example.org"
archive = "/tmp/casa"
"""
ONE = """
[account.lavoro]
host = "imappro.zoho.eu"
user = "a@example.com"
archive = "/mnt/nas/posta"
"""


def write(tmp_path, text):
    p = tmp_path / "config.toml"
    p.write_text(text)
    return p


EMPTY = {"host": None, "user": None, "archive": None, "port": None}


def test_single_account_is_default(tmp_path):
    out = resolve(dict(EMPTY), None, write(tmp_path, ONE))
    assert out == {
        "host": "imappro.zoho.eu",
        "user": "a@example.com",
        "archive": "/mnt/nas/posta",
        "port": 993,
    }


def test_account_by_name_and_file_port(tmp_path):
    out = resolve(dict(EMPTY), "lavoro", write(tmp_path, TWO))
    assert out["port"] == 143 and out["user"] == "a@example.com"


def test_cli_wins_over_file(tmp_path):
    cli_vals = dict(EMPTY, host="altro.example", archive="/x", port=1993)
    out = resolve(cli_vals, "lavoro", write(tmp_path, TWO))
    assert (out["host"], out["user"], out["archive"], out["port"]) == (
        "altro.example",
        "a@example.com",
        "/x",
        1993,
    )


def test_default_account_key(tmp_path):
    out = resolve(dict(EMPTY), None, write(tmp_path, 'default_account = "casa"\n' + TWO))
    assert out["user"] == "b@example.org"


def test_ambiguous_without_choice(tmp_path):
    with pytest.raises(ConfigError, match="--account"):
        resolve(dict(EMPTY), None, write(tmp_path, TWO))


def test_unknown_account(tmp_path):
    with pytest.raises(ConfigError, match="«nope».*casa, lavoro"):
        resolve(dict(EMPTY), "nope", write(tmp_path, TWO))


def test_unknown_default_account(tmp_path):
    with pytest.raises(ConfigError, match="default_account"):
        resolve(dict(EMPTY), None, write(tmp_path, 'default_account = "x"\n' + TWO))


def test_missing_file_with_account(tmp_path):
    with pytest.raises(ConfigError, match="non trovato"):
        resolve(dict(EMPTY), "lavoro", tmp_path / "no.toml")


def test_missing_default_file_asks_for_options(tmp_path, monkeypatch):
    monkeypatch.setenv("PURGIO_CONFIG", str(tmp_path / "no.toml"))
    with pytest.raises(ConfigError, match="--host, --user, --to"):
        resolve(dict(EMPTY), None, None)


def test_missing_file_ok_when_cli_is_complete(tmp_path, monkeypatch):
    monkeypatch.setenv("PURGIO_CONFIG", str(tmp_path / "no.toml"))
    full = {"host": "h", "user": "u", "archive": "/a", "port": None}
    assert resolve(full, None, None)["port"] == 993


def test_complete_cli_ignores_broken_file(tmp_path):
    full = {"host": "h", "user": "u", "archive": "/a", "port": 1}
    assert resolve(full, None, write(tmp_path, "non toml [[["))["host"] == "h"


def test_incomplete_account_reports_missing(tmp_path):
    text = '[account.x]\nhost = "h"\nuser = "u"\n'
    with pytest.raises(ConfigError, match="mancano --to"):
        resolve(dict(EMPTY), None, write(tmp_path, text))
    out = resolve(dict(EMPTY, archive="/a"), None, write(tmp_path, text))
    assert out["archive"] == "/a"


def test_scan_does_not_need_archive(tmp_path):
    text = '[account.x]\nhost = "h"\nuser = "u"\n'
    out = resolve({"host": None, "user": None, "port": None}, None, write(tmp_path, text))
    assert "archive" not in out and out["host"] == "h"


def test_password_in_file_is_refused(tmp_path):
    with pytest.raises(ConfigError, match="password"):
        load_accounts(write(tmp_path, ONE + 'password = "segreta"\n'))


def test_invalid_toml_and_unknown_keys(tmp_path):
    with pytest.raises(ConfigError, match="TOML non valido"):
        load_accounts(write(tmp_path, "[[["))
    with pytest.raises(ConfigError, match="sconosciute: hots"):
        load_accounts(write(tmp_path, '[account.x]\nhots = "h"\n'))
    with pytest.raises(ConfigError, match="sconosciute: accounts"):
        load_accounts(write(tmp_path, "[accounts.x]\n"))
    with pytest.raises(ConfigError, match="port"):
        load_accounts(write(tmp_path, '[account.x]\nport = "993"\n'))


def test_rules_tables_do_not_disturb_accounts(tmp_path):
    text = ONE + "\n[account.lavoro.rules]\nmin_size_mb = 5\n\n[rules]\nolder_than_days = 90\n"
    accounts, _ = load_accounts(write(tmp_path, text))
    assert accounts["lavoro"].host == "imappro.zoho.eu"


RULES = """
[rules]
min_size_mb = 10
older_than_days = 90
whitelist = ["Capo@Example.com", "*@cliente.it"]
redlist = ["news@shop.example"]
add_protected_keywords = ["rogito"]

[rules.delete_after_days]
"*@notifiche.example" = 30

[rules.keep_last]
"report@fornitore.example" = 5

[account.lavoro.rules]
min_size_mb = 2.5
whitelist = ["socio@ditta.it"]
redlist = ["*@cliente.it"]
protected_keywords = ["contratto"]
"""


def rules_for(tmp_path, text, requested="lavoro", cli_vals=None):
    out = resolve(dict(cli_vals or EMPTY), requested, write(tmp_path, text), with_rules=True)
    return out["rules"]


def test_global_rules_merged_with_account(tmp_path):
    r = rules_for(tmp_path, TWO + RULES)
    assert r.min_size == int(2.5 * 1024 * 1024)  # dall'account
    assert r.older_than_days == 90  # globale
    assert r.keywords == ("contratto", "rogito")  # sostituite dall'account, più quelle aggiunte
    assert set(r.whitelist) == {"capo@example.com", "socio@ditta.it"}
    # l'account sposta *@cliente.it dalla lista bianca globale alla sua lista rossa
    assert set(r.redlist) == {"news@shop.example", "*@cliente.it"}
    assert r.delete_after_days == {"*@notifiche.example": 30}
    assert r.keep_last == {"report@fornitore.example": 5}
    # l'altro account vede solo le regole globali
    casa = rules_for(tmp_path, TWO + RULES, requested="casa")
    assert casa.min_size == 10 * 1024 * 1024 and "*@cliente.it" in casa.whitelist
    assert "fattura" in casa.keywords and "rogito" in casa.keywords


def test_no_config_file_gives_default_rules(tmp_path, monkeypatch):
    monkeypatch.setenv("PURGIO_CONFIG", str(tmp_path / "no.toml"))
    full = {"host": "h", "user": "u", "archive": "/a", "port": None}
    r = resolve(full, None, None, with_rules=True)["rules"]
    assert r.whitelist == () and r.min_size == 20 * 1024 * 1024 and "fattura" in r.keywords


def test_complete_cli_picks_rules_of_matching_account(tmp_path):
    full = {"host": "imap.example.org", "user": "B@example.org", "archive": "/a", "port": None}
    r = rules_for(
        tmp_path,
        TWO + RULES.replace("account.lavoro.rules", "account.casa.rules"),
        requested=None,
        cli_vals=full,
    )
    assert "socio@ditta.it" in r.whitelist
    other = dict(full, host="altro.example")
    r = rules_for(tmp_path, TWO + RULES, requested=None, cli_vals=other)
    assert "socio@ditta.it" not in r.whitelist  # nessun account corrisponde: solo globali
    assert "*@cliente.it" in r.whitelist
    # nemmeno l'unico account o il predefinito: le sue liste non vanno su un'altra casella
    one = ONE + RULES
    r = rules_for(tmp_path, 'default_account = "lavoro"\n' + one, None, other)
    assert "socio@ditta.it" not in r.whitelist
    same = dict(full, host="IMAPPRO.zoho.eu", user="a@example.com")
    r = rules_for(tmp_path, one, None, same)  # host confrontato senza maiuscole
    assert "socio@ditta.it" in r.whitelist


def test_rules_only_file_works_with_complete_cli(tmp_path):
    full = {"host": "h", "user": "u", "archive": "/a", "port": None}
    r = rules_for(tmp_path, '[rules]\nredlist = ["a@b.it"]\n', requested=None, cli_vals=full)
    assert r.redlist == ("a@b.it",)


def test_complete_cli_without_rules_still_ignores_broken_file(tmp_path):
    full = {"host": "h", "user": "u", "archive": "/a", "port": None}
    path = write(tmp_path, "[[[")
    assert "rules" not in resolve(full, None, path)
    with pytest.raises(ConfigError, match="TOML non valido"):
        resolve(full, None, path, with_rules=True)


@pytest.mark.parametrize(
    ("text", "error"),
    [
        ("[rules]\nwhitelst = []\n", "sconosciute: whitelst"),
        ('[rules]\nwhitelist = "a@b.it"\n', "elenco di stringhe"),
        ('[rules]\nwhitelist = ["example.com"]\n', "non è un indirizzo"),
        ('[rules]\nredlist = ["a*@b.it"]\n', "solo come"),
        ('[rules]\nmin_size_mb = "20"\n', "min_size_mb deve essere un numero"),
        ("[rules]\nmin_size_mb = -1\n", "almeno 0"),
        ("[rules]\nolder_than_days = 1.5\n", "intero"),
        ("[rules]\nolder_than_days = true\n", "intero"),
        ('[rules]\nprotected_keywords = [""]\n', "parola vuota"),
        ('[rules]\ndelete_after_days = ["a@b.it"]\n', "tabella"),
        ('[rules.delete_after_days]\n"a@b.it" = 0\n', "almeno 1"),
        ('[rules.keep_last]\n"a@b.it" = "5"\n', "intero"),
        ('[rules]\nwhitelist = ["a@b.it"]\nredlist = ["A@b.it"]\n', "sia in whitelist"),
        ('[rules]\nredlist = ["a@b.it"]\n[rules.keep_last]\n"a@b.it" = 3\n', "sia in"),
        ('[account.x.rules]\nredlist = ["nope"]\n', r"\[account\.x\.rules\]"),
        ("rules = 3\n", "tabella"),
        ("[rules]\nprotected_keywords = []\n", "vuoto"),
        ("[rules]\nmin_size_mb = nan\n", "finito"),
        ("[rules]\nmin_size_mb = inf\n", "finito"),
        ('[rules.keep_last]\n"A@x.it" = 1\n"a@x.it" = 2\n', "due volte"),
    ],
)
def test_invalid_rules_are_refused(tmp_path, text, error):
    with pytest.raises(ConfigError, match=error):
        load_accounts(write(tmp_path, text))


def test_default_path_uses_env_then_platformdirs(tmp_path, monkeypatch):
    monkeypatch.setenv("PURGIO_CONFIG", str(tmp_path / "c.toml"))
    assert default_config_path() == tmp_path / "c.toml"
    monkeypatch.delenv("PURGIO_CONFIG")
    assert default_config_path().name == "config.toml"
    assert default_config_path().parent.name == "purgio"


def test_main_fills_args_from_config(tmp_path, monkeypatch):
    path = write(tmp_path, TWO)
    seen = {}
    monkeypatch.setattr(cli, "cmd_runs", lambda a: seen.update(vars(a)) or 0)
    code = cli.main(["runs", "--config", str(path), "--account", "casa", "--host", "x.example"])
    assert code == 0
    assert (seen["host"], seen["user"], seen["to"]) == ("x.example", "b@example.org", "/tmp/casa")


def test_main_reports_config_error(tmp_path, capsys):
    code = cli.main(["scan", "--config", str(tmp_path / "no.toml")])
    assert code == 2
    assert "Errore:" in capsys.readouterr().err


def test_explicit_missing_config_is_reported_even_with_complete_cli(tmp_path):
    full = {"host": "h", "user": "u", "archive": "/a", "port": None}
    with pytest.raises(ConfigError, match="non trovato"):
        resolve(full, None, tmp_path / "no.toml")


def test_empty_values_and_port_range(tmp_path):
    with pytest.raises(ConfigError, match="host è vuoto"):
        load_accounts(write(tmp_path, '[account.x]\nhost = ""\n'))
    with pytest.raises(ConfigError, match="fuori intervallo"):
        load_accounts(write(tmp_path, "[account.x]\nport = 70000\n"))
    with pytest.raises(ConfigError, match="fuori intervallo"):
        load_accounts(write(tmp_path, "[account.x]\nport = 0\n"))


def test_relative_archive_is_relative_to_config_file(tmp_path, monkeypatch):
    sub = tmp_path / "conf"
    sub.mkdir()
    monkeypatch.chdir(tmp_path)
    accounts, _ = load_accounts(write(sub, '[account.x]\narchive = "posta"\n'))
    assert accounts["x"].archive == str(sub / "posta")
    accounts, _ = load_accounts(write(sub, '[account.x]\narchive = "/abs/posta"\n'))
    assert accounts["x"].archive == "/abs/posta"


# --- quali regole valgono per quale casella (review della PR #27) ---

LAVORO_RULES = """
[account.lavoro]
host = "imappro.zoho.eu"
user = "io@ditta.it"
archive = "/mnt/nas/posta"
port = 1993

[account.lavoro.rules]
whitelist = ["capo@cliente.it"]
redlist = ["fornitore@x.it"]
"""


def test_default_account_rules_not_applied_to_another_mailbox(tmp_path):
    """--user di un'altra casella: la lista rossa di «lavoro» non deve seguirla."""
    cli_vals = dict(EMPTY, user="altro@ditta.it", archive="/nas")
    out = resolve(cli_vals, None, write(tmp_path, LAVORO_RULES), with_rules=True)
    assert out["host"] == "imappro.zoho.eu"  # host e porta vengono comunque dall'account
    assert out["rules"].redlist == () and out["rules"].whitelist == ()
    assert out["rules_source"].startswith("solo [rules]")
    assert "altro@ditta.it" in out["rules_source"]


def test_explicit_account_with_another_user_is_an_error(tmp_path):
    cli_vals = dict(EMPTY, user="altro@ditta.it")
    with pytest.raises(ConfigError, match="altra casella"):
        resolve(cli_vals, "lavoro", write(tmp_path, LAVORO_RULES), with_rules=True)


def test_explicit_account_with_host_alias_keeps_its_rules(tmp_path):
    cli_vals = dict(EMPTY, host="imap.zoho.eu")
    out = resolve(cli_vals, "lavoro", write(tmp_path, LAVORO_RULES), with_rules=True)
    assert out["rules"].whitelist == ("capo@cliente.it",)
    assert out["rules_source"] == "[rules] + account «lavoro»"


@pytest.mark.parametrize("requested_host", ["imap.zoho.eu", None])
def test_host_alias_does_not_silently_drop_account_whitelist(tmp_path, requested_host):
    full = {"host": "imap.zoho.eu", "user": "io@ditta.it", "archive": "/nas", "port": None}
    if requested_host is None:  # stessa cosa con CLI parziale e account implicito
        full = dict(EMPTY, host="imap.zoho.eu")
    with pytest.raises(ConfigError, match="--account lavoro"):
        resolve(full, None, write(tmp_path, LAVORO_RULES), with_rules=True)


def test_complete_cli_match_is_normalized_and_uses_account_port(tmp_path):
    full = {"host": " IMAPPRO.zoho.eu. ", "user": " Io@Ditta.IT", "archive": "/nas", "port": None}
    out = resolve(full, None, write(tmp_path, LAVORO_RULES), with_rules=True)
    assert out["rules"].whitelist == ("capo@cliente.it",)
    assert out["port"] == 1993


def test_duplicate_accounts_for_same_mailbox_are_ambiguous(tmp_path):
    dup = LAVORO_RULES + '\n[account.copia]\nhost = "imappro.zoho.eu"\nuser = "IO@ditta.it"\n'
    full = {"host": "imappro.zoho.eu", "user": "io@ditta.it", "archive": "/nas", "port": None}
    with pytest.raises(ConfigError, match="lavoro, copia|copia, lavoro"):
        resolve(full, None, write(tmp_path, dup), with_rules=True)


def test_rules_source_without_file(tmp_path, monkeypatch):
    monkeypatch.setenv("PURGIO_CONFIG", str(tmp_path / "no.toml"))
    full = {"host": "h", "user": "u", "archive": "/a", "port": None}
    assert "predefinite" in resolve(full, None, None, with_rules=True)["rules_source"]


@pytest.mark.parametrize(
    "text",
    [
        "[rules]\nolder_than_days = 1000000\n",
        '[rules.delete_after_days]\n"a@b.it" = 99999999999\n',
    ],
)
def test_huge_days_are_a_config_error(tmp_path, text):
    with pytest.raises(ConfigError, match="al massimo 36500"):
        load_accounts(write(tmp_path, text))


def test_account_rules_require_user(tmp_path):
    path = tmp_path / "config.toml"
    path.write_text("[account.casa.rules]\nmin_size_mb = 10")
    with pytest.raises(ConfigError, match="richiede user"):
        load_accounts(path)


@pytest.mark.parametrize("command", ["plan", "trash"])
@pytest.mark.parametrize("option,value", [("--target-gb", "0"), ("--min-size-mb", "-1")])
def test_invalid_size(command, option, value, capsys):
    with pytest.raises(SystemExit) as exc:
        cli.build_parser().parse_args([command, option, value])
    assert exc.value.code == 2
    assert option in capsys.readouterr().err

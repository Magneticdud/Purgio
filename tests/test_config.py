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


def test_rules_tables_are_reserved(tmp_path):
    text = ONE + "\n[account.lavoro.rules]\nmin_size_mb = 5\n\n[rules]\nolder_than_days = 90\n"
    accounts, _ = load_accounts(write(tmp_path, text))
    assert accounts["lavoro"].host == "imappro.zoho.eu"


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

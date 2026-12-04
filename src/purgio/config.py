"""File di configurazione degli account (TOML): ``~/.config/purgio/config.toml``.

Esempio::

    default_account = "lavoro"      # facoltativo; non serve se l'account è uno solo

    [account.lavoro]
    host = "imappro.zoho.eu"
    user = "tu@example.com"
    port = 993                      # facoltativo
    archive = "/mnt/nas/posta"

La password non va MAI nel file: resta nel portachiavi di sistema (o in PURGIO_PASSWORD).

Spazio riservato alle regole di pulizia (vedi issue #5): ``[rules]`` globale e
``[account.NOME.rules]`` per account. Per ora sono accettate ma ignorate.
"""

from __future__ import annotations

import os
import tomllib
from dataclasses import dataclass
from pathlib import Path

CONFIG_ENV = "PURGIO_CONFIG"
TOP_LEVEL_KEYS = {"default_account", "account", "rules"}
ACCOUNT_KEYS = {"host", "user", "port", "archive", "rules"}


class ConfigError(Exception):
    """Configurazione assente, malformata o ambigua: il messaggio è per l'utente."""


@dataclass(frozen=True)
class Account:
    name: str
    host: str | None = None
    user: str | None = None
    port: int | None = None
    archive: str | None = None


def default_config_path() -> Path:
    env = os.environ.get(CONFIG_ENV)
    if env:
        return Path(env).expanduser()
    from platformdirs import user_config_path

    return user_config_path("purgio") / "config.toml"


def load_accounts(path: Path) -> tuple[dict[str, Account], str | None]:
    """Legge il file: (account per nome, nome dell'account predefinito esplicito o None)."""
    try:
        with path.open("rb") as f:
            data = tomllib.load(f)
    except tomllib.TOMLDecodeError as e:
        raise ConfigError(f"{path}: TOML non valido ({e})") from e
    except OSError as e:
        raise ConfigError(f"{path}: impossibile leggerlo ({e.strerror or e})") from e

    unknown = set(data) - TOP_LEVEL_KEYS
    if unknown:
        raise ConfigError(f"{path}: chiavi sconosciute: {', '.join(sorted(unknown))}")
    raw_accounts = data.get("account", {})
    if not isinstance(raw_accounts, dict):
        raise ConfigError(f"{path}: «account» deve essere una tabella [account.NOME]")

    accounts: dict[str, Account] = {}
    for name, raw in raw_accounts.items():
        if not isinstance(raw, dict):
            raise ConfigError(f"{path}: [account.{name}] deve essere una tabella")
        if "password" in raw:
            raise ConfigError(
                f"{path}: [account.{name}] contiene «password»: non va scritta nel file, "
                "Purgio la chiede e la tiene nel portachiavi (o in PURGIO_PASSWORD)"
            )
        bad = set(raw) - ACCOUNT_KEYS
        if bad:
            raise ConfigError(
                f"{path}: [account.{name}] chiavi sconosciute: {', '.join(sorted(bad))}"
            )
        for key in ("host", "user", "archive"):
            if key not in raw:
                continue
            if not isinstance(raw[key], str):
                raise ConfigError(f"{path}: [account.{name}] {key} deve essere una stringa")
            if not raw[key].strip():
                raise ConfigError(f"{path}: [account.{name}] {key} è vuoto")
        port = raw.get("port")
        if port is not None and (isinstance(port, bool) or not isinstance(port, int)):
            raise ConfigError(f"{path}: [account.{name}] port deve essere un numero")
        if port is not None and not 1 <= port <= 65535:
            raise ConfigError(f"{path}: [account.{name}] port fuori intervallo (1-65535): {port}")
        archive = raw.get("archive")
        if archive is not None:
            # un percorso relativo vale rispetto alla cartella del file, non a quella corrente
            archive_path = Path(archive).expanduser()
            if not archive_path.is_absolute():
                archive_path = path.parent / archive_path
            archive = str(archive_path)
        accounts[name] = Account(name, raw.get("host"), raw.get("user"), port, archive)

    default = data.get("default_account")
    if default is not None and not isinstance(default, str):
        raise ConfigError(f"{path}: default_account deve essere una stringa")
    return accounts, default


def pick_account(
    accounts: dict[str, Account], default: str | None, requested: str | None, path: Path
) -> Account:
    names = ", ".join(sorted(accounts)) or "nessuno"
    if requested is not None:
        if requested not in accounts:
            raise ConfigError(
                f"Account «{requested}» non presente in {path} (disponibili: {names})"
            )
        return accounts[requested]
    if default is not None:
        if default not in accounts:
            raise ConfigError(
                f"default_account «{default}» non presente in {path} (disponibili: {names})"
            )
        return accounts[default]
    if len(accounts) == 1:
        return next(iter(accounts.values()))
    if not accounts:
        raise ConfigError(f"Nessun account in {path}")
    raise ConfigError(
        f"{len(accounts)} account in {path} ({names}): scegline uno con --account "
        "oppure imposta default_account"
    )


def resolve(
    cli: dict[str, object], requested: str | None, config_path: Path | None
) -> dict[str, object]:
    """Valori finali per host/user/port/archive: la riga di comando vince sul file.

    ``cli`` contiene i valori passati da riga di comando (None se assenti). Il file viene
    letto solo se serve: se tutto è già dato e nessun --account è richiesto, non si tocca.
    """
    explicit_path = config_path is not None
    path = config_path or default_config_path()
    needed = [k for k in ("host", "user", "archive") if k in cli]
    complete = all(cli.get(k) for k in needed)
    out = dict(cli)
    if complete and requested is None:
        if explicit_path and not path.is_file():
            raise ConfigError(f"File di configurazione non trovato: {path}")
        return _finish(out)
    if not path.is_file():
        if requested is not None or explicit_path:
            raise ConfigError(f"File di configurazione non trovato: {path}")
        missing = [k for k in needed if not cli.get(k)]
        raise ConfigError(
            f"Mancano {_flags(missing)}: "
            f"passali da riga di comando oppure crea {path} (vedi README)"
        )
    accounts, default = load_accounts(path)
    acc = pick_account(accounts, default, requested, path)
    for key in ("host", "user", "port", "archive"):
        if key in out and out[key] is None:
            out[key] = getattr(acc, key)
    missing = [k for k in needed if not out.get(k)]
    if missing:
        raise ConfigError(
            f"Account «{acc.name}»: mancano {_flags(missing)} (né in {path} né da riga di comando)"
        )
    return _finish(out)


def _flags(keys: list[str]) -> str:
    """Nomi delle opzioni da riga di comando per i campi mancanti (archive → --to)."""
    return ", ".join("--" + ("to" if k == "archive" else k) for k in keys)


def _finish(values: dict[str, object]) -> dict[str, object]:
    if "port" in values and values["port"] is None:
        values["port"] = 993
    return values

"""File di configurazione degli account (TOML): ``~/.config/purgio/config.toml``.

Esempio::

    default_account = "lavoro"      # facoltativo; non serve se l'account è uno solo

    [account.lavoro]
    host = "imappro.zoho.eu"
    user = "tu@example.com"
    port = 993                      # facoltativo
    archive = "/mnt/nas/posta"

La password non va MAI nel file: resta nel portachiavi di sistema (o in PURGIO_PASSWORD).

Regole di pulizia (usate da ``purgio plan`` e ``purgio trash``): ``[rules]`` vale per
tutti gli account, ``[account.NOME.rules]`` la completa per un account::

    [rules]
    min_size_mb = 20                # regola base: almeno 20 MB…
    older_than_days = 365           # …e più vecchio di un anno
    whitelist = ["capo@example.com", "*@cliente.it"]     # mai proposti
    redlist = ["newsletter@negozio.example"]             # subito nel Cestino
    add_protected_keywords = ["rogito"]                  # oltre a fattura, contratto…
    # protected_keywords = [...]    # sostituisce l'elenco predefinito

    [rules.delete_after_days]
    "*@notifiche.example" = 30

    [rules.keep_last]
    "report@fornitore.example" = 5
"""

from __future__ import annotations

import math
import os
import tomllib
from dataclasses import dataclass, field
from pathlib import Path

from purgio.core.cleanup import DEFAULT_PROTECTED_KEYWORDS
from purgio.core.rules import MB, Rules, normalize_pattern

CONFIG_ENV = "PURGIO_CONFIG"
TOP_LEVEL_KEYS = {"default_account", "account", "rules"}
ACCOUNT_KEYS = {"host", "user", "port", "archive", "rules"}
RULE_LIST_KEYS = ("whitelist", "redlist")
RULE_TABLE_KEYS = ("delete_after_days", "keep_last")
# giorni al massimo (100 anni): bastano, e numeri enormi farebbero traboccare le date
MAX_DAYS = 36500
RULE_KEYS = {
    "min_size_mb",
    "older_than_days",
    "protected_keywords",
    "add_protected_keywords",
    *RULE_LIST_KEYS,
    *RULE_TABLE_KEYS,
}


class ConfigError(Exception):
    """Configurazione assente, malformata o ambigua: il messaggio è per l'utente."""


@dataclass(frozen=True)
class Account:
    name: str
    host: str | None = None
    user: str | None = None
    port: int | None = None
    archive: str | None = None
    # regole proprie dell'account, già validate (vedi parse_rules); si sommano a [rules]
    rules: dict = field(default_factory=dict, compare=False)


def default_config_path() -> Path:
    env = os.environ.get(CONFIG_ENV)
    if env:
        return Path(env).expanduser()
    from platformdirs import user_config_path

    return user_config_path("purgio") / "config.toml"


def load_accounts(path: Path) -> tuple[dict[str, Account], str | None]:
    """Legge il file: (account per nome, nome dell'account predefinito esplicito o None)."""
    accounts, default, _rules = load_config(path)
    return accounts, default


def load_config(path: Path) -> tuple[dict[str, Account], str | None, dict]:
    """Come load_accounts, più le regole globali ([rules]) già validate."""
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
        rules = parse_rules(raw.get("rules", {}), f"{path}: [account.{name}.rules]")
        if rules and not raw.get("user"):
            raise ConfigError(f"{path}: [account.{name}.rules] richiede user nell'account")
        accounts[name] = Account(name, raw.get("host"), raw.get("user"), port, archive, rules)

    default = data.get("default_account")
    if default is not None and not isinstance(default, str):
        raise ConfigError(f"{path}: default_account deve essere una stringa")
    return accounts, default, parse_rules(data.get("rules", {}), f"{path}: [rules]")


def _number(
    where: str, key: str, value: object, minimum: int, integer: bool, maximum: int | None = None
) -> int | float:
    ok = int if integer else (int, float)
    if isinstance(value, bool) or not isinstance(value, ok):
        kind = "un numero intero" if integer else "un numero"
        raise ConfigError(f"{where} {key} deve essere {kind}")
    if not math.isfinite(value):
        raise ConfigError(f"{where} {key} deve essere un numero finito")
    if value < minimum:
        raise ConfigError(f"{where} {key} deve essere almeno {minimum}: {value}")
    if maximum is not None and value > maximum:
        raise ConfigError(f"{where} {key} deve essere al massimo {maximum}: {value}")
    return value


def _strings(where: str, key: str, value: object) -> list[str]:
    if not isinstance(value, list) or not all(isinstance(v, str) for v in value):
        raise ConfigError(f"{where} {key} deve essere un elenco di stringhe")
    return value


def _pattern(where: str, key: str, pattern: str) -> str:
    try:
        return normalize_pattern(pattern)
    except ValueError as e:
        raise ConfigError(f"{where} {key}: {e}") from e


def parse_rules(raw: object, where: str) -> dict:
    """Valida una tabella di regole; restituisce solo le chiavi presenti, normalizzate."""
    if not isinstance(raw, dict):
        raise ConfigError(f"{where} deve essere una tabella")
    bad = set(raw) - RULE_KEYS
    if bad:
        raise ConfigError(f"{where} chiavi sconosciute: {', '.join(sorted(bad))}")
    out: dict = {}
    if "min_size_mb" in raw:
        out["min_size_mb"] = _number(where, "min_size_mb", raw["min_size_mb"], 0, False)
    if "older_than_days" in raw:
        out["older_than_days"] = _number(
            where, "older_than_days", raw["older_than_days"], 0, True, MAX_DAYS
        )
    for key in ("protected_keywords", "add_protected_keywords"):
        if key in raw:
            words = [w.strip() for w in _strings(where, key, raw[key])]
            if not all(words):
                raise ConfigError(f"{where} {key}: parola vuota")
            if key == "protected_keywords" and not words:
                # disattiverebbe in silenzio la protezione di fatture, contratti…
                raise ConfigError(
                    f"{where} protected_keywords è vuoto: indica almeno una parola "
                    "(per aggiungerne usa add_protected_keywords)"
                )
            out[key] = words
    for key in RULE_LIST_KEYS:
        if key in raw:
            out[key] = [_pattern(where, key, p) for p in _strings(where, key, raw[key])]
    for key in RULE_TABLE_KEYS:
        if key not in raw:
            continue
        table = raw[key]
        if not isinstance(table, dict):
            raise ConfigError(f'{where} {key} deve essere una tabella ("indirizzo" = numero)')
        out[key] = {}
        for p, n in table.items():
            norm = _pattern(where, key, p)
            if norm in out[key]:
                raise ConfigError(f"{where} {key}: «{norm}» compare due volte")
            maximum = MAX_DAYS if key == "delete_after_days" else None
            out[key][norm] = _number(where, f"{key} «{p}»", n, 1, True, maximum)
    seen: dict[str, str] = {}
    for key in (*RULE_LIST_KEYS, *RULE_TABLE_KEYS):
        for p in out.get(key, ()):
            if seen.setdefault(p, key) != key:
                raise ConfigError(f"{where} «{p}» è sia in {seen[p]} sia in {key}")
    return out


def build_rules(global_rules: dict, account_rules: dict, where: str = "") -> Rules:
    """Regole globali completate da quelle dell'account.

    I numeri e ``protected_keywords`` dell'account sostituiscono quelli globali; gli
    elenchi (lista bianca/rossa, parole aggiunte) e le tabelle si sommano, e per lo stesso
    indirizzo vince l'account, anche se lo mette in un'altra lista (es. dalla lista bianca
    globale alla sua lista rossa).
    """
    merged = {**global_rules, **account_rules}
    keywords = list(merged.get("protected_keywords", DEFAULT_PROTECTED_KEYWORDS))
    for rules in (global_rules, account_rules):
        keywords += [w for w in rules.get("add_protected_keywords", []) if w not in keywords]

    # per pattern, la categoria dell'account vince su quella globale
    owner: dict[str, tuple[str, int | None]] = {}
    for rules in (global_rules, account_rules):
        for key in RULE_LIST_KEYS:
            for p in rules.get(key, ()):
                owner[p] = (key, None)
        for key in RULE_TABLE_KEYS:
            for p, n in rules.get(key, {}).items():
                owner[p] = (key, n)

    def of(key: str) -> list[tuple[str, int | None]]:
        return [(p, n) for p, (k, n) in owner.items() if k == key]

    try:
        return Rules(
            min_size=int(merged.get("min_size_mb", 20) * MB),
            older_than_days=merged.get("older_than_days", 365),
            keywords=tuple(keywords),
            whitelist=tuple(p for p, _ in of("whitelist")),
            redlist=tuple(p for p, _ in of("redlist")),
            delete_after_days={p: n for p, n in of("delete_after_days")},
            keep_last={p: n for p, n in of("keep_last")},
        )
    except ValueError as e:  # già validato in parse_rules: qui non dovrebbe capitare
        raise ConfigError(f"{where}: {e}") from e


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
    cli: dict[str, object],
    requested: str | None,
    config_path: Path | None,
    with_rules: bool = False,
) -> dict[str, object]:
    """Valori finali per host/user/port/archive: la riga di comando vince sul file.

    ``cli`` contiene i valori passati da riga di comando (None se assenti). Il file viene
    letto solo se serve: se tutto è già dato e nessun --account è richiesto, non si tocca.

    Con ``with_rules`` (plan, trash) il file viene letto anche se la riga di comando è
    completa, e ``out["rules"]`` contiene le regole: una lista bianca ignorata per un file
    rotto farebbe proporre proprio i messaggi da tenere, quindi qui un file illeggibile è
    sempre un errore. Senza file valgono le regole predefinite. ``out["rules_source"]``
    dice da dove vengono, per mostrarlo all'utente.

    Le regole di un account valgono solo sulla sua casella (vedi _rules_account).
    """
    explicit_path = config_path is not None
    path = config_path or default_config_path()
    needed = [k for k in ("host", "user", "archive") if k in cli]
    complete = all(cli.get(k) for k in needed)
    out = dict(cli)
    if complete and requested is None and not (with_rules and path.is_file()):
        if explicit_path and not path.is_file():
            raise ConfigError(f"File di configurazione non trovato: {path}")
        if with_rules:
            out["rules"] = Rules()
            out["rules_source"] = "predefinite (nessun file di configurazione)"
        return _finish(out)
    if not path.is_file():
        if requested is not None or explicit_path:
            raise ConfigError(f"File di configurazione non trovato: {path}")
        missing = [k for k in needed if not cli.get(k)]
        raise ConfigError(
            f"Mancano {_flags(missing)}: "
            f"passali da riga di comando oppure crea {path} (vedi README)"
        )
    accounts, default, global_rules = load_config(path)
    if complete and requested is None:
        # qui si arriva solo per le regole: l'account serve solo a trovare le sue
        acc = _account_for_mailbox(accounts, out["host"], out["user"], path)
        if acc is not None and "port" in out and out["port"] is None:
            out["port"] = acc.port
        _set_rules(out, global_rules, acc, path)
        return _finish(out)
    acc = pick_account(accounts, default, requested, path)
    for key in ("host", "user", "port", "archive"):
        if key in out and out[key] is None:
            out[key] = getattr(acc, key)
    missing = [k for k in needed if not out.get(k)]
    if missing:
        raise ConfigError(
            f"Account «{acc.name}»: mancano {_flags(missing)} (né in {path} né da riga di comando)"
        )
    if with_rules:
        rules_acc = _rules_account(accounts, acc, requested is not None, out, path)
        _set_rules(out, global_rules, rules_acc, path)
    return _finish(out)


def _norm(value: object) -> str:
    """Host o utente confrontabile: senza spazi, minuscolo, senza il punto finale del DNS."""
    return str(value or "").strip().lower().rstrip(".")


def _same(account_value: str | None, value: object) -> bool:
    """Un campo assente nell'account viene dalla riga di comando: non lo distingue."""
    return account_value is None or _norm(account_value) == _norm(value)


def _rules_account(
    accounts: dict[str, Account],
    picked: Account,
    explicit: bool,
    out: dict[str, object],
    path: Path,
) -> Account | None:
    """Account le cui regole valgono, dopo aver completato host/utente con ``picked``.

    Le regole dell'account scelto valgono solo se la casella è la sua. Con --account
    esplicito basta lo stesso utente (l'host può essere un alias, es. imap.zoho.eu per
    imappro.zoho.eu); se l'utente è un altro è un errore. Se l'account è solo quello
    predefinito (o l'unico) e la casella è un'altra, si cerca l'account di quella casella.
    """
    host, user = out.get("host"), out.get("user")
    if _same(picked.user, user) and _same(picked.host, host):
        return picked
    if explicit:
        if _same(picked.user, user):
            return picked
        raise ConfigError(
            f"--user {_norm(user)} non è l'utente dell'account «{picked.name}» "
            f"({picked.user}): le sue regole finirebbero su un'altra casella. "
            "Togli --account oppure --user"
        )
    return _account_for_mailbox(accounts, host, user, path)


def _account_for_mailbox(
    accounts: dict[str, Account], host: object, user: object, path: Path
) -> Account | None:
    """L'account della casella host/utente, o None se il file non ne ha (solo [rules]).

    Mai un ripiego silenzioso: se più account hanno questa casella e regole, o se l'utente
    è quello di un account con regole ma l'host è scritto diversamente, è un errore (la
    lista bianca di quell'account sparirebbe senza dirlo).
    """
    same_user = [a for a in accounts.values() if a.user and _norm(a.user) == _norm(user)]
    exact = [a for a in same_user if _same(a.host, host)]
    if len(exact) > 1 and any(a.rules for a in exact):
        names = ", ".join(a.name for a in exact)
        raise ConfigError(
            f"{path}: più account per {_norm(user)} su {_norm(host)} ({names}) e non so "
            "di quale usare le regole: togli il doppione o scegline uno con --account"
        )
    if exact:
        return exact[0]
    with_rules = [a for a in same_user if a.rules]
    if with_rules:
        a = with_rules[0]
        raise ConfigError(
            f"{_norm(user)} è l'utente dell'account «{a.name}», che ha regole proprie, ma "
            f"l'host {_norm(host)} non è il suo ({a.host}). Per usarne le regole (lista "
            f"bianca compresa) aggiungi --account {a.name}; se è un'altra casella, "
            "correggi --host o usa un altro --config"
        )
    return None


def _set_rules(out: dict[str, object], global_rules: dict, acc: Account | None, path: Path) -> None:
    out["rules"] = build_rules(global_rules, acc.rules if acc else {}, str(path))
    if acc is not None and acc.rules:
        out["rules_source"] = f"[rules] + account «{acc.name}»"
    elif acc is not None:
        out["rules_source"] = f"solo [rules] (l'account «{acc.name}» non ha regole proprie)"
    else:
        out["rules_source"] = (
            f"solo [rules] (nessun account di {path} è {_norm(out.get('user'))} "
            f"su {_norm(out.get('host'))})"
        )


def _flags(keys: list[str]) -> str:
    """Nomi delle opzioni da riga di comando per i campi mancanti (archive → --to)."""
    return ", ".join("--" + ("to" if k == "archive" else k) for k in keys)


def _finish(values: dict[str, object]) -> dict[str, object]:
    if "port" in values and values["port"] is None:
        values["port"] = 993
    return values

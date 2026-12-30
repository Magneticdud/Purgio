"""Regole di pulizia: regola base, lista bianca, lista rossa e scadenze per corrispondente.

Tutto qui è puro: dati i metadati dei messaggi e le regole, calcola cosa andrebbe nel
Cestino e perché. Non tocca la casella: lo spostamento resta a ``cleanup.move_to_trash``,
che sposta solo ciò che ha una copia verificata nell'archivio.

Come si decide, messaggio per messaggio (i "corrispondenti" sono i mittenti del From per
la posta ricevuta, i destinatari per quella inviata; i propri indirizzi non contano se ce
ne sono altri):

1. un corrispondente in **lista bianca** → il messaggio non viene mai proposto;
2. le regole per indirizzo/dominio (lista rossa, "elimina dopo X giorni", "tieni solo le
   ultime N") decidono quando **tutti** i corrispondenti ne hanno una e tutte dicono
   "via"; se anche una sola dice "non ancora", il messaggio resta;
3. altrimenti vale la **regola base**: almeno ``min_size`` byte e più vecchio di
   ``older_than_days`` giorni;
4. in ogni caso i messaggi con la stella o con una parola protetta nell'oggetto restano
   al loro posto (vengono elencati come protetti).

Una regola per l'indirizzo esatto vince su quella per il suo dominio (``*@dominio``).

"Tieni solo le ultime N" conta per indirizzo e per direzione: si tengono gli ultimi N
messaggi ricevuti da quell'indirizzo e, a parte, gli ultimi N inviati a lui. Contandoli
insieme, qualche risposta recente farebbe cestinare tutta la posta ricevuta.
"""

from __future__ import annotations

from collections import Counter
from collections.abc import Iterable
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from enum import Enum

from purgio.core.cleanup import DEFAULT_PROTECTED_KEYWORDS, _naive, protection_reason
from purgio.core.models import Direction, MessageInfo

MB = 1024 * 1024
DEFAULT_MIN_SIZE = 20 * MB
DEFAULT_OLDER_THAN_DAYS = 365

# Provider di posta generici: lì si raggruppa per indirizzo, non per dominio.
GENERIC_DOMAINS = frozenset(
    {
        "gmail.com",
        "googlemail.com",
        "icloud.com",
        "me.com",
        "mac.com",
        "aol.com",
        "proton.me",
        "protonmail.com",
        "pm.me",
        "libero.it",
        "virgilio.it",
        "alice.it",
        "tin.it",
        "tim.it",
        "tiscali.it",
        "fastwebnet.it",
        "email.it",
        "inwind.it",
        "iol.it",
        "blu.it",
        "katamail.com",
        "pec.it",
        "legalmail.it",
        "web.de",
        "mail.ru",
        "zoho.com",
        "zohomail.eu",
    }
)
# Marchi con un dominio per paese (yahoo.it, hotmail.co.uk, gmx.de…).
GENERIC_BRANDS = frozenset({"yahoo", "ymail", "hotmail", "outlook", "live", "msn", "gmx", "yandex"})


def is_generic_domain(domain: str) -> bool:
    domain = domain.lower()
    labels = domain.split(".")
    if domain in GENERIC_DOMAINS:
        return True
    # yahoo.it, hotmail.com, hotmail.co.uk, yahoo.com.br; non outlook.azienda.it
    return labels[0] in GENERIC_BRANDS and (
        len(labels) == 2 or (len(labels) == 3 and labels[1] in ("co", "com"))
    )


def normalize_pattern(pattern: str) -> str:
    """Indirizzo esatto (``a@b.it``) o dominio (``*@b.it``), in minuscolo.

    ValueError se non è né l'uno né l'altro: un refuso in una lista bianca non deve
    passare in silenzio.
    """
    p = pattern.strip().lower()
    local, at, domain = p.rpartition("@")
    if not at or not local or not domain or "." not in domain or "*" in domain:
        raise ValueError(f"«{pattern}» non è un indirizzo né un dominio (*@dominio)")
    if "*" in local and local != "*":
        raise ValueError(f"«{pattern}»: il * è ammesso solo come *@dominio")
    if any(c.isspace() for c in p) or p.count("@") != 1:
        raise ValueError(f"«{pattern}» non è un indirizzo valido")
    return p


class RuleKind(Enum):
    WHITELIST = "whitelist"
    REDLIST = "redlist"
    DELETE_AFTER = "delete_after_days"
    KEEP_LAST = "keep_last"


@dataclass(frozen=True)
class Rule:
    kind: RuleKind
    pattern: str
    value: int | None = None

    def describe(self) -> str:
        if self.kind is RuleKind.WHITELIST:
            return f"lista bianca ({self.pattern})"
        if self.kind is RuleKind.REDLIST:
            return f"lista rossa ({self.pattern})"
        if self.kind is RuleKind.DELETE_AFTER:
            return f"più vecchio di {self.value} giorni ({self.pattern})"
        return f"oltre gli ultimi {self.value} ({self.pattern})"


@dataclass
class Rules:
    min_size: int = DEFAULT_MIN_SIZE
    older_than_days: int = DEFAULT_OLDER_THAN_DAYS
    keywords: tuple[str, ...] = DEFAULT_PROTECTED_KEYWORDS
    whitelist: tuple[str, ...] = ()
    redlist: tuple[str, ...] = ()
    delete_after_days: dict[str, int] = field(default_factory=dict)
    keep_last: dict[str, int] = field(default_factory=dict)

    def __post_init__(self) -> None:
        index: dict[str, Rule] = {}
        entries: list[tuple[RuleKind, str, int | None]] = [
            *((RuleKind.WHITELIST, p, None) for p in self.whitelist),
            *((RuleKind.REDLIST, p, None) for p in self.redlist),
            *((RuleKind.DELETE_AFTER, p, d) for p, d in self.delete_after_days.items()),
            *((RuleKind.KEEP_LAST, p, n) for p, n in self.keep_last.items()),
        ]
        for kind, raw, value in entries:
            p = normalize_pattern(raw)
            old = index.get(p)
            if old is not None and old.kind is not kind:
                raise ValueError(f"«{p}» è sia in {old.kind.value} sia in {kind.value}")
            index[p] = Rule(kind, p, value)
        self._index = index

    def rule_for(self, address: str) -> Rule | None:
        """La regola che vale per un indirizzo: prima quella esatta, poi quella del dominio."""
        addr = address.strip().lower()
        exact = self._index.get(addr)
        if exact is not None:
            return exact
        domain = addr.rpartition("@")[2]
        return self._index.get(f"*@{domain}") if domain else None


@dataclass(frozen=True)
class Planned:
    message: MessageInfo
    reason: str
    by_rule: bool  # True: lista rossa o scadenza per corrispondente; False: regola base


@dataclass
class Plan:
    to_trash: list[Planned] = field(default_factory=list)  # dal più pesante
    protected: list[tuple[MessageInfo, str]] = field(default_factory=list)
    kept: list[tuple[MessageInfo, str]] = field(default_factory=list)  # (messaggio, pattern)

    @property
    def candidates(self) -> list[MessageInfo]:
        return [p.message for p in self.to_trash]

    @property
    def total(self) -> int:
        return sum(p.message.size for p in self.to_trash)


def _who(msg: MessageInfo, own: set[str]) -> list[str]:
    """Corrispondenti in minuscolo, nell'ordine dell'intestazione (To, poi Cc e Bcc)."""
    addrs = list(dict.fromkeys(a.strip().lower() for a in msg.correspondents if a and a.strip()))
    others = [a for a in addrs if a not in own]
    return others or addrs


def _key(msg: MessageInfo) -> tuple[str, int, int]:
    return (msg.folder, msg.uidvalidity, msg.uid)


def build_plan(
    messages: Iterable[MessageInfo],
    rules: Rules,
    now: datetime | None = None,
    target_bytes: int | None = None,
    own_addresses: Iterable[str] = (),
) -> Plan:
    """Cosa andrebbe nel Cestino secondo le regole. Non tocca nulla.

    ``target_bytes`` limita solo i messaggi della regola base (i più pesanti per primi):
    lista rossa e scadenze per corrispondente valgono sempre, e contano nel totale.
    """
    now = now or datetime.now()
    own = {a.lower() for a in own_addresses}
    messages = list(messages)
    who = {_key(m): _who(m, own) for m in messages}

    # "tieni solo le ultime N": i più recenti N di ogni corrispondente con quella regola,
    # contati a parte per ricevuti e inviati (vedi il docstring del modulo)
    by_addr: dict[tuple[str, Direction], list[MessageInfo]] = {}
    for m in messages:
        for a in who[_key(m)]:
            rule = rules.rule_for(a)
            if rule is not None and rule.kind is RuleKind.KEEP_LAST:
                by_addr.setdefault((a, m.direction), []).append(m)
    recent: dict[tuple[str, Direction], set[tuple[str, int, int]]] = {}
    for (a, direction), msgs in by_addr.items():
        n = rules.rule_for(a).value or 0
        msgs.sort(key=lambda m: _naive(m.date), reverse=True)
        recent[(a, direction)] = {_key(m) for m in msgs[:n]}

    def says_trash(addr: str, rule: Rule, m: MessageInfo) -> bool:
        if rule.kind is RuleKind.REDLIST:
            return True
        if rule.kind is RuleKind.DELETE_AFTER:
            return _naive(m.date) < now - timedelta(days=rule.value or 0)
        return _key(m) not in recent[(addr, m.direction)]  # KEEP_LAST

    plan = Plan()
    base: list[MessageInfo] = []
    base_cutoff = now - timedelta(days=rules.older_than_days)
    for m in messages:
        found = [(a, rules.rule_for(a)) for a in who[_key(m)]]
        white = next((r for _a, r in found if r and r.kind is RuleKind.WHITELIST), None)
        if white is not None:
            plan.kept.append((m, white.pattern))
            continue
        verdicts = [(r, says_trash(a, r, m)) for a, r in found if r is not None]
        if any(not v for _r, v in verdicts):
            continue  # una regola dice "non ancora": vince sulla regola base
        if verdicts and all(r is not None for _a, r in found):
            reason = protection_reason(m, rules.keywords)
            if reason:
                plan.protected.append((m, reason))
            else:
                plan.to_trash.append(Planned(m, verdicts[0][0].describe(), True))
            continue
        if m.size >= rules.min_size and _naive(m.date) < base_cutoff:
            base.append(m)

    total = plan.total
    base.sort(key=lambda m: m.size, reverse=True)
    for m in base:
        if target_bytes is not None and total >= target_bytes:
            break
        reason = protection_reason(m, rules.keywords)
        if reason:
            plan.protected.append((m, reason))
            continue
        plan.to_trash.append(Planned(m, "regola base", False))
        total += m.size
    plan.to_trash.sort(key=lambda p: p.message.size, reverse=True)
    return plan


@dataclass
class PlanGroup:
    key: str  # dominio (aziende) o indirizzo (provider generici)
    by_domain: bool
    items: list[Planned] = field(default_factory=list)

    @property
    def size(self) -> int:
        return sum(p.message.size for p in self.items)

    @property
    def reasons(self) -> Counter[str]:
        return Counter(p.reason for p in self.items)


def group_key(msg: MessageInfo, own_addresses: Iterable[str] = ()) -> tuple[str, bool]:
    """(chiave, per dominio?) del gruppo in cui mostrare un messaggio nell'anteprima.

    Con più corrispondenti vale il primo con un dominio aziendale, nell'ordine
    dell'intestazione: un messaggio a un cliente con un Gmail in copia va nel gruppo del
    cliente. Se sono tutti su provider generici, il primo indirizzo.
    """
    addrs = _who(msg, {a.lower() for a in own_addresses})
    if not addrs:
        return "(senza indirizzo)", False
    for addr in addrs:
        domain = addr.rpartition("@")[2]
        if domain and not is_generic_domain(domain):
            return domain, True
    return addrs[0], False


def group_plan(items: Iterable[Planned], own_addresses: Iterable[str] = ()) -> list[PlanGroup]:
    """Raggruppa per dominio (o per indirizzo sui provider generici), dal più pesante.

    Ogni messaggio sta in un solo gruppo (vedi group_key), così la somma dei gruppi è lo
    spazio che si libera davvero.
    """
    own = list(own_addresses)
    groups: dict[str, PlanGroup] = {}
    for p in items:
        key, by_domain = group_key(p.message, own)
        groups.setdefault(key, PlanGroup(key, by_domain)).items.append(p)
    return sorted(groups.values(), key=lambda g: g.size, reverse=True)


def annual_groups(
    messages: Iterable[MessageInfo], rules: Rules, pattern: str, cutoff: datetime, user: str
) -> dict[int, list[MessageInfo]]:
    """Solo il dominio scelto, senza applicare le soglie del Cestino."""
    groups: dict[int, list[MessageInfo]] = {}
    for m in messages:
        if m.date.year == 1 or _naive(m.date) >= _naive(cutoff):
            continue
        if not any(
            (r := rules.rule_for(a)) and r.kind is RuleKind.WHITELIST and r.pattern == pattern
            for a in _who(m, {user.lower()})
        ):
            continue
        if not protection_reason(m, rules.keywords):
            groups.setdefault(m.date.year, []).append(m)
    return groups

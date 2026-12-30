"""Scelta dei messaggi da togliere dalla casella e spostamento nel Cestino.

Lo spostamento passa sempre dall'archivio: un messaggio va nel Cestino solo se la sua
copia .eml esiste e il suo SHA-256 coincide al momento dello spostamento.
"""

from __future__ import annotations

import re
from collections.abc import Callable, Iterable
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from itertools import groupby

from purgio.core.backend import MoveRejected
from purgio.core.backup import Archive
from purgio.core.models import MessageInfo

# Parole nell'oggetto che rendono un messaggio intoccabile in automatico.
DEFAULT_PROTECTED_KEYWORDS = (
    "fattura",
    "fatture",
    "contratto",
    "preventivo",
    "ordine",
    "pec",
    "ricevuta",
    "bonifico",
    "f24",
    "ddt",
)

MOVE_BATCH = 100


@dataclass
class Criteria:
    min_size: int
    older_than_days: int
    target_bytes: int | None = None
    keywords: tuple[str, ...] = DEFAULT_PROTECTED_KEYWORDS


@dataclass
class Selection:
    candidates: list[MessageInfo] = field(default_factory=list)
    protected: list[tuple[MessageInfo, str]] = field(default_factory=list)

    @property
    def total(self) -> int:
        return sum(m.size for m in self.candidates)


def _naive(d: datetime) -> datetime:
    return d.astimezone().replace(tzinfo=None) if d.tzinfo else d


def keyword_pattern(kw: str) -> str:
    """Regex per una parola protetta: intera, ma anche se inizia o finisce con un simbolo.

    ``\b`` non va: tra uno spazio e «#» (o dopo «+», «)», «€») non c'è un confine di
    parola, e «#urgente» o «c++» non troverebbero mai nulla. Il confine si chiede solo sul
    lato in cui la parola comincia o finisce con una lettera o una cifra.
    """
    start = r"(?<!\w)" if re.match(r"\w", kw) else ""
    end = r"(?!\w)" if re.search(r"\w$", kw) else ""
    return f"{start}{re.escape(kw)}{end}"


def protection_reason(msg: MessageInfo, keywords: Iterable[str]) -> str | None:
    if msg.flagged:
        return "con stella"
    for kw in keywords:
        if re.search(keyword_pattern(kw), msg.subject, re.IGNORECASE):
            return f"oggetto contiene «{kw}»"
    return None


def select_candidates(
    messages: Iterable[MessageInfo], criteria: Criteria, now: datetime | None = None
) -> Selection:
    """I più pesanti tra i vecchi, fino a raggiungere il target (se indicato)."""
    cutoff = (now or datetime.now()) - timedelta(days=criteria.older_than_days)
    eligible = [m for m in messages if m.size >= criteria.min_size and _naive(m.date) < cutoff]
    eligible.sort(key=lambda m: m.size, reverse=True)
    sel = Selection()
    total = 0
    for m in eligible:
        if criteria.target_bytes is not None and total >= criteria.target_bytes:
            break
        reason = protection_reason(m, criteria.keywords)
        if reason:
            sel.protected.append((m, reason))
            continue
        sel.candidates.append(m)
        total += m.size
    return sel


@dataclass
class TrashResult:
    errors: list[str] = field(default_factory=list)
    moved: list[MessageInfo] = field(default_factory=list)
    unverified: list[MessageInfo] = field(default_factory=list)  # nessuna copia valida
    uncertain: list[MessageInfo] = field(default_factory=list)
    not_moved: list[MessageInfo] = field(default_factory=list)  # il server non li ha spostati

    @property
    def moved_bytes(self) -> int:
        return sum(m.size for m in self.moved)


def move_verified(
    backend,
    archive: Archive,
    messages: Iterable[MessageInfo],
    destination: str,
    run_id: str,
    progress: Callable[[TrashResult, int], None] | None = None,
) -> TrashResult:
    result = TrashResult()
    todo = sorted(messages, key=lambda m: (m.folder, m.uid))
    for folder, group in groupby(todo, key=lambda m: m.folder):
        verified: list[tuple[MessageInfo, str]] = []
        for m in group:
            digest = archive.verified(m)
            if digest is None:
                result.unverified.append(m)
            else:
                verified.append((m, digest))
        for i in range(0, len(verified), MOVE_BATCH):
            batch = verified[i : i + MOVE_BATCH]
            uidvalidity = batch[0][0].uidvalidity
            try:
                moved = set(
                    backend.move(folder, uidvalidity, [m.uid for m, _ in batch], destination)
                )
            except MoveRejected as e:
                result.errors.append(str(e))
                for m, _ in batch:
                    if m.uid in e.uncertain:
                        result.uncertain.append(m)
                    else:
                        result.not_moved.append(m)
                continue
            for m, digest in batch:
                if m.uid in moved:
                    archive.record_move(run_id, m, digest, destination)
                    result.moved.append(m)
                else:
                    result.not_moved.append(m)
            if progress:
                progress(result, len(todo))
    return result


def move_to_trash(backend, archive, messages, trash, run_id, progress=None):
    return move_verified(backend, archive, messages, trash, run_id, progress)

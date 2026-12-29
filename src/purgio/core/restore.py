"""Tornare indietro: annullare un'esecuzione di `purgio trash` o ripristinare dal backup.

- `undo_run` riporta dal Cestino alla cartella d'origine i messaggi di un'esecuzione. Li
  cerca nel Cestino per Message-ID (e dimensione) e li sposta con `backend.move`, lo
  stesso percorso di `purgio trash`: controllo dell'UIDVALIDITY, MOVE oppure
  COPY + UID EXPUNGE con UIDPLUS, rifiuto se il server non ha nessuno dei due.
- `restore_items` rimette su IMAP i file .eml dell'archivio con APPEND, conservando data
  (INTERNALDATE) e flag. Serve quando il Cestino è già stato svuotato.

Niente duplicati: un messaggio già presente nella cartella di destinazione (stesso
Message-ID e stessa dimensione) non viene aggiunto di nuovo, e ogni messaggio rimesso a
posto viene registrato nella tabella `restores`, così un secondo undo/restore lo salta.
"""

from __future__ import annotations

import hashlib
import json
from collections.abc import Callable, Iterable
from dataclasses import dataclass, field, replace
from datetime import datetime
from email import policy
from email.parser import BytesParser
from email.utils import parsedate_to_datetime
from itertools import groupby
from pathlib import Path

from purgio.core.backend import AppendError, FolderError, MoveError, MoveRejected
from purgio.core.backup import Archive, MoveRecord
from purgio.core.cleanup import MOVE_BATCH

UNDO = "undo"
RESTORE = "restore"
# Flag che APPEND non può o non deve impostare.
SKIP_FLAGS = frozenset({"\\recent", "\\deleted"})


@dataclass
class UndoResult:
    restored: list[MoveRecord] = field(default_factory=list)
    already_there: list[MoveRecord] = field(default_factory=list)  # già nella cartella
    already_undone: list[MoveRecord] = field(default_factory=list)  # da un undo precedente
    unsearchable: list[MoveRecord] = field(default_factory=list)
    not_found: list[MoveRecord] = field(default_factory=list)  # non più nel Cestino
    not_moved: list[MoveRecord] = field(default_factory=list)  # il server non li ha spostati
    folder_errors: list[str] = field(default_factory=list)  # cartelle non apribili
    error: str | None = None  # motivo per cui ci si è fermati (es. UIDVALIDITY cambiato)

    @property
    def restored_bytes(self) -> int:
        return sum(m.size or 0 for m in self.restored)


def split_moves(archive: Archive, run_id: str) -> tuple[list[MoveRecord], list[MoveRecord]]:
    """Gli spostamenti di un'esecuzione: (ancora da annullare, già rimessi a posto)."""
    done = archive.restored_move_ids()
    moves = archive.moves(run_id)
    return [m for m in moves if m.id not in done], [m for m in moves if m.id in done]


def _pick(candidates: list[tuple[int, int]], size: int | None, used: set[int]) -> int | None:
    """L'UID nel Cestino che corrisponde allo spostamento: stessa dimensione, non già usato."""
    for uid, found_size in candidates:
        if uid not in used and (size is None or found_size == size):
            return uid
    return None


def undo_run(
    backend,
    archive: Archive,
    run_id: str,
    journal_id: str,
    progress: Callable[[UndoResult, int], None] | None = None,
) -> UndoResult:
    pending, done = split_moves(archive, run_id)
    result = UndoResult(already_undone=done)
    searchable = []
    for m in pending:
        # Senza Message-ID non c'è modo sicuro di riconoscerlo nel Cestino: resta il restore.
        if m.message_id and m.message_id.isascii():
            searchable.append(m)
        else:
            result.unsearchable.append(m)

    key = lambda m: (m.dest, m.folder)  # noqa: E731
    for (trash, folder), group in groupby(sorted(searchable, key=key), key=key):
        group = list(group)
        mids = {m.message_id for m in group}
        # La cartella d'origine si guarda prima di toccare il Cestino: ciò che c'è già resta.
        try:
            _, present = backend.find_by_message_id(folder, mids)
            uidvalidity, in_trash = backend.find_by_message_id(trash, mids)
        except FolderError as e:
            # Cartella sparita o non apribile: si salta il gruppo, il resto prosegue.
            result.folder_errors.append(str(e))
            result.not_moved += group
            continue
        todo: list[tuple[MoveRecord, int]] = []
        used: set[int] = set()
        # Una copia già nella cartella (stesso Message-ID e stessa dimensione, ogni UID
        # contato una volta sola) conta come già al suo posto. Un messaggio diverso con lo
        # stesso Message-ID (es. la copia arrivata dalla mailing list) non basta. Non si
        # registrano come rimesse a posto (il messaggio resta nel Cestino): un undo
        # successivo le ricontrolla.
        used_here: set[int] = set()
        for m in group:
            here = _pick(present.get(m.message_id, []), m.size, used_here)
            if here is not None:
                used_here.add(here)
                result.already_there.append(m)
                continue
            uid = _pick(in_trash.get(m.message_id, []), m.size, used)
            if uid is None:
                result.not_found.append(m)
                continue
            used.add(uid)
            todo.append((m, uid))

        for i in range(0, len(todo), MOVE_BATCH):
            batch = todo[i : i + MOVE_BATCH]
            try:
                moved = set(backend.move(trash, uidvalidity, [uid for _m, uid in batch], folder))
            except MoveRejected as e:
                result.folder_errors.append(str(e))
                result.not_moved.extend(m for m, _ in batch)
                continue
            except MoveError as e:
                result.error = str(e)
                return result
            for m, uid in batch:
                if uid in moved:
                    archive.record_restore(
                        journal_id,
                        UNDO,
                        folder,
                        move_id=m.id,
                        sha256=m.sha256,
                        message_id=m.message_id,
                    )
                    result.restored.append(m)
                else:
                    result.not_moved.append(m)
            if progress:
                progress(result, len(pending))
    return result


@dataclass(frozen=True)
class RestoreItem:
    """Un .eml dell'archivio da rimettere in una cartella."""

    path: Path
    folder: str
    sha256: str
    message_id: str
    size: int
    when: datetime | None = None
    flags: tuple[str, ...] = ()
    move_id: int | None = None


@dataclass
class RestoreResult:
    restored: list[RestoreItem] = field(default_factory=list)
    already_there: list[RestoreItem] = field(default_factory=list)  # già nella cartella
    already_restored: list[RestoreItem] = field(default_factory=list)  # già rimessi da Purgio
    invalid: list[tuple[RestoreItem, str]] = field(default_factory=list)  # file illeggibili

    @property
    def restored_bytes(self) -> int:
        return sum(i.size for i in self.restored)


def _parse_date(value: str | None) -> datetime | None:
    if not value:
        return None
    try:
        when = datetime.fromisoformat(value)
    except ValueError:
        return None
    return when if when.year > 1970 else None  # datetime.min: data sconosciuta


def _clean_flags(flags: Iterable[str]) -> tuple[str, ...]:
    return tuple(f for f in flags if f.lower() not in SKIP_FLAGS)


def _item_from_entry(archive: Archive, entry: dict, move_id: int | None = None) -> RestoreItem:
    return RestoreItem(
        path=archive.root / entry["path"],
        folder=entry["folder"],
        sha256=entry["sha256"],
        message_id=entry["message_id"] or "",
        size=entry["size"] or 0,
        when=_parse_date(entry["date"]),
        # Gli indici creati prima della colonna `flags` non li hanno: si ripristina senza.
        flags=_clean_flags(json.loads(entry["flags"])) if entry.get("flags") else (),
        move_id=move_id,
    )


def items_for_run(
    archive: Archive, run_id: str
) -> tuple[list[RestoreItem], list[tuple[MoveRecord, str]]]:
    """I .eml dei messaggi spostati da un'esecuzione, ciascuno verso la sua cartella."""
    items: list[RestoreItem] = []
    problems: list[tuple[MoveRecord, str]] = []
    for m in archive.moves(run_id):
        entry = archive.entry(m.folder, m.uidvalidity, m.uid)
        if entry is None or entry["sha256"] != m.sha256:
            problems.append((m, "copia non trovata nell'indice"))
            continue
        items.append(_item_from_entry(archive, entry, move_id=m.id))
    return items, problems


def items_for_files(
    archive: Archive, paths: Iterable[Path], folder: str | None = None
) -> tuple[list[RestoreItem], list[tuple[Path, str]]]:
    """I .eml indicati a mano. Quelli fuori dall'indice richiedono la cartella (`folder`)."""
    items: list[RestoreItem] = []
    problems: list[tuple[Path, str]] = []
    root = archive.root.resolve()
    for path in paths:
        resolved = path.expanduser().resolve()
        try:
            rel = str(resolved.relative_to(root))
        except ValueError:
            rel = None
        entry = archive.entry_by_path(rel) if rel else None
        if entry is not None:
            item = _item_from_entry(archive, entry)
            items.append(replace(item, folder=folder) if folder else item)
            continue
        if folder is None:
            problems.append((path, "non è nell'indice dell'archivio: indica la cartella"))
            continue
        try:
            raw = resolved.read_bytes()
        except OSError as e:
            problems.append((path, f"illeggibile: {e}"))
            continue
        items.append(_item_from_raw(resolved, raw, folder))
    return items, problems


def _item_from_raw(path: Path, raw: bytes, folder: str) -> RestoreItem:
    message_id = ""
    when = None
    try:
        headers = BytesParser(policy=policy.compat32).parsebytes(raw, headersonly=True)
        message_id = (headers.get("Message-ID") or "").strip()
        if headers.get("Date"):
            when = parsedate_to_datetime(headers["Date"])
    except (TypeError, ValueError, IndexError):
        pass
    return RestoreItem(
        path=path,
        folder=folder,
        sha256=hashlib.sha256(raw).hexdigest(),
        message_id=message_id,
        size=len(raw),
        when=when,
    )


def _existing_copy(
    backend, group: list[RestoreItem], candidates: list[tuple[int, int]], used: set[int]
) -> int | None:
    item = group[0]
    if not item.message_id:
        return None
    # Una singola corrispondenza può far saltare tutto il gruppo di copie.
    # In quel caso controlliamo i byte anche a parità di dimensione.
    if len(group) == 1:
        match = _pick(candidates, item.size, used)
        if match is not None:
            return match
    # RFC822.SIZE può essere approssimata. Verifica una copia alla volta con BODY.PEEK.
    for uid, _ in candidates:
        if uid in used:
            continue
        found = next(backend.fetch_raw(item.folder, [uid]), None)
        if found is None:
            raise FolderError(f"{item.folder}: copia UID {uid} non verificabile")
        if hashlib.sha256(found[1]).hexdigest() == item.sha256:
            return uid
    return None


def restore_items(
    backend,
    archive: Archive,
    items: Iterable[RestoreItem],
    journal_id: str,
    progress: Callable[[RestoreResult, int], None] | None = None,
) -> RestoreResult:
    result = RestoreResult()
    done_moves = archive.restored_move_ids()
    done_copies = archive.restored_copies()
    # Stesso contenuto verso la stessa cartella: un solo APPEND, ma ogni spostamento
    # (move_id) che rappresenta viene registrato.
    groups: dict[tuple[str, str], list[RestoreItem]] = {}
    for it in items:
        same = groups.setdefault((it.sha256, it.folder), [])
        if not any(o.move_id == it.move_id for o in same):  # input ripetuto
            same.append(it)
    total = len(groups)

    def already_done(it: RestoreItem) -> bool:
        if it.move_id is not None:
            # Per i messaggi di un'esecuzione conta solo il loro spostamento: lo stesso
            # contenuto può essere stato rimesso e poi cestinato di nuovo.
            return it.move_id in done_moves
        # File indicati a mano: senza Message-ID il registro è l'unico controllo possibile.
        return not it.message_id and (it.sha256, it.folder) in done_copies

    by_folder = sorted(groups.values(), key=lambda g: g[0].folder)
    for folder, folder_groups in groupby(by_folder, key=lambda g: g[0].folder):
        todo: list[list[RestoreItem]] = []
        for same in folder_groups:
            pending = [it for it in same if not already_done(it)]
            result.already_restored += [it for it in same if already_done(it)]
            if pending:
                todo.append(pending)
        if not todo:
            continue
        try:
            _, present = backend.find_by_message_id(folder, {g[0].message_id for g in todo})
        except FolderError as e:
            # Cartella inesistente o non apribile: niente APPEND, si passa alle altre.
            for same in todo:
                result.invalid.append((same[0], f"rifiutato dal server: {e}"))
            continue
        used_here: set[int] = set()
        for same in todo:
            it = same[0]
            try:
                match = _existing_copy(backend, same, present.get(it.message_id, []), used_here)
            except FolderError as e:
                result.invalid.append((it, str(e)))
                continue
            if match is not None:
                used_here.add(match)
                result.already_there += same
                continue
            try:
                raw = it.path.read_bytes()
            except OSError as e:
                result.invalid.append((it, f"illeggibile: {e}"))
                continue
            if hashlib.sha256(raw).hexdigest() != it.sha256:
                result.invalid.append((it, "il file non coincide più con l'hash salvato"))
                continue
            try:
                backend.append(folder, raw, it.flags, it.when)
            except AppendError as e:
                result.invalid.append((it, f"rifiutato dal server: {e}"))
                continue
            for one in same:
                archive.record_restore(
                    journal_id,
                    RESTORE,
                    folder,
                    move_id=one.move_id,
                    sha256=one.sha256,
                    message_id=one.message_id,
                )
            result.restored.append(it)
            if progress:
                progress(result, total)
    return result

"""Purgio: libera spazio nella casella di posta IMAP, con backup e possibilità di annullare."""

from __future__ import annotations

import argparse
import getpass
import hashlib
import math
import os
import sys
from dataclasses import replace
from datetime import date, datetime
from pathlib import Path

from purgio import __version__
from purgio.config import ConfigError, resolve
from purgio.core.analysis import by_correspondent, human_size, largest
from purgio.core.models import Direction, MessageInfo

KEYRING_SERVICE = "purgio"


def months_ago(months: int, today: date | None = None) -> date:
    today = today or date.today()
    total = today.year * 12 + (today.month - 1) - months
    year, month = divmod(total, 12)
    month += 1
    # Se il giorno non esiste nel mese di arrivo (es. 31 → febbraio) usa l'ultimo.
    for day in range(today.day, 0, -1):
        try:
            return date(year, month, day)
        except ValueError:
            continue
    raise AssertionError("unreachable")


def get_password(user: str, host: str, save: bool) -> str:
    env = os.environ.get("PURGIO_PASSWORD")
    if env:
        return env
    import keyring

    account = f"{user}@{host}"
    stored = keyring.get_password(KEYRING_SERVICE, account)
    if stored:
        return stored
    password = getpass.getpass(f"Password IMAP per {user} su {host}: ")
    if save:
        keyring.set_password(KEYRING_SERVICE, account, password)
    return password


def report_skipped(skipped: dict[str, list[int]]) -> None:
    for folder, uids in skipped.items():
        print(
            f"Attenzione: in {folder} il server non ha restituito {len(uids)} messaggi "
            f"(UID {', '.join(map(str, uids[:10]))}{'…' if len(uids) > 10 else ''}): "
            "non sono stati considerati.",
            file=sys.stderr,
        )


def cmd_scan(args: argparse.Namespace) -> int:
    from purgio.core.imap import ImapBackend

    since = months_ago(args.months)
    password = get_password(args.user, args.host, args.save_password)
    backend = ImapBackend(args.host, args.user, password, port=args.port)
    try:
        messages: list[MessageInfo] = backend.scan(Direction.RECEIVED, since)
        if not args.no_sent:
            sent_folder = backend.folder_for(Direction.SENT)
            if sent_folder is None:
                print("Cartella Inviata non trovata: analizzo solo INBOX.", file=sys.stderr)
            else:
                messages += backend.scan(Direction.SENT, since)
    finally:
        backend.close()
    report_skipped(backend.skipped)

    total = sum(m.size for m in messages)
    print(f"{len(messages)} messaggi dal {since:%d/%m/%Y}, {human_size(total)} in totale.\n")

    print(f"== I {args.top} messaggi più grandi ==")
    for m in largest(messages, args.top):
        arrow = "←" if m.direction is Direction.RECEIVED else "→"
        who = ", ".join(m.correspondents) or "?"
        print(
            f"{human_size(m.size):>9}  {m.date:%Y-%m-%d}  {arrow} {who[:40]:<40}  {m.subject[:60]}"
        )

    print(f"\n== I {args.top} corrispondenti più ingombranti ==")
    for c in by_correspondent(messages, own_addresses=[args.user])[: args.top]:
        print(
            f"{human_size(c.total_size):>9}  {c.address:<45}  "
            f"ricevute {c.received:>4} (non lette {c.unread_received:>3})  inviate {c.sent:>4}"
        )
    return 0


def open_archive(args: argparse.Namespace):
    """Archivio sulla cartella --to, oppure None (con messaggio) se non è raggiungibile."""
    from platformdirs import user_data_path

    from purgio.core.backup import Archive, slug

    root = Path(args.to).expanduser()
    if not root.is_dir():
        print(f"La cartella {root} non esiste (la share è montata?).", file=sys.stderr)
        return None
    account = f"{args.user}@{args.host}"
    # Un indice per ogni coppia account/cartella: se cambi destinazione, Purgio non deve
    # credere "già salvati" messaggi che stanno altrove.
    root_id = hashlib.sha256(str(root.resolve()).encode()).hexdigest()[:12]
    index = user_data_path("purgio") / slug(account) / f"index-{root_id}.sqlite3"
    return Archive(root, account, index)


def backup_progress(stats, total: int) -> None:
    print(
        f"\r  salvati {stats.saved}/{total}  ({human_size(stats.saved_bytes)})",
        end="",
        flush=True,
    )


def cmd_backup(args: argparse.Namespace) -> int:
    from purgio.core.backup import run_backup
    from purgio.core.imap import ImapBackend

    archive = open_archive(args)
    if archive is None:
        return 2
    since = months_ago(args.months) if args.months else None
    directions = [Direction.RECEIVED] if args.no_sent else [Direction.RECEIVED, Direction.SENT]
    password = get_password(args.user, args.host, args.save_password)
    backend = ImapBackend(args.host, args.user, password, port=args.port)
    try:
        print(f"Backup in {archive.root}")
        stats = run_backup(backend, archive, directions, since, args.limit, backup_progress)
    finally:
        archive.close()
        backend.close()
    report_skipped(backend.skipped)
    print(
        f"\nFatto: {stats.saved} nuovi messaggi salvati e verificati "
        f"({human_size(stats.saved_bytes)}), {stats.already} erano già in archivio."
    )
    if stats.missing:
        print(f"{stats.missing} messaggi non più presenti sul server durante il download.")
    return 0


def effective_rules(args: argparse.Namespace):
    """Le regole del file, con --min-size-mb e --older-than-days che vincono."""
    from purgio.core.rules import MB, Rules

    rules = getattr(args, "rules", None) or Rules()
    if args.min_size_mb is not None:
        rules = replace(rules, min_size=int(args.min_size_mb * MB))
    if args.older_than_days is not None:
        rules = replace(rules, older_than_days=args.older_than_days)
    return rules


def scan_for_rules(backend, args: argparse.Namespace) -> list[MessageInfo]:
    directions = [Direction.RECEIVED] if args.no_sent else [Direction.RECEIVED, Direction.SENT]
    print("Scansione della casella…")
    messages = [m for d in directions for m in backend.scan(d, None)]
    report_skipped(backend.skipped)
    return messages


def print_plan_header(plan, rules, source: str | None) -> None:
    from purgio.core.rules import MB

    by_rule = [p for p in plan.to_trash if p.by_rule]
    print(f"\nRegole: {source or 'predefinite'}")
    print(
        f"{len(plan.to_trash)} messaggi → Cestino: {human_size(plan.total)} "
        f"(regola base: almeno {rules.min_size / MB:g} MB e più vecchi di "
        f"{rules.older_than_days} giorni; {len(by_rule)} per regole su indirizzi/domini)"
    )


def print_protected_and_kept(plan, show: int) -> None:
    if plan.protected:
        print(f"\nProtetti, non verranno toccati: {len(plan.protected)}")
        for m, reason in plan.protected[:show]:
            print(f"  {human_size(m.size):>9}  {m.date:%Y-%m-%d}  {reason:<28}  {m.subject[:50]}")
    if plan.kept:
        size = sum(m.size for m, _p in plan.kept)
        patterns = sorted({p for _m, p in plan.kept})
        shown = ", ".join(patterns[:5]) + (" …" if len(patterns) > 5 else "")
        print(f"\nIn lista bianca, mai proposti: {len(plan.kept)} ({human_size(size)}): {shown}")


def cmd_plan(args: argparse.Namespace) -> int:
    """Anteprima delle regole: si collega in sola lettura e non modifica nulla."""
    from purgio.core.imap import ImapBackend
    from purgio.core.rules import build_plan, group_plan

    rules = effective_rules(args)
    target = int(args.target_gb * 1024**3) if args.target_gb else None
    password = get_password(args.user, args.host, args.save_password)
    backend = ImapBackend(args.host, args.user, password, port=args.port)
    try:
        messages = scan_for_rules(backend, args)
    finally:
        backend.close()
    plan = build_plan(messages, rules, target_bytes=target, own_addresses=[args.user])
    print_plan_header(plan, rules, getattr(args, "rules_source", None))
    groups = group_plan(plan.to_trash, own_addresses=[args.user])
    for g in groups[: args.top]:
        reasons = ", ".join(f"{r} ×{n}" for r, n in g.reasons.most_common(3))
        kind = "dominio" if g.by_domain else "indirizzo"
        print(
            f"  {human_size(g.size):>9}  {len(g.items):>5} msg  {kind:<9}  {g.key[:45]:<45}  "
            f"{reasons}"
        )
    if 0 < args.top < len(groups):
        rest = groups[args.top :]
        print(f"  … e altri {len(rest)} gruppi ({human_size(sum(g.size for g in rest))})")
    print_protected_and_kept(plan, args.show)
    print(
        "\nSolo anteprima: nessuna modifica fatta. Per applicarla: «purgio trash» "
        "(anche lui mostra prima l'anteprima, e procede solo con --yes)."
    )
    return 0


def report_move_problems(uncertain: int, not_moved: int) -> None:
    if uncertain:
        print(
            f"{uncertain} con esito incerto, esclusi dal registro. "
            "Controlla entrambe le cartelle prima di riprovare per evitare doppioni.",
            file=sys.stderr,
        )
    if not_moved:
        print(f"{not_moved} non spostati dal server.")


def cmd_trash(args: argparse.Namespace) -> int:
    from purgio.core.backup import backup_messages
    from purgio.core.cleanup import move_to_trash
    from purgio.core.imap import ImapBackend
    from purgio.core.rules import build_plan

    archive = open_archive(args)
    if archive is None:
        return 2
    rules = effective_rules(args)
    target = int(args.target_gb * 1024**3) if args.target_gb else None
    password = get_password(args.user, args.host, args.save_password)
    backend = ImapBackend(args.host, args.user, password, port=args.port)
    try:
        messages = scan_for_rules(backend, args)
        plan = build_plan(messages, rules, target_bytes=target, own_addresses=[args.user])
        candidates = plan.candidates

        print_plan_header(plan, rules, getattr(args, "rules_source", None))
        for item in plan.to_trash[: args.show]:
            m = item.message
            arrow = "←" if m.direction is Direction.RECEIVED else "→"
            who = ", ".join(m.correspondents) or "?"
            print(
                f"  {human_size(m.size):>9}  {m.date:%Y-%m-%d}  {arrow} {who[:35]:<35}  "
                f"{m.subject[:45]:<45}  [{item.reason}]"
            )
        if 0 < args.show < len(candidates):
            print(f"  … e altri {len(candidates) - args.show}")
        print_protected_and_kept(plan, args.show)

        if not candidates:
            return 0
        if not args.yes:
            print("\nAnteprima: nessuna modifica fatta. Per procedere ripeti con --yes.")
            return 0

        trash = backend.trash_folder()
        if trash is None:
            print("Cestino non trovato sul server: non sposto nulla.", file=sys.stderr)
            return 1

        print(f"\n1/2 Backup e verifica in {archive.root}")
        stats = backup_messages(backend, archive, candidates, progress=backup_progress)
        print(f"\n    {stats.saved} salvati ora, {stats.already} erano già in archivio.")

        print(f"2/2 Spostamento in «{trash}»")
        run_id = datetime.now().strftime("%Y%m%d-%H%M%S")

        def progress(res, total: int) -> None:
            print(
                f"\r    spostati {len(res.moved)}/{total}  ({human_size(res.moved_bytes)})",
                end="",
                flush=True,
            )

        res = move_to_trash(backend, archive, candidates, trash, run_id, progress)
    finally:
        archive.close()
        backend.close()

    print(
        f"\n\nFatto: {len(res.moved)} messaggi nel Cestino, {human_size(res.moved_bytes)} "
        f"liberati (esecuzione {run_id})."
    )
    if res.unverified:
        print(
            f"{len(res.unverified)} lasciati al loro posto: copia nel backup assente o non valida."
        )
    report_move_problems(len(res.uncertain), len(res.not_moved))
    for why in res.errors:
        print(f"Errore: {why}.", file=sys.stderr)
    return 1 if res.errors else 0


def cmd_archive(args: argparse.Namespace) -> int:
    from datetime import timedelta

    from purgio.core.backend import FolderError
    from purgio.core.backup import backup_messages
    from purgio.core.cleanup import move_verified
    from purgio.core.imap import ImapBackend
    from purgio.core.rules import annual_groups

    pattern = "*@" + args.domain.lower().removeprefix("@")
    if pattern not in args.rules.whitelist:
        print(f"Dominio assente dalla whitelist: {pattern}", file=sys.stderr)
        return 2
    password = get_password(args.user, args.host, args.save_password)
    backend = ImapBackend(args.host, args.user, password, port=args.port)
    try:
        sep = backend.archive_separator()
        cutoff = datetime.now() - timedelta(days=args.older_than_days)
        groups = annual_groups(
            scan_for_rules(backend, args), args.rules, pattern, cutoff, args.user
        )
        print(f"Archivio IMAP {pattern} prima del {cutoff:%d/%m/%Y %H:%M}. Quota invariata.")
        for year, batch in sorted(groups.items()):
            received = sum(m.direction is Direction.RECEIVED for m in batch)
            print(
                f"Archivio{sep}{year}: {received} ricevute, "
                f"{len(batch) - received} inviate, {human_size(sum(m.size for m in batch))}"
            )
        if not groups:
            print("Nessun messaggio da archiviare.")
            return 0
        if not args.yes:
            print("Solo anteprima. Per procedere usa --yes e indica il backup con --to.")
            return 0
        archive = open_archive(args)
        if archive is None:
            return 2
        try:
            run = journal_id("archive")
            print(f"Esecuzione {run}")
            for year, batch in sorted(groups.items()):
                dest = f"Archivio{sep}{year}"
                backup_messages(backend, archive, batch, progress=backup_progress)
                backend.ensure_archive(dest)
                result = move_verified(backend, archive, batch, dest, run)
                print(
                    f"{dest}: spostati {len(result.moved)}/{len(batch)}, "
                    f"senza backup valido {len(result.unverified)}"
                )
                report_move_problems(len(result.uncertain), len(result.not_moved))
                for error in result.errors:
                    print(error, file=sys.stderr)
                if len(result.moved) != len(batch):
                    return 1
        finally:
            archive.close()
    except FolderError as error:
        print(error, file=sys.stderr)
        return 1
    finally:
        backend.close()
    return 0


def cmd_runs(args: argparse.Namespace) -> int:
    archive = open_archive(args)
    if archive is None:
        return 2
    try:
        runs = archive.runs()
    finally:
        archive.close()
    if not runs:
        print("Nessuna esecuzione registrata in questo archivio.")
        return 0
    print(f"{'esecuzione':<17}  {'data (UTC)':<19}  {'messaggi':>8}  {'volume':>9}  stato")
    for r in runs:
        if r.restored == 0:
            state = "archiviata" if r.run_id.startswith("archive-") else "nel Cestino"
        elif r.restored >= r.count:
            state = "annullata"
        else:
            state = f"annullata in parte ({r.restored}/{r.count})"
        print(
            f"{r.run_id:<17}  {r.started[:19].replace('T', ' '):<19}  {r.count:>8}  "
            f"{human_size(r.size):>9}  {state}  [{', '.join(r.folders)} → {', '.join(r.dests)}]"
        )
    return 0


def journal_id(kind: str) -> str:
    return f"{kind}-{datetime.now():%Y%m%d-%H%M%S}"


def cmd_undo(args: argparse.Namespace) -> int:
    from purgio.core.imap import ImapBackend
    from purgio.core.restore import split_moves, undo_run

    archive = open_archive(args)
    if archive is None:
        return 2
    try:
        pending, done = split_moves(archive, args.run_id)
        if not pending and not done:
            print(f"Esecuzione {args.run_id} non trovata (vedi «purgio runs»).", file=sys.stderr)
            return 1
        size = sum(m.size or 0 for m in pending)
        print(
            f"Esecuzione {args.run_id}: {len(pending)} messaggi da riportare in origine "
            f"({human_size(size)}), {len(done)} già rimessi a posto."
        )
        for m in pending[: args.show]:
            print(f"  {human_size(m.size or 0):>9}  {m.dest} → {m.folder}  {m.message_id[:60]}")
        if 0 < args.show < len(pending):
            print(f"  … e altri {len(pending) - args.show}")
        if not pending:
            return 0
        if not args.yes:
            print("\nAnteprima: nessuna modifica fatta. Per procedere ripeti con --yes.")
            return 0

        password = get_password(args.user, args.host, args.save_password)
        backend = ImapBackend(args.host, args.user, password, port=args.port)
        try:

            def progress(res, total: int) -> None:
                print(f"\r  riportati {len(res.restored)}/{total}", end="", flush=True)

            res = undo_run(backend, archive, args.run_id, journal_id("undo"), progress)
        finally:
            backend.close()
    finally:
        archive.close()

    print(
        f"\n\nFatto: {len(res.restored)} messaggi riportati nella cartella d'origine "
        f"({human_size(res.restored_bytes)})."
    )
    if res.already_there:
        print(f"{len(res.already_there)} erano già nella cartella d'origine: lasciati stare.")
    report_move_problems(len(res.uncertain), len(res.not_moved))
    if res.unsearchable:
        print(
            f"{len(res.unsearchable)} senza Message-ID cercabile. "
            f"Recuperali dal backup con «purgio restore --run {args.run_id}»."
        )
    if res.not_found:
        print(
            f"{len(res.not_found)} non trovati a destinazione. Si possono ricaricare "
            f"dal backup con: purgio restore --run {args.run_id} …"
        )
    for why in res.folder_errors:
        print(f"Errore: {why}.", file=sys.stderr)
    if res.error:
        print(
            f"Interrotto: {res.error}. Rilancia «purgio undo», oppure ricarica dal backup con "
            f"«purgio restore --run {args.run_id}».",
            file=sys.stderr,
        )
        return 1
    return 1 if res.folder_errors else 0


def cmd_restore(args: argparse.Namespace) -> int:
    from purgio.core.imap import ImapBackend
    from purgio.core.restore import items_for_files, items_for_run, restore_items

    if bool(args.run) == bool(args.files):
        print("Indica un'esecuzione con --run oppure uno o più file .eml.", file=sys.stderr)
        return 2
    archive = open_archive(args)
    if archive is None:
        return 2
    try:
        if args.run:
            items, run_problems = items_for_run(archive, args.run)
            if not items and not run_problems:
                print(f"Esecuzione {args.run} non trovata (vedi «purgio runs»).", file=sys.stderr)
                return 1
            if args.folder:
                items = [replace(it, folder=args.folder) for it in items]
            problems = [(m.message_id or f"UID {m.uid}", why) for m, why in run_problems]
        else:
            items, file_problems = items_for_files(
                archive, [Path(f) for f in args.files], args.folder
            )
            problems = [(str(path), why) for path, why in file_problems]

        print(f"{len(items)} messaggi da ricaricare dal backup con APPEND:")
        for it in items[: args.show]:
            print(f"  {human_size(it.size):>9}  → {it.folder:<12}  {it.path.name}")
        if 0 < args.show < len(items):
            print(f"  … e altri {len(items) - args.show}")
        for what, why in problems:
            print(f"Saltato {what}: {why}", file=sys.stderr)
        if not items:
            return 1 if problems else 0
        if not args.yes:
            print("\nAnteprima: nessuna modifica fatta. Per procedere ripeti con --yes.")
            return 0

        password = get_password(args.user, args.host, args.save_password)
        backend = ImapBackend(args.host, args.user, password, port=args.port)
        try:

            def progress(res, total: int) -> None:
                print(f"\r  ricaricati {len(res.restored)}/{total}", end="", flush=True)

            res = restore_items(backend, archive, items, journal_id("restore"), progress)
        finally:
            backend.close()
    finally:
        archive.close()

    print(f"\n\nFatto: {len(res.restored)} messaggi ricaricati ({human_size(res.restored_bytes)}).")
    if res.already_there:
        print(f"{len(res.already_there)} erano già nella cartella: non aggiunti di nuovo.")
    if res.already_restored:
        print(f"{len(res.already_restored)} già rimessi a posto in precedenza: saltati.")
    for it, why in res.invalid:
        print(f"Non ricaricato {it.path}: {why}", file=sys.stderr)
    return 1 if res.invalid else 0


TO_HELP = "cartella dell'archivio (backup); default: `archive` dell'account nel file"


def add_account_options(p: argparse.ArgumentParser) -> None:
    p.add_argument("--account", help="account del file di configurazione (config.toml)")
    p.add_argument("--config", type=Path, help="percorso del file di configurazione")
    p.add_argument("--host", help="es. imap.zoho.eu")
    p.add_argument("--user", help="indirizzo email / utente IMAP")


def days(value: str) -> int:
    """Giorni da riga di comando, negli stessi limiti del file (0-36500)."""
    from purgio.config import MAX_DAYS

    try:
        n = int(value)
    except ValueError:
        raise argparse.ArgumentTypeError(f"«{value}» non è un numero intero di giorni") from None
    if not 0 <= n <= MAX_DAYS:
        raise argparse.ArgumentTypeError(f"giorni fuori intervallo (0-{MAX_DAYS}): {n}")
    return n


def min_size_mb(value: str) -> float:
    n = float(value)
    if not math.isfinite(n * 1024**2) or n < 0:
        raise argparse.ArgumentTypeError("indica una dimensione finita maggiore o uguale a zero")
    return n


def target_gb(value: str) -> float:
    n = float(value)
    if not math.isfinite(n * 1024**3) or n * 1024**3 < 1:
        raise argparse.ArgumentTypeError("indica un obiettivo finito di almeno un byte")
    return n


def add_rule_options(p: argparse.ArgumentParser) -> None:
    p.add_argument(
        "--min-size-mb",
        type=min_size_mb,
        help="regola base: dimensione minima (default: min_size_mb nel file, altrimenti 20)",
    )
    p.add_argument(
        "--older-than-days",
        type=days,
        help="regola base: età minima (default: older_than_days nel file, altrimenti 365)",
    )
    p.add_argument(
        "--target-gb",
        type=target_gb,
        help="limita solo la regola base: fermati dopo aver liberato N GB coi più pesanti "
        "(lista rossa e scadenze per indirizzo si applicano comunque e contano nel totale)",
    )


def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(prog="purgio", description=__doc__)
    p.add_argument("--version", action="version", version=f"purgio {__version__}")
    sub = p.add_subparsers(dest="command", required=True)

    account = argparse.ArgumentParser(add_help=False)
    add_account_options(account)
    account.add_argument("--port", type=int, help="default 993")
    account.add_argument("--no-sent", action="store_true", help="ignora la posta inviata")
    account.add_argument(
        "--save-password", action="store_true", help="salva la password nel portachiavi"
    )

    scan = sub.add_parser("scan", parents=[account], help="analizza INBOX e Inviata (sola lettura)")
    scan.add_argument("--months", type=int, default=6, help="quanti mesi indietro (default 6)")
    scan.add_argument("--top", type=int, default=20, help="quante righe per classifica")
    scan.set_defaults(func=cmd_scan)

    annual = sub.add_parser("archive", parents=[account], help="archivia per anno sul server IMAP")
    annual.add_argument("--domain", required=True, help="dominio in whitelist")
    annual.add_argument("--older-than-days", type=days, required=True, help="età minima in giorni")
    annual.add_argument("--yes", action="store_true", help="sposta dopo il backup")
    annual.add_argument("--to", help=TO_HELP)
    annual.set_defaults(func=cmd_archive)

    backup = sub.add_parser(
        "backup",
        parents=[account],
        help="salva INBOX e Inviata come .eml in una cartella (non modifica la casella)",
    )
    backup.add_argument(
        "--to", help="cartella dell'archivio, es. la share del NAS (o `archive` nel file)"
    )
    backup.add_argument(
        "--months", type=int, default=0, help="solo gli ultimi N mesi (default: tutto)"
    )
    backup.add_argument("--limit", type=int, help="al massimo N messaggi (per provare)")
    backup.set_defaults(func=cmd_backup)

    plan = sub.add_parser(
        "plan",
        parents=[account],
        help="anteprima delle regole, raggruppata per dominio/indirizzo (sola lettura)",
    )
    add_rule_options(plan)
    plan.add_argument("--top", type=int, default=30, help="quanti gruppi mostrare")
    plan.add_argument("--show", type=int, default=10, help="righe per i protetti")
    plan.set_defaults(func=cmd_plan)

    trash = sub.add_parser(
        "trash",
        parents=[account],
        help="sposta nel Cestino i messaggi vecchi e pesanti, dopo averli salvati",
    )
    trash.add_argument("--to", help=TO_HELP)
    add_rule_options(trash)
    trash.add_argument("--show", type=int, default=30, help="righe di anteprima")
    trash.add_argument("--yes", action="store_true", help="procedi davvero (senza: solo anteprima)")
    trash.set_defaults(func=cmd_trash)

    runs = sub.add_parser("runs", help="elenca le esecuzioni di trash e archive (indice locale)")
    add_account_options(runs)
    runs.add_argument("--to", help=TO_HELP)
    runs.set_defaults(func=cmd_runs)

    undo = sub.add_parser(
        "undo",
        parents=[account],
        help="riporta alla cartella d'origine i messaggi di un'esecuzione",
    )
    undo.add_argument("run_id", help="l'esecuzione da annullare (vedi «purgio runs»)")
    undo.add_argument("--to", help=TO_HELP)
    undo.add_argument("--show", type=int, default=30, help="righe di anteprima")
    undo.add_argument("--yes", action="store_true", help="procedi davvero (senza: solo anteprima)")
    undo.set_defaults(func=cmd_undo)

    restore = sub.add_parser(
        "restore",
        parents=[account],
        help="ricarica sulla casella dei .eml dell'archivio (APPEND, con data e flag)",
    )
    restore.add_argument("files", nargs="*", help="file .eml dell'archivio da ricaricare")
    restore.add_argument(
        "--run", help="ricarica tutti i messaggi di un'esecuzione di trash o archive"
    )
    restore.add_argument(
        "--folder", help="cartella di destinazione (default: quella d'origine del messaggio)"
    )
    restore.add_argument("--to", help=TO_HELP)
    restore.add_argument("--show", type=int, default=30, help="righe di anteprima")
    restore.add_argument(
        "--yes", action="store_true", help="procedi davvero (senza: solo anteprima)"
    )
    restore.set_defaults(func=cmd_restore)
    return p


def apply_config(args: argparse.Namespace) -> None:
    """Completa host/user/port/to col file di configurazione; la riga di comando vince."""
    cli = {"host": args.host, "user": args.user}
    # Non tutti i comandi hanno --to (scan) o --port (runs): si risolve solo ciò che esiste.
    for opt, key in (("to", "archive"), ("port", "port")):
        if hasattr(args, opt) and not (args.func is cmd_archive and opt == "to" and not args.yes):
            cli[key] = getattr(args, opt)
    with_rules = args.func in (cmd_plan, cmd_trash, cmd_archive)
    out = resolve(cli, args.account, args.config, with_rules=with_rules)
    if with_rules:
        args.rules = out["rules"]
        args.rules_source = out.get("rules_source")
    for opt, key in (("host", "host"), ("user", "user"), ("to", "archive"), ("port", "port")):
        if key in out:
            setattr(args, opt, out[key])


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    try:
        apply_config(args)
    except ConfigError as e:
        print(f"Errore: {e}", file=sys.stderr)
        return 2
    return args.func(args)


if __name__ == "__main__":
    raise SystemExit(main())

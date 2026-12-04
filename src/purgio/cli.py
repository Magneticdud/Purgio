"""Riga di comando. Per ora solo `purgio scan`, che non modifica nulla."""

from __future__ import annotations

import argparse
import getpass
import hashlib
import os
import sys
from datetime import date, datetime
from pathlib import Path

from purgio import __version__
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


def cmd_trash(args: argparse.Namespace) -> int:
    from purgio.core.backup import backup_messages
    from purgio.core.cleanup import Criteria, move_to_trash, select_candidates
    from purgio.core.imap import ImapBackend

    archive = open_archive(args)
    if archive is None:
        return 2
    criteria = Criteria(
        min_size=int(args.min_size_mb * 1024 * 1024),
        older_than_days=args.older_than_days,
        target_bytes=int(args.target_gb * 1024**3) if args.target_gb else None,
    )
    directions = [Direction.RECEIVED] if args.no_sent else [Direction.RECEIVED, Direction.SENT]
    password = get_password(args.user, args.host, args.save_password)
    backend = ImapBackend(args.host, args.user, password, port=args.port)
    try:
        print("Scansione della casella…")
        messages = [m for d in directions for m in backend.scan(d, None)]
        sel = select_candidates(messages, criteria)
        report_skipped(backend.skipped)

        print(
            f"\n{len(sel.candidates)} messaggi da almeno {args.min_size_mb:g} MB e più vecchi "
            f"di {args.older_than_days} giorni → Cestino: {human_size(sel.total)}"
        )
        for m in sel.candidates[: args.show]:
            arrow = "←" if m.direction is Direction.RECEIVED else "→"
            who = ", ".join(m.correspondents) or "?"
            print(
                f"  {human_size(m.size):>9}  {m.date:%Y-%m-%d}  {arrow} {who[:35]:<35}  "
                f"{m.subject[:55]}"
            )
        if 0 < args.show < len(sel.candidates):
            print(f"  … e altri {len(sel.candidates) - args.show}")
        if sel.protected:
            print(f"\nProtetti, non verranno toccati: {len(sel.protected)}")
            for m, reason in sel.protected[: args.show]:
                print(
                    f"  {human_size(m.size):>9}  {m.date:%Y-%m-%d}  {reason:<28}  {m.subject[:50]}"
                )

        if not sel.candidates:
            return 0
        if not args.yes:
            print("\nAnteprima: nessuna modifica fatta. Per procedere ripeti con --yes.")
            return 0

        trash = backend.trash_folder()
        if trash is None:
            print("Cestino non trovato sul server: non sposto nulla.", file=sys.stderr)
            return 1

        print(f"\n1/2 Backup e verifica in {archive.root}")
        stats = backup_messages(backend, archive, sel.candidates, progress=backup_progress)
        print(f"\n    {stats.saved} salvati ora, {stats.already} erano già in archivio.")

        print(f"2/2 Spostamento in «{trash}»")
        run_id = datetime.now().strftime("%Y%m%d-%H%M%S")

        def progress(res, total: int) -> None:
            print(
                f"\r    spostati {len(res.moved)}/{total}  ({human_size(res.moved_bytes)})",
                end="",
                flush=True,
            )

        res = move_to_trash(backend, archive, sel.candidates, trash, run_id, progress)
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
    if res.not_moved:
        print(f"{len(res.not_moved)} non spostati dal server.")
    return 0


def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(prog="purgio", description=__doc__)
    p.add_argument("--version", action="version", version=f"purgio {__version__}")
    sub = p.add_subparsers(dest="command", required=True)

    account = argparse.ArgumentParser(add_help=False)
    account.add_argument("--host", required=True, help="es. imap.zoho.eu")
    account.add_argument("--port", type=int, default=993)
    account.add_argument("--user", required=True, help="indirizzo email / utente IMAP")
    account.add_argument("--no-sent", action="store_true", help="ignora la posta inviata")
    account.add_argument(
        "--save-password", action="store_true", help="salva la password nel portachiavi"
    )

    scan = sub.add_parser("scan", parents=[account], help="analizza INBOX e Inviata (sola lettura)")
    scan.add_argument("--months", type=int, default=6, help="quanti mesi indietro (default 6)")
    scan.add_argument("--top", type=int, default=20, help="quante righe per classifica")
    scan.set_defaults(func=cmd_scan)

    backup = sub.add_parser(
        "backup",
        parents=[account],
        help="salva INBOX e Inviata come .eml in una cartella (non modifica la casella)",
    )
    backup.add_argument("--to", required=True, help="cartella dell'archivio, es. la share del NAS")
    backup.add_argument(
        "--months", type=int, default=0, help="solo gli ultimi N mesi (default: tutto)"
    )
    backup.add_argument("--limit", type=int, help="al massimo N messaggi (per provare)")
    backup.set_defaults(func=cmd_backup)

    trash = sub.add_parser(
        "trash",
        parents=[account],
        help="sposta nel Cestino i messaggi vecchi e pesanti, dopo averli salvati",
    )
    trash.add_argument("--to", required=True, help="cartella dell'archivio (backup)")
    trash.add_argument("--min-size-mb", type=float, default=20, help="default 20")
    trash.add_argument("--older-than-days", type=int, default=365, help="default 365")
    trash.add_argument("--target-gb", type=float, help="fermati dopo aver liberato N GB")
    trash.add_argument("--show", type=int, default=30, help="righe di anteprima")
    trash.add_argument("--yes", action="store_true", help="procedi davvero (senza: solo anteprima)")
    trash.set_defaults(func=cmd_trash)
    return p


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    return args.func(args)


if __name__ == "__main__":
    raise SystemExit(main())

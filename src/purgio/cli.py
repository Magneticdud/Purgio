"""Riga di comando. Per ora solo `purgio scan`, che non modifica nulla."""

from __future__ import annotations

import argparse
import getpass
import os
import sys
from datetime import date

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


def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(prog="purgio", description=__doc__)
    p.add_argument("--version", action="version", version=f"purgio {__version__}")
    sub = p.add_subparsers(dest="command", required=True)

    scan = sub.add_parser("scan", help="analizza INBOX e Inviata (sola lettura)")
    scan.add_argument("--host", required=True, help="es. imap.zoho.eu")
    scan.add_argument("--port", type=int, default=993)
    scan.add_argument("--user", required=True, help="indirizzo email / utente IMAP")
    scan.add_argument("--months", type=int, default=6, help="quanti mesi indietro (default 6)")
    scan.add_argument("--top", type=int, default=20, help="quante righe per classifica")
    scan.add_argument("--no-sent", action="store_true", help="non analizzare la posta inviata")
    scan.add_argument(
        "--save-password", action="store_true", help="salva la password nel portachiavi"
    )
    scan.set_defaults(func=cmd_scan)
    return p


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    return args.func(args)


if __name__ == "__main__":
    raise SystemExit(main())

"""Run with python -m order_agent. This CLI is local-only."""

import argparse
import json
import sqlite3
import sys
from pathlib import Path

from . import current, database, history, ingest, snapshot, update_pending
from .ollama import suggest


def load(path):
    return json.loads(path.read_text(encoding="utf-8-sig"))


def demo():
    sample = load(Path(__file__).resolve().parent.parent / "examples" / "overdue.json")
    with database(":memory:") as db:
        first = ingest(db, sample)
        repeat = ingest(db, sample)
        missing = ingest(db, {**sample, "delivery_id": "delivery-2",
                              "order_id": "B-202", "available": None})
        approved = update_pending(db, (sample["shop"], sample["order_id"]),
                                  first["case"]["version"], review="approve")
        return {"demo": "offline / in-memory / synthetic",
                "overdue": first["case"], "replay": repeat["result"],
                "uncertain": missing["case"], "after_review": approved["state"],
                "outbound_messages": 0}


def run(args):
    if args.command == "demo":
        return demo()
    with database(args.db) as db:
        if args.command == "ingest":
            return ingest(db, load(args.file))
        if args.command == "list":
            return [snapshot(row) for row in db.execute(
                "SELECT * FROM cases ORDER BY shop,order_id")]
        key = args.shop, args.order
        if args.command == "show":
            return {"case": current(db, key), "history": history(db, key)}
        if args.command == "advise":
            case = current(db, key)
            if case["state"] != "pending" or case["version"] != args.version:
                raise ValueError("reload a pending case and use the displayed version")
            action = suggest(case, args.model)
            return update_pending(db, key, args.version, action=action)
        return update_pending(db, key, args.version, review=args.decision)


def main():
    parser = argparse.ArgumentParser(description="Order Exception Agent | local sandbox")
    parser.add_argument("--db", default="cases.sqlite3", help="SQLite database path")
    commands = parser.add_subparsers(dest="command", required=True)
    commands.add_parser("demo", help="simulate the workflow without touching saved cases")
    commands.add_parser("list", help="list tracked order snapshots")
    commands.add_parser("ingest", help="process one normalized JSON snapshot").add_argument(
        "file", type=Path)
    for name in ("show", "review", "advise"):
        sub = commands.add_parser(name)
        sub.add_argument("shop")
        sub.add_argument("order")
        if name != "show":
            sub.add_argument("--version", type=int, required=True)
        if name == "review":
            sub.add_argument("decision", choices=["approve", "reject"])
        if name == "advise":
            sub.add_argument("--model", required=True, help="installed local Ollama model")
    try:
        data = run(parser.parse_args())
    except (ValueError, OSError, OverflowError, sqlite3.Error) as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 2
    print(json.dumps(data, ensure_ascii=False, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

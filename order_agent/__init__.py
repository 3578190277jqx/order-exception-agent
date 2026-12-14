"""A replayable, local order-exception workbench. No commerce side effects."""

import hashlib
import json
import re
import sqlite3
from contextlib import contextmanager
from datetime import datetime, timedelta, timezone

ID = re.compile(r"[A-Za-z0-9_.-]{1,80}")
FIELDS = {"shop", "order_id", "delivery_id", "as_of", "payment", "fulfillment",
          "paid_at", "sla_hours", "available"}
ACTIONS = {
    "verify_pick": "核对仓库拣货记录",
    "check_handover": "核对承运商交接记录",
    "verify_restock": "核对补货与在途记录",
    "review_alternative": "由运营检查是否有可替代库存",
}
DRAFT = ("We're sorry for the delay. Our latest records show that your order "
         "has not shipped within the expected dispatch window. We need to "
         "check its status before confirming a shipping date.")


def stamp(raw):
    if not isinstance(raw, str) or "T" not in raw:
        raise ValueError("expected an ISO 8601 timestamp with time zone")
    dt = datetime.fromisoformat(raw.replace("Z", "+00:00"))
    if dt.utcoffset() is None:
        raise ValueError("time zone is required")
    return dt.astimezone(timezone.utc)


def classify(event):
    """Classify one complete, normalized snapshot, never a partial update."""
    observed = stamp(event["as_of"])
    payment, shipping = event.get("payment"), event.get("fulfillment")
    if payment in ("unpaid", "refunded") or shipping in ("shipped", "cancelled"):
        return {"state": "clear", "reason": "not_applicable"}
    if payment != "paid" or shipping != "unfulfilled":
        return {"state": "manual", "reason": "unknown_order_state"}
    hours = event.get("sla_hours")
    if type(hours) is not int or not 1 <= hours <= 8760:
        return {"state": "manual", "reason": "missing_or_invalid_sla"}
    try:
        paid = stamp(event.get("paid_at"))
        deadline = paid + timedelta(hours=hours)
    except (ValueError, OverflowError):
        return {"state": "manual", "reason": "invalid_paid_at"}
    if paid > observed:
        return {"state": "manual", "reason": "future_payment"}
    evidence = {
        "payment": payment, "fulfillment": shipping, "sla_hours": hours,
        "paid_at": paid.isoformat(), "due_at": deadline.isoformat(),
    }
    if observed <= deadline:
        return {"state": "clear", "reason": "within_sla", "evidence": evidence}
    count = event.get("available")
    if type(count) is not int or not 0 <= count <= 1_000_000_000:
        return {"state": "manual", "reason": "missing_or_invalid_stock", "evidence": evidence}
    evidence["available"] = count
    options = (["verify_pick", "check_handover"] if count else
               ["verify_restock", "review_alternative"])
    return {"state": "pending", "reason": "overdue_unshipped", "evidence": evidence,
            "options": options, "action": options[0], "draft": DRAFT, "source": "rules"}


def encode(data):
    return json.dumps(data, ensure_ascii=False, sort_keys=True, allow_nan=False)


@contextmanager
def database(path):
    db = sqlite3.connect(path, timeout=10, isolation_level=None)
    db.row_factory = sqlite3.Row
    try:
        db.executescript("""
            CREATE TABLE IF NOT EXISTS deliveries (
                shop TEXT NOT NULL, delivery_id TEXT NOT NULL, digest TEXT NOT NULL,
                PRIMARY KEY (shop, delivery_id)
            );
            CREATE TABLE IF NOT EXISTS cases (
                shop TEXT NOT NULL, order_id TEXT NOT NULL, observed TEXT NOT NULL,
                version INTEGER NOT NULL, decision TEXT NOT NULL,
                PRIMARY KEY (shop, order_id)
            );
            CREATE TABLE IF NOT EXISTS history (
                seq INTEGER PRIMARY KEY, shop TEXT NOT NULL, order_id TEXT NOT NULL,
                kind TEXT NOT NULL, data TEXT NOT NULL,
                recorded_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
            );
            CREATE INDEX IF NOT EXISTS by_order ON history(shop, order_id, seq);
        """)
        yield db
    finally:
        db.close()


@contextmanager
def atomic(db):
    # Acquire the writer lock before checking deduplication and expected version.
    db.execute("BEGIN IMMEDIATE")
    try:
        yield
        db.commit()
    except BaseException:
        db.rollback()
        raise


def record(db, key, kind, data):
    db.execute("INSERT INTO history(shop,order_id,kind,data) VALUES (?,?,?,?)",
               (*key, kind, encode(data)))


def snapshot(row):
    result = dict(row)
    result.update(json.loads(result.pop("decision")))
    if "action" in result:
        result["next_check"] = ACTIONS[result["action"]]
    return result


def current(db, key):
    row = db.execute("SELECT * FROM cases WHERE shop=? AND order_id=?", key).fetchone()
    if row is None:
        raise ValueError("case not found")
    return snapshot(row)


def history(db, key):
    rows = db.execute("SELECT kind,data,recorded_at FROM history "
                      "WHERE shop=? AND order_id=? ORDER BY seq", key)
    return [dict(row) | {"data": json.loads(row["data"])} for row in rows]


def ingest(db, event):
    if not isinstance(event, dict) or event.keys() - FIELDS:
        raise ValueError("expected a normalized snapshot; extra fields are not accepted")
    for name in ("shop", "order_id", "delivery_id"):
        value = event.get(name)
        if not isinstance(value, str) or not ID.fullmatch(value):
            raise ValueError(f"invalid {name}")
    key = event["shop"], event["order_id"]
    delivery = event["delivery_id"]
    observed = stamp(event.get("as_of"))
    proposal = classify(event)
    digest = hashlib.sha256(encode(event).encode()).hexdigest()
    with atomic(db):
        seen = db.execute("SELECT digest FROM deliveries WHERE shop=? AND delivery_id=?",
                          (key[0], delivery)).fetchone()
        if seen:
            if seen["digest"] != digest:
                raise ValueError("delivery_id was reused with a different payload")
            return {"result": "duplicate", "case": current(db, key)}
        db.execute("INSERT INTO deliveries VALUES(?,?,?)", (key[0], delivery, digest))
        old = db.execute("SELECT * FROM cases WHERE shop=? AND order_id=?", key).fetchone()
        version = 1
        result = "created"
        if old:
            old_time = stamp(old["observed"])
            if observed < old_time:
                record(db, key, "stale", {"delivery_id": delivery, "as_of": observed.isoformat()})
                return {"result": "stale", "case": snapshot(old)}
            prior = json.loads(old["decision"])
            # Reobserving identical business facts must not undo a review or model choice.
            stable = ("reason", "evidence", "options")
            if all(prior.get(k) == proposal.get(k) for k in stable):
                db.execute("UPDATE cases SET observed=? WHERE shop=? AND order_id=?",
                           (observed.isoformat(), *key))
                record(db, key, "unchanged", {"delivery_id": delivery, "as_of": observed.isoformat()})
                return {"result": "unchanged", "case": current(db, key)}
            if observed == old_time:
                if prior["reason"] == "conflicting_snapshots":
                    return {"result": "conflict", "case": snapshot(old)}
                proposal = {"state": "manual", "reason": "conflicting_snapshots"}
                result = "conflict"
            else:
                result = "updated"
            version = old["version"] + 1
        db.execute("""
            INSERT INTO cases VALUES (?,?,?,?,?)
            ON CONFLICT(shop,order_id) DO UPDATE SET
                observed=excluded.observed, version=excluded.version, decision=excluded.decision
        """, (*key, observed.isoformat(), version, encode(proposal)))
        record(db, key, result, {"delivery_id": delivery, "version": version,
                                 "as_of": observed.isoformat(), "decision": proposal})
        return {"result": result, "case": current(db, key)}


def update_pending(db, key, expected, *, review=None, action=None):
    """Never hold a writer lock across a model call; reject obsolete results."""
    with atomic(db):
        now = current(db, key)
        if now["state"] != "pending" or now["version"] != expected:
            raise ValueError("case is not pending at this version; reload before reviewing")
        decision = json.loads(db.execute(
            "SELECT decision FROM cases WHERE shop=? AND order_id=?", key).fetchone()[0])
        if review in ("approve", "reject") and action is None:
            decision["state"] = "approved" if review == "approve" else "rejected"
            kind = review
        elif review is None and action in decision["options"]:
            decision.update(action=action, source="ollama")
            kind = "advise"
        else:
            raise ValueError("unsupported decision or action")
        db.execute("UPDATE cases SET decision=?,version=version+1 WHERE shop=? AND order_id=?",
                   (encode(decision), *key))
        record(db, key, kind, {"version": expected + 1, "decision": decision})
        return current(db, key)

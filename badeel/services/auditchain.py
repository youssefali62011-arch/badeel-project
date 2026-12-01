"""Tamper-evident change log (hash chain).

Every row of audit_log stores row_hash = SHA-256(previous row's hash + this
row's data). Changing a row changes its hash, so the next row no longer
links to it; deleting a row breaks the link between its two neighbours;
swapping two rows changes both. verify() walks the chain from the first
row and reports the first row that does not fit.

A chain alone cannot notice the newest rows being cut off, or the whole
log being rewritten with fresh hashes. For that, write_anchor() saves the
last row's id and hash once a day to a file outside the database
(instance/audit_anchors.jsonl). verify() checks that every saved anchor
still matches. Copy that file somewhere else (an e-mail, a private repo)
for real protection: whoever controls the server controls the file too.

Reference: S. A. Crosby and D. S. Wallach, "Efficient Data Structures for
Tamper-Evident Logging", USENIX Security 2009.
"""
import hashlib
import json
import os
from datetime import datetime, timezone

from flask import current_app

from badeel import db

GENESIS = "0" * 64          # the "previous hash" of the very first row


def row_hash(prev_hash, row):
    """SHA-256 of the previous hash and every column of the row, in a fixed order."""
    data = json.dumps(
        [prev_hash, row["id"], row["user_id"], row["action"], row["detail"], row["created_at"]],
        ensure_ascii=False, separators=(",", ":"))
    return hashlib.sha256(data.encode("utf-8")).hexdigest()


def append(user_id, action, detail, created_at):
    """Insert one row and link it to the chain.

    The INSERT comes first: it takes SQLite's write lock, so no other
    request can add a row until this transaction commits. Only then is the
    previous row read, which makes two requests at the same time impossible
    to link to the same parent.
    """
    cur = db.execute(
        "INSERT INTO audit_log (user_id, action, detail, created_at) VALUES (?, ?, ?, ?)",
        (user_id, action, detail, created_at))
    new_id = cur.lastrowid
    prev = db.one("SELECT row_hash FROM audit_log WHERE id < ? ORDER BY id DESC LIMIT 1",
                  (new_id,))
    row = db.one("SELECT id, user_id, action, detail, created_at FROM audit_log WHERE id = ?",
                 (new_id,))
    db.execute("UPDATE audit_log SET row_hash = ? WHERE id = ?",
               (row_hash(prev["row_hash"] if prev else GENESIS, row), new_id))
    return new_id


def backfill():
    """Give hashes to a log written before this feature existed.

    Only when no row has a hash yet: a single row without a hash in the
    middle of a chained log means someone inserted it by hand, and verify()
    must report it rather than this function quietly absorbing it.
    """
    stats = db.one("SELECT COUNT(*) AS n, COUNT(row_hash) AS hashed FROM audit_log")
    if not stats["n"] or stats["hashed"]:
        return 0
    prev = GENESIS
    rows = db.query("SELECT id, user_id, action, detail, created_at FROM audit_log ORDER BY id")
    for row in rows:
        prev = row_hash(prev, row)
        db.execute("UPDATE audit_log SET row_hash = ? WHERE id = ?", (prev, row["id"]))
    return len(rows)


# ------------------------------------------------------------------ anchors
def anchor_file():
    default = os.path.join(os.path.dirname(current_app.config["DATABASE"]), "audit_anchors.jsonl")
    return os.environ.get("BADEEL_AUDIT_ANCHOR_FILE", default)


def read_anchors():
    path = anchor_file()
    if not os.path.exists(path):
        return []
    with open(path, encoding="utf-8") as f:
        return [json.loads(line) for line in f if line.strip()]


def write_anchor(force=False):
    """Save today's last id and hash, once a day (or now, with force=True).

    Call it only after verify() said the log is intact, so a tampered log
    is never anchored.
    """
    last = db.one("SELECT id, row_hash FROM audit_log ORDER BY id DESC LIMIT 1")
    if not last or not last["row_hash"]:
        return None
    today = datetime.now(timezone.utc).strftime("%Y-%m-%d")
    anchors = read_anchors()
    if anchors and not force and anchors[-1]["date"] == today:
        return None
    if anchors and anchors[-1]["last_id"] == last["id"]:
        return None                       # nothing new since the last anchor
    anchor = {"date": today, "last_id": last["id"], "last_hash": last["row_hash"],
              "rows": db.one("SELECT COUNT(*) AS n FROM audit_log")["n"]}
    with open(anchor_file(), "a", encoding="utf-8") as f:
        f.write(json.dumps(anchor) + "\n")
    return anchor


def clear_anchors():
    """Used by reset-demo, which empties the log on purpose."""
    if os.path.exists(anchor_file()):
        os.remove(anchor_file())


# ------------------------------------------------------------------ verify
def verify():
    """Walk the whole chain. Returns a dict:

    ok        True when nothing was changed, deleted or reordered
    checked   number of rows checked
    bad_id    id of the first row that does not fit (None when ok)
    reason    'changed', 'missing_before', 'no_hash', 'anchor_missing' or 'anchor_changed'
    """
    rows = db.query(
        "SELECT id, user_id, action, detail, created_at, row_hash FROM audit_log ORDER BY id")
    result = {"ok": True, "checked": len(rows), "bad_id": None, "reason": None}

    def fail(bad_id, reason):
        result.update(ok=False, bad_id=bad_id, reason=reason)
        return result

    prev_hash, prev_id = GENESIS, None
    for row in rows:
        if not row["row_hash"]:
            return fail(row["id"], "no_hash")
        if row_hash(prev_hash, row) != row["row_hash"]:
            # ids only grow by one, so a gap means the row before this one was deleted
            gap = prev_id is not None and row["id"] != prev_id + 1
            return fail(row["id"], "missing_before" if gap else "changed")
        prev_hash, prev_id = row["row_hash"], row["id"]

    by_id = {r["id"]: r["row_hash"] for r in rows}
    for a in read_anchors():
        if a["last_id"] not in by_id:
            return fail(a["last_id"], "anchor_missing")
        if by_id[a["last_id"]] != a["last_hash"]:
            return fail(a["last_id"], "anchor_changed")
    return result


def describe(result, tr):
    """One sentence for the admin page and the command line."""
    if result["ok"]:
        return tr(f"The change log is intact ({result['checked']} rows checked).",
                  f"السجل سليم (اتراجع {result['checked']} سطر).")
    n = result["bad_id"]
    texts = {
        "changed": (f"Tampering detected: row {n} was changed, or the rows around it were reordered.",
                    f"فيه تلاعب: السطر رقم {n} اتعدّل، أو ترتيب السطور اللي حواليه اتغير."),
        "missing_before": (f"Tampering detected: a row just before row {n} was deleted.",
                           f"فيه تلاعب: سطر قبل السطر رقم {n} اتمسح."),
        "no_hash": (f"Tampering detected: row {n} was added without going through the application.",
                    f"فيه تلاعب: السطر رقم {n} اتضاف من غير ما يعدّي على الموقع."),
        "anchor_missing": (f"Tampering detected: row {n}, saved in a daily anchor, no longer exists "
                           "(the newest rows were deleted).",
                           f"فيه تلاعب: السطر رقم {n} المحفوظ في البصمة اليومية مش موجود "
                           "(آخر السطور اتمسحت)."),
        "anchor_changed": (f"Tampering detected: row {n} does not match the daily anchor "
                           "(the log was rewritten).",
                           f"فيه تلاعب: السطر رقم {n} مش مطابق للبصمة اليومية (السجل اتكتب من جديد)."),
    }
    en, ar = texts[result["reason"]]
    return tr(en, ar)

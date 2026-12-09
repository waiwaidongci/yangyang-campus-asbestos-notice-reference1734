"""Accept a recovered backup notice by notice, or roll a whole edition back."""
from contextlib import closing
from pathlib import Path
import json
import re
import sqlite3
import time

from ..codec import encode
from ..errors import ServiceError
from ..snapshot_report import inspect
from . import decisions, index, releases

RULE = ("Isolate each notice that lost its retrieval basis while failures stay within "
        "one in four of the edition; roll the whole edition back beyond that")

REQUIRED_TABLES = {"live_shelf", "editions", "edition_contents", "document_revisions", "document_terms"}


def configure(db):
    db.execute("""CREATE TABLE IF NOT EXISTS recovery_orders (
        sha256 TEXT PRIMARY KEY, decision TEXT NOT NULL, report TEXT NOT NULL,
        created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
    )""")


def _digest(value):
    text = releases.text(value, 64)
    if not re.fullmatch(r"[0-9a-f]{64}", text):
        raise ValueError("Expected a 64-character lower-case SHA-256 digest")
    return text


def _path(value):
    if not isinstance(value, str) or not 1 <= len(value) <= 512 or "\x00" in value:
        raise ValueError("Expected a snapshot path of 1-512 characters")
    return value


def _active_rows(snap):
    shelves = {}
    for ident, generation, active in snap.execute(
            "SELECT id, generation, active FROM live_shelf WHERE active IS NOT NULL ORDER BY id"):
        shelves[ident] = {"generation": generation, "active": active}
    contents = {}
    for shelf, edition, document, digest in snap.execute(
            """SELECT c.shelf, c.edition, c.document, c.digest FROM edition_contents c
               JOIN live_shelf s ON s.id=c.shelf AND s.active=c.edition
               ORDER BY c.shelf, c.document"""):
        contents.setdefault((shelf, edition), []).append((document, digest))
    revisions = {}
    for shelf, document, digest, record in snap.execute(
            """SELECT d.shelf, d.document, d.digest, d.record FROM document_revisions d
               JOIN edition_contents c ON c.shelf=d.shelf AND c.document=d.document AND c.digest=d.digest
               JOIN live_shelf s ON s.id=c.shelf AND s.active=c.edition"""):
        revisions[(shelf, document, digest)] = record
    terms = {}
    checked_terms = 0
    for shelf, document, digest, term, weight in snap.execute(
            """SELECT t.shelf, t.document, t.digest, t.term, t.weight FROM document_terms t
               JOIN edition_contents c ON c.shelf=t.shelf AND c.document=t.document AND c.digest=t.digest
               JOIN live_shelf s ON s.id=c.shelf AND s.active=c.edition"""):
        terms.setdefault((shelf, document, digest), {})[term] = weight
        checked_terms += 1
    return shelves, contents, revisions, terms, checked_terms


def _check_notice(revisions, terms, key):
    stored = revisions.get(key)
    if stored is None:
        return "revision_missing"
    try:
        record = json.loads(stored)
        payload = decisions.validate(record)
        if payload != record:
            raise ValueError("Stored record is not canonical")
    except (TypeError, ValueError, KeyError):
        return "record_invalid"
    actual = terms.get(key)
    if actual is None:
        return "terms_missing"
    if actual != index.vector(payload):
        return "terms_mismatch"
    return None


def precheck(path):
    """Recheck every active-edition notice in the backup against its retrieval basis."""
    started = time.monotonic()
    source = Path(path).resolve(strict=True)
    with closing(sqlite3.connect(source.as_uri() + "?mode=ro&immutable=1", uri=True)) as snap:
        shelves, contents, revisions, terms, checked_terms = _active_rows(snap)
    editions = []
    for (shelf_id, edition), documents in sorted(contents.items()):
        usable, failures = [], []
        for document, digest in documents:
            reason = _check_notice(revisions, terms, (shelf_id, document, digest))
            if reason is None:
                usable.append(document)
            else:
                failures.append({"shelf": shelf_id, "edition": edition, "document": document,
                                 "digest": digest, "reason": reason})
        checked, failed = len(documents), len(failures)
        if not failed:
            decision = "accepted"
        elif failed * 4 <= checked:
            decision = "isolated"
        else:
            decision = "rolled_back"
        editions.append({"shelf": shelf_id, "edition": edition,
                         "generation": shelves[shelf_id]["generation"], "decision": decision,
                         "checked": checked, "failed": failed,
                         "usable": usable if decision != "rolled_back" else [], "failures": failures})
    return editions, checked_terms, round((time.monotonic() - started) * 1000)


def _order(manifest, editions, checked_terms, precheck_ms, created):
    outcomes = [item["decision"] for item in editions]
    if all(outcome == "accepted" for outcome in outcomes):
        decision = "accepted"
    elif all(outcome == "rolled_back" for outcome in outcomes):
        decision = "rolled_back"
    else:
        decision = "isolated"
    return {
        "snapshot": {"name": manifest["name"], "sha256": manifest["sha256"], "bytes": manifest["bytes"]},
        "decision": decision,
        "recovered": [{name: item[name] for name in
                       ("shelf", "edition", "generation", "decision", "checked", "failed")}
                      for item in editions],
        "usable": [{"shelf": item["shelf"], "edition": item["edition"], "documents": item["usable"]}
                   for item in editions],
        "isolated": [failure for item in editions if item["decision"] == "isolated"
                     for failure in item["failures"]],
        "basis": {"integrity": "ok", "checked_documents": sum(item["checked"] for item in editions),
                  "checked_terms": checked_terms, "precheck_ms": precheck_ms, "rule": RULE,
                  "failures": [failure for item in editions for failure in item["failures"]]},
        "created_at": created,
    }


def accept(db, data):
    releases.fields(data, ("snapshot",), ("sha256",))
    path = _path(data["snapshot"])
    expected = _digest(data["sha256"]) if "sha256" in data else None
    try:
        manifest = inspect(path, expected_digest=expected)
    except (OSError, ValueError, sqlite3.Error) as exc:
        raise ServiceError(422, "snapshot_unavailable", str(exc)) from exc
    if not REQUIRED_TABLES <= set(manifest["table_rows"]):
        raise ServiceError(422, "snapshot_incompatible", "Snapshot does not hold service evidence tables")
    digest = manifest["sha256"]
    existing = db.execute("SELECT report FROM recovery_orders WHERE sha256=?", (digest,)).fetchone()
    if existing:
        return json.loads(existing["report"]) | {"replayed": True}
    try:
        editions, checked_terms, precheck_ms = precheck(path)
    except (OSError, sqlite3.Error) as exc:
        raise ServiceError(422, "snapshot_unavailable", str(exc)) from exc
    created = db.execute("SELECT CURRENT_TIMESTAMP").fetchone()[0]
    order = _order(manifest, editions, checked_terms, precheck_ms, created)
    db.execute("INSERT INTO recovery_orders VALUES(?,?,?,?)",
               (digest, order["decision"], encode(order), created))
    return order | {"replayed": False}


def read(db, data):
    releases.fields(data, ("sha256",))
    row = db.execute("SELECT report FROM recovery_orders WHERE sha256=?",
                     (_digest(data["sha256"]),)).fetchone()
    if row is None:
        raise ServiceError(404, "recovery_unknown", "No recovery acceptance is recorded for that backup")
    return json.loads(row["report"])

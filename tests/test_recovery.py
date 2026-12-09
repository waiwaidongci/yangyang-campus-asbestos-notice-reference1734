"""Verify recovery acceptance: per-notice isolation, edition rollback and read-back orders."""
from contextlib import closing
import sqlite3
import time

from service import snapshot
from service.codec import encode, payload_hash
from service.domain import decisions, index
from tests.test_cycle import EvidenceCase


def notice_row(number):
    return {
        "operation": "upsert", "scope": "published", "starts": 10, "until": 100,
        "document": f"notice-{number:03}",
        "record": {
            "heading": f"北园第 {number} 号公开告示",
            "quotation": f"房区 {number} 自 650 小时起停止公众通行，公告窗口到 702 小时。",
            "campus": "songlan", "building": "north-learning",
            "aliases": [f"北园 楼 {number}"], "zone_id": f"zone-{number:03}",
            "zones": [f"区域 {number}"], "window": [650, 702],
            "kind": "announcement", "notice_number": number,
        },
    }


CORRECTION = {
    "operation": "upsert", "scope": "published", "starts": 10, "until": 100,
    "document": "correction-slip",
    "record": {
        "heading": "北园连廊第 28 号公开告示",
        "quotation": "31 号更正：北园原 206 连廊归求知楼东侧连桥，公众停用窗口调整到 686–744 小时。",
        "campus": "songlan", "building": "north-learning", "aliases": ["求知楼"],
        "zone_id": "north-hall-206", "zones": ["东侧连桥 206"], "window": [686, 744],
        "kind": "schedule-correction", "notice_number": 31,
    },
}


class RecoveryAcceptanceTests(EvidenceCase):
    def build_edition(self, rows, shelf="reading-room", edition="recovered-edition"):
        self.call("open-evidence-shelf", {"shelf": shelf, "clock": 10})
        self.call("stage-campus-public-notices",
                  {"shelf": shelf, "edition": edition, "expected_generation": 0, "rows": rows})
        self.call("publish-campus-notice-edition",
                  {"shelf": shelf, "edition": edition, "expected_generation": 0})

    def snapshot_live(self, name="backup.sqlite3"):
        target = self.db.with_name(name)
        snapshot.create(self.db, target)
        return target

    def corrupt(self, target, sql, parameters=()):
        with closing(sqlite3.connect(target)) as db:
            db.execute(sql, parameters)
            db.commit()

    def drop_terms(self, target, documents, shelf=None):
        marks = ",".join("?" for _ in documents)
        clause = "document IN ({})".format(marks)
        if shelf is not None:
            clause = "shelf=? AND " + clause
            documents = [shelf, *documents]
        self.corrupt(target, f"DELETE FROM document_terms WHERE {clause}", documents)

    def test_isolated_notices_leave_usable_scope_and_correction_intact(self):
        self.build_edition([notice_row(number) for number in range(1, 41)] + [CORRECTION])
        target = self.snapshot_live()
        missing = [f"notice-{number:03}" for number in (3, 11, 17, 23, 29, 40)]
        self.drop_terms(target, missing)
        result = self.call("accept-snapshot-recovery", {"snapshot": str(target)})
        self.assertFalse(result["replayed"])
        self.assertEqual(result["decision"], "isolated")
        self.assertEqual({row["document"] for row in result["isolated"]}, set(missing))
        self.assertEqual({row["reason"] for row in result["isolated"]}, {"terms_missing"})
        recovered, = result["recovered"]
        self.assertEqual((recovered["edition"], recovered["decision"], recovered["failed"]),
                         ("recovered-edition", "isolated", 6))
        usable, = result["usable"]
        self.assertEqual(len(usable["documents"]), 41 - 6)
        self.assertIn("correction-slip", usable["documents"])
        self.assertTrue(set(missing).isdisjoint(usable["documents"]))
        self.assertEqual(result["basis"]["checked_documents"], 41)
        self.assertEqual(result["basis"]["integrity"], "ok")
        reread = self.call("read-recovery-acceptance", {"sha256": result["snapshot"]["sha256"]})
        self.assertEqual(reread, {key: result[key] for key in reread})
        self.assertEqual(reread["usable"], result["usable"])
        self.assertEqual(reread["recovered"], result["recovered"])
        self.assertEqual(reread["basis"], result["basis"])

    def test_retrying_the_same_backup_never_adds_a_recovery_order(self):
        self.build_edition([notice_row(number) for number in range(1, 5)])
        target = self.snapshot_live()
        first = self.call("accept-snapshot-recovery", {"snapshot": str(target)})
        again = self.call("accept-snapshot-recovery", {"snapshot": str(target)})
        self.assertTrue(again["replayed"])
        self.assertEqual(again["created_at"], first["created_at"])
        self.assertEqual(again["basis"], first["basis"])
        duplicate = self.db.with_name("duplicate.sqlite3")
        duplicate.write_bytes(target.read_bytes())
        third = self.call("accept-snapshot-recovery", {"snapshot": str(duplicate)})
        self.assertTrue(third["replayed"])
        with self.app.storage.connection() as conn:
            count = conn.execute("SELECT count(*) FROM recovery_orders").fetchone()[0]
        self.assertEqual(count, 1)
        self.drop_terms(target, ["notice-001"])
        changed = self.call("accept-snapshot-recovery", {"snapshot": str(target)})
        self.assertFalse(changed["replayed"])
        with self.app.storage.connection() as conn:
            count = conn.execute("SELECT count(*) FROM recovery_orders").fetchone()[0]
        self.assertEqual(count, 2)

    def test_widespread_loss_rolls_back_the_whole_edition(self):
        self.build_edition([notice_row(number) for number in range(1, 9)])
        target = self.snapshot_live()
        self.drop_terms(target, [f"notice-{number:03}" for number in (1, 2, 3, 4, 5, 6)])
        result = self.call("accept-snapshot-recovery", {"snapshot": str(target)})
        self.assertEqual(result["decision"], "rolled_back")
        recovered, = result["recovered"]
        self.assertEqual((recovered["decision"], recovered["checked"], recovered["failed"]),
                         ("rolled_back", 8, 6))
        self.assertEqual(result["usable"][0]["documents"], [])
        self.assertEqual(result["isolated"], [])
        self.assertEqual(len(result["basis"]["failures"]), 6)

    def test_one_in_four_boundary_still_isolates(self):
        self.build_edition([notice_row(number) for number in range(1, 9)])
        target = self.snapshot_live()
        self.drop_terms(target, ["notice-001", "notice-002"])
        result = self.call("accept-snapshot-recovery", {"snapshot": str(target)})
        self.assertEqual(result["decision"], "isolated")
        self.assertEqual(len(result["isolated"]), 2)
        self.assertEqual(len(result["usable"][0]["documents"]), 6)

    def test_clean_backup_is_fully_accepted(self):
        self.build_edition([notice_row(number) for number in range(1, 4)] + [CORRECTION])
        target = self.snapshot_live()
        result = self.call("accept-snapshot-recovery", {"snapshot": str(target)})
        self.assertEqual(result["decision"], "accepted")
        self.assertEqual(result["isolated"], [])
        self.assertEqual(result["basis"]["failures"], [])
        self.assertEqual(len(result["usable"][0]["documents"]), 4)

    def test_damaged_original_and_mismatched_terms_are_isolated_with_reasons(self):
        self.build_edition([notice_row(number) for number in range(1, 9)])
        target = self.snapshot_live()
        self.corrupt(target, "UPDATE document_revisions SET record='{}' WHERE document='notice-003'")
        self.corrupt(target, "UPDATE document_terms SET weight=weight+1 WHERE document='notice-005'")
        result = self.call("accept-snapshot-recovery", {"snapshot": str(target)})
        reasons = {row["document"]: row["reason"] for row in result["isolated"]}
        self.assertEqual(reasons, {"notice-003": "record_invalid", "notice-005": "terms_mismatch"})

    def test_backup_without_published_edition_accepts_with_empty_scope(self):
        self.call("open-evidence-shelf", {"shelf": "reading-room", "clock": 10})
        target = self.snapshot_live()
        result = self.call("accept-snapshot-recovery", {"snapshot": str(target)})
        self.assertEqual(result["decision"], "accepted")
        self.assertEqual(result["recovered"], [])
        self.assertEqual(result["usable"], [])

    def test_missing_or_mismatched_backup_is_rejected_without_an_order(self):
        self.build_edition([notice_row(number) for number in range(1, 3)])
        target = self.snapshot_live()
        self.expect_error("accept-snapshot-recovery",
                          {"snapshot": str(self.db.with_name("gone.sqlite3"))},
                          422, "snapshot_unavailable")
        self.expect_error("accept-snapshot-recovery", {"snapshot": str(target), "sha256": "0" * 64},
                          422, "snapshot_unavailable")
        with self.app.storage.connection() as conn:
            count = conn.execute("SELECT count(*) FROM recovery_orders").fetchone()[0]
        self.assertEqual(count, 0)

    def test_backup_without_service_tables_is_incompatible(self):
        foreign = self.db.with_name("foreign.sqlite3")
        with closing(sqlite3.connect(foreign)) as db:
            db.execute("CREATE TABLE odd(name)")
            db.commit()
        self.expect_error("accept-snapshot-recovery", {"snapshot": str(foreign)},
                          422, "snapshot_incompatible")

    def test_read_back_requires_a_known_digest(self):
        self.expect_error("read-recovery-acceptance", {"sha256": "f" * 64}, 404, "recovery_unknown")
        self.expect_error("read-recovery-acceptance", {"sha256": "F" * 64}, 422, "invalid_action_input")
        self.expect_error("accept-snapshot-recovery", {"snapshot": ""}, 422, "invalid_action_input")

    def test_mixed_shelves_isolate_only_the_defective_edition(self):
        self.build_edition([notice_row(number) for number in range(1, 9)])
        self.build_edition([notice_row(number) for number in range(1, 5)],
                           shelf="stack-room", edition="stack-edition")
        target = self.snapshot_live()
        self.drop_terms(target, ["notice-001", "notice-002"], shelf="reading-room")
        result = self.call("accept-snapshot-recovery", {"snapshot": str(target)})
        self.assertEqual(result["decision"], "isolated")
        by_shelf = {row["shelf"]: row["decision"] for row in result["recovered"]}
        self.assertEqual(by_shelf, {"reading-room": "isolated", "stack-room": "accepted"})
        usable = {row["shelf"]: row["documents"] for row in result["usable"]}
        self.assertEqual(len(usable["reading-room"]), 6)
        self.assertEqual(len(usable["stack-room"]), 4)

    def test_recovery_actions_are_registered(self):
        self.assertIn("accept-snapshot-recovery", self.app.actions)
        self.assertIn("read-recovery-acceptance", self.app.actions)

    def test_twenty_thousand_term_precheck_stays_within_two_seconds(self):
        shelf = "bulk-archive"
        documents = []
        for number in range(1, 1001):
            payload = decisions.validate(notice_row(number)["record"])
            digest = payload_hash({"document": f"notice-{number:03}", "record": payload})
            documents.append((f"notice-{number:03}", digest, payload))
        with self.app.storage.connection() as conn:
            with self.app.storage.transaction(conn):
                conn.execute("INSERT INTO live_shelf VALUES(?,1,'bulk-edition',10)", (shelf,))
                conn.execute("INSERT INTO editions VALUES(?,'bulk-edition',0,NULL,'bulk','{}',1)", (shelf,))
                conn.executemany(
                    "INSERT INTO document_revisions(shelf,document,digest,scope,starts,until,record)"
                    " VALUES(?,?,?,?,10,100,?)",
                    [(shelf, doc, digest, "published", encode(payload)) for doc, digest, payload in documents])
                conn.executemany(
                    "INSERT INTO edition_contents VALUES(?,?,?,?)",
                    [(shelf, "bulk-edition", doc, digest) for doc, digest, _ in documents])
                conn.executemany(
                    "INSERT INTO document_terms VALUES(?,?,?,?,?)",
                    [(shelf, doc, digest, term, weight) for doc, digest, payload in documents
                     for term, weight in index.vector(payload).items()])
        target = self.snapshot_live("bulk-backup.sqlite3")
        started = time.monotonic()
        result = self.call("accept-snapshot-recovery", {"snapshot": str(target)})
        elapsed = time.monotonic() - started
        self.assertEqual(result["decision"], "accepted")
        self.assertEqual(result["basis"]["checked_documents"], 1000)
        self.assertGreaterEqual(result["basis"]["checked_terms"], 20000)
        self.assertLess(result["basis"]["precheck_ms"], 2000)
        self.assertLess(elapsed, 2)

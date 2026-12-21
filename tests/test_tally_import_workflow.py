from __future__ import annotations

import json
import sys
import tempfile
import unittest
import xml.etree.ElementTree as ET
from pathlib import Path
from unittest.mock import patch

from fastapi.testclient import TestClient

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

import app as app_mod


class TestTallyImportWorkflow(unittest.TestCase):
    def _setup_prepared_record(self, base: Path, batch_id: str = "b_test01", file_id: str = "f_test01", company: str = "Voucher OCR Demo"):
        prep_dir = base / "accounting_prep"
        prep_dir.mkdir(parents=True, exist_ok=True)
        entries = [
            {"ledger_name": "Test Purchases", "amount": 1000.0, "is_deemed_positive": "Yes", "is_party_ledger": False},
            {"ledger_name": "Test Supplier A", "amount": 1000.0, "is_deemed_positive": "No", "is_party_ledger": True},
        ]
        uid = app_mod.compute_voucher_uid(
            company_name=company,
            source_doc_id=f"{batch_id}__{file_id}",
            date="20260401",
            voucher_type="Purchase",
            ledger_entries=entries,
            reference="INV-100",
        )
        record = {
            "batch_id": batch_id,
            "file_id": file_id,
            "company_name": company,
            "voucher_uid": uid,
            "voucher_type": "Purchase",
            "voucher_date": "20260401",
            "party_ledger": "Test Supplier A",
            "reference": "INV-100",
            "narration": "Test purchase",
            "ledger_entries": entries,
            "total_amount": 1000.0,
            "ready_for_tally": True,
            "confirmed_by": "tester",
        }
        (prep_dir / f"{batch_id}__{file_id}.json").write_text(json.dumps(record, indent=2), encoding="utf-8")
        return prep_dir

    def test_import_verify_duplicate_skip_and_partial_retry(self):
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            prep_dir = self._setup_prepared_record(base)
            idem_path = base / "idempotency_store.json"
            settings_path = base / "tally_settings.json"
            settings_path.write_text(json.dumps({"host": "localhost", "port": 9100, "company_name": "Voucher OCR Demo"}), encoding="utf-8")
            snap_path = base / "master_snapshot.json"
            snap_path.write_text(json.dumps({"company_name": "Voucher OCR Demo", "groups": [], "ledgers": []}), encoding="utf-8")

            calls: list[str] = []

            def fake_post(xml_p: str, url: str = ""):
                calls.append(xml_p)
                if "<TALLYREQUEST>Export Data</TALLYREQUEST>" in xml_p or "<TALLYREQUEST>EXPORT</TALLYREQUEST>" in xml_p:
                    if len([c for c in calls if 'ACTION="Create"' in c]) > 1:
                        raw = "<ENVELOPE><HEADER><STATUS>1</STATUS></HEADER><BODY><DATA><COLLECTION><VOUCHER><VOUCHERNUMBER>5</VOUCHERNUMBER><REFERENCE>INV-100 | VOCR-112233445566</REFERENCE></VOUCHER></COLLECTION></DATA></BODY></ENVELOPE>"
                    else:
                        raw = "<ENVELOPE><HEADER><STATUS>1</STATUS></HEADER><BODY><DATA><COLLECTION></COLLECTION></DATA></BODY></ENVELOPE>"
                    return {"ok": True, "http_status": 200, "tally_status": 1, "raw_xml": raw, "root": ET.fromstring(raw), "error": None}
                # First Create fails with LINEERROR; second Create succeeds
                create_count = len([c for c in calls if 'ACTION="Create"' in c])
                if create_count == 1:
                    raw = "<RESPONSE><LINEERROR>The date 1-4-2026 is Out of Range!</LINEERROR><CREATED>0</CREATED></RESPONSE>"
                    return {
                        "ok": False,
                        "http_status": 200,
                        "raw_xml": raw,
                        "root": ET.fromstring(raw),
                        "error": "Tally LINEERROR: The date 1-4-2026 is Out of Range!",
                    }
                raw = "<RESPONSE><CREATED>1</CREATED><ERRORS>0</ERRORS><LASTVCHID>5</LASTVCHID></RESPONSE>"
                return {
                    "ok": True,
                    "http_status": 200,
                    "raw_xml": raw,
                    "root": ET.fromstring(raw),
                    "error": None,
                }

            with patch.object(app_mod, "ACCOUNTING_PREP_DIR", prep_dir), \
                 patch.object(app_mod, "TALLY_IDEMPOTENCY_STORE", idem_path), \
                 patch.object(app_mod, "TALLY_SETTINGS_FILE", settings_path), \
                 patch.object(app_mod, "TALLY_SNAPSHOT_PATH", snap_path), \
                 patch.object(app_mod, "get_voucher_result", return_value=None), \
                 patch.object(app_mod, "post_tally_xml", side_effect=fake_post):
                client = TestClient(app_mod.app)

                # 1) First import fails with LINEERROR and surfaces error
                r1 = client.post("/api/tally/import", json={"items": [{"batch_id": "b_test01", "file_id": "f_test01"}]})
                self.assertEqual(r1.status_code, 200)
                d1 = r1.json()
                self.assertEqual(d1["summary"]["failed"], 1)
                self.assertIn("Out of Range", d1["results"][0]["error"])

                # 2) Safe retry succeeds
                r2 = client.post("/api/tally/import", json={"items": [{"batch_id": "b_test01", "file_id": "f_test01"}]})
                self.assertEqual(r2.status_code, 200)
                d2 = r2.json()
                self.assertEqual(d2["summary"]["created"], 1)
                self.assertEqual(d2["results"][0]["state"], "COMMITTED")

                # 3) Duplicate re-import is skipped
                r3 = client.post("/api/tally/import", json={"items": [{"batch_id": "b_test01", "file_id": "f_test01"}]})
                self.assertEqual(r3.status_code, 200)
                d3 = r3.json()
                self.assertEqual(d3["summary"]["duplicate_skipped"], 1)
                self.assertEqual(d3["results"][0]["action"], "BLOCKED_ALREADY_COMMITTED")

                # 4) Verify in Tally Day Book updates verified_in_tally
                uid = d2["results"][0]["voucher_uid"]
                with patch.object(
                    app_mod,
                    "query_daybook_vouchers",
                    return_value={"ok": True, "vouchers": [{"REFERENCE": f"INV-100 | {uid}"}], "error": None},
                ):
                    rv = client.post("/api/tally/verify", json={"items": [{"batch_id": "b_test01", "file_id": "f_test01"}]})
                self.assertEqual(rv.status_code, 200)
                self.assertTrue(rv.json()["verified"][0]["found_in_tally"])

                rq = client.get("/api/tally/queue")
                q_item = rq.json()["items"][0]
                self.assertEqual(q_item["import_state"], "COMMITTED")
                self.assertTrue(q_item["verified_in_tally"])
                self.assertEqual(len(q_item["import_history"]), 3)

    def test_company_mismatch_rejected(self):
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            prep_dir = self._setup_prepared_record(base, company="Other Company")
            idem_path = base / "idempotency_store.json"
            settings_path = base / "tally_settings.json"
            settings_path.write_text(json.dumps({"host": "localhost", "port": 9100, "company_name": "Voucher OCR Demo"}), encoding="utf-8")
            snap_path = base / "master_snapshot.json"
            snap_path.write_text(json.dumps({"company_name": "Voucher OCR Demo", "groups": [], "ledgers": []}), encoding="utf-8")

            with patch.object(app_mod, "ACCOUNTING_PREP_DIR", prep_dir), \
                 patch.object(app_mod, "TALLY_IDEMPOTENCY_STORE", idem_path), \
                 patch.object(app_mod, "TALLY_SETTINGS_FILE", settings_path), \
                 patch.object(app_mod, "TALLY_SNAPSHOT_PATH", snap_path):
                client = TestClient(app_mod.app)
                r = client.post("/api/tally/import", json={"items": [{"batch_id": "b_test01", "file_id": "f_test01"}]})
                self.assertEqual(r.status_code, 200)
                self.assertEqual(r.json()["summary"]["failed"], 1)
                self.assertIn("Company mismatch", r.json()["results"][0]["error"])


if __name__ == "__main__":
    unittest.main()

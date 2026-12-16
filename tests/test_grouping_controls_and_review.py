from __future__ import annotations

import json
import subprocess
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from fastapi.testclient import TestClient

import app as app_mod
import engine.batch_queue as bq_mod
from engine.batch_queue import get_voucher_result
from engine.grouper import create_voucher_group, get_voucher_group


class TestGroupingControlsAndReviewAPI(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.root = Path(self._tmp.name)
        self.uploads_dir = self.root / "uploads"
        self.batches_dir = self.root / "batches"
        self.groups_dir = self.root / "voucher_groups"
        self.index_path = self.root / "upload_index.json"
        self.grouping_audit_path = self.root / "grouping_audit.jsonl"
        self.correction_audit_path = self.root / "correction_audit.jsonl"
        for d in (self.uploads_dir, self.batches_dir, self.groups_dir):
            d.mkdir(parents=True, exist_ok=True)

        self.inv_bytes = Path("sample_vouchers/Voucher Pdf - 1 - 10 vouchers and invoice _page-0004.jpg").read_bytes()
        self.chk_bytes = Path("sample_vouchers/Voucher Pdf - 1 - 10 vouchers and invoice _page-0003.jpg").read_bytes()

        self._patches = [
            patch.object(app_mod, "UPLOAD_DIR", self.uploads_dir),
            patch.object(app_mod, "BATCHES_DIR", self.batches_dir),
            patch.object(app_mod, "VOUCHER_GROUPS_DIR", self.groups_dir),
            patch.object(app_mod, "UPLOAD_INDEX_FILE", self.index_path),
            patch.object(app_mod, "GROUPING_AUDIT_FILE", self.grouping_audit_path),
            patch.object(app_mod, "CORRECTION_AUDIT_FILE", self.correction_audit_path),
            patch.object(bq_mod, "UPLOAD_DIR", self.uploads_dir),
            patch.object(bq_mod, "BATCHES_DIR", self.batches_dir),
            patch.object(bq_mod, "VOUCHER_GROUPS_DIR", self.groups_dir),
            patch.object(bq_mod, "GROUPING_AUDIT_FILE", self.grouping_audit_path),
            patch.object(bq_mod, "CORRECTION_AUDIT_FILE", self.correction_audit_path),
        ]
        for p in self._patches:
            p.start()

    def tearDown(self) -> None:
        for p in reversed(self._patches):
            p.stop()
        self._tmp.cleanup()

    def _seed_pages(self) -> tuple[str, str]:
        f1 = "f_aaa11111"
        f2 = "f_bbb22222"
        (self.uploads_dir / f1).mkdir(parents=True, exist_ok=True)
        (self.uploads_dir / f2).mkdir(parents=True, exist_ok=True)
        (self.uploads_dir / f1 / "page_0.jpg").write_bytes(self.chk_bytes)
        (self.uploads_dir / f2 / "page_0.jpg").write_bytes(self.inv_bytes)
        return f1, f2

    def test_split_reorder_move_and_invalid_operations(self):
        f1, f2 = self._seed_pages()
        client = TestClient(app_mod.app)

        g1 = create_voucher_group(
            label="merged_doc",
            pages=[{"file_id": f1, "page_idx": 0}, {"file_id": f2, "page_idx": 0}],
            groups_dir=self.groups_dir,
            upload_dir=self.uploads_dir,
            audit_path=self.grouping_audit_path,
        )
        vid = g1["voucher_id"]

        # Reorder pages [1, 0]
        r_reord = client.post(f"/api/vouchers/{vid}/reorder", json={"new_order": [1, 0]})
        self.assertEqual(r_reord.status_code, 200)
        reordered_pages = r_reord.json()["voucher"]["pages"]
        self.assertEqual([p["file_id"] for p in reordered_pages], [f2, f1])

        # Invalid reorder permutation -> 400
        r_bad_reord = client.post(f"/api/vouchers/{vid}/reorder", json={"new_order": [0, 0]})
        self.assertEqual(r_bad_reord.status_code, 400)

        # Invalid split position -> 400
        r_bad_split = client.post(f"/api/vouchers/{vid}/split", json={"split_after_index": 5})
        self.assertEqual(r_bad_split.status_code, 400)

        # Valid split after index 0 -> 2 new groups
        r_split = client.post(f"/api/vouchers/{vid}/split", json={"split_after_index": 0})
        self.assertEqual(r_split.status_code, 200)
        parts = r_split.json()["vouchers"]
        self.assertEqual(len(parts), 2)
        left_id, right_id = parts[0]["voucher_id"], parts[1]["voucher_id"]
        self.assertEqual(get_voucher_group(vid, groups_dir=self.groups_dir)["status"], "archived")

        # Invalid move to self -> 400
        r_bad_move = client.post(
            "/api/vouchers/move-page",
            json={
                "source_voucher_id": left_id,
                "file_id": f2,
                "page_idx": 0,
                "target_voucher_id": left_id,
            },
        )
        self.assertEqual(r_bad_move.status_code, 400)

        # Valid move from left_id -> right_id (preserves pages and archives emptied source)
        r_move = client.post(
            "/api/vouchers/move-page",
            json={
                "source_voucher_id": left_id,
                "file_id": f2,
                "page_idx": 0,
                "target_voucher_id": right_id,
            },
        )
        self.assertEqual(r_move.status_code, 200)
        moved = r_move.json()
        self.assertEqual(moved["source"]["status"], "archived")
        self.assertEqual(len(moved["target"]["pages"]), 2)

    def test_correction_save_success_failure_and_original_ocr_preservation(self):
        f1, _ = self._seed_pages()
        bid = "b_test1234"
        res_dir = self.batches_dir / bid / "results"
        res_dir.mkdir(parents=True, exist_ok=True)
        original_extracted = {
            "document_type": "INWARD CHECKLIST",
            "fields": [
                {
                    "field_key": "amount",
                    "generated_key": "amount",
                    "original_label": "Amount",
                    "raw_value": "1700",
                    "normalized_value": "1700",
                    "source_page": 1,
                    "section": "Details",
                    "mapping_status": "mapped",
                }
            ],
            "tables": [],
            "raw_ocr": {"raw_text": "Amount 1700"},
        }
        (self.batches_dir / bid / "manifest.json").write_text(
            json.dumps(
                {
                    "batch_id": bid,
                    "status": "completed",
                    "items": [{"index": 0, "file_id": f1, "filename": "chk.jpg", "status": "review_required"}],
                }
            ),
            encoding="utf-8",
        )
        (res_dir / f"{f1}.json").write_text(
            json.dumps({"file_id": f1, "filename": "chk.jpg", "extracted": original_extracted}),
            encoding="utf-8",
        )

        client = TestClient(app_mod.app)

        # Failed correction save (missing result -> 404, invalid ID -> 400)
        self.assertEqual(
            client.post(f"/api/batches/{bid}/result/f_notfound/correct", json={"corrected_extracted": {}}).status_code,
            404,
        )
        self.assertEqual(
            client.post("/api/batches/..evil/result/f_aaa11111/correct", json={"corrected_extracted": {}}).status_code,
            400,
        )

        # Successful correction save preserves original `extracted` immutably
        edited = json.loads(json.dumps(original_extracted))
        edited["fields"][0]["raw_value"] = "2006"
        edited["fields"][0]["normalized_value"] = "2006"
        r_ok = client.post(
            f"/api/batches/{bid}/result/{f1}/correct",
            json={"corrected_extracted": edited, "reason": "Verified total", "mark_reviewed": True},
        )
        self.assertEqual(r_ok.status_code, 200)

        stored = get_voucher_result(bid, f1)
        self.assertEqual(stored["extracted"]["fields"][0]["raw_value"], "1700")
        self.assertEqual(stored["corrected_extracted"]["fields"][0]["raw_value"], "2006")
        self.assertEqual(r_ok.json()["status"], "reviewed")


class TestFrontendGroupingAndReviewJS(unittest.TestCase):
    def test_index_html_has_required_controls(self):
        html = Path("static/index.html").read_text(encoding="utf-8")
        for eid in (
            "btnSplitVoucher",
            "splitConfirmPanel",
            "splitAfterSelect",
            "splitPreviewLeft",
            "splitPreviewRight",
            "btnConfirmSplit",
            "btnCancelSplit",
            "groupPageControls",
            "groupPagesList",
            "groupingMsg",
            "revFeedback",
        ):
            self.assertIn(f'id="{eid}"', html)
        # Keep existing 6-section sidebar structure intact
        self.assertEqual(html.count('class="nav-item'), 6)

    def test_frontend_js_split_move_reorder_and_review_error_handling(self):
        node_script = r"""
const fs = require("fs");
const vm = require("vm");
const assert = require("assert");

function makeEl(id) {
  const cls = new Set();
  return {
    id,
    value: "",
    textContent: "",
    innerHTML: "",
    src: "",
    href: "",
    disabled: false,
    dataset: {},
    style: {},
    className: "",
    classList: {
      add: (c) => cls.add(c),
      remove: (c) => cls.delete(c),
      toggle: (c, force) => (force === undefined ? (cls.has(c) ? cls.delete(c) : cls.add(c)) : (force ? cls.add(c) : cls.delete(c))),
      contains: (c) => cls.has(c),
    },
    querySelectorAll: () => [],
    addEventListener: () => {},
  };
}

const elements = new Map();
function getEl(id) {
  if (!elements.has(id)) elements.set(id, makeEl(id));
  return elements.get(id);
}

const fetchCalls = [];
let nextFetchHandler = null;
const context = {
  console,
  setTimeout: () => 0,
  clearInterval: () => {},
  setInterval: () => 0,
  URLSearchParams: class { get() { return null; } },
  navigator: { clipboard: { writeText: async () => {} } },
  window: { location: { pathname: "/", search: "" } },
  document: {
    getElementById: (id) => getEl(id),
    querySelectorAll: () => [],
  },
  fetch: async (url, opts = {}) => {
    fetchCalls.push({ url, opts });
    if (nextFetchHandler) return nextFetchHandler(url, opts);
    return { ok: true, status: 200, json: async () => ({}) };
  },
};
vm.createContext(context);
let code = fs.readFileSync("static/app.js", "utf-8");
code = code.replace(/\ninit\(\);\s*$/, "\n");
vm.runInContext(code, context);

(async () => {
  // Seed two uploaded groups: v_multi (2 pages) and v_other (1 page)
  const vMulti = {
    file_id: "f_1",
    voucher_id: "v_multi",
    filename: "merged.pdf",
    relative_path: "merged.pdf",
    page_count: 2,
    pages: [{ file_id: "f_1", page_idx: 0 }, { file_id: "f_2", page_idx: 0 }],
    page_urls: ["/api/files/f_1/page/0", "/api/files/f_2/page/0"],
    status: "uploaded",
  };
  const vOther = {
    file_id: "f_3",
    voucher_id: "v_other",
    filename: "single.jpg",
    relative_path: "single.jpg",
    page_count: 1,
    pages: [{ file_id: "f_3", page_idx: 0 }],
    page_urls: ["/api/files/f_3/page/0"],
    status: "uploaded",
  };
  vm.runInContext("uploadedFiles = " + JSON.stringify([vMulti, vOther]) + "; selectedFileId = 'v_multi';", context);

  // 1. Open split panel and check live preview
  context.openSplitPanel();
  assert(!getEl("splitConfirmPanel").classList.contains("hidden"));
  assert(getEl("splitPreviewLeft").textContent.includes("Page 1 (f_1#1)"));
  assert(getEl("splitPreviewRight").textContent.includes("Page 2 (f_2#1)"));

  // 2. Confirm split -> POST /api/vouchers/v_multi/split + refresh via GET /api/vouchers
  fetchCalls.length = 0;
  nextFetchHandler = async (url) => {
    if (url.endsWith("/split")) {
      return { ok: true, status: 200, json: async () => ({ vouchers: [{ voucher_id: "v_left", page_count: 1 }, { voucher_id: "v_right", page_count: 1 }] }) };
    }
    if (url === "/api/vouchers") {
      return {
        ok: true,
        status: 200,
        json: async () => ({
          vouchers: [
            { voucher_id: "v_left", label: "Part 1", status: "uploaded", page_count: 1, pages: [{ file_id: "f_1", page_idx: 0 }] },
            { voucher_id: "v_right", label: "Part 2", status: "uploaded", page_count: 1, pages: [{ file_id: "f_2", page_idx: 0 }] },
            { voucher_id: "v_other", label: "single.jpg", status: "uploaded", page_count: 1, pages: [{ file_id: "f_3", page_idx: 0 }] },
          ],
        }),
      };
    }
    return { ok: true, status: 200, json: async () => ({}) };
  };
  await context.confirmSplitVoucher();
  assert.strictEqual(fetchCalls[0].url, "/api/vouchers/v_multi/split");
  assert(getEl("groupingMsg").className.includes("alert-success"));

  // 3. Invalid reorder bounds -> prevented before fetch
  fetchCalls.length = 0;
  await context.reorderSelectedVoucherPage(0, -1);
  assert.strictEqual(fetchCalls.length, 0);
  assert(getEl("groupingMsg").className.includes("alert-error"));

  // 4. Valid reorder on 2-page group -> POST /api/vouchers/{id}/reorder
  vm.runInContext("uploadedFiles = " + JSON.stringify([vMulti, vOther]) + "; selectedFileId = 'v_multi';", context);
  fetchCalls.length = 0;
  nextFetchHandler = async (url) => {
    if (url.endsWith("/reorder")) {
      return { ok: true, status: 200, json: async () => ({ voucher: { voucher_id: "v_multi", pages: [{ file_id: "f_2", page_idx: 0 }, { file_id: "f_1", page_idx: 0 }] } }) };
    }
    return { ok: true, status: 200, json: async () => ({ vouchers: [vMulti, vOther] }) };
  };
  await context.reorderSelectedVoucherPage(0, 1);
  assert.strictEqual(fetchCalls[0].url, "/api/vouchers/v_multi/reorder");
  assert.deepStrictEqual(JSON.parse(fetchCalls[0].opts.body), { new_order: [1, 0] });
  assert(getEl("groupingMsg").className.includes("alert-success"));

  // 5. Invalid move to same voucher -> prevented without fetch
  fetchCalls.length = 0;
  await context.moveSelectedPageToTarget(0, "v_multi");
  assert.strictEqual(fetchCalls.length, 0);
  assert(getEl("groupingMsg").className.includes("alert-error"));

  // 6. Valid move page -> POST /api/vouchers/move-page
  fetchCalls.length = 0;
  nextFetchHandler = async (url) => {
    if (url === "/api/vouchers/move-page") {
      return { ok: true, status: 200, json: async () => ({ source: { voucher_id: "v_multi", status: "uploaded" }, target: { voucher_id: "v_other", status: "uploaded" } }) };
    }
    return { ok: true, status: 200, json: async () => ({ vouchers: [vMulti, vOther] }) };
  };
  await context.moveSelectedPageToTarget(0, "v_other");
  assert.strictEqual(fetchCalls[0].url, "/api/vouchers/move-page");
  assert.strictEqual(JSON.parse(fetchCalls[0].opts.body).target_voucher_id, "v_other");
  assert(getEl("groupingMsg").className.includes("alert-success"));

  // 7. Correction save failure -> shows red error, no false success, preserves edits
  vm.runInContext("revBatchId = 'b_1'; revCurrentDoc = { file_id: 'f_1' }; revEditedDoc = { fields: [{ raw_value: '2006' }] };", context);
  nextFetchHandler = async () => ({ ok: false, status: 400, json: async () => ({ detail: "Invalid correction payload" }) });
  await context.saveReviewCorrections(false);
  assert(getEl("revFeedback").className.includes("alert-error"));
  assert(getEl("revFeedback").textContent.includes("Invalid correction payload"));
  assert.strictEqual(getEl("btnSaveCorrections").disabled, false);

  // 8. Correction save success -> shows green confirmation and keeps doc selected
  nextFetchHandler = async (url) => {
    if (url.endsWith("/correct")) return { ok: true, status: 200, json: async () => ({ status: "saved" }) };
    if (url === "/api/batches/b_1") return { ok: true, status: 200, json: async () => ({ items: [{ file_id: "f_1", filename: "a.jpg", status: "reviewed" }] }) };
    if (url.endsWith("/result/f_1")) return { ok: true, status: 200, json: async () => ({ file_id: "f_1", filename: "a.jpg", extracted: { fields: [] }, corrected_extracted: { fields: [] } }) };
    return { ok: true, status: 200, json: async () => ({}) };
  };
  await context.saveReviewCorrections(true);
  assert(getEl("revFeedback").className.includes("alert-success"));
  assert(getEl("revFeedback").textContent.includes("original OCR preserved"));
  console.log("JS_UNIT_HARNESS_PASS");
})().catch((err) => {
  console.error(err);
  process.exit(1);
});
"""
        proc = subprocess.run(
            ["node", "-e", node_script],
            cwd=str(Path(__file__).resolve().parent.parent),
            capture_output=True,
            text=True,
            check=False,
        )
        self.assertEqual(proc.returncode, 0, f"Node harness failed:\nSTDOUT:\n{proc.stdout}\nSTDERR:\n{proc.stderr}")
        self.assertIn("JS_UNIT_HARNESS_PASS", proc.stdout)


if __name__ == "__main__":
    unittest.main()

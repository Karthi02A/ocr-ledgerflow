from __future__ import annotations

import subprocess
import unittest

from engine.accounting import interpret_and_validate_accounting
from engine.accounting_prep import prepare_accounting_proposal


def _doc(doc_type: str, fields: list[tuple[str, str]], raw_text: str = "") -> dict:
    return {
        "document_type": doc_type,
        "fields": [
            {
                "original_label": lbl,
                "generated_key": lbl.lower().replace(" / ", "_").replace(" ", "_").replace("-", "_"),
                "raw_value": val,
                "normalized_value": val,
            }
            for lbl, val in fields
        ],
        "tables": [],
        "raw_ocr": {"raw_text": raw_text or doc_type},
    }


def _demo_snapshot() -> dict:
    groups = [
        "Sundry Creditors",
        "Sundry Debtors",
        "Purchase Accounts",
        "Sales Accounts",
        "Direct Expenses",
        "Indirect Expenses",
        "Direct Incomes",
        "Indirect Incomes",
        "Bank Accounts",
        "Cash-in-Hand",
        "Duties & Taxes",
    ]
    return {
        "company_name": "Voucher OCR Demo",
        "company_gstin": "",
        "ledgers": [
            {"ledger_name": "Cash", "parent_group": "Cash-in-Hand"},
            {"ledger_name": "Test Bank", "parent_group": "Bank Accounts"},
            {"ledger_name": "Test Office Expenses", "parent_group": "Indirect Expenses"},
            {"ledger_name": "Test Service Income", "parent_group": "Indirect Incomes"},
            {"ledger_name": "Test Purchases", "parent_group": "Purchase Accounts"},
            {"ledger_name": "Test Sales", "parent_group": "Sales Accounts"},
            {"ledger_name": "Test Supplier A", "parent_group": "Sundry Creditors"},
            {"ledger_name": "Test Customer A", "parent_group": "Sundry Debtors"},
        ],
        "voucher_types": [
            {"voucher_type_name": v, "is_active": True}
            for v in ("Purchase", "Sales", "Payment", "Receipt", "Contra", "Journal", "Debit Note", "Credit Note")
        ],
        "group_ancestors": {g: [g] for g in groups},
    }


class TestVoucherClassificationPrecedence(unittest.TestCase):
    CLIENT = "Voucher OCR Demo"

    def test_01_payment_voucher_with_company_header(self):
        doc = _doc(
            "Payment Voucher",
            [
                ("Company Name", "Voucher OCR Demo"),
                ("Voucher No", "UAT-PAY-001"),
                ("Voucher Date", "02-Apr-2026"),
                ("Paid To / Account Name", "Test Office Expenses"),
                ("Payment Mode", "Cash"),
                ("Total Amount", "500.00"),
                ("Narration", "UAT test payment"),
            ],
        )
        interp = interpret_and_validate_accounting(doc, client_company_name=self.CLIENT)
        self.assertEqual(interp["voucher_type_candidate"], "Payment")
        self.assertEqual(interp["counterparty_name"], "Test Office Expenses")

        prep = prepare_accounting_proposal(
            batch_id="b_uat1",
            file_id="f_uat1",
            doc=doc,
            snapshot=_demo_snapshot(),
            tally_cfg={"company_name": self.CLIENT},
            approved_mappings={"mappings": {}},
        )
        self.assertEqual(prep["proposed_voucher_type"], "Payment")
        self.assertEqual(prep["proposed_party"], "Test Office Expenses")
        self.assertEqual(prep["proposed_date"], "20260402")
        self.assertEqual(prep["extracted_narration"], "UAT test payment")
        self.assertTrue(prep["is_balanced"])
        rows = {r["ledger"]: r for r in prep["ledger_rows"]}
        self.assertEqual(rows["Test Office Expenses"]["debit"], 500.0)
        self.assertEqual(rows["Cash"]["credit"], 500.0)

    def test_02_receipt_voucher_with_company_header(self):
        doc = _doc(
            "Receipt Voucher",
            [
                ("Company Name", "Voucher OCR Demo"),
                ("Voucher No", "RCPT-001"),
                ("Voucher Date", "02-Apr-2026"),
                ("Received From", "Test Customer A"),
                ("Payment Mode", "Cash"),
                ("Total Amount", "1000.00"),
            ],
        )
        interp = interpret_and_validate_accounting(doc, client_company_name=self.CLIENT)
        self.assertEqual(interp["voucher_type_candidate"], "Receipt")
        self.assertEqual(interp["counterparty_name"], "Test Customer A")

    def test_03_contra_voucher_with_company_header(self):
        doc = _doc(
            "Contra Voucher",
            [
                ("Company Name", "Voucher OCR Demo"),
                ("Voucher Date", "02-Apr-2026"),
                ("Account", "Test Bank"),
                ("Total Amount", "2000.00"),
            ],
            raw_text="Contra Voucher Cash Deposit",
        )
        interp = interpret_and_validate_accounting(doc, client_company_name=self.CLIENT)
        self.assertEqual(interp["voucher_type_candidate"], "Contra")

    def test_04_journal_voucher_with_company_header(self):
        doc = _doc(
            "Journal Voucher",
            [
                ("Company Name", "Voucher OCR Demo"),
                ("Voucher Date", "02-Apr-2026"),
                ("Party Name", "Test Supplier A"),
                ("Total Amount", "300.00"),
            ],
        )
        interp = interpret_and_validate_accounting(doc, client_company_name=self.CLIENT)
        self.assertEqual(interp["voucher_type_candidate"], "Journal")
        self.assertEqual(interp["counterparty_name"], "Test Supplier A")

    def test_05_debit_note_and_credit_note_with_company_header(self):
        dn = _doc(
            "Debit Note",
            [
                ("Company Name", "Voucher OCR Demo"),
                ("Buyer Name", "Voucher OCR Demo"),
                ("Supplier Name", "Test Supplier A"),
                ("Voucher Date", "02-Apr-2026"),
                ("Total Amount", "100.00"),
            ],
        )
        cn = _doc(
            "Credit Note",
            [
                ("Company Name", "Voucher OCR Demo"),
                ("Seller Name", "Voucher OCR Demo"),
                ("Buyer Name", "Test Customer A"),
                ("Voucher Date", "02-Apr-2026"),
                ("Total Amount", "100.00"),
            ],
        )
        self.assertEqual(
            interpret_and_validate_accounting(dn, client_company_name=self.CLIENT)["voucher_type_candidate"],
            "Debit Note",
        )
        self.assertEqual(
            interpret_and_validate_accounting(cn, client_company_name=self.CLIENT)["voucher_type_candidate"],
            "Credit Note",
        )

    def test_06_normal_purchase_invoice(self):
        doc = _doc(
            "Tax Invoice",
            [
                ("Supplier Name", "Test Supplier A"),
                ("Buyer Name", "Voucher OCR Demo"),
                ("Invoice No", "PUR-10"),
                ("Dated", "02-Apr-2026"),
                ("Total Amount", "600.00"),
            ],
        )
        interp = interpret_and_validate_accounting(doc, client_company_name=self.CLIENT)
        self.assertEqual(interp["voucher_type_candidate"], "Purchase")
        self.assertEqual(interp["party_role_provisional"], "client_is_buyer")
        self.assertEqual(interp["counterparty_name"], "Test Supplier A")

    def test_07_normal_sales_invoice(self):
        doc = _doc(
            "Tax Invoice",
            [
                ("Company Name", "Voucher OCR Demo"),
                ("Buyer Name", "Test Customer A"),
                ("Invoice No", "SLS-10"),
                ("Dated", "02-Apr-2026"),
                ("Total Amount", "1000.00"),
            ],
        )
        interp = interpret_and_validate_accounting(doc, client_company_name=self.CLIENT)
        self.assertEqual(interp["voucher_type_candidate"], "Sales")
        self.assertEqual(interp["party_role_provisional"], "client_is_seller")
        self.assertEqual(interp["counterparty_name"], "Test Customer A")

    def test_08_ambiguous_document_without_enough_evidence_stays_unknown(self):
        # Invoice without buyer/seller client match
        inv_unmatched = _doc(
            "Tax Invoice",
            [
                ("Supplier Name", "Other Vendor Ltd"),
                ("Buyer Name", "Third Party Co"),
                ("Total Amount", "500.00"),
            ],
        )
        self.assertEqual(
            interpret_and_validate_accounting(inv_unmatched, client_company_name=self.CLIENT)["voucher_type_candidate"],
            "Unknown",
        )

        # Generic document carrying only Company Name in header without invoice/buyer evidence
        header_only = _doc(
            "Scanned Document",
            [
                ("Company Name", "Voucher OCR Demo"),
                ("Total Amount", "500.00"),
            ],
            raw_text="Internal Register Sheet",
        )
        self.assertEqual(
            interpret_and_validate_accounting(header_only, client_company_name=self.CLIENT)["voucher_type_candidate"],
            "Unknown",
        )


class TestNarrationPrefillAndPreservation(unittest.TestCase):
    def test_09_backend_extracts_narration_or_uses_clean_fallback(self):
        with_narr = _doc(
            "Payment Voucher",
            [
                ("Company Name", "Voucher OCR Demo"),
                ("Paid To", "Test Office Expenses"),
                ("Payment Mode", "Cash"),
                ("Voucher Date", "02-Apr-2026"),
                ("Total Amount", "500.00"),
                ("Narration", "UAT test payment"),
            ],
        )
        res1 = prepare_accounting_proposal(
            batch_id="b_n1",
            file_id="f_n1",
            doc=with_narr,
            snapshot=_demo_snapshot(),
            tally_cfg={"company_name": "Voucher OCR Demo"},
            approved_mappings={"mappings": {}},
        )
        self.assertEqual(res1["extracted_narration"], "UAT test payment")
        self.assertEqual(res1["proposed_narration"], "UAT test payment")

        without_narr = _doc(
            "Payment Voucher",
            [
                ("Company Name", "Voucher OCR Demo"),
                ("Paid To", "Test Office Expenses"),
                ("Payment Mode", "Cash"),
                ("Voucher Date", "02-Apr-2026"),
                ("Total Amount", "500.00"),
            ],
        )
        res2 = prepare_accounting_proposal(
            batch_id="b_n2",
            file_id="f_n2",
            doc=without_narr,
            snapshot=_demo_snapshot(),
            tally_cfg={"company_name": "Voucher OCR Demo"},
            approved_mappings={"mappings": {}},
        )
        self.assertEqual(res2["extracted_narration"], "")
        self.assertEqual(res2["proposed_narration"], "Payment - Test Office Expenses")

    def test_10_frontend_js_narration_prefill_fallback_and_edit_preservation(self):
        script = r"""
const assert = require("assert");
const fs = require("fs");
const vm = require("vm");

function makeEl(id) {
  const cls = new Set();
  const children = [];
  return {
    id,
    value: "",
    textContent: "",
    innerHTML: "",
    disabled: false,
    checked: false,
    dataset: {},
    className: "",
    classList: {
      add: (c) => cls.add(c),
      remove: (c) => cls.delete(c),
      toggle: (c, f) => (f === undefined ? (cls.has(c) ? cls.delete(c) : cls.add(c)) : (f ? cls.add(c) : cls.delete(c))),
      contains: (c) => cls.has(c),
    },
    querySelectorAll: () => [],
    querySelector: () => null,
    appendChild: (c) => children.push(c),
  };
}

const elements = new Map();
const getEl = (id) => { if (!elements.has(id)) elements.set(id, makeEl(id)); return elements.get(id); };
let mockResponses = {};

const context = {
  console,
  setTimeout: () => 0,
  clearInterval: () => {},
  setInterval: () => 0,
  URLSearchParams: class { get() { return null; } },
  navigator: { clipboard: { writeText: async () => {} } },
  window: { location: { pathname: "/", search: "" } },
  document: { getElementById: getEl, querySelectorAll: () => [] },
  fetch: async (url, opts = {}) => {
    if (url === "/api/accounting/prepare") {
      const body = JSON.parse(opts.body);
      const key = body.batch_id + "||" + body.file_id;
      return { ok: true, status: 200, json: async () => JSON.parse(JSON.stringify(mockResponses[key])) };
    }
    return { ok: true, status: 200, json: async () => ({}) };
  },
};
vm.createContext(context);
let code = fs.readFileSync("static/app.js", "utf-8").replace(/\ninit\(\);\s*$/, "\n");
vm.runInContext(code, context);
context.setupEvents();

const baseRow = (ledg, grp, dr, cr, isParty) => ({
  ledger: ledg,
  group: grp,
  debit: dr,
  credit: cr,
  is_party_ledger: isParty,
  role: isParty ? "expense_or_purchase" : "settlement",
  mapping: { match_status: "MATCHED", match_method: "exact_name", reason: "Exact", alternative_candidates: [] },
});

mockResponses["b_1||f_with_narr"] = {
  batch_id: "b_1",
  file_id: "f_with_narr",
  has_tally_snapshot: true,
  tally_company: "Voucher OCR Demo",
  available_ledgers: ["Test Office Expenses", "Cash"],
  compatible_counter_ledgers: ["Cash"],
  selected_counter_ledger: "Cash",
  proposed_voucher_type: "Payment",
  proposed_date: "20260402",
  proposed_party: "Test Office Expenses",
  extracted_narration: "UAT test payment",
  proposed_narration: "UAT test payment",
  accounting: { voucher_number: "UAT-PAY-001", validation_errors: [], validation_warnings: [] },
  ledger_rows: [baseRow("Test Office Expenses", "Indirect Expenses", 500, 0, true), baseRow("Cash", "Cash-in-Hand", 0, 500, false)],
  arithmetic_blocked: false,
};

mockResponses["b_1||f_no_narr"] = {
  batch_id: "b_1",
  file_id: "f_no_narr",
  has_tally_snapshot: true,
  tally_company: "Voucher OCR Demo",
  available_ledgers: ["Test Supplier A", "Test Purchases"],
  compatible_counter_ledgers: ["Test Purchases"],
  selected_counter_ledger: "Test Purchases",
  proposed_voucher_type: "Purchase",
  proposed_date: "20260402",
  proposed_party: "Test Supplier A",
  extracted_narration: "",
  proposed_narration: "Purchase - Test Supplier A",
  accounting: { voucher_number: "PUR-1", validation_errors: [], validation_warnings: [] },
  ledger_rows: [baseRow("Test Purchases", "Purchase Accounts", 1000, 0, false), baseRow("Test Supplier A", "Sundry Creditors", 0, 1000, true)],
  arithmetic_blocked: false,
};

(async () => {
  // 1. Extracted narration used when available
  getEl("accTxSelect").value = "b_1||f_with_narr";
  await context.prepareSelectedAccounting();
  assert.strictEqual(getEl("accNarration").value, "UAT test payment");

  // 2. Manual edit preserved on refresh (Prepare / VoucherType change) and table re-render
  getEl("accNarration").value = "Edited CA Narration";
  getEl("accNarration").oninput();
  await context.prepareSelectedAccounting();
  assert.strictEqual(getEl("accNarration").value, "Edited CA Narration");
  context.renderAccLedgerTable();
  assert.strictEqual(getEl("accNarration").value, "Edited CA Narration");

  // 3. Switching to another transaction without extracted narration uses fallback <VoucherType> - <Party>
  getEl("accTxSelect").value = "b_1||f_no_narr";
  getEl("accTxSelect").onchange();
  await new Promise((r) => setTimeout(r, 0));
  // Ensure async prepare completes when called explicitly too
  await context.prepareSelectedAccounting();
  assert.strictEqual(getEl("accNarration").value, "Purchase - Test Supplier A");

  // 4. Switching back to first transaction preserves its manual user edit
  getEl("accTxSelect").value = "b_1||f_with_narr";
  await context.prepareSelectedAccounting();
  assert.strictEqual(getEl("accNarration").value, "Edited CA Narration");
  console.log("JS_NARRATION_PREFILL_OK");
})();
"""
        proc = subprocess.run(["node", "-e", script], capture_output=True, text=True, check=False)
        self.assertEqual(proc.returncode, 0, msg=f"stderr:\n{proc.stderr}\nstdout:\n{proc.stdout}")
        self.assertIn("JS_NARRATION_PREFILL_OK", proc.stdout)


if __name__ == "__main__":
    unittest.main()

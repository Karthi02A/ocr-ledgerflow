const $ = (id) => document.getElementById(id);

const SCREEN_META = {
  dashboard: ["Dashboard", "Batch overview, document grouping report, and workflow status"],
  upload: ["Upload Documents", "Upload PDF or image batches, adjust page grouping, and run OCR"],
  review: ["Extraction & Review", "Review extracted data alongside the original document and approve"],
  accounting: ["Accounting Preparation", "Map synchronized Tally ledgers, validate Dr/Cr balance, and confirm"],
  tally: ["Tally Import", "Import confirmed vouchers idempotently into TallyPrime and verify"],
  settings: ["Settings", "Configure TallyPrime connection, master sync, OCR model, and app preferences"],
};

let uploadedFiles = [];
let activeBatch = null;
let pollTimer = null;
let selectedFileId = null;
let currentPageIdx = 0;
let selectedForMerge = new Set();

// Dashboard, Review & Accounting screen state
let dashBatchId = "";
let revBatchId = "";
let accBatchId = "";
let revDocs = [];
let revFilter = "all";
let revView = "fields";
let revCurrentDoc = null;
let revEditedDoc = null;
let revPages = [];
let revPageIdx = 0;
let revZoom = 100;
let revFitMode = true;

// Accounting screen state
let accPreparedData = null;
const accUserNarrations = {};

function escapeHtml(str) {
  return String(str ?? "")
    .replace(/&/g, "&amp;")
    .replace(/</g, "&lt;")
    .replace(/>/g, "&gt;")
    .replace(/"/g, "&quot;");
}

function showGlobalAlert(msg) {
  if (!msg) {
    $("globalAlert").classList.add("hidden");
    $("globalAlert").textContent = "";
    return;
  }
  $("globalAlert").textContent = msg;
  $("globalAlert").classList.remove("hidden");
}

function badgeForStatus(status) {
  const s = (status || "").toLowerCase();
  if (["reviewed", "approved", "extracted", "done", "mapped", "matched", "committed", "ready"].includes(s)) return "badge-success";
  if (["failed", "precheck_failed", "error", "unmatched", "incompatible_group"].includes(s)) return "badge-danger";
  if (["processing", "interrupted", "review_required", "fuzzy_review", "gstin_review", "ambiguous", "uncertain", "uncertain_timeout", "deleted_in_tally"].includes(s)) return "badge-warn";
  return "badge-muted";
}

function switchScreen(screen) {
  showGlobalAlert("");
  document.querySelectorAll(".nav-item").forEach((b) => b.classList.toggle("active", b.dataset.screen === screen));
  document.querySelectorAll(".screen").forEach((s) => s.classList.toggle("active", s.id === `screen-${screen}`));
  const [title, sub] = SCREEN_META[screen] || ["Voucher OCR & Tally Import", ""];
  $("screenTitle").textContent = title;
  $("screenSubtitle").textContent = sub;

  if (screen === "dashboard") loadDashboard();
  if (screen === "upload" && activeBatch && activeBatch.batch_id) pollBatch();
  if (screen === "review") loadReviewBatches();
  if (screen === "accounting") loadAccountingTransactions();
  if (screen === "tally") loadTallyQueue();
  if (screen === "settings") loadSettings();
}

async function loadHeaderBadges() {
  try {
    const r1 = await fetch("/api/env-model");
    if (r1.ok) {
      const cfg = await r1.json();
      $("envModelBadge").textContent = `${cfg.provider} • ${cfg.model_id}`;
    }
  } catch (_) {}
  try {
    const r2 = await fetch("/api/tally/test-connection", { method: "POST" });
    if (r2.ok) {
      const t = await r2.json();
      $("tallyConnBadge").textContent = t.connected
        ? `Tally: Connected (${(t.companies || []).join(", ") || "Ready"})`
        : "Tally: Disconnected";
      $("tallyConnBadge").className = `badge ${t.connected ? "badge-success" : "badge-warn"}`;
    }
  } catch (_) {}
}

// ==================== SCREEN 1: DASHBOARD ====================
function _resetReviewUi() {
  revDocs = [];
  revSelectedDoc = null;
  revWorkingExtracted = null;
  revDirty = false;
  if ($("docSelect")) $("docSelect").innerHTML = '<option value="">No documents</option>';
  if ($("viewerTitle")) $("viewerTitle").textContent = "No document selected";
  if ($("viewerSub")) $("viewerSub").textContent = "";
  if ($("docImage")) { $("docImage").src = ""; $("docImage").classList.add("hidden"); }
  if ($("viewerEmpty")) $("viewerEmpty").classList.remove("hidden");
  if ($("docMetaStrip")) $("docMetaStrip").textContent = "No document loaded.";
  if ($("extractedContainer")) $("extractedContainer").innerHTML = '<p class="muted">Select a document to review extracted fields.</p>';
  if ($("revGroupingBanner")) { $("revGroupingBanner").classList.add("hidden"); $("revGroupingBanner").innerHTML = ""; }
  if ($("docTitleBadge")) $("docTitleBadge").classList.add("hidden");
  if ($("docStatusBadge")) { $("docStatusBadge").textContent = "-"; $("docStatusBadge").className = "badge badge-muted"; }
  if ($("fReviewNote")) $("fReviewNote").value = "";
  ["btnAddField", "btnCopyJson", "btnSaveCorrections", "btnMarkReviewed", "btnSendToAccounting", "btnPrevDoc", "btnNextDoc", "btnDocPrevPage", "btnDocNextPage"].forEach((id) => {
    if ($(id)) $(id).disabled = true;
  });
}

function _resetAccountingUi() {
  accPreparedData = null;
  _resetAccOverrides();
  if ($("accTxId")) $("accTxId").value = "";
  if ($("accDate")) $("accDate").value = "";
  if ($("accParty")) $("accParty").value = "";
  if ($("accPartySelect")) $("accPartySelect").innerHTML = '<option value="__custom__">Enter / Custom Ledger</option>';
  if ($("accRef")) $("accRef").value = "";
  if ($("accNarration")) $("accNarration").value = "";
  if ($("accCompanyContext")) $("accCompanyContext").textContent = "Select a batch and transaction to inspect Tally company & client profile context.";
  if ($("accCapabilitiesBar")) $("accCapabilitiesBar").innerHTML = "";
  if ($("accLedgerBody")) $("accLedgerBody").innerHTML = '<tr><td colspan="5" class="muted">No reviewed/extracted transactions in this batch.</td></tr>';
  if ($("accStockBody")) $("accStockBody").innerHTML = "";
  if ($("accStockSection")) $("accStockSection").classList.add("hidden");
  if ($("accMissingMastersCard")) $("accMissingMastersCard").classList.add("hidden");
  if ($("accDateDecisionCard")) $("accDateDecisionCard").classList.add("hidden");
  if ($("accWarnings")) $("accWarnings").innerHTML = "";
  if ($("accXmlPreviewPre")) { $("accXmlPreviewPre").textContent = ""; $("accXmlPreviewPre").classList.add("hidden"); }
  if ($("accBalanceBadge")) { $("accBalanceBadge").textContent = "-"; $("accBalanceBadge").className = "badge badge-muted"; }
  if ($("accTotalsLabel")) $("accTotalsLabel").textContent = "Dr: 0.00 | Cr: 0.00";
  if ($("btnAccConfirm")) $("btnAccConfirm").disabled = true;
  if ($("btnAccXmlPreview")) $("btnAccXmlPreview").disabled = true;
}

function _clearBatchScopedUiState(batchId) {
  if (dashBatchId === batchId) dashBatchId = "";
  if (revBatchId === batchId) {
    revBatchId = "";
    _resetReviewUi();
  }
  if (accBatchId === batchId) {
    accBatchId = "";
    pendingAccTxId = null;
    _resetAccountingUi();
  }
  if (activeBatch && activeBatch.batch_id === batchId) {
    activeBatch = null;
    if (pollTimer) { clearInterval(pollTimer); pollTimer = null; }
  }
}

async function archiveBatchWithConfirm(batchId) {
  if (!batchId) return;
  const msg =
    `Archive batch "${batchId}"?\n\n` +
    `This moves the batch out of active lists into Archived Batches (read-only).\n` +
    `All original documents, OCR results, approved XML, Tally voucher numbers, verification status, and duplicate-import locks remain preserved.`;
  if (!window.confirm(msg)) return;
  showGlobalAlert("");
  const res = await fetch(`/api/batches/${encodeURIComponent(batchId)}/archive`, {
    method: "POST",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify({ actor: "user", reason: "Archived from Dashboard" }),
  });
  if (!res.ok) {
    const err = await res.json().catch(() => ({ detail: `Archive failed (HTTP ${res.status})` }));
    showGlobalAlert(err.detail || "Archive batch failed");
    return;
  }
  _clearBatchScopedUiState(batchId);
  await loadDashboard();
}

async function restoreBatchWithConfirm(batchId) {
  if (!batchId) return;
  const msg =
    `Restore archived batch "${batchId}" to active lists?\n\n` +
    `Note: Restoring a batch does NOT reset COMMITTED Tally status or allow duplicate imports.`;
  if (!window.confirm(msg)) return;
  showGlobalAlert("");
  const res = await fetch(`/api/batches/${encodeURIComponent(batchId)}/restore`, {
    method: "POST",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify({ actor: "user", reason: "Restored from Archived Batches" }),
  });
  if (!res.ok) {
    const err = await res.json().catch(() => ({ detail: `Restore failed (HTTP ${res.status})` }));
    showGlobalAlert(err.detail || "Restore batch failed");
    return;
  }
  dashBatchId = batchId;
  await loadDashboard();
}

async function deleteBatchWithConfirm(batchId) {
  if (!batchId) return;
  const msg =
    `Delete batch "${batchId}"?\n\n` +
    `This will permanently delete:\n` +
    `• Batch manifest, OCR results, and grouping records\n` +
    `• Unshared original uploaded PDFs and rendered page images\n` +
    `• Unshared voucher JSON records\n` +
    `• Accounting drafts and preparation records for this batch\n\n` +
    `Note: Batches currently running OCR or containing Tally-imported (COMMITTED) vouchers cannot be deleted, and Tally idempotency records are always preserved.`;
  if (!window.confirm(msg)) return;

  showGlobalAlert("");
  const res = await fetch(`/api/batches/${encodeURIComponent(batchId)}`, { method: "DELETE" });
  if (!res.ok) {
    const err = await res.json().catch(() => ({ detail: `Delete failed (HTTP ${res.status})` }));
    showGlobalAlert(err.detail || "Delete batch failed");
    return;
  }
  _clearBatchScopedUiState(batchId);
  await loadDashboard();
}

async function loadDashboard() {
  const qs = dashBatchId ? `?batch_id=${encodeURIComponent(dashBatchId)}` : "";
  const res = await fetch(`/api/dashboard${qs}`);
  if (!res.ok) return;
  const data = await res.json();
  const m = data.metrics || {};

  $("dPages").textContent = m.total_uploaded_pages ?? 0;
  $("dDocs").textContent = m.identified_documents ?? 0;
  $("dTx").textContent = m.accounting_transactions ?? 0;
  $("dAuto").textContent = m.auto_grouped_count ?? 0;
  $("dSug").textContent = m.groups_requiring_confirmation ?? 0;
  $("dSep").textContent = m.kept_separate_count ?? 0;
  $("dPendRev").textContent = m.pending_extraction_reviews ?? 0;
  $("dReadyAcc").textContent = m.transactions_ready_for_accounting ?? 0;
  $("dReadyTally").textContent = m.vouchers_ready_for_tally ?? 0;
  $("dImported").textContent = m.successfully_imported_vouchers ?? 0;

  const recentBatches = data.recent_batches || [];
  const sb = data.selected_batch || null;
  if (sb && sb.batch_id) dashBatchId = sb.batch_id;
  else if (!recentBatches.some((b) => b.batch_id === dashBatchId)) dashBatchId = recentBatches[0]?.batch_id || "";

  const selEl = $("dashBatchSelect");
  if (selEl) {
    selEl.innerHTML = recentBatches.length
      ? recentBatches.map((b) => `<option value="${escapeHtml(b.batch_id)}"${b.batch_id === dashBatchId ? " selected" : ""}>${escapeHtml(b.batch_id)} (${escapeHtml(b.status)})</option>`).join("")
      : '<option value="">No batches</option>';
  }
  const delBtn = $("btnDashDeleteBatch");
  const archBtn = $("btnDashArchiveBatch");
  const infoEl = $("dashSelectedBatchInfo");
  if (sb && sb.batch_id) {
    const isRunning = sb.status === "running";
    const isProtected = Boolean(sb.has_committed_tally);
    if (archBtn) {
      archBtn.disabled = isRunning;
      archBtn.title = isRunning ? "Cannot archive while extraction is running" : `Archive batch ${sb.batch_id}`;
    }
    if (delBtn) {
      delBtn.disabled = isRunning || isProtected;
      delBtn.title = isRunning
        ? "Cannot delete while extraction is running"
        : isProtected
          ? "Protected: batch contains Tally-imported vouchers (use Archive Batch)"
          : `Delete batch ${sb.batch_id}`;
    }
    if (infoEl) {
      infoEl.innerHTML =
        `Selected: <strong>${escapeHtml(sb.batch_id)}</strong> • ` +
        `Status: <span class="badge ${badgeForStatus(sb.status)}">${escapeHtml(sb.status)}</span> • ` +
        `Files: <strong>${sb.total_files || 0}</strong> (${sb.total_images || 0}p)` +
        (sb.model_id ? ` • Model: <code>${escapeHtml(sb.model_id)}</code>` : "") +
        (isProtected ? ` • <span class="badge badge-success">Tally Imported (Protected)</span>` : "");
    }
  } else {
    if (delBtn) delBtn.disabled = true;
    if (archBtn) archBtn.disabled = true;
    if (infoEl) infoEl.textContent = "No batch selected.";
  }

  const gr = data.grouping_report || {};
  const cnt = gr.counts || {};
  let repHtml = `<div class="muted" style="font-size:12px;">Batch: <strong>${escapeHtml(gr.batch_id || "None")}</strong> • Pages: <strong>${cnt.page_count || 0}</strong> • Documents: <strong>${cnt.document_count || 0}</strong> • Transactions: <strong>${cnt.accounting_transaction_count || 0}</strong></div>`;

  if ((gr.persisted_groups || []).length) {
    repHtml += gr.persisted_groups
      .map((g) => {
        const org = g.grouping_origin || "manual_merged";
        const badgeCls = org === "auto_grouped" ? "badge-success" : org === "confirmed_suggestion" ? "badge-info" : "badge-muted";
        const badgeTxt = org === "auto_grouped" ? "Auto-Grouped (High Confidence)" : org === "confirmed_suggestion" ? "Confirmed Group" : "Manual Group";
        const srcTxt = (g.source_voucher_ids || []).length ? ` (${g.source_voucher_ids.join(" + ")})` : "";
        return `<div class="voucher-row"><span><strong>${escapeHtml(g.voucher_id)}</strong>${escapeHtml(srcTxt)} • ${g.page_count || 1}p</span><span class="badge ${badgeCls}">${badgeTxt}</span></div>`;
      })
      .join("");
  }
  if ((gr.auto_merged || []).length) {
    repHtml += gr.auto_merged
      .map((a) => `<div class="voucher-row"><span><strong>Auto-Grouped:</strong> ${escapeHtml((a.source_voucher_ids || []).join(" + "))}</span><span class="badge badge-success">High Confidence</span></div>`)
      .join("");
  }
  if ((gr.suggested_groups || []).length) {
    repHtml += gr.suggested_groups
      .map(
        (s, idx) => `<div class="voucher-row">
          <div><strong>Suggested Group:</strong> ${escapeHtml((s.voucher_ids || []).join(" + "))} <span class="badge badge-warn">Medium Confidence</span><div class="hint">${escapeHtml((s.reasons || []).join("; "))}</div></div>
          <div class="btn-group">
            <button class="btn btn-primary btn-sm btn-confirm-sug" data-sidx="${idx}">Confirm Group</button>
            <button class="btn btn-secondary btn-sm btn-reject-sug" data-sidx="${idx}">Reject</button>
          </div>
        </div>`
      )
      .join("");
  }
  if ((gr.rejected_suggestions || []).length) {
    repHtml += `<div class="hint">Rejected suggestions kept separate: <strong>${gr.rejected_suggestions.length}</strong></div>`;
  }
  if (!(gr.persisted_groups || []).length && !(gr.auto_merged || []).length && !(gr.suggested_groups || []).length) {
    repHtml += `<p class="muted">Kept separate: <strong>${gr.kept_separate_count || 0}</strong> document(s).</p>`;
  }
  $("dashGroupingReport").innerHTML = repHtml;

  $("dashGroupingReport").querySelectorAll(".btn-confirm-sug").forEach((btn) => {
    btn.onclick = async () => {
      const sug = gr.suggested_groups[parseInt(btn.dataset.sidx, 10)];
      const r = await fetch("/api/vouchers/confirm-suggestion", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ batch_id: gr.batch_id, voucher_ids: sug.voucher_ids, expected_page_keys: sug.expected_page_keys }),
      });
      if (!r.ok) {
        showGlobalAlert((await r.json().catch(() => ({}))).detail || "Confirm failed");
        return;
      }
      loadDashboard();
    };
  });
  $("dashGroupingReport").querySelectorAll(".btn-reject-sug").forEach((btn) => {
    btn.onclick = async () => {
      const sug = gr.suggested_groups[parseInt(btn.dataset.sidx, 10)];
      const r = await fetch("/api/vouchers/reject-suggestion", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ batch_id: gr.batch_id, voucher_ids: sug.voucher_ids }),
      });
      if (!r.ok) {
        showGlobalAlert((await r.json().catch(() => ({}))).detail || "Reject failed");
        return;
      }
      loadDashboard();
    };
  });

  $("dashBatchesBody").innerHTML = (data.recent_batches || [])
    .map(
      (b) => `<tr>
        <td><strong>${escapeHtml(b.batch_id)}</strong></td>
        <td>${b.total_files} (${b.total_images}p)</td>
        <td><span class="badge ${badgeForStatus(b.status)}">${escapeHtml(b.status)}</span></td>
        <td>${((b.total_elapsed_ms || 0) / 1000).toFixed(1)}s</td>
        <td>
          <button class="btn btn-secondary btn-sm btn-open-batch" data-bid="${escapeHtml(b.batch_id)}">Open Review</button>
          ${b.status !== "running" && (b.status === "interrupted" || (b.error_count || 0) > 0) ? `<button class="btn btn-primary btn-sm btn-retry-batch" data-bid="${escapeHtml(b.batch_id)}" data-inc-failed="${(b.error_count || 0) > 0 ? "1" : "0"}">${b.status === "interrupted" ? "Retry Interrupted" : `Retry Failed (${b.error_count})`}</button>` : ""}
          <button class="btn btn-danger btn-sm btn-delete-batch" data-bid="${escapeHtml(b.batch_id)}"${b.status === "running" ? " disabled" : ""}>Delete</button>
        </td>
      </tr>`
    )
    .join("") || '<tr><td colspan="5" class="muted">No batches yet.</td></tr>';

  $("dashBatchesBody").querySelectorAll(".btn-open-batch").forEach((btn) => {
    btn.onclick = () => {
      revBatchId = btn.dataset.bid;
      switchScreen("review");
    };
  });
  $("dashBatchesBody").querySelectorAll(".btn-retry-batch").forEach((btn) => {
    btn.onclick = async () => {
      const bid = btn.dataset.bid;
      const r = await fetch(`/api/batches/${encodeURIComponent(bid)}/retry-interrupted?include_failed=true`, { method: "POST" });
      if (!r.ok) {
        showGlobalAlert((await r.json().catch(() => ({}))).detail || "Retry failed");
        return;
      }
      const updated = await r.json();
      if (activeBatch && activeBatch.batch_id === bid) {
        activeBatch = updated;
        if (!pollTimer) pollTimer = setInterval(pollBatch, 1500);
        pollBatch();
      }
      loadDashboard();
    };
  });
  $("dashBatchesBody").querySelectorAll(".btn-delete-batch").forEach((btn) => {
    btn.onclick = () => deleteBatchWithConfirm(btn.dataset.bid);
  });

  renderArchivedBatches(data.archived_batches || []);
}

function renderArchivedBatches(archived) {
  const card = $("dashArchivedCard");
  const body = $("dashArchivedBody");
  const cnt = $("dashArchivedCount");
  const histBox = $("dashArchivedHistoryBox");
  if (!card || !body) return;
  if (!archived.length) {
    card.classList.add("hidden");
    body.innerHTML = "";
    if (histBox) histBox.classList.add("hidden");
    return;
  }
  card.classList.remove("hidden");
  if (cnt) cnt.textContent = String(archived.length);
  body.innerHTML = archived
    .map(
      (b) => `<tr>
        <td><strong>${escapeHtml(b.batch_id)}</strong></td>
        <td>${b.total_files || 0} (${b.total_images || 0}p)</td>
        <td><span class="badge ${badgeForStatus(b.status)}">${escapeHtml(b.status)}</span> <span class="badge badge-muted">ARCHIVED</span></td>
        <td class="hint">${escapeHtml(b.archived_at ? b.archived_at.slice(0, 19).replace("T", " ") : "-")}</td>
        <td class="hint">${escapeHtml(b.archive_reason || "-")}</td>
        <td>
          <button class="btn btn-secondary btn-sm btn-arch-history" data-bid="${escapeHtml(b.batch_id)}">View History</button>
          <button class="btn btn-primary btn-sm btn-restore-batch" data-bid="${escapeHtml(b.batch_id)}">Restore</button>
        </td>
      </tr>`
    )
    .join("");

  body.querySelectorAll(".btn-restore-batch").forEach((btn) => {
    btn.onclick = () => restoreBatchWithConfirm(btn.dataset.bid);
  });
  body.querySelectorAll(".btn-arch-history").forEach((btn) => {
    btn.onclick = async () => {
      if (!histBox) return;
      const bid = btn.dataset.bid;
      const res = await fetch("/api/tally/queue?archived_only=true");
      if (!res.ok) return;
      const data = await res.json();
      const rows = (data.items || []).filter((it) => it.batch_id === bid);
      histBox.classList.remove("hidden");
      histBox.innerHTML = rows.length
        ? `<strong>Read-Only Tally History (${escapeHtml(bid)})</strong>` +
          rows
            .map(
              (it) => `<div class="hint" style="margin-top:6px;">
                <code>${escapeHtml(it.file_id)}</code> • UID: <code>${escapeHtml(it.voucher_uid)}</code> •
                ${escapeHtml(it.voucher_type)} (${escapeHtml(it.voucher_date)}) • ${escapeHtml(it.party_ledger)} • ₹${Number(it.total_amount || 0).toFixed(2)} •
                <span class="badge ${badgeForStatus(it.import_state)}">${escapeHtml(it.import_state)}</span>
                ${it.verified_in_tally ? '<span class="badge badge-ok">VERIFIED</span>' : ""}
                ${it.tally_voucher_number ? ` • Tally Vch #${escapeHtml(it.tally_voucher_number)}` : ""}
              </div>`
            )
            .join("")
        : `<div class="hint">No Tally-prepared vouchers recorded for archived batch ${escapeHtml(bid)}.</div>`;
    };
  });
}

// ==================== SCREEN 2: UPLOAD DOCUMENTS ====================
function getItemKey(it) { return it.voucher_id || it.file_id; }

function showGroupingFeedback(msg, isError = false) {
  const el = $("groupingMsg");
  if (!el) return;
  if (!msg) {
    el.classList.add("hidden");
    el.textContent = "";
    el.className = "alert hidden mt-12";
    return;
  }
  el.textContent = msg;
  el.className = `alert ${isError ? "alert-error" : "alert-success"} mt-12`;
}

function showReviewFeedback(msg, isError = false) {
  const el = $("revFeedback");
  if (!el) return;
  if (!msg) {
    el.classList.add("hidden");
    el.textContent = "";
    el.className = "alert hidden";
    return;
  }
  el.textContent = msg;
  el.className = `alert ${isError ? "alert-error" : "alert-success"}`;
}

function _groupToUploadItem(g) {
  const pages = Array.isArray(g.pages) ? g.pages : [];
  const firstFid = pages[0] ? pages[0].file_id : g.voucher_id;
  return {
    file_id: firstFid,
    voucher_id: g.voucher_id,
    filename: g.label || g.voucher_id,
    relative_path: g.label || g.voucher_id,
    page_count: g.page_count || pages.length || 1,
    pages,
    page_urls: pages.map((p) => `/api/files/${p.file_id}/page/${p.page_idx}`),
    status: g.status || "uploaded",
    duplicate_warnings: g.duplicate_warnings || [],
  };
}

async function syncUploadedGroupsFromServer(preferredVoucherId = null) {
  const res = await fetch("/api/vouchers");
  if (!res.ok) return false;
  const data = await res.json();
  const activeGroups = (data.vouchers || []).filter((g) => g.status === "uploaded");
  uploadedFiles = activeGroups.map(_groupToUploadItem);
  selectedForMerge.clear();
  $("btnMergeSelected").disabled = true;
  $("fileCount").textContent = uploadedFiles.length;
  $("btnStartBatch").disabled = uploadedFiles.length === 0;
  $("btnClearFiles").classList.toggle("hidden", uploadedFiles.length === 0);
  $("groupingBar").classList.toggle("hidden", uploadedFiles.length === 0);
  if (!uploadedFiles.length) {
    selectedFileId = null;
    $("dropPlaceholder").classList.remove("hidden");
    $("filePreview").classList.add("hidden");
    $("pageNav").classList.add("hidden");
    $("splitConfirmPanel").classList.add("hidden");
    $("groupPageControls").classList.add("hidden");
    $("selectedMeta").textContent = "No file selected.";
    renderUploadList();
    return true;
  }
  const targetId =
    preferredVoucherId && uploadedFiles.some((f) => getItemKey(f) === preferredVoucherId)
      ? preferredVoucherId
      : selectedFileId && uploadedFiles.some((f) => getItemKey(f) === selectedFileId)
        ? selectedFileId
        : getItemKey(uploadedFiles[0]);
  selectUploadFile(targetId);
  return true;
}

async function uploadInChunks(fileList) {
  const allFiles = Array.from(fileList || []);
  if (!allFiles.length) return;
  showGlobalAlert("");
  showGroupingFeedback("");
  $("uploadStatus").classList.remove("hidden");

  const CHUNK_SIZE = 20;
  for (let i = 0; i < allFiles.length; i += CHUNK_SIZE) {
    const chunk = allFiles.slice(i, i + CHUNK_SIZE);
    $("uploadStatus").textContent = `Uploading ${Math.min(i + chunk.length, allFiles.length)} / ${allFiles.length}...`;
    const fd = new FormData();
    fd.append("split_pdf", $("chkSplitPdf").checked ? "true" : "false");
    chunk.forEach((f) => fd.append("files", f, f.webkitRelativePath || f.name));
    const res = await fetch("/api/files/upload-batch", { method: "POST", body: fd });
    if (res.ok) {
      const data = await res.json();
      uploadedFiles = uploadedFiles.concat(data.uploaded);
    } else {
      const err = await res.json().catch(() => ({ detail: "Upload failed" }));
      showGlobalAlert(err.detail || "Upload failed");
    }
  }
  $("uploadStatus").classList.add("hidden");
  $("fileCount").textContent = uploadedFiles.length;
  $("btnStartBatch").disabled = uploadedFiles.length === 0;
  if (uploadedFiles.length) {
    $("btnClearFiles").classList.remove("hidden");
    $("groupingBar").classList.remove("hidden");
    if (!selectedFileId) selectUploadFile(getItemKey(uploadedFiles[0]));
  }
  renderUploadList();
}

function showUploadPage(idx) {
  const meta = uploadedFiles.find((f) => getItemKey(f) === selectedFileId);
  if (!meta) return;
  const urls = meta.page_urls || [];
  if (!urls.length) return;
  currentPageIdx = Math.max(0, Math.min(idx, urls.length - 1));
  $("filePreview").src = urls[currentPageIdx];
  $("pageLabel").textContent = `Page ${currentPageIdx + 1} / ${urls.length}`;
  $("btnPrevPage").disabled = currentPageIdx <= 0;
  $("btnNextPage").disabled = currentPageIdx >= urls.length - 1;
  renderGroupPageControls();
}

function renderGroupPageControls() {
  const panel = $("groupPageControls");
  const listEl = $("groupPagesList");
  const meta = uploadedFiles.find((f) => getItemKey(f) === selectedFileId);
  if (!meta || activeBatch) {
    panel.classList.add("hidden");
    $("splitConfirmPanel").classList.add("hidden");
    return;
  }
  const pages = meta.pages || [];
  if (!pages.length) {
    panel.classList.add("hidden");
    return;
  }
  panel.classList.remove("hidden");
  $("groupPageCtrlTitle").textContent = `Pages in ${meta.relative_path || meta.filename} (${pages.length})`;

  const otherTargets = uploadedFiles.filter((g) => getItemKey(g) !== getItemKey(meta));
  const targetOptsHtml = otherTargets.length
    ? otherTargets.map((g) => `<option value="${escapeHtml(getItemKey(g))}">${escapeHtml(g.relative_path || g.filename)} (${g.page_count || 1}p)</option>`).join("")
    : '<option value="">No other group</option>';

  listEl.innerHTML = pages
    .map((p, idx) => {
      const active = idx === currentPageIdx ? "active" : "";
      const disableUp = idx === 0 ? "disabled" : "";
      const disableDown = idx >= pages.length - 1 ? "disabled" : "";
      const disableMove = otherTargets.length === 0 ? "disabled" : "";
      return `<div class="group-page-row ${active}" data-pidx="${idx}">
        <span class="page-pick" data-pidx="${idx}" style="cursor:pointer;"><strong>Page ${idx + 1}</strong> <span class="muted">(${escapeHtml(p.file_id)} #${p.page_idx + 1})</span></span>
        <div class="btn-group">
          <button type="button" class="btn btn-secondary btn-sm btn-pg-up" data-pidx="${idx}" title="Move page up" ${disableUp}>&uarr;</button>
          <button type="button" class="btn btn-secondary btn-sm btn-pg-down" data-pidx="${idx}" title="Move page down" ${disableDown}>&darr;</button>
          <select class="move-target-sel" data-pidx="${idx}" aria-label="Target voucher for page ${idx + 1}" style="width:auto;min-width:140px;max-width:200px;" ${disableMove}>${targetOptsHtml}</select>
          <button type="button" class="btn btn-secondary btn-sm btn-pg-move" data-pidx="${idx}" ${disableMove}>Move Page</button>
        </div>
      </div>`;
    })
    .join("");

  listEl.querySelectorAll(".page-pick").forEach((el) => {
    el.onclick = () => showUploadPage(Number(el.dataset.pidx));
  });
  listEl.querySelectorAll(".btn-pg-up").forEach((btn) => {
    btn.onclick = () => {
      const idx = Number(btn.dataset.pidx);
      reorderSelectedVoucherPage(idx, idx - 1);
    };
  });
  listEl.querySelectorAll(".btn-pg-down").forEach((btn) => {
    btn.onclick = () => {
      const idx = Number(btn.dataset.pidx);
      reorderSelectedVoucherPage(idx, idx + 1);
    };
  });
  listEl.querySelectorAll(".btn-pg-move").forEach((btn) => {
    btn.onclick = () => {
      const idx = Number(btn.dataset.pidx);
      const sel = listEl.querySelector(`.move-target-sel[data-pidx="${idx}"]`);
      moveSelectedPageToTarget(idx, sel ? sel.value : "");
    };
  });
}

function updateSplitPreview() {
  const meta = uploadedFiles.find((f) => getItemKey(f) === selectedFileId);
  if (!meta) return;
  const pages = meta.pages || [];
  const splitAfter = parseInt($("splitAfterSelect").value || "0", 10);
  const left = pages.slice(0, splitAfter + 1).map((p, i) => `Page ${i + 1} (${p.file_id}#${p.page_idx + 1})`);
  const right = pages.slice(splitAfter + 1).map((p, i) => `Page ${splitAfter + 2 + i} (${p.file_id}#${p.page_idx + 1})`);
  $("splitPreviewLeft").textContent = left.join(", ") || "-";
  $("splitPreviewRight").textContent = right.join(", ") || "-";
}

function openSplitPanel() {
  showGroupingFeedback("");
  const meta = uploadedFiles.find((f) => getItemKey(f) === selectedFileId);
  if (!meta || (meta.pages || []).length < 2) {
    showGroupingFeedback("Select a voucher group with at least 2 pages to split.", true);
    return;
  }
  const pages = meta.pages;
  const opts = [];
  for (let i = 0; i < pages.length - 1; i++) {
    opts.push(`<option value="${i}">After Page ${i + 1} (${i + 1}p | ${pages.length - i - 1}p)</option>`);
  }
  $("splitAfterSelect").innerHTML = opts.join("");
  $("splitAfterSelect").value = String(Math.max(0, Math.min(currentPageIdx, pages.length - 2)));
  updateSplitPreview();
  $("splitConfirmPanel").classList.remove("hidden");
}

async function confirmSplitVoucher() {
  const meta = uploadedFiles.find((f) => getItemKey(f) === selectedFileId);
  if (!meta) return;
  const vid = getItemKey(meta);
  const splitAfter = parseInt($("splitAfterSelect").value, 10);
  if (Number.isNaN(splitAfter) || splitAfter < 0 || splitAfter >= (meta.pages || []).length - 1) {
    showGroupingFeedback("Invalid split position selected.", true);
    return;
  }
  try {
    const res = await fetch(`/api/vouchers/${encodeURIComponent(vid)}/split`, {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ split_after_index: splitAfter }),
    });
    const data = await res.json().catch(() => ({}));
    if (!res.ok) {
      showGroupingFeedback(data.detail || `Split failed (HTTP ${res.status})`, true);
      return;
    }
    $("splitConfirmPanel").classList.add("hidden");
    const firstNewId = data.vouchers && data.vouchers[0] ? data.vouchers[0].voucher_id : null;
    await syncUploadedGroupsFromServer(firstNewId);
    showGroupingFeedback(`Split into 2 voucher groups (${(data.vouchers || []).map((v) => v.page_count + "p").join(" & ")}).`);
  } catch (err) {
    showGroupingFeedback(`Split failed: ${err.message || err}`, true);
  }
}

async function reorderSelectedVoucherPage(fromIdx, toIdx) {
  showGroupingFeedback("");
  const meta = uploadedFiles.find((f) => getItemKey(f) === selectedFileId);
  if (!meta) return;
  const pages = meta.pages || [];
  if (fromIdx < 0 || toIdx < 0 || fromIdx >= pages.length || toIdx >= pages.length || fromIdx === toIdx) {
    showGroupingFeedback("Invalid page reorder position.", true);
    return;
  }
  const order = pages.map((_, i) => i);
  const tmp = order[fromIdx];
  order[fromIdx] = order[toIdx];
  order[toIdx] = tmp;

  const vid = getItemKey(meta);
  try {
    const res = await fetch(`/api/vouchers/${encodeURIComponent(vid)}/reorder`, {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ new_order: order }),
    });
    const data = await res.json().catch(() => ({}));
    if (!res.ok) {
      showGroupingFeedback(data.detail || `Reorder failed (HTTP ${res.status})`, true);
      return;
    }
    currentPageIdx = toIdx;
    await syncUploadedGroupsFromServer(vid);
    showUploadPage(toIdx);
    showGroupingFeedback(`Reordered Page ${fromIdx + 1} to position ${toIdx + 1}.`);
  } catch (err) {
    showGroupingFeedback(`Reorder failed: ${err.message || err}`, true);
  }
}

async function moveSelectedPageToTarget(pageListIdx, targetVoucherId) {
  showGroupingFeedback("");
  const meta = uploadedFiles.find((f) => getItemKey(f) === selectedFileId);
  if (!meta) return;
  const srcVid = getItemKey(meta);
  const pageRef = (meta.pages || [])[pageListIdx];
  if (!pageRef || !targetVoucherId || targetVoucherId === srcVid) {
    showGroupingFeedback("Select a different destination voucher group before moving.", true);
    return;
  }
  try {
    const res = await fetch("/api/vouchers/move-page", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({
        source_voucher_id: srcVid,
        file_id: pageRef.file_id,
        page_idx: pageRef.page_idx,
        target_voucher_id: targetVoucherId,
      }),
    });
    const data = await res.json().catch(() => ({}));
    if (!res.ok) {
      showGroupingFeedback(data.detail || `Move page failed (HTTP ${res.status})`, true);
      return;
    }
    const nextFocusId = data.source && data.source.status !== "archived" ? srcVid : targetVoucherId;
    await syncUploadedGroupsFromServer(nextFocusId);
    showGroupingFeedback(`Moved ${pageRef.file_id}#${pageRef.page_idx + 1} to ${targetVoucherId}.`);
  } catch (err) {
    showGroupingFeedback(`Move page failed: ${err.message || err}`, true);
  }
}

function renderUploadList() {
  const items = activeBatch
    ? (Array.isArray(activeBatch.review_items)
        ? activeBatch.review_items
        : (activeBatch.items || []).filter((it) => !it.consolidated_into && !it.split_into && it.status !== "archived"))
    : uploadedFiles;
  $("fileCount").textContent = items.length;
  $("voucherList").innerHTML = items.length
    ? items
        .map((it, idx) => {
          const key = getItemKey(it);
          const active = key === selectedFileId ? "active" : "";
          const checked = selectedForMerge.has(key) ? "checked" : "";
          const st = it.status || "ready";
          return `<div class="voucher-row ${active}" data-key="${escapeHtml(key)}">
            <div style="display:flex;align-items:center;gap:8px;">
              <input type="checkbox" class="merge-chk" data-key="${escapeHtml(key)}" ${checked} />
              <span><strong>#${idx + 1}</strong> ${escapeHtml(it.relative_path || it.filename)} <span class="muted">(${it.page_count || 1}p)</span></span>
            </div>
            <span class="badge ${badgeForStatus(st)}">${escapeHtml(st)}</span>
          </div>`;
        })
        .join("")
    : '<p class="muted">No files uploaded yet.</p>';

  $("voucherList").querySelectorAll(".merge-chk").forEach((chk) => {
    chk.onclick = (e) => {
      e.stopPropagation();
      const k = chk.dataset.key;
      if (chk.checked) selectedForMerge.add(k); else selectedForMerge.delete(k);
      $("btnMergeSelected").disabled = selectedForMerge.size < 2;
    };
  });
  $("voucherList").querySelectorAll(".voucher-row").forEach((row) => {
    row.onclick = () => selectUploadFile(row.dataset.key);
  });
}

function selectUploadFile(key) {
  selectedFileId = key;
  $("splitConfirmPanel").classList.add("hidden");
  const meta = uploadedFiles.find((f) => getItemKey(f) === key);
  if (meta) {
    $("dropPlaceholder").classList.add("hidden");
    $("filePreview").classList.remove("hidden");
    $("pageNav").classList.toggle("hidden", (meta.page_urls || []).length <= 1);
    $("btnSplitVoucher").disabled = (meta.page_urls || []).length <= 1;
    currentPageIdx = 0;
    $("filePreview").src = meta.page_urls[0];
    $("pageLabel").textContent = `Page 1 / ${meta.page_urls.length}`;
    $("btnPrevPage").disabled = true;
    $("btnNextPage").disabled = meta.page_urls.length <= 1;
    $("selectedMeta").textContent = `${meta.relative_path || meta.filename} (${meta.page_count} page(s))`;
  }
  renderUploadList();
  renderGroupPageControls();
}

async function startBatchExtraction() {
  if (!uploadedFiles.length) {
    showGlobalAlert("Upload files first, or use Retry Failed on an existing batch.", "info");
    return;
  }
  $("btnStartBatch").disabled = true;
  $("batchBar").classList.remove("hidden");
  const res = await fetch("/api/batches/start", {
    method: "POST",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify({ files: uploadedFiles, voucher_groups: uploadedFiles }),
  });
  if (!res.ok) {
    const err = await res.json().catch(() => ({}));
    showGlobalAlert(err.detail || "Could not start batch extraction.");
    $("btnStartBatch").disabled = !uploadedFiles.length;
    return;
  }
  activeBatch = await res.json();
  uploadedFiles = [];
  revBatchId = activeBatch.batch_id;
  if (pollTimer) clearInterval(pollTimer);
  pollTimer = setInterval(pollBatch, 1500);
  pollBatch();
}

async function retryBatchFailed(batchId, switchToUpload = false) {
  if (!batchId) return;
  showGlobalAlert("");
  const res = await fetch(`/api/batches/${encodeURIComponent(batchId)}/retry-interrupted?include_failed=true`, { method: "POST" });
  if (!res.ok) {
    const err = await res.json().catch(() => ({}));
    showGlobalAlert(err.detail || "Retry failed.");
    return;
  }
  activeBatch = await res.json();
  revBatchId = activeBatch.batch_id;
  if (switchToUpload) switchScreen("upload");
  $("batchBar").classList.remove("hidden");
  if ($("btnUploadRetryFailed")) $("btnUploadRetryFailed").classList.add("hidden");
  if (pollTimer) clearInterval(pollTimer);
  pollTimer = setInterval(pollBatch, 1500);
  pollBatch();
}

async function pollBatch() {
  if (!activeBatch || !activeBatch.batch_id) return;
  const res = await fetch(`/api/batches/${encodeURIComponent(activeBatch.batch_id)}`);
  if (!res.ok) return;
  activeBatch = await res.json();
  $("batchBar").classList.remove("hidden");
  const done = (activeBatch.completed_count || 0) + (activeBatch.error_count || 0);
  $("bProgress").textContent = `${done} / ${activeBatch.total_files}`;
  $("bImages").textContent = activeBatch.total_images;
  $("bAvgTime").textContent = activeBatch.avg_latency_ms ? `${(activeBatch.avg_latency_ms / 1000).toFixed(2)}s` : "-";
  $("bTotalTime").textContent = `${((activeBatch.total_elapsed_ms || 0) / 1000).toFixed(1)}s`;
  $("bErrors").textContent = activeBatch.error_count || 0;
  renderUploadList();

  if (activeBatch.status === "completed" || activeBatch.status === "interrupted" || activeBatch.status === "failed") {
    clearInterval(pollTimer);
    pollTimer = null;
    $("btnStartBatch").disabled = !uploadedFiles.length;
    const errCnt = activeBatch.error_count || 0;
    const retryBtn = $("btnUploadRetryFailed");
    if (retryBtn) {
      if (errCnt > 0 || activeBatch.status === "interrupted") {
        retryBtn.textContent = errCnt > 0 ? `Retry Failed (${errCnt})` : "Retry Interrupted";
        retryBtn.classList.remove("hidden");
      } else {
        retryBtn.classList.add("hidden");
      }
    }
    $("btnAutoGroupBatch").classList.remove("hidden");
    $("btnGoToReview").classList.remove("hidden");
    if (revBatchId === activeBatch.batch_id && $("screen-review")?.classList.contains("active")) {
      loadReviewBatchDocs(revBatchId);
    }
  } else {
    if ($("btnUploadRetryFailed")) $("btnUploadRetryFailed").classList.add("hidden");
    $("btnStartBatch").disabled = true;
  }
}

// ==================== SCREEN 3: EXTRACTION & REVIEW ====================
async function loadReviewBatches() {
  const res = await fetch("/api/batches");
  if (!res.ok) return;
  const data = await res.json();
  const batches = data.batches || [];
  $("revBatchSelect").innerHTML = batches.length
    ? batches.map((b) => `<option value="${escapeHtml(b.batch_id)}">${escapeHtml(b.batch_id)} (${b.total_files} docs)</option>`).join("")
    : '<option value="">No batches available</option>';

  if (!batches.length) {
    revBatchId = "";
    _resetReviewUi();
    return;
  }
  if (!revBatchId || !batches.some((b) => b.batch_id === revBatchId)) {
    revBatchId = batches[0].batch_id;
  }
  if (revBatchId) {
    $("revBatchSelect").value = revBatchId;
    await loadReviewBatchDocs(revBatchId);
  }
}

async function loadReviewGroupingBanner(batchId) {
  const banner = $("revGroupingBanner");
  if (!banner || !batchId) return;
  const res = await fetch(`/api/batches/${encodeURIComponent(batchId)}/grouping`);
  if (!res.ok) {
    banner.classList.add("hidden");
    banner.innerHTML = "";
    return;
  }
  const payload = await res.json();
  const gr = payload.grouping_report || {};
  const sugs = gr.suggested_groups || [];
  if (!sugs.length) {
    banner.classList.add("hidden");
    banner.innerHTML = "";
    return;
  }
  banner.classList.remove("hidden");
  banner.innerHTML =
    `<div style="display:flex;justify-content:space-between;align-items:center;margin-bottom:6px;">
      <strong>Medium-Confidence Grouping Suggestions (${sugs.length}) — Confirmation Required</strong>
      <span class="badge badge-warn">Needs Confirmation</span>
    </div>` +
    sugs
      .map(
        (s, idx) => `<div class="voucher-row" style="margin-top:6px;">
          <div><strong>${escapeHtml((s.voucher_ids || []).join(" + "))}</strong><div class="hint">${escapeHtml((s.reasons || []).join("; "))}</div></div>
          <div class="btn-group">
            <button type="button" class="btn btn-primary btn-sm rev-confirm-sug" data-sidx="${idx}">Confirm Group</button>
            <button type="button" class="btn btn-secondary btn-sm rev-reject-sug" data-sidx="${idx}">Reject (Keep Separate)</button>
          </div>
        </div>`
      )
      .join("");

  banner.querySelectorAll(".rev-confirm-sug").forEach((btn) => {
    btn.onclick = async () => {
      const sug = sugs[parseInt(btn.dataset.sidx, 10)];
      const r = await fetch("/api/vouchers/confirm-suggestion", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ batch_id: batchId, voucher_ids: sug.voucher_ids, expected_page_keys: sug.expected_page_keys }),
      });
      if (!r.ok) {
        showReviewFeedback((await r.json().catch(() => ({}))).detail || "Confirm failed", true);
        return;
      }
      const d = await r.json().catch(() => ({}));
      const mergedVid = d.voucher ? d.voucher.voucher_id : null;
      await loadReviewBatchDocs(batchId, mergedVid);
      showReviewFeedback(`Confirmed and merged suggestion into ${mergedVid || "1 voucher"}.`);
    };
  });
  banner.querySelectorAll(".rev-reject-sug").forEach((btn) => {
    btn.onclick = async () => {
      const sug = sugs[parseInt(btn.dataset.sidx, 10)];
      const r = await fetch("/api/vouchers/reject-suggestion", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ batch_id: batchId, voucher_ids: sug.voucher_ids }),
      });
      if (!r.ok) {
        showReviewFeedback((await r.json().catch(() => ({}))).detail || "Reject failed", true);
        return;
      }
      await loadReviewBatchDocs(batchId);
      showReviewFeedback("Suggestion rejected; documents will remain separate.");
    };
  });
}

async function loadReviewBatchDocs(batchId, preferredDocId = null) {
  if (!batchId) return;
  const res = await fetch(`/api/batches/${batchId}`);
  if (!res.ok) return;
  const batch = await res.json();
  revDocs = Array.isArray(batch.review_items)
    ? batch.review_items
    : (batch.items || []).filter((d) => !d.consolidated_into && !d.split_into && d.status !== "archived");
  $("cntAll").textContent = revDocs.length;
  $("cntNeeds").textContent = revDocs.filter((d) => d.status === "review_required" || d.status === "extracted").length;
  $("cntReviewed").textContent = revDocs.filter((d) => d.status === "reviewed" || d.status === "approved").length;
  const revRetryBtn = $("btnRevRetryFailed");
  if (revRetryBtn) {
    const errCnt = batch.error_count || 0;
    if (batch.status !== "running" && (errCnt > 0 || batch.status === "interrupted")) {
      revRetryBtn.textContent = errCnt > 0 ? `Retry Failed (${errCnt})` : "Retry Interrupted";
      revRetryBtn.classList.remove("hidden");
    } else {
      revRetryBtn.classList.add("hidden");
    }
  }
  renderDocSelect(preferredDocId);
  loadReviewGroupingBanner(batchId);
}

function getFilteredReviewDocs() {
  return revDocs.filter((d) => {
    if (revFilter === "review_required") return d.status === "review_required" || d.status === "extracted";
    if (revFilter === "reviewed") return d.status === "reviewed" || d.status === "approved";
    return true;
  });
}

function renderDocSelect(preferredDocId = null) {
  const filtered = getFilteredReviewDocs();
  $("docSelect").innerHTML = filtered.length
    ? filtered.map((d) => `<option value="${escapeHtml(getItemKey(d))}">${escapeHtml(d.relative_path || d.filename)} [${escapeHtml(d.status)}]</option>`).join("")
    : '<option value="">No documents in filter</option>';
  $("btnPrevDoc").disabled = filtered.length <= 1;
  $("btnNextDoc").disabled = filtered.length <= 1;
  if (filtered.length) {
    const keep = preferredDocId && filtered.some((d) => getItemKey(d) === preferredDocId)
      ? preferredDocId
      : getItemKey(filtered[0]);
    loadReviewDocument(keep);
  }
}

function showReviewPage(idx) {
  if (!revPages.length) return;
  revPageIdx = Math.max(0, Math.min(idx, revPages.length - 1));
  $("docImage").src = revPages[revPageIdx].page_url;
  $("docPageLabel").textContent = `Page ${revPageIdx + 1} / ${revPages.length}`;
  $("btnDocPrevPage").disabled = revPageIdx <= 0;
  $("btnDocNextPage").disabled = revPageIdx >= revPages.length - 1;
}

async function loadReviewDocument(docId) {
  if (!revBatchId || !docId) return;
  showReviewFeedback("");
  $("docSelect").value = docId;
  const meta = revDocs.find((d) => getItemKey(d) === docId);
  if (meta && (meta.status === "queued" || meta.status === "processing")) {
    $("viewerTitle").textContent = meta.filename || docId;
    $("viewerSub").textContent = "Processing...";
    $("docStatusBadge").textContent = meta.status;
    $("docStatusBadge").className = `badge ${badgeForStatus(meta.status)}`;
    $("docMetaStrip").textContent = "Extraction is still running. Wait a moment and refresh.";
    $("extractedContainer").innerHTML = '<p class="muted">Document is still processing. Please wait for extraction to finish.</p>';
    return;
  }
  const res = await fetch(`/api/batches/${revBatchId}/result/${docId}`);
  if (!res.ok) return;
  const data = await res.json();
  revCurrentDoc = data;
  revEditedDoc = flattenExtractedDoc(data.corrected_extracted || data.extracted || {});
  revPageIdx = 0;

  const pages = data.pages || (meta ? meta.pages : []) || [];
  revPages = pages;
  $("viewerTitle").textContent = data.filename || docId;
  $("viewerSub").textContent = `${pages.length || 1} page(s)`;
  $("docPageLabel").textContent = `Page 1 / ${pages.length || 1}`;
  $("btnDocPrevPage").disabled = true;
  $("btnDocNextPage").disabled = pages.length <= 1;

  if (pages.length) {
    $("docImage").src = pages[0].page_url;
    $("docImage").classList.remove("hidden");
    $("viewerEmpty").classList.add("hidden");
  }
  applyZoom();

  $("docTitleBadge").textContent = revEditedDoc.document_type || "Document";
  $("docTitleBadge").classList.remove("hidden");
  const st = meta ? meta.status : "extracted";
  $("docStatusBadge").textContent = st;
  $("docStatusBadge").className = `badge ${badgeForStatus(st)}`;

  const latStr = data.latency_ms ? `${(data.latency_ms / 1000).toFixed(2)}s` : "-";
  const tokStr = `${data.input_tokens || 0}/${data.output_tokens || 0} tok`;
  const stg = data.stage_timings_ms || {};
  const stgStr = (stg.preprocess_ms !== undefined || stg.ocr_ms !== undefined)
    ? ` • prep ${(stg.preprocess_ms || 0).toFixed(1)}ms | layout ${(stg.layout_ms || 0).toFixed(1)}ms | ocr ${((stg.ocr_ms || 0) / 1000).toFixed(1)}s`
    : "";
  const gOrigin = data.grouping_origin || (meta && meta.grouping_origin) || "";
  const gLabel = gOrigin === "auto_grouped"
    ? "Auto-Grouped (High Confidence)"
    : gOrigin === "confirmed_suggestion"
      ? "Confirmed Group"
      : gOrigin === "manual_merged"
        ? "Manual Group"
        : (data.consolidated || (meta && meta.consolidated))
          ? "Consolidated Group"
          : "Single / Kept Separate";
  $("docMetaStrip").textContent = `${data.filename || docId} • ${gLabel} • ${data.model_id || "-"} • ${latStr} • ${tokStr}${stgStr}`;

  $("btnCopyJson").disabled = false;
  $("btnAddField").disabled = false;
  $("btnSaveCorrections").disabled = false;
  $("btnMarkReviewed").disabled = false;
  $("btnSendToAccounting").disabled = false;
  $("btnExportDocXlsx").href = `/api/batches/${revBatchId}/result/${docId}/export/xlsx`;
  $("btnExportDocCsv").href = `/api/batches/${revBatchId}/result/${docId}/export/csv`;
  $("btnExportDocJson").href = `/api/batches/${revBatchId}/result/${docId}/export/json`;
  $("btnExportDocXlsx").classList.remove("hidden");
  $("btnExportDocCsv").classList.remove("hidden");
  $("btnExportDocJson").classList.remove("hidden");

  renderReviewContent();
}

function applyZoom() {
  const img = $("docImage");
  if (revFitMode) {
    img.style.width = "auto";
    img.style.height = "auto";
    img.style.maxWidth = "100%";
    img.style.maxHeight = "100%";
    img.style.objectFit = "contain";
    $("zoomLabel").textContent = "Fit";
  } else {
    img.style.maxWidth = "none";
    img.style.maxHeight = "none";
    img.style.height = "auto";
    img.style.width = `${revZoom}%`;
    $("zoomLabel").textContent = `${revZoom}%`;
  }
}

function flattenExtractedDoc(doc) {
  if (!doc || typeof doc !== "object") {
    return { document_title: "", document_type: "", page_titles: {}, fields: [], tables: [], supporting_documents: [], raw_ocr_text: "" };
  }
  const pages = Array.isArray(doc.pages) && doc.pages.length ? doc.pages : [doc];
  const fields = [];
  const tables = [];
  const pageTitles = {};
  const rawChunks = [];

  const SUPPORTING_ROLES = new Set([
    "INWARD_CHECKLIST",
    "DELIVERY_NOTE",
    "PURCHASE_ORDER",
    "OTHER_SUPPORTING_DOCUMENT",
  ]);
  const isConsolidated = Boolean(doc.primary_role || (Array.isArray(doc.supporting_documents) && doc.supporting_documents.length));
  const seenTableKeys = new Set();
  const pushTable = (tbl, fallbackPage, fallbackRole) => {
    if (!tbl || typeof tbl !== "object") return;
    const role = String(tbl.source_role || fallbackRole || "").toUpperCase();
    if (tbl.is_supporting || SUPPORTING_ROLES.has(role)) return;
    const cols = Array.isArray(tbl.columns) ? tbl.columns : Array.isArray(tbl.headers) ? tbl.headers : [];
    const rows = Array.isArray(tbl.rows) ? tbl.rows : [];
    const sp = Number(tbl.source_page || fallbackPage || 1);
    const sig = JSON.stringify([sp, cols, rows]);
    if (seenTableKeys.has(sig)) return;
    seenTableKeys.add(sig);
    tables.push({
      title: tbl.title || tbl.table_name || `Table ${tables.length + 1}`,
      table_name: tbl.table_name || tbl.title || `Table ${tables.length + 1}`,
      columns: cols,
      headers: Array.isArray(tbl.headers) ? tbl.headers : cols,
      rows,
      source_page: sp,
      ...(tbl.source_document_id ? { source_document_id: tbl.source_document_id } : {}),
      ...(role ? { source_role: role } : {}),
    });
  };

  if (isConsolidated && Array.isArray(doc.tables) && doc.tables.length) {
    doc.tables.forEach((tbl) => pushTable(tbl, 1, doc.primary_role));
  }

  pages.forEach((p, idx) => {
    if (!p || typeof p !== "object") return;
    const pno = Number(p.source_page || idx + 1);
    const pageRole = String(p.role || p.page_role || "").toUpperCase();
    pageTitles[pno] = p.document_type || p.document_title || doc.document_title || doc.document_type || "Extracted Document";
    const pRaw = (p.raw_ocr && p.raw_ocr.raw_text) || p.raw_ocr_text || "";
    if (String(pRaw).trim()) {
      rawChunks.push(pages.length > 1 ? `[Page ${pno}]\n${pRaw}` : String(pRaw));
    }

    if (Array.isArray(p.fields) && p.fields.length) {
      for (const f of p.fields) {
        fields.push({
          field_key: f.field_key || f.generated_key || "",
          generated_key: f.generated_key || f.field_key || "",
          original_label: f.original_label || f.label || "",
          raw_value: f.raw_value ?? "",
          normalized_value: f.normalized_value ?? "",
          mapping_status: f.mapping_status || "mapped",
          source_page: Number(f.source_page || pno),
          section: f.section || "General",
          field_type: f.field_type || "text",
          uncertain: Boolean(f.uncertain) || f.mapping_status === "uncertain",
        });
      }
    } else if (Array.isArray(p.sections)) {
      for (const sec of p.sections) {
        const sname = sec.section_name || "General";
        for (const f of sec.fields || []) {
          fields.push({
            field_key: f.field_key || f.generated_key || "",
            generated_key: f.generated_key || f.field_key || "",
            original_label: f.original_label || f.label || "",
            raw_value: f.raw_value ?? "",
            normalized_value: f.normalized_value ?? "",
            mapping_status: f.mapping_status || "mapped",
            source_page: Number(f.source_page || pno),
            section: sname,
            field_type: f.field_type || "text",
            uncertain: Boolean(f.uncertain) || f.mapping_status === "uncertain",
          });
        }
      }
    }

    if (!(isConsolidated && Array.isArray(doc.tables) && doc.tables.length)) {
      (p.tables || []).forEach((tbl) => pushTable(tbl, pno, pageRole));
    }
  });

  return {
    document_title: doc.document_title || doc.document_type || pageTitles[1] || "Extracted Document",
    document_type: doc.document_type || doc.document_title || pageTitles[1] || "Document",
    page_titles: pageTitles,
    fields,
    tables,
    supporting_documents: doc.supporting_documents || [],
    raw_ocr_text: rawChunks.join("\n\n"),
  };
}

function autoSizeTextarea(el) {
  if (!el) return;
  el.style.height = "auto";
  el.style.height = `${Math.max(el.scrollHeight, 22)}px`;
}

function computeFieldStatus(f) {
  const valStr = String(f.raw_value ?? "").trim();
  if (Boolean(f.uncertain) || ["unclear", "[unclear]", "illegible"].includes(valStr.toLowerCase())) return "uncertain";
  if (!valStr) return "blank";
  return "mapped";
}

function _renderTableBlocksHtml(tablesWithIdx) {
  return tablesWithIdx
    .map(({ tbl, tIdx }) => {
      const cols = Array.isArray(tbl.columns) && tbl.columns.length
        ? tbl.columns
        : tbl.rows && tbl.rows.length && typeof tbl.rows[0] === "object" && !Array.isArray(tbl.rows[0])
          ? Object.keys(tbl.rows[0])
          : [];
      tbl.columns = cols;
      const rows = Array.isArray(tbl.rows) ? tbl.rows : [];
      const tTitle = tbl.title || tbl.table_name || `Table ${tIdx + 1}`;

      if (!rows.length) {
        return `
          <div class="ext-section-block">
            <div style="display:flex;justify-content:space-between;align-items:center;margin:4px 0;">
              <span class="ext-section-title" style="margin:0;">${escapeHtml(tTitle)}</span>
              <button type="button" class="btn btn-secondary btn-sm t-add-row" data-tidx="${tIdx}">+ Add row</button>
            </div>
            <table class="kv-table"><tbody><tr class="row-blank"><td class="kv-label-col muted">Empty table</td><td class="kv-val-col">-</td><td class="kv-status-col"><span class="kv-status-btn status-blank">blank</span></td></tr></tbody></table>
          </div>`;
      }

      return rows
        .map((r, rIdx) => {
          const vals = Array.isArray(r) ? r : cols.map((c) => (r && r[c] !== undefined ? r[c] : ""));
          const rowHeading = rows.length > 1 ? `${tTitle} — Row ${rIdx + 1}` : tTitle;
          const kvRowsHtml = cols
            .map((colName, cIdx) => {
              const cellVal = String(vals[cIdx] ?? "");
              const st = computeFieldStatus({ raw_value: cellVal, uncertain: false });
              const rowCls = st === "uncertain" ? "row-uncertain" : st === "blank" ? "row-blank" : "";
              return `
                <tr class="${rowCls}">
                  <td class="kv-label-col"><textarea rows="1" class="kv-inline-input kv-inline-label t-col-input" data-tidx="${tIdx}" data-cidx="${cIdx}">${escapeHtml(colName)}</textarea></td>
                  <td class="kv-val-col"><textarea rows="1" class="kv-inline-input t-cell-input" data-tidx="${tIdx}" data-ridx="${rIdx}" data-cidx="${cIdx}" placeholder="-">${escapeHtml(cellVal)}</textarea></td>
                  <td class="kv-status-col"><span class="kv-status-btn status-${st}">${escapeHtml(st)}</span></td>
                </tr>`;
            })
            .join("");

          const addBtn = rIdx === rows.length - 1 ? `<button type="button" class="btn btn-secondary btn-sm t-add-row" data-tidx="${tIdx}">+ Add row</button>` : "";
          return `
            <div class="ext-section-block">
              <div style="display:flex;justify-content:space-between;align-items:center;margin:4px 0;">
                <span class="ext-section-title" style="margin:0;">${escapeHtml(rowHeading)}</span>
                <div class="btn-group">${addBtn}<button type="button" class="btn btn-secondary btn-sm t-del-row" data-tidx="${tIdx}" data-ridx="${rIdx}">Remove row</button></div>
              </div>
              <table class="kv-table">
                <thead><tr><th class="kv-label-col">Label</th><th class="kv-val-col">Value</th><th class="kv-status-col">Status</th></tr></thead>
                <tbody>${kvRowsHtml}</tbody>
              </table>
            </div>`;
        })
        .join("");
    })
    .join("");
}

function renderReviewContent() {
  if (!revEditedDoc) return;
  const cont = $("extractedContainer");
  if (revView === "raw") {
    cont.innerHTML = `<pre class="code-pre">${escapeHtml(JSON.stringify(revCurrentDoc?.corrected_extracted || revCurrentDoc?.extracted || revEditedDoc, null, 2))}</pre>`;
    return;
  }

  const fields = revEditedDoc.fields || [];
  const tables = revEditedDoc.tables || [];
  const pageTitles = revEditedDoc.page_titles || {};

  if (revView === "table") {
    const allTbls = tables.map((tbl, tIdx) => ({ tbl, tIdx }));
    cont.innerHTML = allTbls.length
      ? `<article class="ext-page-card">${_renderTableBlocksHtml(allTbls)}</article>`
      : '<p class="muted">No tables detected on this document.</p>';
  } else {
    const pageSet = new Set();
    fields.forEach((f) => pageSet.add(Number(f.source_page || 1)));
    tables.forEach((t) => pageSet.add(Number(t.source_page || 1)));
    if (!pageSet.size) pageSet.add(1);
    const pagesSorted = Array.from(pageSet).sort((a, b) => a - b);

    if (!fields.length && !tables.length) {
      cont.innerHTML = '<div class="ext-page-card"><p class="muted" style="margin:0;">No extracted fields or tables found on this document. Use <strong>+ Add Field</strong> to add an entry.</p></div>';
      return;
    }

    let html = pagesSorted
      .map((pno) => {
        const pTitle = pageTitles[pno] || revEditedDoc.document_title || "Extracted Document";
        const pageFields = [];
        fields.forEach((f, idx) => {
          if (Number(f.source_page || 1) === pno) pageFields.push({ f, idx });
        });

        const sections = [];
        const secMap = new Map();
        for (const item of pageFields) {
          const sname = String(item.f.section || "General").trim() || "General";
          if (!secMap.has(sname)) {
            secMap.set(sname, []);
            sections.push({ name: sname, items: secMap.get(sname) });
          }
          secMap.get(sname).push(item);
        }

        const sectionsHtml = sections
          .map((sec) => {
            const rowsHtml = sec.items
              .map(({ f, idx }) => {
                const st = computeFieldStatus(f);
                const rowCls = st === "uncertain" ? "row-uncertain" : st === "blank" ? "row-blank" : "";
                return `
                  <tr class="${rowCls}" data-fidx="${idx}">
                    <td class="kv-label-col"><textarea rows="1" class="kv-inline-input kv-inline-label f-label-input" data-fidx="${idx}">${escapeHtml(f.original_label || f.field_key || "")}</textarea></td>
                    <td class="kv-val-col"><textarea rows="1" class="kv-inline-input f-value-input" data-fidx="${idx}" placeholder="-">${escapeHtml(String(f.raw_value ?? ""))}</textarea></td>
                    <td class="kv-status-col">
                      <label class="kv-status-btn status-${st}" title="Click to toggle uncertain status">
                        <input type="checkbox" class="f-unclear-chk" data-fidx="${idx}" ${st === "uncertain" ? "checked" : ""} style="width:auto;margin:0;" />
                        <span>${escapeHtml(st)}</span>
                      </label>
                    </td>
                  </tr>`;
              })
              .join("");
            return `
              <div class="ext-section-block">
                <div class="ext-section-title">${escapeHtml(sec.name)}</div>
                <table class="kv-table">
                  <thead><tr><th class="kv-label-col">Label</th><th class="kv-val-col">Value</th><th class="kv-status-col">Status</th></tr></thead>
                  <tbody>${rowsHtml}</tbody>
                </table>
              </div>`;
          })
          .join("");

        const pageTables = [];
        tables.forEach((tbl, tIdx) => {
          if (Number(tbl.source_page || 1) === pno) pageTables.push({ tbl, tIdx });
        });

        return `
          <article class="ext-page-card">
            <div class="ext-page-header"><h3>Page ${pno} &mdash; ${escapeHtml(pTitle)}</h3></div>
            ${sectionsHtml}
            ${_renderTableBlocksHtml(pageTables)}
          </article>`;
      })
      .join("");

    if (Array.isArray(revEditedDoc.supporting_documents) && revEditedDoc.supporting_documents.length) {
      html += `<div class="ext-page-card"><div class="ext-page-header"><h3>Supporting Documents (${revEditedDoc.supporting_documents.length})</h3></div>` +
        revEditedDoc.supporting_documents.map((s) => `<div class="hint">Page ${s.source_page}: <strong>${escapeHtml(s.role)}</strong> (${escapeHtml(s.document_type)})</div>`).join("") +
        `</div>`;
    }
    const srcDocs = Array.isArray(revCurrentDoc?.source_documents) ? revCurrentDoc.source_documents : [];
    const mergedFrom = Array.isArray(revCurrentDoc?.merged_from) ? revCurrentDoc.merged_from : [];
    const splitFrom = revCurrentDoc?.split_from || "";
    if (srcDocs.length || mergedFrom.length || splitFrom) {
      const docId = revCurrentDoc.file_id || revCurrentDoc.voucher_id || "";
      const auditUrl = revBatchId && docId
        ? `/api/batches/${encodeURIComponent(revBatchId)}/result/${encodeURIComponent(docId)}/audit`
        : "";
      const srcRows = srcDocs.length
        ? srcDocs.map((sd) => `<div class="hint">${escapeHtml(sd.filename || sd.file_id)} (${escapeHtml(sd.role || "DOCUMENT")}, ID: ${escapeHtml(sd.file_id || sd.voucher_id || "-")}, status: ${escapeHtml(sd.status || "archived")})</div>`).join("")
        : (mergedFrom.length ? `<div class="hint">Consolidated from: ${mergedFrom.map(escapeHtml).join(", ")}</div>` : "");
      const splitRow = splitFrom ? `<div class="hint">Split from: ${escapeHtml(splitFrom)}</div>` : "";
      const auditLink = auditUrl ? `<div class="hint" style="margin-top:6px;"><a href="${auditUrl}" target="_blank" rel="noopener">View Audit &amp; Original Record History (JSON)</a></div>` : "";
      html += `<div class="ext-page-card"><div class="ext-page-header"><h3>Original Record &amp; Grouping History</h3></div>${srcRows}${splitRow}${auditLink}</div>`;
    }
    cont.innerHTML = html;
  }

  cont.querySelectorAll("textarea.kv-inline-input").forEach(autoSizeTextarea);
  cont.querySelectorAll(".f-label-input").forEach((inp) => {
    inp.oninput = () => {
      autoSizeTextarea(inp);
      revEditedDoc.fields[Number(inp.dataset.fidx)].original_label = inp.value;
    };
  });
  cont.querySelectorAll(".f-value-input").forEach((inp) => {
    inp.oninput = () => {
      autoSizeTextarea(inp);
      const idx = Number(inp.dataset.fidx);
      revEditedDoc.fields[idx].raw_value = inp.value;
      revEditedDoc.fields[idx].normalized_value = inp.value;
      if (inp.value.trim() && !["unclear", "[unclear]", "illegible"].includes(inp.value.trim().toLowerCase())) {
        revEditedDoc.fields[idx].uncertain = false;
      }
    };
    inp.onchange = () => renderReviewContent();
  });
  cont.querySelectorAll(".f-unclear-chk").forEach((chk) => {
    chk.onchange = () => {
      const idx = Number(chk.dataset.fidx);
      revEditedDoc.fields[idx].uncertain = chk.checked;
      if (chk.checked && !String(revEditedDoc.fields[idx].raw_value || "").trim()) {
        revEditedDoc.fields[idx].raw_value = "unclear";
      }
      renderReviewContent();
    };
  });
  cont.querySelectorAll(".t-col-input").forEach((inp) => {
    inp.oninput = () => {
      autoSizeTextarea(inp);
      const tIdx = Number(inp.dataset.tidx);
      const cIdx = Number(inp.dataset.cidx);
      const oldCol = revEditedDoc.tables[tIdx].columns[cIdx];
      const newCol = inp.value;
      revEditedDoc.tables[tIdx].columns[cIdx] = newCol;
      for (const r of revEditedDoc.tables[tIdx].rows || []) {
        if (r && !Array.isArray(r) && oldCol in r && newCol !== oldCol) {
          r[newCol] = r[oldCol];
          delete r[oldCol];
        }
      }
    };
  });
  cont.querySelectorAll(".t-cell-input").forEach((inp) => {
    inp.oninput = () => {
      autoSizeTextarea(inp);
      const tbl = revEditedDoc.tables[Number(inp.dataset.tidx)];
      const row = tbl.rows[Number(inp.dataset.ridx)];
      if (Array.isArray(row)) row[Number(inp.dataset.cidx)] = inp.value;
      else if (row && typeof row === "object") row[tbl.columns[Number(inp.dataset.cidx)]] = inp.value;
    };
    inp.onchange = () => renderReviewContent();
  });
  cont.querySelectorAll(".t-add-row").forEach((btn) => {
    btn.onclick = () => {
      const tbl = revEditedDoc.tables[Number(btn.dataset.tidx)];
      tbl.rows = tbl.rows || [];
      tbl.rows.push((tbl.columns || []).map(() => ""));
      renderReviewContent();
    };
  });
  cont.querySelectorAll(".t-del-row").forEach((btn) => {
    btn.onclick = () => {
      const tbl = revEditedDoc.tables[Number(btn.dataset.tidx)];
      tbl.rows.splice(Number(btn.dataset.ridx), 1);
      renderReviewContent();
    };
  });
}

async function saveReviewCorrections(markReviewed = false) {
  if (!revBatchId || !revCurrentDoc) return;
  showReviewFeedback("");
  showGlobalAlert("");
  const docId = revCurrentDoc.file_id || revCurrentDoc.voucher_id;
  const endpoint = `/api/batches/${encodeURIComponent(revBatchId)}/result/${encodeURIComponent(docId)}/correct`;
  const body = {
    corrected_extracted: revEditedDoc,
    reason: $("fReviewNote").value.trim(),
    mark_reviewed: Boolean(markReviewed),
  };

  $("btnSaveCorrections").disabled = true;
  $("btnMarkReviewed").disabled = true;
  try {
    const res = await fetch(endpoint, {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify(body),
    });
    const data = await res.json().catch(() => ({}));
    if (!res.ok) {
      const msg = data.detail || `Failed to save corrections (HTTP ${res.status}).`;
      showReviewFeedback(msg, true);
      showGlobalAlert(msg);
      return;
    }
    const okMsg = markReviewed
      ? "Document marked as reviewed and corrections saved (original OCR preserved)."
      : "Changes saved (original OCR preserved).";
    await loadReviewBatchDocs(revBatchId, docId);
    showReviewFeedback(okMsg, false);
  } catch (err) {
    const msg = `Failed to save corrections: ${err.message || err}`;
    showReviewFeedback(msg, true);
    showGlobalAlert(msg);
  } finally {
    $("btnSaveCorrections").disabled = false;
    $("btnMarkReviewed").disabled = false;
  }
}

// ==================== SCREEN 4: ACCOUNTING PREPARATION ====================
function _resetAccOverrides() {
  $("accVoucherType").dataset.userSet = "";
  $("accParty").dataset.userSet = "";
  if ($("accCounterSelect")) {
    $("accCounterSelect").dataset.userSet = "";
    $("accCounterSelect").value = "";
  }
}

let pendingAccTxId = null;

async function loadAccountingTransactions(preferredBatchId = null) {
  _resetAccOverrides();
  _resetAccountingUi();
  if (preferredBatchId !== null) accBatchId = preferredBatchId;
  const qs = accBatchId ? `?batch_id=${encodeURIComponent(accBatchId)}` : "";
  const sel = $("accTxSelect");
  const batchSel = $("accBatchSelect");
  if (sel) sel.innerHTML = '<option value="">Loading transactions...</option>';
  try {
    const res = await fetch(`/api/accounting/transactions${qs}`);
    if (!res.ok) {
      const err = await res.json().catch(() => ({ detail: `HTTP ${res.status}` }));
      showGlobalAlert(err.detail || "Failed to load accounting transactions.");
      if (sel) sel.innerHTML = '<option value="">Error loading transactions</option>';
      return;
    }
    const data = await res.json();
    const batches = data.available_batches || [];
    if (!batches.length) {
      accBatchId = "";
      pendingAccTxId = null;
    } else if (!accBatchId || !batches.some((b) => b.batch_id === accBatchId)) {
      accBatchId = data.batch_id || batches[0].batch_id;
    } else if (data.batch_id) {
      accBatchId = data.batch_id;
    }
    if (batchSel) {
      batchSel.innerHTML = batches.length
        ? batches
            .map(
              (b) =>
                `<option value="${escapeHtml(b.batch_id)}"${b.batch_id === accBatchId ? " selected" : ""}>${escapeHtml(b.batch_id)} (${escapeHtml(b.status || "")})</option>`
            )
            .join("")
        : '<option value="">No batches</option>';
    }
    const txs = (data.transactions || []).filter((t) => !accBatchId || t.batch_id === accBatchId);
    sel.innerHTML = txs.length
      ? txs.map((t) => `<option value="${escapeHtml(t.batch_id)}||${escapeHtml(t.file_id)}">${escapeHtml(t.filename)} (${escapeHtml(t.review_status)})</option>`).join("")
      : '<option value="">No transactions in selected batch</option>';
    if (pendingAccTxId && Array.from(sel.options).some((o) => o.value === pendingAccTxId)) {
      sel.value = pendingAccTxId;
    }
    pendingAccTxId = null;
    if (txs.length) {
      await prepareSelectedAccounting();
    } else {
      _resetAccountingUi();
    }
  } catch (err) {
    showGlobalAlert(`Failed to load accounting transactions: ${err.message || err}`);
    if (sel) sel.innerHTML = '<option value="">Error loading transactions</option>';
  }
}

function _isValidYyyyMmDd(s) {
  const clean = String(s || "").trim();
  if (!/^\d{8}$/.test(clean)) return false;
  const y = Number(clean.slice(0, 4));
  const m = Number(clean.slice(4, 6));
  const d = Number(clean.slice(6, 8));
  const dt = new Date(Date.UTC(y, m - 1, d));
  return dt.getUTCFullYear() === y && dt.getUTCMonth() === m - 1 && dt.getUTCDate() === d;
}

function validateAccUiState() {
  if (!accPreparedData) {
    $("btnAccConfirm").disabled = true;
    return false;
  }
  const acc = accPreparedData.accounting || {};
  const rows = accPreparedData.ledger_rows || [];
  const dr = rows.reduce((s, r) => s + Number(r.debit || 0), 0);
  const cr = rows.reduce((s, r) => s + Number(r.credit || 0), 0);
  const bal = !accPreparedData.arithmetic_blocked && dr > 0 && Math.abs(dr - cr) <= 0.01;

  const blocking = [...(acc.validation_errors || [])];
  if (!accPreparedData.has_tally_snapshot) {
    blocking.push("Tally master snapshot is not synchronized. Sync masters in Settings.");
  }
  const vtype = $("accVoucherType").value;
  if (!vtype || vtype === "Unknown") {
    blocking.push("Voucher Type is Unknown or unsupported. Select a valid voucher type.");
  }
  const vdate = $("accDate").value.trim();
  if (!_isValidYyyyMmDd(vdate)) {
    blocking.push("Missing or invalid Voucher Date (valid YYYYMMDD required).");
  }
  if (!$("accParty").value.trim()) {
    blocking.push("Party Ledger is required and cannot be blank.");
  }
  if (accPreparedData.arithmetic_blocked && !blocking.some((e) => e.toLowerCase().includes("arithmetic"))) {
    blocking.push("Arithmetic mismatch detected; reconcile amounts before confirming.");
  }
  rows.forEach((r) => {
    const m = r.mapping || {};
    const st = m.match_status || "UNMATCHED";
    if (st !== "MATCHED") {
      blocking.push(`Unresolved ledger '${r.ledger || m.extracted_name || "Unknown"}' (${st}): ${m.reason || "approve or select a compatible ledger."}`);
    }
  });
  if (accPreparedData.date_conflict_requires_decision && !accPreparedData.governing_date_confirmed) {
    blocking.push("Conflicting dates detected; confirm the governing accounting date in Transaction Details before XML preview or confirmation.");
  }
  if (accPreparedData.has_tally_snapshot && !accPreparedData.arithmetic_blocked && !bal) {
    blocking.push(`Debit (${dr.toFixed(2)}) and Credit (${cr.toFixed(2)}) totals must balance.`);
  }

  const uniqueBlocking = Array.from(new Set(blocking));
  const dateConflictPending = Boolean(accPreparedData.date_conflict_requires_decision && !accPreparedData.governing_date_confirmed);
  const rawWarns = acc.validation_warnings || acc.warnings || [];
  const warns = rawWarns.filter((w) => !(dateConflictPending && String(w).toLowerCase().includes("conflicting dates detected")));
  const unres = accPreparedData.unresolved_warnings || [];
  const infoNotes = [];
  if (accPreparedData.is_consolidated) {
    const supps = (accPreparedData.supporting_documents_summary || [])
      .map((s) => `${s.document_type || s.role} (p${s.source_page || "?"})`)
      .join(", ");
    infoNotes.push(`Consolidated: ${accPreparedData.primary_role}${supps ? ` + ${supps}` : ""}.`);
  }

  const warnHtml = [
    ...uniqueBlocking.map((e) => `<div class="alert alert-error">${escapeHtml(e)}</div>`),
    ...unres.map((u) => `<div class="alert alert-info">${escapeHtml(u)}</div>`),
    ...warns.map((w) => `<div class="alert alert-info">${escapeHtml(w)}</div>`),
    ...infoNotes.map((n) => `<div class="hint" style="padding:2px 4px;">${escapeHtml(n)}</div>`),
  ];
  $("accWarnings").innerHTML = warnHtml.join("");
  $("btnAccConfirm").disabled = uniqueBlocking.length > 0;
  return uniqueBlocking.length === 0;
}

function _isBoilerplateNarration(text) {
  const low = String(text || "").trim().toLowerCase();
  if (!low) return false;
  return [
    "computer generated",
    "computer genarated",
    "seal & sign",
    "seal and sign",
    "signature not required",
    "sign not required",
    "no signature required",
    "subject to",
    "jurisdiction",
    "goods once sold",
    "e. & o.e",
    "e.&o.e",
    "e&oe",
    "see overleaf",
    "to be continued",
    "received on ",
    "material received",
    "checked by ",
  ].some((m) => low.includes(m));
}

function _extractDocNarration(data) {
  if (!data) return "";
  if (data.extracted_narration && String(data.extracted_narration).trim() && !_isBoilerplateNarration(data.extracted_narration)) {
    return String(data.extracted_narration).trim();
  }
  const acc = data.accounting || {};
  if (acc.narration && String(acc.narration).trim() && !_isBoilerplateNarration(acc.narration)) return String(acc.narration).trim();
  if (acc.notes && String(acc.notes).trim() && !_isBoilerplateNarration(acc.notes)) return String(acc.notes).trim();
  return "";
}

function resolveInitialAccNarration(txKey, data, voucherType, partyName) {
  if (txKey && Object.prototype.hasOwnProperty.call(accUserNarrations, txKey)) {
    return accUserNarrations[txKey];
  }
  const savedNarr = data && data.saved_overrides && data.saved_overrides.narration;
  if (savedNarr && String(savedNarr).trim()) {
    return String(savedNarr).trim();
  }
  if (data && data.proposed_narration && String(data.proposed_narration).trim() && !_isBoilerplateNarration(data.proposed_narration)) {
    return String(data.proposed_narration).trim();
  }
  const extNarr = _extractDocNarration(data);
  if (extNarr) return extNarr;
  const acc = (data && data.accounting) || {};
  const invRef = acc.voucher_number || acc.reference_number || acc.invoice_number || "";
  const firstDesc = ((acc.line_items || [])[0] || {}).description || "";
  const parts = [voucherType || "", partyName || ""].filter(Boolean);
  if (invRef) parts.push(`Ref: ${invRef}`);
  if (firstDesc) parts.push(String(firstDesc).slice(0, 60));
  return parts.join(" | ");
}

async function prepareSelectedAccounting() {
  const val = $("accTxSelect").value;
  if (!val || !val.includes("||")) return;
  const [bid, fid] = val.split("||");
  const txKey = `${bid}||${fid}`;
  const counterEl = $("accCounterSelect");
  showGlobalAlert("");
  const res = await fetch("/api/accounting/prepare", {
    method: "POST",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify({
      batch_id: bid,
      file_id: fid,
      voucher_type_override: $("accVoucherType").dataset.userSet ? $("accVoucherType").value : null,
      party_ledger_override: $("accParty").dataset.userSet ? $("accParty").value : null,
      counter_ledger_override: counterEl && counterEl.dataset.userSet ? counterEl.value : null,
      item_ledger_overrides: (accPreparedData && accPreparedData._pendingItemOverrides) || null,
      narration_override: $("accNarration") && $("accNarration").dataset.userSet ? $("accNarration").value.trim() : null,
    }),
  });
  if (!res.ok) {
    const err = await res.json().catch(() => ({}));
    const msg = err.detail || `Accounting preparation blocked (HTTP ${res.status}).`;
    _resetAccOverrides();
    _resetAccountingUi();
    $("accTxId").value = `${bid} / ${fid}`;
    $("accWarnings").innerHTML = `<div class="alert alert-error">${escapeHtml(msg)}</div>`;
    $("accLedgerBody").innerHTML = `<tr><td colspan="5" class="muted">${escapeHtml(msg)}</td></tr>`;
    $("accTotalsLabel").textContent = "Dr: 0.00 | Cr: 0.00";
    $("accBalanceBadge").textContent = "Blocked";
    $("accBalanceBadge").className = "badge badge-danger";
    $("btnAccConfirm").disabled = true;
    return;
  }
  accPreparedData = await res.json();

  $("accCompanyBadge").textContent = accPreparedData.has_tally_snapshot
    ? `Tally Master: ${accPreparedData.tally_company}`
    : "Tally Master: Not Synced (Go to Settings)";
  const ov = accPreparedData.saved_overrides || {};
  $("accTxId").value = `${bid} / ${fid}`;

  // Populate Voucher Type dropdown dynamically from synced Tally company active voucher types
  const vtypeSel = $("accVoucherType");
  const availVtypes = Array.isArray(accPreparedData.available_voucher_types) && accPreparedData.available_voucher_types.length
    ? accPreparedData.available_voucher_types
    : ["Purchase", "Sales", "Payment", "Receipt", "Contra", "Journal", "Debit Note", "Credit Note"];
  const proposedVtype = accPreparedData.proposed_voucher_type || "Unknown";
  vtypeSel.innerHTML = availVtypes.map((vt) => `<option value="${escapeHtml(vt)}">${escapeHtml(vt)}</option>`).join("") +
    '<option value="Unknown">Unknown (Select Type)</option>';
  vtypeSel.value = availVtypes.includes(proposedVtype) ? proposedVtype : "Unknown";
  vtypeSel.dataset.userSet = ov.voucher_type ? "1" : "";

  // Update dynamic field labels and capabilities from synced Tally company
  const caps = accPreparedData.tally_capabilities || {};
  const dynFields = caps.dynamic_fields || [];
  const labelFor = (k, def) => (dynFields.find((f) => f.key === k) || {}).label || def;
  if ($("accDateLabel")) $("accDateLabel").textContent = labelFor("voucher_date", "Voucher Date (YYYYMMDD)");
  if ($("accPartyLabel")) $("accPartyLabel").textContent = labelFor("party_ledger", "Party Ledger");
  if ($("accCounterLabel")) $("accCounterLabel").textContent = labelFor("counter_ledger", "Counter / Settlement Ledger");
  if ($("accRefLabel")) $("accRefLabel").textContent = labelFor("reference", "Invoice / Reference No");

  if ($("accCapabilitiesBar")) {
    const gstInfo = accPreparedData.gst_validation || {};
    const invTxt = caps.has_inventory ? `Inventory (${caps.stock_items_count || 0} items, ${caps.units_count || 0} units)` : "Accounting-Only";
    const gstTxt = gstInfo.supply_type && gstInfo.supply_type !== "undetermined"
      ? `GST: ${gstInfo.supply_type} (${gstInfo.company_state_code} -> ${gstInfo.party_state_code})`
      : `GST: ${caps.gst_enabled ? "Enabled" : "N/A"}`;
    const vtypeCountTxt = `${availVtypes.length} active voucher types`;
    $("accCapabilitiesBar").innerHTML = `${escapeHtml(invTxt)} &bull; ${escapeHtml(gstTxt)} &bull; ${escapeHtml(vtypeCountTxt)}`;
  }

  $("accDate").value = accPreparedData.proposed_date || "";
  $("accParty").value = accPreparedData.proposed_party || "";
  $("accParty").dataset.userSet = ov.party_ledger ? "1" : "";
  if ($("accPartySelect")) {
    const partyOpts = (accPreparedData.compatible_ledgers_by_role || {}).party || [];
    const curParty = $("accParty").value.trim();
    $("accPartySelect").innerHTML =
      `<option value="__custom__">${curParty && !partyOpts.includes(curParty) ? escapeHtml(curParty) : "Enter / Custom Ledger"}</option>` +
      partyOpts.map((l) => `<option value="${escapeHtml(l)}">${escapeHtml(l)}</option>`).join("");
    $("accPartySelect").value = partyOpts.includes(curParty) ? curParty : "__custom__";
  }
  $("accRef").value = (accPreparedData.accounting && (accPreparedData.accounting.voucher_number || accPreparedData.accounting.reference_number || accPreparedData.accounting.invoice_number)) || "";
  $("accNarration").dataset.txKey = txKey;
  $("accNarration").dataset.userSet = ov.narration ? "1" : "";
  $("accNarration").value = resolveInitialAccNarration(
    txKey,
    accPreparedData,
    $("accVoucherType").value,
    $("accParty").value
  );
  if ($("accXmlPreviewPre")) {
    $("accXmlPreviewPre").classList.add("hidden");
    $("accXmlPreviewPre").textContent = "";
  }

  $("tallyLedgerOptions").innerHTML = (accPreparedData.available_ledgers || [])
    .map((l) => `<option value="${escapeHtml(l)}"></option>`)
    .join("");

  if (counterEl) {
    const cOpts = accPreparedData.compatible_counter_ledgers || [];
    counterEl.innerHTML = '<option value="">Auto-detect compatible ledger</option>' +
      cOpts.map((l) => `<option value="${escapeHtml(l)}">${escapeHtml(l)}</option>`).join("");
    if (counterEl.dataset.userSet && cOpts.includes(counterEl.value)) {
      // keep user choice
    } else if (accPreparedData.selected_counter_ledger && cOpts.includes(accPreparedData.selected_counter_ledger)) {
      counterEl.value = accPreparedData.selected_counter_ledger;
    } else {
      counterEl.value = "";
    }
  }

  if ($("accCompanyContext")) {
    const acc = accPreparedData.accounting || {};
    const sellerTxt = acc.seller_name ? `${acc.seller_name}${acc.seller_gstin ? ` (${acc.seller_gstin})` : ""}` : "-";
    const buyerTxt = acc.buyer_name ? `${acc.buyer_name}${acc.buyer_gstin ? ` (${acc.buyer_gstin})` : ""}` : "";
    $("accCompanyContext").innerHTML =
      `<span><strong>Batch:</strong> ${escapeHtml(accPreparedData.batch_id)}</span>` +
      `<span><strong>Tally:</strong> ${escapeHtml(accPreparedData.tally_company || "Not synced")}${accPreparedData.tally_company_gstin ? ` (<code>${escapeHtml(accPreparedData.tally_company_gstin)}</code>)` : ""}</span>` +
      `<span><strong>Seller:</strong> ${escapeHtml(sellerTxt)}</span>` +
      (buyerTxt ? `<span><strong>Buyer:</strong> ${escapeHtml(buyerTxt)}</span>` : "");
  }

  renderAccDateDecision();
  renderAccLedgerTable();
  renderAccMissingMasters();
  renderAccStockItems();
}

function renderAccDateDecision() {
  const card = $("accDateDecisionCard");
  const body = $("accDateCandidatesBody");
  const badge = $("accDateDecisionBadge");
  const summary = $("accDateDecisionSummary");
  const note = $("accDateDecisionNote");
  const btn = $("btnAccConfirmDate");
  if (!card || !body || !accPreparedData) return;

  const candidates = accPreparedData.date_candidates || [];
  const needsDecision = Boolean(accPreparedData.date_conflict_requires_decision);
  const isConfirmed = Boolean(accPreparedData.governing_date_confirmed);
  const decision = accPreparedData.date_decision || null;
  if (!needsDecision && candidates.length <= 1) {
    card.classList.add("hidden");
    body.innerHTML = "";
    return;
  }

  card.classList.remove("hidden");
  const roleLabelMap = {
    invoice_date: "Invoice Date",
    purchase_entry_date: "Purchase Entry Date",
    inward_checking_date: "Inward / Checking Date",
    other_date: "Other Date",
  };
  const proposedIso = accPreparedData.proposed_governing_date
    ? `${accPreparedData.proposed_governing_date.slice(0, 4)}-${accPreparedData.proposed_governing_date.slice(4, 6)}-${accPreparedData.proposed_governing_date.slice(6, 8)}`
    : "-";

  if (badge) {
    badge.textContent = isConfirmed ? "Confirmed" : "Pending Decision";
    badge.className = `badge ${isConfirmed ? "badge-success" : "badge-warn"}`;
  }
  if (summary) {
    summary.textContent = isConfirmed && decision
      ? `Confirmed governing date: ${decision.confirmed_date} (proposed: ${proposedIso}). Original extracted dates are preserved.`
      : `Multiple dates detected. Proposed governing date: ${proposedIso}. Select and confirm the governing accounting date.`;
  }
  if (note) {
    note.textContent = isConfirmed && decision && decision.confirmed_at
      ? `Confirmed by ${decision.confirmed_by || "accountant"}`
      : "Original extracted dates remain preserved in source evidence.";
  }

  const selectedDate = (decision && decision.confirmed_date) || proposedIso;
  // Group identical extracted dates cleanly onto one radio row so duplicates don't clutter the picker
  const groupedByDate = [];
  const groupIdx = {};
  candidates.forEach((dc) => {
    const dKey = dc.date || "-";
    const roleTxt = roleLabelMap[dc.semantic_role] || dc.semantic_role || "Date";
    const srcTxt = dc.source_document || (dc.source_role === "primary" ? "Primary Invoice" : "Supporting Document");
    if (groupIdx[dKey] === undefined) {
      groupIdx[dKey] = groupedByDate.length;
      groupedByDate.push({ date: dKey, primaryRole: dc.semantic_role || "", roles: [roleTxt], sources: [srcTxt] });
    } else {
      const grp = groupedByDate[groupIdx[dKey]];
      if (!grp.roles.includes(roleTxt)) grp.roles.push(roleTxt);
      if (!grp.sources.includes(srcTxt)) grp.sources.push(srcTxt);
    }
  });

  body.innerHTML = groupedByDate
    .map((grp, idx) => {
      const checked = grp.date === selectedDate || (idx === 0 && !groupedByDate.some((g) => g.date === selectedDate)) ? "checked" : "";
      return `<tr>
        <td><input type="radio" name="accDateChoice" value="${escapeHtml(grp.date)}" data-role="${escapeHtml(grp.primaryRole)}" ${checked} /></td>
        <td><code>${escapeHtml(grp.date)}</code></td>
        <td><strong>${escapeHtml(grp.roles.join(", "))}</strong></td>
        <td class="hint" style="margin:0;">${escapeHtml(grp.sources.join(" • "))}</td>
      </tr>`;
    })
    .join("");

  if (btn) {
    btn.onclick = async () => {
      const picked = card.querySelector('input[name="accDateChoice"]:checked');
      if (!picked || !accPreparedData) return;
      const pickedIso = picked.value;
      const pickedRole = picked.dataset.role || "";
      const counterEl = $("accCounterSelect");
      const res = await fetch("/api/accounting/prepare", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({
          batch_id: accPreparedData.batch_id,
          file_id: accPreparedData.file_id,
          voucher_type_override: $("accVoucherType").dataset.userSet ? $("accVoucherType").value : null,
          party_ledger_override: $("accParty").dataset.userSet ? $("accParty").value : null,
          counter_ledger_override: counterEl && counterEl.dataset.userSet ? counterEl.value : null,
          confirmed_governing_date: pickedIso,
          date_decision_role: pickedRole,
        }),
      });
      if (!res.ok) {
        const err = await res.json().catch(() => ({}));
        showGlobalAlert(err.detail || "Failed to confirm governing date.");
        return;
      }
      showGlobalAlert("");
      await prepareSelectedAccounting();
    };
  }
}

function renderAccMissingMasters() {
  const card = $("accMissingMastersCard");
  const body = $("accMissingMastersBody");
  if (!card || !body || !accPreparedData) return;
  const missing = accPreparedData.proposed_missing_masters || [];
  if (!missing.length) {
    card.classList.add("hidden");
    body.innerHTML = "";
    return;
  }
  card.classList.remove("hidden");
  body.innerHTML = missing
    .map((pm, idx) => {
      const grpOpts = (pm.compatible_parent_groups || [])
        .map((g) => `<option value="${escapeHtml(g)}"${g === pm.recommended_parent_group ? " selected" : ""}>${escapeHtml(g)}</option>`)
        .join("");
      return `<div class="voucher-row" style="flex-direction:column;align-items:stretch;gap:8px;padding:10px;border:1px solid var(--border);border-radius:8px;">
        <div style="display:flex;justify-content:space-between;align-items:center;gap:8px;">
          <strong>Proposed Master (${escapeHtml(pm.role || "party")})</strong>
          <span class="badge badge-warn">PROPOSED — NOT IN TALLY</span>
        </div>
        <div class="form-grid">
          <div class="field"><label>Proposed Ledger Name</label><input type="text" class="pm-name-inp" data-idx="${idx}" value="${escapeHtml(pm.ledger_name || "")}" /></div>
          <div class="field"><label>Parent Group (Compatible)</label><select class="pm-group-sel" data-idx="${idx}">${grpOpts}</select></div>
          <div class="field"><label>GSTIN</label><input type="text" class="pm-gstin-inp" data-idx="${idx}" value="${escapeHtml(pm.gstin || "")}" maxlength="15" /></div>
          <div class="field"><label>State</label><input type="text" class="pm-state-inp" data-idx="${idx}" value="${escapeHtml(pm.state || "")}" /></div>
        </div>
        ${pm.parent_group_reason ? `<div class="hint">${escapeHtml(pm.parent_group_reason)}</div>` : ""}
        <div style="display:flex;justify-content:flex-end;gap:8px;">
          <button type="button" class="btn btn-primary btn-sm pm-create-btn" data-idx="${idx}">Create Ledger in Tally</button>
        </div>
      </div>`;
    })
    .join("");

  body.querySelectorAll(".pm-create-btn").forEach((btn) => {
    btn.onclick = async () => {
      const idx = parseInt(btn.dataset.idx, 10);
      const pm = missing[idx];
      const ledgerName = (body.querySelector(`.pm-name-inp[data-idx="${idx}"]`)?.value || "").trim();
      const parentGroup = (body.querySelector(`.pm-group-sel[data-idx="${idx}"]`)?.value || "").trim();
      const gstin = (body.querySelector(`.pm-gstin-inp[data-idx="${idx}"]`)?.value || "").trim().toUpperCase();
      const state = (body.querySelector(`.pm-state-inp[data-idx="${idx}"]`)?.value || "").trim();
      if (!ledgerName || !parentGroup) {
        showGlobalAlert("Ledger name and compatible parent group are required.");
        return;
      }
      const ok = window.confirm(
        `Create new ledger in Tally company "${accPreparedData.tally_company || ""}"?\n\n` +
        `• Ledger Name: ${ledgerName}\n` +
        `• Parent Group: ${parentGroup}\n` +
        (gstin ? `• GSTIN: ${gstin}\n` : "") +
        `\nThis will create the master in Tally and re-sync masters.`
      );
      if (!ok) return;

      btn.disabled = true;
      showGlobalAlert("");
      try {
        const res = await fetch("/api/tally/create-ledger", {
          method: "POST",
          headers: { "Content-Type": "application/json" },
          body: JSON.stringify({
            ledger_name: ledgerName,
            parent_group: parentGroup,
            voucher_type: $("accVoucherType").value || pm.voucher_type || "Purchase",
            role: pm.role || "party",
            gstin,
            state,
            is_billwise_on: Boolean(pm.is_billwise_on),
            approved_by_user: true,
          }),
        });
        const d = await res.json().catch(() => ({}));
        if (!res.ok || !d.verified_in_snapshot) {
          showGlobalAlert(d.detail || d.error || "Tally ledger creation failed.");
          btn.disabled = false;
          return;
        }
        if (pm.role === "party") {
          $("accParty").value = d.ledger_name;
          $("accParty").dataset.userSet = "1";
        }
        await prepareSelectedAccounting();
      } catch (err) {
        showGlobalAlert(`Tally ledger creation failed: ${err.message || err}`);
        btn.disabled = false;
      }
    };
  });
}

function renderAccStockItems() {
  const sec = $("accStockSection");
  const body = $("accStockBody");
  const badge = $("accStockModeBadge");
  if (!sec || !body || !accPreparedData) return;
  const rows = accPreparedData.stock_item_rows || [];
  const caps = accPreparedData.tally_capabilities || {};
  if (!rows.length) {
    sec.classList.add("hidden");
    body.innerHTML = "";
    return;
  }
  sec.classList.remove("hidden");
  if (badge) {
    badge.textContent = caps.has_inventory ? `Inventory (${caps.stock_items_count || 0} items)` : "Accounting-Only (0 Stock Items)";
  }
  const counterOpts = accPreparedData.compatible_counter_ledgers || [];
  const stockOpts = accPreparedData.available_stock_items || [];
  const savedItemOv = (accPreparedData.saved_overrides && accPreparedData.saved_overrides.item_ledgers) || {};
  const savedStockOv = accPreparedData._stockItemOverrides || {};
  body.innerHTML = rows
    .map((r) => {
      const sm = r.stock_item_mapping || {};
      const um = r.unit_mapping || {};
      const st = sm.match_status || "UNMATCHED";
      const qTxt = `${r.quantity ?? "-"} ${um.matched_unit || r.unit || ""}`.trim();
      const amtTxt = `${r.rate ?? "-"} / ${r.amount !== undefined && r.amount !== null ? Number(r.amount).toFixed(2) : "-"}`;
      const expType = r.expenditure_type || "OPEX";
      const expCls = expType === "CAPEX" ? "badge-warn" : "badge-info";
      const isService = r.item_nature === "SERVICE";
      const curItemLedg = savedItemOv[String(r.line_no)] || r.assigned_ledger || "";
      const curStockItem = isService ? "" : (savedStockOv[String(r.line_no)] ?? (sm.matched_stock_item || ""));
      const ledgSelectHtml = counterOpts.length
        ? `<select class="acc-item-ledger-sel" data-lineno="${r.line_no}" style="width:100%;max-width:165px;font-size:12px;margin-top:4px;">
            <option value="">-- Select Ledger --</option>
            ${counterOpts.map((l) => `<option value="${escapeHtml(l)}" ${l === curItemLedg ? "selected" : ""}>${escapeHtml(l)}</option>`).join("")}
          </select>`
        : `<span class="muted">${escapeHtml(curItemLedg || "-")}</span>`;
      const stockSelectHtml = isService
        ? `<span class="muted" style="font-size:12px;">Service &mdash; Account Ledger Only</span>`
        : `<select class="acc-stock-item-sel" data-lineno="${r.line_no}" style="min-width:120px;width:100%;max-width:185px;font-size:12px;flex:1;">
          <option value="">-- Accounting Only --</option>
          ${stockOpts.map((s) => `<option value="${escapeHtml(s)}" ${s === curStockItem ? "selected" : ""}>${escapeHtml(s)}</option>`).join("")}
        </select>`;
      const createBtnHtml = !isService && !curStockItem && r.description
        ? `<button type="button" class="btn btn-secondary btn-sm acc-create-stock-btn" data-lineno="${r.line_no}" data-name="${escapeHtml(String(r.description).split(/\r?\n/)[0].trim())}" data-unit="${escapeHtml(um.matched_unit || r.unit || "NOS")}" style="font-size:11.5px;white-space:nowrap;">+ Create Stock Item</button>`
        : "";
      const effStockStatus = isService ? "SERVICE" : (curStockItem ? "MATCHED" : st);
      const natureTag = isService ? ' <span class="badge badge-info">SERVICE</span>' : "";
      return `<tr>
        <td>${escapeHtml(r.description || "-")}</td>
        <td>${escapeHtml(qTxt)}</td>
        <td>${escapeHtml(amtTxt)}</td>
        <td><div><span class="badge ${expCls}">${escapeHtml(expType)}</span>${natureTag}</div>${ledgSelectHtml}</td>
        <td><div class="acc-stock-cell">${stockSelectHtml}${createBtnHtml}</div></td>
        <td><span class="badge ${badgeForStatus(isService ? "MATCHED" : effStockStatus)}">${escapeHtml(effStockStatus)}</span></td>
      </tr>`;
    })
    .join("");
  body.querySelectorAll(".acc-item-ledger-sel").forEach((sel) => {
    sel.onchange = () => {
      const nextOv = { ...((accPreparedData.saved_overrides && accPreparedData.saved_overrides.item_ledgers) || {}) };
      body.querySelectorAll(".acc-item-ledger-sel").forEach((el) => {
        if (el.value) nextOv[el.dataset.lineno] = el.value;
      });
      accPreparedData._pendingItemOverrides = nextOv;
      prepareSelectedAccounting();
    };
  });
  body.querySelectorAll(".acc-stock-item-sel").forEach((sel) => {
    sel.onchange = () => {
      accPreparedData._stockItemOverrides = accPreparedData._stockItemOverrides || {};
      accPreparedData._stockItemOverrides[sel.dataset.lineno] = sel.value;
      renderAccStockItems();
    };
  });
  body.querySelectorAll(".acc-create-stock-btn").forEach((btn) => {
    btn.onclick = async () => {
      const rawName = (btn.dataset.name || "").split(/\r?\n/)[0].trim();
      const unitName = (btn.dataset.unit || "NOS").trim() || "NOS";
      btn.disabled = true;
      btn.textContent = "Creating...";
      try {
        const res = await fetch("/api/tally/create-stock-item", {
          method: "POST",
          headers: { "Content-Type": "application/json" },
          body: JSON.stringify({
            stock_item_name: rawName,
            base_units: unitName,
            approved_by_user: true,
          }),
        });
        const data = await res.json().catch(() => ({}));
        if (!res.ok) throw new Error(data.detail || `HTTP ${res.status}`);
        accPreparedData._stockItemOverrides = accPreparedData._stockItemOverrides || {};
        accPreparedData._stockItemOverrides[btn.dataset.lineno] = data.stock_item_name || rawName;
        await prepareSelectedAccounting();
      } catch (err) {
        showGlobalAlert(`Stock Item creation failed: ${err.message || err}`);
        btn.disabled = false;
        btn.textContent = "+ Create Stock Item";
      }
    };
  });
}

function _collectAccInventoryEntries() {
  if (!accPreparedData) return [];
  const rows = accPreparedData.stock_item_rows || [];
  const savedItemOv = (accPreparedData.saved_overrides && accPreparedData.saved_overrides.item_ledgers) || {};
  const savedStockOv = accPreparedData._stockItemOverrides || {};
  const out = [];
  rows.forEach((r) => {
    const sm = r.stock_item_mapping || {};
    const um = r.unit_mapping || {};
    const sname = r.item_nature === "SERVICE" ? "" : (savedStockOv[String(r.line_no)] ?? (sm.matched_stock_item || ""));
    if (!sname) return;
    const lname = savedItemOv[String(r.line_no)] || r.assigned_ledger || "";
    const qtyNum = parseFloat(String(r.quantity || "1").replace(/,/g, "")) || 1;
    const amtNum = parseFloat(String(r.amount || "0").replace(/,/g, "")) || 0;
    const rateNum = parseFloat(String(r.rate || "0").replace(/,/g, "")) || (qtyNum ? amtNum / qtyNum : amtNum);
    out.push({
      stock_item_name: sname,
      ledger_name: lname,
      quantity: qtyNum,
      unit: um.matched_unit || r.unit || "NOS",
      rate: rateNum,
      amount: amtNum,
    });
  });
  return out;
}

function _collectApprovedStockAliases() {
  if (!accPreparedData) return [];
  const rows = accPreparedData.stock_item_rows || [];
  const savedStockOv = accPreparedData._stockItemOverrides || {};
  const aliases = [];
  rows.forEach((r) => {
    if (r.item_nature === "SERVICE") return;
    const chosen = (savedStockOv[String(r.line_no)] || "").trim();
    const extDesc = String(r.description || "").trim();
    if (chosen && extDesc) {
      aliases.push({ extracted_name: extDesc, target_stock_item: chosen });
    }
  });
  return aliases;
}

function renderAccLedgerTable() {
  if (!accPreparedData) return;
  const rows = accPreparedData.ledger_rows || [];
  if (accPreparedData.arithmetic_blocked) {
    $("accLedgerBody").innerHTML = '<tr><td colspan="5" class="muted">Arithmetic mismatch detected; balanced Dr/Cr entries cannot be generated until amounts are reconciled.</td></tr>';
  } else {
    $("accLedgerBody").innerHTML = rows.length
      ? rows
          .map((r, idx) => {
            const m = r.mapping || {};
            const st = m.match_status || "UNMATCHED";
            const rowRole = r.role_tag || r.role || (r.is_party_ledger ? "party" : "expense_or_purchase");
            const roleLedgers = Array.isArray(r.compatible_ledgers)
              ? r.compatible_ledgers
              : ((accPreparedData.compatible_ledgers_by_role || {})[rowRole] || []);
            const isManualApproved = m.match_method === "approved_mapping" && st === "MATCHED";
            let reasonHtml = "";
            if (st !== "MATCHED") {
              reasonHtml = m.reason ? `<div class="hint">${escapeHtml(m.reason)}</div>` : "";
            } else if (m.match_method === "standard_control_ledger" && m.extracted_name && m.extracted_name !== r.ledger) {
              reasonHtml = `<div class="hint" title="${escapeHtml(m.reason || "")}">OCR party: ${escapeHtml(m.extracted_name)} (shown in Narration)</div>`;
            }
            const emptyRoleHtml = !roleLedgers.length
              ? `<div class="hint" style="color:var(--danger, #b91c1c);">No compatible Tally ledgers found for role '${escapeHtml(rowRole)}'.</div>`
              : "";
            const alts = (m.alternative_candidates || []).slice(0, 4);
            const altHtml = alts.length && st !== "MATCHED"
              ? `<div class="btn-group" style="margin-top:4px;">${alts
                  .map((a) => `<button type="button" class="btn btn-secondary btn-sm acc-alt-pick" data-idx="${idx}" data-ledg="${escapeHtml(a.ledger_name)}">${escapeHtml(a.ledger_name)}</button>`)
                  .join("")}</div>`
              : "";
            const approveBtnHtml = st !== "MATCHED"
              ? `<div style="margin-top:4px;"><button type="button" class="btn btn-primary btn-sm acc-approve-row" data-idx="${idx}">Approve Mapping</button></div>`
              : "";
            const approvedTag = isManualApproved ? ' <span class="badge badge-info">Manually Approved</span>' : "";
            const datalistId = `tallyLedgerOptions_${idx}`;
            const datalistHtml = `<datalist id="${datalistId}">${roleLedgers.map((l) => `<option value="${escapeHtml(l)}"></option>`).join("")}</datalist>`;
            return `<tr>
              <td><input type="text" class="acc-ledg-inp" data-idx="${idx}" list="${datalistId}" value="${escapeHtml(r.ledger)}" />${datalistHtml}${reasonHtml}${emptyRoleHtml}${altHtml}${approveBtnHtml}</td>
              <td>${escapeHtml(r.group)}</td>
              <td><input type="number" step="0.01" class="acc-dr-inp" data-idx="${idx}" value="${Number(r.debit || 0).toFixed(2)}" /></td>
              <td><input type="number" step="0.01" class="acc-cr-inp" data-idx="${idx}" value="${Number(r.credit || 0).toFixed(2)}" /></td>
              <td><span class="badge ${badgeForStatus(st)}">${escapeHtml(st)}</span>${approvedTag}</td>
            </tr>`;
          })
          .join("")
      : '<tr><td colspan="5" class="muted">Sync Tally masters in Settings to map ledgers.</td></tr>';
  }

  const dr = rows.reduce((s, r) => s + Number(r.debit || 0), 0);
  const cr = rows.reduce((s, r) => s + Number(r.credit || 0), 0);
  const bal = !accPreparedData.arithmetic_blocked && dr > 0 && Math.abs(dr - cr) <= 0.01;
  $("accTotalsLabel").textContent = `Dr: ${dr.toFixed(2)} | Cr: ${cr.toFixed(2)}`;
  $("accBalanceBadge").textContent = accPreparedData.arithmetic_blocked ? "Mismatch Blocked" : (bal ? "Balanced" : "Unbalanced");
  $("accBalanceBadge").className = `badge ${bal ? "badge-success" : "badge-danger"}`;
  if ($("btnAccXmlPreview")) {
    const dateBlocked = Boolean(accPreparedData.date_conflict_requires_decision && !accPreparedData.governing_date_confirmed);
    $("btnAccXmlPreview").disabled = !bal || !rows.length || dateBlocked;
  }
  validateAccUiState();

  $("accLedgerBody").querySelectorAll(".acc-alt-pick").forEach((btn) => {
    btn.onclick = () => {
      const idx = parseInt(btn.dataset.idx, 10);
      rows[idx].ledger = btn.dataset.ledg;
      const inp = $("accLedgerBody").querySelector(`.acc-ledg-inp[data-idx="${idx}"]`);
      if (inp) inp.value = btn.dataset.ledg;
    };
  });
  $("accLedgerBody").querySelectorAll(".acc-approve-row").forEach((btn) => {
    btn.onclick = async () => {
      const idx = parseInt(btn.dataset.idx, 10);
      const row = rows[idx];
      const inp = $("accLedgerBody").querySelector(`.acc-ledg-inp[data-idx="${idx}"]`);
      const targetLedger = (inp ? inp.value : row.ledger || "").trim();
      const extractedName = ((row.mapping || {}).extracted_name || row.ledger || $("accParty").value || "").trim();
      const res = await fetch("/api/accounting/approve-mapping", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({
          extracted_name: extractedName || targetLedger,
          target_ledger: targetLedger,
          voucher_type: $("accVoucherType").value,
          role: row.role_tag || row.role || (row.is_party_ledger ? "party" : "expense_or_purchase"),
        }),
      });
      const data = await res.json().catch(() => ({}));
      if (!res.ok) {
        const msg = data.detail || "Mapping approval failed.";
        showGlobalAlert(msg);
        $("accWarnings").innerHTML = `<div class="alert alert-error">${escapeHtml(msg)}</div>` + $("accWarnings").innerHTML;
        return;
      }
      showGlobalAlert("");
      if (row.is_party_ledger) {
        $("accParty").dataset.userSet = "";
      }
      await prepareSelectedAccounting();
    };
  });
  $("accLedgerBody").querySelectorAll(".acc-ledg-inp").forEach((el) => {
    el.onchange = () => { rows[el.dataset.idx].ledger = el.value; validateAccUiState(); };
  });
  $("accLedgerBody").querySelectorAll(".acc-dr-inp").forEach((el) => {
    el.onchange = () => { rows[el.dataset.idx].debit = parseFloat(el.value || "0") || 0; renderAccLedgerTable(); };
  });
  $("accLedgerBody").querySelectorAll(".acc-cr-inp").forEach((el) => {
    el.onchange = () => { rows[el.dataset.idx].credit = parseFloat(el.value || "0") || 0; renderAccLedgerTable(); };
  });
}

function _buildAccLedgerEntriesPayload() {
  if (!accPreparedData) return [];
  return (accPreparedData.ledger_rows || [])
    .filter((r) => r.debit > 0 || r.credit > 0)
    .map((r) => ({
      ledger_name: r.ledger,
      is_deemed_positive: r.debit > 0 ? "Yes" : "No",
      is_party_ledger: Boolean(r.is_party_ledger),
      role: r.role || "",
      amount: r.debit > 0 ? -Math.abs(r.debit) : Math.abs(r.credit),
      descriptions: Array.isArray(r.descriptions) ? r.descriptions : [],
      explicitly_approved: Boolean(
        r.is_party_ledger
        && $("accParty").dataset.userSet === "1"
        && ((r.mapping || {}).match_status === "MATCHED")
      ),
    }));
}

async function confirmAccountingReady() {
  if (!accPreparedData) return;
  if (!validateAccUiState()) {
    showGlobalAlert("Resolve all validation errors before confirming ready for Tally.");
    return;
  }
  const entries = _buildAccLedgerEntriesPayload();

  const res = await fetch("/api/accounting/confirm", {
    method: "POST",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify({
      batch_id: accPreparedData.batch_id,
      file_id: accPreparedData.file_id,
      voucher_type: $("accVoucherType").value,
      voucher_date: $("accDate").value.trim(),
      party_ledger: ((accPreparedData.ledger_rows || []).find((r) => r.is_party_ledger && r.ledger) || {}).ledger || $("accParty").value.trim(),
      reference: $("accRef").value.trim(),
      narration: $("accNarration").value.trim(),
      ledger_entries: entries,
      inventory_entries: _collectAccInventoryEntries(),
      approved_stock_aliases: _collectApprovedStockAliases(),
    }),
  });
  if (!res.ok) {
    const msg = (await res.json().catch(() => ({}))).detail || "Confirm failed";
    showGlobalAlert(msg);
    $("accWarnings").innerHTML = `<div class="alert alert-error">${escapeHtml(msg)}</div>` + $("accWarnings").innerHTML;
    return;
  }
  showGlobalAlert("");
  switchScreen("tally");
}

// ==================== SCREEN 5: TALLY IMPORT ====================
async function loadTallyQueue() {
  const res = await fetch("/api/tally/queue");
  if (!res.ok) return;
  const data = await res.json();
  const items = data.items || [];
  $("tallyQueueBody").innerHTML = items.length
    ? items
        .map(
          (it) => `<tr>
            <td><input type="checkbox" class="tally-chk" data-bid="${escapeHtml(it.batch_id)}" data-fid="${escapeHtml(it.file_id)}" data-state="${escapeHtml(it.import_state)}" ${it.import_state === "READY" ? "checked" : ""} /></td>
            <td><strong>${escapeHtml(it.file_id)}</strong><div class="hint">${escapeHtml(it.voucher_uid)}</div></td>
            <td>${escapeHtml(it.voucher_type)}</td>
            <td>${escapeHtml(it.voucher_date)}</td>
            <td>${escapeHtml(it.party_ledger)}</td>
            <td>${Number(it.total_amount || 0).toFixed(2)}</td>
            <td><span class="badge ${badgeForStatus(it.import_state)}">${escapeHtml(it.import_state)}</span>${it.verified_in_tally ? ' <span class="badge badge-ok">VERIFIED</span>' : ""}</td>
            <td>${escapeHtml(it.tally_voucher_number || "-")}</td>
            <td class="hint">${escapeHtml(it.error || (it.import_state === "DELETED_IN_TALLY" ? "Deleted in Tally Day Book — click Unlock Deleted Lock to re-import or delete batch" : (it.import_state === "COMMITTED" ? "Imported" : "Eligible")))}</td>
          </tr>`
        )
        .join("")
    : '<tr><td colspan="9" class="muted">No vouchers confirmed in Accounting Preparation yet.</td></tr>';
}

async function runTallyImport(allEligible = false) {
  const chks = Array.from(document.querySelectorAll(".tally-chk")).filter((c) =>
    allEligible ? c.dataset.state !== "COMMITTED" : c.checked
  );
  if (!chks.length) {
    showGlobalAlert("No eligible vouchers selected for import.", "info");
    return;
  }
  const items = chks.map((c) => ({ batch_id: c.dataset.bid, file_id: c.dataset.fid }));
  const res = await fetch("/api/tally/import", {
    method: "POST",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify({ items }),
  });
  const data = await res.json().catch(() => ({}));
  if (!res.ok) {
    showGlobalAlert(data.detail || "Import request failed");
    return;
  }
  const s = data.summary || {};
  const firstErr = (data.results || []).find((r) => r.error)?.error || "";
  const msg = `Tally Import: ${s.created || 0} created, ${s.duplicate_skipped || 0} duplicate-skipped, ${s.failed || 0} failed.${firstErr ? ` (${firstErr})` : ""}`;
  showGlobalAlert(msg, (s.failed || 0) > 0 ? "warning" : "success");
  await loadTallyQueue();
  loadDashboard();
}

// ==================== SCREEN 6: SETTINGS ====================
async function loadSettings() {
  const res = await fetch("/api/settings");
  if (!res.ok) return;
  const data = await res.json();
  $("setTallyHost").value = data.tally.host || "localhost";
  $("setTallyPort").value = data.tally.port || 9100;
  $("setTallyCompany").value = data.tally.company_name || "";
  $("setTallyMode").value = data.tally.mode || "Educational / Local";
  if ($("setClientCompanyName")) $("setClientCompanyName").value = data.tally.client_company_name || "";
  if ($("setClientCompanyGstin")) $("setClientCompanyGstin").value = data.tally.client_company_gstin || "";

  $("setOcrPrimary").textContent = `${data.ocr.provider} / ${data.ocr.model_id}`;
  $("setOcrFallback").textContent = data.ocr.fallback_model_id ? `${data.ocr.fallback_provider} / ${data.ocr.fallback_model_id}` : "None";
  $("setOcrKey").textContent = data.ocr.has_api_key ? "Yes" : "No";

  $("setBatchConcurrency").value = data.app.batch_concurrency || 1;
  $("setMaxUploadMb").value = data.app.max_upload_mb || 25;
  if ($("setRequireReview")) {
    $("setRequireReview").checked = data.app.require_review_before_accounting !== false;
  }

  const ss = data.snapshot_summary || {};
  if (ss.company_name) {
    const c = ss.counts || {};
    $("setSyncSummary").textContent = `Synced '${ss.company_name}' at ${ss.synced_at}: ${c.groups || 0} groups, ${c.ledgers || 0} ledgers, ${c.voucher_types || 0} voucher types, ${c.stock_items || 0} stock items.`;
  }
}

function setupEvents() {
  document.querySelectorAll(".nav-item").forEach((btn) => {
    btn.onclick = () => switchScreen(btn.dataset.screen);
  });

  $("btnDashRefresh").onclick = loadDashboard;
  if ($("dashBatchSelect")) {
    $("dashBatchSelect").onchange = () => {
      dashBatchId = $("dashBatchSelect").value;
      loadDashboard();
    };
  }
  if ($("btnDashDeleteBatch")) {
    $("btnDashDeleteBatch").onclick = () => deleteBatchWithConfirm(dashBatchId);
  }
  if ($("btnDashArchiveBatch")) {
    $("btnDashArchiveBatch").onclick = () => archiveBatchWithConfirm(dashBatchId);
  }
  $("filesInput").onchange = (e) => { if (e.target.files.length) uploadInChunks(e.target.files); e.target.value = ""; };
  $("folderInput").onchange = (e) => { if (e.target.files.length) uploadInChunks(e.target.files); e.target.value = ""; };

  const dz = $("dropZone");
  dz.ondragover = (e) => { e.preventDefault(); dz.classList.add("dragover"); };
  dz.ondragleave = () => dz.classList.remove("dragover");
  dz.ondrop = (e) => { e.preventDefault(); dz.classList.remove("dragover"); if (e.dataTransfer.files.length) uploadInChunks(e.dataTransfer.files); };

  $("btnStartBatch").onclick = startBatchExtraction;
  if ($("btnUploadRetryFailed")) {
    $("btnUploadRetryFailed").onclick = () => retryBatchFailed(activeBatch && activeBatch.batch_id, false);
  }
  if ($("btnRevRetryFailed")) {
    $("btnRevRetryFailed").onclick = () => retryBatchFailed(revBatchId, true);
  }
  $("btnClearFiles").onclick = async () => {
    const fids = Array.from(new Set(uploadedFiles.flatMap((u) => (u.pages || []).map((p) => p.file_id).concat(u.file_id ? [u.file_id] : []))));
    if (fids.length) {
      await fetch("/api/files/clear-staged", { method: "POST", headers: { "Content-Type": "application/json" }, body: JSON.stringify({ file_ids: fids }) }).catch(() => {});
    }
    uploadedFiles = [];
    activeBatch = null;
    selectedFileId = null;
    selectedForMerge.clear();
    $("btnStartBatch").disabled = true;
    $("btnClearFiles").classList.add("hidden");
    $("groupingBar").classList.add("hidden");
    $("splitConfirmPanel").classList.add("hidden");
    $("groupPageControls").classList.add("hidden");
    $("dropPlaceholder").classList.remove("hidden");
    $("filePreview").classList.add("hidden");
    $("pageNav").classList.add("hidden");
    $("selectedMeta").textContent = "No file selected.";
    showGroupingFeedback("");
    renderUploadList();
  };
  $("btnPrevPage").onclick = () => showUploadPage(currentPageIdx - 1);
  $("btnNextPage").onclick = () => showUploadPage(currentPageIdx + 1);
  $("btnSplitVoucher").onclick = openSplitPanel;
  $("splitAfterSelect").onchange = updateSplitPreview;
  $("btnCancelSplit").onclick = () => $("splitConfirmPanel").classList.add("hidden");
  $("btnConfirmSplit").onclick = confirmSplitVoucher;
  $("btnGoToReview").onclick = () => switchScreen("review");
  $("btnAutoGroupBatch").onclick = async () => {
    if (!activeBatch) return;
    const res = await fetch("/api/vouchers/auto-group", { method: "POST", headers: { "Content-Type": "application/json" }, body: JSON.stringify({ batch_id: activeBatch.batch_id, auto_merge: true }) });
    if (!res.ok) {
      showGroupingFeedback((await res.json().catch(() => ({}))).detail || "Auto-grouping failed", true);
      return;
    }
    loadDashboard();
    switchScreen("dashboard");
  };

  $("btnMergeSelected").onclick = async () => {
    showGroupingFeedback("");
    const orderMap = new Map(uploadedFiles.map((f, idx) => [getItemKey(f), idx]));
    const ids = Array.from(selectedForMerge).sort(
      (a, b) => (orderMap.get(a) ?? Number.MAX_SAFE_INTEGER) - (orderMap.get(b) ?? Number.MAX_SAFE_INTEGER)
    );
    if (ids.length < 2) return;
    try {
      const res = await fetch("/api/vouchers/merge", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ voucher_ids: ids }),
      });
      const data = await res.json().catch(() => ({}));
      if (!res.ok) {
        showGroupingFeedback(data.detail || `Merge failed (HTTP ${res.status})`, true);
        return;
      }
      const mergedId = data.voucher ? data.voucher.voucher_id : null;
      await syncUploadedGroupsFromServer(mergedId);
      showGroupingFeedback(`Merged ${ids.length} groups into ${mergedId || "1 voucher"}.`);
    } catch (err) {
      showGroupingFeedback(`Merge failed: ${err.message || err}`, true);
    }
  };

  // Review events
  $("revBatchSelect").onchange = () => { revBatchId = $("revBatchSelect").value; loadReviewBatchDocs(revBatchId); };
  $("docSelect").onchange = () => loadReviewDocument($("docSelect").value);
  $("btnPrevDoc").onclick = () => {
    const filtered = getFilteredReviewDocs();
    const curIdx = filtered.findIndex((d) => getItemKey(d) === $("docSelect").value);
    if (curIdx > 0) loadReviewDocument(getItemKey(filtered[curIdx - 1]));
  };
  $("btnNextDoc").onclick = () => {
    const filtered = getFilteredReviewDocs();
    const curIdx = filtered.findIndex((d) => getItemKey(d) === $("docSelect").value);
    if (curIdx >= 0 && curIdx < filtered.length - 1) loadReviewDocument(getItemKey(filtered[curIdx + 1]));
  };
  $("btnDocPrevPage").onclick = () => showReviewPage(revPageIdx - 1);
  $("btnDocNextPage").onclick = () => showReviewPage(revPageIdx + 1);
  document.querySelectorAll(".filter-tab").forEach((b) => {
    b.onclick = () => {
      document.querySelectorAll(".filter-tab").forEach((x) => x.classList.remove("active"));
      b.classList.add("active");
      revFilter = b.dataset.filter;
      renderDocSelect();
    };
  });
  document.querySelectorAll(".view-tab").forEach((b) => {
    b.onclick = () => {
      document.querySelectorAll(".view-tab").forEach((x) => x.classList.remove("active"));
      b.classList.add("active");
      revView = b.dataset.view;
      renderReviewContent();
    };
  });
  $("btnZoomIn").onclick = () => { revFitMode = false; revZoom = Math.min(250, revZoom + 20); applyZoom(); };
  $("btnZoomOut").onclick = () => { revFitMode = false; revZoom = Math.max(40, revZoom - 20); applyZoom(); };
  $("btnZoomReset").onclick = () => { revFitMode = true; revZoom = 100; applyZoom(); };
  $("btnAddField").onclick = () => {
    if (!revEditedDoc) return;
    revEditedDoc.fields = revEditedDoc.fields || [];
    revEditedDoc.fields.push({
      field_key: "custom_field",
      generated_key: "custom_field",
      original_label: "New Field",
      raw_value: "",
      normalized_value: "",
      mapping_status: "blank",
      source_page: 1,
      section: "General",
      uncertain: false,
    });
    renderReviewContent();
  };
  $("btnCopyJson").onclick = async () => {
    if (!revEditedDoc) return;
    await navigator.clipboard.writeText(JSON.stringify(revEditedDoc, null, 2));
    $("btnCopyJson").textContent = "Copied!";
    setTimeout(() => { $("btnCopyJson").textContent = "Copy JSON"; }, 1200);
  };
  $("btnSaveCorrections").onclick = () => saveReviewCorrections(false);
  $("btnMarkReviewed").onclick = () => saveReviewCorrections(true);
  $("btnSendToAccounting").onclick = () => {
    if (revBatchId) accBatchId = revBatchId;
    const curDoc = $("docSelect") ? $("docSelect").value : "";
    pendingAccTxId = (revBatchId && curDoc) ? `${revBatchId}||${curDoc}` : null;
    switchScreen("accounting");
  };

  // Accounting events
  $("accTxSelect").onchange = () => { _resetAccOverrides(); prepareSelectedAccounting(); };
  $("accVoucherType").onchange = () => { $("accVoucherType").dataset.userSet = "1"; prepareSelectedAccounting(); };
  $("accParty").onchange = () => { $("accParty").dataset.userSet = "1"; prepareSelectedAccounting(); };
  if ($("accPartySelect")) {
    $("accPartySelect").onchange = () => {
      const picked = $("accPartySelect").value;
      if (picked && picked !== "__custom__") {
        $("accParty").value = picked;
        $("accParty").dataset.userSet = "1";
        prepareSelectedAccounting();
      } else {
        $("accParty").focus();
      }
    };
  }
  $("accDate").oninput = validateAccUiState;
  $("accNarration").oninput = () => {
    const txKey = $("accNarration").dataset.txKey || $("accTxSelect").value;
    $("accNarration").dataset.userSet = "1";
    if (txKey) accUserNarrations[txKey] = $("accNarration").value;
  };
  $("accNarration").onchange = () => {
    if ($("accTxSelect").value) prepareSelectedAccounting();
  };
  if ($("accCounterSelect")) {
    $("accCounterSelect").onchange = () => {
      $("accCounterSelect").dataset.userSet = $("accCounterSelect").value ? "1" : "";
      prepareSelectedAccounting();
    };
  }
  if ($("accBatchSelect")) {
    $("accBatchSelect").onchange = () => loadAccountingTransactions($("accBatchSelect").value);
  }
  $("btnAccPrepare").onclick = prepareSelectedAccounting;
  if ($("btnAccXmlPreview")) {
    $("btnAccXmlPreview").onclick = async () => {
      if (!accPreparedData) return;
      const entries = _buildAccLedgerEntriesPayload();
      const res = await fetch("/api/accounting/xml-preview", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({
          batch_id: accPreparedData.batch_id,
          file_id: accPreparedData.file_id,
          voucher_type: $("accVoucherType").value,
          voucher_date: $("accDate").value.trim(),
          party_ledger: ((accPreparedData.ledger_rows || []).find((r) => r.is_party_ledger && r.ledger) || {}).ledger || $("accParty").value.trim(),
          reference: $("accRef").value.trim(),
          narration: $("accNarration").value.trim(),
          ledger_entries: entries,
          inventory_entries: _collectAccInventoryEntries(),
        }),
      });
      const d = await res.json().catch(() => ({}));
      const pre = $("accXmlPreviewPre");
      if (!res.ok) {
        showGlobalAlert(d.detail || "XML preview failed.");
        return;
      }
      if (pre) {
        pre.textContent = `<!-- Voucher UID: ${d.voucher_uid} -->\n${d.xml || ""}`;
        pre.classList.remove("hidden");
      }
    };
  }
  $("btnAccConfirm").onclick = confirmAccountingReady;

  // Tally Import events
  $("btnTallyRefresh").onclick = loadTallyQueue;
  $("btnTallyImportSelected").onclick = () => runTallyImport(false);
  $("btnTallyImportAll").onclick = () => runTallyImport(true);
  $("btnTallyVerify").onclick = async () => {
    const chks = Array.from(document.querySelectorAll(".tally-chk")).map((c) => ({ batch_id: c.dataset.bid, file_id: c.dataset.fid }));
    if (!chks.length) return;
    const res = await fetch("/api/tally/verify", { method: "POST", headers: { "Content-Type": "application/json" }, body: JSON.stringify({ items: chks }) });
    const data = await res.json().catch(() => ({}));
    const list = data.verified || [];
    const foundCount = list.filter((v) => v.found_in_tally).length;
    const delCount = list.filter((v) => v.deleted_in_tally).length;
    const extra = delCount > 0 ? ` ${delCount} deleted in Tally (select and click Unlock Deleted Lock to re-import or delete batch).` : "";
    showGlobalAlert(`Tally Verification: ${foundCount}/${list.length} voucher(s) confirmed in Day Book.${extra}`, foundCount === list.length ? "success" : "warning");
    await loadTallyQueue();
  };
  if ($("btnTallyUnlock")) {
    $("btnTallyUnlock").onclick = async () => {
      const checked = Array.from(document.querySelectorAll(".tally-chk")).filter((c) => c.checked);
      const targets = checked.length
        ? checked
        : Array.from(document.querySelectorAll(".tally-chk")).filter((c) => c.dataset.state === "DELETED_IN_TALLY");
      if (!targets.length) {
        showGlobalAlert("Select voucher(s) deleted in Tally first (or run Verify in Tally).", "info");
        return;
      }
      const items = targets.map((c) => ({ batch_id: c.dataset.bid, file_id: c.dataset.fid }));
      const res = await fetch("/api/tally/unlock-deleted", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ items }),
      });
      const data = await res.json().catch(() => ({}));
      if (!res.ok) {
        showGlobalAlert(data.detail || "Unlock failed.");
        return;
      }
      const s = data.summary || {};
      const firstErr = (data.results || []).find((r) => !r.unlocked && r.error)?.error || "";
      const msg = `Tally Lock Reset: ${s.unlocked || 0} unlocked, ${s.blocked || 0} blocked.${firstErr ? ` (${firstErr})` : ""}`;
      showGlobalAlert(msg, (s.blocked || 0) > 0 && !(s.unlocked || 0) ? "warning" : "success");
      await loadTallyQueue();
      loadDashboard();
    };
  }

  // Settings events
  $("btnSaveTallySettings").onclick = async () => {
    const clientName = ($("setClientCompanyName")?.value || "").trim();
    const clientGstin = ($("setClientCompanyGstin")?.value || "").trim().toUpperCase();
    if (clientGstin && !/^[0-9]{2}[A-Z]{5}[0-9]{4}[A-Z][1-9A-Z]Z[0-9A-Z]$/.test(clientGstin)) {
      $("setTallyConnMsg").textContent = "Invalid Client Company GSTIN format (15-character GSTIN required).";
      showGlobalAlert("Invalid Client Company GSTIN format (15-character GSTIN required).");
      return;
    }
    showGlobalAlert("");
    const r = await fetch("/api/settings/tally", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({
        host: $("setTallyHost").value.trim(),
        port: parseInt($("setTallyPort").value || "9100", 10),
        company_name: $("setTallyCompany").value.trim(),
        mode: $("setTallyMode").value.trim(),
        client_company_name: clientName,
        client_company_gstin: clientGstin,
      }),
    });
    if (!r.ok) {
      $("setTallyConnMsg").textContent = "Failed to save Tally settings.";
      return;
    }
    $("setTallyConnMsg").textContent = "Tally & Client Company settings saved.";
    loadHeaderBadges();
    if (accPreparedData) await prepareSelectedAccounting();
  };
  $("btnTestTallyConn").onclick = async () => {
    const r = await fetch("/api/tally/test-connection", { method: "POST" });
    const d = await r.json();
    $("setTallyConnMsg").textContent = d.connected ? `Connected! Open companies: ${(d.companies || []).join(", ")}` : `Failed: ${d.error}`;
    $("setDiscoveredCompanies").innerHTML = (d.companies || []).map((c) => `<option value="${escapeHtml(c)}">${escapeHtml(c)}</option>`).join("");
    loadHeaderBadges();
  };
  $("btnDiscoverCompanies").onclick = $("btnTestTallyConn").onclick;
  $("btnSyncMasters").onclick = async () => {
    const comp = $("setDiscoveredCompanies").value || $("setTallyCompany").value.trim() || null;
    const r = await fetch("/api/tally/sync-masters", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ company_name: comp }),
    });
    const d = await r.json();
    if (d.ok) {
      loadSettings();
    } else {
      $("setSyncSummary").textContent = `Sync failed: ${d.error}`;
    }
  };
  $("btnReloadEnv").onclick = () => { loadHeaderBadges(); loadSettings(); };
  $("btnSaveAppSettings").onclick = async () => {
    await fetch("/api/settings/app", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({
        batch_concurrency: parseInt($("setBatchConcurrency").value || "1", 10),
        max_upload_mb: parseInt($("setMaxUploadMb").value || "25", 10),
        require_review_before_accounting: $("setRequireReview") ? Boolean($("setRequireReview").checked) : true,
      }),
    });
    $("setAppMsg").textContent = "Application settings saved.";
  };
}

async function init() {
  setupEvents();
  await loadHeaderBadges();
  const params = new URLSearchParams(window.location.search);
  if (window.location.pathname === "/review" || params.get("batch_id")) {
    revBatchId = params.get("batch_id") || "";
    switchScreen("review");
  } else {
    switchScreen("dashboard");
  }
}

init();

const $ = (id) => document.getElementById(id);

let currentBatch = null;
let currentDocId = null;
let currentResult = null;
let workingExtracted = null;
let currentPageIdx = 0;
let currentPages = [];
let activeFilter = "all";
let zoomPct = 100;
let zoomModeFit = true;
let isDirty = false;

function escapeHtml(str) {
  return String(str ?? "")
    .replace(/&/g, "&amp;")
    .replace(/</g, "&lt;")
    .replace(/>/g, "&gt;")
    .replace(/"/g, "&quot;");
}

function showAlert(msg, kind = "error") {
  const el = $("reviewAlert");
  if (!msg) {
    el.classList.add("hidden");
    el.textContent = "";
    return;
  }
  el.className = `alert alert-${kind}`;
  el.textContent = msg;
  el.classList.remove("hidden");
}

function setDirty(flag) {
  isDirty = Boolean(flag);
  $("dirtyBadge").classList.toggle("hidden", !isDirty);
}

function confirmIfDirty() {
  if (!isDirty) return true;
  return window.confirm("You have unsaved changes. Discard edits and continue?");
}

function syncUrl(batchId, docId) {
  const params = new URLSearchParams();
  if (batchId) params.set("batch_id", batchId);
  if (docId) params.set("document_id", docId);
  const qs = params.toString();
  window.history.replaceState({}, "", qs ? `/review?${qs}` : "/review");
  const backUrl = batchId ? `/?batch_id=${encodeURIComponent(batchId)}` : "/";
  $("navUploadLink").href = backUrl;
  $("btnBackToUpload").href = backUrl;
}

function statusBadgeClass(status) {
  if (status === "reviewed" || status === "approved" || status === "extracted" || status === "done") return "badge-success";
  if (status === "failed" || status === "error") return "badge-danger";
  if (status === "processing" || status === "review_required") return "badge-warn";
  return "badge-muted";
}

function cloneObj(v) {
  return JSON.parse(JSON.stringify(v || {}));
}

function flattenExtractedDoc(doc) {
  if (!doc || typeof doc !== "object") {
    return { document_title: "", document_type: "", page_titles: {}, fields: [], tables: [], raw_ocr_text: "" };
  }
  const pages = Array.isArray(doc.pages) && doc.pages.length ? doc.pages : [doc];
  const fields = [];
  const tables = [];
  const pageTitles = {};
  const rawChunks = [];

  pages.forEach((p, idx) => {
    if (!p || typeof p !== "object") return;
    const pno = Number(p.source_page || idx + 1);
    pageTitles[pno] = p.document_type || p.document_title || doc.document_title || doc.document_type || "Extracted Document";
    const pRaw = (p.raw_ocr && p.raw_ocr.raw_text) || p.raw_ocr_text || "";
    if (String(pRaw).trim()) {
      rawChunks.push(pages.length > 1 ? `[Page ${pno}]\n${pRaw}` : String(pRaw));
    }

    if (Array.isArray(p.fields) && p.fields.length) {
      for (const f of p.fields) {
        fields.push({
          field_key: f.field_key || f.generated_key || "",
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

    (p.tables || []).forEach((tbl, tIdx) => {
      const cols = Array.isArray(tbl.columns) ? tbl.columns : Array.isArray(tbl.headers) ? tbl.headers : [];
      tables.push({
        title: tbl.title || tbl.table_name || `Table ${tIdx + 1}`,
        source_page: Number(tbl.source_page || pno),
        columns: cloneObj(cols),
        rows: cloneObj(tbl.rows || []),
      });
    });
  });

  return {
    document_title: doc.document_title || doc.document_type || "",
    document_type: doc.document_type || doc.document_title || "",
    page_titles: pageTitles,
    fields,
    tables,
    raw_ocr_text: doc.raw_ocr_text || rawChunks.join("\n\n"),
  };
}

function activeReviewItems() {
  if (!currentBatch) return [];
  if (Array.isArray(currentBatch.review_items)) return currentBatch.review_items;
  return (currentBatch.items || []).filter(
    (it) => !it.consolidated_into && !it.split_into && it.status !== "archived"
  );
}

function updateFilterCounts() {
  const items = activeReviewItems();
  $("cntAll").textContent = items.length;
  $("cntNeeds").textContent = items.filter((it) => it.status === "review_required" || it.status === "failed").length;
  $("cntReviewed").textContent = items.filter((it) => it.status === "reviewed" || it.status === "approved").length;
}

function filteredItems() {
  const items = activeReviewItems();
  if (activeFilter === "review_required") {
    return items.filter((it) => it.status === "review_required" || it.status === "failed");
  }
  if (activeFilter === "reviewed") {
    return items.filter((it) => it.status === "reviewed" || it.status === "approved");
  }
  return items;
}

function populateDocSelect() {
  updateFilterCounts();
  const list = filteredItems();
  const sel = $("docSelect");
  if (!list.length) {
    sel.innerHTML = '<option value="">No documents in this filter</option>';
    $("btnPrevDoc").disabled = true;
    $("btnNextDoc").disabled = true;
    return;
  }
  sel.innerHTML = list
    .map((it) => `<option value="${escapeHtml(it.file_id)}">#${it.index + 1} ${escapeHtml(it.relative_path)} [${escapeHtml(it.status)}]</option>`)
    .join("");
  if (currentDocId && list.some((it) => it.file_id === currentDocId)) {
    sel.value = currentDocId;
  }
  const idx = list.findIndex((it) => it.file_id === sel.value);
  $("btnPrevDoc").disabled = idx <= 0;
  $("btnNextDoc").disabled = idx < 0 || idx >= list.length - 1;
}

function applyZoom() {
  const img = $("docImage");
  if (zoomModeFit) {
    img.style.maxWidth = "100%";
    img.style.width = "auto";
    $("zoomLabel").textContent = "Fit";
  } else {
    img.style.maxWidth = "none";
    img.style.width = `${zoomPct}%`;
    $("zoomLabel").textContent = `${zoomPct}%`;
  }
}

function showViewerPage(idx) {
  if (!currentPages.length) {
    $("docImage").classList.add("hidden");
    $("viewerEmpty").classList.remove("hidden");
    $("docPageLabel").textContent = "Page 0 / 0";
    $("btnDocPrevPage").disabled = true;
    $("btnDocNextPage").disabled = true;
    return;
  }
  currentPageIdx = Math.max(0, Math.min(idx, currentPages.length - 1));
  const p = currentPages[currentPageIdx];
  $("viewerEmpty").classList.add("hidden");
  $("docImage").src = p.page_url || `/api/files/${p.file_id}/page/${p.page_idx}`;
  $("docImage").classList.remove("hidden");
  $("docPageLabel").textContent = `Page ${currentPageIdx + 1} / ${currentPages.length}`;
  $("btnDocPrevPage").disabled = currentPageIdx <= 0;
  $("btnDocNextPage").disabled = currentPageIdx >= currentPages.length - 1;
  applyZoom();
}

function autoSizeTextarea(el) {
  if (!el) return;
  el.style.height = "auto";
  el.style.height = `${Math.max(el.scrollHeight, 22)}px`;
}

function autoSizeAllTextareas(root = document) {
  root.querySelectorAll("textarea.kv-inline-input").forEach(autoSizeTextarea);
}

function computeFieldStatus(f) {
  const valStr = String(f.raw_value ?? "").trim();
  if (Boolean(f.uncertain) || ["unclear", "[unclear]", "illegible"].includes(valStr.toLowerCase())) {
    return "uncertain";
  }
  if (!valStr) return "blank";
  return "mapped";
}

function renderExtractedSectionsView() {
  const container = $("extractedContainer");
  if (!workingExtracted) {
    container.innerHTML = '<p class="muted">Select a document to view extracted sections and tables.</p>';
    return;
  }

  const fields = workingExtracted.fields || [];
  const tables = workingExtracted.tables || [];
  const pageTitles = workingExtracted.page_titles || {};

  // Collect all unique page numbers in ascending order
  const pageSet = new Set();
  fields.forEach((f) => pageSet.add(Number(f.source_page || 1)));
  tables.forEach((t) => pageSet.add(Number(t.source_page || 1)));
  if (!pageSet.size) pageSet.add(1);
  const pagesSorted = Array.from(pageSet).sort((a, b) => a - b);

  if (!fields.length && !tables.length) {
    container.innerHTML = '<div class="ext-page-card"><p class="muted" style="margin:0;">No extracted fields or tables found on this document. Use <strong>+ Add field</strong> to add an entry.</p></div>';
    return;
  }

  container.innerHTML = pagesSorted
    .map((pno) => {
      const pTitle = pageTitles[pno] || workingExtracted.document_title || "Extracted Document";
      const pageFields = [];
      fields.forEach((f, idx) => {
        if (Number(f.source_page || 1) === pno) pageFields.push({ f, idx });
      });

      // Group page fields cleanly by section while preserving appearance order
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
              const valStr = String(f.raw_value ?? "");
              return `
                <tr class="${rowCls}" data-fidx="${idx}">
                  <td class="kv-label-col">
                    <textarea rows="1" class="kv-inline-input kv-inline-label f-label-input" data-fidx="${idx}" aria-label="Label ${idx + 1}">${escapeHtml(f.original_label || f.field_key || "")}</textarea>
                  </td>
                  <td class="kv-val-col kv-val-cell">
                    <textarea rows="1" class="kv-inline-input f-value-input" data-fidx="${idx}" placeholder="-" aria-label="Value for ${escapeHtml(f.original_label || "")}">${escapeHtml(valStr)}</textarea>
                  </td>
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
                <thead>
                  <tr>
                    <th class="kv-label-col">Label</th>
                    <th class="kv-val-col">Value</th>
                    <th class="kv-status-col">Status</th>
                  </tr>
                </thead>
                <tbody>${rowsHtml}</tbody>
              </table>
            </div>`;
        })
        .join("");

      const pageTables = [];
      tables.forEach((tbl, tIdx) => {
        if (Number(tbl.source_page || 1) === pno) pageTables.push({ tbl, tIdx });
      });

      const tablesHtml = pageTables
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
                <table class="kv-table">
                  <tbody>
                    <tr class="row-blank">
                      <td class="kv-label-col muted">Empty table</td>
                      <td class="kv-val-col kv-val-cell">-</td>
                      <td class="kv-status-col"><span class="kv-status-btn status-blank">blank</span></td>
                    </tr>
                  </tbody>
                </table>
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
                      <td class="kv-label-col">
                        <textarea rows="1" class="kv-inline-input kv-inline-label t-col-input" data-tidx="${tIdx}" data-cidx="${cIdx}" aria-label="Column ${escapeHtml(colName)}">${escapeHtml(colName)}</textarea>
                      </td>
                      <td class="kv-val-col kv-val-cell">
                        <textarea rows="1" class="kv-inline-input t-cell-input" data-tidx="${tIdx}" data-ridx="${rIdx}" data-cidx="${cIdx}" placeholder="-" aria-label="Value for ${escapeHtml(colName)}">${escapeHtml(cellVal)}</textarea>
                      </td>
                      <td class="kv-status-col">
                        <span class="kv-status-btn status-${st}">${escapeHtml(st)}</span>
                      </td>
                    </tr>`;
                })
                .join("");

              const addBtn = rIdx === rows.length - 1
                ? `<button type="button" class="btn btn-secondary btn-sm t-add-row" data-tidx="${tIdx}">+ Add row</button>`
                : "";

              return `
                <div class="ext-section-block">
                  <div style="display:flex;justify-content:space-between;align-items:center;margin:4px 0;">
                    <span class="ext-section-title" style="margin:0;">${escapeHtml(rowHeading)}</span>
                    <div class="btn-group">
                      ${addBtn}
                      <button type="button" class="btn btn-ghost btn-sm t-del-row" data-tidx="${tIdx}" data-ridx="${rIdx}" title="Remove row">Remove row</button>
                    </div>
                  </div>
                  <table class="kv-table">
                    <thead>
                      <tr>
                        <th class="kv-label-col">Label</th>
                        <th class="kv-val-col">Value</th>
                        <th class="kv-status-col">Status</th>
                      </tr>
                    </thead>
                    <tbody>${kvRowsHtml}</tbody>
                  </table>
                </div>`;
            })
            .join("");
        })
        .join("");

      return `
        <article class="ext-page-card">
          <div class="ext-page-header">
            <h3>Page ${pno} &mdash; ${escapeHtml(pTitle)}</h3>
          </div>
          ${sectionsHtml}
          ${tablesHtml}
        </article>`;
    })
    .join("");

  // Field listeners
  container.querySelectorAll(".f-label-input").forEach((inp) => {
    inp.oninput = () => {
      autoSizeTextarea(inp);
      workingExtracted.fields[Number(inp.dataset.fidx)].original_label = inp.value;
      setDirty(true);
    };
  });

  container.querySelectorAll(".f-value-input").forEach((inp) => {
    inp.oninput = () => {
      autoSizeTextarea(inp);
      const idx = Number(inp.dataset.fidx);
      const val = inp.value;
      workingExtracted.fields[idx].raw_value = val;
      if (val.trim() && !["unclear", "[unclear]", "illegible"].includes(val.trim().toLowerCase())) {
        workingExtracted.fields[idx].uncertain = false;
      }
      setDirty(true);
    };
    inp.onchange = () => renderExtractedSectionsView();
  });

  container.querySelectorAll(".f-unclear-chk").forEach((chk) => {
    chk.onchange = () => {
      const idx = Number(chk.dataset.fidx);
      workingExtracted.fields[idx].uncertain = chk.checked;
      if (chk.checked && !String(workingExtracted.fields[idx].raw_value || "").trim()) {
        workingExtracted.fields[idx].raw_value = "unclear";
      }
      setDirty(true);
      renderExtractedSectionsView();
    };
  });

  // Table listeners (column header rename syncs across all one-by-one row views)
  container.querySelectorAll(".t-col-input").forEach((inp) => {
    inp.oninput = () => {
      autoSizeTextarea(inp);
      const tIdx = Number(inp.dataset.tidx);
      const cIdx = Number(inp.dataset.cidx);
      const oldCol = workingExtracted.tables[tIdx].columns[cIdx];
      const newCol = inp.value;
      workingExtracted.tables[tIdx].columns[cIdx] = newCol;
      for (const r of workingExtracted.tables[tIdx].rows || []) {
        if (r && !Array.isArray(r) && oldCol in r && newCol !== oldCol) {
          r[newCol] = r[oldCol];
          delete r[oldCol];
        }
      }
      container.querySelectorAll(`.t-col-input[data-tidx="${tIdx}"][data-cidx="${cIdx}"]`).forEach((peer) => {
        if (peer !== inp) {
          peer.value = newCol;
          autoSizeTextarea(peer);
        }
      });
      setDirty(true);
    };
  });

  container.querySelectorAll(".t-cell-input").forEach((inp) => {
    inp.oninput = () => {
      autoSizeTextarea(inp);
      const tIdx = Number(inp.dataset.tidx);
      const rIdx = Number(inp.dataset.ridx);
      const cIdx = Number(inp.dataset.cidx);
      const tbl = workingExtracted.tables[tIdx];
      const row = tbl.rows[rIdx];
      if (Array.isArray(row)) {
        row[cIdx] = inp.value;
      } else if (row && typeof row === "object") {
        row[tbl.columns[cIdx]] = inp.value;
      }
      setDirty(true);
    };
    inp.onchange = () => renderExtractedSectionsView();
  });

  container.querySelectorAll(".t-add-row").forEach((btn) => {
    btn.onclick = () => {
      const tIdx = Number(btn.dataset.tidx);
      const tbl = workingExtracted.tables[tIdx];
      tbl.rows = tbl.rows || [];
      tbl.rows.push((tbl.columns || []).map(() => ""));
      setDirty(true);
      renderExtractedSectionsView();
    };
  });

  container.querySelectorAll(".t-del-row").forEach((btn) => {
    btn.onclick = () => {
      const tIdx = Number(btn.dataset.tidx);
      const rIdx = Number(btn.dataset.ridx);
      workingExtracted.tables[tIdx].rows.splice(rIdx, 1);
      setDirty(true);
      renderExtractedSectionsView();
    };
  });

  autoSizeAllTextareas(container);
  requestAnimationFrame(() => autoSizeAllTextareas(container));
}

function updateDocumentExportLinks(batchId, docId) {
  const ready = Boolean(batchId && docId);
  const encB = encodeURIComponent(batchId || "");
  const encD = encodeURIComponent(docId || "");
  $("btnExportDocXlsx").classList.toggle("hidden", !ready);
  $("btnExportDocCsv").classList.toggle("hidden", !ready);
  $("btnExportDocJson").classList.toggle("hidden", !ready);
  if (ready) {
    $("btnExportDocXlsx").href = `/api/batches/${encB}/result/${encD}/export/xlsx`;
    $("btnExportDocCsv").href = `/api/batches/${encB}/result/${encD}/export/csv`;
    $("btnExportDocJson").href = `/api/batches/${encB}/result/${encD}/export/json`;
  }
}

async function selectDocument(docId) {
  currentDocId = docId;
  syncUrl(currentBatch ? currentBatch.batch_id : "", docId);
  showAlert("");

  const item = (currentBatch.items || []).find((it) => it.file_id === docId);
  if (!item) return;

  $("viewerTitle").textContent = item.relative_path || item.file_id;
  $("viewerSub").textContent = `${item.page_count} page(s)`;
  $("docStatusBadge").textContent = item.status;
  $("docStatusBadge").className = `badge ${statusBadgeClass(item.status)}`;

  currentPages = Array.isArray(item.pages) && item.pages.length
    ? item.pages
    : Array.from({ length: Math.max(1, item.page_count || 1) }, (_, idx) => ({
        file_id: item.file_id,
        page_idx: idx,
        page_url: `/api/files/${item.file_id}/page/${idx}`,
      }));
  showViewerPage(0);

  updateDocumentExportLinks(currentBatch.batch_id, docId);

  const resResp = await fetch(
    `/api/batches/${encodeURIComponent(currentBatch.batch_id)}/result/${encodeURIComponent(docId)}`
  );

  if (!resResp.ok) {
    currentResult = null;
    workingExtracted = null;
    $("docTitleInline").textContent = "";
    $("extractedContainer").innerHTML = `<div class="alert alert-warn">Extraction status is <strong>${escapeHtml(item.status)}</strong>. ${escapeHtml(item.error || "Result not ready yet.")}</div>`;
    $("btnAddField").disabled = true;
    $("btnSaveCorrections").disabled = true;
    $("btnMarkReviewed").disabled = true;
    setDirty(false);
    populateDocSelect();
    return;
  }

  currentResult = await resResp.json();
  if (Array.isArray(currentResult.pages) && currentResult.pages.length) {
    currentPages = currentResult.pages;
    showViewerPage(0);
  }

  const effectiveRaw = currentResult.corrected_extracted || currentResult.extracted || { document_title: "", fields: [], tables: [] };
  workingExtracted = flattenExtractedDoc(effectiveRaw);
  $("docTitleInline").textContent = workingExtracted.document_title || "";

  renderExtractedSectionsView();

  $("btnAddField").disabled = false;
  $("btnSaveCorrections").disabled = false;
  $("btnMarkReviewed").disabled = item.status === "failed";
  setDirty(false);
  populateDocSelect();
}

async function loadBatch(batchId, preferredDocId = null) {
  if (!batchId) return;
  const res = await fetch(`/api/batches/${encodeURIComponent(batchId)}`);
  if (!res.ok) {
    showAlert(`Batch ${batchId} not found.`);
    return;
  }
  currentBatch = await res.json();

  const encB = encodeURIComponent(batchId);
  $("btnExportBatchXlsx").href = `/api/batches/${encB}/export/xlsx`;
  $("btnExportBatchCsv").href = `/api/batches/${encB}/export/csv`;
  $("btnExportBatchJson").href = `/api/batches/${encB}/export/json`;
  $("btnExportBatchXlsx").classList.remove("hidden");
  $("btnExportBatchCsv").classList.remove("hidden");
  $("btnExportBatchJson").classList.remove("hidden");

  const items = activeReviewItems();
  let targetDocId = preferredDocId && items.some((it) => it.file_id === preferredDocId) ? preferredDocId : null;
  if (!targetDocId && items.length) {
    const needs = items.find((it) => it.status === "review_required");
    targetDocId = (needs || items[0]).file_id;
  }

  populateDocSelect();
  if (targetDocId) {
    await selectDocument(targetDocId);
  }
}

async function saveCorrections(markReviewed = false) {
  if (!currentBatch || !currentDocId || !workingExtracted) return;
  showAlert("");

  const resp = await fetch(
    `/api/batches/${encodeURIComponent(currentBatch.batch_id)}/result/${encodeURIComponent(currentDocId)}/correct`,
    {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({
        corrected_extracted: workingExtracted,
        actor: "reviewer",
        reason: $("fReviewNote").value.trim(),
        mark_reviewed: Boolean(markReviewed),
      }),
    }
  );
  if (!resp.ok) {
    const err = await resp.json().catch(() => ({ detail: "Failed to save changes." }));
    showAlert(err.detail || "Failed to save changes.");
    return;
  }
  setDirty(false);
  $("fReviewNote").value = "";
  await loadBatch(currentBatch.batch_id, currentDocId);
  showAlert(markReviewed ? "Saved and marked as reviewed." : "Changes saved.", "success");
}

async function markCurrentReviewed() {
  if (!currentBatch || !currentDocId) return;
  if (isDirty) {
    await saveCorrections(true);
    return;
  }
  showAlert("");
  const resp = await fetch(
    `/api/batches/${encodeURIComponent(currentBatch.batch_id)}/result/${encodeURIComponent(currentDocId)}/mark-reviewed`,
    {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({
        actor: "reviewer",
        reason: $("fReviewNote").value.trim(),
      }),
    }
  );
  if (!resp.ok) {
    const err = await resp.json().catch(() => ({ detail: "Failed to mark document reviewed." }));
    showAlert(err.detail || "Failed to mark document reviewed.");
    return;
  }
  $("fReviewNote").value = "";
  await loadBatch(currentBatch.batch_id, currentDocId);
  showAlert("Document marked as reviewed.", "success");
}

async function init() {
  const params = new URLSearchParams(window.location.search);
  const urlBatch = params.get("batch_id");
  const urlDoc = params.get("document_id") || params.get("file_id");
  if (urlBatch) {
    await loadBatch(urlBatch, urlDoc);
  }

  $("docSelect").onchange = async (e) => {
    if (!e.target.value) return;
    if (!confirmIfDirty()) {
      e.target.value = currentDocId || "";
      return;
    }
    await selectDocument(e.target.value);
  };

  $("btnPrevDoc").onclick = () => {
    const list = filteredItems();
    const idx = list.findIndex((it) => it.file_id === currentDocId);
    if (idx > 0 && confirmIfDirty()) selectDocument(list[idx - 1].file_id);
  };

  $("btnNextDoc").onclick = () => {
    const list = filteredItems();
    const idx = list.findIndex((it) => it.file_id === currentDocId);
    if (idx >= 0 && idx < list.length - 1 && confirmIfDirty()) selectDocument(list[idx + 1].file_id);
  };

  document.querySelectorAll(".filter-tab").forEach((btn) => {
    btn.onclick = () => {
      document.querySelectorAll(".filter-tab").forEach((b) => b.classList.remove("active"));
      btn.classList.add("active");
      activeFilter = btn.dataset.filter;
      populateDocSelect();
      const list = filteredItems();
      if (list.length && !list.some((it) => it.file_id === currentDocId) && confirmIfDirty()) {
        selectDocument(list[0].file_id);
      }
    };
  });

  $("btnDocPrevPage").onclick = () => showViewerPage(currentPageIdx - 1);
  $("btnDocNextPage").onclick = () => showViewerPage(currentPageIdx + 1);
  $("btnZoomIn").onclick = () => {
    zoomModeFit = false;
    zoomPct = Math.min(260, zoomPct + 25);
    applyZoom();
  };
  $("btnZoomOut").onclick = () => {
    zoomModeFit = false;
    zoomPct = Math.max(50, zoomPct - 25);
    applyZoom();
  };
  $("btnZoomReset").onclick = () => {
    zoomModeFit = true;
    zoomPct = 100;
    applyZoom();
  };

  $("btnAddField").onclick = () => {
    if (!workingExtracted) return;
    workingExtracted.fields = workingExtracted.fields || [];
    workingExtracted.fields.push({
      field_key: "",
      original_label: `Field ${workingExtracted.fields.length + 1}`,
      raw_value: "",
      normalized_value: "",
      mapping_status: "blank",
      source_page: currentPageIdx + 1,
      section: "General",
      field_type: "text",
      uncertain: false,
    });
    setDirty(true);
    renderExtractedSectionsView();
  };

  $("btnSaveCorrections").onclick = () => saveCorrections(false);
  $("btnMarkReviewed").onclick = markCurrentReviewed;

  window.addEventListener("resize", () => autoSizeAllTextareas());

  window.addEventListener("beforeunload", (e) => {
    if (isDirty) {
      e.preventDefault();
      e.returnValue = "";
    }
  });
}

init();

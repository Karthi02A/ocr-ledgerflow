from __future__ import annotations

import asyncio
import copy
import csv
import io
import json
import os
import threading
import time
import uuid
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Optional

from engine.general_extractor import get_env_model_config, run_env_extraction
from engine.grouper import (
    GROUPING_AUDIT_FILE,
    UPLOAD_INDEX_FILE,
    VOUCHER_GROUPS_DIR,
    _safe_child_path,
    commit_staged_uploads,
    get_voucher_audit_events,
    update_voucher_status,
    validate_safe_id,
)
from engine.normalizer import normalize_field_value, to_snake_case
from engine.transaction_grouping import (
    PRIMARY_ACCOUNTING_ROLES,
    classify_page_role,
    consolidate_transaction_pages,
)

BATCHES_DIR = Path("data") / "batches"
UPLOAD_DIR = Path("data") / "uploads"
CORRECTION_AUDIT_FILE = Path("data") / "correction_audit.jsonl"
BATCHES_DIR.mkdir(parents=True, exist_ok=True)
_REVIEW_LOCK = threading.RLock()


# In-memory registry of active/recent batches (mirrored to disk)
_BATCHES: dict[str, dict[str, Any]] = {}
_TASKS: dict[str, asyncio.Task] = {}


def _manifest_path(batch_id: str) -> Path:
    validate_safe_id(batch_id, "batch_id")
    return _safe_child_path(BATCHES_DIR, batch_id, "manifest.json")


def _result_path(batch_id: str, file_id: str) -> Path:
    validate_safe_id(batch_id, "batch_id")
    validate_safe_id(file_id, "file_id")
    return _safe_child_path(BATCHES_DIR, batch_id, "results", f"{file_id}.json")


def _atomic_write_json(path: Path, data: Any) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(f".{path.name}.{uuid.uuid4().hex[:8]}.tmp")
    try:
        tmp.write_text(json.dumps(data, indent=2), encoding="utf-8")
        os.replace(tmp, path)
    except Exception:
        if tmp.exists():
            tmp.unlink(missing_ok=True)
        raise


def _save_manifest(batch: dict[str, Any]) -> None:
    _atomic_write_json(_manifest_path(batch["batch_id"]), _public_batch_view(batch))


def get_batch(batch_id: str) -> Optional[dict[str, Any]]:
    validate_safe_id(batch_id, "batch_id")
    if batch_id in _BATCHES:
        batch = _BATCHES[batch_id]
    else:
        p = _manifest_path(batch_id)
        if not p.exists():
            return None
        batch = json.loads(p.read_text(encoding="utf-8"))
        _BATCHES[batch_id] = batch

    # Compute live elapsed time if still running
    if batch["status"] == "running" and batch.get("_t0"):
        batch["total_elapsed_ms"] = round((time.perf_counter() - batch["_t0"]) * 1000, 1)
    return _public_batch_view(batch)


def _public_batch_view(batch: dict[str, Any]) -> dict[str, Any]:
    return {k: v for k, v in batch.items() if not k.startswith("_")}


def get_voucher_result(batch_id: str, file_id: str) -> Optional[dict[str, Any]]:
    rp = _result_path(batch_id, file_id)
    if not rp.exists():
        return None
    return json.loads(rp.read_text(encoding="utf-8"))


def _load_isolated_pages(file_id: str, upload_dir: Path = UPLOAD_DIR) -> list[bytes]:
    """Load ONLY the pages belonging to this exact file_id."""
    validate_safe_id(file_id, "file_id")
    folder = _safe_child_path(upload_dir, file_id)
    if not folder.exists():
        raise FileNotFoundError(f"Upload folder missing for {file_id}")
    pages = sorted(folder.glob("page_*.jpg"))
    if not pages:
        raise FileNotFoundError(f"No page images found for {file_id}")
    return [p.read_bytes() for p in pages]


def load_batch_item_pages(item: dict[str, Any], upload_dir: Path = UPLOAD_DIR) -> list[bytes]:
    """Load ordered pages for either a VoucherGroup (`pages` refs) or legacy `file_id` item."""
    page_refs = item.get("pages")
    if isinstance(page_refs, list) and page_refs:
        loaded: list[bytes] = []
        for ref in page_refs:
            fid = validate_safe_id(str(ref.get("file_id", "")), "file_id")
            pidx = ref.get("page_idx")
            if isinstance(pidx, bool) or not isinstance(pidx, int) or pidx < 0:
                raise ValueError(f"Invalid page_idx: {pidx!r}")
            page_path = _safe_child_path(upload_dir, fid, f"page_{pidx}.jpg")
            if not page_path.exists():
                raise FileNotFoundError(f"Page missing: {fid}/page_{pidx}.jpg")
            loaded.append(page_path.read_bytes())
        return loaded
    return _load_isolated_pages(item["file_id"], upload_dir=upload_dir)


_COMPLETED_ITEM_STATUSES = {"extracted", "review_required", "reviewed", "approved", "done"}


def _recompute_batch_counts(batch: dict[str, Any]) -> dict[str, int]:
    all_items = batch.get("items") or []
    items = [it for it in all_items if not it.get("consolidated_into") and not it.get("split_into")]
    completed = sum(1 for it in items if it.get("status") in _COMPLETED_ITEM_STATUSES)
    errors = sum(1 for it in items if it.get("status") == "failed")
    interrupted = sum(1 for it in items if it.get("status") == "interrupted")
    done_latencies = [it["latency_ms"] for it in items if it.get("latency_ms") is not None]
    batch["completed_count"] = completed
    batch["error_count"] = errors
    batch["interrupted_count"] = interrupted
    batch["avg_latency_ms"] = round(sum(done_latencies) / len(done_latencies), 1) if done_latencies else 0.0
    return {"completed": completed, "errors": errors, "interrupted": interrupted}


async def _process_one_item(
    batch: dict[str, Any],
    item: dict[str, Any],
    sem: asyncio.Semaphore,
    lock: asyncio.Lock,
    upload_dir: Path = UPLOAD_DIR,
    groups_dir: Path = VOUCHER_GROUPS_DIR,
    audit_path: Path = GROUPING_AUDIT_FILE,
) -> None:
    file_id = item["file_id"]
    voucher_id = item.get("voucher_id")
    rp = _result_path(batch["batch_id"], file_id)
    async with sem:
        # Idempotency guard: never rerun or duplicate already-completed item results
        if item.get("status") in _COMPLETED_ITEM_STATUSES and rp.exists():
            return

        async with lock:
            item["status"] = "processing"
            item["started_at"] = datetime.now(timezone.utc).isoformat()
            item["error"] = None
            _save_manifest(batch)
        if voucher_id:
            update_voucher_status(voucher_id, "processing", groups_dir=groups_dir, audit_path=audit_path)
        t_item = time.perf_counter()

        try:
            pages = load_batch_item_pages(item, upload_dir=upload_dir)
            res = await run_env_extraction(
                page_jpegs=pages,
                file_id=file_id,
                keys=[],
                extra_instructions="",
                expected_values=None,
                doc_type="auto",
            )
            if isinstance(res.get("extracted"), dict) and isinstance(res["extracted"].get("pages"), list) and len(res["extracted"]["pages"]) > 1:
                res["extracted"] = consolidate_extracted_payload(res["extracted"], document_id=file_id)
            # Tag result strictly with its own item ID & label to prevent any mismatch
            res["filename"] = item["relative_path"]
            res["page_count"] = len(pages)
            if item.get("pages"):
                res["pages"] = item["pages"]
            else:
                res["pages"] = [
                    {"file_id": file_id, "page_idx": idx, "page_url": f"/api/files/{file_id}/page/{idx}"}
                    for idx in range(len(pages))
                ]
            if voucher_id:
                res["voucher_id"] = voucher_id

            _atomic_write_json(rp, res)

            item["latency_ms"] = res.get("latency_ms", round((time.perf_counter() - t_item) * 1000, 1))
            item["input_tokens"] = res.get("input_tokens", 0)
            item["output_tokens"] = res.get("output_tokens", 0)
            item["error"] = res.get("error")
            if res.get("error"):
                item["status"] = "failed"
            else:
                ext_rev = bool((res.get("extracted") or {}).get("review_required"))
                item["status"] = "review_required" if ext_rev else "extracted"
        except Exception as exc:
            item["latency_ms"] = round((time.perf_counter() - t_item) * 1000, 1)
            item["error"] = f"{type(exc).__name__}: {exc}"
            item["status"] = "failed"

        if voucher_id:
            update_voucher_status(
                voucher_id,
                item["status"],
                reason=item.get("error") or "",
                groups_dir=groups_dir,
                audit_path=audit_path,
            )

        item["finished_at"] = datetime.now(timezone.utc).isoformat()

        async with lock:
            _recompute_batch_counts(batch)
            if batch.get("_t0"):
                batch["total_elapsed_ms"] = round((time.perf_counter() - batch["_t0"]) * 1000, 1)
            _save_manifest(batch)


async def _run_batch_worker(
    batch_id: str,
    upload_dir: Path = UPLOAD_DIR,
    groups_dir: Path = VOUCHER_GROUPS_DIR,
    audit_path: Path = GROUPING_AUDIT_FILE,
) -> None:
    batch = _BATCHES[batch_id]
    concurrency = max(1, int(batch.get("concurrency", 1)))
    sem = asyncio.Semaphore(concurrency)
    lock = asyncio.Lock()

    try:
        pending_items = [
            item
            for item in batch["items"]
            if item.get("status") == "queued"
        ]
        tasks = [
            asyncio.create_task(
                _process_one_item(
                    batch,
                    item,
                    sem,
                    lock,
                    upload_dir=upload_dir,
                    groups_dir=groups_dir,
                    audit_path=audit_path,
                )
            )
            for item in pending_items
        ]
        if tasks:
            await asyncio.gather(*tasks)

        _recompute_batch_counts(batch)
        batch["status"] = "interrupted" if batch.get("interrupted_count", 0) > 0 else "completed"
        batch["finished_at"] = datetime.now(timezone.utc).isoformat()
        if batch.get("_t0"):
            batch["total_elapsed_ms"] = round((time.perf_counter() - batch["_t0"]) * 1000, 1)
        _save_manifest(batch)
    finally:
        _TASKS.pop(batch_id, None)


def recover_interrupted_batches(
    *,
    batches_dir: Optional[Path] = None,
    groups_dir: Optional[Path] = None,
    audit_path: Optional[Path] = None,
) -> list[dict[str, Any]]:
    """
    Recover batches left in `running` state after a server restart.
    Preserves already-completed results on disk and marks unfinished items as `interrupted`
    (never marking unfinished items as completed).
    """
    b_dir = batches_dir or BATCHES_DIR
    g_dir = groups_dir or VOUCHER_GROUPS_DIR
    a_path = audit_path or GROUPING_AUDIT_FILE
    if not b_dir.exists():
        return []

    recovered: list[dict[str, Any]] = []
    now_iso = datetime.now(timezone.utc).isoformat()

    for mpath in sorted(b_dir.glob("b_*/manifest.json")):
        try:
            data = json.loads(mpath.read_text(encoding="utf-8"))
        except Exception:
            continue

        batch_id = data.get("batch_id")
        if not batch_id or data.get("status") != "running":
            continue

        task = _TASKS.get(batch_id)
        if task is not None and not task.done():
            continue

        for item in data.get("items") or []:
            fid = item.get("file_id")
            vid = item.get("voucher_id")
            rp = _safe_child_path(b_dir, batch_id, "results", f"{fid}.json") if fid else None
            st = item.get("status")

            if st in _COMPLETED_ITEM_STATUSES:
                continue

            if rp and rp.exists():
                try:
                    res = json.loads(rp.read_text(encoding="utf-8"))
                except Exception:
                    res = None
                if isinstance(res, dict) and res.get("extracted") and not res.get("error"):
                    ext_rev = bool((res.get("extracted") or {}).get("review_required"))
                    item["status"] = "review_required" if ext_rev else "extracted"
                    item["latency_ms"] = item.get("latency_ms") or res.get("latency_ms")
                    item["input_tokens"] = item.get("input_tokens") or res.get("input_tokens", 0)
                    item["output_tokens"] = item.get("output_tokens") or res.get("output_tokens", 0)
                    item["error"] = None
                    item["finished_at"] = item.get("finished_at") or res.get("created_at") or now_iso
                    if vid:
                        update_voucher_status(str(vid), item["status"], groups_dir=g_dir, audit_path=a_path)
                    continue
                if isinstance(res, dict) and res.get("error"):
                    item["status"] = "failed"
                    item["error"] = res.get("error")
                    item["finished_at"] = item.get("finished_at") or now_iso
                    if vid:
                        update_voucher_status(str(vid), "failed", reason=str(item["error"]), groups_dir=g_dir, audit_path=a_path)
                    continue

            if st in ("queued", "processing", None, ""):
                item["status"] = "interrupted"
                item["error"] = "Interrupted by server restart; ready for retry."
                item["finished_at"] = None
                if vid:
                    update_voucher_status(
                        str(vid),
                        "interrupted",
                        reason="Interrupted by server restart",
                        groups_dir=g_dir,
                        audit_path=a_path,
                    )

        counts = _recompute_batch_counts(data)
        data["status"] = "interrupted" if counts["interrupted"] > 0 else "completed"
        if data["status"] == "completed" and not data.get("finished_at"):
            data["finished_at"] = now_iso
        history = data.setdefault("recovery_history", [])
        history.append(
            {
                "action": "startup_recovery",
                "timestamp": now_iso,
                "previous_status": "running",
                "new_status": data["status"],
                **counts,
            }
        )
        _atomic_write_json(mpath, data)
        _BATCHES[batch_id] = data
        recovered.append(
            {
                "batch_id": batch_id,
                "status": data["status"],
                **counts,
            }
        )

    return recovered


def retry_interrupted_batch(
    batch_id: str,
    *,
    include_failed: bool = False,
    upload_dir: Path = UPLOAD_DIR,
    groups_dir: Path = VOUCHER_GROUPS_DIR,
    audit_path: Path = GROUPING_AUDIT_FILE,
) -> dict[str, Any]:
    """Safely resume an interrupted batch without rerunning already-completed documents."""
    validate_safe_id(batch_id, "batch_id")
    task = _TASKS.get(batch_id)
    if task is not None and not task.done():
        raise ValueError(f"Batch {batch_id} is already running.")

    batch = _BATCHES.get(batch_id)
    if batch is None:
        mp = _manifest_path(batch_id)
        if not mp.exists():
            raise FileNotFoundError(f"Batch not found: {batch_id}")
        batch = json.loads(mp.read_text(encoding="utf-8"))
        _BATCHES[batch_id] = batch

    retry_statuses = {"interrupted", "queued", "processing"}
    if include_failed:
        retry_statuses.add("failed")

    now_iso = datetime.now(timezone.utc).isoformat()
    retried_ids: list[str] = []

    for item in batch.get("items") or []:
        fid = item.get("file_id")
        st = item.get("status")
        if st in _COMPLETED_ITEM_STATUSES:
            continue

        rp = _result_path(batch_id, str(fid)) if fid else None
        if rp and rp.exists():
            try:
                res = json.loads(rp.read_text(encoding="utf-8"))
            except Exception:
                res = None
            if isinstance(res, dict) and res.get("extracted") and not res.get("error"):
                ext_rev = bool((res.get("extracted") or {}).get("review_required"))
                item["status"] = "review_required" if ext_rev else "extracted"
                item["error"] = None
                continue

        if st in retry_statuses:
            item["status"] = "queued"
            item["error"] = None
            item["finished_at"] = None
            if item.get("voucher_id"):
                update_voucher_status(str(item["voucher_id"]), "queued", groups_dir=groups_dir, audit_path=audit_path)
            retried_ids.append(str(fid))

    counts = _recompute_batch_counts(batch)
    if not retried_ids:
        batch["status"] = "completed"
        batch["finished_at"] = batch.get("finished_at") or now_iso
        _save_manifest(batch)
        return _public_batch_view(batch)

    batch["status"] = "running"
    batch["finished_at"] = None
    batch["_t0"] = time.perf_counter()
    batch.setdefault("recovery_history", []).append(
        {
            "action": "retry_started",
            "timestamp": now_iso,
            "retried_file_ids": retried_ids,
            "preserved_completed": counts["completed"],
        }
    )
    _save_manifest(batch)
    _TASKS[batch_id] = asyncio.create_task(
        _run_batch_worker(
            batch_id,
            upload_dir=upload_dir,
            groups_dir=groups_dir,
            audit_path=audit_path,
        )
    )
    return _public_batch_view(batch)


def start_batch(
    files: list[dict[str, Any]],
    *,
    upload_dir: Path = UPLOAD_DIR,
    groups_dir: Path = VOUCHER_GROUPS_DIR,
    audit_path: Path = GROUPING_AUDIT_FILE,
    index_path: Path = UPLOAD_INDEX_FILE,
) -> dict[str, Any]:
    if not files:
        raise ValueError("No files or voucher groups provided to start batch.")

    cfg = get_env_model_config()
    batch_id = f"b_{uuid.uuid4().hex[:8]}"
    now_iso = datetime.now(timezone.utc).isoformat()

    committed_file_ids: list[str] = []
    items: list[dict[str, Any]] = []
    for idx, f in enumerate(files):
        vid = f.get("voucher_id")
        if vid:
            validate_safe_id(str(vid), "voucher_id")
        raw_fid = vid or f.get("file_id")
        item_id = validate_safe_id(str(raw_fid), "file_id")
        pages = f.get("pages")
        if isinstance(pages, list) and pages:
            for p in pages:
                if p.get("file_id"):
                    committed_file_ids.append(str(p["file_id"]))
        elif f.get("file_id"):
            committed_file_ids.append(str(f["file_id"]))
        page_count = len(pages) if isinstance(pages, list) and pages else int(f.get("page_count", 1))
        label = f.get("label") or f.get("relative_path") or f.get("filename") or item_id

        if vid:
            update_voucher_status(str(vid), "queued", groups_dir=groups_dir, audit_path=audit_path)

        items.append(
            {
                "index": idx,
                "file_id": item_id,
                "voucher_id": vid,
                "pages": pages,
                "filename": f.get("filename", label),
                "relative_path": label,
                "page_count": page_count,
                "status": "queued",
                "latency_ms": None,
                "input_tokens": 0,
                "output_tokens": 0,
                "error": None,
                "started_at": None,
                "finished_at": None,
            }
        )

    batch: dict[str, Any] = {
        "batch_id": batch_id,
        "provider": cfg["provider"],
        "model_id": cfg["model_id"],
        "concurrency": cfg["batch_concurrency"],
        "status": "running",
        "total_files": len(items),
        "total_images": sum(it["page_count"] for it in items),
        "completed_count": 0,
        "error_count": 0,
        "avg_latency_ms": 0.0,
        "total_elapsed_ms": 0.0,
        "started_at": now_iso,
        "finished_at": None,
        "items": items,
        "_t0": time.perf_counter(),
    }

    commit_staged_uploads(committed_file_ids, index_path=index_path)

    _BATCHES[batch_id] = batch
    _save_manifest(batch)
    _TASKS[batch_id] = asyncio.create_task(
        _run_batch_worker(
            batch_id,
            upload_dir=upload_dir,
            groups_dir=groups_dir,
            audit_path=audit_path,
        )
    )
    return _public_batch_view(batch)


def export_batch_json(batch_id: str) -> Optional[dict[str, Any]]:
    batch = get_batch(batch_id)
    if not batch:
        return None
    outputs = {}
    reviewed_count = 0
    for item in batch["items"]:
        res = get_voucher_result(batch_id, item["file_id"])
        if item.get("status") in ("reviewed", "approved"):
            reviewed_count += 1
        entry = {
            "file_id": item["file_id"],
            "voucher_id": item.get("voucher_id"),
            "status": item["status"],
            "latency_ms": item["latency_ms"],
            "extracted": res.get("extracted") if res else None,
            "corrected_extracted": res.get("corrected_extracted") if res else None,
            "reviewed_snapshot": res.get("reviewed_snapshot") if res else None,
            "review_history": res.get("review_history", []) if res else [],
            "error": item.get("error"),
        }
        if res and "proposed_accounting" in res:
            entry["proposed_accounting"] = res.get("proposed_accounting")
        outputs[item["relative_path"]] = entry
    return {
        "batch_id": batch_id,
        "provider": batch["provider"],
        "model_id": batch["model_id"],
        "total_files": batch["total_files"],
        "total_images": batch["total_images"],
        "completed_count": batch["completed_count"],
        "reviewed_count": reviewed_count,
        "error_count": batch["error_count"],
        "avg_latency_ms": batch["avg_latency_ms"],
        "total_elapsed_ms": batch["total_elapsed_ms"],
        "files": outputs,
    }


def export_batch_document_results(batch_id: str, file_id: Optional[str] = None) -> list[dict[str, Any]]:
    """Return normalized document result dicts for CSV/XLSX/JSON exports."""
    batch = get_batch(batch_id)
    if not batch:
        return []
    docs: list[dict[str, Any]] = []
    for item in batch.get("items") or []:
        if file_id and item.get("file_id") != file_id:
            continue
        res = get_voucher_result(batch_id, item["file_id"])
        if not res:
            continue
        doc = copy.deepcopy(res)
        doc.setdefault("file_id", item["file_id"])
        doc.setdefault("filename", item.get("relative_path") or item.get("filename") or item["file_id"])
        doc["status"] = item.get("status", "extracted")
        docs.append(doc)
    return docs


def list_batches(batches_dir: Path = BATCHES_DIR) -> list[dict[str, Any]]:
    """List persisted batches sorted newest-first."""
    if not batches_dir.exists():
        return []
    summaries: list[dict[str, Any]] = []
    for mpath in batches_dir.glob("b_*/manifest.json"):
        try:
            data = json.loads(mpath.read_text(encoding="utf-8"))
        except Exception:
            continue
        summaries.append(
            {
                "batch_id": data.get("batch_id"),
                "status": data.get("status"),
                "provider": data.get("provider"),
                "model_id": data.get("model_id"),
                "total_files": data.get("total_files", 0),
                "total_images": data.get("total_images", 0),
                "completed_count": data.get("completed_count", 0),
                "error_count": data.get("error_count", 0),
                "started_at": data.get("started_at"),
                "finished_at": data.get("finished_at"),
            }
        )
    summaries.sort(key=lambda b: b.get("started_at") or "", reverse=True)
    return summaries


def _extract_fields_and_tables(doc: dict[str, Any]) -> tuple[list[dict[str, Any]], list[dict[str, Any]], str]:
    """Flatten fields, tables, and raw OCR text from either multi-page `pages[]` or flat document dict."""
    if not isinstance(doc, dict):
        return [], [], ""
    pages = doc.get("pages") if isinstance(doc.get("pages"), list) and doc.get("pages") else [doc]
    fields: list[dict[str, Any]] = []
    tables: list[dict[str, Any]] = []
    raw_texts: list[str] = []

    for p_idx, page in enumerate(pages, start=1):
        if not isinstance(page, dict):
            continue
        pno = int(page.get("source_page") or p_idx)
        p_raw = str((page.get("raw_ocr") or {}).get("raw_text") or page.get("raw_ocr_text") or "").strip()
        if p_raw:
            raw_texts.append(f"[Page {pno}]\n{p_raw}" if len(pages) > 1 else p_raw)

        if page.get("fields"):
            for fld in page.get("fields") or []:
                fcopy = dict(fld)
                fcopy.setdefault("source_page", pno)
                fields.append(fcopy)
        elif page.get("sections"):
            for sec in page.get("sections") or []:
                sname = str(sec.get("section_name") or "General")
                for fld in sec.get("fields") or []:
                    fcopy = dict(fld)
                    fcopy.setdefault("source_page", pno)
                    fcopy.setdefault("section", sname)
                    fields.append(fcopy)

        for t_idx, tbl in enumerate(page.get("tables") or [], start=1):
            tcopy = dict(tbl)
            tcopy.setdefault("source_page", pno)
            if "title" not in tcopy:
                tcopy["title"] = str(tcopy.get("table_name") or f"Table {t_idx}")
            if "columns" not in tcopy and "headers" in tcopy:
                tcopy["columns"] = list(tcopy.get("headers") or [])
            tables.append(tcopy)

    if doc.get("raw_ocr_text"):
        combined_raw = str(doc.get("raw_ocr_text"))
    else:
        combined_raw = "\n\n".join(raw_texts)
    return fields, tables, combined_raw


def _reannotate_extracted_document(
    edited: dict[str, Any],
    raw_extracted: Optional[dict[str, Any]] = None,
) -> dict[str, Any]:
    """
    Normalize a reviewer-edited generic extracted structure without mutating raw `extracted`.
    Preserves document_title, fields (including repeated labels, blank, and unclear values),
    tables (with headers, rows, and source_page), and original raw_ocr_text.
    """
    base = copy.deepcopy(edited if isinstance(edited, dict) else {})
    orig = raw_extracted if isinstance(raw_extracted, dict) else {}

    doc_title = str(base.get("document_title") or base.get("document_type") or orig.get("document_type") or "Scanned Document").strip()
    raw_fields_in, raw_tables_in, combined_raw = _extract_fields_and_tables(base)
    if not raw_fields_in and not isinstance(base.get("fields"), list) and not isinstance(base.get("pages"), list):
        raw_fields_in, _, orig_raw = _extract_fields_and_tables(orig)
        if not combined_raw:
            combined_raw = orig_raw
    if not raw_tables_in and not isinstance(base.get("tables"), list) and not isinstance(base.get("pages"), list):
        _, raw_tables_in, _ = _extract_fields_and_tables(orig)

    clean_fields: list[dict[str, Any]] = []
    uncertain_fields: list[str] = []
    blank_fields: list[str] = []
    key_counts: dict[str, int] = {}

    for idx, f in enumerate(raw_fields_in):
        if not isinstance(f, dict):
            continue
        orig_label = str(f.get("original_label") or f.get("label") or f.get("field_key") or f"Field {idx + 1}").strip()
        if not orig_label:
            orig_label = f"Field {idx + 1}"
        field_key = to_snake_case(orig_label) or f"field_{idx + 1}"
        key_counts[field_key] = key_counts.get(field_key, 0) + 1
        occ = key_counts[field_key]
        unique_key = field_key if occ == 1 else f"{field_key}_{occ}"

        raw_val = "" if f.get("raw_value") is None else str(f.get("raw_value")).strip()
        is_uncertain_flag = bool(f.get("uncertain", False)) or f.get("mapping_status") == "uncertain"
        lower_val = raw_val.lower()
        if is_uncertain_flag and not raw_val:
            raw_val = "unclear"
            lower_val = "unclear"

        is_unclear = is_uncertain_flag or lower_val in ("unclear", "[unclear]", "illegible", "[illegible]")
        try:
            source_page = max(1, int(f.get("source_page") or 1))
        except (TypeError, ValueError):
            source_page = 1
        section = str(f.get("section") or "General").strip() or "General"
        field_type = str(f.get("field_type") or "text").strip() or "text"

        if is_unclear:
            norm_val, norm_flags = raw_val or "unclear", ["uncertain_value"]
            mapping_status = "uncertain"
            uncertain_fields.append(unique_key)
        elif raw_val == "":
            norm_val, norm_flags = "", []
            mapping_status = "blank"
            blank_fields.append(unique_key)
        else:
            norm_val, norm_flags = normalize_field_value(orig_label, raw_val)
            mapping_status = "mapped"

        clean_fields.append(
            {
                "field_key": unique_key,
                "original_label": orig_label,
                "raw_value": raw_val,
                "normalized_value": norm_val,
                "normalization_flags": norm_flags,
                "mapping_status": mapping_status,
                "source_page": source_page,
                "section": section,
                "field_type": field_type,
                "uncertain": is_unclear,
                "original_raw_value": f.get("original_raw_value") if f.get("original_raw_value") is not None else raw_val,
            }
        )

    clean_tables: list[dict[str, Any]] = []
    for t_idx, tbl in enumerate(raw_tables_in):
        if not isinstance(tbl, dict):
            continue
        title = str(tbl.get("title") or tbl.get("table_name") or f"Table {t_idx + 1}").strip() or f"Table {t_idx + 1}"
        try:
            t_page = max(1, int(tbl.get("source_page") or 1))
        except (TypeError, ValueError):
            t_page = 1
        raw_cols = tbl.get("columns") if tbl.get("columns") is not None else tbl.get("headers")
        cols = [str(c).strip() for c in (raw_cols or [])]
        raw_rows = tbl.get("rows") or []
        norm_rows: list[Any] = []
        for r in raw_rows:
            if isinstance(r, list):
                row_vals = ["" if c is None else str(c) for c in r]
                if cols and len(row_vals) < len(cols):
                    row_vals.extend([""] * (len(cols) - len(row_vals)))
                norm_rows.append(row_vals)
            elif isinstance(r, dict):
                norm_rows.append({str(k): ("" if v is None else str(v)) for k, v in r.items()})
        if not cols and norm_rows and isinstance(norm_rows[0], dict):
            cols = list(norm_rows[0].keys())
        clean_tables.append(
            {
                "title": title,
                "source_page": t_page,
                "columns": cols,
                "rows": norm_rows,
            }
        )

    out_doc = {
        "document_title": doc_title,
        "document_type": str(base.get("document_type") or orig.get("document_type") or doc_title),
        "fields": clean_fields,
        "tables": clean_tables,
        "raw_ocr_text": combined_raw,
        "uncertain_fields": uncertain_fields,
        "blank_fields": blank_fields,
        "review_required": len(uncertain_fields) > 0,
    }
    for meta_key in (
        "document_id",
        "primary_role",
        "page_count",
        "document_count",
        "accounting_transaction_count",
        "supporting_documents",
    ):
        val = base.get(meta_key) if base.get(meta_key) is not None else orig.get(meta_key)
        if val is not None:
            out_doc[meta_key] = copy.deepcopy(val)
    return out_doc


def _compute_extracted_diffs(before: dict[str, Any], after: dict[str, Any]) -> list[dict[str, Any]]:
    """Compute granular field, title, and table diffs between two extracted document dicts."""
    diffs: list[dict[str, Any]] = []
    b = before if isinstance(before, dict) else {}
    a = after if isinstance(after, dict) else {}

    b_title = b.get("document_title") or b.get("document_type") or ""
    a_title = a.get("document_title") or a.get("document_type") or ""
    if b_title != a_title and b_title:
        diffs.append(
            {
                "field": "document_title",
                "previous_value": b_title,
                "new_value": a_title,
            }
        )

    b_raw_fields, b_tables, _ = _extract_fields_and_tables(b)
    a_raw_fields, a_tables, _ = _extract_fields_and_tables(a)

    def _index_fields(fld_list: list[dict[str, Any]]) -> list[tuple[str, dict[str, Any]]]:
        indexed: list[tuple[str, dict[str, Any]]] = []
        seen: dict[str, int] = {}
        for f in fld_list:
            if not isinstance(f, dict):
                continue
            pg = f.get("source_page", 1)
            sec = f.get("section") or "General"
            lbl = f.get("original_label") or f.get("field_key") or "field"
            sig = f"p{pg}::{sec}::{lbl}"
            seen[sig] = seen.get(sig, 0) + 1
            if seen[sig] > 1:
                sig = f"{sig}#{seen[sig]}"
            indexed.append((sig, f))
        return indexed

    b_fields = dict(_index_fields(b_raw_fields))
    a_fields = _index_fields(a_raw_fields)
    a_keys = {k for k, _ in a_fields}

    for sig, af in a_fields:
        bf = b_fields.get(sig)
        if bf is None:
            diffs.append(
                {
                    "field": f"{sig} (added)",
                    "previous_value": None,
                    "new_value": af.get("raw_value", ""),
                }
            )
        else:
            old_val = "" if bf.get("raw_value") is None else str(bf.get("raw_value"))
            new_val = "" if af.get("raw_value") is None else str(af.get("raw_value"))
            old_lbl = str(bf.get("original_label") or "")
            new_lbl = str(af.get("original_label") or "")
            old_unc = bool(bf.get("uncertain")) or bf.get("mapping_status") == "uncertain"
            new_unc = bool(af.get("uncertain")) or af.get("mapping_status") == "uncertain"
            if old_val != new_val or old_lbl != new_lbl or old_unc != new_unc:
                diffs.append(
                    {
                        "field": sig,
                        "previous_value": old_val,
                        "new_value": new_val,
                    }
                )

    for sig, bf in b_fields.items():
        if sig not in a_keys:
            diffs.append(
                {
                    "field": f"{sig} (removed)",
                    "previous_value": bf.get("raw_value", ""),
                    "new_value": None,
                }
            )

    max_t = max(len(b_tables), len(a_tables))
    for tidx in range(max_t):
        bt = b_tables[tidx] if tidx < len(b_tables) else None
        at = a_tables[tidx] if tidx < len(a_tables) else None
        tname = (at or bt or {}).get("title") or (at or bt or {}).get("table_name") or f"Table {tidx + 1}"
        if bt != at:
            diffs.append(
                {
                    "field": f"table[{tidx}]:{tname}",
                    "previous_value": bt,
                    "new_value": at,
                }
            )
    return diffs


def _append_correction_audit(
    *,
    batch_id: str,
    file_id: str,
    voucher_id: Optional[str],
    action: str,
    actor: str,
    reason: str = "",
    field_changes: Optional[list[dict[str, Any]]] = None,
    details: Optional[dict[str, Any]] = None,
    audit_path: Path = CORRECTION_AUDIT_FILE,
) -> dict[str, Any]:
    event = {
        "event_id": f"cevt_{uuid.uuid4().hex[:12]}",
        "timestamp": datetime.now(timezone.utc).isoformat(),
        "batch_id": batch_id,
        "file_id": file_id,
        "voucher_id": voucher_id,
        "action": action,
        "actor": (actor or "reviewer").strip() or "reviewer",
        "reason": reason.strip(),
        "field_changes": field_changes or [],
        "details": details or {},
    }
    audit_path.parent.mkdir(parents=True, exist_ok=True)
    with audit_path.open("a", encoding="utf-8") as fh:
        fh.write(json.dumps(event) + "\n")
    return event


def _commit_result_and_manifest_atomic(
    batch_id: str,
    file_id: str,
    new_res: dict[str, Any],
    batch: dict[str, Any],
) -> None:
    rp = _result_path(batch_id, file_id)
    mp = _manifest_path(batch_id)
    prev_res = rp.read_text(encoding="utf-8") if rp.exists() else None
    prev_man = mp.read_text(encoding="utf-8") if mp.exists() else None
    try:
        _atomic_write_json(rp, new_res)
        _atomic_write_json(mp, _public_batch_view(batch))
    except Exception:
        if prev_res is not None:
            rp.write_text(prev_res, encoding="utf-8")
        if prev_man is not None:
            mp.write_text(prev_man, encoding="utf-8")
        raise


def _load_batch_and_result_for_update(batch_id: str, file_id: str) -> tuple[dict[str, Any], dict[str, Any], dict[str, Any]]:
    validate_safe_id(batch_id, "batch_id")
    validate_safe_id(file_id, "file_id")
    mp = _manifest_path(batch_id)
    rp = _result_path(batch_id, file_id)
    if not mp.exists():
        raise FileNotFoundError(f"Batch not found: {batch_id}")
    if not rp.exists():
        raise FileNotFoundError(f"Result not found: {batch_id}/{file_id}")

    batch = _BATCHES[batch_id] if batch_id in _BATCHES else json.loads(mp.read_text(encoding="utf-8"))
    item = next((it for it in batch.get("items") or [] if it.get("file_id") == file_id), None)
    if not item:
        raise FileNotFoundError(f"Item {file_id} not found in batch {batch_id}")
    res = json.loads(rp.read_text(encoding="utf-8"))
    return batch, item, res


def save_document_corrections(
    batch_id: str,
    file_id: str,
    corrected_extracted: dict[str, Any],
    *,
    actor: str = "reviewer",
    reason: str = "",
    mark_reviewed: bool = False,
    correction_audit_path: Path = CORRECTION_AUDIT_FILE,
    groups_dir: Path = VOUCHER_GROUPS_DIR,
    grouping_audit_path: Path = GROUPING_AUDIT_FILE,
) -> dict[str, Any]:
    """
    Save reviewer corrections into `corrected_extracted` while keeping original raw
    `extracted` completely immutable, and append exact diff audit events.
    Status only becomes `reviewed` when `mark_reviewed=True` (explicit reviewer action).
    """
    if not isinstance(corrected_extracted, dict):
        raise ValueError("corrected_extracted payload must be an object.")

    with _REVIEW_LOCK:
        batch, item, res = _load_batch_and_result_for_update(batch_id, file_id)
        raw_extracted_before = copy.deepcopy(res.get("extracted"))
        prev_effective = copy.deepcopy(res.get("corrected_extracted") or raw_extracted_before or {})

        reannotated = _reannotate_extracted_document(corrected_extracted, raw_extracted_before)
        diffs = _compute_extracted_diffs(prev_effective, reannotated)

        now_iso = datetime.now(timezone.utc).isoformat()
        clean_actor = (actor or "reviewer").strip() or "reviewer"
        clean_reason = (reason or "").strip()

        new_res = copy.deepcopy(res)
        # Enforce immutability of original OCR / extraction output
        new_res["extracted"] = raw_extracted_before
        new_res["corrected_extracted"] = reannotated
        new_res["last_edited_at"] = now_iso
        new_res["last_edited_by"] = clean_actor

        if mark_reviewed:
            new_status = "reviewed"
            snapshot = {
                "review_id": f"rev_{uuid.uuid4().hex[:10]}",
                "reviewed_by": clean_actor,
                "reviewed_at": now_iso,
                "reason": clean_reason,
                "uncertain_count": len(reannotated.get("uncertain_fields") or []),
                "blank_count": len(reannotated.get("blank_fields") or []),
            }
            new_res["reviewed_snapshot"] = snapshot
            history = list(new_res.get("review_history") or [])
            history.append({"event": "reviewed", **snapshot})
            new_res["review_history"] = history
        else:
            new_status = "review_required" if reannotated.get("review_required") else "extracted"

        new_batch = copy.deepcopy(batch)
        new_item = next(it for it in new_batch["items"] if it["file_id"] == file_id)
        new_item["status"] = new_status
        if mark_reviewed and isinstance(new_res.get("source_documents"), list):
            for sd in new_res["source_documents"]:
                if isinstance(sd, dict):
                    sd["status"] = "reviewed"
            for sib in new_batch["items"]:
                if sib.get("consolidated_into") == file_id:
                    sib["status"] = "reviewed"

        _commit_result_and_manifest_atomic(batch_id, file_id, new_res, new_batch)
        if batch_id in _BATCHES:
            _BATCHES[batch_id]["items"] = new_batch["items"]

        voucher_id = res.get("voucher_id") or item.get("voucher_id")
        if voucher_id:
            update_voucher_status(
                str(voucher_id),
                new_status,
                actor=clean_actor,
                reason=clean_reason or ("Reviewer saved and marked reviewed" if mark_reviewed else "Reviewer saved extracted corrections"),
                groups_dir=groups_dir,
                audit_path=grouping_audit_path,
            )

        audit_event = _append_correction_audit(
            batch_id=batch_id,
            file_id=file_id,
            voucher_id=voucher_id,
            action="save_and_mark_reviewed" if mark_reviewed else "correct",
            actor=clean_actor,
            reason=clean_reason,
            field_changes=diffs,
            details={
                "new_status": new_status,
                "uncertain_fields": reannotated.get("uncertain_fields", []),
                "blank_fields": reannotated.get("blank_fields", []),
            },
            audit_path=correction_audit_path,
        )
        return {"result": new_res, "status": new_status, "audit_event": audit_event}


def mark_document_reviewed(
    batch_id: str,
    file_id: str,
    *,
    actor: str = "reviewer",
    reason: str = "",
    correction_audit_path: Path = CORRECTION_AUDIT_FILE,
    groups_dir: Path = VOUCHER_GROUPS_DIR,
    grouping_audit_path: Path = GROUPING_AUDIT_FILE,
) -> dict[str, Any]:
    """
    Explicit reviewer action to mark a document as `reviewed`.
    Never called automatically on extraction completion.
    """
    with _REVIEW_LOCK:
        batch, item, res = _load_batch_and_result_for_update(batch_id, file_id)
        if item.get("status") == "failed":
            raise ValueError("Cannot mark a failed extraction as reviewed.")

        now_iso = datetime.now(timezone.utc).isoformat()
        clean_actor = (actor or "reviewer").strip() or "reviewer"
        clean_reason = (reason or "").strip()
        effective = res.get("corrected_extracted") or res.get("extracted") or {}

        snapshot = {
            "review_id": f"rev_{uuid.uuid4().hex[:10]}",
            "reviewed_by": clean_actor,
            "reviewed_at": now_iso,
            "reason": clean_reason,
            "uncertain_count": len(effective.get("uncertain_fields") or []),
            "blank_count": len(effective.get("blank_fields") or []),
        }

        new_res = copy.deepcopy(res)
        new_res["reviewed_snapshot"] = snapshot
        history = list(new_res.get("review_history") or [])
        history.append({"event": "reviewed", **snapshot})
        new_res["review_history"] = history

        prev_status = item.get("status")
        new_batch = copy.deepcopy(batch)
        new_item = next(it for it in new_batch["items"] if it["file_id"] == file_id)
        new_item["status"] = "reviewed"
        if isinstance(new_res.get("source_documents"), list):
            for sd in new_res["source_documents"]:
                if isinstance(sd, dict):
                    sd["status"] = "reviewed"
            for sib in new_batch["items"]:
                if sib.get("consolidated_into") == file_id:
                    sib["status"] = "reviewed"

        _commit_result_and_manifest_atomic(batch_id, file_id, new_res, new_batch)
        if batch_id in _BATCHES:
            _BATCHES[batch_id]["items"] = new_batch["items"]

        voucher_id = res.get("voucher_id") or item.get("voucher_id")
        if voucher_id:
            update_voucher_status(
                str(voucher_id),
                "reviewed",
                actor=clean_actor,
                reason=clean_reason or "Explicit reviewer sign-off",
                groups_dir=groups_dir,
                audit_path=grouping_audit_path,
            )

        audit_event = _append_correction_audit(
            batch_id=batch_id,
            file_id=file_id,
            voucher_id=voucher_id,
            action="mark_reviewed",
            actor=clean_actor,
            reason=clean_reason,
            field_changes=[
                {"field": "status", "previous_value": prev_status, "new_value": "reviewed"}
            ],
            details={"review_id": snapshot["review_id"]},
            audit_path=correction_audit_path,
        )
        return {"result": new_res, "status": "reviewed", "audit_event": audit_event}


def get_result_audit_events(
    batch_id: str,
    file_id: str,
    *,
    correction_audit_path: Path = CORRECTION_AUDIT_FILE,
    grouping_audit_path: Path = GROUPING_AUDIT_FILE,
) -> list[dict[str, Any]]:
    """Combine correction/approval events and grouping events for a voucher in chronological order."""
    validate_safe_id(batch_id, "batch_id")
    validate_safe_id(file_id, "file_id")

    events: list[dict[str, Any]] = []
    if correction_audit_path.exists():
        for line in correction_audit_path.read_text(encoding="utf-8").splitlines():
            if not line.strip():
                continue
            ev = json.loads(line)
            if ev.get("batch_id") == batch_id and (ev.get("file_id") == file_id or ev.get("voucher_id") == file_id):
                events.append(ev)

    res = get_voucher_result(batch_id, file_id)
    vid = (res or {}).get("voucher_id") or (file_id if file_id.startswith("v_") else None)
    if vid:
        for gev in get_voucher_audit_events(vid, audit_path=grouping_audit_path):
            events.append(
                {
                    "event_id": gev.get("event_id"),
                    "timestamp": gev.get("timestamp"),
                    "batch_id": batch_id,
                    "file_id": file_id,
                    "voucher_id": vid,
                    "action": gev.get("operation"),
                    "actor": gev.get("actor"),
                    "reason": (gev.get("details") or {}).get("reason", ""),
                    "field_changes": [],
                    "details": gev.get("details") or {},
                }
            )

    events.sort(key=lambda e: e.get("timestamp") or "")
    return events


def export_batch_timing_csv(batch_id: str) -> Optional[str]:
    batch = get_batch(batch_id)
    if not batch:
        return None
    buf = io.StringIO()
    writer = csv.writer(buf)
    writer.writerow([
        "index", "file_id", "filename", "pages", "status",
        "latency_ms", "latency_sec", "input_tokens", "output_tokens", "error"
    ])
    for it in batch["items"]:
        lat_ms = it.get("latency_ms") or 0
        writer.writerow([
            it["index"] + 1,
            it["file_id"],
            it["relative_path"],
            it["page_count"],
            it["status"],
            lat_ms,
            round(lat_ms / 1000, 2),
            it.get("input_tokens", 0),
            it.get("output_tokens", 0),
            it.get("error") or "",
        ])
    writer.writerow([])
    writer.writerow(["TOTAL_FILES", batch["total_files"]])
    writer.writerow(["TOTAL_IMAGES", batch["total_images"]])
    writer.writerow(["AVG_PER_VOUCHER_MS", batch["avg_latency_ms"]])
    writer.writerow(["TOTAL_BATCH_TIME_MS", batch["total_elapsed_ms"]])
    writer.writerow(["TOTAL_BATCH_TIME_SEC", round((batch["total_elapsed_ms"] or 0) / 1000, 2)])
    return buf.getvalue()


def consolidate_extracted_payload(extracted_doc: dict[str, Any], document_id: str) -> dict[str, Any]:
    """
    Apply role-aware transaction consolidation to multi-page OCR output while
    preserving original page OCR dicts and existing metadata, and remaining idempotent.
    """
    if not isinstance(extracted_doc, dict):
        return extracted_doc
    pages = extracted_doc.get("pages")
    if not isinstance(pages, list) or not pages:
        return copy.deepcopy(extracted_doc)
    if "primary_role" in extracted_doc and "supporting_documents" in extracted_doc:
        # Already consolidated: re-running remains idempotent without duplicating supporting docs
        return consolidate_transaction_pages(pages, document_id=str(extracted_doc.get("document_id") or document_id))

    cons = consolidate_transaction_pages(pages, document_id=document_id)
    merged = copy.deepcopy(extracted_doc)
    for k in (
        "document_id",
        "document_type",
        "primary_role",
        "page_count",
        "document_count",
        "accounting_transaction_count",
        "fields",
        "tables",
        "supporting_documents",
        "pages",
    ):
        if k in cons:
            merged[k] = cons[k]
    merged["review_required"] = bool(extracted_doc.get("review_required") or cons.get("review_required"))
    return merged


def _build_page_ui_refs(grp_pages: list[dict[str, Any]], fallback_id: str) -> list[dict[str, Any]]:
    refs: list[dict[str, Any]] = []
    for p in grp_pages:
        fid = str(p.get("file_id") or fallback_id)
        pidx = int(p.get("page_idx", 0))
        refs.append({"file_id": fid, "page_idx": pidx, "page_url": f"/api/files/{fid}/page/{pidx}"})
    return refs


def sync_merged_voucher_to_batches(
    merged_group: dict[str, Any],
    *,
    batches_dir: Optional[Path] = None,
    groups_dir: Optional[Path] = None,
    audit_path: Optional[Path] = None,
) -> list[str]:
    """
    When constituent extracted vouchers are merged (`auto-group`, `confirm-suggestion`,
    or manual `merge`), consolidate their pages into a single transaction result inside
    affected batches while leaving original per-document OCR results untouched.
    Idempotent: calling multiple times for the same merged voucher never duplicates records.
    """
    b_dir = batches_dir or BATCHES_DIR
    g_dir = groups_dir or VOUCHER_GROUPS_DIR
    a_path = audit_path or GROUPING_AUDIT_FILE
    merged_vid = str(merged_group.get("voucher_id") or "").strip()
    merged_from = [str(v) for v in (merged_group.get("merged_from") or []) if v]
    if not merged_vid or len(merged_from) < 2 or not b_dir.exists():
        return []

    validate_safe_id(merged_vid, "voucher_id")
    updated_batches: list[str] = []
    merged_set = set(merged_from)

    with _REVIEW_LOCK:
        for mpath in sorted(b_dir.glob("b_*/manifest.json")):
            bid = mpath.parent.name
            try:
                batch = _BATCHES[bid] if bid in _BATCHES else json.loads(mpath.read_text(encoding="utf-8"))
            except Exception:
                continue
            items = batch.get("items") or []
            if any(it.get("file_id") == merged_vid or it.get("voucher_id") == merged_vid for it in items):
                res_existing = _safe_child_path(b_dir, bid, "results", f"{merged_vid}.json")
                if res_existing.exists():
                    continue

            src_by_vid: dict[str, dict[str, Any]] = {}
            for it in items:
                vid_key = str(it.get("voucher_id") or it.get("file_id") or "")
                if vid_key in merged_set and not it.get("consolidated_into") and not it.get("split_into"):
                    src_by_vid[vid_key] = it
            ordered_srcs = [src_by_vid[vid] for vid in merged_from if vid in src_by_vid]
            if len(ordered_srcs) < 2:
                continue

            all_page_docs: list[dict[str, Any]] = []
            source_documents: list[dict[str, Any]] = []
            seen_src_keys: set[tuple[str, str]] = set()
            ui_pages: list[dict[str, Any]] = []
            page_doc_by_key: dict[str, dict[str, Any]] = {}

            has_any_extracted = False
            for src_it in ordered_srcs:
                src_fid = str(src_it["file_id"])
                src_vid = str(src_it.get("voucher_id") or src_fid)
                rp = _safe_child_path(b_dir, bid, "results", f"{src_fid}.json")
                if not rp.exists():
                    continue
                src_res = json.loads(rp.read_text(encoding="utf-8"))
                eff_doc = copy.deepcopy(src_res.get("corrected_extracted") or src_res.get("extracted"))
                if not isinstance(eff_doc, dict):
                    continue
                has_any_extracted = True

                # Record constituent source document review statuses
                existing_sds = src_res.get("source_documents")
                if isinstance(existing_sds, list) and existing_sds:
                    for sd in existing_sds:
                        sk = (str(sd.get("file_id") or ""), str(sd.get("voucher_id") or ""))
                        if sk not in seen_src_keys:
                            seen_src_keys.add(sk)
                            source_documents.append(copy.deepcopy(sd))
                else:
                    sk = (src_fid, src_vid)
                    if sk not in seen_src_keys:
                        seen_src_keys.add(sk)
                        s_role = classify_page_role(eff_doc)
                        source_documents.append(
                            {
                                "file_id": src_fid,
                                "voucher_id": src_vid,
                                "filename": src_it.get("filename") or src_it.get("relative_path") or src_fid,
                                "status": src_it.get("status") or "extracted",
                                "role": s_role,
                                "is_primary": s_role in PRIMARY_ACCOUNTING_ROLES,
                                "reviewed_snapshot": copy.deepcopy(src_res.get("reviewed_snapshot")),
                            }
                        )

                src_ui_pages = src_res.get("pages") or src_it.get("pages") or [{"file_id": src_fid, "page_idx": 0}]
                ui_pages.extend(_build_page_ui_refs(src_ui_pages, src_fid))

                # Unpack already multi-page/consolidated OCR docs without losing originals
                if isinstance(eff_doc.get("pages"), list) and eff_doc["pages"]:
                    for idx_p, sub_p in enumerate(eff_doc["pages"]):
                        if isinstance(sub_p, dict):
                            cp = copy.deepcopy(sub_p)
                            all_page_docs.append(cp)
                            if idx_p < len(src_ui_pages):
                                pref = src_ui_pages[idx_p]
                                pkey = f"{pref.get('file_id')}:{pref.get('page_idx', 0)}"
                                page_doc_by_key[pkey] = copy.deepcopy(sub_p)
                else:
                    all_page_docs.append(copy.deepcopy(eff_doc))
                    pref = src_ui_pages[0]
                    pkey = f"{pref.get('file_id')}:{pref.get('page_idx', 0)}"
                    page_doc_by_key[pkey] = copy.deepcopy(eff_doc)

            if not has_any_extracted or not all_page_docs:
                continue

            cons = consolidate_transaction_pages(all_page_docs, document_id=merged_vid)
            if any(sd.get("status") == "failed" for sd in source_documents):
                cons_status = "failed"
            elif source_documents and all(sd.get("status") in ("reviewed", "approved") for sd in source_documents):
                cons_status = "reviewed"
            elif cons.get("review_required") or any(sd.get("status") == "review_required" for sd in source_documents):
                cons_status = "review_required"
            else:
                cons_status = "extracted"

            merged_ui_refs = _build_page_ui_refs(merged_group.get("pages") or ui_pages, merged_vid)
            cons_res = {
                "file_id": merged_vid,
                "voucher_id": merged_vid,
                "filename": merged_group.get("label") or merged_vid,
                "page_count": cons.get("page_count") or len(all_page_docs),
                "pages": merged_ui_refs,
                "merged_from": list(merged_from),
                "source_documents": source_documents,
                "page_ocr_map": page_doc_by_key,
                "consolidated": True,
                "extracted": cons,
                "reviewed_snapshot": None,
                "review_history": [],
                "created_at": datetime.now(timezone.utc).isoformat(),
            }
            if cons_status == "reviewed":
                cons_res["reviewed_snapshot"] = {
                    "review_id": f"rev_{uuid.uuid4().hex[:10]}",
                    "reviewed_by": "source_documents_reviewed",
                    "reviewed_at": datetime.now(timezone.utc).isoformat(),
                    "reason": "All merged source documents were already reviewed.",
                }

            new_batch = copy.deepcopy(batch)
            for it in new_batch["items"]:
                vid_key = str(it.get("voucher_id") or it.get("file_id") or "")
                if vid_key in merged_set and not it.get("consolidated_into"):
                    it["consolidated_into"] = merged_vid

            new_batch["items"].append(
                {
                    "index": len(new_batch["items"]),
                    "file_id": merged_vid,
                    "voucher_id": merged_vid,
                    "pages": merged_group.get("pages") or ui_pages,
                    "filename": merged_group.get("label") or merged_vid,
                    "relative_path": merged_group.get("label") or merged_vid,
                    "page_count": cons.get("page_count") or len(all_page_docs),
                    "status": cons_status,
                    "merged_from": list(merged_from),
                    "consolidated": True,
                    "latency_ms": sum(float(s.get("latency_ms") or 0) for s in ordered_srcs),
                    "input_tokens": sum(int(s.get("input_tokens") or 0) for s in ordered_srcs),
                    "output_tokens": sum(int(s.get("output_tokens") or 0) for s in ordered_srcs),
                    "error": None,
                    "started_at": ordered_srcs[0].get("started_at"),
                    "finished_at": datetime.now(timezone.utc).isoformat(),
                }
            )
            new_batch["total_files"] = sum(
                1 for it in new_batch["items"] if not it.get("consolidated_into") and not it.get("split_into")
            )
            _recompute_batch_counts(new_batch)

            _atomic_write_json(_safe_child_path(b_dir, bid, "results", f"{merged_vid}.json"), cons_res)
            _atomic_write_json(mpath, _public_batch_view(new_batch))
            if bid in _BATCHES:
                _BATCHES[bid] = new_batch

            update_voucher_status(
                merged_vid,
                cons_status,
                actor="transaction_consolidator",
                reason=f"Consolidated from {', '.join(merged_from)}",
                groups_dir=g_dir,
                audit_path=a_path,
            )
            updated_batches.append(bid)

    return updated_batches


def sync_split_vouchers_to_batches(
    old_voucher_id: str,
    new_groups: list[dict[str, Any]],
    *,
    batches_dir: Optional[Path] = None,
    groups_dir: Optional[Path] = None,
    audit_path: Optional[Path] = None,
) -> list[str]:
    """
    When an extracted/consolidated voucher is manually split, rebuild clean batch items
    and results for the split child groups from preserved per-page OCR data.
    """
    b_dir = batches_dir or BATCHES_DIR
    g_dir = groups_dir or VOUCHER_GROUPS_DIR
    a_path = audit_path or GROUPING_AUDIT_FILE
    if not b_dir.exists() or len(new_groups) < 2:
        return []

    validate_safe_id(old_voucher_id, "voucher_id")
    updated_batches: list[str] = []

    with _REVIEW_LOCK:
        for mpath in sorted(b_dir.glob("b_*/manifest.json")):
            bid = mpath.parent.name
            try:
                batch = _BATCHES[bid] if bid in _BATCHES else json.loads(mpath.read_text(encoding="utf-8"))
            except Exception:
                continue
            items = batch.get("items") or []
            old_item = next(
                (
                    it
                    for it in items
                    if (it.get("file_id") == old_voucher_id or it.get("voucher_id") == old_voucher_id)
                    and not it.get("split_into")
                ),
                None,
            )
            if not old_item:
                continue
            old_rp = _safe_child_path(b_dir, bid, "results", f"{old_item['file_id']}.json")
            if not old_rp.exists():
                continue
            old_res = json.loads(old_rp.read_text(encoding="utf-8"))
            page_map: dict[str, dict[str, Any]] = dict(old_res.get("page_ocr_map") or {})
            if not page_map:
                old_ui = old_res.get("pages") or old_item.get("pages") or []
                ext_obj = old_res.get("corrected_extracted") or old_res.get("extracted") or {}
                ext_pages = ext_obj.get("pages") if isinstance(ext_obj.get("pages"), list) else []
                for idx_p, pref in enumerate(old_ui):
                    if idx_p < len(ext_pages) and isinstance(ext_pages[idx_p], dict):
                        page_map[f"{pref.get('file_id')}:{pref.get('page_idx', 0)}"] = copy.deepcopy(ext_pages[idx_p])

            new_batch = copy.deepcopy(batch)
            target_old = next(it for it in new_batch["items"] if it["file_id"] == old_item["file_id"])
            child_ids = [str(g["voucher_id"]) for g in new_groups]
            target_old["split_into"] = child_ids

            for grp in new_groups:
                cid = str(grp["voucher_id"])
                grp_pages = grp.get("pages") or []
                child_docs = [
                    copy.deepcopy(page_map[f"{p.get('file_id')}:{p.get('page_idx', 0)}"])
                    for p in grp_pages
                    if f"{p.get('file_id')}:{p.get('page_idx', 0)}" in page_map
                ]
                if not child_docs:
                    continue
                if len(child_docs) == 1:
                    child_ext = child_docs[0]
                else:
                    child_ext = consolidate_transaction_pages(child_docs, document_id=cid)
                child_status = "review_required" if child_ext.get("review_required") else (
                    "reviewed" if old_item.get("status") in ("reviewed", "approved") else "extracted"
                )
                child_res = {
                    "file_id": cid,
                    "voucher_id": cid,
                    "filename": grp.get("label") or cid,
                    "page_count": len(grp_pages),
                    "pages": _build_page_ui_refs(grp_pages, cid),
                    "split_from": old_voucher_id,
                    "extracted": child_ext,
                    "created_at": datetime.now(timezone.utc).isoformat(),
                }
                _atomic_write_json(_safe_child_path(b_dir, bid, "results", f"{cid}.json"), child_res)
                new_batch["items"].append(
                    {
                        "index": len(new_batch["items"]),
                        "file_id": cid,
                        "voucher_id": cid,
                        "pages": grp_pages,
                        "filename": grp.get("label") or cid,
                        "relative_path": grp.get("label") or cid,
                        "page_count": len(grp_pages),
                        "status": child_status,
                        "split_from": old_voucher_id,
                        "latency_ms": 0.0,
                        "input_tokens": 0,
                        "output_tokens": 0,
                        "error": None,
                        "started_at": None,
                        "finished_at": datetime.now(timezone.utc).isoformat(),
                    }
                )
                update_voucher_status(cid, child_status, groups_dir=g_dir, audit_path=a_path)

            new_batch["total_files"] = sum(
                1 for it in new_batch["items"] if not it.get("consolidated_into") and not it.get("split_into")
            )
            _recompute_batch_counts(new_batch)
            _atomic_write_json(mpath, _public_batch_view(new_batch))
            if bid in _BATCHES:
                _BATCHES[bid] = new_batch
            updated_batches.append(bid)

    return updated_batches

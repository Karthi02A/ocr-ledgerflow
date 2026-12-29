from __future__ import annotations

import asyncio
import copy
import csv
import io
import json
import os
import shutil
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
    _append_audit_event,
    _safe_child_path,
    commit_staged_uploads,
    get_voucher_audit_events,
    get_voucher_group,
    update_voucher_status,
    validate_safe_id,
)
from engine.normalizer import normalize_field_value, to_snake_case
from engine.transaction_grouping import (
    PRIMARY_ACCOUNTING_ROLES,
    analyze_and_group_vouchers,
    classify_page_role,
    consolidate_transaction_pages,
)

BATCHES_DIR = Path("data") / "batches"
UPLOAD_DIR = Path("data") / "uploads"
ACCOUNTING_DRAFTS_DIR = Path("data") / "accounting_drafts"
ACCOUNTING_PREP_DIR = Path("data") / "accounting_prep"
IDEMPOTENCY_STORE_FILE = Path("tally_integration_poc") / "output" / "idempotency_store.json"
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
    with _REVIEW_LOCK:
        _atomic_write_json(_manifest_path(batch["batch_id"]), _public_batch_view(batch))


def finalize_stale_running_batch(
    batch_id: str,
    *,
    batches_dir: Optional[Path] = None,
    groups_dir: Optional[Path] = None,
    upload_dir: Optional[Path] = None,
    audit_path: Optional[Path] = None,
    run_auto_group: bool = True,
) -> Optional[dict[str, Any]]:
    """Finalize a batch stuck in 'running' when no worker task is active and all items are terminal."""
    validate_safe_id(batch_id, "batch_id")
    b_dir = batches_dir or BATCHES_DIR
    g_dir = groups_dir or VOUCHER_GROUPS_DIR
    u_dir = upload_dir or UPLOAD_DIR
    a_path = audit_path or GROUPING_AUDIT_FILE
    task = _TASKS.get(batch_id)
    if task is not None and not task.done():
        return None

    mp = _safe_child_path(b_dir, batch_id, "manifest.json")
    with _REVIEW_LOCK:
        task = _TASKS.get(batch_id)
        if task is not None and not task.done():
            return None
        if b_dir == BATCHES_DIR and batch_id in _BATCHES:
            batch = _BATCHES[batch_id]
        elif mp.exists():
            try:
                batch = json.loads(mp.read_text(encoding="utf-8"))
            except Exception:
                return None
        else:
            return None

        if batch.get("status") != "running" or batch.get("archived"):
            return None

        active_items = [it for it in (batch.get("items") or []) if not _is_item_obsolete(it)]
        if not active_items:
            return None

        in_flight_statuses = ("queued", "processing", None, "")
        if any(it.get("status") in in_flight_statuses for it in active_items):
            return None

        counts = _recompute_batch_counts(batch)
        batch["status"] = "interrupted" if counts["interrupted"] > 0 else "completed"
        now_iso = datetime.now(timezone.utc).isoformat()
        if batch["status"] == "completed" and not batch.get("finished_at"):
            batch["finished_at"] = now_iso
        history = batch.setdefault("recovery_history", [])
        history.append(
            {
                "action": "stale_batch_finalized",
                "timestamp": now_iso,
                "previous_status": "running",
                "new_status": batch["status"],
                **counts,
            }
        )
        _atomic_write_json(mp, _public_batch_view(batch))
        if b_dir == BATCHES_DIR:
            _BATCHES[batch_id] = batch

    if (
        run_auto_group
        and batch.get("status") == "completed"
        and not batch.get("auto_grouped_on_complete")
        and len(get_active_review_items(batch)) >= 2
    ):
        try:
            auto_group_batch(
                batch_id,
                batches_dir=b_dir,
                groups_dir=g_dir,
                upload_dir=u_dir,
                audit_path=a_path,
            )
        except Exception as exc:
            with _REVIEW_LOCK:
                latest = _BATCHES[batch_id] if (b_dir == BATCHES_DIR and batch_id in _BATCHES) else batch
                latest["auto_group_error"] = str(exc)
                _atomic_write_json(mp, _public_batch_view(latest))
                if b_dir == BATCHES_DIR:
                    _BATCHES[batch_id] = latest
        if b_dir == BATCHES_DIR and batch_id in _BATCHES:
            batch = _BATCHES[batch_id]
        elif mp.exists():
            batch = json.loads(mp.read_text(encoding="utf-8"))

    return batch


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

    if batch.get("status") == "running" and not batch.get("archived"):
        finalized = finalize_stale_running_batch(batch_id)
        if finalized is not None:
            batch = finalized

    # Compute live elapsed time if still running
    if batch["status"] == "running" and batch.get("_t0"):
        batch["total_elapsed_ms"] = round((time.perf_counter() - batch["_t0"]) * 1000, 1)
    view = _public_batch_view(batch)
    view["review_items"] = get_active_review_items(view)
    return view


def _public_batch_view(batch: dict[str, Any]) -> dict[str, Any]:
    return {k: v for k, v in batch.items() if not k.startswith("_") and k != "review_items"}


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


def _is_item_obsolete(item: dict[str, Any]) -> bool:
    return bool(item.get("consolidated_into") or item.get("split_into") or item.get("status") == "archived")


def get_active_review_items(batch: dict[str, Any]) -> list[dict[str, Any]]:
    """Return active non-consolidated, non-split, non-archived items for review/accounting."""
    return [copy.deepcopy(it) for it in (batch.get("items") or []) if not _is_item_obsolete(it)]


def _safe_sync_voucher_status(
    voucher_id: Optional[str],
    new_status: str,
    *,
    actor: str = "system",
    reason: str = "",
    groups_dir: Path = VOUCHER_GROUPS_DIR,
    audit_path: Path = GROUPING_AUDIT_FILE,
) -> Optional[dict[str, Any]]:
    """Sync VoucherGroup status for background tasks without ever reactivating archived sources."""
    if not voucher_id:
        return None
    grp = get_voucher_group(str(voucher_id), groups_dir=groups_dir)
    if not grp or grp.get("status") == "archived" or grp.get("merged_into") or grp.get("split_into"):
        return grp
    return update_voucher_status(
        str(voucher_id),
        new_status,
        actor=actor,
        reason=reason,
        groups_dir=groups_dir,
        audit_path=audit_path,
    )


def _assert_item_mutable(item: dict[str, Any], *, groups_dir: Path = VOUCHER_GROUPS_DIR) -> None:
    """Prevent corrections/review changes on obsolete consolidated, split, or archived source vouchers."""
    fid = item.get("file_id") or item.get("voucher_id") or ""
    if item.get("consolidated_into"):
        raise ValueError(
            f"Cannot modify consolidated source voucher '{fid}': active voucher is '{item['consolidated_into']}'."
        )
    if item.get("split_into"):
        raise ValueError(
            f"Cannot modify split source voucher '{fid}': active child vouchers are {item['split_into']}."
        )
    if item.get("status") == "archived":
        raise ValueError(f"Cannot modify archived voucher '{fid}'.")
    vid = item.get("voucher_id")
    if vid:
        grp = get_voucher_group(str(vid), groups_dir=groups_dir)
        if grp and (grp.get("status") == "archived" or grp.get("merged_into") or grp.get("split_into")):
            raise ValueError(f"Cannot modify archived source voucher '{vid}'.")


def _recompute_batch_counts(batch: dict[str, Any]) -> dict[str, int]:
    all_items = batch.get("items") or []
    items = [it for it in all_items if not _is_item_obsolete(it)]
    completed = sum(1 for it in items if it.get("status") in _COMPLETED_ITEM_STATUSES)
    errors = sum(1 for it in items if it.get("status") == "failed")
    interrupted = sum(1 for it in items if it.get("status") == "interrupted")
    done_latencies = [it["latency_ms"] for it in items if it.get("latency_ms") is not None]
    batch["completed_count"] = completed
    batch["error_count"] = errors
    batch["interrupted_count"] = interrupted
    batch["avg_latency_ms"] = round(sum(done_latencies) / len(done_latencies), 1) if done_latencies else 0.0
    return {"completed": completed, "errors": errors, "interrupted": interrupted}


_TRANSIENT_OCR_MARKERS = ("503", "429", "high demand", "unavailable", "resource_exhausted", "rate limit", "timed out", "timeout")


def _is_transient_ocr_error(err_text: Any) -> bool:
    s = str(err_text or "").lower()
    return any(m in s for m in _TRANSIENT_OCR_MARKERS)


async def _run_extraction_with_backoff(
    *,
    page_jpegs: list[bytes],
    file_id: str,
    max_attempts: int = 4,
    base_delay_s: float = 2.0,
) -> dict[str, Any]:
    """Retry transient 503/429/timeout OCR errors with exponential backoff."""
    last_exc: Optional[Exception] = None
    last_res: Optional[dict[str, Any]] = None
    for attempt in range(max_attempts):
        try:
            res = await run_env_extraction(
                page_jpegs=page_jpegs,
                file_id=file_id,
                keys=[],
                extra_instructions="",
                expected_values=None,
                doc_type="auto",
            )
            if not res.get("error") or not _is_transient_ocr_error(res.get("error")) or attempt == max_attempts - 1:
                return res
            last_res = res
        except Exception as exc:
            last_exc = exc
            if not _is_transient_ocr_error(exc) or attempt == max_attempts - 1:
                raise
        await asyncio.sleep(base_delay_s * (2 ** attempt))
    if last_res is not None:
        return last_res
    assert last_exc is not None
    raise last_exc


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
        if _is_item_obsolete(item):
            return
        # Idempotency guard: never rerun or duplicate already-completed item results
        if item.get("status") in _COMPLETED_ITEM_STATUSES and rp.exists():
            return

        async with lock:
            item["status"] = "processing"
            item["started_at"] = datetime.now(timezone.utc).isoformat()
            item["error"] = None
            _save_manifest(batch)
        if voucher_id:
            _safe_sync_voucher_status(voucher_id, "processing", groups_dir=groups_dir, audit_path=audit_path)
        t_item = time.perf_counter()

        try:
            pages = load_batch_item_pages(item, upload_dir=upload_dir)
            res = await _run_extraction_with_backoff(page_jpegs=pages, file_id=file_id)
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

            item["provider"] = res.get("provider") or batch.get("provider")
            item["model_id"] = res.get("model_id") or batch.get("model_id")
            item["latency_ms"] = res.get("latency_ms", round((time.perf_counter() - t_item) * 1000, 1))
            item["input_tokens"] = res.get("input_tokens", 0)
            item["output_tokens"] = res.get("output_tokens", 0)
            item["error"] = res.get("error")
            if res.get("error"):
                item["status"] = "failed"
                item["retry_status"] = "retry_available"
            else:
                ext_rev = bool((res.get("extracted") or {}).get("review_required"))
                item["status"] = "review_required" if ext_rev else "extracted"
                item["retry_status"] = "retried_succeeded" if item.get("retry_count", 0) > 0 else "completed"
        except Exception as exc:
            item["provider"] = batch.get("provider")
            item["model_id"] = batch.get("model_id")
            item["latency_ms"] = round((time.perf_counter() - t_item) * 1000, 1)
            item["error"] = f"{type(exc).__name__}: {exc}"
            item["status"] = "failed"
            item["retry_status"] = "retry_available"

        if voucher_id:
            _safe_sync_voucher_status(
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

        with _REVIEW_LOCK:
            latest = _BATCHES.get(batch_id) or batch
            _recompute_batch_counts(latest)
            latest["status"] = "interrupted" if latest.get("interrupted_count", 0) > 0 else "completed"
            latest["finished_at"] = datetime.now(timezone.utc).isoformat()
            if latest.get("_t0"):
                latest["total_elapsed_ms"] = round((time.perf_counter() - latest["_t0"]) * 1000, 1)
            _save_manifest(latest)
            batch = latest

        if batch["status"] == "completed" and len(get_active_review_items(batch)) >= 2 and not batch.get("auto_grouped_on_complete"):
            try:
                auto_group_batch(
                    batch_id,
                    batches_dir=BATCHES_DIR,
                    groups_dir=groups_dir,
                    upload_dir=upload_dir,
                    audit_path=audit_path,
                )
            except Exception as exc:
                with _REVIEW_LOCK:
                    latest = _BATCHES.get(batch_id) or batch
                    latest["auto_group_error"] = str(exc)
                    _save_manifest(latest)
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
            if _is_item_obsolete(item):
                continue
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
                        _safe_sync_voucher_status(str(vid), item["status"], groups_dir=g_dir, audit_path=a_path)
                    continue
                if isinstance(res, dict) and res.get("error"):
                    item["status"] = "failed"
                    item["error"] = res.get("error")
                    item["finished_at"] = item.get("finished_at") or now_iso
                    if vid:
                        _safe_sync_voucher_status(str(vid), "failed", reason=str(item["error"]), groups_dir=g_dir, audit_path=a_path)
                    continue

            if st in ("queued", "processing", None, ""):
                item["status"] = "interrupted"
                item["error"] = "Interrupted by server restart; ready for retry."
                item["finished_at"] = None
                if vid:
                    _safe_sync_voucher_status(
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
        if _is_item_obsolete(item):
            continue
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
            item["retry_count"] = int(item.get("retry_count") or 0) + 1
            item["retry_status"] = "retried"
            if item.get("voucher_id"):
                _safe_sync_voucher_status(str(item["voucher_id"]), "queued", groups_dir=groups_dir, audit_path=audit_path)
            retried_ids.append(str(fid))

    counts = _recompute_batch_counts(batch)
    if not retried_ids:
        batch["status"] = "completed"
        batch["finished_at"] = batch.get("finished_at") or now_iso
        _save_manifest(batch)
        return _public_batch_view(batch)

    batch["status"] = "running"
    batch["finished_at"] = None
    batch["auto_grouped_on_complete"] = False
    batch["_t0"] = time.perf_counter()
    gs_path = _manifest_path(batch_id).parent / "grouping_summary.json"
    if gs_path.exists():
        gs_path.unlink(missing_ok=True)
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


def list_batches(
    batches_dir: Path = BATCHES_DIR,
    *,
    include_archived: bool = False,
    archived_only: bool = False,
) -> list[dict[str, Any]]:
    """List persisted batches sorted newest-first."""
    if not batches_dir.exists():
        return []
    summaries: list[dict[str, Any]] = []
    for mpath in batches_dir.glob("b_*/manifest.json"):
        try:
            data = json.loads(mpath.read_text(encoding="utf-8"))
        except Exception:
            continue
        is_archived = bool(data.get("archived", False))
        if archived_only and not is_archived:
            continue
        if not archived_only and not include_archived and is_archived:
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
                "total_elapsed_ms": data.get("total_elapsed_ms", 0.0),
                "started_at": data.get("started_at"),
                "finished_at": data.get("finished_at"),
                "archived": is_archived,
                "archived_at": data.get("archived_at"),
                "archived_by": data.get("archived_by"),
                "archive_reason": data.get("archive_reason"),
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
    seen_tables: set[tuple[Any, ...]] = set()
    supporting_roles = {"INWARD_CHECKLIST", "DELIVERY_NOTE", "PURCHASE_ORDER", "OTHER_SUPPORTING_DOCUMENT"}
    for t_idx, tbl in enumerate(raw_tables_in):
        if not isinstance(tbl, dict):
            continue
        source_role = str(tbl.get("source_role") or "").strip().upper()
        if tbl.get("is_supporting") or source_role in supporting_roles:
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
        norm_sig = (
            t_page,
            tuple(cols),
            tuple(tuple(r) if isinstance(r, list) else tuple(sorted(r.items())) for r in norm_rows),
        )
        # Deduplicate exact repeated tables on the same page
        if norm_sig in seen_tables:
            continue
        seen_tables.add(norm_sig)
        table_entry: dict[str, Any] = {
            "title": title,
            "table_name": str(tbl.get("table_name") or title),
            "source_page": t_page,
            "columns": cols,
            "headers": cols,
            "rows": norm_rows,
        }
        if tbl.get("source_document_id"):
            table_entry["source_document_id"] = tbl["source_document_id"]
        if source_role:
            table_entry["source_role"] = source_role
        clean_tables.append(table_entry)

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
        _assert_item_mutable(item, groups_dir=groups_dir)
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
        if mark_reviewed:
            _propagate_reviewed_status_to_lineage(new_res, new_batch, file_id)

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


def _propagate_reviewed_status_to_lineage(
    new_res: dict[str, Any],
    new_batch: dict[str, Any],
    root_id: str,
) -> None:
    """Propagate 'reviewed' status to all nested source_documents and merged descendants in the batch manifest."""
    reviewed_ids: set[str] = {str(root_id)}
    src_docs = new_res.get("source_documents")
    if isinstance(src_docs, list):
        for sd in src_docs:
            if isinstance(sd, dict):
                sd["status"] = "reviewed"
                if sd.get("file_id"):
                    reviewed_ids.add(str(sd["file_id"]))
                if sd.get("voucher_id"):
                    reviewed_ids.add(str(sd["voucher_id"]))

    items = new_batch.get("items") or []
    changed = True
    while changed:
        changed = False
        for it in items:
            fid = str(it.get("file_id") or "")
            vid = str(it.get("voucher_id") or "")
            cons_into = str(it.get("consolidated_into") or "")
            merged_from = [str(m) for m in (it.get("merged_from") or []) if m]
            if (fid in reviewed_ids or vid in reviewed_ids) and merged_from:
                for m in merged_from:
                    if m not in reviewed_ids:
                        reviewed_ids.add(m)
                        changed = True
            if cons_into and cons_into in reviewed_ids:
                for candidate in (fid, vid):
                    if candidate and candidate not in reviewed_ids:
                        reviewed_ids.add(candidate)
                        changed = True

    for it in items:
        fid = str(it.get("file_id") or "")
        vid = str(it.get("voucher_id") or "")
        cons_into = str(it.get("consolidated_into") or "")
        if fid in reviewed_ids or vid in reviewed_ids or (cons_into and cons_into in reviewed_ids):
            if it.get("status") != "failed":
                it["status"] = "reviewed"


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
        _assert_item_mutable(item, groups_dir=groups_dir)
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
        _propagate_reviewed_status_to_lineage(new_res, new_batch, file_id)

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
    lineage_ids: set[str] = {file_id}
    if vid:
        lineage_ids.add(str(vid))
    if isinstance(res, dict):
        for mf in res.get("merged_from") or []:
            if mf:
                lineage_ids.add(str(mf))
        if res.get("split_from"):
            lineage_ids.add(str(res["split_from"]))
        for sd in res.get("source_documents") or []:
            if isinstance(sd, dict):
                if sd.get("file_id"):
                    lineage_ids.add(str(sd["file_id"]))
                if sd.get("voucher_id"):
                    lineage_ids.add(str(sd["voucher_id"]))

    seen_event_ids: set[str] = set()
    if correction_audit_path.exists():
        for line in correction_audit_path.read_text(encoding="utf-8").splitlines():
            if not line.strip():
                continue
            ev = json.loads(line)
            if ev.get("batch_id") == batch_id and (
                ev.get("file_id") in lineage_ids or ev.get("voucher_id") in lineage_ids
            ):
                eid = str(ev.get("event_id") or "")
                if eid:
                    seen_event_ids.add(eid)
                events.append(ev)

    if vid:
        for gev in get_voucher_audit_events(vid, audit_path=grouping_audit_path):
            eid = str(gev.get("event_id") or "")
            if eid and eid in seen_event_ids:
                continue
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
    grouping_origin: Optional[str] = None,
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
                if vid_key in merged_set and not _is_item_obsolete(it):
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
                "grouping_origin": grouping_origin or "manual_merged",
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
                    "grouping_origin": grouping_origin or "manual_merged",
                    "latency_ms": sum(float(s.get("latency_ms") or 0) for s in ordered_srcs),
                    "input_tokens": sum(int(s.get("input_tokens") or 0) for s in ordered_srcs),
                    "output_tokens": sum(int(s.get("output_tokens") or 0) for s in ordered_srcs),
                    "error": None,
                    "started_at": ordered_srcs[0].get("started_at"),
                    "finished_at": datetime.now(timezone.utc).isoformat(),
                }
            )
            new_batch["total_files"] = sum(
                1 for it in new_batch["items"] if not _is_item_obsolete(it)
            )
            _recompute_batch_counts(new_batch)

            _atomic_write_json(_safe_child_path(b_dir, bid, "results", f"{merged_vid}.json"), cons_res)
            _atomic_write_json(mpath, _public_batch_view(new_batch))
            if bid in _BATCHES:
                _BATCHES[bid] = new_batch

            _safe_sync_voucher_status(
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
                _safe_sync_voucher_status(cid, child_status, groups_dir=g_dir, audit_path=a_path)

            new_batch["total_files"] = sum(
                1 for it in new_batch["items"] if not _is_item_obsolete(it)
            )
            _recompute_batch_counts(new_batch)
            _atomic_write_json(mpath, _public_batch_view(new_batch))
            if bid in _BATCHES:
                _BATCHES[bid] = new_batch
            updated_batches.append(bid)

    return updated_batches


def _extract_page_ocr_map(res: Optional[dict[str, Any]], item: dict[str, Any]) -> dict[str, dict[str, Any]]:
    """Build a keyed `{file_id:page_idx -> page_ocr_dict}` map from a batch item result."""
    if not isinstance(res, dict):
        return {}
    page_map: dict[str, dict[str, Any]] = {
        str(k): copy.deepcopy(v)
        for k, v in (res.get("page_ocr_map") or {}).items()
        if isinstance(v, dict)
    }
    if page_map:
        return page_map

    ui_pages = res.get("pages") or item.get("pages") or []
    ext_obj = res.get("corrected_extracted") or res.get("extracted") or {}
    if isinstance(ext_obj, dict):
        ext_pages = ext_obj.get("pages") if isinstance(ext_obj.get("pages"), list) else []
        if ext_pages:
            for idx_p, pref in enumerate(ui_pages):
                if idx_p < len(ext_pages) and isinstance(ext_pages[idx_p], dict):
                    pkey = f"{pref.get('file_id')}:{pref.get('page_idx', 0)}"
                    page_map[pkey] = copy.deepcopy(ext_pages[idx_p])
        elif len(ui_pages) == 1:
            pref = ui_pages[0]
            pkey = f"{pref.get('file_id')}:{pref.get('page_idx', 0)}"
            page_map[pkey] = copy.deepcopy(ext_obj)
    return page_map


def _rebuild_doc_from_page_docs(page_docs: list[dict[str, Any]], voucher_id: str) -> dict[str, Any]:
    """Rebuild single- or multi-page extracted payload while keeping original OCR dicts intact."""
    if len(page_docs) == 1:
        return copy.deepcopy(page_docs[0])
    return consolidate_transaction_pages(page_docs, document_id=voucher_id)


def _remap_corrected_extracted_order(corr_ext: dict[str, Any], new_order: list[int], voucher_id: str) -> dict[str, Any]:
    """Reorder pages and remap `source_page` metadata inside `corrected_extracted` after page reorder."""
    updated = copy.deepcopy(corr_ext)
    old_to_new = {old_idx + 1: new_idx + 1 for new_idx, old_idx in enumerate(new_order)}
    pages = updated.get("pages")
    if isinstance(pages, list) and len(pages) == len(new_order):
        reordered_pages: list[dict[str, Any]] = []
        for new_idx, old_idx in enumerate(new_order):
            pg = copy.deepcopy(pages[old_idx])
            if isinstance(pg, dict) and "source_page" in pg:
                pg["source_page"] = new_idx + 1
            reordered_pages.append(pg)
        if "primary_role" in updated and "supporting_documents" in updated:
            return consolidate_transaction_pages(reordered_pages, document_id=voucher_id)
        updated["pages"] = reordered_pages

    for coll_key in ("fields", "tables", "supporting_documents"):
        coll = updated.get(coll_key)
        if isinstance(coll, list):
            for entry in coll:
                if isinstance(entry, dict) and entry.get("source_page") is not None:
                    try:
                        sp = int(entry["source_page"])
                        if sp in old_to_new:
                            entry["source_page"] = old_to_new[sp]
                    except (TypeError, ValueError):
                        pass
    return updated


def sync_reordered_voucher_to_batches(
    updated_group: dict[str, Any],
    new_order: Optional[list[int]] = None,
    *,
    batches_dir: Optional[Path] = None,
    groups_dir: Optional[Path] = None,
    audit_path: Optional[Path] = None,
) -> list[str]:
    """Synchronize page reorder operations into batch manifests and persisted result records."""
    b_dir = batches_dir or BATCHES_DIR
    g_dir = groups_dir or VOUCHER_GROUPS_DIR
    a_path = audit_path or GROUPING_AUDIT_FILE
    vid = str(updated_group.get("voucher_id") or "").strip()
    if not vid or not b_dir.exists():
        return []

    validate_safe_id(vid, "voucher_id")
    updated_batches: list[str] = []
    new_grp_pages = list(updated_group.get("pages") or [])

    with _REVIEW_LOCK:
        for mpath in sorted(b_dir.glob("b_*/manifest.json")):
            bid = mpath.parent.name
            try:
                batch = _BATCHES[bid] if bid in _BATCHES else json.loads(mpath.read_text(encoding="utf-8"))
            except Exception:
                continue
            target_idx = next(
                (
                    idx
                    for idx, it in enumerate(batch.get("items") or [])
                    if (it.get("file_id") == vid or it.get("voucher_id") == vid) and not _is_item_obsolete(it)
                ),
                None,
            )
            if target_idx is None:
                continue

            new_batch = copy.deepcopy(batch)
            target_it = new_batch["items"][target_idx]
            target_it["pages"] = copy.deepcopy(new_grp_pages)
            target_it["page_count"] = len(new_grp_pages)

            rp = _safe_child_path(b_dir, bid, "results", f"{target_it['file_id']}.json")
            if rp.exists():
                old_res = json.loads(rp.read_text(encoding="utf-8"))
                page_map = _extract_page_ocr_map(old_res, target_it)
                new_res = copy.deepcopy(old_res)
                new_res["pages"] = _build_page_ui_refs(new_grp_pages, target_it["file_id"])
                new_res["page_count"] = len(new_grp_pages)
                if page_map:
                    new_res["page_ocr_map"] = page_map
                    reordered_docs = [
                        copy.deepcopy(page_map[f"{p.get('file_id')}:{p.get('page_idx', 0)}"])
                        for p in new_grp_pages
                        if f"{p.get('file_id')}:{p.get('page_idx', 0)}" in page_map
                    ]
                    if len(reordered_docs) == len(new_grp_pages) and reordered_docs:
                        new_res["extracted"] = _rebuild_doc_from_page_docs(reordered_docs, vid)
                if isinstance(new_res.get("corrected_extracted"), dict) and new_order:
                    new_res["corrected_extracted"] = _remap_corrected_extracted_order(
                        new_res["corrected_extracted"],
                        new_order,
                        vid,
                    )
                new_res["updated_at"] = datetime.now(timezone.utc).isoformat()
                _atomic_write_json(rp, new_res)

            _safe_sync_voucher_status(
                vid,
                str(target_it.get("status") or "extracted"),
                actor="reviewer",
                reason="Synced status after page reorder",
                groups_dir=g_dir,
                audit_path=a_path,
            )
            _recompute_batch_counts(new_batch)
            _atomic_write_json(mpath, _public_batch_view(new_batch))
            if bid in _BATCHES:
                _BATCHES[bid] = new_batch
            updated_batches.append(bid)

    return updated_batches


def sync_moved_page_to_batches(
    move_result: dict[str, Any],
    file_id: str,
    page_idx: int,
    *,
    batches_dir: Optional[Path] = None,
    groups_dir: Optional[Path] = None,
    audit_path: Optional[Path] = None,
) -> list[str]:
    """Synchronize move-page operations into batch manifests and persisted result records."""
    b_dir = batches_dir or BATCHES_DIR
    g_dir = groups_dir or VOUCHER_GROUPS_DIR
    a_path = audit_path or GROUPING_AUDIT_FILE
    src_grp = move_result.get("source") or {}
    dst_grp = move_result.get("target") or {}
    src_vid = str(src_grp.get("voucher_id") or "").strip()
    dst_vid = str(dst_grp.get("voucher_id") or "").strip()
    if not src_vid or not dst_vid or not b_dir.exists():
        return []

    validate_safe_id(src_vid, "voucher_id")
    validate_safe_id(dst_vid, "voucher_id")
    moved_key = f"{file_id}:{int(page_idx)}"
    updated_batches: list[str] = []

    with _REVIEW_LOCK:
        # Locate moved page OCR doc across any batch containing source first
        global_moved_doc: Optional[dict[str, Any]] = None
        src_orig_status: Optional[str] = None
        for mpath in sorted(b_dir.glob("b_*/manifest.json")):
            bid = mpath.parent.name
            try:
                batch = _BATCHES[bid] if bid in _BATCHES else json.loads(mpath.read_text(encoding="utf-8"))
            except Exception:
                continue
            src_it = next(
                (
                    it
                    for it in batch.get("items") or []
                    if (it.get("file_id") == src_vid or it.get("voucher_id") == src_vid) and not _is_item_obsolete(it)
                ),
                None,
            )
            if src_it:
                src_orig_status = src_it.get("status")
                rp = _safe_child_path(b_dir, bid, "results", f"{src_it['file_id']}.json")
                if rp.exists():
                    pm = _extract_page_ocr_map(json.loads(rp.read_text(encoding="utf-8")), src_it)
                    if moved_key in pm:
                        global_moved_doc = copy.deepcopy(pm[moved_key])
                        break

        for mpath in sorted(b_dir.glob("b_*/manifest.json")):
            bid = mpath.parent.name
            try:
                batch = _BATCHES[bid] if bid in _BATCHES else json.loads(mpath.read_text(encoding="utf-8"))
            except Exception:
                continue
            items = batch.get("items") or []
            src_idx = next(
                (
                    idx
                    for idx, it in enumerate(items)
                    if (it.get("file_id") == src_vid or it.get("voucher_id") == src_vid) and not _is_item_obsolete(it)
                ),
                None,
            )
            dst_idx = next(
                (
                    idx
                    for idx, it in enumerate(items)
                    if (it.get("file_id") == dst_vid or it.get("voucher_id") == dst_vid) and not _is_item_obsolete(it)
                ),
                None,
            )
            if src_idx is None and dst_idx is None:
                continue

            new_batch = copy.deepcopy(batch)
            src_was_status = new_batch["items"][src_idx].get("status") if src_idx is not None else src_orig_status

            if src_idx is not None:
                src_it = new_batch["items"][src_idx]
                new_src_pages = copy.deepcopy(src_grp.get("pages") or [])
                if not new_src_pages or src_grp.get("status") == "archived":
                    src_it["pages"] = []
                    src_it["page_count"] = 0
                    src_it["status"] = "archived"
                    src_it["moved_into"] = dst_vid
                    src_it["consolidated_into"] = dst_vid
                else:
                    src_rp = _safe_child_path(b_dir, bid, "results", f"{src_it['file_id']}.json")
                    src_it["pages"] = new_src_pages
                    src_it["page_count"] = len(new_src_pages)
                    if src_rp.exists():
                        old_src_res = json.loads(src_rp.read_text(encoding="utf-8"))
                        src_map = _extract_page_ocr_map(old_src_res, src_it)
                        if moved_key in src_map and global_moved_doc is None:
                            global_moved_doc = copy.deepcopy(src_map[moved_key])
                        src_map.pop(moved_key, None)
                        rem_docs = [
                            copy.deepcopy(src_map[f"{p.get('file_id')}:{p.get('page_idx', 0)}"])
                            for p in new_src_pages
                            if f"{p.get('file_id')}:{p.get('page_idx', 0)}" in src_map
                        ]
                        new_src_res = copy.deepcopy(old_src_res)
                        new_src_res["pages"] = _build_page_ui_refs(new_src_pages, src_it["file_id"])
                        new_src_res["page_count"] = len(new_src_pages)
                        new_src_res["page_ocr_map"] = src_map
                        if len(rem_docs) == len(new_src_pages) and rem_docs:
                            new_src_ext = _rebuild_doc_from_page_docs(rem_docs, src_vid)
                            new_src_res["extracted"] = new_src_ext
                            new_src_res.pop("corrected_extracted", None)
                            new_src_res["consolidated"] = len(new_src_pages) > 1
                            src_status = "review_required" if new_src_ext.get("review_required") else (
                                "reviewed" if src_it.get("status") in ("reviewed", "approved") else "extracted"
                            )
                            src_it["status"] = src_status
                            _safe_sync_voucher_status(
                                src_vid,
                                src_status,
                                actor="reviewer",
                                reason="Synced status after page move",
                                groups_dir=g_dir,
                                audit_path=a_path,
                            )
                        new_src_res["updated_at"] = datetime.now(timezone.utc).isoformat()
                        _atomic_write_json(src_rp, new_src_res)

            if dst_idx is not None:
                dst_it = new_batch["items"][dst_idx]
                new_dst_pages = copy.deepcopy(dst_grp.get("pages") or [])
                dst_rp = _safe_child_path(b_dir, bid, "results", f"{dst_it['file_id']}.json")
                dst_it["pages"] = new_dst_pages
                dst_it["page_count"] = len(new_dst_pages)
                dst_was_status = dst_it.get("status")
                if dst_rp.exists():
                    old_dst_res = json.loads(dst_rp.read_text(encoding="utf-8"))
                    dst_map = _extract_page_ocr_map(old_dst_res, dst_it)
                    if global_moved_doc is not None:
                        dst_map[moved_key] = copy.deepcopy(global_moved_doc)
                    dst_docs = [
                        copy.deepcopy(dst_map[f"{p.get('file_id')}:{p.get('page_idx', 0)}"])
                        for p in new_dst_pages
                        if f"{p.get('file_id')}:{p.get('page_idx', 0)}" in dst_map
                    ]
                    new_dst_res = copy.deepcopy(old_dst_res)
                    new_dst_res["pages"] = _build_page_ui_refs(new_dst_pages, dst_it["file_id"])
                    new_dst_res["page_count"] = len(new_dst_pages)
                    new_dst_res["page_ocr_map"] = dst_map
                    if len(dst_docs) == len(new_dst_pages) and dst_docs:
                        new_dst_ext = _rebuild_doc_from_page_docs(dst_docs, dst_vid)
                        new_dst_res["extracted"] = new_dst_ext
                        new_dst_res.pop("corrected_extracted", None)
                        new_dst_res["consolidated"] = len(new_dst_pages) > 1
                        dst_status = "review_required" if new_dst_ext.get("review_required") else (
                            "reviewed"
                            if dst_was_status in ("reviewed", "approved")
                            and src_was_status in ("reviewed", "approved")
                            else "extracted"
                        )
                        dst_it["status"] = dst_status
                        _safe_sync_voucher_status(
                            dst_vid,
                            dst_status,
                            actor="reviewer",
                            reason="Synced status after page move",
                            groups_dir=g_dir,
                            audit_path=a_path,
                        )
                    new_dst_res["updated_at"] = datetime.now(timezone.utc).isoformat()
                    _atomic_write_json(dst_rp, new_dst_res)

            new_batch["total_files"] = sum(1 for it in new_batch["items"] if not _is_item_obsolete(it))
            _recompute_batch_counts(new_batch)
            _atomic_write_json(mpath, _public_batch_view(new_batch))
            if bid in _BATCHES:
                _BATCHES[bid] = new_batch
            updated_batches.append(bid)

    return updated_batches


def _rejected_suggestions_path(batch_id: str, *, batches_dir: Optional[Path] = None) -> Path:
    validate_safe_id(batch_id, "batch_id")
    b_dir = batches_dir or BATCHES_DIR
    return _safe_child_path(b_dir, batch_id, "rejected_suggestions.json")


def get_rejected_suggestions(batch_id: str, *, batches_dir: Optional[Path] = None) -> list[dict[str, Any]]:
    path = _rejected_suggestions_path(batch_id, batches_dir=batches_dir)
    if not path.exists():
        return []
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
        return list(data) if isinstance(data, list) else []
    except Exception:
        return []


def get_rejected_pair_keys(batch_id: str, *, batches_dir: Optional[Path] = None) -> set[tuple[str, ...]]:
    keys: set[tuple[str, ...]] = set()
    for entry in get_rejected_suggestions(batch_id, batches_dir=batches_dir):
        pk = entry.get("pair_key") or entry.get("voucher_ids") or []
        if isinstance(pk, list) and len(pk) >= 2:
            keys.add(tuple(sorted(str(v) for v in pk)))
    return keys


def reject_suggested_group(
    batch_id: str,
    voucher_ids: list[str],
    *,
    actor: str = "reviewer",
    reason: str = "",
    batches_dir: Optional[Path] = None,
    groups_dir: Optional[Path] = None,
    audit_path: Optional[Path] = None,
) -> dict[str, Any]:
    """Persistently reject a medium-confidence grouping suggestion so those documents stay separate."""
    validate_safe_id(batch_id, "batch_id")
    if len(voucher_ids) < 2:
        raise ValueError("At least 2 voucher_ids are required to reject a suggested group.")
    clean_ids: list[str] = []
    for vid in voucher_ids:
        validate_safe_id(str(vid), "voucher_id")
        if str(vid) in clean_ids:
            raise ValueError(f"Duplicate voucher_id in reject request: {vid}")
        clean_ids.append(str(vid))

    b_dir = batches_dir or BATCHES_DIR
    g_dir = groups_dir or VOUCHER_GROUPS_DIR
    a_path = audit_path or GROUPING_AUDIT_FILE
    mp = _safe_child_path(b_dir, batch_id, "manifest.json")
    if not mp.exists():
        raise FileNotFoundError(f"Batch not found: {batch_id}")

    for vid in clean_ids:
        grp = get_voucher_group(vid, groups_dir=g_dir)
        if not grp or grp.get("status") == "archived":
            raise ValueError(f"Voucher '{vid}' no longer exists or is already merged/archived.")

    pair_key = sorted(clean_ids)
    now_iso = datetime.now(timezone.utc).isoformat()
    clean_actor = (actor or "reviewer").strip() or "reviewer"
    clean_reason = (reason or "Reviewer kept documents separate").strip()

    with _REVIEW_LOCK:
        existing = get_rejected_suggestions(batch_id, batches_dir=b_dir)
        already = next((e for e in existing if sorted(e.get("pair_key") or []) == pair_key), None)
        if not already:
            record = {
                "pair_key": pair_key,
                "voucher_ids": clean_ids,
                "rejected_by": clean_actor,
                "rejected_at": now_iso,
                "reason": clean_reason,
            }
            existing.append(record)
            _atomic_write_json(_rejected_suggestions_path(batch_id, batches_dir=b_dir), existing)
            _append_audit_event(
                operation="reject_suggestion",
                actor=clean_actor,
                voucher_id=clean_ids[0],
                affected_voucher_ids=clean_ids,
                before_pages={},
                after_pages={},
                details={"batch_id": batch_id, "pair_key": pair_key, "reason": clean_reason},
                audit_path=a_path,
            )
        else:
            record = already

    return {"status": "rejected", "batch_id": batch_id, "rejection": record}


def auto_group_batch(
    batch_id: str,
    *,
    auto_merge: bool = True,
    actor: str = "auto_grouper",
    batches_dir: Optional[Path] = None,
    groups_dir: Optional[Path] = None,
    upload_dir: Optional[Path] = None,
    audit_path: Optional[Path] = None,
) -> dict[str, Any]:
    """Run high-confidence auto-grouping on a batch, persist merged groups, and filter rejected suggestions."""
    validate_safe_id(batch_id, "batch_id")
    b_dir = batches_dir or BATCHES_DIR
    g_dir = groups_dir or VOUCHER_GROUPS_DIR
    u_dir = upload_dir or UPLOAD_DIR
    a_path = audit_path or GROUPING_AUDIT_FILE
    mp = _safe_child_path(b_dir, batch_id, "manifest.json")
    if not mp.exists():
        raise FileNotFoundError(f"Batch not found: {batch_id}")

    batch = _BATCHES[batch_id] if batch_id in _BATCHES else json.loads(mp.read_text(encoding="utf-8"))
    records: list[dict[str, Any]] = []
    for item in sorted(batch.get("items") or [], key=lambda it: it.get("index", 0)):
        if _is_item_obsolete(item):
            continue
        vid = item.get("voucher_id") or item.get("file_id")
        if not vid:
            continue
        grp = get_voucher_group(str(vid), groups_dir=g_dir)
        if not grp or grp.get("status") == "archived":
            continue
        rp = _safe_child_path(b_dir, batch_id, "results", f"{vid}.json")
        if not rp.exists():
            continue
        res = json.loads(rp.read_text(encoding="utf-8"))
        if not res or not res.get("extracted"):
            continue
        records.append({"voucher_id": str(vid), "group": grp, "extracted": res["extracted"]})

    analysis = analyze_and_group_vouchers(
        records,
        auto_merge=auto_merge,
        actor=actor,
        groups_dir=g_dir,
        upload_dir=u_dir,
        audit_path=a_path,
    )
    if auto_merge:
        for merged_meta in analysis.get("auto_merged") or []:
            mvid = merged_meta.get("merged_voucher_id")
            if mvid:
                mgrp = get_voucher_group(mvid, groups_dir=g_dir)
                if mgrp:
                    sync_merged_voucher_to_batches(
                        mgrp,
                        grouping_origin="auto_grouped",
                        batches_dir=b_dir,
                        groups_dir=g_dir,
                        audit_path=a_path,
                    )
        with _REVIEW_LOCK:
            latest = _BATCHES[batch_id] if batch_id in _BATCHES else json.loads(mp.read_text(encoding="utf-8"))
            latest["auto_grouped_on_complete"] = True
            latest.pop("auto_group_error", None)
            _recompute_batch_counts(latest)
            _atomic_write_json(mp, _public_batch_view(latest))
            if batch_id in _BATCHES:
                _BATCHES[batch_id] = latest

    rejected_keys = get_rejected_pair_keys(batch_id, batches_dir=b_dir)
    if rejected_keys:
        analysis["suggested_groups"] = [
            s
            for s in analysis.get("suggested_groups") or []
            if tuple(sorted(str(v) for v in (s.get("voucher_ids") or []))) not in rejected_keys
        ]
    return analysis


class BatchDeletionError(ValueError):
    """Raised when batch deletion is blocked by a safety gate."""


def delete_batch(
    batch_id: str,
    *,
    batches_dir: Optional[Path] = None,
    upload_dir: Optional[Path] = None,
    groups_dir: Optional[Path] = None,
    drafts_dir: Optional[Path] = None,
    prep_dir: Optional[Path] = None,
    upload_index_path: Optional[Path] = None,
    idempotency_store_path: Optional[Path] = None,
    audit_path: Optional[Path] = None,
) -> dict[str, Any]:
    """
    Safely delete a batch and all unshared associated records (manifest, OCR results,
    original uploads/page images, voucher group files, accounting drafts/prep, and
    upload_index entries).

    Safety gates:
    - Blocks deletion while extraction is running.
    - Blocks deletion if any voucher in the batch has a COMMITTED Tally import in
      idempotency_store.json or accounting_prep records, and never deletes
      idempotency_store.json entries.
    - Preserves uploads, voucher groups, and upload_index entries still referenced
      by any other batch.
    """
    validate_safe_id(batch_id, "batch_id")
    b_dir = batches_dir or BATCHES_DIR
    u_dir = upload_dir or UPLOAD_DIR
    g_dir = groups_dir or VOUCHER_GROUPS_DIR
    d_dir = drafts_dir or ACCOUNTING_DRAFTS_DIR
    p_dir = prep_dir or ACCOUNTING_PREP_DIR
    idx_path = upload_index_path or UPLOAD_INDEX_FILE
    idem_path = idempotency_store_path or IDEMPOTENCY_STORE_FILE
    a_path = audit_path or GROUPING_AUDIT_FILE

    batch_path = _safe_child_path(b_dir, batch_id)
    mp = _safe_child_path(batch_path, "manifest.json")
    if not mp.exists():
        raise FileNotFoundError(f"Batch not found: {batch_id}")

    with _REVIEW_LOCK:
        # 1. Running extraction gate
        task = _TASKS.get(batch_id)
        if task is not None and not task.done():
            raise BatchDeletionError(
                f"Cannot delete batch '{batch_id}' while extraction is running."
            )
        manifest = json.loads(mp.read_text(encoding="utf-8"))
        if str(manifest.get("status") or "").lower() == "running":
            raise BatchDeletionError(
                f"Cannot delete batch '{batch_id}' while batch status is 'running'."
            )

        # 2. Tally import / idempotency protection gate
        idem_vouchers: dict[str, Any] = {}
        if idem_path.exists():
            try:
                idem_data = json.loads(idem_path.read_text(encoding="utf-8"))
                idem_vouchers = idem_data.get("vouchers") or {}
            except Exception:
                idem_vouchers = {}

        prep_files = sorted(p_dir.glob(f"{batch_id}__*.json")) if p_dir.exists() else []
        for pf in prep_files:
            try:
                prep_rec = json.loads(pf.read_text(encoding="utf-8"))
            except Exception:
                continue
            uid = str(prep_rec.get("voucher_uid") or "").strip()
            tally_status = str(prep_rec.get("tally_status") or "").upper()
            idem_state = str((idem_vouchers.get(uid) or {}).get("state") or "").upper() if uid else ""
            if tally_status == "COMMITTED" or idem_state == "COMMITTED":
                raise BatchDeletionError(
                    f"Cannot delete batch '{batch_id}': it contains Tally-imported (COMMITTED) voucher(s)."
                )

        # 3. Collect IDs owned by target batch vs referenced by other batches
        target_fids: set[str] = set()
        target_vids: set[str] = set()
        for it in manifest.get("items") or []:
            if it.get("file_id"):
                target_fids.add(str(it["file_id"]))
            if it.get("voucher_id"):
                target_vids.add(str(it["voucher_id"]))
            elif it.get("file_id"):
                target_vids.add(str(it["file_id"]))
            for src_vid in it.get("merged_from") or []:
                if src_vid:
                    target_vids.add(str(src_vid))
            for src_vid in it.get("split_from") or []:
                if src_vid:
                    target_vids.add(str(src_vid))
            for p in it.get("pages") or []:
                if isinstance(p, dict) and p.get("file_id"):
                    target_fids.add(str(p["file_id"]))

        other_fids: set[str] = set()
        other_vids: set[str] = set()
        if b_dir.exists():
            for other_mp in b_dir.glob("b_*/manifest.json"):
                if other_mp.parent.name == batch_id:
                    continue
                try:
                    other_m = json.loads(other_mp.read_text(encoding="utf-8"))
                except Exception:
                    continue
                for it in other_m.get("items") or []:
                    if it.get("file_id"):
                        other_fids.add(str(it["file_id"]))
                    if it.get("voucher_id"):
                        other_vids.add(str(it["voucher_id"]))
                    elif it.get("file_id"):
                        other_vids.add(str(it["file_id"]))
                    for src_vid in it.get("merged_from") or []:
                        if src_vid:
                            other_vids.add(str(src_vid))
                    for src_vid in it.get("split_from") or []:
                        if src_vid:
                            other_vids.add(str(src_vid))
                    for p in it.get("pages") or []:
                        if isinstance(p, dict) and p.get("file_id"):
                            other_fids.add(str(p["file_id"]))

        # 4. Delete accounting drafts & prep files for this batch
        deleted_drafts = 0
        if d_dir.exists():
            for df in d_dir.glob(f"{batch_id}__*.json"):
                try:
                    df.unlink()
                    deleted_drafts += 1
                except FileNotFoundError:
                    pass

        deleted_prep = 0
        for pf in prep_files:
            try:
                pf.unlink()
                deleted_prep += 1
            except FileNotFoundError:
                pass

        # 5. Delete unshared voucher group records
        deleted_vouchers = 0
        if g_dir.exists():
            for vid in sorted(target_vids - other_vids):
                try:
                    validate_safe_id(vid, "voucher_id")
                except ValueError:
                    continue
                vp = _safe_child_path(g_dir, f"{vid}.json")
                if vp.exists():
                    vp.unlink()
                    deleted_vouchers += 1

        # 6. Delete unshared upload directories (original PDFs & rendered page images)
        deleted_uploads = 0
        fids_to_delete = sorted(target_fids - other_fids)
        if u_dir.exists():
            for fid in fids_to_delete:
                try:
                    validate_safe_id(fid, "file_id")
                except ValueError:
                    continue
                up = _safe_child_path(u_dir, fid)
                if up.exists():
                    shutil.rmtree(up, ignore_errors=True)
                    deleted_uploads += 1

        # 7. Clean upload_index.json for deleted file_ids
        deleted_index_entries = 0
        if fids_to_delete and idx_path.exists():
            try:
                raw_idx = json.loads(idx_path.read_text(encoding="utf-8-sig"))
                if isinstance(raw_idx, list):
                    del_fid_set = set(fids_to_delete)
                    kept_idx = [e for e in raw_idx if str(e.get("file_id") or "") not in del_fid_set]
                    deleted_index_entries = len(raw_idx) - len(kept_idx)
                    if deleted_index_entries > 0:
                        _atomic_write_json(idx_path, kept_idx)
            except Exception:
                pass

        # 8. Delete the batch directory (manifest, results, grouping_summary, rejected_suggestions)
        shutil.rmtree(batch_path, ignore_errors=True)
        _BATCHES.pop(batch_id, None)

        # 9. Record deletion in grouping audit log
        try:
            _append_audit_event(
                audit_path=a_path,
                actor="user",
                operation="delete_batch",
                voucher_id=batch_id,
                affected_voucher_ids=sorted(target_vids),
                before_pages={},
                after_pages={},
                details={
                    "batch_id": batch_id,
                    "deleted_uploads": deleted_uploads,
                    "deleted_vouchers": deleted_vouchers,
                    "deleted_accounting_drafts": deleted_drafts,
                    "deleted_accounting_prep": deleted_prep,
                    "deleted_upload_index_entries": deleted_index_entries,
                },
            )
        except Exception:
            pass

        return {
            "status": "deleted",
            "batch_id": batch_id,
            "deleted": {
                "uploads": deleted_uploads,
                "vouchers": deleted_vouchers,
                "accounting_drafts": deleted_drafts,
                "accounting_prep": deleted_prep,
                "upload_index_entries": deleted_index_entries,
            },
        }


def archive_batch(
    batch_id: str,
    *,
    actor: str = "user",
    reason: str = "",
    batches_dir: Optional[Path] = None,
    audit_path: Optional[Path] = None,
) -> dict[str, Any]:
    """
    Safely archive a batch in-place in manifest.json without deleting or moving
    canonical OCR, accounting_prep, approved XML, or Tally idempotency records.
    """
    validate_safe_id(batch_id, "batch_id")
    b_dir = batches_dir or BATCHES_DIR
    a_path = audit_path or GROUPING_AUDIT_FILE
    batch_path = _safe_child_path(b_dir, batch_id)
    mp = _safe_child_path(batch_path, "manifest.json")
    if not mp.exists():
        raise FileNotFoundError(f"Batch not found: {batch_id}")

    with _REVIEW_LOCK:
        task = _TASKS.get(batch_id)
        if task is not None and not task.done():
            raise BatchDeletionError(
                f"Cannot archive batch '{batch_id}' while extraction is running."
            )
        manifest = _BATCHES[batch_id] if batch_id in _BATCHES else json.loads(mp.read_text(encoding="utf-8"))
        if str(manifest.get("status") or "").lower() == "running":
            raise BatchDeletionError(
                f"Cannot archive batch '{batch_id}' while batch status is 'running'."
            )
        now_iso = datetime.now(timezone.utc).isoformat()
        clean_actor = (actor or "user").strip() or "user"
        clean_reason = (reason or "").strip()
        manifest["archived"] = True
        manifest["archived_at"] = now_iso
        manifest["archived_by"] = clean_actor
        manifest["archive_reason"] = clean_reason
        hist = list(manifest.get("archive_history") or [])
        hist.append({
            "action": "archived",
            "timestamp": now_iso,
            "actor": clean_actor,
            "reason": clean_reason,
        })
        manifest["archive_history"] = hist
        _atomic_write_json(mp, _public_batch_view(manifest))
        if batch_id in _BATCHES:
            _BATCHES[batch_id] = manifest

        try:
            _append_audit_event(
                audit_path=a_path,
                actor=clean_actor,
                operation="archive_batch",
                voucher_id=batch_id,
                affected_voucher_ids=[
                    str(it.get("voucher_id") or it.get("file_id"))
                    for it in (manifest.get("items") or [])
                    if it.get("voucher_id") or it.get("file_id")
                ],
                before_pages={},
                after_pages={},
                details={"batch_id": batch_id, "reason": clean_reason, "archived_at": now_iso},
            )
        except Exception:
            pass

        return {
            "status": "archived",
            "batch_id": batch_id,
            "archived": True,
            "archived_at": now_iso,
            "archived_by": clean_actor,
            "archive_reason": clean_reason,
        }


def restore_batch(
    batch_id: str,
    *,
    actor: str = "user",
    reason: str = "",
    batches_dir: Optional[Path] = None,
    audit_path: Optional[Path] = None,
) -> dict[str, Any]:
    """
    Restore an archived batch to active lists without altering OCR, accounting,
    COMMITTED status, or Tally idempotency records.
    """
    validate_safe_id(batch_id, "batch_id")
    b_dir = batches_dir or BATCHES_DIR
    a_path = audit_path or GROUPING_AUDIT_FILE
    batch_path = _safe_child_path(b_dir, batch_id)
    mp = _safe_child_path(batch_path, "manifest.json")
    if not mp.exists():
        raise FileNotFoundError(f"Batch not found: {batch_id}")

    with _REVIEW_LOCK:
        manifest = _BATCHES[batch_id] if batch_id in _BATCHES else json.loads(mp.read_text(encoding="utf-8"))
        now_iso = datetime.now(timezone.utc).isoformat()
        clean_actor = (actor or "user").strip() or "user"
        clean_reason = (reason or "").strip()
        manifest["archived"] = False
        manifest["restored_at"] = now_iso
        manifest["restored_by"] = clean_actor
        hist = list(manifest.get("archive_history") or [])
        hist.append({
            "action": "restored",
            "timestamp": now_iso,
            "actor": clean_actor,
            "reason": clean_reason,
        })
        manifest["archive_history"] = hist
        _atomic_write_json(mp, _public_batch_view(manifest))
        if batch_id in _BATCHES:
            _BATCHES[batch_id] = manifest

        try:
            _append_audit_event(
                audit_path=a_path,
                actor=clean_actor,
                operation="restore_batch",
                voucher_id=batch_id,
                affected_voucher_ids=[
                    str(it.get("voucher_id") or it.get("file_id"))
                    for it in (manifest.get("items") or [])
                    if it.get("voucher_id") or it.get("file_id")
                ],
                before_pages={},
                after_pages={},
                details={"batch_id": batch_id, "reason": clean_reason, "restored_at": now_iso},
            )
        except Exception:
            pass

        return {
            "status": "restored",
            "batch_id": batch_id,
            "archived": False,
            "restored_at": now_iso,
            "restored_by": clean_actor,
        }

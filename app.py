from __future__ import annotations

from contextlib import asynccontextmanager
from datetime import datetime, timezone
import hashlib
import json
import os
import sys
import uuid
from pathlib import Path
from typing import Any, Optional

from dotenv import load_dotenv
from fastapi import FastAPI, File, Form, HTTPException, Request, UploadFile
from fastapi.responses import FileResponse, JSONResponse, PlainTextResponse, Response
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel, Field

from engine.batch_queue import (
    BATCHES_DIR,
    CORRECTION_AUDIT_FILE,
    BatchDeletionError,
    archive_batch,
    auto_group_batch,
    delete_batch,
    export_batch_document_results,
    export_batch_json,
    export_batch_timing_csv,
    get_batch,
    get_rejected_pair_keys,
    get_rejected_suggestions,
    get_result_audit_events,
    get_voucher_result,
    list_batches,
    mark_document_reviewed,
    recover_interrupted_batches,
    reject_suggested_group,
    restore_batch,
    retry_interrupted_batch,
    save_document_corrections,
    start_batch,
    sync_merged_voucher_to_batches,
    sync_moved_page_to_batches,
    sync_reordered_voucher_to_batches,
    sync_split_vouchers_to_batches,
    validate_safe_id,
)
from engine.exporter import export_results_csv, export_results_xlsx
from engine.general_extractor import (
    file_to_page_jpegs,
    get_env_model_config,
)
from engine.grouper import (
    GROUPING_AUDIT_FILE,
    UPLOAD_INDEX_FILE,
    VOUCHER_GROUPS_DIR,
    clear_staged_uploads,
    create_voucher_group,
    get_voucher_audit_events,
    get_voucher_group,
    list_active_voucher_groups,
    merge_vouchers,
    move_page,
    register_upload_and_check_duplicates,
    reorder_voucher_pages,
    split_voucher,
    update_voucher_status,
)
from engine.transaction_grouping import (
    analyze_and_group_vouchers,
    confirm_suggested_group,
    consolidate_transaction_pages,
)
from engine.accounting import interpret_and_validate_accounting
from engine.accounting_prep import (
    check_tally_date_compatibility,
    create_tally_ledger,
    create_tally_stock_item,
    evaluate_transaction_review_status,
    enrich_ledger_entries_with_descriptions,
    generate_voucher_xml_preview,
    prepare_accounting_proposal,
    validate_and_save_manual_mapping,
    validate_confirm_submission,
)

# Reuse tested Tally integration modules from tally_integration_poc without modifying them
_TALLY_POC_DIR = Path(__file__).resolve().parent / "tally_integration_poc"
if str(_TALLY_POC_DIR) not in sys.path:
    sys.path.insert(0, str(_TALLY_POC_DIR))

from idempotency import (  # noqa: E402
    DEFAULT_STORE_PATH as TALLY_IDEMPOTENCY_STORE,
    classify_existing_vouchers,
    compute_voucher_uid,
    query_daybook_vouchers,
    recover_uncertain,
    submit_voucher_idempotent,
    unlock_deleted_voucher,
)
from ledger_mapper import (  # noqa: E402
    DEFAULT_APPROVED_PATH as TALLY_APPROVED_MAPPINGS_PATH,
    load_approved_mappings,
    map_ledger_name,
    save_approved_mapping,
)
from master_sync import (  # noqa: E402
    DEFAULT_SNAPSHOT_PATH as TALLY_SNAPSHOT_PATH,
    discover_active_companies,
    load_snapshot as load_tally_snapshot,
    sync_masters,
)
from tally_client import post_tally_xml  # noqa: E402

load_dotenv(override=True)

UPLOAD_DIR = Path("data") / "uploads"
SUPPORTED_EXTS = {".jpg", ".jpeg", ".png", ".webp", ".bmp", ".tiff", ".tif", ".pdf"}
MAX_UPLOAD_BYTES = max(1, int(os.getenv("MAX_UPLOAD_MB", "25"))) * 1024 * 1024
UPLOAD_DIR.mkdir(parents=True, exist_ok=True)

@asynccontextmanager
async def _app_lifespan(_app: FastAPI):
    recover_interrupted_batches(
        batches_dir=BATCHES_DIR,
        groups_dir=VOUCHER_GROUPS_DIR,
        audit_path=GROUPING_AUDIT_FILE,
    )
    yield


app = FastAPI(title="Voucher OCR Batch Extractor", lifespan=_app_lifespan)
app.mount("/static", StaticFiles(directory="static"), name="static")


@app.middleware("http")
async def _no_cache_static_middleware(request: Request, call_next):
    response = await call_next(request)
    path = request.url.path
    if path == "/" or path.startswith("/static/"):
        response.headers["Cache-Control"] = "no-store, no-cache, must-revalidate, max-age=0"
        response.headers["Pragma"] = "no-cache"
    return response


class StartBatchPayload(BaseModel):
    files: list[dict[str, Any]] = Field(default_factory=list)
    voucher_groups: list[dict[str, Any]] = Field(default_factory=list)


class MergeVouchersPayload(BaseModel):
    voucher_ids: list[str]
    label: Optional[str] = None
    actor: str = "reviewer"


class AutoGroupPayload(BaseModel):
    batch_id: str
    auto_merge: bool = True
    actor: str = "auto_grouper"


class ConfirmSuggestionPayload(BaseModel):
    voucher_ids: list[str]
    expected_page_keys: dict[str, list[list[Any]]] = Field(default_factory=dict)
    batch_id: Optional[str] = None
    actor: str = "reviewer"


class RejectSuggestionPayload(BaseModel):
    batch_id: str
    voucher_ids: list[str]
    actor: str = "reviewer"
    reason: str = ""


class SplitVoucherPayload(BaseModel):
    split_after_index: int
    actor: str = "reviewer"


class ReorderVoucherPayload(BaseModel):
    new_order: list[int]
    actor: str = "reviewer"


class MovePagePayload(BaseModel):
    source_voucher_id: str
    file_id: str
    page_idx: int
    target_voucher_id: str
    target_index: Optional[int] = None
    actor: str = "reviewer"


class ApproveVoucherPayload(BaseModel):
    actor: str = "reviewer"
    reason: str = ""


class CorrectDocumentPayload(BaseModel):
    corrected_extracted: dict[str, Any]
    actor: str = "reviewer"
    reason: str = ""
    mark_reviewed: bool = False


class MarkReviewedPayload(BaseModel):
    actor: str = "reviewer"
    reason: str = ""


class ClearStagedPayload(BaseModel):
    file_ids: list[str] = Field(default_factory=list)


@app.get("/")
async def index():
    return FileResponse("static/index.html")


@app.get("/review")
async def review_page():
    return FileResponse("static/review.html")


@app.get("/api/env-model")
async def get_active_env_model():
    cfg = get_env_model_config()
    return {
        "provider": cfg["provider"],
        "model_id": cfg["model_id"],
        "batch_concurrency": cfg["batch_concurrency"],
        "ollama_base_url": cfg["ollama_base_url"],
        "has_api_key": bool(cfg["api_key"]),
    }


@app.post("/api/files/upload-batch")
async def upload_files_batch(
    files: list[UploadFile] = File(...),
    split_pdf: bool = Form(True),
):
    uploaded = []
    skipped = []
    created_groups = []

    for f in files:
        fname = Path(f.filename or "upload.jpg").name
        ext = Path(fname).suffix.lower()
        if ext not in SUPPORTED_EXTS:
            skipped.append({"filename": fname, "reason": f"Unsupported type: {ext or 'none'}"})
            continue

        raw = await f.read(MAX_UPLOAD_BYTES + 1)
        if not raw:
            skipped.append({"filename": fname, "reason": "Empty file"})
            continue
        if len(raw) > MAX_UPLOAD_BYTES:
            msg = f"File exceeds {MAX_UPLOAD_BYTES // (1024 * 1024)} MB upload limit"
            if len(files) == 1:
                raise HTTPException(status_code=413, detail=msg)
            skipped.append({"filename": fname, "reason": msg})
            continue

        pages = file_to_page_jpegs(raw, fname)
        file_id = f"f_{uuid.uuid4().hex[:8]}"
        folder = UPLOAD_DIR / file_id
        folder.mkdir(parents=True, exist_ok=True)

        page_urls = []
        for idx, jpg in enumerate(pages):
            (folder / f"page_{idx}.jpg").write_bytes(jpg)
            page_urls.append(f"/api/files/{file_id}/page/{idx}")

        dup_info = register_upload_and_check_duplicates(
            file_id=file_id,
            filename=fname,
            raw_bytes=raw,
            page_jpegs=pages,
            index_path=UPLOAD_INDEX_FILE,
            status="staged",
        )
        possible_by_page = {d["page_idx"]: d for d in dup_info["possible_duplicate_pages"]}

        if ext == ".pdf" and split_pdf and len(pages) > 1:
            for idx in range(len(pages)):
                page_label = f"{fname} [Page {idx + 1}/{len(pages)}]"
                warnings = []
                if dup_info["is_duplicate_file"]:
                    warnings.append({
                        "type": "exact_file_duplicate",
                        "duplicate_scope": dup_info.get("duplicate_scope", "previous_batch"),
                        "matched_file_id": dup_info["duplicate_of_file_id"],
                        "matched_filename": dup_info["duplicate_of_filename"],
                    })
                if idx in possible_by_page:
                    warnings.append({"type": "possible_duplicate_page", **possible_by_page[idx]})

                grp = create_voucher_group(
                    label=page_label,
                    pages=[{"file_id": file_id, "page_idx": idx}],
                    duplicate_warnings=warnings,
                    groups_dir=VOUCHER_GROUPS_DIR,
                    upload_dir=UPLOAD_DIR,
                    audit_path=GROUPING_AUDIT_FILE,
                )
                created_groups.append(grp)
                uploaded.append(
                    {
                        "file_id": file_id,
                        "voucher_id": grp["voucher_id"],
                        "filename": f"{Path(fname).stem}_p{idx + 1}.jpg",
                        "relative_path": page_label,
                        "page_count": 1,
                        "page_urls": [page_urls[idx]],
                        "pages": grp["pages"],
                        "status": grp["status"],
                        "duplicate_warnings": grp["duplicate_warnings"],
                        "duplicate_info": dup_info,
                    }
                )
        else:
            warnings = []
            if dup_info["is_duplicate_file"]:
                warnings.append({
                    "type": "exact_file_duplicate",
                    "duplicate_scope": dup_info.get("duplicate_scope", "previous_batch"),
                    "matched_file_id": dup_info["duplicate_of_file_id"],
                    "matched_filename": dup_info["duplicate_of_filename"],
                })
            for d in dup_info["possible_duplicate_pages"]:
                warnings.append({"type": "possible_duplicate_page", **d})

            grp = create_voucher_group(
                label=fname,
                pages=[{"file_id": file_id, "page_idx": idx} for idx in range(len(pages))],
                duplicate_warnings=warnings,
                groups_dir=VOUCHER_GROUPS_DIR,
                upload_dir=UPLOAD_DIR,
                audit_path=GROUPING_AUDIT_FILE,
            )
            created_groups.append(grp)
            uploaded.append(
                {
                    "file_id": file_id,
                    "voucher_id": grp["voucher_id"],
                    "filename": fname,
                    "relative_path": fname,
                    "page_count": len(pages),
                    "page_urls": page_urls,
                    "pages": grp["pages"],
                    "status": grp["status"],
                    "duplicate_warnings": grp["duplicate_warnings"],
                    "duplicate_info": dup_info,
                }
            )

    invalidate_grouping_summary()
    return {"uploaded": uploaded, "skipped": skipped, "voucher_groups": created_groups}


@app.post("/api/files/clear-staged")
async def api_clear_staged_uploads(payload: ClearStagedPayload):
    safe_ids = [_require_safe_id(fid, "file_id") for fid in payload.file_ids]
    removed = clear_staged_uploads(
        safe_ids or None,
        index_path=UPLOAD_INDEX_FILE,
        groups_dir=VOUCHER_GROUPS_DIR,
        upload_dir=UPLOAD_DIR,
        batches_dir=BATCHES_DIR,
    )
    invalidate_grouping_summary()
    return {"removed": removed}


def _require_safe_id(value: str, label: str) -> str:
    try:
        return validate_safe_id(value, label)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc


@app.get("/api/files/{file_id}/page/{page_idx}")
async def get_file_page(file_id: str, page_idx: int):
    safe_fid = _require_safe_id(file_id, "file_id")
    if page_idx < 0:
        raise HTTPException(status_code=400, detail="Invalid page index.")
    page_path = (UPLOAD_DIR / safe_fid / f"page_{page_idx}.jpg").resolve()
    if not page_path.is_relative_to(UPLOAD_DIR.resolve()) or not page_path.exists():
        raise HTTPException(status_code=404, detail="Page not found.")
    return Response(content=page_path.read_bytes(), media_type="image/jpeg")


@app.post("/api/batches/start")
async def api_start_batch(payload: StartBatchPayload):
    queue_items = payload.voucher_groups or payload.files
    if not queue_items:
        raise HTTPException(status_code=400, detail="No files or voucher groups queued.")
    for item in queue_items:
        if item.get("voucher_id"):
            _require_safe_id(str(item["voucher_id"]), "voucher_id")
        if item.get("file_id") or not item.get("voucher_id"):
            _require_safe_id(str(item.get("file_id", "")), "file_id")
        for pref in item.get("pages") or []:
            _require_safe_id(str(pref.get("file_id", "")), "file_id")
            pidx = pref.get("page_idx")
            if isinstance(pidx, bool) or not isinstance(pidx, int) or pidx < 0:
                raise HTTPException(status_code=400, detail=f"Invalid page_idx: {pidx!r}")
    batch = start_batch(
        queue_items,
        upload_dir=UPLOAD_DIR,
        groups_dir=VOUCHER_GROUPS_DIR,
        audit_path=GROUPING_AUDIT_FILE,
        index_path=UPLOAD_INDEX_FILE,
    )
    invalidate_grouping_summary(batch["batch_id"])
    return batch


@app.get("/api/vouchers")
async def api_list_vouchers():
    return {"vouchers": list_active_voucher_groups(groups_dir=VOUCHER_GROUPS_DIR)}


@app.post("/api/vouchers/merge")
async def api_merge_vouchers(payload: MergeVouchersPayload):
    for vid in payload.voucher_ids:
        _require_safe_id(vid, "voucher_id")
    try:
        merged = merge_vouchers(
            payload.voucher_ids,
            actor=payload.actor,
            label=payload.label,
            groups_dir=VOUCHER_GROUPS_DIR,
            upload_dir=UPLOAD_DIR,
            audit_path=GROUPING_AUDIT_FILE,
        )
        sync_merged_voucher_to_batches(
            merged,
            batches_dir=BATCHES_DIR,
            groups_dir=VOUCHER_GROUPS_DIR,
            audit_path=GROUPING_AUDIT_FILE,
        )
        invalidate_grouping_summary()
        return {"voucher": merged}
    except FileNotFoundError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc


@app.post("/api/vouchers/move-page")
async def api_move_voucher_page(payload: MovePagePayload):
    _require_safe_id(payload.source_voucher_id, "source_voucher_id")
    _require_safe_id(payload.target_voucher_id, "target_voucher_id")
    _require_safe_id(payload.file_id, "file_id")
    try:
        res = move_page(
            source_voucher_id=payload.source_voucher_id,
            file_id=payload.file_id,
            page_idx=payload.page_idx,
            target_voucher_id=payload.target_voucher_id,
            target_index=payload.target_index,
            actor=payload.actor,
            groups_dir=VOUCHER_GROUPS_DIR,
            upload_dir=UPLOAD_DIR,
            audit_path=GROUPING_AUDIT_FILE,
        )
        sync_moved_page_to_batches(
            res,
            payload.file_id,
            payload.page_idx,
            batches_dir=BATCHES_DIR,
            groups_dir=VOUCHER_GROUPS_DIR,
            audit_path=GROUPING_AUDIT_FILE,
        )
        refreshed_src = get_voucher_group(payload.source_voucher_id, groups_dir=VOUCHER_GROUPS_DIR)
        refreshed_dst = get_voucher_group(payload.target_voucher_id, groups_dir=VOUCHER_GROUPS_DIR)
        if refreshed_src:
            res["source"] = refreshed_src
        if refreshed_dst:
            res["target"] = refreshed_dst
        invalidate_grouping_summary()
        return res
    except FileNotFoundError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc


@app.get("/api/vouchers/{voucher_id}")
async def api_get_voucher(voucher_id: str):
    safe_vid = _require_safe_id(voucher_id, "voucher_id")
    grp = get_voucher_group(safe_vid, groups_dir=VOUCHER_GROUPS_DIR)
    if not grp:
        raise HTTPException(status_code=404, detail="Voucher not found.")
    return grp


@app.post("/api/vouchers/{voucher_id}/split")
async def api_split_voucher(voucher_id: str, payload: SplitVoucherPayload):
    safe_vid = _require_safe_id(voucher_id, "voucher_id")
    try:
        parts = split_voucher(
            safe_vid,
            payload.split_after_index,
            actor=payload.actor,
            groups_dir=VOUCHER_GROUPS_DIR,
            upload_dir=UPLOAD_DIR,
            audit_path=GROUPING_AUDIT_FILE,
        )
        sync_split_vouchers_to_batches(
            safe_vid,
            parts,
            batches_dir=BATCHES_DIR,
            groups_dir=VOUCHER_GROUPS_DIR,
            audit_path=GROUPING_AUDIT_FILE,
        )
        invalidate_grouping_summary()
        return {"vouchers": parts}
    except FileNotFoundError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc


@app.post("/api/vouchers/{voucher_id}/reorder")
async def api_reorder_voucher(voucher_id: str, payload: ReorderVoucherPayload):
    safe_vid = _require_safe_id(voucher_id, "voucher_id")
    try:
        updated = reorder_voucher_pages(
            safe_vid,
            payload.new_order,
            actor=payload.actor,
            groups_dir=VOUCHER_GROUPS_DIR,
            upload_dir=UPLOAD_DIR,
            audit_path=GROUPING_AUDIT_FILE,
        )
        sync_reordered_voucher_to_batches(
            updated,
            payload.new_order,
            batches_dir=BATCHES_DIR,
            groups_dir=VOUCHER_GROUPS_DIR,
            audit_path=GROUPING_AUDIT_FILE,
        )
        refreshed = get_voucher_group(safe_vid, groups_dir=VOUCHER_GROUPS_DIR)
        invalidate_grouping_summary()
        return {"voucher": refreshed or updated}
    except FileNotFoundError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc


@app.post("/api/vouchers/{voucher_id}/approve")
async def api_approve_voucher(voucher_id: str, payload: ApproveVoucherPayload):
    safe_vid = _require_safe_id(voucher_id, "voucher_id")
    try:
        updated = update_voucher_status(
            safe_vid,
            "approved",
            actor=payload.actor,
            reason=payload.reason,
            groups_dir=VOUCHER_GROUPS_DIR,
            audit_path=GROUPING_AUDIT_FILE,
        )
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    if not updated:
        raise HTTPException(status_code=404, detail="Voucher not found.")
    invalidate_grouping_summary()
    return {"voucher": updated}


@app.get("/api/vouchers/{voucher_id}/audit")
async def api_voucher_audit(voucher_id: str):
    safe_vid = _require_safe_id(voucher_id, "voucher_id")
    events = get_voucher_audit_events(safe_vid, audit_path=GROUPING_AUDIT_FILE)
    return {"voucher_id": safe_vid, "events": events}


@app.post("/api/vouchers/auto-group")
async def api_auto_group_vouchers(payload: AutoGroupPayload):
    safe_bid = _require_safe_id(payload.batch_id, "batch_id")
    batch = get_batch(safe_bid)
    if not batch:
        raise HTTPException(status_code=404, detail="Batch not found.")

    records = []
    for item in sorted(batch.get("items") or [], key=lambda it: it.get("index", 0)):
        if item.get("consolidated_into") or item.get("split_into") or item.get("status") == "archived":
            continue
        vid = item.get("voucher_id") or item.get("file_id")
        if not vid:
            continue
        grp = get_voucher_group(vid, groups_dir=VOUCHER_GROUPS_DIR)
        if not grp or grp.get("status") == "archived":
            continue
        res = get_voucher_result(safe_bid, vid)
        if not res or not res.get("extracted"):
            continue
        records.append({"voucher_id": vid, "group": grp, "extracted": res["extracted"]})

    analysis = analyze_and_group_vouchers(
        records,
        auto_merge=payload.auto_merge,
        actor=payload.actor,
        groups_dir=VOUCHER_GROUPS_DIR,
        upload_dir=UPLOAD_DIR,
        audit_path=GROUPING_AUDIT_FILE,
    )
    if payload.auto_merge:
        for merged_meta in analysis.get("auto_merged") or []:
            mvid = merged_meta.get("merged_voucher_id")
            if mvid:
                mgrp = get_voucher_group(mvid, groups_dir=VOUCHER_GROUPS_DIR)
                if mgrp:
                    sync_merged_voucher_to_batches(
                        mgrp,
                        grouping_origin="auto_grouped",
                        batches_dir=BATCHES_DIR,
                        groups_dir=VOUCHER_GROUPS_DIR,
                        audit_path=GROUPING_AUDIT_FILE,
                    )
    rejected_keys = get_rejected_pair_keys(safe_bid, batches_dir=BATCHES_DIR)
    if rejected_keys:
        analysis["suggested_groups"] = [
            s
            for s in analysis.get("suggested_groups") or []
            if tuple(sorted(str(v) for v in (s.get("voucher_ids") or []))) not in rejected_keys
        ]
    invalidate_grouping_summary(safe_bid)
    return analysis


@app.post("/api/vouchers/confirm-suggestion")
async def api_confirm_suggested_group(payload: ConfirmSuggestionPayload):
    for vid in payload.voucher_ids:
        _require_safe_id(vid, "voucher_id")
    pair_key = tuple(sorted(str(v) for v in payload.voucher_ids))
    if payload.batch_id:
        safe_bid = _require_safe_id(payload.batch_id, "batch_id")
        if pair_key in get_rejected_pair_keys(safe_bid, batches_dir=BATCHES_DIR):
            raise HTTPException(
                status_code=400,
                detail="This grouping suggestion was already rejected; use manual Merge if you still want to combine these documents.",
            )
    try:
        res = confirm_suggested_group(
            voucher_ids=payload.voucher_ids,
            expected_page_keys=payload.expected_page_keys,
            actor=payload.actor,
            groups_dir=VOUCHER_GROUPS_DIR,
            upload_dir=UPLOAD_DIR,
            audit_path=GROUPING_AUDIT_FILE,
        )
        if res.get("voucher"):
            sync_merged_voucher_to_batches(
                res["voucher"],
                grouping_origin="confirmed_suggestion",
                batches_dir=BATCHES_DIR,
                groups_dir=VOUCHER_GROUPS_DIR,
                audit_path=GROUPING_AUDIT_FILE,
            )
        invalidate_grouping_summary()
        return res
    except FileNotFoundError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc


@app.post("/api/vouchers/reject-suggestion")
async def api_reject_suggested_group(payload: RejectSuggestionPayload):
    safe_bid = _require_safe_id(payload.batch_id, "batch_id")
    for vid in payload.voucher_ids:
        _require_safe_id(vid, "voucher_id")
    try:
        res = reject_suggested_group(
            safe_bid,
            payload.voucher_ids,
            actor=payload.actor,
            reason=payload.reason,
            batches_dir=BATCHES_DIR,
            groups_dir=VOUCHER_GROUPS_DIR,
            audit_path=GROUPING_AUDIT_FILE,
        )
        invalidate_grouping_summary(safe_bid)
        return res
    except FileNotFoundError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc


@app.get("/api/batches/{batch_id}/grouping")
async def api_get_batch_grouping(batch_id: str):
    safe_bid = _require_safe_id(batch_id, "batch_id")
    batch = get_batch(safe_bid)
    if not batch:
        raise HTTPException(status_code=404, detail="Batch not found.")
    active_groups = list_active_voucher_groups(groups_dir=VOUCHER_GROUPS_DIR)
    report, from_cache = _get_or_compute_grouping_report(batch, active_groups)
    return {"batch_id": safe_bid, "grouping_report": report, "from_cache": from_cache}


class BatchArchivePayload(BaseModel):
    actor: str = "user"
    reason: str = ""


@app.get("/api/batches")
async def api_list_batches(include_archived: bool = False, archived_only: bool = False):
    return {
        "batches": list_batches(
            batches_dir=BATCHES_DIR,
            include_archived=include_archived,
            archived_only=archived_only,
        )
    }


@app.get("/api/batches/{batch_id}")
async def api_get_batch(batch_id: str):
    safe_bid = _require_safe_id(batch_id, "batch_id")
    batch = get_batch(safe_bid)
    if not batch:
        raise HTTPException(status_code=404, detail="Batch not found.")
    return batch


@app.delete("/api/batches/{batch_id}")
async def api_delete_batch(batch_id: str):
    safe_bid = _require_safe_id(batch_id, "batch_id")
    try:
        return delete_batch(
            safe_bid,
            batches_dir=BATCHES_DIR,
            upload_dir=UPLOAD_DIR,
            groups_dir=VOUCHER_GROUPS_DIR,
            drafts_dir=ACCOUNTING_DRAFTS_DIR,
            prep_dir=ACCOUNTING_PREP_DIR,
            upload_index_path=UPLOAD_INDEX_FILE,
            idempotency_store_path=TALLY_IDEMPOTENCY_STORE,
            audit_path=GROUPING_AUDIT_FILE,
        )
    except FileNotFoundError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc
    except BatchDeletionError as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc


@app.post("/api/batches/{batch_id}/archive")
async def api_archive_batch(batch_id: str, payload: Optional[BatchArchivePayload] = None):
    safe_bid = _require_safe_id(batch_id, "batch_id")
    body = payload or BatchArchivePayload()
    try:
        return archive_batch(
            safe_bid,
            actor=body.actor,
            reason=body.reason,
            batches_dir=BATCHES_DIR,
            audit_path=GROUPING_AUDIT_FILE,
        )
    except FileNotFoundError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc
    except BatchDeletionError as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc


@app.post("/api/batches/{batch_id}/restore")
async def api_restore_batch(batch_id: str, payload: Optional[BatchArchivePayload] = None):
    safe_bid = _require_safe_id(batch_id, "batch_id")
    body = payload or BatchArchivePayload()
    try:
        return restore_batch(
            safe_bid,
            actor=body.actor,
            reason=body.reason,
            batches_dir=BATCHES_DIR,
            audit_path=GROUPING_AUDIT_FILE,
        )
    except FileNotFoundError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc


@app.get("/api/batches/{batch_id}/result/{file_id}")
async def api_get_voucher_result(batch_id: str, file_id: str):
    safe_bid = _require_safe_id(batch_id, "batch_id")
    safe_fid = _require_safe_id(file_id, "file_id")
    res = get_voucher_result(safe_bid, safe_fid)
    if not res:
        raise HTTPException(status_code=404, detail="Result not ready or not found.")
    return res


@app.post("/api/batches/{batch_id}/retry-interrupted")
async def api_retry_interrupted_batch(batch_id: str, include_failed: bool = False):
    safe_bid = _require_safe_id(batch_id, "batch_id")
    try:
        batch = retry_interrupted_batch(
            safe_bid,
            include_failed=include_failed,
            upload_dir=UPLOAD_DIR,
            groups_dir=VOUCHER_GROUPS_DIR,
            audit_path=GROUPING_AUDIT_FILE,
        )
        invalidate_grouping_summary(safe_bid)
        return batch
    except FileNotFoundError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc


@app.post("/api/batches/{batch_id}/result/{file_id}/correct")
async def api_correct_document_result(batch_id: str, file_id: str, payload: CorrectDocumentPayload):
    safe_bid = _require_safe_id(batch_id, "batch_id")
    safe_fid = _require_safe_id(file_id, "file_id")
    try:
        res = save_document_corrections(
            safe_bid,
            safe_fid,
            payload.corrected_extracted,
            actor=payload.actor,
            reason=payload.reason,
            mark_reviewed=payload.mark_reviewed,
            correction_audit_path=CORRECTION_AUDIT_FILE,
            groups_dir=VOUCHER_GROUPS_DIR,
            grouping_audit_path=GROUPING_AUDIT_FILE,
        )
        invalidate_grouping_summary(safe_bid)
        return res
    except FileNotFoundError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc


@app.post("/api/batches/{batch_id}/result/{file_id}/mark-reviewed")
async def api_mark_document_reviewed(batch_id: str, file_id: str, payload: MarkReviewedPayload):
    safe_bid = _require_safe_id(batch_id, "batch_id")
    safe_fid = _require_safe_id(file_id, "file_id")
    try:
        res = mark_document_reviewed(
            safe_bid,
            safe_fid,
            actor=payload.actor,
            reason=payload.reason,
            correction_audit_path=CORRECTION_AUDIT_FILE,
            groups_dir=VOUCHER_GROUPS_DIR,
            grouping_audit_path=GROUPING_AUDIT_FILE,
        )
        invalidate_grouping_summary(safe_bid)
        return res
    except FileNotFoundError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc


@app.get("/api/batches/{batch_id}/result/{file_id}/export/{fmt}")
async def api_export_single_document(batch_id: str, file_id: str, fmt: str):
    safe_bid = _require_safe_id(batch_id, "batch_id")
    safe_fid = _require_safe_id(file_id, "file_id")
    fmt_clean = (fmt or "").lower().strip()
    docs = export_batch_document_results(safe_bid, file_id=safe_fid)
    if not docs:
        raise HTTPException(status_code=404, detail="Document result not found.")
    if fmt_clean == "json":
        doc = docs[0]
        payload = {
            "batch_id": safe_bid,
            "file_id": safe_fid,
            "filename": doc.get("filename"),
            "status": doc.get("status"),
            "extracted": doc.get("extracted"),
            "corrected_extracted": doc.get("corrected_extracted"),
            "reviewed_snapshot": doc.get("reviewed_snapshot"),
        }
        return JSONResponse(
            content=payload,
            headers={"Content-Disposition": f'attachment; filename="{safe_bid}_{safe_fid}.json"'},
        )
    if fmt_clean == "csv":
        csv_text = export_results_csv(docs)
        return PlainTextResponse(
            content=csv_text,
            media_type="text/csv",
            headers={"Content-Disposition": f'attachment; filename="{safe_bid}_{safe_fid}.csv"'},
        )
    if fmt_clean == "xlsx":
        xlsx_bytes = export_results_xlsx(docs)
        return Response(
            content=xlsx_bytes,
            media_type="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
            headers={"Content-Disposition": f'attachment; filename="{safe_bid}_{safe_fid}.xlsx"'},
        )
    raise HTTPException(status_code=400, detail="Unsupported export format. Use xlsx, csv, or json.")


@app.get("/api/batches/{batch_id}/export/{fmt}")
async def api_export_batch_format(batch_id: str, fmt: str):
    safe_bid = _require_safe_id(batch_id, "batch_id")
    fmt_clean = (fmt or "").lower().strip()
    if fmt_clean == "json":
        data = export_batch_json(safe_bid)
        if not data:
            raise HTTPException(status_code=404, detail="Batch not found.")
        return JSONResponse(
            content=data,
            headers={"Content-Disposition": f'attachment; filename="batch_{safe_bid}.json"'},
        )
    docs = export_batch_document_results(safe_bid)
    if not docs:
        if not get_batch(safe_bid):
            raise HTTPException(status_code=404, detail="Batch not found.")
    if fmt_clean == "csv":
        csv_text = export_results_csv(docs)
        return PlainTextResponse(
            content=csv_text,
            media_type="text/csv",
            headers={"Content-Disposition": f'attachment; filename="batch_{safe_bid}_extracted.csv"'},
        )
    if fmt_clean == "xlsx":
        xlsx_bytes = export_results_xlsx(docs)
        return Response(
            content=xlsx_bytes,
            media_type="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
            headers={"Content-Disposition": f'attachment; filename="batch_{safe_bid}_extracted.xlsx"'},
        )
    raise HTTPException(status_code=400, detail="Unsupported export format. Use xlsx, csv, or json.")


@app.get("/api/batches/{batch_id}/result/{file_id}/audit")
async def api_get_result_audit(batch_id: str, file_id: str):
    safe_bid = _require_safe_id(batch_id, "batch_id")
    safe_fid = _require_safe_id(file_id, "file_id")
    return {
        "batch_id": safe_bid,
        "file_id": safe_fid,
        "events": get_result_audit_events(
            safe_bid,
            safe_fid,
            correction_audit_path=CORRECTION_AUDIT_FILE,
            grouping_audit_path=GROUPING_AUDIT_FILE,
        ),
    }


@app.get("/api/batches/{batch_id}/download")
async def api_download_batch(batch_id: str):
    safe_bid = _require_safe_id(batch_id, "batch_id")
    data = export_batch_json(safe_bid)
    if not data:
        raise HTTPException(status_code=404, detail="Batch not found.")
    return JSONResponse(
        content=data,
        headers={"Content-Disposition": f'attachment; filename="batch_{safe_bid}.json"'},
    )


@app.get("/api/batches/{batch_id}/timing-csv")
async def api_download_timing_csv(batch_id: str):
    safe_bid = _require_safe_id(batch_id, "batch_id")
    csv_text = export_batch_timing_csv(safe_bid)
    if csv_text is None:
        raise HTTPException(status_code=404, detail="Batch not found.")
    return PlainTextResponse(
        content=csv_text,
        media_type="text/csv",
        headers={"Content-Disposition": f'attachment; filename="batch_{safe_bid}_timing.csv"'},
    )


TALLY_SETTINGS_FILE = Path("data") / "tally_settings.json"
APP_SETTINGS_FILE = Path("data") / "app_settings.json"
ACCOUNTING_PREP_DIR = Path("data") / "accounting_prep"
ACCOUNTING_PREP_DIR.mkdir(parents=True, exist_ok=True)
ACCOUNTING_DRAFTS_DIR = Path("data") / "accounting_drafts"
ACCOUNTING_DRAFTS_DIR.mkdir(parents=True, exist_ok=True)


def _load_json_file(path: Path, default: Any) -> Any:
    if not path.exists():
        return default
    text = path.read_text(encoding="utf-8").strip()
    return json.loads(text) if text else default


def _default_tally_port() -> int:
    raw_port = (os.getenv("TALLY_PORT") or "").strip()
    if raw_port.isdigit():
        return int(raw_port)
    raw_url = (os.getenv("TALLY_URL") or "").strip()
    if raw_url:
        try:
            from urllib.parse import urlparse
            parsed = urlparse(raw_url)
            if parsed.port:
                return int(parsed.port)
        except Exception:
            pass
    return 9100


def _get_tally_settings() -> dict[str, Any]:
    return _load_json_file(
        TALLY_SETTINGS_FILE,
        {"host": "localhost", "port": _default_tally_port(), "company_name": "", "mode": "Educational / Local"},
    )


def _get_app_settings() -> dict[str, Any]:
    return _load_json_file(
        APP_SETTINGS_FILE,
        {
            "batch_concurrency": int(os.getenv("BATCH_CONCURRENCY", "1")),
            "max_upload_mb": int(os.getenv("MAX_UPLOAD_MB", "25")),
            "split_pdf_default": True,
            "require_review_before_accounting": True,
        },
    )


def _tally_url_from_settings(cfg: dict[str, Any]) -> str:
    host = str(cfg.get("host") or "localhost").strip()
    port = int(cfg.get("port") or _default_tally_port())
    return f"http://{host}:{port}"


class TallySettingsPayload(BaseModel):
    host: str = "localhost"
    port: int = _default_tally_port()
    company_name: str = ""
    mode: str = "Educational / Local"
    client_company_name: str = ""
    client_company_gstin: str = ""


class AppSettingsPayload(BaseModel):
    batch_concurrency: int = 1
    max_upload_mb: int = 25
    split_pdf_default: bool = True
    require_review_before_accounting: bool = True


class AccountingPreparePayload(BaseModel):
    batch_id: str
    file_id: str
    voucher_type_override: Optional[str] = None
    party_ledger_override: Optional[str] = None
    counter_ledger_override: Optional[str] = None
    item_ledger_overrides: Optional[dict[str, str]] = None
    narration_override: Optional[str] = None
    confirmed_governing_date: Optional[str] = None
    date_decision_role: Optional[str] = None
    date_decision_reason: Optional[str] = None
    date_decision_actor: str = "accountant"


class AccountingConfirmPayload(BaseModel):
    batch_id: str
    file_id: str
    voucher_type: str
    voucher_date: str
    party_ledger: str
    reference: str = ""
    narration: str = ""
    ledger_entries: list[dict[str, Any]]
    save_alias_extracted_name: Optional[str] = None
    save_alias_target_ledger: Optional[str] = None
    save_alias_role: str = "party"
    approved_aliases: list[dict[str, Any]] = Field(default_factory=list)
    approved_stock_aliases: list[dict[str, Any]] = Field(default_factory=list)
    inventory_entries: list[dict[str, Any]] = Field(default_factory=list)
    actor: str = "reviewer"


class ApproveMappingPayload(BaseModel):
    extracted_name: str
    target_ledger: str
    voucher_type: str
    role: str = "party"
    actor: str = "reviewer"


class TallyImportPayload(BaseModel):
    items: list[dict[str, str]]  # [{"batch_id": "...", "file_id": "..."}]


class TallySyncPayload(BaseModel):
    company_name: Optional[str] = None


class CreateStockItemPayload(BaseModel):
    stock_item_name: str
    base_units: str = "NOS"
    parent_group: str = "Primary"
    approved_by_user: bool = False
    actor: str = "reviewer"


class CreateLedgerPayload(BaseModel):
    ledger_name: str
    parent_group: str
    voucher_type: str
    role: str = "party"
    gstin: str = ""
    state: str = ""
    is_billwise_on: Optional[bool] = None
    gst_duty_head: str = ""
    approved_by_user: bool = False
    actor: str = "reviewer"


def _grouping_summary_path(batch_id: str) -> Path:
    safe_bid = _require_safe_id(batch_id, "batch_id")
    return BATCHES_DIR / safe_bid / "grouping_summary.json"


def invalidate_grouping_summary(batch_id: Optional[str] = None) -> None:
    if batch_id:
        p = _grouping_summary_path(batch_id)
        if p.exists():
            p.unlink(missing_ok=True)
        return
    if BATCHES_DIR.exists():
        for sp in BATCHES_DIR.glob("b_*/grouping_summary.json"):
            sp.unlink(missing_ok=True)


def _compute_grouping_fingerprint(
    target_batch: dict[str, Any],
    active_groups: list[dict[str, Any]],
) -> str:
    bid = str(target_batch.get("batch_id") or "")
    rejected_keys = sorted(list(k) for k in get_rejected_pair_keys(bid, batches_dir=BATCHES_DIR)) if bid else []
    payload = {
        "batch_id": bid,
        "status": target_batch.get("status"),
        "completed_count": target_batch.get("completed_count", 0),
        "finished_at": target_batch.get("finished_at"),
        "items": [
            (it.get("voucher_id") or it.get("file_id"), it.get("status"), it.get("finished_at"))
            for it in (target_batch.get("items") or [])
        ],
        "active_groups": [
            (g.get("voucher_id"), g.get("status"), g.get("page_count"), g.get("updated_at"))
            for g in sorted(active_groups, key=lambda x: str(x.get("voucher_id") or ""))
        ],
        "rejected_keys": rejected_keys,
    }
    return hashlib.sha256(json.dumps(payload, sort_keys=True).encode("utf-8")).hexdigest()


def _get_or_compute_grouping_report(
    target_batch: dict[str, Any],
    active_groups: list[dict[str, Any]],
) -> tuple[dict[str, Any], bool]:
    """Return `(grouping_report, from_cache)` avoiding O(N^2) reanalysis when unchanged."""
    bid = target_batch["batch_id"]
    fp = _compute_grouping_fingerprint(target_batch, active_groups)
    sp = _grouping_summary_path(bid)

    if sp.exists():
        try:
            cached = json.loads(sp.read_text(encoding="utf-8"))
            if cached.get("fingerprint") == fp and isinstance(cached.get("report"), dict):
                return cached["report"], True
        except Exception:
            pass

    active_by_id = {g.get("voucher_id"): g for g in active_groups if g.get("voucher_id")}
    records = []
    persisted_groups: list[dict[str, Any]] = []
    for it in sorted(target_batch.get("items") or [], key=lambda item: item.get("index", 0)):
        if it.get("consolidated_into") or it.get("split_into") or it.get("status") == "archived":
            continue
        vid = it.get("voucher_id") or it.get("file_id")
        if not vid:
            continue
        if it.get("consolidated") or it.get("merged_from"):
            persisted_groups.append(
                {
                    "voucher_id": vid,
                    "filename": it.get("relative_path") or it.get("filename") or vid,
                    "source_voucher_ids": list(it.get("merged_from") or []),
                    "page_count": int(it.get("page_count") or len(it.get("pages") or []) or 1),
                    "grouping_origin": it.get("grouping_origin") or "manual_merged",
                    "status": it.get("status") or "extracted",
                }
            )
        grp = active_by_id.get(vid) or get_voucher_group(vid, groups_dir=VOUCHER_GROUPS_DIR)
        res = get_voucher_result(bid, vid)
        if grp and grp.get("status") != "archived" and res and res.get("extracted"):
            records.append({"voucher_id": vid, "group": grp, "extracted": res["extracted"]})

    rejected_keys = get_rejected_pair_keys(bid, batches_dir=BATCHES_DIR)
    rejected_list = get_rejected_suggestions(bid, batches_dir=BATCHES_DIR)
    total_pages = sum(int(g.get("page_count") or len(g.get("pages") or [])) for g in active_groups)
    report: dict[str, Any] = {
        "batch_id": bid,
        "persisted_groups": persisted_groups,
        "auto_merged": [],
        "suggested_groups": [],
        "rejected_suggestions": rejected_list,
        "kept_separate_count": 0,
        "counts": {
            "page_count": total_pages,
            "document_count": len(active_groups),
            "accounting_transaction_count": len(active_groups),
        },
    }
    if records:
        analysis = analyze_and_group_vouchers(
            records,
            auto_merge=False,
            groups_dir=VOUCHER_GROUPS_DIR,
            upload_dir=UPLOAD_DIR,
            audit_path=GROUPING_AUDIT_FILE,
        )
        filtered_suggestions = [
            s
            for s in analysis["suggested_groups"]
            if tuple(sorted(str(v) for v in (s.get("voucher_ids") or []))) not in rejected_keys
        ]
        merged_ids = {vid for m in analysis["auto_merged"] for vid in m.get("source_voucher_ids", [])}
        persisted_ids = {g["voucher_id"] for g in persisted_groups}
        sug_ids = {vid for s in filtered_suggestions for vid in s.get("voucher_ids", [])}
        report = {
            "batch_id": bid,
            "persisted_groups": persisted_groups,
            "auto_merged": analysis["auto_merged"],
            "suggested_groups": filtered_suggestions,
            "rejected_suggestions": rejected_list,
            "kept_separate_count": sum(
                1
                for r in records
                if r["voucher_id"] not in merged_ids
                and r["voucher_id"] not in persisted_ids
                and r["voucher_id"] not in sug_ids
            ),
            "counts": analysis["counts"],
        }

    sp.parent.mkdir(parents=True, exist_ok=True)
    sp.write_text(json.dumps({"fingerprint": fp, "report": report}, indent=2), encoding="utf-8")
    return report, False


@app.get("/api/dashboard")
async def api_dashboard(batch_id: Optional[str] = None):
    batches = list_batches(batches_dir=BATCHES_DIR)
    archived_batches = list_batches(batches_dir=BATCHES_DIR, archived_only=True)
    archived_bids = {str(b.get("batch_id") or "") for b in archived_batches if b.get("batch_id")}
    archived_vids: set[str] = set()
    for abid in archived_bids:
        ab = get_batch(abid) or {}
        for it in ab.get("items") or []:
            if it.get("voucher_id"):
                archived_vids.add(str(it["voucher_id"]))
            if it.get("file_id"):
                archived_vids.add(str(it["file_id"]))
            for sv in (it.get("merged_from") or []) + (it.get("split_from") or []):
                if sv:
                    archived_vids.add(str(sv))

    all_active_groups = list_active_voucher_groups(groups_dir=VOUCHER_GROUPS_DIR)
    active_groups = [g for g in all_active_groups if str(g.get("voucher_id") or "") not in archived_vids]

    target_batch = None
    if batch_id:
        safe_bid = _require_safe_id(batch_id, "batch_id")
        cand = get_batch(safe_bid)
        if cand and not cand.get("archived"):
            target_batch = cand
    elif batches:
        target_batch = get_batch(batches[0]["batch_id"])

    if target_batch:
        total_pages = 0
    else:
        total_pages = 0
    pending_reviews = 0
    reviewed_count = 0
    grouping_report_cached = False
    grouping_report = {
        "batch_id": target_batch["batch_id"] if target_batch else None,
        "auto_merged": [],
        "suggested_groups": [],
        "kept_separate_count": 0,
        "counts": {
            "page_count": total_pages,
            "document_count": 0,
            "accounting_transaction_count": 0,
        },
    }

    if target_batch:
        if (
            target_batch.get("status") == "completed"
            and not target_batch.get("auto_grouped_on_complete")
            and not target_batch.get("archived")
            and len(target_batch.get("review_items") or []) >= 2
        ):
            try:
                auto_group_batch(
                    target_batch["batch_id"],
                    batches_dir=BATCHES_DIR,
                    groups_dir=VOUCHER_GROUPS_DIR,
                    upload_dir=UPLOAD_DIR,
                    audit_path=GROUPING_AUDIT_FILE,
                )
                target_batch = get_batch(target_batch["batch_id"]) or target_batch
            except Exception:
                pass
        batches = list_batches(batches_dir=BATCHES_DIR)
        for it in target_batch.get("items") or []:
            if it.get("consolidated_into") or it.get("split_into") or it.get("status") == "archived":
                continue
            st = it.get("status") or ""
            if st in ("review_required", "extracted"):
                pending_reviews += 1
            elif st in ("reviewed", "approved"):
                reviewed_count += 1
        grouping_report, grouping_report_cached = _get_or_compute_grouping_report(target_batch, active_groups)
        total_pages = int((grouping_report.get("counts") or {}).get("page_count") or 0)

    all_prep_records = [_load_json_file(pf, {}) for pf in ACCOUNTING_PREP_DIR.glob("*.json")]
    prep_records = [p for p in all_prep_records if str(p.get("batch_id") or "") not in archived_bids]
    ready_for_tally = sum(1 for p in prep_records if p.get("ready_for_tally"))
    app_uids = {p.get("voucher_uid") for p in prep_records if p.get("voucher_uid")}

    idem_store = _load_json_file(TALLY_IDEMPOTENCY_STORE, {"vouchers": {}})
    idem_vouchers = idem_store.get("vouchers") or {}
    # Count only application workflow vouchers (not standalone POC fixtures)
    app_imported_count = sum(
        1 for uid in app_uids if (idem_vouchers.get(uid) or {}).get("state") == "COMMITTED"
    )
    poc_imported_count = sum(
        1 for uid, v in idem_vouchers.items() if uid not in app_uids and v.get("state") == "COMMITTED"
    )

    persisted_auto = sum(
        1 for g in (grouping_report.get("persisted_groups") or []) if g.get("grouping_origin") == "auto_grouped"
    )
    selected_batch_info = None
    if target_batch:
        t_bid = target_batch.get("batch_id")
        has_committed = any(
            str(p.get("batch_id") or "") == str(t_bid)
            and (
                str(p.get("tally_status") or "").upper() == "COMMITTED"
                or (
                    p.get("voucher_uid")
                    and (idem_vouchers.get(p.get("voucher_uid")) or {}).get("state") == "COMMITTED"
                )
            )
            for p in prep_records
        )
        selected_batch_info = {
            "batch_id": t_bid,
            "status": target_batch.get("status"),
            "total_files": target_batch.get("total_files", 0),
            "total_images": target_batch.get("total_images", 0),
            "model_id": target_batch.get("model_id") or "",
            "started_at": target_batch.get("started_at"),
            "finished_at": target_batch.get("finished_at"),
            "has_committed_tally": has_committed,
        }
    return {
        "metrics": {
            "total_uploaded_pages": total_pages,
            "identified_documents": grouping_report["counts"]["document_count"],
            "accounting_transactions": grouping_report["counts"]["accounting_transaction_count"],
            "auto_grouped_count": persisted_auto + len(grouping_report["auto_merged"]),
            "groups_requiring_confirmation": len(grouping_report["suggested_groups"]),
            "kept_separate_count": grouping_report["kept_separate_count"],
            "pending_extraction_reviews": pending_reviews,
            "transactions_ready_for_accounting": reviewed_count,
            "vouchers_ready_for_tally": ready_for_tally,
            "successfully_imported_vouchers": app_imported_count,
            "poc_imported_vouchers": poc_imported_count,
        },
        "selected_batch": selected_batch_info,
        "grouping_report": grouping_report,
        "grouping_report_cached": grouping_report_cached,
        "recent_batches": batches[:10],
        "archived_batches": archived_batches,
    }


@app.get("/api/accounting/transactions")
async def api_accounting_transactions(batch_id: Optional[str] = None):
    batches = list_batches(batches_dir=BATCHES_DIR)
    avail_batches = [
        {"batch_id": b["batch_id"], "status": b.get("status"), "total_files": b.get("total_files", 0)}
        for b in batches
    ]
    target_bid = _require_safe_id(batch_id, "batch_id") if batch_id else (batches[0]["batch_id"] if batches else None)
    if not target_bid:
        return {"batch_id": None, "available_batches": avail_batches, "transactions": []}
    batch = get_batch(target_bid)
    if not batch:
        return {"batch_id": target_bid, "transactions": []}

    app_cfg = _get_app_settings()
    require_review = bool(app_cfg.get("require_review_before_accounting", True))

    txs = []
    for it in batch.get("items") or []:
        if it.get("consolidated_into") or it.get("split_into") or it.get("status") == "archived":
            continue
        fid = it.get("file_id") or it.get("voucher_id")
        if not fid:
            continue
        res = get_voucher_result(target_bid, fid)
        if not res or not res.get("extracted"):
            continue
        prep_path = ACCOUNTING_PREP_DIR / f"{target_bid}__{fid}.json"
        saved_prep = _load_json_file(prep_path, None)
        rev_ok, rev_reasons, src_statuses = evaluate_transaction_review_status(batch, str(fid), res)
        txs.append({
            "batch_id": target_bid,
            "file_id": fid,
            "filename": it.get("relative_path") or it.get("filename") or fid,
            "review_status": it.get("status"),
            "review_gate_ok": rev_ok,
            "review_gate_reasons": rev_reasons,
            "require_review_before_accounting": require_review,
            "source_documents": src_statuses,
            "consolidated": bool(it.get("consolidated") or res.get("consolidated")),
            "extracted": res.get("corrected_extracted") or res.get("extracted"),
            "accounting_prep": saved_prep,
        })
    return {
        "batch_id": target_bid,
        "available_batches": avail_batches,
        "transactions": txs,
        "require_review_before_accounting": require_review,
    }


@app.post("/api/accounting/prepare")
async def api_accounting_prepare(payload: AccountingPreparePayload):
    safe_bid = _require_safe_id(payload.batch_id, "batch_id")
    safe_fid = _require_safe_id(payload.file_id, "file_id")
    batch = get_batch(safe_bid)
    if batch and batch.get("archived"):
        raise HTTPException(status_code=409, detail=f"Batch '{safe_bid}' is archived. Restore it before confirming accounting.")
    res = get_voucher_result(safe_bid, safe_fid)
    if not res or not res.get("extracted"):
        raise HTTPException(status_code=404, detail="Extracted document not found.")

    app_cfg = _get_app_settings()
    require_review = bool(app_cfg.get("require_review_before_accounting", True))
    if require_review:
        rev_ok, rev_reasons, _ = evaluate_transaction_review_status(batch, safe_fid, res)
        if not rev_ok:
            raise HTTPException(status_code=400, detail=rev_reasons[0])

    doc = res.get("corrected_extracted") or res.get("extracted")
    snap = load_tally_snapshot(TALLY_SNAPSHOT_PATH)
    tally_cfg = _get_tally_settings()
    approved_maps = load_approved_mappings(TALLY_APPROVED_MAPPINGS_PATH)

    draft_path = ACCOUNTING_DRAFTS_DIR / f"{safe_bid}__{safe_fid}.json"
    draft = _load_json_file(draft_path, {})
    if not isinstance(draft, dict):
        draft = {}
    draft_changed = False
    for field_name, incoming in (
        ("voucher_type_override", payload.voucher_type_override),
        ("party_ledger_override", payload.party_ledger_override),
        ("counter_ledger_override", payload.counter_ledger_override),
        ("narration_override", payload.narration_override),
    ):
        if incoming is not None:
            clean_val = str(incoming).strip()
            if not clean_val or (field_name == "voucher_type_override" and clean_val.lower() == "unknown"):
                if field_name in draft:
                    draft.pop(field_name, None)
                    draft_changed = True
            elif draft.get(field_name) != clean_val:
                draft[field_name] = clean_val
                draft_changed = True
    if payload.item_ledger_overrides is not None:
        clean_item_ov = {
            str(k).strip(): str(v).strip()
            for k, v in payload.item_ledger_overrides.items()
            if str(k).strip() and str(v or "").strip()
        }
        if not clean_item_ov:
            if "item_ledger_overrides" in draft:
                draft.pop("item_ledger_overrides", None)
                draft_changed = True
        elif draft.get("item_ledger_overrides") != clean_item_ov:
            draft["item_ledger_overrides"] = clean_item_ov
            draft_changed = True
    if payload.confirmed_governing_date is not None:
        clean_gd = str(payload.confirmed_governing_date).strip().replace("-", "")
        if not clean_gd:
            if "date_decision" in draft:
                draft.pop("date_decision", None)
                draft_changed = True
        else:
            if len(clean_gd) != 8 or not clean_gd.isdigit():
                raise HTTPException(status_code=400, detail="confirmed_governing_date must be valid YYYYMMDD or YYYY-MM-DD.")
            iso_gd = f"{clean_gd[0:4]}-{clean_gd[4:6]}-{clean_gd[6:8]}"
            draft["date_decision"] = {
                "confirmed_date": iso_gd,
                "confirmed_date_yyyymmdd": clean_gd,
                "selected_role": (payload.date_decision_role or "").strip(),
                "reason": (payload.date_decision_reason or "").strip(),
                "confirmed_by": (payload.date_decision_actor or "accountant").strip(),
                "confirmed_at": datetime.now(timezone.utc).isoformat(),
            }
            draft_changed = True
    if draft_changed:
        ACCOUNTING_DRAFTS_DIR.mkdir(parents=True, exist_ok=True)
        draft_path.write_text(json.dumps(draft, indent=2), encoding="utf-8")

    eff_vtype = draft.get("voucher_type_override")
    eff_party = draft.get("party_ledger_override")
    eff_counter = draft.get("counter_ledger_override")
    eff_item_ledgers = draft.get("item_ledger_overrides") if isinstance(draft.get("item_ledger_overrides"), dict) else None
    eff_narration = draft.get("narration_override")
    eff_date_decision = draft.get("date_decision") if isinstance(draft.get("date_decision"), dict) else None

    proposal = prepare_accounting_proposal(
        batch_id=safe_bid,
        file_id=safe_fid,
        doc=doc,
        snapshot=snap,
        tally_cfg=tally_cfg,
        approved_mappings=approved_maps,
        voucher_type_override=eff_vtype,
        party_ledger_override=eff_party,
        counter_ledger_override=eff_counter,
        item_ledger_overrides=eff_item_ledgers,
        narration_override=eff_narration,
        date_decision=eff_date_decision,
    )
    proposal["saved_overrides"] = {
        "voucher_type": eff_vtype or "",
        "party_ledger": eff_party or "",
        "counter_ledger": eff_counter or "",
        "item_ledgers": eff_item_ledgers or {},
        "narration": eff_narration or "",
    }
    proposal["require_review_before_accounting"] = require_review
    proposal["review_gate_ok"] = True
    return proposal


@app.post("/api/accounting/approve-mapping")
async def api_accounting_approve_mapping(payload: ApproveMappingPayload):
    snap = load_tally_snapshot(TALLY_SNAPSHOT_PATH)
    try:
        entry = validate_and_save_manual_mapping(
            snapshot=snap,
            extracted_name=payload.extracted_name,
            target_ledger=payload.target_ledger,
            voucher_type=payload.voucher_type,
            role=payload.role,
            actor=payload.actor,
            approved_path=TALLY_APPROVED_MAPPINGS_PATH,
        )
        return {"status": "approved", "badge": "Manually Approved", "mapping": entry}
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc


@app.post("/api/accounting/xml-preview")
async def api_accounting_xml_preview(payload: AccountingConfirmPayload):
    safe_bid = _require_safe_id(payload.batch_id, "batch_id")
    safe_fid = _require_safe_id(payload.file_id, "file_id")
    snap = load_tally_snapshot(TALLY_SNAPSHOT_PATH)
    tally_cfg = _get_tally_settings()
    comp = (snap or {}).get("company_name") or tally_cfg.get("company_name") or "Voucher OCR Demo"
    res = get_voucher_result(safe_bid, safe_fid)
    draft = _load_json_file(ACCOUNTING_DRAFTS_DIR / f"{safe_bid}__{safe_fid}.json", {})
    date_decision = draft.get("date_decision") if isinstance(draft, dict) and isinstance(draft.get("date_decision"), dict) else None
    date_conflict = False
    ledger_entries_for_xml = payload.ledger_entries
    if res and res.get("extracted"):
        doc = res.get("corrected_extracted") or res.get("extracted")
        chk = prepare_accounting_proposal(
            batch_id=safe_bid,
            file_id=safe_fid,
            doc=doc,
            snapshot=snap,
            tally_cfg=tally_cfg,
            approved_mappings=load_approved_mappings(TALLY_APPROVED_MAPPINGS_PATH),
            voucher_type_override=payload.voucher_type,
            date_decision=date_decision,
        )
        date_conflict = bool(chk.get("date_conflict_requires_decision"))
        ledger_entries_for_xml = enrich_ledger_entries_with_descriptions(
            payload.ledger_entries,
            chk.get("ledger_rows"),
            inventory_entries=payload.inventory_entries or None,
        )
    try:
        preview = generate_voucher_xml_preview(
            company_name=comp,
            source_doc_id=f"{safe_bid}__{safe_fid}",
            voucher_type=payload.voucher_type,
            voucher_date=payload.voucher_date,
            party_ledger=payload.party_ledger,
            ledger_entries=ledger_entries_for_xml,
            reference=payload.reference,
            narration=payload.narration,
            snapshot=snap,
            tally_cfg=tally_cfg,
            date_conflict_requires_decision=date_conflict,
            date_decision=date_decision,
            inventory_entries=payload.inventory_entries or None,
        )
        return preview
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc


@app.post("/api/accounting/confirm")
async def api_accounting_confirm(payload: AccountingConfirmPayload):
    safe_bid = _require_safe_id(payload.batch_id, "batch_id")
    safe_fid = _require_safe_id(payload.file_id, "file_id")
    batch = get_batch(safe_bid)
    if batch and batch.get("archived"):
        raise HTTPException(status_code=409, detail=f"Batch '{safe_bid}' is archived. Restore it before confirming accounting.")
    res = get_voucher_result(safe_bid, safe_fid)
    if not res or not res.get("extracted"):
        raise HTTPException(status_code=404, detail="Extracted document not found.")

    tally_cfg = _get_tally_settings()
    app_cfg = _get_app_settings()
    require_review = bool(app_cfg.get("require_review_before_accounting", True))
    snap = load_tally_snapshot(TALLY_SNAPSHOT_PATH)
    draft = _load_json_file(ACCOUNTING_DRAFTS_DIR / f"{safe_bid}__{safe_fid}.json", {})
    eff_date_decision = draft.get("date_decision") if isinstance(draft, dict) and isinstance(draft.get("date_decision"), dict) else None

    try:
        validated = validate_confirm_submission(
            batch_id=safe_bid,
            file_id=safe_fid,
            batch=batch,
            res=res,
            snapshot=snap,
            tally_cfg=tally_cfg,
            require_review=require_review,
            voucher_type=payload.voucher_type,
            voucher_date=payload.voucher_date,
            party_ledger=payload.party_ledger,
            ledger_entries=payload.ledger_entries,
            approved_path=TALLY_APPROVED_MAPPINGS_PATH,
            save_alias_extracted_name=payload.save_alias_extracted_name,
            save_alias_target_ledger=payload.save_alias_target_ledger,
            save_alias_role=payload.save_alias_role,
            approved_aliases=payload.approved_aliases,
            approved_stock_aliases=payload.approved_stock_aliases,
            inventory_entries=payload.inventory_entries or None,
            actor=payload.actor,
            date_decision=eff_date_decision,
        )
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc

    comp = (snap or {}).get("company_name") or tally_cfg.get("company_name") or "Voucher OCR Demo"
    ledger_entries_for_xml = payload.ledger_entries
    if not validated.get("inventory_entries") and res and res.get("extracted"):
        has_any_desc = any(
            bool([str(d).strip() for d in (e.get("descriptions") or e.get("user_descriptions") or []) if str(d or "").strip()])
            for e in payload.ledger_entries
            if not e.get("is_party_ledger")
        )
        if not has_any_desc:
            doc = res.get("corrected_extracted") or res.get("extracted")
            chk = prepare_accounting_proposal(
                batch_id=safe_bid,
                file_id=safe_fid,
                doc=doc,
                snapshot=snap,
                tally_cfg=tally_cfg,
                approved_mappings=load_approved_mappings(TALLY_APPROVED_MAPPINGS_PATH),
                voucher_type_override=validated["voucher_type"],
                date_decision=validated.get("date_decision"),
            )
            ledger_entries_for_xml = enrich_ledger_entries_with_descriptions(
                payload.ledger_entries,
                chk.get("ledger_rows"),
                inventory_entries=None,
            )
    try:
        approved_preview = generate_voucher_xml_preview(
            company_name=comp,
            source_doc_id=f"{safe_bid}__{safe_fid}",
            voucher_type=validated["voucher_type"],
            voucher_date=validated["voucher_date"],
            party_ledger=validated["party_ledger"],
            ledger_entries=ledger_entries_for_xml,
            reference=payload.reference,
            narration=payload.narration,
            snapshot=snap,
            tally_cfg=tally_cfg,
            date_conflict_requires_decision=bool(validated.get("date_decision")),
            date_decision=validated.get("date_decision"),
            inventory_entries=validated.get("inventory_entries") or None,
        )
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc

    uid = approved_preview["voucher_uid"]
    approved_xml = approved_preview["xml"]
    approved_xml_sha256 = hashlib.sha256(approved_xml.encode("utf-8")).hexdigest()
    record = {
        "batch_id": safe_bid,
        "file_id": safe_fid,
        "company_name": comp,
        "voucher_uid": uid,
        "voucher_type": validated["voucher_type"],
        "voucher_date": validated["voucher_date"],
        "party_ledger": validated["party_ledger"],
        "reference": payload.reference,
        "narration": payload.narration,
        "ledger_entries": ledger_entries_for_xml,
        "inventory_entries": validated.get("inventory_entries") or [],
        "total_amount": validated["debit_total"],
        "date_decision": validated.get("date_decision"),
        "original_date_candidates": validated.get("original_date_candidates") or [],
        "approved_xml": approved_xml,
        "approved_xml_sha256": approved_xml_sha256,
        "ready_for_tally": True,
        "confirmed_by": payload.actor,
    }
    ACCOUNTING_PREP_DIR.mkdir(parents=True, exist_ok=True)
    (ACCOUNTING_PREP_DIR / f"{safe_bid}__{safe_fid}.json").write_text(json.dumps(record, indent=2), encoding="utf-8")
    return {"status": "ready_for_tally", "prepared": record}


def _record_precheck_failure(pf: Path, rec: dict[str, Any], err_msg: str) -> dict[str, Any]:
    """Persist application-side precheck failure on accounting_prep record without touching Tally idempotency."""
    history = list(rec.get("import_history") or [])
    history.append({
        "timestamp": datetime.now(timezone.utc).isoformat(),
        "action": "PRECHECK_FAILED",
        "state": "PRECHECK_FAILED",
        "voucher_uid": rec.get("voucher_uid") or "",
        "error": err_msg,
    })
    rec["import_history"] = history
    rec["precheck_status"] = "PRECHECK_FAILED"
    rec["precheck_error"] = err_msg
    pf.write_text(json.dumps(rec, indent=2), encoding="utf-8")
    return {
        "batch_id": rec.get("batch_id") or "",
        "file_id": rec.get("file_id") or "",
        "state": "PRECHECK_FAILED",
        "error": err_msg,
    }


@app.get("/api/tally/queue")
async def api_tally_queue(include_archived: bool = False, archived_only: bool = False):
    idem_store = _load_json_file(TALLY_IDEMPOTENCY_STORE, {"vouchers": {}})
    idem_map = idem_store.get("vouchers") or {}
    archived_bids = {
        b.get("batch_id")
        for b in list_batches(batches_dir=BATCHES_DIR, archived_only=True)
        if b.get("batch_id")
    }
    items = []
    for pf in sorted(ACCOUNTING_PREP_DIR.glob("*.json")):
        rec = _load_json_file(pf, {})
        if not rec.get("ready_for_tally"):
            continue
        is_arch = str(rec.get("batch_id") or "") in archived_bids
        if archived_only and not is_arch:
            continue
        if not archived_only and not include_archived and is_arch:
            continue
        uid = rec.get("voucher_uid") or ""
        idem = idem_map.get(uid) or {}
        raw_state = idem.get("state") or rec.get("precheck_status") or "READY"
        is_deleted_in_tally = bool(rec.get("deleted_in_tally", False)) and raw_state == "COMMITTED"
        display_state = "DELETED_IN_TALLY" if is_deleted_in_tally else raw_state
        items.append({
            **rec,
            "archived": is_arch,
            "import_state": display_state,
            "raw_import_state": raw_state,
            "deleted_in_tally": is_deleted_in_tally,
            "tally_voucher_number": (idem.get("import_summary") or {}).get("last_vch_id") or idem.get("matched_voucher_number") or "",
            "error": idem.get("error") or rec.get("precheck_error") or "",
            "verified_in_tally": bool(rec.get("verified_in_tally", False)),
            "verified_at": rec.get("verified_at") or "",
            "import_history": rec.get("import_history") or [],
        })
    return {"items": items}


@app.post("/api/tally/import")
async def api_tally_import(payload: TallyImportPayload):
    from datetime import datetime, timezone
    cfg = _get_tally_settings()
    t_url = _tally_url_from_settings(cfg)
    snap = load_tally_snapshot(TALLY_SNAPSHOT_PATH)
    active_company = ((snap or {}).get("company_name") or cfg.get("company_name") or "").strip()
    app_cfg = _get_app_settings()
    require_review = bool(app_cfg.get("require_review_before_accounting", True))
    results = []
    created_count = 0
    duplicate_skipped_count = 0
    failed_count = 0
    for item in payload.items:
        safe_bid = _require_safe_id(item["batch_id"], "batch_id")
        safe_fid = _require_safe_id(item["file_id"], "file_id")
        pf = ACCOUNTING_PREP_DIR / f"{safe_bid}__{safe_fid}.json"
        if not pf.exists():
            failed_count += 1
            results.append({"batch_id": safe_bid, "file_id": safe_fid, "state": "FAILED", "error": "Not confirmed in Accounting Preparation."})
            continue
        rec = _load_json_file(pf, {})
        b_meta = get_batch(safe_bid)
        if b_meta and b_meta.get("archived"):
            failed_count += 1
            results.append(
                _record_precheck_failure(
                    pf,
                    rec,
                    f"Batch '{safe_bid}' is archived. New Tally imports are blocked for archived batches.",
                )
            )
            continue
        if not rec.get("ready_for_tally"):
            failed_count += 1
            results.append(_record_precheck_failure(pf, rec, "Voucher is not approved/ready for Tally."))
            continue
        if active_company and str(rec.get("company_name") or "").strip().lower() != active_company.lower():
            failed_count += 1
            results.append(
                _record_precheck_failure(
                    pf,
                    rec,
                    f"Company mismatch: prepared for '{rec.get('company_name')}', active company is '{active_company}'.",
                )
            )
            continue
        # Re-validate against latest safety gates if source doc exists (keeps T18 & blocked docs unimportable)
        src_res = get_voucher_result(safe_bid, safe_fid)
        if src_res and src_res.get("extracted"):
            try:
                validate_confirm_submission(
                    batch_id=safe_bid,
                    file_id=safe_fid,
                    batch=get_batch(safe_bid),
                    res=src_res,
                    snapshot=snap,
                    tally_cfg=cfg,
                    require_review=require_review,
                    voucher_type=rec["voucher_type"],
                    voucher_date=rec["voucher_date"],
                    party_ledger=rec["party_ledger"],
                    ledger_entries=rec["ledger_entries"],
                    approved_path=TALLY_APPROVED_MAPPINGS_PATH,
                    actor=rec.get("confirmed_by") or "user",
                    date_decision=rec.get("date_decision"),
                )
            except ValueError as exc:
                failed_count += 1
                results.append(_record_precheck_failure(pf, rec, str(exc)))
                continue
        # Verify approved XML hash so nothing is silently regenerated after user confirmation
        if rec.get("approved_xml_sha256"):
            try:
                cur_preview = generate_voucher_xml_preview(
                    company_name=rec["company_name"],
                    source_doc_id=f"{safe_bid}__{safe_fid}",
                    voucher_type=rec["voucher_type"],
                    voucher_date=rec["voucher_date"],
                    party_ledger=rec["party_ledger"],
                    ledger_entries=rec["ledger_entries"],
                    reference=rec.get("reference") or "",
                    narration=rec.get("narration") or "",
                    date_conflict_requires_decision=bool(rec.get("date_decision")),
                    date_decision=rec.get("date_decision"),
                    inventory_entries=rec.get("inventory_entries") or None,
                )
                cur_sha = hashlib.sha256(cur_preview["xml"].encode("utf-8")).hexdigest()
                if cur_sha != rec["approved_xml_sha256"]:
                    failed_count += 1
                    results.append(
                        _record_precheck_failure(
                            pf,
                            rec,
                            "Approved XML hash mismatch: proposal changed after confirmation; re-confirm required.",
                        )
                    )
                    continue
            except ValueError as exc:
                failed_count += 1
                results.append(_record_precheck_failure(pf, rec, str(exc)))
                continue

        # Precheck Tally company period (starting_from/books_from) & Educational Mode date rules
        date_compat_err = check_tally_date_compatibility(rec.get("voucher_date") or "", cfg, snap)
        if date_compat_err:
            failed_count += 1
            results.append(_record_precheck_failure(pf, rec, date_compat_err))
            continue

        # Precheck passed: clear any stale precheck error before proceeding to Tally submission
        if "precheck_status" in rec or "precheck_error" in rec:
            rec.pop("precheck_status", None)
            rec.pop("precheck_error", None)
            pf.write_text(json.dumps(rec, indent=2), encoding="utf-8")

        post_fn = lambda xml_p: post_tally_xml(xml_p, url=t_url)
        res = submit_voucher_idempotent(
            company_name=rec["company_name"],
            source_doc_id=f"{safe_bid}__{safe_fid}",
            date=rec["voucher_date"],
            voucher_type=rec["voucher_type"],
            party_ledger=rec["party_ledger"],
            narration=rec.get("narration") or "",
            ledger_entries=rec["ledger_entries"],
            reference=rec.get("reference") or "",
            objview="Accounting Voucher View" if rec["voucher_type"] in ("Purchase", "Sales", "Debit Note", "Credit Note") else "",
            inventory_entries=rec.get("inventory_entries") or None,
            execute=True,
            store_path=TALLY_IDEMPOTENCY_STORE,
            post_fn=post_fn,
        )
        # Safe timeout recovery: check Tally Day Book before retrying
        if res.get("action") == "BLOCKED_UNCERTAIN_TIMEOUT":
            recov = recover_uncertain(
                voucher_uid=res["voucher_uid"],
                company_name=rec["company_name"],
                date=rec["voucher_date"],
                voucher_type=rec["voucher_type"],
                ledger_entries=rec["ledger_entries"],
                store_path=TALLY_IDEMPOTENCY_STORE,
                post_fn=post_fn,
            )
            if recov.get("state") == "RETRY_ELIGIBLE":
                res = submit_voucher_idempotent(
                    company_name=rec["company_name"],
                    source_doc_id=f"{safe_bid}__{safe_fid}",
                    date=rec["voucher_date"],
                    voucher_type=rec["voucher_type"],
                    party_ledger=rec["party_ledger"],
                    narration=rec.get("narration") or "",
                    ledger_entries=rec["ledger_entries"],
                    reference=rec.get("reference") or "",
                    objview="Accounting Voucher View" if rec["voucher_type"] in ("Purchase", "Sales", "Debit Note", "Credit Note") else "",
                    inventory_entries=rec.get("inventory_entries") or None,
                    execute=True,
                    store_path=TALLY_IDEMPOTENCY_STORE,
                    post_fn=post_fn,
                )
            else:
                res = recov
        action = str(res.get("action") or "")
        state = str(res.get("state") or "")
        rec_meta = res.get("record") or {}
        err_msg = str(res.get("error") or rec_meta.get("error") or "")
        imp_summary = res.get("import_summary") or rec_meta.get("import_summary") or {}
        if action in ("BLOCKED_ALREADY_COMMITTED", "SKIPPED_ALREADY_COMMITTED", "ALREADY_COMMITTED", "FOUND_IN_TALLY_SKIPPED") or "FOUND_IN_TALLY" in action:
            duplicate_skipped_count += 1
        elif state == "COMMITTED":
            created_count += 1
        else:
            failed_count += 1
        history = list(rec.get("import_history") or [])
        history.append({
            "timestamp": datetime.now(timezone.utc).isoformat(),
            "action": action,
            "state": state,
            "voucher_uid": res.get("voucher_uid") or rec.get("voucher_uid") or "",
            "import_summary": imp_summary,
            "error": err_msg,
        })
        rec["import_history"] = history
        rec["last_import_state"] = state
        rec["last_import_error"] = err_msg
        if state == "COMMITTED":
            rec["tally_status"] = "COMMITTED"
            rec["deleted_in_tally"] = False
        pf.write_text(json.dumps(rec, indent=2), encoding="utf-8")
        results.append({"batch_id": safe_bid, "file_id": safe_fid, **res, "error": err_msg, "import_summary": imp_summary})
    return {
        "results": results,
        "summary": {
            "requested": len(payload.items),
            "created": created_count,
            "duplicate_skipped": duplicate_skipped_count,
            "failed": failed_count,
        },
    }


@app.post("/api/tally/verify")
async def api_tally_verify(payload: TallyImportPayload):
    from datetime import datetime, timezone
    cfg = _get_tally_settings()
    t_url = _tally_url_from_settings(cfg)
    idem_store = _load_json_file(TALLY_IDEMPOTENCY_STORE, {"vouchers": {}})
    idem_map = idem_store.get("vouchers") or {}
    verified = []
    for item in payload.items:
        safe_bid = _require_safe_id(item["batch_id"], "batch_id")
        safe_fid = _require_safe_id(item["file_id"], "file_id")
        pf = ACCOUNTING_PREP_DIR / f"{safe_bid}__{safe_fid}.json"
        if not pf.exists():
            continue
        rec = _load_json_file(pf, {})
        db = query_daybook_vouchers(
            rec["company_name"],
            rec["voucher_date"],
            post_fn=lambda xml_p: post_tally_xml(xml_p, url=t_url),
            voucher_type=rec.get("voucher_type"),
        )
        is_found = False
        matched_vch_no = ""
        is_deleted = False
        if db["ok"]:
            cls = classify_existing_vouchers(
                db.get("vouchers", []),
                voucher_uid=rec["voucher_uid"],
                date=rec["voucher_date"],
                voucher_type=rec["voucher_type"],
                ledger_entries=rec.get("ledger_entries") or [],
            )
            is_found = cls.get("classification") == "EXACT_MARKER_MATCH"
            matched_vch_no = cls.get("matched_voucher_number") or ""
            uid = str(rec.get("voucher_uid") or "")
            was_committed = (
                str((idem_map.get(uid) or {}).get("state") or "").upper() == "COMMITTED"
                or str(rec.get("last_import_state") or "").upper() == "COMMITTED"
                or str(rec.get("tally_status") or "").upper() == "COMMITTED"
            )
            is_deleted = bool((not is_found) and was_committed)
            rec["verified_in_tally"] = is_found
            rec["deleted_in_tally"] = is_deleted
            rec["verified_at"] = datetime.now(timezone.utc).isoformat()
            if matched_vch_no:
                rec["verified_voucher_number"] = matched_vch_no
            pf.write_text(json.dumps(rec, indent=2), encoding="utf-8")
        verified.append({
            "batch_id": safe_bid,
            "file_id": safe_fid,
            "voucher_uid": rec["voucher_uid"],
            "ok": db["ok"],
            "found_in_tally": is_found,
            "deleted_in_tally": is_deleted,
            "matched_voucher_number": matched_vch_no,
            "error": db.get("error"),
        })
    return {"verified": verified}


@app.post("/api/tally/unlock-deleted")
async def api_tally_unlock_deleted(payload: TallyImportPayload):
    """Unlock local COMMITTED idempotency locks ONLY after verifying via live Tally Day Book that the voucher is absent."""
    from datetime import datetime, timezone
    cfg = _get_tally_settings()
    t_url = _tally_url_from_settings(cfg)
    snap = load_tally_snapshot(TALLY_SNAPSHOT_PATH)
    active_company = ((snap or {}).get("company_name") or cfg.get("company_name") or "").strip()

    results = []
    unlocked_count = 0
    blocked_count = 0
    for item in payload.items:
        safe_bid = _require_safe_id(item["batch_id"], "batch_id")
        safe_fid = _require_safe_id(item["file_id"], "file_id")
        pf = ACCOUNTING_PREP_DIR / f"{safe_bid}__{safe_fid}.json"
        if not pf.exists():
            results.append({"batch_id": safe_bid, "file_id": safe_fid, "unlocked": False, "error": "Prepared record not found."})
            blocked_count += 1
            continue
        rec = _load_json_file(pf, {})
        rec_comp = str(rec.get("company_name") or "").strip()
        if active_company and rec_comp and active_company.lower() != rec_comp.lower():
            results.append({
                "batch_id": safe_bid,
                "file_id": safe_fid,
                "unlocked": False,
                "error": f"Company mismatch: open '{active_company}' != voucher company '{rec_comp}'.",
            })
            blocked_count += 1
            continue
        res = unlock_deleted_voucher(
            voucher_uid=str(rec.get("voucher_uid") or ""),
            company_name=rec["company_name"],
            date=rec["voucher_date"],
            voucher_type=rec["voucher_type"],
            ledger_entries=rec.get("ledger_entries") or [],
            store_path=TALLY_IDEMPOTENCY_STORE,
            post_fn=lambda xml_p: post_tally_xml(xml_p, url=t_url),
        )
        if res.get("unlocked"):
            unlocked_count += 1
            rec["tally_status"] = "READY"
            rec["last_import_state"] = "READY"
            rec["last_import_error"] = ""
            rec["verified_in_tally"] = False
            rec["deleted_in_tally"] = False
            rec.pop("verified_voucher_number", None)
            history = list(rec.get("import_history") or [])
            history.append({
                "timestamp": datetime.now(timezone.utc).isoformat(),
                "action": res.get("action") or "UNLOCKED_AFTER_TALLY_VERIFY",
                "state": "READY",
                "voucher_uid": rec.get("voucher_uid") or "",
                "error": "",
            })
            rec["import_history"] = history
            pf.write_text(json.dumps(rec, indent=2), encoding="utf-8")
        else:
            blocked_count += 1
        results.append({"batch_id": safe_bid, "file_id": safe_fid, **res})

    return {
        "results": results,
        "summary": {
            "requested": len(payload.items),
            "unlocked": unlocked_count,
            "blocked": blocked_count,
        },
    }


@app.get("/api/settings")
async def api_get_settings():
    tally_cfg = _get_tally_settings()
    app_cfg = _get_app_settings()
    ocr_cfg = get_env_model_config()
    snap = load_tally_snapshot(TALLY_SNAPSHOT_PATH)
    return {
        "tally": tally_cfg,
        "app": app_cfg,
        "ocr": {
            "provider": ocr_cfg["provider"],
            "model_id": ocr_cfg["model_id"],
            "fallback_provider": ocr_cfg.get("fallback_provider") or "",
            "fallback_model_id": ocr_cfg.get("fallback_model_id") or "",
            "has_api_key": bool(ocr_cfg["api_key"]),
        },
        "snapshot_summary": {
            "company_name": (snap or {}).get("company_name") or "",
            "synced_at": (snap or {}).get("synced_at") or "",
            "counts": (snap or {}).get("counts") or {},
        },
    }


@app.post("/api/settings/tally")
async def api_save_tally_settings(payload: TallySettingsPayload):
    data = payload.model_dump()
    TALLY_SETTINGS_FILE.parent.mkdir(parents=True, exist_ok=True)
    TALLY_SETTINGS_FILE.write_text(json.dumps(data, indent=2), encoding="utf-8")
    return {"status": "saved", "tally": data}


@app.post("/api/settings/app")
async def api_save_app_settings(payload: AppSettingsPayload):
    data = payload.model_dump()
    APP_SETTINGS_FILE.parent.mkdir(parents=True, exist_ok=True)
    APP_SETTINGS_FILE.write_text(json.dumps(data, indent=2), encoding="utf-8")
    return {"status": "saved", "app": data}


@app.post("/api/tally/test-connection")
async def api_tally_test_connection():
    cfg = _get_tally_settings()
    t_url = _tally_url_from_settings(cfg)
    res = discover_active_companies(post_fn=lambda xml_p: post_tally_xml(xml_p, url=t_url))
    return {"connected": res["ok"], "url": t_url, "companies": res.get("companies") or [], "error": res.get("error")}


@app.post("/api/tally/sync-masters")
async def api_tally_sync_masters(payload: TallySyncPayload):
    cfg = _get_tally_settings()
    t_url = _tally_url_from_settings(cfg)
    comp = (payload.company_name or cfg.get("company_name") or "").strip() or None
    res = sync_masters(company_name=comp, snapshot_path=TALLY_SNAPSHOT_PATH, post_fn=lambda xml_p: post_tally_xml(xml_p, url=t_url))
    if res["ok"] and res.get("snapshot"):
        cfg["company_name"] = res["snapshot"]["company_name"]
        TALLY_SETTINGS_FILE.write_text(json.dumps(cfg, indent=2), encoding="utf-8")
    return {
        "ok": res["ok"],
        "error": res.get("error"),
        "preserved_previous": res.get("preserved_previous"),
        "snapshot_summary": {
            "company_name": (res.get("snapshot") or {}).get("company_name") or "",
            "synced_at": (res.get("snapshot") or {}).get("synced_at") or "",
            "counts": (res.get("snapshot") or {}).get("counts") or {},
        },
    }


@app.post("/api/tally/create-ledger")
async def api_tally_create_ledger(payload: CreateLedgerPayload):
    snap = load_tally_snapshot(TALLY_SNAPSHOT_PATH)
    tally_cfg = _get_tally_settings()
    t_url = _tally_url_from_settings(tally_cfg)
    try:
        res = create_tally_ledger(
            snapshot=snap,
            tally_cfg=tally_cfg,
            ledger_name=payload.ledger_name,
            parent_group=payload.parent_group,
            voucher_type=payload.voucher_type,
            role=payload.role,
            gstin=payload.gstin,
            state=payload.state,
            is_billwise_on=payload.is_billwise_on,
            gst_duty_head=payload.gst_duty_head,
            approved_by_user=payload.approved_by_user,
            actor=payload.actor,
            snapshot_path=TALLY_SNAPSHOT_PATH,
            post_fn=lambda xml_p: post_tally_xml(xml_p, url=t_url),
        )
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    if not res.get("ok"):
        raise HTTPException(status_code=502 if res.get("created") is False else 500, detail=res.get("error") or "Tally ledger creation failed.")
    refreshed = res.get("snapshot") or {}
    return {
        "ok": True,
        "created": True,
        "verified_in_snapshot": True,
        "ledger_name": res["ledger_name"],
        "parent_group": res["parent_group"],
        "gstin": res["gstin"],
        "state": res["state"],
        "snapshot_summary": {
            "company_name": refreshed.get("company_name") or "",
            "synced_at": refreshed.get("synced_at") or "",
            "counts": refreshed.get("counts") or {},
        },
    }


@app.post("/api/tally/create-stock-item")
async def api_tally_create_stock_item(payload: CreateStockItemPayload):
    snap = load_tally_snapshot(TALLY_SNAPSHOT_PATH)
    tally_cfg = _get_tally_settings()
    t_url = _tally_url_from_settings(tally_cfg)
    try:
        res = create_tally_stock_item(
            snapshot=snap,
            tally_cfg=tally_cfg,
            stock_item_name=payload.stock_item_name,
            base_units=payload.base_units,
            parent_group=payload.parent_group,
            approved_by_user=payload.approved_by_user,
            actor=payload.actor,
            snapshot_path=TALLY_SNAPSHOT_PATH,
            post_fn=lambda xml_p: post_tally_xml(xml_p, url=t_url),
        )
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    if not res.get("ok"):
        raise HTTPException(status_code=502, detail=res.get("error") or "Tally stock item creation failed.")
    refreshed = res.get("snapshot") or {}
    return {
        "ok": True,
        "created": True,
        "stock_item_name": res["stock_item_name"],
        "base_units": res["base_units"],
        "snapshot_summary": {
            "company_name": refreshed.get("company_name") or "",
            "synced_at": refreshed.get("synced_at") or "",
            "counts": refreshed.get("counts") or {},
        },
    }


if __name__ == "__main__":
    import uvicorn

    uvicorn.run("app:app", host="127.0.0.1", port=8000, reload=True)

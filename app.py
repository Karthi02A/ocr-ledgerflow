from __future__ import annotations

from contextlib import asynccontextmanager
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
    export_batch_document_results,
    export_batch_json,
    export_batch_timing_csv,
    get_batch,
    get_result_audit_events,
    get_voucher_result,
    list_batches,
    mark_document_reviewed,
    recover_interrupted_batches,
    retry_interrupted_batch,
    save_document_corrections,
    start_batch,
    sync_merged_voucher_to_batches,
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
    evaluate_transaction_review_status,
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
    compute_voucher_uid,
    query_daybook_vouchers,
    submit_voucher_idempotent,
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
    actor: str = "reviewer"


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
    removed = clear_staged_uploads(safe_ids or None, index_path=UPLOAD_INDEX_FILE)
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
        invalidate_grouping_summary()
        return {"voucher": updated}
    except FileNotFoundError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc


@app.post("/api/vouchers/{voucher_id}/approve")
async def api_approve_voucher(voucher_id: str, payload: ApproveVoucherPayload):
    safe_vid = _require_safe_id(voucher_id, "voucher_id")
    updated = update_voucher_status(
        safe_vid,
        "approved",
        actor=payload.actor,
        reason=payload.reason,
        groups_dir=VOUCHER_GROUPS_DIR,
        audit_path=GROUPING_AUDIT_FILE,
    )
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
    for item in batch.get("items") or []:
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
                        batches_dir=BATCHES_DIR,
                        groups_dir=VOUCHER_GROUPS_DIR,
                        audit_path=GROUPING_AUDIT_FILE,
                    )
    invalidate_grouping_summary(safe_bid)
    return analysis


@app.post("/api/vouchers/confirm-suggestion")
async def api_confirm_suggested_group(payload: ConfirmSuggestionPayload):
    for vid in payload.voucher_ids:
        _require_safe_id(vid, "voucher_id")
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


@app.get("/api/batches")
async def api_list_batches():
    return {"batches": list_batches(batches_dir=BATCHES_DIR)}


@app.get("/api/batches/{batch_id}")
async def api_get_batch(batch_id: str):
    safe_bid = _require_safe_id(batch_id, "batch_id")
    batch = get_batch(safe_bid)
    if not batch:
        raise HTTPException(status_code=404, detail="Batch not found.")
    return batch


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


def _load_json_file(path: Path, default: Any) -> Any:
    if not path.exists():
        return default
    text = path.read_text(encoding="utf-8").strip()
    return json.loads(text) if text else default


def _get_tally_settings() -> dict[str, Any]:
    return _load_json_file(
        TALLY_SETTINGS_FILE,
        {"host": "localhost", "port": 9000, "company_name": "", "mode": "Educational / Local"},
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
    port = int(cfg.get("port") or 9000)
    return f"http://{host}:{port}"


class TallySettingsPayload(BaseModel):
    host: str = "localhost"
    port: int = 9000
    company_name: str = ""
    mode: str = "Educational / Local"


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
    payload = {
        "batch_id": target_batch.get("batch_id"),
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
    for it in target_batch.get("items") or []:
        vid = it.get("voucher_id") or it.get("file_id")
        if not vid:
            continue
        grp = active_by_id.get(vid) or get_voucher_group(vid, groups_dir=VOUCHER_GROUPS_DIR)
        res = get_voucher_result(bid, vid)
        if grp and grp.get("status") != "archived" and res and res.get("extracted"):
            records.append({"voucher_id": vid, "group": grp, "extracted": res["extracted"]})

    total_pages = sum(int(g.get("page_count") or len(g.get("pages") or [])) for g in active_groups)
    report: dict[str, Any] = {
        "batch_id": bid,
        "auto_merged": [],
        "suggested_groups": [],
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
        merged_ids = {vid for m in analysis["auto_merged"] for vid in m.get("source_voucher_ids", [])}
        sug_ids = {vid for s in analysis["suggested_groups"] for vid in s.get("voucher_ids", [])}
        report = {
            "batch_id": bid,
            "auto_merged": analysis["auto_merged"],
            "suggested_groups": analysis["suggested_groups"],
            "kept_separate_count": sum(
                1 for r in records if r["voucher_id"] not in merged_ids and r["voucher_id"] not in sug_ids
            ),
            "counts": analysis["counts"],
        }

    sp.parent.mkdir(parents=True, exist_ok=True)
    sp.write_text(json.dumps({"fingerprint": fp, "report": report}, indent=2), encoding="utf-8")
    return report, False


@app.get("/api/dashboard")
async def api_dashboard(batch_id: Optional[str] = None):
    batches = list_batches(batches_dir=BATCHES_DIR)
    active_groups = list_active_voucher_groups(groups_dir=VOUCHER_GROUPS_DIR)

    target_batch = None
    if batch_id:
        safe_bid = _require_safe_id(batch_id, "batch_id")
        target_batch = get_batch(safe_bid)
    elif batches:
        target_batch = get_batch(batches[0]["batch_id"])

    total_pages = sum(int(g.get("page_count") or len(g.get("pages") or [])) for g in active_groups)
    pending_reviews = 0
    reviewed_count = 0
    grouping_report_cached = False
    grouping_report = {
        "batch_id": target_batch["batch_id"] if target_batch else None,
        "auto_merged": [],
        "suggested_groups": [],
        "kept_separate_count": 0,
        "counts": {"page_count": total_pages, "document_count": len(active_groups), "accounting_transaction_count": len(active_groups)},
    }

    if target_batch:
        for it in target_batch.get("items") or []:
            if it.get("consolidated_into") or it.get("split_into"):
                continue
            st = it.get("status") or ""
            if st in ("review_required", "extracted"):
                pending_reviews += 1
            elif st in ("reviewed", "approved"):
                reviewed_count += 1
        grouping_report, grouping_report_cached = _get_or_compute_grouping_report(target_batch, active_groups)

    prep_records = [_load_json_file(pf, {}) for pf in ACCOUNTING_PREP_DIR.glob("*.json")]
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

    return {
        "metrics": {
            "total_uploaded_pages": total_pages,
            "identified_documents": grouping_report["counts"]["document_count"],
            "accounting_transactions": grouping_report["counts"]["accounting_transaction_count"],
            "auto_grouped_count": len(grouping_report["auto_merged"]),
            "groups_requiring_confirmation": len(grouping_report["suggested_groups"]),
            "kept_separate_count": grouping_report["kept_separate_count"],
            "pending_extraction_reviews": pending_reviews,
            "transactions_ready_for_accounting": reviewed_count,
            "vouchers_ready_for_tally": ready_for_tally,
            "successfully_imported_vouchers": app_imported_count,
            "poc_imported_vouchers": poc_imported_count,
        },
        "grouping_report": grouping_report,
        "grouping_report_cached": grouping_report_cached,
        "recent_batches": batches[:10],
    }


@app.get("/api/accounting/transactions")
async def api_accounting_transactions(batch_id: Optional[str] = None):
    batches = list_batches(batches_dir=BATCHES_DIR)
    target_bid = _require_safe_id(batch_id, "batch_id") if batch_id else (batches[0]["batch_id"] if batches else None)
    if not target_bid:
        return {"batch_id": None, "transactions": []}
    batch = get_batch(target_bid)
    if not batch:
        return {"batch_id": target_bid, "transactions": []}

    app_cfg = _get_app_settings()
    require_review = bool(app_cfg.get("require_review_before_accounting", True))

    txs = []
    for it in batch.get("items") or []:
        if it.get("consolidated_into") or it.get("split_into"):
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
    return {"batch_id": target_bid, "transactions": txs, "require_review_before_accounting": require_review}


@app.post("/api/accounting/prepare")
async def api_accounting_prepare(payload: AccountingPreparePayload):
    safe_bid = _require_safe_id(payload.batch_id, "batch_id")
    safe_fid = _require_safe_id(payload.file_id, "file_id")
    batch = get_batch(safe_bid)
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
    proposal = prepare_accounting_proposal(
        batch_id=safe_bid,
        file_id=safe_fid,
        doc=doc,
        snapshot=snap,
        tally_cfg=tally_cfg,
        approved_mappings=approved_maps,
        voucher_type_override=payload.voucher_type_override,
        party_ledger_override=payload.party_ledger_override,
        counter_ledger_override=payload.counter_ledger_override,
    )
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


@app.post("/api/accounting/confirm")
async def api_accounting_confirm(payload: AccountingConfirmPayload):
    safe_bid = _require_safe_id(payload.batch_id, "batch_id")
    safe_fid = _require_safe_id(payload.file_id, "file_id")
    batch = get_batch(safe_bid)
    res = get_voucher_result(safe_bid, safe_fid)
    if not res or not res.get("extracted"):
        raise HTTPException(status_code=404, detail="Extracted document not found.")

    tally_cfg = _get_tally_settings()
    app_cfg = _get_app_settings()
    require_review = bool(app_cfg.get("require_review_before_accounting", True))
    snap = load_tally_snapshot(TALLY_SNAPSHOT_PATH)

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
            actor=payload.actor,
        )
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc

    comp = (snap or {}).get("company_name") or tally_cfg.get("company_name") or "Voucher OCR Demo"
    uid = compute_voucher_uid(
        company_name=comp,
        source_doc_id=f"{safe_bid}__{safe_fid}",
        date=validated["voucher_date"],
        voucher_type=validated["voucher_type"],
        ledger_entries=payload.ledger_entries,
        reference=payload.reference,
    )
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
        "ledger_entries": payload.ledger_entries,
        "total_amount": validated["debit_total"],
        "ready_for_tally": True,
        "confirmed_by": payload.actor,
    }
    ACCOUNTING_PREP_DIR.mkdir(parents=True, exist_ok=True)
    (ACCOUNTING_PREP_DIR / f"{safe_bid}__{safe_fid}.json").write_text(json.dumps(record, indent=2), encoding="utf-8")
    return {"status": "ready_for_tally", "prepared": record}


@app.get("/api/tally/queue")
async def api_tally_queue():
    idem_store = _load_json_file(TALLY_IDEMPOTENCY_STORE, {"vouchers": {}})
    idem_map = idem_store.get("vouchers") or {}
    items = []
    for pf in sorted(ACCOUNTING_PREP_DIR.glob("*.json")):
        rec = _load_json_file(pf, {})
        if not rec.get("ready_for_tally"):
            continue
        uid = rec.get("voucher_uid") or ""
        idem = idem_map.get(uid) or {}
        items.append({
            **rec,
            "import_state": idem.get("state") or "READY",
            "tally_voucher_number": (idem.get("import_summary") or {}).get("last_vch_id") or idem.get("matched_voucher_number") or "",
            "error": idem.get("error") or "",
        })
    return {"items": items}


@app.post("/api/tally/import")
async def api_tally_import(payload: TallyImportPayload):
    cfg = _get_tally_settings()
    t_url = _tally_url_from_settings(cfg)
    results = []
    for item in payload.items:
        safe_bid = _require_safe_id(item["batch_id"], "batch_id")
        safe_fid = _require_safe_id(item["file_id"], "file_id")
        pf = ACCOUNTING_PREP_DIR / f"{safe_bid}__{safe_fid}.json"
        if not pf.exists():
            results.append({"batch_id": safe_bid, "file_id": safe_fid, "error": "Not confirmed in Accounting Preparation."})
            continue
        rec = _load_json_file(pf, {})
        if not rec.get("ready_for_tally"):
            results.append({"batch_id": safe_bid, "file_id": safe_fid, "error": "Voucher is not approved/ready for Tally."})
            continue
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
            execute=True,
            store_path=TALLY_IDEMPOTENCY_STORE,
            post_fn=lambda xml_p: post_tally_xml(xml_p, url=t_url),
        )
        results.append({"batch_id": safe_bid, "file_id": safe_fid, **res})
    return {"results": results}


@app.post("/api/tally/verify")
async def api_tally_verify(payload: TallyImportPayload):
    cfg = _get_tally_settings()
    t_url = _tally_url_from_settings(cfg)
    verified = []
    for item in payload.items:
        safe_bid = _require_safe_id(item["batch_id"], "batch_id")
        safe_fid = _require_safe_id(item["file_id"], "file_id")
        pf = ACCOUNTING_PREP_DIR / f"{safe_bid}__{safe_fid}.json"
        if not pf.exists():
            continue
        rec = _load_json_file(pf, {})
        db = query_daybook_vouchers(rec["company_name"], rec["voucher_date"], post_fn=lambda xml_p: post_tally_xml(xml_p, url=t_url))
        found = [v for v in db.get("vouchers", []) if rec["voucher_uid"] in str(v.get("REFERENCE") or "")]
        verified.append({"voucher_uid": rec["voucher_uid"], "ok": db["ok"], "found_in_tally": len(found) > 0, "error": db.get("error")})
    return {"verified": verified}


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


if __name__ == "__main__":
    import uvicorn

    uvicorn.run("app:app", host="127.0.0.1", port=8000, reload=True)

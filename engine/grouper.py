from __future__ import annotations

import hashlib
import io
import json
import os
import re
import shutil
import threading
import uuid
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Optional

from PIL import Image

DATA_DIR = Path("data")
UPLOAD_DIR = DATA_DIR / "uploads"
BATCHES_DIR = DATA_DIR / "batches"
VOUCHER_GROUPS_DIR = DATA_DIR / "voucher_groups"
UPLOAD_INDEX_FILE = DATA_DIR / "upload_index.json"
GROUPING_AUDIT_FILE = DATA_DIR / "grouping_audit.jsonl"

VOUCHER_STATUSES = (
    "uploaded",
    "queued",
    "processing",
    "interrupted",
    "extracted",
    "review_required",
    "reviewed",
    "approved",
    "failed",
    "archived",
)

_SAFE_ID_RE = re.compile(r"^[A-Za-z0-9_-]{1,64}$")
_GROUP_LOCK = threading.RLock()


def validate_safe_id(value: str, label: str = "id") -> str:
    """Validate identifier strictly to prevent path traversal or injection."""
    if not isinstance(value, str) or not _SAFE_ID_RE.fullmatch(value):
        raise ValueError(f"Invalid {label}: {value!r}")
    return value


def _safe_child_path(base_dir: Path, *parts: str) -> Path:
    base_resolved = base_dir.resolve()
    target = base_dir.joinpath(*parts).resolve()
    if not target.is_relative_to(base_resolved):
        raise ValueError(f"Unsafe path traversal detected under {base_dir}")
    return target


def _atomic_write_text(path: Path, content: str) -> None:
    """Write text atomically using a temporary file in the same directory + os.replace."""
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp_path = path.with_name(f".{path.name}.{uuid.uuid4().hex[:8]}.tmp")
    try:
        tmp_path.write_text(content, encoding="utf-8")
        os.replace(tmp_path, path)
    except Exception:
        if tmp_path.exists():
            tmp_path.unlink(missing_ok=True)
        raise


def _atomic_write_json(path: Path, data: Any) -> None:
    _atomic_write_text(path, json.dumps(data, indent=2))


def _append_audit_event(
    *,
    operation: str,
    actor: str,
    voucher_id: str,
    affected_voucher_ids: list[str],
    before_pages: dict[str, list[dict[str, Any]]],
    after_pages: dict[str, list[dict[str, Any]]],
    details: Optional[dict[str, Any]] = None,
    audit_path: Path = GROUPING_AUDIT_FILE,
) -> dict[str, Any]:
    """Append an immutable audit event to the grouping audit JSONL log."""
    event = {
        "event_id": f"evt_{uuid.uuid4().hex[:12]}",
        "timestamp": datetime.now(timezone.utc).isoformat(),
        "actor": (actor or "system").strip() or "system",
        "operation": operation,
        "voucher_id": voucher_id,
        "affected_voucher_ids": affected_voucher_ids,
        "before_pages": before_pages,
        "after_pages": after_pages,
        "details": details or {},
    }
    audit_path.parent.mkdir(parents=True, exist_ok=True)
    with audit_path.open("a", encoding="utf-8") as fh:
        fh.write(json.dumps(event) + "\n")
    return event


def compute_sha256(raw_bytes: bytes) -> str:
    return hashlib.sha256(raw_bytes).hexdigest()


def compute_dhash(image_bytes: bytes, hash_size: int = 8) -> str:
    """Compute a 64-bit perceptual difference hash (dHash) as a 16-char hex string."""
    img = Image.open(io.BytesIO(image_bytes)).convert("L")
    resized = img.resize((hash_size + 1, hash_size), Image.Resampling.LANCZOS)
    pixels = list(resized.getdata())
    bits = 0
    width = hash_size + 1
    for row in range(hash_size):
        row_start = row * width
        for col in range(hash_size):
            bits = (bits << 1) | (1 if pixels[row_start + col] > pixels[row_start + col + 1] else 0)
    return f"{bits:0{(hash_size * hash_size) // 4}x}"


def hamming_distance(hex_a: str, hex_b: str) -> int:
    if len(hex_a) != len(hex_b):
        return 64
    return (int(hex_a, 16) ^ int(hex_b, 16)).bit_count()


def register_upload_and_check_duplicates(
    *,
    file_id: str,
    filename: str,
    raw_bytes: bytes,
    page_jpegs: list[bytes],
    index_path: Path = UPLOAD_INDEX_FILE,
    dhash_threshold: int = 4,
    status: str = "committed",
) -> dict[str, Any]:
    """
    Detect exact file duplicates via SHA-256 and possible near-duplicate pages via dHash.
    Distinguishes matches against active `staged` uploads (`current_upload`) vs processed
    batches (`previous_batch`). Never rejects or blocks uploads automatically.
    """
    validate_safe_id(file_id, "file_id")
    clean_status = status if status in ("staged", "committed") else "committed"
    file_sha = compute_sha256(raw_bytes)
    page_hashes = [compute_dhash(jpg) for jpg in page_jpegs]

    with _GROUP_LOCK:
        entries: list[dict[str, Any]] = []
        if index_path.exists():
            loaded = json.loads(index_path.read_text(encoding="utf-8-sig"))
            entries = loaded if isinstance(loaded, list) else []

        matching_files = [e for e in entries if e.get("file_sha256") == file_sha]
        # Prefer showing same-upload match if present in current staging queue
        dup_file_entry = next((e for e in matching_files if e.get("status") == "staged"), None) or (
            matching_files[0] if matching_files else None
        )
        dup_file_scope = (
            ("current_upload" if dup_file_entry.get("status") == "staged" else "previous_batch")
            if dup_file_entry
            else None
        )

        possible_dup_pages: list[dict[str, Any]] = []
        for p_idx, ph in enumerate(page_hashes):
            for prev in entries:
                for prev_idx, prev_h in enumerate(prev.get("page_hashes") or []):
                    dist = hamming_distance(ph, prev_h)
                    if dist <= dhash_threshold:
                        possible_dup_pages.append(
                            {
                                "page_idx": p_idx,
                                "matched_file_id": prev["file_id"],
                                "matched_filename": prev.get("filename", ""),
                                "matched_page_idx": prev_idx,
                                "hamming_distance": dist,
                                "exact_page_match": dist == 0,
                                "duplicate_scope": "current_upload" if prev.get("status") == "staged" else "previous_batch",
                            }
                        )
                        break
                if any(d["page_idx"] == p_idx for d in possible_dup_pages):
                    break

        entries.append(
            {
                "file_id": file_id,
                "filename": filename,
                "file_sha256": file_sha,
                "page_count": len(page_jpegs),
                "page_hashes": page_hashes,
                "status": clean_status,
                "uploaded_at": datetime.now(timezone.utc).isoformat(),
            }
        )
        _atomic_write_json(index_path, entries)

    return {
        "file_sha256": file_sha,
        "page_hashes": page_hashes,
        "is_duplicate_file": dup_file_entry is not None,
        "duplicate_scope": dup_file_scope,
        "duplicate_of_file_id": dup_file_entry["file_id"] if dup_file_entry else None,
        "duplicate_of_filename": dup_file_entry.get("filename") if dup_file_entry else None,
        "possible_duplicate_pages": possible_dup_pages,
    }


def commit_staged_uploads(file_ids: list[str], *, index_path: Path = UPLOAD_INDEX_FILE) -> int:
    """Promote staged upload index entries to `committed` once a batch starts extraction."""
    if not file_ids or not index_path.exists():
        return 0
    id_set = {str(fid) for fid in file_ids if fid}
    updated = 0
    with _GROUP_LOCK:
        loaded = json.loads(index_path.read_text(encoding="utf-8-sig"))
        entries = loaded if isinstance(loaded, list) else []
        for e in entries:
            if e.get("file_id") in id_set and e.get("status") != "committed":
                e["status"] = "committed"
                updated += 1
        if updated:
            _atomic_write_json(index_path, entries)
    return updated


def clear_staged_uploads(
    file_ids: Optional[list[str]] = None,
    *,
    index_path: Optional[Path] = None,
    groups_dir: Optional[Path] = None,
    upload_dir: Optional[Path] = None,
    batches_dir: Optional[Path] = None,
) -> int:
    """Remove uncommitted `staged` entries, orphaned `uploaded` voucher groups, and unreferenced upload folders."""
    idx_path = index_path or UPLOAD_INDEX_FILE
    g_dir = groups_dir or VOUCHER_GROUPS_DIR
    u_dir = upload_dir or UPLOAD_DIR
    b_dir = batches_dir or BATCHES_DIR
    id_set = {str(fid) for fid in file_ids if fid} if file_ids else None
    removed = 0
    removed_groups = 0

    with _GROUP_LOCK:
        if idx_path.exists():
            loaded = json.loads(idx_path.read_text(encoding="utf-8-sig"))
            entries = loaded if isinstance(loaded, list) else []
            kept: list[dict[str, Any]] = []
            for e in entries:
                is_staged = e.get("status") == "staged"
                matches = True if id_set is None else (e.get("file_id") in id_set)
                if is_staged and matches:
                    removed += 1
                else:
                    kept.append(e)
            if removed:
                _atomic_write_json(idx_path, kept)

        protected_fids: set[str] = set()
        protected_vids: set[str] = set()
        if b_dir.exists():
            for mp in b_dir.glob("b_*/manifest.json"):
                try:
                    m = json.loads(mp.read_text(encoding="utf-8"))
                except Exception:
                    continue
                for it in m.get("items") or []:
                    if it.get("file_id"):
                        protected_fids.add(str(it["file_id"]))
                    if it.get("voucher_id"):
                        protected_vids.add(str(it["voucher_id"]))
                    for sv in (it.get("merged_from") or []) + (it.get("split_from") or []):
                        if sv:
                            protected_vids.add(str(sv))
                    for p in it.get("pages") or []:
                        if isinstance(p, dict) and p.get("file_id"):
                            protected_fids.add(str(p["file_id"]))

        candidate_fids: set[str] = set()
        remaining_group_fids: set[str] = set()
        if g_dir.exists():
            for gp in g_dir.glob("v_*.json"):
                try:
                    g = json.loads(gp.read_text(encoding="utf-8"))
                except Exception:
                    continue
                vid = str(g.get("voucher_id") or gp.stem)
                page_fids = {str(p.get("file_id")) for p in (g.get("pages") or []) if isinstance(p, dict) and p.get("file_id")}
                is_uploaded = str(g.get("status") or "").lower() == "uploaded"
                is_protected = vid in protected_vids or bool(page_fids & protected_fids)
                matches = True if id_set is None else bool(page_fids & id_set)
                if is_uploaded and not is_protected and matches:
                    try:
                        gp.unlink()
                        removed_groups += 1
                        candidate_fids.update(page_fids)
                    except FileNotFoundError:
                        pass
                else:
                    remaining_group_fids.update(page_fids)

        if id_set is not None:
            candidate_fids.update(id_set)
        for fid in candidate_fids:
            if fid in protected_fids or fid in remaining_group_fids:
                continue
            try:
                safe_fid = validate_safe_id(fid, "file_id")
            except ValueError:
                continue
            folder = (u_dir / safe_fid).resolve()
            if folder.is_relative_to(u_dir.resolve()) and folder.exists():
                shutil.rmtree(folder, ignore_errors=True)

    return removed if removed > 0 else removed_groups


def _normalize_page_ref(ref: dict[str, Any], upload_dir: Path) -> dict[str, Any]:
    file_id = validate_safe_id(str(ref.get("file_id", "")), "file_id")
    raw_idx = ref.get("page_idx")
    if isinstance(raw_idx, bool) or not isinstance(raw_idx, int) or raw_idx < 0:
        raise ValueError(f"Invalid page_idx: {raw_idx!r}")
    page_path = _safe_child_path(upload_dir, file_id, f"page_{raw_idx}.jpg")
    if not page_path.exists():
        raise FileNotFoundError(f"Referenced page does not exist: {file_id}/page_{raw_idx}.jpg")
    return {
        "file_id": file_id,
        "page_idx": raw_idx,
        "page_url": f"/api/files/{file_id}/page/{raw_idx}",
    }


def _page_key(ref: dict[str, Any]) -> tuple[str, int]:
    return (str(ref["file_id"]), int(ref["page_idx"]))


def _load_all_groups_unlocked(groups_dir: Path) -> dict[str, dict[str, Any]]:
    if not groups_dir.exists():
        return {}
    out: dict[str, dict[str, Any]] = {}
    for p in sorted(groups_dir.glob("v_*.json")):
        data = json.loads(p.read_text(encoding="utf-8"))
        out[data["voucher_id"]] = data
    return out


def _assert_unique_pages(pages: list[dict[str, Any]]) -> None:
    seen: set[tuple[str, int]] = set()
    for p in pages:
        k = _page_key(p)
        if k in seen:
            raise ValueError(f"Duplicate page reference within voucher: {k[0]}/page_{k[1]}")
        seen.add(k)


def _assert_pages_not_in_other_active_groups(
    pages: list[dict[str, Any]],
    all_groups: dict[str, dict[str, Any]],
    *,
    ignore_voucher_ids: set[str],
) -> None:
    wanted = {_page_key(p) for p in pages}
    for vid, grp in all_groups.items():
        if vid in ignore_voucher_ids or grp.get("status") == "archived":
            continue
        for existing in grp.get("pages") or []:
            ek = _page_key(existing)
            if ek in wanted:
                raise ValueError(
                    f"Page {ek[0]}/page_{ek[1]} already belongs to active voucher {vid}"
                )


def _group_path(groups_dir: Path, voucher_id: str) -> Path:
    validate_safe_id(voucher_id, "voucher_id")
    return _safe_child_path(groups_dir, f"{voucher_id}.json")


def _commit_group_updates_atomic(
    groups_dir: Path,
    updates: dict[str, dict[str, Any]],
    existing_groups: dict[str, dict[str, Any]],
) -> None:
    """Persist multiple voucher group files atomically with rollback if any write fails."""
    snapshots: dict[Path, Optional[str]] = {}
    written_paths: list[Path] = []
    try:
        for vid, grp in updates.items():
            path = _group_path(groups_dir, vid)
            snapshots[path] = path.read_text(encoding="utf-8") if path.exists() else None
            _atomic_write_json(path, grp)
            written_paths.append(path)
    except Exception:
        for path in written_paths:
            prev = snapshots.get(path)
            if prev is None:
                path.unlink(missing_ok=True)
            else:
                _atomic_write_text(path, prev)
        raise


def create_voucher_group(
    *,
    label: str,
    pages: list[dict[str, Any]],
    actor: str = "system",
    duplicate_warnings: Optional[list[dict[str, Any]]] = None,
    groups_dir: Path = VOUCHER_GROUPS_DIR,
    upload_dir: Path = UPLOAD_DIR,
    audit_path: Path = GROUPING_AUDIT_FILE,
) -> dict[str, Any]:
    """Create a new VoucherGroup safely, verifying unique page ownership."""
    if not pages:
        raise ValueError("VoucherGroup requires at least one page.")

    norm_pages = [_normalize_page_ref(p, upload_dir) for p in pages]
    _assert_unique_pages(norm_pages)

    with _GROUP_LOCK:
        all_groups = _load_all_groups_unlocked(groups_dir)
        _assert_pages_not_in_other_active_groups(norm_pages, all_groups, ignore_voucher_ids=set())

        now_iso = datetime.now(timezone.utc).isoformat()
        voucher_id = f"v_{uuid.uuid4().hex[:8]}"
        group = {
            "voucher_id": voucher_id,
            "label": (label or voucher_id).strip() or voucher_id,
            "status": "uploaded",
            "pages": norm_pages,
            "page_count": len(norm_pages),
            "duplicate_warnings": list(duplicate_warnings or []),
            "created_at": now_iso,
            "updated_at": now_iso,
        }
        _commit_group_updates_atomic(groups_dir, {voucher_id: group}, all_groups)
        _append_audit_event(
            operation="create",
            actor=actor,
            voucher_id=voucher_id,
            affected_voucher_ids=[voucher_id],
            before_pages={},
            after_pages={voucher_id: norm_pages},
            details={"label": group["label"], "duplicate_warnings_count": len(group["duplicate_warnings"])},
            audit_path=audit_path,
        )
        return group


def list_active_voucher_groups(groups_dir: Path = VOUCHER_GROUPS_DIR) -> list[dict[str, Any]]:
    with _GROUP_LOCK:
        groups = _load_all_groups_unlocked(groups_dir)
        active = [g for g in groups.values() if g.get("status") != "archived"]
        active.sort(key=lambda g: g.get("created_at", ""))
        return active


def get_voucher_group(voucher_id: str, groups_dir: Path = VOUCHER_GROUPS_DIR) -> Optional[dict[str, Any]]:
    validate_safe_id(voucher_id, "voucher_id")
    path = _group_path(groups_dir, voucher_id)
    if not path.exists():
        return None
    return json.loads(path.read_text(encoding="utf-8"))


def merge_vouchers(
    voucher_ids: list[str],
    *,
    actor: str = "reviewer",
    label: Optional[str] = None,
    groups_dir: Path = VOUCHER_GROUPS_DIR,
    upload_dir: Path = UPLOAD_DIR,
    audit_path: Path = GROUPING_AUDIT_FILE,
) -> dict[str, Any]:
    """Atomically merge two or more active VoucherGroups into one new VoucherGroup."""
    if len(voucher_ids) < 2:
        raise ValueError("Merging requires at least two distinct voucher IDs.")
    clean_ids: list[str] = []
    for vid in voucher_ids:
        validate_safe_id(vid, "voucher_id")
        if vid in clean_ids:
            raise ValueError(f"Duplicate voucher_id in merge request: {vid}")
        clean_ids.append(vid)

    with _GROUP_LOCK:
        all_groups = _load_all_groups_unlocked(groups_dir)
        sources: list[dict[str, Any]] = []
        for vid in clean_ids:
            grp = all_groups.get(vid)
            if not grp:
                raise FileNotFoundError(f"Voucher not found: {vid}")
            if grp.get("status") == "archived":
                raise ValueError(f"Cannot merge archived voucher: {vid}")
            sources.append(grp)

        combined_pages: list[dict[str, Any]] = []
        before_pages: dict[str, list[dict[str, Any]]] = {}
        combined_warnings: list[dict[str, Any]] = []
        for grp in sources:
            before_pages[grp["voucher_id"]] = list(grp.get("pages") or [])
            for p in grp.get("pages") or []:
                combined_pages.append(_normalize_page_ref(p, upload_dir))
            combined_warnings.extend(grp.get("duplicate_warnings") or [])

        _assert_unique_pages(combined_pages)
        _assert_pages_not_in_other_active_groups(
            combined_pages, all_groups, ignore_voucher_ids=set(clean_ids)
        )

        now_iso = datetime.now(timezone.utc).isoformat()
        merged_id = f"v_{uuid.uuid4().hex[:8]}"
        merged_label = (label or " + ".join(g.get("label", g["voucher_id"]) for g in sources)).strip()
        merged_group = {
            "voucher_id": merged_id,
            "label": merged_label,
            "status": "uploaded",
            "pages": combined_pages,
            "page_count": len(combined_pages),
            "duplicate_warnings": combined_warnings,
            "merged_from": clean_ids,
            "created_at": now_iso,
            "updated_at": now_iso,
        }

        updates: dict[str, dict[str, Any]] = {merged_id: merged_group}
        for grp in sources:
            archived = dict(grp)
            archived["status"] = "archived"
            archived["merged_into"] = merged_id
            archived["updated_at"] = now_iso
            updates[grp["voucher_id"]] = archived

        _commit_group_updates_atomic(groups_dir, updates, all_groups)
        _append_audit_event(
            operation="merge",
            actor=actor,
            voucher_id=merged_id,
            affected_voucher_ids=clean_ids + [merged_id],
            before_pages=before_pages,
            after_pages={merged_id: combined_pages},
            details={"merged_from": clean_ids},
            audit_path=audit_path,
        )
        return merged_group


def split_voucher(
    voucher_id: str,
    split_after_index: int,
    *,
    actor: str = "reviewer",
    groups_dir: Path = VOUCHER_GROUPS_DIR,
    upload_dir: Path = UPLOAD_DIR,
    audit_path: Path = GROUPING_AUDIT_FILE,
) -> list[dict[str, Any]]:
    """Atomically split an active multi-page VoucherGroup after `split_after_index`."""
    validate_safe_id(voucher_id, "voucher_id")
    with _GROUP_LOCK:
        all_groups = _load_all_groups_unlocked(groups_dir)
        grp = all_groups.get(voucher_id)
        if not grp:
            raise FileNotFoundError(f"Voucher not found: {voucher_id}")
        if grp.get("status") == "archived":
            raise ValueError(f"Cannot split archived voucher: {voucher_id}")

        pages = [_normalize_page_ref(p, upload_dir) for p in (grp.get("pages") or [])]
        if len(pages) < 2:
            raise ValueError("Cannot split a voucher with fewer than 2 pages.")
        if isinstance(split_after_index, bool) or not isinstance(split_after_index, int):
            raise ValueError(f"Invalid split_after_index: {split_after_index!r}")
        if split_after_index < 0 or split_after_index >= len(pages) - 1:
            raise ValueError(
                f"split_after_index must be between 0 and {len(pages) - 2}, got {split_after_index}"
            )

        left_pages = pages[: split_after_index + 1]
        right_pages = pages[split_after_index + 1 :]
        now_iso = datetime.now(timezone.utc).isoformat()

        left_id = f"v_{uuid.uuid4().hex[:8]}"
        right_id = f"v_{uuid.uuid4().hex[:8]}"
        base_label = grp.get("label", voucher_id)

        left_grp = {
            "voucher_id": left_id,
            "label": f"{base_label} (Part 1)",
            "status": "uploaded",
            "pages": left_pages,
            "page_count": len(left_pages),
            "duplicate_warnings": [],
            "split_from": voucher_id,
            "created_at": now_iso,
            "updated_at": now_iso,
        }
        right_grp = {
            "voucher_id": right_id,
            "label": f"{base_label} (Part 2)",
            "status": "uploaded",
            "pages": right_pages,
            "page_count": len(right_pages),
            "duplicate_warnings": [],
            "split_from": voucher_id,
            "created_at": now_iso,
            "updated_at": now_iso,
        }
        archived = dict(grp)
        archived["status"] = "archived"
        archived["split_into"] = [left_id, right_id]
        archived["updated_at"] = now_iso

        updates = {voucher_id: archived, left_id: left_grp, right_id: right_grp}
        _commit_group_updates_atomic(groups_dir, updates, all_groups)
        _append_audit_event(
            operation="split",
            actor=actor,
            voucher_id=voucher_id,
            affected_voucher_ids=[voucher_id, left_id, right_id],
            before_pages={voucher_id: pages},
            after_pages={left_id: left_pages, right_id: right_pages},
            details={"split_after_index": split_after_index},
            audit_path=audit_path,
        )
        return [left_grp, right_grp]


def reorder_voucher_pages(
    voucher_id: str,
    new_order: list[int],
    *,
    actor: str = "reviewer",
    groups_dir: Path = VOUCHER_GROUPS_DIR,
    upload_dir: Path = UPLOAD_DIR,
    audit_path: Path = GROUPING_AUDIT_FILE,
) -> dict[str, Any]:
    """Atomically reorder pages inside an active VoucherGroup."""
    validate_safe_id(voucher_id, "voucher_id")
    with _GROUP_LOCK:
        all_groups = _load_all_groups_unlocked(groups_dir)
        grp = all_groups.get(voucher_id)
        if not grp:
            raise FileNotFoundError(f"Voucher not found: {voucher_id}")
        if grp.get("status") == "archived":
            raise ValueError(f"Cannot reorder archived voucher: {voucher_id}")

        pages = [_normalize_page_ref(p, upload_dir) for p in (grp.get("pages") or [])]
        expected_indices = list(range(len(pages)))
        if (
            not isinstance(new_order, list)
            or any(isinstance(i, bool) or not isinstance(i, int) for i in new_order)
            or sorted(new_order) != expected_indices
        ):
            raise ValueError(f"new_order must be an exact permutation of {expected_indices}")

        reordered = [pages[i] for i in new_order]
        updated = dict(grp)
        updated["pages"] = reordered
        updated["page_count"] = len(reordered)
        updated["status"] = grp.get("status") or "uploaded"
        updated["updated_at"] = datetime.now(timezone.utc).isoformat()

        _commit_group_updates_atomic(groups_dir, {voucher_id: updated}, all_groups)
        _append_audit_event(
            operation="reorder",
            actor=actor,
            voucher_id=voucher_id,
            affected_voucher_ids=[voucher_id],
            before_pages={voucher_id: pages},
            after_pages={voucher_id: reordered},
            details={"new_order": new_order},
            audit_path=audit_path,
        )
        return updated


def move_page(
    *,
    source_voucher_id: str,
    file_id: str,
    page_idx: int,
    target_voucher_id: str,
    target_index: Optional[int] = None,
    actor: str = "reviewer",
    groups_dir: Path = VOUCHER_GROUPS_DIR,
    upload_dir: Path = UPLOAD_DIR,
    audit_path: Path = GROUPING_AUDIT_FILE,
) -> dict[str, Any]:
    """Atomically move one page from source_voucher_id to target_voucher_id."""
    validate_safe_id(source_voucher_id, "source_voucher_id")
    validate_safe_id(target_voucher_id, "target_voucher_id")
    if source_voucher_id == target_voucher_id:
        raise ValueError("source_voucher_id and target_voucher_id must differ.")
    moving_ref = _normalize_page_ref({"file_id": file_id, "page_idx": page_idx}, upload_dir)
    moving_key = _page_key(moving_ref)

    with _GROUP_LOCK:
        all_groups = _load_all_groups_unlocked(groups_dir)
        src = all_groups.get(source_voucher_id)
        dst = all_groups.get(target_voucher_id)
        if not src:
            raise FileNotFoundError(f"Source voucher not found: {source_voucher_id}")
        if not dst:
            raise FileNotFoundError(f"Target voucher not found: {target_voucher_id}")
        if src.get("status") == "archived" or dst.get("status") == "archived":
            raise ValueError("Cannot move pages involving an archived voucher.")

        src_pages = [_normalize_page_ref(p, upload_dir) for p in (src.get("pages") or [])]
        dst_pages = [_normalize_page_ref(p, upload_dir) for p in (dst.get("pages") or [])]

        match_indices = [idx for idx, p in enumerate(src_pages) if _page_key(p) == moving_key]
        if not match_indices:
            raise ValueError(f"Page {file_id}/page_{page_idx} not found in voucher {source_voucher_id}")
        if any(_page_key(p) == moving_key for p in dst_pages):
            raise ValueError(f"Page {file_id}/page_{page_idx} already exists in target voucher {target_voucher_id}")

        new_src_pages = [p for idx, p in enumerate(src_pages) if idx != match_indices[0]]
        new_dst_pages = list(dst_pages)
        if target_index is None:
            new_dst_pages.append(moving_ref)
        else:
            if isinstance(target_index, bool) or not isinstance(target_index, int) or target_index < 0 or target_index > len(new_dst_pages):
                raise ValueError(f"Invalid target_index: {target_index!r}")
            new_dst_pages.insert(target_index, moving_ref)

        now_iso = datetime.now(timezone.utc).isoformat()
        updated_src = dict(src)
        updated_src["pages"] = new_src_pages
        updated_src["page_count"] = len(new_src_pages)
        if not new_src_pages:
            updated_src["status"] = "archived"
            updated_src["moved_into"] = target_voucher_id
        else:
            updated_src["status"] = src.get("status") or "uploaded"
        updated_src["updated_at"] = now_iso

        updated_dst = dict(dst)
        updated_dst["pages"] = new_dst_pages
        updated_dst["page_count"] = len(new_dst_pages)
        updated_dst["status"] = dst.get("status") or "uploaded"
        updated_dst["updated_at"] = now_iso

        _commit_group_updates_atomic(
            groups_dir,
            {source_voucher_id: updated_src, target_voucher_id: updated_dst},
            all_groups,
        )
        _append_audit_event(
            operation="move",
            actor=actor,
            voucher_id=target_voucher_id,
            affected_voucher_ids=[source_voucher_id, target_voucher_id],
            before_pages={source_voucher_id: src_pages, target_voucher_id: dst_pages},
            after_pages={source_voucher_id: new_src_pages, target_voucher_id: new_dst_pages},
            details={"moved_page": moving_ref, "target_index": target_index},
            audit_path=audit_path,
        )
        return {"source": updated_src, "target": updated_dst}


def update_voucher_status(
    voucher_id: str,
    new_status: str,
    *,
    actor: str = "system",
    reason: str = "",
    allow_archived_transition: bool = False,
    groups_dir: Path = VOUCHER_GROUPS_DIR,
    audit_path: Path = GROUPING_AUDIT_FILE,
) -> Optional[dict[str, Any]]:
    """Update a VoucherGroup's lifecycle status and log an immutable audit event."""
    validate_safe_id(voucher_id, "voucher_id")
    if new_status not in VOUCHER_STATUSES:
        raise ValueError(f"Invalid voucher status: {new_status!r}")

    with _GROUP_LOCK:
        all_groups = _load_all_groups_unlocked(groups_dir)
        grp = all_groups.get(voucher_id)
        if not grp:
            return None
        old_status = grp.get("status")
        if old_status == new_status:
            return grp
        is_archived_source = (
            old_status == "archived"
            or bool(grp.get("merged_into"))
            or bool(grp.get("split_into"))
        )
        if is_archived_source and not allow_archived_transition:
            raise ValueError(
                f"Cannot reactivate or change status of archived voucher '{voucher_id}' "
                f"(current status={old_status!r}, requested={new_status!r})."
            )

        updated = dict(grp)
        updated["status"] = new_status
        updated["updated_at"] = datetime.now(timezone.utc).isoformat()
        pages = list(grp.get("pages") or [])
        _commit_group_updates_atomic(groups_dir, {voucher_id: updated}, all_groups)
        _append_audit_event(
            operation="status_change",
            actor=actor,
            voucher_id=voucher_id,
            affected_voucher_ids=[voucher_id],
            before_pages={voucher_id: pages},
            after_pages={voucher_id: pages},
            details={"old_status": old_status, "new_status": new_status, "reason": reason},
            audit_path=audit_path,
        )
        return updated


def get_voucher_audit_events(
    voucher_id: Optional[str] = None,
    *,
    audit_path: Path = GROUPING_AUDIT_FILE,
) -> list[dict[str, Any]]:
    """Return immutable audit events (filtered to voucher_id lineage if provided)."""
    if voucher_id is not None:
        validate_safe_id(voucher_id, "voucher_id")
    if not audit_path.exists():
        return []
    events = [
        json.loads(line)
        for line in audit_path.read_text(encoding="utf-8").splitlines()
        if line.strip()
    ]
    if voucher_id is None:
        return events
    return [
        ev
        for ev in events
        if ev.get("voucher_id") == voucher_id
        or voucher_id in (ev.get("affected_voucher_ids") or [])
        or voucher_id in (ev.get("before_pages") or {})
        or voucher_id in (ev.get("after_pages") or {})
    ]

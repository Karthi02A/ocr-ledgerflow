from __future__ import annotations

import io
import os
import time
from typing import Any

import cv2
import numpy as np
from PIL import Image, ImageOps


def _estimate_skew_angle(gray: np.ndarray) -> float:
    """Estimate small skew angle (-12 to +12 deg) using foreground text/line pixels."""
    # Downscale for fast skew estimation
    h, w = gray.shape
    scale = min(1.0, 900.0 / max(h, w))
    small = cv2.resize(gray, (int(w * scale), int(h * scale))) if scale < 1.0 else gray

    blur = cv2.GaussianBlur(small, (5, 5), 0)
    thresh = cv2.threshold(blur, 0, 255, cv2.THRESH_BINARY_INV + cv2.THRESH_OTSU)[1]

    # Connect horizontal text lines slightly
    kernel = cv2.getStructuringElement(cv2.MORPH_RECT, (15, 3))
    dilated = cv2.dilate(thresh, kernel, iterations=1)
    coords = np.column_stack(np.where(dilated > 0))
    if len(coords) < 200:
        return 0.0

    # cv2.minAreaRect expects (x, y)
    rect = cv2.minAreaRect(coords[:, ::-1].astype(np.float32))
    angle = rect[-1]
    if angle < -45:
        angle = 90 + angle
    elif angle > 45:
        angle = angle - 90

    # Only correct realistic scan skew (0.4 to 12 degrees)
    if abs(angle) < 0.4 or abs(angle) > 12.0:
        return 0.0
    return float(angle)


def _rotate_image(img: np.ndarray, angle: float) -> np.ndarray:
    if abs(angle) < 0.4:
        return img
    h, w = img.shape[:2]
    center = (w / 2.0, h / 2.0)
    mat = cv2.getRotationMatrix2D(center, angle, 1.0)
    return cv2.warpAffine(
        img,
        mat,
        (w, h),
        flags=cv2.INTER_CUBIC,
        borderMode=cv2.BORDER_REPLICATE,
    )


def _enhance_handwriting_contrast(bgr: np.ndarray) -> np.ndarray:
    """Gentle CLAHE on LAB L-channel to preserve faint ballpoint pen without crushing stamps."""
    lab = cv2.cvtColor(bgr, cv2.COLOR_BGR2LAB)
    l_ch, a_ch, b_ch = cv2.split(lab)
    clahe = cv2.createCLAHE(clipLimit=1.6, tileGridSize=(8, 8))
    l_enh = clahe.apply(l_ch)
    merged = cv2.merge((l_enh, a_ch, b_ch))
    return cv2.cvtColor(merged, cv2.COLOR_LAB2BGR)


def preprocess_page(image_bytes: bytes, max_dim: int | None = None) -> dict[str, Any]:
    """EXIF orient, deskew, enhance handwriting contrast, and resize for OCR."""
    t0 = time.perf_counter()
    target_max = max_dim or int(os.getenv("OCR_MAX_DIM", "1500"))

    pil_img = Image.open(io.BytesIO(image_bytes))
    pil_img = ImageOps.exif_transpose(pil_img)
    if pil_img.mode != "RGB":
        pil_img = pil_img.convert("RGB")

    bgr = cv2.cvtColor(np.array(pil_img), cv2.COLOR_RGB2BGR)
    gray = cv2.cvtColor(bgr, cv2.COLOR_BGR2GRAY)

    skew_angle = _estimate_skew_angle(gray)
    if abs(skew_angle) >= 0.4:
        bgr = _rotate_image(bgr, skew_angle)

    bgr = _enhance_handwriting_contrast(bgr)

    h, w = bgr.shape[:2]
    if max(w, h) > target_max:
        scale = target_max / max(w, h)
        bgr = cv2.resize(bgr, (int(w * scale), int(h * scale)), interpolation=cv2.INTER_AREA)

    ok, buf = cv2.imencode(".jpg", bgr, [int(cv2.IMWRITE_JPEG_QUALITY), 90])
    if not ok:
        raise RuntimeError("Failed to encode preprocessed JPEG.")

    out_h, out_w = bgr.shape[:2]
    return {
        "jpeg_bytes": buf.tobytes(),
        "bgr": bgr,
        "width": out_w,
        "height": out_h,
        "skew_angle": round(skew_angle, 2),
        "preprocess_ms": round((time.perf_counter() - t0) * 1000, 1),
    }

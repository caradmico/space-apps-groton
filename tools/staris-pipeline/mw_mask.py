#!/usr/bin/env python3
"""Offline Gaia DR4 Milky Way face-on X,Y coverage mask builder (Layer 1/2 PR-3).

Builds a deterministic, R0-independent heliocentric Galactic (X, Y) coverage
mask C(X, Y) in [0, 1] from a binned disc sample `.npz` (`cell_counts` of shape
`(N_SIDE, N_SIDE)` with `row = iy` for y in `[-20, +20)` kpc and `col = ix` for
x in `[-20, +20)` kpc).

Stdlib + numpy only (no Pillow, no scipy, no external dependencies).
"""

from __future__ import annotations

import argparse
import hashlib
import json
import math
from pathlib import Path
import struct
from typing import Any
import zlib

import numpy as np

import mw_disc_filter as mwf
import mw_disc_sample as mws

DEFAULT_SIGMA_LO = 5_000.0
DEFAULT_SIGMA_HI = 20_000.0
DEFAULT_BLUR_KPC = 0.5

PNG_SIGNATURE = b"\x89PNG\r\n\x1a\n"


def density_per_kpc2(
    cell_counts: np.ndarray,
    cell_kpc: float = mws.CELL_KPC,
) -> np.ndarray:
    """Convert 2D cell star counts to surface density in stars / kpc^2."""
    cell_size = float(cell_kpc)
    if not math.isfinite(cell_size) or cell_size <= 0.0:
        raise ValueError(f"cell_kpc must be finite and > 0, got {cell_kpc!r}")

    counts = np.asarray(cell_counts, dtype=np.float64)
    if counts.ndim != 2 or counts.size == 0:
        raise ValueError(f"cell_counts must be a non-empty 2D array, got shape {counts.shape}")
    if not np.all(np.isfinite(counts)):
        raise ValueError("cell_counts must contain only finite values")
    if np.any(counts < 0.0):
        raise ValueError("cell_counts must be non-negative")

    return counts / (cell_size * cell_size)


def smoothstep(
    sigma: np.ndarray | float,
    sigma_lo: float = DEFAULT_SIGMA_LO,
    sigma_hi: float = DEFAULT_SIGMA_HI,
) -> np.ndarray:
    """Cubic Hermite smoothstep mapping surface density into [0, 1]."""
    lo = float(sigma_lo)
    hi = float(sigma_hi)
    if not (math.isfinite(lo) and math.isfinite(hi)) or not (0.0 <= lo < hi):
        raise ValueError(
            f"sigma thresholds must satisfy 0 <= sigma_lo < sigma_hi, got ({sigma_lo!r}, {sigma_hi!r})"
        )

    arr = np.asarray(sigma, dtype=np.float64)
    if not np.all(np.isfinite(arr)):
        raise ValueError("sigma must contain only finite values")

    t = np.clip((arr - lo) / (hi - lo), 0.0, 1.0)
    return (t * t * (3.0 - 2.0 * t)).astype(np.float64, copy=False)


def gaussian_blur_2d(grid: np.ndarray, sigma_cells: float) -> np.ndarray:
    """Separable 2D Gaussian blur with zero-padding outside grid boundaries."""
    sigma = float(sigma_cells)
    if not math.isfinite(sigma) or sigma < 0.0:
        raise ValueError(f"sigma_cells must be finite and >= 0, got {sigma_cells!r}")

    arr = np.asarray(grid, dtype=np.float64)
    if arr.ndim != 2 or arr.size == 0:
        raise ValueError(f"grid must be a non-empty 2D array, got shape {arr.shape}")
    if not np.all(np.isfinite(arr)):
        raise ValueError("grid must contain only finite values")

    if sigma == 0.0:
        return np.clip(arr, 0.0, 1.0).astype(np.float64, copy=True)

    radius = max(1, int(math.ceil(3.0 * sigma)))
    offsets = np.arange(-radius, radius + 1, dtype=np.float64)
    kernel = np.exp(-0.5 * (offsets / sigma) ** 2)
    kernel /= float(np.sum(kernel))

    h, w = arr.shape
    pad_x = np.pad(arr, ((0, 0), (radius, radius)), mode="constant", constant_values=0.0)
    tmp = np.zeros((h, w), dtype=np.float64)
    for k, weight in enumerate(kernel):
        tmp += weight * pad_x[:, k : k + w]

    pad_y = np.pad(tmp, ((radius, radius), (0, 0)), mode="constant", constant_values=0.0)
    out = np.zeros((h, w), dtype=np.float64)
    for k, weight in enumerate(kernel):
        out += weight * pad_y[k : k + h, :]

    return np.clip(out, 0.0, 1.0).astype(np.float64, copy=False)


def compute_mask(
    cell_counts: np.ndarray,
    *,
    cell_kpc: float = mws.CELL_KPC,
    sigma_lo: float = DEFAULT_SIGMA_LO,
    sigma_hi: float = DEFAULT_SIGMA_HI,
    blur_kpc: float = DEFAULT_BLUR_KPC,
) -> dict[str, Any]:
    """Compute density, raw mask, blurred mask, R8 texture, and summary stats."""
    blur = float(blur_kpc)
    if not math.isfinite(blur) or blur < 0.0:
        raise ValueError(f"blur_kpc must be finite and >= 0, got {blur_kpc!r}")

    sigma = density_per_kpc2(cell_counts, cell_kpc=cell_kpc)
    raw_c = smoothstep(sigma, sigma_lo=sigma_lo, sigma_hi=sigma_hi)
    sigma_cells = blur / float(cell_kpc)
    c = gaussian_blur_2d(raw_c, sigma_cells)
    r8 = np.rint(np.clip(c, 0.0, 1.0) * 255.0).astype(np.uint8)

    dy = float(np.max(np.abs(np.diff(c, axis=0)))) if c.shape[0] > 1 else 0.0
    dx = float(np.max(np.abs(np.diff(c, axis=1)))) if c.shape[1] > 1 else 0.0
    max_neighbor_step = max(dy, dx)

    covered_cells = int(np.count_nonzero(c >= 0.5))
    covered_area_kpc2 = float(covered_cells) * (float(cell_kpc) ** 2)
    total_reliable_stars = int(np.rint(float(np.sum(np.asarray(cell_counts, dtype=np.float64)))))

    return {
        "sigma": sigma,
        "raw_c": raw_c,
        "c": c,
        "r8": r8,
        "max_neighbor_step": max_neighbor_step,
        "covered_cells": covered_cells,
        "covered_area_kpc2": covered_area_kpc2,
        "total_reliable_stars": total_reliable_stars,
    }


def sample_mask_xy(
    c_grid: np.ndarray,
    x_kpc: np.ndarray | float,
    y_kpc: np.ndarray | float,
    *,
    grid_half_kpc: float = mws.GRID_HALF_KPC,
    cell_kpc: float = mws.CELL_KPC,
) -> np.ndarray:
    """Sample C(x, y) directly in heliocentric Galactic X,Y kpc (0.0 outside grid)."""
    grid = np.asarray(c_grid, dtype=np.float64)
    if grid.ndim != 2 or grid.size == 0:
        raise ValueError(f"c_grid must be a non-empty 2D array, got shape {grid.shape}")
    half = float(grid_half_kpc)
    step = float(cell_kpc)
    if not (math.isfinite(half) and half > 0.0):
        raise ValueError(f"grid_half_kpc must be finite and > 0, got {grid_half_kpc!r}")
    if not (math.isfinite(step) and step > 0.0):
        raise ValueError(f"cell_kpc must be finite and > 0, got {cell_kpc!r}")

    x, y = np.broadcast_arrays(
        np.asarray(x_kpc, dtype=np.float64),
        np.asarray(y_kpc, dtype=np.float64),
    )
    finite = np.isfinite(x) & np.isfinite(y)
    safe_x = np.where(finite, x, 0.0)
    safe_y = np.where(finite, y, 0.0)

    ix = np.floor((safe_x + half) / step).astype(np.int64)
    iy = np.floor((safe_y + half) / step).astype(np.int64)

    h, w = grid.shape
    inside = finite & (ix >= 0) & (ix < w) & (iy >= 0) & (iy < h)
    out = np.zeros(x.shape, dtype=np.float64)
    out[inside] = grid[iy[inside], ix[inside]]
    return out


def _png_chunk(chunk_type: bytes, data: bytes) -> bytes:
    crc = zlib.crc32(chunk_type + data) & 0xFFFFFFFF
    return struct.pack(">I", len(data)) + chunk_type + data + struct.pack(">I", crc)


def encode_r8_png(r8: np.ndarray) -> bytes:
    """Encode a 2D uint8 array as a deterministic 8-bit grayscale PNG (filter 0)."""
    if not isinstance(r8, np.ndarray) or r8.ndim != 2 or r8.dtype != np.uint8:
        raise ValueError("r8 must be a 2D numpy uint8 array")
    h, w = r8.shape
    if h == 0 or w == 0:
        raise ValueError(f"r8 must be non-empty, got shape {r8.shape}")

    ihdr = struct.pack(">IIBBBBB", w, h, 8, 0, 0, 0, 0)
    scanlines = np.empty((h, w + 1), dtype=np.uint8)
    scanlines[:, 0] = 0
    scanlines[:, 1:] = np.ascontiguousarray(r8, dtype=np.uint8)
    idat = zlib.compress(scanlines.tobytes(), level=9)

    return (
        PNG_SIGNATURE
        + _png_chunk(b"IHDR", ihdr)
        + _png_chunk(b"IDAT", idat)
        + _png_chunk(b"IEND", b"")
    )


def decode_r8_png(data: bytes) -> np.ndarray:
    """Decode and verify an 8-bit grayscale filter-0 PNG into a 2D uint8 array."""
    if not isinstance(data, (bytes, bytearray)) or len(data) < len(PNG_SIGNATURE):
        raise ValueError("Invalid PNG data")
    if bytes(data[: len(PNG_SIGNATURE)]) != PNG_SIGNATURE:
        raise ValueError("Invalid PNG signature")

    pos = len(PNG_SIGNATURE)
    width: int | None = None
    height: int | None = None
    idat_parts: list[bytes] = []
    seen_iend = False

    while pos < len(data):
        if pos + 12 > len(data):
            raise ValueError("Truncated PNG chunk header")
        length = struct.unpack(">I", data[pos : pos + 4])[0]
        ctype = bytes(data[pos + 4 : pos + 8])
        end = pos + 12 + length
        if end > len(data):
            raise ValueError(f"Truncated PNG chunk {ctype!r}")
        payload = bytes(data[pos + 8 : pos + 8 + length])
        expected_crc = struct.unpack(">I", data[pos + 8 + length : end])[0]
        actual_crc = zlib.crc32(ctype + payload) & 0xFFFFFFFF
        if actual_crc != expected_crc:
            raise ValueError(f"PNG CRC mismatch in chunk {ctype!r}")
        pos = end

        if ctype == b"IHDR":
            if width is not None or length != 13:
                raise ValueError("Invalid or duplicate IHDR chunk")
            w, h, bit_depth, color_type, comp, filt, interlace = struct.unpack(">IIBBBBB", payload)
            if w == 0 or h == 0:
                raise ValueError("PNG dimensions must be positive")
            if (bit_depth, color_type, comp, filt, interlace) != (8, 0, 0, 0, 0):
                raise ValueError("Unsupported PNG format (expected 8-bit grayscale, non-interlaced)")
            width, height = w, h
        elif ctype == b"IDAT":
            if width is None:
                raise ValueError("IDAT encountered before IHDR")
            idat_parts.append(payload)
        elif ctype == b"IEND":
            seen_iend = True
            break

    if width is None or height is None or not seen_iend or pos != len(data):
        raise ValueError("Incomplete or trailing data in PNG stream")

    raw = zlib.decompress(b"".join(idat_parts))
    expected_len = height * (width + 1)
    if len(raw) != expected_len:
        raise ValueError(f"Unexpected decompressed PNG size: {len(raw)} != {expected_len}")

    rows = np.frombuffer(raw, dtype=np.uint8).reshape((height, width + 1))
    if not np.all(rows[:, 0] == 0):
        raise ValueError("Unsupported PNG scanline filter (expected filter byte 0)")
    return rows[:, 1:].copy()


def build_mask(
    sample_npz: str | Path,
    out_dir: str | Path,
    *,
    sigma_lo: float = DEFAULT_SIGMA_LO,
    sigma_hi: float = DEFAULT_SIGMA_HI,
    blur_kpc: float = DEFAULT_BLUR_KPC,
    gaia_release: str = "DR4",
) -> dict[str, Any]:
    """Build mw_mask.png, mw_mask.raw, and deterministic mw_mask.meta.json."""
    out_path = Path(out_dir)
    if out_path.is_symlink():
        raise ValueError(f"Refusing symlink out_dir: {out_path}")
    out_path.mkdir(parents=True, exist_ok=True)

    png_path = out_path / "mw_mask.png"
    raw_path = out_path / "mw_mask.raw"
    meta_path = out_path / "mw_mask.meta.json"
    for target in (png_path, raw_path, meta_path):
        if target.is_symlink():
            raise ValueError(f"Refusing symlink target file: {target}")

    with np.load(Path(sample_npz), allow_pickle=False) as npz:
        if "cell_counts" not in npz:
            raise ValueError("sample_npz must contain a 'cell_counts' array")
        cell_counts = np.asarray(npz["cell_counts"])

    expected_shape = (mws.N_SIDE, mws.N_SIDE)
    if cell_counts.shape != expected_shape:
        raise ValueError(
            f"cell_counts shape must be {expected_shape}, got {cell_counts.shape}"
        )

    res = compute_mask(
        cell_counts,
        cell_kpc=mws.CELL_KPC,
        sigma_lo=sigma_lo,
        sigma_hi=sigma_hi,
        blur_kpc=blur_kpc,
    )
    png_bytes_data = encode_r8_png(res["r8"])
    raw_bytes_data = np.ascontiguousarray(res["r8"], dtype=np.uint8).tobytes()
    counts_bytes = np.ascontiguousarray(cell_counts).tobytes()

    meta: dict[str, Any] = {
        "axis_order": "row=iy(y), col=ix(x)",
        "blur_kpc": float(blur_kpc),
        "cell_counts_sha256": hashlib.sha256(counts_bytes).hexdigest(),
        "cell_kpc": float(mws.CELL_KPC),
        "covered_area_kpc2": float(res["covered_area_kpc2"]),
        "covered_cells_ge_0p5": int(res["covered_cells"]),
        "format": "mw-mask-v1",
        "frame": "heliocentric_galactic_xy",
        "gaia_release": str(gaia_release),
        "grid_half_kpc": float(mws.GRID_HALF_KPC),
        "max_neighbor_step": float(res["max_neighbor_step"]),
        "n_side": int(mws.N_SIDE),
        "png_bytes": len(png_bytes_data),
        "png_sha256": hashlib.sha256(png_bytes_data).hexdigest(),
        "r0_independent": True,
        "raw_sha256": hashlib.sha256(raw_bytes_data).hexdigest(),
        "sigma_hi_per_kpc2": float(sigma_hi),
        "sigma_lo_per_kpc2": float(sigma_lo),
        "total_reliable_stars": int(res["total_reliable_stars"]),
    }

    mwf.atomic_write(png_path, lambda f: f.write(png_bytes_data), mode="wb")
    mwf.atomic_write(raw_path, lambda f: f.write(raw_bytes_data), mode="wb")
    meta_text = json.dumps(meta, indent=2, sort_keys=True) + "\n"
    mwf.atomic_write(meta_path, lambda f: f.write(meta_text), mode="w")

    return meta


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description="Build offline Gaia DR4 Milky Way X,Y coverage mask (mw_mask)."
    )
    parser.add_argument("--sample-npz", required=True, help="Path to disc sample .npz")
    parser.add_argument("--out-dir", required=True, help="Output directory for mask files")
    parser.add_argument("--sigma-lo", type=float, default=DEFAULT_SIGMA_LO)
    parser.add_argument("--sigma-hi", type=float, default=DEFAULT_SIGMA_HI)
    parser.add_argument("--blur-kpc", type=float, default=DEFAULT_BLUR_KPC)
    parser.add_argument("--gaia-release", default="DR4")
    args = parser.parse_args(argv)

    meta = build_mask(
        args.sample_npz,
        args.out_dir,
        sigma_lo=args.sigma_lo,
        sigma_hi=args.sigma_hi,
        blur_kpc=args.blur_kpc,
        gaia_release=args.gaia_release,
    )
    print(json.dumps(meta, sort_keys=True))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

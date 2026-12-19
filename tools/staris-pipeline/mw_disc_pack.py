"""Gaia DR4 disc sample pack writer and tile index builder (offline tooling).

Tiling and G1BK container convention:
- Grid cells are indexed iy = cell // 160, ix = cell % 160.
- 16x16 cell tiles (4x4 kpc): tx = ix // 16, ty = iy // 16, local = (iy % 16) * 16 + (ix % 16).
- One non-cumulative pack per occupied (level, ty, tx): L{level}_y{ty:02d}_x{tx:02d}.g1b.
- G1BK header fields are reused as order=level, parent_order=0, cells=[(local, q10_rows)].
"""

from __future__ import annotations

import argparse
import errno
import hashlib
import json
import os
from pathlib import Path
import stat
import sys
import tempfile
from typing import Any

import numpy as np

import mw_disc_sample as mws
import pyramid
import tap

q8 = pyramid.load_q8()
g1b = pyramid.load_g1b()

FORMAT_ID = "mw-disc-pack-v1"
TILE_CELLS = 16
TILES_PER_SIDE = mws.N_SIDE // TILE_CELLS
MAX_PACK_BYTES = 25 * 1024 * 1024
INDEX_NAME = "mw-disc-index.json"
CELLS_NAME = "cells.bin"

_SAMPLER_META_KEYS = (
    "k_per_cell",
    "density_cap",
    "n_in",
    "n_dup_dropped",
    "n_kept",
    "level_cumulative",
    "n_levels",
    "level_factor",
)


class PackError(ValueError):
    """Raised when input sample data or resulting packs violate invariants."""


def atomic_write(path: str | Path, writer, mode: str = "wb") -> None:
    """Atomically write to path, cleaning up the temporary file on any failure."""
    target = Path(path)
    target.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(
        prefix=f".{target.name}.",
        suffix=".tmp",
        dir=str(target.parent),
    )
    replaced = False
    try:
        try:
            f = os.fdopen(fd, mode)
        except Exception:
            os.close(fd)
            raise
        with f:
            writer(f)
            f.flush()
            os.fsync(f.fileno())
        os.replace(tmp_name, target)
        replaced = True
    finally:
        if not replaced:
            try:
                os.unlink(tmp_name)
            except OSError:
                pass


def _write_bytes(path: str | Path, data: bytes) -> None:
    atomic_write(path, lambda f: f.write(data), mode="wb")


def load_sample(path: str | Path) -> dict[str, Any]:
    """Load and validate an mw-disc-sample-v1 NPZ archive."""
    try:
        with np.load(path, allow_pickle=False) as z:
            keys = set(z.files)
            req = set(mws.SAMPLE_DTYPE.names) | {"cell_counts", "cell_kept", "meta"}
            missing = sorted(req - keys)
            if missing:
                raise PackError(f"missing required NPZ arrays: {', '.join(missing)}")
            raw_meta = z["meta"]
            try:
                meta = json.loads(str(raw_meta.item() if raw_meta.ndim == 0 else raw_meta))
            except Exception as exc:
                raise PackError(f"invalid meta JSON: {exc}") from exc
            if not isinstance(meta, dict) or meta.get("format") != "mw-disc-sample-v1":
                raise PackError(f"unexpected sample format: {meta.get('format') if isinstance(meta, dict) else meta!r}")

            cell_counts = np.asarray(z["cell_counts"], dtype=np.int64)
            cell_kept = np.asarray(z["cell_kept"], dtype=np.int64)
            expected_shape = (mws.N_SIDE, mws.N_SIDE)
            if cell_counts.shape != expected_shape or cell_kept.shape != expected_shape:
                raise PackError(f"invalid cell array shapes: {cell_counts.shape}, {cell_kept.shape}")

            n = len(z["source_id"])
            sample = np.empty(n, dtype=mws.SAMPLE_DTYPE)
            for name in mws.SAMPLE_DTYPE.names:
                arr = z[name]
                if arr.shape != (n,):
                    raise PackError(f"column {name} shape {arr.shape} != ({n},)")
                sample[name] = arr
    except PackError:
        raise
    except Exception as exc:
        raise PackError(f"failed to load sample NPZ {path}: {exc}") from exc

    if n > 0:
        if np.any(sample["level"] >= mws.N_LEVELS) or np.any(sample["level"] < 0):
            raise PackError("sample contains level outside 0..5")
        if np.any(sample["cell"] >= mws.N_CELLS) or np.any(sample["cell"] < 0):
            raise PackError("sample contains cell outside 0..25599")
    return {
        "sample": sample,
        "cell_counts": cell_counts,
        "cell_kept": cell_kept,
        "meta": meta,
    }


def build_packs(
    loaded: dict[str, Any],
    out_dir: str | Path,
    build_id: str = "",
    max_pack_bytes: int | None = None,
) -> dict[str, Any]:
    """Encode Q10 tile packs, cells.bin, and mw-disc-index.json into out_dir."""
    refusal = _refuse_out_dir(out_dir)
    if refusal is not None:
        raise PackError(refusal)
    limit = MAX_PACK_BYTES if max_pack_bytes is None else int(max_pack_bytes)
    out_path = Path(out_dir)
    os.makedirs(out_path, exist_ok=True)

    sample = loaded["sample"]
    cell_counts = np.asarray(loaded["cell_counts"], dtype=np.int64)
    cell_kept = np.asarray(loaded["cell_kept"], dtype=np.int64)
    meta = loaded["meta"]

    u32_max = np.iinfo(np.uint32).max
    if (
        np.any(cell_counts < 0)
        or np.any(cell_counts > u32_max)
        or np.any(cell_kept < 0)
        or np.any(cell_kept > u32_max)
    ):
        raise PackError("cell_counts or cell_kept exceeds uint32 bounds")

    finite_mask = np.isfinite(sample["ra"]) & np.isfinite(sample["dec"]) & np.isfinite(sample["mag"])
    n_dropped_nonfinite = int(np.sum(~finite_mask))
    s = sample[finite_mask]

    cell = s["cell"].astype(np.int64)
    iy = cell // mws.N_SIDE
    ix = cell % mws.N_SIDE
    ty = iy // TILE_CELLS
    tx = ix // TILE_CELLS
    local = (iy % TILE_CELLS) * TILE_CELLS + (ix % TILE_CELLS)
    level = s["level"].astype(np.int64)

    order = np.lexsort((s["source_id"], local, tx, ty, level))
    s = s[order]
    level = level[order]
    ty = ty[order]
    tx = tx[order]
    local = local[order]

    if len(s) > 0:
        colours = tap.colour_class(s["bp_rp"])
        q10_all = q8.encode_q10(s["ra"], s["dec"], s["mag"], colours, s["parallax"])
    else:
        q10_all = np.empty((0, 10), dtype=np.uint8)

    level_stars = [0] * mws.N_LEVELS
    level_packs = [0] * mws.N_LEVELS
    level_bytes = [0] * mws.N_LEVELS
    tiles_list: list[dict[str, Any]] = []
    observed_max_pack = 0

    if len(s) > 0:
        tile_key = (level << 16) | (ty << 8) | tx
        t_splits = np.flatnonzero(np.diff(tile_key)) + 1
        t_starts = np.concatenate(([0], t_splits))
        t_ends = np.concatenate((t_splits, [len(s)]))

        for ts, te in zip(t_starts, t_ends):
            lv = int(level[ts])
            tty = int(ty[ts])
            ttx = int(tx[ts])
            sub_local = local[ts:te]
            sub_q10 = q10_all[ts:te]

            c_splits = np.flatnonzero(np.diff(sub_local)) + 1
            c_starts = np.concatenate(([0], c_splits))
            c_ends = np.concatenate((c_splits, [len(sub_local)]))
            cells_arg = [
                (int(sub_local[cs]), sub_q10[cs:ce])
                for cs, ce in zip(c_starts, c_ends)
            ]

            fname = f"L{lv}_y{tty:02d}_x{ttx:02d}.g1b"
            raw_pack = g1b.pack_bytes(lv, 0, cells_arg)
            n_bytes = len(raw_pack)
            if n_bytes > limit:
                raise PackError(f"pack {fname} size {n_bytes} exceeds max_pack_bytes {limit}")

            _write_bytes(out_path / fname, raw_pack)
            digest = hashlib.sha256(raw_pack).hexdigest()

            n_stars_pack = int(te - ts)
            level_stars[lv] += n_stars_pack
            level_packs[lv] += 1
            level_bytes[lv] += n_bytes
            if n_bytes > observed_max_pack:
                observed_max_pack = n_bytes

            tiles_list.append({
                "level": lv,
                "ty": tty,
                "tx": ttx,
                "file": fname,
                "n_stars": n_stars_pack,
                "n_cells": len(cells_arg),
                "bytes": n_bytes,
                "sha256": digest,
            })

    cells_buf = (
        cell_counts.ravel().astype("<u4").tobytes()
        + cell_kept.ravel().astype("<u4").tobytes()
    )
    _write_bytes(out_path / CELLS_NAME, cells_buf)
    cells_sha = hashlib.sha256(cells_buf).hexdigest()

    levels_summary: list[dict[str, Any]] = []
    cum_stars = 0
    for lv in range(mws.N_LEVELS):
        cum_stars += level_stars[lv]
        levels_summary.append({
            "level": lv,
            "n_stars": int(level_stars[lv]),
            "cumulative_stars": int(cum_stars),
            "n_packs": int(level_packs[lv]),
            "bytes": int(level_bytes[lv]),
        })

    reliable_grid = (
        cell_counts.reshape(TILES_PER_SIDE, TILE_CELLS, TILES_PER_SIDE, TILE_CELLS)
        .sum(axis=(1, 3))
        .tolist()
    )
    kept_grid = (
        cell_kept.reshape(TILES_PER_SIDE, TILE_CELLS, TILES_PER_SIDE, TILE_CELLS)
        .sum(axis=(1, 3))
        .tolist()
    )

    sampler_meta: dict[str, Any] = {}
    for k in _SAMPLER_META_KEYS:
        if k in meta:
            val = meta[k]
            if isinstance(val, list):
                sampler_meta[k] = [int(x) for x in val]
            elif isinstance(val, (int, np.integer)):
                sampler_meta[k] = int(val)
            else:
                sampler_meta[k] = val

    index_doc: dict[str, Any] = {
        "format": FORMAT_ID,
        "build_id": str(build_id),
        "license": "CC BY-NC 3.0 IGO",
        "credit": "ESA/Gaia/DPAC, Gaia DR4",
        "public_use": "on hold: not for publication or deployment until Cara decides the license question",
        "record": {
            "container": "G1BK",
            "record": "q10",
            "record_bytes": 10,
            "flags": "bits 0-1 colour class (tap.colour_class), bit 2 parallax present, bits 3-7 reserved zero",
            "pack_order_field": "LOD level 0..5",
            "pack_parent_order_field": 0,
            "cell_local": "(iy % 16) * 16 + (ix % 16)",
            "distance": "dist_q, log10-quantised from 1000/parallax_mas",
            "positions": "ra/dec ICRS degrees plus distance",
        },
        "grid": {
            "half_kpc": float(mws.GRID_HALF_KPC),
            "cell_kpc": float(mws.CELL_KPC),
            "n_side": int(mws.N_SIDE),
            "tile_cells": int(TILE_CELLS),
            "tiles_per_side": int(TILES_PER_SIDE),
            "frame": "heliocentric Galactic x toward the Galactic centre, y toward l=90; ix = floor((x + half_kpc) / cell_kpc), iy likewise",
            "tile_origin": "tx = ix // 16, ty = iy // 16",
        },
        "cells": {
            "file": CELLS_NAME,
            "bytes": len(cells_buf),
            "sha256": cells_sha,
            "layout": "uint32 little-endian counts[25600] then kept[25600], index iy*160+ix; weight = counts / kept",
        },
        "sampler": sampler_meta,
        "n_dropped_nonfinite": int(n_dropped_nonfinite),
        "levels": levels_summary,
        "tile_grid": {
            "reliable": [[int(v) for v in row] for row in reliable_grid],
            "kept": [[int(v) for v in row] for row in kept_grid],
        },
        "tiles": tiles_list,
        "totals": {
            "n_stars": int(len(s)),
            "n_reliable": int(cell_counts.sum()),
            "n_packs": int(len(tiles_list)),
            "bytes": int(sum(level_bytes)),
            "max_pack_bytes": int(observed_max_pack),
            "n_occupied_cells": int(np.count_nonzero(cell_counts > 0)),
        },
    }

    index_bytes = (json.dumps(index_doc, indent=1, sort_keys=True) + "\n").encode("utf-8")
    _write_bytes(out_path / INDEX_NAME, index_bytes)
    return index_doc


def _safe_pack_member(out_path: Path, name: Any, label: str) -> Path:
    """Validate that name is a safe bare filename inside out_path."""
    if not isinstance(name, str) or not name:
        raise PackError(f"unsafe {label} filename: {name!r}")
    if "\x00" in name or name in (".", ".."):
        raise PackError(f"unsafe {label} filename: {name!r}")
    if "/" in name or "\\" in name or os.sep in name or (os.altsep and os.altsep in name):
        raise PackError(f"unsafe {label} filename: {name!r}")
    p = Path(name)
    if p.is_absolute() or os.path.isabs(name) or p.parts != (name,) or p.name != name:
        raise PackError(f"unsafe {label} filename: {name!r}")
    member = out_path / name
    if member.is_symlink():
        raise PackError(f"refusing to follow symlink for {label}: {member}")
    out_resolved = out_path.resolve(strict=True)
    if member.parent.resolve(strict=True) != out_resolved:
        raise PackError(f"unsafe {label} path outside output directory: {name!r}")
    return member


def _read_regular_file_nofollow(path: Path, label: str) -> bytes:
    """Read a regular file without following symlinks."""
    if path.is_symlink():
        raise PackError(f"refusing to follow symlink for {label}: {path}")
    flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_BINARY", 0)
    try:
        fd = os.open(path, flags)
    except OSError as exc:
        if exc.errno == errno.ELOOP:
            raise PackError(f"refusing to follow symlink for {label}: {path}") from exc
        if exc.errno == errno.ENOENT:
            raise PackError(f"{label} file missing: {path}") from exc
        raise PackError(f"cannot read {label} file {path}: {exc}") from exc
    try:
        st = os.fstat(fd)
        if not stat.S_ISREG(st.st_mode):
            raise PackError(f"{label} is not a regular file: {path}")
    except Exception:
        os.close(fd)
        raise
    with os.fdopen(fd, "rb") as f:
        return f.read()


def verify_pack_dir(out_dir, loaded=None) -> dict:
    out_path = Path(out_dir)
    index_path = out_path / INDEX_NAME
    index = json.loads(_read_regular_file_nofollow(index_path, "index").decode("utf-8"))
    if index.get("format") != FORMAT_ID:
        raise PackError(f"index format mismatch: {index.get('format')!r}")

    cells_info = index["cells"]
    cells_path = _safe_pack_member(out_path, cells_info.get("file"), "cells")
    cells_buf = _read_regular_file_nofollow(cells_path, "cells")
    if len(cells_buf) != int(cells_info["bytes"]):
        raise PackError("cells.bin byte count mismatch")
    if hashlib.sha256(cells_buf).hexdigest() != cells_info["sha256"]:
        raise PackError("cells.bin sha256 mismatch")

    expected_groups = None
    if loaded is not None:
        n_side = int(mws.N_SIDE)
        n_cells_total = n_side * n_side
        cells_arr = np.frombuffer(cells_buf, dtype="<u4")
        if cells_arr.size != 2 * n_cells_total:
            raise PackError("cells.bin element count mismatch")
        counts_disk = cells_arr[:n_cells_total].reshape((n_side, n_side))
        kept_disk = cells_arr[n_cells_total:].reshape((n_side, n_side))
        if not np.array_equal(counts_disk, np.asarray(loaded["cell_counts"], dtype=np.uint32)):
            raise PackError("cells.bin cell_counts mismatch")
        if not np.array_equal(kept_disk, np.asarray(loaded["cell_kept"], dtype=np.uint32)):
            raise PackError("cells.bin cell_kept mismatch")

        sample = loaded["sample"]
        finite = (
            np.isfinite(sample["ra"])
            & np.isfinite(sample["dec"])
            & np.isfinite(sample["mag"])
        )
        rows = sample[finite]
        cells = rows["cell"].astype(np.int64)
        ix = cells % n_side
        iy = cells // n_side
        tx = ix // TILE_CELLS
        ty = iy // TILE_CELLS
        local = (iy % TILE_CELLS) * TILE_CELLS + (ix % TILE_CELLS)
        lvl = rows["level"].astype(np.int64)
        order_idx = np.lexsort((rows["source_id"], local, tx, ty, lvl))
        rows = rows[order_idx]
        lvl = lvl[order_idx]
        ty = ty[order_idx]
        tx = tx[order_idx]
        local = local[order_idx]

        expected_groups = {}
        if rows.size > 0:
            key = ((lvl * TILES_PER_SIDE + ty) * TILES_PER_SIDE + tx)
            breaks = np.flatnonzero(np.diff(key) != 0) + 1
            starts = np.concatenate(([0], breaks))
            ends = np.concatenate((breaks, [rows.size]))
            for s, e in zip(starts, ends):
                k = (int(lvl[s]), int(ty[s]), int(tx[s]))
                expected_groups[k] = (rows[s:e], local[s:e])

    levels_meta = index["levels"]
    totals_meta = index["totals"]
    if sum(int(l["n_stars"]) for l in levels_meta) != int(totals_meta["n_stars"]):
        raise PackError("per-level n_stars sum mismatch with totals")

    tiles = index["tiles"]
    if len(tiles) != int(totals_meta["n_packs"]):
        raise PackError("tile count mismatch with totals n_packs")

    total_stars = 0
    level_star_counts = {int(l["level"]): 0 for l in levels_meta}
    max_ra_err = 0.0
    max_dec_err = 0.0
    max_mag_err = 0.0
    max_dist_rel_err = 0.0
    ra_tol = 2.0 * 360.0 / float(q8.RA_CODES)
    dec_tol = 2.0 * 180.0 / float(q8.RA_CODES)
    mag_tol = float(q8.MAG_STEP) / 2.0 + 1e-6
    dist_rel_tol = 1e-3
    seen_keys = set()

    for tile in tiles:
        level = int(tile["level"])
        ty_i = int(tile["ty"])
        tx_i = int(tile["tx"])
        seen_keys.add((level, ty_i, tx_i))
        pack_path = _safe_pack_member(out_path, tile.get("file"), "pack")
        buf = _read_regular_file_nofollow(pack_path, "pack")
        if len(buf) != int(tile["bytes"]):
            raise PackError(f"pack byte size mismatch for {tile['file']}")
        if len(buf) > MAX_PACK_BYTES:
            raise PackError(f"pack exceeds MAX_PACK_BYTES mismatch for {tile['file']}")
        if hashlib.sha256(buf).hexdigest() != tile["sha256"]:
            raise PackError(f"pack sha256 mismatch for {tile['file']}")

        parsed = g1b.read_pack_bytes(buf)
        if parsed["magic"] != "G1BK":
            raise PackError(f"pack magic mismatch for {tile['file']}")
        if int(parsed["order"]) != level:
            raise PackError(f"pack order mismatch for {tile['file']}")
        if int(parsed["parent_order"]) != 0:
            raise PackError(f"pack parent_order mismatch for {tile['file']}")
        cell_entries = parsed["cells"]
        if len(cell_entries) != int(tile["n_cells"]):
            raise PackError(f"pack n_cells mismatch for {tile['file']}")
        n_stars = sum(int(c[2]) for c in cell_entries)
        if n_stars != int(tile["n_stars"]):
            raise PackError(f"pack n_stars mismatch for {tile['file']}")

        dec = q8.decode_q10(parsed["payload"])
        flags = np.asarray(dec["flags"], dtype=np.uint8)
        dist_pc = np.asarray(dec["dist_pc"], dtype=np.float64)
        if np.any((flags & 0xF8) != 0):
            raise PackError(f"pack reserved flag bits mismatch for {tile['file']}")
        finite_dist = np.isfinite(dist_pc)
        if not np.array_equal(((flags & 0x04) != 0), finite_dist):
            raise PackError(f"pack distance flag bit 2 mismatch for {tile['file']}")

        if expected_groups is not None:
            grp = expected_groups.get((level, ty_i, tx_i))
            if grp is None:
                raise PackError(f"unexpected pack mismatch for {tile['file']}")
            exp_rows, exp_locals = grp
            if exp_rows.size != n_stars:
                raise PackError(f"pack star count vs sample mismatch for {tile['file']}")
            uniq_locals, first_idx, counts_local = np.unique(
                exp_locals, return_index=True, return_counts=True
            )
            exp_cells = [
                (int(u), int(fi), int(cnt))
                for u, fi, cnt in zip(uniq_locals, first_idx, counts_local)
            ]
            got_cells = [(int(c[0]), int(c[1]), int(c[2])) for c in cell_entries]
            if got_cells != exp_cells:
                raise PackError(f"pack cell directory mismatch for {tile['file']}")

            ra_diff = np.abs(np.asarray(dec["ra"], dtype=np.float64) - exp_rows["ra"].astype(np.float64))
            ra_diff = np.minimum(ra_diff, 360.0 - ra_diff)
            dec_diff = np.abs(np.asarray(dec["dec"], dtype=np.float64) - exp_rows["dec"].astype(np.float64))
            mag_diff = np.abs(np.asarray(dec["mag"], dtype=np.float64) - exp_rows["mag"].astype(np.float64))
            exp_col = np.asarray(tap.colour_class(exp_rows["bp_rp"]), dtype=np.uint8)
            got_col = np.asarray(dec["colour"], dtype=np.uint8)
            if not np.array_equal(got_col, exp_col):
                raise PackError(f"pack colour class mismatch for {tile['file']}")

            cur_ra = float(np.max(ra_diff)) if ra_diff.size else 0.0
            cur_dec = float(np.max(dec_diff)) if dec_diff.size else 0.0
            cur_mag = float(np.max(mag_diff)) if mag_diff.size else 0.0
            if cur_ra > ra_tol:
                raise PackError(f"pack ra error mismatch for {tile['file']}: {cur_ra}")
            if cur_dec > dec_tol:
                raise PackError(f"pack dec error mismatch for {tile['file']}: {cur_dec}")
            if cur_mag > mag_tol:
                raise PackError(f"pack mag error mismatch for {tile['file']}: {cur_mag}")

            plx = exp_rows["parallax"].astype(np.float64)
            pos_plx = np.isfinite(plx) & (plx > 0.0)
            if not np.array_equal(finite_dist, pos_plx):
                raise PackError(f"pack finite distance mask mismatch for {tile['file']}")
            if np.any(pos_plx):
                true_dist = 1000.0 / plx[pos_plx]
                rel_err = np.abs(dist_pc[pos_plx] - true_dist) / true_dist
                cur_dist = float(np.max(rel_err))
                if cur_dist > dist_rel_tol:
                    raise PackError(f"pack distance error mismatch for {tile['file']}: {cur_dist}")
                if cur_dist > max_dist_rel_err:
                    max_dist_rel_err = cur_dist

            if cur_ra > max_ra_err:
                max_ra_err = cur_ra
            if cur_dec > max_dec_err:
                max_dec_err = cur_dec
            if cur_mag > max_mag_err:
                max_mag_err = cur_mag

        total_stars += n_stars
        level_star_counts[level] = level_star_counts.get(level, 0) + n_stars

    if expected_groups is not None and seen_keys != set(expected_groups.keys()):
        raise PackError("pack tile set mismatch with sample")
    if total_stars != int(totals_meta["n_stars"]):
        raise PackError("total stars mismatch with index totals")
    for l in levels_meta:
        lvl_i = int(l["level"])
        if level_star_counts.get(lvl_i, 0) != int(l["n_stars"]):
            raise PackError(f"level {lvl_i} star count mismatch")

    return {
        "ok": True,
        "n_packs": len(tiles),
        "n_stars": total_stars,
        "max_ra_err_deg": max_ra_err,
        "max_dec_err_deg": max_dec_err,
        "max_mag_err": max_mag_err,
        "max_dist_rel_err": max_dist_rel_err,
    }


def _refuse_out_dir(out_dir) -> str | None:
    """Return an error string if out_dir is inside the git repo or non-empty."""
    repo_root = Path(__file__).resolve().parents[2]
    target = Path(out_dir).resolve()
    if target == repo_root or repo_root in target.parents:
        return f"refusing to write inside repository root {repo_root}: {target}"
    if target.exists():
        if not target.is_dir():
            return f"output path exists and is not a directory: {target}"
        if any(target.iterdir()):
            return f"output directory already exists and is not empty: {target}"
    return None


def main(argv: list[str] | None = None) -> int:
    """CLI entry point for building Gaia DR4 disc G1BK tile packs."""
    parser = argparse.ArgumentParser(description="Build Gaia DR4 disc sample G1BK tile packs.")
    parser.add_argument("--in-npz", required=True, help="Input sample NPZ path")
    parser.add_argument("--out-dir", required=True, help="Output directory outside repo")
    parser.add_argument("--build-id", default="", help="Build identifier string")
    parser.add_argument("--no-verify", action="store_true", help="Skip post-write verification")
    args = parser.parse_args(argv)

    refusal = _refuse_out_dir(args.out_dir)
    if refusal is not None:
        print(f"error: {refusal}", file=sys.stderr)
        return 2

    try:
        loaded = load_sample(args.in_npz)
        index_doc = build_packs(loaded, args.out_dir, build_id=args.build_id)
        if index_doc["n_dropped_nonfinite"] > 0:
            print(
                f"warning: dropped {index_doc['n_dropped_nonfinite']} rows with non-finite ra/dec/mag",
                file=sys.stderr,
            )
        verify_report = None
        if not args.no_verify:
            verify_report = verify_pack_dir(args.out_dir, loaded)
    except (PackError, OSError, ValueError) as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 1

    totals = index_doc["totals"]
    n_stars = totals["n_stars"]
    total_bytes = totals["bytes"]
    summary = {
        "n_stars": n_stars,
        "n_reliable": totals["n_reliable"],
        "n_packs": totals["n_packs"],
        "bytes": total_bytes,
        "bytes_per_star": round(total_bytes / n_stars, 4) if n_stars > 0 else 0.0,
        "max_pack_bytes": totals["max_pack_bytes"],
        "n_occupied_cells": totals["n_occupied_cells"],
        "levels": index_doc["levels"],
        "verify": verify_report,
    }
    print(json.dumps(summary, sort_keys=True))
    return 0


if __name__ == "__main__":
    sys.exit(main())

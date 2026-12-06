"""Layer-1 Milky Way disc filter for the Gaia DR4 spiral feasibility pipeline.

Reads column-pruned Gaia DR4 HATS Parquet partitions over HTTP range requests
and applies reliable-distance, astrometric-quality, and Galactic-height cuts.

This is offline data-engineering tooling; it is never bundled into any web
application. Gaia data are distributed under CC BY-NC 3.0 IGO, and nothing in
this module publishes or redistributes catalogue data.
"""

from __future__ import annotations

import argparse
import json
import math
import os
import sys
import tempfile
import time
from collections import deque
from collections.abc import Callable, Sequence
from concurrent.futures import ThreadPoolExecutor
from typing import Any

import numpy as np
import pyarrow as pa
import pyarrow.compute as pc
import pyarrow.parquet as pq

import hats

# ---------------------------------------------------------------------------
# Catalogue & cut constants
# ---------------------------------------------------------------------------

DR4_HATS_BASE: str = "https://data.lsdb.io/hats/gaia_dr4/gaia/"

# Deliberately NOT read:
#   - tentative_parallax_bias (no parallax zero-point bias correction applied)
#   - parallax_over_error (computed directly from parallax / parallax_error)
BASE_COLUMNS: list[str] = [
    "source_id",
    "ra",
    "dec",
    "parallax",
    "parallax_error",
    "phot_g_mean_mag",
    "bp_rp",
    "ruwe",
]
TEFF_COLUMN: str = "teff"

POE_MIN: float = 5.0
RUWE_MAX: float = 1.4
Z_MAX_KPC: float = 1.0
R_EDGES_KPC: tuple[int, ...] = (0, 1, 2, 4, 6, 8, 10)

DR4_GAIA_SOURCE_ROWS: int = 2_000_033_276
# Measured on two live DR4 partitions: 41.3 B/row (8 base columns), 43.2 B/row
# with teff, so the full catalogue is about 86 GB of range reads (estimate).
EST_BYTES_PER_ROW: int = 43

DISC_DTYPE: np.dtype = np.dtype(
    [
        ("source_id", "<i8"),
        ("ra", "<f8"),
        ("dec", "<f8"),
        ("parallax", "<f8"),
        ("parallax_error", "<f4"),
        ("mag", "<f4"),
        ("bp_rp", "<f4"),
        ("ruwe", "<f4"),
        ("teff", "<f4"),
        ("x", "<f4"),
        ("y", "<f4"),
        ("z", "<f4"),
    ]
)

_COUNT_STAGES: tuple[str, ...] = (
    "rows_in",
    "after_dedup",
    "after_parallax",
    "after_poe",
    "after_ruwe",
    "kept",
)

# Standard ICRS -> Galactic defining angles (degrees).
_NGP_RA_DEG: float = 192.85948
_NGP_DEC_DEG: float = 27.12825
_L_NCP_DEG: float = 122.93192


def _build_icrs_to_galactic_matrix() -> np.ndarray:
    """Build the 3x3 ICRS-to-Galactic rotation matrix from the defining angles.

    Rows are the Galactic x (l=0, b=0), y (l=90, b=0), and z (NGP, b=+90)
    unit vectors expressed in ICRS Cartesian coordinates.
    """
    ra_g = math.radians(_NGP_RA_DEG)
    dec_g = math.radians(_NGP_DEC_DEG)
    l_ncp = math.radians(_L_NCP_DEG)

    rz_ra = np.array(
        [
            [math.cos(ra_g), math.sin(ra_g), 0.0],
            [-math.sin(ra_g), math.cos(ra_g), 0.0],
            [0.0, 0.0, 1.0],
        ],
        dtype=np.float64,
    )
    phi = 0.5 * math.pi - dec_g
    ry_dec = np.array(
        [
            [math.cos(phi), 0.0, -math.sin(phi)],
            [0.0, 1.0, 0.0],
            [math.sin(phi), 0.0, math.cos(phi)],
        ],
        dtype=np.float64,
    )
    theta = math.pi - l_ncp
    rz_l = np.array(
        [
            [math.cos(theta), math.sin(theta), 0.0],
            [-math.sin(theta), math.cos(theta), 0.0],
            [0.0, 0.0, 1.0],
        ],
        dtype=np.float64,
    )
    return rz_l @ ry_dec @ rz_ra


_ICRS_TO_GAL: np.ndarray = _build_icrs_to_galactic_matrix()


class MissingColumnError(ValueError):
    """Raised when a Parquet partition is missing one or more requested columns."""

    def __init__(
        self,
        missing: Sequence[str],
        available: Sequence[str],
    ) -> None:
        self.missing = list(missing)
        self.available = list(available)
        msg = (
            f"Missing requested column(s): {', '.join(self.missing)}. "
            f"Available columns: {', '.join(self.available)}"
        )
        super().__init__(msg)


def _empty_counts() -> dict[str, Any]:
    """Return a fresh zero-initialised counts dictionary."""
    counts: dict[str, Any] = {stage: 0 for stage in _COUNT_STAGES}
    counts["r_hist"] = [0] * len(R_EDGES_KPC)
    return counts


def read_columns(
    url: str,
    columns: Sequence[str],
    workers: int = 8,
) -> tuple[dict[str, np.ndarray], dict[str, int | float]]:
    """Read a pruned set of columns from one remote HATS Parquet partition.

    Validates the requested columns against the Parquet footer schema before
    fetching any column data. Rows with a null ``source_id`` are dropped from
    every returned array. Integer columns remain ``int64``; all other columns
    are converted to ``float64`` with nulls represented as ``NaN``.
    """
    t0 = time.monotonic()
    col_list = list(columns)
    col_set = set(col_list)

    f = hats.RangeFile(url)
    tail = min(65536, f.size)
    if tail > 0:
        f.prefetch([(f.size - tail, tail)], workers=workers)

    pf = pq.ParquetFile(f, pre_buffer=False)
    available = list(pf.schema_arrow.names)
    missing = [name for name in col_list if name not in available]
    if missing:
        raise MissingColumnError(missing, available)

    meta = pf.metadata
    ranges: list[tuple[int, int]] = []
    for rg_idx in range(meta.num_row_groups):
        rg = meta.row_group(rg_idx)
        for c_idx in range(rg.num_columns):
            col_meta = rg.column(c_idx)
            if col_meta.path_in_schema not in col_set:
                continue
            if col_meta.has_dictionary_page:
                off = col_meta.dictionary_page_offset
            else:
                off = col_meta.data_page_offset
            if off is not None and off > 0:
                ranges.append((off, col_meta.total_compressed_size))

    if ranges:
        f.prefetch(ranges, workers=workers)

    table = pf.read(columns=col_list, use_threads=False)
    if "source_id" in table.column_names:
        valid = pc.is_valid(table.column("source_id"))
        table = table.filter(valid)

    arrays: dict[str, np.ndarray] = {}
    for name in col_list:
        col = table.column(name)
        if pa.types.is_integer(col.type):
            col = col.cast(pa.int64())
            arrays[name] = col.to_numpy(zero_copy_only=False).astype(
                np.int64, copy=False
            )
        else:
            col = col.cast(pa.float64())
            if pc.any(pc.is_null(col)).as_py():
                col = pc.fill_null(col, float("nan"))
            arrays[name] = col.to_numpy(zero_copy_only=False).astype(
                np.float64, copy=False
            )

    stats: dict[str, int | float] = {
        "rows": int(table.num_rows),
        "bytes": int(f.n_bytes),
        "requests": int(f.n_requests),
        "seconds": time.monotonic() - t0,
    }
    return arrays, stats


def icrs_to_galactic_xyz(
    ra_deg: np.ndarray,
    dec_deg: np.ndarray,
    dist_kpc: np.ndarray,
) -> tuple[np.ndarray, np.ndarray, np.ndarray]:
    """Convert ICRS (ra, dec, distance) to heliocentric Galactic Cartesian kpc."""
    ra_rad = np.deg2rad(np.asarray(ra_deg, dtype=np.float64))
    dec_rad = np.deg2rad(np.asarray(dec_deg, dtype=np.float64))
    dist = np.asarray(dist_kpc, dtype=np.float64)

    cos_dec = np.cos(dec_rad)
    ux = cos_dec * np.cos(ra_rad)
    uy = cos_dec * np.sin(ra_rad)
    uz = np.sin(dec_rad)

    m = _ICRS_TO_GAL
    x = (m[0, 0] * ux + m[0, 1] * uy + m[0, 2] * uz) * dist
    y = (m[1, 0] * ux + m[1, 1] * uy + m[1, 2] * uz) * dist
    z = (m[2, 0] * ux + m[2, 1] * uy + m[2, 2] * uz) * dist
    return x, y, z


def filter_disc(
    cols: dict[str, np.ndarray],
    poe_min: float = POE_MIN,
    ruwe_max: float = RUWE_MAX,
    z_max_kpc: float = Z_MAX_KPC,
) -> tuple[np.ndarray, dict[str, Any]]:
    """Apply deduplication, astrometric quality, and Galactic disc height cuts."""
    source_id = np.asarray(cols["source_id"], dtype=np.int64)
    rows_in = int(source_id.size)
    if rows_in == 0:
        return np.empty(0, dtype=DISC_DTYPE), _empty_counts()

    # Deterministic deduplication keeping the first occurrence in input order.
    _, first_idx = np.unique(source_id, return_index=True)
    idx = np.sort(first_idx)
    after_dedup = int(idx.size)

    plx = np.asarray(cols["parallax"], dtype=np.float64)[idx]
    plx_err = np.asarray(cols["parallax_error"], dtype=np.float64)[idx]
    m_plx = np.isfinite(plx) & (plx > 0.0) & np.isfinite(plx_err) & (plx_err > 0.0)
    idx = idx[m_plx]
    plx = plx[m_plx]
    plx_err = plx_err[m_plx]
    after_parallax = int(idx.size)

    m_poe = (plx / plx_err) > poe_min
    idx = idx[m_poe]
    plx = plx[m_poe]
    plx_err = plx_err[m_poe]
    after_poe = int(idx.size)

    ruwe = np.asarray(cols["ruwe"], dtype=np.float64)[idx]
    m_ruwe = np.isfinite(ruwe) & (ruwe < ruwe_max)
    idx = idx[m_ruwe]
    plx = plx[m_ruwe]
    plx_err = plx_err[m_ruwe]
    ruwe = ruwe[m_ruwe]
    after_ruwe = int(idx.size)

    ra = np.asarray(cols["ra"], dtype=np.float64)[idx]
    dec = np.asarray(cols["dec"], dtype=np.float64)[idx]
    dist_kpc = 1.0 / plx
    x, y, z = icrs_to_galactic_xyz(ra, dec, dist_kpc)

    m_z = np.isfinite(z) & (np.abs(z) < z_max_kpc)
    idx = idx[m_z]
    ra = ra[m_z]
    dec = dec[m_z]
    plx = plx[m_z]
    plx_err = plx_err[m_z]
    ruwe = ruwe[m_z]
    x = x[m_z]
    y = y[m_z]
    z = z[m_z]
    kept = int(idx.size)

    r_kpc = np.hypot(x, y)
    r_bins = (*R_EDGES_KPC, np.inf)
    hist, _ = np.histogram(r_kpc, bins=r_bins)
    r_hist = [int(v) for v in hist]

    records = np.empty(kept, dtype=DISC_DTYPE)
    if kept > 0:
        records["source_id"] = source_id[idx]
        records["ra"] = ra
        records["dec"] = dec
        records["parallax"] = plx
        records["parallax_error"] = plx_err.astype(np.float32)
        records["mag"] = np.asarray(cols["phot_g_mean_mag"], dtype=np.float64)[
            idx
        ].astype(np.float32)
        records["bp_rp"] = np.asarray(cols["bp_rp"], dtype=np.float64)[idx].astype(
            np.float32
        )
        records["ruwe"] = ruwe.astype(np.float32)
        if TEFF_COLUMN in cols:
            records["teff"] = np.asarray(cols[TEFF_COLUMN], dtype=np.float64)[
                idx
            ].astype(np.float32)
        else:
            records["teff"] = np.nan
        records["x"] = x.astype(np.float32)
        records["y"] = y.astype(np.float32)
        records["z"] = z.astype(np.float32)

    counts: dict[str, Any] = {
        "rows_in": rows_in,
        "after_dedup": after_dedup,
        "after_parallax": after_parallax,
        "after_poe": after_poe,
        "after_ruwe": after_ruwe,
        "kept": kept,
        "r_hist": r_hist,
    }
    return records, counts


def merge_counts(
    a: dict[str, Any] | None,
    b: dict[str, Any],
) -> dict[str, Any]:
    """Sum two filter_disc count dictionaries into a new dictionary."""
    if not a:
        merged: dict[str, Any] = {stage: int(b[stage]) for stage in _COUNT_STAGES}
        merged["r_hist"] = [int(v) for v in b["r_hist"]]
        return merged

    merged = {stage: int(a[stage]) + int(b[stage]) for stage in _COUNT_STAGES}
    merged["r_hist"] = [
        int(x) + int(y) for x, y in zip(a["r_hist"], b["r_hist"], strict=True)
    ]
    return merged


def process_partition(
    url: str,
    columns: Sequence[str],
    workers: int = 8,
    **cuts: float,
) -> tuple[np.ndarray, dict[str, Any], dict[str, int | float]]:
    """Read one partition and apply the Layer-1 disc filter."""
    cols, net_stats = read_columns(url, columns, workers=workers)
    records, counts = filter_disc(cols, **cuts)
    return records, counts, net_stats


def run(
    base: str,
    partitions: Sequence[tuple[int, int]],
    columns: Sequence[str],
    workers: int = 8,
    progress: Callable[[str], None] | None = None,
    partition_workers: int = 1,
    on_records: Callable[[np.ndarray, dict[str, Any]], None] | None = None,
    **cuts: float,
) -> dict[str, Any]:
    """Run the disc filter over partitions sequentially or with bounded concurrency."""
    if partition_workers < 1:
        raise ValueError("partition_workers must be >= 1")

    t0 = time.monotonic()
    merged = _empty_counts()
    total_bytes = 0
    total_requests = 0
    total_seconds = 0.0
    n_total = len(partitions)

    def _consume(
        idx: int,
        order: int,
        npix: int,
        records: np.ndarray,
        counts: dict[str, Any],
        net: dict[str, int | float],
    ) -> None:
        nonlocal merged, total_bytes, total_requests, total_seconds
        if on_records is not None:
            on_records(records, counts)
        merged = merge_counts(merged, counts)
        total_bytes += int(net["bytes"])
        total_requests += int(net["requests"])
        total_seconds += float(net["seconds"])
        if progress is not None:
            progress(
                f"[{idx}/{n_total}] Norder={order} Npix={npix} "
                f"rows_in={counts['rows_in']} kept={counts['kept']} "
                f"bytes={net['bytes']} s={net['seconds']:.2f}"
            )

    if partition_workers == 1:
        for idx, (order, npix) in enumerate(partitions, start=1):
            url = hats.partition_url(order, npix, base)
            records, counts, net = process_partition(
                url, columns, workers=workers, **cuts
            )
            _consume(idx, order, npix, records, counts, net)
            del records
    else:
        part_iter = iter(enumerate(partitions, start=1))
        in_flight: deque[tuple[int, int, int, Any]] = deque()
        executor = ThreadPoolExecutor(max_workers=partition_workers)
        try:
            for _ in range(partition_workers):
                item = next(part_iter, None)
                if item is None:
                    break
                idx, (order, npix) = item
                url = hats.partition_url(order, npix, base)
                fut = executor.submit(
                    process_partition, url, columns, workers=workers, **cuts
                )
                in_flight.append((idx, order, npix, fut))

            while in_flight:
                idx, order, npix, fut = in_flight.popleft()
                records, counts, net = fut.result()
                _consume(idx, order, npix, records, counts, net)
                del records
                item = next(part_iter, None)
                if item is not None:
                    next_idx, (next_order, next_npix) = item
                    next_url = hats.partition_url(next_order, next_npix, base)
                    next_fut = executor.submit(
                        process_partition,
                        next_url,
                        columns,
                        workers=workers,
                        **cuts,
                    )
                    in_flight.append((next_idx, next_order, next_npix, next_fut))
        except BaseException:
            executor.shutdown(wait=True, cancel_futures=True)
            raise
        else:
            executor.shutdown(wait=True)

    return {
        "counts": merged,
        "n_partitions": n_total,
        "bytes": total_bytes,
        "requests": total_requests,
        "seconds": total_seconds,
        "wall_seconds": round(time.monotonic() - t0, 3),
        "partition_workers": partition_workers,
    }


def atomic_write(
    path: str,
    write_fn: Callable[[Any], None],
    mode: str = "wb",
) -> None:
    """Atomically write a file via a same-directory temporary file and os.replace."""
    parent = os.path.dirname(os.path.abspath(path))
    fd, tmp_path = tempfile.mkstemp(dir=parent, prefix=".", suffix=".tmp")
    with os.fdopen(fd, mode, encoding="utf-8" if "b" not in mode else None) as fh:
        write_fn(fh)
        fh.flush()
        os.fsync(fh.fileno())
    os.replace(tmp_path, path)


def _write_json_atomic(path: str, payload: dict[str, Any]) -> None:
    """Atomically write indented JSON to path via atomic_write."""
    atomic_write(
        path,
        lambda fh: (json.dump(payload, fh, indent=2), fh.write("\n")),
        mode="w",
    )


def _build_parser() -> argparse.ArgumentParser:
    """Construct the CLI argument parser."""
    parser = argparse.ArgumentParser(
        description="Layer-1 Gaia DR4 Milky Way disc filter (offline tooling)."
    )
    parser.add_argument("--hats-base", default=DR4_HATS_BASE)
    parser.add_argument("--max-partitions", type=int, default=None)
    parser.add_argument("--partition-stride", type=int, default=1)
    parser.add_argument("--with-teff", action="store_true")
    parser.add_argument("--poe-min", type=float, default=POE_MIN)
    parser.add_argument("--ruwe-max", type=float, default=RUWE_MAX)
    parser.add_argument("--z-max-kpc", type=float, default=Z_MAX_KPC)
    parser.add_argument("--workers", type=int, default=8)
    parser.add_argument("--partition-workers", type=int, default=1)
    parser.add_argument("--stats-json", default=None)
    parser.add_argument("--plan", action="store_true")
    parser.add_argument("--full-run", action="store_true")
    return parser


def main(argv: Sequence[str] | None = None) -> int:
    """CLI entry point."""
    args = _build_parser().parse_args(argv)

    if args.partition_stride < 1:
        print("error: --partition-stride must be >= 1", file=sys.stderr)
        return 2

    if args.partition_workers < 1:
        print("error: --partition-workers must be >= 1", file=sys.stderr)
        return 2

    est_bytes = DR4_GAIA_SOURCE_ROWS * EST_BYTES_PER_ROW

    if not args.plan and args.max_partitions is None and not args.full_run:
        print(
            "refusing a full-catalogue read: pass --max-partitions N for a "
            "sample, or --full-run after the operator approves the cost",
            file=sys.stderr,
        )
        return 2

    try:
        partitions = hats.partition_list(args.hats_base)

        if args.plan:
            plan_out = {
                "hats_base": args.hats_base,
                "n_partitions": len(partitions),
                "dr4_gaia_source_rows": DR4_GAIA_SOURCE_ROWS,
                "est_bytes_per_row": EST_BYTES_PER_ROW,
                "estimated_bytes": est_bytes,
                "label": "estimate",
            }
            print(json.dumps(plan_out, indent=2))
            return 0

        if args.full_run and args.max_partitions is None:
            print(
                f"warning: full-catalogue run approved; estimated read "
                f"{est_bytes:,} bytes (~{est_bytes / 1e9:.1f} GB)",
                file=sys.stderr,
            )

        selected = partitions[:: args.partition_stride]
        if args.max_partitions is not None:
            selected = selected[: args.max_partitions]

        columns = list(BASE_COLUMNS)
        if args.with_teff:
            columns.append(TEFF_COLUMN)

        totals = run(
            args.hats_base,
            selected,
            columns,
            workers=args.workers,
            partition_workers=args.partition_workers,
            progress=lambda line: print(line, file=sys.stderr),
            poe_min=args.poe_min,
            ruwe_max=args.ruwe_max,
            z_max_kpc=args.z_max_kpc,
        )
    except (hats.HatsReadError, MissingColumnError) as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 1

    if args.stats_json is not None:
        _write_json_atomic(args.stats_json, totals)

    print(json.dumps(totals, indent=2))
    return 0


if __name__ == "__main__":
    sys.exit(main())

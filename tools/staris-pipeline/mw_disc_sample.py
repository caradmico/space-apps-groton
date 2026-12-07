"""Offline Gaia DR4 disc sampler and cell binner (Layer 1 PR-2).

Offline pipeline tooling only; this module ships in no web bundle.
Gaia DR4 data are licensed under CC BY-NC 3.0 IGO and nothing here
publishes or commits catalogue data. This PR covers sampling and cells only:
no pack writing, no G1B/Q10 encoding, no mask image, and no tracer logic.
"""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path
from typing import Any

import numpy as np

import hats
import mw_disc_filter as mwf

GRID_HALF_KPC = 20.0
CELL_KPC = 0.25
N_SIDE = 160
N_CELLS = N_SIDE * N_SIDE
DENSITY_CAP_PER_KPC2 = 100_000.0
N_LEVELS = 6
LEVEL_FACTOR = 4
COMPACT_ROWS = 4_000_000

# Published Sebastiano Vigna SplitMix64 mixing constants.
SPLITMIX64_GAMMA = np.uint64(0x9E3779B97F4A7C15)
SPLITMIX64_MUL1 = np.uint64(0xBF58476D1CE4E5B9)
SPLITMIX64_MUL2 = np.uint64(0x94D049BB133111EB)
_SM64_SHIFT1 = np.uint64(30)
_SM64_SHIFT2 = np.uint64(27)
_SM64_SHIFT3 = np.uint64(31)

SAMPLE_DTYPE = np.dtype(
    [
        ("source_id", "<i8"),
        ("ra", "<f8"),
        ("dec", "<f8"),
        ("parallax", "<f8"),
        ("mag", "<f4"),
        ("bp_rp", "<f4"),
        ("teff", "<f4"),
        ("x", "<f4"),
        ("y", "<f4"),
        ("z", "<f4"),
        ("cell", "<u2"),
        ("level", "u1"),
        ("weight", "<f4"),
    ]
)

_COPY_FIELDS = (
    "source_id",
    "ra",
    "dec",
    "parallax",
    "mag",
    "bp_rp",
    "teff",
    "x",
    "y",
    "z",
)

_STAGED_DTYPE = np.dtype(
    [
        ("source_id", "<i8"),
        ("ra", "<f8"),
        ("dec", "<f8"),
        ("parallax", "<f8"),
        ("mag", "<f4"),
        ("bp_rp", "<f4"),
        ("teff", "<f4"),
        ("x", "<f4"),
        ("y", "<f4"),
        ("z", "<f4"),
        ("cell", "<u2"),
        ("hash", "<u8"),
    ]
)

_REFUSE_MSG = (
    "refusing a full-catalogue read: pass --max-partitions N for a sample, "
    "or --full-run after the operator approves the cost"
)


def splitmix64(ids: Any) -> np.ndarray:
    """Hash integer source_ids into uint64 values using SplitMix64."""
    arr = np.asarray(ids)
    z = arr.view(np.uint64) if arr.dtype == np.int64 else arr.astype(np.uint64)
    with np.errstate(over="ignore"):
        z = z + SPLITMIX64_GAMMA
        z = (z ^ (z >> _SM64_SHIFT1)) * SPLITMIX64_MUL1
        z = (z ^ (z >> _SM64_SHIFT2)) * SPLITMIX64_MUL2
        z = z ^ (z >> _SM64_SHIFT3)
    return z


def cell_index(x: Any, y: Any) -> tuple[np.ndarray, np.ndarray]:
    """Map heliocentric Galactic (x, y) in kpc to (cell, in_grid) arrays."""
    xf = np.asarray(x, dtype=np.float64)
    yf = np.asarray(y, dtype=np.float64)
    fx = np.floor((xf + GRID_HALF_KPC) / CELL_KPC)
    fy = np.floor((yf + GRID_HALF_KPC) / CELL_KPC)
    in_grid = (fx >= 0.0) & (fx < N_SIDE) & (fy >= 0.0) & (fy < N_SIDE)
    ix = np.where(in_grid, fx, 0.0).astype(np.int64)
    iy = np.where(in_grid, fy, 0.0).astype(np.int64)
    return iy * N_SIDE + ix, in_grid


def cell_cap(density_cap: float = DENSITY_CAP_PER_KPC2) -> int:
    """Return the maximum number of stars kept per 250 pc cell."""
    return int(max(1, round(float(density_cap) * (CELL_KPC**2))))


def assign_levels(rank: Any, kept: Any) -> np.ndarray:
    """Assign nested LOD levels 0..5 from within-cell rank and cell kept count."""
    rank_i = np.asarray(rank, dtype=np.int64)
    kept_i = np.asarray(kept, dtype=np.int64)
    level = np.full(rank_i.shape, N_LEVELS - 1, dtype=np.uint8)
    for j in range(N_LEVELS - 2, -1, -1):
        div = LEVEL_FACTOR ** (N_LEVELS - 1 - j)
        thresh = (kept_i + (div - 1)) // div
        level[rank_i < thresh] = j
    return level


def _cell_ranks(sorted_cells: np.ndarray) -> np.ndarray:
    """Compute zero-based within-cell ranks for a sorted cell array."""
    n = len(sorted_cells)
    if n == 0:
        return np.empty(0, dtype=np.int64)
    idx = np.arange(n, dtype=np.int64)
    is_start = np.empty(n, dtype=bool)
    is_start[0] = True
    is_start[1:] = sorted_cells[1:] != sorted_cells[:-1]
    first_idx = np.maximum.accumulate(np.where(is_start, idx, 0))
    return idx - first_idx


class DiscSampler:
    """Deterministic bottom-k per-cell sampler over the face-on disc grid."""

    def __init__(
        self,
        density_cap: float = DENSITY_CAP_PER_KPC2,
        compact_rows: int = COMPACT_ROWS,
    ) -> None:
        """Initialise grid counters and staging buffers for bottom-k sampling."""
        self.density_cap = float(density_cap)
        self.k_per_cell = cell_cap(self.density_cap)
        self.compact_rows = max(1, int(compact_rows))
        self.counts = np.zeros(N_CELLS, dtype=np.int64)
        self.n_in = 0
        self.n_out_of_grid = 0
        self.n_dup_dropped = 0
        self._retained = np.empty(0, dtype=_STAGED_DTYPE)
        self._pending: list[np.ndarray] = []
        self._pending_rows = 0

    def add(self, records: np.ndarray) -> None:
        """Ingest a batch of DISC_DTYPE records, updating counts and staging."""
        n_total = len(records)
        if n_total == 0:
            return
        self.n_in += n_total
        cell, in_grid = cell_index(records["x"], records["y"])
        n_valid = int(np.count_nonzero(in_grid))
        self.n_out_of_grid += n_total - n_valid
        if n_valid == 0:
            return

        sub = records[in_grid]
        sub_cell = cell[in_grid]
        self.counts += np.bincount(sub_cell, minlength=N_CELLS)

        staged = np.empty(n_valid, dtype=_STAGED_DTYPE)
        for name in _COPY_FIELDS:
            staged[name] = sub[name]
        staged["cell"] = sub_cell.astype(np.uint16)
        staged["hash"] = splitmix64(sub["source_id"])

        self._pending.append(staged)
        self._pending_rows += n_valid
        if self._pending_rows >= self.compact_rows:
            self.compact()

    def compact(self) -> None:
        """Merge pending rows, drop duplicate source_ids, and keep top-k per cell."""
        if not self._pending:
            return
        parts = [self._retained, *self._pending] if len(self._retained) else self._pending
        buf = parts[0] if len(parts) == 1 else np.concatenate(parts)
        self._pending.clear()
        self._pending_rows = 0
        if len(buf) == 0:
            self._retained = buf
            return

        order = np.lexsort((buf["source_id"], buf["hash"], buf["cell"]))
        buf = buf[order]

        if len(buf) > 1:
            dup = (buf["cell"][1:] == buf["cell"][:-1]) & (
                buf["source_id"][1:] == buf["source_id"][:-1]
            )
            n_dup = int(np.count_nonzero(dup))
            if n_dup:
                self.n_dup_dropped += n_dup
                unique = np.empty(len(buf), dtype=bool)
                unique[0] = True
                unique[1:] = ~dup
                buf = buf[unique]

        rank = _cell_ranks(buf["cell"])
        self._retained = buf[rank < self.k_per_cell]

    def finalize(self) -> tuple[np.ndarray, dict[str, Any]]:
        """Compact and emit the final SAMPLE_DTYPE array with summary info."""
        self.compact()
        buf = self._retained
        n_kept = len(buf)
        if n_kept == 0:
            sample = np.empty(0, dtype=SAMPLE_DTYPE)
            kept = np.zeros(N_CELLS, dtype=np.int64)
            level_cumulative = [0] * N_LEVELS
        else:
            cells = buf["cell"].astype(np.int64)
            kept = np.bincount(cells, minlength=N_CELLS).astype(np.int64)
            rank = _cell_ranks(buf["cell"])
            kept_per_row = kept[cells]
            levels = assign_levels(rank, kept_per_row)
            weights = (self.counts[cells] / kept_per_row).astype(np.float32)

            sample = np.empty(n_kept, dtype=SAMPLE_DTYPE)
            for name in _COPY_FIELDS:
                sample[name] = buf[name]
            sample["cell"] = buf["cell"]
            sample["level"] = levels
            sample["weight"] = weights

            level_counts = np.bincount(levels, minlength=N_LEVELS)
            level_cumulative = [int(v) for v in np.cumsum(level_counts)]

        info: dict[str, Any] = {
            "n_in": self.n_in,
            "n_out_of_grid": self.n_out_of_grid,
            "n_dup_dropped": self.n_dup_dropped,
            "n_kept": n_kept,
            "k_per_cell": self.k_per_cell,
            "density_cap": self.density_cap,
            "level_cumulative": level_cumulative,
            "counts": self.counts.copy(),
            "kept": kept,
        }
        return sample, info


def save_sample(path: str | Path, sample: np.ndarray, info: dict[str, Any]) -> None:
    """Atomically save sampled stars, 2D cell grids, and JSON metadata to an npz."""
    arrays: dict[str, Any] = {name: sample[name] for name in SAMPLE_DTYPE.names or ()}
    arrays["cell_counts"] = np.asarray(info["counts"], dtype=np.int64).reshape(
        (N_SIDE, N_SIDE)
    )
    arrays["cell_kept"] = np.asarray(info["kept"], dtype=np.int64).reshape(
        (N_SIDE, N_SIDE)
    )
    meta = {
        "format": "mw-disc-sample-v1",
        "n_in": int(info["n_in"]),
        "n_out_of_grid": int(info["n_out_of_grid"]),
        "n_dup_dropped": int(info["n_dup_dropped"]),
        "n_kept": int(info["n_kept"]),
        "k_per_cell": int(info["k_per_cell"]),
        "density_cap": float(info["density_cap"]),
        "level_cumulative": [int(v) for v in info["level_cumulative"]],
        "grid_half_kpc": GRID_HALF_KPC,
        "cell_kpc": CELL_KPC,
        "n_side": N_SIDE,
        "n_levels": N_LEVELS,
        "level_factor": LEVEL_FACTOR,
    }
    arrays["meta"] = np.array(json.dumps(meta))
    mwf.atomic_write(path, lambda fh: np.savez(fh, **arrays), mode="wb")


def _build_parser() -> argparse.ArgumentParser:
    """Build the CLI argument parser for the disc sampler."""
    parser = argparse.ArgumentParser(description="Sample Gaia DR4 disc stars into cells.")
    parser.add_argument("--hats-base", default=mwf.DR4_HATS_BASE)
    parser.add_argument("--max-partitions", type=int, default=None)
    parser.add_argument("--partition-stride", type=int, default=1)
    parser.add_argument("--partition-workers", type=int, default=4)
    parser.add_argument("--workers", type=int, default=4)
    parser.add_argument("--density-cap", type=float, default=DENSITY_CAP_PER_KPC2)
    parser.add_argument("--compact-rows", type=int, default=COMPACT_ROWS)
    parser.add_argument("--out-npz", type=Path, default=None)
    parser.add_argument("--stats-json", type=Path, default=None)
    parser.add_argument("--plan", action="store_true")
    parser.add_argument("--full-run", action="store_true")
    parser.add_argument("--no-teff", action="store_true")
    return parser


def main(argv: list[str] | None = None) -> int:
    """Run the offline Gaia DR4 disc sampler CLI."""
    args = _build_parser().parse_args(argv)
    if args.partition_workers < 1:
        print("error: --partition-workers must be >= 1", file=sys.stderr)
        return 2
    if args.partition_stride < 1 or args.workers < 1:
        print("error: --partition-stride and --workers must be >= 1", file=sys.stderr)
        return 2
    if not args.plan and args.max_partitions is None and not args.full_run:
        print(_REFUSE_MSG, file=sys.stderr)
        return 2

    try:
        all_parts = hats.partition_list(args.hats_base)
        selected = all_parts[:: args.partition_stride]
        if args.max_partitions is not None:
            selected = selected[: args.max_partitions]

        frac = (len(selected) / len(all_parts)) if all_parts else 0.0
        est_rows = int(round(mwf.DR4_GAIA_SOURCE_ROWS * frac))
        est_bytes = int(round(est_rows * mwf.EST_BYTES_PER_ROW))

        if args.plan:
            plan = {
                "n_partitions_total": len(all_parts),
                "n_partitions_selected": len(selected),
                "est_rows": est_rows,
                "est_bytes": est_bytes,
                "k_per_cell": cell_cap(args.density_cap),
                "density_cap": args.density_cap,
            }
            print(json.dumps(plan, indent=2))
            return 0

        if args.full_run and args.max_partitions is None:
            print(
                f"warning: full-catalogue run ({len(selected)} partitions, "
                f"~{est_bytes / 1e9:.1f} GB estimated)",
                file=sys.stderr,
            )

        columns = list(mwf.BASE_COLUMNS)
        if not args.no_teff:
            columns.append(mwf.TEFF_COLUMN)

        sampler = DiscSampler(
            density_cap=args.density_cap,
            compact_rows=args.compact_rows,
        )

        def _progress(*pargs: Any, **pkwargs: Any) -> None:
            msg = " ".join(str(x) for x in pargs)
            if pkwargs:
                extra = " ".join(f"{k}={v}" for k, v in pkwargs.items())
                msg = f"{msg} {extra}".strip()
            print(f"[sample] {msg} in={sampler.n_in}", file=sys.stderr, flush=True)

        run_stats = mwf.run(
            args.hats_base,
            selected,
            columns,
            workers=args.workers,
            partition_workers=args.partition_workers,
            progress=_progress,
            on_records=lambda rec, _c: sampler.add(rec),
        )
    except (hats.HatsReadError, mwf.MissingColumnError) as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 1

    sample, info = sampler.finalize()
    if args.out_npz is not None:
        save_sample(args.out_npz, sample, info)

    summary: dict[str, Any] = {
        **run_stats,
        "n_in": info["n_in"],
        "n_out_of_grid": info["n_out_of_grid"],
        "n_dup_dropped": info["n_dup_dropped"],
        "n_kept": info["n_kept"],
        "k_per_cell": info["k_per_cell"],
        "density_cap": info["density_cap"],
        "level_cumulative": info["level_cumulative"],
        "duplicates_detected": info["n_dup_dropped"] > 0,
    }
    if summary["duplicates_detected"]:
        print(
            f"warning: {info['n_dup_dropped']} duplicate source_id row(s) dropped from the sample "
            "(they are still counted in the cell totals); partitions should be disjoint",
            file=sys.stderr,
        )
    if args.stats_json is not None:
        mwf._write_json_atomic(args.stats_json, summary)

    print(json.dumps(summary, indent=2))
    return 0


if __name__ == "__main__":
    sys.exit(main())

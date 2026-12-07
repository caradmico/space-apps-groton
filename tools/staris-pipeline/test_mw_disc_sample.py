from __future__ import annotations

import json
import math
import os
import stat
import sys

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

import numpy as np
import pytest

import hats
import mw_disc_filter as mwf
import mw_disc_sample as mws
from test_mw_disc_filter import dr4_server  # noqa: F401


def _ref_splitmix64(x: int) -> int:
    m = 0xFFFFFFFFFFFFFFFF
    z = (x + 0x9E3779B97F4A7C15) & m
    z = ((z ^ (z >> 30)) * 0xBF58476D1CE4E5B9) & m
    z = ((z ^ (z >> 27)) * 0x94D049BB133111EB) & m
    return (z ^ (z >> 31)) & m


def _synthetic(rng: np.random.Generator, n: int) -> np.ndarray:
    rec = np.empty(n, dtype=mwf.DISC_DTYPE)
    rec["source_id"] = rng.permutation(n * 8)[:n].astype(np.int64) + 1_000_000
    nc = int(0.4 * n)
    x, y = rng.uniform(-21.0, 21.0, n), rng.uniform(-21.0, 21.0, n)
    x[:nc], y[:nc] = rng.uniform(0.05, 0.20, nc), rng.uniform(0.05, 0.20, nc)
    p = rng.permutation(n)
    rec["x"], rec["y"] = x[p].astype(np.float32), y[p].astype(np.float32)
    rec["z"] = rng.normal(0.0, 0.08, n).astype(np.float32)
    rec["ra"], rec["dec"] = rng.uniform(0.0, 360.0, n), rng.uniform(-90.0, 90.0, n)
    rec["parallax"] = rng.uniform(0.1, 5.0, n)
    rec["parallax_error"] = rng.uniform(0.01, 0.1, n).astype(np.float32)
    rec["mag"] = rng.uniform(8.0, 20.0, n).astype(np.float32)
    rec["bp_rp"] = rng.uniform(-0.5, 3.5, n).astype(np.float32)
    rec["ruwe"] = rng.uniform(0.8, 1.3, n).astype(np.float32)
    rec["teff"] = rng.uniform(3500.0, 8000.0, n).astype(np.float32)
    return rec


def test_splitmix64() -> None:
    rng = np.random.default_rng(101)
    ids = np.concatenate(
        [np.array([0, 2**62], dtype=np.int64), rng.integers(-(2**62), 2**62, 998, dtype=np.int64)]
    )
    got = mws.splitmix64(ids)
    assert got.dtype == np.uint64
    expected = np.array([_ref_splitmix64(int(v)) for v in ids], dtype=np.uint64)
    np.testing.assert_array_equal(got, expected)
    seq = mws.splitmix64(np.arange(100_000, dtype=np.int64))
    assert abs(float(np.mean(seq < np.uint64(1 << 63))) - 0.5) < 0.01


def test_cell_index() -> None:
    xs = np.array([-20.0, 19.999, 20.0, -20.001, 0.0, 0.0, 0.0, -19.75])
    ys = np.array([-20.0, 19.999, 0.0, 0.0, 20.0, -20.001, 0.0, 19.75])
    cell, ok = mws.cell_index(xs, ys)
    assert list(ok) == [True, True, False, False, False, False, True, True]
    assert [int(cell[i]) for i in (0, 1, 6, 7)] == [0, 159 * 160 + 159, 80 * 160 + 80, 159 * 160 + 1]
    assert mws.cell_cap(100_000) == 6250 and mws.cell_cap(1) == 1


def test_assign_levels() -> None:
    lv = mws.assign_levels(np.arange(6250), 6250)
    assert [int(np.count_nonzero(lv <= j)) for j in range(6)] == [7, 25, 98, 391, 1563, 6250]
    assert np.all(np.diff(lv.astype(np.int64)) >= 0)
    lv3 = mws.assign_levels(np.arange(3), 3)
    assert len(lv3) == 3 and int(np.count_nonzero(lv3 <= 5)) == 3
    assert np.all(np.diff(lv3.astype(np.int64)) >= 0)
    assert mws.assign_levels(np.array([0]), 1).tolist() == [0]


def test_sampler_matches_bruteforce() -> None:
    rec = _synthetic(np.random.default_rng(202), 2500)
    k = mws.cell_cap(800.0)
    assert k == 50
    sampler = mws.DiscSampler(density_cap=800.0, compact_rows=1000)
    for batch in np.array_split(rec, 5):
        sampler.add(batch)
    sample, info = sampler.finalize()

    cells, ok = mws.cell_index(rec["x"], rec["y"])
    out_ids = set(rec["source_id"][~ok].tolist())
    assert info["n_out_of_grid"] == len(out_ids) > 0
    assert out_ids.isdisjoint(sample["source_id"].tolist())
    assert info["n_kept"] == len(sample)
    assert np.all(np.diff(sample["cell"].astype(np.int64)) >= 0)

    by_cell: dict[int, dict[int, int]] = {}
    ref_counts = np.zeros(mws.N_CELLS, dtype=np.int64)
    for c, sid, h in zip(cells[ok], rec["source_id"][ok], mws.splitmix64(rec["source_id"])[ok]):
        ci = int(c)
        ref_counts[ci] += 1
        by_cell.setdefault(ci, {})[int(sid)] = int(h)
    np.testing.assert_array_equal(info["counts"], ref_counts)
    assert any(ref_counts[c] > k for c in by_cell)

    ref_kept = {
        c: [s for s, _ in sorted(d.items(), key=lambda kv: (kv[1], kv[0]))[:k]]
        for c, d in by_cell.items()
    }
    assert len(sample) == sum(len(v) for v in ref_kept.values())
    for c, exp_ids in sorted(ref_kept.items()):
        sub = sample[sample["cell"] == c]
        assert sub["source_id"].tolist() == exp_ids
        n_cell, kept_cell = int(ref_counts[c]), len(exp_ids)
        np.testing.assert_allclose(sub["weight"], np.float32(n_cell / kept_cell))
        if n_cell <= k:
            np.testing.assert_array_equal(sub["weight"], 1.0)
        assert math.isclose(float(np.sum(sub["weight"], dtype=np.float64)), n_cell, rel_tol=1e-5)
        for j in range(mws.N_LEVELS):
            need = math.ceil(kept_cell / (4 ** (5 - j)))
            assert np.flatnonzero(sub["level"] <= j).tolist() == list(range(need))
    assert info["level_cumulative"] == [int(np.count_nonzero(sample["level"] <= j)) for j in range(6)]


def test_sampler_order_independent() -> None:
    rec = _synthetic(np.random.default_rng(303), 1500)
    results = []
    for seed, n_splits, compact_rows in [(1, 1, 5000), (7, 4, 400), (19, 9, 150)]:
        perm = np.random.default_rng(seed).permutation(len(rec))
        sampler = mws.DiscSampler(density_cap=800.0, compact_rows=compact_rows)
        for batch in np.array_split(rec[perm], n_splits):
            sampler.add(batch)
        results.append(sampler.finalize())
    s0, i0 = results[0]
    for s, info in results[1:]:
        assert np.array_equal(s, s0)
        np.testing.assert_array_equal(info["counts"], i0["counts"])


def test_sampler_duplicates_and_empty() -> None:
    rec = _synthetic(np.random.default_rng(404), 20)
    rec["x"][0], rec["y"][0] = 0.1, 0.1
    sampler = mws.DiscSampler(density_cap=800.0, compact_rows=10)
    sampler.add(rec[:10])
    sampler.add(np.concatenate([rec[:1], rec[10:]]))
    sample, info = sampler.finalize()
    assert info["n_dup_dropped"] >= 1
    assert int(np.count_nonzero(sample["source_id"] == rec["source_id"][0])) == 1

    empty, einfo = mws.DiscSampler().finalize()
    assert empty.dtype == mws.SAMPLE_DTYPE and len(empty) == 0
    assert einfo["n_in"] == 0 and einfo["n_kept"] == 0 and int(einfo["counts"].sum()) == 0
    assert einfo["level_cumulative"] == [0] * mws.N_LEVELS


def test_save_sample_roundtrip_and_symlink_safe(tmp_path) -> None:
    sampler = mws.DiscSampler(density_cap=800.0, compact_rows=150)
    sampler.add(_synthetic(np.random.default_rng(505), 300))
    sample, info = sampler.finalize()

    out = tmp_path / "sample.npz"
    mws.save_sample(out, sample, info)
    assert stat.S_IMODE(os.stat(out).st_mode) == 0o600
    with np.load(out, allow_pickle=False) as z:
        for name in mws.SAMPLE_DTYPE.names or ():
            np.testing.assert_array_equal(z[name], sample[name])
        assert z["cell_counts"].shape == (160, 160)
        np.testing.assert_array_equal(z["cell_counts"].ravel(), info["counts"])
        assert json.loads(str(z["meta"]))["format"] == "mw-disc-sample-v1"

    v1, v2, target = tmp_path / "v1.txt", tmp_path / "v2.txt", tmp_path / "target.bin"
    v1.write_bytes(b"keep-1")
    v2.write_bytes(b"keep-2")
    os.symlink(v1, target)
    os.symlink(v2, tmp_path / "target.bin.tmp")
    mwf.atomic_write(target, lambda fh: fh.write(b"fresh"), mode="wb")
    assert v1.read_bytes() == b"keep-1" and v2.read_bytes() == b"keep-2"
    assert not os.path.islink(target) and target.read_bytes() == b"fresh"


def test_parallel_run_matches_sequential(dr4_server, monkeypatch) -> None:
    base = dr4_server[0] + "/"
    parts, cols = [(2, 0), (2, 1), (2, 2)], [*mwf.BASE_COLUMNS, mwf.TEFF_COLUMN]
    seq_recs: list[np.ndarray] = []
    par_recs: list[np.ndarray] = []
    res_seq = mwf.run(
        base, parts, cols, workers=2, partition_workers=1,
        on_records=lambda r, _c: seq_recs.append(r.copy()),
    )
    res_par = mwf.run(
        base, parts, cols, workers=2, partition_workers=3,
        on_records=lambda r, _c: par_recs.append(r.copy()),
    )
    assert res_par["counts"] == res_seq["counts"]
    assert len(seq_recs) == 3 and len(par_recs) == 3
    for r1, r3 in zip(seq_recs, par_recs):
        for name in r1.dtype.names or ():
            np.testing.assert_array_equal(r1[name], r3[name])
    with pytest.raises(ValueError):
        mwf.run(base, parts, cols, partition_workers=0)
    monkeypatch.setattr(hats, "MAX_ATTEMPTS", 1)
    with pytest.raises(hats.HatsReadError):
        mwf.run(base, [*parts, (2, 99)], cols, workers=2, partition_workers=3)


def test_cli_end_to_end(dr4_server, tmp_path, capsys, monkeypatch) -> None:
    base = dr4_server[0] + "/"
    npz3, stats3, npz1 = tmp_path / "p3.npz", tmp_path / "p3.json", tmp_path / "p1.npz"
    assert mws.main([
        "--hats-base", base, "--full-run", "--partition-workers", "3",
        "--workers", "2", "--out-npz", str(npz3), "--stats-json", str(stats3),
    ]) == 0
    capsys.readouterr()
    assert mws.main([
        "--hats-base", base, "--full-run", "--partition-workers", "1",
        "--workers", "2", "--out-npz", str(npz1),
    ]) == 0
    capsys.readouterr()

    stats = json.loads(stats3.read_text())
    with np.load(npz3, allow_pickle=False) as z3, np.load(npz1, allow_pickle=False) as z1:
        assert set(z3.files) == set(z1.files)
        for key in z3.files:
            np.testing.assert_array_equal(z3[key], z1[key])
        assert stats["n_kept"] == len(z3["source_id"])
        assert stats["n_kept"] == int(np.minimum(z3["cell_counts"], stats["k_per_cell"]).sum())

    assert mws.main(["--hats-base", base, "--plan"]) == 0
    plan = json.loads(capsys.readouterr().out)
    assert plan["n_partitions_total"] == 3 and plan["n_partitions_selected"] == 3
    assert plan["est_rows"] > 0 and plan["est_bytes"] > 0

    assert mws.main([]) == 2
    assert "refusing" in capsys.readouterr().err

    assert mws.main([
        "--hats-base", base, "--max-partitions", "1", "--partition-stride", "2",
        "--partition-workers", "1", "--workers", "1",
    ]) == 0
    sub = json.loads(capsys.readouterr().out)
    ref0 = mwf.run(base, [(2, 0)], [*mwf.BASE_COLUMNS, mwf.TEFF_COLUMN], workers=1)
    assert sub["n_partitions"] == 1 and sub["counts"] == ref0["counts"]

    assert mws.main(["--hats-base", base, "--full-run", "--partition-workers", "0"]) == 2
    capsys.readouterr()
    monkeypatch.setattr(hats, "MAX_ATTEMPTS", 1)
    assert mws.main(["--hats-base", dr4_server[0] + "/nope/", "--full-run"]) == 1
    assert "error:" in capsys.readouterr().err


def test_duplicate_warning_and_flag(dr4_server, tmp_path, capsys) -> None:
    import shutil

    url, base_dir, _tables = dr4_server
    base = url + "/"
    clean_stats = tmp_path / "clean.json"
    assert mws.main(["--hats-base", base, "--full-run", "--partition-workers", "1",
                     "--workers", "1", "--stats-json", str(clean_stats)]) == 0
    captured = capsys.readouterr()
    assert "duplicate" not in captured.err
    clean = json.loads(clean_stats.read_text())
    assert clean["duplicates_detected"] is False and clean["n_dup_dropped"] == 0

    part_dir = base_dir / "dataset" / "Norder=2" / "Dir=0"
    shutil.copy(part_dir / "Npix=0.parquet", part_dir / "Npix=1.parquet")
    dup_stats = tmp_path / "dup.json"
    assert mws.main(["--hats-base", base, "--full-run", "--partition-workers", "2",
                     "--workers", "1", "--stats-json", str(dup_stats)]) == 0
    captured = capsys.readouterr()
    assert "warning:" in captured.err and "duplicate" in captured.err
    dup = json.loads(dup_stats.read_text())
    assert dup["duplicates_detected"] is True and dup["n_dup_dropped"] > 0
    assert json.loads(captured.out)["duplicates_detected"] is True

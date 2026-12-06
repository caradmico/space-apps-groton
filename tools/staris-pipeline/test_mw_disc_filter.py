from __future__ import annotations

import http.server
import json
import math
import os
import sys
import threading
from pathlib import Path

import numpy as np
import pyarrow as pa
import pyarrow.parquet as pq
import pytest

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

import hats  # noqa: E402
import mw_disc_filter as mw  # noqa: E402
from test_hats import RangeHandler  # noqa: E402

_NGP_RA, _NGP_DEC = 192.85948, 27.12825
_GC_RA, _GC_DEC = 266.40499, -28.93617


def _sin_b(ra: np.ndarray, dec: np.ndarray) -> np.ndarray:
    ra_r, dec_r = np.deg2rad(ra), np.deg2rad(dec)
    ra_g, dec_g = math.radians(_NGP_RA), math.radians(_NGP_DEC)
    return np.sin(dec_r) * math.sin(dec_g) + np.cos(dec_r) * math.cos(dec_g) * np.cos(ra_r - ra_g)


def _make_partition_table(rng: np.random.Generator, part_idx: int, n: int = 400) -> pa.Table:
    source_id = np.arange(part_idx * 10_000 + 1, part_idx * 10_000 + 1 + n, dtype=np.int64)
    source_id[10] = source_id[0]
    ra, dec = rng.uniform(0.0, 360.0, size=n), rng.uniform(-90.0, 90.0, size=n)
    plx = rng.uniform(0.05, 10.0, size=n)
    plx = np.where(np.abs(np.abs(_sin_b(ra, dec) / plx) - mw.Z_MAX_KPC) < 0.02, plx * 1.05, plx)
    snr = rng.uniform(2.0, 30.0, size=n)
    snr = np.where(np.abs(snr - mw.POE_MIN) < 0.02, snr + 0.05, snr)
    plx_err = (plx / snr).astype(np.float32)
    ruwe = rng.uniform(0.8, 1.8, size=n).astype(np.float32)
    ruwe = np.where(np.abs(ruwe - mw.RUWE_MAX) < 0.02, ruwe + np.float32(0.05), ruwe).astype(np.float32)
    mag = rng.uniform(10.0, 20.0, size=n).astype(np.float32)
    bp_rp = rng.uniform(-0.5, 4.0, size=n).astype(np.float32)
    teff = rng.uniform(3500.0, 9000.0, size=n).astype(np.float32)
    plx[[3, 17, 42]], bp_rp[[5, 19, 55]] = np.nan, np.nan

    return pa.table({
        "source_id": pa.array(source_id, type=pa.int64()),
        "ra": pa.array(ra, type=pa.float64()),
        "dec": pa.array(dec, type=pa.float64()),
        "parallax": pa.array(plx, type=pa.float64()),
        "parallax_error": pa.array(plx_err, type=pa.float32()),
        "phot_g_mean_mag": pa.array(mag, type=pa.float32()),
        "bp_rp": pa.array(bp_rp, type=pa.float32()),
        "ruwe": pa.array(ruwe, type=pa.float32()),
        "teff": pa.array(teff, type=pa.float32()),
        "tentative_parallax_bias": pa.array(rng.normal(0.0, 0.02, size=n), type=pa.float64()),
        "padding": pa.array([rng.bytes(3000) for _ in range(n)], type=pa.binary()),
    })


@pytest.fixture
def dr4_server(tmp_path: Path):
    rng = np.random.default_rng(7)
    base_dir = tmp_path / "dr4"
    part_dir = base_dir / "dataset" / "Norder=2" / "Dir=0"
    part_dir.mkdir(parents=True)
    tables = [_make_partition_table(rng, npix) for npix in range(3)]
    for npix, tbl in enumerate(tables):
        pq.write_table(tbl, part_dir / f"Npix={npix}.parquet", row_group_size=400)
    (base_dir / "partition_info.csv").write_text(
        "Norder,Npix\n" + "".join(f"2,{i}\n" for i in range(3)), encoding="utf-8"
    )
    server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), RangeHandler)
    server.root, server.daemon_threads = str(base_dir), True
    threading.Thread(target=server.serve_forever, daemon=True).start()
    try:
        yield f"http://127.0.0.1:{server.server_address[1]}", base_dir, tables
    finally:
        server.shutdown()
        server.server_close()


def test_galactic_matrix_properties() -> None:
    m = mw._ICRS_TO_GAL
    assert np.allclose(m @ m.T, np.eye(3), atol=1e-12) and np.isclose(np.linalg.det(m), 1.0, atol=1e-12)
    d = np.array([8.2])
    gx, gy, gz = mw.icrs_to_galactic_xyz(np.array([_GC_RA]), np.array([_GC_DEC]), d)
    assert abs(gx[0] - d[0]) < 0.002 * d[0] and abs(gy[0]) < 0.002 * d[0] and abs(gz[0]) < 0.002 * d[0]
    nx, ny, nz = mw.icrs_to_galactic_xyz(np.array([_NGP_RA]), np.array([_NGP_DEC]), d)
    assert abs(nz[0] - d[0]) < 1e-6 * d[0] and abs(nx[0]) < 1e-6 * d[0] and abs(ny[0]) < 1e-6 * d[0]


def test_filter_stages_boundaries() -> None:
    cols = {
        "source_id": np.array([1, 1, 2, 3, 4, 5, 6, 7, 8, 9, 10, 11], dtype=np.int64),
        "ra": np.array([_NGP_RA] * 10 + [_GC_RA, _GC_RA], dtype=np.float64),
        "dec": np.array([_NGP_DEC] * 10 + [_GC_DEC, _GC_DEC], dtype=np.float64),
        "parallax": np.array([4.0, 4.0, np.nan, -1.0, 2.0, 5.0, 2.0, 2.0, 1.0 / 1.5, 2.0, 1.0 / 1.5, 0.2]),
        "parallax_error": np.array([0.2, 0.2, 0.1, 0.1, 0.0, 1.0, 0.2, 0.2, 0.05, 0.1, 0.05, 0.01]),
        "phot_g_mean_mag": np.full(12, 15.0),
        "bp_rp": np.full(12, 1.0),
        "ruwe": np.array([1.0, 1.0, 1.0, 1.0, 1.0, 1.0, 1.4, np.nan, 1.0, 1.1, 1.0, 1.0]),
    }
    records, counts = mw.filter_disc(cols)
    assert counts == {
        "rows_in": 12, "after_dedup": 11, "after_parallax": 8,
        "after_poe": 7, "after_ruwe": 5, "kept": 4, "r_hist": [2, 1, 0, 1, 0, 0, 0],
    }
    assert list(records["source_id"]) == [1, 9, 10, 11]


def test_filter_empty_and_merge() -> None:
    empty_cols = {c: np.empty(0, dtype=np.int64 if c == "source_id" else np.float64) for c in mw.BASE_COLUMNS}
    records, counts = mw.filter_disc(empty_cols)
    assert records.dtype == mw.DISC_DTYPE and records.size == 0
    assert counts == {
        "rows_in": 0, "after_dedup": 0, "after_parallax": 0,
        "after_poe": 0, "after_ruwe": 0, "kept": 0, "r_hist": [0] * len(mw.R_EDGES_KPC),
    }
    c1 = {**counts, "rows_in": 10, "kept": 3, "r_hist": [1, 2, 0, 0, 0, 0, 0]}
    c2 = {**counts, "rows_in": 5, "kept": 2, "r_hist": [0, 1, 1, 0, 0, 0, 0]}
    assert mw.merge_counts(None, c1) == c1
    merged = mw.merge_counts(c1, c2)
    assert merged["rows_in"] == 15 and merged["kept"] == 5 and merged["r_hist"] == [1, 3, 1, 0, 0, 0, 0]


def test_teff_handling() -> None:
    base = {
        "source_id": np.array([101, 102], dtype=np.int64),
        "ra": np.array([_GC_RA, _GC_RA]), "dec": np.array([_GC_DEC, _GC_DEC]),
        "parallax": np.array([2.0, 1.0]), "parallax_error": np.array([0.1, 0.05]),
        "phot_g_mean_mag": np.array([12.0, 13.0]), "bp_rp": np.array([0.8, 1.2]),
        "ruwe": np.array([1.0, 1.1]),
    }
    rec_with, _ = mw.filter_disc({**base, "teff": np.array([5778.0, 4500.0])})
    assert np.allclose(rec_with["teff"], np.array([5778.0, 4500.0], dtype=np.float32))
    assert np.all(np.isnan(mw.filter_disc(base)[0]["teff"]))


def test_read_columns_prunes_and_validates(dr4_server) -> None:
    url, base_dir, tables = dr4_server
    p0_url = hats.partition_url(2, 0, url + "/")
    p0_size = (base_dir / "dataset" / "Norder=2" / "Dir=0" / "Npix=0.parquet").stat().st_size

    cols, stats = mw.read_columns(p0_url, mw.BASE_COLUMNS)
    assert stats["bytes"] < 0.5 * p0_size
    assert stats["rows"] == len(tables[0]) and set(cols.keys()) == set(mw.BASE_COLUMNS)

    with pytest.raises(mw.MissingColumnError, match="no_such_column"):
        mw.read_columns(p0_url, [*mw.BASE_COLUMNS, "no_such_column"])

    null_tbl = pa.table({
        "source_id": pa.array([10, None, 20, 30], type=pa.int64()),
        "ra": pa.array([1.0, 2.0, 3.0, 4.0], type=pa.float64()),
        "dec": pa.array([0.0] * 4, type=pa.float64()), "parallax": pa.array([2.0] * 4, type=pa.float64()),
        "parallax_error": pa.array([0.1] * 4, type=pa.float32()), "phot_g_mean_mag": pa.array([14.0] * 4, type=pa.float32()),
        "bp_rp": pa.array([1.0] * 4, type=pa.float32()), "ruwe": pa.array([1.0] * 4, type=pa.float32()),
    })
    pq.write_table(null_tbl, base_dir / "null_id.parquet")
    null_cols, null_stats = mw.read_columns(f"{url}/null_id.parquet", mw.BASE_COLUMNS)
    assert null_stats["rows"] == 3 and list(null_cols["source_id"]) == [10, 20, 30]


def test_process_partition_matches_reference(dr4_server) -> None:
    url, _, tables = dr4_server
    records, counts, _ = mw.process_partition(hats.partition_url(2, 0, url + "/"), mw.BASE_COLUMNS)

    tbl = tables[0]
    def _col(name: str, dt=np.float64) -> np.ndarray:
        return tbl[name].to_numpy(zero_copy_only=False).astype(dt)

    _, first_idx = np.unique(_col("source_id", np.int64), return_index=True)
    idx = np.sort(first_idx)
    ra, dec = _col("ra")[idx], _col("dec")[idx]
    plx, plx_err, ruwe = _col("parallax")[idx], _col("parallax_error")[idx], _col("ruwe")[idx]
    valid_plx = np.isfinite(plx) & (plx > 0.0) & np.isfinite(plx_err) & (plx_err > 0.0)
    poe = np.where(valid_plx, plx / plx_err, np.nan)
    z = np.where(valid_plx, (1.0 / plx) * _sin_b(ra, dec), np.nan)

    assert np.all(np.abs(poe[valid_plx] - mw.POE_MIN) > 1e-4)
    assert np.all(np.abs(ruwe[np.isfinite(ruwe)] - mw.RUWE_MAX) > 1e-4)
    assert np.all(np.abs(np.abs(z[valid_plx]) - mw.Z_MAX_KPC) > 1e-4)

    ref_kept = valid_plx & (poe > mw.POE_MIN) & np.isfinite(ruwe) & (ruwe < mw.RUWE_MAX) & (np.abs(z) < mw.Z_MAX_KPC)
    assert counts["kept"] == int(ref_kept.sum()) == len(records) == sum(counts["r_hist"])


def _write_info(d: Path, rows: str) -> None:
    d.mkdir()
    (d / "partition_info.csv").write_text("Norder,Npix\n" + rows, encoding="utf-8")


def test_run_and_cli(dr4_server, tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    url, base_dir, _ = dr4_server
    base = url + "/"
    per_part = [mw.process_partition(hats.partition_url(2, i, base), mw.BASE_COLUMNS)[1] for i in range(3)]
    exp_all = mw.merge_counts(mw.merge_counts(per_part[0], per_part[1]), per_part[2])
    exp_two = mw.merge_counts(per_part[0], per_part[1])
    exp_stride = mw.merge_counts(per_part[0], per_part[2])

    assert mw.run(base, [(2, 0), (2, 1), (2, 2)], mw.BASE_COLUMNS)["counts"] == exp_all

    stats_path = tmp_path / "stats.json"
    assert mw.main(["--hats-base", base, "--max-partitions", "2", "--stats-json", str(stats_path)]) == 0
    cli_json = json.loads(capsys.readouterr().out)
    assert cli_json == json.loads(stats_path.read_text(encoding="utf-8")) and cli_json["counts"] == exp_two

    assert mw.main(["--hats-base", base, "--partition-stride", "2", "--max-partitions", "10"]) == 0
    stride_json = json.loads(capsys.readouterr().out)
    assert stride_json["n_partitions"] == 2 and stride_json["counts"] == exp_stride

    _write_info(base_dir / "plan_only", "2,0\n2,1\n2,2\n")
    assert mw.main(["--hats-base", f"{url}/plan_only/", "--plan"]) == 0
    plan_out = capsys.readouterr().out
    assert json.loads(plan_out)["n_partitions"] == 3 and "estimate" in plan_out.lower()

    assert mw.main(["--hats-base", base]) == 2
    assert "refusing" in capsys.readouterr().err.lower()

    assert mw.main(["--hats-base", base, "--full-run"]) == 0
    full_out, full_err = capsys.readouterr()
    assert json.loads(full_out)["counts"] == exp_all and "warning:" in full_err.lower()

    _write_info(base_dir / "missing_part", "2,99\n")
    assert mw.main(["--hats-base", f"{url}/missing_part/", "--max-partitions", "1"]) == 1
    assert "error:" in capsys.readouterr().err.lower()


def test_defaults_and_columns() -> None:
    assert mw.DR4_HATS_BASE == "https://data.lsdb.io/hats/gaia_dr4/gaia/"
    assert "tentative_parallax_bias" not in mw.BASE_COLUMNS and "parallax_over_error" not in mw.BASE_COLUMNS
    assert "ruwe" in mw.BASE_COLUMNS and mw._build_parser().parse_args([]).hats_base == mw.DR4_HATS_BASE

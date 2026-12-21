"""Offline unit tests for tools/staris-pipeline/mw_mask.py (Layer 1/2 PR-3)."""

from __future__ import annotations

import json
from pathlib import Path

import numpy as np
import pytest

import mw_disc_sample as mws
import mw_mask


def _empty_counts() -> np.ndarray:
    return np.zeros((mws.N_SIDE, mws.N_SIDE), dtype=np.int64)


def _xy_to_idx(x_kpc: float, y_kpc: float) -> tuple[int, int]:
    ix = int(np.floor((x_kpc + mws.GRID_HALF_KPC) / mws.CELL_KPC))
    iy = int(np.floor((y_kpc + mws.GRID_HALF_KPC) / mws.CELL_KPC))
    return iy, ix


def _write_sample_npz(path: Path, cell_counts: np.ndarray) -> Path:
    np.savez(path, cell_counts=cell_counts)
    return path


def test_a1_sky_direction_invariance() -> None:
    """A1: Near covered patch and far uncovered point on same sky ray (l=0)."""
    counts = _empty_counts()
    # Populate a 2 kpc x 2 kpc patch centered on (x=1.0, y=0.0) with 2x sigma_hi.
    stars_per_cell = int(2.0 * mw_mask.DEFAULT_SIGMA_HI * (mws.CELL_KPC ** 2))
    iy0, ix0 = _xy_to_idx(0.0, -1.0)
    iy1, ix1 = _xy_to_idx(2.0, 1.0)
    counts[iy0:iy1, ix0:ix1] = stars_per_cell

    res = mw_mask.compute_mask(counts)
    near_c = mw_mask.sample_mask_xy(res["c"], 1.0, 0.0)
    far_c = mw_mask.sample_mask_xy(res["c"], 10.0, 0.0)
    oob_c = mw_mask.sample_mask_xy(res["c"], 25.0, 0.0)

    assert float(near_c) >= 0.5
    assert float(far_c) == 0.0
    assert float(oob_c) == 0.0

    vec = mw_mask.sample_mask_xy(res["c"], np.array([1.0, 10.0, -25.0]), np.array([0.0, 0.0, 0.0]))
    assert vec.shape == (3,)
    assert vec.dtype == np.float64
    assert vec[0] >= 0.5
    assert vec[1] == 0.0
    assert vec[2] == 0.0


def test_a2_determinism(tmp_path: Path) -> None:
    """A2: Repeated build_mask runs produce byte-identical outputs and hashes."""
    counts = _empty_counts()
    counts[70:90, 72:96] = 2_000
    counts[75:85, 78:88] = 5_000
    sample_npz = _write_sample_npz(tmp_path / "sample.npz", counts)

    out_a = tmp_path / "run_a"
    out_b = tmp_path / "run_b"
    meta_a = mw_mask.build_mask(sample_npz, out_a)
    meta_b = mw_mask.build_mask(sample_npz, out_b)

    assert meta_a == meta_b
    for name in ("mw_mask.png", "mw_mask.raw", "mw_mask.meta.json"):
        assert (out_a / name).read_bytes() == (out_b / name).read_bytes()

    assert meta_a["png_sha256"] == meta_b["png_sha256"]
    assert meta_a["raw_sha256"] == meta_b["raw_sha256"]
    assert meta_a["cell_counts_sha256"] == meta_b["cell_counts_sha256"]


def test_a3_uniform_patch_and_zero_regions() -> None:
    """A3: Covered patch >= sigma_hi maps to raw_c=1 / interior c>=0.5; zero region stays 0."""
    counts = _empty_counts()
    stars_per_cell = int(np.ceil(mw_mask.DEFAULT_SIGMA_HI * (mws.CELL_KPC ** 2)))
    counts[60:100, 60:100] = stars_per_cell

    res = mw_mask.compute_mask(counts)
    assert np.all(res["raw_c"][60:100, 60:100] == 1.0)
    assert np.all(res["raw_c"][:60, :] == 0.0)
    assert np.all(res["c"][70:90, 70:90] >= 0.5)
    assert np.all(res["c"][:20, :20] == 0.0)
    assert res["covered_cells"] > 0
    assert res["covered_area_kpc2"] == pytest.approx(res["covered_cells"] * (mws.CELL_KPC ** 2))
    assert res["total_reliable_stars"] == int(np.sum(counts))


def test_a4_monotone_smoothstep_and_soft_ramp() -> None:
    """A4: Monotone smoothstep and bounded neighbor step across sharp density cliff."""
    sigmas = np.linspace(0.0, 3.0 * mw_mask.DEFAULT_SIGMA_HI, 1_000)
    vals = mw_mask.smoothstep(sigmas)
    assert np.all(np.diff(vals) >= 0.0)
    assert vals[0] == 0.0
    assert vals[-1] == 1.0

    # Step-function jump from 0 to 10 * sigma_hi across x = 0.
    counts = _empty_counts()
    cliff_stars = int(10.0 * mw_mask.DEFAULT_SIGMA_HI * (mws.CELL_KPC ** 2))
    counts[:, mws.N_SIDE // 2 :] = cliff_stars

    res = mw_mask.compute_mask(counts, blur_kpc=0.5)
    assert res["max_neighbor_step"] < 0.35
    assert res["max_neighbor_step"] > 0.0


def test_png_roundtrip_and_crc_failure() -> None:
    """Pure-stdlib PNG encoder/decoder roundtrips uint8 arrays and rejects corruption."""
    yy, xx = np.indices((32, 48), dtype=np.int64)
    img = ((yy * 7 + xx * 3) % 256).astype(np.uint8)

    png_bytes = mw_mask.encode_r8_png(img)
    decoded = mw_mask.decode_r8_png(png_bytes)
    assert decoded.dtype == np.uint8
    assert np.array_equal(decoded, img)

    # Corrupt a byte inside the IDAT payload -> CRC mismatch.
    corrupted = bytearray(png_bytes)
    corrupted[-20] ^= 0xFF
    with pytest.raises(ValueError, match="CRC"):
        mw_mask.decode_r8_png(bytes(corrupted))

    # Corrupt signature.
    bad_sig = b"\x00" + png_bytes[1:]
    with pytest.raises(ValueError, match="signature"):
        mw_mask.decode_r8_png(bad_sig)


def test_validation_errors(tmp_path: Path) -> None:
    """Reject negative counts, inverted thresholds, negative blur, bad shape, and symlinks."""
    bad_counts = _empty_counts()
    bad_counts[0, 0] = -1
    with pytest.raises(ValueError, match="non-negative"):
        mw_mask.density_per_kpc2(bad_counts)

    with pytest.raises(ValueError, match="sigma_lo < sigma_hi"):
        mw_mask.smoothstep(np.array([10_000.0]), sigma_lo=20_000.0, sigma_hi=20_000.0)

    with pytest.raises(ValueError, match="sigma_lo < sigma_hi"):
        mw_mask.smoothstep(np.array([10_000.0]), sigma_lo=25_000.0, sigma_hi=20_000.0)

    with pytest.raises(ValueError, match="sigma_cells"):
        mw_mask.gaussian_blur_2d(np.zeros((8, 8)), -1.0)

    with pytest.raises(ValueError, match="blur_kpc"):
        mw_mask.compute_mask(_empty_counts(), blur_kpc=-0.25)

    wrong_shape_npz = _write_sample_npz(tmp_path / "wrong.npz", np.zeros((10, 10), dtype=np.int64))
    with pytest.raises(ValueError, match="shape"):
        mw_mask.build_mask(wrong_shape_npz, tmp_path / "out_wrong")

    good_npz = _write_sample_npz(tmp_path / "good.npz", _empty_counts())

    real_dir = tmp_path / "real_dir"
    real_dir.mkdir()
    link_dir = tmp_path / "link_dir"
    link_dir.symlink_to(real_dir, target_is_directory=True)
    with pytest.raises(ValueError, match="symlink"):
        mw_mask.build_mask(good_npz, link_dir)

    out_with_link = tmp_path / "out_with_link"
    out_with_link.mkdir()
    decoy = tmp_path / "decoy.png"
    decoy.write_bytes(b"decoy")
    (out_with_link / "mw_mask.png").symlink_to(decoy)
    with pytest.raises(ValueError, match="symlink"):
        mw_mask.build_mask(good_npz, out_with_link)


def test_cli_smoke(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    """CLI writes expected artifacts and prints valid deterministic JSON metadata."""
    counts = _empty_counts()
    counts[76:84, 76:84] = 3_000
    sample_npz = _write_sample_npz(tmp_path / "cli_sample.npz", counts)
    out_dir = tmp_path / "cli_out"

    rc = mw_mask.main(
        [
            "--sample-npz",
            str(sample_npz),
            "--out-dir",
            str(out_dir),
            "--gaia-release",
            "DR4",
        ]
    )
    assert rc == 0

    stdout = capsys.readouterr().out.strip()
    meta = json.loads(stdout)
    assert meta["format"] == "mw-mask-v1"
    assert meta["frame"] == "heliocentric_galactic_xy"
    assert meta["r0_independent"] is True
    assert meta["n_side"] == mws.N_SIDE
    assert meta["total_reliable_stars"] == int(np.sum(counts))

    png_bytes = (out_dir / "mw_mask.png").read_bytes()
    raw_bytes = (out_dir / "mw_mask.raw").read_bytes()
    decoded = mw_mask.decode_r8_png(png_bytes)
    assert decoded.shape == (mws.N_SIDE, mws.N_SIDE)
    assert decoded.tobytes() == raw_bytes
    assert json.loads((out_dir / "mw_mask.meta.json").read_text()) == meta

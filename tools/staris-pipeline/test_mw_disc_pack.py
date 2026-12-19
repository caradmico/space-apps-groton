"""Tests for mw_disc_pack (Layer 1 PR-2b)."""

import hashlib
import json
from pathlib import Path

import numpy as np
import pytest

import mw_disc_pack as mwp
import mw_disc_sample as mws
import tap


def make_npz(path: Path, n: int = 3000, seed: int = 7, nan_mag: int = 0) -> np.ndarray:
    rng = np.random.default_rng(seed)
    sample = np.zeros(n, dtype=mws.SAMPLE_DTYPE)
    sample["source_id"] = np.arange(1, n + 1, dtype=np.int64) * 7
    sample["ra"] = rng.uniform(0.0, 360.0, size=n)
    sample["ra"][:3] = [0.0, 359.99999, 180.0]
    sample["dec"] = rng.uniform(-80.0, 80.0, size=n)
    sample["parallax"] = rng.uniform(0.3, 6.0, size=n)
    sample["mag"] = rng.uniform(5.0, 19.0, size=n).astype(np.float32)
    sample["bp_rp"] = rng.uniform(-0.3, 3.0, size=n).astype(np.float32)
    sample["bp_rp"][::11] = np.nan
    sample["teff"] = np.full(n, 5000.0, dtype=np.float32)
    sample["x"] = rng.uniform(-7.9, 11.9, size=n).astype(np.float32)
    sample["y"] = rng.uniform(-7.9, 11.9, size=n).astype(np.float32)
    sample["z"] = np.zeros(n, dtype=np.float32)
    sample["cell"] = mws.cell_index(sample["x"], sample["y"])[0].astype(np.uint16)
    sample["level"] = ((sample["source_id"] // 7) % 6).astype(np.uint8)
    sample["weight"] = np.ones(n, dtype=np.float32)
    if nan_mag > 0:
        sample["mag"][3:3 + nan_mag] = np.nan
    kept = np.bincount(sample["cell"], minlength=mws.N_CELLS)
    counts = kept * 3
    lvl_counts = [int(np.sum(sample["level"] <= lv)) for lv in range(6)]
    info = {
        "counts": counts,
        "kept": kept,
        "n_in": int(counts.sum()),
        "n_out_of_grid": 0,
        "n_dup_dropped": 0,
        "n_kept": n,
        "k_per_cell": 6250,
        "density_cap": 100000.0,
        "level_cumulative": lvl_counts,
    }
    mws.save_sample(path, sample, info)
    return sample


def test_round_trip_and_verify(tmp_path: Path) -> None:
    npz = tmp_path / "sample.npz"
    make_npz(npz, n=2400)
    loaded = mwp.load_sample(npz)
    out = tmp_path / "out"
    index = mwp.build_packs(loaded, out, build_id="test-rt")
    ver = mwp.verify_pack_dir(out, loaded)
    assert ver["ok"] is True
    assert index["totals"]["n_stars"] == 2400
    assert sum(lv["n_stars"] for lv in index["levels"]) == 2400
    cum = [lv["cumulative_stars"] for lv in index["levels"]]
    assert cum == sorted(cum) and cum[-1] == 2400
    for t in index["tiles"]:
        raw = (out / t["file"]).read_bytes()
        assert len(raw) == t["bytes"]
        assert hashlib.sha256(raw).hexdigest() == t["sha256"]
    assert np.sum(index["tile_grid"]["reliable"]) == index["totals"]["n_reliable"]
    assert np.sum(index["tile_grid"]["kept"]) == 2400
    cells_raw = (out / mwp.CELLS_NAME).read_bytes()
    assert len(cells_raw) == 204800
    counts_u32 = np.frombuffer(cells_raw, dtype="<u4", count=mws.N_CELLS)
    np.testing.assert_array_equal(counts_u32, loaded["cell_counts"].ravel())


def test_weights_from_cells_bin(tmp_path: Path) -> None:
    npz = tmp_path / "sample.npz"
    make_npz(npz, n=1200)
    loaded = mwp.load_sample(npz)
    out = tmp_path / "out"
    mwp.build_packs(loaded, out)
    arr = np.frombuffer((out / mwp.CELLS_NAME).read_bytes(), dtype="<u4")
    counts, kept = arr[:mws.N_CELLS], arr[mws.N_CELLS:]
    occ = kept > 0
    assert np.any(occ)
    np.testing.assert_allclose(counts[occ] / kept[occ], 3.0)


def test_flags_colour_and_wrap(tmp_path: Path) -> None:
    npz = tmp_path / "sample.npz"
    sample = make_npz(npz, n=900)
    loaded = mwp.load_sample(npz)
    out = tmp_path / "out"
    mwp.build_packs(loaded, out)
    for row_idx in range(3):
        row = sample[row_idx]
        cell = int(row["cell"])
        iy, ix = divmod(cell, 160)
        ty, tx = iy // 16, ix // 16
        ly, lx = iy % 16, ix % 16
        local_id = ly * 16 + lx
        lv = int(row["level"])
        pack_path = out / f"L{lv}_y{ty:02d}_x{tx:02d}.g1b"
        pack = mwp.g1b.read_pack_bytes(pack_path.read_bytes())
        rec = mwp.q8.decode_q10(pack["payload"])
        c_all = sample["cell"].astype(np.int64)
        mask = (sample["level"] == lv) & ((c_all // 160) // 16 == ty) & ((c_all % 160) // 16 == tx)
        sub = sample[mask]
        sub_local = ((sub["cell"] // 160) % 16) * 16 + ((sub["cell"] % 160) % 16)
        order = np.lexsort((sub["source_id"], sub_local))
        pos = int(np.where(sub[order]["source_id"] == row["source_id"])[0][0])
        flags = int(rec["flags"][pos])
        assert (flags & 0x03) == tap.colour_class(float(row["bp_rp"]))
        assert (flags & 0x04) == 0x04 and (flags & 0xF8) == 0
        entry = [c for c in pack["cells"] if c[0] == local_id]
        assert len(entry) == 1 and entry[0][1] <= pos < entry[0][1] + entry[0][2]
        ra_diff = abs(((float(rec["ra"][pos]) - float(row["ra"]) + 180.0) % 360.0) - 180.0)
        assert ra_diff < 1e-3


def test_deterministic_output(tmp_path: Path) -> None:
    npz = tmp_path / "sample.npz"
    make_npz(npz, n=1000)
    loaded = mwp.load_sample(npz)
    out1, out2 = tmp_path / "o1", tmp_path / "o2"
    mwp.build_packs(loaded, out1, build_id="same")
    mwp.build_packs(loaded, out2, build_id="same")
    files1 = sorted(p.name for p in out1.iterdir())
    files2 = sorted(p.name for p in out2.iterdir())
    assert files1 == files2 and len(files1) > 2
    for name in files1:
        assert (out1 / name).read_bytes() == (out2 / name).read_bytes()


def test_refuses_repo_and_non_empty(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    repo_root = Path(mwp.__file__).resolve().parents[2]
    inside = repo_root / "zz_not_created"
    assert mwp._refuse_out_dir(inside) is not None
    assert not inside.exists()
    non_empty = tmp_path / "non_empty"
    non_empty.mkdir()
    (non_empty / "x.txt").write_text("hi", encoding="utf-8")
    assert mwp._refuse_out_dir(non_empty) is not None
    assert mwp._refuse_out_dir(tmp_path / "fresh") is None
    npz = tmp_path / "s.npz"
    make_npz(npz, n=60)
    rc = mwp.main(["--in-npz", str(npz), "--out-dir", str(inside)])
    assert rc == 2
    assert "error:" in capsys.readouterr().err
    assert not inside.exists()


def test_load_sample_rejects_bad_format(tmp_path: Path) -> None:
    good = tmp_path / "good.npz"
    bad = tmp_path / "bad.npz"
    make_npz(good, n=60)
    with np.load(good, allow_pickle=False) as z:
        arrays = {k: z[k] for k in z.files}
    arrays["meta"] = np.array(json.dumps({"format": "other"}))
    np.savez(bad, **arrays)
    with pytest.raises(mwp.PackError):
        mwp.load_sample(bad)


def test_nonfinite_dropped_and_cli_warning(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    npz = tmp_path / "nan.npz"
    make_npz(npz, n=300, nan_mag=5)
    out = tmp_path / "out"
    rc = mwp.main(["--in-npz", str(npz), "--out-dir", str(out), "--build-id", "nan-test"])
    captured = capsys.readouterr()
    assert rc == 0
    assert "warning" in captured.err and "non-finite" in captured.err
    summary = json.loads(captured.out.strip())
    assert summary["n_stars"] == 295
    index = json.loads((out / mwp.INDEX_NAME).read_text(encoding="utf-8"))
    assert index["n_dropped_nonfinite"] == 5


def test_max_pack_bytes_enforced(tmp_path: Path) -> None:
    npz = tmp_path / "sample.npz"
    make_npz(npz, n=600)
    loaded = mwp.load_sample(npz)
    with pytest.raises(mwp.PackError):
        mwp.build_packs(loaded, tmp_path / "out", max_pack_bytes=100)


def test_verify_detects_corruption(tmp_path: Path) -> None:
    npz = tmp_path / "sample.npz"
    make_npz(npz, n=600)
    loaded = mwp.load_sample(npz)
    out = tmp_path / "out"
    index = mwp.build_packs(loaded, out)
    pack_file = out / index["tiles"][0]["file"]
    orig = bytearray(pack_file.read_bytes())
    orig[-1] ^= 0xFF
    pack_file.write_bytes(bytes(orig))
    with pytest.raises(mwp.PackError, match="sha256"):
        mwp.verify_pack_dir(out)
    orig[-1] ^= 0xFF
    pack_file.write_bytes(bytes(orig))
    cells_file = out / mwp.CELLS_NAME
    cbytes = bytearray(cells_file.read_bytes())
    cbytes[0] ^= 0xFF
    cells_file.write_bytes(bytes(cbytes))
    with pytest.raises(mwp.PackError, match="sha256"):
        mwp.verify_pack_dir(out)


def test_cli_end_to_end(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    npz = tmp_path / "sample.npz"
    make_npz(npz, n=480)
    out = tmp_path / "cli"
    rc = mwp.main(["--in-npz", str(npz), "--out-dir", str(out), "--build-id", "t"])
    assert rc == 0
    payload = json.loads(capsys.readouterr().out.strip())
    assert payload["verify"]["ok"] is True
    assert len(payload["levels"]) == 6
    rc2 = mwp.main(["--in-npz", str(npz), "--out-dir", str(out), "--build-id", "t"])
    assert rc2 == 2
    assert "error:" in capsys.readouterr().err


def test_build_packs_refuses_repo_and_non_empty(tmp_path: Path) -> None:
    npz = tmp_path / "sample.npz"
    make_npz(npz, n=120)
    loaded = mwp.load_sample(npz)

    repo_root = Path(mwp.__file__).resolve().parents[2]
    inside = repo_root / "zz_lib_not_created"
    with pytest.raises(mwp.PackError, match="repository root"):
        mwp.build_packs(loaded, inside)
    assert not inside.exists()

    non_empty = tmp_path / "non_empty"
    non_empty.mkdir()
    (non_empty / "existing.txt").write_text("x", encoding="utf-8")
    with pytest.raises(mwp.PackError, match="not empty"):
        mwp.build_packs(loaded, non_empty)


@pytest.mark.parametrize(
    "bad_name",
    [
        "../escape.g1b",
        "..",
        "/etc/passwd",
        "sub/pack.g1b",
        "sub\\pack.g1b",
    ],
)
def test_verify_rejects_unsafe_index_filenames(tmp_path: Path, bad_name: str) -> None:
    npz = tmp_path / "sample.npz"
    make_npz(npz, n=300)
    loaded = mwp.load_sample(npz)
    out = tmp_path / "out"
    index = mwp.build_packs(loaded, out)
    index_path = out / mwp.INDEX_NAME

    bad_tile_index = json.loads(json.dumps(index))
    bad_tile_index["tiles"][0]["file"] = bad_name
    index_path.write_text(json.dumps(bad_tile_index), encoding="utf-8")
    with pytest.raises(mwp.PackError, match="unsafe pack filename"):
        mwp.verify_pack_dir(out)

    bad_cells_index = json.loads(json.dumps(index))
    bad_cells_index["cells"]["file"] = bad_name
    index_path.write_text(json.dumps(bad_cells_index), encoding="utf-8")
    with pytest.raises(mwp.PackError, match="unsafe cells filename"):
        mwp.verify_pack_dir(out)


def test_verify_rejects_absolute_path_to_existing_file(tmp_path: Path) -> None:
    npz = tmp_path / "sample.npz"
    make_npz(npz, n=300)
    loaded = mwp.load_sample(npz)
    out = tmp_path / "out"
    index = mwp.build_packs(loaded, out)
    pack_path = out / index["tiles"][0]["file"]
    outside_copy = tmp_path / "outside.g1b"
    outside_copy.write_bytes(pack_path.read_bytes())

    bad_index = json.loads(json.dumps(index))
    bad_index["tiles"][0]["file"] = str(outside_copy.resolve())
    (out / mwp.INDEX_NAME).write_text(json.dumps(bad_index), encoding="utf-8")
    with pytest.raises(mwp.PackError, match="unsafe pack filename"):
        mwp.verify_pack_dir(out)


def test_verify_rejects_symlinks(tmp_path: Path) -> None:
    npz = tmp_path / "sample.npz"
    make_npz(npz, n=300)
    loaded = mwp.load_sample(npz)
    out = tmp_path / "out"
    index = mwp.build_packs(loaded, out)

    # Pack file symlink pointing to valid copy outside out_dir
    pack_path = out / index["tiles"][0]["file"]
    pack_copy = tmp_path / "pack_copy.g1b"
    pack_copy.write_bytes(pack_path.read_bytes())
    pack_path.unlink()
    pack_path.symlink_to(pack_copy)
    with pytest.raises(mwp.PackError, match="symlink"):
        mwp.verify_pack_dir(out)
    pack_path.unlink()
    pack_path.write_bytes(pack_copy.read_bytes())

    # cells.bin symlink pointing to valid copy outside out_dir
    cells_path = out / mwp.CELLS_NAME
    cells_copy = tmp_path / "cells_copy.bin"
    cells_copy.write_bytes(cells_path.read_bytes())
    cells_path.unlink()
    cells_path.symlink_to(cells_copy)
    with pytest.raises(mwp.PackError, match="symlink"):
        mwp.verify_pack_dir(out)
    cells_path.unlink()
    cells_path.write_bytes(cells_copy.read_bytes())

    # index symlink pointing to valid copy outside out_dir
    index_path = out / mwp.INDEX_NAME
    index_copy = tmp_path / "index_copy.json"
    index_copy.write_bytes(index_path.read_bytes())
    index_path.unlink()
    index_path.symlink_to(index_copy)
    with pytest.raises(mwp.PackError, match="symlink"):
        mwp.verify_pack_dir(out)


def test_atomic_write_cleans_up_temp_file_on_failure(tmp_path: Path) -> None:
    target = tmp_path / "out.bin"

    def boom(f) -> None:
        f.write(b"partial")
        raise RuntimeError("write failed")

    with pytest.raises(RuntimeError, match="write failed"):
        mwp.atomic_write(target, boom, mode="wb")

    assert not target.exists()
    assert list(tmp_path.iterdir()) == []

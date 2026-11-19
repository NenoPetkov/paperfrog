from __future__ import annotations

import errno
import importlib.util
import os
import shutil
import subprocess
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest

spec = importlib.util.spec_from_file_location(
    "archive_market_data", Path(__file__).resolve().parents[2] / "scripts/archive_market_data.py"
)
assert spec and spec.loader
maintenance = importlib.util.module_from_spec(spec)
spec.loader.exec_module(maintenance)

NOW = datetime(2026, 11, 19, 2, tzinfo=UTC)
CUTOFF = NOW.date() - timedelta(days=7)
pytestmark = pytest.mark.skipif(
    shutil.which("zstd") is None or shutil.which("tar") is None,
    reason="market archiving uses GNU tar and zstd",
)


def partition(lake: Path, kind: str, day: str, *, idle: bool = True) -> Path:
    folder = lake / "raw" / kind / "BTCUSDT" / day
    folder.mkdir(parents=True)
    path = folder / "original.parquet"
    path.write_bytes(b"parquet fixture")
    stamp = NOW.timestamp() - (7200 if idle else 60)
    os.utime(folder, (stamp, stamp))
    return path


def test_archive_preserves_contents_and_keeps_recent_candles_and_funding(tmp_path: Path) -> None:
    old = partition(tmp_path, "perp_15m", "2026-11-10")
    retained = (
        partition(tmp_path, "perp_15m", CUTOFF.isoformat()),
        partition(tmp_path, "perp_5m", "2026-11-10", idle=False),
        partition(tmp_path, "funding", "2026-11-10"),
    )
    maintenance.archive_market_data(tmp_path, 7, NOW)
    assert not old.exists()
    assert not old.parent.exists()
    assert all(path.is_file() for path in retained)

    restored = tmp_path / "restored"
    restored.mkdir()
    (archive,) = (tmp_path / "archives").glob("*.tar.zst")
    subprocess.run(["tar", "--zstd", "-xf", str(archive), "-C", str(restored)], check=True)
    assert (restored / old.relative_to(tmp_path / "raw")).read_bytes() == b"parquet fixture"


def test_verification_failure_preserves_originals_and_retry_can_finish(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    old = partition(tmp_path, "perp_15m", "2026-11-10")
    real_tar = maintenance.tar

    def fail_compare(args: list[str], names: bytes | None = None) -> None:
        if args[0] == "--compare":
            raise OSError(errno.EIO, "simulated verification error")
        real_tar(args, names)

    with monkeypatch.context() as patch:
        patch.setattr(maintenance, "tar", fail_compare)
        with pytest.raises(OSError):
            maintenance.archive_market_data(tmp_path, 7, NOW)
    assert old.exists()
    assert not list((tmp_path / "archives").glob("*.tar.zst"))
    assert not (tmp_path / "archives" / ".archive-pending").exists()

    maintenance.archive_market_data(tmp_path, 7, NOW)
    assert not old.exists()


def test_a_late_write_survives_verified_archive(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    old = partition(tmp_path, "perp_15m", "2026-11-10")
    new = old.with_name("late.parquet")
    real_tar = maintenance.tar

    def late_write(args: list[str], names: bytes | None = None) -> None:
        real_tar(args, names)
        if args[0] == "--compare":
            new.write_bytes(b"late backfill")
            old.write_bytes(b"updated original")

    monkeypatch.setattr(maintenance, "tar", late_write)
    maintenance.archive_market_data(tmp_path, 7, NOW)
    assert new.read_bytes() == b"late backfill"
    assert old.read_bytes() == b"updated original"

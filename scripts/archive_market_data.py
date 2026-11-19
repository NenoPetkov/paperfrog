"""Archive old simple-profile candles with a verified copy before reclaiming space."""

from __future__ import annotations

import argparse
import errno
import fcntl
import json
import os
import stat
import subprocess
from datetime import UTC, date, datetime, timedelta
from pathlib import Path
from uuid import uuid4

CANDLE_KINDS = ("perp_1m", "perp_5m", "perp_8m", "perp_15m")
DEFAULT_KEEP_DAYS = 7
# Skip a partition with recent writes, such as an operator's historical backfill.
PARTITION_IDLE_SECONDS = 3600


def sync_directory(path: Path) -> None:
    fd = os.open(path, os.O_RDONLY | os.O_DIRECTORY)
    try:
        os.fsync(fd)
    finally:
        os.close(fd)


def day_groups(raw: Path, cutoff: date, now: datetime) -> dict[tuple[date, str], list[Path]]:
    groups: dict[tuple[date, str], list[Path]] = {}
    idle_since = now.timestamp() - PARTITION_IDLE_SECONDS
    for kind in CANDLE_KINDS:
        folder = raw / kind
        if folder.is_symlink() or not folder.is_dir():
            continue
        for symbol in folder.iterdir():
            if symbol.is_symlink() or not symbol.is_dir():
                continue
            for partition in symbol.iterdir():
                try:
                    day = date.fromisoformat(partition.name)
                    info = partition.stat(follow_symlinks=False)
                except (ValueError, FileNotFoundError):
                    continue
                if (
                    partition.name == day.isoformat()
                    and day < cutoff
                    and stat.S_ISDIR(info.st_mode)
                    and info.st_mtime <= idle_since
                ):
                    groups.setdefault((day, kind), []).append(partition)
    return groups


def signature(info: os.stat_result) -> tuple[int, int, int, int, int, int]:
    return (
        info.st_dev, info.st_ino, info.st_mode, info.st_size, info.st_mtime_ns, info.st_ctime_ns
    )


def tar(args: list[str], names: bytes | None = None) -> None:
    result = subprocess.run(
        ["tar", "--zstd", *args],
        input=names,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
        check=False,
    )
    if result.returncode:
        raise RuntimeError(f"tar {args[0]} exited with status {result.returncode}")


def archive_group(
    raw: Path, archive_root: Path, day: date, kind: str, partitions: list[Path]
) -> None:
    files: dict[Path, os.stat_result] = {}
    for partition in sorted(partitions):
        with os.scandir(partition) as entries:
            for entry in sorted(entries, key=lambda item: item.name):
                if not entry.name.endswith(".parquet"):
                    continue
                try:
                    info = entry.stat(follow_symlinks=False)
                except FileNotFoundError:
                    continue
                if stat.S_ISREG(info.st_mode):
                    files[Path(entry.path)] = info
    if not files:
        return

    names = b"".join(os.fsencode(path.relative_to(raw)) + b"\0" for path in files)
    pending = archive_root / ".archive-pending"
    destination = archive_root / f"{day}-{kind}-{uuid4().hex[:12]}.tar.zst"
    try:
        tar(
            [
                "--create", "--file", str(pending), "--directory", str(raw),
                "--no-recursion", "--null", "--files-from=-",
            ],
            names,
        )
        tar(["--compare", "--file", str(pending), "--directory", str(raw)])
        with pending.open("rb") as stream:
            os.fsync(stream.fileno())
        pending.rename(destination)
        sync_directory(archive_root)
    finally:
        pending.unlink(missing_ok=True)

    reclaimed = removed = 0
    for path, saved in files.items():
        try:
            if signature(path.stat(follow_symlinks=False)) == signature(saved):
                path.unlink()
                reclaimed += saved.st_blocks * 512
                removed += 1
        except FileNotFoundError:
            continue
    for partition in partitions:
        try:
            partition.rmdir()
        except OSError as exc:
            if exc.errno not in {errno.ENOENT, errno.ENOTEMPTY}:
                raise
    print(
        json.dumps(
            {
                "archive": destination.name,
                "verified_files": len(files),
                "removed_files": removed,
                "reclaimed_bytes": reclaimed - destination.stat().st_blocks * 512,
            }
        ),
        flush=True,
    )


def archive_market_data(lake: Path, keep_days: int, now: datetime) -> None:
    raw = lake / "raw"
    if not raw.is_dir():
        return
    archive_root = lake / "archives"
    archive_root.mkdir(mode=0o700, exist_ok=True)
    sync_directory(lake)
    with (archive_root / ".lock").open("a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        (archive_root / ".archive-pending").unlink(missing_ok=True)
        cutoff = now.date() - timedelta(days=keep_days)
        for (day, kind), partitions in sorted(day_groups(raw, cutoff, now).items()):
            archive_group(raw, archive_root, day, kind, partitions)


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--lake", type=Path, default=Path("data/simple"))
    parser.add_argument("--keep-days", type=int, default=DEFAULT_KEEP_DAYS)
    args = parser.parse_args()
    if args.keep_days < 1:
        parser.error("--keep-days must be positive")
    os.umask(0o077)
    try:
        archive_market_data(args.lake.resolve(), args.keep_days, datetime.now(UTC))
    except (OSError, RuntimeError) as exc:
        if type(exc) is RuntimeError:
            print(str(exc), flush=True)
        else:
            print(type(exc).__name__, flush=True)
        raise SystemExit(1) from None


if __name__ == "__main__":
    main()

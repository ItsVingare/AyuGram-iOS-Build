"""Make a bounded, stable copy of Bazel's published CAS and action results."""
from pathlib import Path
import os
import re
import shutil
import stat
import sys


def freeze(source, destination, *, copier=shutil.copyfile):
    if source.is_symlink() or not source.is_dir() or destination.parent != source.parent:
        raise ValueError("Expected sibling cache directories")
    destination.mkdir()
    count = 0
    skipped = 0
    for section in ("cas", "ac"):
        area = source / section
        if area.is_symlink() or not area.is_dir():
            continue
        for directory, folders, files in os.walk(area, followlinks=False):
            for name in files:
                # Ignore temporary files and files in unrelated cache namespaces.
                if not re.fullmatch(r"[0-9a-f]{64}", name):
                    continue
                src = Path(directory) / name
                dst = destination / src.relative_to(source)
                try:
                    info = src.lstat()
                    if not stat.S_ISREG(info.st_mode):
                        skipped += 1
                        continue
                    dst.parent.mkdir(exist_ok=True, parents=True)
                    copier(src, dst)
                    after = src.lstat()
                    if (not os.path.samestat(info, after) or info.st_size != dst.stat().st_size
                            or info.st_mtime_ns != after.st_mtime_ns or info.st_size != after.st_size):
                        dst.unlink(missing_ok=True)
                        skipped += 1
                        continue
                except FileNotFoundError:
                    dst.unlink(missing_ok=True)
                    skipped += 1
                    continue
                count += 1
    return count, skipped


if __name__ == "__main__":
    if os.environ.get("GITHUB_ACTIONS") != "true":
        sys.exit("For use on an Actions runner")
    temp = Path(os.environ["RUNNER_TEMP"]).resolve(strict=True)
    count, skipped = freeze(temp / "ayu-cache", temp / "ayu-snapshot")
    print(f"Snapshot: {count} stable cache entries, {skipped} skipped")
    if count == 0:
        sys.exit("No complete entries to upload")

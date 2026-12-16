"""Preview or clone byte-identical Stage 10 copies in completed legacy HTTP runs."""

import argparse
import json
import os
import re
import stat
import subprocess
import sys
import tempfile
import time
from pathlib import Path
from typing import Callable

from pdffast.pipeline.artifacts import ArtifactPaths


def _clone(source: Path, target: Path) -> None:
    # Never fall back to a hard link or to an ordinary copy on unsupported volumes.
    if sys.platform == "darwin":
        import ctypes

        clonefile = ctypes.CDLL(None, use_errno=True).clonefile
        clonefile.argtypes = [ctypes.c_char_p, ctypes.c_char_p, ctypes.c_int]
        if clonefile(os.fsencode(source), os.fsencode(target), 0):
            error = ctypes.get_errno()
            raise OSError(error, os.strerror(error))
    elif sys.platform == "linux":
        subprocess.run(["cp", "--reflink=always", "--", source, target], check=True)
    else:
        raise OSError("Copy-on-write cloning is unavailable")


def _regular(path: Path, cutoff: float) -> bool:
    if path.resolve() != path:
        return False
    info = path.lstat()
    return stat.S_ISREG(info.st_mode) and info.st_nlink == 1 and 0 < info.st_size and info.st_mtime <= cutoff


def _eligible(run: Path, a: ArtifactPaths, cutoff: float) -> bool:
    if any(os.path.lexists(run / flag) for flag in (".keep", ".lock")):
        return False
    result = a.result
    files = {"document": result.document_json, "markdown": result.document_md, "audit": result.audit_json}
    required = (result.manifest_json, a.production_manifest, a.render_manifest, *files.values())
    if not all(_regular(path, cutoff) for path in required):
        return False
    manifest = json.loads(result.manifest_json.read_bytes())
    if not isinstance(manifest, dict) or (
        manifest.get("run_id") != run.name or manifest.get("output_mode") != "minimal"
        or set(manifest) != {"run_id", "case_id", "output_mode", "result", "input"}
        or manifest["input"]["status"] != "COMPLETE"
        or manifest["result"] != {key: str(path) for key, path in files.items()}
    ):
        return False
    for path in (result.audit_json, a.render_manifest):
        data = json.loads(path.read_bytes())
        if data["status"] != "PASS" or data["validation"]["pass"] is not True:
            return False
    production = json.loads(a.production_manifest.read_bytes())
    summary = production["summary"]
    return (production["status"] == "COMPLETED" and summary["pipeline_failure_count"] == 0
            and summary["terminal_preserve_count"] == 0)


def _same(left: Path, right: Path) -> bool:
    if left.stat().st_size != right.stat().st_size:
        return False
    with left.open("rb") as first, right.open("rb") as second:
        while chunk := first.read(1024 * 1024):
            if chunk != second.read(len(chunk)):
                return False
        return not second.read(1)


def _identity(path: Path) -> tuple[int, ...]:
    info = path.lstat()
    return info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns, info.st_ctime_ns


def _replace(source: Path, target: Path, unchanged: Callable[[], bool]) -> None:
    old = target.lstat()
    with tempfile.TemporaryDirectory(dir=target.parent, prefix=".compact-") as folder:
        clone = Path(folder) / "snapshot"
        try:
            _clone(source, clone)
        except FileNotFoundError as exc:
            raise OSError("Clone operation unavailable") from exc
        if not _regular(clone, float("inf")) or not _same(target, clone):
            raise OSError("Snapshot clone differs from the original")
        info = clone.stat()
        if (info.st_uid, info.st_gid) != (old.st_uid, old.st_gid):
            raise OSError("Snapshot ownership would change")
        clone.chmod(stat.S_IMODE(old.st_mode))
        os.utime(clone, ns=(old.st_atime_ns, old.st_mtime_ns))
        if not unchanged():
            raise OSError("Run changed during compaction")
        os.replace(clone, target)


def compact(root: Path, *, days: int = 30, keep_latest: int = 5, apply: bool = False) -> dict:
    if days < 1 or keep_latest < 0 or root.is_symlink() or not root.is_dir():
        raise ValueError("Expected a service directory, positive age and non-negative keep count")
    root = root.resolve()
    if root == root.parent:
        raise ValueError("Refusing to scan a filesystem root")
    cutoff = time.time() - days * 86400
    runs = sorted(
        (p for p in root.iterdir() if re.fullmatch("api_[0-9a-f]{32}", p.name)
         and not p.is_symlink() and p.is_dir()),
        key=lambda p: p.stat().st_mtime_ns, reverse=True,
    )
    report = dict(dry_run=not apply, runs=len(runs), candidates=0, candidate_bytes=0,
                  replaced=0, errors=0, run_ids=[])
    for run in runs[keep_latest:]:
        listed = False
        try:
            a = ArtifactPaths.for_run(run)
            if run.stat().st_mtime > cutoff or not _eligible(run, a, cutoff):
                continue
            r = a.result
            for source, target in ((r.document_json, r.canonical_snapshot),
                                   (r.document_md, r.rendered_snapshot), (r.audit_json, a.structure_audit)):
                if not target.exists() or not _regular(target, cutoff):
                    continue
                original = _identity(source), _identity(target)
                if not _same(source, target):
                    continue
                if not listed:
                    report["run_ids"].append(run.name)
                    listed = True
                report["candidates"] += 1
                report["candidate_bytes"] += target.stat().st_size
                if apply:
                    def unchanged():
                        return (
                            _eligible(run, a, cutoff) and _regular(target, cutoff)
                            and original == (_identity(source), _identity(target))
                        )

                    _replace(source, target, unchanged)
                    report["replaced"] += 1
        except (KeyError, TypeError, ValueError, FileNotFoundError):
            # Incomplete or unknown historical schemas do not qualify.
            continue
        except (OSError, RuntimeError, subprocess.CalledProcessError) as exc:
            print(f"{run.name}: {exc}", file=sys.stderr)
            report["errors"] += 1
    return report


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("root", type=Path, help="service output directory")
    parser.add_argument("--older-than-days", type=int, default=30)
    parser.add_argument("--keep-latest", type=int, default=5)
    parser.add_argument("--apply", action="store_true", help="replace duplicate snapshots with private clones")
    args = parser.parse_args()
    report = compact(args.root, days=args.older_than_days, keep_latest=args.keep_latest, apply=args.apply)
    print(json.dumps(report, indent=2))
    return int(report["errors"] > 0)


if __name__ == "__main__":
    raise SystemExit(main())

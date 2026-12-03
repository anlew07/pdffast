"""在独立目录准备 Indra 模型，验证后切换本地安装。"""

from __future__ import annotations

import argparse
import fcntl
import json
import os
import platform
import re
import subprocess
import sys
from datetime import datetime, timezone
from hashlib import file_digest
from importlib.metadata import version
from pathlib import Path
from tempfile import TemporaryDirectory

REPOSITORY = "datalab-to/indra-ocr"
REQUIRED_MODEL_FILES = ("det.onnx", "rec_cjk.onnx", "order.onnx")


def _download(revision: str, target: Path) -> None:
    from huggingface_hub import snapshot_download

    snapshot_download(repo_id=REPOSITORY, revision=revision, local_dir=str(target))


def _requirements_lock() -> str:
    return subprocess.check_output(["uv", "pip", "freeze", "--python", sys.executable], text=True)


def _publish(staged: Path, runtime: Path, model_dir: Path) -> None:
    replacements = (
        (staged / "model", model_dir),
        (staged / "requirements.lock", runtime / "requirements.lock"),
        (staged / "install_manifest.json", runtime / "install_manifest.json"),
    )
    fd = os.open(runtime, os.O_RDONLY | os.O_DIRECTORY)
    try:
        fcntl.flock(fd, fcntl.LOCK_EX)
        changed = []
        try:
            for prepared, target in replacements:
                backup = staged / f"previous-{target.name}"
                if target.exists() or target.is_symlink():
                    target.rename(backup)
                changed.append((prepared, target, backup))
                prepared.rename(target)
        except BaseException:
            # 失败时恢复前一套模型、依赖清单和安装记录。
            for prepared, target, backup in reversed(changed):
                if target.exists() or target.is_symlink():
                    target.rename(prepared)
                if backup.exists() or backup.is_symlink():
                    backup.rename(target)
            raise
    finally:
        os.close(fd)


def install_model(runtime: Path, revision: str) -> dict:
    if not re.fullmatch(r"[0-9a-fA-F]{40}", revision):
        raise ValueError("INDRA_MODEL_REVISION 必须是 40 位模型提交 SHA")
    runtime = runtime.resolve()
    model_dir = runtime / "models" / "indra-ocr"
    model_dir.parent.mkdir(parents=True, exist_ok=True)
    with TemporaryDirectory(dir=runtime, prefix=".indra-install-") as temporary:
        staged = Path(temporary)
        model = staged / "model"
        model.mkdir()
        _download(revision.lower(), model)
        missing = [name for name in REQUIRED_MODEL_FILES if not (model / name).is_file()]
        if missing:
            raise ValueError(f"Indra 模型文件缺失：{', '.join(missing)}")

        hashes = {}
        for path in sorted(model.rglob("*")):
            if ".cache" not in path.relative_to(model).parts and path.is_file():
                with path.open("rb") as stream:
                    hashes[path.relative_to(model).as_posix()] = file_digest(stream, "sha256").hexdigest()

        record = {
            "component": "indra-ocr",
            "package_version": version("indra-ocr"),
            "model_repository": REPOSITORY,
            "requested_revision": revision,
            "model_revision_sha": revision.lower(),
            "model_dir": str(model_dir),
            "file_sha256": hashes,
            "python": sys.version.split()[0],
            "platform": platform.platform(),
            "installed_utc": datetime.now(timezone.utc).isoformat(),
            "commercial_model_license_review_required": True,
        }
        (staged / "requirements.lock").write_text(_requirements_lock(), encoding="utf-8")
        (staged / "install_manifest.json").write_text(
            json.dumps(record, ensure_ascii=False, indent=2) + "\n", encoding="utf-8",
        )
        _publish(staged, runtime, model_dir)
        return record


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("runtime", type=Path)
    parser.add_argument("revision")
    args = parser.parse_args()
    record = install_model(args.runtime, args.revision)
    print(f"Model pinned: {record['model_revision_sha']} ({len(record['file_sha256'])} files)")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

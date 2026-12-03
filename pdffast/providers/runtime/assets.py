"""模型文件的内容校验与运行期变化检查。"""

from __future__ import annotations

import re
import stat
from hashlib import sha256
from pathlib import Path
from typing import Any

from .profiles import decode_config_json


class RuntimeIdentityError(ValueError):
    """缺少必需的模型身份，或模型身份与运行环境不一致。"""


class ProviderAssetIntegrityError(RuntimeError):
    """锁定的服务商模型资产在生产预检后发生变化。"""


def asset_stat_identity(path: Path | str) -> dict[str, int]:
    value = Path(path).stat()
    return {
        "size": value.st_size,
        "mtime_ns": value.st_mtime_ns,
        "ctime_ns": value.st_ctime_ns,
        "inode": value.st_ino,
        "device": value.st_dev,
        "mode": stat.S_IMODE(value.st_mode),
        "uid": value.st_uid,
        "gid": value.st_gid,
    }


def validate_asset_stat_snapshot(config: dict[str, Any]) -> None:
    snapshot = config.get("_pdffast_asset_stat_snapshot")
    if snapshot is None:
        return
    if not isinstance(snapshot, dict) or not snapshot:
        raise ProviderAssetIntegrityError("locked Provider asset stat snapshot is invalid")
    for raw_path, expected in snapshot.items():
        try:
            actual = asset_stat_identity(raw_path)
        except OSError as exc:
            raise ProviderAssetIntegrityError(
                f"locked Provider asset is unavailable: {raw_path}"
            ) from exc
        if actual != expected:
            raise ProviderAssetIntegrityError(
                f"locked Provider asset changed after preflight: {raw_path}"
            )


def _sha256_file(path: Path) -> str:
    value = sha256()
    with path.open("rb") as stream:
        for chunk in iter(lambda: stream.read(1024 * 1024), b""):
            value.update(chunk)
    return value.hexdigest()


def load_model_asset_manifest(
    config: dict[str, Any],
    *,
    provider: str,
    revision: str,
    root: Path,
    relative_files: list[str],
    verify_hashes: bool,
    tools_config_sha256: str | None = None,
) -> dict[str, Any]:
    """校验冻结清单并保存本次运行所需的文件属性快照。"""
    raw_path = config.get("model_asset_manifest")
    if not isinstance(raw_path, str) or not Path(raw_path).is_absolute():
        raise RuntimeIdentityError(f"{provider} requires an absolute frozen model asset manifest")
    manifest_path = Path(raw_path)
    raw = manifest_path.read_bytes()
    if manifest_path.stat().st_mode & 0o222:
        raise RuntimeIdentityError(f"{provider} model asset manifest must be read-only")
    data = decode_config_json(raw)
    if (
        data.get("schema_version") != "1.0"
        or data.get("provider") != provider
        or data.get("revision") != revision
        or data.get("tools_config_sha256") != tools_config_sha256
    ):
        raise RuntimeIdentityError(f"{provider} frozen model asset manifest identity mismatch")
    files = data.get("files")
    expected_names = set(relative_files)
    if not isinstance(files, dict) or set(files) != expected_names:
        raise RuntimeIdentityError(f"{provider} frozen model asset manifest file set mismatch")
    hashes: dict[str, str] = {}
    stat_snapshot: dict[str, dict[str, int]] = {}
    for name in sorted(expected_names):
        relative = Path(name)
        if relative.is_absolute() or ".." in relative.parts or not name:
            raise RuntimeIdentityError(f"{provider} model asset path is invalid: {name!r}")
        record = files[name]
        if not isinstance(record, dict):
            raise RuntimeIdentityError(f"{provider} model asset record is invalid: {name}")
        expected_sha = record.get("sha256")
        expected_stat = record.get("stat")
        if (
            not isinstance(expected_sha, str)
            or not re.fullmatch(r"[0-9a-f]{64}", expected_sha)
            or not isinstance(expected_stat, dict)
        ):
            raise RuntimeIdentityError(f"{provider} model asset digest or stat is invalid: {name}")
        artifact = root / relative
        actual_stat = asset_stat_identity(artifact)
        if verify_hashes:
            # 文件搬迁会改变本机文件属性，显式校验以内容为准。
            if _sha256_file(artifact) != expected_sha:
                raise RuntimeIdentityError(f"{provider} model asset SHA-256 mismatch: {name}")
            if asset_stat_identity(artifact) != actual_stat:
                raise RuntimeIdentityError(f"{provider} model asset changed during verification: {name}")
        elif actual_stat != expected_stat:
            raise RuntimeIdentityError(f"{provider} model asset changed since freeze: {name}")
        hashes[name] = expected_sha
        stat_snapshot[str(artifact.absolute())] = actual_stat
    stat_snapshot[str(manifest_path.absolute())] = asset_stat_identity(manifest_path)
    manifest_digest = sha256(raw).hexdigest()
    config["_pdffast_asset_stat_snapshot"] = stat_snapshot
    config["_pdffast_asset_manifest_sha256"] = manifest_digest
    return {"asset_manifest_sha256": manifest_digest, "asset_files_sha256": hashes}

"""Run selected PDFFast Providers independently on fixed benchmark page assets.

A benchmark task is *not* a PDFFast Quality Gate decision. For a fair
visual-only comparison, pair each PNG with a raster-only single-page PDF.
This runner never modifies the production Provider configuration on disk.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import platform
import re
import shutil
import sys
import time
from collections import Counter
from datetime import datetime, timezone
from functools import partial
from pathlib import Path
from tempfile import TemporaryDirectory
from typing import Any, Callable

from pdffast.providers.base import ProviderTask
from pdffast.providers.normalizers.runtime import normalize_runtime_result
from pdffast.providers.runtime.registry import ProviderRegistry

from .dataset import (
    CANONICAL_CHANNELS, asset_path, create_output_dir, expected_fingerprint, file_sha256,
    read_jsonl as read_jsonl_objects, snapshot_assets,
)


PDF_WORKER_KINDS = frozenset({"mineru_worker", "marker_worker", "docling_worker"})
VALID_ROUTES = frozenset({
    "PAGE_DOCUMENT_OCR", "PAGE_DOCUMENT_LAYOUT_PARSE",
    "REGION_MULTIMODAL_PARSE", "INLINE_CONTEXT_PARSE",
})
OK_STATUSES = frozenset({"SUCCESS", "SUCCESS_WITH_WARNINGS"})


def read_jsonl(path: Path) -> list[dict[str, Any]]:
    rows = read_jsonl_objects(Path(path))
    if not rows:
        raise ValueError(f"{path}: no benchmark rows")
    ids = [row.get("page_id") for row in rows]
    if any(not isinstance(i, str) or not re.fullmatch(r"[A-Za-z0-9_.:-]+", i) for i in ids):
        raise ValueError("page_id must use only ASCII letters, numbers, _, ., : or -")
    if len(ids) != len(set(ids)):
        raise ValueError("duplicate page_id in benchmark manifest")
    return rows


def _input_asset(config: dict[str, Any]) -> str:
    kind = str(config.get("kind") or "")
    input_type = config.get("benchmark_input") or ("pdf" if kind in PDF_WORKER_KINDS else "image")
    if input_type not in {"pdf", "image"}:
        raise ValueError(f"invalid benchmark_input={input_type!r}")
    return input_type


def choose_input(row: dict[str, Any], config: dict[str, Any], base_dir: Path) -> Path | None:
    return asset_path(base_dir, row.get(_input_asset(config)))


def _safe_id(page_id: str) -> str:
    clean = re.sub(r"[^A-Za-z0-9_.-]", "_", page_id)[:64]
    return clean + "_" + hashlib.sha256(page_id.encode()).hexdigest()[:10]


def _canonical_summary(canonical: dict[str, Any]) -> dict[str, Any]:
    summary = {
        key: {"availability": channel.get("availability")}
        for key in CANONICAL_CHANNELS
        if isinstance(channel := canonical.get(key), dict)
    }
    if canonical.get("warnings"):
        summary["warnings"] = canonical["warnings"]
    return summary


def _run_status(results: list[dict[str, Any]], *, dry_run: bool) -> str:
    if dry_run:
        return "DRY_RUN"
    successful = sum(record["status"] in OK_STATUSES for record in results)
    if successful == 0:
        return "FAILED"
    return "SUCCESS" if successful == len(results) else "PARTIAL"


def run_benchmark(
    *,
    rows: list[dict[str, Any]],
    names: list[str],
    provider_configs: dict[str, dict[str, Any]],
    registry: Any,
    output_dir: Path,
    input_base: Path,
    allow_unapproved: bool = False,
    normalizer: Callable[..., dict[str, Any]] | None = None,
    dry_run: bool = False,
    keep_artifacts: bool = False,
) -> list[dict[str, Any]]:
    """Run sequentially, keeping failures and skipped inputs in the result set."""
    if not names or len(names) != len(set(names)):
        raise ValueError("select at least one unique Provider")
    if not rows:
        raise ValueError("benchmark rows must not be empty")
    for name in names:
        if name not in provider_configs:
            raise ValueError(f"unknown Provider {name}")
        if provider_configs[name].get("benchmark_enabled") is not True and not allow_unapproved:
            raise ValueError(
                f"{name} benchmark_enabled=false; use a reviewed benchmark config "
                "or explicitly pass --allow-unapproved"
            )
    # 只为当前评测复制启用状态，正式配置保持原值。
    active_configs = {name: dict(provider_configs[name], runtime_enabled=True) for name in names}
    input_assets = {} if dry_run else snapshot_assets(rows, Path(input_base))
    output_dir = Path(output_dir).resolve()
    create_output_dir(output_dir)
    results: list[dict[str, Any]] = []
    plan: list[dict[str, Any]] = []
    for name in names:
        cfg = active_configs[name]
        input_kind = _input_asset(cfg)
        eligible: list[tuple[dict[str, Any], Path]] = []
        for row in rows:
            route = row.get("capability_route", "PAGE_DOCUMENT_OCR")
            if route not in VALID_ROUTES:
                raise ValueError(f"{row.get('page_id')}: invalid capability_route={route!r}")
            selected = choose_input(row, cfg, Path(input_base))
            plan.append({
                "page_id": row["page_id"], "provider": name, "route": route,
                "input": str(selected) if selected is not None else None,
                "input_exists": bool(selected and selected.is_file()),
            })
            if selected is not None and selected.is_file():
                eligible.append((row, selected))
            elif not dry_run:
                results.append({
                    "page_id": row["page_id"], "provider": name, "status": "SKIPPED_INPUT",
                    "text": None, "elapsed_seconds": None,
                    "reason": f"missing benchmark asset for {name}: {selected}",
                })
        if dry_run or not eligible:
            continue
        instance = None
        error: str | None = None
        preflight_seconds: float | None = None
        init_seconds: float | None = None
        temporary_output = None
        try:
            began = time.perf_counter()
            instance = registry.create(name, cfg)
            preflight = instance.preflight()
            preflight_seconds = time.perf_counter() - began
            if not preflight.available:
                error = f"preflight: {preflight.detail}"
            else:
                began = time.perf_counter()
                instance.initialize()
                init_seconds = time.perf_counter() - began
        except Exception as exc:
            error = f"{type(exc).__name__}: {exc}"
        try:
            if error is not None:
                for row, _ in eligible:
                    results.append({
                        "page_id": row["page_id"], "provider": name, "status": "INIT_FAILED",
                        "text": None, "elapsed_seconds": None, "reason": error,
                        "preflight_seconds": preflight_seconds,
                        "init_seconds": init_seconds,
                    })
                continue
            assert instance is not None
            if normalizer is None:
                normalizer = partial(
                    normalize_runtime_result,
                    normalizer_resolver=partial(registry.normalizer_for, provider_configs=active_configs),
                )
            if keep_artifacts:
                safe_name = name if re.fullmatch(r"[A-Za-z0-9_][A-Za-z0-9_.-]*", name) else _safe_id(name)
                provider_output = output_dir / "raw" / safe_name
            else:
                temporary_output = TemporaryDirectory(prefix="pdffast-benchmark-")
                provider_output = Path(temporary_output.name)
            for row, path in eligible:
                page_id = str(row["page_id"])
                slot = provider_output / _safe_id(page_id)
                slot.mkdir(parents=True, exist_ok=True)
                task_id = "benchmark_" + _safe_id(page_id)
                route = str(row.get("capability_route", "PAGE_DOCUMENT_OCR"))
                task_type = (
                    "PAGE_FALLBACK" if route.startswith("PAGE_")
                    else "INLINE_CONTEXT_FALLBACK" if route == "INLINE_CONTEXT_PARSE"
                    else "REGION_FALLBACK"
                )
                extra_metadata = row.get("metadata") or {}
                if not isinstance(extra_metadata, dict):
                    raise ValueError(f"{page_id}: metadata must be an object")
                metadata = {
                    **extra_metadata,
                    # 数据集只提供额外参数，任务标识和输出路径由评测器分配。
                    "task_id": task_id, "task_type": task_type,
                    "page_number": row.get("page_number", 1),
                    "source_id": page_id, "capability_route": route,
                    "input_image": str(path), "route_hints": {},
                    "raw_output_dir": str(slot),
                }
                task = ProviderTask(
                    task_id=task_id, capability_route=route, input_image=path,
                    metadata=metadata,
                )
                started = time.perf_counter()
                record = {
                    "page_id": page_id, "provider": name, "status": "FAILED",
                    "text": None, "input_sha256": input_assets.get(page_id, {}).get(input_kind),
                    "input_path": str(path), "input_type": path.suffix.lower(), "input_asset": input_kind,
                    "preflight_seconds": preflight_seconds,
                    "init_seconds": init_seconds,
                }
                try:
                    raw = instance.execute(task)
                    record["elapsed_seconds"] = round(time.perf_counter() - started, 6)
                    if file_sha256(path) != record["input_sha256"]:
                        raise ValueError(f"asset fingerprint mismatch: {page_id}/{input_kind}")
                    record["provider_elapsed_seconds"] = raw.elapsed_seconds
                    record["raw_status"] = raw.status
                    canonical = normalizer(
                        raw, metadata,
                        result_path=slot / "raw.json",
                        manifest_path=slot / "manifest.json",
                    )
                    record["canonical_summary"] = _canonical_summary(canonical)
                    if keep_artifacts:
                        canonical_path = slot / "canonical.json"
                        canonical_path.write_text(
                            json.dumps(canonical, ensure_ascii=False, indent=2, default=str) + "\n",
                            encoding="utf-8",
                        )
                        record["canonical_path"] = str(canonical_path)
                    txt = canonical.get("text")
                    record["text"] = txt.get("content") if isinstance(txt, dict) else None
                    canonical_status = str(canonical.get("status") or "")
                    record["canonical_status"] = canonical_status
                    record["status"] = (
                        canonical_status if raw.status in OK_STATUSES
                        and canonical_status in OK_STATUSES else "FAILED"
                    )
                    if record["status"] == "FAILED":
                        record["reason"] = (
                            f"raw_status={raw.status!r} canonical_status={canonical_status!r}"
                        )
                except Exception as exc:
                    record["elapsed_seconds"] = round(time.perf_counter() - started, 6)
                    record["status"] = "FAILED"
                    record["reason"] = f"{type(exc).__name__}: {exc}"
                finally:
                    if not keep_artifacts:
                        shutil.rmtree(slot)
                results.append(record)
        finally:
            if instance is not None:
                try:
                    instance.close()
                except Exception as exc:
                    # 关闭失败单独计入本轮状态，保留已完成的预测。
                    results.append({
                        "page_id": "__teardown__", "provider": name,
                        "status": "CLOSE_FAILED", "text": None,
                        "reason": f"{type(exc).__name__}: {exc}",
                    })
            if temporary_output is not None:
                temporary_output.cleanup()
    (output_dir / "plan.json").write_text(
        json.dumps({"rows": plan, "dry_run": dry_run}, ensure_ascii=False, indent=2) + "\n",
        encoding="utf-8",
    )
    if not dry_run:
        (output_dir / "predictions.jsonl").write_text(
            "".join(json.dumps(x, ensure_ascii=False, default=str) + "\n" for x in results),
            encoding="utf-8",
        )
        (output_dir / "run_manifest.json").write_text(
            json.dumps({
                "timestamp_utc": datetime.now(timezone.utc).isoformat(),
                "providers": names,
                "task_count": len(rows),
                "status_counts": dict(Counter(x["status"] for x in results)),
                "status": _run_status(results, dry_run=dry_run),
                "allow_unapproved": allow_unapproved,
                "keep_artifacts": keep_artifacts,
                "dataset_fingerprint_sha256": expected_fingerprint(rows),
                "input_assets": input_assets,
                "provider_config_fingerprint_sha256": hashlib.sha256(
                    json.dumps({name: provider_configs[name] for name in names},
                               ensure_ascii=False, sort_keys=True, default=str).encode("utf-8")
                ).hexdigest(),
                "runtime": {
                    "python": sys.version.split()[0],
                    "platform": platform.platform(),
                    "machine": platform.machine(),
                },
                "quality_metrics": "NOT_SCORED_NEEDS_GROUND_TRUTH",
                "latency_scope": "execute wall-time excluding preflight/initialization",
                "warmup": "first inference included; compare repeated runs to separate cold/warm effects",
            }, ensure_ascii=False, indent=2) + "\n",
            encoding="utf-8",
        )
    return results


def main() -> int:
    parser = argparse.ArgumentParser(description="Run independent PDFFast Provider benchmarks")
    parser.add_argument("--manifest", required=True, type=Path, help="JSONL with page_id/image/pdf")
    parser.add_argument("--providers", required=True, nargs="+")
    parser.add_argument("--project-root", type=Path, default=Path(__file__).resolve().parents[2])
    parser.add_argument("--provider-config", type=Path)
    parser.add_argument("--out", type=Path, required=True)
    parser.add_argument("--allow-unapproved", action="store_true")
    parser.add_argument("--dry-run", action="store_true")
    parser.add_argument("--keep-artifacts", action="store_true", help="保留逐页原始文件及完整规范化结果")
    args = parser.parse_args()
    project_root = args.project_root.resolve()
    config_path = args.provider_config or project_root / "configs/providers.json"
    config = json.loads(config_path.read_text(encoding="utf-8"))
    registry = ProviderRegistry(base_dir=project_root, plugins=config.get("plugins"))
    results = run_benchmark(
        rows=read_jsonl(args.manifest),
        names=args.providers,
        provider_configs=config["providers"],
        registry=registry, output_dir=args.out, input_base=args.manifest.parent,
        allow_unapproved=args.allow_unapproved,
        dry_run=args.dry_run,
        keep_artifacts=args.keep_artifacts,
    )
    status = _run_status(results, dry_run=args.dry_run)
    print(json.dumps({
        "dry_run": args.dry_run, "output_dir": str(args.out),
        "status": status,
        "record_count": len(results),
        "status_counts": dict(Counter(x["status"] for x in results)),
    }, ensure_ascii=False, indent=2))
    return int(status == "FAILED")


if __name__ == "__main__":
    raise SystemExit(main())

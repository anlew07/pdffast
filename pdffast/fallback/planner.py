#!/usr/bin/env python3
# -*- coding: utf-8 -*-
from __future__ import annotations

import hashlib
import json
import logging
import math
from collections import Counter
from contextlib import ExitStack, closing, contextmanager, suppress
from dataclasses import dataclass
from pathlib import Path
from tempfile import mkdtemp
from typing import Any, Callable, Iterator

import pdfplumber
from pdffast.quality.gate import QualityReport

LOGGER = logging.getLogger(__name__)


@dataclass(frozen=True)
class FallbackPlan:
    data: dict[str, Any]
    temporary_inputs_dir: Path | None = None

STAGE = 9
VERSION = "0.1.0"
SCHEMA_VERSION = "1.0"

TASK_PAGE_FALLBACK = "PAGE_FALLBACK"
TASK_REGION_FALLBACK = "REGION_FALLBACK"
TASK_INLINE_CONTEXT_FALLBACK = "INLINE_CONTEXT_FALLBACK"

STATUS_PREPARED = "PREPARED"

DEFAULT_PAGE_DPI = 300
DEFAULT_REGION_DPI = 300


def load_json(path: Path) -> dict[str, Any]:
    data = json.loads(path.read_text(encoding="utf-8"))
    if not isinstance(data, dict):
        raise ValueError(f"JSON 顶层必须是对象：{path}")
    return data


def safe_int(v: Any, default: int = 0) -> int:
    try:
        return int(v)
    except (TypeError, ValueError):
        return default


def safe_float(v: Any, default: float = 0.0) -> float:
    try:
        return float(v)
    except (TypeError, ValueError):
        return default


def bbox_to_tuple(bbox: dict[str, Any]) -> tuple[float, float, float, float]:
    return (
        safe_float(bbox.get("x0")),
        safe_float(bbox.get("top")),
        safe_float(bbox.get("x1")),
        safe_float(bbox.get("bottom")),
    )


def raster_safe_region_bbox(
    bbox: dict[str, Any],
    page_bbox: tuple[float, float, float, float],
    dpi: int,
    *,
    task_id: str,
) -> tuple[float, float, float, float]:
    """为补解析区域计算可栅格化的裁剪框。

    PDF 坐标以点计量，pdfplumber 会截断像素边界，狭窄区域可能得到空图。
    各轴至少扩到两个像素，原始 source_bbox 继续用于记录内容来源。
    """
    if dpi <= 0:
        raise ValueError(f"{task_id}: invalid region DPI: {dpi}")
    try:
        x0, top, x1, bottom = (float(bbox[name]) for name in ("x0", "top", "x1", "bottom"))
        page_x0, page_top, page_x1, page_bottom = map(float, page_bbox)
    except (KeyError, TypeError, ValueError) as exc:
        raise ValueError(f"{task_id}: invalid region/page bbox: {bbox}") from exc
    if not all(math.isfinite(v) for v in (
        x0, top, x1, bottom, page_x0, page_top, page_x1, page_bottom
    )):
        raise ValueError(f"{task_id}: non-finite crop coordinates: {bbox}")
    if x1 < x0 or bottom < top or page_x1 <= page_x0 or page_bottom <= page_top:
        raise ValueError(f"{task_id}: inverted/invalid crop bbox: {bbox}")
    if x1 < page_x0 or x0 > page_x1 or bottom < page_top or top > page_bottom:
        raise ValueError(f"{task_id}: region outside PDF page: {bbox}")

    # 先与页面范围相交。区域在页面边界上时，向页面内侧扩展栅格裁剪框。
    x0, x1 = max(x0, page_x0), min(x1, page_x1)
    top, bottom = max(top, page_top), min(bottom, page_bottom)
    minimum_span = 2.0 * 72.0 / dpi

    def ensure_span(lo: float, hi: float, bound_lo: float, bound_hi: float) -> tuple[float, float]:
        width = hi - lo
        desired = min(minimum_span, bound_hi - bound_lo)
        if width >= desired:
            return lo, hi
        center = (lo + hi) / 2.0
        start = max(bound_lo, min(center - desired / 2.0, bound_hi - desired))
        return start, start + desired

    x0, x1 = ensure_span(x0, x1, page_x0, page_x1)
    top, bottom = ensure_span(top, bottom, page_top, page_bottom)
    return x0, top, x1, bottom


def validate_stage8(qg: dict[str, Any]) -> None:
    if safe_int(qg.get("stage"), -1) != 8:
        raise ValueError("Stage9 输入必须是 Stage8 quality_gate.json")
    if qg.get("artifact_role") != "page_and_region_quality_gate_and_routing_plan":
        raise ValueError("Stage8 artifact_role 不匹配")
    if qg.get("quality_gate_completed") is not True:
        raise ValueError("Stage8 quality_gate_completed 必须为 true")
    if qg.get("fallback_executed") is True:
        raise ValueError("Stage8 输入不应已经执行 fallback")
    pages = qg.get("pages")
    if not isinstance(pages, list):
        raise ValueError("Stage8 缺少 pages 列表")
    pc = safe_int(qg.get("page_count"), -1)
    if pc != len(pages):
        raise ValueError(f"Stage8 page_count 不一致：header={pc}, pages={len(pages)}")


def stable_task_id(kind: str, page_number: int, source_id: str) -> str:
    raw = f"{kind}|{page_number}|{source_id}".encode("utf-8")
    short = hashlib.sha1(raw).hexdigest()[:12]
    return f"s9_{page_number:04d}_{kind.lower()}_{short}"


def make_page_task(page: dict[str, Any]) -> dict[str, Any]:
    pn = safe_int(page.get("page_number"))
    return {
        "task_id": stable_task_id(TASK_PAGE_FALLBACK, pn, f"page:{pn}"),
        "task_type": TASK_PAGE_FALLBACK,
        "status": STATUS_PREPARED,
        "page_number": pn,
        "source_id": f"page:{pn}",
        "source_bbox": None,
        "stage8_decision": page.get("decision"),
        "stage8_route": page.get("route"),
        "stage8_gate_state": page.get("gate_state"),
        "reason": page.get("reason"),
        "execution_scope": "full_page",
        "provider_route": "UNASSIGNED",
        "input_image": None,
    }


def make_region_task(page: dict[str, Any], region: dict[str, Any]) -> dict[str, Any]:
    pn = safe_int(page.get("page_number"))
    rid = str(region.get("region_id"))
    return {
        "task_id": stable_task_id(TASK_REGION_FALLBACK, pn, rid),
        "task_type": TASK_REGION_FALLBACK,
        "status": STATUS_PREPARED,
        "page_number": pn,
        "source_id": rid,
        "source_bbox": region.get("bbox"),
        "region_type": region.get("region_type"),
        "geometry_classification": region.get("classification"),
        "raster_classification": (region.get("raster_probe") or {}).get("classification"),
        "probe_hints": (region.get("raster_probe") or {}).get("probe_hints") or {},
        "reason": (region.get("raster_probe") or {}).get("reason") or region.get("rationale"),
        "execution_scope": "region",
        "provider_route": "UNASSIGNED",
        "input_image": None,
    }


def make_context_task(page: dict[str, Any], ctx: dict[str, Any]) -> dict[str, Any]:
    pn = safe_int(page.get("page_number"))
    cid = str(ctx.get("cluster_id") or ctx.get("context_id"))
    return {
        "task_id": stable_task_id(TASK_INLINE_CONTEXT_FALLBACK, pn, cid),
        "task_type": TASK_INLINE_CONTEXT_FALLBACK,
        "status": STATUS_PREPARED,
        "page_number": pn,
        "source_id": cid,
        "source_bbox": ctx.get("context_bbox"),
        "context_mode": ctx.get("context_mode"),
        "member_region_ids": list(ctx.get("member_region_ids") or []),
        "context_region_ids": list(ctx.get("context_region_ids") or []),
        "reason": ctx.get("reason"),
        "execution_scope": "inline_context",
        "provider_route": "UNASSIGNED",
        "input_image": None,
    }


def collect_tasks(qg: dict[str, Any]) -> list[dict[str, Any]]:
    tasks: list[dict[str, Any]] = []
    for page in qg.get("pages") or []:
        if page.get("gate_state") == "HARD_FALLBACK":
            tasks.append(make_page_task(page))
            continue

        assess = page.get("non_text_assessment") or {}
        regions = assess.get("regions") or []
        for region in regions:
            if region.get("action") == "REGION_FALLBACK_REQUIRED":
                tasks.append(make_region_task(page, region))

        contexts = assess.get("inline_raster_clusters") or assess.get("inline_raster_contexts") or []
        for ctx in contexts:
            if ctx.get("action") == "REGION_FALLBACK_REQUIRED":
                tasks.append(make_context_task(page, ctx))

    return tasks


def validate_task_uniqueness(tasks: list[dict[str, Any]]) -> dict[str, Any]:
    task_ids = [t["task_id"] for t in tasks]
    keys = [(t["task_type"], t["page_number"], t["source_id"]) for t in tasks]
    dup_task_ids = sorted(key for key, count in Counter(task_ids).items() if count > 1)
    dup_keys = sorted(key for key, count in Counter(keys).items() if count > 1)
    if dup_task_ids or dup_keys:
        raise ValueError(f"Stage9 task 重复：task_ids={dup_task_ids}, keys={dup_keys}")

    type_counts: dict[str, int] = {}
    for t in tasks:
        type_counts[t["task_type"]] = type_counts.get(t["task_type"], 0) + 1

    return {
        "task_count": len(tasks),
        "task_type_counts": type_counts,
        "duplicate_task_id_count": 0,
        "duplicate_task_key_count": 0,
    }


_INPUT_SUBDIRECTORIES = {
    TASK_PAGE_FALLBACK: "page",
    TASK_REGION_FALLBACK: "region",
    TASK_INLINE_CONTEXT_FALLBACK: "context",
}


def _task_input_path(root: Path, task: dict[str, Any]) -> Path:
    kind = task["task_type"]
    page_number = task["page_number"]
    name = "page" if kind == TASK_PAGE_FALLBACK else task["source_id"]
    return root / _INPUT_SUBDIRECTORIES[kind] / f"p{page_number:04d}_{name}.png"


class _RegionRasterCache:
    """一次执行内最多保留一页的原始像素，所有区域共用同一 DPI。"""

    def __init__(self, tasks: list[dict[str, Any]], dpi: int):
        self.dpi = dpi
        self._remaining = Counter(
            task["page_number"] for task in tasks if task["task_type"] != TASK_PAGE_FALLBACK
        )
        self._page = None
        self._original = None

    def close(self) -> None:
        if self._original is not None:
            self._original.close()
            self._original = None
            self._page = None

    def finish_crop(self, page_number: int) -> None:
        self._remaining[page_number] -= 1
        if self._remaining[page_number] == 0:
            self.close()

    def crop(self, page, clip):
        from pdfplumber import display

        cropped = page.crop(clip, strict=False)
        if self._page is not page:
            self.close()
            if self._remaining[page.page_number] <= 1:
                return cropped.to_image(resolution=self.dpi).original
            # 复用 pdfplumber 裁剪前的底图。坐标投影、旋转和 CropBox 仍由 PageImage 处理。
            self._original = display.get_page_image(
                stream=page.pdf.stream,
                path=page.pdf.path,
                page_ix=page.page_number - 1,
                resolution=self.dpi,
                password=page.pdf.password,
            )
            self._page = page
        return display.PageImage(cropped, original=self._original, resolution=self.dpi).original


def _rasterize_task(page, task: dict[str, Any], path: Path, page_dpi: int, regions: _RegionRasterCache) -> None:
    whole_page = task["task_type"] == TASK_PAGE_FALLBACK
    dpi = page_dpi if whole_page else regions.dpi
    if whole_page:
        regions.close()
        clip = page.bbox
        image = page.to_image(resolution=dpi).original
    else:
        bbox = task.get("source_bbox")
        if not isinstance(bbox, dict):
            raise ValueError(f"任务缺少 bbox：{task['task_id']}")
        clip = raster_safe_region_bbox(bbox, page.bbox, dpi, task_id=str(task["task_id"]))
        image = regions.crop(page, clip)

    if image.width <= 0 or image.height <= 0:
        raise ValueError(
            f"{task['task_id']}: empty raster crop {image.size}; "
            f"page={task['page_number']}, source_bbox={task.get('source_bbox')}, render_bbox={clip}"
        )
    path.parent.mkdir(parents=True, exist_ok=True)
    image.save(path)
    task["input_image"] = str(path)
    task["render"] = {"renderer": "pdfplumber", "dpi": dpi}
    if not whole_page:
        regions.finish_crop(page.page_number)
        # 单独记录实际栅格范围，保留原始区域坐标。
        task["render"]["raster_bbox"] = dict(zip(("x0", "top", "x1", "bottom"), clip))
        task["render"]["raster_bbox_adjusted"] = clip != bbox_to_tuple(bbox)


def render_task_inputs(
    pdf_path: Path,
    tasks: list[dict[str, Any]],
    out_dir: Path,
    page_dpi: int,
    region_dpi: int,
    *,
    inputs_dir: Path | None = None,
) -> None:
    root = inputs_dir if inputs_dir is not None else out_dir / "inputs"
    with pdfplumber.open(str(pdf_path)) as pdf, closing(_RegionRasterCache(tasks, region_dpi)) as regions:
        if len(pdf.pages) < max((task["page_number"] for task in tasks), default=0):
            raise ValueError("PDF 页数小于任务最大页码")
        for task in sorted(tasks, key=lambda item: item["page_number"]):
            page = pdf.pages[task["page_number"] - 1]
            _rasterize_task(page, task, _task_input_path(root, task), page_dpi, regions)


@contextmanager
def open_task_input_renderer(
    plan: FallbackPlan, pdf_path: Path, *, page_dpi: int, region_dpi: int,
) -> Iterator[Callable[[str], None]]:
    """按派发顺序生成任务图，整轮执行只打开一次 PDF。"""
    tasks = {task["task_id"]: task for task in plan.data["tasks"]}
    with ExitStack() as resources, closing(_RegionRasterCache(plan.data["tasks"], region_dpi)) as regions:
        pdf = None

        def materialize(task_id: str) -> None:
            nonlocal pdf
            task = tasks[task_id]
            if pdf is None:
                pdf = resources.enter_context(pdfplumber.open(str(pdf_path)))
            page_number = task["page_number"]
            if not 1 <= page_number <= len(pdf.pages):
                raise ValueError(f"{task_id}: 任务页码超出 PDF 范围：{page_number}")
            _rasterize_task(pdf.pages[page_number - 1], task, Path(task["input_image"]), page_dpi, regions)
            plan.data["summary"]["rendered_input_count"] += 1

        yield materialize


def build_markdown(doc: dict[str, Any]) -> str:
    s = doc["summary"]
    lines = [
        "# 补解析任务计划",
        "",
        f"- 文件：{doc['source_file']}",
        f"- 页数：{doc['page_count']}",
        f"- 补解析计划版本：{doc['version']}",
        f"- 状态：{doc['status']}",
        "",
        "> 根据质量判断生成补解析任务和输入图片，工具选择在后续执行规划时进行。",
        "",
        "## 摘要",
        "",
        "```json",
        json.dumps(s, ensure_ascii=False, indent=2),
        "```",
        "",
        "## 任务列表",
        "",
        "| task | type | page | source | provider | input |",
        "|---|---|---:|---|---|---|",
    ]
    for t in doc["tasks"]:
        lines.append(
            f"| {t['task_id']} | {t['task_type']} | {t['page_number']} | {t['source_id']} | {t['provider_route']} | {t.get('input_image') or '-'} |"
        )
    return "\n".join(lines) + "\n"


def create_fallback_plan(
    *,
    quality_report: QualityReport,
    quality_gate_path: Path,
    pdf_path: Path,
    output_dir: Path,
    page_dpi: int = DEFAULT_PAGE_DPI,
    region_dpi: int = DEFAULT_REGION_DPI,
    render_inputs: bool = True,
    temporary_inputs: bool = False,
    defer_inputs: bool = False,
) -> FallbackPlan:
    """直接从质量判断结果生成补解析计划。"""
    quality_gate_path = Path(quality_gate_path)
    pdf_path = Path(pdf_path)
    output_dir = Path(output_dir)
    qg = quality_report.data
    validate_stage8(qg)

    if render_inputs and not pdf_path.exists():
        raise FileNotFoundError(f"PDF 不存在：{pdf_path}")

    tasks = collect_tasks(qg)
    summary = validate_task_uniqueness(tasks)
    output_dir.mkdir(parents=True, exist_ok=True)
    temporary_inputs_dir = None
    if render_inputs and tasks:
        if temporary_inputs:
            inputs_root = output_dir / "inputs"
            inputs_root.mkdir(parents=True, exist_ok=True)
            temporary_inputs_dir = Path(mkdtemp(prefix="run-", dir=inputs_root))
        if defer_inputs:
            root = temporary_inputs_dir or output_dir / "inputs"
            for task in tasks:
                task["input_image"] = str(_task_input_path(root, task))
        else:
            render_task_inputs(
                pdf_path, tasks, output_dir, page_dpi, region_dpi,
                inputs_dir=temporary_inputs_dir,
            )

    summary.update(
        {
            "page_fallback_task_count": summary["task_type_counts"].get(TASK_PAGE_FALLBACK, 0),
            "region_fallback_task_count": summary["task_type_counts"].get(TASK_REGION_FALLBACK, 0),
            "inline_context_fallback_task_count": summary["task_type_counts"].get(TASK_INLINE_CONTEXT_FALLBACK, 0),
            "rendered_input_count": 0 if defer_inputs else sum(1 for task in tasks if task.get("input_image")),
            "provider_assigned_count": sum(
                1 for task in tasks if task.get("provider_route") != "UNASSIGNED"
            ),
        }
    )
    doc = {
        "stage": STAGE,
        "name": "fallback_executor",
        "version": VERSION,
        "fallback_execution_schema_version": SCHEMA_VERSION,
        "artifact_role": "fallback_execution_unit_manifest",
        "status": "PREPARED_FOR_PROVIDER_EXECUTION",
        "source_file": qg.get("source_file"),
        "page_count": qg.get("page_count"),
        "input": {
            "quality_gate": str(quality_gate_path),
            "quality_gate_version": qg.get("version"),
            "quality_gate_schema_version": qg.get("quality_gate_schema_version"),
            "pdf": str(pdf_path),
        },
        "principles": [
            "Stage9 consumes Stage8 routing; it does not re-run quality judgment.",
            "One Stage8 page fallback becomes one full-page execution unit.",
            "One standalone REGION_FALLBACK_REQUIRED becomes one region execution unit.",
            "One inline raster context becomes one context execution unit regardless of member glyph count.",
            "PRESERVE_WITH_NATIVE and COVERED_BY_INLINE_RASTER_CONTEXT never become execution units.",
            "Provider selection/execution is intentionally deferred to the next Stage9 provider layer.",
        ],
        "summary": summary,
        "tasks": tasks,
    }
    return FallbackPlan(doc, temporary_inputs_dir)


def discard_task_inputs(plan: FallbackPlan) -> None:
    """回收本次运行生成的 PNG，保留工具额外生成的文件。"""
    if plan.temporary_inputs_dir is None:
        return
    root = plan.temporary_inputs_dir.absolute()
    for task in plan.data["tasks"]:
        if not task.get("input_image"):
            continue
        image = Path(task["input_image"])
        try:
            if image.suffix == ".png" and image.parent.resolve().is_relative_to(root):
                image.unlink(missing_ok=True)
        except (OSError, RuntimeError):
            LOGGER.warning("无法回收补解析 PNG：%s", image, exc_info=True)

    for directory in (root / "page", root / "region", root / "context", root):
        with suppress(OSError):
            directory.rmdir()


def write_fallback_plan(
    plan: FallbackPlan, output_dir: Path, *, include_markdown: bool = True,
) -> None:
    output_dir = Path(output_dir)
    output_dir.mkdir(parents=True, exist_ok=True)
    doc = plan.data
    (output_dir / "fallback_execution_manifest.json").write_text(
        json.dumps(doc, ensure_ascii=False, indent=2),
        encoding="utf-8",
    )
    if include_markdown:
        (output_dir / "fallback_execution_manifest.md").write_text(
            build_markdown(doc),
            encoding="utf-8",
        )


def run_fallback_planning(
    *,
    quality_gate_path: Path,
    pdf_path: Path,
    output_dir: Path,
    page_dpi: int = DEFAULT_PAGE_DPI,
    region_dpi: int = DEFAULT_REGION_DPI,
    render_inputs: bool = True,
) -> dict[str, Any]:
    """从已落盘的质量判断结果生成补解析产物。"""
    quality_gate_path = Path(quality_gate_path)
    plan = create_fallback_plan(
        quality_report=QualityReport(load_json(quality_gate_path)),
        quality_gate_path=quality_gate_path,
        pdf_path=pdf_path,
        output_dir=output_dir,
        page_dpi=page_dpi,
        region_dpi=region_dpi,
        render_inputs=render_inputs,
    )
    write_fallback_plan(plan, output_dir)
    return plan.data

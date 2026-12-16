"""Regression: pdfplumber can rasterize a valid subpixel PDF region to 0x0.

Exercise the real PDF->pdfplumber->PIL render path, without OCR models.
This is the Stage 9.1 failure observed in JudgeAI project 0030.
"""
from __future__ import annotations

from pathlib import Path

import pdfplumber
from pdfplumber import display
import pytest
from PIL import Image

from pdffast.fallback.planner import (
    FallbackPlan,
    TASK_INLINE_CONTEXT_FALLBACK,
    TASK_PAGE_FALLBACK,
    TASK_REGION_FALLBACK,
    create_fallback_plan,
    discard_task_inputs,
    open_task_input_renderer,
    raster_safe_region_bbox,
    render_task_inputs,
)


def blank_pdf(path: Path) -> Path:
    """Construct a single blank 100pt page without extra test dependencies."""
    objects = [
        b"<< /Type /Catalog /Pages 2 0 R >>",
        b"<< /Type /Pages /Kids [3 0 R] /Count 1 >>",
        b"<< /Type /Page /Parent 2 0 R /MediaBox [0 0 100 100] "
        b"/Resources << >> /Contents 4 0 R >>",
        b"<< /Length 0 >>\nstream\n\nendstream",
    ]
    data = bytearray(b"%PDF-1.4\n")
    offsets = [0]
    for index, obj in enumerate(objects, start=1):
        offsets.append(len(data))
        data.extend(f"{index} 0 obj\n".encode() + obj + b"\nendobj\n")
    xref = len(data)
    data.extend(f"xref\n0 {len(offsets)}\n0000000000 65535 f \n".encode())
    for offset in offsets[1:]:
        data.extend(f"{offset:010d} 00000 n \n".encode())
    data.extend(
        f"trailer\n<< /Root 1 0 R /Size {len(offsets)} >>\n"
        f"startxref\n{xref}\n%%EOF\n".encode()
    )
    path.write_bytes(data)
    return path


def task(kind: str, id: str, box: dict | None = None) -> dict:
    return {
        "task_id": id,
        "task_type": kind,
        "page_number": 1,
        "source_id": id,
        "source_bbox": box,
    }


@pytest.mark.parametrize("deferred", [False, True], ids=["eager", "dispatch"])
def test_repeated_crops_render_each_page_once_and_match_uncached_pixels(tmp_path, monkeypatch, deferred):
    import pypdfium2 as pdfium
    from test_native_only_provider_plan import native_pdf

    pdf = tmp_path / "two-pages.pdf"
    with pdfium.PdfDocument(native_pdf()) as doc:
        second = doc[1]
        second.set_cropbox(10, 10, 580, 810)
        second.set_rotation(90)
        doc.save(pdf)

    tasks, expected = [], []
    with pdfplumber.open(pdf) as source:
        for page in source.pages:
            for kind, box in (
                (TASK_REGION_FALLBACK, (21.5, 32.25, 400, 180)),
                (TASK_INLINE_CONTEXT_FALLBACK, (105, 55.5, 488, 254.75)),
            ):
                # Compare against pdfplumber's original per-region rendering, including CropBox and rotation.
                crop = page.crop(box, strict=False).to_image(resolution=144).original
                expected.append((crop.size, crop.tobytes()))
                name = f"input-{len(tasks)}"
                current = task(kind, name, dict(zip(("x0", "top", "x1", "bottom"), box)))
                tasks.append(dict(current, page_number=page.page_number, input_image=str(tmp_path / f"{name}.png")))

    renders = []
    original = display.get_page_image

    def count_render(*args, **kwargs):
        image = original(*args, **kwargs)
        renders.append(image.size)
        return image

    monkeypatch.setattr(display, "get_page_image", count_render)
    if deferred:
        plan = FallbackPlan({"tasks": tasks, "summary": {"rendered_input_count": 0}})
        with open_task_input_renderer(plan, pdf, page_dpi=200, region_dpi=144) as render:
            assert renders == []
            for current in tasks:
                render(current["task_id"])
        assert plan.data["summary"]["rendered_input_count"] == 4
    else:
        render_task_inputs(pdf, tasks, tmp_path, page_dpi=200, region_dpi=144)

    for current, pixels in zip(tasks, expected):
        with Image.open(current["input_image"]) as saved:
            assert (saved.size, saved.tobytes()) == pixels
        assert current["render"]["raster_bbox"] == current["source_bbox"]
    assert len(renders) == 2


def test_real_pdf_tiny_region_and_inline_context_render_nonempty_pngs(tmp_path):
    pdf = blank_pdf(tmp_path / "tiny.pdf")
    center = {"x0": 15, "top": 18, "x1": 15.015, "bottom": 18.015}
    edge = {"x0": 0, "top": 0, "x1": 0.001, "bottom": 0.001}

    # Confirm the historical bug is actually reproducible at 300 DPI.
    with pdfplumber.open(pdf) as source:
        original = source.pages[0].crop((15, 18, 15.015, 18.015), strict=False)
        assert original.to_image(resolution=300).original.size == (0, 0)

    tasks = [
        task(TASK_REGION_FALLBACK, "region-mini", center.copy()),
        task(TASK_INLINE_CONTEXT_FALLBACK, "inline-edge", edge.copy()),
    ]
    render_task_inputs(pdf, tasks, tmp_path / "outputs", page_dpi=300, region_dpi=300)

    assert tasks[0]["source_bbox"] == center
    assert tasks[1]["source_bbox"] == edge
    for current in tasks:
        with Image.open(current["input_image"]) as img:
            assert img.width >= 1 and img.height >= 1
            img.verify()
        assert current["render"]["raster_bbox_adjusted"] is True
        raster = current["render"]["raster_bbox"]
        assert 0 <= raster["x0"] < raster["x1"] <= 100
        assert 0 <= raster["top"] < raster["bottom"] <= 100


def test_normal_region_bbox_remains_unchanged_and_page_path_unmodified(tmp_path):
    pdf = blank_pdf(tmp_path / "normal.pdf")
    box = {"x0": 20, "top": 30, "x1": 40, "bottom": 55}
    tasks = [
        task(TASK_REGION_FALLBACK, "regular", box.copy()),
        task(TASK_PAGE_FALLBACK, "page"),
    ]
    render_task_inputs(pdf, tasks, tmp_path / "outputs", page_dpi=144, region_dpi=300)
    assert tasks[0]["render"]["raster_bbox_adjusted"] is False
    assert tasks[0]["render"]["raster_bbox"] == box
    with Image.open(tasks[0]["input_image"]) as img:
        assert img.width > 20 and img.height > 20
    with Image.open(tasks[1]["input_image"]) as img:
        assert img.width > 0 and img.height > 0
    assert tasks[1]["render"] == {"renderer": "pdfplumber", "dpi": 144}


def test_reused_output_directory_does_not_share_or_discard_another_runs_inputs(tmp_path):
    from pdffast.quality.gate import QualityReport

    pdf = blank_pdf(tmp_path / "input.pdf")
    quality = QualityReport({
        "stage": 8,
        "artifact_role": "page_and_region_quality_gate_and_routing_plan",
        "quality_gate_completed": True,
        "source_file": "input.pdf",
        "page_count": 1,
        "pages": [{"page_number": 1, "gate_state": "HARD_FALLBACK"}],
    })
    options = {
        "quality_report": quality,
        "quality_gate_path": tmp_path / "quality.json",
        "pdf_path": pdf,
        "output_dir": tmp_path / "fallback",
        "temporary_inputs": True,
    }
    first = create_fallback_plan(**options)
    second = create_fallback_plan(**options)
    first_image = Path(first.data["tasks"][0]["input_image"])
    second_image = Path(second.data["tasks"][0]["input_image"])
    tool_output = first_image.parent / "recognition.json"
    tool_output.write_text("{}", encoding="utf-8")

    assert first_image != second_image
    discard_task_inputs(first)
    assert not first_image.exists()
    assert second_image.is_file()
    assert tool_output.is_file()


@pytest.mark.parametrize("bbox", [
    {"x0": 150, "top": 20, "x1": 151, "bottom": 25},
    {"x0": 20, "top": 20, "x1": 10, "bottom": 25},
    {"x0": 20, "top": 20, "x1": float("nan"), "bottom": 25},
    {"x0": 20, "top": 20, "x1": 25},
])
def test_invalid_bbox_never_emits_a_fake_ocr_image(tmp_path, bbox):
    pdf = blank_pdf(tmp_path / "invalid.pdf")
    tasks = [task(TASK_REGION_FALLBACK, "invalid-region", bbox)]
    with pytest.raises(ValueError, match="invalid-region"):
        render_task_inputs(pdf, tasks, tmp_path / "outputs", 300, 300)
    assert tasks[0].get("input_image") is None
    assert not list((tmp_path / "outputs").rglob("*.png"))


def test_minimum_pixel_expansion_remains_clipped_to_page_boundary():
    original = {"x0": 99.999, "top": 99.999, "x1": 100, "bottom": 100}
    x0, top, x1, bottom = raster_safe_region_bbox(
        original, (0, 0, 100, 100), 300, task_id="edge"
    )
    assert x1 == 100 and bottom == 100
    assert (x1 - x0) >= 2 * 72 / 300 - 1e-8
    assert (bottom - top) >= 2 * 72 / 300 - 1e-8


def test_quality_raster_reuses_only_same_page_dpi_and_antialias(tmp_path, monkeypatch):
    from contextlib import closing

    from pdffast._raster import PageRasterCache
    from pdffast.quality.gate_raster import _render_region_rgb

    path = blank_pdf(tmp_path / "quality.pdf")
    manifest = {"page_geometry": {"width": 100, "height": 100}}
    boxes = [(10, 20, 70, 90), (20, 20, 80, 90), (21, 20, 22, 35)]
    regions = [{"bbox": dict(zip(("x0", "top", "x1", "bottom"), box))} for box in boxes]
    rendered = []
    original = display.get_page_image

    def track(**kwargs):
        image = original(**kwargs)
        rendered.append((kwargs["resolution"], kwargs["antialias"], image))
        return image

    with pdfplumber.open(path) as first, pdfplumber.open(path) as second:
        page = first.pages[0]
        expected = [_render_region_rgb(page, manifest, region, 144) for region in regions]
        monkeypatch.setattr(display, "get_page_image", track)
        with pytest.raises(RuntimeError, match="interrupted"), closing(PageRasterCache()) as cache:
            for region, (pixels, meta) in zip(regions, expected):
                actual, info = _render_region_rgb(page, manifest, region, 144, cache)
                assert info == meta and actual.tobytes() == pixels.tobytes()
            assert len(rendered) == 2
            dpi = rendered[-1][0]
            assert dpi > 144
            cache.crop(page, boxes[0], dpi, antialias=False)
            cache.crop(second.pages[0], boxes[0], dpi, antialias=False)
            assert [(d, aa) for d, aa, _ in rendered] == [
                (144, True), (dpi, True), (dpi, False), (dpi, False),
            ]
            raise RuntimeError("interrupted")
        for _, _, image in rendered:
            with pytest.raises(ValueError, match="closed"):
                image.getpixel((0, 0))


@pytest.mark.parametrize("wrong_count", [False, True])
def test_quality_checks_and_renders_with_one_open_file(tmp_path, monkeypatch, wrong_count):
    from pdffast.quality import gate

    pdf = blank_pdf(tmp_path / "source.pdf")
    count = 2 if wrong_count else 1
    manifest = {
        "stage": 7, "artifact_role": "native_pipeline_final_evidence_manifest",
        "final_flow_accounting_completed": True, "source_file": pdf.name, "page_count": count,
        "pages": [{"page_number": i + 1} for i in range(count)],
    }
    opened = []
    original = pdfplumber.open

    def track(*args, **kwargs):
        doc = original(*args, **kwargs)
        opened.append(doc)
        return doc

    def interrupt(page, result, image_filter, pdf_page, *args):
        assert not pdf_page.pdf.stream.closed
        raise RuntimeError("interrupt probe")

    monkeypatch.setattr(pdfplumber, "open", track)
    monkeypatch.setattr(gate, "page_quality_gate", lambda _: {"gate_state": gate.GATE_UNCERTAIN})
    monkeypatch.setattr(gate, "assess_non_text_regions", interrupt)
    with pytest.raises(ValueError if wrong_count else RuntimeError, match="页数" if wrong_count else "interrupt"):
        gate.build_quality_gate(manifest, tmp_path / "manifest.json", pdf, 144, None)
    assert len(opened) == 1 and opened[0].stream.closed

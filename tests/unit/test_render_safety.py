"""Exercise the PDFium boundary without ever racing actual native calls."""
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from threading import Event

import pdfplumber
import pytest
from fastapi.testclient import TestClient
from pdfplumber import display
from PIL import Image

from pdffast._raster import PageRasterCache
from pdffast.fallback.planner import TASK_PAGE_FALLBACK, TASK_REGION_FALLBACK, render_task_inputs
from pdffast.quality.gate_raster import _render_region_rgb
from pdffast.service import app as service
from test_zero_pixel_fallback_crop import blank_pdf, task


def _probe(path, *, cached):
    with pdfplumber.open(path) as pdf, closing(PageRasterCache()) as cache:
        img, _ = _render_region_rgb(
            pdf.pages[0], {"page_geometry": {"width": 100, "height": 100}},
            {"bbox": {"x0": 10, "top": 10, "x1": 90, "bottom": 90}},
            144, cache if cached else None,
        )
        img.close()


@pytest.mark.parametrize("other", ["page", "single_crop", "cached_crop", "uncached_probe", "health"])
def test_cached_probe_excludes_other_pdfium_calls_even_across_documents(tmp_path, monkeypatch, other):
    first = blank_pdf(tmp_path / "first.pdf")
    second = blank_pdf(tmp_path / "second.pdf")
    entered, release, started, overlap = Event(), Event(), Event(), Event()
    render = display.get_page_image

    def interrupt_first(**kwargs):
        if not entered.is_set():
            entered.set()
            assert release.wait(5)
            raise RuntimeError("interrupted render")
        if not release.is_set():
            overlap.set()
        return render(**kwargs)

    def run_second(client):
        started.set()
        if other == "health":
            response = client.get("/health")
            assert response.status_code == 200 and response.json() == {"status": "UP"}
        elif other == "uncached_probe":
            _probe(second, cached=False)
        else:
            kind = TASK_PAGE_FALLBACK if other == "page" else TASK_REGION_FALLBACK
            bbox = {"x0": 10, "top": 20, "x1": 70, "bottom": 80}
            tasks = [task(kind, str(i), bbox) for i in range(2 if other == "cached_crop" else 1)]
            render_task_inputs(second, tasks, tmp_path / "rendered", 72, 72)
            with Image.open(tasks[0]["input_image"]) as result:
                assert result.size == ((100, 100) if other == "page" else (60, 60))

    monkeypatch.setattr(display, "get_page_image", interrupt_first)
    with TestClient(service.app) as client, ThreadPoolExecutor(max_workers=2) as pool:
        running = pool.submit(_probe, first, cached=True)
        try:
            assert entered.wait(2)
            waiting = pool.submit(run_second, client)
            assert started.wait(2)
            assert not overlap.wait(0.2), "two callers entered PDFium concurrently"
            assert not waiting.done(), "caller reported success before it could render"
        finally:
            release.set()
        with pytest.raises(RuntimeError, match="interrupted render"):
            running.result(timeout=2)
        waiting.result(timeout=3)


@pytest.mark.parametrize("fault", ["exception", "blank"])
def test_health_checks_rendered_pixels_and_recovers_without_restarting(tmp_path, monkeypatch, fault):
    def broken(**kwargs):
        if fault == "exception":
            raise RuntimeError("PDFium: Data format error /private/input.pdf")
        image = original(**kwargs)
        image.paste("white", (0, 0, *image.size))
        return image

    original = display.get_page_image
    monkeypatch.setattr(service, "OUTPUT_ROOT", tmp_path)
    with TestClient(service.app) as client:
        with monkeypatch.context() as damaged:
            damaged.setattr(display, "get_page_image", broken)
            down = client.get("/health")
            assert down.status_code == 503
            assert down.json() == {"status": "DOWN"}
        healthy = client.get("/health")
        assert healthy.status_code == 200 and healthy.json() == {"status": "UP"}
        assert not list(tmp_path.iterdir())


def test_stalled_probe_has_a_deadline_and_does_not_block_the_event_loop(monkeypatch):
    started, release = Event(), Event()
    original = display.get_page_image

    def stalled(**kwargs):
        started.set()
        assert release.wait(6)
        return original(**kwargs)

    monkeypatch.setattr(display, "get_page_image", stalled)
    with TestClient(service.app) as client, ThreadPoolExecutor(max_workers=1) as pool:
        request = pool.submit(client.get, "/health")
        try:
            assert started.wait(1)
            rejected = client.post("/parse", files={"file": ("bad.txt", b"bad", "text/plain")})
            assert rejected.status_code == 400
            assert request.result(timeout=4).status_code == 503
        finally:
            release.set()


def test_rendering_skips_unused_annotation_buffers(tmp_path, monkeypatch):
    def unexpected_overlay(self):
        pytest.fail("rendering pixels should not allocate a full-size drawing overlay")

    path = blank_pdf(tmp_path / "render.pdf")
    monkeypatch.setattr(display.PageImage, "reset", unexpected_overlay)
    box = {"x0": 0, "top": 0, "x1": 100, "bottom": 100}
    tasks = [
        task(TASK_PAGE_FALLBACK, "page"),
        task(TASK_REGION_FALLBACK, "full", box),
        task(TASK_REGION_FALLBACK, "part", dict(box, x1=50)),
    ]
    render_task_inputs(path, tasks, tmp_path / "out", 72, 72)
    for current, width in zip(tasks, (100, 100, 50)):
        with Image.open(current["input_image"]) as im:
            assert im.size == (width, 100)
            assert im.getpixel((0, 0)) == (255, 255, 255)


@pytest.mark.parametrize("fail", [False, True])
def test_page_pixels_released_even_when_png_write_fails(tmp_path, monkeypatch, fail):
    path = blank_pdf(tmp_path / "save.pdf")
    saved = []
    original_save = Image.Image.save

    def save(im, *args, **kwargs):
        saved.append(im)
        if fail:
            raise OSError("PNG write failed")
        return original_save(im, *args, **kwargs)

    monkeypatch.setattr(Image.Image, "save", save)
    tasks = [task(TASK_PAGE_FALLBACK, "page")]
    if fail:
        with pytest.raises(OSError, match="PNG write failed"):
            render_task_inputs(path, tasks, tmp_path, 72, 72)
    else:
        render_task_inputs(path, tasks, tmp_path, 72, 72)
    assert len(saved) == 1
    with pytest.raises(ValueError, match="closed"):
        saved[0].getpixel((0, 0))


def test_quality_probe_reuses_owned_rgb_crop_without_copy(tmp_path, monkeypatch):
    source = Image.new("RGB", (25, 25), "white")
    with pdfplumber.open(blank_pdf(tmp_path / "probe.pdf")) as pdf:
        cache = PageRasterCache()
        monkeypatch.setattr(cache, "crop", lambda *a, **kw: source)
        image, _ = _render_region_rgb(
            pdf.pages[0], {"page_geometry": {"width": 100, "height": 100}},
            {"bbox": {"x0": 0, "top": 0, "x1": 25, "bottom": 25}}, 72, cache,
        )
        assert image is source
        image.close()


def test_cache_releases_unused_memory_only_on_page_eviction(tmp_path, monkeypatch):
    from pdffast import _raster

    released = []
    monkeypatch.setattr(_raster, "release_raster_memory", lambda: released.append(True))
    with pdfplumber.open(blank_pdf(tmp_path / "full.pdf")) as pdf, closing(PageRasterCache()) as cache:
        page = pdf.pages[0]
        # A crop equal to the CropBox can alias the original in pdfplumber.
        cache.crop(page, page.bbox, 72, antialias=False).close()
        crop = cache.crop(page, (0, 0, 30, 30), 72, antialias=False)
        assert crop.getpixel((1, 1)) == (255, 255, 255)
        assert not released
        cache.crop(page, page.bbox, 144, antialias=False).close()
        assert len(released) == 1
    assert len(released) == 2
    cache.close()
    assert len(released) == 2


def test_optional_allocator_hint_does_not_break_rendering(tmp_path, monkeypatch):
    from pdffast import _raster

    requests = []

    def unavailable(*args):
        requests.append(args)
        raise OSError("allocator not available")

    monkeypatch.setattr(_raster, "_pressure_relief", unavailable)
    path = blank_pdf(tmp_path / "save.pdf")
    tasks = [task(TASK_PAGE_FALLBACK, "page")]
    render_task_inputs(path, tasks, tmp_path, 72, 72)
    assert requests == [(None, 0)]
    with Image.open(tasks[0]["input_image"]) as image:
        assert image.size == (100, 100)


def test_uncached_crop_returns_full_page_scratch_memory(tmp_path, monkeypatch):
    from pdffast import _raster

    released = []
    monkeypatch.setattr(_raster, "release_raster_memory", lambda: released.append(True))
    with pdfplumber.open(blank_pdf(tmp_path / "single.pdf")) as pdf:
        page = pdf.pages[0]
        with closing(_raster.render_page(page, 72)):
            assert not released
        with closing(_raster.render_page(page.crop((10, 20, 60, 50)), 72)) as image:
            assert len(released) == 1
            assert image.size == (50, 30)
            assert image.getpixel((0, 0)) == (255, 255, 255)

"""One page of pixels, local to a single renderer. pdfplumber still owns projection."""

import sys
from functools import cache
from threading import Lock

# PDFium is process-global, even for separate PDFs. Only native rendering
# needs exclusion. Cached PageImage projections below use PIL exclusively.
_pdfium_lock = Lock()


def _load_pressure_relief():
    if sys.platform != "darwin":
        return None
    try:
        import ctypes

        relief = ctypes.CDLL(None).malloc_zone_pressure_relief
        relief.argtypes = (ctypes.c_void_p, ctypes.c_size_t)
        relief.restype = ctypes.c_size_t
        return relief
    except (ImportError, AttributeError, OSError):
        return None


_pressure_relief = _load_pressure_relief()


def release_raster_memory() -> None:
    """macOS 可能把已释放的大块像素留在分配器中，直到下一轮推理。"""
    if _pressure_relief is not None:
        try:
            _pressure_relief(None, 0)
        except OSError:
            pass  # 回收提示不可用时仍由系统自行管理内存。


@cache
def _projection_type():
    # 纯文本路径无需导入 PIL 和 PDFium。仍由 pdfplumber 处理旋转和 CropBox。
    from pdfplumber.display import PageImage

    class PixelsOnly(PageImage):
        def reset(self):
            # 原方法创建等大的 annotated 副本与画笔，解析只读取 original。
            return self

    return PixelsOnly


def render_page(page, dpi: int, *, antialias: bool = False):
    with _pdfium_lock:
        image = _projection_type()(page, resolution=dpi, antialias=antialias).original
    if not page.is_original:
        # 单次裁剪绕过 PageRasterCache，整页缓冲已在投影后释放。
        release_raster_memory()
    return image


class PageRasterCache:
    def __init__(self):
        self._page = None
        self._settings = None
        self._original = None

    def close(self) -> None:
        if self._original is not None:
            self._original.close()
            self._original = None
            self._page = None
            release_raster_memory()

    def crop(self, page, clip, dpi: int, *, antialias: bool, reuse: bool = True):
        from pdfplumber import display

        cropped = page.crop(clip, strict=False)
        if self._page is not page or self._settings != (dpi, antialias):
            self.close()
            if not reuse:
                return render_page(cropped, dpi, antialias=antialias)
            with _pdfium_lock:
                self._original = display.get_page_image(
                    stream=page.pdf.stream, path=page.pdf.path, page_ix=page.page_number - 1,
                    resolution=dpi, password=page.pdf.password, antialias=antialias,
                )
            self._page = page
            self._settings = dpi, antialias
        image = _projection_type()(cropped, original=self._original, resolution=dpi).original
        # 覆盖整个 CropBox 时 pdfplumber 直接返回原图。调用方必须能独立关闭裁图。
        return image.copy() if image is self._original else image

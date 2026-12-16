"""One page of pixels, local to a single renderer. pdfplumber still owns projection."""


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

    def crop(self, page, clip, dpi: int, *, antialias: bool, reuse: bool = True):
        from pdfplumber import display

        cropped = page.crop(clip, strict=False)
        if self._page is not page or self._settings != (dpi, antialias):
            self.close()
            if not reuse:
                return cropped.to_image(resolution=dpi, antialias=antialias).original
            self._original = display.get_page_image(
                stream=page.pdf.stream, path=page.pdf.path, page_ix=page.page_number - 1,
                resolution=dpi, password=page.pdf.password, antialias=antialias,
            )
            self._page = page
            self._settings = dpi, antialias
        return display.PageImage(cropped, original=self._original, resolution=dpi).original

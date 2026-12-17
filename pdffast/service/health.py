"""Exercise the same PDF parser and renderer as /parse, without OCR or files."""
import logging
from contextlib import closing
from io import BytesIO

import pdfplumber

from pdffast._raster import render_page

# One 16 pt square page, solid black on the left and white on the right.
# No fonts, external resources or user content. The xref uses byte offsets.
_PROBE_PDF = (
    b"%PDF-1.4\n1 0 obj\n<< /Type /Catalog /Pages 2 0 R >>\nendobj\n"
    b"2 0 obj\n<< /Type /Pages /Kids [3 0 R] /Count 1 >>\nendobj\n"
    b"3 0 obj\n<< /Type /Page /Parent 2 0 R /MediaBox [0 0 16 16] "
    b"/Resources << >> /Contents 4 0 R >>\nendobj\n"
    b"4 0 obj\n<< /Length 13 >>\nstream\n0 0 8 16 re f\nendstream\nendobj\n"
    b"xref\n0 5\n0000000000 65535 f \n0000000009 00000 n \n0000000058 00000 n \n"
    b"0000000115 00000 n \n0000000217 00000 n \n"
    b"trailer\n<< /Root 1 0 R /Size 5 >>\nstartxref\n280\n%%EOF\n"
)


def check_renderer() -> bool:
    try:
        with BytesIO(_PROBE_PDF) as stream, pdfplumber.open(stream) as pdf:
            with closing(render_page(pdf.pages[0], 72)) as image:
                return (
                    image.size == (16, 16)
                    and image.getpixel((4, 8)) == (0, 0, 0)
                    and image.getpixel((12, 8)) == (255, 255, 255)
                )
    except Exception:
        logging.getLogger(__name__).exception("PDF render health check failed")
        return False

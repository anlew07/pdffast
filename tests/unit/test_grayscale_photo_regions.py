"""Dark photo panels still need OCR before they can be preserved as images."""

import math

import pytest
from PIL import Image, ImageDraw, ImageFilter, ImageFont

from pdffast.quality.gate_page import REGION_LARGE, REGION_MEDIUM, REGION_TINY_FRAGMENT
from pdffast.quality.gate_raster import (
    FINAL_REGION_ACTION_FALLBACK,
    _classify_raster_probe,
    _raster_metrics,
)


def _montage(columns=4, rows=2):
    # Generate shaded panels, never embed applicant data in a test fixture.
    w, h, gap = 96, 112, 8
    image = Image.new("L", (columns * (w + gap) - gap, rows * (h + gap) - gap), 255)
    for row in range(rows):
        for col in range(columns):
            panel = Image.new("L", (w, h))
            panel.putdata([
                round(12 + (150 - row * 16) * math.exp(-((x - 48 + col) / 30) ** 2 - ((y - 56) / 42) ** 2)
                      + 6 * math.sin(x * 0.8 + y * 0.7 + col))
                for y in range(h) for x in range(w)
            ])
            image.paste(panel, (col * (w + gap), row * (h + gap)))
    return image.convert("RGB")


def _decision(image, size=REGION_LARGE, clustered=False):
    metrics = _raster_metrics(ImageFilter, image)
    _, action, _, _, hints = _classify_raster_probe(metrics, size, clustered)
    return action, hints


@pytest.mark.parametrize("cols,rows,size", [(4, 2, REGION_LARGE), (2, 2, REGION_MEDIUM), (3, 3, REGION_LARGE)])
def test_dark_grayscale_panels_are_candidates_only_after_ocr(cols, rows, size):
    action, hints = _decision(_montage(cols, rows), size)
    assert action == FINAL_REGION_ACTION_FALLBACK
    assert hints["source_photo_candidate"]
    if rows == 2:
        assert hints["structure_like"]  # Dark panels trigger the long-line detector.


@pytest.mark.parametrize("kind", ["white_label", "black_label", "axes", "flat", "dots", "gradient"])
def test_one_data_panel_vetoes_photo_confirmation(kind):
    image = _montage(3, 3)
    draw = ImageDraw.Draw(image)
    if kind.endswith("_label"):
        draw.text((30, 44), "12.8", fill=kind.split("_")[0], font=ImageFont.load_default(size=18))
    elif kind == "axes":
        draw.line([(10, 8), (10, 98), (86, 98)], fill="white", width=2)
    else:
        draw.rectangle((0, 0, 95, 111), fill="#555555")
        if kind == "dots":
            for x in range(8, 92, 9):
                draw.ellipse((x, 30 + x // 2, x + 4, 34 + x // 2), fill="white")
        elif kind == "gradient":
            for y in range(112):
                draw.line((0, y, 95, y), fill=(y, y, y))
    action, hints = _decision(image)
    assert action == FINAL_REGION_ACTION_FALLBACK
    assert not hints["source_photo_candidate"]


@pytest.mark.parametrize("ink", ["white", "black", "#cccccc"])
@pytest.mark.parametrize("mark", ["scatter", "axes", "value"])
def test_data_marks_on_a_shaded_background_veto_photo_confirmation(ink, mark):
    image = _montage()
    draw = ImageDraw.Draw(image)
    if mark == "scatter":
        for x in range(9, 88, 12):
            y = 38 + x // 3
            draw.ellipse((x, y, x + 4, y + 4), fill=ink)
    elif mark == "axes":
        draw.line([(10, 8), (10, 98), (86, 98)], fill=ink, width=2)
    else:
        draw.text((30, 44), "12.8", fill=ink, font=ImageFont.load_default(size=14))
    action, hints = _decision(image)
    assert action == FINAL_REGION_ACTION_FALLBACK
    assert not hints["source_photo_candidate"]


def test_black_axes_in_dark_margins_veto_photo_confirmation():
    image = _montage()
    ImageDraw.Draw(image).line([(8, 6), (8, 102), (86, 102)], fill="black", width=3)
    action, hints = _decision(image)
    assert action == FINAL_REGION_ACTION_FALLBACK
    assert not hints["source_photo_candidate"]


def test_no_photo_confirmation_for_fragments_or_an_undivided_region():
    image = _montage()
    assert not _decision(image, clustered=True)[1]["source_photo_candidate"]
    assert not _decision(image, REGION_TINY_FRAGMENT)[1]["source_photo_candidate"]
    assert not _decision(image.crop((0, 0, 96, 112)))[1]["source_photo_candidate"]

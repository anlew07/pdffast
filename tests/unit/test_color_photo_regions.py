"""Regression for compact photos whose dark patches resemble structural rules."""

import pytest
from PIL import Image, ImageDraw, ImageFilter, ImageFont

from pdffast.quality.gate_page import REGION_LARGE, REGION_SMALL
from pdffast.quality.gate_raster import (
    FINAL_REGION_ACTION_FALLBACK,
    _classify_raster_probe,
    _raster_metrics,
)


def _shaded_portrait():
    # A continuously shaded subject and a dark jacket against a white background.
    image = Image.new("RGB", (96, 128), "white")
    for y in range(image.height):
        for x in range(image.width):
            if ((x - 47) / 32) ** 2 + ((y - 57) / 61) ** 2 < 1:
                level = 40 + x + y
            elif y > 86:
                level = 12 + x // 2 + y - 86
            else:
                continue
            image.putpixel((x, y), (min(255, level + 24), level, max(0, level - 36)))
    return image


def test_shaded_small_photo_is_a_candidate_but_still_goes_to_ocr():
    metrics = _raster_metrics(ImageFilter, _shaded_portrait())
    kind, action, _, _, hints = _classify_raster_probe(metrics, REGION_SMALL, False)
    assert hints["structure_like"]
    assert hints['source_photo_candidate'] is True
    assert action == FINAL_REGION_ACTION_FALLBACK


@pytest.mark.parametrize("geometry, clustered", [(REGION_LARGE, False), (REGION_SMALL, True)])
def test_new_photo_evidence_does_not_exempt_large_images_or_inline_fragments(geometry, clustered):
    metrics = _raster_metrics(ImageFilter, _shaded_portrait())
    _, action, _, _, hints = _classify_raster_probe(metrics, geometry, clustered)
    assert action == FINAL_REGION_ACTION_FALLBACK
    assert not hints.get('source_photo_candidate')


def test_annotated_color_chart_still_requires_recognition():
    image = _shaded_portrait()
    draw = ImageDraw.Draw(image)
    for y in range(10, 90, 16):
        draw.rectangle((4, y, 90, y + 12), fill="white")
        draw.text((5, y), "LOT 248", fill="black")
    metrics = _raster_metrics(ImageFilter, image)
    assert _classify_raster_probe(metrics, REGION_SMALL, False)[1] == FINAL_REGION_ACTION_FALLBACK


def test_gray_scanned_text_still_requires_recognition():
    image = Image.new("RGB", (96, 128), "white")
    draw = ImageDraw.Draw(image)
    for y in range(8, 116, 18):
        draw.text((5, y), "LOT 248", fill="black")
    metrics = _raster_metrics(ImageFilter, image)
    assert _classify_raster_probe(metrics, REGION_SMALL, False)[1] == FINAL_REGION_ACTION_FALLBACK


def test_smooth_color_cannot_replace_insufficient_photographic_evidence():
    metrics = _raster_metrics(ImageFilter, _shaded_portrait())
    # Dark flat graphics may trigger the same line detector as a photo.
    # The photo score before applying its line penalty must still qualify.
    metrics["photo_score"] = 0.15
    assert _classify_raster_probe(metrics, REGION_SMALL, False)[1] == FINAL_REGION_ACTION_FALLBACK

@pytest.mark.parametrize("label", ["LOT 248", "A1", "12", "III"])
@pytest.mark.parametrize("ink", ["black", "white"])
@pytest.mark.parametrize("size", [9, 16, 22])
def test_single_contrasting_label_on_photo_still_goes_to_ocr(ink, size, label):
    image = _shaded_portrait()
    ImageDraw.Draw(image).text((12, 95), label, font=ImageFont.load_default(size=size), fill=ink)
    metrics = _raster_metrics(ImageFilter, image)
    assert _classify_raster_probe(metrics, REGION_SMALL, False)[1] == FINAL_REGION_ACTION_FALLBACK

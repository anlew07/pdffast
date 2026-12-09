"""Regression coverage for PDF images split into horizontal strips."""
import pytest

from pdffast.quality.gate_inline import build_inline_raster_clusters
from pdffast.quality.gate_page import REGION_TINY_FRAGMENT


def box(left, top, right, bottom):
    return {"x0": left, "top": top, "x1": right, "bottom": bottom}


def strip(index, top, left=64):
    return {
        "region_type": "image", "region_id": f"image-{index}", "source_image_index": index,
        "classification": REGION_TINY_FRAGMENT, "bbox": box(left, top, left + 81, top + 11),
    }


def page_with_caption():
    return {
        "page_number": 1, "page_geometry": {"width": 600, "height": 840},
        "regions": [{"region_id": "caption", "region_type": "text",
                     "accounting_status": "ACCOUNTED_TEXT", "bbox": box(64, 136, 140, 250)}],
        "word_records": [
            {"bbox": box(64, 136, 90, 146), "accounting_status": "ACCOUNTED_TEXT"},
            {"bbox": box(92, 136, 139, 146), "accounting_status": "ACCOUNTED_TEXT"},
            {"bbox": box(64, 159, 139, 169), "accounting_status": "ACCOUNTED_TEXT"},
        ],
    }


def test_contiguous_pdf_image_strips_share_a_crop_with_the_full_adjacent_text_line():
    pieces = [strip(3, 102), strip(4, 113), strip(5, 124)]
    clusters = build_inline_raster_clusters(page_with_caption(), pieces[::-1])
    assert len(clusters) == 1
    group = clusters[0]
    assert group["member_region_ids"] == ["image-3", "image-4", "image-5"]
    assert group["context_region_ids"] == ["caption"]
    assert group["member_context_evidence"]["image-3"]["vertical_gap_pt"] == 23
    assert group["member_context_evidence"]["image-3"]["contiguous_image_strip"] is True
    assert group["member_context_evidence"]["image-5"]["vertical_gap_pt"] == 1
    crop = group["context_bbox"]
    assert crop["top"] <= 102 and 146 <= crop["bottom"] < 159


@pytest.mark.parametrize("extra", [strip(2, 89), strip(2, 91, left=60)])
def test_nearby_but_nonmatching_strip_is_not_swallowed(extra):
    pieces = [extra, strip(3, 102), strip(4, 113), strip(5, 124)]
    group, = build_inline_raster_clusters(page_with_caption(), pieces)
    assert "image-2" not in group["member_region_ids"]


def test_superimposed_duplicate_strips_are_not_all_assigned_to_one_crop():
    overlapping = [strip(3, 113), strip(4, 102), strip(5, 113), strip(6, 124)]
    groups = build_inline_raster_clusters(page_with_caption(), overlapping)
    assert not any({"image-3", "image-4", "image-5", "image-6"} <= set(group["member_region_ids"])
                   for group in groups)


def test_missing_strip_geometry_does_not_break_other_regions():
    broken = strip(2, 91)
    del broken["bbox"]
    group, = build_inline_raster_clusters(page_with_caption(), [broken, strip(3, 102), strip(4, 113), strip(5, 124)])
    assert group["member_region_ids"] == ["image-3", "image-4", "image-5"]

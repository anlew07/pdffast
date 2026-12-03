"""根据最终正文、表格和噪声来源记录原始词的去向。"""

from __future__ import annotations

import unicodedata
from collections import Counter, defaultdict
from difflib import SequenceMatcher
from typing import Any

from .evidence_common import (
    ACCOUNTED_FINAL_FLOW,
    ACCOUNTED_NOISE,
    ACCOUNTED_TABLE,
    ACCOUNTED_TEXT,
    UNACCOUNTED_NATIVE,
    bbox_intersection_area,
    bbox_matches,
    clean_text,
    extract_any_bbox,
    normalize_bbox,
    word_bbox,
)


def normalize_accounting_text(value: Any) -> str:
    """规范化匹配用文本，保留输出正文的原样。"""
    text = unicodedata.normalize("NFKC", str(value or "")).lower()
    return "".join(ch for ch in text if ch.isalnum())


def extract_text(item: dict[str, Any]) -> str:
    for key in (
        "table_text",
        "normalized_text",
        "text",
        "content",
        "plain_text",
        "markdown_text",
        "value",
    ):
        value = item.get(key)
        if isinstance(value, str) and value.strip():
            return clean_text(value)
    return ""


def index_final_flow_text_evidence(
    normalized: dict[str, Any],
) -> dict[int, list[dict[str, Any]]]:
    """按页索引最终段落和可见的已物化表格。跨页段落在各来源页建立索引。"""
    result: dict[int, list[dict[str, Any]]] = defaultdict(list)

    for index, record in enumerate(normalized.get("records", [])):
        if not isinstance(record, dict):
            continue

        record_type = str(record.get("record_type") or "")
        evidence_id = record.get("record_id") or f"normalized_record_{index:06d}"

        if record_type == "paragraph":
            text = extract_text(record)
            if not text:
                continue
            pages: list[int] = []
            for value in record.get("source_pages", []):
                try:
                    pages.append(int(value))
                except (TypeError, ValueError):
                    continue
            for page_number in sorted(set(pages)):
                result[page_number].append(
                    {
                        "source": "stage6.normalized_final_paragraph",
                        "evidence_id": evidence_id,
                        "record_type": record_type,
                        "text": text,
                        "normalized_text": normalize_accounting_text(text),
                        "bbox": None,
                    }
                )
            continue

        if record_type != "table_ref":
            continue

        # 已抑制的重复表格由正文段落表示，未解析的表格没有可用于归账的最终文本。
        visibility = str(record.get("effective_visibility") or "")
        materialization = str(record.get("materialization_status") or "")
        if visibility != "visible":
            continue
        if materialization not in {"materialized", "materialized_empty"}:
            continue

        text = str(record.get("table_text") or "").strip()
        if not text:
            continue

        try:
            page_number = int(record["source_page"])
        except (KeyError, TypeError, ValueError):
            continue

        result[page_number].append(
            {
                "source": "stage6.normalized_final_table",
                "evidence_id": evidence_id,
                "record_type": record_type,
                "source_table_index": record.get("source_table_index"),
                "text": text,
                "normalized_text": normalize_accounting_text(text),
                "bbox": extract_any_bbox(record),
            }
        )

    # 同页汇总用于匹配被相邻最终记录拆开的原始词。
    # 汇总没有几何信息，因此采用更严格的纯文本匹配。
    for page_number, items in list(result.items()):
        seen: set[tuple[str, str]] = set()
        deduped: list[dict[str, Any]] = []
        for item in items:
            key = (
                str(item.get("evidence_id") or ""),
                str(item.get("normalized_text") or ""),
            )
            if not key[1] or key in seen:
                continue
            seen.add(key)
            deduped.append(item)

        aggregate_text = " ".join(
            str(item.get("text") or "")
            for item in deduped
            if item.get("text")
        )
        if aggregate_text:
            deduped.append(
                {
                    "source": "stage6.normalized_final_page_aggregate",
                    "evidence_id": f"p{page_number:04d}_final_flow_aggregate",
                    "record_type": "page_aggregate",
                    "text": aggregate_text,
                    "normalized_text": normalize_accounting_text(aggregate_text),
                    "bbox": None,
                }
            )
        result[page_number] = deduped

    return result


def index_final_flow_word_ownership(
    normalized: dict[str, Any],
) -> dict[int, dict[int, dict[str, Any]]]:
    """按页索引最终段落引用的原始词，用于归账同时含正文和已排除噪声的词。"""
    result: dict[int, dict[int, dict[str, Any]]] = defaultdict(dict)

    for record_index, record in enumerate(normalized.get("records", [])):
        if not isinstance(record, dict):
            continue
        if str(record.get("record_type") or "") != "paragraph":
            continue

        evidence_id = record.get("record_id") or f"normalized_record_{record_index:06d}"
        fragments = record.get("source_fragment_geometry", [])
        if not isinstance(fragments, list):
            continue

        for fragment in fragments:
            if not isinstance(fragment, dict):
                continue
            try:
                page_number = int(fragment["page_number"])
            except (KeyError, TypeError, ValueError):
                continue
            bbox = normalize_bbox(fragment.get("bbox"))
            indices = fragment.get("source_word_indices", [])
            if not isinstance(indices, list):
                continue
            for value in indices:
                if not isinstance(value, int) or value < 0:
                    continue
                result[page_number][value] = {
                    "evidence_id": evidence_id,
                    "record_type": "paragraph",
                    "source": "stage6.normalized_final_paragraph_source_word",
                    "fragment_bbox": bbox,
                }

    return dict(result)


def index_final_table_bboxes(
    normalized: dict[str, Any],
) -> dict[int, list[dict[str, float]]]:
    """按页索引最终可见且已物化的表格边界框。"""
    result: dict[int, list[dict[str, float]]] = defaultdict(list)
    for record in normalized.get("records", []):
        if not isinstance(record, dict) or record.get("record_type") != "table_ref":
            continue
        if str(record.get("effective_visibility") or "") != "visible":
            continue
        if str(record.get("materialization_status") or "") not in {
            "materialized",
            "materialized_empty",
        }:
            continue
        bbox = extract_any_bbox(record)
        if bbox is None:
            continue
        try:
            page_number = int(record["source_page"])
        except (KeyError, TypeError, ValueError):
            continue
        result[page_number].append(bbox)
    return dict(result)


def sequence_match_stats(query: str, candidate: str) -> tuple[float, float]:
    matcher = SequenceMatcher(None, query, candidate, autojunk=False)
    ratio = matcher.ratio()
    matched = sum(block.size for block in matcher.get_matching_blocks())
    coverage = matched / len(query) if query else 0.0
    return ratio, coverage


def best_partial_sequence_match(query: str, candidate: str) -> dict[str, Any]:
    """在同页较长的候选文本内查找局部近似匹配。"""
    if not query or not candidate:
        return {"ratio": 0.0, "query_coverage": 0.0, "window": ""}

    if query in candidate:
        return {"ratio": 1.0, "query_coverage": 1.0, "window": query}

    qlen = len(query)
    if len(candidate) <= qlen + 2:
        ratio, coverage = sequence_match_stats(query, candidate)
        return {"ratio": ratio, "query_coverage": coverage, "window": candidate}

    # 以匹配片段为定位锚点，在各锚点附近尝试一组固定窗口。
    anchor_matcher = SequenceMatcher(None, query, candidate, autojunk=False)
    anchors = anchor_matcher.get_matching_blocks()
    shift_limit = min(8, max(2, qlen // 4))
    length_deltas = sorted({-4, -2, 0, 2, 4, max(-6, -(qlen // 5)), min(6, qlen // 5)})

    best = {"ratio": 0.0, "query_coverage": 0.0, "window": ""}
    for block in anchors:
        predicted_start = block.b - block.a
        for shift in range(-shift_limit, shift_limit + 1):
            start = max(0, predicted_start + shift)
            for delta in length_deltas:
                length = max(4, qlen + delta)
                end = min(len(candidate), start + length)
                if end - start < 4:
                    continue
                window = candidate[start:end]
                ratio, coverage = sequence_match_stats(query, window)
                if (ratio, coverage) > (best["ratio"], best["query_coverage"]):
                    best = {
                        "ratio": ratio,
                        "query_coverage": coverage,
                        "window": window,
                    }
    return best


def geometry_supports_final_flow_accounting(
    raw_bbox: dict[str, float] | None,
    evidence_bbox: dict[str, float] | None,
) -> bool:
    if raw_bbox is None or evidence_bbox is None:
        return False
    return (
        bbox_intersection_area(raw_bbox, evidence_bbox) > 0.0
        or bbox_matches(raw_bbox, evidence_bbox, min_coverage=0.20)
        or bbox_matches(evidence_bbox, raw_bbox, min_coverage=0.20)
    )


def match_raw_word_to_final_flow(
    raw_text: str,
    raw_bbox: dict[str, float] | None,
    evidence_items: list[dict[str, Any]],
) -> dict[str, Any] | None:
    """在最终机器文本流中查找原始词的来源。有几何证据时允许一定差异，纯文本匹配要求更高。"""
    query = normalize_accounting_text(raw_text)
    if len(query) < 6:
        return None

    best: dict[str, Any] | None = None

    for evidence in evidence_items:
        candidate = str(evidence.get("normalized_text") or "")
        if not candidate:
            continue

        stats = best_partial_sequence_match(query, candidate)
        geometry_support = geometry_supports_final_flow_accounting(raw_bbox, evidence.get("bbox"))

        qlen = len(query)
        if geometry_support:
            min_ratio = 0.88 if qlen < 8 else 0.82
            min_coverage = 0.82 if qlen < 8 else 0.78
        else:
            min_ratio = 0.96 if qlen < 8 else 0.92
            min_coverage = 0.90 if qlen < 8 else 0.86

        accepted = (
            stats["ratio"] >= min_ratio
            and stats["query_coverage"] >= min_coverage
        )
        candidate_result = {
            "accepted": accepted,
            "method": "stage6_final_flow_accounting",
            "evidence_source": evidence.get("source"),
            "evidence_id": evidence.get("evidence_id"),
            "record_type": evidence.get("record_type"),
            "similarity": round(float(stats["ratio"]), 6),
            "query_coverage": round(float(stats["query_coverage"]), 6),
            "geometry_support": geometry_support,
            "matched_text_preview": str(stats.get("window") or "")[:240],
        }

        if best is None or (
            candidate_result["accepted"],
            candidate_result["similarity"],
            candidate_result["query_coverage"],
        ) > (
            best["accepted"],
            best["similarity"],
            best["query_coverage"],
        ):
            best = candidate_result

    if best and best.get("accepted"):
        return best
    return None


def word_matches_exact_noise(word: dict[str, Any], occurrence: dict[str, Any]) -> bool:
    word_text = clean_text(word.get("text"))
    noise_text = clean_text(occurrence.get("text"))
    if not word_text or not noise_text or word_text != noise_text:
        return False
    return bbox_matches(word_bbox(word), occurrence.get("bbox"), min_coverage=0.45)


def account_words(
    raw_page: dict[str, Any],
    paragraphs: list[dict[str, Any]],
    layout_container_bboxes: list[dict[str, float]],
    data_table_bboxes: list[dict[str, float]],
    noise_occurrences: list[dict[str, Any]],
    excluded_noise_regions: list[dict[str, Any]],
    image_bboxes: list[dict[str, float]],
    stage6_final_evidence: list[dict[str, Any]],
    stage6_final_word_ownership: dict[int, dict[str, Any]],
) -> tuple[list[dict[str, Any]], dict[str, Any]]:
    paragraph_bboxes = [
        bbox for item in paragraphs
        if isinstance(item, dict)
        and (bbox := normalize_bbox(item.get("bbox"))) is not None
    ]

    words = raw_page.get("words", [])
    if not isinstance(words, list):
        words = []

    records: list[dict[str, Any]] = []
    counts: Counter[str] = Counter()
    unaccounted_inside_image = 0
    historical_residual_count = 0
    valid_count = 0

    for word_index, word in enumerate(words):
        if not isinstance(word, dict):
            continue
        text = clean_text(word.get("text"))
        bbox = word_bbox(word)
        if not text or bbox is None:
            continue

        valid_count += 1
        status: str
        source: str

        # 阅读顺序中明确排除的噪声块优先归账。
        if any(bbox_matches(bbox, item.get("bbox"), 0.55) for item in excluded_noise_regions):
            status = ACCOUNTED_NOISE
            source = "stage6.2_excluded_noise_block"

        # 自动去噪必须精确匹配文本，避免把水印框下的正文误判为噪声。
        elif any(word_matches_exact_noise(word, item) for item in noise_occurrences):
            status = ACCOUNTED_NOISE
            source = "stage6.1_auto_remove_exact_occurrence"

        # 最终段落代表原生正文。
        elif any(bbox_matches(bbox, pb, 0.50) for pb in paragraph_bboxes):
            status = ACCOUNTED_TEXT
            source = "stage6.3_final_paragraph"

        # 布局容器以原始提取文字为准，逻辑去重的原始词也有正文承接。
        elif any(bbox_matches(bbox, lb, 0.50) for lb in layout_container_bboxes):
            status = ACCOUNTED_TEXT
            source = "stage6.3_layout_container_authority"

        # 数据表区域内的原始词由最终表格记录承接。
        elif any(bbox_matches(bbox, tb, 0.50) for tb in data_table_bboxes):
            status = ACCOUNTED_TABLE
            source = "stage6.6_materialized_table"

        # 常规几何归账失败时，使用最终段落引用的原始词索引兜底。
        # 例如，混入水印字符的原始词在正文字符获保留后仍可按原始索引匹配。
        elif word_index in stage6_final_word_ownership:
            status = ACCOUNTED_FINAL_FLOW
            source = "stage6_final_flow_source_word_ownership"

        else:
            status = UNACCOUNTED_NATIVE
            source = "stage7_accounting_residual"

        initial_status = status
        initial_source = source

        final_flow_match: dict[str, Any] | None = None
        if status == UNACCOUNTED_NATIVE:
            historical_residual_count += 1
            final_flow_match = match_raw_word_to_final_flow(
                raw_text=text,
                raw_bbox=bbox,
                evidence_items=stage6_final_evidence,
            )
            if final_flow_match is not None:
                status = ACCOUNTED_FINAL_FLOW
                source = "stage6_final_flow_text_accounting"

        inside_image = any(bbox_matches(bbox, ib, 0.50) for ib in image_bboxes)
        if status == UNACCOUNTED_NATIVE and inside_image:
            unaccounted_inside_image += 1

        counts[status] += 1
        records.append(
            {
                "word_index": word_index,
                "text": text,
                "bbox": bbox,
                "accounting_status": status,
                "accounting_source": source,
                "initial_accounting_status": initial_status,
                "initial_accounting_source": initial_source,
                "final_flow_match": final_flow_match,
                "final_flow_word_ownership": stage6_final_word_ownership.get(word_index),
                "inside_image_region": inside_image,
            }
        )

    accounted_count = (
        counts[ACCOUNTED_TEXT]
        + counts[ACCOUNTED_TABLE]
        + counts[ACCOUNTED_NOISE]
        + counts[ACCOUNTED_FINAL_FLOW]
    )

    summary = {
        "valid_raw_word_count": valid_count,
        "accounted_text_word_count": counts[ACCOUNTED_TEXT],
        "accounted_table_word_count": counts[ACCOUNTED_TABLE],
        "accounted_noise_word_count": counts[ACCOUNTED_NOISE],
        "accounted_final_flow_word_count": counts[ACCOUNTED_FINAL_FLOW],
        "initial_residual_word_count": historical_residual_count,
        "unaccounted_native_word_count": counts[UNACCOUNTED_NATIVE],
        "unaccounted_native_inside_image_word_count": unaccounted_inside_image,
        "accounted_word_count": accounted_count,
        "native_word_accounting_ratio": (
            round(accounted_count / valid_count, 6) if valid_count else 1.0
        ),
        "note": "accounting ratio is provenance coverage, not a quality score",
    }

    return records, summary

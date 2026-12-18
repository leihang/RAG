"""文字内容门禁：按句覆盖率删句 / 超阈值拒答；数字硬门禁仍独立。"""

from __future__ import annotations

from types import SimpleNamespace

from ekbs.retrieval.faithfulness import (
    REFUSE_TEXT_EVIDENCE_MISSING,
    TEXT_EVIDENCE_COVER_THRESHOLD,
    TEXT_EVIDENCE_REFUSAL_ANSWER,
    TEXT_EVIDENCE_STRIP_REFUSE_RATIO,
    assess_text_evidence,
    sentence_supported,
    split_answer_sentences,
)
from ekbs.retrieval.pipeline import _number_evidence_gate


def _chunk(content: str, *, title: str = "手册", heading: str = "照明巡检") -> SimpleNamespace:
    return SimpleNamespace(content=content, doc_title=title, heading_path=heading)


def test_cover_threshold_constant() -> None:
    assert TEXT_EVIDENCE_COVER_THRESHOLD == 0.35
    assert TEXT_EVIDENCE_STRIP_REFUSE_RATIO == 0.6


def test_split_keeps_punctuation_and_skips_figure_footer() -> None:
    answer = (
        "巡检须先拍照后处理[1]。\n"
        "熄灯时间按期执行[1]。\n\n"
        "本回答可提取图片 2 张。需要时回复「发1张」。"
    )
    parts = split_answer_sentences(answer)
    assert len(parts) == 2
    assert parts[0].endswith("。") or "拍照" in parts[0]


def test_keeps_supported_prose() -> None:
    chunks = [
        _chunk("街区照明巡检路线要求12个重点点位、17张照片。过程对沿线照明进行检查，遵循先巡检后处理原则。")
    ]
    answer = "照明巡检路线要求重点点位拍照，并遵循先巡检后处理原则[1]。"
    report = assess_text_evidence(answer, chunks)
    assert report.ok is True
    assert report.stripped_sentences == []
    assert "先巡检后处理" in report.kept_answer


def test_strips_unsupported_sentence_but_keeps_rest() -> None:
    chunks = [
        _chunk("街区照明巡检路线要求重点点位拍照，遵循先巡检后处理原则。")
    ]
    answer = (
        "照明巡检应遵循先巡检后处理原则[1]。\n"
        "火星基地温室必须每日浇灌三次并记录氧气浓度[1]。\n"
        "重点点位需要拍照留存[1]。"
    )
    report = assess_text_evidence(answer, chunks)
    assert report.ok is True
    assert len(report.stripped_sentences) == 1
    assert "火星" in report.stripped_sentences[0]
    assert "先巡检后处理" in report.kept_answer
    assert "拍照" in report.kept_answer
    assert "火星" not in report.kept_answer


def test_refuses_when_mostly_unsupported() -> None:
    chunks = [_chunk("街区照明巡检路线要求重点点位拍照。")]
    answer = (
        "火星基地温室必须每日浇灌三次并记录氧气浓度[1]。\n"
        "深海潜艇电池舱禁止使用明火烹饪食物[1]。\n"
        "外太空行走前必须校准反物质推进器编号[1]。"
    )
    report = assess_text_evidence(answer, chunks)
    assert report.ok is False
    assert report.reason == REFUSE_TEXT_EVIDENCE_MISSING
    assert report.kept_answer == TEXT_EVIDENCE_REFUSAL_ANSWER
    assert report.strip_ratio >= TEXT_EVIDENCE_STRIP_REFUSE_RATIO


def test_paraphrase_not_false_positive() -> None:
    evidence = "要求12个重点点位17张照片全拍，过程对沿线照明进行检查，对故障点位进行处理。"
    chunks = [_chunk(evidence)]
    # 语序改写，关键词仍在证据中
    answer = "沿线照明要检查，故障点位要处理，重点点位照片要拍全[1]。"
    assert sentence_supported(answer, evidence) is True
    report = assess_text_evidence(answer, chunks)
    assert report.ok is True
    assert report.stripped_sentences == []


def test_preserves_figure_footer_when_stripping() -> None:
    chunks = [_chunk("照明巡检须先巡检后处理，重点点位需拍照。")]
    answer = (
        "照明巡检须先巡检后处理[1]。\n"
        "外星殖民条例要求每人携带反重力靴[1]。\n\n"
        "本回答可提取图片 2 张。需要时回复「发1张」。"
    )
    report = assess_text_evidence(answer, chunks)
    assert report.ok is True
    assert "本回答可提取图片" in report.kept_answer
    assert "外星" not in report.kept_answer


def test_number_hard_gate_still_blocks_invented_amount() -> None:
    """数字硬门禁回归：证据外金额仍应被 `_number_evidence_gate` 抓出。"""
    chunks = [
        SimpleNamespace(
            content="收费标准为每户每月 80 元。",
            doc_title="收费办法",
            heading_path="",
        )
    ]
    assert _number_evidence_gate("合计应收 960 元[1]", chunks) == ["960"]


def test_keeps_verified_meter_numbers_when_prose_is_stripped() -> None:
    chunks = [
        _chunk(
            "序号=198; 电表表号=1022637397; 电表位置=4#楼扩容2 | "
            "序号=199; 电表表号=1022637399; 电表位置=4#楼扩容2",
            heading="商铺电表台账",
        )
    ]
    answer = (
        "本次整理口径说明[1]。\n"
        "- 1022637397 [1]\n"
        "- 1022637399 [1]\n"
        "以上均为目标位置[1]。"
    )
    report = assess_text_evidence(answer, chunks)
    assert report.ok is True
    assert "1022637397" in report.kept_answer
    assert "1022637399" in report.kept_answer


def test_unverified_meter_numbers_do_not_rescue_stripped_answer() -> None:
    chunks = [_chunk("电表表号=1022637397; 电表位置=4#楼扩容2", heading="商铺电表台账")]
    answer = (
        "本次整理口径说明[1]。\n"
        "- 1022637397 [1]\n"
        "- 9999999999 [1]\n"
        "以上均为目标位置[1]。"
    )
    report = assess_text_evidence(answer, chunks)
    assert report.ok is False
    assert report.reason == REFUSE_TEXT_EVIDENCE_MISSING


def test_document_date_does_not_count_as_numeric_answer_payload() -> None:
    chunks = [_chunk("商铺电表台账版本=2026.11.8", heading="商铺电表台账")]
    answer = (
        "本次整理口径说明[1]。\n"
        "- 2026.11.8 [1]\n"
        "以上均为目标位置[1]。"
    )
    report = assess_text_evidence(answer, chunks)
    assert report.ok is False
    assert report.reason == REFUSE_TEXT_EVIDENCE_MISSING

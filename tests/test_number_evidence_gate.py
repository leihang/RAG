"""答案数字门禁：文档版本日期不得整段拒答。"""

from __future__ import annotations

from types import SimpleNamespace

from ekbs.retrieval.pipeline import _is_skippable_evidence_number, _number_evidence_gate


def test_skips_document_version_dates() -> None:
    assert _is_skippable_evidence_number("2026")
    assert _is_skippable_evidence_number("2026.11")
    assert _is_skippable_evidence_number("2026.11.8")
    assert _is_skippable_evidence_number("12")
    assert not _is_skippable_evidence_number("72852618")
    assert not _is_skippable_evidence_number("123456")


def test_gate_allows_handbook_date_even_if_only_in_title() -> None:
    chunks = [
        SimpleNamespace(
            content="街区照明巡检路线要求12个重点点位、17张照片。",
            doc_title="工作手册/示例物业物业工程部工作手册2026.11.8",
            heading_path="照明巡检",
        )
    ]
    answer = (
        "**依据**\n"
        "- 手册版本 2026.11[1]\n"
        "- 重点点位与拍照要求见正文[1]\n"
    )
    assert _number_evidence_gate(answer, chunks) == []


def test_gate_still_blocks_invented_amount() -> None:
    chunks = [
        SimpleNamespace(
            content="收费标准为每户每月 80 元。",
            doc_title="收费办法",
            heading_path="",
        )
    ]
    assert _number_evidence_gate("合计应收 960 元[1]", chunks) == ["960"]


def test_gate_ignores_code_appended_figure_footer() -> None:
    """代码追加的发图尾注不在核对域；LLM 正文里的编造数字仍要拦。"""
    chunks = [
        SimpleNamespace(
            content="街区照明巡检路线要求12个重点点位、17张照片。",
            doc_title="工作手册",
            heading_path="照明巡检",
        )
    ]
    # 仅尾注：不得触发门禁（尾注张数常为 ≥3 位时也不能误杀）
    assert (
        _number_evidence_gate(
            "重点点位与拍照要求见正文[1]。\n\n"
            "本回答可提取图片 128 张。需要时回复「发1张」「发3张」或「发全图」。",
            chunks,
        )
        == []
    )
    assert _number_evidence_gate(
        "合计应收 960 元[1]。\n\n本回答可提取图片 14 张。",
        [
            SimpleNamespace(
                content="收费标准为每户每月 80 元。",
                doc_title="收费办法",
                heading_path="",
            )
        ],
    ) == ["960"]

"""答案忠实度（生成侧防编造）—— 规则型支撑检查，不调用 LLM。

核对域（硬规则）：**只核对 LLM 产出的正文**。

* pipeline 顺序：``generate`` / 忠实度 / 数字·文字门禁 → 再拼通道尾注（发图提示等）。
* 代码追加的后缀不在核对域内；事后审计（哨兵等）若拿到「正文+尾注」整串，
  须先剥回 LLM 正文再抽 claim（``_peel_figure_footer``），而不是给代码文案写豁免清单。
* 模型自己写进正文的数字/叙述（含它抄错的图编号）仍按 claim 核对 —— 那是 LLM 内容。

目标（P0）：

1. **无引用不成溯源**：答案里没有 ``[n]`` 时，不得把全部候选块挂成 citations。
2. **数字/量词须落在资料里**：从答案抽出关键 claim，必须在入选分块原文中出现；
   否则记为 ``unsupported_claim``。
3. **文字按句门禁**（``assess_text_evidence``）：纯叙述句用汉字 bigram 覆盖率核对；
   无支撑句删除，删句比例过高或删空则拒答；逐项命中原文的数字/编号清单保留。

⚠️ 关于第 2 条的**判定强度**（实测教训）：比对必须容忍单位与格式化差异，否则
**表格类语料会把好答案整篇误杀** —— 见 ``_SPECIFIC_NUMBER_RE`` 的说明。
而且 ``unsupported_claim`` **不再等同"整答拒答"**（调用方按 ``mostly_unsupported``
决定是否硬拒）：归因差异可降级，整篇对不上才拒。

不做 NLI / 语义蕴含（成本高、难测）；先把「明显胡编数字 / 无依据叙述」挡掉。
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from decimal import Decimal, InvalidOperation
from typing import Sequence

#: 答案里的引用标记（与 pipeline._CITATION_RE 同口径）
_CITATION_RE = re.compile(r"\[(\d+)\]")

#: 百分比（用于「7.69% ↔ 0.0769」这类换算：表格里常把百分比存成小数）
_PERCENT_RE = re.compile(r"([0-9][0-9,]*(?:\.\d+)?)\s*[%％]")

#: 「够特异」的数字主体：带千分位、带小数点、或 ≥3 位整数。
#:
#: 为什么需要它：答案里的数字**带单位/经过格式化**，而资料里是**原始单元格值**。
#: 实测（`2026年7月能耗分析.xlsx`）：答案写「474.004万元」，表格单元格里是 `474.004`；
#: 答案写「7.69%」，单元格里是 `0.0769` 或 `7.69`。按整串子串比对必然全部失败，
#: 结果是**好答案被判"编造"**（实测 25 条 claim 里误杀 9 条）。
#:
#: 刻意**只取**这些够特异的形态：1~2 位整数（如「28万元」里的 28）在长文里几乎必中，
#: 拿它做匹配等于把校验放空 —— 那几条就让它留在 unsupported 里（配合降级策略不误杀整答）。
_SPECIFIC_NUMBER_RE = re.compile(r"\d{1,3}(?:,\d{3})+(?:\.\d+)?|\d+\.\d+|\d{3,}")

_UNITS = (
    r"天|日|年|月|周|小时|分钟|元|万元|亿元|%|％|页|条|款|项|章|节|次|人|名|份|篇|级"
)

#: 可核对 claim：带千分位/小数/≥2 位整数（可带单位）；单位数必须带单位
_CLAIM_RE = re.compile(
    rf"(?:"
    rf"\d{{1,3}}(?:,\d{{3}})+(?:\.\d+)?(?:\s*(?:{_UNITS}))?|"
    rf"\d+\.\d+(?:\s*(?:{_UNITS}))?|"
    rf"\d{{2,}}(?:\s*(?:{_UNITS}))?|"
    rf"[1-9]\s*(?:{_UNITS})"
    rf")"
)

REFUSE_MISSING_CITATION = "missing_citation"
REFUSE_UNSUPPORTED_CLAIM = "unsupported_claim"
REFUSE_CLAUSE_MISMATCH = "clause_mismatch"

#: 软降级的标记前缀（写进 ``AnswerResult.degraded``，供界面提示与审计分组）
DEGRADED_UNSUPPORTED = "unsupported_claim"

#: `unsupported` 占比达到该值、且 claim 数不少于下限时，**仍按拒答处理**：
#: 降级不等于放行 —— 归因差异（单位/千分位）可以容忍，"整篇数字都对不上"必须挡住。
UNSUPPORTED_REFUSE_RATIO = 0.6
UNSUPPORTED_REFUSE_MIN_CLAIMS = 3

#: 文字内容门禁：句内汉字 bigram 覆盖率阈值；删句比例达到该值则整答拒答。
TEXT_EVIDENCE_COVER_THRESHOLD = 0.35
TEXT_EVIDENCE_STRIP_REFUSE_RATIO = 0.6
REFUSE_TEXT_EVIDENCE_MISSING = "answer_text_evidence_missing"
TEXT_EVIDENCE_REFUSAL_ANSWER = (
    "资料中没有可核对的文字依据，已停止输出无支撑内容。"
)

#: 代码追加的发图尾注（非 LLM 正文）。事后审计剥掉它以恢复核对域。
_FIGURE_FOOTER_RE = re.compile(r"(?:\n|^)本回答可提取图片[\s\S]*\Z")
_HAN_RE = re.compile(r"[\u4e00-\u9fff]")
_SENTENCE_END_RE = re.compile(r"(?<=[。！？\n])")


@dataclass
class ClaimCheck:
    text: str
    supported: bool

    def as_dict(self) -> dict[str, object]:
        return {"text": self.text, "supported": self.supported}


@dataclass
class FaithfulnessReport:
    """调试台 / 审计用的忠实度报告。"""

    ok: bool
    cited_indices: list[int] = field(default_factory=list)
    claims: list[ClaimCheck] = field(default_factory=list)
    unsupported: list[str] = field(default_factory=list)
    reason: str = ""  # "" | missing_citation | unsupported_claim

    def as_dict(self) -> dict[str, object]:
        return {
            "ok": self.ok,
            "cited_indices": list(self.cited_indices),
            "claims": [c.as_dict() for c in self.claims],
            "unsupported": list(self.unsupported),
            "reason": self.reason,
        }


def cited_indices(answer: str) -> list[int]:
    """答案中出现的引用编号（去重、保序）。"""
    seen: set[int] = set()
    out: list[int] = []
    for match in _CITATION_RE.finditer(answer or ""):
        index = int(match.group(1))
        if index not in seen:
            seen.add(index)
            out.append(index)
    return out


def strip_citations(answer: str) -> str:
    return _CITATION_RE.sub("", answer or "")


def extract_claims(answer: str) -> list[str]:
    """从 **LLM 正文** 抽出待核对 claim（已去掉引用标记）。

    若传入串已含代码追加的发图尾注，先剥回 LLM 正文再抽；模型自己写的数字照常抽。
    """
    body, _footer = _peel_figure_footer(answer)
    text = strip_citations(body)
    found: list[str] = []
    seen: set[str] = set()
    for match in _CLAIM_RE.finditer(text):
        raw = match.group(0).strip()
        if not raw:
            continue
        key = re.sub(r"\s+", "", raw)
        if key in seen:
            continue
        seen.add(key)
        found.append(raw)
    return found


def build_evidence(chunks: Sequence[object]) -> str:
    """入选分块拼成可检索证据串（标题路径 + 正文）。"""
    parts: list[str] = []
    for chunk in chunks:
        heading = str(getattr(chunk, "heading_path", "") or "")
        content = str(getattr(chunk, "content", "") or "")
        title = str(getattr(chunk, "doc_title", "") or "")
        parts.append(f"{title}\n{heading}\n{content}")
    return "\n".join(parts)


def _plain(value: Decimal) -> str:
    """Decimal → 普通十进制字符串（去掉多余的 0 与科学计数法）。"""
    text = format(value.normalize(), "f")
    if "." in text:
        text = text.rstrip("0").rstrip(".")
    return text or "0"


def numeric_cores(claim: str) -> list[str]:
    """claim 里「够特异」的数字主体（含百分比的等价值），用于单位/格式无关的匹配。

    ``474.004万元`` → ``["474.004"]``；``7.69%`` → ``["7.69", "0.0769"]``；
    ``5,960,922度`` → ``["5960922"]``；``28万元`` → ``[]``（见 _SPECIFIC_NUMBER_RE 的说明）。
    """
    cores: list[str] = []
    for match in _SPECIFIC_NUMBER_RE.finditer(claim or ""):
        core = match.group(0).replace(",", "")
        if core and core not in cores:
            cores.append(core)
    for match in _PERCENT_RE.finditer(claim or ""):
        raw = match.group(1).replace(",", "")
        try:
            frac = Decimal(raw) / Decimal(100)
        except (InvalidOperation, ValueError, ArithmeticError):
            continue
        for candidate in (_plain(frac),):
            if candidate and candidate not in cores:
                cores.append(candidate)
    return cores


def claim_supported(claim: str, evidence: str) -> bool:
    """claim 归一化后是否**可被资料支撑**。

    三级判定（由严到宽）：

    1. 原串（去空白）子串 —— 最强；
    2. 去掉千分位后子串 —— 容忍 ``1,234`` ↔ ``1234``；
    3. **数字主体在资料里出现过** —— 容忍单位与格式化差异（``474.004万元`` ↔ ``474.004``、
       ``7.69%`` ↔ ``0.0769``）。第 3 级只看"够特异"的数字，见 _SPECIFIC_NUMBER_RE。
    """
    needle = re.sub(r"\s+", "", claim)
    hay = re.sub(r"\s+", "", evidence or "")
    if not needle:
        return True
    if needle in hay:
        return True
    compact = needle.replace(",", "")
    hay_nocomma = hay.replace(",", "")
    if compact != needle and compact in hay_nocomma:
        return True
    return any(core in hay_nocomma for core in numeric_cores(claim))


#: markdown 表分隔行（``| --- | --- |``）
_MD_SEP_CELL_RE = re.compile(r"^:?-{3,}:?$")
#: 答案表里的占位空值（表号列写「—」之类）
_TABLE_CELL_PLACEHOLDERS = frozenset({"", "—", "-", "–", "n/a", "N/A", "无", "空", "/"})
_TABLE_CELL_FOOTNOTE = "以下行未能逐列核对"


def _parse_markdown_table(answer: str) -> tuple[list[str], list[list[str]], list[str]]:
    """抽出首张 markdown 表的表头、数据行，以及各数据行原始行文本（用于回写）。"""
    headers: list[str] = []
    rows: list[list[str]] = []
    raw_lines: list[str] = []
    for line in (answer or "").splitlines():
        stripped = line.strip()
        if not stripped.startswith("|"):
            if headers:
                break
            continue
        cells = [c.strip() for c in stripped.strip("|").split("|")]
        if cells and all(_MD_SEP_CELL_RE.fullmatch(re.sub(r"\s+", "", c) or "") for c in cells):
            continue
        if not headers:
            headers = cells
            continue
        rows.append(cells)
        raw_lines.append(line)
    return headers, rows, raw_lines


def _evidence_line_supports_cell(col: str, value: str, evidence: str) -> bool:
    """单元格值须与列名出现在同一条证据行（tidy ``列=值`` 或同排文本）。"""
    col = (col or "").strip()
    value = (value or "").strip()
    if not col or value in _TABLE_CELL_PLACEHOLDERS:
        return False
    col_compact = re.sub(r"\s+", "", col)
    val_compact = re.sub(r"\s+", "", value)
    for line in (evidence or "").splitlines():
        line_compact = re.sub(r"\s+", "", line)
        if val_compact not in line_compact:
            continue
        if col_compact in line_compact:
            return True
        if f"{col}=" in line or f"{col}：" in line or f"{col}:" in line:
            return True
    return False


def table_cell_support(answer: str, evidence: str) -> tuple[str, list[int]]:
    """逐列核对答案 markdown 表；对不上的行标 ``?`` 并加脚注。

    返回 ``(annotated_answer, bad_row_indices)``。无表 / 全过则原文不变。
    **只告警不拒答**——调用方拼进答案与 degraded，不改 ``refused``。
    """
    headers, rows, raw_lines = _parse_markdown_table(answer)
    if not headers or not rows:
        return answer or "", []
    bad: list[int] = []
    for idx, row in enumerate(rows):
        ok = True
        for col_i, col in enumerate(headers):
            cell = row[col_i] if col_i < len(row) else ""
            if not _evidence_line_supports_cell(col, cell, evidence):
                ok = False
                break
        if not ok:
            bad.append(idx)
    if not bad:
        return answer or "", []
    bad_set = set(bad)
    out_lines = (answer or "").splitlines()
    # 按原始行文本回写 ? —— 只改表数据行
    rewrite: dict[str, str] = {}
    for idx, raw in enumerate(raw_lines):
        if idx not in bad_set:
            continue
        stripped = raw.rstrip()
        if stripped.endswith("|"):
            rewrite[raw] = f"{stripped} ? |" if not stripped.endswith("? |") else stripped
        else:
            rewrite[raw] = f"{stripped} ?"
    new_lines = [rewrite.get(line, line) for line in out_lines]
    annotated = "\n".join(new_lines)
    if _TABLE_CELL_FOOTNOTE not in annotated:
        annotated = f"{annotated.rstrip()}\n\n{_TABLE_CELL_FOOTNOTE}"
    return annotated, bad


#: 编号类整词（与 FTS 自动词典同口径）：答案里出现时是**强证据线索**
_CODE_TOKEN_RE = re.compile(r"[A-Za-z0-9]{2,}(?:[-/][A-Za-z0-9]+){1,}")


def answer_needles(answer: str) -> list[str]:
    """从答案抽「足够特异」的证据线索：编号类整词 + 特异数字。

    普通词（人名、「编制人」等）会命中一堆块，不能用来定位；编号与 ≥3 位/带小数的
    数字才足以判断"是哪一块支撑了这句话"。
    """
    text = strip_citations(answer)
    needles: list[str] = []
    for match in _CODE_TOKEN_RE.finditer(text):
        token = match.group(0)
        if token and token not in needles:
            needles.append(token)
    for match in _SPECIFIC_NUMBER_RE.finditer(text):
        core = match.group(0).replace(",", "")
        if core and core not in needles:
            needles.append(core)
    return needles


def supporting_chunk_indices(answer: str, chunks: Sequence[object]) -> list[int]:
    """答案没标 ``[n]`` 时，反查**真正支撑它的分块**（1 基下标，去重保序）。

    只在上层确认「所有 claim 都被资料支撑、只是漏了引用标记」后调用：
    这时按答案里的编号/特异数字反查分块并补上引用，比整篇拒答更合理
    （实测「拆除作业指导书的编号？」被 ``missing_citation`` 误拒，
    而编号确实就在「文件信息」块里）。
    """
    needles = answer_needles(answer)
    if not needles:
        return []
    indices: list[int] = []
    for index, chunk in enumerate(chunks, start=1):
        evidence = re.sub(r"\s+", "", build_evidence([chunk]))
        if any(re.sub(r"\s+", "", needle) in evidence for needle in needles):
            indices.append(index)
    return indices[:3]


def mostly_unsupported(report: FaithfulnessReport) -> bool:
    """`unsupported` 占比是否高到"不该放行"（整篇数字对不上 = 大概是编的）。"""
    total = len(report.claims)
    if total < UNSUPPORTED_REFUSE_MIN_CLAIMS:
        return False
    return (len(report.unsupported) / total) >= UNSUPPORTED_REFUSE_RATIO


@dataclass
class TextEvidenceReport:
    """散文按句文字门禁结果。"""

    ok: bool
    kept_answer: str
    stripped_sentences: list[str] = field(default_factory=list)
    strip_ratio: float = 0.0
    reason: str = ""

    def as_dict(self) -> dict[str, object]:
        return {
            "ok": self.ok,
            "kept_answer": self.kept_answer,
            "stripped_sentences": list(self.stripped_sentences),
            "strip_ratio": self.strip_ratio,
            "reason": self.reason,
        }


def _peel_figure_footer(answer: str) -> tuple[str, str]:
    """拆出代码追加的发图尾注；返回 ``(LLM正文, 尾注)``。

    门禁核对域是 LLM 正文；尾注只服务通道交互，不进 claim / 数字门禁。
    """
    text = answer or ""
    match = _FIGURE_FOOTER_RE.search(text)
    if not match:
        return text, ""
    return text[: match.start()], text[match.start() :]


def _han_text(text: str) -> str:
    return "".join(_HAN_RE.findall(text or ""))


def _han_bigrams(text: str) -> list[str]:
    chars = _han_text(text)
    if len(chars) < 2:
        return []
    return [chars[i : i + 2] for i in range(len(chars) - 1)]


def split_answer_sentences(answer: str) -> list[str]:
    """按 ``。！？\\n`` 分句；保留尾标点；过滤空段。"""
    body, _footer = _peel_figure_footer(answer)
    text = body or ""
    if not text.strip():
        return []
    parts = _SENTENCE_END_RE.split(text)
    out: list[str] = []
    for part in parts:
        piece = part.strip()
        if piece:
            out.append(piece)
    return out


def _is_skippable_text_sentence(sentence: str) -> bool:
    """过短 / 纯 Markdown 装饰 / 几乎无汉字 → 不参与文字门禁（默认保留）。"""
    plain = strip_citations(sentence)
    # 去掉常见 markdown 标记后再数汉字
    cleaned = re.sub(r"[*_#>`\-\[\]()（）|：:，,、；;．.\s\d]+", "", plain)
    han = _han_text(cleaned)
    if len(han) < 4:
        return True
    # 纯标题符号堆砌（去掉 markdown 后仍极短）
    return bool(len(han) <= 6 and re.fullmatch(r"[*#\-\s]+.*", plain.strip() or ""))


def sentence_supported(
    sentence: str,
    evidence: str,
    *,
    threshold: float = TEXT_EVIDENCE_COVER_THRESHOLD,
) -> bool:
    """句内汉字 bigram 在证据中的覆盖率是否 ≥ 阈值。

    几乎无汉字内容词的句子视为通过（数字门禁另管数字；避免重复误杀）。
    """
    plain = strip_citations(sentence)
    if _is_skippable_text_sentence(plain):
        return True
    bigrams = _han_bigrams(plain)
    if not bigrams:
        return True
    hay = re.sub(r"\s+", "", evidence or "")
    if not hay:
        return False
    unique = list(dict.fromkeys(bigrams))
    hit = sum(1 for bg in unique if bg in hay)
    return (hit / len(unique)) >= threshold


def _evidence_for_text_gate(answer: str, chunks: Sequence[object]) -> str:
    """优先用被 ``[n]`` 引用的块；无引用则用全部入选块。"""
    indices = cited_indices(answer)
    if indices:
        selected: list[object] = []
        for index in indices:
            if 1 <= index <= len(chunks):
                selected.append(chunks[index - 1])
        if selected:
            return build_evidence(selected)
    return build_evidence(chunks)


def _has_substantive_prose(text: str) -> bool:
    """剩余正文是否还有实质汉字叙述（不只是符号/短标题）。"""
    return len(_han_text(strip_citations(text))) >= 8


def _has_supported_numeric_payload(text: str, evidence: str) -> bool:
    needles = [
        needle
        for needle in answer_needles(text)
        if not re.fullmatch(r"(?:19|20)\d{2}[./-]\d{1,2}(?:[./-]\d{1,2})?", needle)
    ]
    if not needles or "未找到可靠依据" in text:
        return False
    hay = re.sub(r"[\s,，]", "", evidence or "")
    return all(re.sub(r"[\s,，]", "", needle) in hay for needle in needles)


def assess_text_evidence(
    answer: str,
    chunks: Sequence[object],
    *,
    cover_threshold: float = TEXT_EVIDENCE_COVER_THRESHOLD,
    strip_refuse_ratio: float = TEXT_EVIDENCE_STRIP_REFUSE_RATIO,
) -> TextEvidenceReport:
    """散文按句文字门禁：删无支撑句；删太多或删空则拒答，已核实数字清单除外。"""
    raw = answer or ""
    body, footer = _peel_figure_footer(raw)
    if not body.strip():
        return TextEvidenceReport(ok=True, kept_answer=raw)

    evidence = _evidence_for_text_gate(raw, chunks)
    sentences = split_answer_sentences(body)
    if not sentences:
        return TextEvidenceReport(ok=True, kept_answer=raw)

    kept: list[str] = []
    stripped: list[str] = []
    evaluated = 0
    for sentence in sentences:
        if _is_skippable_text_sentence(sentence):
            kept.append(sentence)
            continue
        evaluated += 1
        if sentence_supported(sentence, evidence, threshold=cover_threshold):
            kept.append(sentence)
        else:
            stripped.append(sentence)

    strip_ratio = (len(stripped) / evaluated) if evaluated else 0.0
    # 重建：句间用换行连接，避免把列表答案粘成一段。
    kept_body = "\n".join(kept).strip()
    kept_answer = f"{kept_body}{footer}" if kept_body else footer.strip()

    # 表号/编号的提取结果不需要散文覆盖率再次背书，但每个特异数字仍须命中原文。
    has_numeric_payload = _has_supported_numeric_payload(kept_body, evidence)
    if evaluated and not has_numeric_payload and (
        strip_ratio >= strip_refuse_ratio or not _has_substantive_prose(kept_body)
    ):
        return TextEvidenceReport(
            ok=False,
            kept_answer=TEXT_EVIDENCE_REFUSAL_ANSWER,
            stripped_sentences=stripped,
            strip_ratio=strip_ratio,
            reason=REFUSE_TEXT_EVIDENCE_MISSING,
        )
    return TextEvidenceReport(
        ok=True,
        kept_answer=kept_answer if kept_answer else raw,
        stripped_sentences=stripped,
        strip_ratio=strip_ratio,
        reason="",
    )


def assess_faithfulness(answer: str, chunks: Sequence[object]) -> FaithfulnessReport:
    """对 **LLM 正文** 做规则型忠实度评估。

    * 无 ``[n]`` 且答案非空 → ``reason=missing_citation``，``ok=False``
    * 有 claim 不在证据中 → ``reason=unsupported_claim``，``ok=False``
    * 其余 → ``ok=True``

    代码追加的发图尾注先剥掉再评；模型写进正文的内容一律按 claim 核对。
    """
    body, _footer = _peel_figure_footer(answer)
    text = body.strip()
    indices = cited_indices(text)
    evidence = build_evidence(chunks)
    claims_raw = extract_claims(text)
    checks = [
        ClaimCheck(text=c, supported=claim_supported(c, evidence)) for c in claims_raw
    ]
    unsupported = [c.text for c in checks if not c.supported]

    if not text:
        return FaithfulnessReport(ok=True, cited_indices=indices, claims=checks)

    if not indices:
        return FaithfulnessReport(
            ok=False,
            cited_indices=[],
            claims=checks,
            unsupported=unsupported,
            reason=REFUSE_MISSING_CITATION,
        )
    if unsupported:
        return FaithfulnessReport(
            ok=False,
            cited_indices=indices,
            claims=checks,
            unsupported=unsupported,
            reason=REFUSE_UNSUPPORTED_CLAIM,
        )
    return FaithfulnessReport(
        ok=True, cited_indices=indices, claims=checks, unsupported=[]
    )


_CLAUSE_RE = re.compile(
    r"第\s*([0-9]+|[一二三四五六七八九十百千零〇两]+)\s*([章节条款项])"
)
_CN_DIGIT = {
    "零": 0, "〇": 0, "一": 1, "二": 2, "两": 2, "三": 3, "四": 4,
    "五": 5, "六": 6, "七": 7, "八": 8, "九": 9,
}


def _cn_to_int(text: str) -> int | None:
    """条款序号：阿拉伯数字或常见中文数字（到千）。"""
    raw = (text or "").strip()
    if not raw:
        return None
    if raw.isdigit():
        return int(raw)
    total = 0
    pending = 0
    seen = False
    for ch in raw:
        if ch in _CN_DIGIT:
            pending = _CN_DIGIT[ch]
            seen = True
            continue
        unit = {"十": 10, "百": 100, "千": 1000}.get(ch)
        if unit is None:
            return None
        total += (pending or 1) * unit
        pending = 0
        seen = True
    if not seen:
        return None
    return total + pending


def _clause_keys(text: str) -> set[tuple[str, int]]:
    keys: set[tuple[str, int]] = set()
    for match in _CLAUSE_RE.finditer(text or ""):
        number = _cn_to_int(match.group(1))
        if number is None:
            continue
        keys.add((match.group(2), number))
    return keys


def clause_mismatches(answer: str, chunks: Sequence[object]) -> list[str]:
    """答案里写出的「第X章/节/条/款/项」若不在所引用块的**证据**里，列出来。

    没写条款号则通过。写了就必须能在被 ``[n]`` 点到的块里找到同一个序号
    （``第五条`` 与 ``第5条`` 视为同一条）。

    证据 = ``heading_path`` **+ 正文**：分块按 token 聚合后，一个块可能覆盖多条条款
    （标题行补在正文里），此时条号只出现在正文、不在块标题路径里 —— 只查标题会把
    正确的条款引用误判成幻觉。反过来，正文里没有的条号仍然照拒。
    """
    mentions = _clause_keys(strip_citations(answer))
    if not mentions:
        return []
    indices = cited_indices(answer)
    allowed: set[tuple[str, int]] = set()
    for index in indices:
        if not 1 <= index <= len(chunks):
            continue
        chunk = chunks[index - 1]
        allowed |= _clause_keys(str(getattr(chunk, "heading_path", "") or ""))
        allowed |= _clause_keys(str(getattr(chunk, "content", "") or ""))
    bad = sorted(mentions - allowed)
    return [f"第{number}{kind}" for kind, number in bad]

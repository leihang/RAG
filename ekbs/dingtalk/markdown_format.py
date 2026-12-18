"""钉钉 ``sampleMarkdown`` 子集排版。

官方消息类型说明（`sampleMarkdown`）：
https://open.dingtalk.com/document/development/robot-message-type

支持：一至六级标题、引用 ``>``、加粗/斜体、链接、图片、有序/无序列表；
换行建议 ``\\n`` 前后各加 2 个空格（软换行）。

不支持：管道表、代码围栏、水平线 ``---``、HTML。管道表在进入本函数前
应已转成栏目明示块（见 ``markdown_tables_to_labeled_blocks``）。
"""

from __future__ import annotations

import re

_BRACKET_HEADING_RE = re.compile(r"^【([^】]+)】\s*$")
_SECTION_PLAIN_RE = re.compile(
    r"^(参考资料|你可以接着问|你可以试试问|直接发送文字)[：:]\s*$"
)
#: 段落下多行易在钉钉里粘成横排，收成无序列表竖排
_SUGGESTION_SECTION_TITLES = frozenset({"你可以接着问", "你可以试试问"})
_NUM_PREFIX_RE = re.compile(r"^\d+\.\s+")
_CITE_LINE_RE = re.compile(r"^\[(\d+)\]\s+(.+)$")
#: 入库 table 分片（``table_serialize``）常见形态，钉钉需竖排/列表化
_TABLE_CHUNK_META_RE = re.compile(r"^(表名|核心实体|表格形态):\s*(.+)$")
_TABLE_HEADER_RE = re.compile(r"^相关表头:\s*(.+)$")
#: 制度/说明书常见的「一、二、…」小节（句末 [n] 为生成侧引用角标，标题上剥掉）
_CN_SECTION_HEADING_RE = re.compile(
    r"^([一二三四五六七八九十百千]+、.+?)(?:\[(\d+)\])?\s*$"
)
_GLUED_CN_SECTION_RE = re.compile(
    r"(?<=[。；!！?？\.\]）)》\s])([一二三四五六七八九十百千]+、)"
)
_ORDERED_STEP_RE = re.compile(r"^(\d+)\.\s+(\*\*[^*]+\*\*)\s*[:：]?\s*(.*)$")
_BARE_BULLET_RE = re.compile(r"^[-*]\s*$")
_FENCE_RE = re.compile(r"^```")
_HR_RE = re.compile(r"^\s*-{3,}\s*$")
_HTML_RE = re.compile(r"</?[a-zA-Z][^>]*>")
_BOLD_ITALIC_RE = re.compile(r"\*\*(.+?)\*\*|\*(.+?)\*")


def format_for_sample_markdown(text: str) -> str:  # noqa: C901
    """把答案收成钉钉 ``sampleMarkdown`` 可稳定渲染的子集。"""
    from ekbs.retrieval.answer_table_format import markdown_tables_to_labeled_blocks

    body = markdown_tables_to_labeled_blocks(str(text or ""))
    body = _split_glued_cn_section_headings(body)
    body = _break_trailing_cn_section_on_line(body)
    if "相关表头:" in body:
        body = _preformat_table_chunk_body(body)
    lines = [_HTML_RE.sub("", ln.rstrip()) for ln in body.splitlines()]
    lines = _merge_bare_bullet_lines(lines)
    lines = _strip_fences_and_hrs(lines)

    out: list[str] = []
    index = 0
    while index < len(lines):
        raw = lines[index]
        stripped = raw.strip()
        if not stripped:
            if out and out[-1] != "":
                out.append("")
            index += 1
            continue
        # 光杆 ATX（### / ####）钉钉当空标题，气泡高度容易算错
        if re.fullmatch(r"#{1,6}", stripped):
            index += 1
            continue

        bracket = _BRACKET_HEADING_RE.match(stripped)
        if bracket:
            _ensure_blank_before_block(out)
            out.append(f"#### {bracket.group(1).strip()}")
            index += 1
            # 紧随的 key：value 行用软换行收成一块，避免钉钉合成一段
            kv_block: list[str] = []
            while index < len(lines):
                nxt = lines[index].strip()
                if not nxt:
                    break
                if (
                    _BRACKET_HEADING_RE.match(nxt)
                    or _SECTION_PLAIN_RE.match(nxt)
                    or nxt.startswith("#")
                    or nxt.startswith("- ")
                    or nxt.startswith("> ")
                    or _CITE_LINE_RE.match(nxt)
                    or re.match(r"^\d+\.\s+", nxt)
                ):
                    break
                kv_block.append(nxt)
                index += 1
            if kv_block:
                out.extend(_soft_break_lines(kv_block))
            continue

        section = _SECTION_PLAIN_RE.match(stripped)
        if section:
            title = section.group(1)
            _ensure_blank_before_block(out)
            out.append(f"### {title}")
            index += 1
            if title in _SUGGESTION_SECTION_TITLES:
                while index < len(lines):
                    nxt = lines[index].strip()
                    if not nxt:
                        index += 1
                        break
                    if (
                        _SECTION_PLAIN_RE.match(nxt)
                        or _BRACKET_HEADING_RE.match(nxt)
                        or nxt.startswith("#")
                        or _CITE_LINE_RE.match(nxt)
                    ):
                        break
                    line = _NUM_PREFIX_RE.sub("", nxt).strip()
                    if line:
                        out.append(f"- {line}")
                    index += 1
            continue

        cite = _CITE_LINE_RE.match(stripped)
        if cite:
            # 引用改无序列表，和正文 [n] 角标对应，列表在钉钉里更易扫
            out.append(f"- **[{cite.group(1)}]** {cite.group(2).strip()}")
            index += 1
            continue

        if _HR_RE.match(stripped):
            if out and out[-1] != "":
                out.append("")
            index += 1
            continue

        cn_sec = _CN_SECTION_HEADING_RE.match(stripped)
        if cn_sec:
            _ensure_blank_before_block(out)
            out.append(f"#### {cn_sec.group(1).strip()}")
            index += 1
            continue

        if stripped.startswith("· "):
            out.append(f"- {stripped[2:].strip()}")
            index += 1
            continue

        if stripped.startswith("- ") and stripped != "- ":
            out.append(stripped)
            index += 1
            continue

        step = _ORDERED_STEP_RE.match(stripped)
        if step:
            _ensure_blank_before_ordered_step(out)
            title = step.group(2).strip("*").strip()
            body = step.group(3).strip()
            _ensure_blank_before_block(out)
            out.append(f"#### {step.group(1)}. {title}")
            if body:
                out.append(body)
            index += 1
            continue

        if _NUM_PREFIX_RE.match(stripped):
            _ensure_blank_before_ordered_step(out)
            out.append(stripped)
            index += 1
            continue

        out.append(stripped)
        index += 1

    return _collapse_blank_lines(out).strip()


def format_for_dingtalk_plain(text: str) -> str:
    """``sampleText`` 出口：先走 Markdown 规范化，再剥标记为竖排纯文本。

    部分钉钉客户端对 ``sampleMarkdown`` 的无序列表渲染异常（空 ``-`` 行、粘连段落）；
    debug / ``format_mode=plain`` 时走本函数。
    """
    md = format_for_sample_markdown(text or "")
    out: list[str] = []
    link_re = re.compile(r"\[([^\]]+)\]\([^)]+\)")
    for line in md.splitlines():
        stripped = line.strip()
        if not stripped:
            if out and out[-1] != "":
                out.append("")
            continue
        if stripped.startswith("#### "):
            _ensure_blank_before_block(out)
            out.append(f"【{stripped[5:].strip()}】")
            continue
        if stripped.startswith("### "):
            _ensure_blank_before_block(out)
            out.append(f"■ {stripped[4:].strip()}")
            continue
        if stripped.startswith("- "):
            out.append(f"· {stripped[2:].strip()}")
            continue
        plain = link_re.sub(r"\1", stripped)
        plain = _BOLD_ITALIC_RE.sub(lambda m: m.group(1) or m.group(2) or "", plain)
        plain = plain.replace("**", "").replace("*", "").strip()
        if plain:
            out.append(plain)
    return _collapse_blank_lines(out).strip()


def markdown_preview_title(text: str, *, fallback: str = "知识库回答") -> str:
    """``title`` 是会话列表首屏透出文案，取首行并去掉 Markdown 标记。"""
    for line in (text or "").splitlines():
        cleaned = line.strip().lstrip("#").strip()
        if not cleaned:
            continue
        cleaned = _BOLD_ITALIC_RE.sub(
            lambda m: m.group(1) or m.group(2) or "", cleaned
        )
        cleaned = cleaned.strip()
        if cleaned:
            return cleaned[:40] + ("…" if len(cleaned) > 40 else "")
    return fallback


_ATX_HEADING_RE = re.compile(r"^#{1,6}\s+\S")


def _split_glued_cn_section_headings(text: str) -> str:
    """``…。[1]。 二、温度`` → 段前换行，避免小节标题粘在上一句后面。

    环视含空白：``。 二、`` 要拆。但 ``### 一、操作`` 的空格也会命中，
    会拆成空 ``###`` + ``一、…``——钉钉 sampleMarkdown 气泡高度算矮，
    拖窗口才露出全文。ATX 标题行整行跳过。
    """
    out: list[str] = []
    for line in (text or "").splitlines():
        if _ATX_HEADING_RE.match(line.strip()):
            out.append(line)
            continue
        out.append(_GLUED_CN_SECTION_RE.sub(r"\n\n\1", line))
    return "\n".join(out)


def _break_trailing_cn_section_on_line(text: str) -> str:
    """导语与 ``一、审批要求`` 挤在同一行时拆开（钉钉否则把条款粘进首段）。"""
    out: list[str] = []
    for line in (text or "").splitlines():
        stripped = line.strip()
        if (
            not stripped
            or _CN_SECTION_HEADING_RE.match(stripped)
            or _ATX_HEADING_RE.match(stripped)
        ):
            out.append(line)
            continue
        matched = re.match(
            r"^(.{8,}?)([一二三四五六七八九十百千]+、.{2,40})\s*$",
            stripped,
        )
        if matched and not matched.group(1).rstrip().endswith("、"):
            prefix = matched.group(1).rstrip()
            # 前缀只剩空 ATX 标记时不要拆（否则又冒出光杆 ###）
            if re.fullmatch(r"#{1,6}", prefix):
                out.append(line)
                continue
            out.append(prefix)
            out.append("")
            out.append(matched.group(2).strip())
            continue
        out.append(line)
    return "\n".join(out)


def _ensure_blank_before_ordered_step(out: list[str]) -> None:
    """无序列表后直接接 ``1.`` 时钉钉易错位缩进，中间强制空行。"""
    if not out:
        return
    if out[-1].startswith("- "):
        _ensure_blank_before_block(out)


def _merge_bare_bullet_lines(lines: list[str]) -> list[str]:
    """模型常输出 ``-\\n正文``，钉钉会渲染成空列表项 + 另起一段。"""
    merged: list[str] = []
    index = 0
    while index < len(lines):
        stripped = lines[index].strip()
        if _BARE_BULLET_RE.match(stripped) and index + 1 < len(lines):
            nxt = lines[index + 1].strip()
            if nxt and not _BARE_BULLET_RE.match(nxt):
                merged.append(f"- {nxt}")
                index += 2
                continue
        merged.append(lines[index])
        index += 1
    return merged


def _is_table_data_row(stripped: str) -> bool:
    if not stripped or stripped.startswith("#"):
        return False
    if stripped.startswith(("表名:", "核心实体:", "相关表头:", "表格形态:")):
        return False
    if stripped.startswith("备注="):
        return True
    if "=" not in stripped:
        return False
    if "; " in stripped:
        return True
    # 单列/表单行：``字段=值``（无分号）
    return bool(re.match(r"^[^=;\n]{1,48}=", stripped))


def _format_table_data_row(stripped: str) -> list[str]:
    """一行观测 ``a=1; b=2`` → 一条无序列表（全角分号分隔），避免钉钉横排粘连。"""
    if stripped.startswith("备注="):
        return [f"- {stripped.replace('=', '：', 1)}"]
    parts = [p.strip() for p in stripped.split(";") if p.strip()]
    if not parts:
        return [stripped]
    return [f"- {'；'.join(parts)}"]


def _preformat_table_chunk_body(text: str) -> str:
    """把 table 类型分片正文收成标题 + 列表，再交 ``format_for_sample_markdown`` 细排版。"""
    out: list[str] = []
    for raw in text.splitlines():
        stripped = raw.strip()
        if not stripped:
            if out and out[-1] != "":
                out.append("")
            continue
        meta = _TABLE_CHUNK_META_RE.match(stripped)
        if meta:
            key, val = meta.group(1), meta.group(2).strip()
            if key == "表名":
                _ensure_blank_before_block(out)
                out.append(f"#### {val}")
            elif key == "核心实体":
                if val and not (out and out[-1].endswith(val)):
                    out.append(f"**核心实体**：{val}")
            else:
                out.append(f"*{val}*")
            continue
        header = _TABLE_HEADER_RE.match(stripped)
        if header:
            cols = header.group(1).replace(" | ", "、").strip()
            _ensure_blank_before_block(out)
            out.append(f"**相关表头**：{cols}")
            continue
        if _is_table_data_row(stripped):
            out.extend(_format_table_data_row(stripped))
            continue
        out.append(stripped)
    return "\n".join(out)


def _strip_fences_and_hrs(lines: list[str]) -> list[str]:
    out: list[str] = []
    in_fence = False
    for line in lines:
        if _FENCE_RE.match(line.strip()):
            in_fence = not in_fence
            if out and out[-1] != "":
                out.append("")
            continue
        if _HR_RE.match(line.strip()) and not in_fence:
            if out and out[-1] != "":
                out.append("")
            continue
        out.append(line)
    return out


def _soft_break_lines(lines: list[str]) -> list[str]:
    """官方建议软换行：``\\n`` 前加两个空格，避免多行被粘成一段。"""
    if not lines:
        return []
    if len(lines) == 1:
        return [lines[0]]
    return [f"{line}  " for line in lines[:-1]] + [lines[-1]]


def _ensure_blank_before_block(out: list[str]) -> None:
    if out and out[-1] != "":
        out.append("")


def _collapse_blank_lines(lines: list[str]) -> str:
    out: list[str] = []
    blank = False
    for line in lines:
        if line == "":
            if blank:
                continue
            blank = True
            out.append("")
            continue
        blank = False
        out.append(line)
    while out and out[-1] == "":
        out.pop()
    return "\n".join(out)

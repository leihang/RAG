"""钉钉 sampleMarkdown 子集排版（对照官方 robot-message-type）。"""

from __future__ import annotations

from ekbs.dingtalk.markdown_format import (
    format_for_dingtalk_plain,
    format_for_sample_markdown,
    markdown_preview_title,
)


def test_bracket_sections_become_headings_with_soft_breaks() -> None:
    raw = (
        "《方案》要点如下：\n"
        "\n"
        "- **主机改造**：按时段调温。\n"
        "\n"
        "【9:30 – 11:30】\n"
        "出水温度设定：11-12℃\n"
        "【11:30 – 14:00】\n"
        "出水温度设定：10℃\n"
        "\n"
        "【2025 年用电量（度）】\n"
        "公共风柜：464,500\n"
        "空调主机：771,520\n"
        "合计：1,283,960\n"
    )
    out = format_for_sample_markdown(raw)
    assert "#### 9:30 – 11:30" in out
    assert "#### 11:30 – 14:00" in out
    assert "#### 2025 年用电量（度）" in out
    assert "【" not in out
    # 软换行：非末行带两个尾随空格
    assert "公共风柜：464,500  " in out
    assert "空调主机：771,520  " in out
    assert out.rstrip().endswith("合计：1,283,960")
    assert "- **主机改造**" in out


def test_pipe_tables_become_heading_blocks() -> None:
    raw = (
        "明细：\n"
        "| 项目 | 9月用量 | 同比 |\n"
        "| --- | --- | --- |\n"
        "| 活动用电 | 1343.00 | 229.17% |\n"
    )
    out = format_for_sample_markdown(raw)
    assert "| 项目 |" not in out
    assert "#### 活动用电" in out
    assert "9月用量：1343.00" in out
    assert "同比：229.17%" in out


def test_references_and_suggestions_use_headings() -> None:
    raw = (
        "答案正文[1]。\n"
        "\n"
        "参考资料：\n"
        "[1] 中央空调IOT节能改造方案 · 工程部\n"
        "[2] 中央空调IOT节能改造方案 · 表 3\n"
        "\n"
        "你可以接着问：\n"
        "1. 预算是多少？\n"
        "2. 回收期多久？\n"
    )
    out = format_for_sample_markdown(raw)
    assert "### 参考资料" in out
    assert "- **[1]** 中央空调IOT节能改造方案 · 工程部" in out
    assert "- **[2]** 中央空调IOT节能改造方案 · 表 3" in out
    assert "### 你可以接着问" in out
    assert "- 预算是多少？" in out
    assert "- 回收期多久？" in out


def test_reference_markdown_links_preserved() -> None:
    raw = (
        "答案[1]。\n\n参考资料：\n"
        "[1] [手册 · 年假](http://100.99.139.9:8000/admin/chunks/65?chunk=9)\n"
    )
    out = format_for_sample_markdown(raw)
    assert "- **[1]** [手册 · 年假](http://100.99.139.9:8000/admin/chunks/65?chunk=9)" in out


def test_refusal_suggestions_render_as_vertical_list() -> None:
    raw = "未找到依据。\n\n你可以试试问：\n年假有多少天\n产假怎么休\n"
    out = format_for_sample_markdown(raw)
    assert "### 你可以试试问" in out
    assert "- 年假有多少天" in out
    assert "- 产假怎么休" in out


def test_permission_doc_list_renders_as_markdown_bullets() -> None:
    raw = (
        "可查文档 3 篇，密级 1~3：\n"
        "\n"
        "· 年假管理制度\n"
        "· 维修作业指导书\n"
        "· 跑水突发事件处理预案\n"
        "\n"
        "直接问标题或具体条款即可。\n"
    )
    out = format_for_sample_markdown(raw)
    assert "- 年假管理制度" in out
    assert "- 维修作业指导书" in out
    assert "- 跑水突发事件处理预案" in out


def test_help_section_uses_same_heading_style() -> None:
    raw = (
        "直接发送文字：\n"
        "1. 查询权限\n"
        "2. 问答示例 — 按你的权限生成示例问答\n"
        "\n"
        "也可以直接提问，例如：跑水事件环境部先做什么？\n"
    )
    out = format_for_sample_markdown(raw)
    assert "### 直接发送文字" in out
    assert "1. 查询权限" in out
    assert "2. 问答示例" in out


def test_strips_unsupported_fences_hrs_and_html() -> None:
    raw = (
        "说明如下：\n"
        "```\n"
        "code line\n"
        "```\n"
        "---\n"
        "<b>保留文字</b>\n"
    )
    out = format_for_sample_markdown(raw)
    assert "```" not in out
    assert "code line" in out
    assert "---" not in out
    assert "<b>" not in out
    assert "保留文字" in out


def test_preview_title_strips_markup() -> None:
    assert markdown_preview_title("#### 《方案》要点\n\n- a") == "《方案》要点"
    assert markdown_preview_title("**粗体标题**\n正文") == "粗体标题"
    assert markdown_preview_title("   \n") == "知识库回答"


def test_plain_format_for_boiler_manual() -> None:
    raw = (
        "一、起动前检查与准备[1]\n"
        "- \n"
        "检查锅炉各密封面是否紧密[1]。\n"
    )
    out = format_for_dingtalk_plain(raw)
    assert "【一、起动前检查与准备】" in out
    assert "· 检查锅炉各密封面是否紧密[1]。" in out
    assert "- " not in out


def test_boiler_manual_style_answer_layout() -> None:
    """制度类答复：空 ``-`` 行、``一、…[1]`` 小节、粘连的 ``二、`` 须可读。"""
    raw = (
        "资料说明段。\n\n"
        "一、起动前检查与准备[1]\n"
        "- \n"
        "检查锅炉各密封面是否紧密[1]。\n"
        "- \n"
        "使用前须熟悉设备[1]。\n"
        "安全保护装置校验[1]。 二、温度设置[1]\n"
        "- \n"
        "媒水温度以使用温度+10—15度为宜[1]。\n"
    )
    out = format_for_sample_markdown(raw)
    assert "#### 一、起动前检查与准备" in out
    assert "一、起动前检查与准备[1]" not in out
    assert "- 检查锅炉各密封面是否紧密[1]。" in out
    assert "- 使用前须熟悉设备[1]。" in out
    assert "#### 二、温度设置" in out
    assert "\n- \n" not in out


def test_confined_space_answer_splits_heading_and_steps() -> None:
    """制度答复：导语+「一、」同行、圆点后接 1. 步骤 → 标题与条款分层。"""
    raw = (
        "**有限空间作业审批要求与程序**（依据制度，版本 2024A）[1]。一、审批要求\n"
        "- **作业票**：必须办理作业票[1]。\n"
        "- **保管**：至少保存 1 年[1]。\n"
        "1. **办理作业票**：先审批后作业[1]。\n"
        "2. **通风**：先通风后检测[1]。\n"
    )
    out = format_for_sample_markdown(raw)
    assert "#### 一、审批要求" in out
    assert "一、审批要求" not in out.splitlines()[0]
    assert "#### 1. 办理作业票" in out
    assert "#### 2. 通风" in out
    lines = out.splitlines()
    step1 = next(i for i, ln in enumerate(lines) if ln.startswith("#### 1."))
    last_bullet = max(
        i for i, ln in enumerate(lines) if ln.startswith("- **保管")
    )
    assert step1 > last_bullet
    assert "" in lines[last_bullet + 1 : step1]


def test_atx_cn_heading_not_split_into_empty_hashes() -> None:
    """``### 一、…`` 不得拆成空 ``###``；否则钉钉气泡高度算矮、拖窗口才露出全文。"""
    raw = (
        "抽真空操作分为两种方法，具体步骤如下：\n"
        "\n"
        "### 一、真空泵抽真空操作\n"
        "1. **准备**：确保媒水温度合适。\n"
        "2. **开启设备**：打开电控箱。\n"
        "\n"
        "### 二、手动抽真空操作步骤\n"
        "1. **停机降温**：降低热媒水温度。\n"
    )
    out = format_for_sample_markdown(raw)
    assert "###\n" not in out + "\n"
    assert not any(line.strip() in {"#", "##", "###", "####"} for line in out.splitlines())
    assert "### 一、真空泵抽真空操作" in out
    assert "### 二、手动抽真空操作步骤" in out
    assert "#### 1. 准备" in out
    assert "#### 1. 停机降温" in out


def test_table_chunk_rows_use_bullets_and_soft_breaks() -> None:
    """引用原文/分片正文：``相关表头`` + ``列=值`` 行不得横排糊成一团。"""
    raw = (
        "**引用原文 [1]** 照明总箱 · Sheet1\n"
        "\n"
        "表名: Sheet1（第1段）\n"
        "核心实体: Sheet1（第1段）\n"
        "相关表头: 序号 | 楼栋号 | 照明类别 | 总配电箱位置\n"
        "序号=20; 楼栋号=三期1栋; 照明类别=通道照明总箱; 总配电箱位置=1层商铺内\n"
        "序号=21; 楼栋号=三期1栋; 照明类别=通道照明总箱; 总配电箱位置=7层\n"
    )
    out = format_for_sample_markdown(raw)
    assert "#### Sheet1（第1段）" in out
    assert "**相关表头**：序号、楼栋号、照明类别、总配电箱位置" in out
    assert "- 序号=20；楼栋号=三期1栋；照明类别=通道照明总箱；总配电箱位置=1层商铺内" in out
    assert "- 序号=21；楼栋号=三期1栋；照明类别=通道照明总箱；总配电箱位置=7层" in out

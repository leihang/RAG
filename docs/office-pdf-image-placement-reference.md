# Office / PDF 图片「放入方式」官方口径与 EKBS 对照

> **文档性质**：技术参考（非 `docs/spec/NN-*.md` 编号规格）。  
> **依据**：ISO/IEC 29500（Office Open XML，同 ECMA-376）、ISO 32000（PDF）、Microsoft Learn Open XML 文档系列。  
> **编写说明**：2026-11-16 已用 `curl` 抽检链接可用性；旧版 Learn「概念」词条部分 **404**，下文改用 **中文 Learn 的 Open XML SDK API 参考**（与 ECMA-376 / ISO 29500 同构）。

---

## 1. 资料索引（可访问链接，2026-11-16 抽检）

### 1.1 标准与 PDF

| 来源 | 链接 | HTTP |
|------|------|------|
| ECMA-376（OOXML） | [ecma-international.org/…/ecma-376](https://www.ecma-international.org/publications-and-standards/standards/ecma-376/) | 200 |
| PDF 规范（Adobe 托管 ISO 32000-1） | [PDF32000_2008.pdf](https://opensource.adobe.com/dc-acrobat-sdk-docs/pdfstandards/PDF32000_2008.pdf) | 200 |
| 国标信息入口（SAMR 平台，检索 OOXML 相关 GB） | [openstd.samr.gov.cn](https://openstd.samr.gov.cn/bzgk/gb/index) | 200 |

### 1.2 中文 Microsoft Learn — Open XML SDK（推荐对照代码）

| 格式 | 主题 | 中文 API 文档（`?view=openxml-3.0.1`） | HTTP |
|------|------|----------------------------------------|------|
| 总览 | Open XML SDK 简介 | [欢迎使用 Open XML SDK for Office](https://learn.microsoft.com/zh-cn/office/open-xml/open-xml-sdk) | 200 |
| Word | 嵌入型 `wp:inline` | [Inline 类](https://learn.microsoft.com/zh-cn/dotnet/api/documentformat.openxml.drawing.wordprocessing.inline?view=openxml-3.0.1) | 200 |
| Word | 浮动锚点 `wp:anchor` | [Anchor 类](https://learn.microsoft.com/zh-cn/dotnet/api/documentformat.openxml.drawing.wordprocessing.anchor?view=openxml-3.0.1) | 200 |
| Word | 四周型 `wp:wrapSquare` | [WrapSquare 类](https://learn.microsoft.com/zh-cn/dotnet/api/documentformat.openxml.drawing.wordprocessing.wrapsquare?view=openxml-3.0.1) | 200 |
| Word | 紧密型 / 穿越型 / 无环绕 | [WrapTight](https://learn.microsoft.com/zh-cn/dotnet/api/documentformat.openxml.drawing.wordprocessing.wraptight?view=openxml-3.0.1) · [WrapThrough](https://learn.microsoft.com/zh-cn/dotnet/api/documentformat.openxml.drawing.wordprocessing.wrapthrough?view=openxml-3.0.1) · [WrapNone](https://learn.microsoft.com/zh-cn/dotnet/api/documentformat.openxml.drawing.wordprocessing.wrapnone?view=openxml-3.0.1) | 200 |
| Word | 上下型 `wp:wrapTopAndBottom` | [WrapTopBottom 类](https://learn.microsoft.com/zh-cn/dotnet/api/documentformat.openxml.drawing.wordprocessing.wraptopbottom?view=openxml-3.0.1) | 200 |
| Excel | 单格 / 双格 / 绝对锚点 | [OneCellAnchor](https://learn.microsoft.com/zh-cn/dotnet/api/documentformat.openxml.drawing.spreadsheet.onecellanchor?view=openxml-3.0.1) · [TwoCellAnchor](https://learn.microsoft.com/zh-cn/dotnet/api/documentformat.openxml.drawing.spreadsheet.twocellanchor?view=openxml-3.0.1) · [AbsoluteAnchor](https://learn.microsoft.com/zh-cn/dotnet/api/documentformat.openxml.drawing.spreadsheet.absoluteanchor?view=openxml-3.0.1) | 200 |
| PPT | 图片形状 / 形状树 | [Picture](https://learn.microsoft.com/zh-cn/dotnet/api/documentformat.openxml.presentation.picture?view=openxml-3.0.1) · [ShapeTree](https://learn.microsoft.com/zh-cn/dotnet/api/documentformat.openxml.presentation.shapetree?view=openxml-3.0.1) | 200 |

中文 API 页的 `description` 直接写明序列化后的限定名，例如：

- **Inline**：「内联 DrawingML 对象…限定名称为 **wp:inline**」
- **Anchor**：「Floating DrawingML 对象的定位点…**wp:anchor**」
- **WrapSquare**：「方形包装…**wp:wrapSquare**」（对应 Word UI「四周型」）

### 1.3 已失效链接（勿再引用）

| 链接 | 结果 |
|------|------|
| `learn.microsoft.com/.../wordprocessingml-wordprocessingdrawing` | **404**（中英皆无） |
| `learn.microsoft.com/zh-cn/office/open-xml/overview` | **404** |
| 部分 `support.microsoft.com/zh-cn/office/...` 长 slug 文章 | **404**（宜在支持站点内重新搜索） |

### 1.4 旧版二进制

`.doc` / `.xls` / `.ppt` 无开放 OOXML 模型；本仓库通过 `textutil` / 扫描 / 受限解析兜底。

---

## 2. Word（WordprocessingML）

### 2.1 用户界面与 OOXML 概念

Word 中「插入图片」后，版式大致对应：

| UI 常见名称 | OOXML 结构 | 说明 |
|-------------|------------|------|
| **嵌入型** | `wp:inline` | 图作为行内对象，占一行内字符位置，与文字同一基线流 |
| **四周型 / 紧密型 / 穿越型 / 上下型** | `wp:anchor` + `wp:wrapSquare` / `wrapTight` / `wrapThrough` / `wrapTopAndBottom` | 浮动对象 + 文字环绕 |
| **浮于文字上方 / 衬于文字下方** | `wp:anchor`，`behindDoc="0"` 或 `behindDoc="1"` | 浮动；是否在文字下层 |
| **文字环绕「无」**（浮于文字上方，不参与绕排） | `wp:anchor` + `wp:wrapNone` | 常见于悬浮标注 |
| **定位**（页边距 / 页面 / 栏目等） | `wp:anchor` 下 `positionH` / `positionV` + `relativeFrom` | 决定锚点相对谁计算偏移 |
| **锁定纵横比 / 与文字对齐** | `wp:extent`、`wp:effectExtent` 等 | 影响渲染，不改变「是否有图」 |

标准还要求区分：**内联在单元格内**（`layoutInCell`）、**是否允许与文字重叠**（`allowOverlap`）等，用于表格内浮动图。

### 2.2 图片字节的存放方式（与「版式」正交）

| 方式 | OOXML | 说明 |
|------|-------|------|
| **嵌入** | `a:blip` + `r:embed` → `word/media/*` | 主流 |
| **链接** | `a:blip` + `r:link` | 外链，文件缺失时无字节 |
| **旧式 VML** | `w:pict` → `v:imagedata` + `r:id` | 兼容模式、老模板仍常见 |
| **页眉/页脚/文本框** | 独立 part（`header*.xml` / `footer*.xml` / `txbxContent`） | 不在 `document.xml` 正文流内 |
| **主题/背景** | 关系 part | 一般不当正文插图 |

### 2.3 种类小结（实现 checklist）

**版式类（浮动层）**：1 种 inline + 5 种 wrap + behind + 无 wrap 的 anchor + 未识别 → **与 EKBS `_docx_drawing_layout` 的 9 个枚举一致**。  
**载体类**：正文 DrawingML、VML、页眉页脚 part、关系兜底、zip `word/media` → **5 条收集路径**。

---

## 3. Excel（SpreadsheetML）

### 3.1 工作表上图片的锚点类型（DrawingML）

标准 `xdr:*` 锚点（Excel 绘图层）：

| 类型 | 元素 | 行为摘要 |
|------|------|----------|
| **单格锚点** | `xdr:oneCellAnchor` | 左上角锚定到某单元格 + EMU 偏移 |
| **双格锚点** | `xdr:twoCellAnchor` | 由起始格与结束格定义框（随单元格缩放） |
| **绝对锚点** | `xdr:absoluteAnchor` | 相对工作表绘图区的绝对位置 |

用户所说的「浮动图片」「插入到单元格上」在文件里通常是 **oneCell** 或 **twoCell**；拖拽拉大一般变为 **twoCell**。

### 3.2 与图片相关的其他对象（易混淆）

| 对象 | 是否当 `figure` 栅格图 | 说明 |
|------|------------------------|------|
| `sheet._images` / `xl/media` | 是 | 嵌入位图 |
| **图表**（`c:chart`） | 否（宜抽数据表） | 与截图图分离 |
| **形状填充图** | 部分 | 依赖是否走 openpyxl 图片 API |
| **打印标题/背景** | 视实现 | 常不进业务图库 |
| **单元格内「文本内嵌图」** | 少见 | 多在 OOXML 里仍进 drawing |

### 3.3 种类小结

**锚点类型 3 种**（实现上 openpyxl 统一暴露 `image.anchor`）。  
**收集路径**：`sheet._images` + `xl/media` zip 兜底。

---

## 4. PowerPoint（PresentationML）

### 4.1 形状树中的图片

| 放入方式 | 典型 `MSO_SHAPE_TYPE` / 结构 | 说明 |
|----------|------------------------------|------|
| **图片形状** | `PICTURE`（13） | 直接 `p:pic` + `blipFill` |
| **链接图片** | `LINKED_PICTURE`（11） | 关系指向外部文件，可能无 `blob` |
| **占位符中的图** | `PLACEHOLDER`（14）+ `blipFill` | 版式占位再插入图片 |
| **组合内图片** | `GROUP`（6）嵌套 | 必须递归子形状 |
| **图填充** | 非 picture 形状的 `blipFill` | 严格说不算「插图」，有的deck会混用 |

### 4.2 与幻灯片版式相关的「非正文图」

| 来源 | 标准位置 | 产品行为 |
|------|----------|----------|
| **幻灯片母版 / 布局** | `slideMaster` / `slideLayout` | 页眉 logo、装饰底图、全页背景 |
| **备注页** | `notesSlide` | 备注文本，不含主图库（除非单独插图中） |
| **图表** | `p:graphicFrame` + chart | 数据对象，非位图 |

### 4.3 种类小结

**业务插图路径 4 类**（PICTURE / LINKED / PLACEHOLDER / GROUP 内）。  
**方向**：画布宽高、形状 `rot`、图片 EXIF → 显示方向，与「锚点类型」无关。

---

## 5. PDF（ISO 32000）

PDF **没有** Word 式「环绕型/嵌入型」对象模型；图是 **内容流中的绘制指令**。

| 机制 | PDF 语法 | 说明 |
|------|----------|------|
| **外部图像 XObject** | `Do` 操作符引用 `Type/XObject/Subtype/Image` | 主流；一页可多次 `cm` 变换后绘制 |
| **表单 XObject** | `Subtype/Form` 内再嵌 Image | 组合、旋转、裁剪 |
| **内联图像** | `BI` … `EI` | 较少；扫描件、老生成器 |
| **平滑透明度 / 蒙版** | `SMask`、软蒙版 | 影响像素，不单列一种「放入方式」 |
| **压缩** | JPEG/DCTE、JPX、JBIG2 等 | 解码层面 |

**阅读顺序**由 **结构树（StructTree）**、版面分析或启发式重建；这是 MinerU 类工具的职责，而非 OOXML 锚点。

### 5.1 与本项目相关的扩展名

| 扩展名 | 引擎 | 图片来源 |
|--------|------|----------|
| `.pdf` | MinerU | 版面检测 + `images/` 产出 |
| `.png` / `.jpg` | MinerU | 单页 raster 当文档 |

---

## 6. 旧格式与其它

| 格式 | 官方模型 | EKBS 现状 |
|------|----------|-----------|
| `.doc` | 二进制 WordDocument | macOS `textutil` → docx；原二进制 PNG/JPEG 魔数扫描 |
| `.xls` | BIFF | 表格为主；图有限 |
| `.ppt` | 二进制 | 未列入白名单或受限 |
| `.md` / HTML | 无标准 | 本地 `![](path)` 落盘；远程 URL 不拉取 |

---

## 7. EKBS 实现映射（`ekbs/ingest/parser.py`）

| 官方维度 | Word | Excel | PPT | PDF |
|----------|------|-------|-----|-----|
| 版式/锚点枚举 | `_docx_drawing_layout`（9 类） | 仅用 `anchor._from.row` 切表 | 无 wrap；几何以 `area_ratio` 洗装饰 | MinerU 版面 |
| 正文 `[图片 id]` 锚点 | 有（run 顺序） | **无** | **无** | MinerU markdown 占位 |
| 图块挂 parent | chunker 锚点优先 | `figure.page` = sheet 序号 | `figure.page` = 页号 | 页码 + 占位 |
| 图表 | 表 HTML | `ParsedTable` | `ParsedTable` | 表块 |
| 装饰过滤 | `figure_quality` + 页眉 | 较弱 | 跨页重复/整页底图 | `figure_quality` |
| zip media 兜底 | `word/media` | `xl/media` | **故意不做**（防母版底图） | N/A |

单测分布：

- Word 版式：`tests/test_docx_drawing_layout.py`（单元）、`tests/test_office_figures.py`、`tests/test_placement_orientation.py`（VML）
- Excel：`test_xlsx_extracts_embedded_pictures`（仅 `C2` oneCell 类）
- PPT：`tests/test_pptx_figures.py`、`tests/test_placement_orientation.py`
- PDF：MinerU 集成测在其它模块

---

## 8. 代码问题分析（对照官方能力）

### 8.1 Word — 已对齐与仍有问题

**已对齐**

- DrawingML 九类版式与 UI「嵌入 / 四周 / 上下 / 浮于或衬于」映射一致。
- 嵌入型锚点可同行，其它独占行，符合 inline 与 floating 阅读顺序差异。
- VML、页眉 part、media zip 兜底覆盖标准中的多载体路径。

**仍有问题 / 风险**

1. **兜底路径无正文锚点**：页眉页脚、rels-only、纯 zip 捞图不入 `w:r` 序列 → `chunker` 仍可能落「最后一个 parent」（与 UI 章节无关）。
2. **浮动层坐标未用**：标准 `positionH/V` 可决定图属于哪一节；当前不按坐标重排，极端排版（文本框绕页飞图）可能错位。
3. **`r:link` 外链图**：标准支持链接图；未统一测「无 embed 只有 link」的失败行为。
4. **表格内 `layoutInCell`**：单元格内环绕图可能落在 `_ingest_docx_images` 路径，**不看 wrap**，锚点顺序弱于正文段落。
5. **旧索引**：改版前 docx 无 `[图片]` 锚点，需 **重解析** 才能用锚点挂 parent。

### 8.2 Excel — 已对齐与仍有问题

**已对齐**

- 嵌入图 + `xl/media` 双路径符合标准存储。
- 图表走数值表，符合「图与表分离」产品口径。
- 图片锚定行用于 **表 HTML 切段**（大图钉在表中部时避免语义粘连）。

**仍有问题 / 风险**

1. **三种锚点无差异处理**：twoCell / absolute 仅影响 openpyxl 读到的行列；**正文 markdown 无 `[图片]`**，同 sheet 多图共用一个 parent。
2. **zip 兜底 caption 用文件名**：`path.stem` 作题注，与 sheet 名不一致时检索弱。
3. **`_images` 漏读**时 zip 补图 **无页码**（`page=None`），挂 parent 更粗。
4. **未覆盖**：打印区域外浮动图、仅存在于 drawing 而不在 `_images` 的边缘 case（需样例回归）。

### 8.3 PowerPoint — 已对齐与仍有问题

**已对齐**

- 四类形状路径 + GROUP 递归符合 PresentationML 形状树。
- 母版/重复装饰过滤对齐「版式 chrome 非内容」。
- 图表 → 表；竖版画布与旋转落盘符合显示语义。

**仍有问题 / 风险**

1. **`LINKED_PICTURE` 断链**：仅 `skipped_pictures` 计数，用户无图无提示字段。
2. **同页多图**：仅最大无字图继承页标题题注，其余可能检索文本贫弱。
3. **无 markdown 锚点**：多图同页依赖页号，细粒度不如 Word 锚点。
4. **blipFill 在 AUTO_SHAPE 上**：非 PICTURE 类型但带图形的形状可能 **未收集**（标准允许形状填充位图）。

### 8.4 PDF — 已对齐与仍有问题

**已对齐**

- 走 MinerU 符合「PDF 无环绕模型、靠版面分析」的官方现实。
- 图从 `figures` + 占位进分块，与 `docs/spec/20-ingest-chunking.md` §2 步 9 一致。

**仍有问题 / 风险**

1. **与 Word 不对称**：Office 自建管道有显式锚点；PDF 依赖 MinerU 块顺序，版式复杂时顺序/题注仍可能漂。
2. **内联 `BI/EI`、Form XObject 深度**：由 MinerU 黑盒承担，本仓库未单测每一类 PDF 语法。
3. **加密/损坏 PDF**：标准错误路径已有 `E_DOC_*` 规格，与图无关但影响「有无图」。

---

## 9. 建议处理优先级（结合测试结果）

运行门禁：

```bash
.venv/bin/python -m pytest \
  tests/test_docx_drawing_layout.py \
  tests/test_office_figures.py \
  tests/test_placement_orientation.py \
  tests/test_pptx_figures.py -q
```

| 优先级 | 项 | 动作 |
|--------|-----|------|
| P0 | Word 旧库无锚点 | 运营侧重解析受影响 docx |
| P1 | Word wrap 整篇集成测 | OOXML 注入各 `wp:wrap*`（仿 `test_docx_vml_imagedata_extracted`） |
| P1 | Excel 多图同 sheet | markdown 增加按行锚点或按 `anchor` 切段输出 `[图片]` |
| P2 | PPT LINKED / 形状填充图 | 扩 `_pptx_shape_picture` 或 blipFill 扫描 |
| P2 | Word 外链 `r:link` | 明确失败日志 + 单测 |
| P3 | PDF | 跟 MinerU 版本与坏例库，不单 duplicate ISO 行为 |

---

## 10. 修订记录

| 日期 | 说明 |
|------|------|
| 2026-11-16 | 首版：标准口径汇总 + `parser.py` / 单测对照 + 差距清单 |
| 2026-11-16 | 404 链接改为中文 Learn Open XML SDK API + ECMA/PDF 可访问链接（curl 抽检） |
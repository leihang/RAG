"""入库编排 —— 清洗 → 解析 → 分块 → 向量化 → 写索引 → 门禁发布（`docs/spec/20` §1）。

状态机（`ekbs_document.status`）：``pending → parsing → indexing → published``，
失败进 ``failed``，下线进 ``offline``。

**两道硬闸门在入库路径上必须生效**：

* 合规闸（`00` §7）：``permission.corpus_egress_ack=false`` 时禁止**真实语料**做云端嵌入；
* C5 闸（`00` C5）：``permission.l3_ingest_enabled=false`` 时禁止 L3 入库。

本模块的解析入口是 :mod:`ekbs.ingest.parser`（MinerU / Office / 纯文本），
因此「没有 MinerU 也能跑通入库 → 检索 → 问答」这条链，只是解析质量不同。
"""

from __future__ import annotations

import asyncio
import time

import hashlib
import json
import re
from dataclasses import dataclass
from typing import Any, Mapping, Sequence

from ekbs.config import Settings
from ekbs.db import Database
from ekbs.errors import ConfigError
from ekbs.index.faiss_store import ShardIndexManager, ensure_shard_for_placement
from ekbs.index.figure_faiss import FigureIndex
from ekbs.index.fts import FtsIndex
from ekbs.index.shard import parse_shard_id, resolve_shard_for_document
from ekbs.ingest.code_chunker import chunk_code, display_source_path, is_code_source
from ekbs.ingest.retrievable import RETRIEVABLE_PREDICATE, retrievable_chunk_ids
from ekbs.ingest import token_calib
from ekbs.ingest.clean import clean_figure_text, clean_markdown, clean_profile_for_path
from ekbs.ingest.seal_filter import (
    partition_seal_figures,
    seal_filter_applies,
    strip_figure_anchors,
)
from ekbs.ingest.parser import parse_cn_dates
from ekbs.ingest.table_merge import merge_continued_tables
from ekbs.ingest.chunker import (
    active_token_counter,
    content_coverage,
    CHILD_MAX_TOKENS,
    CHILD_MIN_TOKENS,
    ChunkNode,
    ChunkingResult,
    FigureInput,
    TableInput,
    chunk_fixed_windows,
    chunk_markdown,
    count_tokens,
    retrieval_text,
)
from ekbs.logging import get_logger
from ekbs.permission.router import bump_policy_version
from ekbs.provider.registry import Providers

log = get_logger(component="ingest")


@dataclass
class IngestResult:
    doc_id: int
    shard_id: str
    parent_count: int
    child_count: int
    vector_count: int
    status: str
    checksum: str
    figure_vector_count: int = 0
    #: 图片向量化**失败**的张数（重试后仍失败）—— 这些图片块会「存了但搜不到」，
    #: 必须能被上游看见（旧实现只记一条 warning，文档照样 published）
    figure_vectors_failed: int = 0
    #: 本次入库**云端真实** token 用量（`usage.total_tokens` 累计）与本地估算值 ——
    #: 校准 `TC-INDEX-004` 的一对真值；比值 >1 表示本地偏低。0 表示该模型没上报 usage。
    cloud_tokens: int = 0
    local_tokens: int = 0
    #: **零丢失不变量**：源文本行出现在某个块（content ∪ heading_path）里的比例，
    #: 以及"像正文却没进库"的行数。正常应为 1.0 / 0 —— 小于 1 说明分块吃掉了内容。
    content_coverage: float = 1.0
    content_lost_lines: int = 0

    def as_dict(self) -> dict[str, object]:
        return {
            "doc_id": self.doc_id,
            "shard_id": self.shard_id,
            "parent_count": self.parent_count,
            "child_count": self.child_count,
            "vector_count": self.vector_count,
            "figure_vector_count": self.figure_vector_count,
            "figure_vectors_failed": self.figure_vectors_failed,
            "cloud_tokens": self.cloud_tokens,
            "local_tokens": self.local_tokens,
            "content_coverage": self.content_coverage,
            "content_lost_lines": self.content_lost_lines,
            "status": self.status,
            "checksum": self.checksum,
        }


#: Contextual Retrieval（可选）：让 LLM 只写「本段在文档中的位置/主题」，不复述原文。
#: 为什么值得做：同模板段落（「1. 目的」「2. 范围」）去掉文档名后几乎一样，补一句
#: 「这是《X》第 4 章讲编号规则的段落」后，嵌入与精排都能把它和别的文档区分开。
_CONTEXT_PROMPT = (
    "下面是文档《{title}》中的一段（所在章节：{heading}）。"
    "请用不超过 40 字、一句话说明这段内容在文档中的**位置或主题**，用于改善检索；"
    "不要复述原文，不要编号，不要加「本文」之类的空话。\n\n"
    "原文：\n{body}"
)


def _first_line(text: str, *, limit: int = 80) -> str:
    for line in (text or "").splitlines():
        cleaned = line.strip().strip("。；;，,")
        if cleaned:
            return cleaned[:limit]
    return ""


#: 页眉元数据里「生效」类键（按顺序找，值里取第一个日期）
_EFFECTIVE_KEYS = ("生效日期", "生效时间", "起始日期", "实施日期")
#: 「截止/失效」类键（值可能是区间，取最后一个日期）
_EXPIRE_KEYS = ("截止日期", "失效日期", "有效期至", "有效期止", "终止日期")


def document_dates_from_header_meta(
    header_meta: Mapping[str, str] | None,
) -> tuple[str | None, str | None]:
    """从页眉元数据解析 ``(effective_date, expire_date)``，归一化为 ``YYYY-MM-DD``。

    文档没写截止日期时返回 ``None`` —— **不推断**「长期有效」之类的语义，交给上层
    决定措辞；只有源文档明确写了日期才落库。
    """
    meta = {re.sub(r"[\s\u3000]+", "", str(k)): str(v) for k, v in (header_meta or {}).items()}

    def _find(keys: tuple[str, ...], *, last: bool) -> str | None:
        for wanted in keys:
            for key, value in meta.items():
                if key == wanted or wanted in key:
                    dates = parse_cn_dates(value)
                    if dates:
                        return dates[-1] if last else dates[0]
        return None

    return _find(_EFFECTIVE_KEYS, last=False), _find(_EXPIRE_KEYS, last=True)


def document_metadata_line(
    header_meta: Mapping[str, str] | None,
    effective_date: str | None,
    expire_date: str | None,
) -> str:
    """生成一行注入**上下文容器**的文档信息（文件编号/版本/生效/截止日期）。

    只进父块/表格父容器，不进叶子块（叶子是检索单元；重复元数据会变成跨文档同质
    检索文本，正是「文件信息」被当成正文块的老问题）。没有页眉元数据时返回空串，
    不无中生有地写「未标注」。
    """
    if not header_meta:
        return ""
    meta = {re.sub(r"[\s\u3000]+", "", str(k)): str(v).strip() for k, v in header_meta.items()}
    parts: list[str] = []
    if meta.get("文件编号"):
        parts.append(f"文件编号：{meta['文件编号']}")
    if meta.get("版本"):
        parts.append(f"版本：{meta['版本']}")
    if effective_date:
        parts.append(f"生效日期：{effective_date}")
    parts.append(f"截止日期：{expire_date}" if expire_date else "截止日期：未标注")
    # 人名字段（编制/审核/批准人）：很多文档相同（同一批人签批），**绝不能**做成
    # 独立检索单元，否则 100 篇里 50 篇同值会互相稀释；只进上下文容器，按文档/人名
    # 走元数据检索时由父块带入（见 retrieval 的 metadata_rescue/scan）。
    for key in ("编制", "审核", "批准人"):
        if meta.get(key):
            parts.append(f"{key}：{meta[key]}")
    return "【文档信息】" + "；".join(parts)


class IngestPipeline:
    def __init__(
        self,
        db: Database,
        settings: Settings,
        providers: Providers,
        shards: ShardIndexManager,
        fts: FtsIndex | None = None,
        figure_index: FigureIndex | None = None,
    ) -> None:
        self.db = db
        self.settings = settings
        self.providers = providers
        self.shards = shards
        self.fts = fts or FtsIndex(db)
        self.figure_index = figure_index

    async def _apply_contextual_retrieval(self, title: str, nodes: Sequence[Any]) -> int:
        """可选的 Contextual Retrieval：给每块补一句上下文再入库（默认关闭）。

        为什么默认关：每块一次 LLM 调用，全量语料（数万块）成本很高，且失败时会拖慢
        入库；``ingest.contextual_retrieval: true`` 按语料批次开。打开后正文前缀
        ``【上下文】…``，FTS / 嵌入 / 精排都吃得到同一份文本。
        """
        if not bool((self.settings.ingest or {}).get("contextual_retrieval", False)):
            return 0
        llm = getattr(self.providers, "llm", None)
        if llm is None:
            return 0
        changed = 0
        for node in nodes:
            if node.chunk_type not in {"parent", "child", "table", "figure"}:
                continue
            body = (node.content or "").strip()
            if not body:
                continue
            try:
                generated = await llm.generate(
                    [
                        {
                            "role": "user",
                            "content": __import__(
                                "ekbs.prompts", fromlist=["get_prompt"]
                            )
                            .get_prompt("ingest.context_prefix")
                            .format(
                                title=title,
                                heading=node.heading_path or "（无小节）",
                                body=body[:400],
                            ),
                        }
                    ]
                )
            except Exception as exc:  # noqa: BLE001 - 增强失败不能拖垮入库
                log.warning("contextual_retrieval_failed", error=str(exc)[:160])
                continue
            context = _first_line(getattr(generated, "text", ""))
            if not context:
                continue
            node.content = f"【上下文】{context}\n{node.content}"
            node.token_count = count_tokens(node.content)
            changed += 1
        if changed:
            log.info("contextual_retrieval_applied", doc_title=title, nodes=changed)
        return changed

    # ------------------------------------------------------------------

    async def ingest_markdown(  # noqa: C901 — 入库编排主路径，历史债
        self,
        *,
        title: str,
        markdown: str,
        kb_id: int,
        level: int = 2,
        visible_dept_ids: Sequence[str] = (),
        source_path: str = "",
        doc_version: str = "v1",
        page_map: Sequence[tuple[int, int, int]] | None = None,
        page_count: int | None = None,
        real_corpus: bool = False,
        checksum: str | None = None,
        existing_doc_id: int | None = None,
        figures: Sequence[FigureInput] = (),
        tables: Sequence[TableInput] = (),
        header_meta: Mapping[str, str] | None = None,
        personal: bool = False,
        defer_vector: bool = False,
    ) -> IngestResult:
        """把一份 Markdown 入库（清洗与解析由调用方完成，见 :mod:`ekbs.ingest.parser`）。

        ``existing_doc_id``：复用已有文档行（``ekbs-worker`` 的「重新解析」路径，`01` §16）。
        会先删掉该文档的旧分块、旧 FTS 行**与旧向量**（见 :meth:`_replace_existing`）：
        分片自 ``IndexIDMap2`` 改造后支持 ``remove``，重解析不再留孤儿向量，
        因此**不需要**再跑 ``ekbs.tools.rebuild_shard`` 回收。
        """
        # 闸门①：合规（真实语料 + 云端嵌入 = 全量出网）
        self.settings.assert_compliance_gate(real_corpus=real_corpus)
        # 闸门②：L3/L4
        self.settings.assert_l3_ingest_allowed(level)
        if level == 4 and not self.settings.permission.l4_enabled:
            raise ConfigError("L4 不入库：permission.l4_enabled=false（00 D11）")

        placement = resolve_shard_for_document(
            level=level, visible_dept_ids=list(visible_dept_ids), settings=self.settings
        )
        shard_id = placement.primary_shard_id
        dept_code, shard_level = parse_shard_id(shard_id)
        ensure_shard_for_placement(
            self.shards,
            shard_id,
            level=shard_level,
            dept_code=dept_code,
            fingerprint=self.providers.embed.ref.fingerprint,
        )
        from ekbs.personal import grant_personal_shard, sole_personal_owner

        owner = sole_personal_owner(list(visible_dept_ids))
        if owner is not None:
            with self.db.sync_connect() as conn:
                grant_personal_shard(conn, user_id=owner, shard_id=shard_id)
                conn.commit()

        checksum = checksum or hashlib.sha256(markdown.encode("utf-8")).hexdigest()
        # 清洗（`06` §1.7）——**显式一步**，放在 checksum 之后、分块之前：
        #   * checksum 仍基于解析原始产物 → 「秒传/去重」的语义不变；
        #   * 进分块、进 FTS、进向量的都是清洗后的文本（此前"清洗"没有独立实现，
        #     解析器吐出的 `$1 0 0 \%$` 这类 LaTeX 原样入库 → 关键词那一路搜不到）。
        # 代码不走这步：扫描件清洗会把连续空格压成一个，Python 缩进一丢，
        # AST 就切不出类里的方法。
        if not is_code_source(source_path):
            # profile 按来源分域：Word/Excel/PPT 是原生文本，只做空白归一；
            # OCR 规则（公式残留/断字/错字/印章）只对扫描件成立，套到 Office 上
            # 会静默改字（实测把「按ABC分级分类」删成「按分类」）。
            profile = clean_profile_for_path(source_path)
            cleaned = clean_markdown(markdown, profile=profile)
            if cleaned.stats or profile != "scan":
                log.info("markdown_cleaned", title=title, profile=profile, **cleaned.stats)
            markdown = cleaned.text
        # 跨页续表合并（清洗步 4）；过长则保持拆开，由 table_serialize 按行批拆
        markdown, tables_list, merge_stats = merge_continued_tables(markdown, list(tables))
        tables = tables_list
        if merge_stats:
            log.info("tables_merged_for_ingest", title=title, **merge_stats)
        # 公章过滤只对扫描件/PDF/Word；PPT 现场照会被方图暖色误杀。
        if figures and seal_filter_applies(source_path, title=title):
            kept_figures, dropped_seals = partition_seal_figures(
                list(figures), self.settings.data_dir
            )
            if dropped_seals:
                markdown = strip_figure_anchors(
                    markdown, {str(fig.figure_id or "") for fig in dropped_seals}
                )
                log.info("seal_figures_dropped", title=title, count=len(dropped_seals))
            figures = kept_figures
        # 图题注/OCR 同步过印章清洗（扫描合同签署页视觉描述不得进检索）
        if figures:
            figures = [
                FigureInput(
                    image_path=fig.image_path,
                    caption=clean_figure_text(fig.caption or ""),
                    ocr_text=clean_figure_text(fig.ocr_text or ""),
                    page=fig.page,
                    figure_id=fig.figure_id,
                )
                for fig in figures
            ]
        effective_date, expire_date = document_dates_from_header_meta(header_meta)
        metadata_line = document_metadata_line(header_meta, effective_date, expire_date)
        metadata_json = (
            json.dumps(dict(header_meta), ensure_ascii=False) if header_meta else None
        )
        if existing_doc_id is not None:
            self._replace_existing(existing_doc_id, shard_id=shard_id)
            doc_id = int(existing_doc_id)
            self._update_document(
                doc_id, kb_id=kb_id, title=title, source_path=source_path, level=level,
                visible_dept_ids=list(visible_dept_ids), checksum=checksum,
                doc_version=doc_version, status="indexing",
                effective_date=effective_date, expire_date=expire_date,
                metadata_json=metadata_json,
            )
        else:
            doc_id = self._insert_document(
                kb_id=kb_id, title=title, source_path=source_path, level=level,
                visible_dept_ids=list(visible_dept_ids), checksum=checksum,
                doc_version=doc_version, status="indexing",
                effective_date=effective_date, expire_date=expire_date,
                metadata_json=metadata_json,
            )

        try:
            figure_vector_count = 0
            figure_vectors_failed = 0
            cloud_tokens = 0
            local_tokens = 0
            content_ratio = 1.0
            lost_lines = ()
            # 代码文件走**代码感知分块**（按函数/类切，path+符号进 heading_path）：
            # 定长/Markdown 分块会把函数从中间切断，代码检索效果很差。
            if is_code_source(source_path):
                # heading_path 里**不能**放机器绝对路径：路径本来就在磁盘上（source_path 列），
                # 放进每个块会让检索语义随机器/目录变化，还把服务器布局泄进引用。
                display_path = display_source_path(self.settings, source_path)
                chunking = ChunkingResult(
                    nodes=chunk_code(
                        markdown,
                        path=display_path,
                        max_tokens=CHILD_MAX_TOKENS,
                        min_tokens=CHILD_MIN_TOKENS,
                    )
                )
                log.info(
                    "chunked_as_code",
                    source_path=source_path, display_path=display_path,
                    nodes=len(chunking.nodes),
                )
            else:
                fixed_tokens = int(
                    getattr(self.settings.retrieval, "fixed_chunk_tokens", 0) or 0
                )
                from ekbs.ingest.parser import (
                    is_spreadsheet_source,
                    is_word_source,
                    use_fixed_chunk_windows,
                )

                use_fixed = use_fixed_chunk_windows(source_path, fixed_tokens)
                log.info(
                    "chunk_route",
                    source_path=source_path,
                    fixed_chunk_tokens=fixed_tokens,
                    use_fixed=use_fixed,
                    is_word=is_word_source(source_path),
                    is_spreadsheet=is_spreadsheet_source(source_path),
                )
                if use_fixed:
                    chunking = chunk_fixed_windows(
                        markdown,
                        max_tokens=fixed_tokens,
                        tables=tables,
                        figures=figures,
                        doc_title=title,
                        source_path=source_path,
                    )
                    log.info(
                        "chunked_fixed_windows",
                        fixed_chunk_tokens=fixed_tokens,
                        nodes=len(chunking.nodes),
                        source_path=source_path,
                    )
                else:
                    chunking = chunk_markdown(
                        markdown,
                        page_map=page_map,
                        figures=figures,
                        tables=tables,
                        doc_title=title,
                        # 表行分块只对电子表格生效；判据在 chunker（pipeline 只透传来源）。
                        source_path=source_path,
                        table_row_chunks=bool(
                            getattr(self.settings.retrieval, "table_row_chunks", False)
                        ),
                        doc_metadata_line=metadata_line,
                        month_series_infer_year_from_filename=bool(
                            getattr(
                                self.settings.retrieval,
                                "month_series_infer_year_from_filename",
                                False,
                            )
                        ),
                        table_leaf_policy=str(
                            getattr(self.settings.retrieval, "table_leaf_policy", "auto")
                            or "auto"
                        ),
                        table_leaf_sample_max=int(
                            getattr(self.settings.retrieval, "table_leaf_sample_max", 64)
                            or 64
                        ),
                        table_leaf_sample_min_rows=int(
                            getattr(
                                self.settings.retrieval, "table_leaf_sample_min_rows", 200
                            )
                            or 200
                        ),
                    )
            # **零丢失守卫**：分块把"整行当标题"时文字会静默消失（实测 22 段丢 11 段，
            # 而空页率/乱码率/空 heading 全 PASS）。这里逐行核对，丢实质内容就打警告 +
            # 写进 IngestResult，让"静默丢内容"变成可见故障。
            content_ratio, lost_lines = content_coverage(markdown, chunking.nodes)
            if lost_lines:
                log.warning(
                    "chunk_content_lost",
                    doc_id=doc_id,
                    coverage=round(content_ratio, 4),
                    lost=len(lost_lines),
                    samples=list(lost_lines[:3]),
                    hint="这些行没进任何块（content∪heading_path），检索不到；看 chunker 的标题判据",
                )
            await self._apply_contextual_retrieval(title, chunking.nodes)
            self._insert_chunks(doc_id, shard_id, chunking.nodes)
            self._maybe_write_table_observations(
                doc_id, shard_id, tables, source_path=source_path
            )
            child_ids = self._child_chunk_ids(doc_id)
            if defer_vector:
                # 复核只做到"分块落库"：不调嵌入、不写分片、不发布。
                # 等清洗解析页的"向量入库"再对已（可能被编辑过的）块做 embedding。
                self._publish(
                    doc_id,
                    page_count=page_count or _page_count(page_map),
                    status="chunked",
                )
                result = IngestResult(
                    doc_id=doc_id,
                    shard_id=shard_id,
                    parent_count=len(chunking.parents),
                    child_count=len(chunking.children),
                    vector_count=0,
                    figure_vector_count=0,
                    figure_vectors_failed=0,
                    cloud_tokens=0,
                    local_tokens=0,
                    content_coverage=content_ratio,
                    content_lost_lines=len(lost_lines),
                    status="chunked",
                    checksum=checksum,
                )
                log.info("ingest_chunked", **result.as_dict())
                return result
            vectors, embed_stats = await self._embed_children(doc_id, child_ids)
            cloud_tokens = int(embed_stats.get("cloud_tokens") or 0)
            local_tokens = int(embed_stats.get("local_tokens") or 0)
            append_started = time.perf_counter()
            if vectors is not None and len(vectors):
                self.shards.append(shard_id, child_ids, vectors, personal=personal)
            faiss_append_ms = (time.perf_counter() - append_started) * 1000.0
            figures_started = time.perf_counter()
            figure_vector_count, figure_vectors_failed = (
                await self._embed_figures_multimodal(doc_id)
            )
            figures_ms = (time.perf_counter() - figures_started) * 1000.0
            fts_started = time.perf_counter()
            self._index_fts(doc_id, shard_id, chunking.nodes)
            fts_ms = (time.perf_counter() - fts_started) * 1000.0
            self._grant_extra_depts(doc_id, placement.extra_grants, level)
            publish_started = time.perf_counter()
            self._publish(
                doc_id,
                page_count=page_count or _page_count(page_map),
                status="published",
            )
            publish_ms = (time.perf_counter() - publish_started) * 1000.0
            log.info(
                "ingest_stage_timing",
                doc_id=doc_id,
                chunks=len(child_ids),
                embed_ms=embed_stats.get("embed_ms", 0.0),
                embed_batches=embed_stats.get("embed_batches", 0),
                faiss_append_ms=round(faiss_append_ms, 1),
                figure_embed_ms=round(figures_ms, 1),
                fts_ms=round(fts_ms, 1),
                publish_ms=round(publish_ms, 1),
            )
        except Exception as exc:  # 失败必须落状态，不能静默停在中途态
            log.error("ingest_failed", doc_id=doc_id, error=str(exc))
            self._publish(doc_id, page_count=None, status="failed")
            raise

        await self._auto_doc_recommend(doc_id, personal=personal)

        result = IngestResult(
            doc_id=doc_id,
            shard_id=shard_id,
            parent_count=len(chunking.parents),
            child_count=len(chunking.children),
            vector_count=len(child_ids),
            figure_vector_count=figure_vector_count,
            figure_vectors_failed=figure_vectors_failed,
            cloud_tokens=cloud_tokens,
            local_tokens=local_tokens,
            content_coverage=content_ratio,
            content_lost_lines=len(lost_lines),
            status="published",
            checksum=checksum,
        )
        log.info("ingest_done", **result.as_dict())
        return result

    async def index_existing_document(self, doc_id: int) -> IngestResult:
        """对已分块（``chunked``）文档做向量入库：**不重新分块**，直接 embed 现有块。

        复核确认后用户可能已在分块预览里改过块；重新走 chunker 会把这些修改覆盖掉，
        所以这里只读 ``ekbs_chunk`` 的叶子块，嵌入后写分片/FTS/发布。
        """
        import json as _json

        with self.db.sync_connect() as conn:
            doc = conn.execute(
                "SELECT doc_id, kb_id, title, level, visible_dept_ids, status, checksum, "
                "page_count FROM ekbs_document WHERE doc_id = ?",
                (doc_id,),
            ).fetchone()
            if doc is None:
                raise ConfigError(f"文档不存在：doc_id={doc_id}")
            status = str(doc["status"])
            if status not in ("chunked", "indexing"):
                raise ConfigError(
                    f"文档状态 {status} 不能向量入库（需要 chunked）；doc_id={doc_id}"
                )
            row = conn.execute(
                "SELECT shard_id FROM ekbs_chunk WHERE doc_id = ? LIMIT 1", (doc_id,)
            ).fetchone()
            if row is None:
                raise ConfigError(f"文档没有分块，无法向量入库：doc_id={doc_id}")
            shard_id = str(row["shard_id"])
            child_ids = self._child_chunk_ids(doc_id)
            if not child_ids:
                raise ConfigError(f"文档没有可向量化的叶子块：doc_id={doc_id}")
            conn.execute(
                "UPDATE ekbs_document SET status = 'indexing', updated_at = datetime('now', '+8 hours') "
                "WHERE doc_id = ?",
                (doc_id,),
            )
            conn.commit()

        try:
            visible = _json.loads(doc["visible_dept_ids"] or "[]")
        except ValueError:
            visible = []
        placement = resolve_shard_for_document(
            level=int(doc["level"]), visible_dept_ids=list(visible), settings=self.settings
        )
        dept_code, shard_level = parse_shard_id(shard_id)
        ensure_shard_for_placement(
            self.shards,
            shard_id,
            level=shard_level,
            dept_code=dept_code,
            fingerprint=self.providers.embed.ref.fingerprint,
        )
        vectors, embed_stats = await self._embed_children(doc_id, child_ids)
        figure_vector_count = 0
        figure_vectors_failed = 0
        append_started = time.perf_counter()
        if vectors is not None and len(vectors):
            # 分块阶段用户可能在分块预览里改过块并触发过单块重嵌入；
            # 这里按 chunk_id 先清掉旧向量再统一 append，避免重复向量。
            try:
                self.shards.remove(shard_id, child_ids)
            except Exception as exc:  # noqa: BLE001 - 清理旧向量失败不应阻断入库
                log.warning("vector_cleanup_before_append_failed", doc_id=doc_id, error=str(exc)[:200])
            self.shards.append(shard_id, child_ids, vectors, personal=False)
        faiss_append_ms = (time.perf_counter() - append_started) * 1000.0
        figures_started = time.perf_counter()
        figure_vector_count, figure_vectors_failed = await self._embed_figures_multimodal(doc_id)
        figures_ms = (time.perf_counter() - figures_started) * 1000.0
        fts_started = time.perf_counter()
        self._index_fts(doc_id, shard_id, ())
        fts_ms = (time.perf_counter() - fts_started) * 1000.0
        self._grant_extra_depts(doc_id, placement.extra_grants, int(doc["level"]))
        with self.db.sync_connect() as conn:
            parent_count = int(
                conn.execute(
                    "SELECT COUNT(*) AS c FROM ekbs_chunk WHERE doc_id = ? AND chunk_type = 'parent'",
                    (doc_id,),
                ).fetchone()["c"]
            )
        publish_started = time.perf_counter()
        self._publish(doc_id, page_count=doc["page_count"], status="published")
        publish_ms = (time.perf_counter() - publish_started) * 1000.0
        log.info(
            "ingest_stage_timing",
            doc_id=doc_id,
            chunks=len(child_ids),
            embed_ms=embed_stats.get("embed_ms", 0.0),
            embed_batches=embed_stats.get("embed_batches", 0),
            faiss_append_ms=round(faiss_append_ms, 1),
            figure_embed_ms=round(figures_ms, 1),
            fts_ms=round(fts_ms, 1),
            publish_ms=round(publish_ms, 1),
        )
        await self._auto_doc_recommend(doc_id)
        result = IngestResult(
            doc_id=doc_id,
            shard_id=shard_id,
            parent_count=parent_count,
            child_count=len(child_ids),
            vector_count=len(child_ids),
            figure_vector_count=figure_vector_count,
            figure_vectors_failed=figure_vectors_failed,
            cloud_tokens=int(embed_stats.get("cloud_tokens") or 0),
            local_tokens=int(embed_stats.get("local_tokens") or 0),
            status="published",
            checksum=str(doc["checksum"] or ""),
        )
        log.info("ingest_indexed_existing", **result.as_dict())
        return result

    # ------------------------------------------------------------------
    # 落库细节
    # ------------------------------------------------------------------

    def _update_document(
        self,
        doc_id: int,
        *,
        kb_id: int,
        title: str,
        source_path: str,
        level: int,
        visible_dept_ids: list[str],
        checksum: str,
        doc_version: str,
        status: str,
        effective_date: str | None = None,
        expire_date: str | None = None,
        metadata_json: str | None = None,
    ) -> None:
        import json

        with self.db.sync_connect() as conn:
            conn.execute(
                "UPDATE ekbs_document SET kb_id = ?, title = ?, source_path = ?, level = ?, "
                "visible_dept_ids = ?, status = ?, checksum = ?, doc_version = ?, "
                "effective_date = COALESCE(?, effective_date), "
                "expire_date = COALESCE(?, expire_date), "
                "metadata_json = COALESCE(?, metadata_json), "
                "updated_at = datetime('now', '+8 hours') WHERE doc_id = ?",
                (
                    kb_id, title, source_path or title, level,
                    json.dumps(visible_dept_ids, ensure_ascii=False), status, checksum,
                    doc_version, effective_date, expire_date, metadata_json, doc_id,
                ),
            )
            conn.commit()

    def _replace_existing(self, doc_id: int, *, shard_id: str) -> None:
        """重新解析前清掉旧分块、旧 FTS 行与旧向量（三处必须同口径，见 :meth:`ingest_markdown`）。"""
        with self.db.sync_connect() as conn:
            chunk_ids = [
                int(r["chunk_id"])
                for r in conn.execute(
                    "SELECT chunk_id FROM ekbs_chunk WHERE doc_id = ?", (doc_id,)
                ).fetchall()
            ]
        if not chunk_ids:
            return
        self.fts.delete_chunk_ids(chunk_ids)
        # 重新解析前把旧向量**真删**（IDMap2 支持 remove_ids），
        # 否则每重跑一次解析就在分片里留一批孤儿向量
        with self.db.sync_connect() as conn:
            by_shard: dict[str, list[int]] = {}
            for row in conn.execute(
                "SELECT chunk_id, shard_id FROM ekbs_chunk WHERE doc_id = ?", (doc_id,)
            ).fetchall():
                by_shard.setdefault(str(row["shard_id"]), []).append(int(row["chunk_id"]))
        for shard_id, ids in by_shard.items():
            self.shards.remove(shard_id, ids)
        if self.figure_index is not None:
            self.figure_index.remove(chunk_ids)
        with self.db.sync_connect() as conn:
            from ekbs.ingest.table_observations import delete_observations_for_doc

            delete_observations_for_doc(conn, doc_id)
            conn.execute("DELETE FROM ekbs_chunk WHERE doc_id = ?", (doc_id,))
            conn.commit()
        # 这是**正常路径**，不是告警：上面已连同分块与 FTS 一起把旧向量真删了。
        # 早期这里用 warning + "请跑 rebuild_shard" 是因为 IndexFlatIP 删不掉向量；
        # 换 IDMap2 之后那条提示已经不成立，留着会让运维白跑一次全量重建。
        log.info(
            "reingest_vectors_removed",
            doc_id=doc_id,
            shard_id=shard_id,
            removed_vectors=len(chunk_ids),
        )

    def _insert_document(
        self,
        *,
        kb_id: int,
        title: str,
        source_path: str,
        level: int,
        visible_dept_ids: list[str],
        checksum: str,
        doc_version: str,
        status: str,
        effective_date: str | None = None,
        expire_date: str | None = None,
        metadata_json: str | None = None,
    ) -> int:
        import json

        with self.db.sync_connect() as conn:
            conn.execute(
                "INSERT INTO ekbs_document(kb_id, title, source_path, level, visible_dept_ids, "
                "status, checksum, doc_version, effective_date, expire_date, metadata_json, "
                "created_at, updated_at) "
                "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, datetime('now', '+8 hours'), datetime('now', '+8 hours'))",
                (
                    kb_id, title, source_path or title, level,
                    json.dumps(visible_dept_ids, ensure_ascii=False), status, checksum,
                    doc_version, effective_date, expire_date, metadata_json,
                ),
            )
            doc_id = int(conn.execute("SELECT last_insert_rowid() AS id").fetchone()["id"])
            conn.commit()
        return doc_id

    def _maybe_write_table_observations(
        self,
        doc_id: int,
        shard_id: str,
        tables: Sequence[TableInput],
        *,
        source_path: str,
    ) -> None:
        """有 HTML 表则按表型双写观测行（xlsx / docx / pdf 一视同仁）。

        * **观测双写**：只要 ``tables`` 非空就分类写入 —— Word/PDF 经 MinerU/Office
          抽出的 ``table_body`` 同样可做台账查找、印刷合计等；
        * **月份熔长叶子 / ``table_row_chunks``**：仍只在电子表格路径生效（见
          ``chunker`` + ``is_spreadsheet_source``），避免把 Word 排版表拆成行噪声。
        """
        if not tables or is_code_source(source_path):
            return
        if not bool(
            getattr(self.settings.retrieval, "table_observations_enabled", True)
        ):
            log.info(
                "table_observations_disabled",
                doc_id=doc_id,
                tables=len(tables),
            )
            from ekbs.ingest.numeric_bypass import clear_numeric_bypass_metadata
            from ekbs.ingest.table_observations import delete_observations_for_doc

            with self.db.sync_connect() as conn:
                delete_observations_for_doc(conn, doc_id)
                clear_numeric_bypass_metadata(conn, doc_id)
                conn.commit()
            return
        from ekbs.ingest.table_observations import write_observations_for_tables

        from ekbs.ingest.numeric_bypass import stamp_numeric_bypass_metadata

        with self.db.sync_connect() as conn:
            write_observations_for_tables(
                conn,
                doc_id=doc_id,
                shard_id=shard_id,
                tables=tables,
                source_path=source_path,
            )
            stamp_numeric_bypass_metadata(conn, doc_id, source_path)
            conn.commit()

    def _insert_chunks(self, doc_id: int, shard_id: str, nodes: Sequence[ChunkNode]) -> None:
        """按 ``seq`` 顺序插入，把子块的 ``parent_index`` 解析成真实 ``parent_id``。"""
        with self.db.sync_connect() as conn:
            id_by_index: dict[int, int] = {}
            for index, node in enumerate(nodes):
                parent_id = (
                    id_by_index.get(node.parent_index)
                    if node.parent_index is not None
                    else None
                )
                conn.execute(
                    "INSERT INTO ekbs_chunk(doc_id, parent_id, chunk_type, seq, content, "
                    "token_count, heading_path, page_from, page_to, figure_id, image_path, "
                    "shard_id, embedding_fingerprint, table_group) "
                    "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                    (
                        doc_id, parent_id, node.chunk_type, node.seq, node.content,
                        node.token_count, node.heading_path, node.page_from, node.page_to,
                        node.figure_id, node.image_path, shard_id,
                        self.providers.embed.ref.fingerprint, node.table_group,
                    ),
                )
                id_by_index[index] = int(
                    conn.execute("SELECT last_insert_rowid() AS id").fetchone()["id"]
                )
            conn.commit()

    def _child_chunk_ids(self, doc_id: int) -> list[int]:
        """**可向量化/可检索**的块 id —— 口径见 :mod:`ekbs.ingest.retrievable`。

        「叶子块才是检索单元」：代码符号块进向量；Markdown 父容器不重复入向量；
        ``figure`` 不在白名单（只作文字分片附件，不进向量/FTS）。
        """
        with self.db.sync_connect() as conn:
            return retrievable_chunk_ids(conn, doc_id=doc_id)

    def _index_fts(self, doc_id: int, shard_id: str, nodes: Sequence[ChunkNode]) -> None:
        with self.db.sync_connect() as conn:
            rows = conn.execute(
                "SELECT c.chunk_id, c.content, c.heading_path, c.chunk_type FROM ekbs_chunk c "
                f"WHERE c.doc_id = ? AND {RETRIEVABLE_PREDICATE} ORDER BY c.seq",
                (doc_id,),
            ).fetchall()
        written = self.fts.upsert_retrievable_with_doc2query(
            [
                (
                    int(r["chunk_id"]),
                    shard_id,
                    str(r["content"]),
                    r["heading_path"],
                    str(r["chunk_type"] or "child"),
                )
                for r in rows
            ],
            enabled=bool(getattr(self.settings.retrieval, "doc2query_enabled", True)),
            max_questions=int(getattr(self.settings.retrieval, "doc2query_max", 4) or 4),
        )
        log.info("fts_indexed", doc_id=doc_id, rows=written)

    async def _embed_children(self, doc_id: int, chunk_ids: Sequence[int]):
        """分批嵌入（``models.embed.batch_size``）—— **可检索叶子**（不含 figure），
        入库期失败按 `00` §2.3 排队重试。

        同时**顺手完成 token 校准的一条记录**：本方法知道"发给嵌入模型的正是这些文本"，
        所以能把「Σ本地估算（retrieval_text）」与「云端 `usage.total_tokens`」配成一对，
        写进 `ekbs.ingest.token_calib`（`02` TC-INDEX-004 的真值锚点）。
        这是唯一能拿到"同一批文本的云端真值"的位置 —— 出了这个方法就对不上了。
        """
        import numpy as np

        if not chunk_ids:
            return None, {}
        with self.db.sync_connect() as conn:
            rows = conn.execute(
                "SELECT c.chunk_id, c.content, c.heading_path, d.title AS doc_title "
                "FROM ekbs_chunk c JOIN ekbs_document d ON d.doc_id = c.doc_id "
                f"WHERE c.doc_id = ? AND {RETRIEVABLE_PREDICATE} ORDER BY c.seq",
                (doc_id,),
            ).fetchall()
        # 嵌入的是「文档名 + 标题路径 + 正文」（口径唯一，见 chunker.retrieval_text）
        texts = [
            retrieval_text(
                r["heading_path"], str(r["content"]), doc_title=str(r["doc_title"] or "")
            )
            for r in rows
        ]
        local_tokens = sum(count_tokens(text) for text in texts)
        pop_usage = getattr(self.providers.embed, "pop_usage", None)
        if callable(pop_usage):  # 清账：别把上一篇/别的用途的用量算到这一篇头上
            pop_usage()
        batch_size = max(1, int(self.settings.models.embed.batch_size))
        vectors: list[list[float]] = []
        batch_times_ms: list[float] = []
        for start in range(0, len(texts), batch_size):
            batch = texts[start : start + batch_size]
            batch_started = time.perf_counter()
            vectors.extend(await self.providers.embed.embed(batch))
            batch_times_ms.append((time.perf_counter() - batch_started) * 1000.0)
        stats: dict[str, Any] = {
            "local_tokens": local_tokens,
            "embed_batches": len(batch_times_ms),
            "embed_ms": round(sum(batch_times_ms), 1),
            "embed_avg_batch_ms": round(
                sum(batch_times_ms) / len(batch_times_ms), 1
            ) if batch_times_ms else 0.0,
            "embed_max_batch_ms": round(max(batch_times_ms), 1) if batch_times_ms else 0.0,
        }
        if callable(pop_usage):
            cloud_tokens, calls = pop_usage()
            stats["cloud_tokens"] = int(cloud_tokens)
            stats["cloud_calls"] = int(calls)
            calibration = token_calib.record(
                self.settings.data_dir,
                doc_id=doc_id,
                fingerprint=self.providers.embed.ref.fingerprint,
                # 计数口径也要绑：换词表（SDK/HF/tiktoken 回退）会改变 local_tokens，
                # 只绑嵌入指纹的话旧系数会被静默沿用
                counter=active_token_counter(),
                cloud_tokens=int(cloud_tokens),
                local_tokens=local_tokens,
            )
            if calibration:
                stats["ratio"] = int(round(calibration["ratio"] * 1000))
        log.info(
            "embedding_timing",
            doc_id=doc_id,
            chunks=len(texts),
            batches=int(stats.get("embed_batches") or 0),
            total_ms=stats.get("embed_ms", 0.0),
            avg_batch_ms=stats.get("embed_avg_batch_ms", 0.0),
            max_batch_ms=stats.get("embed_max_batch_ms", 0.0),
        )
        array = np.asarray(vectors, dtype="float32")
        expected_dim = int(self.providers.embed.ref.dim or 0)
        if expected_dim and array.shape[1] != expected_dim:
            raise ConfigError(
                f"嵌入维度 {array.shape[1]} ≠ 配置 dim {expected_dim}（C3：模型与配置不一致）"
            )
        return array, stats

    async def _embed_figures_multimodal(self, doc_id: int) -> tuple[int, int]:
        """figure 多模态向量（可选旁路）。默认关闭：图片只作文字附件，不写图向量。"""
        import numpy as np

        if not bool(getattr(self.settings.retrieval, "figure_multimodal", False)):
            return 0, 0
        if self.figure_index is None or self.providers.multimodal is None:
            return 0, 0
        with self.db.sync_connect() as conn:
            rows = conn.execute(
                "SELECT chunk_id, image_path FROM ekbs_chunk "
                "WHERE doc_id = ? AND chunk_type = 'figure' "
                "AND image_path IS NOT NULL AND TRIM(image_path) != '' "
                "ORDER BY seq",
                (doc_id,),
            ).fetchall()
        if not rows:
            return 0, 0
        data_dir = self.settings.data_dir
        vectors: list[list[float]] = []
        chunk_ids: list[int] = []
        failed: list[int] = []
        mm = self.providers.multimodal
        for row in rows:
            rel = str(row["image_path"])
            path = (data_dir / rel).resolve()
            if not path.is_file():
                log.warning(
                    "figure_mm_missing_file",
                    doc_id=doc_id,
                    chunk_id=int(row["chunk_id"]),
                    image_path=rel,
                )
                continue
            vector: list[float] | None = None
            last_error = ""
            # 单张图的向量化失败**必须重试**：多模态端点会偶发连接错误/限流（实测
            # `HTTPSConnectionPool(host='dashscope.aliyuncs.com')`），旧实现只记一条 warning
            # 就跳过 —— 结果是图片进了库却**没有向量**，「存了但搜不到」，而文档照样
            # published，除人工比对文件之外没有任何信号（实测 2/201 张图如此）。
            for attempt in range(self.settings.models.multimodal_embed.max_retries):
                try:
                    vector = await mm.embed_image(path)
                    break
                except Exception as exc:  # noqa: BLE001 —— 网络/限流/解码一律重试
                    last_error = str(exc)[:160]
                    if attempt + 1 < self.settings.models.multimodal_embed.max_retries:
                        await asyncio.sleep(self.settings.models.multimodal_embed.retry_backoff_s * (attempt + 1))
            if vector is None:
                failed.append(int(row["chunk_id"]))
                log.warning(
                    "figure_mm_embed_failed",
                    doc_id=doc_id,
                    chunk_id=int(row["chunk_id"]),
                    attempts=self.settings.models.multimodal_embed.max_retries,
                    error=last_error,
                )
                continue
            vectors.append(vector)
            chunk_ids.append(int(row["chunk_id"]))
        if failed:
            # 汇总一条：**可观测**比"默默少几个向量"重要（`IngestResult.figure_vectors_failed`）
            log.warning(
                "figure_mm_partial",
                doc_id=doc_id,
                failed=len(failed),
                chunk_ids=failed[:20],
                hint="这些图片已成为「存了但搜不到」的孤儿块，需重嵌入",
            )
        if not vectors:
            return 0, len(failed)
        written = self.figure_index.upsert(
            np.asarray(vectors, dtype="float32"), chunk_ids
        )
        log.info("figure_mm_indexed", doc_id=doc_id, figures=written, failed=len(failed))
        return written, len(failed)

    def _grant_extra_depts(
        self, doc_id: int, extra_grants: Sequence[tuple[str, str]], level: int
    ) -> None:
        """多部门文档：向量只存一份，其余部门靠 **shard 级 ACL allow** 授权（`06` §2.2）。"""
        if not extra_grants:
            return
        with self.db.sync_connect() as conn:
            for dept_ref, shard_id in extra_grants:
                conn.execute(
                    "INSERT INTO ekbs_acl_entry(object_type, object_id, subject_type, "
                    "subject_id, permission, effect, created_at) "
                    "VALUES ('shard', ?, 'dept', ?, 'read', 'allow', datetime('now', '+8 hours')) "
                    "ON CONFLICT(object_type, object_id, subject_type, subject_id, permission) "
                    "DO NOTHING",
                    (shard_id, str(dept_ref)),
                )
            # ACL 与 policy_version 自增**必须同事务**（06 §2.6），否则旧缓存会继续被复用
            bump_policy_version(conn, reason=f"ingest_extra_depts:doc={doc_id}")
            conn.commit()

    def _publish(self, doc_id: int, *, page_count: int | None, status: str) -> None:
        with self.db.sync_connect() as conn:
            conn.execute(
                "UPDATE ekbs_document SET status = ?, page_count = COALESCE(?, page_count), "
                "updated_at = datetime('now', '+8 hours'), parse_path = COALESCE(parse_path, ?) "
                "WHERE doc_id = ?",
                (status, page_count, None, doc_id),
            )
            conn.commit()

    async def _auto_doc_recommend(self, doc_id: int, *, personal: bool = False) -> None:
        """发布成功后补 tier-3 代表问句；失败只打日志，不回滚入库。

        调用方（worker / 管理台 approve）应先设 ``self.answer_runtime = Runtime``，
        以便 rerank 验证；缺省时仍会 LLM 生成并落 ``pending``。

        个人私有库默认跳过：每份都要 LLM+rerank，拖长「上传→可问」；私有库也不走发现推荐。
        """
        if personal:
            log.info("doc_recommend_skipped", doc_id=doc_id, reason="personal_kb")
            return
        try:
            from ekbs.recommend import ensure_doc_recommend_after_publish

            rt = getattr(self, "answer_runtime", None)
            if rt is None:
                class _RecRuntime:
                    pass

                rt = _RecRuntime()
                rt.db = self.db
                rt.settings = self.settings
                rt.providers = self.providers

                class _NoPipeline:
                    async def retrieve(self, *_a, **_k):  # noqa: ANN001
                        return type("R", (), {"chunks": []})()

                rt.pipeline = _NoPipeline()
            outcome = await ensure_doc_recommend_after_publish(rt, int(doc_id))
            log.info(
                "doc_recommend_after_publish",
                doc_id=doc_id,
                **{k: v for k, v in outcome.items() if k != "doc_id"},
            )
        except Exception as exc:  # noqa: BLE001 - 推荐失败不得拖垮入库
            log.warning(
                "doc_recommend_after_publish_failed",
                doc_id=doc_id,
                error=str(exc)[:200],
            )


def _page_count(page_map: Sequence[tuple[int, int, int]] | None) -> int | None:
    if not page_map:
        return None
    return max(page for _, page, _ in page_map) if page_map else None


def text_token_count(text: str) -> int:
    """便于工具与测试复用的 token 计数别名。"""
    return count_tokens(text)

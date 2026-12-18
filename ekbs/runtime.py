"""运行时容器 —— 把配置、DB、模型、权限、索引、链路装配成一个对象。

四个 launchd 进程（api / dingtalk / worker / scheduler）各自构造一次 :class:`Runtime`，
因此这里也是**启动自检**的唯一落点（`00` §2.3 的「拒绝启动」类故障）：

1. Schema 自检（29 表 / 12 触发器 / WAL / integrity）；
2. 嵌入指纹一致性（分片登记的指纹 ≠ 当前模型指纹 → 拒绝启动）；
3. 合规闸状态（``corpus_egress_ack``）只记录，不阻断在线问答。
"""

from __future__ import annotations

import asyncio
from dataclasses import dataclass
from pathlib import Path

from ekbs.authz import AuthzService
from ekbs.cache.store import CacheStore
from ekbs.config import Secrets, Settings, load_settings
from ekbs.db import Database, SchemaReport
from ekbs.errors import EmbeddingFingerprintMismatch
from ekbs.index.faiss_store import ShardIndexManager
from ekbs.index.figure_faiss import FigureIndex
from ekbs.index.fts import FtsIndex
from ekbs.logging import configure_logging, get_logger
from ekbs.permission.acl import DocumentGate
from ekbs.permission.context import PermContext
from ekbs.permission.router import ShardRouter
from ekbs.provider.registry import (
    Providers,
    build_providers,
    build_query_expand_llm,
    build_query_rewrite_llm,
)
from ekbs.ratelimit import RateLimiter
from ekbs.retrieval.pipeline import RetrievalPipeline
from ekbs.security import ContentGuard
from ekbs.prompts import PromptStore, set_prompt_store
from ekbs.session import QueryRewriter, SessionStore

log = get_logger(component="runtime")


def _disk_used_pct_from_df(path: Path) -> float | None:
    """与 ``df`` 的 Capacity 列对齐（macOS APFS 上与「磁盘工具」一致）。

    ``shutil.disk_usage`` 的 ``used/total`` 在 APFS 上会偏大（容器总量作分母）；
    运维/用户对照时应以 ``df -Pk`` 为准。
    """
    import subprocess

    try:
        proc = subprocess.run(
            ["df", "-Pk", str(path)],
            capture_output=True,
            text=True,
            check=False,
            timeout=5,
        )
    except (OSError, subprocess.SubprocessError):
        return None
    if proc.returncode != 0 or not proc.stdout.strip():
        return None
    line = proc.stdout.strip().splitlines()[-1]
    parts = line.split()
    if len(parts) < 5:
        return None
    cap = parts[4].rstrip("%")
    try:
        return round(float(cap), 2)
    except ValueError:
        pass
    try:
        used_k = int(parts[2])
        avail_k = int(parts[3])
    except ValueError:
        return None
    denom = used_k + avail_k
    if denom <= 0:
        return 0.0
    return round(100 * used_k / denom, 2)


@dataclass
class Runtime:
    settings: Settings
    secrets: Secrets
    db: Database
    providers: Providers
    cache: CacheStore
    router: ShardRouter
    gate: DocumentGate
    shards: ShardIndexManager
    fts: FtsIndex
    pipeline: RetrievalPipeline
    rate_limiter: RateLimiter
    sessions: SessionStore
    content_guard: ContentGuard
    authz: AuthzService
    schema: SchemaReport
    #: figure 多模态旁路索引；未启用时为 None
    figure_index: FigureIndex | None = None

    # ------------------------------------------------------------------
    # 构造
    # ------------------------------------------------------------------

    @classmethod
    def create(
        cls,
        settings: Settings | None = None,
        *,
        service: str = "api",
        init_schema: bool = False,
        strict_shards: bool = True,
    ) -> "Runtime":
        """``strict_shards=False`` **只给迁移工具用**（如 `rebuild_shard`）。

        为什么需要：换嵌入模型/编码变体后，分片登记的指纹与新模型不一致 ——
        而"重嵌重建"这个唯一的修复手段本身也要先建 Runtime。严格模式会让
        **服务和修复工具一起被拒**（实测死锁：`load_active` 抛
        `EmbeddingFingerprintMismatch`，连 `--dry-run` 都跑不起来）。
        服务进程永远保持 ``True``（C3：拒绝启动，绝不混用向量）。
        """
        settings = settings or load_settings()
        configure_logging(settings, service)
        settings.ensure_dirs()

        secrets = Secrets()
        db = Database(settings)
        if init_schema:
            # 仅显式入口（ekbs.tools.*）会走到这里；服务进程一律严格自检
            schema, created = db.ensure_schema()
            if created:
                log.warning("schema_created_by_tool", path=str(db.path), tables=schema.tables)
        schema = db.require_ready()
        providers = build_providers(settings, secrets)
        cache = CacheStore(db, settings)
        router = ShardRouter(db, settings)
        gate = DocumentGate(db, settings)
        shards = ShardIndexManager(
            db,
            settings,
            dim=settings.models.embed.dim,
            fingerprint=providers.embed.ref.fingerprint,
        )
        fts = FtsIndex(db)

        figure_index: FigureIndex | None = None
        if providers.multimodal is not None:
            mm_dim = int(providers.multimodal.ref.dim or settings.models.multimodal_embed.dim)
            figure_path = settings.data_paths()["index"] / "figures.faiss"
            figure_index = FigureIndex(figure_path, dim=mm_dim)
            log.info(
                "figure_index_ready",
                path=str(figure_path),
                dim=mm_dim,
                vectors=figure_index.vector_count,
                model=providers.multimodal.ref.ident,
            )

        # 启动自检②：分片指纹一致性（C3）。全部不符 → 拒绝启动。
        active = shards.registry()
        if active:
            if strict_shards:
                shards.load_active(strict=True)
            else:
                # 迁移工具模式：跳过指纹不一致的分片（它们正是待重建对象），其余照常加载
                loaded = shards.load_active(strict=False)
                log.warning(
                    "shards_loaded_non_strict",
                    registered=len(active),
                    loaded=len(loaded),
                    hint="迁移工具模式：指纹不一致的分片将被重建",
                )
            log.info("shards_loaded", count=len(active), dim=shards.dim)

        sessions = SessionStore(db, settings)
        prompt_store = PromptStore(Path(settings.data_dir) / "prompts" / "overrides.json")
        set_prompt_store(prompt_store)
        expand_llm = build_query_expand_llm(settings, secrets)
        # 未配 query_rewrite.model 时与回答共用 LLM；配了则改写单独一条链路。
        rewrite_llm = build_query_rewrite_llm(settings, secrets) or providers.llm
        rewriter = QueryRewriter(
            settings=settings, llm=rewrite_llm, expand_llm=expand_llm,
        )
        authz = AuthzService(db)
        content_guard = ContentGuard(
            sensitive_words_path=settings.security.get("sensitive_words_path", "config/sensitive_words.txt"),
            enabled=bool(settings.security.get("content_security_enabled", True)),
        )
        pipeline = RetrievalPipeline(
            db=db, settings=settings, providers=providers, cache=cache, gate=gate,
            shard_manager=shards, fts=fts, session_store=sessions, rewriter=rewriter,
            content_guard=content_guard, figure_index=figure_index,
        )
        rate_limiter = RateLimiter(db, settings)
        log.info(
            "runtime_ready",
            service=service,
            env=settings.app.env,
            db=str(db.path),
            tables=schema.tables,
            triggers=schema.triggers,
            embed=providers.embed.ref.ident,
            embed_fingerprint=providers.embed.ref.fingerprint[:12],
            multimodal=(
                providers.multimodal.ref.ident if providers.multimodal else "disabled"
            ),
            rerank=providers.rerank.ref.ident if providers.rerank else "disabled",
            llm=providers.llm.ref.ident,
            query_expand=(
                expand_llm.ref.ident if expand_llm is not None else "rules"
            ),
            query_rewrite=rewrite_llm.ref.ident,
            corpus_egress_ack=settings.permission.corpus_egress_ack,
            l3_ingest_enabled=settings.permission.l3_ingest_enabled,
            #: 本次启动允许的出网主机（白名单在 ``ekbs/egress.py``，启动时已校验）。
            #: 记在这里是为了排查「这个进程到底被允许往哪发数据」——
            #: 出事时不必再读配置推算一遍。
            egress_hosts=",".join(settings.egress_hosts),
        )
        return cls(
            settings=settings, secrets=secrets, db=db, providers=providers, cache=cache,
            router=router, gate=gate, shards=shards, fts=fts, pipeline=pipeline,
            rate_limiter=rate_limiter, sessions=sessions, content_guard=content_guard,
            authz=authz, schema=schema, figure_index=figure_index,
        )

    # ------------------------------------------------------------------
    # 权限上下文（唯一的构建入口）
    # ------------------------------------------------------------------

    async def perm_context(self, user_id: int) -> PermContext:
        """按用户构建权限上下文；纯 SQLite，放线程池执行（`03` §4.1）。"""
        return await asyncio.to_thread(self.router.build_context, user_id)

    # ------------------------------------------------------------------
    # 自检
    # ------------------------------------------------------------------

    def fingerprint_match(self) -> bool:
        """所有 active 分片的登记指纹是否与当前嵌入模型一致。"""
        current = self.providers.embed.ref.fingerprint
        return all(row.embedding_fingerprint == current for row in self.shards.registry())

    def disk_used_pct(self) -> float:
        """``data_dir`` **所在卷**的已用空间占比（百分数），用于 80%/90% 水位告警。

        口径优先 ``df -Pk`` 的 Capacity（与 macOS/Linux 磁盘工具一致）；
        不是 ``data_dir`` 目录本身体积——管理台「本库占用」见 :meth:`data_dir_bytes`。
        """
        import shutil

        path = self.settings.data_dir.resolve()
        pct = _disk_used_pct_from_df(path)
        if pct is not None:
            return pct
        usage = shutil.disk_usage(str(path))
        return round(usage.used / usage.total * 100, 2)

    def data_dir_bytes(self) -> int:
        """``data_dir`` 目录树内所有普通文件的体积之和（字节）。"""
        import os

        base = self.settings.data_dir.resolve()
        if not base.is_dir():
            return 0
        total = 0
        stack: list[Path] = [base]
        while stack:
            current = stack.pop()
            try:
                with os.scandir(current) as entries:
                    for entry in entries:
                        try:
                            if entry.is_symlink():
                                continue
                            if entry.is_file(follow_symlinks=False):
                                total += entry.stat(follow_symlinks=False).st_size
                            elif entry.is_dir(follow_symlinks=False):
                                stack.append(Path(entry.path))
                        except OSError:
                            continue
            except OSError:
                continue
        return total

    def data_dir_writable(self) -> bool:
        probe = Path(self.settings.data_paths()["tmp"]) / ".write_probe"
        try:
            probe.write_text("ok", encoding="utf-8")
            probe.unlink(missing_ok=True)
            return True
        except OSError:
            return False

    async def aclose(self) -> None:
        await self.db.aclose()


__all__ = ["Runtime", "EmbeddingFingerprintMismatch"]

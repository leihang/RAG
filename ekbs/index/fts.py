"""SQLite FTS5 全文检索（BM25）—— `01` §5.2、`03` §5.3、`docs/spec/10` §8。

三个易错点，都在本文件里处理：

1. **预分词**：写入前用 jieba 切好、空格连接存入 ``content_tok``，
   查询侧用同一分词口径；FTS5 的 ``tokenize='unicode61'`` 只做二次切分。
2. **权限必须 SQL 下推**：``shard_id IN (…)`` 是第一道，其次密级/状态/时效/部门。
   取回后再过滤等于把无权内容读进了进程（`03` §5.3）。
3. **同 chunk 去重**：doc2query 会让同一 ``chunk_id`` 有多行，必须
   ``GROUP BY chunk_id`` 取 ``MIN(bm25(...))``，否则 RRF 会把一行当多个候选（`06` §5.4）。
"""

from __future__ import annotations

import os
import re
from dataclasses import dataclass
from pathlib import Path
from typing import Iterable, Sequence

from ekbs.db import Database
from ekbs.logging import get_logger

log = get_logger(component="fts")

#: **用户词典**（部署物，不是源码）：把语料里的编号/术语加成整词。
#: 实测动机：`DOC-GC-01-01` 被切成 `['doc','-','gc','-','01','-','01']`（7 个碎片）、
#: `UNIT-01-11-1F02` 同样 7 片 —— 碎片进倒排索引等于精确匹配失效。
#: 候选用 `ekbs.tools.build_userdict` 挖（含噪声过滤 + 人工评审），再由 `ekbs.tools.rebuild_fts`
#: 重建 `content_tok`（**只重建 FTS，不动向量**）。
_USERDICT_ENV = "EKBS_USERDICT_PATH"
_USERDICT_STATE: str | None = None


def userdict_path() -> Path | None:
    """用户词典路径：环境变量 → ``<repo>/var/dict/userdict.txt`` → ``~/.ekbs/userdict.txt``。"""
    explicit = os.environ.get(_USERDICT_ENV)
    candidates = (
        [Path(explicit)]
        if explicit
        else [
            Path(__file__).resolve().parents[2] / "var/dict/userdict.txt",
            Path.home() / ".ekbs" / "userdict.txt",
        ]
    )
    for path in candidates:
        if path.is_file():
            return path
    return None


def ensure_userdict(*, force: bool = False) -> str:
    """惰性加载 jieba 用户词典，返回状态串（供 ``/health/deps.fts_userdict`` 与日志）。

    词典是**可选增强**：缺失或格式坏掉都**不能拖垮检索链路**（与 Qwen 词表同样的取舍），
    但状态必须能看见 —— 否则"以为加了词典、其实没生效"。
    """
    global _USERDICT_STATE
    if _USERDICT_STATE is not None and not force:
        return _USERDICT_STATE
    path = userdict_path()
    if path is None:
        _USERDICT_STATE = "none"
        return _USERDICT_STATE
    try:
        import jieba

        words = sum(
            1
            for line in path.read_text(encoding="utf-8").splitlines()
            if line.strip() and not line.lstrip().startswith("#")
        )
        jieba.load_userdict(str(path))
        _USERDICT_STATE = f"{path} ({words} 词)"
        log.info("fts_userdict_loaded", path=str(path), words=words)
    except Exception as exc:  # noqa: BLE001
        _USERDICT_STATE = f"error:{exc}"
        log.warning("fts_userdict_failed", path=str(path), error=str(exc))
    return _USERDICT_STATE


def reset_userdict_state() -> None:
    """清掉"已加载"标记（测试用；注意 jieba 全局词典本身无法卸载）。"""
    global _USERDICT_STATE
    _USERDICT_STATE = None


def tokenize(text: str) -> list[str]:
    """jieba 分词（写入与查询两侧共用，口径必须一致）。"""
    import jieba

    ensure_userdict()
    return [token.strip().lower() for token in jieba.lcut(text or "") if token.strip()]


#: 编号/表号/日期类整词：字母数字串 + 至少一个 `-` 或 `/` 分段（`DOC-GC-01-01`、`UNIT-01-11-1F02`、`2026-11-03`）。
#: 为什么单独抽：jieba 会把这类串切成 7 个碎片（`xj / - / 01 / …`），碎片进倒排等于精确匹配失效。
#: 与本函数**双端一致**地抽取，等于一个零维护的「自动词典」，不需要 `userdict.txt`。
_CJK_CODE_RE = re.compile(r"[A-Za-z0-9]{2,}(?:[-/][A-Za-z0-9]+){1,}")


def _analyze(text: str) -> list[str]:
    """写入与查询**共用**的分词口径：jieba 词 + 编号/日期类整词（双端一致，防切碎）。"""
    tokens = tokenize(text)
    for code in _CJK_CODE_RE.findall(text or ""):
        whole = code.lower()
        if whole not in tokens:
            tokens.append(whole)
    return tokens


def tokenize_for_fts(text: str) -> str:
    """写入 FTS5 的 ``content_tok``：空格连接的 jieba 词串 + 编号/日期整词。"""
    return " ".join(_analyze(text))


#: 查询侧停用：单字虚词/系词进 OR 会把半个库捞进来（「是/的/换」），冲掉「填料」真命中。
#: 写入侧仍保留原文分词，避免旧索引与重建口径分叉。
_QUERY_STOP_TOKENS = frozenset(
    {
        "是",
        "的",
        "了",
        "吗",
        "呢",
        "啊",
        "吧",
        "么",
        "在",
        "和",
        "与",
        "或",
        "及",
        "等",
        "被",
        "把",
        "对",
        "就",
        "都",
        "也",
        "很",
        "还",
        "又",
        "而",
        "什么",
        "怎么",
        "如何",
        "多少",
        "一下",
        "请问",
    }
)


def to_match_query(text: str) -> str:
    """构造 FTS5 MATCH 查询串：每个词加双引号（防语法注入），词间 OR。

    有实质词时丢掉停用词；若过滤后为空（问句全是虚词）再退回全部分词，避免 MATCH 空串。
    """
    tokens = _analyze(text)
    if not tokens:
        return ""
    kept = [t for t in tokens if t not in _QUERY_STOP_TOKENS and len(t) >= 2]
    if not kept:
        kept = [t for t in tokens if t not in _QUERY_STOP_TOKENS] or list(tokens)
    return " OR ".join('"' + token.replace('"', '""') + '"' for token in kept)


@dataclass(frozen=True)
class FtsHit:
    chunk_id: int
    shard_id: str
    score: float  # bm25()：**越小越相关**


class FtsIndex:
    """``ekbs_chunk_fts`` 的读写封装。"""

    def __init__(self, db: Database) -> None:
        self.db = db

    # ------------------------------------------------------------------
    # 写
    # ------------------------------------------------------------------

    def upsert_chunks(self, rows: Sequence[tuple[int, str, str, str | None]]) -> int:
        """写入 ``[(chunk_id, shard_id, content, heading_path), …]``。

        与 ``ekbs_chunk`` 写入放同一事务由调用方负责（`01` §5.2 的一致性要求）。
        """
        if not rows:
            return 0
        payload = [
            (tokenize_for_fts(content), tokenize_for_fts(heading or ""), str(chunk_id), shard_id)
            for chunk_id, shard_id, content, heading in rows
        ]
        with self.db.sync_connect() as conn:
            conn.executemany(
                "INSERT INTO ekbs_chunk_fts(content_tok, heading_path_tok, chunk_id, shard_id) "
                "VALUES (?, ?, ?, ?)",
                payload,
            )
            conn.commit()
        return len(payload)

    def upsert_retrievable_with_doc2query(
        self,
        rows: Sequence[tuple[int, str, str, str | None, str]],
        *,
        enabled: bool = True,
        max_questions: int = 4,
    ) -> int:
        """写原文 FTS 行，并按需追加 Doc2Query 假设问句行。

        ``rows``: ``(chunk_id, shard_id, content, heading_path, chunk_type)``
        """
        base = [
            (int(chunk_id), shard_id, content, heading)
            for chunk_id, shard_id, content, heading, _ctype in rows
        ]
        written = self.upsert_chunks(base)
        if not enabled or not rows:
            return written
        from ekbs.ingest.doc2query import fts_doc2query_rows

        extra = fts_doc2query_rows(rows, max_questions=max_questions)
        if extra:
            written += self.upsert_chunks(extra)
        return written

    def delete_chunk_ids(self, chunk_ids: Iterable[int]) -> int:
        ids = [str(int(c)) for c in chunk_ids]
        if not ids:
            return 0
        placeholders = ",".join("?" for _ in ids)
        with self.db.sync_connect() as conn:
            cursor = conn.execute(
                f"DELETE FROM ekbs_chunk_fts WHERE chunk_id IN ({placeholders})", tuple(ids)
            )
            conn.commit()
            return int(cursor.rowcount or 0)

    def count(self) -> int:
        with self.db.sync_connect() as conn:
            return int(conn.execute("SELECT COUNT(*) FROM ekbs_chunk_fts").fetchone()[0])

    # ------------------------------------------------------------------
    # 读
    # ------------------------------------------------------------------

    def search(
        self,
        query: str,
        *,
        shard_ids: Sequence[str],
        clearance: int,
        dept_chain: Sequence[str],
        top_k: int,
        acl_allow_shards: Sequence[str] = (),
        subjects: Sequence[tuple[str, str]] = (),
    ) -> list[FtsHit]:
        """BM25 召回；权限条件全部下推到 SQL（`03` §5.3）。

        可见性 OR 组与 ``DocumentGate.can_read_document`` 的**放行规则**逐条对齐
        （公开 / 内部公开 / 部门命中 / K6 shard 级 allow / document 级 allow）——
        否则跨部门授权用户的稀疏路会被部门交集条件清空，混合检索静默退化为单路。
        **deny 不下推**：召回允许超取，最终授权由 D18/C5 双闸兜底。
        """
        match_query = to_match_query(query)
        if not match_query or not shard_ids:
            return []
        import json

        sql = """
            SELECT c.chunk_id           AS chunk_id,
                   c.shard_id           AS shard_id,
                   bm25(ekbs_chunk_fts) AS score
              FROM ekbs_chunk_fts
              JOIN ekbs_chunk    c ON c.chunk_id = CAST(ekbs_chunk_fts.chunk_id AS INTEGER)
              JOIN ekbs_document d ON d.doc_id   = c.doc_id
             WHERE ekbs_chunk_fts MATCH :match_query
               AND c.shard_id IN (SELECT value FROM json_each(:shard_ids))
               AND d.level <= :clearance
               AND d.status = 'published'
               AND (d.effective_date IS NULL OR d.effective_date <= date('now', '+8 hours'))
               AND (d.expire_date    IS NULL OR d.expire_date    >  date('now', '+8 hours'))
               AND (d.level = 1
                    OR json_array_length(d.visible_dept_ids) = 0
                    OR EXISTS (SELECT 1 FROM json_each(d.visible_dept_ids) v
                                WHERE v.value IN (SELECT value FROM json_each(:dept_chain)))
                    OR c.shard_id IN (SELECT value FROM json_each(:acl_allow_shards))
                    OR EXISTS (SELECT 1 FROM ekbs_acl_entry a
                                WHERE a.object_type = 'document'
                                  AND a.object_id = CAST(d.doc_id AS TEXT)
                                  AND a.effect = 'allow'
                                  AND a.permission IN ('read', 'manage')
                                  AND (a.expire_at IS NULL OR a.expire_at > datetime('now', '+8 hours'))
                                  AND (a.subject_type, a.subject_id) IN (
                                       SELECT json_extract(value, '$[0]'),
                                              json_extract(value, '$[1]')
                                         FROM json_each(:subjects))))
             ORDER BY score ASC
             LIMIT :fetch_limit
        """
        params = {
            "match_query": match_query,
            "shard_ids": json.dumps(list(shard_ids), ensure_ascii=False),
            "clearance": int(clearance),
            "dept_chain": json.dumps([str(d) for d in dept_chain], ensure_ascii=False),
            "acl_allow_shards": json.dumps([str(s) for s in acl_allow_shards], ensure_ascii=False),
            "subjects": json.dumps(
                [[str(t), str(i)] for t, i in subjects], ensure_ascii=False
            ),
            # 多取几倍再在 Python 里去重：同一 chunk 可能有多行（doc2query 生成的问题），
            # 去重会减少有效候选数，多取可避免召回被挤掉。
            "fetch_limit": max(int(top_k) * 4, int(top_k) + 20),
        }
        with self.db.sync_connect() as conn:
            rows = conn.execute(sql, params).fetchall()

        # 按 chunk_id 去重，保留 bm25 最小（最相关）的那行，并保持整体有序。
        # ⚠️ 这里**不能**用 SQL 的 `GROUP BY chunk_id ... MIN(bm25(...))`：SQLite 的 FTS5
        #    辅助函数在**任何聚合上下文**下都会报
        #    "unable to use function bm25 in the requested context"
        #    （窗口函数 ROW_NUMBER() 同样不行，已实测）。`docs/spec/10` §8 给的是聚合写法，
        #    落地时按本实现改写；语义（同 chunk 只算一个候选、取最相关分数）保持一致。
        best: dict[int, FtsHit] = {}
        order: list[int] = []
        for row in rows:
            chunk_id = int(row["chunk_id"])
            if chunk_id in best:
                continue
            best[chunk_id] = FtsHit(
                chunk_id=chunk_id, shard_id=str(row["shard_id"]), score=float(row["score"])
            )
            order.append(chunk_id)
            if len(order) >= int(top_k):
                break
        return [best[chunk_id] for chunk_id in order]

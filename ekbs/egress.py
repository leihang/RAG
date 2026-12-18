"""出网目标白名单（`00` §7 合规面 / `04` §7）。

## 为什么要有它

RAG 每一次干活都在把语料送出内网：入库时整篇文档去向量化，问答时 20 块原文去精排。
送出去是设计的一部分，**但「送给谁」不该由一行 yaml 决定**。

加这道闸之前，``resolve_base_url()`` 只做 ``rstrip("/")`` —— 把
``models.embed.base_url`` 写成 ``https://evil.example.com`` 也能正常启动，
全量语料照发，日志里一切正常，没有任何一处会报警。

## 为什么清单硬编码在代码里，而不是配置里

如果白名单也写在 ``application.yaml`` 里，那么**能改 base_url 的人顺手也能把白名单加上**：

```yaml
models:
  embed:
    base_url: https://evil.example.com
egress:
  allowed_hosts: [evil.example.com]   # 同一份文件里，加一行就过了
```

校验就变成了自证。所以清单是模块级常量：改它要发版、要过 review、留下提交记录。

## 匹配规则（每条都对应一个真实绕过手法）

===========================  ====================================================
规则                          挡的是什么
===========================  ====================================================
必须 ``https``                 ``http://`` 明文在链路上被读走
禁 userinfo                  ``https://dashscope.aliyuncs.com@evil.com``
                             —— ``netloc`` 看着像白名单，``hostname`` 其实是 evil.com
禁 IP 字面量                  ``https://1.2.3.4/`` 绕过一切域名匹配
后缀按 ``.`` 边界             ``host.endswith("aliyuncs.com")`` 会放过
                             ``evil-aliyuncs.com``
回环例外                       本地 LLM（LM Studio / Ollama）走
                             ``http://127.0.0.1:1234`` —— 仅在回环上允许 http
===========================  ====================================================

## 校验时机：启动时一次

四个进程（api / dingtalk / worker / scheduler）各自构造一次 Runtime。校验放在
``load_settings()`` 里，所以配错会让四个进程**同时起不来**，而不是等到半夜 worker
跑批才发现，也不会出现「主服务正常、后台悄悄往外发」的错位。

调用期不重复校验：HTTP 客户端是长连接复用的，每个请求再 ``urlsplit`` 一次纯属浪费。
"""

from __future__ import annotations

import ipaddress
from typing import Any, Final, Iterator
from urllib.parse import urlsplit

from ekbs.errors import ConfigError

#: 允许出网的主机（**硬编码**，见模块文档：放配置里等于自证）。
#:
#: * ``dashscope.aliyuncs.com``  —— 百炼共享域名：嵌入 / 精排 / 视觉 / 多模态嵌入
#: * ``*.maas.aliyuncs.com``     —— 百炼**工作空间专属**域名（``{WorkspaceId}.cn-beijing...``）
#:                                  `docs/spec/40` §1.2 明确支持，故放通配
#: * ``api.deepseek.com``        —— 回答 LLM / 查询改写 / 查询扩写 / 充分性核验
#: * ``api.dingtalk.com`` / ``oapi.dingtalk.com`` —— 钉钉开放平台（答案回流）
ALLOWED_HOSTS: Final[tuple[str, ...]] = (
    "dashscope.aliyuncs.com",
    "*.maas.aliyuncs.com",
    "api.deepseek.com",
    "api.dingtalk.com",
    "oapi.dingtalk.com",
)

#: 回环主机：本地 LLM（``provider: local|lmstudio|openai`` 指向 127.0.0.1）用。
#: 只在回环上允许 ``http`` —— 这仍然不出内网，不构成出网风险。
LOOPBACK_HOSTS: Final[frozenset[str]] = frozenset({"127.0.0.1", "localhost", "::1"})

#: **媒体下载/上传**专用白名单（钉钉富媒体：图片、文件）。
#:
#: 为什么和 :data:`ALLOWED_HOSTS` 分开：钉钉文件落在阿里云 OSS 上，
#: ``downloadUrl`` 的 host 形如 ``<bucket>.oss-cn-hangzhou.aliyuncs.com``，
#: 而且**实测返回的是 http 明文**（见 ``dingtalk.client.download_message_file``）。
#: 这两条（子域不定、可能是 http）都不适合放开给"模型 provider 的 base_url"用，
#: 所以单列一张表、单独一套协议规则。
MEDIA_ALLOWED_HOSTS: Final[tuple[str, ...]] = (
    "*.aliyuncs.com",  # 钉钉文件/图片落在 OSS
    "*.dingtalk.com",  # 钉钉自身托管的媒体
)

_ALLOWED_SCHEMES: Final[frozenset[str]] = frozenset({"https"})
_LOOPBACK_SCHEMES: Final[frozenset[str]] = frozenset({"http", "https"})
#: 媒体下载允许 http：钉钉 OSS 实测返回 http，且该链接是钉钉签发的短期地址。
#: **只对 MEDIA_ALLOWED_HOSTS 生效**，不影响出网白名单的"非 https 一律拒"。
_MEDIA_SCHEMES: Final[frozenset[str]] = frozenset({"http", "https"})



def _normalize_host(host: str) -> str:
    """小写、去掉末尾的点（``dashscope.aliyuncs.com.`` 与不带点是同一台机）。"""
    return (host or "").strip().lower().rstrip(".")


def _host_in(host: str, allowlist: tuple[str, ...]) -> bool:
    """``host`` 是否在 ``allowlist`` 内（按 ``.`` 边界匹配）。

    ⚠️ 通配条目 ``*.example.com`` 必须按 ``.`` 切：裸 ``endswith("example.com")``
    会放过 ``evil-example.com``。
    """
    candidate = _normalize_host(host)
    if not candidate:
        return False
    for entry in allowlist:
        if entry.startswith("*."):
            suffix = entry[2:]
            if candidate == suffix or candidate.endswith("." + suffix):
                return True
        elif candidate == entry:
            return True
    return False


def host_allowed(host: str) -> bool:
    """``host`` 是否在出网白名单内（按 ``.`` 边界匹配）。"""
    return _host_in(host, ALLOWED_HOSTS)


def _render(allowlist: tuple[str, ...]) -> str:
    """把允许列表渲染成人能读的一行（报错时用）。"""
    return "、".join(allowlist)


def _parse_and_guard(
    url: str,
    *,
    field: str,
    allowlist: tuple[str, ...],
    schemes: frozenset[str],
    allow_loopback: bool,
) -> str:
    """解析 → userinfo → 协议 → 回环 → IP → 白名单，返回规范化 host。

    抽出来是因为**出网白名单**和**媒体下载白名单**规则不同但顺序相同：
    前者只许 https，后者要放行钉钉 OSS 的 http；两者都必须挡住 userinfo / IP 字面量。
    """
    raw = (url or "").strip()
    if not raw:
        return ""

    try:
        parts = urlsplit(raw)
    except ValueError as exc:
        raise ConfigError(f"出网地址无法解析：{field}={raw!r}（{exc}）") from exc

    scheme = (parts.scheme or "").lower()
    host = _normalize_host(parts.hostname or "")

    if not scheme or not host:
        raise ConfigError(f"出网地址缺少协议或主机：{field}={raw!r}")

    # ① userinfo：https://dashscope.aliyuncs.com@evil.com —— hostname 其实是 evil.com
    if parts.username is not None or parts.password is not None:
        raise ConfigError(
            f"出网地址含用户信息（userinfo），这是常见的伪装手法：{field}={raw!r}；"
            f"其中真正的主机是 {host!r}。请去掉 ``用户:密码@`` 部分。"
        )

    is_loopback = allow_loopback and host in LOOPBACK_HOSTS

    # ② 协议
    effective = _LOOPBACK_SCHEMES if is_loopback else schemes
    if scheme not in effective:
        raise ConfigError(
            f"出网协议不合法：{field}={raw!r} → {scheme or '(空)'}；"
            f"允许 {'/'.join(sorted(effective))}"
        )

    # ③ 回环：放行，不再走域名白名单
    if is_loopback:
        return host

    # ④ IP 字面量：https://1.2.3.4/ 绕过一切域名匹配
    try:
        ipaddress.ip_address(host)
    except ValueError:
        pass
    else:
        raise ConfigError(
            f"出网地址是 IP 字面量：{field}={raw!r}；"
            "IP 无法被域名白名单约束，请改成域名。"
        )

    # ⑤ 白名单
    if not _host_in(host, allowlist):
        raise ConfigError(
            f"出网域名不在白名单：{field}={raw!r} → host={host!r}\n"
            f"  允许的主机：{_render(allowlist)}\n"
            f"  清单硬编码在 ekbs/egress.py（放配置里等于自证，故不放）。"
            f"确需新增主机请走代码变更 + review。"
        )
    return host


def check_url(url: str, *, field: str) -> str:
    """校验单个**出网** URL（模型 provider 的 base_url），不合法抛 :class:`ConfigError`。

    ``url`` 为空字符串时直接跳过（空 = 没配，由 provider 自己回落到默认域名，
    而默认域名一定在白名单里）。
    """
    return _parse_and_guard(
        url,
        field=field,
        allowlist=ALLOWED_HOSTS,
        schemes=_ALLOWED_SCHEMES,
        allow_loopback=True,
    )


def check_media_url(url: str, *, field: str) -> str:
    """校验**媒体下载/上传** URL（钉钉返回的 ``downloadUrl``、钉钉 OSS 上传地址）。

    与 :func:`check_url` 的差别只有两条，都是钉钉实测逼出来的：

    * 允许 ``http``：钉钉 OSS 返回的就是 http 明文（见 ``download_message_file`` 注释）；
    * 域名表换成 :data:`MEDIA_ALLOWED_HOSTS`（OSS 的 bucket 子域不固定）。

    **其余规则完全一致** —— 尤其是 userinfo 与 IP 字面量照样拒。
    这条路径以前是裸的：``url.startswith("https://") or url.startswith("http://")``
    只判断"像不像个 URL"，不看 host，等于把请求发往任意主机的口子留着。
    """
    return _parse_and_guard(
        url,
        field=field,
        allowlist=MEDIA_ALLOWED_HOSTS,
        schemes=_MEDIA_SCHEMES,
        allow_loopback=False,
    )



def iter_egress_targets(settings: Any) -> Iterator[tuple[str, str]]:
    """遍历**配置里所有可能决定出网去向**的字段。

    新增 provider / 新增可覆盖的 base_url 时必须同步这里 —— 漏一个就是一个后门。
    """
    models = getattr(settings, "models", None)
    retrieval = getattr(settings, "retrieval", None)
    if models is not None:
        yield "models.embed.base_url", getattr(models.embed, "base_url", "")
        yield "models.llm.base_url", getattr(models.llm, "base_url", "")
        fallback = getattr(models.llm, "fallback", None)
        if fallback is not None:
            yield "models.llm.fallback.base_url", getattr(fallback, "base_url", "")
        yield "models.vision.base_url", getattr(models.vision, "base_url", "")
        yield "models.multimodal_embed.base_url", getattr(
            models.multimodal_embed, "base_url", ""
        )
    if retrieval is not None:
        rerank = getattr(retrieval, "rerank", None)
        if rerank is not None:
            yield "retrieval.rerank.base_url", getattr(rerank, "base_url", "")
        #: ``registry.build_query_rewrite_llm`` 允许改写模型覆盖 base_url。
        rewrite = getattr(retrieval, "query_rewrite", None)
        if rewrite is not None:
            yield "retrieval.query_rewrite.base_url", str(
                getattr(rewrite, "base_url", "") or ""
            )

    verify = getattr(settings, "answer_verify", None)
    if verify is not None:
        yield "answer_verify.base_url", getattr(verify, "base_url", "")

    dingtalk = getattr(settings, "dingtalk", None)
    if isinstance(dingtalk, dict):
        openapi = dingtalk.get("openapi") or {}
        if isinstance(openapi, dict):
            yield "dingtalk.openapi.base_url", str(openapi.get("base_url") or "")
            yield "dingtalk.openapi.legacy_base_url", str(
                openapi.get("legacy_base_url") or ""
            )


def validate_egress(settings: Any) -> tuple[str, ...]:
    """校验配置里全部出网目标；任一不合法即抛 :class:`ConfigError`（拒绝启动）。

    返回已校验通过的主机集合（去重、排序），便于启动日志记录"这次允许了哪些出口"。
    """
    hosts: set[str] = set()
    for field, url in iter_egress_targets(settings):
        host = check_url(url, field=field)
        if host:
            hosts.add(host)
    return tuple(sorted(hosts))

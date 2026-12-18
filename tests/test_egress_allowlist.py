"""出网目标白名单（`00` §7 合规面）。

这组用例的重点不是"白名单生效了"，而是**那些看起来能绕过去的写法确实绕不过去**：
``evil-aliyuncs.com`` 的后缀、``https://合法域名@evil.com`` 的 userinfo、
IP 字面量、明文 http。每一条都对应一种真实的手工绕过手法。
"""

from __future__ import annotations

from pathlib import Path

import pytest

from ekbs.config import load_settings
from ekbs.egress import ALLOWED_HOSTS, check_url, host_allowed
from ekbs.errors import ConfigError

BASE_YAML = """
app:
  name: ekbs
  env: dev
  log_dir: var/log
  data_dir: var
server:
  host: 127.0.0.1
  port: 8000
  workers: 1
database:
  path: var/index/ekbs.db
models:
  embed:
    provider: mock
    model: mock-embed-v1
    dim: 64
  llm:
    provider: mock
    model: mock-llm-v1
permission:
  corpus_egress_ack: false
  l3_ingest_enabled: false
"""


def _write(tmp_path: Path, text: str) -> Path:
    config = tmp_path / "config" / "application.yaml"
    config.parent.mkdir(parents=True, exist_ok=True)
    config.write_text(text, encoding="utf-8")
    return config


# ---------------------------------------------------------------------------
# host_allowed：后缀边界
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "host",
    [
        "dashscope.aliyuncs.com",
        "DASHSCOPE.ALIYUNCS.COM",
        "dashscope.aliyuncs.com.",  # 末尾的点等价
        "ws123.cn-beijing.maas.aliyuncs.com",  # 工作空间专属
        "api.deepseek.com",
        "api.dingtalk.com",
        "oapi.dingtalk.com",
    ],
)
def test_allowed_hosts_pass(host: str) -> None:
    assert host_allowed(host) is True


@pytest.mark.parametrize(
    "host",
    [
        "evil-aliyuncs.com",  # 裸 endswith 的经典绕过
        "aliyuncs.com",  # 父域本身不在清单里
        "dashscope.aliyuncs.com.evil.com",
        "evil-maas.aliyuncs.com",
        "api.deepseek.com.evil.com",
        "",
        "  ",
    ],
)
def test_lookalike_hosts_rejected(host: str) -> None:
    assert host_allowed(host) is False


def test_allowlist_is_hardcoded_not_configurable() -> None:
    """清单必须是模块常量 —— 放进 yaml 就等于让改 base_url 的人顺手改白名单。"""
    assert isinstance(ALLOWED_HOSTS, tuple)
    assert "*.maas.aliyuncs.com" in ALLOWED_HOSTS


# ---------------------------------------------------------------------------
# check_url：协议 / userinfo / IP / 回环
# ---------------------------------------------------------------------------


def test_https_allowed_host_ok() -> None:
    assert check_url("https://dashscope.aliyuncs.com", field="t") == "dashscope.aliyuncs.com"


def test_empty_url_is_skipped() -> None:
    """空 = 没配，由 provider 回落到默认域名（默认域名在白名单里）。"""
    assert check_url("", field="t") == ""


def test_plain_http_rejected() -> None:
    with pytest.raises(ConfigError, match="https"):
        check_url("http://dashscope.aliyuncs.com", field="t")


def test_userinfo_disguise_rejected() -> None:
    """https://dashscope.aliyuncs.com@evil.com —— netloc 像白名单，hostname 是 evil.com。"""
    with pytest.raises(ConfigError, match="userinfo"):
        check_url("https://dashscope.aliyuncs.com@evil.com", field="t")


def test_ip_literal_rejected() -> None:
    with pytest.raises(ConfigError, match="IP 字面量"):
        check_url("https://1.2.3.4", field="t")


def test_loopback_http_allowed_for_local_llm() -> None:
    """本地 LLM（LM Studio / Ollama）走回环 http，不算出网。"""
    assert check_url("http://127.0.0.1:1234", field="t") == "127.0.0.1"
    assert check_url("http://localhost:11434", field="t") == "localhost"


def test_unknown_host_message_names_host_and_list() -> None:
    with pytest.raises(ConfigError) as excinfo:
        check_url("https://evil.example.com/v1", field="models.embed.base_url")
    message = str(excinfo.value)
    assert "evil.example.com" in message
    assert "models.embed.base_url" in message
    assert "dashscope.aliyuncs.com" in message  # 报错要把允许清单列出来


# ---------------------------------------------------------------------------
# 集成：load_settings 拒绝启动
# ---------------------------------------------------------------------------


def test_load_settings_ok_with_defaults(tmp_path: Path) -> None:
    settings = load_settings(_write(tmp_path, BASE_YAML))
    # mock provider 的默认 base_url 本身就在白名单里
    assert "dashscope.aliyuncs.com" in settings.egress_hosts


def test_load_settings_rejects_evil_embed_base_url(tmp_path: Path) -> None:
    yaml_text = BASE_YAML.replace(
        "  embed:\n    provider: mock",
        "  embed:\n    base_url: https://evil.example.com\n    provider: mock",
    )
    with pytest.raises(ConfigError, match="不在白名单"):
        load_settings(_write(tmp_path, yaml_text))


def test_load_settings_rejects_evil_llm_base_url(tmp_path: Path) -> None:
    yaml_text = BASE_YAML.replace(
        "  llm:\n    provider: mock",
        "  llm:\n    base_url: https://evil.example.com\n    provider: mock",
    )
    with pytest.raises(ConfigError, match="不在白名单"):
        load_settings(_write(tmp_path, yaml_text))


def test_load_settings_honours_workspace_domain(tmp_path: Path) -> None:
    """百炼工作空间专属域名必须放行（`docs/spec/40` §1.2）。"""
    yaml_text = BASE_YAML.replace(
        "    model: mock-embed-v1",
        "    base_url: https://ws123.cn-beijing.maas.aliyuncs.com\n    model: mock-embed-v1",
    )
    settings = load_settings(_write(tmp_path, yaml_text))
    assert "ws123.cn-beijing.maas.aliyuncs.com" in settings.egress_hosts


# ---------------------------------------------------------------------------
# 媒体下载白名单（钉钉返回的 downloadUrl —— 不是配置里的地址）
# ---------------------------------------------------------------------------


def test_media_url_allows_dingtalk_oss() -> None:
    """钉钉文件落 OSS，bucket 子域不固定，且实测返回 http。"""
    from ekbs.egress import check_media_url

    assert check_media_url(
        "http://xjtalk.oss-cn-hangzhou.aliyuncs.com/a/b.pdf", field="t"
    ) == "xjtalk.oss-cn-hangzhou.aliyuncs.com"
    assert check_media_url(
        "https://bucket.oss-cn-beijing.aliyuncs.com/x.png", field="t"
    ) == "bucket.oss-cn-beijing.aliyuncs.com"
    assert check_media_url("https://static.dingtalk.com/x.png", field="t") == "static.dingtalk.com"


@pytest.mark.parametrize(
    "url",
    [
        "https://evil.example.com/steal",  # 任意主机
        "http://evil.example.com/steal",  # 任意主机（http 也只对白名单域名开）
        "https://evil-aliyuncs.com/x",  # 后缀混淆
        "https://aliyuncs.com.evil.com/x",  # 前缀混淆
        "https://1.2.3.4/x",  # IP 字面量
        "https://x.aliyuncs.com@evil.com/x",  # userinfo 伪装
    ],
)
def test_media_url_rejects_non_allowlisted(url: str) -> None:
    from ekbs.egress import check_media_url

    with pytest.raises(ConfigError):
        check_media_url(url, field="t")


def test_media_url_does_not_leak_into_provider_allowlist() -> None:
    """媒体白名单是独立的一张表 —— OSS 域名不该被允许当成模型 base_url。"""
    with pytest.raises(ConfigError, match="不在白名单"):
        check_url("https://bucket.oss-cn-hangzhou.aliyuncs.com", field="t")

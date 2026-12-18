#!/usr/bin/env python
"""多模型流式首字延迟（TTFT）与输出 token 速度对比。

用法::

    set -a; source ~/.ekbs/secrets.env; set +a
    .venv/bin/python scripts/bench_llm_latency.py
    .venv/bin/python scripts/bench_llm_latency.py --models qwen-flash,qwen-plus,deepseek-flash
"""

from __future__ import annotations

import argparse
import json
import os
import sys
import time
from dataclasses import dataclass

import httpx

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from ekbs.ingest.chunker import count_tokens
from scripts.bench_qwen_plus_attention import rag_messages

DASH_URL = "https://dashscope.aliyuncs.com/compatible-mode/v1/chat/completions"
DS_URL = "https://api.deepseek.com/v1/chat/completions"


@dataclass(frozen=True)
class ModelSpec:
    name: str
    url: str
    key_env: str
    extra_body: dict | None = None


SPECS: dict[str, ModelSpec] = {
    "qwen-flash": ModelSpec("qwen-flash", DASH_URL, "DASHSCOPE_API_KEY"),
    "qwen-plus": ModelSpec("qwen-plus", DASH_URL, "DASHSCOPE_API_KEY"),
    "deepseek-flash": ModelSpec(
        "deepseek-flash",
        DS_URL,
        "DEEPSEEK_API_KEY",
        extra_body={"reasoning_effort": "none"},
    ),
}

SCENARIOS: tuple[tuple[str, int], ...] = (
    ("ping", 16),
    ("rag_4k", 256),
    ("rag_8k", 256),
)


def _messages(scenario: str) -> list[dict]:
    if scenario == "ping":
        return [{"role": "user", "content": "只回复：好"}]
    if scenario == "rag_4k":
        return rag_messages(4000)
    if scenario == "rag_8k":
        return rag_messages(8000)
    raise ValueError(scenario)


def stream_bench(
    spec: ModelSpec,
    messages: list[dict],
    *,
    max_tokens: int,
    client: httpx.Client,
) -> dict:
    key = os.environ.get(spec.key_env, "")
    if not key:
        return {"ok": False, "error": f"missing {spec.key_env}"}

    headers = {"Authorization": f"Bearer {key}", "Content-Type": "application/json"}
    body: dict = {
        "model": spec.name,
        "messages": messages,
        "max_tokens": max_tokens,
        "temperature": 0.1,
        "stream": True,
        "stream_options": {"include_usage": True},
    }
    if spec.extra_body:
        body.update(spec.extra_body)

    t0 = time.perf_counter()
    ttft_ms: float | None = None
    chunks: list[str] = []
    usage: dict = {}

    with client.stream("POST", spec.url, headers=headers, json=body) as resp:
        if resp.status_code != 200:
            return {
                "ok": False,
                "latency_ms": round((time.perf_counter() - t0) * 1000, 1),
                "error": resp.read().decode()[:320],
            }
        for line in resp.iter_lines():
            if not line or not line.startswith("data: "):
                continue
            payload = line[6:].strip()
            if payload == "[DONE]":
                break
            try:
                obj = json.loads(payload)
            except json.JSONDecodeError:
                continue
            if obj.get("usage"):
                usage = obj["usage"]
            delta = ((obj.get("choices") or [{}])[0].get("delta") or {}).get("content")
            if delta:
                if ttft_ms is None:
                    ttft_ms = (time.perf_counter() - t0) * 1000
                chunks.append(delta)

    total_ms = (time.perf_counter() - t0) * 1000
    answer = "".join(chunks)
    ct = int(usage.get("completion_tokens") or 0) or count_tokens(answer)
    pt = int(usage.get("prompt_tokens") or 0) or sum(
        count_tokens(str(m.get("content") or "")) for m in messages
    )
    gen_ms = max(total_ms - (ttft_ms or 0), 1.0)
    return {
        "ok": True,
        "ttft_ms": round(ttft_ms or total_ms, 1),
        "total_ms": round(total_ms, 1),
        "prompt_tokens": pt,
        "completion_tokens": ct,
        "tok_per_s": round(ct / (total_ms / 1000), 1) if total_ms > 0 else 0.0,
        "tok_per_s_after_ttft": round(ct / (gen_ms / 1000), 1) if ct else 0.0,
    }


def run(models: list[str], *, pause_s: float) -> list[dict]:
    timeout = httpx.Timeout(180.0, connect=30.0)
    out: list[dict] = []
    with httpx.Client(timeout=timeout) as client:
        for name in models:
            spec = SPECS.get(name)
            if not spec:
                out.append({"model": name, "error": "unknown model"})
                continue
            block: dict = {"model": name, "runs": []}
            for scenario, max_tok in SCENARIOS:
                row = stream_bench(spec, _messages(scenario), max_tokens=max_tok, client=client)
                row["scenario"] = scenario
                block["runs"].append(row)
                time.sleep(pause_s)
            out.append(block)
    return out


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="LLM TTFT + token speed benchmark")
    parser.add_argument(
        "--models",
        default="qwen-flash,qwen-plus,deepseek-flash",
        help="comma-separated model keys",
    )
    parser.add_argument("--json", action="store_true")
    parser.add_argument("--pause", type=float, default=0.35)
    parser.add_argument(
        "--out",
        default="",
        help="optional path to write JSON report",
    )
    args = parser.parse_args(argv)
    models = [m.strip() for m in args.models.split(",") if m.strip()]
    report = run(models, pause_s=args.pause)
    if args.out:
        os.makedirs(os.path.dirname(args.out) or ".", exist_ok=True)
        with open(args.out, "w", encoding="utf-8") as f:
            json.dump(report, f, ensure_ascii=False, indent=2)
    if args.json:
        print(json.dumps(report, ensure_ascii=False, indent=2))
        return 0

    print(f"{'model':<16} {'scenario':<8} {'TTFT':>8} {'total':>8} {'out tok':>8} {'tok/s':>8}")
    for block in report:
        m = block.get("model", "?")
        for r in block.get("runs") or []:
            if not r.get("ok"):
                print(f"{m:<16} {r.get('scenario','?'):<8} ERROR {r.get('error','')[:48]}")
                continue
            print(
                f"{m:<16} {r['scenario']:<8} {r['ttft_ms']:>6.0f}ms {r['total_ms']:>6.0f}ms "
                f"{r['completion_tokens']:>8} {r['tok_per_s']:>8.1f}"
            )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

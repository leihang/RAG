#!/usr/bin/env python
"""LLM：RAG 式延迟 + 大海捞针（注意力位置）简易基准。

用法::

    set -a; source ~/.ekbs/secrets.env; set +a
    .venv/bin/python scripts/bench_qwen_plus_attention.py
    .venv/bin/python scripts/bench_qwen_plus_attention.py --model qwen-flash
    .venv/bin/python scripts/bench_qwen_plus_attention.py --json
"""

from __future__ import annotations

import argparse
import json
import os
import sys
import time

import httpx

# 项目根在 path 里运行
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from ekbs.ingest.chunker import count_tokens

MODEL = "qwen-flash"  # 默认跟生产 LLM；可用 --model 覆盖
URL = "https://dashscope.aliyuncs.com/compatible-mode/v1/chat/completions"
NEEDLE = "注册码 EKBS-4829-NOV22"
FILLER_UNIT = (
    "本段为无关填充语料，用于模拟企业知识库检索命中的长上下文。"
    "内容涵盖考勤、报销、年假与办公设备领用等常规制度条文摘要，不包含任何注册码信息。"
)


def _key() -> str:
    key = os.environ.get("DASHSCOPE_API_KEY", "")
    if not key:
        print("缺少 DASHSCOPE_API_KEY", file=sys.stderr)
        raise SystemExit(2)
    return key


def make_filler(target_tokens: int) -> str:
    parts: list[str] = []
    total = 0
    i = 0
    while total < target_tokens:
        part = f"[块{i}] {FILLER_UNIT}"
        parts.append(part)
        total += count_tokens(part)
        i += 1
    text = "\n".join(parts)
    while count_tokens(text) > target_tokens and len(parts) > 1:
        parts.pop()
        text = "\n".join(parts)
    return text


def build_haystack(total_tokens: int, position: str) -> str:
    needle_block = f"\n【关键信息】{NEEDLE}\n"
    needle_t = count_tokens(needle_block)
    filler_t = max(256, total_tokens - needle_t)
    filler = make_filler(filler_t)
    if position == "start":
        return needle_block + "\n" + filler
    if position == "end":
        return filler + "\n" + needle_block
    lines = filler.split("\n")
    mid = len(lines) // 2
    return "\n".join(lines[:mid]) + needle_block + "\n".join(lines[mid:])


def chat_stream(
    client: httpx.Client,
    messages: list[dict],
    *,
    max_tokens: int,
    model: str = MODEL,
) -> dict:
    headers = {"Authorization": f"Bearer {_key()}", "Content-Type": "application/json"}
    body = {
        "model": model,
        "messages": messages,
        "max_tokens": max_tokens,
        "temperature": 0.1,
        "stream": True,
    }
    t0 = time.perf_counter()
    ttft_ms: float | None = None
    chunks: list[str] = []
    with client.stream("POST", URL, headers=headers, json=body) as resp:
        if resp.status_code != 200:
            return {
                "ok": False,
                "latency_ms": (time.perf_counter() - t0) * 1000,
                "error": resp.read().decode()[:240],
            }
        for line in resp.iter_lines():
            if not line or not line.startswith("data: "):
                continue
            payload = line[6:]
            if payload.strip() == "[DONE]":
                break
            try:
                obj = json.loads(payload)
            except json.JSONDecodeError:
                continue
            delta = ((obj.get("choices") or [{}])[0].get("delta") or {}).get("content")
            if delta:
                if ttft_ms is None:
                    ttft_ms = (time.perf_counter() - t0) * 1000
                chunks.append(delta)
    answer = "".join(chunks).strip()
    total_ms = (time.perf_counter() - t0) * 1000
    pt = sum(count_tokens(str(m.get("content") or "")) for m in messages)
    ct = count_tokens(answer)
    tps = ct / (total_ms / 1000) if total_ms > 0 else 0.0
    return {
        "ok": True,
        "latency_ms": total_ms,
        "ttft_ms": ttft_ms,
        "prompt_tokens_est": pt,
        "completion_tokens_est": ct,
        "tok_per_s": round(tps, 1),
        "answer": answer,
    }


def chat_once(
    client: httpx.Client,
    messages: list[dict],
    *,
    max_tokens: int,
    model: str = MODEL,
) -> dict:
    headers = {"Authorization": f"Bearer {_key()}", "Content-Type": "application/json"}
    body = {
        "model": model,
        "messages": messages,
        "max_tokens": max_tokens,
        "temperature": 0.1,
        "stream": False,
    }
    t0 = time.perf_counter()
    resp = client.post(URL, headers=headers, json=body)
    ms = (time.perf_counter() - t0) * 1000
    if resp.status_code != 200:
        return {"ok": False, "latency_ms": ms, "error": resp.text[:240]}
    data = resp.json()
    answer = (
        ((data.get("choices") or [{}])[0].get("message") or {}).get("content") or ""
    ).strip()
    usage = data.get("usage") or {}
    return {
        "ok": True,
        "latency_ms": ms,
        "prompt_tokens": int(usage.get("prompt_tokens") or 0),
        "completion_tokens": int(usage.get("completion_tokens") or 0),
        "answer": answer,
    }


def rag_messages(context_tokens: int) -> list[dict]:
    ctx = "资料：满3年司龄年假10天。\n" + make_filler(max(512, context_tokens - 200))
    return [
        {"role": "system", "content": "你是企业知识库助手。只依据【资料】作答，简洁准确。"},
        {
            "role": "user",
            "content": f"【资料】\n{ctx}\n\n【问题】\n员工满3年可享受多少年假？只答数字。",
        },
    ]


def run_benchmark(*, pause_s: float = 0.25, model: str = MODEL) -> dict:
    out: dict = {"model": model, "rag_latency": [], "needle": [], "summary": {}}
    timeout = httpx.Timeout(180.0, connect=30.0)
    with httpx.Client(timeout=timeout) as client:
        ping = chat_stream(
            client, [{"role": "user", "content": "只回复：好"}], max_tokens=8, model=model
        )
        out["ping"] = ping

        for target in (1500, 4000, 8000, 16000, 32000):
            row = chat_stream(
                client, rag_messages(target), max_tokens=64, model=model
            )
            row["context_target_tokens"] = target
            out["rag_latency"].append(row)
            time.sleep(pause_s)

        sizes = (2000, 4000, 8000, 16000, 32000)
        positions = ("start", "mid", "end")
        matrix: dict[tuple[int, str], dict] = {}
        for sz in sizes:
            for pos in positions:
                hay = build_haystack(sz, pos)
                msgs = [
                    {
                        "role": "system",
                        "content": "从用户给出的长文中找出注册码，只输出注册码本体。",
                    },
                    {"role": "user", "content": hay + "\n\n问题：上文注册码是什么？"},
                ]
                row = chat_once(client, msgs, max_tokens=48, model=model)
                row["size_target"] = sz
                row["position"] = pos
                row["hit"] = "EKBS-4829" in row.get("answer", "").replace(" ", "")
                matrix[(sz, pos)] = row
                out["needle"].append(row)
                time.sleep(pause_s)

        ok_by_sz = {s: sum(1 for p in positions if matrix[(s, p)].get("hit")) for s in sizes}
        full_sizes = [s for s in sizes if ok_by_sz[s] == 3]
        lat_4k = next(r for r in out["rag_latency"] if r.get("context_target_tokens") == 4000)
        lat_8k = next(r for r in out["rag_latency"] if r.get("context_target_tokens") == 8000)
        pos_ok = {p: sum(1 for s in sizes if matrix[(s, p)].get("hit")) for p in positions}
        out["summary"] = {
            "needle_full_hit_sizes": full_sizes,
            "needle_partial_sizes": [s for s in sizes if 0 < ok_by_sz[s] < 3],
            "needle_fail_sizes": [s for s in sizes if ok_by_sz[s] == 0],
            "position_hits": pos_ok,
            "rag_4k_ttft_ms": lat_4k.get("ttft_ms"),
            "rag_4k_total_ms": lat_4k.get("latency_ms"),
            "rag_8k_ttft_ms": lat_8k.get("ttft_ms"),
            "rag_8k_total_ms": lat_8k.get("latency_ms"),
            "recommended_rag_ctx_tokens": _recommend_ctx(full_sizes, out["rag_latency"]),
        }
    return out


def _recommend_ctx(full_sizes: list[int], rag_rows: list[dict]) -> dict:
    """在 needle 全中的规模里，取延迟 P50 仍然可接受的最高点。"""
    if not full_sizes:
        return {"note": "needle 未全中任何规模，建议 ctx≤min(测试规模) 并把命中段靠前"}
    candidates = sorted(full_sizes)
    # 优先 ≤32K 且 ttft<8s
    good = []
    by_target = {r["context_target_tokens"]: r for r in rag_rows}
    for s in candidates:
        r = by_target.get(s) or by_target.get(min(by_target.keys(), key=lambda k: abs(k - s)))
        if not r or not r.get("ok"):
            continue
        ttft = float(r.get("ttft_ms") or 0)
        total = float(r.get("latency_ms") or 0)
        if ttft <= 8000 and total <= 25000:
            good.append(s)
    pick = max(good) if good else max(candidates)
    return {
        "max_ctx_with_full_needle": max(candidates),
        "sweet_spot_ctx": pick,
        "heuristic": "needle 全中前提下 TTFT≤8s、总耗时≤25s 的最大 ctx；RAG 仍建议关键块靠前",
    }


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="LLM RAG 延迟与注意力位置基准")
    parser.add_argument("--json", action="store_true")
    parser.add_argument("--pause", type=float, default=0.25)
    parser.add_argument("--model", default=MODEL, help="默认 qwen-flash（生产 LLM）")
    args = parser.parse_args(argv)
    report = run_benchmark(pause_s=args.pause, model=args.model)
    if args.json:
        print(json.dumps(report, ensure_ascii=False, indent=2))
        return 0
    s = report["summary"]
    print(f"model={args.model}")
    print(f"ping ttft={report['ping'].get('ttft_ms')}ms total={report['ping'].get('latency_ms')}ms")
    print("\n[RAG 延迟]")
    for row in report["rag_latency"]:
        print(
            f"  ctx~{row['context_target_tokens']:>5} "
            f"ttft={row.get('ttft_ms', 0):>6.0f}ms total={row.get('latency_ms', 0):>6.0f}ms "
            f"out_tok/s={row.get('tok_per_s', 0)}"
        )
    print("\n[大海捞针]")
    for row in report["needle"]:
        mark = "OK" if row.get("hit") else "MISS"
        print(
            f"  sz~{row['size_target']:>5} {row['position']:>5} {mark} "
            f"{row.get('latency_ms', 0):>6.0f}ms {row.get('answer', '')[:36]!r}"
        )
    print("\n[建议]", json.dumps(s, ensure_ascii=False, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

#!/usr/bin/env bash
# 推 GitHub 前本地门禁（与 .github/workflows/ci.yml 同口径：ci.sh --no-coverage）
set -euo pipefail

ROOT="$(cd "$(dirname "$0")/.." && pwd)"
cd "$ROOT"

fail() {
  echo "FAIL: $*" >&2
  exit 1
}

echo "== 1. 工作区 =="
if git status --porcelain | grep -q '^?? \.cursor/'; then
  echo "WARN: .cursor/ 未跟踪；已在 .gitignore 忽略，勿 git add -f"
fi
if git status --porcelain | grep -qE '^[AMD].*\.(db|faiss|env|pem)|secrets\.env'; then
  fail "疑似密钥或本地数据在暂存区，请先 git reset"
fi
git status -sb

echo
echo "== 2. 远端 =="
git remote -v || fail "无 git remote"

echo
echo "== 3. 密钥粗扫（仅告警，不拦 push）==="
if command -v rg >/dev/null 2>&1; then
  if rg -n 'sk-[a-zA-Z0-9]{20,}' ekbs tests config deploy --glob '!*.example' 2>/dev/null | grep -v 'sk-test' | head -5; then
    fail "发现疑似真实 API key，请人工确认后再推"
  fi
else
  echo "SKIP: 未安装 rg"
fi

echo
echo "== 4. CI 门禁 =="
bash "$ROOT/scripts/ci.sh" --no-coverage

echo
echo "READY: 本地 CI 通过。推送示例："
echo "  git push -u origin HEAD    # 当前分支"
echo "  # 合 main 后：git push origin main  → 会触发 GitHub Actions（.github/workflows/ci.yml）"
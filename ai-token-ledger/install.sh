#!/usr/bin/env bash
set -euo pipefail

REPO_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
SRC_SKILL="${REPO_DIR}/skill/SKILL.md"
LEDGER_PY="${REPO_DIR}/token_ledger.py"
BIN_DIR="${HOME}/.local/bin"

if [[ ! -f "${SRC_SKILL}" ]]; then
  echo "错误: 未找到技能源文件 ${SRC_SKILL}" >&2
  exit 1
fi

mkdir -p "${BIN_DIR}"
cat > "${BIN_DIR}/token-ledger" <<EOF
#!/usr/bin/env bash
exec python3 "${LEDGER_PY}" "\$@"
EOF
chmod +x "${BIN_DIR}/token-ledger"
echo "已安装命令包装器: ${BIN_DIR}/token-ledger"

CANONICAL_DIR="${HOME}/.agents/skills/ai-token-ledger"
mkdir -p "${CANONICAL_DIR}"
cp "${SRC_SKILL}" "${CANONICAL_DIR}/SKILL.md"
echo "已安装技能至: ${CANONICAL_DIR}/SKILL.md"

CLAUDE_DIR="${HOME}/.claude/skills/ai-token-ledger"
if [[ ! -L "${CLAUDE_DIR}" ]]; then
  mkdir -p "${CLAUDE_DIR}"
  cp "${SRC_SKILL}" "${CLAUDE_DIR}/SKILL.md"
fi

echo "安装完成。现在可在各 AI 客户端中直接通过 token-ledger 查询算力账单。"

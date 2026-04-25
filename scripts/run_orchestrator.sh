#!/usr/bin/env bash
# Launch the Mac orchestrator. Requires uv installed.
#
# First run: copy config.example.yaml -> config.yaml and edit, then re-run.

set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
PROJECT_ROOT="$(cd "${SCRIPT_DIR}/.." && pwd)"
ORCHESTRATOR_DIR="${PROJECT_ROOT}/orchestrator"

cd "${ORCHESTRATOR_DIR}"

if [[ ! -f config.yaml ]]; then
  echo "config.yaml not found. Copying from example..."
  cp config.example.yaml config.yaml
  echo "Edit ${ORCHESTRATOR_DIR}/config.yaml (auth_token, target_groups, my_names) then re-run."
  exit 1
fi

if ! command -v uv >/dev/null 2>&1; then
  echo "uv not found. Install with: brew install uv" >&2
  exit 1
fi

# Source secrets (.env is gitignored). If absent, the orchestrator still
# starts — Anthropic summarization just degrades to "no summary" mode.
if [[ -f .env ]]; then
  set -a
  # shellcheck disable=SC1091
  source .env
  set +a
fi

# First-time deps: this pulls easyocr + torch (~1.5GB). Subsequent runs are fast.
uv sync

echo "Starting wxbot orchestrator on $(hostname -I 2>/dev/null || ipconfig getifaddr en0 || echo localhost):9876 ..."
exec uv run python -m wxbot --config config.yaml "$@"

#!/usr/bin/env bash
# scripts/smoke_test.sh — environment sanity check for wechat-link-bot orchestrator.
#
# Usage:
#   scripts/smoke_test.sh                # offline checks only (default)
#   scripts/smoke_test.sh --with-network # also poke YouTube oembed (one HTTP call)
#
# Exit code: 0 = all checks passed, non-zero = at least one check failed.
#
# Checks:
#   1. CLI surface: `python -m wxbot --help` exposes refresh / refresh-all-pending / reply
#   2. CLI surface: `python -m wxbot --version`
#   3. Public API imports resolve (fetchers, reply, obsidian_writer, decision, dedup)
#   4. Full pytest suite passes (46 tests as of 2026-04-26)
#   5. (optional, --with-network) YouTube oembed reachable — fetcher network path is alive

set -u  # but NOT -e: we want to run all checks and report aggregate result

WITH_NETWORK=0
for arg in "$@"; do
    case "$arg" in
        --with-network) WITH_NETWORK=1 ;;
        -h|--help)
            sed -n '2,15p' "$0"
            exit 0
            ;;
        *)
            echo "unknown arg: $arg" >&2
            exit 2
            ;;
    esac
done

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
REPO_ROOT="$(cd "$SCRIPT_DIR/.." && pwd)"
ORCH_DIR="$REPO_ROOT/orchestrator"
PY="$ORCH_DIR/.venv/bin/python"

if [[ ! -x "$PY" ]]; then
    echo "FAIL: venv python not found at $PY"
    echo "      run: cd $ORCH_DIR && uv sync"
    exit 1
fi

cd "$ORCH_DIR"
export PYTHONPATH="src"

FAILS=0
pass() { printf "  [PASS] %s\n" "$1"; }
fail() { printf "  [FAIL] %s\n" "$1"; FAILS=$((FAILS + 1)); }

echo "==> 1. wxbot --help exposes expected subcommands"
HELP_OUT="$("$PY" -m wxbot --help 2>&1)"
HELP_RC=$?
if [[ $HELP_RC -ne 0 ]]; then
    fail "wxbot --help exited $HELP_RC"
    echo "$HELP_OUT"
else
    missing=()
    for cmd in refresh refresh-all-pending reply; do
        if ! grep -qE "^[[:space:]]+${cmd}[[:space:]]" <<<"$HELP_OUT"; then
            missing+=("$cmd")
        fi
    done
    if (( ${#missing[@]} == 0 )); then
        pass "refresh / refresh-all-pending / reply present"
    else
        fail "missing subcommands: ${missing[*]}"
        echo "$HELP_OUT"
    fi
fi

echo "==> 2. wxbot --version"
VER_OUT="$("$PY" -m wxbot --version 2>&1)"
VER_RC=$?
if [[ $VER_RC -eq 0 ]]; then
    pass "$VER_OUT"
else
    fail "wxbot --version exited $VER_RC: $VER_OUT"
fi

echo "==> 3. import smoke (public API surface)"
IMPORT_OUT="$("$PY" -c "
from wxbot.fetchers import fetch_for_url
from wxbot.reply import send_to_current_chat
from wxbot.obsidian_writer import refresh_article
from wxbot.decision import DecisionEngine
from wxbot.dedup import recently_captured
print('all imports OK')
" 2>&1)"
IMPORT_RC=$?
if [[ $IMPORT_RC -eq 0 && "$IMPORT_OUT" == "all imports OK" ]]; then
    pass "$IMPORT_OUT"
else
    fail "import smoke failed (rc=$IMPORT_RC): $IMPORT_OUT"
fi

echo "==> 4. pytest"
PYTEST_OUT="$("$PY" -m pytest -q 2>&1)"
PYTEST_RC=$?
if [[ $PYTEST_RC -eq 0 ]]; then
    SUMMARY="$(grep -E 'passed' <<<"$PYTEST_OUT" | tail -1)"
    pass "${SUMMARY:-pytest passed}"
else
    fail "pytest exited $PYTEST_RC"
    echo "$PYTEST_OUT" | tail -30
fi

if (( WITH_NETWORK == 1 )); then
    echo "==> 5. YouTube oembed reachable (network probe)"
    OEMBED_URL='https://www.youtube.com/oembed?url=https://www.youtube.com/watch?v=jNQXAC9IVRw&format=json'
    NET_OUT="$("$PY" -c "
import json, urllib.request
req = urllib.request.Request(
    '$OEMBED_URL',
    headers={'User-Agent': 'wxbot-smoke-test/0.1'},
)
with urllib.request.urlopen(req, timeout=10) as r:
    data = json.loads(r.read())
title = data.get('title', '')
assert 'zoo' in title.lower(), f'unexpected title: {title!r}'
print(f'oembed OK: {title}')
" 2>&1)"
    NET_RC=$?
    if [[ $NET_RC -eq 0 ]]; then
        pass "$NET_OUT"
    else
        fail "youtube oembed probe failed (rc=$NET_RC): $NET_OUT"
    fi
else
    echo "==> 5. (skipped) network probe — pass --with-network to enable"
fi

echo
if (( FAILS == 0 )); then
    echo "smoke_test: ALL CHECKS PASSED"
    exit 0
else
    echo "smoke_test: $FAILS CHECK(S) FAILED"
    exit 1
fi

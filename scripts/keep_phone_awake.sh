#!/usr/bin/env bash
# Keep the phone's screen awake via scrcpy, no window, no audio, no recording.
#
# Why: Android 13's BAL kills WeChat's ChattingMainUI when the screen is off,
# so wxbot's auto-reply silently lands on NotificationShade and is dropped.
# scrcpy's --stay-awake holds a wake-lock for as long as scrcpy is running,
# which lets wxbot fire ChattingMainUI from the background and have its
# taps + ADBKeyBoard injection actually reach the chat UI.
#
# Limits this does NOT solve:
#   - PIN/fingerprint lock screen (scrcpy can't unlock; user does that once)
#   - Folded Z Flip5 with main display physically off (open the phone first)
#   - Anything that needs WeChat to be foregrounded — wxbot's open_chat does
#     that part once the screen + lock state are right.
#
# Usage:
#   ./scripts/keep_phone_awake.sh           # default device
#   ./scripts/keep_phone_awake.sh <serial>  # multi-device case
#
# Stop with Ctrl-C, or kill the scrcpy PID. wxbot's auto-reply queue will
# accumulate any captures you missed and flush them next time scrcpy runs.

set -euo pipefail

SERIAL="${1:-R5CW61VYJHV}"

if ! command -v scrcpy >/dev/null 2>&1; then
  echo "error: scrcpy not found in PATH (brew install scrcpy)" >&2
  exit 1
fi

# Wake the screen now so we don't depend on scrcpy's own wake behaviour
# (3.3.4's --stay-awake holds a wake-lock but won't wake an off display).
adb -s "${SERIAL}" shell input keyevent KEYCODE_WAKEUP >/dev/null 2>&1 || true

echo "==> scrcpy: holding wake-lock on ${SERIAL} (no window, Ctrl-C to stop)"
exec scrcpy \
  --serial="${SERIAL}" \
  --no-window \
  --no-audio \
  --stay-awake

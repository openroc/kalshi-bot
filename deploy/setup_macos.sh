#!/bin/bash
#
# Install (or reinstall) the launchd job of the Kalshi alert bot on macOS.
#
#   deploy/setup_macos.sh [REPO]
#
# REPO defaults to the directory this script lives in (../ of deploy/).
#
# What it does, in this order:
#
#   1. stops the running job (if there is one),
#   2. keeps a copy of the current plist and of the current stderr log in
#      /tmp - **nothing is truncated**,
#   3. writes the plist of the repository with the paths filled in,
#   4. starts the new one,
#   5. prints the state of the job, so the result can be checked.
#
# The stderr log of the job is the file of the *launcher*
# (logs/launchd.stderr.log) since 2026-12-19: the bot writes its own
# standard error into logs/bot.stderr.log and rotates that file itself
# (k15m/logrotate.py).  The old logs/bot.stderr.log of launchd is kept
# under logs/bot.stderr.log.pre-<stamp>.
#
set -euo pipefail

LABEL="com.openroc.kalshi-bot"
REPO="${1:-$(cd "$(dirname "$0")/.." && pwd)}"
AGENT_DIR="$HOME/Library/LaunchAgents"
PLIST="$AGENT_DIR/$LABEL.plist"
TEMPLATE="$REPO/deploy/$LABEL.plist"
STAMP="$(date +%Y%m%d-%H%M%S)"

if [ ! -f "$TEMPLATE" ]; then
    echo "the template $TEMPLATE is missing" >&2
    exit 1
fi
if [ ! -x "$REPO/.venv/bin/python" ]; then
    echo "the virtualenv $REPO/.venv/bin/python is missing" >&2
    exit 1
fi

mkdir -p "$AGENT_DIR" "$REPO/logs"

# ---- 1. stop the running job --------------------------------------------
# The old job holds the file logs/bot.stderr.log open (that was its
# StandardErrorPath).  The job is stopped *before* the file is moved, so
# that no process writes into a file that has just been renamed.
if launchctl list | grep -q "$LABEL"; then
    launchctl bootout "gui/$(id -u)/$LABEL" 2>/dev/null || \
        launchctl unload "$PLIST" 2>/dev/null || true
    sleep 2
fi

# ---- 2. keep what is there ----------------------------------------------
if [ -f "$PLIST" ]; then
    cp "$PLIST" "/tmp/$LABEL.plist.$STAMP.bak"
    echo "the old plist was copied to /tmp/$LABEL.plist.$STAMP.bak"
fi
if [ -f "$REPO/logs/bot.stderr.log" ]; then
    mv "$REPO/logs/bot.stderr.log" "$REPO/logs/bot.stderr.log.pre-$STAMP"
    echo "the old stderr log was moved to logs/bot.stderr.log.pre-$STAMP (not truncated)"
fi

# ---- 3. write the new plist --------------------------------------------
sed -e "s|__REPO__|$REPO|g" "$TEMPLATE" > "$PLIST"
chmod 644 "$PLIST"
echo "the plist was written to $PLIST"

# ---- 4. start the job ----------------------------------------------------
launchctl bootstrap "gui/$(id -u)" "$PLIST" 2>/dev/null || launchctl load "$PLIST"
sleep 3

# ---- 5. show what the job is doing --------------------------------------
echo
echo "== the job =="
launchctl print "gui/$(id -u)/$LABEL" 2>/dev/null | head -n 25 || echo "the job is not loaded"
echo
echo "== the process =="
pgrep -fl "k15m.main" || echo "no k15m.main process"
echo
echo "== the logs =="
ls -l "$REPO/logs/bot.stderr.log" "$REPO/logs/launchd.stderr.log" 2>/dev/null || true

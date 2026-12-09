#!/usr/bin/env bash
# kanopy - Developed by acidvegas in Python (https://github.com/acidvegas)
# plugin/commit-hook.sh

# Claude Code PostToolUse hook on Bash: after a git commit, show the agent the open checklist items it may have just finished (silent when none apply)

input="$(cat)"
case "$input" in *'"command":'*'git commit'*) ;; *) exit 0 ;; esac

dir="$(cd "$(dirname "$0")/.." && pwd)"
key="$(sed -n 's/^KANOPY_KEY=//p' "$dir/.env" 2>/dev/null)"
host="$(sed -n 's/^KANOPY_HOST=//p' "$dir/.env" 2>/dev/null)"
port="$(sed -n 's/^KANOPY_PORT=//p' "$dir/.env" 2>/dev/null)"
url="$(sed -n 's/^KANOPY_URL=//p' "$dir/.env" 2>/dev/null)"
key="${CLAUDE_PLUGIN_OPTION_KEY:-$key}" # set by the Claude Code plugin, else the .env
url="${CLAUDE_PLUGIN_OPTION_URL:-$url}"

[ -n "$key" ] || exit 0

cwd="$(printf '%s' "$input" | sed -n 's/.*"cwd": *"\([^"]*\)".*/\1/p')"
session="$(printf '%s' "$input" | sed -n 's/.*"session_id": *"\([^"]*\)".*/\1/p')"
[ -n "$cwd" ] && cd "$cwd" 2>/dev/null || exit 0

[ $(( $(date +%s) - $(git log -1 --format=%ct 2>/dev/null || echo 0) )) -lt 120 ] || exit 0 # no commit just now: it failed or was only mentioned
message="$(git log -1 --format=%B)"
repo="$(git rev-parse --show-toplevel)"
case "$repo" in "$HOME"|"$HOME"/*) repo="~${repo#"$HOME"}" ;; esac # as ~/..., so a kanopy on another machine matches ~/ project folders

state="${XDG_CACHE_HOME:-$HOME/.cache}/kanopy/commit-sessions" # sessions that already got the full list once
mkdir -p "$(dirname "$state")"
first=1
grep -qF " $session" "$state" 2>/dev/null && first=0
[ "$first" = 1 ] && echo "$(date +%s) $session" >> "$state"
awk -v old=$(( $(date +%s) - 7 * 86400 )) '$1 >= old' "$state" > "$state.tmp" 2>/dev/null && mv "$state.tmp" "$state"

printf 'X-Key: %s\n' "$key" | curl -sf -m 3 -G -A 'Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/154.0.0.0 Safari/537.36' -H @- --data-urlencode "cwd=$repo" --data-urlencode "commit=$message" --data-urlencode "first=$first" --data-urlencode "format=claude" "${url:-http://${host:-127.0.0.1}:${port:-8000}}/api/context" || true # the key goes in on stdin from a shell builtin, so it never shows in the process list

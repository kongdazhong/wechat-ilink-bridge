#!/usr/bin/env bash
# Muse hook detector example: wake an agent when the bridge inbox grows.
#
# This script is the *script* field of a Muse hook definition. It only
# looks at the local inbox queue file -- it holds no credentials and never
# talks to WeChat. The bridge `watch` service does the long polling and
# writes the queue; this hook just notices new queued messages.
#
# Adjust INBOX to your data directory if you changed it.
set -euo pipefail
source "$HATCH_HOOK_RUNTIME"

INBOX="${WECHAT_ILINK_INBOX:-$HOME/.local/share/wechat-ilink-bridge/inbox.jsonl}"
SEEN_FILE="$HATCH_HOOK_STATE_DIR/wechat-inbox-seen"

if [[ ! -s "$INBOX" ]]; then
  silent "wechat inbox empty" '{}'
  exit 0
fi

# Fingerprint = line count + content hash, so ack/removal also changes it.
FINGERPRINT="$(wc -l < "$INBOX" | tr -d ' '):$(sha256sum "$INBOX" | cut -d' ' -f1)"
PREVIOUS=""
[[ -f "$SEEN_FILE" ]] && PREVIOUS="$(cat "$SEEN_FILE")"

if [[ "$FINGERPRINT" == "$PREVIOUS" ]]; then
  silent "wechat inbox unchanged" '{}'
  exit 0
fi

if [[ "${HATCH_HOOK_DRY_RUN:-0}" != "1" ]]; then
  printf '%s' "$FINGERPRINT" > "$SEEN_FILE"
fi

COUNT="$(wc -l < "$INBOX" | tr -d ' ')"
log "wechat inbox has queued messages" "{\"queued\": $COUNT}"
wake "new WeChat message(s) queued in the bridge inbox" \
  "{\"inbox\": \"$INBOX\", \"queued\": $COUNT}"

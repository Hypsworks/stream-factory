#!/bin/bash
# Asks for the Discord webhook address without showing it, saves it in config.env and sends a test message.
C=/opt/test-harness/harness/config.env
read -rsp "Paste the webhook address and press Enter (it stays hidden): " URL; echo
[[ "$URL" =~ ^https://(discord|discordapp)\.com/api/webhooks/[0-9]+/[A-Za-z0-9_-]+$ ]] || { echo "That doesn't look like a Discord webhook address. Nothing was changed."; exit 1; }
N=$(mktemp) && { grep -v '^DISCORD_WEBHOOK=' "$C"; echo "DISCORD_WEBHOOK=$URL"; } > "$N" && cat "$N" > "$C"; rm -f "$N"
echo "Saved. Sending a test message..."
cd /home/factory/factory && runuser -u factory -- python3 -c 'import sys; sys.path.insert(0, "/opt/test-harness/harness/scripts"); import lib; lib.tell_person("👋 The factory can reach you here.")'

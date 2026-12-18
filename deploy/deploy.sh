#!/bin/sh
# Push this code to the ZGX and (re)start Agnes there.
#
#   ./deploy/deploy.sh [user@host]
#
# Safe to run as often as you like. It never touches ~/agnes-data on the server,
# which is where Agnes's memory and API key live, nor the snapshots in ~/agnes-backups.
set -eu

HOST="${1:-bob@zgx-8913.local}"
cd "$(dirname "$0")/.."

# One SSH connection shared by every step, so a password is asked for only once.
CONTROL="/tmp/agnes-deploy-$$"
SSH="ssh -o ControlMaster=auto -o ControlPath=$CONTROL -o ControlPersist=120"
trap '$SSH -O exit "$HOST" 2>/dev/null || true' EXIT

echo "==> Copying code to $HOST:agnes/"
rsync -az --delete -e "$SSH" \
    --exclude .venv --exclude .git --exclude __pycache__ --exclude .pytest_cache \
    --exclude '*.egg-info' --exclude .env --exclude '*.db' \
    ./ "$HOST:agnes/"

echo "==> Starting Agnes on $HOST"
$SSH "$HOST" 'sh -s' <<'REMOTE'
set -eu
# Made here, as you: a directory Docker has to create for a mount belongs to root,
# and Agnes could not write to it.
mkdir -p ~/agnes-data ~/agnes-backups
chmod 700 ~/agnes-data ~/agnes-backups # personal data: nobody else on the machine gets to read it
if [ ! -f ~/agnes-data/agnes.env ]; then
    (umask 077; printf 'AGNES_API_KEY=%s\n' "$(python3 -c 'import secrets; print(secrets.token_urlsafe(32))')" > ~/agnes-data/agnes.env)
    echo "Created a new API key in ~/agnes-data/agnes.env"
fi
if [ ! -f ~/agnes-data/searxng.env ]; then
    (umask 077; printf 'SEARXNG_SECRET=%s\n' "$(python3 -c 'import secrets; print(secrets.token_hex(32))')" > ~/agnes-data/searxng.env)
fi
MODEL=$(python3 -c 'import tomllib; print(tomllib.load(open("agnes/agnes.toml", "rb"))["models"]["chat"]["model"])')
cd ~/agnes/deploy
docker compose up -d ollama searxng
echo "Making sure the model is downloaded: $MODEL"
docker exec agnes-ollama ollama pull "$MODEL" >/dev/null
# Recreated every time so edits to agnes.toml and persona.md take effect;
# --no-deps so that doing so never restarts the model server.
docker compose up -d --build --force-recreate --no-deps agnes
REMOTE

NAME=$($SSH "$HOST" 'tailscale status --json' | python3 -c 'import json, sys; print(json.load(sys.stdin)["Self"]["DNSName"].rstrip("."))')
PORT=$(python3 -c 'import tomllib; print(tomllib.load(open("agnes.toml", "rb")).get("server", {}).get("port", 8787))')

# Point this machine's `agnes` command at the server, unless that's already done.
CLIENT="${XDG_CONFIG_HOME:-$HOME/.config}/agnes/client.toml"
if [ ! -f "$CLIENT" ]; then
    KEY=$($SSH "$HOST" 'sed -n "s/^AGNES_API_KEY=//p" ~/agnes-data/agnes.env')
    mkdir -p "$(dirname "$CLIENT")"
    (umask 077; printf 'url = "http://%s:%s"\napi_key = "%s"\n' "$NAME" "$PORT" "$KEY" > "$CLIENT")
    echo "==> Wrote $CLIENT (this machine's connection to Agnes, over Tailscale)"
fi

# Phone browsers insist on https. Tailscale provides it (certificate included) once
# told to, one time, on the server; the setting survives reboots and deploys.
if $SSH "$HOST" 'tailscale serve status 2>/dev/null' | grep -q "127.0.0.1:$PORT"; then
    echo "==> Done. Web page: https://$NAME/"
else
    echo "==> Done. Web page: http://$NAME:$PORT/"
    echo "    No https yet, which phones need. Run once on the server:  sudo tailscale serve --bg $PORT"
fi

#!/bin/sh
set -e

GREEN='\033[0;32m'
RED='\033[0;31m'
YELLOW='\033[0;33m'
CYAN='\033[0;36m'
RESET='\033[0m'

success() {
    printf "${GREEN}[SUCCESS] %s${RESET}\n" "$1"
}

info() {
    printf "${CYAN}[INFO] %s${RESET}\n" "$1"
}

warning() {
    printf "${YELLOW}[WARNING] %s${RESET}\n" "$1"
}

terminate() {
    printf "${RED}[TERMINATED] %s${RESET}\n" "$1"
    exit 1
}

info "Installing required system packages..."

attempt=1

while ! apk add --no-cache ffmpeg opus libsodium libffi; do
    if [ "$attempt" -ge 5 ]; then
        terminate "System packages could not be installed after 5 attempts."
    fi

    warning "Package installation failed. Retrying in 10 seconds..."
    attempt=$((attempt + 1))
    sleep 10
done

success "System packages are ready."

if [ ! -d /data/venv ]; then
    info "Creating Python environment..."
    python -m venv /data/venv
    success "Python environment created."
fi

info "Installing Python dependencies..."

/data/venv/bin/python -m pip install --upgrade --quiet pip

if ! /data/venv/bin/python -m pip install \
    --upgrade \
    --quiet \
    --no-cache-dir \
    "discord.py[voice]" \
    PyNaCl \
    davey \
    yt-dlp \
    openai; then

    terminate "Python dependencies could not be installed."
fi

success "Python dependencies are ready."

info "Validating Mosquito Bot configuration..."

OPTIONS_FILE="/data/options.json"

if [ ! -f "$OPTIONS_FILE" ]; then
    terminate "Add-on configuration could not be found."
fi

DISCORD_TOKEN=$(
    python -c '
import json
with open("/data/options.json", encoding="utf-8") as file:
    options = json.load(file)
print(str(options.get("discord_bot_token", "")).strip())
'
)

BOT_CHANNEL_ID=$(
    python -c '
import json
with open("/data/options.json", encoding="utf-8") as file:
    options = json.load(file)
print(str(options.get("bot_channel_id", "")).strip())
'
)

AI_ENABLED=$(
    python -c '
import json
with open("/data/options.json", encoding="utf-8") as file:
    options = json.load(file)
print("true" if options.get("ai_enabled", False) else "false")
'
)

OPENAI_API_KEY=$(
    python -c '
import json
with open("/data/options.json", encoding="utf-8") as file:
    options = json.load(file)
print(str(options.get("openai_api_key", "")).strip())
'
)

if [ -z "$DISCORD_TOKEN" ]; then
    terminate "Discord bot token is missing. Configure it before starting."
fi

success "Discord bot token is configured."

case "$BOT_CHANNEL_ID" in
    ""|*[!0-9]*)
        terminate "Bot channel ID is missing or invalid."
        ;;
esac

success "Bot channel ID is configured."

if [ "$AI_ENABLED" = "true" ]; then
    if [ -z "$OPENAI_API_KEY" ]; then
        terminate "AI is enabled, but the OpenAI API key is missing."
    fi

    success "AI is enabled and its API key is configured."
else
    warning "AI integration is disabled."
fi

success "Configuration validation passed."

info "Preparing editable bot.py..."

mkdir -p /config/mosquito_bot

if [ ! -f /config/mosquito_bot/bot.py ]; then
    cp /bot.py /config/mosquito_bot/bot.py
    success "Default bot.py copied to /config/mosquito_bot/bot.py."
else
    warning "Editable bot.py already exists. Keeping your existing file."
fi

success "Starting Mosquito Bot..."

exec /data/venv/bin/python /config/mosquito_bot/bot.py

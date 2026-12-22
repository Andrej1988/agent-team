#!/usr/bin/env bash
# agent-team-chat entrypoint: refresh the agent CLIs (as the bridge does at
# every start; falls back to the image-baked ones), then serve the chat API.
set -u
cd /app
# Only the chat service gets the token, not the npm installs below.
export -n AT_CHAT_TOKEN
# shellcheck source=/dev/null
source /app/cli-upgrade.sh
export AT_CHAT_TOKEN
exec uvicorn agent_team.chat.server:app --host 0.0.0.0 --port 8001 --log-level info --no-access-log

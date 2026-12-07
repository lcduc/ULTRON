#!/bin/sh
# Starts ntfy with one provisioned user that may use only the one private topic.
# User, password, topic and token come from the environment (compose/.env); the user,
# its access and the token are re-created from them on every start.
set -e
: "${NTFY_USER:?}" "${NTFY_PASSWORD:?}" "${NTFY_TOPIC:?}"
# `ntfy user hash` asks for the password twice; the hash is its last output line.
HASH=$(printf '%s\n%s\n' "$NTFY_PASSWORD" "$NTFY_PASSWORD" | ntfy user hash 2>/dev/null | tail -n 1 | tr -d '\r')
unset NTFY_PASSWORD
export NTFY_AUTH_USERS="$NTFY_USER:$HASH:user"
export NTFY_AUTH_ACCESS="$NTFY_USER:$NTFY_TOPIC:read-write"
# Optional second user for the Bible plan's Snooze button: it may only WRITE to the topic (it cannot read
# anything), and its token is carried inside the push. Its password is its token (web login is off).
if [ -n "${NTFY_SNOOZE_TOKEN:-}" ]; then
  SHASH=$(printf '%s\n%s\n' "$NTFY_SNOOZE_TOKEN" "$NTFY_SNOOZE_TOKEN" | ntfy user hash 2>/dev/null | tail -n 1 | tr -d '\r')
  export NTFY_AUTH_USERS="$NTFY_AUTH_USERS,snooze:$SHASH:user"
  export NTFY_AUTH_ACCESS="$NTFY_AUTH_ACCESS,snooze:$NTFY_TOPIC:write-only"
  export NTFY_AUTH_TOKENS="$NTFY_AUTH_TOKENS,snooze:$NTFY_SNOOZE_TOKEN:snooze"
fi
exec ntfy serve

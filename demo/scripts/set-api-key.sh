#!/bin/sh
# Store a model API key in .env without it appearing on screen, in shell history or in a chat.
#
#   demo/scripts/set-api-key.sh OPENAI_API_KEY
#   demo/scripts/set-api-key.sh ANTHROPIC_API_KEY
#
# .env is ignored by git and left out of the Docker build context. The key is only ever read by
# the agents' model calls and sent to that provider's API.
set -eu

name="${1:-OPENAI_API_KEY}"
case "$name" in
    OPENAI_API_KEY | ANTHROPIC_API_KEY) ;;
    *)
        echo "usage: $0 OPENAI_API_KEY | ANTHROPIC_API_KEY" >&2
        exit 2
        ;;
esac

root="$(cd "$(dirname "$0")/../.." && pwd)"
file="$root/.env"
[ -f "$file" ] || cp "$root/.env.example" "$file"

printf 'Paste the %s value and press Enter (nothing will be shown): ' "$name"
stty -echo
trap 'stty echo' EXIT INT TERM
IFS= read -r value
stty echo
trap - EXIT INT TERM
printf '\n'

if [ -z "$value" ]; then
    echo "Nothing entered; $file was left as it was." >&2
    exit 1
fi

tmp="$(mktemp "$file.XXXXXX")"
grep -v "^$name=" "$file" > "$tmp" || true
printf '%s=%s\n' "$name" "$value" >> "$tmp"
chmod 600 "$tmp"
mv "$tmp" "$file"
echo "Saved $name to $file (${#value} characters)."

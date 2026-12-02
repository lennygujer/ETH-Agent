#!/usr/bin/env bash
# Neue Version vom GitHub holen und den Dienst neu starten.
#   ~/eth-agent/app/scripts/update.sh
# Holt nur, wenn es lokal keine eigenen Änderungen gibt (sonst bricht es mit Hinweis ab).
set -euo pipefail
cd "$(dirname "$0")/.."

echo "== Neue Version holen"
before="$(git rev-parse --short HEAD)"
if ! git pull --ff-only; then
  echo "✗ git pull ging nicht. Lokale Änderungen? Anzeigen mit: git status"
  exit 1
fi
after="$(git rev-parse --short HEAD)"
if [ "$before" = "$after" ]; then
  echo "   Schon aktuell ($after)."
else
  echo "   $before -> $after"
  git --no-pager log --oneline "$before..$after" | sed 's/^/   /'
fi

echo "== Pakete aktualisieren (nur falls neue dazugekommen sind)"
# shellcheck disable=SC1091
source .venv/bin/activate
if python -c 'import sentence_transformers' 2>/dev/null; then
  pip install -q -e '.[embed,dev]'
else
  pip install -q -e '.[dev]'
fi

echo "== Dienst neu starten"
systemctl --user restart eth-agent
PORT="$(grep -E '^ETH_AGENT_PORT=' .env 2>/dev/null | cut -d= -f2 || true)"
HOST="$(grep -E '^ETH_AGENT_HOST=' .env 2>/dev/null | cut -d= -f2 || true)"
URL="http://${HOST:-127.0.0.1}:${PORT:-8100}/health"
# Das Embedding-Modell braucht beim Start eine Weile
for _ in $(seq 1 45); do
  if curl -fsS "$URL" >/dev/null 2>&1; then
    echo "✓ Läuft wieder ($URL)"
    exit 0
  fi
  sleep 2
done
echo "✗ Dienst antwortet nicht. Logs: journalctl --user -u eth-agent -n 50"
exit 1

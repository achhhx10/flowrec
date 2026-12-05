#!/usr/bin/env bash
# flowrec — record a browser workflow, compile it, replay it.
#
#   ./flowrec record <session> [--url URL] [--workflow NAME] [--shots smart|all|off]
#   ./flowrec stop [session]
#   ./flowrec status [session]
#   ./flowrec compile <session> [--name NAME] [--validate]
#   ./flowrec validate <workflow.yml>
#   ./flowrec run <workflow.yml> [--vars FILE] [--set k=v] [--headless] [--heal]
#   ./flowrec sessions | runs | notes
#
# Environment:
#   FLOWREC_PROFILE   Chrome profile reused across runs (default ~/flowrec-chrome)
#   FLOWREC_PORT      CDP port (default 9333)
#   FLOWREC_PYTHON    interpreter with playwright (auto-detected)
#   FLOWREC_SHOTS     smart (default) | all | off
set -euo pipefail

DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"

pick_python() {
  if [[ -n "${FLOWREC_PYTHON:-}" ]]; then echo "$FLOWREC_PYTHON"; return; fi
  local candidates=(
    "$DIR/.venv/bin/python"
    "$HOME/Desktop/auto_job/.venv/bin/python"
    "$(command -v python3.12 || true)"
    "$(command -v python3 || true)"
  )
  for candidate in "${candidates[@]}"; do
    [[ -n "$candidate" && -x "$candidate" ]] || continue
    if "$candidate" -c "import playwright, yaml" >/dev/null 2>&1; then
      echo "$candidate"; return
    fi
  done
  echo ""
}

PY="$(pick_python)"
if [[ -z "$PY" ]]; then
  cat >&2 <<'EOF'
[flowrec] dépendances introuvables (playwright + pyyaml).
  cd ~/Desktop/flowrec
  python3.12 -m venv .venv
  .venv/bin/pip install "playwright==1.62.0" pyyaml
EOF
  exit 1
fi

export PYTHONPATH="$DIR${PYTHONPATH:+:$PYTHONPATH}"
export FLOWREC_ROOT="${FLOWREC_ROOT:-$DIR}"
exec "$PY" -m flowrec.cli "$@"

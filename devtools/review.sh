#!/usr/bin/env bash
set -euo pipefail

# Preserve caller PATH precedence (so custom/test binaries win) while ensuring
# common user/Homebrew install locations are discoverable in non-login shells.
export PATH="$PATH:$HOME/.local/bin:/opt/homebrew/bin"

PROJECT_ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"

for python_bin in "$PROJECT_ROOT/.venv/bin/python" python3 python3.14 python3.13 python3.12 python3.11; do
  if "$python_bin" -c 'import sys; sys.exit(sys.version_info < (3, 11))' 2>/dev/null; then
    exec "$python_bin" "$PROJECT_ROOT/devtools/review.py" "$PROJECT_ROOT" "$@"
  fi
done

echo "Error: Python 3.11+ is required to run devtools/review.sh." >&2
exit 2

#!/usr/bin/env bash
# Create the small Python project that assets/demo/demo.tape records.
#
# Usage: assets/demo/setup-demo-project.sh [directory] [api-key-variable]
#
# The directory defaults to ~/src/demo and must not exist yet. If you name
# an API key variable (for example OPENAI_API_KEY), the script writes it to
# env_passthrough in .agent-circus/config.toml, so Pi in the sandbox can use
# your model provider.
set -euo pipefail

dir="${1:-$HOME/src/demo}"
key_var="${2:-}"

if [[ -e "$dir" ]]; then
    echo "error: $dir exists already; remove it or name another directory" >&2
    exit 1
fi

mkdir -p "$dir"
cd "$dir"

cat > pyproject.toml <<'EOF'
[project]
name = "demo"
version = "0.1.0"
requires-python = ">=3.11"
dependencies = []

[tool.pytest.ini_options]
pythonpath = ["."]
EOF

cat > slug.py <<'EOF'
"""Turn titles into URL slugs."""

import re
import unicodedata


def slugify(title: str) -> str:
    """Return a lowercase URL slug for ``title``.

    Accented letters lose their accents, and every run of other characters
    becomes one hyphen.
    """
    text = unicodedata.normalize("NFKD", title).encode("ascii", "ignore").decode()
    text = re.sub(r"[^a-zA-Z0-9]+", "-", text).strip("-")
    return text.lower()
EOF

printf '.venv/\n__pycache__/\n' > .gitignore

if [[ -n "$key_var" ]]; then
    mkdir -p .agent-circus
    printf 'env_passthrough = ["%s"]\n' "$key_var" > .agent-circus/config.toml
fi

git init -q
git add .
git -c user.name=demo -c user.email=demo@example.com -c commit.gpgsign=false commit -q -m "Add slugify"
echo "Demo project ready in $dir"

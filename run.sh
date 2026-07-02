#!/usr/bin/env bash
# Set up a local virtualenv, install dependencies, and launch the app.
set -euo pipefail
cd "$(dirname "$0")"

if [ ! -d .venv ]; then
  echo "Creating virtualenv..."
  # --system-site-packages reuses any already-installed pikepdf / PyMuPDF
  # (both ship compiled extensions that are slow/fragile to build locally).
  python3 -m venv --system-site-packages .venv
fi
# shellcheck disable=SC1091
source .venv/bin/activate

echo "Installing dependencies..."
pip install --quiet --upgrade pip
pip install --quiet -r requirements.txt

echo "Starting app at http://127.0.0.1:${PORT:-5050}  (press Ctrl+C to stop)"
python app.py

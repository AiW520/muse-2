#!/bin/sh
set -eu
cd "$(dirname "$0")/.."
if [ ! -x .venv/bin/python ]; then
    echo 'Create .venv with Python 3.10+ and install requirements.txt first.' >&2
    exit 1
fi
# Use the HOST/PORT from .env. The local installation binds 127.0.0.1.
exec .venv/bin/python -m app.main

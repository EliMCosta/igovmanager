#!/bin/sh
set -eu
export GOVTIC_CALLER_CWD="${GOVTIC_CALLER_CWD:-$PWD}"
cd "$(dirname "$0")/.."
exec .venv/bin/python deploy/operations.py bootstrap "$@"

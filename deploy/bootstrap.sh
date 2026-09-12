#!/bin/sh
set -eu
cd "$(dirname "$0")/.."
exec .venv/bin/python deploy/operations.py bootstrap "$@"

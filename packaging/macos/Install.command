#!/bin/sh
set -eu

BUNDLE_DIR=$(CDPATH='' cd "$(dirname "$0")" && pwd -P)
. "$BUNDLE_DIR/runtime.sh"
exec "$DISTIL_PYTHON" -I -B "$BUNDLE_DIR/install.py" "$@"

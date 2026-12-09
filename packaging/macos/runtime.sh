# Sourced by the two entry points after they resolve BUNDLE_DIR.
if [ "$(uname -s)" != "Darwin" ]; then
    printf '%s\n' 'This bundle runs on macOS.' >&2
    exit 1
fi
arch=$(uname -m)
case "$arch" in
    arm64|x86_64) ;;
    *) printf 'Unsupported Mac architecture: %s\n' "$arch" >&2; exit 1 ;;
esac

archive="$BUNDLE_DIR/runtime/$arch.tar.gz"
expected=$(cat "$BUNDLE_DIR/runtime/$arch.sha256")
cache="$BUNDLE_DIR/.runtime"
runtime="$cache/$arch-$expected"
DISTIL_PYTHON="$runtime/bin/python3.14"
marker=".distil-runtime-sha256"
if [ -x "$DISTIL_PYTHON" ] && [ -f "$runtime/$marker" ] &&
    [ "$(cat "$runtime/$marker")" = "$expected" ]; then
    return 0
fi

actual=$(shasum -a 256 "$archive")
if [ "${actual%% *}" != "$expected" ]; then
    printf '%s\n' 'The bundled Python archive failed its checksum. Extract the complete release ZIP.' >&2
    exit 1
fi
mkdir -p "$cache"
stage=$(mktemp -d "$cache/.extract.XXXXXXXX")
cleanup_runtime_stage() {
    case "$stage" in "$cache"/.extract.*) rm -rf "$stage" ;; esac
}
trap cleanup_runtime_stage 0
trap 'exit 1' HUP INT TERM
tar -xzf "$archive" -C "$stage"
printf '%s\n' "$expected" > "$stage/python/$marker"

# A directory rename does not publish partial extraction. A concurrent launch may
# already have published the same verified runtime.
"$stage/python/bin/python3.14" -I -B - "$stage/python" "$runtime" "$marker" "$expected" <<'PY'
import os
import sys
from pathlib import Path

source, target = map(Path, sys.argv[1:3])
marker, digest = sys.argv[3:]
try:
    source.rename(target)
except OSError:
    marker_file = target / marker
    if not (
        marker_file.is_file()
        and marker_file.read_text().strip() == digest
        and os.access(target / "bin/python3.14", os.X_OK)
    ):
        raise
PY
cleanup_runtime_stage
trap - 0 HUP INT TERM

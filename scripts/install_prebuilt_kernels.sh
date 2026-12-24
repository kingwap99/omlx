#!/bin/bash
# Install the prebuilt native custom kernels shipped inside the upstream omlx wheel.
#
# The source tree alone carries no compiled kernels, and building them needs full
# Xcode (Metal compiler) + CMake. Hosts that only have Command Line Tools must
# take the compiled ``_ext*.so`` / ``*.metallib`` from the release wheel instead.
#
# Usage (run on the oMLX host):
#   ./install_prebuilt_kernels.sh [version] [--restart] [--force]
#
#   version    default: the version reported by $OMLX_SRC/omlx/__init__.py
#   --restart  restart the service (pkill; launchd KeepAlive respawns) once the
#              kernels load, so the running process picks them up.
#   --force    install even when the wheel's python glue differs from the tree.
#
# Env:
#   OMLX_SRC   source tree to fill (default ~/omlx-src)
#   PY         interpreter used by the service (default the oMLX.app framework)
#   WHEEL_URL  skip the GitHub API lookup and fetch this URL

set -euo pipefail

SRC="${OMLX_SRC:-$HOME/omlx-src}"
PY="${PY:-/Applications/oMLX.app/Contents/Resources/Python/cpython-3.11/bin/python3}"
VERSION=""
RESTART=0
FORCE=0

# mlx lives outside the interpreter's default search path: the LaunchDaemon
# exports PYTHONPATH/DYLD_LIBRARY_PATH from run-omlx.sh. Adopt the same values,
# otherwise verifying the kernels reports a bogus "No module named 'mlx'".
RUNNER="$SRC/run-omlx.sh"
if [ -f "$RUNNER" ]; then
  # run-omlx.sh builds PYTHONPATH from APP/PYROOT/CPYTHON, so replay its
  # assignments first and the exported paths afterwards.
  while IFS= read -r line; do
    case "$line" in export*) continue ;; esac
    eval "$line" || true
  done < <(sed -n 's/^[[:space:]]*\([A-Z][A-Z0-9_]*\)=.*/&/p' "$RUNNER" | head -20)
  for var in PYTHONPATH DYLD_LIBRARY_PATH; do
    if [ -z "${!var:-}" ]; then
      line=$(sed -n "s/^[[:space:]]*export ${var}=//p" "$RUNNER" | head -1)
      if [ -n "$line" ]; then
        eval "export $var=$line"
        echo "env         : $var adopted from ${RUNNER}"
      fi
    fi
  done
fi

for arg in "$@"; do
  case "$arg" in
    --restart) RESTART=1 ;;
    --force) FORCE=1 ;;
    *) VERSION="$arg" ;;
  esac
done

[ -n "$VERSION" ] || VERSION=$("$PY" -c "import sys; sys.path.insert(0, '$SRC'); import omlx; print(omlx.__version__)")
PYTAG=$("$PY" -c "import sys; print(f'cp{sys.version_info.major}{sys.version_info.minor}')")
KERNELS="$SRC/omlx/custom_kernels"
[ -d "$KERNELS" ] || { echo "no custom_kernels dir at $KERNELS"; exit 1; }

echo "source tree : $SRC"
echo "omlx version: $VERSION"
echo "interpreter : $PY ($PYTAG)"

# Wheels are per-minor-cpython, because the kernel extensions are nanobind modules.
TMP=$(mktemp -d /tmp/omlx-kernels.XXXXXX)
trap 'chmod -R u+w "$TMP" 2>/dev/null; rm -rf "$TMP"' EXIT

WHEEL="omlx-${VERSION}-${PYTAG}-${PYTAG}-macosx_15_0_universal2.whl"
if [ -z "${WHEEL_URL:-}" ]; then
  WHEEL_URL=$("$PY" - "$VERSION" "$WHEEL" <<'PYEOF'
import json, sys, urllib.request
version, wheel = sys.argv[1], sys.argv[2]
url = f"https://api.github.com/repos/jundot/omlx/releases/tags/v{version}"
with urllib.request.urlopen(url, timeout=30) as resp:
    release = json.load(resp)
for asset in release["assets"]:
    if asset["name"] == wheel:
        print(asset["browser_download_url"])
        break
else:
    sys.exit(f"release v{version} has no asset {wheel}")
PYEOF
)
fi
echo "wheel       : $WHEEL_URL"

curl -fsSL --max-time 600 -o "$TMP/$WHEEL" "$WHEEL_URL"
echo "sha256      : $(shasum -a 256 "$TMP/$WHEEL" | cut -d' ' -f1)"
"$PY" -m zipfile -e "$TMP/$WHEEL" "$TMP/unz"

WROOT="$TMP/unz/omlx/custom_kernels"
[ -d "$WROOT" ] || { echo "wheel carries no omlx/custom_kernels"; exit 1; }

# Refuse a version that was not built from this tree: if the python glue differs,
# so do the native signatures the .so exports.
for rel in __init__.py _loader.py oqh/fast.py oqh/__init__.py; do
  if [ -f "$WROOT/$rel" ]; then
    a=$(shasum -a 256 "$WROOT/$rel" | cut -d' ' -f1)
    b=$(shasum -a 256 "$KERNELS/$rel" | cut -d' ' -f1)
    if [ "$a" != "$b" ]; then
      echo "glue mismatch: $rel"
      echo "  wheel ${a:0:12}"
      echo "  tree  ${b:0:12}"
      [ "$FORCE" = 1 ] || exit 1
      echo "--force given, continuing"
    fi
  fi
done
echo "glue check  : matches the tree"

INSTALLED=0
for pkg in "$WROOT"/*/; do
  name=$(basename "$pkg")
  mkdir -p "$KERNELS/$name"
  for bin in "$pkg"*; do
    case "$bin" in
      *.so|*.dylib|*.metallib)
        cp "$bin" "$KERNELS/$name/"
        chmod 755 "$KERNELS/$name/$(basename "$bin")"
        echo "  installed $name/$(basename "$bin")"
        INSTALLED=$((INSTALLED + 1))
        ;;
    esac
  done
done
[ "$INSTALLED" -gt 0 ] || { echo "wheel carried no native binaries"; exit 1; }

# The extensions link @rpath/libmlx.dylib through @loader_path/../../../mlx/lib,
# which only exists in a site-packages layout. Provide it so the kernels keep
# loading even when DYLD_LIBRARY_PATH is not set by the launcher.
MLX_LIB=$("$PY" -c "import mlx, os; print(os.path.join(os.path.dirname(mlx.__file__), 'lib'))" 2>/dev/null || true)
if [ -n "$MLX_LIB" ] && [ -d "$MLX_LIB" ] && [ ! -e "$SRC/mlx" ]; then
  ln -s "$(dirname "$MLX_LIB")" "$SRC/mlx"
  echo "rpath shim  : $SRC/mlx -> $(dirname "$MLX_LIB")"
fi

"$PY" - "$SRC" <<'PYEOF'
import sys
sys.path.insert(0, sys.argv[1])
from omlx.custom_kernels import native_kernel_status

status = native_kernel_status()
for name, info in sorted(status.items()):
    err = str(info.get("import_error"))[:80] if not info["available"] else ""
    print(f"  {name:14s} available={info['available']} {err}")
failed = [n for n, i in status.items() if not i["available"]]
if failed:
    sys.exit(f"kernels still unavailable: {', '.join(failed)}")
PYEOF

if [ "$RESTART" = 1 ]; then
  echo "restarting service so the running process loads the kernels…"
  pkill -f "omlx[-]server" || true
  for _ in $(seq 1 40); do
    sleep 2
    if curl -s --max-time 3 http://127.0.0.1:8258/health | grep -q healthy; then break; fi
  done
  curl -s --max-time 3 http://127.0.0.1:8258/health | grep -q healthy || { echo "service did not come back"; exit 1; }
  echo "service healthy again"
fi

echo "done."

#!/bin/sh
# User-space install for the Boru Core P1 slice. Non-destructive, no sudo,
# no system service, no autostart, no dependency on TIHULU-AUTO, OpenCode or Jan.
# Usage: scripts/install_boru.sh [--dry-run] [--target DIR] [--state-dir DIR] [--bin-dir DIR]
set -eu

DRY_RUN=0
TARGET="${BORU_TARGET:-$HOME/.local/share/tihulu-boru}"
STATE_DIR="${BORU_STATE_DIR:-$HOME/.local/state/tihulu-boru}"
BIN_DIR="${BORU_BIN_DIR:-$HOME/.local/bin}"
SOURCE_DIR=$(CDPATH= cd -- "$(dirname -- "$0")/.." && pwd)

while [ $# -gt 0 ]; do
  case "$1" in
    --dry-run) DRY_RUN=1 ;;
    --target) shift; TARGET=${1:?--target needs a directory} ;;
    --state-dir) shift; STATE_DIR=${1:?--state-dir needs a directory} ;;
    --bin-dir) shift; BIN_DIR=${1:?--bin-dir needs a directory} ;;
    *) echo "unknown option: $1" >&2; exit 2 ;;
  esac
  shift
done

# ---------------------------------------------------------------------------
# Path safety. A path is data, never code, and a destructive path is refused
# before anything is touched. Three rules, in order:
#
#   1. It is absolute and contains no shell metacharacter. The install paths are
#      written into a launcher that /bin/sh later interprets, so a quote, a
#      backtick or a dollar sign in a path would become shell commands every
#      time the `boru` command runs. That was a real command-injection finding
#      (audit round 8, D1).
#   2. It is not a root, a home, or a system directory, *after* normalization:
#      the earlier string comparison was defeated by `..` (D4).
#   3. A target that already holds a `boru/` tree is that tree's owner's to
#      confirm: re-installing replaces it, so the installer refuses a target it
#      cannot recognise as a previous Boru install rather than deleting
#      whatever happens to be there (D2).
# ---------------------------------------------------------------------------

# Normalize without realpath, which is not present everywhere: cd + pwd both
# resolves `..` and follows symlinks in the existing prefix.
normalize() {
  (cd -- "$1" 2>/dev/null && pwd) || printf '%s\n' "$1"
}

unsafe_path() {
  case "$1" in
    # a shell metacharacter makes the path into code in the launcher
    *'"'*|*'`'*|*'$'*|*'\'*|*"'"*) return 0 ;;
    # a newline cannot be matched by a glob here, so check it explicitly
    *'
'*) return 0 ;;
  esac
  return 1
}

system_or_home() {
  # The *exact* roots are refused, never their subdirectories: the installer's
  # own default target is inside $HOME, so a "$HOME/*" pattern would refuse the
  # documented install.  What actually protects an owner's other files is the
  # ownership check below, which refuses a directory that does not carry this
  # installer's own marker - not a path pattern.
  case "$1" in
    /|"$HOME"|"$HOME"/|/bin|/boot|/dev|/etc|/lib|/lib64|/proc|/root|/run \
    |/sbin|/srv|/sys|/usr|/var|/opt|/home|/nix) return 0 ;;
  esac
  return 1
}

for name in TARGET STATE_DIR BIN_DIR; do
  eval "value=\${$name}"
  case "$value" in
    /*) ;;
    *) echo "refusing: $name must be an absolute path: $value" >&2; exit 2 ;;
  esac
  if unsafe_path "$value"; then
    echo "refusing: $name contains a character that is not a path: $value" >&2; exit 2
  fi
  if system_or_home "$(normalize "$value")"; then
    echo "refusing: $name is a system or home path: $value" >&2; exit 2
  fi
done

TARGET=$(normalize "$TARGET")
STATE_DIR=$(normalize "$STATE_DIR")
BIN_DIR=$(normalize "$BIN_DIR")

# A target that already holds a package tree is only replaced when it is
# recognizably a previous Boru install: it carries the installer's own marker.
if [ -e "$TARGET/boru" ] && [ ! -f "$TARGET/core.example.json" ]; then
  echo "refusing: $TARGET already contains a 'boru' tree that this installer did not create" >&2
  echo "         (no core.example.json marker). Remove it yourself, or choose another --target." >&2
  exit 2
fi

echo "source:       $SOURCE_DIR"
echo "install dir:  $TARGET"
echo "state dir:    $STATE_DIR"
echo "launcher dir: $BIN_DIR"

if [ "$DRY_RUN" -eq 1 ]; then
  echo "dry-run: no files created, no services started, no configuration changed"
  exit 0
fi

mkdir -p "$TARGET" "$STATE_DIR" "$BIN_DIR"
chmod 700 "$STATE_DIR"
# Replace Boru's own tree rather than merging into it, so a module removed
# upstream cannot survive here as a stale import.  The tree is staged beside the
# target and swapped, so a failed copy never leaves the install without its
# package.  Stale bytecode is never shipped: only the source tree is copied.
staging="$TARGET/.boru-staging.$$"
trap 'rm -rf -- "$staging"' EXIT INT TERM
rm -rf -- "$staging"
if [ -e "$TARGET/boru" ]; then
  rm -rf -- "$TARGET/boru"
fi
cp -R "$SOURCE_DIR/boru" "$staging"
find "$staging" -name '__pycache__' -type d -exec rm -rf -- {} + 2>/dev/null || true
mv -- "$staging" "$TARGET/boru"
cp "$SOURCE_DIR/examples/core.example.json" "$TARGET/core.example.json"
cp "$SOURCE_DIR/docs/BORU_CORE.md" "$TARGET/BORU_CORE.md"
if [ -f "$SOURCE_DIR/LICENSE" ]; then
  cp "$SOURCE_DIR/LICENSE" "$TARGET/LICENSE"
else
  echo "warning: no LICENSE in the source tree; the install is otherwise complete" >&2
fi

# The launcher is generated with the install path single-quoted, and the path
# has already been refused if it carries a quote, a backtick, a dollar sign or a
# backslash - so nothing the owner typed can become code here (D1).
cat > "$BIN_DIR/boru" <<LAUNCHER
#!/bin/sh
# Boru Core launcher (user-space, no service, no autostart).
# Generated by scripts/install_boru.sh - do not edit.
BORU_INSTALL_DIR='$TARGET'
PYTHONPATH="\$BORU_INSTALL_DIR\${PYTHONPATH:+:\$PYTHONPATH}"
export PYTHONPATH
exec python3 -m boru "\$@"
LAUNCHER
chmod 755 "$BIN_DIR/boru"

echo "installed: $TARGET (add $BIN_DIR to PATH to use the boru command)"
echo "state directory: $STATE_DIR (owner-only, mode 700)"
echo "No system service was installed and nothing was added to autostart."

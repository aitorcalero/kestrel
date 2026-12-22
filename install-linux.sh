#!/bin/sh
# Kestrel installer for Linux (Arch and Omarchy tested by reading, other distros best effort).
# Unvalidated on real hardware. macOS uses install.sh. Windows uses install.ps1.
set -eu

usage() {
  cat >&2 <<'USAGE'
Usage: ./install-linux.sh [options] [-- extra kestrel setup args]
  --dry-run            Print what would happen. Change nothing.
  --uninstall          Remove the .venv in this checkout. Keeps phone pairing and data.
  --purge-data         With --uninstall, also delete Kestrel state and data directories.
  --client NAME        codex, claude, cursor or manual (default: manual).
  --approvals MODE     none, client or native (default: client on Linux).
  --install-deps       Run sudo pacman -S --needed for missing Arch packages. Off by default.
  -h, --help           Show this help.
Kestrel never pairs a phone from this script. Run kestrel setup or the MCP setup op for that.
USAGE
}

dry_run=0
uninstall=0
purge=0
install_deps=0
client=manual
approvals=client
while [ $# -gt 0 ]; do
  case "$1" in
    --dry-run) dry_run=1 ;;
    --uninstall) uninstall=1 ;;
    --purge-data) purge=1 ;;
    --install-deps) install_deps=1 ;;
    --client)
      [ $# -ge 2 ] || { usage; exit 2; }
      client=$2; shift ;;
    --approvals)
      [ $# -ge 2 ] || { usage; exit 2; }
      approvals=$2; shift ;;
    -h|--help) usage; exit 0 ;;
    --) shift; break ;;
    *) echo "Unknown option: $1" >&2; usage; exit 2 ;;
  esac
  shift
done

case "$client" in codex|claude|cursor|manual) ;; *) echo "Unknown client: $client" >&2; exit 2 ;; esac
case "$approvals" in none|client|native|mac) ;; *) echo "Unknown approvals mode: $approvals" >&2; exit 2 ;; esac

cd "$(dirname "$0")"

if [ "$(uname -s)" != "Linux" ]; then
  echo "install-linux.sh is for Linux. Use install.sh on macOS or install.ps1 on Windows." >&2
  exit 1
fi

arch=$(uname -m)
case "$arch" in
  x86_64|aarch64) ;;
  *) echo "Warning: architecture $arch is untested." >&2 ;;
esac

distro_id=unknown
distro_like=
if [ -r /etc/os-release ]; then
  distro_id=$(. /etc/os-release && printf '%s' "${ID:-unknown}")
  distro_like=$(. /etc/os-release && printf '%s' "${ID_LIKE:-}")
fi
echo "Detected distro: $distro_id" >&2

is_arch=0
case "$distro_id $distro_like" in
  *arch*|*omarchy*) is_arch=1 ;;
esac

run() {
  if [ "$dry_run" -eq 1 ]; then
    echo "[dry-run] $*" >&2
  else
    "$@"
  fi
}

if [ "$uninstall" -eq 1 ]; then
  run rm -rf .venv
  echo "Removed .venv. Remove the client entry too:" >&2
  echo "  codex: codex mcp remove kestrel" >&2
  echo "  claude: claude mcp remove --scope user kestrel" >&2
  echo "  cursor: delete the kestrel key under mcpServers in ~/.cursor/mcp.json" >&2
  echo "If you installed the optional unit: sudo systemctl disable --now kestrel-tunneld.service && sudo rm /etc/systemd/system/kestrel-tunneld.service" >&2
  if [ "$purge" -eq 1 ]; then
    state=${KESTREL_STATE_DIR:-$HOME/.local/share/kestrel}
    data=${KESTREL_DATA_DIR:-${XDG_DATA_HOME:-$HOME/.local/share}/kestrel}
    run rm -rf "$state" "$data"
  else
    echo "State and data kept. Use --purge-data to delete them." >&2
  fi
  exit 0
fi

missing=
need() {
  # need <command> <arch package>
  if ! command -v "$1" >/dev/null 2>&1; then
    missing="$missing $2"
  fi
}

if [ "$is_arch" -eq 1 ]; then
  need uv uv
  need python3 python
  need usbmuxd usbmuxd
  need tesseract tesseract
  if ! command -v zenity >/dev/null 2>&1 && ! command -v kdialog >/dev/null 2>&1; then
    missing="$missing zenity"
  fi
  if [ -n "$missing" ]; then
    echo "Missing Arch packages:$missing" >&2
    echo "Install with: sudo pacman -S --needed$missing tesseract-data-eng" >&2
    if [ "$install_deps" -eq 1 ]; then
      # shellcheck disable=SC2086
      run sudo pacman -S --needed $missing tesseract-data-eng
    fi
  fi
else
  echo "Non-Arch distro: install usbmuxd, Python 3.12, uv, tesseract and zenity or kdialog with your package manager." >&2
fi

if command -v systemctl >/dev/null 2>&1; then
  if ! systemctl is-active --quiet usbmuxd.service 2>/dev/null; then
    echo "usbmuxd service is not active. Start it with: sudo systemctl enable --now usbmuxd.service" >&2
  fi
fi
echo "iOS 17+ tunnels may need root. See packaging/systemd/kestrel-tunneld.service and INSTALL-LINUX.md. Unvalidated." >&2

if command -v python3.12 >/dev/null 2>&1; then
  run python3.12 -m venv .venv
elif command -v uv >/dev/null 2>&1; then
  run uv venv --python 3.12 --seed --allow-existing .venv
else
  echo "Install Python 3.12 or uv, then rerun this script." >&2
  [ "$dry_run" -eq 1 ] || exit 1
fi

# requirements.lock pins macOS pyobjc packages, so non-macOS installs resolve from pyproject.toml.
run .venv/bin/python -m pip install --no-input .

if [ "$dry_run" -eq 1 ]; then
  echo "[dry-run] .venv/bin/kestrel setup --client $client --approvals $approvals --dry-run" >&2
  exit 0
fi
echo "Installed in $PWD/.venv/bin." >&2
exec .venv/bin/kestrel setup --client "$client" --approvals "$approvals" "$@"

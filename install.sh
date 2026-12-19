#!/usr/bin/env bash
# Install what sigrok-uart-gui needs on Debian/Ubuntu.
# Usage: ./install.sh [--pulseview] [--dry-run]
set -euo pipefail

PACKAGES=(sigrok-cli sigrok-firmware-fx2lafw python3-pyqt5)
DRY_RUN=no

for arg in "$@"; do
  case "$arg" in
    --pulseview) PACKAGES+=(pulseview) ;;
    --dry-run)   DRY_RUN=yes ;;
    -h|--help)
      cat <<EOF
Usage: $(basename "$0") [--pulseview] [--dry-run]

Installs: ${PACKAGES[*]}

  --pulseview  also install PulseView (to view saved .sr captures)
  --dry-run    show what would be done, change nothing
EOF
      exit 0 ;;
    *) echo "Unknown option: $arg (try --help)" >&2; exit 2 ;;
  esac
done

die() { echo "error: $*" >&2; exit 1; }
run() {
  echo "+ $*"
  [[ $DRY_RUN == yes ]] || "$@"
}

command -v apt-get >/dev/null || die "this script supports Debian/Ubuntu (apt) only. Install ${PACKAGES[*]} with your package manager."

SUDO=()
if [[ $EUID -ne 0 ]]; then
  command -v sudo >/dev/null || die "run as root or install sudo."
  SUDO=(sudo)
fi

missing=()
for p in "${PACKAGES[@]}"; do
  if dpkg-query -W -f='${Status}' "$p" 2>/dev/null | grep -q "install ok installed"; then
    echo "already installed: $p"
  else
    missing+=("$p")
  fi
done

if ((${#missing[@]})); then
  echo "installing: ${missing[*]}"
  run "${SUDO[@]}" apt-get update
  run "${SUDO[@]}" apt-get install -y "${missing[@]}"
  # apply the analyzer udev rules shipped with libsigrok without a reboot
  run "${SUDO[@]}" udevadm control --reload-rules
  run "${SUDO[@]}" udevadm trigger --subsystem-match=usb
else
  echo "nothing to install."
fi

[[ $DRY_RUN == yes ]] && { echo "(dry run: nothing changed)"; exit 0; }

echo
echo "== check =="
sigrok-cli --version | head -1
python3 -c "from PyQt5.QtWidgets import QApplication" && echo "PyQt5: OK"
if sigrok-cli --scan 2>/dev/null | grep -v '^demo' | grep -q ' - '; then
  echo "logic analyzer: detected"
else
  echo "logic analyzer: not detected (plug it in, or replug it so the udev rules apply)"
fi
echo
echo "Done. Start the GUI with ./uart_gui.py"

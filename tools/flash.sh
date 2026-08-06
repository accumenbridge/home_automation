#!/usr/bin/env bash
#
# Build and flash one Veyviz device.
#
#   tools/flash.sh --list                 what can be flashed
#   tools/flash.sh sw-living              first time: USB. after that: OTA.
#   tools/flash.sh sw-living --usb        force USB (recovery, safe mode)
#   tools/flash.sh sw-living --ota        force OTA
#
# WHY THIS SCRIPT EXISTS RATHER THAN A NOTE IN THE RUNBOOK
#
# Every module in a house runs the same chip and looks identical on the bench.
# `esphome run` will happily flash whatever serial port it finds, or prompt with
# a list of every ESPHome node on the network -- and picking the wrong line
# there puts the gate barrier's firmware on the geyser contactor. So this script
# never lets ESPHome choose the target:
#
#   * the config is validated BEFORE anything is written to a board;
#   * the OTA target is the hostname read out of that validated config, passed
#     explicitly, so there is no discovery menu to misread;
#   * the USB port is either the single port present or one you named -- two
#     boards plugged in is an error, not a guess;
#   * the target is printed and confirmed before the write starts.
#
# Ctrl-C during the upload is safe: a half-written OTA drops the node into safe
# mode (see safe_mode: in packages/base.yaml) and it comes back reachable.

set -euo pipefail

REPO="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
DEVICES="${REPO}/firmware/devices"
ESPHOME="${REPO}/.venv-esphome/bin/esphome"
# Which boards this checkout has already flashed over USB. Lives under .esphome/
# so it is gitignored along with the rest of the build tree.
FLASHED="${DEVICES}/.esphome/veyviz-flashed"

usage() {
  cat <<EOF
Usage: tools/flash.sh <device> [options]
       tools/flash.sh --list

Options:
  --usb                 flash over USB (default for a board this checkout has
                        never flashed, and the way back from a bad OTA)
  --ota                 flash over WiFi (default once the board is known)
  --port <dev>          serial port, e.g. /dev/ttyACM0. Required if more than
                        one board is plugged in.
  --host <name>         OTA target override. Defaults to the device's own
                        hostname from its config -- you should rarely need this.
  --no-logs             do not open the log stream after flashing
  --yes                 skip the confirmation prompt (for scripted rebuilds)
  --bench               allow flashing with the template credentials, for a
                        bench board that is not going into a customer's house
  --dry-run             print the esphome command instead of running it
  -h, --help            this text

Devices:
$(list_devices | sed 's/^/  /')
EOF
}

list_devices() {
  # secrets.yaml sits in this directory because that is where ESPHome's !secret
  # resolver looks; it is not a device.
  local f
  for f in "${DEVICES}"/*.yaml; do
    [[ "$(basename "$f")" == "secrets.yaml" ]] && continue
    basename "$f" .yaml
  done
}

die() {
  echo "flash: $*" >&2
  exit 1
}

# --- arguments ---------------------------------------------------------------

DEVICE=""
METHOD=""
PORT=""
HOST=""
LOGS=1
ASSUME_YES=0
BENCH=0
DRY_RUN=0

while [[ $# -gt 0 ]]; do
  case "$1" in
    --list)     list_devices; exit 0 ;;
    -h|--help)  usage; exit 0 ;;
    --usb)      METHOD="usb" ;;
    --ota)      METHOD="ota" ;;
    --port)     PORT="${2:-}"; [[ -n "$PORT" ]] || die "--port needs a value"; shift ;;
    --host)     HOST="${2:-}"; [[ -n "$HOST" ]] || die "--host needs a value"; shift ;;
    --no-logs)  LOGS=0 ;;
    --yes|-y)   ASSUME_YES=1 ;;
    --bench)    BENCH=1 ;;
    --dry-run)  DRY_RUN=1 ;;
    -*)         die "unknown option: $1 (try --help)" ;;
    *)
      [[ -z "$DEVICE" ]] || die "flash one device at a time (got '$DEVICE' and '$1')"
      DEVICE="$1"
      ;;
  esac
  shift
done

[[ -n "$DEVICE" ]] || { usage >&2; exit 2; }

# Accept the forms an installer will actually type.
DEVICE="${DEVICE%.yaml}"
DEVICE="$(basename "$DEVICE")"

CONFIG="${DEVICES}/${DEVICE}.yaml"
if [[ ! -f "$CONFIG" ]]; then
  echo "flash: no such device: ${DEVICE}" >&2
  echo "Valid devices:" >&2
  list_devices | sed 's/^/  /' >&2
  exit 2
fi

[[ -x "$ESPHOME" ]] || die "ESPHome not installed. Run: make firmware-toolchain"

# --- credentials --------------------------------------------------------------
#
# base.yaml holds the !secret references, so ESPHome resolves them against
# firmware/packages/secrets.yaml first and firmware/devices/secrets.yaml second.
# firmware/secrets.yaml is NOT one of those paths -- it is never read.
SECRETS=""
for candidate in "${REPO}/firmware/packages/secrets.yaml" "${DEVICES}/secrets.yaml"; do
  [[ -f "$candidate" ]] && { SECRETS="$candidate"; break; }
done
[[ -n "$SECRETS" ]] || die "no secrets.yaml. Copy firmware/secrets.example.yaml to
       firmware/packages/secrets.yaml and fill in this site's credentials."

if grep -q 'YourHomeWiFi\|your-wifi-password' "$SECRETS"; then
  if [[ $BENCH -eq 0 ]]; then
    die "${SECRETS#"${REPO}/"} still holds the template credentials.
       A board flashed with these will not join the customer's WiFi and its API
       key will be the one printed in the repo. Fill them in, or pass --bench
       if this board is not going into a house."
  fi
  echo "flash: WARNING -- template credentials, --bench given. Bench board only."
fi

# --- validate before writing anything ------------------------------------------

echo "flash: validating ${DEVICE}.yaml"
CONFIG_OUT="$("$ESPHOME" config "$CONFIG" 2>&1 || true)"
if ! grep -q "Configuration is valid" <<<"$CONFIG_OUT"; then
  echo "$CONFIG_OUT" | tail -25 >&2
  die "${DEVICE}.yaml does not validate. Nothing was flashed."
fi

# The hostname the node answers to, taken from the validated config rather than
# guessed from the filename -- the file name and the device_name are allowed to
# differ, and OTA to the wrong hostname is a flash onto the wrong board.
NODE_NAME="$(awk '/^esphome:/{inblock=1; next} inblock && /^  name:/{print $2; exit} /^[a-z]/{inblock=0}' <<<"$CONFIG_OUT")"
[[ -n "$NODE_NAME" ]] || die "could not read esphome.name from the validated config"

# --- pick the transport ---------------------------------------------------------

if [[ -z "$METHOD" ]]; then
  if [[ -f "${FLASHED}/${DEVICE}" ]]; then
    METHOD="ota"
  else
    METHOD="usb"
  fi
fi

if [[ "$METHOD" == "usb" ]]; then
  if [[ -z "$PORT" ]]; then
    mapfile -t PORTS < <(ls /dev/ttyUSB* /dev/ttyACM* /dev/cu.usbserial* /dev/cu.usbmodem* 2>/dev/null || true)
    case "${#PORTS[@]}" in
      0) die "no serial port found. Plug the board in over USB, or use --ota." ;;
      1) PORT="${PORTS[0]}" ;;
      *)
        echo "flash: more than one board is plugged in:" >&2
        printf '  %s\n' "${PORTS[@]}" >&2
        die "name the one you mean with --port. Guessing here flashes the wrong board."
        ;;
    esac
  fi
  [[ -e "$PORT" ]] || die "serial port ${PORT} does not exist"
  TARGET="$PORT"
else
  TARGET="${HOST:-${NODE_NAME}.local}"
fi

# --- confirm ---------------------------------------------------------------------

cat <<EOF

  device    ${DEVICE}  (${CONFIG#"${REPO}/"})
  hostname  ${NODE_NAME}
  method    $(if [[ "$METHOD" == usb ]]; then echo "USB"; else echo "OTA (WiFi)"; fi)
  target    ${TARGET}

EOF

if [[ $DRY_RUN -eq 0 && $ASSUME_YES -eq 0 ]]; then
  if [[ ! -t 0 ]]; then
    die "not a terminal and --yes was not given; refusing to flash unconfirmed."
  fi
  read -r -p "Flash this board? [y/N] " reply
  [[ "$reply" == "y" || "$reply" == "Y" ]] || { echo "flash: cancelled."; exit 1; }
fi

# --- flash --------------------------------------------------------------------------

CMD=("$ESPHOME" run "$CONFIG" --device "$TARGET")
[[ $LOGS -eq 0 ]] && CMD+=(--no-logs)

if [[ $DRY_RUN -eq 1 ]]; then
  echo "flash: dry run, would execute:"
  printf '  %s\n' "${CMD[*]}"
  exit 0
fi

"${CMD[@]}"

# Only a USB flash proves this checkout has physically met the board, which is
# what makes the next run default to OTA. An OTA cannot create that claim.
if [[ "$METHOD" == "usb" ]]; then
  mkdir -p "$FLASHED"
  date -u +"%Y-%m-%dT%H:%M:%SZ" > "${FLASHED}/${DEVICE}"
fi

echo "flash: ${DEVICE} done (${METHOD})."

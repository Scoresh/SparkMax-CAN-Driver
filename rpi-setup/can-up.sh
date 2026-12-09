#!/usr/bin/env bash
# --------------------------------------------------------------------------
# Bring up a CAN interface on a Raspberry Pi.
#
# Works for:
#   * a real MCP2515 SPI HAT (once the config.txt overlay is applied + rebooted)
#   * a USB-CAN adapter that enumerates as a SocketCAN interface
#   * a virtual interface (vcan0) for testing with no hardware
#
# SPARK motor controllers run the CAN bus at 1 Mbit/s, so that is the default.
#
# Usage:
#   sudo ./can-up.sh                 # bring up can0 @ 1 Mbit/s
#   sudo ./can-up.sh can0 1000000    # explicit interface + bitrate
#   sudo ./can-up.sh --virtual       # create & bring up vcan0 (no hardware)
# --------------------------------------------------------------------------
set -euo pipefail

if [[ "${1:-}" == "--virtual" ]]; then
    echo "Setting up virtual CAN interface vcan0 ..."
    modprobe vcan
    ip link add dev vcan0 type vcan 2>/dev/null || echo "vcan0 already exists"
    ip link set up vcan0
    echo "vcan0 is up. Use channel 'vcan0' with SocketCanTransport."
    ip -details link show vcan0
    exit 0
fi

IFACE="${1:-can0}"
BITRATE="${2:-1000000}"

echo "Bringing up ${IFACE} at ${BITRATE} bit/s ..."

if ! ip link show "${IFACE}" >/dev/null 2>&1; then
    echo "ERROR: interface '${IFACE}' does not exist." >&2
    echo "  - For an MCP2515 HAT: apply rpi-setup/config.txt.snippet and reboot." >&2
    echo "  - For a USB adapter : plug it in and check 'dmesg | tail'." >&2
    echo "  - For testing       : run 'sudo ./can-up.sh --virtual'." >&2
    exit 1
fi

# Take it down first so a re-run doesn't fail on an already-configured link.
ip link set "${IFACE}" down 2>/dev/null || true
ip link set "${IFACE}" type can bitrate "${BITRATE}"
ip link set up "${IFACE}"

echo "${IFACE} is up:"
ip -details -statistics link show "${IFACE}"

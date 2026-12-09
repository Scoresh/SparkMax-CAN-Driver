# Kiro Work Log — SPARK CAN Interface

This document records the work done on this project, in the order it happened,
with the reasoning behind each decision. It is a running log, appended to as
the project evolves.

---

## 1. `spark_frames.py` — frame encode/decode library

**Goal:** read the `spark-frames-2.1.0` specification and provide a Python way
to *create* a SPARK CAN frame.

**What the spec is.** `spark-frames-2.1.0` is an FRC-JSON frame definition for a
REV SPARK motor controller. Top level: `deviceInfo`, `periodicFrames`, and
`nonPeriodicFrames`. Each frame has an `arbId`, `lengthBytes`, `apiClass`,
`apiIndex`, and a set of `signals`. Each signal occupies a contiguous bit range
(`bitPosition` + `lengthBits`), has a `type` (`uint`/`int`/`float`/`boolean`),
an endianness flag, and a `decodeScaleFactor` + `offset` for engineering units.

**Arbitration-ID layout (verified against the data).** The 29-bit extended CAN
id is `deviceType(5) | manufacturer(8) | apiClass(6) | apiIndex(4) | deviceId(6)`.
Confirmed with `STATUS_0`: deviceType 2, manufacturer 5, apiClass 46, apiIndex 0
→ `2<<24 | 5<<16 | 46<<10 = 33929216`, which matches the stored `arbId`. The
stored `arbId` uses deviceId 0, so the real id for a device is `arbId | deviceId`.

**Design.** Dataclasses `Signal`, `Frame`, `EncodedFrame`, and a `SparkFrames`
loader.
- `SparkFrames.load()` parses the JSON (328 frames).
- `Frame.encode(values)` packs signals into the little-endian payload, applying
  two's-complement for `int`, IEEE-754 for `float`, scale/offset inversion for
  scaled integers (with `encodedMin`/`encodedMax` bounds checks), and byte-swap
  for big-endian signals.
- `Frame.decode(payload)` reverses it.
- `frames.build(key, device_id, values)` → `EncodedFrame(arbitration_id, data, …)`.

**Verification.** Ran the module; `VELOCITY_SETPOINT` for device 5 at 1500 RPM →
`arbId 0x02050005`, payload `00 80 bb 44 …`. Confirmed arb-id math, a scaled-int
round-trip (feedforward 1.0 → ~1.00003, expected from quantization), bitfields,
and a big-endian field (`GET_FIRMWARE_VERSION.BUILD`).

---

## 2. python-can integration

**Goal:** make the created frames directly usable on a real CAN bus.

**Added to `spark_frames.py`:**
- `EncodedFrame.to_can_message(**kwargs)` → a `can.Message` (extended id, data,
  RTR). Raises a clear `ImportError` if python-can is absent.
- `EncodedFrame.to_tuple()` → plain `(arbitration_id, data)` for custom senders.
- `SparkFrames.send(bus, key, device_id, values, timeout)` → build + transmit
  in one call over any python-can bus.

**Verification.** Installed `python-can` 4.6.1. Confirmed `to_can_message()`
produces the correct extended-id message, then sent a frame over a `virtual`
python-can bus and received + decoded it back (`SETPOINT 0.5`). *Note:*
python-can was installed into the environment during this step.

---

## 3. `spark_frame_gui.py` — Tkinter GUI

**Goal:** a GUI to generate a CAN frame according to the spec.

**Design.** Standard-library Tkinter only (no extra deps for the GUI).
- Searchable list of all frames.
- Device-ID spinner (0–63).
- Dynamic per-signal inputs: checkbox for booleans, entry for numeric types,
  each with a hint (type, bit length, encoded range, scale factor, unit).
  Empty-payload frames handled.
- "Generate Frame" shows arbitration id (hex+dec), flags, DLC, hex payload, and
  a per-byte breakdown (hex/dec/binary).
- "Copy Hex" and "Send over CAN…" (dialog for interface/channel; graceful
  message if python-can is missing).
- Reuses the `spark_frames` API so encoding stays consistent.

**Verification.** Headless smoke test: constructed the window, loaded frames,
set values, generated frames (correct arb id + payload), exercised the
empty-payload and bad-device-id paths. No external assets needed, so no asset
folder was created for the GUI.

---

## 4. Raspberry Pi CAN connectivity (no built-in CAN port)

**Problem.** A Raspberry Pi has SPI/I2C/USB on its header but **no CAN
controller**. To speak CAN you must add one, then give the app a single way to
reach it regardless of which hardware is fitted.

**Hardware paths considered**
1. **MCP2515 SPI CAN HAT** (+ transceiver). Mainline kernel driver `mcp251x`
   exposes it as SocketCAN `can0`. Cheapest / most common. Chosen as the primary
   documented path.
2. **USB-CAN adapter** (CANable/gs_usb or slcan). Also appears as SocketCAN
   `can0`, or as an `slcan` serial device.
3. **No hardware** → kernel `vcan0` virtual interface on the Pi, or a pure-Python
   in-process loopback for any OS.

Rather than ship a bespoke kernel driver, the right approach is to use Linux's
existing in-kernel CAN stack (SocketCAN + `mcp251x`) and provide: (a) the
device-tree overlay that loads it, (b) a bring-up script, and (c) a Python
transport abstraction so application code is hardware-agnostic.

**`can_transport.py` (new).**
- `CanTransport` — abstract send/recv/close, context-manager support.
- `SocketCanTransport` — python-can `socketcan` backend; reaches the MCP2515
  HAT, a USB adapter, or `vcan0`. Also supports `slcan`. Defaults to 1 Mbit/s
  (SPARK bus speed).
- `VirtualTransport` — pure-Python loopback; no kernel/hardware, runs on any OS
  for development and tests.
- `open_transport(...)` — factory that picks `SocketCanTransport` normally and
  falls back to `VirtualTransport` when `virtual=True` or python-can is absent.
- `ReceivedFrame` — decoded result of a bus read.

**`rpi-setup/` assets (new folder).**
- `config.txt.snippet` — the `dtparam=spi=on` + `dtoverlay=mcp2515-can0,…` lines
  to append to the Pi boot config. Notes which values (oscillator crystal,
  interrupt GPIO) must match the specific HAT, since wrong values are the usual
  cause of a dead bus.
- `can-up.sh` — brings up `can0` at 1 Mbit/s via `ip link`, supports an explicit
  interface/bitrate, and a `--virtual` mode that creates `vcan0` for
  hardware-free testing. Includes diagnostics when the interface is missing.

**Why `can-up.sh` is a shell script.** SocketCAN interface configuration is done
through `ip link` (iproute2); there is no portable Python equivalent that
doesn't just shell out, and this is a one-time/boot-time host operation, so a
small script is the honest tool.

**Verification.**
- `python can_transport.py` — virtual loopback: built `VELOCITY_SETPOINT`,
  sent, received, decoded back to 1500.0.
- `SocketCanTransport` exercised against python-can's `virtual` backend (same
  `can.Bus` API the real `socketcan` backend uses): round-tripped
  `DUTY_CYCLE_SETPOINT` and decoded `SETPOINT 0.5`. This validates the
  real-hardware code path without a HAT attached.
- The `rpi-setup` scripts target Linux/the Pi and were **not** executed on this
  Windows dev host; they are documented for use on the Pi itself.

**End-to-end usage on the Pi**
```bash
# one time
sudo nano /boot/firmware/config.txt      # append rpi-setup/config.txt.snippet
sudo reboot
# each boot (or install as a service)
sudo ./rpi-setup/can-up.sh can0 1000000
```
```python
from spark_frames import SparkFrames
from can_transport import open_transport

frames = SparkFrames.load()
with open_transport("can0") as bus:                       # vcan0 or virtual=True for testing
    bus.send(frames.build("VELOCITY_SETPOINT", device_id=5, values={"SETPOINT": 1500.0}))
    print(bus.recv(timeout=1.0))
```

### Open items / caveats
- Oscillator and interrupt GPIO in the overlay are HAT-specific and must be set
  by the user; a wrong crystal value silently breaks timing.
- `rpi-setup` scripts are untested on real Pi hardware from this environment.
- No automated test suite yet (tests were not requested); verification so far is
  via the `__main__` demos and headless smoke tests.

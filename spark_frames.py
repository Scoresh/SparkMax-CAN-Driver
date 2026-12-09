"""
Python interface for building REV SPARK CAN frames from the
`spark-frames-2.1.0` FRC JSON frame definition.

The frame definition describes every CAN frame a SPARK motor controller can
send or receive. Each frame has:
  - an ``arbId`` (the base 29-bit arbitration ID, with CAN device id 0)
  - a ``lengthBytes`` payload size
  - a set of ``signals``, each occupying a contiguous run of bits in the
    little-/big-endian payload, optionally with a decode scale factor + offset.

This module loads that definition and lets you:
  - look up a frame by key (e.g. ``"VELOCITY_SETPOINT"``)
  - build an encoded 8-byte payload from human-readable signal values
  - compute the real arbitration id for a given CAN device id (0-63)
  - decode a received payload back into signal values

FRC arbitration-id layout (29-bit extended CAN id):
    bits 24..28  deviceType   (5 bits)
    bits 16..23  manufacturer (8 bits)
    bits 10..15  apiClass     (6 bits)
    bits  6..9   apiIndex     (4 bits)
    bits  0..5   deviceId     (6 bits, the SPARK CAN id 0-63)

The ``arbId`` stored in the JSON already encodes deviceType/manufacturer/
apiClass/apiIndex with a device id of 0, so the real id for a device is simply
``arbId | deviceId``.
"""

from __future__ import annotations

import json
import struct
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Dict, Mapping, Optional, Union

Number = Union[int, float, bool]

DEFAULT_FRAMES_FILE = Path(__file__).with_name("spark-frames-2.1.0")

# Mask covering the SPARK CAN device id portion of the arbitration id.
DEVICE_ID_MASK = 0x3F
DEVICE_ID_MAX = 63


@dataclass(frozen=True)
class Signal:
    """One field packed into a frame's payload."""

    key: str
    type: str  # "uint" | "int" | "float" | "boolean"
    bit_position: int
    length_bits: int
    is_big_endian: bool = False
    decode_scale_factor: float = 1.0
    offset: float = 0.0
    name: Optional[str] = None
    unit: Optional[str] = None
    description: Optional[str] = None
    encoded_min: Optional[int] = None
    encoded_max: Optional[int] = None

    @classmethod
    def from_json(cls, key: str, data: Mapping[str, Any]) -> "Signal":
        return cls(
            key=key,
            type=data["type"],
            bit_position=data["bitPosition"],
            length_bits=data["lengthBits"],
            is_big_endian=data.get("isBigEndian", False),
            decode_scale_factor=data.get("decodeScaleFactor", 1.0),
            offset=data.get("offset", 0.0),
            name=data.get("name"),
            unit=data.get("unit"),
            description=data.get("description"),
            encoded_min=data.get("encodedMin"),
            encoded_max=data.get("encodedMax"),
        )

    # -- value <-> raw-bits conversion ------------------------------------

    def encode_value(self, value: Number) -> int:
        """Convert a decoded (human) value into the raw integer bit pattern."""
        if self.type == "boolean":
            return 1 if value else 0

        if self.type == "float":
            if self.length_bits == 32:
                return int.from_bytes(struct.pack("<f", float(value)), "little")
            if self.length_bits == 64:
                return int.from_bytes(struct.pack("<d", float(value)), "little")
            raise ValueError(
                f"float signal '{self.key}' has unsupported length {self.length_bits}"
            )

        # int / uint: undo the scale factor + offset to get the raw encoded int.
        scale = self.decode_scale_factor or 1.0
        encoded = round((value - self.offset) / scale)

        if self.encoded_min is not None and encoded < self.encoded_min:
            raise ValueError(
                f"signal '{self.key}' value {value} -> {encoded} below encodedMin {self.encoded_min}"
            )
        if self.encoded_max is not None and encoded > self.encoded_max:
            raise ValueError(
                f"signal '{self.key}' value {value} -> {encoded} above encodedMax {self.encoded_max}"
            )

        if self.type == "int":
            # Two's-complement into the field width.
            if encoded < 0:
                encoded += 1 << self.length_bits
        elif self.type != "uint":
            raise ValueError(f"unknown signal type '{self.type}' for '{self.key}'")

        mask = (1 << self.length_bits) - 1
        return encoded & mask

    def decode_raw(self, raw: int) -> Number:
        """Convert a raw integer bit pattern back into a decoded value."""
        if self.type == "boolean":
            return bool(raw)

        if self.type == "float":
            if self.length_bits == 32:
                return struct.unpack("<f", raw.to_bytes(4, "little"))[0]
            if self.length_bits == 64:
                return struct.unpack("<d", raw.to_bytes(8, "little"))[0]
            raise ValueError(
                f"float signal '{self.key}' has unsupported length {self.length_bits}"
            )

        value = raw
        if self.type == "int" and raw >= (1 << (self.length_bits - 1)):
            value = raw - (1 << self.length_bits)

        return value * (self.decode_scale_factor or 1.0) + self.offset


@dataclass(frozen=True)
class Frame:
    """A full CAN frame definition (periodic or non-periodic)."""

    key: str
    name: str
    arb_id: int
    length_bytes: int
    api_class: int
    api_index: int
    signals: Dict[str, Signal] = field(default_factory=dict)
    periodic: bool = False
    description: Optional[str] = None
    rtr: bool = False
    broadcast: bool = False

    @classmethod
    def from_json(cls, key: str, data: Mapping[str, Any], periodic: bool) -> "Frame":
        signals = {
            sig_key: Signal.from_json(sig_key, sig_data)
            for sig_key, sig_data in data.get("signals", {}).items()
        }
        return cls(
            key=key,
            name=data.get("name", key),
            arb_id=data["arbId"],
            length_bytes=data["lengthBytes"],
            api_class=data["apiClass"],
            api_index=data["apiIndex"],
            signals=signals,
            periodic=periodic,
            description=data.get("description"),
            rtr=data.get("rtr", False),
            broadcast=data.get("broadcast", False),
        )

    def arbitration_id(self, device_id: int = 0) -> int:
        """Return the full 29-bit arbitration id for a given SPARK CAN id."""
        if not 0 <= device_id <= DEVICE_ID_MAX:
            raise ValueError(f"device_id must be 0..{DEVICE_ID_MAX}, got {device_id}")
        return (self.arb_id & ~DEVICE_ID_MASK) | device_id

    def encode(self, values: Optional[Mapping[str, Number]] = None) -> bytes:
        """Pack signal values into the frame's byte payload (little-endian base).

        Unspecified signals default to 0. Unknown signal keys raise ``KeyError``.
        """
        values = values or {}
        unknown = set(values) - set(self.signals)
        if unknown:
            raise KeyError(f"unknown signals for frame '{self.key}': {sorted(unknown)}")

        payload = 0
        for sig in self.signals.values():
            if sig.key in values:
                raw = sig.encode_value(values[sig.key])
            else:
                raw = 0

            if sig.is_big_endian:
                raw = _swap_bytes_within_field(raw, sig.length_bits)

            payload |= raw << sig.bit_position

        return payload.to_bytes(self.length_bytes, "little")

    def decode(self, payload: bytes) -> Dict[str, Number]:
        """Unpack a received payload into a dict of decoded signal values."""
        if len(payload) < self.length_bytes:
            raise ValueError(
                f"frame '{self.key}' expects {self.length_bytes} bytes, got {len(payload)}"
            )
        bits = int.from_bytes(payload[: self.length_bytes], "little")

        result: Dict[str, Number] = {}
        for sig in self.signals.values():
            mask = (1 << sig.length_bits) - 1
            raw = (bits >> sig.bit_position) & mask
            if sig.is_big_endian:
                raw = _swap_bytes_within_field(raw, sig.length_bits)
            result[sig.key] = sig.decode_raw(raw)
        return result


def _swap_bytes_within_field(raw: int, length_bits: int) -> int:
    """Byte-swap a value occupying a whole number of bytes (big-endian signals)."""
    if length_bits % 8 != 0:
        # Non-byte-aligned big-endian fields are not well defined here; leave as-is.
        return raw
    n_bytes = length_bits // 8
    return int.from_bytes(raw.to_bytes(n_bytes, "little"), "big")


@dataclass(frozen=True)
class EncodedFrame:
    """The result of building a frame: a ready-to-send CAN message."""

    key: str
    arbitration_id: int
    data: bytes
    is_extended: bool = True
    rtr: bool = False

    def __repr__(self) -> str:  # pragma: no cover - cosmetic
        return (
            f"EncodedFrame(key={self.key!r}, "
            f"arbitration_id=0x{self.arbitration_id:08X}, "
            f"data={self.data.hex(' ')}, rtr={self.rtr})"
        )

    def to_can_message(self, **kwargs: Any) -> "can.Message":
        """Convert to a ``can.Message`` ready for ``bus.send(...)``.

        Requires the ``python-can`` package (``pip install python-can``).
        Any extra keyword arguments are forwarded to ``can.Message`` (for
        example ``channel=...`` or ``is_fd=...``).
        """
        try:
            import can
        except ImportError as exc:  # pragma: no cover - env dependent
            raise ImportError(
                "python-can is required for to_can_message(); "
                "install it with 'pip install python-can'"
            ) from exc

        return can.Message(
            arbitration_id=self.arbitration_id,
            data=self.data,
            is_extended_id=self.is_extended,
            is_remote_frame=self.rtr,
            **kwargs,
        )

    def to_tuple(self) -> "tuple[int, bytes]":
        """Return a plain ``(arbitration_id, data)`` tuple for custom senders."""
        return (self.arbitration_id, self.data)


class SparkFrames:
    """Loads a SPARK frame definition and builds/decodes CAN frames."""

    def __init__(self, definition: Mapping[str, Any]):
        self.spec_version: str = definition.get("frcJsonSpecVersion", "")
        self.frames_version: str = definition.get("framesVersion", "")
        self.device_info: Dict[str, Any] = dict(definition.get("deviceInfo", {}))

        self.frames: Dict[str, Frame] = {}
        for key, data in definition.get("periodicFrames", {}).items():
            self.frames[key] = Frame.from_json(key, data, periodic=True)
        for key, data in definition.get("nonPeriodicFrames", {}).items():
            self.frames[key] = Frame.from_json(key, data, periodic=False)

    # -- loading ----------------------------------------------------------

    @classmethod
    def load(cls, path: Union[str, Path] = DEFAULT_FRAMES_FILE) -> "SparkFrames":
        with open(path, "r", encoding="utf-8") as fh:
            return cls(json.load(fh))

    # -- lookup -----------------------------------------------------------

    def __getitem__(self, key: str) -> Frame:
        return self.frames[key]

    def __contains__(self, key: str) -> bool:
        return key in self.frames

    def keys(self):
        return self.frames.keys()

    def get(self, key: str) -> Optional[Frame]:
        return self.frames.get(key)

    # -- frame building ---------------------------------------------------

    def build(
        self,
        key: str,
        device_id: int = 0,
        values: Optional[Mapping[str, Number]] = None,
    ) -> EncodedFrame:
        """Build a complete CAN frame ready to transmit.

        Parameters
        ----------
        key:        frame name, e.g. ``"VELOCITY_SETPOINT"``.
        device_id:  SPARK CAN id (0-63).
        values:     mapping of signal key -> decoded value. Missing signals
                    default to 0.
        """
        if key not in self.frames:
            raise KeyError(f"no such frame: {key!r}")
        frame = self.frames[key]
        return EncodedFrame(
            key=key,
            arbitration_id=frame.arbitration_id(device_id),
            data=frame.encode(values),
            is_extended=True,
            rtr=frame.rtr,
        )

    def decode(self, key: str, payload: bytes) -> Dict[str, Number]:
        """Decode a payload for the named frame into signal values."""
        if key not in self.frames:
            raise KeyError(f"no such frame: {key!r}")
        return self.frames[key].decode(payload)

    # -- transmitting -----------------------------------------------------

    def send(
        self,
        bus: Any,
        key: str,
        device_id: int = 0,
        values: Optional[Mapping[str, Number]] = None,
        timeout: Optional[float] = None,
    ) -> EncodedFrame:
        """Build a frame and transmit it over a ``can.BusABC`` instance.

        ``bus`` is any object with a ``send(can.Message, timeout=...)`` method,
        e.g. a ``python-can`` bus created with
        ``can.Bus(interface="socketcan", channel="can0")``.

        Returns the ``EncodedFrame`` that was sent.
        """
        encoded = self.build(key, device_id=device_id, values=values)
        bus.send(encoded.to_can_message(), timeout=timeout)
        return encoded






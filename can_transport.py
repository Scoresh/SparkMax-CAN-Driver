"""
CAN transport layer for running the SPARK interface on a Raspberry Pi
(or any Linux host) that has **no built-in CAN controller**.

A Raspberry Pi's 40-pin header exposes SPI, I2C and USB -- but no CAN. To talk
CAN you therefore add a controller on one of those buses. The three realistic
options, and how this module reaches each one:

  1. SPI CAN HAT (MCP2515 + a transceiver such as the TJA1050/MCP2551).
     The mainline Linux kernel driver ``mcp251x`` turns it into a standard
     SocketCAN network interface (``can0``). This is the common, cheap path.
     See ``rpi-setup/`` for the device-tree overlay and bring-up script.

  2. USB-CAN adapter (CANable/gs_usb, or an slcan device). These also appear
     as a SocketCAN interface (``can0``) or an ``slcan`` serial device.

  3. No hardware yet -- a **virtual** SocketCAN interface (``vcan0``) on the
     Pi, or this module's pure-Python :class:`VirtualTransport` on any OS, so
     the whole stack can be exercised without a controller attached.

The application code should depend only on the :class:`CanTransport`
interface, so the same program runs against real hardware, a virtual kernel
interface, or the in-process loopback used for tests.
"""

from __future__ import annotations

import abc
import collections
import time
from dataclasses import dataclass
from typing import Any, Deque, Optional

from spark_frames import EncodedFrame


@dataclass(frozen=True)
class ReceivedFrame:
    """A CAN frame read off the bus."""

    arbitration_id: int
    data: bytes
    is_extended: bool = True
    rtr: bool = False
    timestamp: float = 0.0

    def __repr__(self) -> str:  # pragma: no cover - cosmetic
        return (
            f"ReceivedFrame(id=0x{self.arbitration_id:08X}, "
            f"data={self.data.hex(' ')}, ext={self.is_extended}, rtr={self.rtr})"
        )


class CanTransport(abc.ABC):
    """Abstract CAN connection: send/receive encoded frames, independent of
    whatever physical controller (or none) is attached to the Pi."""

    @abc.abstractmethod
    def send(self, frame: EncodedFrame, timeout: Optional[float] = None) -> None:
        """Transmit an :class:`EncodedFrame`."""

    @abc.abstractmethod
    def recv(self, timeout: Optional[float] = None) -> Optional[ReceivedFrame]:
        """Receive one frame, or ``None`` if ``timeout`` elapses."""

    @abc.abstractmethod
    def close(self) -> None:
        """Release the underlying bus."""

    # Context-manager sugar so callers can ``with open_transport(...) as t:``.
    def __enter__(self) -> "CanTransport":
        return self

    def __exit__(self, *exc: Any) -> None:
        self.close()


class SocketCanTransport(CanTransport):
    """Transport backed by a real (or virtual) SocketCAN interface via
    python-can. This is what reaches an MCP2515 SPI HAT, a USB-CAN adapter,
    or a ``vcan0`` virtual interface on the Pi.

    Parameters
    ----------
    channel:    SocketCAN interface name, e.g. ``"can0"`` or ``"vcan0"``.
    interface:  python-can backend. ``"socketcan"`` for kernel interfaces;
                use ``"slcan"`` for a serial slcan device (channel becomes the
                serial port, e.g. ``/dev/ttyACM0``).
    bitrate:    optional bitrate hint passed to python-can. SPARK uses 1 Mbit/s
                (1_000_000). For kernel SocketCAN the bitrate is usually set by
                ``ip link`` at bring-up, so this is mostly advisory.
    """

    def __init__(
        self,
        channel: str = "can0",
        interface: str = "socketcan",
        bitrate: Optional[int] = 1_000_000,
        **bus_kwargs: Any,
    ):
        try:
            import can
        except ImportError as exc:  # pragma: no cover - env dependent
            raise ImportError(
                "python-can is required for SocketCanTransport; "
                "install it with 'pip install python-can'"
            ) from exc

        self._can = can
        kwargs = dict(bus_kwargs)
        if bitrate is not None:
            kwargs.setdefault("bitrate", bitrate)
        self._bus = can.Bus(interface=interface, channel=channel, **kwargs)
        self.channel = channel
        self.interface = interface

    def send(self, frame: EncodedFrame, timeout: Optional[float] = None) -> None:
        self._bus.send(frame.to_can_message(), timeout=timeout)

    def recv(self, timeout: Optional[float] = None) -> Optional[ReceivedFrame]:
        msg = self._bus.recv(timeout=timeout)
        if msg is None:
            return None
        return ReceivedFrame(
            arbitration_id=msg.arbitration_id,
            data=bytes(msg.data),
            is_extended=bool(msg.is_extended_id),
            rtr=bool(msg.is_remote_frame),
            timestamp=float(msg.timestamp or 0.0),
        )

    def close(self) -> None:
        try:
            self._bus.shutdown()
        except Exception:  # pragma: no cover - best effort
            pass


class VirtualTransport(CanTransport):
    """Pure-Python in-process loopback. No kernel interface and no hardware
    required, so it works on Windows/macOS/Linux alike -- useful for building
    the GUI and the app logic before the CAN HAT is wired up.

    Frames sent are queued and read back by :meth:`recv` on the same object
    (loopback). Pass ``loopback=False`` to drop sent frames instead (e.g. to
    model a write-only link)."""

    def __init__(self, loopback: bool = True):
        self._queue: Deque[ReceivedFrame] = collections.deque()
        self.loopback = loopback
        self.sent: list[EncodedFrame] = []

    def send(self, frame: EncodedFrame, timeout: Optional[float] = None) -> None:
        self.sent.append(frame)
        if self.loopback:
            self._queue.append(
                ReceivedFrame(
                    arbitration_id=frame.arbitration_id,
                    data=frame.data,
                    is_extended=frame.is_extended,
                    rtr=frame.rtr,
                    timestamp=time.time(),
                )
            )

    def recv(self, timeout: Optional[float] = None) -> Optional[ReceivedFrame]:
        if self._queue:
            return self._queue.popleft()
        return None

    def close(self) -> None:
        self._queue.clear()


def open_transport(
    channel: Optional[str] = None,
    interface: str = "socketcan",
    bitrate: Optional[int] = 1_000_000,
    virtual: bool = False,
    **bus_kwargs: Any,
) -> CanTransport:
    """Open the most appropriate transport.

    - ``virtual=True`` (or python-can not installed) -> :class:`VirtualTransport`.
    - otherwise a :class:`SocketCanTransport` on ``channel`` (default ``can0``).

    This lets the same call site run on a Pi with a CAN HAT and on a laptop
    with nothing attached::

        with open_transport(virtual=True) as bus:   # dev/testing
            bus.send(frame)

        with open_transport("can0") as bus:          # real HAT on the Pi
            bus.send(frame)
    """
    if virtual:
        return VirtualTransport()

    try:
        import can  # noqa: F401
    except ImportError:
        # No python-can available -> fall back to the in-process transport so
        # callers still function (useful on a fresh dev machine).
        return VirtualTransport()

    return SocketCanTransport(
        channel=channel or "can0",
        interface=interface,
        bitrate=bitrate,
        **bus_kwargs,
    )


if __name__ == "__main__":
    # Demo the virtual transport end to end without any hardware.
    from spark_frames import SparkFrames

    frames = SparkFrames.load()
    with open_transport(virtual=True) as bus:
        frame = frames.build("VELOCITY_SETPOINT", device_id=5, values={"SETPOINT": 1500.0})
        bus.send(frame)
        echo = bus.recv(timeout=1.0)
        print("sent:    ", frame)
        print("received:", echo)
        if echo is not None:
            print("decoded SETPOINT:", frames.decode("VELOCITY_SETPOINT", echo.data)["SETPOINT"])

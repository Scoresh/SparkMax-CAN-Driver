"""
Tkinter GUI for generating REV SPARK CAN frames from the
`spark-frames-2.1.0` specification.

Run with:

    python spark_frame_gui.py

The GUI lets you:
  - browse / search every frame in the spec,
  - set the target SPARK CAN device id (0-63),
  - fill in each signal's value (with type / range / unit hints),
  - generate the encoded frame (arbitration id + payload bytes), and
  - optionally transmit it over a python-can bus.

Only the standard library is required for the GUI itself. Sending a frame
additionally needs ``python-can`` (``pip install python-can``); the rest of
the GUI works without it.
"""

from __future__ import annotations

import tkinter as tk
from tkinter import messagebox, ttk
from typing import Any, Callable, Dict, List, Optional

from spark_frames import DEVICE_ID_MAX, EncodedFrame, Frame, Signal, SparkFrames


# --------------------------------------------------------------------------- #
# Per-signal input widgets                                                    #
# --------------------------------------------------------------------------- #

class SignalInput:
    """Wraps a single signal's input widget and value validation."""

    def __init__(self, parent: tk.Widget, signal: Signal):
        self.signal = signal
        self.error: Optional[str] = None

        if signal.type == "boolean":
            self.var: tk.Variable = tk.BooleanVar(value=False)
            self.widget: tk.Widget = ttk.Checkbutton(parent, variable=self.var)
        else:
            self.var = tk.StringVar(value="0")
            self.widget = ttk.Entry(parent, textvariable=self.var, width=22)

    def hint(self) -> str:
        """Human-readable description of the field's type / range / unit."""
        parts: List[str] = [self.signal.type]
        parts.append(f"{self.signal.length_bits}b")
        if self.signal.encoded_min is not None and self.signal.encoded_max is not None:
            parts.append(f"enc {self.signal.encoded_min}..{self.signal.encoded_max}")
        if self.signal.decode_scale_factor not in (1, 1.0):
            parts.append(f"x{self.signal.decode_scale_factor:g}")
        if self.signal.unit:
            parts.append(self.signal.unit)
        return ", ".join(parts)

    def value(self) -> Any:
        """Return the parsed value, or raise ValueError with a clear message."""
        if self.signal.type == "boolean":
            return bool(self.var.get())

        raw = str(self.var.get()).strip()
        if raw == "":
            return 0
        try:
            if self.signal.type == "float":
                return float(raw)
            # int / uint -> allow decimals in case of scaled signals
            return float(raw) if ("." in raw or "e" in raw.lower()) else int(raw, 0)
        except ValueError as exc:
            raise ValueError(
                f"'{self.signal.name or self.signal.key}': "
                f"'{raw}' is not a valid {self.signal.type}"
            ) from exc


# --------------------------------------------------------------------------- #
# Main application                                                            #
# --------------------------------------------------------------------------- #

class SparkFrameGUI(tk.Tk):
    def __init__(self, frames: SparkFrames):
        super().__init__()
        self.frames = frames
        self.title("SPARK CAN Frame Generator")
        self.geometry("980x680")
        self.minsize(820, 560)

        self._signal_inputs: Dict[str, SignalInput] = {}
        self._current_frame: Optional[Frame] = None
        self._bus: Any = None  # python-can bus, created lazily

        self._build_style()
        self._build_layout()
        self._populate_frame_list()

    # -- styling --------------------------------------------------------- #

    def _build_style(self) -> None:
        style = ttk.Style(self)
        try:
            style.theme_use("clam")
        except tk.TclError:
            pass
        style.configure("Hint.TLabel", foreground="#666")
        style.configure("Header.TLabel", font=("TkDefaultFont", 11, "bold"))
        style.configure("Mono.TLabel", font=("Courier New", 10))

    # -- layout ---------------------------------------------------------- #

    def _build_layout(self) -> None:
        # Top info bar.
        info = ttk.Label(
            self,
            text=(
                f"SPARK frames v{self.frames.frames_version}  |  "
                f"{self.frames.device_info.get('manufacturer', '?')} "
                f"{self.frames.device_info.get('deviceType', '?')}  |  "
                f"{len(self.frames.frames)} frames"
            ),
            style="Header.TLabel",
        )
        info.pack(side=tk.TOP, anchor="w", padx=10, pady=(10, 4))

        paned = ttk.PanedWindow(self, orient=tk.HORIZONTAL)
        paned.pack(fill=tk.BOTH, expand=True, padx=10, pady=(0, 10))

        # ----- Left: frame list with search ----- #
        left = ttk.Frame(paned)
        paned.add(left, weight=1)

        ttk.Label(left, text="Filter:").pack(anchor="w")
        self.search_var = tk.StringVar()
        self.search_var.trace_add("write", lambda *_: self._populate_frame_list())
        ttk.Entry(left, textvariable=self.search_var).pack(fill=tk.X, pady=(0, 6))

        list_frame = ttk.Frame(left)
        list_frame.pack(fill=tk.BOTH, expand=True)
        self.frame_list = tk.Listbox(list_frame, exportselection=False, activestyle="none")
        scroll = ttk.Scrollbar(list_frame, orient=tk.VERTICAL, command=self.frame_list.yview)
        self.frame_list.configure(yscrollcommand=scroll.set)
        self.frame_list.pack(side=tk.LEFT, fill=tk.BOTH, expand=True)
        scroll.pack(side=tk.RIGHT, fill=tk.Y)
        self.frame_list.bind("<<ListboxSelect>>", self._on_frame_selected)

        # ----- Right: signal editor + output ----- #
        right = ttk.Frame(paned)
        paned.add(right, weight=2)

        # Device id row.
        dev_row = ttk.Frame(right)
        dev_row.pack(fill=tk.X, pady=(0, 6))
        ttk.Label(dev_row, text="Device ID (0-63):").pack(side=tk.LEFT)
        self.device_id_var = tk.StringVar(value="0")
        ttk.Spinbox(
            dev_row, from_=0, to=DEVICE_ID_MAX, width=6,
            textvariable=self.device_id_var,
        ).pack(side=tk.LEFT, padx=(6, 0))

        self.frame_title = ttk.Label(right, text="Select a frame", style="Header.TLabel")
        self.frame_title.pack(anchor="w")
        self.frame_desc = ttk.Label(right, text="", style="Hint.TLabel", wraplength=560)
        self.frame_desc.pack(anchor="w", pady=(0, 6))

        # Scrollable signal area.
        sig_outer = ttk.LabelFrame(right, text="Signals")
        sig_outer.pack(fill=tk.BOTH, expand=True)
        self.sig_canvas = tk.Canvas(sig_outer, highlightthickness=0)
        sig_scroll = ttk.Scrollbar(sig_outer, orient=tk.VERTICAL, command=self.sig_canvas.yview)
        self.sig_canvas.configure(yscrollcommand=sig_scroll.set)
        sig_scroll.pack(side=tk.RIGHT, fill=tk.Y)
        self.sig_canvas.pack(side=tk.LEFT, fill=tk.BOTH, expand=True)
        self.sig_container = ttk.Frame(self.sig_canvas)
        self._sig_window = self.sig_canvas.create_window((0, 0), window=self.sig_container, anchor="nw")
        self.sig_container.bind(
            "<Configure>",
            lambda e: self.sig_canvas.configure(scrollregion=self.sig_canvas.bbox("all")),
        )
        self.sig_canvas.bind(
            "<Configure>",
            lambda e: self.sig_canvas.itemconfigure(self._sig_window, width=e.width),
        )

        # Buttons.
        btn_row = ttk.Frame(right)
        btn_row.pack(fill=tk.X, pady=6)
        ttk.Button(btn_row, text="Generate Frame", command=self._on_generate).pack(side=tk.LEFT)
        ttk.Button(btn_row, text="Copy Hex", command=self._copy_hex).pack(side=tk.LEFT, padx=6)
        self.send_btn = ttk.Button(btn_row, text="Send over CAN…", command=self._on_send)
        self.send_btn.pack(side=tk.LEFT)

        # Output area.
        out = ttk.LabelFrame(right, text="Generated frame")
        out.pack(fill=tk.X, pady=(6, 0))
        self.output = tk.Text(out, height=8, wrap="none", font=("Courier New", 10))
        self.output.pack(fill=tk.BOTH, expand=True)
        self.output.configure(state=tk.DISABLED)

        self._last_encoded: Optional[EncodedFrame] = None

    # -- frame list ------------------------------------------------------ #

    def _populate_frame_list(self) -> None:
        needle = self.search_var.get().strip().lower()
        self.frame_list.delete(0, tk.END)
        self._visible_keys: List[str] = []
        for key in sorted(self.frames.keys()):
            frame = self.frames[key]
            label = f"{key}  ({frame.name})"
            if not needle or needle in key.lower() or needle in frame.name.lower():
                self.frame_list.insert(tk.END, label)
                self._visible_keys.append(key)

    def _on_frame_selected(self, _event: Any) -> None:
        sel = self.frame_list.curselection()
        if not sel:
            return
        key = self._visible_keys[sel[0]]
        self._load_frame(key)

    def _load_frame(self, key: str) -> None:
        frame = self.frames[key]
        self._current_frame = frame

        tag = []
        if frame.periodic:
            tag.append("periodic")
        if frame.rtr:
            tag.append("RTR")
        if frame.broadcast:
            tag.append("broadcast")
        suffix = f"  [{', '.join(tag)}]" if tag else ""
        self.frame_title.config(
            text=f"{frame.name}  —  apiClass {frame.api_class}, apiIndex {frame.api_index}, "
                 f"{frame.length_bytes} bytes{suffix}"
        )
        self.frame_desc.config(text=frame.description or "")

        # Clear previous signal widgets.
        for child in self.sig_container.winfo_children():
            child.destroy()
        self._signal_inputs.clear()

        if not frame.signals:
            ttk.Label(
                self.sig_container,
                text="(this frame carries no signals — empty payload)",
                style="Hint.TLabel",
            ).grid(row=0, column=0, sticky="w", padx=6, pady=6)
            return

        # Header row.
        hdr = ("Signal", "Value", "Type / range")
        for col, text in enumerate(hdr):
            ttk.Label(self.sig_container, text=text, style="Header.TLabel").grid(
                row=0, column=col, sticky="w", padx=6, pady=(4, 2)
            )

        for i, (sig_key, signal) in enumerate(frame.signals.items(), start=1):
            ttk.Label(self.sig_container, text=signal.name or sig_key).grid(
                row=i, column=0, sticky="w", padx=6, pady=2
            )
            inp = SignalInput(self.sig_container, signal)
            inp.widget.grid(row=i, column=1, sticky="w", padx=6, pady=2)
            ttk.Label(self.sig_container, text=inp.hint(), style="Hint.TLabel").grid(
                row=i, column=2, sticky="w", padx=6, pady=2
            )
            self._signal_inputs[sig_key] = inp

        self.sig_container.columnconfigure(2, weight=1)

    # -- actions --------------------------------------------------------- #

    def _collect_values(self) -> Dict[str, Any]:
        values: Dict[str, Any] = {}
        for key, inp in self._signal_inputs.items():
            values[key] = inp.value()
        return values

    def _device_id(self) -> int:
        try:
            dev = int(str(self.device_id_var.get()).strip() or "0", 0)
        except ValueError:
            raise ValueError("Device ID must be an integer 0-63")
        if not 0 <= dev <= DEVICE_ID_MAX:
            raise ValueError(f"Device ID must be between 0 and {DEVICE_ID_MAX}")
        return dev

    def _build_current(self) -> Optional[EncodedFrame]:
        if self._current_frame is None:
            messagebox.showinfo("No frame", "Select a frame first.")
            return None
        try:
            dev = self._device_id()
            values = self._collect_values()
            encoded = self.frames.build(self._current_frame.key, device_id=dev, values=values)
        except (ValueError, KeyError) as exc:
            messagebox.showerror("Invalid input", str(exc))
            return None
        return encoded

    def _on_generate(self) -> None:
        encoded = self._build_current()
        if encoded is None:
            return
        self._last_encoded = encoded
        self._show_output(encoded)

    def _show_output(self, encoded: EncodedFrame) -> None:
        frame = self.frames[encoded.key]
        byte_lines = []
        for i, b in enumerate(encoded.data):
            byte_lines.append(f"  byte[{i}] = 0x{b:02X}  ({b:3d})  {b:08b}")

        text = (
            f"Frame         : {encoded.key}  ({frame.name})\n"
            f"Arbitration ID: 0x{encoded.arbitration_id:08X}  ({encoded.arbitration_id})\n"
            f"Extended ID   : {encoded.is_extended}\n"
            f"RTR           : {encoded.rtr}\n"
            f"DLC           : {len(encoded.data)}\n"
            f"Payload (hex) : {encoded.data.hex(' ')}\n"
            + "\n".join(byte_lines)
        )
        self.output.configure(state=tk.NORMAL)
        self.output.delete("1.0", tk.END)
        self.output.insert("1.0", text)
        self.output.configure(state=tk.DISABLED)

    def _copy_hex(self) -> None:
        if self._last_encoded is None:
            messagebox.showinfo("Nothing to copy", "Generate a frame first.")
            return
        self.clipboard_clear()
        self.clipboard_append(self._last_encoded.data.hex(" "))
        messagebox.showinfo("Copied", "Payload hex copied to clipboard.")

    def _on_send(self) -> None:
        encoded = self._build_current()
        if encoded is None:
            return
        try:
            import can  # noqa: F401
        except ImportError:
            messagebox.showerror(
                "python-can missing",
                "Sending requires python-can.\n\nInstall it with:\n    pip install python-can",
            )
            return
        self._open_send_dialog(encoded)

    def _open_send_dialog(self, encoded: EncodedFrame) -> None:
        import can

        dlg = tk.Toplevel(self)
        dlg.title("Send over CAN")
        dlg.transient(self)
        dlg.grab_set()

        ttk.Label(dlg, text="Interface:").grid(row=0, column=0, sticky="w", padx=8, pady=6)
        iface_var = tk.StringVar(value="socketcan")
        ttk.Entry(dlg, textvariable=iface_var, width=24).grid(row=0, column=1, padx=8, pady=6)

        ttk.Label(dlg, text="Channel:").grid(row=1, column=0, sticky="w", padx=8, pady=6)
        chan_var = tk.StringVar(value="can0")
        ttk.Entry(dlg, textvariable=chan_var, width=24).grid(row=1, column=1, padx=8, pady=6)

        ttk.Label(
            dlg,
            text=f"Will send 0x{encoded.arbitration_id:08X}  [{encoded.data.hex(' ')}]",
            style="Hint.TLabel",
        ).grid(row=2, column=0, columnspan=2, sticky="w", padx=8, pady=(0, 6))

        def do_send() -> None:
            try:
                bus = can.Bus(interface=iface_var.get().strip(), channel=chan_var.get().strip())
                try:
                    bus.send(encoded.to_can_message())
                finally:
                    bus.shutdown()
            except Exception as exc:  # noqa: BLE001 - surface any backend error
                messagebox.showerror("Send failed", str(exc), parent=dlg)
                return
            messagebox.showinfo("Sent", "Frame transmitted.", parent=dlg)
            dlg.destroy()

        btns = ttk.Frame(dlg)
        btns.grid(row=3, column=0, columnspan=2, pady=8)
        ttk.Button(btns, text="Send", command=do_send).pack(side=tk.LEFT, padx=4)
        ttk.Button(btns, text="Cancel", command=dlg.destroy).pack(side=tk.LEFT, padx=4)


def main() -> None:
    try:
        frames = SparkFrames.load()
    except FileNotFoundError:
        root = tk.Tk()
        root.withdraw()
        messagebox.showerror(
            "Spec not found",
            "Could not find 'spark-frames-2.1.0' next to this script.",
        )
        return
    app = SparkFrameGUI(frames)
    app.mainloop()


if __name__ == "__main__":
    main()

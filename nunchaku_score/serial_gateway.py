"""Optional pyserial worker for the Gateway binary stream."""

from __future__ import annotations

import threading
from collections.abc import Callable
from typing import Any

from .protocol import FrameDecoder, GatewayFrame


class SerialUnavailable(RuntimeError):
    pass


class SerialGatewayWorker:
    def __init__(self, on_frame: Callable[[GatewayFrame], None], on_error: Callable[[str], None]) -> None:
        self._on_frame = on_frame
        self._on_error = on_error
        self._stop = threading.Event()
        self._thread: threading.Thread | None = None
        self._serial: Any = None
        self.port: str | None = None
        self.baud: int | None = None
        self.last_error: str | None = None
        self.frames_received = 0
        self._state_lock = threading.RLock()

    @staticmethod
    def available_ports() -> list[dict[str, str]]:
        try:
            from serial.tools import list_ports
        except ImportError:
            return []
        return [
            {"device": item.device, "description": item.description or item.device}
            for item in list_ports.comports()
        ]

    @property
    def connected(self) -> bool:
        with self._state_lock:
            return self._serial is not None and bool(getattr(self._serial, "is_open", False))

    def connect(self, port: str, baud: int) -> None:
        self.disconnect()
        try:
            import serial
        except ImportError as error:
            raise SerialUnavailable("Chưa có pyserial. Chạy: pip install -r requirements.txt") from error
        try:
            serial_handle = serial.Serial(port=port, baudrate=baud, timeout=0.15)
        except Exception as error:  # pyserial exposes platform-specific errors
            raise SerialUnavailable(str(error)) from error
        with self._state_lock:
            self._serial = serial_handle
            self.port = port
            self.baud = baud
            self.last_error = None
            self._stop.clear()
            self._thread = threading.Thread(target=self._run, name="gateway-serial", daemon=True)
            self._thread.start()

    def disconnect(self) -> None:
        self._stop.set()
        thread = self._thread
        if thread and thread.is_alive():
            thread.join(timeout=0.5)
        with self._state_lock:
            if self._serial is not None:
                try:
                    self._serial.close()
                except Exception:
                    pass
            self._serial = None
            self._thread = None

    def _run(self) -> None:
        decoder = FrameDecoder()
        try:
            while not self._stop.is_set():
                with self._state_lock:
                    serial_handle = self._serial
                if serial_handle is None:
                    break
                data = serial_handle.read(1024)
                if not data:
                    continue
                for frame in decoder.feed(data):
                    self.frames_received += 1
                    self._on_frame(frame)
        except Exception as error:
            self.last_error = str(error)
            self._on_error(self.last_error)
        finally:
            with self._state_lock:
                if self._serial is not None:
                    try:
                        self._serial.close()
                    except Exception:
                        pass
                self._serial = None

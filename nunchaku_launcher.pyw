"""Desktop launcher for the local Nunchaku scoring console."""

from __future__ import annotations

import json
import subprocess
import sys
import time
import tkinter as tk
import webbrowser
from pathlib import Path
from tkinter import ttk
from urllib.error import URLError
from urllib.request import Request, urlopen


ROOT = Path(__file__).resolve().parent
APP_URL = "http://127.0.0.1:8765"
STATUS_URL = f"{APP_URL}/api/status"
CLOSE_URL = f"{APP_URL}/api/project/close"
PORTS_URL = f"{APP_URL}/api/ports"
CONNECT_URL = f"{APP_URL}/api/serial/connect"
STARTUP_TIMEOUT_SECONDS = 8.0
REFRESH_INTERVAL_MS = 1_000


def request_json(url: str, *, method: str = "GET", payload: dict[str, object] | None = None) -> dict[str, object]:
    data = json.dumps(payload or {}).encode("utf-8") if method != "GET" else None
    headers = {"Content-Type": "application/json"} if data is not None else {}
    request = Request(url, data=data, headers=headers, method=method)
    with urlopen(request, timeout=0.8) as response:  # noqa: S310 - localhost only
        content = json.loads(response.read().decode("utf-8"))
    if not isinstance(content, dict):
        raise ValueError("Phản hồi từ ứng dụng không hợp lệ")
    return content


def sensor_label(sensor: object) -> str:
    if not isinstance(sensor, dict):
        return "Chưa có tín hiệu"
    status = str(sensor.get("status", "offline")).upper()
    age = sensor.get("last_seen_ago_ms")
    if age is None:
        return status
    return f"{status} · {age} ms"


class NunchakuLauncher(tk.Tk):
    def __init__(self) -> None:
        super().__init__()
        self.title("Nunchaku Launcher")
        self.geometry("560x410")
        self.minsize(520, 380)
        self.configure(bg="#0b1020")
        self._starting_until = 0.0
        self._configure_style()
        self._build_ui()
        self.protocol("WM_DELETE_WINDOW", self.destroy)
        self.after(100, self.refresh_status)

    def _configure_style(self) -> None:
        style = ttk.Style(self)
        style.theme_use("clam")
        style.configure("App.TFrame", background="#0b1020")
        style.configure("Card.TFrame", background="#151d31")
        style.configure("Title.TLabel", background="#0b1020", foreground="#f4f7ff", font=("Segoe UI", 18, "bold"))
        style.configure("Subtle.TLabel", background="#0b1020", foreground="#97a7c8", font=("Segoe UI", 9))
        style.configure("State.TLabel", background="#151d31", foreground="#f4f7ff", font=("Segoe UI", 12, "bold"))
        style.configure("Meta.TLabel", background="#151d31", foreground="#a8b7d1", font=("Segoe UI", 9))
        style.configure("Sensor.TLabel", background="#151d31", foreground="#d6e0f3", font=("Segoe UI", 10, "bold"))
        style.configure("Primary.TButton", padding=(14, 9), font=("Segoe UI", 10, "bold"), background="#42d7a4")
        style.map("Primary.TButton", background=[("active", "#56e4b5")], foreground=[("!disabled", "#062116")])
        style.configure("Secondary.TButton", padding=(14, 9), font=("Segoe UI", 10, "bold"), background="#263452", foreground="#f4f7ff")
        style.map("Secondary.TButton", background=[("active", "#334362")])
        style.configure("Danger.TButton", padding=(14, 9), font=("Segoe UI", 10, "bold"), background="#d65f67", foreground="#25080b")
        style.map("Danger.TButton", background=[("active", "#ec7078")])

    def _build_ui(self) -> None:
        root = ttk.Frame(self, style="App.TFrame", padding=26)
        root.pack(fill="both", expand=True)

        heading = ttk.Frame(root, style="App.TFrame")
        heading.pack(fill="x")
        ttk.Label(heading, text="Nunchaku Launcher", style="Title.TLabel").pack(anchor="w")
        ttk.Label(heading, text="Điều khiển dự án cục bộ", style="Subtle.TLabel").pack(anchor="w", pady=(3, 20))

        status_card = ttk.Frame(root, style="Card.TFrame", padding=18)
        status_card.pack(fill="x")
        self.server_state = ttk.Label(status_card, text="ĐANG KIỂM TRA", style="State.TLabel")
        self.server_state.pack(anchor="w")
        self.server_meta = ttk.Label(status_card, text="Chưa kết nối với dịch vụ", style="Meta.TLabel")
        self.server_meta.pack(anchor="w", pady=(4, 15))

        sensors = ttk.Frame(status_card, style="Card.TFrame")
        sensors.pack(fill="x")
        sensors.columnconfigure((0, 1), weight=1)
        red = ttk.Frame(sensors, style="Card.TFrame")
        red.grid(row=0, column=0, sticky="ew", padx=(0, 10))
        ttk.Label(red, text="CẢM BIẾN ĐỎ", style="Meta.TLabel").pack(anchor="w")
        self.red_sensor = ttk.Label(red, text="Chưa có tín hiệu", style="Sensor.TLabel")
        self.red_sensor.pack(anchor="w", pady=(3, 0))
        blue = ttk.Frame(sensors, style="Card.TFrame")
        blue.grid(row=0, column=1, sticky="ew")
        ttk.Label(blue, text="CẢM BIẾN XANH", style="Meta.TLabel").pack(anchor="w")
        self.blue_sensor = ttk.Label(blue, text="Chưa có tín hiệu", style="Sensor.TLabel")
        self.blue_sensor.pack(anchor="w", pady=(3, 0))

        actions = ttk.Frame(root, style="App.TFrame")
        actions.pack(fill="x", pady=(22, 10))
        actions.columnconfigure((0, 1, 2), weight=1)
        ttk.Button(actions, text="Khởi động dự án", style="Primary.TButton", command=self.start_project).grid(
            row=0, column=0, sticky="ew", padx=(0, 6)
        )
        ttk.Button(actions, text="Mở bảng điểm", style="Secondary.TButton", command=self.open_console).grid(
            row=0, column=1, sticky="ew", padx=6
        )
        ttk.Button(actions, text="Dừng dự án", style="Danger.TButton", command=self.stop_project).grid(
            row=0, column=2, sticky="ew", padx=(6, 0)
        )

        ttk.Button(root, text="Làm mới trạng thái", style="Secondary.TButton", command=self.refresh_status).pack(anchor="e")
        self.notice = ttk.Label(root, text="", style="Subtle.TLabel", wraplength=500, justify="left")
        self.notice.pack(fill="x", pady=(13, 0))

    def start_project(self) -> None:
        status = self._fetch_status()
        if status is not None:
            status = self._ensure_gateway(status)
            self.notice.configure(text="Dự án đang chạy.")
            self._render_status(status)
            self.open_console()
            return

        log_path = ROOT / "data" / "launcher-server.log"
        try:
            with log_path.open("ab", buffering=0) as log_file:
                subprocess.Popen(
                    [sys.executable, "-u", "app.py"],
                    cwd=ROOT,
                    stdout=log_file,
                    stderr=subprocess.STDOUT,
                    creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
                )
        except OSError as error:
            self.notice.configure(text=f"Không thể khởi động: {error}")
            return

        self._starting_until = time.monotonic() + STARTUP_TIMEOUT_SECONDS
        self.notice.configure(text="Đang khởi động dịch vụ cục bộ...")
        self.after(200, self._wait_for_startup)

    def _wait_for_startup(self) -> None:
        status = self._fetch_status()
        if status is not None:
            status = self._ensure_gateway(status)
            self._render_status(status)
            self.notice.configure(text="Dự án đã sẵn sàng.")
            self.open_console()
            return
        if time.monotonic() < self._starting_until:
            self.after(200, self._wait_for_startup)
            return
        self._render_stopped("Không thể khởi động. Xem data/launcher-server.log để biết chi tiết.")

    def stop_project(self) -> None:
        if self._fetch_status() is None:
            self._render_stopped("Dự án đã dừng.")
            return
        try:
            request_json(CLOSE_URL, method="POST")
        except (OSError, ValueError, URLError) as error:
            self.notice.configure(text=f"Không thể dừng dự án: {error}")
            return
        self.notice.configure(text="Đang dừng dự án và giải phóng Gateway...")
        self.after(400, self.refresh_status)

    def open_console(self) -> None:
        if self._fetch_status() is None:
            self.notice.configure(text="Dự án chưa chạy. Chọn Khởi động dự án trước.")
            return
        webbrowser.open(f"{APP_URL}/")

    def refresh_status(self) -> None:
        status = self._fetch_status()
        if status is None:
            self._render_stopped("Dự án chưa chạy.")
        else:
            status = self._ensure_gateway(status)
            self._render_status(status)
        self.after(REFRESH_INTERVAL_MS, self.refresh_status)

    def _ensure_gateway(self, status: dict[str, object]) -> dict[str, object]:
        serial = status.get("serial")
        if isinstance(serial, dict) and serial.get("connected"):
            return status
        try:
            port_data = request_json(PORTS_URL)
            ports = port_data.get("ports", [])
            if not isinstance(ports, list):
                return status
            gateway = next(
                (
                    port
                    for port in ports
                    if isinstance(port, dict)
                    and (str(port.get("device", "")).upper() == "COM8" or "CP210" in str(port.get("description", "")))
                ),
                None,
            )
            if not isinstance(gateway, dict):
                return status
            return request_json(
                CONNECT_URL,
                method="POST",
                payload={"port": str(gateway.get("device", "COM8")), "baud": 921600},
            )
        except (OSError, ValueError, URLError):
            return status

    @staticmethod
    def _fetch_status() -> dict[str, object] | None:
        try:
            return request_json(STATUS_URL)
        except (OSError, ValueError, URLError):
            return None

    def _render_status(self, status: dict[str, object]) -> None:
        serial = status.get("serial", {})
        sensors = status.get("sensors", {})
        if not isinstance(serial, dict):
            serial = {}
        if not isinstance(sensors, dict):
            sensors = {}
        connected = bool(serial.get("connected"))
        phase = str(status.get("phase", "setup")).upper()
        self.server_state.configure(text=f"ĐANG CHẠY · {phase}")
        if connected:
            frames = int(serial.get("frames_received", 0) or 0)
            suffix = " · chưa nhận frame radio" if frames == 0 else f" · {frames} frame"
            self.server_meta.configure(text=f"Gateway {serial.get('port')}{suffix}")
        else:
            self.server_meta.configure(text="Dịch vụ đang chạy · Gateway chưa kết nối")
        self.red_sensor.configure(text=sensor_label(sensors.get("red")))
        self.blue_sensor.configure(text=sensor_label(sensors.get("blue")))

    def _render_stopped(self, message: str) -> None:
        self.server_state.configure(text="DỰ ÁN ĐANG DỪNG")
        self.server_meta.configure(text="Chưa có dịch vụ cục bộ")
        self.red_sensor.configure(text="Chưa có tín hiệu")
        self.blue_sensor.configure(text="Chưa có tín hiệu")
        self.notice.configure(text=message)


if __name__ == "__main__":
    NunchakuLauncher().mainloop()

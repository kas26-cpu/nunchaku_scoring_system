"""Run the Nunchaku laptop scoring console locally.

Usage:
    python app.py --open

The server deliberately binds to 127.0.0.1: no scoring controls are exposed
to the local network.  The UI needs only a modern browser; pyserial is optional
until a physical Gateway is connected.
"""

from __future__ import annotations

import argparse
import json
import mimetypes
import sys
import threading
import time
import webbrowser
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import unquote, urlparse

from nunchaku_score.serial_gateway import SerialUnavailable
from nunchaku_score.service import MatchService


ROOT = Path(__file__).resolve().parent
WEB_ROOT = ROOT / "web"


class NunchakuServer(ThreadingHTTPServer):
    daemon_threads = True

    def __init__(self, address: tuple[str, int], service: MatchService) -> None:
        super().__init__(address, NunchakuHandler)
        self.service = service
        self._shutdown_requested = False
        self._shutdown_lock = threading.Lock()

    def request_shutdown(self) -> None:
        """Stop after the active HTTP response has reached the operator UI."""

        with self._shutdown_lock:
            if self._shutdown_requested:
                return
            self._shutdown_requested = True
        threading.Thread(target=self._shutdown_after_response, daemon=True).start()

    def _shutdown_after_response(self) -> None:
        time.sleep(0.1)
        self.shutdown()


class NunchakuHandler(BaseHTTPRequestHandler):
    server: NunchakuServer

    def log_message(self, _format: str, *_args: object) -> None:
        # Browser polling is intentionally quiet; errors are returned as JSON.
        return

    def do_GET(self) -> None:  # noqa: N802 - HTTP handler API
        path = urlparse(self.path).path
        if path == "/api/status":
            self._json(HTTPStatus.OK, self.server.service.status())
            return
        if path == "/api/ports":
            self._json(HTTPStatus.OK, {"ports": self.server.service.ports()})
            return
        if path == "/api/athletes/template.csv":
            body = (
                "match_number,corner,athlete_name,club_name\r\n"
                "1,Red,Nguyen Van A,CLB Sao Mai\r\n"
                "1,Blue,Tran Thi B,CLB Hoa Binh\r\n"
                "2,Red,Le Van C,CLB Tre Viet\r\n"
                "2,Blue,Pham Thi D,CLB Hoa Sen\r\n"
            ).encode("utf-8-sig")
            self._send_bytes(body, "text/csv; charset=utf-8", "athletes_template.csv")
            return
        if path.startswith("/exports/"):
            self._serve_export(path.removeprefix("/exports/"))
            return
        self._serve_static(path)

    def do_POST(self) -> None:  # noqa: N802 - HTTP handler API
        path = urlparse(self.path).path
        payload = self._read_json()
        if payload is None:
            return
        try:
            if path.startswith("/api/action/"):
                name = path.removeprefix("/api/action/")
                self._json(HTTPStatus.OK, self.server.service.action(name, payload))
            elif path == "/api/serial/connect":
                self.server.service.connect_serial(str(payload["port"]), int(payload.get("baud", 921600)))
                self._json(HTTPStatus.OK, self.server.service.status())
            elif path == "/api/serial/disconnect":
                self.server.service.disconnect_serial()
                self._json(HTTPStatus.OK, self.server.service.status())
            elif path == "/api/export":
                name = self.server.service.export()
                self._json(HTTPStatus.OK, {"download": f"/exports/{name}"})
            elif path == "/api/athletes/import":
                self._json(
                    HTTPStatus.OK,
                    self.server.service.import_athletes_csv(str(payload.get("csv", ""))),
                )
            elif path == "/api/project/close":
                self._json(HTTPStatus.ACCEPTED, {"closing": True})
                self.server.request_shutdown()
            else:
                self._json(HTTPStatus.NOT_FOUND, {"error": "Unknown API endpoint"})
        except (KeyError, TypeError, ValueError, SerialUnavailable) as error:
            self._json(HTTPStatus.BAD_REQUEST, {"error": str(error)})
        except Exception as error:  # Keep the server usable and report a concise error to the operator.
            self._json(HTTPStatus.INTERNAL_SERVER_ERROR, {"error": f"Unexpected server error: {error}"})

    def _read_json(self) -> dict[str, object] | None:
        try:
            length = int(self.headers.get("Content-Length", "0"))
            if length > 100_000:
                raise ValueError("Payload too large")
            raw = self.rfile.read(length) if length else b"{}"
            decoded = json.loads(raw.decode("utf-8"))
            if not isinstance(decoded, dict):
                raise ValueError("JSON body must be an object")
            return decoded
        except (UnicodeDecodeError, json.JSONDecodeError, ValueError) as error:
            self._json(HTTPStatus.BAD_REQUEST, {"error": str(error)})
            return None

    def _json(self, status: HTTPStatus, payload: object) -> None:
        body = json.dumps(payload, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(body)

    def _serve_static(self, requested_path: str) -> None:
        relative = "index.html" if requested_path in ("", "/") else requested_path.lstrip("/")
        try:
            path = (WEB_ROOT / unquote(relative)).resolve()
            path.relative_to(WEB_ROOT.resolve())
        except ValueError:
            self.send_error(HTTPStatus.NOT_FOUND)
            return
        if not path.is_file():
            self.send_error(HTTPStatus.NOT_FOUND)
            return
        self._send_file(path)

    def _serve_export(self, requested_name: str) -> None:
        if Path(requested_name).name != requested_name:
            self.send_error(HTTPStatus.NOT_FOUND)
            return
        path = self.server.service.store.export_dir / requested_name
        if not path.is_file():
            self.send_error(HTTPStatus.NOT_FOUND)
            return
        self._send_file(path, download=True)

    def _send_file(self, path: Path, *, download: bool = False) -> None:
        body = path.read_bytes()
        content_type = mimetypes.guess_type(path.name)[0] or "application/octet-stream"
        self._send_bytes(body, content_type, path.name if download else None)

    def _send_bytes(self, body: bytes, content_type: str, download_name: str | None = None) -> None:
        self.send_response(HTTPStatus.OK)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        if download_name:
            self.send_header("Content-Disposition", f'attachment; filename="{download_name}"')
        self.end_headers()
        self.wfile.write(body)


def main() -> int:
    parser = argparse.ArgumentParser(description="Nunchaku local scoring console")
    parser.add_argument("--host", default="127.0.0.1", help="Default: 127.0.0.1 (local only)")
    parser.add_argument("--port", default=8765, type=int, help="Default: 8765")
    parser.add_argument("--open", action="store_true", help="Open the operator console in the default browser")
    args = parser.parse_args()

    service = MatchService(ROOT / "data")
    server = NunchakuServer((args.host, args.port), service)
    address = f"http://{args.host}:{args.port}/"
    print(f"Nunchaku Score Console: {address}")
    print("Press Ctrl+C to stop. Install pyserial only when connecting the ESP32 Gateway.")

    if args.open:
        webbrowser.open(address)

    try:
        server.serve_forever(poll_interval=0.25)
    except KeyboardInterrupt:
        print("\nStopping Nunchaku Score Console.")
    finally:
        service.close()
        server.server_close()
    return 0


if __name__ == "__main__":
    sys.exit(main())

"""Application service joining transport, scoring engine, device health and storage."""

from __future__ import annotations

import base64
import csv
import io
import json
import threading
import time
import unicodedata
from collections import deque
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from .protocol import (
    AttackType,
    DeviceType,
    FLAG_CLOCK_SYNCED,
    GatewayFrame,
    MessageType,
    PacketError,
    Team,
    decode_legacy_sensor_telemetry,
    decode_referee_event,
    decode_sensor_raw,
    parse_packet,
)
from .scoring import MatchPhase, ScoringConfig, ScoringEngine, team_name
from .serial_gateway import SerialGatewayWorker, SerialUnavailable
from .storage import AuditStore


def now_ms() -> float:
    return time.monotonic() * 1000.0


BATTERY_SOC_CURVE: tuple[tuple[int, int], ...] = (
    (3300, 0),
    (3600, 5),
    (3700, 10),
    (3750, 20),
    (3800, 30),
    (3850, 45),
    (3900, 60),
    (3950, 70),
    (4000, 80),
    (4100, 90),
    (4200, 100),
)
TELEMETRY_HISTORY_LIMIT = 180
TELEMETRY_MIN_INTERVAL_MS = 100.0
MAX_SYNCED_SENSOR_TRANSPORT_US = 50_000
ENGINE_TICK_INTERVAL_SECONDS = 0.02


def battery_percent_1s_lipo(battery_mv: int | None) -> int | None:
    """Estimate a one-cell LiPo state of charge from its resting voltage."""

    if battery_mv is None:
        return None
    if battery_mv <= BATTERY_SOC_CURVE[0][0]:
        return 0
    if battery_mv >= BATTERY_SOC_CURVE[-1][0]:
        return 100
    for (lower_mv, lower_percent), (upper_mv, upper_percent) in zip(BATTERY_SOC_CURVE, BATTERY_SOC_CURVE[1:]):
        if battery_mv <= upper_mv:
            fraction = (battery_mv - lower_mv) / (upper_mv - lower_mv)
            return round(lower_percent + fraction * (upper_percent - lower_percent))
    return 100


@dataclass
class DeviceStatus:
    key: str
    label: str
    device_type: str
    team: int | None = None
    controller_id: int | None = None
    mac: str | None = None
    rssi: int | None = None
    last_seen_ms: float | None = None
    battery_mv: int | None = None
    packet_count: int = 0
    errors: list[str] = field(default_factory=list)

    def public(self, now: float) -> dict[str, Any]:
        age = None if self.last_seen_ms is None else max(0, round(now - self.last_seen_ms))
        online = age is not None and age <= 3_000
        return {
            "key": self.key,
            "label": self.label,
            "device_type": self.device_type,
            "team": self.team,
            "controller_id": self.controller_id,
            "mac": self.mac,
            "rssi": self.rssi,
            "last_seen_ago_ms": age,
            "battery_mv": self.battery_mv,
            "battery_percent": battery_percent_1s_lipo(self.battery_mv),
            "packet_count": self.packet_count,
            "status": "online" if online else "offline",
            "errors": self.errors[-3:],
        }


class MatchService:
    def __init__(self, data_dir: Path) -> None:
        self.lock = threading.RLock()
        self.engine = ScoringEngine()
        self.store = AuditStore(data_dir)
        self.roster_path = data_dir / "athletes.json"
        self.roster: dict[int, dict[Team, tuple[str, str]]] = {}
        self._load_roster()
        if self.roster:
            self._apply_roster_match(min(self.roster), persist=False)
        self._persisted_decision_ids: set[str] = set()
        self._seen_packets: set[tuple[str, int, int, int]] = set()
        self._seen_packet_order: list[tuple[str, int, int, int]] = []
        # The Gateway timestamps every envelope at ESP-NOW reception.  Map its
        # 32-bit microsecond clock into the laptop's monotonic time domain so
        # two impacts are compared by Gateway receive time—not Serial arrival
        # order. The mapping also survives the normal ~71 minute uint32 wrap.
        self._gateway_last_raw_us: int | None = None
        self._gateway_epoch_us = 0
        self._gateway_origin_us: int | None = None
        self._gateway_host_origin_ms: float | None = None
        self._simulated_sensors_until_ms = 0.0
        self._sensor_telemetry: dict[Team, deque[dict[str, float]]] = {
            Team.RED: deque(maxlen=TELEMETRY_HISTORY_LIMIT),
            Team.BLUE: deque(maxlen=TELEMETRY_HISTORY_LIMIT),
        }
        self.transport_errors: list[str] = []
        self.devices: dict[str, DeviceStatus] = {}
        self._build_expected_devices()
        self.serial = SerialGatewayWorker(self.ingest_frame, self._serial_error)
        self._engine_scheduler_stop = threading.Event()
        self._engine_scheduler_thread = threading.Thread(
            target=self._run_engine_scheduler,
            name="scoring-scheduler",
            daemon=True,
        )
        self._engine_scheduler_thread.start()

    def _build_expected_devices(self) -> None:
        self.devices["sensor-red"] = DeviceStatus("sensor-red", "Cảm biến Đỏ", "sensor", team=int(Team.RED))
        self.devices["sensor-blue"] = DeviceStatus("sensor-blue", "Cảm biến Xanh", "sensor", team=int(Team.BLUE))
        for controller_id in range(1, 5):
            key = f"remote-{controller_id}"
            self.devices[key] = DeviceStatus(key, f"Remote trọng tài {controller_id}", "remote", controller_id=controller_id)

    def _run_engine_scheduler(self) -> None:
        """Resolve expired exchanges even when no browser is polling status."""

        while not self._engine_scheduler_stop.wait(ENGINE_TICK_INTERVAL_SECONDS):
            with self.lock:
                self._advance_engine(now_ms())

    def _advance_engine(self, timestamp: float) -> None:
        phase_before = self.engine.phase
        self.engine.tick(timestamp)
        if phase_before != MatchPhase.FINISHED and self.engine.phase == MatchPhase.FINISHED:
            self.store.mark_finished()
        self._persist_decisions()

    # ---- Input ----------------------------------------------------------

    def ingest_frame(self, frame: GatewayFrame) -> None:
        with self.lock:
            host_received_ms = now_ms()
            timestamp = self._gateway_time_ms(frame.gateway_rx_us, host_received_ms)
            try:
                packet = parse_packet(frame.packet)
            except PacketError as error:
                self._transport_error(f"Bỏ gói radio: {error}")
                return

            packet_key = (frame.source_mac_text, packet.boot_id, packet.sequence, packet.protocol_version)
            if packet_key in self._seen_packets:
                return
            self._remember_packet(packet_key)
            self.store.record_packet(
                {
                    "received_monotonic_ms": round(timestamp, 3),
                    "host_received_monotonic_ms": round(host_received_ms, 3),
                    "gateway_rx_us": frame.gateway_rx_us,
                    "source_mac": frame.source_mac_text,
                    "rssi": frame.rssi,
                    "packet_base64": base64.b64encode(frame.packet).decode("ascii"),
                }
            )

            try:
                if packet.device_type == DeviceType.SENSOR:
                    self._ingest_sensor(packet, frame, timestamp)
                elif packet.device_type == DeviceType.REFEREE_CONTROLLER:
                    self._ingest_referee(packet, frame, timestamp)
                else:
                    self._touch_unknown(packet.device_id, frame, timestamp)
            except PacketError as error:
                self._transport_error(f"Gói hợp lệ nhưng payload không đọc được: {error}")
            self._persist_decisions()

    def _ingest_sensor(self, packet: Any, frame: GatewayFrame, timestamp: float) -> None:
        team = packet.team if packet.team in (Team.RED, Team.BLUE) else Team.NONE
        if team == Team.NONE:
            raise PacketError("Sensor packet is missing a valid wearer team")
        key = "sensor-red" if team == Team.RED else "sensor-blue"
        device = self.devices[key]
        self._touch_device(device, frame, timestamp)
        if packet.protocol_version == 2 and packet.message_type == MessageType.SENSOR_RAW_BATCH:
            batch = decode_sensor_raw(packet)
            device.battery_mv = batch.battery_mv
            packet_flags = packet.flags | batch.sensor_flags
            clock_claimed = bool(packet_flags & FLAG_CLOCK_SYNCED)
            capture_time_ms = self._synced_capture_time_ms(packet, batch, frame, timestamp) if clock_claimed else None
            clock_synced = clock_claimed and capture_time_ms is not None
            self.engine.ingest_raw_samples(
                team,
                batch.samples,
                sample_period_us=batch.sample_period_us,
                now_ms=capture_time_ms if capture_time_ms is not None else timestamp,
                received_at_ms=timestamp,
                flags=packet_flags,
                clock_synced=clock_synced,
            )
            # Graphing is diagnostic only. Use the host arrival clock so the
            # line remains monotonic when the Gateway's wrapping clock is
            # re-anchored after a reset; scoring continues to use `timestamp`.
            self._record_sensor_telemetry(team, now_ms(), self.engine.sensors[team].last_metrics)
        elif packet.protocol_version == 1:
            telemetry = decode_legacy_sensor_telemetry(packet)
            self.engine.register_sensor_seen(
                team, now_ms=timestamp, raw=False, flags=packet.flags, clock_synced=False
            )
            self.engine.sensors[team].last_metrics = {
                "gyro_dps": float(telemetry["gyro_total"]),
                "delta_g": float(telemetry["jerk"]),
            }
        elif packet.protocol_version == 2 and packet.message_type == MessageType.HEARTBEAT:
            # A v2 heartbeat proves the radio path but deliberately does not
            # qualify a sensor for auto scoring: only recent raw samples do.
            device.battery_mv = int.from_bytes(packet.payload[1:3], "little") or None
            self.engine.register_sensor_seen(
                team,
                now_ms=timestamp,
                raw=False,
                flags=packet.flags,
                clock_synced=bool(packet.flags & FLAG_CLOCK_SYNCED),
            )

    def _record_sensor_telemetry(self, team: Team, timestamp: float, metrics: dict[str, float]) -> None:
        if team not in self._sensor_telemetry or not metrics:
            return
        point = {
            "at_ms": round(timestamp),
            "accel_g": round(float(metrics.get("accel_g", 0.0)), 3),
            "delta_g": round(float(metrics.get("delta_g", 0.0)), 3),
            "gyro_dps": round(float(metrics.get("gyro_dps", 0.0)), 1),
        }
        history = self._sensor_telemetry[team]
        if history and timestamp - history[-1]["at_ms"] < TELEMETRY_MIN_INTERVAL_MS:
            history[-1] = point
        else:
            history.append(point)

    @staticmethod
    def _signed_u32_delta(later_us: int, earlier_us: int) -> int:
        delta = (later_us - earlier_us) & 0xFFFFFFFF
        return delta if delta < 0x80000000 else delta - 0x100000000

    def _synced_capture_time_ms(self, packet: Any, batch: Any, frame: GatewayFrame, received_ms: float) -> float | None:
        """Map the final raw sample's Gateway-aligned timestamp to host time."""

        last_sample_us = (packet.source_time_us + (len(batch.samples) - 1) * batch.sample_period_us) & 0xFFFFFFFF
        transport_us = self._signed_u32_delta(frame.gateway_rx_us, last_sample_us)
        # Radio plus queue transit should be tiny. Refuse stale/implausible
        # estimates rather than making an exact-timing claim from bad data.
        if not 0 <= transport_us <= MAX_SYNCED_SENSOR_TRANSPORT_US:
            return None
        return received_ms - transport_us / 1000.0

    def _ingest_referee(self, packet: Any, frame: GatewayFrame, timestamp: float) -> None:
        if packet.message_type == MessageType.HEARTBEAT:
            controller_id = packet.device_id or packet.payload[0]
            key = f"remote-{controller_id}"
            if key not in self.devices:
                raise PacketError(f"Unexpected referee controller id {controller_id}")
            device = self.devices[key]
            self._touch_device(device, frame, timestamp)
            # v2 heartbeat convention: payload[1:3] is battery millivolts.
            if packet.protocol_version == 2:
                device.battery_mv = int.from_bytes(packet.payload[1:3], "little") or None
            return
        event = decode_referee_event(packet)
        key = f"remote-{event.controller_id}"
        if key not in self.devices:
            raise PacketError(f"Unexpected referee controller id {event.controller_id}")
        device = self.devices[key]
        self._touch_device(device, frame, timestamp)
        device.battery_mv = event.battery_mv
        self.engine.ingest_referee_vote(
            event.controller_id,
            Team(event.target_team),
            AttackType(event.attack),
            event.event_id,
            boot_id=packet.boot_id,
            pressed=event.pressed,
            now_ms=timestamp,
        )

    def _touch_unknown(self, device_id: int, frame: GatewayFrame, timestamp: float) -> None:
        key = f"unknown-{device_id or frame.source_mac_text.replace(':', '')}"
        device = self.devices.setdefault(key, DeviceStatus(key, "Thiết bị chưa đăng ký", "unknown"))
        self._touch_device(device, frame, timestamp)

    def _touch_device(self, device: DeviceStatus, frame: GatewayFrame, timestamp: float) -> None:
        device.last_seen_ms = timestamp
        device.mac = frame.source_mac_text
        device.rssi = frame.rssi
        device.packet_count += 1

    def _remember_packet(self, key: tuple[str, int, int, int]) -> None:
        if len(self._seen_packet_order) >= 2_000:
            oldest = self._seen_packet_order.pop(0)
            self._seen_packets.discard(oldest)
        self._seen_packet_order.append(key)
        self._seen_packets.add(key)

    def _gateway_time_ms(self, raw_us: int, host_received_ms: float) -> float:
        """Convert a gateway `micros()` timestamp to a monotonic host timeline."""

        if self._gateway_last_raw_us is not None:
            # A large backwards step is the uint32 micros wrap. Small
            # backwards steps are an out-of-order Serial frame; retain its
            # previous epoch and let the score engine's safety window absorb it.
            if raw_us < self._gateway_last_raw_us:
                backwards = self._gateway_last_raw_us - raw_us
                if backwards > 0x80000000:
                    self._gateway_epoch_us += 1 << 32
                elif backwards > 1_000_000:
                    # Gateway restart: re-anchor rather than treating new
                    # packets as very old. Normal FIFO reordering is far
                    # below one second at the configured serial rate.
                    self._gateway_epoch_us = 0
                    self._gateway_origin_us = raw_us
                    self._gateway_host_origin_ms = host_received_ms
                    self._gateway_last_raw_us = raw_us
                    return host_received_ms
        unwrapped_us = self._gateway_epoch_us + raw_us
        if self._gateway_origin_us is None:
            self._gateway_origin_us = unwrapped_us
            self._gateway_host_origin_ms = host_received_ms
        if self._gateway_last_raw_us is None or raw_us >= self._gateway_last_raw_us:
            self._gateway_last_raw_us = raw_us
        assert self._gateway_host_origin_ms is not None and self._gateway_origin_us is not None
        return self._gateway_host_origin_ms + (unwrapped_us - self._gateway_origin_us) / 1000.0

    def _serial_error(self, error: str) -> None:
        with self.lock:
            self._transport_error(f"Serial: {error}")

    def _transport_error(self, error: str) -> None:
        self.transport_errors.append(error)
        del self.transport_errors[:-8]

    # ---- Athlete roster -------------------------------------------------

    @staticmethod
    def _normalise_csv_label(value: str) -> str:
        vietnamese_safe = value.replace("đ", "d").replace("Đ", "D")
        folded = unicodedata.normalize("NFKD", vietnamese_safe).encode("ascii", "ignore").decode("ascii")
        return "".join(char for char in folded.lower().strip() if char.isalnum())

    @classmethod
    def _csv_value(cls, row: dict[str, str], labels: tuple[str, ...]) -> str:
        for key, value in row.items():
            if cls._normalise_csv_label(key) in labels:
                return (value or "").strip()
        return ""

    @classmethod
    def _csv_team(cls, value: str) -> Team | None:
        normalized = cls._normalise_csv_label(value)
        if normalized in {"red", "do", "doi1", "cornerred", "teamred", "1"}:
            return Team.RED
        if normalized in {"blue", "xanh", "doi2", "cornerblue", "teamblue", "2"}:
            return Team.BLUE
        return None

    def _load_roster(self) -> None:
        try:
            rows = json.loads(self.roster_path.read_text(encoding="utf-8"))
        except (FileNotFoundError, OSError, json.JSONDecodeError):
            return
        if not isinstance(rows, list):
            return
        for row in rows:
            if not isinstance(row, dict):
                continue
            try:
                number = int(row["match_number"])
                team = self._csv_team(str(row.get("corner", "")))
                athlete = str(row.get("athlete_name", "")).strip()
                club = str(row.get("club_name", "")).strip()
            except (KeyError, TypeError, ValueError):
                continue
            if number > 0 and team is not None and athlete:
                self.roster.setdefault(number, {})[team] = (athlete, club)

    def _save_roster(self) -> None:
        rows = []
        for number in sorted(self.roster):
            for team, (athlete, club) in self.roster[number].items():
                rows.append({
                    "match_number": number,
                    "corner": "Red" if team == Team.RED else "Blue",
                    "athlete_name": athlete,
                    "club_name": club,
                })
        self.roster_path.write_text(json.dumps(rows, ensure_ascii=False, indent=2), encoding="utf-8")

    def _apply_roster_match(self, number: int, *, persist: bool = True) -> None:
        selected = self.roster.get(number)
        if not selected or set(selected) != {Team.RED, Team.BLUE}:
            raise ValueError(f"Chưa đủ vận động viên Red/Blue cho trận số {number}")
        self.engine.set_config({
            "match_number": number,
            "red_athlete_name": selected[Team.RED][0],
            "red_club_name": selected[Team.RED][1],
            "blue_athlete_name": selected[Team.BLUE][0],
            "blue_club_name": selected[Team.BLUE][1],
        })
        if persist:
            self.store.update_match_config(self.engine.config)

    def import_athletes_csv(self, csv_text: str) -> dict[str, Any]:
        if not isinstance(csv_text, str) or not csv_text.strip():
            raise ValueError("CSV trống")
        if len(csv_text.encode("utf-8")) > 100_000:
            raise ValueError("CSV vượt quá 100 KB")

        rows = [row for row in csv.DictReader(io.StringIO(csv_text.lstrip("\ufeff"))) if any(row.values())]
        if not rows:
            raise ValueError("CSV cần có ít nhất hai vận động viên")

        grouped: dict[int, dict[Team, tuple[str, str]]] = {}
        for index, row in enumerate(rows):
            athlete = self._csv_value(row, ("athlete", "athletename", "name", "vandongvien", "vdv"))
            club = self._csv_value(row, ("club", "clubname", "clb", "cau lac bo", "caulacbo"))
            corner = self._csv_team(self._csv_value(row, ("corner", "team", "side", "doi", "goc")))
            match_value = self._csv_value(row, ("match", "matchnumber", "matchno", "bout", "stt", "sothutudau"))
            if not match_value and len(rows) == 2:
                match_value = "1"
            try:
                match_number = int(match_value)
            except ValueError as error:
                raise ValueError("Mỗi dòng CSV cần số trận hợp lệ trong cột match_number") from error
            if match_number < 1:
                raise ValueError("match_number phải lớn hơn 0")
            if corner is None and len(rows) == 2:
                corner = Team.RED if index == 0 else Team.BLUE
            if corner is None:
                raise ValueError("CSV cần cột corner/team với giá trị Red hoặc Blue")
            if not athlete:
                raise ValueError("Mỗi dòng CSV cần tên vận động viên")
            if corner in grouped.setdefault(match_number, {}):
                raise ValueError(f"Trận số {match_number} có nhiều hơn một vận động viên ở cùng góc sân")
            grouped[match_number][corner] = (athlete, club)

        if any(set(pair) != {Team.RED, Team.BLUE} for pair in grouped.values()):
            raise ValueError("Mỗi match_number cần đủ một vận động viên Red và một vận động viên Blue")
        self.roster = grouped
        self._save_roster()
        self._apply_roster_match(min(grouped))
        return self.status()

    # ---- Controls -------------------------------------------------------

    def action(self, name: str, payload: dict[str, Any] | None = None) -> dict[str, Any]:
        payload = payload or {}
        with self.lock:
            timestamp = now_ms()
            if name == "start":
                self.engine.start(timestamp)
                self.store.mark_started(self.engine.config)
            elif name == "pause":
                self.engine.pause(timestamp)
            elif name == "finish":
                self.engine.finish(timestamp)
                self.store.mark_finished()
            elif name == "reset":
                self.engine.reset_scores(timestamp)
                self.store.start_match(self.engine.config)
                self._persisted_decision_ids.clear()
            elif name == "settings":
                self.engine.set_config(payload, timestamp)
                self.store.update_match_config(self.engine.config)
            elif name == "select_match":
                self._apply_roster_match(int(payload.get("match_number", 0)))
            elif name == "manual_award":
                self.engine.manual_award(
                    Team(int(payload["team"])), int(payload["points"]), str(payload.get("reason", "")), now_ms=timestamp
                )
            elif name == "undo":
                self.engine.undo_last_award(now_ms=timestamp, reason=str(payload.get("reason", "Hoàn tác bởi quản lý")))
            elif name == "record_raw":
                self.store.set_raw_recording(bool(payload.get("enabled")))
            elif name == "simulate_sensor":
                self._demo_sensor_health(timestamp)
                wearer = Team(int(payload["wearer_team"]))
                self.engine.ingest_impact(wearer, timestamp, {"accel_g": 4.8, "delta_g": 3.6, "gyro_dps": 52.0})
            elif name == "simulate_vote":
                self.engine.ingest_referee_vote(
                    int(payload["controller_id"]),
                    Team(int(payload["team"])),
                    AttackType(int(payload["attack"])),
                    int(payload.get("event_id", int(timestamp))),
                    now_ms=timestamp,
                )
            else:
                raise ValueError(f"Unknown action: {name}")
            self._persist_decisions()
            return self.status()

    def _demo_sensor_health(self, timestamp: float) -> None:
        self._simulated_sensors_until_ms = timestamp + 5_000.0
        for team in (Team.RED, Team.BLUE):
            self.engine.register_sensor_seen(team, now_ms=timestamp, raw=True)
            self.engine.set_sensor_clock_synced(team, True)

    def connect_serial(self, port: str, baud: int) -> None:
        self.serial.connect(port, baud)

    def disconnect_serial(self) -> None:
        self.serial.disconnect()

    # ---- Projections ----------------------------------------------------

    def status(self) -> dict[str, Any]:
        with self.lock:
            timestamp = now_ms()
            # Keep the built-in simulator's virtual sensors alive long enough
            # to resolve its exchange. Real sensors renew health only from
            # actual raw packet traffic.
            if timestamp < self._simulated_sensors_until_ms:
                for team in (Team.RED, Team.BLUE):
                    self.engine.register_sensor_seen(team, now_ms=timestamp, raw=True)
            self._advance_engine(timestamp)
            status = self.engine.status(timestamp)
            status.update(
                {
                    "match_id": self.store.match_id,
                    "roster": [
                        {
                            "match_number": number,
                            "red_athlete_name": pair[Team.RED][0],
                            "red_club_name": pair[Team.RED][1],
                            "blue_athlete_name": pair[Team.BLUE][0],
                            "blue_club_name": pair[Team.BLUE][1],
                        }
                        for number, pair in sorted(self.roster.items())
                    ],
                    "record_raw": self.store.record_raw,
                    "devices": [device.public(timestamp) for device in self.devices.values()],
                    "serial": {
                        "connected": self.serial.connected,
                        "port": self.serial.port,
                        "baud": self.serial.baud,
                        "frames_received": self.serial.frames_received,
                        "last_error": self.serial.last_error,
                        "available": bool(self.serial.available_ports()),
                    },
                    "transport_errors": self.transport_errors[-8:][::-1],
                }
            )
            status["telemetry"] = {
                "red": self._sensor_telemetry_public(Team.RED),
                "blue": self._sensor_telemetry_public(Team.BLUE),
            }
            return status

    def _sensor_telemetry_public(self, team: Team) -> dict[str, Any]:
        key = "sensor-red" if team == Team.RED else "sensor-blue"
        device = self.devices[key]
        return {
            "history": list(self._sensor_telemetry[team]),
            "battery_mv": device.battery_mv,
            "battery_percent": battery_percent_1s_lipo(device.battery_mv),
        }

    def ports(self) -> list[dict[str, str]]:
        return self.serial.available_ports()

    def export(self) -> str:
        with self.lock:
            self._persist_decisions()
            return self.store.export_current_match().name

    def _persist_decisions(self) -> None:
        for decision in self.engine.decisions:
            if decision.id not in self._persisted_decision_ids:
                self.store.record_decision(decision)
                self._persisted_decision_ids.add(decision.id)
            elif decision.undone:
                self.store.update_undo(decision)

    def close(self) -> None:
        self._engine_scheduler_stop.set()
        self._engine_scheduler_thread.join(timeout=1.0)
        self.serial.disconnect()
        self.store.close()

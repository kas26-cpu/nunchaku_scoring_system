import tempfile
import time
import unittest
from pathlib import Path

from nunchaku_score.protocol import (
    AttackType,
    DeviceType,
    FLAG_CLOCK_SYNCED,
    FLAG_TRANSPORT_ERROR,
    GatewayFrame,
    MessageType,
    Team,
    decode_sensor_raw,
    parse_packet,
    raw_payload,
    build_v2_packet,
)
from nunchaku_score.service import MatchService, now_ms


class MatchServiceTests(unittest.TestCase):
    def test_csv_import_assigns_athletes_and_clubs(self):
        with tempfile.TemporaryDirectory() as directory:
            service = MatchService(Path(directory))
            try:
                status = service.import_athletes_csv(
                    "corner,athlete_name,club_name\nRed,Nguyen An,CLB Sao Mai\nBlue,Tran Binh,CLB Hoa Binh\n"
                )
                self.assertEqual(status["config"]["red_athlete_name"], "Nguyen An")
                self.assertEqual(status["config"]["blue_club_name"], "CLB Hoa Binh")
                vietnamese_status = service.import_athletes_csv(
                    "Góc,Vận động viên,Câu lạc bộ\nĐỏ,Le Chi,CLB Phuong Nam\nXanh,Pham Dung,CLB Bac Son\n"
                )
                self.assertEqual(vietnamese_status["config"]["red_athlete_name"], "Le Chi")
            finally:
                service.close()

    def test_csv_import_supports_multiple_numbered_matches(self):
        with tempfile.TemporaryDirectory() as directory:
            service = MatchService(Path(directory))
            try:
                status = service.import_athletes_csv(
                    "match_number,corner,athlete_name,club_name\n"
                    "1,Red,Red One,Club A\n1,Blue,Blue One,Club B\n"
                    "2,Red,Red Two,Club C\n2,Blue,Blue Two,Club D\n"
                )
                self.assertEqual([entry["match_number"] for entry in status["roster"]], [1, 2])
                self.assertEqual(status["config"]["match_number"], 1)
                status = service.action("select_match", {"match_number": 2})
                self.assertEqual(status["config"]["red_athlete_name"], "Red Two")
                self.assertEqual(status["config"]["blue_club_name"], "Club D")
            finally:
                service.close()

    def test_synced_timestamp_uses_gateway_capture_time(self):
        with tempfile.TemporaryDirectory() as directory:
            service = MatchService(Path(directory))
            try:
                packet = parse_packet(
                    build_v2_packet(
                        device_type=DeviceType.SENSOR,
                        device_id=1,
                        team=Team.RED,
                        message_type=MessageType.SENSOR_RAW_BATCH,
                        flags=FLAG_CLOCK_SYNCED,
                        source_time_us=90_000,
                        payload=raw_payload([(0, 0, 2048, 0, 0, 0), (0, 0, 2048, 0, 0, 0)], 10_000),
                    )
                )
                frame = GatewayFrame(packet=packet.raw, gateway_rx_us=100_000, source_mac=b"\x01\x02\x03\x04\x05\x06", rssi=-40)
                capture_ms = service._synced_capture_time_ms(packet, decode_sensor_raw(packet), frame, 1_000.0)
                self.assertEqual(capture_ms, 1_000.0)
            finally:
                service.close()

    def test_raw_sensor_telemetry_includes_battery_and_chart_history(self):
        with tempfile.TemporaryDirectory() as directory:
            service = MatchService(Path(directory))
            try:
                packet = parse_packet(
                    build_v2_packet(
                        device_type=DeviceType.SENSOR,
                        device_id=1,
                        team=Team.RED,
                        message_type=MessageType.SENSOR_RAW_BATCH,
                        flags=FLAG_CLOCK_SYNCED,
                        source_time_us=10_000,
                        payload=raw_payload(
                            [(0, 0, 2048, 0, 0, 0), (80, 0, 2048, 0, 0, 0)],
                            10_000,
                            battery_mv=4000,
                        ),
                    )
                )
                service.ingest_frame(
                    GatewayFrame(
                        packet=packet.raw,
                        gateway_rx_us=20_000,
                        source_mac=b"\x01\x02\x03\x04\x05\x06",
                        rssi=-40,
                    )
                )
                status = service.status()
                self.assertEqual(status["telemetry"]["red"]["battery_mv"], 4000)
                self.assertEqual(status["telemetry"]["red"]["battery_percent"], 80)
                self.assertEqual(len(status["telemetry"]["red"]["history"]), 1)
            finally:
                service.close()

    def test_sensor_payload_transport_error_marks_sensor_unhealthy(self):
        with tempfile.TemporaryDirectory() as directory:
            service = MatchService(Path(directory))
            try:
                packet = parse_packet(
                    build_v2_packet(
                        device_type=DeviceType.SENSOR,
                        device_id=1,
                        team=Team.RED,
                        message_type=MessageType.SENSOR_RAW_BATCH,
                        flags=FLAG_CLOCK_SYNCED,
                        source_time_us=10_000,
                        payload=raw_payload(
                            [(0, 0, 2_048, 0, 0, 0)],
                            10_000,
                            sensor_flags=FLAG_TRANSPORT_ERROR,
                        ),
                    )
                )
                service.ingest_frame(
                    GatewayFrame(
                        packet=packet.raw,
                        gateway_rx_us=10_000,
                        source_mac=b"\x01\x02\x03\x04\x05\x06",
                        rssi=-40,
                    )
                )

                self.assertGreater(service.engine.sensors[Team.RED].error_until_ms, now_ms())
            finally:
                service.close()

    def test_stale_synced_packet_does_not_claim_a_synced_clock(self):
        with tempfile.TemporaryDirectory() as directory:
            service = MatchService(Path(directory))
            try:
                packet = parse_packet(
                    build_v2_packet(
                        device_type=DeviceType.SENSOR,
                        device_id=1,
                        team=Team.RED,
                        message_type=MessageType.SENSOR_RAW_BATCH,
                        flags=FLAG_CLOCK_SYNCED,
                        source_time_us=0,
                        payload=raw_payload([(0, 0, 2_048, 0, 0, 0)], 10_000),
                    )
                )
                service.ingest_frame(
                    GatewayFrame(
                        packet=packet.raw,
                        gateway_rx_us=100_000,
                        source_mac=b"\x01\x02\x03\x04\x05\x06",
                        rssi=-40,
                    )
                )

                self.assertFalse(service.engine.sensors[Team.RED].clock_synced)
            finally:
                service.close()

    def test_scheduler_resolves_an_exchange_without_status_polling(self):
        with tempfile.TemporaryDirectory() as directory:
            service = MatchService(Path(directory))
            try:
                started_at = now_ms()
                with service.lock:
                    service.engine.set_config(
                        {
                            "sensor_enabled": False,
                            "referee_vote_window_ms": 100,
                            "score_lockout_ms": 0,
                        }
                    )
                    service.engine.start(started_at)
                    for controller_id in (1, 2, 3):
                        service.engine.ingest_referee_vote(
                            controller_id,
                            Team.RED,
                            AttackType.BODY,
                            controller_id,
                            now_ms=started_at + controller_id,
                        )

                deadline = time.monotonic() + 0.8
                while time.monotonic() < deadline:
                    with service.lock:
                        if service.engine.decisions:
                            break
                    time.sleep(0.01)

                with service.lock:
                    self.assertEqual(service.engine.scores[Team.RED], 2)
                    self.assertEqual(len(service.engine.decisions), 1)
            finally:
                service.close()

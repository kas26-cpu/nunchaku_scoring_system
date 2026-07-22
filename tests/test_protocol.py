import unittest
import struct

from nunchaku_score.protocol import (
    AttackType,
    DeviceType,
    FrameDecoder,
    MessageType,
    PacketError,
    Team,
    build_gateway_frame,
    build_v2_packet,
    decode_referee_event,
    decode_sensor_raw,
    parse_packet,
    raw_payload,
)


class ProtocolTests(unittest.TestCase):
    def test_v2_raw_packet_round_trip(self):
        payload = raw_payload([(100, -200, 2048, 1, 2, 3), (101, -201, 2049, 4, 5, 6)], 4000)
        raw = build_v2_packet(
            device_type=DeviceType.SENSOR,
            device_id=1,
            team=Team.RED,
            message_type=MessageType.SENSOR_RAW_BATCH,
            sequence=55,
            source_time_us=100_000,
            payload=payload,
        )
        packet = parse_packet(raw)
        batch = decode_sensor_raw(packet)
        self.assertEqual(packet.sequence, 55)
        self.assertEqual(batch.sample_period_us, 4000)
        self.assertEqual(len(batch.samples), 2)
        self.assertEqual(batch.samples[1].source_time_us, 104_000)
        self.assertEqual(batch.samples[1].gz, 6)

    def test_gateway_frame_handles_partial_serial_reads(self):
        raw = build_v2_packet(
            device_type=DeviceType.SENSOR,
            device_id=2,
            team=Team.BLUE,
            message_type=MessageType.SENSOR_RAW_BATCH,
            payload=raw_payload([(0, 0, 2048, 0, 0, 0)]),
        )
        serial_frame = build_gateway_frame(raw, gateway_rx_us=12345, source_mac=b"\x01\x02\x03\x04\x05\x06")
        decoder = FrameDecoder()
        self.assertEqual(decoder.feed(serial_frame[:9]), [])
        frames = decoder.feed(serial_frame[9:])
        self.assertEqual(len(frames), 1)
        self.assertEqual(frames[0].packet, raw)
        self.assertEqual(frames[0].source_mac_text, "01:02:03:04:05:06")

    def test_corrupt_packet_is_rejected(self):
        raw = bytearray(
            build_v2_packet(
                device_type=DeviceType.SENSOR,
                device_id=1,
                team=Team.RED,
                message_type=MessageType.SENSOR_RAW_BATCH,
                payload=raw_payload([(0, 0, 2048, 0, 0, 0)]),
            )
        )
        raw[30] ^= 0xFF
        with self.assertRaises(PacketError):
            parse_packet(bytes(raw))

    def test_referee_payload_represents_all_six_direct_buttons(self):
        """Every physical Red/Blue × Head/Body/Leg button maps unambiguously."""
        event_id = 100
        for team in (Team.RED, Team.BLUE):
            for attack in (AttackType.HEAD, AttackType.BODY, AttackType.LEG):
                payload = struct.pack("<BBBBIH", 4, int(team), int(attack), 1, event_id, 0)
                raw = build_v2_packet(
                    device_type=DeviceType.REFEREE_CONTROLLER,
                    device_id=4,
                    team=team,
                    message_type=MessageType.REFEREE_EVENT,
                    sequence=event_id,
                    payload=payload,
                )
                event = decode_referee_event(parse_packet(raw))
                self.assertEqual(event.controller_id, 4)
                self.assertEqual(event.target_team, team)
                self.assertEqual(event.attack, attack)
                self.assertTrue(event.pressed)
                self.assertEqual(event.event_id, event_id)
                event_id += 1

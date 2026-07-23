"""Protocol and Serial-frame decoding shared by the laptop application.

The application accepts the legacy 52-byte firmware packet (protocol v1) so
existing boards remain visible, but automatic head scoring needs protocol v2
raw IMU samples.  Gateway framing is deliberately an envelope: the radio
packet in ``GatewayFrame.packet`` is byte-for-byte unchanged.
"""

from __future__ import annotations

import binascii
import struct
from dataclasses import dataclass
from enum import IntEnum
from typing import Iterable


PROTOCOL_MAGIC = 0x5343
PROTOCOL_V1_SIZE = 52
PROTOCOL_V2_SIZE = 64
RAW_PAYLOAD_SIZE = 36
RAW_BATTERY_OFFSET = 28

SERIAL_FRAME_MAGIC = b"\xA5\x5A"
SERIAL_FRAME_VERSION = 1
SERIAL_HEADER_SIZE = 15  # SOF(2), version, packet length, gateway time, MAC, RSSI
SERIAL_CRC_SIZE = 4
MAX_RADIO_PACKET_SIZE = 250


class PacketError(ValueError):
    """A malformed or corrupt radio/serial packet."""


class Team(IntEnum):
    NONE = 0
    RED = 1
    BLUE = 2


class DeviceType(IntEnum):
    UNKNOWN = 0
    SENSOR = 1
    REFEREE_CONTROLLER = 2
    GATEWAY = 3


class MessageType(IntEnum):
    UNKNOWN = 0
    SENSOR_RAW_BATCH = 1
    REFEREE_EVENT = 2
    HEARTBEAT = 3
    TIME_SYNC = 4
    COMMAND = 5
    COMMAND_ACK = 6


class AttackType(IntEnum):
    NONE = 0
    LEG = 1
    BODY = 2
    HEAD = 3


FLAG_SENSOR_READ_ERROR = 1 << 0
FLAG_IMU_CALIBRATION_ERROR = 1 << 1
FLAG_TRANSPORT_ERROR = 1 << 2
FLAG_CLOCK_SYNCED = 1 << 3

V1_STRUCT = struct.Struct("<HBBBBBBII32sI")
V2_STRUCT = struct.Struct("<HBBBBBBB3xIII36sI")
RAW_SAMPLE_STRUCT = struct.Struct("<hhhhhh")
REFEREE_V2_STRUCT = struct.Struct("<BBBBIH")


def crc32(data: bytes) -> int:
    """IEEE CRC-32, matching the bit-wise implementation in the firmware."""

    return binascii.crc32(data) & 0xFFFFFFFF


def _enum_value(enum_type: type[IntEnum], value: int) -> IntEnum | int:
    try:
        return enum_type(value)
    except ValueError:
        return value


def team_label(team: Team | int) -> str:
    return {Team.RED: "RED", Team.BLUE: "BLUE"}.get(team, "NONE")


@dataclass(frozen=True)
class Packet:
    raw: bytes
    protocol_version: int
    device_type: DeviceType | int
    device_id: int
    team: Team | int
    message_type: MessageType | int
    flags: int
    boot_id: int
    sequence: int
    source_time_us: int
    payload: bytes
    legacy: bool = False


@dataclass(frozen=True)
class RawSample:
    ax: int
    ay: int
    az: int
    gx: int
    gy: int
    gz: int
    source_time_us: int


@dataclass(frozen=True)
class RawSensorBatch:
    sample_period_us: int
    sensor_flags: int
    samples: tuple[RawSample, ...]
    battery_mv: int | None


@dataclass(frozen=True)
class RefereeEvent:
    controller_id: int
    target_team: Team | int
    attack: AttackType | int
    pressed: bool
    event_id: int
    battery_mv: int | None


@dataclass(frozen=True)
class GatewayFrame:
    packet: bytes
    gateway_rx_us: int
    source_mac: bytes
    rssi: int

    @property
    def source_mac_text(self) -> str:
        return ":".join(f"{byte:02X}" for byte in self.source_mac)


def parse_packet(raw: bytes) -> Packet:
    """Validate and decode either protocol v1 or v2 packet metadata."""

    if len(raw) not in (PROTOCOL_V1_SIZE, PROTOCOL_V2_SIZE):
        raise PacketError(f"Unsupported radio packet length: {len(raw)}")
    if len(raw) < 4:
        raise PacketError("Packet is shorter than its header")

    magic, version, packet_size = struct.unpack_from("<HBB", raw)
    if magic != PROTOCOL_MAGIC:
        raise PacketError(f"Unexpected packet magic 0x{magic:04X}")
    if packet_size != len(raw):
        raise PacketError(f"Packet length field {packet_size} does not match {len(raw)}")
    expected_crc = crc32(raw[:-4])
    received_crc = struct.unpack_from("<I", raw, len(raw) - 4)[0]
    if expected_crc != received_crc:
        raise PacketError("Packet CRC32 mismatch")

    if version == 1 and len(raw) == PROTOCOL_V1_SIZE:
        (
            _,
            _,
            _,
            device_type,
            team,
            message_type,
            flags,
            sequence,
            timestamp_ms,
            payload,
            _,
        ) = V1_STRUCT.unpack(raw)
        # v1 does not carry a device ID. Team is a stable provisional identity
        # for the existing two sensor boards only.
        device_id = int(team) if device_type == DeviceType.SENSOR else 0
        return Packet(
            raw=raw,
            protocol_version=version,
            device_type=_enum_value(DeviceType, device_type),
            device_id=device_id,
            team=_enum_value(Team, team),
            message_type=_enum_value(MessageType, message_type),
            flags=flags,
            boot_id=0,
            sequence=sequence,
            source_time_us=timestamp_ms * 1000,
            payload=payload,
            legacy=True,
        )

    if version == 2 and len(raw) == PROTOCOL_V2_SIZE:
        (
            _,
            _,
            _,
            device_type,
            device_id,
            team,
            message_type,
            flags,
            boot_id,
            sequence,
            timestamp_us,
            payload,
            _,
        ) = V2_STRUCT.unpack(raw)
        return Packet(
            raw=raw,
            protocol_version=version,
            device_type=_enum_value(DeviceType, device_type),
            device_id=device_id,
            team=_enum_value(Team, team),
            message_type=_enum_value(MessageType, message_type),
            flags=flags,
            boot_id=boot_id,
            sequence=sequence,
            source_time_us=timestamp_us,
            payload=payload,
        )

    raise PacketError(f"Unsupported protocol version/size combination: v{version}/{len(raw)}")


def decode_sensor_raw(packet: Packet) -> RawSensorBatch:
    """Decode a protocol-v2 raw MPU6050 batch.

    The packet timestamp is the first sample's device-local time.  It is only
    useful for within-node ordering until the sensor clock is synchronised;
    cross-node timing is resolved by Gateway receive time in the laptop app.
    """

    if packet.protocol_version != 2:
        raise PacketError("Legacy telemetry is not raw IMU data")
    if packet.device_type != DeviceType.SENSOR or packet.message_type != MessageType.SENSOR_RAW_BATCH:
        raise PacketError("Packet is not a sensor raw batch")

    sample_period_us, sample_count, sensor_flags = struct.unpack_from("<HBB", packet.payload)
    if not 1 <= sample_count <= 2:
        raise PacketError(f"Invalid raw sample count: {sample_count}")
    if sample_period_us == 0:
        raise PacketError("Raw sample period must be non-zero")
    samples: list[RawSample] = []
    for index in range(sample_count):
        offset = 4 + index * RAW_SAMPLE_STRUCT.size
        ax, ay, az, gx, gy, gz = RAW_SAMPLE_STRUCT.unpack_from(packet.payload, offset)
        samples.append(
            RawSample(
                ax=ax,
                ay=ay,
                az=az,
                gx=gx,
                gy=gy,
                gz=gz,
                source_time_us=(packet.source_time_us + index * sample_period_us) & 0xFFFFFFFF,
            )
        )
    battery_mv = struct.unpack_from("<H", packet.payload, RAW_BATTERY_OFFSET)[0] or None
    return RawSensorBatch(sample_period_us, sensor_flags, tuple(samples), battery_mv)


def decode_legacy_sensor_telemetry(packet: Packet) -> dict[str, float | int]:
    """Decode v1 derived telemetry for diagnostics only, never auto-scoring."""

    if not packet.legacy or packet.device_type != DeviceType.SENSOR:
        raise PacketError("Packet is not legacy sensor telemetry")
    gyro_total, jerk, hit_detected = struct.unpack_from("<ffB", packet.payload)
    return {"gyro_total": gyro_total, "jerk": jerk, "hit_detected": hit_detected}


def decode_referee_event(packet: Packet) -> RefereeEvent:
    if packet.device_type != DeviceType.REFEREE_CONTROLLER:
        raise PacketError("Packet is not a referee-controller packet")
    if packet.message_type != MessageType.REFEREE_EVENT:
        raise PacketError("Packet is not a referee event")

    if packet.protocol_version == 2:
        controller_id, target_team, attack, pressed, event_id, battery_mv = REFEREE_V2_STRUCT.unpack_from(
            packet.payload
        )
        return RefereeEvent(
            controller_id=controller_id,
            target_team=_enum_value(Team, target_team),
            attack=_enum_value(AttackType, attack),
            pressed=bool(pressed),
            event_id=event_id,
            battery_mv=battery_mv,
        )

    # Legacy payload has no unique event ID nor battery. Use the packet
    # sequence as an event identity and its header team as target team.
    controller_id, attack, pressed = struct.unpack_from("<BBB", packet.payload)
    return RefereeEvent(
        controller_id=controller_id,
        target_team=packet.team,
        attack=_enum_value(AttackType, attack),
        pressed=bool(pressed),
        event_id=packet.sequence,
        battery_mv=None,
    )


class FrameDecoder:
    """Incremental decoder for Gateway binary Serial envelopes."""

    def __init__(self) -> None:
        self._buffer = bytearray()
        self.bad_frames = 0

    def feed(self, data: bytes) -> list[GatewayFrame]:
        self._buffer.extend(data)
        frames: list[GatewayFrame] = []

        while True:
            magic_at = self._buffer.find(SERIAL_FRAME_MAGIC)
            if magic_at < 0:
                # Keep one byte in case it is the first half of the SOF.
                if len(self._buffer) > 1:
                    del self._buffer[:-1]
                break
            if magic_at:
                del self._buffer[:magic_at]
            if len(self._buffer) < SERIAL_HEADER_SIZE:
                break

            version = self._buffer[2]
            packet_length = self._buffer[3]
            if version != SERIAL_FRAME_VERSION or not 1 <= packet_length <= MAX_RADIO_PACKET_SIZE:
                self.bad_frames += 1
                del self._buffer[0]
                continue

            frame_length = SERIAL_HEADER_SIZE + packet_length + SERIAL_CRC_SIZE
            if len(self._buffer) < frame_length:
                break

            supplied_crc = struct.unpack_from("<I", self._buffer, frame_length - SERIAL_CRC_SIZE)[0]
            calculated_crc = crc32(bytes(self._buffer[2 : frame_length - SERIAL_CRC_SIZE]))
            if supplied_crc != calculated_crc:
                self.bad_frames += 1
                del self._buffer[0]
                continue

            gateway_rx_us = struct.unpack_from("<I", self._buffer, 4)[0]
            source_mac = bytes(self._buffer[8:14])
            rssi = struct.unpack_from("<b", self._buffer, 14)[0]
            packet = bytes(self._buffer[SERIAL_HEADER_SIZE : SERIAL_HEADER_SIZE + packet_length])
            frames.append(GatewayFrame(packet, gateway_rx_us, source_mac, rssi))
            del self._buffer[:frame_length]
        return frames


def build_v2_packet(
    *,
    device_type: DeviceType,
    device_id: int,
    team: Team,
    message_type: MessageType,
    flags: int = 0,
    boot_id: int = 1,
    sequence: int = 1,
    source_time_us: int = 1,
    payload: bytes = b"",
) -> bytes:
    """Test/simulator helper for building a valid protocol-v2 packet."""

    payload = payload.ljust(RAW_PAYLOAD_SIZE, b"\0")[:RAW_PAYLOAD_SIZE]
    without_crc = V2_STRUCT.pack(
        PROTOCOL_MAGIC,
        2,
        PROTOCOL_V2_SIZE,
        int(device_type),
        device_id,
        int(team),
        int(message_type),
        flags,
        boot_id,
        sequence,
        source_time_us,
        payload,
        0,
    )[:-4]
    return without_crc + struct.pack("<I", crc32(without_crc))


def build_gateway_frame(
    packet: bytes,
    *,
    gateway_rx_us: int = 1,
    source_mac: bytes = b"\x00\x00\x00\x00\x00\x00",
    rssi: int = -45,
) -> bytes:
    """Test helper that mirrors the gateway's outer Serial envelope."""

    if len(source_mac) != 6:
        raise ValueError("source_mac must have 6 bytes")
    if not 1 <= len(packet) <= MAX_RADIO_PACKET_SIZE:
        raise ValueError("packet length is out of Serial envelope bounds")
    header = SERIAL_FRAME_MAGIC + bytes((SERIAL_FRAME_VERSION, len(packet))) + struct.pack(
        "<I", gateway_rx_us
    ) + source_mac + struct.pack("<b", rssi)
    body = header[2:] + packet
    return header + packet + struct.pack("<I", crc32(body))


def raw_payload(
    samples: Iterable[tuple[int, int, int, int, int, int]],
    sample_period_us: int = 4000,
    battery_mv: int = 0,
    sensor_flags: int = 0,
) -> bytes:
    """Build a raw-batch payload for tests and the built-in simulator."""

    sample_list = list(samples)
    if not 1 <= len(sample_list) <= 2:
        raise ValueError("a raw payload contains one or two samples")
    if not 0 <= battery_mv <= 0xFFFF:
        raise ValueError("battery_mv must fit in an unsigned 16-bit field")
    if not 0 <= sensor_flags <= 0xFF:
        raise ValueError("sensor_flags must fit in an unsigned byte")
    payload = bytearray(RAW_PAYLOAD_SIZE)
    struct.pack_into("<HBB", payload, 0, sample_period_us, len(sample_list), sensor_flags)
    for index, sample in enumerate(sample_list):
        RAW_SAMPLE_STRUCT.pack_into(payload, 4 + index * RAW_SAMPLE_STRUCT.size, *sample)
    struct.pack_into("<H", payload, RAW_BATTERY_OFFSET, battery_mv)
    return bytes(payload)

/*
 * Nunchaku scoring system - fixed-size ESP-NOW protocol V2
 *
 * This layout mirrors nunchaku_score/protocol.py exactly:
 *     <HBBBBBBB3xIII36sI
 *
 * Every radio packet is exactly 64 bytes. Multi-byte integers are little-endian
 * on the wire. This header has no Arduino dependency so host tools can mirror
 * it directly.
 */
#pragma once

#include <stddef.h>
#include <stdint.h>
#include <string.h>

namespace nunchaku {
namespace protocol_v2 {

constexpr uint16_t kPacketMagic = 0x5343;
constexpr uint8_t kProtocolVersion = 2;
constexpr uint8_t kPacketSize = 64;
constexpr size_t kPayloadSize = 36;
constexpr size_t kPacketCrcSize = sizeof(uint32_t);
constexpr size_t kMaxPacketSize = kPacketSize;

enum class DeviceType : uint8_t {
  UNKNOWN = 0,
  SENSOR = 1,
  REFEREE_CONTROLLER = 2,
  GATEWAY = 3,
};

enum class TeamId : uint8_t {
  NONE = 0,
  RED = 1,
  BLUE = 2,
};

enum class MessageType : uint8_t {
  UNKNOWN = 0,
  SENSOR_RAW_BATCH = 1,
  REFEREE_EVENT = 2,
  HEARTBEAT = 3,
  TIME_SYNC = 4,
  COMMAND = 5,
  COMMAND_ACK = 6,
};

// Values intentionally equal the official point values.
enum class ScoreType : uint8_t {
  NONE = 0,
  LEG_1_POINT = 1,
  BODY_2_POINTS = 2,
  HEAD_3_POINTS = 3,
};

enum PacketFlag : uint8_t {
  PACKET_FLAG_NONE = 0,
  PACKET_FLAG_SENSOR_READ_ERROR = 1u << 0,
  PACKET_FLAG_IMU_CALIBRATION_ERROR = 1u << 1,
  PACKET_FLAG_TRANSPORT_ERROR = 1u << 2,
  // source_time_us is aligned to the Gateway's micros() clock.
  PACKET_FLAG_CLOCK_SYNCED = 1u << 3,
};

// Heartbeat payload byte 3. Both sensor and remote emit a heartbeat each
// second. Bytes 4..35 are reserved and zeroed by this firmware.
enum HeartbeatStatusFlag : uint8_t {
  HEARTBEAT_STATUS_NONE = 0,
  HEARTBEAT_STATUS_RADIO_READY = 1u << 0,
  HEARTBEAT_STATUS_IMU_READY = 1u << 1,
  // Remote: all direct score-button inputs have been configured. Sensor:
  // reserved for a future local-input readiness indicator.
  HEARTBEAT_STATUS_INPUTS_READY = 1u << 2,
  HEARTBEAT_STATUS_CLOCK_SYNCED = 1u << 3,
};

#pragma pack(push, 1)

// First 24 bytes of the Python format <HBBBBBBB3xIII36sI.
struct PacketHeaderV2 {
  uint16_t magic;
  uint8_t protocol_version;
  uint8_t packet_size;
  uint8_t device_type;
  uint8_t device_id;
  uint8_t team_id;
  uint8_t message_type;
  uint8_t flags;
  uint8_t reserved0[3];
  uint32_t boot_id;
  uint32_t sequence;
  uint32_t source_time_us;
};

struct PacketV2 {
  PacketHeaderV2 header;
  uint8_t payload[kPayloadSize];
  uint32_t crc32;
};

// Raw batch payload format starts with <HBB then one or two <hhhhhh samples.
// Temperature is intentionally not included: the laptop protocol uses six raw
// motion axes only. The trailing bytes are zero-filled reserved space.
struct ImuRawSampleV2 {
  int16_t ax;
  int16_t ay;
  int16_t az;
  int16_t gx;
  int16_t gy;
  int16_t gz;
};

struct ImuRawBatchPayloadV2 {
  uint16_t sample_period_us;
  uint8_t sample_count;
  uint8_t sensor_flags;
  ImuRawSampleV2 samples[2];
  uint16_t battery_millivolts;  // Zero when no board-specific ADC is configured.
  uint8_t reserved[6];
};

// Gateway broadcasts this periodically. Sensors estimate the offset between
// their local esp_timer clock and the Gateway's clock from gateway_time_us.
struct TimeSyncPayloadV2 {
  uint32_t gateway_time_us;
  uint32_t sync_sequence;
  uint8_t reserved[28];
};

// Matches the laptop format <BBBBIH followed by 26 zero-filled bytes.
struct RefereeEventPayloadV2 {
  uint8_t controller_id;
  uint8_t target_team;
  uint8_t attack;
  uint8_t pressed;
  uint32_t event_id;
  uint16_t battery_millivolts;
  uint8_t reserved[26];
};

// byte 0=device/controller ID; bytes 1..2=battery mV LE; byte 3=status.
struct HeartbeatPayloadV2 {
  uint8_t device_id;
  uint16_t battery_millivolts;
  uint8_t status;
  uint8_t reserved[32];
};

#pragma pack(pop)

static_assert(sizeof(PacketHeaderV2) == 24, "PacketHeaderV2 wire size changed");
static_assert(sizeof(PacketV2) == kPacketSize, "PacketV2 must be 64 bytes");
static_assert(sizeof(ImuRawSampleV2) == 12, "ImuRawSampleV2 wire size changed");
static_assert(sizeof(ImuRawBatchPayloadV2) == kPayloadSize,
              "ImuRawBatchPayloadV2 must occupy payload");
static_assert(sizeof(TimeSyncPayloadV2) == kPayloadSize,
              "TimeSyncPayloadV2 must occupy payload");
static_assert(sizeof(RefereeEventPayloadV2) == kPayloadSize,
              "RefereeEventPayloadV2 must occupy payload");
static_assert(sizeof(HeartbeatPayloadV2) == kPayloadSize,
              "HeartbeatPayloadV2 must occupy payload");

inline uint32_t crc32V2(const uint8_t *data, size_t length) {
  uint32_t crc = 0xFFFFFFFFu;
  for (size_t i = 0; i < length; ++i) {
    crc ^= data[i];
    for (uint8_t bit = 0; bit < 8; ++bit) {
      crc = (crc & 1u) ? ((crc >> 1u) ^ 0xEDB88320u) : (crc >> 1u);
    }
  }
  return ~crc;
}

// Builds a complete, zero-padded 64-byte packet. payload may be shorter than
// 36 bytes, but all current firmware messages pass one complete payload struct.
inline size_t buildPacketV2(uint8_t *output,
                            size_t output_capacity,
                            DeviceType device_type,
                            uint8_t device_id,
                            TeamId team_id,
                            MessageType message_type,
                            uint8_t flags,
                            uint32_t boot_id,
                            uint32_t sequence,
                            uint32_t source_time_us,
                            const void *payload,
                            size_t payload_length) {
  if (output == nullptr || output_capacity < kPacketSize ||
      payload_length > kPayloadSize || (payload_length > 0 && payload == nullptr)) {
    return 0;
  }

  PacketV2 packet = {};
  packet.header.magic = kPacketMagic;
  packet.header.protocol_version = kProtocolVersion;
  packet.header.packet_size = kPacketSize;
  packet.header.device_type = static_cast<uint8_t>(device_type);
  packet.header.device_id = device_id;
  packet.header.team_id = static_cast<uint8_t>(team_id);
  packet.header.message_type = static_cast<uint8_t>(message_type);
  packet.header.flags = flags;
  packet.header.boot_id = boot_id;
  packet.header.sequence = sequence;
  packet.header.source_time_us = source_time_us;
  if (payload_length > 0) {
    memcpy(packet.payload, payload, payload_length);
  }
  packet.crc32 = crc32V2(reinterpret_cast<const uint8_t *>(&packet),
                          sizeof(PacketV2) - kPacketCrcSize);
  memcpy(output, &packet, sizeof(packet));
  return sizeof(packet);
}

inline bool validatePacketV2(const uint8_t *packet,
                             size_t packet_length,
                             PacketHeaderV2 *parsed_header = nullptr) {
  if (packet == nullptr || packet_length != kPacketSize) {
    return false;
  }

  PacketV2 parsed = {};
  memcpy(&parsed, packet, sizeof(parsed));
  if (parsed.header.magic != kPacketMagic ||
      parsed.header.protocol_version != kProtocolVersion ||
      parsed.header.packet_size != kPacketSize) {
    return false;
  }
  if (parsed.crc32 != crc32V2(packet, sizeof(PacketV2) - kPacketCrcSize)) {
    return false;
  }
  if (parsed_header != nullptr) {
    *parsed_header = parsed.header;
  }
  return true;
}

inline const uint8_t *payloadFromPacketV2(const uint8_t *packet) {
  return packet + offsetof(PacketV2, payload);
}

}  // namespace protocol_v2
}  // namespace nunchaku

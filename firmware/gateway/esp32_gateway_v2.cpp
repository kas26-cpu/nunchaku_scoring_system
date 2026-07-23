/*
 * ESP32 Gateway V2
 *
 * Arduino-ESP32 Core 2.x/3.x.  This board is deliberately a transport gateway:
 * it validates V2 framing/CRC, stamps reception metadata, queues packets, and
 * forwards the original ESP-NOW bytes over USB Serial.  It never calculates a
 * score and never changes a radio packet's payload.
 */

#include <Arduino.h>
#include <WiFi.h>
#include <esp_arduino_version.h>
#include <esp_now.h>
#include <esp_timer.h>
#include <esp_wifi.h>
#include <freertos/FreeRTOS.h>
#include <freertos/queue.h>

#include "../shared/protocol_v2.h"

using namespace nunchaku::protocol_v2;

// ---------------------------------------------------------------------------
// Deployment configuration
// ---------------------------------------------------------------------------

static constexpr uint8_t kEspNowChannel = 1;
static constexpr uint32_t kSerialBaud = 921600;
static constexpr size_t kTelemetryQueueDepth = 48;
static constexpr size_t kRefereeQueueDepth = 16;
static constexpr uint64_t kTimeSyncPeriodUs = 250000ULL;
static const uint8_t kBroadcastMac[6] = {0xFF, 0xFF, 0xFF, 0xFF, 0xFF, 0xFF};

// Development can start with this true.  Before a match, enter all six device
// MACs below and set it false; the Gateway will then reject unknown senders.
static constexpr bool kAllowUnregisteredDevicesForBringup = true;

struct AuthorizedDevice {
  uint8_t mac[6];
  uint8_t device_type;
  uint8_t device_id;
  uint8_t expected_team;  // TeamId::NONE means either/none is accepted.
};

// Replace the placeholder and set kAuthorizedDeviceCount to the number of
// actual entries.  Suggested IDs: sensor RED=1, sensor BLUE=2, remotes=1..4.
static const AuthorizedDevice kAuthorizedDevices[] = {
    {{0, 0, 0, 0, 0, 0}, 0, 0, 0},
};
static constexpr size_t kAuthorizedDeviceCount = 0;

// ---------------------------------------------------------------------------
// Receive FIFO.  ESP-NOW receive callbacks run in the Wi-Fi task, so no Serial
// I/O, logging, heap allocation, or scoring work is done there.
// ---------------------------------------------------------------------------

struct QueuedRx {
  uint8_t source_mac[6];
  int8_t rssi;
  uint32_t gateway_rx_time_us;
  uint8_t packet_length;
  uint8_t packet[kMaxPacketSize];
};

// V1 is retained only as a transport compatibility path for the existing
// sensor senders.  The Gateway never interprets its payload as V2 raw data.
#pragma pack(push, 1)
struct LegacyPacketV1 {
  uint16_t magic;
  uint8_t protocol_version;
  uint8_t packet_size;
  uint8_t device_type;
  uint8_t team_id;
  uint8_t message_type;
  uint8_t flags;
  uint32_t sequence;
  uint32_t timestamp_ms;
  uint8_t payload[32];
  uint32_t crc32;
};
#pragma pack(pop)
static_assert(sizeof(LegacyPacketV1) == 52, "Legacy V1 packet size changed");

struct ParsedPacketMeta {
  uint8_t protocol_version;
  uint8_t device_type;
  uint8_t device_id;
  uint8_t team_id;
  uint8_t message_type;
};

static constexpr size_t kLegacyPacketSize = sizeof(LegacyPacketV1);
static QueueHandle_t g_telemetry_queue = nullptr;
static QueueHandle_t g_referee_queue = nullptr;

static volatile uint32_t g_valid_packets = 0;
static volatile uint32_t g_bad_packets = 0;
static volatile uint32_t g_rejected_sources = 0;
static volatile uint32_t g_queue_overflows = 0;
static uint32_t g_boot_id = 0;
static uint32_t g_time_sync_sequence = 0;
static uint64_t g_next_time_sync_us = 0;

static bool isKnownMessageType(uint8_t value) {
  return value >= static_cast<uint8_t>(MessageType::SENSOR_RAW_BATCH) &&
         value <= static_cast<uint8_t>(MessageType::COMMAND_ACK);
}

static bool hasPlausiblePacket(const ParsedPacketMeta &packet) {
  const bool known_device =
      packet.device_type == static_cast<uint8_t>(DeviceType::SENSOR) ||
      packet.device_type == static_cast<uint8_t>(DeviceType::REFEREE_CONTROLLER);
  const bool known_team = packet.team_id <= static_cast<uint8_t>(TeamId::BLUE);
  const bool v2_identity_present = packet.protocol_version != 2 || packet.device_id != 0;
  return known_device && known_team && v2_identity_present &&
         isKnownMessageType(packet.message_type);
}

static bool isAuthorizedSource(const uint8_t *source_mac,
                               const ParsedPacketMeta &packet) {
  if (kAllowUnregisteredDevicesForBringup) {
    return true;
  }

  for (size_t i = 0; i < kAuthorizedDeviceCount; ++i) {
    const AuthorizedDevice &expected = kAuthorizedDevices[i];
    if (memcmp(source_mac, expected.mac, sizeof(expected.mac)) != 0) {
      continue;
    }

    const bool identity_matches = expected.device_type == packet.device_type &&
                                  expected.device_id == packet.device_id;
    const bool team_matches = expected.expected_team == static_cast<uint8_t>(TeamId::NONE) ||
                              expected.expected_team == packet.team_id;
    return identity_matches && team_matches;
  }

  return false;
}

static bool parseRadioPacket(const uint8_t *data,
                             size_t length,
                             ParsedPacketMeta *meta) {
  if (data == nullptr || meta == nullptr) {
    return false;
  }

  if (length == kPacketSize) {
    PacketHeaderV2 header = {};
    if (!validatePacketV2(data, length, &header)) {
      return false;
    }
    meta->protocol_version = header.protocol_version;
    meta->device_type = header.device_type;
    meta->device_id = header.device_id;
    meta->team_id = header.team_id;
    meta->message_type = header.message_type;
    return true;
  }

  if (length == kLegacyPacketSize) {
    LegacyPacketV1 legacy = {};
    memcpy(&legacy, data, sizeof(legacy));
    if (legacy.magic != kPacketMagic || legacy.protocol_version != 1 ||
        legacy.packet_size != kLegacyPacketSize ||
        legacy.crc32 != crc32V2(data, sizeof(legacy) - kPacketCrcSize)) {
      return false;
    }
    meta->protocol_version = legacy.protocol_version;
    meta->device_type = legacy.device_type;
    // Existing V1 sensors identify themselves by their wearer team only.
    meta->device_id = legacy.device_type == static_cast<uint8_t>(DeviceType::SENSOR)
                          ? legacy.team_id
                          : 0;
    meta->team_id = legacy.team_id;
    meta->message_type = legacy.message_type;
    return true;
  }

  return false;
}

static bool isRefereeScoreEvent(const ParsedPacketMeta &packet) {
  return packet.device_type == static_cast<uint8_t>(DeviceType::REFEREE_CONTROLLER) &&
         packet.message_type == static_cast<uint8_t>(MessageType::REFEREE_EVENT);
}

static void enqueueReceivedPacket(const uint8_t *source_mac,
                                  int8_t rssi,
                                  const uint8_t *data,
                                  int length) {
  if (source_mac == nullptr || data == nullptr || length <= 0 ||
      static_cast<size_t>(length) > kMaxPacketSize) {
    ++g_bad_packets;
    return;
  }

  ParsedPacketMeta packet_meta = {};
  if (!parseRadioPacket(data, static_cast<size_t>(length), &packet_meta) ||
      !hasPlausiblePacket(packet_meta)) {
    ++g_bad_packets;
    return;
  }

  if (!isAuthorizedSource(source_mac, packet_meta)) {
    ++g_rejected_sources;
    return;
  }

  QueuedRx item = {};
  memcpy(item.source_mac, source_mac, sizeof(item.source_mac));
  item.gateway_rx_time_us = static_cast<uint32_t>(esp_timer_get_time());
  item.rssi = rssi;
  item.packet_length = static_cast<uint8_t>(length);
  memcpy(item.packet, data, item.packet_length);

  // A remote score queue is drained before raw telemetry. FIFO ordering is
  // retained inside each class, so a busy sensor stream cannot delay a score.
  QueueHandle_t target_queue =
      isRefereeScoreEvent(packet_meta) ? g_referee_queue : g_telemetry_queue;

  // This callback is a Wi-Fi task, not an ISR. A zero timeout ensures it
  // returns immediately even if USB Serial is temporarily slower than radio.
  if (xQueueSend(target_queue, &item, 0) != pdPASS) {
    ++g_queue_overflows;
    return;
  }

  ++g_valid_packets;
}

// Arduino-ESP32 Core 3.x exposes RSSI/channel in esp_now_recv_info_t.  Core
// 2.x has the older three-argument callback, so V2 supports both during the
// migration.  Core 2 records RSSI as 0 and the configured fixed channel.
#if ESP_ARDUINO_VERSION_MAJOR >= 3
static void onEspNowReceive(const esp_now_recv_info_t *receive_info,
                            const uint8_t *data,
                            int length) {
  if (receive_info == nullptr) {
    ++g_bad_packets;
    return;
  }
  const int8_t rssi = receive_info->rx_ctrl == nullptr ? 0 : receive_info->rx_ctrl->rssi;
  enqueueReceivedPacket(receive_info->src_addr, rssi, data, length);
}
#else
static void onEspNowReceive(const uint8_t *source_mac,
                            const uint8_t *data,
                            int length) {
  enqueueReceivedPacket(source_mac, 0, data, length);
}
#endif

// ---------------------------------------------------------------------------
// Laptop-compatible USB Serial envelope (no COBS)
// ---------------------------------------------------------------------------
// Exact bytes expected by nunchaku_score/protocol.py:
//   0..1   0xA5, 0x5A (SOF)
//   2      Serial version = 1
//   3      raw radio packet length
//   4..7   Gateway monotonic reception time in microseconds (uint32 LE)
//   8..13  source MAC
//   14     RSSI (int8; 0 on Arduino-ESP32 Core 2.x)
//   15..   original radio packet, byte-for-byte unchanged
//   last4  CRC32 over bytes 2 through the last radio byte (SOF excluded)

static constexpr uint8_t kSerialSof0 = 0xA5;
static constexpr uint8_t kSerialSof1 = 0x5A;
static constexpr uint8_t kSerialProtocolVersion = 1;
static constexpr size_t kSerialHeaderSize = 15;
static constexpr size_t kSerialFrameMaxSize =
    kSerialHeaderSize + kMaxPacketSize + kPacketCrcSize;
static uint8_t g_serial_frame[kSerialFrameMaxSize];

static void appendU32LE(uint8_t *buffer, size_t *offset, uint32_t value) {
  for (uint8_t shift = 0; shift < 32; shift += 8) {
    buffer[(*offset)++] = static_cast<uint8_t>((value >> shift) & 0xFFu);
  }
}

static bool forwardOnePacket(const QueuedRx &item) {
  size_t offset = 0;
  g_serial_frame[offset++] = kSerialSof0;
  g_serial_frame[offset++] = kSerialSof1;
  g_serial_frame[offset++] = kSerialProtocolVersion;
  g_serial_frame[offset++] = item.packet_length;
  appendU32LE(g_serial_frame, &offset, item.gateway_rx_time_us);
  memcpy(g_serial_frame + offset, item.source_mac, sizeof(item.source_mac));
  offset += sizeof(item.source_mac);
  g_serial_frame[offset++] = static_cast<uint8_t>(item.rssi);
  memcpy(g_serial_frame + offset, item.packet, item.packet_length);
  offset += item.packet_length;

  // The host intentionally excludes SOF bytes from the outer CRC.
  const uint32_t serial_crc = crc32V2(g_serial_frame + 2, offset - 2);
  appendU32LE(g_serial_frame, &offset, serial_crc);

  // No debug text may share this UART: it would corrupt the binary stream.
  Serial.write(g_serial_frame, offset);
  return true;
}

static void sendTimeSync(uint64_t now_us) {
  TimeSyncPayloadV2 payload = {};
  payload.gateway_time_us = static_cast<uint32_t>(now_us);
  payload.sync_sequence = g_time_sync_sequence++;

  uint8_t packet[kMaxPacketSize] = {};
  const size_t packet_length =
      buildPacketV2(packet, sizeof(packet), DeviceType::GATEWAY, 0, TeamId::NONE,
                    MessageType::TIME_SYNC, PACKET_FLAG_NONE, g_boot_id,
                    payload.sync_sequence, payload.gateway_time_us, &payload,
                    sizeof(payload));
  if (packet_length > 0) {
    esp_now_send(kBroadcastMac, packet, packet_length);
  }
}

static bool startEspNowGateway() {
  WiFi.mode(WIFI_STA);
  WiFi.disconnect();
  esp_wifi_set_ps(WIFI_PS_NONE);

  if (esp_wifi_set_channel(kEspNowChannel, WIFI_SECOND_CHAN_NONE) != ESP_OK) {
    return false;
  }
  if (esp_now_init() != ESP_OK) {
    return false;
  }

  esp_now_peer_info_t broadcast_peer = {};
  memcpy(broadcast_peer.peer_addr, kBroadcastMac, sizeof(kBroadcastMac));
  broadcast_peer.channel = kEspNowChannel;
  broadcast_peer.ifidx = WIFI_IF_STA;
  broadcast_peer.encrypt = false;
  if (esp_now_add_peer(&broadcast_peer) != ESP_OK) {
    esp_now_deinit();
    return false;
  }

  if (esp_now_register_recv_cb(onEspNowReceive) != ESP_OK) {
    esp_now_deinit();
    return false;
  }
  return true;
}

void setup() {
  // This port is an exclusively binary machine interface after setup().
  Serial.begin(kSerialBaud);

  g_telemetry_queue = xQueueCreate(kTelemetryQueueDepth, sizeof(QueuedRx));
  g_referee_queue = xQueueCreate(kRefereeQueueDepth, sizeof(QueuedRx));
  if (g_telemetry_queue == nullptr || g_referee_queue == nullptr) {
    while (true) {
      delay(1000);
    }
  }

  while (!startEspNowGateway()) {
    delay(500);
  }

  g_boot_id = esp_random();
  g_next_time_sync_us = static_cast<uint64_t>(esp_timer_get_time()) + 100000ULL;
}

void loop() {
  QueuedRx item = {};
  // Always drain discrete referee events first; each queue itself is FIFO.
  while (xQueueReceive(g_referee_queue, &item, 0) == pdPASS) {
    forwardOnePacket(item);
  }
  while (xQueueReceive(g_telemetry_queue, &item, 0) == pdPASS) {
    forwardOnePacket(item);
  }

  const uint64_t now_us = static_cast<uint64_t>(esp_timer_get_time());
  if (now_us >= g_next_time_sync_us) {
    sendTimeSync(now_us);
    g_next_time_sync_us = now_us + kTimeSyncPeriodUs;
  }
  delay(1);
}

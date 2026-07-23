/*
 * ESP32-C3 SuperMini + MPU6050 raw sender, protocol V2
 *
 * This firmware deliberately sends unscaled MPU6050 register samples.  It
 * does not calculate jerk, gyro magnitude, hit_detected, or a score.  Those
 * decisions belong on the laptop.
 *
 * Target: Arduino-ESP32 Core 3.x / PlatformIO, ESP32-C3 SuperMini.
 */

#include <Arduino.h>
#include <WiFi.h>
#include <Wire.h>
#include <esp_arduino_version.h>
#include <esp_now.h>
#include <esp_system.h>
#include <esp_timer.h>
#include <esp_wifi.h>

#include "../shared/protocol_v2.h"

using namespace nunchaku::protocol_v2;

// ---------------------------------------------------------------------------
// Per-board configuration
// ---------------------------------------------------------------------------

// Build/flash one board with SENSOR_TEAM=1 (RED) and the other with =2 (BLUE).
#ifndef SENSOR_TEAM
#define SENSOR_TEAM 1
#endif

static_assert(SENSOR_TEAM == static_cast<int>(TeamId::RED) ||
                  SENSOR_TEAM == static_cast<int>(TeamId::BLUE),
              "SENSOR_TEAM must be 1 (RED) or 2 (BLUE)");

static constexpr uint8_t kSensorDeviceId =
    (SENSOR_TEAM == static_cast<int>(TeamId::RED)) ? 1 : 2;
static constexpr TeamId kSensorTeam = static_cast<TeamId>(SENSOR_TEAM);

static constexpr uint8_t kEspNowChannel = 1;
// Replace with the STA MAC printed by the V2 Gateway after flashing it.
static const uint8_t kGatewayMac[6] = {0x70, 0x4B, 0xCA, 0x26, 0x3A, 0x50};

static constexpr uint8_t kSdaPin = 5;
static constexpr uint8_t kSclPin = 6;
static constexpr uint8_t kMpuAddress = 0x68;

// Battery monitoring is opt-in because the ESP32-C3 SuperMini does not route
// a battery voltage to a universal ADC pin. Set SENSOR_BATTERY_ADC_PIN to the
// divider-output GPIO when the hardware is wired; -1 reports no value.
#ifndef SENSOR_BATTERY_ADC_PIN
#define SENSOR_BATTERY_ADC_PIN -1
#endif
#ifndef SENSOR_BATTERY_DIVIDER_RATIO
#define SENSOR_BATTERY_DIVIDER_RATIO 2.0f
#endif
static constexpr int kBatteryAdcPin = SENSOR_BATTERY_ADC_PIN;
static constexpr float kBatteryDividerRatio = SENSOR_BATTERY_DIVIDER_RATIO;

// The earlier field-proven sender used an 80 MHz CPU and 50 ESP-NOW sends per
// second. V2 carries two raw samples per packet, so 100 Hz sampling keeps that
// radio rate while retaining raw data for the laptop detector.
static constexpr uint16_t kSamplePeriodUs = 10000;  // 100 Hz.
static constexpr uint8_t kSamplesPerPacket = 2;     // 50 ESP-NOW packets/s.
static constexpr uint8_t kCpuFrequencyMhz = 80;
static constexpr uint64_t kHeartbeatPeriodUs = 1000000ULL;
static constexpr uint64_t kMpuRetryPeriodUs = 1000000ULL;
static constexpr uint64_t kClockSyncTimeoutUs = 3000000ULL;
static constexpr uint8_t kMinimumClockSyncSamples = 5;
static constexpr uint32_t kMaxClockSyncJitterUs = 3000;
static constexpr uint64_t kBatterySamplePeriodUs = 2000000ULL;
static constexpr uint8_t kConsecutiveReadErrorsBeforeReset = 5;
static constexpr uint8_t kConsecutiveTxFailuresBeforeBackoff = 4;
static constexpr uint8_t kConsecutiveBusyBatchesBeforeError = 3;
static constexpr uint32_t kTxCallbackTimeoutUs = 100000U;
static constexpr uint64_t kRadioUnavailableBackoffUs = 1000000ULL;

static_assert(kSamplesPerPacket > 0 && kSamplesPerPacket <= 2,
              "kSamplesPerPacket does not fit in a V2 packet");

// ---------------------------------------------------------------------------
// Runtime state
// ---------------------------------------------------------------------------

static uint32_t g_boot_id = 0;
static uint32_t g_sequence = 0;
static volatile bool g_tx_in_flight = false;
static volatile uint32_t g_tx_started_us = 0;
static volatile uint32_t g_tx_callback_failures = 0;
static volatile uint8_t g_consecutive_tx_failures = 0;
static volatile bool g_radio_backoff_requested = false;
static volatile bool g_transport_error_since_last_packet = false;
static volatile int32_t g_gateway_clock_offset_us = 0;
static volatile uint8_t g_clock_sync_samples = 0;
static volatile uint32_t g_clock_sync_jitter_us = UINT32_MAX;
static volatile bool g_clock_synced = false;
static volatile uint64_t g_last_clock_sync_local_us = 0;
static uint8_t g_tx_buffer[kMaxPacketSize];

static bool g_mpu_ready = false;
static uint8_t g_consecutive_read_errors = 0;
static uint8_t g_consecutive_tx_busy_batches = 0;
static uint8_t g_pending_packet_flags = PACKET_FLAG_NONE;
static uint64_t g_next_sample_us = 0;
static uint64_t g_next_heartbeat_us = 0;
static uint64_t g_next_mpu_retry_us = 0;
static uint64_t g_radio_backoff_until_us = 0;
static uint64_t g_next_battery_sample_us = 0;
static uint16_t g_battery_millivolts = 0;

static ImuRawSampleV2 g_batch[kSamplesPerPacket];
static uint8_t g_batch_count = 0;
static uint64_t g_batch_first_sample_time_us = 0;

static uint32_t g_samples_read = 0;
static uint32_t g_i2c_read_errors = 0;
static uint32_t g_tx_enqueue_errors = 0;
static uint32_t g_raw_batches_dropped = 0;

static uint64_t nowMicros64() {
  return static_cast<uint64_t>(esp_timer_get_time());
}

static bool batteryMonitorEnabled() {
  return kBatteryAdcPin >= 0 && kBatteryDividerRatio > 0.0f;
}

static void configureBatteryMonitor() {
  if (!batteryMonitorEnabled()) {
    return;
  }
  analogReadResolution(12);
  analogSetPinAttenuation(kBatteryAdcPin, ADC_11db);
}

static void sampleBatteryWhenDue(uint64_t now_us) {
  if (!batteryMonitorEnabled() || now_us < g_next_battery_sample_us) {
    return;
  }
  const uint32_t pin_millivolts = analogReadMilliVolts(kBatteryAdcPin);
  const uint32_t pack_millivolts = static_cast<uint32_t>(
      static_cast<float>(pin_millivolts) * kBatteryDividerRatio + 0.5f);
  g_battery_millivolts = static_cast<uint16_t>(
      pack_millivolts > UINT16_MAX ? UINT16_MAX : pack_millivolts);
  g_next_battery_sample_us = now_us + kBatterySamplePeriodUs;
}

static int32_t wrappedTimeDifference(uint32_t later_us, uint32_t earlier_us) {
  return static_cast<int32_t>(later_us - earlier_us);
}

static bool clockIsSynced(uint64_t now_us) {
  return g_clock_synced && now_us - g_last_clock_sync_local_us <= kClockSyncTimeoutUs;
}

static uint32_t timestampForPacket(uint64_t local_time_us, bool synced) {
  if (!synced) {
    return static_cast<uint32_t>(local_time_us);
  }
  return static_cast<uint32_t>(static_cast<int64_t>(local_time_us) +
                               g_gateway_clock_offset_us);
}

static void noteTxFailure() {
  if (g_consecutive_tx_failures < UINT8_MAX) {
    ++g_consecutive_tx_failures;
  }
  if (g_consecutive_tx_failures >= kConsecutiveTxFailuresBeforeBackoff) {
    g_radio_backoff_requested = true;
  }
}

static void applyRadioBackoff(uint64_t now_us) {
  if (!g_radio_backoff_requested) {
    return;
  }

  g_radio_backoff_requested = false;
  g_radio_backoff_until_us = now_us + kRadioUnavailableBackoffUs;
}

static bool radioBackoffActive(uint64_t now_us) {
  return now_us < g_radio_backoff_until_us;
}

static bool writeMpuRegister(uint8_t reg, uint8_t value) {
  Wire.beginTransmission(kMpuAddress);
  Wire.write(reg);
  Wire.write(value);
  return Wire.endTransmission(true) == 0;
}

static bool configureMpu6050() {
  // DLPF=44 Hz, internal rate=1 kHz, SMPLRT_DIV=9 -> 100 Hz register update.
  return writeMpuRegister(0x6B, 0x00) &&  // PWR_MGMT_1: wake.
         writeMpuRegister(0x1A, 0x03) &&  // CONFIG: DLPF.
         writeMpuRegister(0x19, 0x09) &&  // SMPLRT_DIV.
         writeMpuRegister(0x1C, 0x18) &&  // ACCEL_CONFIG: +/-16 g.
         writeMpuRegister(0x1B, 0x08);    // GYRO_CONFIG: +/-500 deg/s.
}

static int16_t readSigned16() {
  const uint16_t high = static_cast<uint8_t>(Wire.read());
  const uint16_t low = static_cast<uint8_t>(Wire.read());
  return static_cast<int16_t>((high << 8u) | low);
}

static bool readRawMpuSample(ImuRawSampleV2 *sample) {
  Wire.beginTransmission(kMpuAddress);
  Wire.write(0x3B);
  if (Wire.endTransmission(false) != 0) {
    return false;
  }

  const size_t received = Wire.requestFrom(kMpuAddress, static_cast<size_t>(14), true);
  if (received != 14 || Wire.available() < 14) {
    while (Wire.available() > 0) {
      Wire.read();
    }
    return false;
  }

  sample->ax = readSigned16();
  sample->ay = readSigned16();
  sample->az = readSigned16();
  (void)readSigned16();  // Temperature is read but not part of V2 raw payload.
  sample->gx = readSigned16();
  sample->gy = readSigned16();
  sample->gz = readSigned16();
  return true;
}

static void acceptTimeSync(const uint8_t *source_mac, const uint8_t *data, int length) {
  if (source_mac == nullptr || data == nullptr || length != static_cast<int>(kPacketSize) ||
      memcmp(source_mac, kGatewayMac, sizeof(kGatewayMac)) != 0) {
    return;
  }

  PacketHeaderV2 header = {};
  if (!validatePacketV2(data, static_cast<size_t>(length), &header) ||
      header.device_type != static_cast<uint8_t>(DeviceType::GATEWAY) ||
      header.message_type != static_cast<uint8_t>(MessageType::TIME_SYNC)) {
    return;
  }

  TimeSyncPayloadV2 payload = {};
  memcpy(&payload, payloadFromPacketV2(data), sizeof(payload));
  const uint32_t local_receive_us = static_cast<uint32_t>(nowMicros64());
  const int32_t observed_offset =
      wrappedTimeDifference(payload.gateway_time_us, local_receive_us);

  if (g_clock_sync_samples == 0) {
    g_gateway_clock_offset_us = observed_offset;
    g_clock_sync_samples = 1;
    g_clock_sync_jitter_us = UINT32_MAX;
    g_clock_synced = false;
  } else {
    const int32_t adjustment = observed_offset - g_gateway_clock_offset_us;
    // A broadcast normally arrives within a few milliseconds. A larger jump
    // indicates a Gateway restart or an implausible packet, so restart the
    // estimator instead of accepting a corrupted offset.
    if (adjustment < -20000 || adjustment > 20000) {
      g_gateway_clock_offset_us = observed_offset;
      g_clock_sync_samples = 1;
      g_clock_sync_jitter_us = UINT32_MAX;
      g_clock_synced = false;
    } else {
      g_gateway_clock_offset_us += adjustment / 4;
      const uint32_t adjustment_magnitude = adjustment < 0
                                                ? static_cast<uint32_t>(-static_cast<int64_t>(adjustment))
                                                : static_cast<uint32_t>(adjustment);
      if (g_clock_sync_jitter_us == UINT32_MAX) {
        g_clock_sync_jitter_us = adjustment_magnitude;
      } else {
        g_clock_sync_jitter_us = (g_clock_sync_jitter_us * 3U + adjustment_magnitude) / 4U;
      }
      if (g_clock_sync_samples < UINT8_MAX) {
        ++g_clock_sync_samples;
      }
    }
  }

  g_last_clock_sync_local_us = nowMicros64();
  g_clock_synced = g_clock_sync_samples >= kMinimumClockSyncSamples &&
                   g_clock_sync_jitter_us <= kMaxClockSyncJitterUs;
}

#if ESP_ARDUINO_VERSION_MAJOR >= 3
static void onEspNowReceive(const esp_now_recv_info_t *receive_info,
                            const uint8_t *data,
                            int length) {
  if (receive_info != nullptr) {
    acceptTimeSync(receive_info->src_addr, data, length);
  }
}
#else
static void onEspNowReceive(const uint8_t *source_mac, const uint8_t *data, int length) {
  acceptTimeSync(source_mac, data, length);
}
#endif

// Arduino-ESP32 Core 3.x send callback.  It is deliberately tiny because it
// runs in the Wi-Fi task; the next packet is created in loop().
static void onEspNowSend(const uint8_t *mac_addr, esp_now_send_status_t status) {
  (void)mac_addr;
  if (status != ESP_NOW_SEND_SUCCESS) {
    ++g_tx_callback_failures;
    noteTxFailure();
    g_transport_error_since_last_packet = true;
  } else {
    g_consecutive_tx_failures = 0;
  }
  g_tx_started_us = 0;
  g_tx_in_flight = false;
}

enum class TxResult : uint8_t {
  SENT,
  BUSY,
  FAILED,
};

// At most one send is outstanding, so g_tx_buffer stays valid until callback.
static TxResult transmitPacket(MessageType message_type,
                               uint8_t flags,
                               uint32_t source_time_us,
                               const void *payload,
                               size_t payload_length) {
  const uint32_t now_us = static_cast<uint32_t>(nowMicros64());
  if (g_tx_in_flight) {
    const uint32_t elapsed_us = now_us - g_tx_started_us;
    if (elapsed_us < kTxCallbackTimeoutUs) {
      return TxResult::BUSY;
    }

    // A missing callback used to leave this sensor permanently unable to send
    // raw data or heartbeats. Recover the slot and treat the timeout as a real
    // radio failure so scoring stays conservative while the radio recovers.
    g_tx_in_flight = false;
    g_tx_started_us = 0;
    ++g_tx_callback_failures;
    noteTxFailure();
    g_transport_error_since_last_packet = true;
  }

  if (g_transport_error_since_last_packet) {
    flags |= PACKET_FLAG_TRANSPORT_ERROR;
    g_transport_error_since_last_packet = false;
  }

  const size_t packet_length =
      buildPacketV2(g_tx_buffer, sizeof(g_tx_buffer), DeviceType::SENSOR,
                    kSensorDeviceId, kSensorTeam, message_type, flags, g_boot_id,
                    g_sequence++, source_time_us, payload, payload_length);
  if (packet_length == 0) {
    ++g_tx_enqueue_errors;
    g_transport_error_since_last_packet = true;
    return TxResult::FAILED;
  }

  g_tx_started_us = now_us;
  g_tx_in_flight = true;
  const esp_err_t result = esp_now_send(kGatewayMac, g_tx_buffer, packet_length);
  if (result != ESP_OK) {
    g_tx_in_flight = false;
    g_tx_started_us = 0;
    ++g_tx_enqueue_errors;
    noteTxFailure();
    g_transport_error_since_last_packet = true;
    return TxResult::FAILED;
  }
  return TxResult::SENT;
}

static void tryStartMpu(uint64_t now_us) {
  if (configureMpu6050()) {
    g_mpu_ready = true;
    g_consecutive_read_errors = 0;
    g_next_sample_us = now_us + kSamplePeriodUs;
    return;
  }

  g_mpu_ready = false;
  g_pending_packet_flags |= PACKET_FLAG_SENSOR_READ_ERROR;
  g_next_mpu_retry_us = now_us + kMpuRetryPeriodUs;
}

static void sendRawBatch() {
  if (g_batch_count == 0) {
    return;
  }

  if (radioBackoffActive(nowMicros64())) {
    ++g_raw_batches_dropped;
    g_pending_packet_flags |= PACKET_FLAG_TRANSPORT_ERROR;
    g_batch_count = 0;
    return;
  }

  ImuRawBatchPayloadV2 payload = {};
  payload.sample_period_us = kSamplePeriodUs;
  payload.sample_count = g_batch_count;
  payload.sensor_flags = g_pending_packet_flags;
  payload.battery_millivolts = g_battery_millivolts;
  memcpy(payload.samples, g_batch, g_batch_count * sizeof(ImuRawSampleV2));

  const bool synced = clockIsSynced(nowMicros64());
  uint8_t flags = g_pending_packet_flags;
  if (synced) {
    flags |= PACKET_FLAG_CLOCK_SYNCED;
    payload.sensor_flags |= PACKET_FLAG_CLOCK_SYNCED;
  }
  const TxResult transmit_result =
      transmitPacket(MessageType::SENSOR_RAW_BATCH, flags,
                     timestampForPacket(g_batch_first_sample_time_us, synced),
                     &payload, sizeof(payload));
  if (transmit_result == TxResult::SENT) {
    g_consecutive_tx_busy_batches = 0;
    g_pending_packet_flags = PACKET_FLAG_NONE;
  } else {
    ++g_raw_batches_dropped;
    if (transmit_result == TxResult::FAILED) {
      g_consecutive_tx_busy_batches = 0;
      g_pending_packet_flags |= PACKET_FLAG_TRANSPORT_ERROR;
    } else if (g_consecutive_tx_busy_batches < UINT8_MAX) {
      ++g_consecutive_tx_busy_batches;
      if (g_consecutive_tx_busy_batches >= kConsecutiveBusyBatchesBeforeError) {
        g_pending_packet_flags |= PACKET_FLAG_TRANSPORT_ERROR;
      }
    }
  }

  // Raw telemetry remains live: a busy/failed radio causes a visible sequence
  // gap rather than retransmitting stale motion later in the exchange.
  g_batch_count = 0;
}

static void sampleWhenDue(uint64_t now_us) {
  if (!g_mpu_ready || now_us < g_next_sample_us) {
    return;
  }

  if (now_us > g_next_sample_us + kSamplePeriodUs) {
    // The scheduler missed at least one sample.  Do not try to catch up with
    // an artificial burst; record quality degradation for the laptop instead.
    g_pending_packet_flags |= PACKET_FLAG_TRANSPORT_ERROR;
    g_next_sample_us = now_us + kSamplePeriodUs;
  } else {
    g_next_sample_us += kSamplePeriodUs;
  }

  ImuRawSampleV2 sample = {};
  if (!readRawMpuSample(&sample)) {
    ++g_i2c_read_errors;
    ++g_consecutive_read_errors;
    g_pending_packet_flags |= PACKET_FLAG_SENSOR_READ_ERROR;
    if (g_consecutive_read_errors >= kConsecutiveReadErrorsBeforeReset) {
      g_mpu_ready = false;
      g_batch_count = 0;
      g_next_mpu_retry_us = now_us + kMpuRetryPeriodUs;
    }
    return;
  }

  g_consecutive_read_errors = 0;
  if (g_batch_count == 0) {
    g_batch_first_sample_time_us = now_us;
  }
  g_batch[g_batch_count++] = sample;
  ++g_samples_read;

  if (g_batch_count >= kSamplesPerPacket) {
    sendRawBatch();
  }
}

static void sendHeartbeat(uint64_t now_us) {
  if (radioBackoffActive(now_us)) {
    g_next_heartbeat_us = g_radio_backoff_until_us;
    return;
  }

  HeartbeatPayloadV2 heartbeat = {};
  heartbeat.device_id = kSensorDeviceId;
  heartbeat.battery_millivolts = g_battery_millivolts;
  heartbeat.status = HEARTBEAT_STATUS_RADIO_READY;
  const bool synced = clockIsSynced(now_us);
  if (g_mpu_ready) {
    heartbeat.status |= HEARTBEAT_STATUS_IMU_READY;
  }
  if (synced) {
    heartbeat.status |= HEARTBEAT_STATUS_CLOCK_SYNCED;
  }

  uint8_t flags = g_pending_packet_flags;
  if (!g_mpu_ready) {
    flags |= PACKET_FLAG_SENSOR_READ_ERROR;
  }

  if (synced) {
    flags |= PACKET_FLAG_CLOCK_SYNCED;
  }

  if (transmitPacket(MessageType::HEARTBEAT, flags, timestampForPacket(now_us, synced), &heartbeat,
                     sizeof(heartbeat)) == TxResult::SENT) {
    g_pending_packet_flags = PACKET_FLAG_NONE;
    g_next_heartbeat_us = now_us + kHeartbeatPeriodUs;
  } else {
    // Let an in-flight raw batch finish first, then try liveness again soon.
    g_next_heartbeat_us = now_us + 20000ULL;
  }
}

static bool startEspNowSensor() {
  WiFi.mode(WIFI_STA);
  WiFi.disconnect();
  WiFi.setTxPower(WIFI_POWER_8_5dBm);
  // This matches the previous sender that was stable with the installed
  // Gateway. The lower CPU clock and 50 Hz packet rate keep its power use low.
  esp_wifi_set_ps(WIFI_PS_NONE);

  if (esp_wifi_set_channel(kEspNowChannel, WIFI_SECOND_CHAN_NONE) != ESP_OK) {
    return false;
  }
  if (esp_now_init() != ESP_OK) {
    return false;
  }

  esp_now_peer_info_t peer = {};
  memcpy(peer.peer_addr, kGatewayMac, sizeof(kGatewayMac));
  peer.channel = kEspNowChannel;
  peer.ifidx = WIFI_IF_STA;
  peer.encrypt = false;  // Enable PMK/LMK after device MAC provisioning.
  if (esp_now_add_peer(&peer) != ESP_OK) {
    esp_now_deinit();
    return false;
  }
  if (esp_now_register_send_cb(onEspNowSend) != ESP_OK) {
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
  setCpuFrequencyMhz(kCpuFrequencyMhz);
  Serial.begin(115200);  // Optional local debug port; not part of Gateway data.

  Wire.begin(kSdaPin, kSclPin);
  Wire.setClock(400000);
  Wire.setTimeOut(5);
  configureBatteryMonitor();

  while (!startEspNowSensor()) {
    delay(500);
  }

  g_boot_id = esp_random();
  const uint64_t now_us = nowMicros64();
  g_next_mpu_retry_us = now_us;
  g_next_heartbeat_us = now_us;
  g_next_battery_sample_us = now_us;
}

void loop() {
  const uint64_t now_us = nowMicros64();

  applyRadioBackoff(now_us);
  sampleBatteryWhenDue(now_us);

  if (!g_mpu_ready && now_us >= g_next_mpu_retry_us) {
    tryStartMpu(now_us);
  }

  sampleWhenDue(now_us);

  if (now_us >= g_next_heartbeat_us) {
    sendHeartbeat(now_us);
  }

  // This yields to FreeRTOS instead of busy-waiting, while still checking the
  // 500 Hz scheduler at least once per millisecond.
  delay(1);
}

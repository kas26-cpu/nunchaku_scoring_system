/*
 * ESP32-C3 SuperMini referee remote, protocol V2
 *
 * Inputs use INPUT_PULLUP: every button contact connects its GPIO to GND when
 * active. Six dedicated buttons encode the target team and score type directly:
 * RED/BLUE x HEAD/BODY/LEG. There is no team-selector state to get wrong.
 *
 * Target: Arduino-ESP32 Core 3.x / PlatformIO, ESP32-C3 SuperMini.
 */

#include <Arduino.h>
#include <WiFi.h>
#include <esp_now.h>
#include <esp_system.h>
#include <esp_timer.h>
#include <esp_wifi.h>

#include "../shared/protocol_v2.h"

using namespace nunchaku::protocol_v2;

// ---------------------------------------------------------------------------
// Per-remote configuration
// ---------------------------------------------------------------------------

#ifndef REFEREE_ID
#define REFEREE_ID 1
#endif

static_assert(REFEREE_ID >= 1 && REFEREE_ID <= 4,
              "REFEREE_ID must be in the range 1..4");

static constexpr uint8_t kRefereeId = REFEREE_ID;
static constexpr uint8_t kEspNowChannel = 1;
// Replace with the STA MAC printed by the V2 Gateway after flashing it.
static const uint8_t kGatewayMac[6] = {0x70, 0x4B, 0xCA, 0x26, 0x3A, 0x50};

// ESP32-C3 SuperMini defaults. Avoid GPIO2/GPIO8/GPIO9 because they are
// boot-strapping pins on many C3 boards. GPIO0/1/3/4/5/6 are normal GPIOs on
// ESP32-C3, generally exposed on SuperMini boards; verify the board's printed
// pinout before wiring.
// Every button connects its named GPIO to GND when pressed.
static constexpr uint8_t kRedHeadButtonPin = 0;
static constexpr uint8_t kRedBodyButtonPin = 1;
static constexpr uint8_t kRedLegButtonPin = 3;
static constexpr uint8_t kBlueHeadButtonPin = 4;
static constexpr uint8_t kBlueBodyButtonPin = 5;
static constexpr uint8_t kBlueLegButtonPin = 6;

static constexpr uint32_t kDebounceMs = 30;
static constexpr uint8_t kScoreTransmitAttempts = 3;
static constexpr uint32_t kScoreRetryGapMs = 25;
static constexpr uint32_t kHeartbeatPeriodMs = 1000;
static constexpr uint8_t kPendingScoreQueueDepth = 8;

// ---------------------------------------------------------------------------
// Runtime state
// ---------------------------------------------------------------------------

struct ButtonState {
  uint8_t pin;
  TeamId target_team;
  ScoreType score_type;
  bool raw_pressed;
  bool stable_pressed;
  uint32_t raw_changed_at_ms;
};

struct PendingScore {
  uint32_t event_id;
  ScoreType score_type;
  TeamId target_team;
  uint64_t pressed_at_us;
  uint8_t retry_index;
  uint32_t next_attempt_at_ms;
};

static ButtonState g_buttons[] = {
    {kRedHeadButtonPin, TeamId::RED, ScoreType::HEAD_3_POINTS, false, false, 0},
    {kRedBodyButtonPin, TeamId::RED, ScoreType::BODY_2_POINTS, false, false, 0},
    {kRedLegButtonPin, TeamId::RED, ScoreType::LEG_1_POINT, false, false, 0},
    {kBlueHeadButtonPin, TeamId::BLUE, ScoreType::HEAD_3_POINTS, false, false, 0},
    {kBlueBodyButtonPin, TeamId::BLUE, ScoreType::BODY_2_POINTS, false, false, 0},
    {kBlueLegButtonPin, TeamId::BLUE, ScoreType::LEG_1_POINT, false, false, 0},
};

static PendingScore g_pending_scores[kPendingScoreQueueDepth] = {};
static uint8_t g_score_queue_head = 0;
static uint8_t g_score_queue_tail = 0;
static uint8_t g_score_queue_count = 0;
static bool g_has_active_score = false;
static PendingScore g_active_score = {};

static uint32_t g_boot_id = 0;
static uint32_t g_sequence = 0;
static uint32_t g_next_event_id = 1;
static uint32_t g_next_heartbeat_at_ms = 0;
static uint32_t g_accepted_press_count = 0;
static uint32_t g_dropped_press_count = 0;
static uint32_t g_tx_enqueue_errors = 0;
static volatile uint32_t g_tx_callback_failures = 0;
static volatile bool g_tx_in_flight = false;
static volatile bool g_transport_error_since_last_packet = false;
static uint8_t g_tx_buffer[kMaxPacketSize];

static uint64_t nowMicros64() {
  return static_cast<uint64_t>(esp_timer_get_time());
}

static bool timeReached(uint32_t now, uint32_t deadline) {
  return static_cast<int32_t>(now - deadline) >= 0;
}

static void onEspNowSend(const uint8_t *mac_addr, esp_now_send_status_t status) {
  (void)mac_addr;
  if (status != ESP_NOW_SEND_SUCCESS) {
    ++g_tx_callback_failures;
    g_transport_error_since_last_packet = true;
  }
  g_tx_in_flight = false;
}

// At most one send is outstanding, so this static buffer remains unchanged
// until ESP-NOW invokes onEspNowSend().
static bool transmitPacket(TeamId header_team,
                           MessageType message_type,
                           uint8_t flags,
                           uint32_t source_time_us,
                           const void *payload,
                           size_t payload_length) {
  if (g_tx_in_flight) {
    return false;
  }

  if (g_transport_error_since_last_packet) {
    flags |= PACKET_FLAG_TRANSPORT_ERROR;
    g_transport_error_since_last_packet = false;
  }

  const size_t packet_length =
      buildPacketV2(g_tx_buffer, sizeof(g_tx_buffer), DeviceType::REFEREE_CONTROLLER,
                    kRefereeId, header_team, message_type, flags, g_boot_id,
                    g_sequence++, source_time_us, payload, payload_length);
  if (packet_length == 0) {
    ++g_tx_enqueue_errors;
    return false;
  }

  g_tx_in_flight = true;
  const esp_err_t result = esp_now_send(kGatewayMac, g_tx_buffer, packet_length);
  if (result != ESP_OK) {
    g_tx_in_flight = false;
    ++g_tx_enqueue_errors;
    g_transport_error_since_last_packet = true;
    return false;
  }
  return true;
}

static bool enqueueScore(ScoreType score_type, TeamId target_team, uint64_t pressed_at_us,
                         uint32_t now_ms) {
  if (g_score_queue_count >= kPendingScoreQueueDepth) {
    ++g_dropped_press_count;
    return false;
  }

  PendingScore &entry = g_pending_scores[g_score_queue_tail];
  entry.event_id = g_next_event_id++;
  entry.score_type = score_type;
  entry.target_team = target_team;
  entry.pressed_at_us = pressed_at_us;
  entry.retry_index = 0;
  entry.next_attempt_at_ms = now_ms;

  g_score_queue_tail = (g_score_queue_tail + 1u) % kPendingScoreQueueDepth;
  ++g_score_queue_count;
  ++g_accepted_press_count;
  return true;
}

static void pollButton(ButtonState *button, uint32_t now_ms) {
  const bool raw_pressed = digitalRead(button->pin) == LOW;
  if (raw_pressed != button->raw_pressed) {
    button->raw_pressed = raw_pressed;
    button->raw_changed_at_ms = now_ms;
  }

  if (raw_pressed == button->stable_pressed ||
      now_ms - button->raw_changed_at_ms < kDebounceMs) {
    return;
  }

  button->stable_pressed = raw_pressed;
  if (button->stable_pressed) {
    // The button itself encodes both team and score type; no mode/selector is
    // sampled at this moment, eliminating an entire class of operator error.
    enqueueScore(button->score_type, button->target_team, nowMicros64(), now_ms);
  }
}

static void sendOneScoreAttempt(PendingScore *score) {
  RefereeEventPayloadV2 payload = {};
  payload.event_id = score->event_id;
  payload.target_team = static_cast<uint8_t>(score->target_team);
  payload.attack = static_cast<uint8_t>(score->score_type);
  payload.pressed = 1;
  payload.controller_id = kRefereeId;
  payload.battery_millivolts = 0;

  const uint8_t flags = PACKET_FLAG_NONE;

  if (transmitPacket(score->target_team, MessageType::REFEREE_EVENT, flags,
                     static_cast<uint32_t>(score->pressed_at_us), &payload,
                     sizeof(payload))) {
    ++score->retry_index;
  } else if (!g_tx_in_flight) {
    // Immediate ESP-NOW enqueue errors still consume a retry slot.  A busy
    // transmitter does not: wait for its callback before reusing the buffer.
    ++score->retry_index;
  }
}

static void processScoreQueue(uint32_t now_ms) {
  if (!g_has_active_score && g_score_queue_count > 0) {
    g_active_score = g_pending_scores[g_score_queue_head];
    g_score_queue_head = (g_score_queue_head + 1u) % kPendingScoreQueueDepth;
    --g_score_queue_count;
    g_has_active_score = true;
  }

  if (!g_has_active_score || !timeReached(now_ms, g_active_score.next_attempt_at_ms)) {
    return;
  }

  if (g_tx_in_flight) {
    g_active_score.next_attempt_at_ms = now_ms + 2u;
    return;
  }

  sendOneScoreAttempt(&g_active_score);
  if (g_active_score.retry_index >= kScoreTransmitAttempts) {
    g_has_active_score = false;
  } else {
    g_active_score.next_attempt_at_ms = now_ms + kScoreRetryGapMs;
  }
}

static void sendHeartbeat(uint32_t now_ms) {
  if (g_tx_in_flight) {
    g_next_heartbeat_at_ms = now_ms + 20u;
    return;
  }

  HeartbeatPayloadV2 heartbeat = {};
  heartbeat.device_id = kRefereeId;
  heartbeat.battery_millivolts = 0;  // Configure a board-specific ADC if needed.
  heartbeat.status = HEARTBEAT_STATUS_RADIO_READY | HEARTBEAT_STATUS_INPUTS_READY;

  if (transmitPacket(TeamId::NONE, MessageType::HEARTBEAT, PACKET_FLAG_NONE,
                     static_cast<uint32_t>(nowMicros64()),
                     &heartbeat, sizeof(heartbeat))) {
    g_next_heartbeat_at_ms = now_ms + kHeartbeatPeriodMs;
  } else {
    g_next_heartbeat_at_ms = now_ms + 20u;
  }
}

static bool startEspNowRemote() {
  WiFi.mode(WIFI_STA);
  WiFi.disconnect();
  WiFi.setTxPower(WIFI_POWER_8_5dBm);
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
  return true;
}

static void setupInputs() {
  for (ButtonState &button : g_buttons) {
    pinMode(button.pin, INPUT_PULLUP);
    const bool starts_pressed = digitalRead(button.pin) == LOW;
    button.raw_pressed = starts_pressed;
    button.stable_pressed = starts_pressed;
    button.raw_changed_at_ms = millis();
  }
}

void setup() {
  Serial.begin(115200);  // Optional local debug port; never sent to Gateway.
  setupInputs();

  while (!startEspNowRemote()) {
    delay(500);
  }

  g_boot_id = esp_random();
  g_next_heartbeat_at_ms = millis();
}

void loop() {
  const uint32_t now_ms = millis();
  for (ButtonState &button : g_buttons) {
    pollButton(&button, now_ms);
  }
  processScoreQueue(now_ms);

  if (timeReached(now_ms, g_next_heartbeat_at_ms)) {
    sendHeartbeat(now_ms);
  }

  delay(1);
}

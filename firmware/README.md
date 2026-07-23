# Firmware V2 — Nunchaku scoring system

This directory contains firmware for two raw MPU6050 sensor nodes, four
referee remotes, and one ESP32 Gateway. The laptop remains the only component
that detects impacts, compares timing, applies 3-of-4 referee quorum, awards
points, and records the match.

```text
2 × ESP32-C3 + MPU6050 ──ESP-NOW──┐
4 × ESP32-C3 remotes ───ESP-NOW───┼── ESP32 Gateway ──USB Serial── laptop
                                  └────────────────────────────────────────
```

## Files

| File | Target | Role |
| --- | --- | --- |
| `shared/protocol_v2.h` | all firmware | Exact fixed 64-byte V2 radio protocol. |
| `gateway/esp32_gateway_v2.cpp` | ESP32 Dev Module | Validates, prioritizes, and forwards raw V1/V2 radio packets. |
| `sensor/esp32_c3_raw_mpu6050_v2.cpp` | ESP32-C3 + MPU6050 | Sends raw six-axis MPU6050 samples; no hit/score algorithm. |
| `referee_remote/esp32_c3_referee_remote_v2.cpp` | ESP32-C3 | Six direct buttons: Red/Blue × head/body/leg. |
| `platformio.ini` | PlatformIO | Build environments for all boards. |

Arduino-ESP32 Core 2.x and 3.x are supported. Core 3 provides packet RSSI to
the Gateway; Core 2 forwards RSSI as `0` because the old callback does not
expose that metadata.

## Migration and build

The Gateway accepts both existing **V1 (52-byte)** packets and new **V2
(64-byte)** packets. It validates each version separately and forwards it
byte-for-byte; it never treats V1 telemetry as V2 raw data. This permits the
current sender firmware to remain visible for diagnostics during migration.
Automatic head-impact scoring must use V2 raw batches.

Before flashing V2 nodes:

1. Replace `kGatewayMac` in sensor and remote firmware with the Gateway STA
   MAC.
2. Flash `sensor-red` on the Red sensor and `sensor-blue` on the Blue sensor.
3. Flash each referee environment exactly once so the controllers receive IDs
   1 through 4.
4. Populate `kAuthorizedDevices` in the Gateway and set
   `kAllowUnregisteredDevicesForBringup` to `false` before competition use.

From `firmware/`:

```text
pio run -e gateway -t upload
pio run -e sensor-red -t upload
pio run -e sensor-blue -t upload
pio run -e referee-1 -t upload
```

## Fixed V2 ESP-NOW packet

V2 is exactly 64 bytes, little-endian, matching the laptop's Python layout:

```text
<HBBBBBBB3xIII36sI
```

| Offset | Size | Field |
| ---: | ---: | --- |
| 0 | 2 | Magic `0x5343` |
| 2 | 1 | Protocol version `2` |
| 3 | 1 | Packet size `64` |
| 4..8 | 5 | Device type, device ID, team, message type, flags |
| 9..11 | 3 | Reserved zero bytes |
| 12..15 | 4 | `boot_id` |
| 16..19 | 4 | Per-device packet sequence |
| 20..23 | 4 | Device-local `source_time_us` (wraps at about 71.6 min) |
| 24..59 | 36 | Payload, always zero-padded to 36 bytes |
| 60..63 | 4 | CRC-32/IEEE over bytes 0..59 |

CRC-32 uses `init=0xFFFFFFFF`, reflected polynomial `0xEDB88320`, final XOR
`0xFFFFFFFF`; `CRC32("123456789")` is `0xCBF43926`.

### Sensor raw payload

The sensor packet payload is:

```text
<HBB + one or two <hhhhhh samples + battery_millivolts:u16 at bytes 28..29 + reserved zeros
```

- `<HBB>` is `sample_period_us`, `sample_count` (1–2), `sensor_flags`.
- Each sample is `ax, ay, az, gx, gy, gz` as signed, unscaled MPU6050 register
  values. Temperature is deliberately omitted because the laptop's V2 decoder
  expects six axes.
- `battery_millivolts` is the measured pack voltage. It is zero until the
  optional ADC divider is configured in the sensor build.
- Firmware configures MPU6050 for ±16 g (2048 LSB/g) and ±500 °/s
  (65.5 LSB/(°/s)); it sends two samples at 500 Hz per radio packet.

The sensor does not calculate jerk, gyro magnitude, `hit_detected`, or points.
`source_time_us` is local to that sensor, so the laptop must not compare it
across Red/Blue without a validated clock-sync strategy.

### Referee score payload

`REFEREE_EVENT` starts with this exact layout:

```text
<BBBBIH + zero padding to 36 bytes
```

It contains `controller_id`, `target_team`, `attack` (leg=1/body=2/head=3),
`pressed=1`, `event_id`, and `battery_millivolts` (zero when unavailable).
The remote sends three copies of one physical press, 25 ms apart, with the
same `(boot_id, event_id)`. The laptop must count only one such event.

### Heartbeat payload

Both V2 sensors and remotes send `HEARTBEAT` once per second:

| Bytes | Meaning |
| --- | --- |
| 0 | Device/controller ID |
| 1..2 | Battery millivolts, little-endian; zero if not measured |
| 3 | Status: bit 0 radio ready, bit 1 IMU ready, bit 2 remote inputs ready |
| 4..35 | Reserved zeros |

Raw sensor packets also carry `PACKET_FLAG_SENSOR_READ_ERROR` and
`PACKET_FLAG_TRANSPORT_ERROR` when applicable. A laptop UI should retain those
flags as health evidence rather than turn them directly into points.

### Sensor battery monitor

The ESP32-C3 SuperMini has no guaranteed onboard battery-voltage sense route,
so the firmware leaves it disabled by default. Connect the battery through a
resistor divider to an unused ADC-capable GPIO, never directly to the GPIO,
then add the actual wiring values to each sensor environment in
`firmware/platformio.ini`:

```ini
build_flags =
  -DSENSOR_TEAM=1
  -DSENSOR_BATTERY_ADC_PIN=4
  -DSENSOR_BATTERY_DIVIDER_RATIO=2.0f
```

`SENSOR_BATTERY_DIVIDER_RATIO` is `(R_top + R_bottom) / R_bottom`; `2.0f`
matches two equal resistors. GPIO4 is only an example: use the GPIO connected
to the divider on the actual board. The laptop displays an estimated 1S LiPo
percentage from the transmitted voltage; while the radio and MPU are active,
that percentage is an estimate rather than a fuel-gauge reading.

## Referee remote wiring — six direct buttons

All inputs use `INPUT_PULLUP`: every button connects its GPIO to GND when
pressed. These ESP32-C3 SuperMini defaults can be changed in source:

| Function | GPIO | Action |
| --- | ---: | --- |
| Red head / 3-point | 0 | Momentary button to GND |
| Red body / 2-point | 1 | Momentary button to GND |
| Red leg / 1-point | 3 | Momentary button to GND |
| Blue head / 3-point | 4 | Momentary button to GND |
| Blue body / 2-point | 5 | Momentary button to GND |
| Blue leg / 1-point | 6 | Momentary button to GND |

Each button has a fixed `target_team` and `score_type`; no team-selector state
is present. Avoid GPIO2, GPIO8, and GPIO9 on common ESP32-C3 SuperMini boards
because they are boot-strapping pins. Verify the silkscreen/pinout of the
specific SuperMini revision before soldering; clone boards can differ.

## Gateway USB Serial envelope

The Gateway USB Serial interface is binary-only at **921600 baud**. It emits
the exact envelope decoded by `nunchaku_score.protocol.FrameDecoder`; there is
no COBS, newline, or debug text on this port.

```text
0xA5 0x5A | version=1 | packet_len | gateway_rx_us:u32 LE |
source_mac:6 | rssi:i8 | raw_radio_packet | crc32:u32 LE
```

The outer CRC covers bytes beginning at `version` through the final raw radio
packet byte: SOF `0xA5 0x5A` is excluded. The embedded packet is copied without
any byte change. `gateway_rx_us` is also a wrapping 32-bit monotonic counter;
it is appropriate for receive ordering and link diagnostics, not as a
cross-device synchronized impact timestamp.

The Gateway keeps two FIFO queues:

- `REFEREE_EVENT` packets enter a 16-item priority queue.
- V1 telemetry, V2 raw batches, and heartbeats enter a 48-item telemetry queue.

The main loop always drains referee events first while preserving order inside
each class. This prevents raw sensor traffic from creating avoidable scoring
button latency. It does not manufacture radio QoS: ESP-NOW range/interference
must still be field-tested.

At 500 Hz with two samples per V2 packet, two sensors generate roughly 500
radio packets/s. The 921600-baud link has room for the ~83-byte outer frames;
115200 baud is not appropriate for this full raw-data rate.

## Security and control caveats

The provided bring-up configuration uses unencrypted ESP-NOW and an optional
MAC allow-list. CRC detects accidental corruption but does not authenticate a
sender or prevent replay. For competition use, provision all source MACs,
enable unicast PMK/LMK encryption, and retain laptop-side event deduplication
and audit logs.

`TIME_SYNC`, `COMMAND`, and `COMMAND_ACK` remain reserved message types. A
manager UI's initial “disable sensors” control must be a laptop scoring-policy
switch: retain raw recording but suppress automatic head-score decisions. A
future real radio disable requires an authenticated PC → Gateway → node command
path with acknowledgements.

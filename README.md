# Nunchaku Scoring System

Ứng dụng laptop cục bộ cho hệ thống hỗ trợ tính điểm Nunchaku: nhận packet ESP-NOW đã được Gateway chuyển tiếp qua USB Serial, xử lý raw MPU6050, tổng hợp phiếu của bốn trọng tài và lưu audit lịch sử trận đấu.

> Đây là hệ thống hỗ trợ đang ở giai đoạn R&D, không phải thiết bị chấm điểm đã được chứng nhận. Luôn giữ quyền review/ghi điểm thủ công của quản lý khi thử nghiệm thực tế.

## Chạy nhanh

Ứng dụng dùng Python chuẩn; chỉ cần `pyserial` khi cắm Gateway thật.

```powershell
cd "C:\Users\QUOC DAT\OneDrive\Tài liệu\nunchaku scoring system"
python -m venv .venv
.\.venv\Scripts\Activate.ps1
pip install -r requirements.txt
python app.py --open
```

Mở `http://127.0.0.1:8765` nếu trình duyệt không tự mở. Ứng dụng chỉ bind vào localhost, không mở điều khiển tính điểm ra mạng LAN.

Không có phần cứng vẫn có thể thử toàn bộ logic bằng mục **Phòng mô phỏng & kiểm thử** trong giao diện.

## Những màn hình đã có

- **Console quản lý:** bảng điểm lớn, timer/hiệp, kết nối Gateway, sức khỏe hai sensor và bốn remote, ma trận phiếu 4 trọng tài, timeline audit, manual score/undo, xuất JSON và bật/tắt auto-score sensor.
- **Màn hình khán giả:** mở bằng nút *Màn hình khán giả*, có thể đưa sang màn hình thứ hai hoặc trình chiếu toàn màn hình.
- **Lịch sử:** các quyết định chính thức lưu vào `data/nunchaku.sqlite3`; có thể xuất JSON. Bật *Lưu raw packet* khi cần thu data nghiên cứu, các packet sẽ ghi thành NDJSON trong `data/recordings/`.

## Luật được thực thi

```text
Sensor raw + cả hai sensor khỏe
  └─ Đòn đầu: laptop phát hiện impact, so thời điểm tại Gateway
       ├─ chênh lệch <= cửa sổ đồng thời → không tính đòn đầu
       └─ khác thời điểm → đội ra đòn sớm hơn +3

Sensor mất tín hiệu/lỗi hoặc quản lý tắt auto-score
  └─ Đòn đầu: fallback theo quorum remote

Remote mọi lúc
  └─ Đòn thân (+2) và chân (+1), hoặc mọi loại đòn trong fallback
       └─ >= 3/4 trọng tài chọn cùng một đội
            └─ lấy loại đòn có điểm cao nhất trong các phiếu của đội đó
```

Ví dụ đúng theo yêu cầu: bốn trọng tài đều chọn Đỏ, trong đó 2 người bấm thân và 2 người bấm đầu → **Đỏ +3**, không cộng `2 + 3` và không yêu cầu ba người phải cùng loại đòn.

Một pha chỉ tạo tối đa một quyết định tự động. Khi sensor cho đầu một đội nhưng quorum thân/chân lại cho đội đối diện, ứng dụng tạo **CẦN REVIEW**, không tự ý cộng điểm.

## Điểm cần biết về cảm biến mũ

Mặc định phần mềm hiểu rằng **mũ của người đeo bị va chạm**, vì vậy va chạm trên mũ Đỏ trao điểm cho Xanh, và ngược lại. Có thể đổi mapping đó trong Thiết lập nếu cách gắn sensor thực tế của bạn đo cú đánh do người đeo tạo ra thay vì cú va chạm nhận vào.

Việc so “ai nhanh hơn” dùng timestamp monotonic do Gateway đóng ở lúc nhận ESP-NOW, thay vì `millis()` riêng của từng ESP32 hoặc thứ tự Serial đến laptop. Chế độ `require_synced_sensor_clock` có sẵn để buộc fallback khi firmware chưa cung cấp đồng bộ clock đáng tin cậy; ở giai đoạn R&D nó mặc định tắt để dùng timing Gateway với cửa sổ an toàn có thể điều chỉnh.

## Firmware và giao thức

Thư mục [`firmware/`](firmware/) chứa bản mẫu protocol v2, sensor raw, Gateway forwarder và remote trọng tài. Gateway chỉ thêm *envelope* vận chuyển; payload radio bên trong được giữ nguyên byte-for-byte.

| Lớp | Vai trò |
|---|---|
| Sensor ESP32-C3 | Đọc raw MPU6050 `ax..az`, `gx..gz`, batch mẫu và gửi ESP-NOW; không tính điểm. |
| Remote ESP32-C3 | Gửi một sự kiện idempotent chứa `controller_id`, `target_team`, `attack`, `event_id`. |
| Gateway ESP32 | FIFO mọi packet nhận được và forward binary qua USB Serial; không coalesce, không tính điểm, không in Serial Plotter text trên cùng cổng. |
| Laptop | Validate CRC, dedupe, phát hiện impact, kiểm tra health, xử lý state machine, UI và audit. |

Serial envelope mà phần mềm laptop đọc:

```text
A5 5A | version:u8 | packet_len:u8 | gateway_rx_us:u32le |
source_mac:6 | rssi:i8 | raw ESP-NOW packet | crc32:u32le
```

CRC ngoài tính từ `version` đến hết raw packet. Radio packet v2 là fixed 64 byte, CRC32 riêng ở cuối. Tốc độ Serial khuyến nghị là **921600 baud**. Firmware v1 52 byte cũ vẫn hiện telemetry trên UI ở trạng thái `legacy`, nhưng không đủ raw sample để auto-score.

### Remote sáu nút trực tiếp

Mỗi remote trọng tài hiện dùng sáu nút độc lập: **Đỏ Đầu (+3), Đỏ Thân (+2), Đỏ Chân (+1), Xanh Đầu (+3), Xanh Thân (+2), Xanh Chân (+1)**. Không còn công tắc/chế độ chọn đội, nên packet luôn chứa đội và loại đòn trực tiếp từ nút vừa nhấn.

## Luồng triển khai phần cứng

1. Ghi MAC STA của Gateway vào `SERVER_MAC` trong firmware sensor/remote, đặt toàn bộ node cùng kênh ESP-NOW.
2. Biên dịch từng sensor với team/device ID đúng, rồi flash Gateway raw forwarder.
3. Chọn `921600` trong Gateway và UI, kết nối cổng COM trong panel quản lý.
4. Kiểm tra cả hai sensor có trạng thái `healthy`, rồi hiệu chuẩn ngưỡng Δ gia tốc/gyro bằng dữ liệu va chạm thật trước khi bật auto-score.
5. Test remote: mỗi lần bấm phải xuất hiện đúng hàng trọng tài, đội và loại đòn trong ma trận vote.
6. Chạy mô phỏng/thi đấu thử, rà audit JSON và chỉnh cửa sổ đồng thời, vote, lockout theo luật giải đấu.

## Kiểm thử

```powershell
python -m unittest discover -s tests -v
```

Bộ test bao phủ packet/CRC/frame bị chia nhỏ qua Serial; impact một bên, đồng thời, nhanh hơn; fallback 3/4; ưu tiên loại đòn; retry remote; và mâu thuẫn sensor–trọng tài.

## Cấu trúc mã

```text
app.py                         HTTP server local và static UI
nunchaku_score/protocol.py     packet v1/v2, CRC và Serial frame decoder
nunchaku_score/scoring.py      state machine và luật chấm điểm thuần
nunchaku_score/service.py      transport, sức khỏe thiết bị, audit integration
nunchaku_score/storage.py      SQLite + raw recording NDJSON
web/                           console quản lý và audience display
firmware/                      firmware mẫu Gateway/sensor/remote/protocol
tests/                         unit test logic quan trọng
```

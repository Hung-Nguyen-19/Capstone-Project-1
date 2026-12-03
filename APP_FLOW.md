# NetTopoAI — luồng khi chạy `app.py`

```mermaid
flowchart TD
    A[Chạy app.py] --> B[dashboard.api_server.serve]
    B --> C[Đọc RAG catalog và cấu hình LLM]
    B --> D[Tạo LiveMonitor]
    D --> E[EveAdapter: một phiên API EVE]
    E --> F[Đồng bộ node và topology]
    E --> G[Đọc trạng thái node, cổng và probe]
    E --> H[Thu thập cấu hình theo lịch]
    F --> I[JSON live_state, live_actual]
    G --> J[JSON trạng thái, events, findings]
    J --> N[Incident Manager: New / Ongoing / Resolved]
    N --> O[live_incidents.json + live_incidents.db]
    O --> L
    O --> P[Notifications: chính sách cảnh báo chung]
    G --> P
    P --> Q[notification_feed cho popup]
    Q --> L
    P --> R[Worker gửi Telegram]
    H --> K[JSON live_configs và Auto_Collect]
    I --> L[HTTP API localhost:8501]
    J --> L
    K --> L
    C --> L
    L --> M[Frontend dist: dashboard]
    M --> S[POST /api/chat]
    S --> T[Chọn nguồn theo câu hỏi]
    K --> T
    J --> T
    O --> T
    C --> T
    T --> U[OpenAI GPT-6.2 Sol]
    U --> M
```
  "power_interval": 20,        // Kiểm tra thiết bị bật/tắt trên EVE
  "status_interval": 20,       // Lịch kiểm tra trạng thái cổng qua CLI
  "topology_interval": 30,     // Phát hiện node mới và thay đổi đường nối
  "full_config_interval": 180, // Thu đầy đủ cấu hình, IP, VLAN, routing...

  "new_device_window": 120,    // Khoảng thời gian ưu tiên thu cấu hình node mới
  "new_device_retry": 20,      // Thử thu lại khi node mới đang khởi động

  "stale_after": 60,           // Quá 60 giây thiếu dữ liệu EVE thì trạng thái hết hạn
  "port_stale_after": 60,      // Quá 60 giây thiếu bằng chứng cổng mới thì hiện UNKNOWN

  "probe_workers": 6,         // Tối đa 6 tác vụ probe chạy đồng thời
  "config_workers": 4,        // Tối đa 4 tác vụ thu cấu hình chạy đồng thời
  "retry_after_error": 30     // Thời gian chờ thử lại khi vòng thu cấu hình gặp lỗi

## Trình tự thực tế

1. `app.py` đọc tham số host/port rồi gọi `dashboard.api_server.serve()`.
2. API nạp RAG từ `rules/catalog_2000_rag.jsonl` (tên file cũ được giữ để tương thích) và cấu hình LLM.
3. `serve()` tạo một `LiveMonitor`, gọi `monitor.start()` rồi mở HTTP server. Chỉ nên chạy một `app.py` cho lab/tài khoản đó.
4. `LiveMonitor` tạo một `EveAdapter` dùng chung phiên đăng nhập cho các vòng đồng bộ topology, trạng thái và cấu hình. Các vòng chạy nền độc lập; chu kỳ lấy mẫu nằm trong `monitoring/live_settings.json`.
5. Dữ liệu được ghi thành các JSON dưới `json/`; API `/api/live` trả trạng thái hiện thời, `/api/snapshot` trả dữ liệu dashboard. Khi gọi `/api/chat`, backend chọn cấu hình, quan sát EVE, finding/incident live, baseline và mục RAG liên quan theo câu hỏi rồi gửi ngữ cảnh cho OpenAI. Backend phục vụ frontend sau khi chạy `npm run build` để tạo `frontend/dist/`.
6. `Ctrl+C` dừng HTTP server và monitor. Tác vụ thu cấu hình không tự cấu hình thiết bị; collector đọc dữ liệu và lưu snapshot.

## Vai trò các dữ liệu

| Dữ liệu | Dùng để |
|---|---|
| `json/baseline.json` | Cấu hình mong muốn để đối chiếu |
| `json/Auto_Collect.json` | Snapshot cấu hình EVE thu được |
| `json/live_state.json`, `json/live_status/` | Trạng thái node/cổng mới nhất |
| `json/live_findings.json` | Kết quả đối chiếu realtime |
| `json/findings.json` | Kết quả compare theo pipeline offline |
| `json/live_incidents.json`, `json/live_incidents.db` | Vòng đời và lịch sử sự cố LIVE, tự cập nhật từ live_findings |
| `json/incidents.json`, `json/incidents.db` | Lịch sử pipeline thủ công/offline cũ, chỉ xem trong Archived history |
| `rules/catalog_2000_rag.jsonl` | Tri thức tham khảo được tìm theo mỗi câu hỏi chat và qua `/api/rag/search`; không phải bằng chứng lỗi hiện tại hay dữ liệu huấn luyện trọng số LLM |
| `rules/rules.json` + `rules/rule_engine.py` | Các họ kiểm tra Python thực sự chạy tự động |
| `monitoring/notifications.py`, `monitoring/telegram_notify.py` | Tạo thông báo chung, nhắc 60/120 giây và gửi Telegram độc lập trình duyệt |
| `.env` | OPENAI_API_KEY và cấu hình TELEGRAM_ENABLED/BOT_TOKEN/CHAT_ID trên máy chạy |

Hướng dẫn toàn bộ quá trình bằng văn bản: [WORKFLOW.md](WORKFLOW.md).

## Ghi chú phiên EVE

Chu kỳ cụ thể lấy từ `monitoring/live_settings.json`; cấu hình đang sử dụng là trạng thái/topology 30 giây và cấu hình đầy đủ 180 giây. API client có nhánh phát hiện HTTP 401/403/412 và đăng nhập lại. Cần xem log `topology_error`/lỗi API khi app chạy để xác nhận phiên EVE.

Web UI EVE và app dùng cùng `admin` có thể thay thế cookie phiên của nhau tùy phiên bản/cách EVE triển khai. Chạy một app duy nhất và kiểm tra lỗi thực tế; chu kỳ 30 giây không tự ngăn session timeout.

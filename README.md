# TopoNetAI

TopoNetAI giám sát một lab mạng trên EVE-NG. Ứng dụng thu topology, trạng thái thiết bị/cổng và cấu hình qua EVE API cùng CLI/SSH; đối chiếu với baseline; theo dõi vòng đời sự cố; hiển thị dashboard và hỗ trợ hỏi đáp bằng OpenAI có truy xuất tài liệu RAG.

Đây là **mã triển khai hiện tại** của nhóm. Dữ liệu quan sát, cấu hình lab và thông tin đăng nhập được tạo hoặc điền riêng trên từng máy, không nằm trong repository.

## Sơ đồ

### Workflow

![Workflow hiện tại](docs/workflow.png)

### System architecture

![System architecture hiện tại](docs/system_architecture.png)

File SVG để chỉnh sửa: [workflow.svg](docs/workflow.svg) · [system_architecture.svg](docs/system_architecture.svg). Xem thêm [luồng chạy chi tiết](WORKFLOW.md) và [sơ đồ luồng `app.py`](APP_FLOW.md).

Muốn tạo lại SVG/PNG sau khi chỉnh bố cục: cài `Pillow`, rồi chạy `python docs/generate_diagrams.py` và `python docs/render_svg_to_png.py`.

## Chức năng đã triển khai

- **Live monitor:** một phiên EVE API dùng chung; đọc inventory/topology và trạng thái theo chu kỳ, probe cổng và gateway, thu cấu hình đầy đủ bằng CLI/SSH.
- **Rule Engine:** chuẩn hóa và so sánh cấu hình thực tế với `json/baseline.json`; xuất finding, PASS và trường hợp thiếu bằng chứng. `rules/rules.json` là các rule thực thi, khác với catalog RAG.
- **Incident Manager:** lưu NEW, ONGOING, RESOLVED trong JSON và SQLite; không coi mất nguồn quan sát là bằng chứng sự cố đã tự hết.
- **Thông báo:** backend tạo một feed cho popup trên dashboard và Telegram tùy chọn; Telegram chạy độc lập với trình duyệt.
- **Assistant:** mỗi câu hỏi tìm mục liên quan trong `rules/catalog_2000_rag.jsonl`, rồi chọn thêm trạng thái EVE, cấu hình đã thu, finding, incident, event hoặc baseline theo nội dung hỏi. OpenAI trả lời dựa trên ngữ cảnh này và được yêu cầu nêu nguồn, Rule ID/Incident ID và thời điểm. Catalog RAG là **tài liệu tham khảo**, không phải kết quả phát hiện lỗi hiện tại.
- **Dashboard React:** Overview, Topology, Alerts, Devices và Assistant; dữ liệu lấy qua HTTP API Python cục bộ.

Ứng dụng không tự sửa cấu hình thiết bị. Chatbox hiện dùng OpenAI API; thư mục nghiên cứu/huấn luyện Qwen bên ngoài dự án này không tham gia luồng chạy của `app.py`. RAG hiện là tìm kiếm cục bộ theo từ khóa/BM25 và metadata, không dùng Chroma, Supabase hay API embeddings.

## Thành phần chính

| Đường dẫn | Vai trò |
|---|---|
| `app.py`, `dashboard/api_server.py` | Khởi động HTTP server, API và frontend đã build |
| `monitoring/live_monitor.py`, `monitoring/live_eve.py` | Vòng giám sát và một phiên EVE dùng chung |
| `nettopoai_auto_collect_json_main.py` | Parser/collector cấu hình được live monitor sử dụng |
| `comparator/`, `rules/rule_engine.py`, `rules/rules.json` | Chuẩn hóa, đối chiếu và đánh giá rule |
| `monitoring/incident_manager.py`, `monitoring/database.py` | Vòng đời incident và SQLite |
| `monitoring/notifications.py`, `monitoring/telegram_notify.py` | Popup feed và Telegram |
| `chatbot/realtime_chat.py`, `dashboard/rag_engine.py`, `dashboard/llm_client.py` | Chọn nguồn cho câu hỏi, tìm RAG và gọi OpenAI |
| `frontend/src/` | Giao diện React/TypeScript |
| `rules/catalog_2000_rag.jsonl`, `rules/catalog_2000.json` | Kho tri thức tham khảo cho truy xuất RAG |

## Chạy trên Windows

Yêu cầu: Python 3.12, Node.js và npm, quyền truy cập lab EVE-NG. Mở PowerShell **trong thư mục này**:

```powershell
py -3.12 -m venv .venv
.\.venv\Scripts\Activate.ps1
python -m pip install -r requirements-live.txt
Copy-Item .env.example .env
Copy-Item monitoring\live_settings.example.json monitoring\live_settings.json
Copy-Item json\baseline.example.json json\baseline.json
cd frontend
npm ci
npm run build
cd ..
```

Sau đó:

1. Điền `eve_host`, `eve_user`, `eve_password`, `lab` vào `monitoring/live_settings.json`. Nếu lab dùng pfSense SSH, điền thêm `pfsense_ssh`, `pfsense_user`, `pfsense_password`. Các giá trị ví dụ trong file mẫu không kết nối tới lab thật.
2. Thay `json/baseline.json` bằng baseline đã được nhóm xác nhận cho **chính lab đó**. File mẫu có `nodes: []`, chỉ là khung; Rule Engine chưa thể đánh giá incident nếu chưa có baseline thật.
3. Điền `OPENAI_API_KEY` trong `.env` để dùng Assistant. Telegram là tùy chọn; nếu dùng, đặt `TELEGRAM_ENABLED=true`, `TELEGRAM_BOT_TOKEN` và `TELEGRAM_CHAT_ID`.
4. Chạy `python app.py`, mở <http://127.0.0.1:8501>. Sau khi sửa Python, khởi động lại app; sau khi sửa React/CSS, chạy lại `npm run build` trong `frontend` và tải lại trang.

Chỉ chạy **một** tiến trình `app.py` cho một phiên giám sát lab. Collector CLI riêng có thể tạo phiên đăng nhập EVE thứ hai và thay phiên đang dùng của dashboard.

## Chọn OpenAI hoặc Qwen trong Assistant

Hai ô chọn OpenAI/Qwen là radio: chỉ một model được chọn cho mỗi câu hỏi.
Frontend gửi `provider: "openai"` hoặc `provider: "qwen"` tới `/api/chat`;
backend đọc credential tương ứng từ `.env`. Cả hai dùng cùng nguồn quan sát
live và RAG. Lịch sử hiển thị chung, có nhãn model cho từng câu trả lời;
lịch sử gửi tới API được lọc theo model đã chọn. Khi một API lỗi, ứng dụng
hiện lỗi của API đó và không tự chuyển sang model còn lại.

Qwen của nhóm dựa trên `Qwen/Qwen2.5-7B-Instruct` và adapter LoRA trong
`../toponetai_trained/run/adapter`. Thư mục model không tự trở thành một API:
cần chạy model server trên máy GPU trước. Server đi kèm
`../toponetai_trained/serve_adapter.py` cung cấp `/v1/chat/completions`, yêu cầu
Bearer token, và mặc định công bố model ID **`toponetai-qwen`**.
Không dùng script `configure_project.py` cũ vì script đó đã được vô hiệu hóa.

Sau khi host lại server và thiết lập kết nối/tunnel từ máy dashboard tới server,
điền ba dòng sau trong `.env` của `implement_final`:

```dotenv
QWEN_BASE_URL=http://127.0.0.1:8000/v1
QWEN_MODEL=toponetai-qwen
QWEN_API_KEY=TOKEN_CUA_SERVER_QWEN
QWEN_TIMEOUT=180
QWEN_MAX_TOKENS=800
```

URL trên chỉ là ví dụ khi server hoặc tunnel đang lắng nghe ở máy dashboard.
Nếu host ở máy khác, phải dùng địa chỉ kết nối thật; `127.0.0.1` trên máy GPU
không phải `127.0.0.1` trên máy Windows. Base URL kết thúc bằng `/v1`, không
thêm `/chat/completions`. Token phải trùng token của model server; không dùng
`OPENAI_API_KEY` cho Qwen. Mặc định server giới hạn input 6144 token và output
tối đa 1200 token; vượt input sẽ báo rõ lỗi, không cắt dữ liệu mạng âm thầm.

Các dòng Qwen được để sẵn trong `.env.example`. Sau khi điền cấu hình, khởi
động lại `app.py`, tải lại dashboard và chọn Qwen để kiểm tra một câu hỏi ngắn.
Việc host/tunnel và suy luận GPU thật cần được kiểm tra sau khi server hoạt động.

## Kiểm thử

Từ thư mục gốc dự án, sau khi đã cài dependency Python:

```powershell
python -m unittest tests.test_realtime_chat tests.test_chatbot_rag_llm dashboard.tests.test_app_smoke -v
cd frontend
npm test
npm run build
```

Các test dùng dữ liệu giả lập; chúng không thay cho một lần kiểm tra tích hợp với EVE-NG, OpenAI và Telegram thật.

## Dữ liệu và quyền riêng tư

`.gitignore` loại `.env`, `monitoring/live_settings.json`, `json/baseline.json`, các snapshot `json/`, SQLite, `frontend/node_modules/` và `frontend/dist/`. Trước khi đưa repository lên GitHub, chạy `git status` và kiểm tra danh sách file được stage. Không thêm dữ liệu lab hoặc credential bằng `git add -f`.

Các file `json/live_*.json`, `json/Auto_Collect.json` và SQLite được tạo/cập nhật khi ứng dụng chạy. `json/findings.json` và `json/incidents.*` thuộc pipeline thủ công cũ; dashboard chỉ dùng phần đó như lịch sử lưu trữ, không dùng để quyết định sự cố live.

# WORKFLOW ĐỒ ÁN TOPONETAI
Cập nhật ngày 01/12/2026

Thư mục chứa mã chạy chính: implement_final/

Các đường dẫn tương đối trong tài liệu này tính từ thư mục implement_final.

## 1. ĐỒ ÁN LÀM GÌ?

TopoNetAI theo dõi một mô hình mạng trong EVE-NG, thu thập cấu hình thiết bị,
so sánh với cấu hình mong muốn và hiển thị các sự cố cần kiểm tra.

Người quản trị có thể xem topology, trạng thái thiết bị, cảnh báo và lịch sử
sự cố. Chatbox dùng OpenAI GPT-6.2 Sol để giải thích cấu hình và trạng thái
đang quan sát. Telegram nhận cảnh báo quan trọng khi được cấu hình.

Rule Engine là phần quyết định các finding và mức độ cảnh báo. Chatbox không
thay Rule Engine để tự phán định trạng thái mạng hoặc tạo cảnh báo giám sát.

Chương trình đọc thông tin thiết bị. Chương trình không tự chạy lệnh sửa cấu
hình, bật/tắt thiết bị hoặc sửa baseline để làm mất cảnh báo.

## 2. CÁCH KHỞI ĐỘNG

Nếu vừa tải mã từ GitHub, thực hiện phần cài đặt và cấu hình riêng của lab
trong README.md trước. File .env, monitoring/live_settings.json,
json/baseline.json và dữ liệu quan sát không được đưa lên repository.

Frontend cần được build vào frontend/dist sau khi tải mã từ GitHub hoặc sửa React/CSS;
chạy các lệnh sau trong thư mục frontend:

    npm ci
    npm run build

Sau đó, mở PowerShell trong thư mục implement_final và chạy:

    py -3.12 app.py

Mở trình duyệt tại http://127.0.0.1:8501.

Thông thường chỉ cần một tiến trình app.py cho một phiên giám sát lab.
Không cần chạy thêm collector cũ và monitor.py để có dữ liệu live.

Sau khi sửa Python, dừng app bằng Ctrl+C và chạy lại app.py. Sau khi cập nhật
frontend, nhấn Ctrl+F5 trên trình duyệt để tải bản build mới.

## 3. APP.PY LÀM GÌ ĐẦU TIÊN?

Bước 1. Nhận tham số chạy.

    app.py đọc địa chỉ và cổng phục vụ web. Mặc định là 127.0.0.1:8501.
    Sau đó app.py gọi hàm serve trong dashboard/api_server.py.

Bước 2. Chuẩn bị backend.

    Backend nạp catalog RAG và đọc cấu hình OpenAI. Việc đọc cấu hình key
    không phải là gọi model; OpenAI chỉ được gọi khi có câu hỏi từ chatbox.

    Backend kiểm tra frontend/dist để phục vụ giao diện đã build.

Bước 3. Tạo LiveMonitor.

    monitoring/live_monitor.py đọc monitoring/live_settings.json để biết
    EVE nằm ở đâu, lab nào được theo dõi và chu kỳ lấy dữ liệu.

    Monitor đọc json/Auto_Collect.json và json/live_configs.json để có cấu
    hình đã lưu, đọc json/live_known.json để biết các thiết bị đã nhận diện,
    và đọc json/live_events.json để giữ phần lịch sử sự kiện gần đây.

    Cấu hình cũ chỉ là dữ liệu đã thu. Nó không chứng minh thiết bị hiện tại
    đang UP. Thời điểm thu riêng từng thiết bị được kiểm tra khi sử dụng.

Bước 4. Kết nối EVE và chạy các vòng nền.

    monitoring/live_eve.py tạo EveAdapter, dùng chung một phiên REST API EVE
    và điều phối việc đọc CLI/SSH. Các vòng nền chia sẻ adapter này.

Bước 5. Mở HTTP server.

    Backend phục vụ trang web và các API. Giám sát tiếp tục chạy ngay cả khi
    chưa có ai mở trình duyệt.

## 4. CÁC VÒNG NỀN CHẠY SAU KHI KHỞI ĐỘNG

### 4.1. Vòng đọc danh sách thiết bị và topology.

    Đọc node, cổng và network từ EVE để biết thiết bị nào tồn tại và cổng nào
    nối với thiết bị nào. Thiết bị mới được thêm vào mô hình quan sát.

    Việc xóa node chỉ được xác nhận sau hai lần đọc inventory thành công,
    tránh coi một lần API lỗi là thiết bị đã bị xóa.

### 4.2. Vòng đọc trạng thái node và probe cổng.

    EVE cung cấp trạng thái chạy/tắt của node. CLI hoặc SSH cung cấp trạng
    thái các cổng và một số quan sát bổ sung.

    Với VPCS, gateway được kiểm tra riêng. Hai lần kiểm tra gateway thất bại
    liên tiếp mới tạo bằng chứng mất kết nối gateway.

    Router đang chạy trên EVE có thể có một cổng shutdown. Vì vậy node UP
    và mọi cổng UP là hai kết luận khác nhau.

### 4.3. Vòng thu cấu hình.

    monitoring/auto_collect.py chọn thiết bị cần thu và xếp vào hàng đợi.
    EveAdapter gọi các hàm parser/collector trong
    nettopoai_auto_collect_json_main.py để đọc cấu hình thật bằng CLI/SSH.

    Kết quả được lưu theo từng thiết bị trong json/live_configs.json và
    ghép vào json/Auto_Collect.json.

    Một lần thu đầy đủ thành công thay thế cấu hình cũ của thiết bị. Trường
    cấu hình đã bị gỡ và trạng thái shutdown cũ không được tự giữ lại.

    File Auto_Collect do chính monitor ghép ra không được đọc ngược như một
    lần thu cấu hình mới. Điều này tránh đưa trạng thái cũ quay lại bộ nhớ.

### 4.4. Vòng đối chiếu cấu hình và xử lý sự cố.

    Khi có cấu hình, quan sát mới hoặc baseline thay đổi, Rule Engine chạy
    lại các kiểm tra có thể thực thi. Vòng này kiểm tra thay đổi mỗi 3 giây.

    Kết quả được chuyển vào Incident Manager để cập nhật vòng đời sự cố.

### 4.5. Vòng ghi trạng thái và tạo thông báo.

    Khoảng mỗi giây, monitor ghi trạng thái hiện tại ra JSON và cập nhật
    nguồn thông báo dùng chung cho popup dashboard và Telegram.

    Telegram gửi bằng một worker riêng để kết nối Internet chậm không chặn
    việc đọc EVE, ghi trạng thái và xử lý sự cố.

### 4.6. Giao diện đọc dữ liệu để hiển thị.

    React gọi /api/live và /api/snapshot khoảng mỗi giây. /api/live trả trạng
    thái runtime; /api/snapshot tập hợp cấu hình, báo cáo live và lịch sử cho
    Overview, Topology, Alerts và Devices.

    Topology dựng từ các liên kết connected_to/peers quan sát được. Alerts
    cho phép tìm, lọc trạng thái, xem chi tiết và xuất CSV. Assistant chỉ gọi
    /api/chat khi người dùng gửi câu hỏi, không gọi GPT ở mỗi lần refresh.

    File JSON lưu timestamp UTC. Giao diện, popup và Telegram hiển thị giờ
    Việt Nam UTC+7. Dữ liệu thời gian gốc được giữ để đối chiếu.

Chu kỳ lấy EVE/topology/trạng thái hiện tại là 30 giây, thu cấu hình đầy đủ
là 180 giây. Nguồn cấu hình chính xác là monitoring/live_settings.json.
Refresh giao diện mỗi giây không có nghĩa mọi thiết bị được đọc CLI mỗi giây.

## 5. BASELINE VÀ DỮ LIỆU THỰC TẾ ĐƯỢC SO SÁNH THẾ NÀO?

File mong muốn:

    json/baseline.json

    Đây là cấu hình thiết kế đã được nhóm xác nhận. Thu baseline khi thiết
    bị đang tắt hoặc chưa cấu hình xong có thể tạo ra một thiết kế không đúng.
    Monitor không tự sửa hoặc ghi đè baseline này.

File quan sát dùng cho Rule Engine:

    json/live_actual.json

    Monitor dựng file này từ cấu hình đã thu và trạng thái runtime. Cấu hình
    hết hạn không được đóng dấu thời gian mới rồi dùng làm bằng chứng lỗi mới.

Chuẩn hóa:

    comparator/normalizer.py chuẩn hóa dữ liệu trước khi so sánh.
    comparator/json_compare.py tìm khác biệt cấu trúc JSON.

    IT và VPC_IT, KT và VPC_KT, GUESS và VPC_GUESS là các tên tương đương đã
    khai báo cho lab này. Việc đổi cách viết tên không tạo lỗi đấu nối.

    Cổng vẫn được so sánh riêng. IT (eth0) khác VPC_IT (eth1).
    Hai thiết bị thật sự khác nhau cũng không được coi là cùng một thiết bị.

Kiểm tra rule:

    rules/rules.json chứa định nghĩa các họ rule thực thi.
    rules/rule_engine.py chứa logic kiểm tra IP, cổng, VLAN, route, OSPF và
    các điều kiện đã được lập trình.

    json/live_findings.json lưu kết quả đánh giá, gồm các kiểm tra đạt,
    kiểm tra lỗi/cảnh báo và phần dữ liệu chưa đủ để kết luận.

    UNKNOWN hoặc thiếu dữ liệu không tự động có nghĩa là DOWN.

## 6. NEW, ONGOING VÀ RESOLVED CÓ NGHĨA GÌ?

monitoring/incident_manager.py nhận báo cáo live_findings và cập nhật:

    json/live_incidents.db
        Cơ sở dữ liệu SQLite lưu sự cố, lần đánh giá và sự kiện chuyển trạng thái.

    json/live_incidents.json
        Bản dữ liệu dễ đọc cho dashboard, gồm sự cố hiện tại và lịch sử live.

New:

    Lần đầu phát hiện một vấn đề từ bằng chứng FAIL/WARNING.

Ongoing:

    Lần quan sát độc lập tiếp theo vẫn xác nhận vấn đề đó còn tồn tại.
    Cùng một vấn đề được cập nhật số lần ghi nhận và lần xác nhận gần nhất,
    không tạo một incident mới ở mỗi vòng quét.

Resolved:

    Có bằng chứng phục hồi phù hợp. Chỉ mất dữ liệu hoặc mất kết nối nguồn
    không đủ để kết luận một sự cố đã hết.

Nếu lỗi tái xuất hiện, incident được mở lại và tăng số lần tái phát.
Mức độ tăng lên cũng được ghi nhận để tạo thông báo cần chú ý.

Các file json/findings.json, json/incidents.json và json/incidents.db thuộc
pipeline thủ công/offline cũ. Chúng không được dùng thay cho incident live.
Dashboard chỉ đưa lịch sử incident cũ vào mục Archived history.

## 7. POPUP VÀ TELEGRAM NHẬN THÔNG BÁO TỪ ĐÂU?

monitoring/notifications.py quyết định thông báo ở backend. Cùng một thông
báo được đưa vào notification_feed và hàng đợi gửi Telegram.

notification_feed nằm trong json/live_state.json và dữ liệu API trả cho
giao diện. Frontend không tạo thêm bộ nhắc độc lập khi có nguồn backend này.

Những trường hợp cần chú ý gồm sự cố thiết bị/cổng DOWN, mất nguồn giám sát,
thiết bị bị xóa và các vấn đề từ warning/medium/high/critical trở lên.

Thông tin thu/cập nhật cấu hình thành công, trạng thái UP và sự cố đã giải
quyết không tạo thông báo đẩy. Chúng vẫn có thể xem trong lịch sử sự kiện.

Khi lỗi mới xuất hiện, tái phát hoặc tăng mức độ, thông báo được tạo ngay sau
khi backend có bằng chứng. Nếu lỗi vẫn tồn tại và bằng chứng còn hiệu lực:

    HIGH/CRITICAL được nhắc lại sau mỗi 60 giây.
    WARNING/MEDIUM được nhắc lại sau mỗi 120 giây.

Khi vừa mở dashboard, thông báo cũ trong lần tải đầu không bị phát lại hàng
loạt. Mất nguồn hoặc bằng chứng hết hạn sẽ dừng nhắc trạng thái chưa xác nhận.

Popup hiện tối đa ba thông báo, ưu tiên mức độ cao, tự đóng sau 12 giây và có
nút xem chi tiết. Các tab Overview, Topology, Alerts và Assistant đều nhận được.

Telegram nhận nội dung tóm tắt gồm severity, thiết bị, trạng thái, message,
rule/incident và thời gian Việt Nam UTC+7. Tin nhắc ghi rõ đây là sự cố còn tồn tại.

Đóng trình duyệt không dừng Telegram. Dừng app.py hoặc tắt máy chạy backend
thì Telegram cũng dừng. Lỗi Internet/Telegram không dừng giám sát EVE.

## 8. CẤU HÌNH TELEGRAM LẦN ĐẦU

Bước 1. Mở bot trên Telegram và gửi /start.

Bước 2. Mở .env trên máy và điền:

    TELEGRAM_ENABLED=true
    TELEGRAM_BOT_TOKEN=TOKEN_CUA_BAN
    TELEGRAM_CHAT_ID=CHAT_ID_NGUOI_NHAN_HOAC_NHOM

CHAT_ID là ID của nơi nhận tin, không phải ID của chính bot. Nếu nhận trong
nhóm, thêm bot vào nhóm và dùng chat ID của nhóm đó.

Bước 3. Trong một terminal ở thư mục implement_final, kiểm tra cấu hình:

    py -3.12 -m monitoring.telegram_notify

Lệnh trên chỉ in trạng thái đã cấu hình hay chưa, không in token và không gửi tin.

Bước 4. Gửi một tin kiểm tra đến chat đã cấu hình:

    py -3.12 -m monitoring.telegram_notify --test

Nếu kết quả có ok=true và điện thoại nhận được tin kiểm tra, kết nối đã hoạt động.

Bước 5. Chạy lại app.py sau khi cập nhật mã Python mới. Cảnh báo phát sinh sau
đó sẽ tự gửi; không cần giữ trang Alerts mở và không cần chạy một bot riêng.

Có thể xem trạng thái gửi Telegram khi backend đang chạy tại:

    http://127.0.0.1:8501/api/notifications/status

Nếu HTTP 401: kiểm tra bot token. Nếu HTTP 400 chat not found hoặc HTTP 403:
kiểm tra chat ID, /start, bot có bị chặn và quyền gửi trong nhóm/kênh.
Nếu bị giới hạn tần suất hoặc lỗi mạng, worker thử lại có giới hạn. Tin trong
hàng đợi quá 60 giây được bỏ để không đẩy lại một loạt tin cũ khi có mạng.

## 9. CHATBOX GPT ĐỌC GÌ VÀ GỌI API RA SAO?

Khi người dùng gửi câu hỏi, React gọi POST /api/chat.

dashboard/api_server.py chuyển yêu cầu đến chatbot/chatbot_service.py.
chatbot/realtime_chat.py chọn ngữ cảnh mới theo nội dung từng câu hỏi:

    json/Auto_Collect.json
        Cấu hình đã thu: IP, interface, route, OSPF và các trường cấu hình có thật.

    LiveMonitor.payload trong bộ nhớ
        Trạng thái EVE hiện thời, các cổng và thời điểm/độ tươi của từng nguồn.

    LiveMonitor.payload.live_findings hoặc json/live_findings.json
        Finding FAIL/WARNING và phần dữ liệu chưa đủ từ Rule Engine. Dùng
        khi hỏi lỗi, trạng thái hoặc một thiết bị/rule cụ thể.

    json/live_incidents.json
        Incident NEW/ONGOING; chỉ đọc RESOLVED khi hỏi lịch sử. Có timestamp
        riêng, không phải phép đo trạng thái thiết bị độc lập.

    json/baseline.json
        Chỉ đọc khi hỏi giá trị mong muốn hoặc so sánh với thiết kế.

    LiveMonitor.payload.live_events hoặc json/live_events.json
        Chỉ đọc khi hỏi sự kiện/thông báo gần đây; thời điểm sự kiện không
        thay thế quan sát trạng thái hiện tại.

    rules/catalog_2000_rag.jsonl
        Tìm tối đa ba mục liên quan cho mỗi câu hỏi. Catalog là kiến thức
        chẩn đoán/tham khảo, không xác nhận sự cố đang xảy ra.

    rules/rules.json
        Định nghĩa của rule thực thi được chọn theo Rule ID trong câu hỏi hoặc
        finding mới; dùng để phân biệt phép kiểm tra thật với kịch bản catalog.

Lịch sử hội thoại giúp hiểu câu hỏi tiếp theo nhưng không được xem là trạng
thái hiện tại của mạng. Nguồn mới có ưu tiên cao hơn nội dung hội thoại cũ.
Lịch sử được giữ ở cấp ứng dụng và lưu trong localStorage của trình duyệt,
nên chuyển tab dashboard không làm mất hội thoại đang có.

dashboard/llm_client.py đọc OPENAI_API_KEY từ biến môi trường hoặc .env.
Biến môi trường được ưu tiên nếu cả hai nơi cùng đặt giá trị.

Client gửi câu hỏi, lịch sử và ngữ cảnh đến API OpenAI chính thức, model
gpt-6.2-sol. Kết quả được trả lại chatbox. Key không được gửi về frontend.

Prompt yêu cầu OpenAI nêu nguồn file, Rule ID/Incident ID và thời điểm khi kết
luận. Dữ liệu STALE hoặc UNKNOWN không được trình bày như quan sát realtime.
Catalog RAG không thay thế finding/incident live. Chatbox hiện thêm danh sách
Rule ID RAG đã truy xuất bên dưới câu trả lời để người dùng kiểm tra.

## 10. VÌ SAO CHATBOX CÓ THỂ BÁO LỖI DÙ KHÔNG SỬA .ENV?

File vẫn còn key không chứng minh dịch vụ bên ngoài vẫn chấp nhận key đó.
Ứng dụng phân biệt lỗi bằng HTTP status, error code và request ID:

    401 invalid_api_key: OpenAI từ chối thông tin xác thực.
    403/404: cần kiểm tra quyền truy cập API/project/model.
    429 insufficient_quota: kiểm tra số dư/hạn mức API.
    429 rate limit: giới hạn tần suất yêu cầu.
    Lỗi kết nối/timeout/HTTPS: chưa đủ cơ sở nói key sai.

Nếu chat báo lỗi, kiểm tra loại lỗi trong câu trả lời và terminal chạy app.py.
Để khôi phục lỗi xác thực, điền key hợp lệ vào .env hoặc biến môi trường.
Không đưa key thật vào GitHub, tài liệu nộp hoặc ảnh chụp chia sẻ.

## 11. NHỮNG FILE CHÍNH VÀ MỤC ĐÍCH

app.py
    Khởi động chương trình.

dashboard/api_server.py
    HTTP API, vòng đời server và phục vụ frontend/dist.

monitoring/live_settings.json
    Địa chỉ EVE, lab, tài khoản và chu kỳ giám sát.

.env
    API key OpenAI và cấu hình bot Telegram trên máy chạy.

monitoring/live_monitor.py, live_eve.py, auto_collect.py, observations.py
    Giám sát EVE, thu cấu hình, quản lý cache và độ tươi dữ liệu.

nettopoai_auto_collect_json_main.py
    Parser và các hàm đọc cấu hình. Vẫn được live_eve.py import và sử dụng.

comparator/ và rules/
    Chuẩn hóa dữ liệu, đối chiếu và thực thi kiểm tra.

monitoring/incident_manager.py và database.py
    Vòng đời và lưu trữ sự cố live.

monitoring/monitor.py
    Cung cấp hàm kiểm tra độ tươi và tạo bản dữ liệu incident; vòng live vẫn
    dùng các hàm này. Không cần chạy CLI monitor.py riêng cho chế độ live.

monitoring/notifications.py và telegram_notify.py
    Chính sách thông báo chung, hàng đợi và gửi Telegram.

dashboard/data_access.py
    Tập hợp dữ liệu hiện tại/lịch sử cho API và giao diện.

frontend/src/ và frontend/dist/
    Mã React/CSS và bản build đang được Python phục vụ.

tests/, dashboard/tests/ và frontend/tests/
    Kiểm tra hồi quy bằng dữ liệu giả lập; không cần tạo lỗi thật trên EVE.

docs/workflow.png và docs/system_architecture.png
    Hai sơ đồ của luồng triển khai hiện tại; file SVG cùng tên có thể chỉnh sửa.

Nghiên cứu/huấn luyện Qwen bên ngoài implement_final không được chatbox
OpenAI hiện tại nạp.

## 12. VÍ DỤ MỘT CHU TRÌNH SỰ CỐ

Người vận hành shutdown một cổng mà baseline yêu cầu hoạt động.

Lần đọc CLI tiếp theo xác nhận admin_status=down. Rule Engine kiểm tra trường
đó và tạo finding FAIL với mức độ tương ứng.

Incident Manager tạo New, lưu thời gian phát hiện và incident ID. Nguồn thông
báo chung tạo một cảnh báo cho popup và Telegram đã cấu hình.

Lần quan sát tiếp theo vẫn xác nhận lỗi: incident chuyển Ongoing và tăng số
lần ghi nhận. Thông báo được nhắc lại theo chu kỳ của mức độ nghiêm trọng.

Khi cổng được bật lại, CLI xác nhận admin_status=up. Rule trả PASS, incident
chuyển Resolved và dừng nhắc. Lịch sử vẫn được giữ để tra cứu.

Nếu chỉ mất kết nối EVE, hệ thống chuyển dữ liệu sang UNKNOWN và báo mất
nguồn giám sát. Nó không tự kết luận mọi thiết bị DOWN hoặc mọi sự cố đã hết.

Tài liệu API tham khảo:
https://core.telegram.org/bots/api#sendmessage
https://developers.openai.com/api/docs/guides/error-codes

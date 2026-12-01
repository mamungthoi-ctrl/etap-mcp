# ETAP MCP – kết nối AI với ETAP 21.0.2

MCP server giúp Claude Desktop (hoặc bất kỳ MCP client nào) **điều khiển ETAP 21**: đọc dữ liệu dự án, chạy study qua etapAPI, và **vẽ sơ đồ một sợi trực tiếp trên ETAP**.

- Chạy bằng **Python 3.8.4 có sẵn trong ETAP** (`C:\ETAP 2102\ThirdParty\Python\Python384\python.exe`), không cần `pip install` gì.
- Chỉ dùng thư viện chuẩn và ctypes, nên một file `server/etap_mcp_server.py` là đủ.

## 3 lớp chức năng (19 tool)

| Lớp | Tool | Dùng để |
|---|---|---|
| **etapAPI** (REST trong DataHub + client etapPy) | `etap_discover_api`, `etap_connect`, `etap_api_describe`, `etap_api_call`, `etap_rest` | Tự dò cổng API của ETAP đang chạy; liệt kê **đúng các hàm có trong bản ETAP của bạn**; lấy XML sơ đồ; chạy Load Flow/kịch bản; tạo phần tử nếu bản ETAP có hàm đó |
| **GUI** (vẽ trên cửa sổ ETAP) | `etap_screenshot`, `etap_calibrate`, `etap_place_element`, `etap_run_plan`, `etap_click`, `etap_drag`, `etap_type_text`, `etap_press_keys` | Chụp ETAP cho AI nhìn, nhớ vị trí nút toolbar, đặt phần tử, nối dây, mở hộp thoại và nhập thông số |
| **File / template** | `etap_list_files`, `etap_read_file`, `etap_write_file`, `etap_xml_outline`, `etap_open_project` | Đọc template OLV (XML) có sẵn để học cấu trúc, ghi template mới vào `C:\ETAP 2102\Templates`, mở file `.OTI` |
| Chung | `etap_status` | Kiểm tra môi trường |

> File cài sẵn: [`dist/etap-mcp.mcpb`](dist/etap-mcp.mcpb). Kiểm thử: `python tests/test_client.py` (cần `pip install mcp` và Python 3.8 qua `uv`), `python tests/test_units.py` (cần Pillow).

**Vì sao cần lớp GUI?** Theo ghi chú phát hành, etapAPI của ETAP 21 chủ yếu dùng để *chạy kịch bản, chạy study và lấy dữ liệu dự án*. Hàm *tạo/xoá phần tử* được giới thiệu ở các bản mới hơn. Vì vậy server tự liệt kê API thật của bạn: có hàm tạo phần tử thì AI dùng API, không có thì AI vẽ bằng chuột/phím trên One-Line View. Cách vẽ này chạy được với mọi license.

## Cài đặt (1 click)

1. Nhấp đúp file **`etap-mcp.mcpb`**: Claude Desktop sẽ mở màn hình cài extension, bấm **Install**.
2. Phần cài đặt của extension: *Thư mục cài ETAP* = `C:\ETAP 2102` (mặc định); *etapAPI URL* để trống.
3. Khởi động lại Claude Desktop. Trong khung chat (nút công cụ) sẽ thấy **ETAP MCP** với 19 tool.

> Extension chạy bằng đường dẫn cố định `C:\ETAP 2102\ThirdParty\Python\Python384\python.exe`. Nếu ETAP cài chỗ khác, dùng cách cài thủ công bên dưới.

### Cài thủ công (nếu không dùng .mcpb)

Giải nén thư mục `etap-mcp` vào `C:\etap-mcp`, rồi thêm khối trong `claude_desktop_config.example.json` vào
`%APPDATA%\Claude\claude_desktop_config.json` (Claude Desktop → Settings → Developer → Edit Config).

## Kiểm tra nhanh

Mở ETAP và một project, rồi nhấp đúp **`selftest.bat`**. Kết quả sẽ cho biết:
- `etapPy_client: importable`: client etapPy của ETAP nạp được.
- `etap_windows`: đã thấy cửa sổ ETAP.
- Danh sách cổng của ETAP/DataHub: nếu có, etapAPI đang chạy.

## Dùng lần đầu: vẽ trên ETAP

1. Mở ETAP → mở project (ví dụ `DATN_PV.OTI`) → mở One-Line View → bấm nút **Edit** (chế độ sửa).
   **Lưu một bản sao project trước** khi để AI vẽ.
2. Trong Claude Desktop, gõ: *"Chụp màn hình ETAP và hiệu chuẩn các nút Power Grid, Bus, LV CB, Inverter, PV Array, Lumped Load."*
   AI sẽ zoom vào toolbar (thường ở mép phải), di chuột để đọc tooltip rồi lưu vị trí nút vào `Documents\ETAP-MCP\calibration.json`. Việc này chỉ làm một lần, kể cả khi bạn đổi kích thước cửa sổ.
3. Chọn prompt có sẵn **`ve_so_do_pv_mai_nha`** (nút “+” → ETAP MCP), hoặc gõ:
   *"Vẽ sơ đồ hệ PV mái nhà 20 kWp bám tải tựa lưới theo examples/rooftop_pv_20kwp.json, nối dây, chụp lại kiểm tra rồi nhập thông số."*
4. AI dùng `etap_run_plan` để đặt và nối nhiều phần tử trong một lần, rồi chụp lại để tự kiểm tra. Nếu sai, AI dùng Ctrl+Z.
5. Xong thì Ctrl+S (AI sẽ hỏi bạn trước).

## Dùng etapAPI (đọc dữ liệu, chạy Load Flow)

Gõ: *"Tìm etapAPI của ETAP đang chạy, kết nối và liệt kê các hàm có sẵn."*
AI sẽ gọi `etap_discover_api` → `etap_connect` → `etap_api_describe`. Sau đó có thể yêu cầu: *"Lấy XML sơ đồ một sợi"*, *"Chạy Load Flow study case LF"*.

Nếu `etap_discover_api` báo không có cổng nào thì etapAPI/DataHub chưa bật hoặc license không có module này. Lớp GUI và lớp file vẫn dùng bình thường.

## Template XML

ETAP lưu OLV Template dưới dạng XML. AI đọc một template có sẵn bằng `etap_xml_outline` để học cấu trúc. Sau đó AI sinh template mới (ví dụ cụm PV + inverter + CB) và ghi vào thư mục Templates. Bạn kéo template đó từ thanh Template vào sơ đồ.

## An toàn

- Đọc file: chỉ trong thư mục ETAP, Templates và `Documents\ETAP-MCP`. Ghi file: chỉ trong Templates và `Documents\ETAP-MCP`. Không bao giờ ghi đè nếu không có `overwrite=true`, và luôn giữ bản `.bak`.
- `etap_rest` chỉ gọi tới localhost/mạng LAN.
- Thao tác chuột/phím chỉ nhắm vào cửa sổ ETAP. Trong lúc AI đang vẽ, bạn đừng dùng chuột.

## Lỗi thường gặp

| Hiện tượng | Cách xử lý |
|---|---|
| Extension báo không chạy được | Kiểm tra file `C:\ETAP 2102\ThirdParty\Python\Python384\python.exe` có tồn tại; nếu không, cài thủ công và sửa `command` |
| `No ETAP window found` | Mở ETAP và một project trước |
| Click lệch vị trí | Cho AI chụp lại màn hình (toạ độ luôn tính theo ảnh chụp mới nhất); hiệu chuẩn lại nút: `etap_calibrate action=clear` rồi làm lại |
| ETAP chạy quyền Administrator | Chạy Claude Desktop cùng quyền, nếu không Windows sẽ chặn chuột/phím gửi vào ETAP |
| `etapPy client not importable` | Server không chạy bằng Python của ETAP; vẫn dùng được `etap_rest` |

## Dùng với AI khác

Đây là MCP chuẩn (stdio), nên client MCP nào cũng dùng được, ví dụ LM Studio với Qwen chạy offline: khai báo `command`/`args` giống file config mẫu. Riêng việc vẽ bằng ảnh chụp màn hình cần model nhìn được ảnh.

"""Invented facts and questions for app.test_search_quality. Nothing here is about a real project.

FACTS: per project one fact a line, as an agent saves them:

    key | subject | relation | object | detail

``key < old`` replaces an older fact, which ends when the new one begins. The sentence that is
stored is ``subject relation object: detail``, as kode words it.

QUESTIONS and HELD_OUT: per kind one question a line, ``project | question | keys that answer it``.
HELD_OUT was written together with QUESTIONS, before the search was changed, and is for measuring
only: the benchmark prints no single result of it, so that nobody tunes the search to it.

INSTRUCTIONS and HELD_OUT_INSTRUCTIONS are what people type to a coding agent when they ask
nothing, with every fact that would help with it. Written before the rule for ``sure`` facts, and
dealt out in turn.
"""

FACTS: dict[str, str] = {
    # Point of sale for a chain of bakeries: a Go server, a Flutter app at the counter.
    "bakery": """
b01 | bep-api | written_in | Go 1.24 | một binary duy nhất, không tách microservice vì đội chỉ có ba người
b02 | bep-api | stores_data_in | SQLite | mỗi cửa hàng một file, đồng bộ lên trung tâm mỗi 5 phút
b03 < b02 | bep-api | stores_data_in | PostgreSQL 16 | bỏ SQLite vì hai quầy ghi cùng lúc thì báo "database is locked"
b04 | quay-app | built_with | Flutter 3.29 | chạy trên máy tính bảng Samsung Tab A9, chỉ hỗ trợ màn hình ngang
b05 | đơn hàng | rounds_to | 1.000 đồng | làm tròn xuống, khách được lợi, theo yêu cầu của chị Hạnh kế toán
b06 | hóa đơn điện tử | issued_via | MISA meInvoice | gửi theo lô lúc 22:30, không gửi từng đơn
b07 | invoice_batcher | retries | 3 lần | cách nhau 10 phút; quá 3 lần thì nhắn vào kênh #ke-toan
b08 | máy in bếp | speaks | ESC/POS qua TCP 9100 | phải đổi tiếng Việt sang CP1258 trước khi in, UTF-8 ra chữ vuông
b09 | print_ticket | fails_with | "write: broken pipe" | khi máy in ngủ sau 15 phút; gửi 1 byte rỗng để đánh thức rồi mới in
b10 | tồn kho | is_checked_at | lúc thanh toán | không giữ hàng khi khách mới bỏ vào giỏ
b11 | khuyến mãi | does_not_stack | với thẻ thành viên | chỉ lấy mức giảm cao hơn trong hai mức
b12 | thẻ thành viên | earns_points | 1 điểm mỗi 10.000 đồng | điểm hết hạn sau 12 tháng
b13 < b12 | thẻ thành viên | earns_points | 1 điểm mỗi 20.000 đồng | đổi từ tháng 9 vì chi phí quà tặng quá cao
b14 | ca làm việc | closes_with | đếm tiền mặt | chênh lệch trên 50.000 đồng phải có quản lý xác nhận
b15 | deploy | runs_on | máy chủ Hetzner CX32 | docker compose, không dùng Kubernetes cho dự án này
b16 | backup_nightly.sh | uploads_to | Backblaze B2 | giữ 30 bản, chạy 02:00, khóa mã hóa nằm trong 1Password
b17 | cửa hàng Quận 7 | has_trap | mạng chập chờn buổi trưa | quay-app phải bán được khi mất mạng, gửi lại sau
b18 | offline_queue | keeps_orders_in | Hive box pending_orders | gửi lại theo thứ tự, dùng client_order_id để không trùng
b19 | client_order_id | is | UUIDv7 | sinh trên máy tính bảng, server từ chối id đã có bằng mã 409
b20 | giá bánh | is_stored_as | số nguyên đồng | không bao giờ dùng float cho tiền
b21 | menu | syncs_from | Google Sheets | chị Hạnh sửa giá trong sheet, job đọc mỗi 15 phút
b22 < b21 | menu | is_edited_in | trang quản trị /admin/menu | bỏ Google Sheets vì có lần xóa nhầm cả cột giá
b23 | user | prefers | commit message tiếng Anh | nhưng comment giải thích nghiệp vụ thì viết tiếng Việt
b24 | user | dislikes | thư viện state management mới | giữ Riverpod, đừng đề xuất Bloc
b25 | test đơn hàng | needs | biến môi trường TZ=Asia/Ho_Chi_Minh | thiếu nó thì TestDailyRevenue sai một ngày
b26 | doanh thu ngày | cuts_off_at | 04:00 sáng | vì tiệm Quận 1 bán tới 2 giờ sáng
b27 | VietQR | is_confirmed_by | webhook của Casso | không tin ảnh chụp màn hình chuyển khoản
b28 | casso_webhook | verifies | header Secure-Token | sai thì trả 401 và không ghi log nội dung
b29 | hoàn tiền | requires | mã PIN của quản lý | PIN băm bằng argon2id, khóa 5 phút sau 5 lần sai
b30 | quay-app | crashes_with | "RenderFlex overflowed" | khi tên bánh dài hơn 40 ký tự; đã cắt bằng ellipsis trong ProductTile
b31 | Bluetooth scale | is_read_by | flutter_blue_plus | cân CAS SW-1S, phải ngắt kết nối khi app xuống nền
b32 | báo cáo tháng | exports_to | Excel | kế toán cần đúng thứ tự cột của file mẫu docs/mau-bao-cao.xlsx
b33 | migration | runs_with | goose | chạy lúc khởi động, có advisory lock 7311 để hai instance không chạy cùng lúc
b34 | API | versions_by | đường dẫn /v2 | /v1 còn giữ cho máy tính bảng cũ tới hết quý 1
b35 | thuế VAT | is | 8% | mức giảm tạm thời theo nghị định, cấu hình ở bảng tax_rates
b36 | tax_rates | is_keyed_by | ngày hiệu lực | đừng sửa dòng cũ, thêm dòng mới
b37 | nhân viên thu ngân | logs_in_with | mã số và vân tay | không dùng mật khẩu vì hay quên
b38 | log | goes_to | Loki | giữ 14 ngày, không ghi số điện thoại khách
b39 | số điện thoại khách | is_masked | chỉ hiện 3 số cuối | theo yêu cầu bảo vệ dữ liệu cá nhân
b40 | CI | uses | GitHub Actions | build APK mất 11 phút, chỉ chạy khi có tag
b41 | bản APK | is_distributed_by | Firebase App Distribution | không đưa lên Play Store
b42 | order_status | goes_through | new, baking, ready, picked_up | không có trạng thái cancelled, hủy là một bản ghi riêng
b43 | hủy đơn | is_recorded_in | bảng order_voids | để kiểm toán thấy ai hủy và vì sao
b44 | màn hình bếp | refreshes_by | Server-Sent Events | WebSocket bị proxy của tòa nhà chặn
b45 | combo bánh mì cà phê | is_priced | 45.000 đồng | chỉ bán trước 10 giờ sáng
b46 | Redis | is_not_used | trong dự án này | cache trong bộ nhớ là đủ, đừng thêm
b47 | load test | showed | 120 đơn mỗi phút | nghẽn ở máy in chứ không phải ở server
b48 | font Be Vietnam Pro | is_bundled | trong quay-app | tải từ mạng thì chữ nhảy lúc mở app
b49 | time zone | is_stored | UTC trong database | chỉ đổi sang giờ Việt Nam khi hiển thị
b50 | release | happens_on | sáng thứ Ba | không bao giờ phát hành cuối tuần vì tiệm đông
""",
    # Tickets for ferries: Next.js, Postgres, a payment provider.
    "ferry": """
f01 | web | uses | Next.js 15 App Router | server components mặc định, chỉ thêm "use client" khi cần
f02 | seat map | is_locked_for | 10 minutes | the hold lives in table seat_holds and is swept by a cron every minute
f03 < f02 | seat map | is_locked_for | 7 minutes | ten was too long on holiday weekends, seats looked sold out
f04 | seat_holds | has_unique_index_on | (sailing_id, seat_no) | this is what prevents double booking, never check in code only
f05 | payment | goes_through | Stripe Checkout | no card data on our side
f06 < f05 | payment | goes_through | Adyen Drop-in | đổi vì phí Stripe cho thẻ Việt Nam cao hơn 1,2%
f07 | adyen_webhook | must_answer | [accepted] | thân trả lời khác thì Adyen gửi lại tới 7 ngày
f08 | refund | is_allowed_until | 24 giờ trước khi tàu chạy | sau đó chỉ đổi chuyến, mất phí 15%
f09 | ticket PDF | is_rendered_by | Typst | Puppeteer ăn 600 MB RAM mỗi lần, đã bỏ
f10 | QR on the ticket | contains | a signed JWT | ES256, khóa riêng nằm trong AWS KMS, app soát vé kiểm tra không cần mạng
f11 | app soát vé | works | không cần mạng | bến tàu Lý Sơn không có sóng, danh sách khách tải trước 2 giờ
f12 | database | is | PostgreSQL 17 on RDS | db.t4g.medium, Multi-AZ tắt ở staging
f13 | orm | is | Drizzle | Prisma bị bỏ vì engine nặng, khởi động nguội mất 900 ms
f14 | schema change | needs | two deploys | thêm cột trước, bỏ cột cũ ở bản sau, để không gãy khi rollback
f15 | drizzle-kit push | is_forbidden_on | production | nó từng xóa cột notes; chỉ dùng drizzle-kit migrate
f16 | sailings.ts | caches | for 60 seconds | revalidateTag('sailings') runs after an operator edits the timetable
f17 | lịch tàu | is_imported_from | file CSV của hãng tàu | cột giờ dùng định dạng 12 giờ, dễ nhầm sáng với chiều
f18 | parseDeparture | assumes | Asia/Ho_Chi_Minh | the CSV has no zone; the server runs in UTC
f19 | trẻ em dưới 5 tuổi | travels | miễn phí | nhưng vẫn phải có ghế và có tên trong danh sách
f20 | danh sách hành khách | is_sent_to | cảng vụ | trước giờ chạy 30 phút, bằng email có file Excel
f21 | email | is_sent_by | Resend | Amazon SES để lại hàng đợi khi bị giới hạn 14 thư mỗi giây
f22 | SMS | is_sent_by | eSMS brandname FERRYVN | chỉ cho chuyến bị hủy, vì 800 đồng mỗi tin
f23 | chuyến bị hủy vì bão | triggers | hoàn tiền tự động | job cancel_sailing chạy theo lô 50 vé
f24 | cancel_sailing | is_idempotent_by | refund_key | chạy lại an toàn; khóa là sailing_id cộng ticket_id
f25 | user | wants | câu trả lời ngắn | đừng tóm tắt lại những gì vừa làm
f26 | user | prefers | pnpm | không dùng npm hay yarn, lockfile là pnpm-lock.yaml
f27 | tests | run_with | Vitest and Playwright | Playwright needs `pnpm db:seed` first or login.spec.ts times out
f28 | login.spec.ts | is_flaky | on WebKit | chờ networkidle là sai, phải chờ nút "Đăng xuất" hiện ra
f29 | auth | uses | Better Auth | magic link qua email, không có mật khẩu
f30 | session cookie | is_named | __Host-ferry | SameSite=Lax, vì Strict làm mất phiên khi quay về từ trang thanh toán
f31 | admin | is_reached_at | /quan-tri | chỉ vai trò operator, chặn trong middleware.ts
f32 | middleware.ts | runs_on | Edge runtime | không import được pg ở đó, sẽ lỗi "Module not found: Can't resolve 'net'"
f33 | rate limit | is | 20 yêu cầu mỗi phút cho /api/holds | theo IP và theo phiên, lưu trong Upstash
f34 | bot mua vé | was_stopped_by | Cloudflare Turnstile | dịp 30/4 có bot giữ 400 ghế
f35 | hosting | is | Vercel | region sin1
f36 < f35 | hosting | is | AWS ECS Fargate | rời Vercel tháng 8 vì giới hạn 4,5 MB thân yêu cầu và giá băng thông
f37 | deploy | goes_through | GitHub Actions to ECS | blue/green bằng CodeDeploy, rollback tự động khi 5xx quá 2%
f38 | staging | is_reset | every Monday 06:00 | dữ liệu mẫu ở scripts/seed-staging.ts
f39 | giá vé | is_stored_in | bảng fares | theo mùa, theo hạng ghế; giá cuối tuần cao hơn 10%
f40 | currency | is | VND without decimals | Intl.NumberFormat('vi-VN'), đừng chia cho 100
f41 | Adyen amount | is_in | minor units | VND có số lẻ 0, gửi 250000 chứ không phải 25000000
f42 | i18n | uses | next-intl | tiếng Việt, Anh, Hàn; tiếng Hàn do khách dịch, đừng tự sửa
f43 | images | live_in | S3 bucket ferry-media | qua CloudFront, tên file có hash
f44 | monitoring | is | Sentry | lấy mẫu 10%, chặn cookie và email trước khi gửi
f45 | hydration error | came_from | new Date() in SailingCard | truyền thời gian từ server xuống
f46 | khách đoàn | needs | trên 20 vé | phải gọi điện, web không bán vì ghế liền nhau xếp tay
f47 | overbooking | is_never_allowed | on ferries | luật an toàn, khác máy bay
f48 | search page | is_slow_because | N+1 trên fares | sửa bằng một truy vấn lateral join, còn 80 ms
f49 | accessibility | must_reach | WCAG AA | khách là tỉnh, có kiểm tra bằng axe trong CI
f50 | công nợ đại lý | is_settled | mỗi thứ Hai | đại lý trả sau, hạn mức 50 triệu
""",
    # A laboratory notebook: Django, scientific Python.
    "lab": """
l01 | labbook | is_built_with | Django 5.1 | HTMX cho phần tương tác, không có React
l02 | python | is_pinned_to | 3.11 | scipy bản đang dùng chưa có wheel cho 3.13
l03 < l02 | python | is_pinned_to | 3.13 | nâng cùng lúc với scipy 1.15, nhanh hơn khoảng 12%
l04 | dependencies | are_managed_by | uv | `uv sync --frozen` trong CI, đừng dùng pip install
l05 | mẫu thí nghiệm | has_id | dạng LB-YYYY-NNNN | in trên nhãn Code 128, không bao giờ dùng lại
l06 | sample_id | is_generated_by | sequence in Postgres | không đếm bằng count() + 1, đã từng trùng
l07 | thiết bị đo pH | exports | CSV với dấu phẩy thập phân | file từ máy Đức, đọc bằng decimal=','
l08 | read_ph_csv | raises | UnicodeDecodeError: 'utf-8' codec can't decode byte 0xb5 | máy ghi bằng latin-1 vì ký hiệu micro
l09 | kết quả đo | is_immutable | sau khi ký | sửa thì tạo phiên bản mới, giữ bản cũ để kiểm định
l10 | chữ ký điện tử | requires | nhập lại mật khẩu | theo 21 CFR Part 11
l11 | audit_log | is_written_by | database trigger | để cả thao tác qua psql cũng được ghi
l12 | biểu đồ | is_drawn_with | Matplotlib | Plotly nặng 3 MB cho mỗi trang
l13 < l12 | biểu đồ | is_drawn_with | Vega-Lite | người dùng muốn phóng to, và file nhỏ hơn Plotly
l14 | fit_curve | uses | scipy.optimize.least_squares | với loss='soft_l1' vì có điểm ngoại lai
l15 | fit_curve | diverges_when | nồng độ bằng 0 | phải cộng 1e-9 trước khi lấy log
l16 | celery | processes | phân tích dài | hàng đợi analysis, một worker vì tính toán ăn 8 GB
l17 | celery task | was_lost_because | acks_late=False | worker bị OOMKilled giữa chừng; đã bật acks_late và reject_on_worker_lost
l18 | broker | is | Redis 7 | không dùng RabbitMQ
l19 | file thô | is_stored_in | MinIO bucket raw-runs | không bao giờ xóa, giữ 10 năm theo quy định của viện
l20 | nhân bản dữ liệu | goes_to | máy chủ thứ hai ở tòa B | rclone mỗi đêm lúc 01:15
l21 | quyền truy cập | is_by | nhóm nghiên cứu | thành viên nhóm này không thấy mẫu của nhóm khác
l22 | permission check | belongs_in | QuerySet.visible_to(user) | đừng kiểm tra trong template
l23 | đăng nhập | uses | LDAP của viện | tài khoản khách tạo tay, hết hạn sau 90 ngày
l24 | server | has_no | kết nối internet | cài gói từ gương nội bộ devpi, nhớ khi thêm thư viện
l25 | deployment | is_done_by | Ansible | playbook site.yml, chạy từ máy của Tú
l26 | gunicorn | has_timeout | 120 seconds | xuất PDF lớn mất hơn 60 giây
l27 | PDF report | is_made_by | WeasyPrint | thiếu font thì công thức hóa học ra ô vuông, cài fonts-noto
l28 | công thức hóa học | is_rendered_by | mhchem in KaTeX | viết \\ce{H2SO4}
l29 | user | prefers | type hints and pyright strict | bỏ qua cho các file trong notebooks/
l30 | user | asks_for | giải thích bằng tiếng Việt | thuật ngữ thống kê giữ tiếng Anh
l31 | tests | run_with | pytest -n 4 | test_fit_curve cần seed cố định 1234
l32 | test database | is_reused | --reuse-db | sau khi đổi migration phải chạy --create-db một lần
l33 | đơn vị đo | is_handled_by | pint | lưu theo SI, hiển thị theo đơn vị người dùng chọn
l34 | nhiệt độ tủ lạnh | is_logged_every | 5 phút | cảm biến gửi qua MQTT, cảnh báo khi trên -70 độ
l35 | cảnh báo tủ lạnh | calls | số trực của phòng | email ban đêm không ai đọc
l36 | hóa chất hết hạn | is_marked | màu đỏ trong danh mục | báo trước 30 ngày
l37 | barcode scanner | types_like | a keyboard | ô nhập phải tự focus, kết thúc bằng Enter
l38 | search | uses | Postgres full text with unaccent | người dùng gõ không dấu
l39 | template cache | caused | trang cũ sau khi deploy | phải chạy lại gunicorn, reload không đủ
l40 | static files | are_served_by | WhiteNoise | không cần nginx
l41 | bảng measurement | has | 40 triệu dòng | chia partition theo tháng, truy vấn phải có điều kiện measured_at
l42 | admin | is_slow_on | trang measurement | raw_id_fields và show_full_result_count = False
l43 | xuất dữ liệu | supports | CSV và Parquet | Parquet cho nhóm dùng R
l44 | timezone | is | Europe/Berlin | viện ở Leipzig; đổi giờ mùa hè từng làm sai trục thời gian
l45 | trục thời gian | must_use | giây kể từ lúc bắt đầu | không dùng giờ địa phương
l46 | notebook Jupyter | is_only_for | thử nghiệm | mã dùng thật phải chuyển vào labbook/analysis
l47 | git-lfs | holds | file mẫu trên 5 MB | quên cài thì test đọc phải file con trỏ
l48 | code review | needs | một người trong nhóm phân tích | vì sai số học khó thấy
l49 | phiên bản API | is | chưa có | chỉ có trang web, các nhóm khác tải file
l50 | bản sao lưu | is_tested | mỗi quý | khôi phục vào máy thử, lần cuối mất 3 giờ
""",
    # Collects readings of electricity meters: Rust, MQTT, TimescaleDB.
    "meter": """
m01 | collector | written_in | Rust | tokio, một tiến trình cho 20.000 đồng hồ
m02 | meters | report_every | 15 minutes | firmware cũ 1.x gửi mỗi giờ
m03 | broker | is | Mosquitto | chạy một nút, đủ cho 5.000 kết nối
m04 < m03 | broker | is | EMQX 5 | cụm 3 nút, Mosquitto nghẽn ở 8.000 kết nối
m05 | topic | looks_like | grid/{region}/{meter_id}/reading | dấu / ở đầu là sai, sẽ tạo thêm một tầng rỗng
m06 | payload | is_encoded_as | CBOR | JSON tốn gấp ba băng thông NB-IoT
m07 | decode_frame | rejects | khung dài hơn 512 byte | firmware lỗi từng gửi 64 KB làm hết bộ nhớ
m08 | checksum | is | CRC-16/MODBUS | không phải CRC-16/CCITT như tài liệu của hãng ghi
m09 | readings | are_stored_in | TimescaleDB hypertable readings | chunk 1 ngày, nén sau 7 ngày
m10 | dữ liệu thô | is_kept_for | 90 ngày | sau đó chỉ còn trung bình mỗi giờ
m11 < m10 | dữ liệu thô | is_kept_for | 400 ngày | cơ quan quản lý cần đối chiếu cả năm trước
m12 | hourly_rollup | is | continuous aggregate | refresh trễ 2 giờ để chờ đồng hồ gửi muộn
m13 | đồng hồ gửi muộn | arrives_up_to | 48 giờ sau | mất sóng thì đồng hồ giữ lại rồi gửi bù
m14 | insert | is_batched_by | COPY every 500 ms | từng INSERT một chỉ đạt 3.000 dòng mỗi giây
m15 | duplicate readings | are_dropped_by | ON CONFLICT DO NOTHING | khóa là (meter_id, ts)
m16 | meter clock | drifts | tới 40 giây mỗi tháng | server gửi giờ chuẩn mỗi ngày qua topic /time
m17 | firmware update | goes_through | A/B partitions | hỏng thì tự quay về bản trước sau 3 lần khởi động lỗi
m18 | firmware image | is_signed_with | ed25519 | khóa riêng trong YubiHSM, chỉ Lan có thẻ
m19 | rollout | starts_with | 1% đồng hồ | chờ 24 giờ rồi mới lên 10%, lần v2.3.0 làm treo 300 cái
m20 | fw v2.3.0 | must_not_be_used | vì treo khi mất sóng | dùng v2.3.2 trở lên
m21 | tls | uses | client certificates | mỗi đồng hồ một cái, hạn 10 năm, thu hồi bằng CRL
m22 | cert_rotation | failed_with | "certificate verify failed: CRL has expired" | CRL phải ký lại mỗi 30 ngày, giờ có cron
m23 | backpressure | is_done_by | bounded channel of 10_000 | đầy thì ngừng đọc MQTT chứ không bỏ dữ liệu
m24 | unwrap() | is_forbidden | outside tests | clippy::unwrap_used bật ở mức deny
m25 | errors | use | thiserror in libraries, anyhow in main | đừng trộn
m26 | user | prefers | giải thích bằng ví dụ số | không cần lý thuyết dài
m27 | user | wants | hỏi trước khi thêm crate | mỗi crate mới là một rủi ro chuỗi cung ứng
m28 | build | targets | aarch64-unknown-linux-musl | cross-compile bằng cargo-zigbuild
m29 | openssl | was_replaced_by | rustls | openssl không link được với musl
m30 | dashboard | is | Grafana | thư mục grid-ops, đừng sửa tay, có file JSON trong repo
m31 | alert no-data | fires_after | 45 phút | trước đó 20 phút thì báo động giả mỗi lần nhà mạng bảo trì
m32 | mất điện | is_detected_by | tin nhắn last gasp | tụ điện cho 200 ms để gửi
m33 | last_gasp | can_be_lost | khoảng 30% | cần ít nhất 3 đồng hồ cùng trạm mới kết luận mất điện
m34 | hóa đơn tiền điện | is_calculated_by | hệ thống khác | ta chỉ giao file CSV ngày 1 hằng tháng qua SFTP
m35 | billing_export | runs_at | 03:00 ngày 1 | chạy lại được, file cũ bị ghi đè
m36 | giá trị âm | means | nhà có điện mặt trời phát ngược | không phải lỗi, đừng lọc
m37 | overflow | happens_at | 999999.9 kWh | công tơ quay về 0, hàm delta_kwh phải xử lý
m38 | delta_kwh | treats_as_rollover | số giảm hơn 900000 | giảm ít hơn là thay công tơ
m39 | integration tests | need | testcontainers | EMQX và Timescale thật, không giả lập
m40 | bench | showed | 85.000 thông điệp mỗi giây | trên máy 8 nhân, nghẽn ở giải mã CBOR
m41 | kubernetes | runs_in | cụm on-prem k3s | dữ liệu không được ra khỏi Việt Nam
m42 | secrets | come_from | Vault | không để trong Helm values
m43 | helm chart | lives_in | deploy/chart | giá trị production ở kho riêng grid-gitops
m44 | release | is_tagged | vX.Y.Z on main | ArgoCD tự lấy, không kubectl apply tay
m45 | postgres pool | is_limited_to | 20 connections | pgbouncer ở chế độ transaction, không dùng prepared statement
m46 | prepared statement | fails_with | "prepared statement \"s_1\" does not exist" | do pgbouncer, tắt bằng statement_cache_capacity(0)
m47 | vùng miền Trung | loses_signal | mùa bão | tháng 9 tới 11, đừng coi là sự cố phần mềm
m48 | region code | is | hai chữ cái theo ISO 3166-2:VN | HN, SG, DN
m49 | meter_id | has | 13 chữ số | số cuối là số kiểm tra Luhn
m50 | tracing | exports_to | Tempo via OTLP | lấy mẫu 1%, bật 100% bằng biến METER_TRACE_ALL
""",
    # Cuts and renders videos: Python workers, ffmpeg, GPUs.
    "clips": """
c01 | render worker | runs | ffmpeg 7.1 | bản tự build có libfdk_aac, bản của Debian không có
c02 | job queue | is | Celery with Redis | mỗi video một task
c03 < c02 | job queue | is | Temporal | Celery mất trạng thái khi worker chết giữa lúc dựng phim dài
c04 | fix_queue | requeues | job kẹt quá 30 phút | lệnh `python -m clips.fix_queue --older 30m`, an toàn khi chạy lại
c05 | GPU node | has | 2x RTX 4090 | NVENC tối đa 8 phiên mỗi card
c06 | nvenc | fails_with | "OpenEncodeSessionEx failed: out of memory (10)" | khi quá 8 phiên; giới hạn bằng semaphore NVENC_SLOTS
c07 | video đầu ra | is_encoded_as | H.264 High 4.1 | HEVC không phát được trên TV cũ của khách
c08 < c07 | video đầu ra | is_encoded_as | AV1 với bản H.264 dự phòng | giảm 40% băng thông, TV cũ vẫn nhận H.264
c09 | loudness | is_normalized_to | -14 LUFS | hai lượt loudnorm, một lượt thì lệch tới 2 LU
c10 | phụ đề | is_generated_by | Whisper large-v3 | tiếng Việt sai tên riêng, có từ điển sửa ở data/names.tsv
c11 | whisper | hallucinates_on | đoạn im lặng | cắt im lặng bằng silero-vad trước
c12 | font phụ đề | is | Montserrat SemiBold | cần bản có dấu tiếng Việt, bản cũ thiếu chữ ơ ư
c13 | thumbnail | is_taken_at | cảnh có mặt người | không lấy khung đầu vì thường đen
c14 | temp files | live_in | /scratch | NVMe 2 TB, dọn sau mỗi job; đầy đĩa từng làm treo cả cụm
c15 | clean_scratch | deletes | thư mục cũ hơn 6 giờ | bỏ qua thư mục có file .keep
c16 | upload | uses | tus resumable upload | file trên 5 GB, mạng của khách hay đứt
c17 | storage | is | Cloudflare R2 | không tính phí tải ra
c18 | signed URL | expires_after | 6 giờ | khách phàn nàn 1 giờ quá ngắn khi duyệt phim
c19 | aspect ratio | is_cropped_to | 9:16 cho TikTok | theo khuôn mặt, không cắt giữa màn hình
c20 | crop_to_face | smooths_with | Kalman filter | không làm mượt thì hình giật khi người nói lắc đầu
c21 | nhạc nền | must_be | có giấy phép | chỉ dùng thư mục music/licensed, đã bị YouTube gỡ hai video
c22 | watermark | is_added | chỉ cho gói miễn phí | góc phải dưới, mờ 60%
c23 | gói miễn phí | allows | 10 phút mỗi tháng | tính theo phút đầu ra, không theo phút tải lên
c24 < c23 | gói miễn phí | allows | 30 phút mỗi tháng | tăng từ tháng 10 để giữ người dùng mới
c25 | color space | must_be | bt709 | video iPhone là HLG bt2020, không đổi thì màu nhạt
c26 | tone mapping | uses | libplacebo | zscale nhanh hơn nhưng da người bị cam
c27 | fps | is_kept | như bản gốc | trừ khi trên 60 thì hạ xuống 60
c28 | variable frame rate | causes | lệch tiếng | quay màn hình ra VFR, phải thêm -fps_mode cfr
c29 | API | is_built_with | FastAPI | Pydantic v2, không dùng Django
c30 | webhook | is_signed_with | HMAC-SHA256 | header X-Clip-Signature, có dấu thời gian chống gửi lại
c31 | user | prefers | log có cấu trúc JSON | không dùng print
c32 | user | dislikes | lớp trừu tượng thừa | chỉ tách hàm khi dùng từ hai chỗ
c33 | tests | compare | SSIM with golden files | ngưỡng 0,98; golden files nằm trong tests/golden
c34 | golden files | must_be_regenerated | sau khi đổi bản ffmpeg | make golden, xem bằng mắt trước khi commit
c35 | docker image | weighs | 4,2 GB | tầng CUDA riêng để không tải lại
c36 | CUDA | is_pinned_to | 12.4 | driver trên node là 550, bản 12.6 cần 560
c37 | spot instance | is_not_used | cho video dài | bị lấy lại giữa chừng, Temporal làm lại từ đầu đoạn
c38 | segment | lasts | 30 giây | mỗi đoạn một activity, ghép bằng concat demuxer
c39 | concat demuxer | drops_audio_when | codec khác nhau giữa các đoạn | mọi đoạn phải cùng tham số
c40 | priority | is_given_to | khách trả tiền | hai task queue: paid và free
c41 | thời gian dựng | should_be_under | 0,5 lần thời lượng | báo động khi quá 1 lần
c42 | database | is | MySQL 8.4 | PlanetScale đóng gói hobby nên tự chạy
c43 | alembic | needs | --autogenerate reviewed by hand | nó không thấy đổi tên cột, sẽ xóa rồi thêm
c44 | emoji in titles | broke | utf8 columns | phải là utf8mb4, lỗi "Incorrect string value: '\\xF0\\x9F'"
c45 | nội dung nhạy cảm | is_checked_by | người duyệt | mô hình chỉ gợi ý, không tự chặn
c46 | video của khách | is_deleted_after | 30 ngày | trừ khi ghim; nói rõ trong điều khoản
c47 | metrics | go_to | Prometheus | số job chờ theo gói, thời gian dựng, phiên NVENC đang dùng
c48 | autoscaling | is_by | số job chờ | KEDA, tối đa 6 node vì hạn mức GPU
c49 | ffprobe | returns_no_duration_for | file webm từ MediaRecorder | phải đọc hết file để biết độ dài
c50 | release | is_blocked_during | giờ phát của khách, 18:00-22:00 | trừ khi sửa lỗi khẩn
""",
    # The web editor of the same video product: a repository of its own.
    "editor": """
e01 | editor | is_built_with | SvelteKit 2 | Svelte 5 runes, không dùng store cũ
e02 | timeline | is_drawn_on | canvas | DOM bị giật khi hơn 200 đoạn
e03 | preview | plays_with | hls.js | bản xem trước 540p, không phải file gốc
e04 < e03 | preview | plays_with | WebCodecs | hls.js trễ 2 giây khi tua, WebCodecs chính xác từng khung
e05 | Safari | lacks | WebCodecs AudioDecoder | dưới bản 26 thì quay về hls.js
e06 | undo | keeps | 100 bước | lưu lệnh chứ không lưu cả trạng thái
e07 | dự án của người dùng | is_saved | tự động mỗi 3 giây | có version để phát hiện hai tab cùng sửa
e08 | hai tab cùng sửa | results_in | thông báo xung đột | không tự gộp, người dùng chọn bản giữ lại
e09 | project_version | mismatch_returns | 412 Precondition Failed | header If-Match
e10 | styling | uses | Tailwind CSS 4 | cấu hình trong app.css, không còn tailwind.config.js
e11 | màu chủ đạo | is | #0F766E | nút chính và thanh thời gian
e12 | dark mode | is_the_default | cho trình dựng phim | trang tiếp thị thì sáng
e13 | keyboard shortcuts | follow | Premiere Pro | J K L để tua, dấu cách để phát
e14 | useShortcut | ignores_keys_in | ô nhập chữ | gõ tên dự án có chữ k từng làm dừng video
e15 | drag and drop | uses | pointer events | HTML5 drag không chạy trên máy tính bảng
e16 | waveform | is_computed_in | Web Worker | file một giờ mất 1,8 giây
e17 | upload_panel | uses | tus-js-client | tiếp tục được sau khi đóng tab
e18 | API client | is_generated_from | OpenAPI schema | `pnpm gen:api`, đừng sửa src/lib/api/generated.ts
e19 | auth | is_handled_by | Clerk | phiên 7 ngày
e20 < e19 | auth | is_handled_by | Ory Kratos tự chạy | Clerk tính tiền theo người dùng, quá đắt khi vượt 50.000
e21 | feature flags | live_in | Unleash | tắt cờ cũ sau 2 tuần, kiểm tra mỗi thứ Sáu
e22 | bundle size | must_stay_under | 250 KB gzip | CI chặn bằng size-limit
e23 | lodash | is_forbidden | trong frontend | dùng hàm có sẵn của JS
e24 | user | prefers | component nhỏ dưới 150 dòng | tách khi dài hơn
e25 | user | dislikes | hiệu ứng chuyển động dài | tối đa 150 ms, tôn trọng prefers-reduced-motion
e26 | user | wants | xem ảnh chụp trước khi merge giao diện | ảnh ở cả hai chế độ sáng và tối
e27 | tests | run_with | Vitest browser mode | jsdom không có canvas
e28 | visual tests | use | Playwright screenshots | chỉ so trên Linux vì font macOS khác
e29 | e2e | needs | CLIPS_API_URL | trỏ tới API giả ở cổng 4010, chạy bằng prism
e30 | memory leak | was_in | VideoFrame không gọi close() | tab ăn 6 GB sau 10 phút, giờ có releaseFrame
e31 | releaseFrame | must_be_called | sau mỗi lần vẽ | có luật eslint tự viết kiểm tra
e32 | COOP and COEP headers | are_required_for | SharedArrayBuffer | làm hỏng iframe của YouTube, dùng credentialless
e33 | subtitle editor | splits_at | 42 ký tự mỗi dòng | tối đa hai dòng, theo chuẩn của Netflix
e34 | xuất phim | is_done_by | server | không dựng trong trình duyệt, máy yếu của khách quá chậm
e35 | bản nháp | is_stored_in | IndexedDB | mất mạng vẫn sửa được, gửi lên khi có mạng
e36 | IndexedDB | is_wiped_by | Safari sau 7 ngày | nhắc người dùng nếu bản nháp chưa gửi
e37 | ngôn ngữ giao diện | are | Việt, Anh, Nhật | file ở src/locales, khóa theo màn hình
e38 | plural rules | come_from | Intl.PluralRules | tiếng Việt chỉ có một dạng
e39 | time format | is | HH:MM:SS:FF | FF là số khung, theo fps của dự án
e40 | snapping | happens_within | 8 px | giữ Alt để tắt
e41 | hosting | is | Cloudflare Pages | bản xem thử cho mỗi pull request
e42 | nhánh | is_named | loại/mô-tả-ngắn | ví dụ fix/timeline-zoom, không có số ticket
e43 | pull request | is_merged_by | squash | tiêu đề theo conventional commits
e44 | node | is_pinned_to | 22 LTS | trong .nvmrc và Volta
e45 | ResizeObserver | throws | "ResizeObserver loop completed with undelivered notifications" | bọc trong requestAnimationFrame
e46 | Sentry | ignores | lỗi ResizeObserver | nhiễu, không phải lỗi thật
e47 | analytics | is | Plausible | không cookie, nên không cần hỏi đồng ý
e48 | onboarding | takes | ba bước | bản năm bước làm 60% người bỏ dở
e49 | giá | is_shown_from | Stripe price API | đừng viết cứng số tiền
e50 | thư viện nhạc | loads | 40 bài mỗi lần | cuộn vô hạn, có nghe thử 15 giây
""",
}

QUESTIONS: dict[str, str] = {
    # The words of the fact, as someone writes who has it half in mind.
    "same words": """
bakery | đơn hàng làm tròn tiền thế nào | b05
bakery | khi nào thì gửi hóa đơn điện tử | b06
bakery | hoàn tiền cần những gì | b29
ferry | trẻ em có phải mua vé không | f19
ferry | chuyến bị hủy vì bão thì xử lý ra sao | f23
lab | mẫu thí nghiệm đánh số kiểu gì | l05
lab | cảnh báo tủ lạnh gửi cho ai | l35
meter | giá trị âm trong dữ liệu có phải lỗi không | m36
clips | phụ đề được tạo bằng gì | c10
clips | nhạc nền lấy ở đâu | c21
editor | hai tab cùng sửa một dự án thì sao | e08
editor | user thích component như thế nào | e24
""",
    # Vietnamese as people type it in a terminal.
    "no tone marks": """
bakery | may in bep bi loi chu vuong | b08
bakery | ton kho kiem tra luc nao | b10
bakery | khuyen mai co cong don voi the thanh vien khong | b11
bakery | doanh thu ngay tinh tu may gio | b26
bakery | so dien thoai khach co bi che khong | b39
ferry | danh sach hanh khach gui cho cang vu khi nao | f20
ferry | khach doan mua ve the nao | f46
ferry | cong no dai ly tra khi nao | f50
lab | don vi do luu theo gi | l33
lab | hoa chat het han bao truoc bao lau | l36
lab | ket qua do da ky co sua duoc khong | l09
meter | dong ho gui muon toi da bao lau | m13
meter | mat dien phat hien bang cach nao | m32 m33
clips | video cua khach bi xoa sau bao nhieu ngay | c46
clips | noi dung nhay cam ai duyet | c45
editor | mau chu dao cua giao dien la gi | e11
editor | ban nhap luu o dau khi mat mang | e35
""",
    # Both ways to set the mark on oa, oe and uy are in use; the facts have the other one.
    "other place of the mark": """
bakery | huỷ đơn thì ghi lại ở đâu | b43
bakery | hoá đơn điện tử phát hành qua bên nào | b06
ferry | khoá riêng để ký QR nằm ở đâu | f10
lab | công thức hoá học hiển thị bằng gì | l28
""",
    # Another word for the same thing, in the same language.
    "other words": """
bakery | xuất bản phiên bản mới vào ngày nào trong tuần | b50
bakery | mất internet ở cửa hàng thì bán hàng kiểu gì | b17 b18
bakery | sao lưu dữ liệu ban đêm để ở đâu | b16
ferry | how do we prevent selling the same seat twice | f04
ferry | which package manager should I use | f26
lab | mỗi nhóm có xem được dữ liệu của nhau không | l21 l22
lab | how long do we have to keep the original files | l19
meter | how are repeated measurements handled | m15
meter | gateway chịu được bao nhiêu tin một giây | m40
clips | âm lượng chuẩn là bao nhiêu | c09
clips | why is sound out of sync with the picture | c28
editor | đặt tên branch ra sao | e42
""",
    # The question in one language, the fact in the other, or both in one sentence.
    "mixed languages": """
bakery | where do refunds need manager approval | b29
bakery | kitchen printer prints squares instead of Vietnamese | b08
bakery | user có thích đổi state management không | b24
ferry | tại sao search page bị chậm | f48
ferry | cookie session tên gì và SameSite ra sao | f30
ferry | giờ khởi hành trong CSV thuộc timezone nào | f18 f17
lab | tại sao celery task bị mất | l17
lab | barcode scanner hoạt động thế nào trên form | l37
meter | how long can a meter be late with its readings | m13
meter | firmware bị lỗi thì rollback thế nào | m17
clips | thumbnail lấy ở khung hình nào | c13
clips | priority queue cho khách trả tiền | c40
editor | keyboard shortcut của editor giống phần mềm nào | e13
editor | memory leak trong preview do đâu | e30
""",
    # Nothing but a name, a path or the text of an error, often not spelled as in the fact.
    "identifier": """
bakery | invoice_batcher | b07
bakery | offline queue | b18
bakery | clientOrderId | b19 b18
bakery | write: broken pipe | b09
ferry | cancelSailing | f24 f23
ferry | sailings.ts | f16
ferry | login.spec | f28 f27
ferry | Module not found: Can't resolve 'net' | f32
lab | read_ph_csv | l08
lab | least_squares | l14
lab | visible_to | l22
meter | delta kwh | m38 m37
meter | internal error: prepared statement "s_1" does not exist (SQLSTATE 26000) | m46
clips | fix_queue | c04
clips | fix queue | c04
clips | NVENC_SLOTS | c06
clips | OpenEncodeSessionEx failed | c06
editor | generated.ts | e18
editor | release_frame | e31 e30
editor | src/lib/api | e18
""",
    # The answer was another one before; only the current fact is right.
    "changed later": """
bakery | bep-api dùng database gì | b03
bakery | mua bao nhiêu tiền thì được 1 điểm thành viên | b13
bakery | sửa giá trong menu ở đâu | b22
ferry | seat hold bao nhiêu phút | f03
ferry | nhà cung cấp thanh toán payment hiện tại | f06
ferry | web đang hosting ở đâu | f36
lab | python phiên bản mấy | l03
meter | dữ liệu thô giữ bao lâu | m11
clips | job queue đang dùng là gì | c03
editor | auth dùng dịch vụ nào | e20
""",
    # Not in memory. An answer to one of these is a false hit.
    "not there": """
bakery | tích hợp GrabFood ở đâu | -
bakery | Kubernetes namespace cho staging | -
ferry | GraphQL schema stitching | -
ferry | cấu hình Terraform state backend | -
lab | máy ly tâm bảo trì khi nào | -
lab | OAuth client secret rotation | -
meter | Kafka partition count | -
clips | kode có nhớ mật khẩu wifi văn phòng không | -
clips | iOS push notification certificate | -
editor | Storybook addon | -
""",
}

HELD_OUT: dict[str, str] = {
    "same words": """
bakery | thu ngân đăng nhập bằng gì | b37
ferry | hoàn vé được tới lúc nào trước khi tàu chạy | f08
clips | gói miễn phí có watermark không | c22
meter | hóa đơn tiền điện do ai tính | m34
""",
    "no tone marks": """
bakery | gia banh luu kieu so gi | b20
ferry | app soat ve co can mang khong | f11
lab | ban sao luu bao lau thu mot lan | l50
meter | vung mien trung hay mat song thang may | m47
clips | thoi gian dung toi da bao nhieu | c41
editor | thu vien nhac tai bao nhieu bai | e50
""",
    "other words": """
bakery | how do we avoid two servers changing the schema at the same time | b33
ferry | gửi thư cho khách bằng dịch vụ nào | f21
lab | người ngoài viện vào hệ thống được bao lâu | l23
editor | số bước hoàn tác tối đa | e06
""",
    "mixed languages": """
lab | why is the admin page for measurements slow | l42
meter | broker chịu tải connection thế nào | m04
clips | subtitle font nào có đủ dấu tiếng Việt | c12
editor | visual test chạy trên hệ điều hành nào | e28
""",
    "identifier": """
bakery | order_voids | b43
ferry | parse departure | f18
lab | acks late | l17
meter | certificate verify failed | m22
editor | upload panel | e17
""",
    "changed later": """
lab | biểu đồ vẽ bằng thư viện gì | l13
clips | gói miễn phí được bao nhiêu phút | c24
editor | preview phát bằng gì | e04
""",
    "not there": """
ferry | Zalo mini app | -
lab | kính hiển vi điện tử đặt lịch | -
meter | LoRaWAN gateway firmware key | -
editor | WebSocket reconnect jitter | -
""",
}

INSTRUCTIONS: dict[str, str] = {
    "instruction": """
bakery | sửa lỗi in phiếu bếp ra toàn ô vuông | b08 b09
bakery | viết migration thêm cột ghi chú cho bảng đơn hàng | b33
ferry | thêm test cho đặt vé | f27 f28 f04 f03
ferry | doi sang tai khoan thanh toan moi | f06 f41 f07
ferry | thêm cột ghi chú cho khách vào database | f14 f15 f13 f12
lab | fix the crash when importing a pH file | l08 l07
lab | thêm thư viện vẽ biểu đồ 3D | l13 l24 l04
meter | viết hàm tính điện tiêu thụ giữa hai lần đọc | m38 m37 m36
clips | update ffmpeg to 8.0 | c01 c34
editor | thêm phím tắt để cắt đoạn phim | e13 e14
editor | refactor component timeline cho gọn | e24 e02
editor | tao nhanh moi cho phan sua loi | e42
""",
    "not there": """
bakery | giải thích đoạn code này giúp mình | -
lab | viết README cho repo | -
meter | chạy lại lệnh vừa rồi | -
clips | explain what this regex does | -
""",
}

HELD_OUT_INSTRUCTIONS: dict[str, str] = {
    "instruction": """
bakery | thêm trạng thái hủy vào đơn hàng | b42 b43
bakery | commit giúp mình phần vừa sửa | b23
bakery | lam man hinh doanh thu theo ngay | b26 b25 b49
ferry | add a Korean translation for the refund page | f42 f08
ferry | cài thêm thư viện gửi email | f21 f26
lab | tang toc trang danh sach ket qua do | l41 l42
lab | explain this function to me | l30
lab | deploy bản mới lên server | l25 l39 l24
meter | refactor error handling in the parser | m25 m24 m07
meter | đẩy firmware mới ra toàn bộ đồng hồ | m19 m20 m17 m18
clips | video dài bị treo giữa chừng, tìm nguyên nhân | c14 c04 c03 c37
clips | xóa các file tạm cũ | c14 c15
editor | sửa cái timeline bị giật khi kéo | e02 e15
editor | merge giúp mình pull request này | e43 e26
""",
    "not there": """
ferry | đổi tên biến cho dễ đọc | -
editor | tìm chỗ nào gọi hàm này | -
bakery | cảm ơn, làm tiếp đi | -
meter | in ra nội dung file vừa tạo | -
""",
}

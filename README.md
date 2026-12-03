# Bot giá cà phê → Telegram

- 07:00 mỗi sáng: báo cáo giá 4 thị trường (Đắk Lắk, Lâm Đồng, Gia Lai, Đắk Nông).
- Biến động ≥ 5% (mặc định) so với mốc tham chiếu: cảnh báo ngay; ≥ 10%: nhãn "RẤT MẠNH".
- Mốc tham chiếu = giá lúc báo cáo sáng hoặc lần cảnh báo gần nhất.

## Chạy trên GitHub Actions (không cần cài gì)
1. Tạo bot với @BotFather → lấy `TELEGRAM_BOT_TOKEN`.
2. Thêm bot vào nhóm Telegram, gửi 1 tin nhắn trong nhóm.
3. Tạo repo GitHub, upload toàn bộ thư mục này (giữ nguyên `.github/workflows`).
4. Settings → Secrets and variables → Actions → thêm Secrets: `TELEGRAM_BOT_TOKEN`, `TELEGRAM_CHAT_ID`.
   (Tuỳ chọn, tab Variables: `ALERT_THRESHOLD_PERCENT`, `STRONG_THRESHOLD_PERCENT`.)
5. Tab Actions → "Coffee price bot" → Run workflow → chọn `test` / `simulate-up` / `simulate-down` để kiểm tra.

## Chạy trên máy (tuỳ chọn)
    pip install -r requirements.txt
    cp .env.example .env   # điền token
    python coffee_bot.py --get-chat-id   # lấy chat_id nhóm
    python coffee_bot.py --dry-run       # xem thử, không gửi
    python coffee_bot.py --test          # gửi thử
    python coffee_bot.py --simulate 6    # giả lập tăng 6%
    python coffee_bot.py --loop          # chạy liên tục

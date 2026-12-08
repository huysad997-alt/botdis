DISCORD BOT — GEMINI CHAT AI + PLAYLIST + AUDIO MIC BRIDGE

GÓI NÀY GỒM
- main.py: bot Discord, menu, playlist/audio và CHAT AI dùng Google Gemini API.
- mic_bridge.py: cầu nối mic ảo Windows hiện có.
- requirements.txt: thư viện cần cài.
- .env.example: mẫu biến môi trường, không chứa API key thật.

CÀI TRÊN BOT-HOSTING.NET
1. Dừng bot. Sao lưu main.py hiện tại và giữ thư mục music/ nếu có nhạc.
2. Tải main.py, requirements.txt và mic_bridge.py trong gói lên hosting (hoặc giải nén gói, giữ lại thư mục music hiện có).
3. Trong Environment Variables, đặt DISCORD_BOT_TOKEN, BOT_ADMIN_IDS, và GEMINI_API_KEY. Đặt GEMINI_MODEL=gemini-2.5-flash. Có thể đặt DISCORD_GUILD_ID để sync slash command nhanh.
4. Tạo API key tại https://aistudio.google.com/apikey. Không dán key vào Discord hay mã nguồn.
5. Bật MESSAGE CONTENT INTENT trong Discord Developer Portal.
6. Cài requirements.txt / khởi động lại bot, dùng /menu rồi bấm Bật CHAT AI. Dùng /chat để chat riêng, /chat_clear để xóa lịch sử của mình trong RAM.

LỊCH SỬ VÀ GIỚI HẠN
- Lịch sử theo người dùng/kênh được giữ trong RAM tối đa 24 tin nhắn và mất khi restart.
- Mỗi input giới hạn 4000 ký tự; output giới hạn 700 token.
- Gemini API có hạn mức miễn phí tùy model, khu vực và dự án; kiểm tra AI Studio Usage/Rate limits. Miễn phí không có nghĩa là không giới hạn.
- Nội dung gửi qua free tier có thể được dùng để cải thiện sản phẩm Google theo điều khoản hiện hành; không gửi dữ liệu nhạy cảm.
- Nếu báo model không khả dụng, kiểm tra model đang được cấp quyền tại Google AI Studio và đổi GEMINI_MODEL tương ứng.
- Nếu API key từng bị lộ, thu hồi và tạo key mới.

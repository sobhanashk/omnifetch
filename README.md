# OmniFetch — Universal Video Downloader (Web App + Telegram Bot)

OmniFetch is a cPanel-ready Python web app and Telegram bot designed to extract and download videos from:
- **Known platforms**: X.com (Twitter), Reddit (auto-merges video + audio), YouTube, TikTok, Instagram, Vimeo, etc. via `yt-dlp` + X/Reddit API fallbacks.
- **Less-known websites & third-party embeds**: Recursive iframe crawler, Dean Edwards `p,a,c,k,e,d` JS unpacker, base64/hex/unicode decoder, JSON-LD / OpenGraph / HTML5 player parser, specialized resolvers (DoodStream, Streamtape, Mixdrop, Filemoon/StreamWish/Vidhide, VOE, OK.ru, etc.), and Cloudflare TLS impersonation (`curl_cffi`).
- **HLS (`.m3u8`) & DASH (`.mpd`)**: Master playlist quality parsing, `ffmpeg` remuxing, plus a **pure-Python AES-128 HLS downloader** fallback when `ffmpeg` is missing on shared cPanel hosting.
- **Optional Headless Browser Sniffer**: Playwright Chromium network interception when static/JS extraction isn't enough.

---

## Local Setup (Windows / Linux / macOS)

```bash
python -m venv .venv
# Windows:
.venv\Scripts\activate
# Linux/macOS:
# source .venv/bin/activate

pip install -r requirements.txt
cp .env.example .env
# Edit .env and set TELEGRAM_BOT_TOKEN, APP_SECRET, etc.
python run.py
```

Open `http://127.0.0.1:5000` in your browser.
In `TELEGRAM_MODE=polling`, the Telegram bot starts automatically in the background alongside the web UI.

Optional Playwright browser sniffer (for heavily JS-obfuscated players):
```bash
pip install playwright
playwright install chromium
```

---

## cPanel Deployment (Setup Python App + Telegram Webhook)

1. **Upload files** to your cPanel directory (e.g. `/home/username/omnifetch`).
2. In cPanel **Setup Python App**:
   - **Python version**: `3.11` or `3.12` (3.10+ works)
   - **Application root**: `omnifetch`
   - **Application URL**: your domain or subdomain (HTTPS enabled)
   - **Application startup file**: `passenger_wsgi.py`
   - **Application Entry point**: `application`
3. Click **Create**, then open the cPanel Terminal (or use the UI's "Run Pip Install"):
   ```bash
   pip install -r requirements.txt
   ```
4. Create `.env` in `/home/username/omnifetch/.env` based on `.env.example`:
   ```env
   APP_SECRET=<generate-a-long-random-secret>
   PUBLIC_BASE_URL=https://yourdomain.com
   TELEGRAM_BOT_TOKEN=<your-bot-token>
   TELEGRAM_MODE=webhook
   TELEGRAM_WEBHOOK_SECRET=<generate-another-random-secret>
   ENABLE_PLAYWRIGHT=false
   ```
5. **Restart** the Python App in cPanel.
6. Register the Telegram webhook by opening this URL once in your browser:
   ```
   https://yourdomain.com/telegram/setup-webhook/<YOUR_TELEGRAM_WEBHOOK_SECRET>
   ```
   Telegram will reply with `{"ok": true, "result": true, "description": "Webhook was set"}`.

### Notes for Shared cPanel Hosts
- If `ffmpeg` is not installed on your cPanel server, OmniFetch automatically falls back to its pure-Python HLS segment downloader (`.ts` output, including AES-128 encrypted streams). If you upload a static `ffmpeg` binary (e.g. to `/home/username/bin/ffmpeg`), set `FFMPEG_PATH=/home/username/bin/ffmpeg` in `.env` for full MP4 remuxing and Reddit/YouTube video+audio merging.
- Telegram Bot API limits direct file uploads to 50 MB (`MAX_TG_FILE_MB=49`). Larger videos are saved on the server and sent to the user as a signed web download link.

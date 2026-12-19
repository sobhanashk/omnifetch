# OmniFetch Remote Sniffer Service

Minimal Playwright Chromium network sniffer for offloading browser-gated sites from shared cPanel hosting.

## Deploy Free on HuggingFace Spaces (Docker)
1. Create a new Space on `https://huggingface.co/new-space` -> select **Docker** (Blank) -> **Free CPU** (16 GB RAM).
2. Upload `Dockerfile`, `requirements.txt`, and `server.py` from this folder.
3. In Space **Settings -> Variables and secrets**, add Secret:
   - `SNIFFER_TOKEN` = `<any-random-secret>`
4. Wait for Space to show **Running**, then copy your Space URL (`https://<user>-<space>.hf.space`).
5. In cPanel `.env`, set:
   ```env
   REMOTE_SNIFFER_URL=https://<user>-<space>.hf.space/sniff
   REMOTE_SNIFFER_TOKEN=<same-random-secret>
   ```
   Restart the cPanel Python App. Both the Web UI and Telegram Bot will now automatically offload blocked/anti-bot sites to your remote Chromium sniffer.

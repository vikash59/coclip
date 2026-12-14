# CoClip — Collaborative Video Hub

A self-contained, zero-dependency Python + SQLite + HTML/CSS/JS prototype modeling a TikTok-style short-video platform and its official TikTok for Developers API integration architecture.

## Project Structure

- `coclip.py` — HTTP server (`ThreadingHTTPServer`), REST APIs, SQLite schema (`users`, `videos`, `likes`, `comments`, `follows`, `channels`, `membership_plans`, `memberships`, `user_interests`, `watch_history`, `webhook_events`), and `/uploads/` media handling.
- `static/index.html`, `static/styles.css`, `static/app.js` — Vertical 9:16 short-video feed (`For You`, `Following`), search, animated canvas demo reels + real `.mp4`/`.webm` upload playback, comment drawer, simulated TikTok webhook ingestion, and an in-app **API Access Guide**.
- `test_coclip.py` — In-process `unittest` suite covering feed seeding, likes, comments, follows, video uploads, webhook idempotency, multi-platform sync, memberships, PWA assets, and feed ranking.

## Run Locally

```powershell
python coclip.py
```

Then open `http://127.0.0.1:8765` in your browser.

## Run Tests

```powershell
python -m unittest discover -v
```

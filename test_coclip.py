"""In-process tests for CoClip Collaborative Video Hub HTTP handlers and SQLite layer."""

import io
import json
import os
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

import coclip as app


class FakeSocket:
    """Minimal socket-like wrapper for testing BaseHTTPRequestHandler in-process."""

    def __init__(self, raw_request: bytes) -> None:
        self._rfile = io.BytesIO(raw_request)
        self._wfile = io.BytesIO()

    def makefile(self, mode: str, *args, **kwargs):
        return self._rfile if "r" in mode else self._wfile

    def sendall(self, data: bytes) -> None:
        self._wfile.write(data)

    def close(self) -> None:
        pass


def dispatch(method: str, path: str, body: bytes = b"", headers: dict[str, str] | None = None) -> tuple[int, dict]:
    """Invoke TikTokRequestHandler directly without opening a network port."""
    hdrs = headers or {}
    if body and "Content-Length" not in hdrs:
        hdrs["Content-Length"] = str(len(body))
    header_lines = "".join(f"{k}: {v}\r\n" for k, v in hdrs.items())
    raw_req = f"{method} {path} HTTP/1.1\r\nHost: localhost\r\n{header_lines}\r\n".encode("utf-8") + body

    sock = FakeSocket(raw_req)
    app.TikTokRequestHandler(sock, ("127.0.0.1", 0), None)
    raw_resp = sock._wfile.getvalue()
    head, resp_body = raw_resp.split(b"\r\n\r\n", 1)
    status_code = int(head.decode("utf-8").splitlines()[0].split()[1])
    content_type = ""
    for line in head.decode("utf-8").splitlines()[1:]:
        if line.lower().startswith("content-type:"):
            content_type = line.split(":", 1)[1].strip()
    parsed = json.loads(resp_body.decode("utf-8")) if "application/json" in content_type else resp_body.decode("utf-8")
    return status_code, parsed


class TikTokAppModelTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp_dir = tempfile.TemporaryDirectory()
        self.tmp_path = Path(self.tmp_dir.name)
        self.db_patch = patch.object(app, "DB_PATH", self.tmp_path / "test.db")
        self.up_patch = patch.object(app, "UPLOADS_DIR", self.tmp_path / "uploads")
        self.db_patch.start()
        self.up_patch.start()
        app.init_db()

    def tearDown(self) -> None:
        self.db_patch.stop()
        self.up_patch.stop()
        self.tmp_dir.cleanup()

    def test_static_and_feed_seeded(self) -> None:
        status, html = dispatch("GET", "/")
        self.assertEqual(status, 200)
        self.assertIn("CoClip", html)

        status, feed = dispatch("GET", "/api/feed")
        self.assertEqual(status, 200)
        self.assertGreaterEqual(len(feed["videos"]), 3)
        self.assertGreaterEqual(len(feed["creators"]), 3)

    def test_like_comment_follow_and_webhook_idempotency(self) -> None:
        status, like_res = dispatch("POST", "/api/videos/vid_1001/like", b"{}")
        self.assertEqual(status, 200)
        self.assertTrue(like_res["is_liked"])

        status, cmt_res = dispatch(
            "POST",
            "/api/videos/vid_1001/comments",
            json.dumps({"text": "Great model!"}).encode("utf-8"),
            {"Content-Type": "application/json"},
        )
        self.assertEqual(status, 201)
        self.assertEqual(cmt_res["comment"]["text"], "Great model!")

        status, fol_res = dispatch("POST", "/api/creators/creator_2/follow", b"{}")
        self.assertEqual(status, 200)
        self.assertTrue(fol_res["is_following"])

        wh_payload = json.dumps({"event_id": "evt_unique_99", "creator_id": "creator_2", "title": "Synced Clip"}).encode()
        s1, wh1 = dispatch("POST", "/api/tiktok/webhook", wh_payload, {"Content-Type": "application/json"})
        self.assertEqual(s1, 200)
        self.assertEqual(wh1["status"], "processed")

        s2, wh2 = dispatch("POST", "/api/tiktok/webhook", wh_payload, {"Content-Type": "application/json"})
        self.assertEqual(s2, 200)
        self.assertEqual(wh2["status"], "already_processed")

    def test_upload_and_create_video(self) -> None:
        s_up, up_res = dispatch("POST", "/api/upload", b"FAKE_MP4_BYTES", {"X-Filename": "demo.mp4"})
        self.assertEqual(s_up, 201)
        self.assertTrue(up_res["video_url"].startswith("/uploads/"))

        s_vid, vid_res = dispatch(
            "POST",
            "/api/videos",
            json.dumps({"title": "My Upload", "video_url": up_res["video_url"]}).encode("utf-8"),
            {"Content-Type": "application/json"},
        )
        self.assertEqual(s_vid, 201)
        self.assertEqual(vid_res["video"]["source_type"], "uploaded_video")

    def test_access_requirements_endpoint(self) -> None:
        status, data = dispatch("GET", "/api/access-requirements")
        self.assertEqual(status, 200)
        names = [p["name"] for p in data["products"]]
        self.assertIn("Login Kit", names)
        self.assertIn("Display API (v2)", names)
        self.assertIn("Webhooks", names)

    def test_social_url_embeds_and_platform_filter(self) -> None:
        yt_payload = json.dumps({
            "title": "YouTube Short",
            "source_url": "https://www.youtube.com/shorts/abc123XYZ",
        }).encode("utf-8")
        s1, yt_res = dispatch("POST", "/api/videos", yt_payload, {"Content-Type": "application/json"})
        self.assertEqual(s1, 201)
        self.assertEqual(yt_res["video"]["platform"], "youtube")
        self.assertEqual(yt_res["video"]["embed_link"], "https://www.youtube.com/embed/abc123XYZ?rel=0")

        ig_payload = json.dumps({
            "title": "IG Reel",
            "source_url": "https://www.instagram.com/reel/Cx999Demo/",
        }).encode("utf-8")
        s2, ig_res = dispatch("POST", "/api/videos", ig_payload, {"Content-Type": "application/json"})
        self.assertEqual(s2, 201)
        self.assertEqual(ig_res["video"]["platform"], "instagram")
        self.assertEqual(ig_res["video"]["embed_link"], "https://www.instagram.com/reel/Cx999Demo/embed")

        s3, yt_feed = dispatch("GET", "/api/feed?platform=youtube")
        self.assertEqual(s3, 200)
        self.assertEqual(len(yt_feed["videos"]), 1)
        self.assertEqual(yt_feed["videos"][0]["platform"], "youtube")

    def test_youtube_channel_subscribe_sync_and_delete(self) -> None:
        mock_entries = (
            "Mock Tech Channel",
            [
                {
                    "external_id": "ytVid999",
                    "title": "Latest Upload",
                    "description": "Synced automatically",
                    "published_ts": 1700000000,
                    "embed_link": "https://www.youtube.com/embed/ytVid999?rel=0",
                    "share_url": "https://www.youtube.com/watch?v=ytVid999",
                }
            ],
        )
        with patch.object(app, "fetch_youtube_rss_entries", return_value=mock_entries):
            s1, ch_res = dispatch(
                "POST",
                "/api/channels",
                json.dumps({"platform": "youtube", "channel_ref": "UC1234567890123456789012"}).encode("utf-8"),
                {"Content-Type": "application/json"},
            )
            self.assertEqual(s1, 201)
            self.assertEqual(ch_res["imported_count"], 1)

            # Second sync should not duplicate existing video
            s2, sync_res = dispatch("POST", "/api/channels/sync", b"{}", {"Content-Type": "application/json"})
            self.assertEqual(s2, 200)
            self.assertEqual(sync_res["imported_count"], 0)

            s3, del_res = dispatch("DELETE", f"/api/channels/{ch_res['channel']['id']}")
            self.assertEqual(s3, 200)
            self.assertTrue(del_res["deleted"])

    def test_membership_plans_and_exclusive_unlock_flow(self) -> None:
        s0, mem = dispatch("GET", "/api/memberships")
        self.assertEqual(s0, 200)
        self.assertGreaterEqual(len(mem["plans"]), 4)
        self.assertEqual(len(mem["active_memberships"]), 0)

        # Exclusive videos start locked
        s1, exc_feed = dispatch("GET", "/api/feed?platform=exclusive")
        self.assertEqual(s1, 200)
        by_id = {v["id"]: v for v in exc_feed["videos"]}
        self.assertTrue(by_id["vid_2001"]["locked"])
        self.assertTrue(by_id["vid_2002"]["locked"])

        # Subscribe to creator_1 supporter plan -> vid_2001 (vip) stays locked
        s2, sub1 = dispatch(
            "POST",
            "/api/memberships/subscribe",
            json.dumps({"plan_id": "plan_c1_sup"}).encode("utf-8"),
            {"Content-Type": "application/json"},
        )
        self.assertEqual(s2, 200)
        self.assertEqual(sub1["tier_code"], "supporter")

        _, exc_feed_mid = dispatch("GET", "/api/feed?platform=exclusive")
        by_id_mid = {v["id"]: v for v in exc_feed_mid["videos"]}
        self.assertTrue(by_id_mid["vid_2001"]["locked"])

        # Upgrade to creator_1 VIP -> vid_2001 unlocks!
        s3, sub2 = dispatch(
            "POST",
            "/api/memberships/subscribe",
            json.dumps({"plan_id": "plan_c1_vip"}).encode("utf-8"),
            {"Content-Type": "application/json"},
        )
        self.assertEqual(s3, 200)
        self.assertEqual(sub2["tier_code"], "vip")

        _, exc_feed_vip = dispatch("GET", "/api/feed?platform=exclusive")
        by_id_vip = {v["id"]: v for v in exc_feed_vip["videos"]}
        self.assertFalse(by_id_vip["vid_2001"]["locked"])
        self.assertEqual(by_id_vip["vid_2001"]["creator"]["member_tier"], "vip")

        # Cancel membership -> re-locks vid_2001
        s4, can_res = dispatch(
            "POST",
            "/api/memberships/cancel",
            json.dumps({"creator_id": "creator_1"}).encode("utf-8"),
            {"Content-Type": "application/json"},
        )
        self.assertEqual(s4, 200)
        self.assertTrue(can_res["cancelled"])

        _, exc_feed_end = dispatch("GET", "/api/feed?platform=exclusive")
        by_id_end = {v["id"]: v for v in exc_feed_end["videos"]}
        self.assertTrue(by_id_end["vid_2001"]["locked"])

    def test_youtube_style_premium_badges_emojis_and_polls(self) -> None:
        # Toggle CoClip Premium ON -> reflected in /api/feed
        s1, p1 = dispatch("POST", "/api/premium/toggle", b"{}", {"Content-Type": "application/json"})
        self.assertEqual(s1, 200)
        self.assertTrue(p1["active"])

        _, feed_prem = dispatch("GET", "/api/feed")
        self.assertTrue(feed_prem["premium_active"])

        # Members-only poll (poll_1 belongs to creator_1) rejects non-member with 403
        s_forbid, _ = dispatch(
            "POST",
            "/api/polls/poll_1/vote",
            json.dumps({"option_idx": 0}).encode("utf-8"),
            {"Content-Type": "application/json"},
        )
        self.assertEqual(s_forbid, 403)

        # Subscribe to creator_1 -> unlocks poll_1, custom emojis, and loyalty badge in comments
        dispatch(
            "POST",
            "/api/memberships/subscribe",
            json.dumps({"plan_id": "plan_c1_sup"}).encode("utf-8"),
            {"Content-Type": "application/json"},
        )
        s_vote, v_res = dispatch(
            "POST",
            "/api/polls/poll_1/vote",
            json.dumps({"option_idx": 1}).encode("utf-8"),
            {"Content-Type": "application/json"},
        )
        self.assertEqual(s_vote, 200)
        self.assertTrue(v_res["voted"])

        s_cmt, cmt_res = dispatch(
            "POST",
            "/api/videos/vid_1001/comments",
            json.dumps({"text": "Member comment!"}).encode("utf-8"),
            {"Content-Type": "application/json"},
        )
        self.assertEqual(s_cmt, 201)
        self.assertEqual(cmt_res["comment"]["badge_label"], "💎 Fan Club")

        _, cmts_get = dispatch("GET", "/api/videos/vid_1001/comments")
        self.assertGreaterEqual(len(cmts_get["unlocked_emojis"]), 4)

    def test_facebook_instagram_tiktok_page_autosync(self) -> None:
        ig_mock = (
            "ig_studio",
            [
                {
                    "external_id": "ig_media_101",
                    "title": "IG Studio Reel",
                    "description": "Synced via Graph API",
                    "published_ts": 1700001000,
                    "embed_link": "https://www.instagram.com/reel/Cx101/embed",
                    "share_url": "https://www.instagram.com/reel/Cx101/",
                }
            ],
        )
        fb_mock = (
            "fb_page_1",
            [
                {
                    "external_id": "fb_vid_202",
                    "title": "FB Page Live Video",
                    "description": "Synced via FB Graph API",
                    "published_ts": 1700002000,
                    "embed_link": "https://www.facebook.com/plugins/video.php?href=https%3A%2F%2Fwww.facebook.com%2Ffb_page_1%2Fvideos%2F202",
                    "share_url": "https://www.facebook.com/fb_page_1/videos/202",
                }
            ],
        )
        tt_mock = [
            {
                "external_id": "tt_vid_303",
                "title": "TikTok Synced Clip",
                "description": "Synced via TikTok Display API",
                "published_ts": 1700003000,
                "embed_link": "https://www.tiktok.com/embed/v2/tt_vid_303",
                "share_url": "https://www.tiktok.com/@creator/video/tt_vid_303",
            }
        ]

        with (
            patch.object(app, "fetch_instagram_graph_videos", return_value=ig_mock),
            patch.object(app, "fetch_facebook_graph_videos", return_value=fb_mock),
            patch.object(app, "fetch_tiktok_display_videos", return_value=tt_mock),
        ):
            s_ig, r_ig = dispatch(
                "POST",
                "/api/channels",
                json.dumps({"platform": "instagram", "channel_ref": "1784140000", "access_token": "secret_ig_tok"}).encode(),
                {"Content-Type": "application/json"},
            )
            self.assertEqual(s_ig, 201)
            self.assertEqual(r_ig["imported_count"], 1)
            self.assertTrue(r_ig["channel"]["has_token"])
            self.assertNotIn("access_token", r_ig["channel"])

            s_fb, r_fb = dispatch(
                "POST",
                "/api/channels",
                json.dumps({"platform": "facebook", "channel_ref": "fb_page_1", "access_token": "secret_fb_tok"}).encode(),
                {"Content-Type": "application/json"},
            )
            self.assertEqual(s_fb, 201)
            self.assertEqual(r_fb["imported_count"], 1)

            s_tt, r_tt = dispatch(
                "POST",
                "/api/channels",
                json.dumps({"platform": "tiktok", "channel_ref": "@tt_creator", "access_token": "secret_tt_tok"}).encode(),
                {"Content-Type": "application/json"},
            )
            self.assertEqual(s_tt, 201)
            self.assertEqual(r_tt["imported_count"], 1)

            # Toggle auto_sync off on TikTok channel
            s_tog, r_tog = dispatch("POST", f"/api/channels/{r_tt['channel']['id']}/toggle", b"{}")
            self.assertEqual(s_tog, 200)
            self.assertFalse(r_tog["channel"]["auto_sync"])

            # Demo preview mode without token still saves page and imports 1 preview clip
            s_demo, r_demo = dispatch(
                "POST",
                "/api/channels",
                json.dumps({"platform": "facebook", "channel_ref": "demo_fb_page"}).encode(),
                {"Content-Type": "application/json"},
            )
            self.assertEqual(s_demo, 201)
            self.assertEqual(r_demo["imported_count"], 1)
            self.assertFalse(r_demo["channel"]["has_token"])

    def test_pwa_mobile_assets_and_device_info(self) -> None:
        s_dev, dev = dispatch("GET", "/api/device-info")
        self.assertEqual(s_dev, 200)
        self.assertTrue(dev["pwa_ready"])
        self.assertIn("mobile_lan_url", dev)

        s_man, man_raw = dispatch("GET", "/manifest.json")
        self.assertEqual(s_man, 200)
        manifest = json.loads(man_raw) if isinstance(man_raw, str) else man_raw
        self.assertEqual(manifest["short_name"], "CoClip")

        s_sw, sw_js = dispatch("GET", "/sw.js")
        self.assertEqual(s_sw, 200)
        self.assertIn("coclip-shell-v1", sw_js)

    def test_scroll_signal_and_for_you_ranking_algorithm(self) -> None:
        _, f0 = dispatch("GET", "/api/feed?tab=for_you")
        before = {v["id"]: v["algo_score"] for v in f0["videos"]}

        # Quick scroll-past skip on vid_1002 lowers its score
        s_skip, res_skip = dispatch(
            "POST",
            "/api/feed/signal",
            json.dumps({"video_id": "vid_1002", "watch_sec": 0.7, "event": "skip"}).encode("utf-8"),
            {"Content-Type": "application/json"},
        )
        self.assertEqual(s_skip, 200)
        self.assertTrue(res_skip["skipped"])

        # Deep watch completion on vid_1003 boosts its score
        s_comp, res_comp = dispatch(
            "POST",
            "/api/feed/signal",
            json.dumps({"video_id": "vid_1003", "watch_sec": 11.5, "event": "complete"}).encode("utf-8"),
            {"Content-Type": "application/json"},
        )
        self.assertEqual(s_comp, 200)
        self.assertFalse(res_comp["skipped"])

        _, f1 = dispatch("GET", "/api/feed?tab=for_you")
        after = {v["id"]: v["algo_score"] for v in f1["videos"]}
        self.assertLess(after["vid_1002"], before["vid_1002"])
        self.assertGreater(after["vid_1003"], after["vid_1002"])


if __name__ == "__main__":
    unittest.main()

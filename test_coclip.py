"""In-process tests for CoClip Collaborative Video Hub HTTP handlers and SQLite layer."""

import hashlib
import io
import json
import os
import struct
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


def dispatch_raw(
    method: str, path: str, body: bytes = b"", headers: dict[str, str] | None = None
) -> tuple[int, dict | str, list[str]]:
    """Invoke TikTokRequestHandler directly and return (status, parsed_body, headers_lines)."""
    hdrs = dict(headers or {})
    if "Host" not in hdrs:
        hdrs["Host"] = "localhost"
    if body and "Content-Length" not in hdrs:
        hdrs["Content-Length"] = str(len(body))
    header_lines = "".join(f"{k}: {v}\r\n" for k, v in hdrs.items())
    raw_req = f"{method} {path} HTTP/1.1\r\n{header_lines}\r\n".encode("utf-8") + body

    sock = FakeSocket(raw_req)
    app.TikTokRequestHandler(sock, ("127.0.0.1", 0), None)
    raw_resp = sock._wfile.getvalue()
    head, resp_body = raw_resp.split(b"\r\n\r\n", 1)
    head_lines = head.decode("utf-8").splitlines()
    status_code = int(head_lines[0].split()[1])
    content_type = ""
    for line in head_lines[1:]:
        if line.lower().startswith("content-type:"):
            content_type = line.split(":", 1)[1].strip()
    parsed = json.loads(resp_body.decode("utf-8")) if "application/json" in content_type else resp_body.decode("utf-8")
    return status_code, parsed, head_lines[1:]


def extract_session_cookie(head_lines: list[str]) -> str:
    for line in head_lines:
        if line.lower().startswith("set-cookie:"):
            cookie_val = line.split(":", 1)[1].strip().split(";", 1)[0]
            if cookie_val.startswith(f"{app.SESSION_COOKIE_NAME}="):
                return cookie_val
    return ""


def dispatch(method: str, path: str, body: bytes = b"", headers: dict[str, str] | None = None) -> tuple[int, dict | str]:
    status_code, parsed, _ = dispatch_raw(method, path, body, headers)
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
        self.session_cookie = self.login_account("you_demo", "demo1234")

    def login_account(self, identifier: str, password: str) -> str:
        status, _, hdrs = dispatch_raw(
            "POST",
            "/api/auth/login",
            json.dumps({"identifier": identifier, "password": password}).encode("utf-8"),
            {"Content-Type": "application/json"},
        )
        self.assertEqual(status, 200)
        cookie = extract_session_cookie(hdrs)
        self.assertTrue(cookie)
        return cookie

    def client_call(
        self,
        method: str,
        path: str,
        body: bytes = b"",
        headers: dict[str, str] | None = None,
        cookie: str | None = None,
    ) -> tuple[int, dict | str]:
        hdrs = dict(headers or {})
        use_cookie = self.session_cookie if cookie is None else cookie
        if use_cookie and "Cookie" not in hdrs:
            hdrs["Cookie"] = use_cookie
        return dispatch(method, path, body, hdrs)

    def tearDown(self) -> None:
        self.db_patch.stop()
        self.up_patch.stop()
        self.tmp_dir.cleanup()

    def test_static_and_feed_seeded(self) -> None:
        status, html = self.client_call("GET", "/")
        self.assertEqual(status, 200)
        self.assertIn("CoClip", html)

        status, feed = self.client_call("GET", "/api/feed")
        self.assertEqual(status, 200)
        self.assertGreaterEqual(len(feed["videos"]), 3)
        self.assertGreaterEqual(len(feed["creators"]), 3)

    def test_like_comment_follow_and_webhook_idempotency(self) -> None:
        status, like_res = self.client_call("POST", "/api/videos/vid_1001/like", b"{}")
        self.assertEqual(status, 200)
        self.assertTrue(like_res["is_liked"])

        status, cmt_res = self.client_call(
            "POST",
            "/api/videos/vid_1001/comments",
            json.dumps({"text": "Great model!"}).encode("utf-8"),
            {"Content-Type": "application/json"},
        )
        self.assertEqual(status, 201)
        self.assertEqual(cmt_res["comment"]["text"], "Great model!")

        status, fol_res = self.client_call("POST", "/api/creators/creator_2/follow", b"{}")
        self.assertEqual(status, 200)
        self.assertTrue(fol_res["is_following"])

        wh_payload = json.dumps({"event_id": "evt_unique_99", "creator_id": "creator_2", "title": "Synced Clip"}).encode()
        s1, wh1 = self.client_call("POST", "/api/tiktok/webhook", wh_payload, {"Content-Type": "application/json"})
        self.assertEqual(s1, 200)
        self.assertEqual(wh1["status"], "processed")

        s2, wh2 = self.client_call("POST", "/api/tiktok/webhook", wh_payload, {"Content-Type": "application/json"})
        self.assertEqual(s2, 200)
        self.assertEqual(wh2["status"], "already_processed")

    def test_upload_and_create_video(self) -> None:
        s_up, up_res = self.client_call("POST", "/api/upload", b"FAKE_MP4_BYTES", {"X-Filename": "demo.mp4"})
        self.assertEqual(s_up, 201)
        self.assertTrue(up_res["video_url"].startswith("/uploads/"))

        s_vid, vid_res = self.client_call(
            "POST",
            "/api/videos",
            json.dumps({"title": "My Upload", "video_url": up_res["video_url"]}).encode("utf-8"),
            {"Content-Type": "application/json"},
        )
        self.assertEqual(s_vid, 201)
        self.assertEqual(vid_res["video"]["source_type"], "uploaded_video")

    def test_access_requirements_endpoint(self) -> None:
        status, data = self.client_call("GET", "/api/access-requirements")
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
        s1, yt_res = self.client_call("POST", "/api/videos", yt_payload, {"Content-Type": "application/json"})
        self.assertEqual(s1, 201)
        self.assertEqual(yt_res["video"]["platform"], "youtube")
        self.assertEqual(yt_res["video"]["embed_link"], "https://www.youtube.com/embed/abc123XYZ?rel=0")

        ig_payload = json.dumps({
            "title": "IG Reel",
            "source_url": "https://www.instagram.com/reel/Cx999Demo/",
        }).encode("utf-8")
        s2, ig_res = self.client_call("POST", "/api/videos", ig_payload, {"Content-Type": "application/json"})
        self.assertEqual(s2, 201)
        self.assertEqual(ig_res["video"]["platform"], "instagram")
        self.assertEqual(ig_res["video"]["embed_link"], "https://www.instagram.com/reel/Cx999Demo/embed")

        s3, yt_feed = self.client_call("GET", "/api/feed?platform=youtube")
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
            s1, ch_res = self.client_call(
                "POST",
                "/api/channels",
                json.dumps({"platform": "youtube", "channel_ref": "UC1234567890123456789012"}).encode("utf-8"),
                {"Content-Type": "application/json"},
            )
            self.assertEqual(s1, 201)
            self.assertEqual(ch_res["imported_count"], 1)

            # Second sync should not duplicate existing video
            s2, sync_res = self.client_call("POST", "/api/channels/sync", b"{}", {"Content-Type": "application/json"})
            self.assertEqual(s2, 200)
            self.assertEqual(sync_res["imported_count"], 0)

            s3, del_res = self.client_call("DELETE", f"/api/channels/{ch_res['channel']['id']}")
            self.assertEqual(s3, 200)
            self.assertTrue(del_res["deleted"])

    def test_membership_plans_and_exclusive_unlock_flow(self) -> None:
        s0, mem = self.client_call("GET", "/api/memberships")
        self.assertEqual(s0, 200)
        self.assertGreaterEqual(len(mem["plans"]), 4)
        self.assertEqual(len(mem["active_memberships"]), 0)

        # Exclusive videos start locked
        s1, exc_feed = self.client_call("GET", "/api/feed?platform=exclusive")
        self.assertEqual(s1, 200)
        by_id = {v["id"]: v for v in exc_feed["videos"]}
        self.assertTrue(by_id["vid_2001"]["locked"])
        self.assertTrue(by_id["vid_2002"]["locked"])

        # Subscribe to creator_1 supporter plan -> vid_2001 (vip) stays locked
        s2, sub1 = self.client_call(
            "POST",
            "/api/memberships/subscribe",
            json.dumps({"plan_id": "plan_c1_sup"}).encode("utf-8"),
            {"Content-Type": "application/json"},
        )
        self.assertEqual(s2, 200)
        self.assertEqual(sub1["tier_code"], "supporter")

        _, exc_feed_mid = self.client_call("GET", "/api/feed?platform=exclusive")
        by_id_mid = {v["id"]: v for v in exc_feed_mid["videos"]}
        self.assertTrue(by_id_mid["vid_2001"]["locked"])

        # Upgrade to creator_1 VIP -> vid_2001 unlocks!
        s3, sub2 = self.client_call(
            "POST",
            "/api/memberships/subscribe",
            json.dumps({"plan_id": "plan_c1_vip"}).encode("utf-8"),
            {"Content-Type": "application/json"},
        )
        self.assertEqual(s3, 200)
        self.assertEqual(sub2["tier_code"], "vip")

        _, exc_feed_vip = self.client_call("GET", "/api/feed?platform=exclusive")
        by_id_vip = {v["id"]: v for v in exc_feed_vip["videos"]}
        self.assertFalse(by_id_vip["vid_2001"]["locked"])
        self.assertEqual(by_id_vip["vid_2001"]["creator"]["member_tier"], "vip")

        # Cancel membership -> re-locks vid_2001
        s4, can_res = self.client_call(
            "POST",
            "/api/memberships/cancel",
            json.dumps({"creator_id": "creator_1"}).encode("utf-8"),
            {"Content-Type": "application/json"},
        )
        self.assertEqual(s4, 200)
        self.assertTrue(can_res["cancelled"])

        _, exc_feed_end = self.client_call("GET", "/api/feed?platform=exclusive")
        by_id_end = {v["id"]: v for v in exc_feed_end["videos"]}
        self.assertTrue(by_id_end["vid_2001"]["locked"])

    def test_youtube_style_premium_badges_emojis_and_polls(self) -> None:
        # Toggle CoClip Premium ON -> reflected in /api/feed
        s1, p1 = self.client_call("POST", "/api/premium/toggle", b"{}", {"Content-Type": "application/json"})
        self.assertEqual(s1, 200)
        self.assertTrue(p1["active"])

        _, feed_prem = self.client_call("GET", "/api/feed")
        self.assertTrue(feed_prem["premium_active"])

        # Members-only poll (poll_1 belongs to creator_1) rejects non-member with 403
        s_forbid, _ = self.client_call(
            "POST",
            "/api/polls/poll_1/vote",
            json.dumps({"option_idx": 0}).encode("utf-8"),
            {"Content-Type": "application/json"},
        )
        self.assertEqual(s_forbid, 403)

        # Subscribe to creator_1 -> unlocks poll_1, custom emojis, and loyalty badge in comments
        self.client_call(
            "POST",
            "/api/memberships/subscribe",
            json.dumps({"plan_id": "plan_c1_sup"}).encode("utf-8"),
            {"Content-Type": "application/json"},
        )
        s_vote, v_res = self.client_call(
            "POST",
            "/api/polls/poll_1/vote",
            json.dumps({"option_idx": 1}).encode("utf-8"),
            {"Content-Type": "application/json"},
        )
        self.assertEqual(s_vote, 200)
        self.assertTrue(v_res["voted"])

        s_cmt, cmt_res = self.client_call(
            "POST",
            "/api/videos/vid_1001/comments",
            json.dumps({"text": "Member comment!"}).encode("utf-8"),
            {"Content-Type": "application/json"},
        )
        self.assertEqual(s_cmt, 201)
        self.assertEqual(cmt_res["comment"]["badge_label"], "💎 Fan Club")

        _, cmts_get = self.client_call("GET", "/api/videos/vid_1001/comments")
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
            s_ig, r_ig = self.client_call(
                "POST",
                "/api/channels",
                json.dumps({"platform": "instagram", "channel_ref": "1784140000", "access_token": "secret_ig_tok"}).encode(),
                {"Content-Type": "application/json"},
            )
            self.assertEqual(s_ig, 201)
            self.assertEqual(r_ig["imported_count"], 1)
            self.assertTrue(r_ig["channel"]["has_token"])
            self.assertNotIn("access_token", r_ig["channel"])

            s_fb, r_fb = self.client_call(
                "POST",
                "/api/channels",
                json.dumps({"platform": "facebook", "channel_ref": "fb_page_1", "access_token": "secret_fb_tok"}).encode(),
                {"Content-Type": "application/json"},
            )
            self.assertEqual(s_fb, 201)
            self.assertEqual(r_fb["imported_count"], 1)

            s_tt, r_tt = self.client_call(
                "POST",
                "/api/channels",
                json.dumps({"platform": "tiktok", "channel_ref": "@tt_creator", "access_token": "secret_tt_tok"}).encode(),
                {"Content-Type": "application/json"},
            )
            self.assertEqual(s_tt, 201)
            self.assertEqual(r_tt["imported_count"], 1)

            # Toggle auto_sync off on TikTok channel
            s_tog, r_tog = self.client_call("POST", f"/api/channels/{r_tt['channel']['id']}/toggle", b"{}")
            self.assertEqual(s_tog, 200)
            self.assertFalse(r_tog["channel"]["auto_sync"])

            # Demo preview mode without token still saves page and imports 1 preview clip
            s_demo, r_demo = self.client_call(
                "POST",
                "/api/channels",
                json.dumps({"platform": "facebook", "channel_ref": "demo_fb_page"}).encode(),
                {"Content-Type": "application/json"},
            )
            self.assertEqual(s_demo, 201)
            self.assertEqual(r_demo["imported_count"], 1)
            self.assertFalse(r_demo["channel"]["has_token"])

    def test_pwa_mobile_assets_and_device_info(self) -> None:
        s_dev, dev = self.client_call("GET", "/api/device-info")
        self.assertEqual(s_dev, 200)
        self.assertTrue(dev["pwa_ready"])
        self.assertIn("mobile_lan_url", dev)

        s_man, man_raw = self.client_call("GET", "/manifest.json")
        self.assertEqual(s_man, 200)
        manifest = json.loads(man_raw) if isinstance(man_raw, str) else man_raw
        self.assertEqual(manifest["short_name"], "CoClip")

        s_sw, sw_js = self.client_call("GET", "/sw.js")
        self.assertEqual(s_sw, 200)
        self.assertIn("coclip-shell-v", sw_js)

    def test_scroll_signal_and_for_you_ranking_algorithm(self) -> None:
        _, f0 = self.client_call("GET", "/api/feed?tab=for_you")
        before = {v["id"]: v["algo_score"] for v in f0["videos"]}

        # Quick scroll-past skip on vid_1002 lowers its score
        s_skip, res_skip = self.client_call(
            "POST",
            "/api/feed/signal",
            json.dumps({"video_id": "vid_1002", "watch_sec": 0.7, "event": "skip"}).encode("utf-8"),
            {"Content-Type": "application/json"},
        )
        self.assertEqual(s_skip, 200)
        self.assertTrue(res_skip["skipped"])

        # Deep watch completion on vid_1003 boosts its score
        s_comp, res_comp = self.client_call(
            "POST",
            "/api/feed/signal",
            json.dumps({"video_id": "vid_1003", "watch_sec": 11.5, "event": "complete"}).encode("utf-8"),
            {"Content-Type": "application/json"},
        )
        self.assertEqual(s_comp, 200)
        self.assertFalse(res_comp["skipped"])

        _, f1 = self.client_call("GET", "/api/feed?tab=for_you")
        after = {v["id"]: v["algo_score"] for v in f1["videos"]}
        self.assertLess(after["vid_1002"], before["vid_1002"])
        self.assertGreater(after["vid_1003"], after["vid_1002"])

    def test_user_profile_get_validate_and_update(self) -> None:
        s0, prof0 = self.client_call("GET", "/api/profile")
        self.assertEqual(s0, 200)
        self.assertEqual(prof0["profile"]["username"], "you_demo")

        # Invalid email fails with 400
        s_bad, _ = self.client_call(
            "POST",
            "/api/profile",
            json.dumps({"display_name": "Alex", "username": "alex.ok", "email": "not-an-email"}).encode("utf-8"),
            {"Content-Type": "application/json"},
        )
        self.assertEqual(s_bad, 400)

        # Duplicate username fails with 409
        s_dup, _ = self.client_call(
            "POST",
            "/api/profile",
            json.dumps({"display_name": "Alex", "username": "nova.creates", "email": "alex@example.com"}).encode("utf-8"),
            {"Content-Type": "application/json"},
        )
        self.assertEqual(s_dup, 409)

        # Valid update saves required & optional fields
        s_ok, prof1 = self.client_call(
            "POST",
            "/api/profile",
            json.dumps({
                "display_name": "Alex Morgan",
                "username": "alex.morgan",
                "email": "alex@coclip.app",
                "phone": "+1 555 010 9988",
                "creator_category": "Tech & Dev",
                "location": "Mumbai, India",
                "website": "https://coclip.app",
                "bio": "Building collaborative reels.",
                "avatar_color": "#fe2c55",
            }).encode("utf-8"),
            {"Content-Type": "application/json"},
        )
        self.assertEqual(s_ok, 200)
        self.assertEqual(prof1["profile"]["display_name"], "Alex Morgan")
        self.assertEqual(prof1["profile"]["username"], "alex.morgan")
        self.assertEqual(prof1["profile"]["email"], "alex@coclip.app")
        self.assertEqual(prof1["profile"]["avatar_color"], "#fe2c55")

        # New comments reflect updated @username
        s_cmt, cmt = self.client_call(
            "POST",
            "/api/videos/vid_1001/comments",
            json.dumps({"text": "Updated handle check"}).encode("utf-8"),
            {"Content-Type": "application/json"},
        )
        self.assertEqual(s_cmt, 201)
        self.assertEqual(cmt["comment"]["author_name"], "@alex.morgan")

    def test_unauthenticated_mutations_require_login(self) -> None:
        s_me, me = dispatch("GET", "/api/auth/me")
        self.assertEqual(s_me, 200)
        self.assertFalse(me["authenticated"])

        for method, path, body in [
            ("GET", "/api/profile", b""),
            ("POST", "/api/videos/vid_1001/like", b"{}"),
            ("POST", "/api/videos/vid_1001/comments", json.dumps({"text": "Hi"}).encode()),
            ("POST", "/api/memberships/subscribe", json.dumps({"plan_id": "plan_c1_sup"}).encode()),
            ("POST", "/api/upload", b"123"),
        ]:
            status, payload = dispatch(method, path, body, {"Content-Type": "application/json"})
            self.assertEqual(status, 401, f"{method} {path} should require login")
            self.assertTrue(payload["auth_required"])

    def test_register_login_logout_and_multiuser_isolation(self) -> None:
        s_a, res_a, hdrs_a = dispatch_raw(
            "POST",
            "/api/auth/register",
            json.dumps({
                "display_name": "Alice Dev",
                "username": "alice.dev",
                "email": "alice@example.com",
                "password": "password123",
            }).encode("utf-8"),
            {"Content-Type": "application/json"},
        )
        self.assertEqual(s_a, 201)
        cookie_a = extract_session_cookie(hdrs_a)
        self.assertTrue(cookie_a)
        self.assertEqual(res_a["user"]["username"], "alice.dev")

        # Alice toggles Premium ON and likes vid_1001
        self.client_call("POST", "/api/premium/toggle", b"{}", {"Content-Type": "application/json"}, cookie=cookie_a)
        self.client_call("POST", "/api/videos/vid_1001/like", b"{}", {"Content-Type": "application/json"}, cookie=cookie_a)

        # Register Bob -> Bob has separate profile, Premium OFF, and vid_1001 not liked
        s_b, res_b, hdrs_b = dispatch_raw(
            "POST",
            "/api/auth/register",
            json.dumps({
                "display_name": "Bob Clip",
                "username": "bob.clip",
                "email": "bob@example.com",
                "password": "password456",
            }).encode("utf-8"),
            {"Content-Type": "application/json"},
        )
        self.assertEqual(s_b, 201)
        cookie_b = extract_session_cookie(hdrs_b)
        self.assertEqual(res_b["user"]["username"], "bob.clip")

        _, feed_b = self.client_call("GET", "/api/feed", cookie=cookie_b)
        self.assertFalse(feed_b["premium_active"])
        v1_b = next(v for v in feed_b["videos"] if v["id"] == "vid_1001")
        self.assertFalse(v1_b["is_liked"])

        # Logout Bob invalidates his session
        s_out, out_res = self.client_call("POST", "/api/auth/logout", b"{}", cookie=cookie_b)
        self.assertEqual(s_out, 200)
        self.assertFalse(out_res["authenticated"])
        s_prof_out, _ = self.client_call("GET", "/api/profile", cookie=cookie_b)
        self.assertEqual(s_prof_out, 401)

        # Alice logs back in by email and retains Premium state
        cookie_a2 = self.login_account("alice@example.com", "password123")
        _, feed_a2 = self.client_call("GET", "/api/feed", cookie=cookie_a2)
        self.assertTrue(feed_a2["premium_active"])

    def test_profile_youtube_sync_and_sound_extraction(self) -> None:
        self.assertEqual(
            app.extract_youtube_sound_title("Check out this remix\nMusic: Neon Nights - Synthwave", "DemoYT"),
            "Neon Nights - Synthwave",
        )
        self.assertEqual(
            app.extract_youtube_sound_title("♪ Sunset Lo-Fi Beat", "DemoYT"),
            "Sunset Lo-Fi Beat",
        )
        self.assertEqual(
            app.extract_youtube_sound_title("Just a vlog description", "StudioChannel"),
            "Original Sound · StudioChannel",
        )

        mock_entries = (
            "Demo Studio YT",
            [
                {
                    "external_id": "ytProfVid1",
                    "title": "My YouTube Short",
                    "description": "Behind the scenes\nMusic: Skyline Drift - CoClip Audio",
                    "music_title": "Skyline Drift - CoClip Audio",
                    "published_ts": 1700005000,
                    "embed_link": "https://www.youtube.com/embed/ytProfVid1?rel=0",
                    "share_url": "https://www.youtube.com/watch?v=ytProfVid1",
                }
            ],
        )
        with (
            patch.object(app, "resolve_youtube_channel_id", return_value="UC99988877766655544433322"),
            patch.object(app, "fetch_youtube_rss_entries", return_value=mock_entries),
        ):
            status, res = self.client_call(
                "POST",
                "/api/profile/sync-youtube",
                json.dumps({"youtube_channel_ref": "@demostudio"}).encode("utf-8"),
                {"Content-Type": "application/json"},
            )
            self.assertEqual(status, 200)
            self.assertEqual(res["synced_count"], 1)
            self.assertEqual(res["youtube_channel_id"], "UC99988877766655544433322")

        _, prof = self.client_call("GET", "/api/profile")
        self.assertEqual(prof["profile"]["youtube_channel_ref"], "@demostudio")
        self.assertEqual(prof["profile"]["youtube_channel_id"], "UC99988877766655544433322")
        self.assertEqual(prof["profile"]["video_count"], 1)
        self.assertEqual(prof["videos"][0]["music_title"], "Skyline Drift - CoClip Audio")

    def test_security_hardening_and_rate_limit(self) -> None:
        # Weak passwords rejected on signup
        for bad_pw in ("short", "alllettersonly", "123456789"):
            s_bad, res_bad = dispatch(
                "POST",
                "/api/auth/register",
                json.dumps({
                    "display_name": "Weak Pw",
                    "username": "weakuser",
                    "email": "weak@example.com",
                    "password": bad_pw,
                }).encode("utf-8"),
                {"Content-Type": "application/json"},
            )
            self.assertEqual(s_bad, 400)
            self.assertIn("Password must", res_bad["error"])

        # First-time non-existent account gives clear guidance
        s_nf, res_nf = dispatch(
            "POST",
            "/api/auth/login",
            json.dumps({"identifier": "brandnew.user@example.com", "password": "Password1"}).encode("utf-8"),
            {"Content-Type": "application/json"},
        )
        self.assertEqual(s_nf, 401)
        self.assertEqual(res_nf.get("reason"), "account_not_found")

        # 5 failed attempts trigger 429 rate limit
        for _ in range(4):
            dispatch(
                "POST",
                "/api/auth/login",
                json.dumps({"identifier": "you_demo", "password": "wrongpw1"}).encode("utf-8"),
                {"Content-Type": "application/json"},
            )
        s_5, _ = dispatch(
            "POST",
            "/api/auth/login",
            json.dumps({"identifier": "you_demo", "password": "wrongpw1"}).encode("utf-8"),
            {"Content-Type": "application/json"},
        )
        self.assertEqual(s_5, 401)
        s_6, res_6 = dispatch(
            "POST",
            "/api/auth/login",
            json.dumps({"identifier": "you_demo", "password": "demo1234"}).encode("utf-8"),
            {"Content-Type": "application/json"},
        )
        self.assertEqual(s_6, 429)
        self.assertIn("Too many failed attempts", res_6["error"])

        # Raw session token is hashed (never stored plaintext in SQLite)
        raw_tok = self.session_cookie.split("=", 1)[1]
        with app.get_connection() as conn:
            self.assertIsNone(conn.execute("SELECT 1 FROM sessions WHERE token = ?", (raw_tok,)).fetchone())
            self.assertIsNotNone(
                conn.execute("SELECT 1 FROM sessions WHERE token = ?", (app.hash_session_token(raw_tok),)).fetchone()
            )

        # Password change revokes old session token and issues a rotated one
        s_chg, _, chg_hdrs = dispatch_raw(
            "POST",
            "/api/auth/change-password",
            json.dumps({"current_password": "demo1234", "new_password": "NewSecure99"}).encode("utf-8"),
            {"Content-Type": "application/json", "Cookie": self.session_cookie},
        )
        self.assertEqual(s_chg, 200)
        new_cookie = extract_session_cookie(chg_hdrs)
        self.assertNotEqual(new_cookie, self.session_cookie)
        s_old_me, old_me = self.client_call("GET", "/api/auth/me", cookie=self.session_cookie)
        self.assertEqual(s_old_me, 200)
        self.assertFalse(old_me["authenticated"])
        s_new_me, new_me = self.client_call("GET", "/api/auth/me", cookie=new_cookie)
        self.assertEqual(s_new_me, 200)
        self.assertTrue(new_me["authenticated"])

    def test_webauthn_faceid_fingerprint_ceremony(self) -> None:
        # Helper CBOR encoder & deterministic P-256 ECDSA signer for WebAuthn verification
        def cbor_bytes(b: bytes) -> bytes:
            n = len(b)
            hdr = bytes([0x40 | n]) if n < 24 else bytes([0x58, n])
            return hdr + b

        def cbor_text(s: str) -> bytes:
            b = s.encode("utf-8")
            hdr = bytes([0x60 | len(b)]) if len(b) < 24 else bytes([0x78, len(b)])
            return hdr + b

        def cbor_int(v: int) -> bytes:
            if v >= 0:
                return bytes([v]) if v < 24 else bytes([0x18, v])
            val = -1 - v
            return bytes([0x20 | val]) if val < 24 else bytes([0x38, val])

        def encode_der_int(val: int) -> bytes:
            b = val.to_bytes((val.bit_length() + 7) // 8, "big")
            if b[0] & 0x80:
                b = b"\x00" + b
            return bytes([0x02, len(b)]) + b

        def sign_p256(priv_d: int, msg: bytes) -> bytes:
            z = int.from_bytes(hashlib.sha256(msg).digest(), "big")
            k = 0x123456789ABCDEF123456789ABCDEF123456789ABCDEF123456789ABCDEF01
            r_pt = app._p256_scalar_mul(k, (app._P256_GX, app._P256_GY))
            r = r_pt[0] % app._P256_N
            s = (pow(k, -1, app._P256_N) * (z + r * priv_d)) % app._P256_N
            rb = encode_der_int(r)
            sb = encode_der_int(s)
            return bytes([0x30, len(rb) + len(sb)]) + rb + sb

        priv_d = 0x55AA55AA55AA55AA55AA55AA55AA55AA55AA55AA55AA55AA55AA55AA55AA55AA
        pub_x_int, pub_y_int = app._p256_scalar_mul(priv_d, (app._P256_GX, app._P256_GY))
        pub_x = pub_x_int.to_bytes(32, "big")
        pub_y = pub_y_int.to_bytes(32, "big")

        # 1) Registration options (Host=127.0.0.1:8765)
        s_ro, ro = self.client_call(
            "POST",
            "/api/auth/passkey/register/options",
            b"{}",
            {"Content-Type": "application/json", "Host": "127.0.0.1:8765"},
        )
        self.assertEqual(s_ro, 200)
        self.assertEqual(ro["rp"]["id"], "127.0.0.1")

        cred_id = b"sensor_cred_id_01"
        cose_cbor = (
            b"\xa5"
            + cbor_int(1) + cbor_int(2)
            + cbor_int(3) + cbor_int(-7)
            + cbor_int(-1) + cbor_int(1)
            + cbor_int(-2) + cbor_bytes(pub_x)
            + cbor_int(-3) + cbor_bytes(pub_y)
        )
        rp_hash = hashlib.sha256(b"127.0.0.1").digest()
        auth_data_reg = (
            rp_hash
            + bytes([0x45])  # UP + UV + AT flags set
            + struct.pack(">I", 1)
            + (b"\x00" * 16)
            + struct.pack(">H", len(cred_id))
            + cred_id
            + cose_cbor
        )
        att_obj = b"\xa2" + cbor_text("fmt") + cbor_text("none") + cbor_text("authData") + cbor_bytes(auth_data_reg)
        reg_client_data = json.dumps({
            "type": "webauthn.create",
            "challenge": ro["challenge"],
            "origin": "http://127.0.0.1:8765",
        }).encode("utf-8")

        s_rv, rv = self.client_call(
            "POST",
            "/api/auth/passkey/register/verify",
            json.dumps({
                "device_label": "Pixel Fingerprint Sensor",
                "response": {
                    "clientDataJSON": app.b64url_encode(reg_client_data),
                    "attestationObject": app.b64url_encode(att_obj),
                    "transports": ["internal"],
                },
            }).encode("utf-8"),
            {"Content-Type": "application/json", "Host": "127.0.0.1:8765"},
        )
        self.assertEqual(s_rv, 201)
        self.assertTrue(rv["registered"])

        # 2) Logout and verify Face ID / Fingerprint login ceremony
        self.client_call("POST", "/api/auth/logout", b"{}")

        s_lo, lo = dispatch(
            "POST",
            "/api/auth/passkey/login/options",
            json.dumps({"identifier": "you_demo"}).encode("utf-8"),
            {"Content-Type": "application/json", "Host": "127.0.0.1:8765"},
        )
        self.assertEqual(s_lo, 200)
        self.assertEqual(len(lo["allowCredentials"]), 1)

        login_client_data = json.dumps({
            "type": "webauthn.get",
            "challenge": lo["challenge"],
            "origin": "http://127.0.0.1:8765",
        }).encode("utf-8")
        auth_data_get = rp_hash + bytes([0x05]) + struct.pack(">I", 2)  # UP + UV + signCount=2
        sig = sign_p256(priv_d, auth_data_get + hashlib.sha256(login_client_data).digest())

        s_lv, lv, lv_hdrs = dispatch_raw(
            "POST",
            "/api/auth/passkey/login/verify",
            json.dumps({
                "id": app.b64url_encode(cred_id),
                "response": {
                    "clientDataJSON": app.b64url_encode(login_client_data),
                    "authenticatorData": app.b64url_encode(auth_data_get),
                    "signature": app.b64url_encode(sig),
                },
            }).encode("utf-8"),
            {"Content-Type": "application/json", "Host": "127.0.0.1:8765"},
        )
        self.assertEqual(s_lv, 200)
        self.assertTrue(lv["authenticated"])
        self.assertEqual(lv["user"]["username"], "you_demo")
        bio_cookie = extract_session_cookie(lv_hdrs)
        self.assertTrue(bio_cookie)

        # List & delete passkey from user's security settings
        s_list, pk_list = self.client_call("GET", "/api/auth/passkeys", cookie=bio_cookie)
        self.assertEqual(s_list, 200)
        self.assertEqual(pk_list["passkeys"][0]["device_label"], "Pixel Fingerprint Sensor")

        s_del, del_res = self.client_call(
            "DELETE", f"/api/auth/passkeys/{rv['credential_id']}", cookie=bio_cookie
        )
        self.assertEqual(s_del, 200)
        self.assertTrue(del_res["deleted"])

    def test_persistent_device_token_survives_session_and_ephemeral_db_reset(self) -> None:
        s_reg, reg_res, hdrs_reg = dispatch_raw(
            "POST",
            "/api/auth/register",
            json.dumps({
                "display_name": "Device Saved User",
                "username": "device.saved",
                "email": "device.saved@example.com",
                "password": "DeviceSave99",
            }).encode("utf-8"),
            {"Content-Type": "application/json"},
        )
        self.assertEqual(s_reg, 201)
        self.assertTrue(reg_res["authenticated"])
        dev_tok = reg_res.get("device_token", "")
        self.assertTrue(dev_tok)

        set_cookies = [line for line in hdrs_reg if line.lower().startswith("set-cookie:")]
        self.assertTrue(any("coclip_session=" in c and "Max-Age=7776000" in c for c in set_cookies))
        self.assertTrue(any("coclip_device=" in c and "Max-Age=7776000" in c for c in set_cookies))

        uid = reg_res["user"]["id"]
        # Simulate Vercel ephemeral DB reset / cold start wiping sessions & newly registered user row
        with app.get_connection() as conn:
            conn.execute("DELETE FROM sessions WHERE user_id = ?", (uid,))
            conn.execute("DELETE FROM users WHERE id = ?", (uid,))

        # Presenting X-CoClip-Device-Token (or coclip_device cookie) seamlessly restores the logged-in user
        s_me, me_res, me_hdrs = dispatch_raw(
            "GET",
            "/api/auth/me",
            b"",
            {"X-CoClip-Device-Token": dev_tok},
        )
        self.assertEqual(s_me, 200)
        self.assertTrue(me_res["authenticated"])
        self.assertEqual(me_res["user"]["username"], "device.saved")
        self.assertTrue(any(line.lower().startswith("set-cookie:") and "coclip_session=" in line for line in me_hdrs))

        # Explicit logout revokes the device token so it cannot auto-restore afterward
        s_out, out_res = dispatch(
            "POST",
            "/api/auth/logout",
            b"{}",
            {"X-CoClip-Device-Token": dev_tok},
        )
        self.assertEqual(s_out, 200)
        self.assertFalse(out_res["authenticated"])

        s_me2, me_res2 = dispatch("GET", "/api/auth/me", b"", {"X-CoClip-Device-Token": dev_tok})
        self.assertEqual(s_me2, 200)
        self.assertFalse(me_res2["authenticated"])

    def test_ai_feedback_and_updates_monitor_bot(self) -> None:
        s_fb, fb_res = self.client_call(
            "POST",
            "/api/ai-bot/feedback",
            json.dumps({
                "category": "bug",
                "message": "Video sound sync error when switching tabs rapidly",
            }).encode("utf-8"),
            {"Content-Type": "application/json"},
        )
        self.assertEqual(s_fb, 201)
        self.assertEqual(fb_res["feedback"]["ai_priority"], "High")
        self.assertEqual(fb_res["feedback"]["status"], "queued")
        self.assertIn("High", fb_res["bot_reply"])

        s_mon, mon_res = self.client_call("POST", "/api/ai-bot/monitor", b"{}")
        self.assertEqual(s_mon, 200)
        self.assertEqual(mon_res["processed_count"], 1)
        self.assertEqual(mon_res["stats"]["resolved"], 1)
        self.assertTrue(any(u["version"] == "v1.3" for u in mon_res["updates"]))


if __name__ == "__main__":
    unittest.main()

"""
CoClip — Collaborative Video Hub - Backend Server & SQLite Data Layer.

Models core TikTok entities (users, videos, likes, comments, follows, webhook events)
and simulates TikTok Login Kit + Display API v2 + Webhooks integration locally.
"""

from __future__ import annotations

import base64
import hashlib
import hmac
import json
import math
import mimetypes
import os
import re
import secrets
import socket
import sqlite3
import struct
import threading
import time
import urllib.parse
import urllib.request
import uuid
import xml.etree.ElementTree as ET
from contextlib import contextmanager
from datetime import datetime
from email.utils import formatdate
from http import HTTPStatus
from http.cookies import SimpleCookie
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any, Iterator

BASE_DIR = Path(__file__).resolve().parent
_default_data_dir = Path("/tmp/coclip-data") if (os.environ.get("VERCEL") or os.environ.get("VERCEL_ENV")) else BASE_DIR
DATA_DIR = Path(os.environ.get("COCLIP_DATA_DIR") or _default_data_dir)
STATIC_DIR = BASE_DIR / "static"
UPLOADS_DIR = DATA_DIR / "uploads"
DB_PATH = DATA_DIR / "coclip.db"

DEMO_USER_ID = "user_viewer_1"
SESSION_COOKIE_NAME = "coclip_session"
DEVICE_COOKIE_NAME = "coclip_device"
SESSION_TTL_SEC = 90 * 86400
DEVICE_TTL_SEC = 90 * 86400
AUTH_CHALLENGE_TTL_SEC = 300
MAX_LOGIN_FAILURES = 5
LOGIN_WINDOW_SEC = 300
LOGIN_LOCK_SEC = 120

# NIST P-256 curve constants (FIPS 186-4 / secp256r1) for dependency-free WebAuthn ES256 verification
_P256_P = 0xFFFFFFFF00000001000000000000000000000000FFFFFFFFFFFFFFFFFFFFFFFF
_P256_A = _P256_P - 3
_P256_B = 0x5AC635D8AA3A93E7B3EBBD55769886BC651D06B0CC53B0F63BCE3C3E27D2604B
_P256_GX = 0x6B17D1F2E12C4247F8BCE6E563A440F277037D812DEB33A0F4A13945D898C296
_P256_GY = 0x4FE342E2FE1A7F9B8EE7EB4A7C0F9E162BCE33576B315ECECBB6406837BF51F5
_P256_N = 0xFFFFFFFF00000000FFFFFFFFFFFFFFFFBCE6FAADA7179E84F3B9CAC2FC632551


def b64url_encode(data: bytes) -> str:
    return base64.urlsafe_b64encode(data).rstrip(b"=").decode("ascii")


def b64url_decode(val: str) -> bytes:
    pad = "=" * (-len(val) % 4)
    return base64.urlsafe_b64decode((val + pad).encode("ascii"))


def hash_session_token(token: str) -> str:
    """Hash session tokens with SHA-256 so raw bearer tokens are never stored in SQLite."""
    return hashlib.sha256(token.encode("utf-8")).hexdigest()


def _get_device_signing_key() -> bytes:
    secret = (os.environ.get("COCLIP_SECRET") or "coclip-persistent-device-key-2026-v1").encode("utf-8")
    return hashlib.sha256(secret).digest()


def _password_fingerprint(pw_hash: str) -> str:
    return hashlib.sha256((pw_hash or "").encode("utf-8")).hexdigest()[:16] if pw_hash else ""


def sign_device_token(u: sqlite3.Row) -> str:
    """Create a 90-day HMAC-SHA256 device token so registered users stay signed in on their device."""
    now = int(time.time())
    keys = set(u.keys())
    payload = {
        "jti": secrets.token_urlsafe(12),
        "id": u["id"],
        "open_id": u["open_id"],
        "username": u["username"],
        "display_name": u["display_name"],
        "email": u["email"] if "email" in keys else "",
        "avatar_color": u["avatar_color"],
        "bio": u["bio"] if "bio" in keys else "",
        "creator_category": u["creator_category"] if "creator_category" in keys else "Video Creator",
        "pw_fp": _password_fingerprint(u["password_hash"] if "password_hash" in keys else ""),
        "exp": now + DEVICE_TTL_SEC,
    }
    raw = json.dumps(payload, separators=(",", ":"), sort_keys=True).encode("utf-8")
    body = b64url_encode(raw)
    sig = hmac.new(_get_device_signing_key(), body.encode("ascii"), hashlib.sha256).digest()
    return f"{body}.{b64url_encode(sig)}"


def verify_device_token(token: str) -> dict[str, Any] | None:
    """Verify HMAC signature and expiry of a persistent device token."""
    if not token or "." not in token:
        return None
    try:
        body, sig_b64 = token.split(".", 1)
        expected_sig = hmac.new(_get_device_signing_key(), body.encode("ascii"), hashlib.sha256).digest()
        if not hmac.compare_digest(b64url_decode(sig_b64), expected_sig):
            return None
        payload = json.loads(b64url_decode(body).decode("utf-8"))
        if not isinstance(payload, dict) or not payload.get("id") or not payload.get("username"):
            return None
        if int(payload.get("exp", 0)) <= int(time.time()):
            return None
        return payload
    except Exception:
        return None


def validate_strong_password(password: str) -> str | None:
    """Validate password complexity requirements; return error message or None if valid."""
    if len(password) < 8:
        return "Password must be at least 8 characters with letters and numbers"
    if not re.search(r"[A-Za-z]", password) or not re.search(r"[0-9]", password):
        return "Password must include at least one letter and one number"
    return None


def _cbor_decode_item(buf: bytes, pos: int) -> tuple[Any, int]:
    """Minimal RFC 8949 CBOR decoder for WebAuthn attestationObject and COSE keys."""
    if pos >= len(buf):
        raise ValueError("Unexpected end of CBOR payload")
    initial = buf[pos]
    pos += 1
    major = initial >> 5
    addl = initial & 0x1F

    def read_uint(info: int, cur: int) -> tuple[int, int]:
        if info < 24:
            return info, cur
        if info == 24:
            return buf[cur], cur + 1
        if info == 25:
            return struct.unpack(">H", buf[cur : cur + 2])[0], cur + 2
        if info == 26:
            return struct.unpack(">I", buf[cur : cur + 4])[0], cur + 4
        if info == 27:
            return struct.unpack(">Q", buf[cur : cur + 8])[0], cur + 8
        raise ValueError(f"Unsupported CBOR additional info: {info}")

    if major in (0, 1):
        val, pos = read_uint(addl, pos)
        return (val if major == 0 else -1 - val), pos
    if major in (2, 3):
        length, pos = read_uint(addl, pos)
        raw = buf[pos : pos + length]
        if len(raw) != length:
            raise ValueError("Truncated CBOR string")
        return (raw if major == 2 else raw.decode("utf-8")), pos + length
    if major == 4:
        count, pos = read_uint(addl, pos)
        arr = []
        for _ in range(count):
            item, pos = _cbor_decode_item(buf, pos)
            arr.append(item)
        return arr, pos
    if major == 5:
        count, pos = read_uint(addl, pos)
        mapping: dict[Any, Any] = {}
        for _ in range(count):
            k, pos = _cbor_decode_item(buf, pos)
            v, pos = _cbor_decode_item(buf, pos)
            mapping[k] = v
        return mapping, pos
    if major == 6:
        _, pos = read_uint(addl, pos)
        return _cbor_decode_item(buf, pos)
    if major == 7:
        if addl == 20:
            return False, pos
        if addl == 21:
            return True, pos
        if addl in (22, 23):
            return None, pos
        _, pos = read_uint(addl, pos)
        return None, pos
    raise ValueError(f"Unsupported CBOR major type: {major}")


def cbor_decode(data: bytes) -> Any:
    val, _ = _cbor_decode_item(data, 0)
    return val


def _p256_point_add(
    p1: tuple[int, int] | None, p2: tuple[int, int] | None
) -> tuple[int, int] | None:
    if p1 is None:
        return p2
    if p2 is None:
        return p1
    x1, y1 = p1
    x2, y2 = p2
    if x1 == x2:
        if (y1 + y2) % _P256_P == 0:
            return None
        lam = ((3 * x1 * x1 + _P256_A) * pow(2 * y1, -1, _P256_P)) % _P256_P
    else:
        lam = ((y2 - y1) * pow((x2 - x1) % _P256_P, -1, _P256_P)) % _P256_P
    x3 = (lam * lam - x1 - x2) % _P256_P
    y3 = (lam * (x1 - x3) - y1) % _P256_P
    return (x3, y3)


def _p256_scalar_mul(k: int, pt: tuple[int, int]) -> tuple[int, int] | None:
    res: tuple[int, int] | None = None
    addend: tuple[int, int] | None = pt
    k %= _P256_N
    while k:
        if k & 1:
            res = _p256_point_add(res, addend)
        addend = _p256_point_add(addend, addend)
        k >>= 1
    return res


def _p256_is_on_curve(x: int, y: int) -> bool:
    if not (0 <= x < _P256_P and 0 <= y < _P256_P):
        return False
    return (y * y - (x * x * x + _P256_A * x + _P256_B)) % _P256_P == 0


def _decode_der_ecdsa_sig(der: bytes) -> tuple[int, int]:
    """Decode an ASN.1 DER ECDSA signature into integer (r, s)."""
    if len(der) < 8 or der[0] != 0x30:
        raise ValueError("Invalid DER signature header")
    idx = 2 if der[1] < 0x80 else 3
    if der[idx] != 0x02:
        raise ValueError("Invalid DER integer r")
    r_len = der[idx + 1]
    r = int.from_bytes(der[idx + 2 : idx + 2 + r_len], "big")
    idx += 2 + r_len
    if der[idx] != 0x02:
        raise ValueError("Invalid DER integer s")
    s_len = der[idx + 1]
    s = int.from_bytes(der[idx + 2 : idx + 2 + s_len], "big")
    return r, s


def verify_p256_signature(pub_x: bytes, pub_y: bytes, der_sig: bytes, signed_data: bytes) -> bool:
    """Verify a WebAuthn ES256 (NIST P-256 + SHA-256) signature in pure Python."""
    try:
        qx = int.from_bytes(pub_x, "big")
        qy = int.from_bytes(pub_y, "big")
        if not _p256_is_on_curve(qx, qy):
            return False
        r, s = _decode_der_ecdsa_sig(der_sig)
        if not (1 <= r < _P256_N and 1 <= s < _P256_N):
            return False
        z = int.from_bytes(hashlib.sha256(signed_data).digest(), "big")
        w = pow(s, -1, _P256_N)
        u1 = (z * w) % _P256_N
        u2 = (r * w) % _P256_N
        p1 = _p256_scalar_mul(u1, (_P256_GX, _P256_GY))
        p2 = _p256_scalar_mul(u2, (qx, qy))
        pt = _p256_point_add(p1, p2)
        if pt is None:
            return False
        return (pt[0] % _P256_N) == r
    except Exception:
        return False


def hash_password(password: str) -> str:
    """Hash a plaintext password using scrypt with a random 16-byte salt."""
    salt = os.urandom(16)
    digest = hashlib.scrypt(password.encode("utf-8"), salt=salt, n=16384, r=8, p=1)
    return f"scrypt${salt.hex()}${digest.hex()}"


def verify_password(password: str, stored: str) -> bool:
    """Verify a plaintext password against a stored scrypt hash safely."""
    try:
        scheme, salt_hex, hash_hex = stored.split("$", 2)
        if scheme != "scrypt":
            return False
        salt = bytes.fromhex(salt_hex)
        expected = bytes.fromhex(hash_hex)
        actual = hashlib.scrypt(password.encode("utf-8"), salt=salt, n=16384, r=8, p=1)
        return hmac.compare_digest(actual, expected)
    except Exception:
        return False


@contextmanager
def get_connection() -> Iterator[sqlite3.Connection]:
    """Open a SQLite connection, commit on success, and always close on exit."""
    conn = sqlite3.connect(DB_PATH, check_same_thread=False)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA foreign_keys = ON;")
    try:
        yield conn
        conn.commit()
    except Exception:
        conn.rollback()
        raise
    finally:
        conn.close()


def init_db() -> None:
    """Create tables and seed realistic initial TikTok model data if empty."""
    UPLOADS_DIR.mkdir(parents=True, exist_ok=True)
    STATIC_DIR.mkdir(parents=True, exist_ok=True)

    with get_connection() as conn:
        conn.executescript(
            """
            CREATE TABLE IF NOT EXISTS users (
                id TEXT PRIMARY KEY,
                open_id TEXT UNIQUE NOT NULL,
                username TEXT UNIQUE NOT NULL,
                display_name TEXT NOT NULL,
                avatar_color TEXT NOT NULL,
                bio TEXT DEFAULT '',
                follower_count INTEGER DEFAULT 0,
                following_count INTEGER DEFAULT 0,
                oauth_connected INTEGER DEFAULT 0,
                created_at INTEGER NOT NULL
            );

            CREATE TABLE IF NOT EXISTS videos (
                id TEXT PRIMARY KEY,
                creator_id TEXT NOT NULL REFERENCES users(id) ON DELETE CASCADE,
                title TEXT NOT NULL,
                description TEXT DEFAULT '',
                hashtags TEXT DEFAULT '',
                music_title TEXT DEFAULT 'Original Sound',
                source_type TEXT NOT NULL DEFAULT 'demo_reel',
                video_url TEXT DEFAULT '',
                embed_link TEXT DEFAULT '',
                share_url TEXT DEFAULT '',
                theme_palette TEXT DEFAULT '#fe2c55,#25f4ee',
                duration_sec INTEGER DEFAULT 15,
                like_count INTEGER DEFAULT 0,
                comment_count INTEGER DEFAULT 0,
                share_count INTEGER DEFAULT 0,
                view_count INTEGER DEFAULT 0,
                created_at INTEGER NOT NULL
            );

            CREATE TABLE IF NOT EXISTS likes (
                user_id TEXT NOT NULL REFERENCES users(id) ON DELETE CASCADE,
                video_id TEXT NOT NULL REFERENCES videos(id) ON DELETE CASCADE,
                created_at INTEGER NOT NULL,
                PRIMARY KEY (user_id, video_id)
            );

            CREATE TABLE IF NOT EXISTS comments (
                id TEXT PRIMARY KEY,
                video_id TEXT NOT NULL REFERENCES videos(id) ON DELETE CASCADE,
                author_name TEXT NOT NULL,
                text TEXT NOT NULL,
                created_at INTEGER NOT NULL
            );

            CREATE TABLE IF NOT EXISTS follows (
                follower_id TEXT NOT NULL REFERENCES users(id) ON DELETE CASCADE,
                creator_id TEXT NOT NULL REFERENCES users(id) ON DELETE CASCADE,
                created_at INTEGER NOT NULL,
                PRIMARY KEY (follower_id, creator_id)
            );

            CREATE TABLE IF NOT EXISTS webhook_events (
                id TEXT PRIMARY KEY,
                event_type TEXT NOT NULL,
                payload_json TEXT NOT NULL,
                status TEXT NOT NULL,
                received_at INTEGER NOT NULL
            );

            CREATE TABLE IF NOT EXISTS channels (
                id TEXT PRIMARY KEY,
                platform TEXT NOT NULL,
                channel_handle TEXT NOT NULL,
                channel_ref TEXT NOT NULL,
                feed_url TEXT DEFAULT '',
                last_synced_at INTEGER DEFAULT 0,
                created_at INTEGER NOT NULL,
                UNIQUE(platform, channel_ref)
            );

            CREATE TABLE IF NOT EXISTS membership_plans (
                id TEXT PRIMARY KEY,
                creator_id TEXT NOT NULL REFERENCES users(id) ON DELETE CASCADE,
                tier_code TEXT NOT NULL,
                name TEXT NOT NULL,
                price_monthly_cents INTEGER NOT NULL,
                badge_label TEXT NOT NULL,
                perks_json TEXT NOT NULL,
                created_at INTEGER NOT NULL,
                UNIQUE(creator_id, tier_code)
            );

            CREATE TABLE IF NOT EXISTS memberships (
                user_id TEXT NOT NULL REFERENCES users(id) ON DELETE CASCADE,
                creator_id TEXT NOT NULL REFERENCES users(id) ON DELETE CASCADE,
                plan_id TEXT NOT NULL REFERENCES membership_plans(id) ON DELETE CASCADE,
                tier_code TEXT NOT NULL,
                status TEXT NOT NULL DEFAULT 'active',
                started_at INTEGER NOT NULL,
                PRIMARY KEY (user_id, creator_id)
            );

            CREATE TABLE IF NOT EXISTS platform_premium (
                user_id TEXT PRIMARY KEY REFERENCES users(id) ON DELETE CASCADE,
                active INTEGER NOT NULL DEFAULT 0,
                updated_at INTEGER NOT NULL
            );

            CREATE TABLE IF NOT EXISTS community_polls (
                id TEXT PRIMARY KEY,
                creator_id TEXT NOT NULL REFERENCES users(id) ON DELETE CASCADE,
                question TEXT NOT NULL,
                options_json TEXT NOT NULL,
                members_only INTEGER NOT NULL DEFAULT 0,
                created_at INTEGER NOT NULL
            );

            CREATE TABLE IF NOT EXISTS poll_votes (
                poll_id TEXT NOT NULL REFERENCES community_polls(id) ON DELETE CASCADE,
                user_id TEXT NOT NULL REFERENCES users(id) ON DELETE CASCADE,
                option_idx INTEGER NOT NULL,
                created_at INTEGER NOT NULL,
                PRIMARY KEY (poll_id, user_id)
            );

            CREATE TABLE IF NOT EXISTS user_interests (
                user_id TEXT NOT NULL REFERENCES users(id) ON DELETE CASCADE,
                feature_key TEXT NOT NULL,
                score REAL NOT NULL DEFAULT 0,
                updated_at INTEGER NOT NULL,
                PRIMARY KEY (user_id, feature_key)
            );

            CREATE TABLE IF NOT EXISTS watch_history (
                user_id TEXT NOT NULL REFERENCES users(id) ON DELETE CASCADE,
                video_id TEXT NOT NULL REFERENCES videos(id) ON DELETE CASCADE,
                watch_sec REAL NOT NULL DEFAULT 0,
                skipped INTEGER NOT NULL DEFAULT 0,
                last_seen_at INTEGER NOT NULL,
                PRIMARY KEY (user_id, video_id)
            );

            CREATE TABLE IF NOT EXISTS sessions (
                token TEXT PRIMARY KEY,
                user_id TEXT NOT NULL REFERENCES users(id) ON DELETE CASCADE,
                created_at INTEGER NOT NULL,
                expires_at INTEGER NOT NULL
            );

            CREATE TABLE IF NOT EXISTS auth_attempts (
                attempt_key TEXT PRIMARY KEY,
                fail_count INTEGER NOT NULL DEFAULT 0,
                first_fail_at INTEGER NOT NULL,
                blocked_until INTEGER NOT NULL DEFAULT 0
            );

            CREATE TABLE IF NOT EXISTS auth_challenges (
                challenge TEXT PRIMARY KEY,
                purpose TEXT NOT NULL,
                user_id TEXT DEFAULT '',
                rp_id TEXT NOT NULL,
                expires_at INTEGER NOT NULL
            );

            CREATE TABLE IF NOT EXISTS webauthn_credentials (
                credential_id TEXT PRIMARY KEY,
                user_id TEXT NOT NULL REFERENCES users(id) ON DELETE CASCADE,
                device_label TEXT NOT NULL DEFAULT 'Biometric Passkey',
                public_key_x BLOB NOT NULL,
                public_key_y BLOB NOT NULL,
                alg INTEGER NOT NULL DEFAULT -7,
                sign_count INTEGER NOT NULL DEFAULT 0,
                transports_json TEXT NOT NULL DEFAULT '["internal"]',
                created_at INTEGER NOT NULL,
                last_used_at INTEGER NOT NULL
            );

            CREATE TABLE IF NOT EXISTS revoked_device_tokens (
                jti TEXT PRIMARY KEY,
                revoked_at INTEGER NOT NULL
            );

            CREATE TABLE IF NOT EXISTS feedback_items (
                id TEXT PRIMARY KEY,
                user_id TEXT DEFAULT 'guest',
                username TEXT DEFAULT 'guest',
                category TEXT NOT NULL DEFAULT 'general',
                message TEXT NOT NULL,
                ai_summary TEXT NOT NULL DEFAULT '',
                ai_priority TEXT NOT NULL DEFAULT 'Medium',
                ai_reply TEXT NOT NULL DEFAULT '',
                status TEXT NOT NULL DEFAULT 'queued',
                created_at INTEGER NOT NULL,
                updated_at INTEGER NOT NULL
            );

            CREATE TABLE IF NOT EXISTS app_updates (
                id TEXT PRIMARY KEY,
                title TEXT NOT NULL,
                details TEXT NOT NULL,
                version TEXT NOT NULL DEFAULT 'v1.2',
                source TEXT NOT NULL DEFAULT 'ai-bot',
                feedback_id TEXT DEFAULT '',
                created_at INTEGER NOT NULL
            );
            """
        )

        # Safe column migration for existing SQLite databases
        cols = {row["name"] for row in conn.execute("PRAGMA table_info(videos)").fetchall()}
        if "platform" not in cols:
            conn.execute("ALTER TABLE videos ADD COLUMN platform TEXT NOT NULL DEFAULT 'tiktok'")
        if "external_id" not in cols:
            conn.execute("ALTER TABLE videos ADD COLUMN external_id TEXT DEFAULT ''")
        if "is_exclusive" not in cols:
            conn.execute("ALTER TABLE videos ADD COLUMN is_exclusive INTEGER NOT NULL DEFAULT 0")
        if "required_tier" not in cols:
            conn.execute("ALTER TABLE videos ADD COLUMN required_tier TEXT NOT NULL DEFAULT 'free'")

        cmt_cols = {row["name"] for row in conn.execute("PRAGMA table_info(comments)").fetchall()}
        if "badge_label" not in cmt_cols:
            conn.execute("ALTER TABLE comments ADD COLUMN badge_label TEXT NOT NULL DEFAULT ''")

        plan_cols = {row["name"] for row in conn.execute("PRAGMA table_info(membership_plans)").fetchall()}
        if "emojis_json" not in plan_cols:
            conn.execute("ALTER TABLE membership_plans ADD COLUMN emojis_json TEXT NOT NULL DEFAULT '[\"🔥\",\"✨\",\"🎬\",\"⚡\"]'")

        ch_cols = {row["name"] for row in conn.execute("PRAGMA table_info(channels)").fetchall()}
        if "access_token" not in ch_cols:
            conn.execute("ALTER TABLE channels ADD COLUMN access_token TEXT NOT NULL DEFAULT ''")
        if "sync_mode" not in ch_cols:
            conn.execute("ALTER TABLE channels ADD COLUMN sync_mode TEXT NOT NULL DEFAULT 'live_rss'")
        if "auto_sync" not in ch_cols:
            conn.execute("ALTER TABLE channels ADD COLUMN auto_sync INTEGER NOT NULL DEFAULT 1")
        if "last_error" not in ch_cols:
            conn.execute("ALTER TABLE channels ADD COLUMN last_error TEXT NOT NULL DEFAULT ''")

        usr_cols = {row["name"] for row in conn.execute("PRAGMA table_info(users)").fetchall()}
        for col_name in (
            "email",
            "phone",
            "website",
            "location",
            "creator_category",
            "youtube_channel_ref",
            "youtube_channel_id",
            "password_hash",
        ):
            if col_name not in usr_cols:
                conn.execute(f"ALTER TABLE users ADD COLUMN {col_name} TEXT NOT NULL DEFAULT ''")

        existing = conn.execute("SELECT COUNT(*) AS cnt FROM users").fetchone()["cnt"]
        now = int(time.time())
        if existing == 0:
            _seed_core_data(conn, now)
        _seed_membership_data(conn, now)

        # Ensure optional demo user has a login password hash ("demo1234") and default email
        demo_row = conn.execute("SELECT password_hash, email FROM users WHERE id = ?", (DEMO_USER_ID,)).fetchone()
        if demo_row and not demo_row["password_hash"]:
            conn.execute(
                "UPDATE users SET password_hash = ?, email = COALESCE(NULLIF(email, ''), 'demo@coclip.app') WHERE id = ?",
                (hash_password("demo1234"), DEMO_USER_ID),
            )

        if conn.execute("SELECT COUNT(*) AS cnt FROM app_updates").fetchone()["cnt"] == 0:
            conn.execute(
                "INSERT INTO app_updates (id, title, details, version, source, feedback_id, created_at) VALUES (?, ?, ?, ?, ?, ?, ?)",
                (
                    "upd_seed_1",
                    "90-Day Device-Saved Login Active",
                    "Registered accounts stay signed in on the user's device across reloads and cloud cold starts until Sign Out.",
                    "v1.2",
                    "release",
                    "",
                    now - 600,
                ),
            )
            conn.execute(
                "INSERT INTO app_updates (id, title, details, version, source, feedback_id, created_at) VALUES (?, ?, ?, ?, ?, ?, ?)",
                (
                    "upd_seed_2",
                    "YouTube Profile Sound Sync & WebAuthn Ready",
                    "Automatic creator YouTube sound metadata sync and Face ID / Fingerprint passkey sign-in enabled.",
                    "v1.1",
                    "release",
                    "",
                    now - 3600,
                ),
            )


def _seed_core_data(conn: sqlite3.Connection, now: int) -> None:
    """Seed initial demo users, videos, follows, comments, and webhook logs."""
    seed_users = [
        (
            DEMO_USER_ID,
            "open_demo_viewer",
            "you_demo",
            "Demo Viewer",
            "#25f4ee",
            "Testing TikTok API feed & auto-sync model.",
            12,
            3,
            1,
            now - 86400,
        ),
        (
            "creator_1",
            "open_tt_70801",
            "nova.creates",
            "Nova Studios",
            "#fe2c55",
            "Motion design & 15s visual loops.",
            128400,
            84,
            1,
            now - 80000,
        ),
        (
            "creator_2",
            "open_tt_70802",
            "chef.karim",
            "Karim Kitchen",
            "#ff9f1c",
            "30-second street food recipes every day.",
            542100,
            42,
            1,
            now - 70000,
        ),
        (
            "creator_3",
            "open_tt_70803",
            "dev.pulse",
            "Dev Pulse",
            "#7b2cbf",
            "APIs, webhooks & web architecture bite-sized.",
            89300,
            110,
            1,
            now - 60000,
        ),
    ]
    conn.executemany(
        """
        INSERT INTO users (
            id, open_id, username, display_name, avatar_color,
            bio, follower_count, following_count, oauth_connected, created_at
        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
        """,
        seed_users,
    )

    seed_videos = [
        (
            "vid_1001",
            "creator_1",
            "Neon Kinetic Loop",
            "Building a 60fps reactive audio visualizer in pure canvas!",
            "#motiondesign #creativecoding #tiktokmodel",
            "Original Sound - Nova Studios",
            "demo_reel",
            "",
            "https://www.tiktok.com/embed/v2/7080217258545735586",
            "https://www.tiktok.com/@nova.creates/video/7080217258545735586",
            "#fe2c55,#25f4ee",
            15,
            1420,
            2,
            194,
            28400,
            now - 3600,
        ),
        (
            "vid_1002",
            "creator_2",
            "Crispy Garlic Chili Noodles",
            "Ready in 4 minutes — sizzling chili oil pour at the end.",
            "#foodtok #noodles #quickrecipe",
            "Sizzle & Groove - LoFi Beats",
            "demo_reel",
            "",
            "https://www.tiktok.com/embed/v2/7080217258545735587",
            "https://www.tiktok.com/@chef.karim/video/7080217258545735587",
            "#ff9f1c,#e71d36",
            18,
            8930,
            2,
            610,
            112500,
            now - 7200,
        ),
        (
            "vid_1003",
            "creator_3",
            "How Webhooks Sync Videos Instantly",
            "No polling needed: OAuth + Display API + Webhook push events explained.",
            "#webdev #api #webhooks #tiktokdev",
            "Synthwave Stack - Dev Pulse",
            "demo_reel",
            "",
            "https://www.tiktok.com/embed/v2/7080217258545735588",
            "https://www.tiktok.com/@dev.pulse/video/7080217258545735588",
            "#7b2cbf,#25f4ee",
            14,
            3210,
            1,
            405,
            45900,
            now - 10800,
        ),
    ]
    conn.executemany(
        """
        INSERT INTO videos (
            id, creator_id, title, description, hashtags, music_title,
            source_type, video_url, embed_link, share_url, theme_palette,
            duration_sec, like_count, comment_count, share_count, view_count, created_at
        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
        """,
        seed_videos,
    )

    conn.execute(
        "INSERT INTO follows (follower_id, creator_id, created_at) VALUES (?, ?, ?)",
        (DEMO_USER_ID, "creator_1", now - 3000),
    )

    seed_comments = [
        ("cmt_1", "vid_1001", "@maya.ux", "The neon cyan trail looks super clean!", now - 1800),
        ("cmt_2", "vid_1001", "@dev.pulse", "60fps canvas rendering is buttery smooth.", now - 1200),
        ("cmt_3", "vid_1002", "@nova.creates", "Making this tonight for sure!", now - 2400),
        ("cmt_4", "vid_1002", "@alex_k", "That chili oil sizzle is everything.", now - 900),
        ("cmt_5", "vid_1003", "@maya.ux", "Helpful breakdown of Login Kit + Display API!", now - 600),
    ]
    conn.executemany(
        "INSERT INTO comments (id, video_id, author_name, text, created_at) VALUES (?, ?, ?, ?, ?)",
        seed_comments,
    )

    conn.execute(
        """
        INSERT INTO webhook_events (id, event_type, payload_json, status, received_at)
        VALUES (?, ?, ?, ?, ?)
        """,
        (
            "evt_seed_1",
            "video.publish.sync",
            json.dumps({"open_id": "open_tt_70801", "video_id": "vid_1001", "source": "Display API v2"}),
            "processed",
            now - 3600,
        ),
    )


def _seed_membership_data(conn: sqlite3.Connection, now: int) -> None:
    """Seed creator membership tiers and exclusive subscriber-only sample videos."""
    plan_cnt = conn.execute("SELECT COUNT(*) AS cnt FROM membership_plans").fetchone()["cnt"]
    if plan_cnt == 0:
        plans = [
            (
                "plan_c1_sup",
                "creator_1",
                "supporter",
                "Fan Club",
                499,
                "💎 Fan Club",
                json.dumps(["Exclusive HD motion loops", "Loyalty badge + custom emojis in comments", "Early access to drops"]),
                json.dumps(["🔥", "✨", "🎬", "⚡"]),
                now - 50000,
            ),
            (
                "plan_c1_vip",
                "creator_1",
                "vip",
                "VIP Backstage",
                1499,
                "👑 VIP",
                json.dumps(["All Fan Club perks", "Raw project files & BTS reels", "Members-only polls & priority collab"]),
                json.dumps(["👑", "💎", "🎨", "🚀"]),
                now - 50000,
            ),
            (
                "plan_c2_sup",
                "creator_2",
                "supporter",
                "Chef's Table",
                599,
                "💎 Chef's Table",
                json.dumps(["Full secret recipe reels", "Loyalty badge + custom food emojis", "Ingredient prep PDFs"]),
                json.dumps(["🌶️", "🍜", "👨‍🍳", "⭐"]),
                now - 45000,
            ),
            (
                "plan_c2_vip",
                "creator_2",
                "vip",
                "VIP Kitchen Pass",
                1299,
                "👑 VIP Kitchen",
                json.dumps(["All Chef's Table perks", "1-on-1 live Q&A clips", "Vote on next recipe polls"]),
                json.dumps(["👑", "🔥", "🥟", "🍲"]),
                now - 45000,
            ),
            (
                "plan_c3_sup",
                "creator_3",
                "supporter",
                "Insider Dev",
                799,
                "💎 Insider",
                json.dumps(["Deep-dive architecture reels", "Loyalty badge + dev emojis", "Early API templates"]),
                json.dumps(["💻", "🚀", "🔧", "📡"]),
                now - 40000,
            ),
        ]
        conn.executemany(
            """
            INSERT INTO membership_plans (
                id, creator_id, tier_code, name, price_monthly_cents, badge_label, perks_json, emojis_json, created_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            plans,
        )

    exclusive_exists = conn.execute("SELECT 1 FROM videos WHERE id = 'vid_2001'").fetchone()
    if not exclusive_exists:
        exclusive_videos = [
            (
                "vid_2001",
                "creator_1",
                "VIP Backstage: Shader Breakdown",
                "Members-only deep dive into our holographic particle shaders + source template.",
                "#exclusive #vip #shader #collab",
                "Backstage Synth - Nova Studios",
                "demo_reel",
                "tiktok",
                "",
                "",
                "",
                "",
                "#ff007f,#7928ca",
                22,
                1,
                "vip",
                940,
                14,
                32,
                4100,
                now - 1200,
            ),
            (
                "vid_2002",
                "creator_2",
                "Secret Chili Crisp Oil Formula",
                "Subscriber-only step-by-step infusion temperature guide and spice ratios.",
                "#fanclub #exclusive #chefkarim",
                "Midnight Kitchen - Karim",
                "demo_reel",
                "tiktok",
                "",
                "",
                "",
                "",
                "#f59e0b,#ef4444",
                20,
                1,
                "supporter",
                1820,
                27,
                64,
                7300,
                now - 1800,
            ),
        ]
        conn.executemany(
            """
            INSERT INTO videos (
                id, creator_id, title, description, hashtags, music_title,
                source_type, platform, external_id, video_url, embed_link, share_url,
                theme_palette, duration_sec, is_exclusive, required_tier,
                like_count, comment_count, share_count, view_count, created_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            exclusive_videos,
        )

    poll_cnt = conn.execute("SELECT COUNT(*) AS cnt FROM community_polls").fetchone()["cnt"]
    if poll_cnt == 0:
        polls = [
            (
                "poll_1",
                "creator_1",
                "Which shader tutorial should we drop next week?",
                json.dumps(["Liquid Glass UI", "Audio-Reactive Particles", "3D Neon Grid"]),
                1,
                now - 3000,
            ),
            (
                "poll_2",
                "creator_2",
                "Members Vote: Next secret recipe reel?",
                json.dumps(["3-Minute Dumpling Soup", "Smoky Garlic Ramen", "Crispy Honey Chicken"]),
                1,
                now - 4000,
            ),
            (
                "poll_3",
                "creator_3",
                "Public Poll: Preferred backend stack for video sync?",
                json.dumps(["Python + SQLite", "Node.js + Postgres", "Go + Redis"]),
                0,
                now - 5000,
            ),
        ]
        conn.executemany(
            "INSERT INTO community_polls (id, creator_id, question, options_json, members_only, created_at) VALUES (?, ?, ?, ?, ?, ?)",
            polls,
        )


TIER_RANK = {"free": 0, "supporter": 1, "vip": 2}


def _record_interest_delta(
    conn: sqlite3.Connection,
    user_id: str,
    creator_id: str,
    hashtags: str,
    delta: float,
    now: int | None = None,
) -> None:
    """Update user affinity weights for a video's creator and hashtags."""
    if not user_id:
        return
    ts = now or int(time.time())
    features = [f"creator:{creator_id}"]
    for raw_tag in (hashtags or "").split():
        tag = raw_tag.strip().lower().lstrip("#")
        if tag:
            features.append(f"tag:{tag}")

    for feat in features:
        conn.execute(
            """
            INSERT INTO user_interests (user_id, feature_key, score, updated_at)
            VALUES (?, ?, ?, ?)
            ON CONFLICT(user_id, feature_key) DO UPDATE SET
                score = MAX(-15.0, MIN(25.0, user_interests.score + excluded.score)),
                updated_at = excluded.updated_at
            """,
            (user_id, feat, delta, ts),
        )


def _score_video_for_user(
    row: sqlite3.Row,
    interests: dict[str, float],
    watch_map: dict[str, sqlite3.Row],
    now: int,
) -> float:
    """Compute a personalized For-You recommendation score from watch/scroll signals."""
    score = 0.0
    score += interests.get(f"creator:{row['creator_id']}", 0.0) * 1.4
    for raw_tag in (row["hashtags"] or "").split():
        tag = raw_tag.strip().lower().lstrip("#")
        if tag:
            score += interests.get(f"tag:{tag}", 0.0) * 0.8

    if row["is_following"]:
        score += 4.0

    engagement = (
        max(0, row["like_count"]) * 2.0
        + max(0, row["comment_count"]) * 3.0
        + max(0, row["share_count"]) * 4.0
        + max(0, row["view_count"]) * 0.05
    )
    score += math.log1p(engagement) * 1.1

    age_hours = max(0.0, (now - row["created_at"]) / 3600.0)
    score += max(0.0, 5.0 - age_hours * 0.2)

    hist = watch_map.get(row["id"])
    if hist:
        if hist["skipped"]:
            score -= 6.5
        else:
            score -= 2.2
    return round(score, 3)


def serialize_video(row: sqlite3.Row, algo_score: float | None = None, viewer_id: str = "") -> dict[str, Any]:
    """Convert a joined video+creator SQLite row into JSON-ready dict with paywall gating."""
    is_exclusive = bool(row["is_exclusive"]) if "is_exclusive" in row.keys() else False
    required_tier = row["required_tier"] if "required_tier" in row.keys() else "free"
    member_tier = row["member_tier"] if "member_tier" in row.keys() and row["member_tier"] else "free"

    has_access = (
        not is_exclusive
        or (bool(viewer_id) and row["creator_id"] == viewer_id)
        or TIER_RANK.get(member_tier, 0) >= TIER_RANK.get(required_tier, 0)
    )

    return {
        "id": row["id"],
        "title": row["title"],
        "description": row["description"],
        "hashtags": row["hashtags"],
        "music_title": row["music_title"],
        "source_type": row["source_type"],
        "platform": row["platform"] if "platform" in row.keys() else "tiktok",
        "external_id": row["external_id"] if "external_id" in row.keys() else "",
        "video_url": row["video_url"] if has_access else "",
        "embed_link": row["embed_link"] if has_access else "",
        "share_url": row["share_url"] if has_access else "",
        "theme_palette": row["theme_palette"],
        "duration_sec": row["duration_sec"],
        "is_exclusive": is_exclusive,
        "required_tier": required_tier,
        "locked": not has_access,
        "algo_score": algo_score,
        "like_count": row["like_count"],
        "comment_count": row["comment_count"],
        "share_count": row["share_count"],
        "view_count": row["view_count"],
        "created_at": row["created_at"],
        "is_liked": bool(row["is_liked"]),
        "creator": {
            "id": row["creator_id"],
            "open_id": row["open_id"],
            "username": row["username"],
            "display_name": row["display_name"],
            "avatar_color": row["avatar_color"],
            "follower_count": row["follower_count"],
            "oauth_connected": bool(row["oauth_connected"]),
            "is_following": bool(row["is_following"]),
            "member_tier": member_tier,
        },
    }


def sanitize_filename(name: str) -> str:
    """Return a safe filename preserving extension for uploaded videos."""
    base = os.path.basename(name or "video.mp4")
    cleaned = re.sub(r"[^A-Za-z0-9._-]", "_", base)
    return cleaned or "video.mp4"


def parse_platform_url(raw_url: str) -> dict[str, str]:
    """Extract platform, external ID, and official embed URL from a video link."""
    url = raw_url.strip()
    parsed = urllib.parse.urlparse(url)
    host = parsed.netloc.lower()
    path = parsed.path

    # YouTube: watch?v=..., youtu.be/..., youtube.com/shorts/...
    if "youtube.com" in host or "youtu.be" in host:
        vid_id = ""
        if "youtu.be" in host:
            vid_id = path.strip("/").split("/")[0]
        elif "/shorts/" in path:
            vid_id = path.split("/shorts/", 1)[1].split("/")[0]
        elif "/embed/" in path:
            vid_id = path.split("/embed/", 1)[1].split("/")[0]
        else:
            qs = urllib.parse.parse_qs(parsed.query)
            vid_id = qs.get("v", [""])[0]
        if vid_id:
            return {
                "platform": "youtube",
                "external_id": vid_id,
                "embed_link": f"https://www.youtube.com/embed/{vid_id}?rel=0",
                "share_url": f"https://www.youtube.com/watch?v={vid_id}",
            }

    # Instagram: /reel/CODE/, /p/CODE/, /tv/CODE/
    if "instagram.com" in host:
        match = re.search(r"/(reel|p|tv)/([A-Za-z0-9_-]+)", path)
        if match:
            kind, code = match.group(1), match.group(2)
            return {
                "platform": "instagram",
                "external_id": code,
                "embed_link": f"https://www.instagram.com/{kind}/{code}/embed",
                "share_url": url,
            }

    # Facebook: /videos/..., /reel/..., fb.watch/...
    if "facebook.com" in host or "fb.watch" in host:
        encoded = urllib.parse.quote(url, safe="")
        ext_id = re.sub(r"[^A-Za-z0-9_-]", "", path)[-24:] or uuid.uuid4().hex[:10]
        return {
            "platform": "facebook",
            "external_id": ext_id,
            "embed_link": f"https://www.facebook.com/plugins/video.php?href={encoded}&show_text=false",
            "share_url": url,
        }

    # TikTok: /@user/video/ID
    if "tiktok.com" in host:
        match = re.search(r"/video/(\d+)", path)
        if match:
            vid_id = match.group(1)
            return {
                "platform": "tiktok",
                "external_id": vid_id,
                "embed_link": f"https://www.tiktok.com/embed/v2/{vid_id}",
                "share_url": url,
            }

    return {"platform": "custom", "external_id": "", "embed_link": url, "share_url": url}


def resolve_youtube_channel_id(raw_input: str) -> str:
    """Resolve a UC... channel ID, channel URL, or @handle URL into a YouTube UC channel ID."""
    val = raw_input.strip()
    if re.fullmatch(r"UC[A-Za-z0-9_-]{20,}", val):
        return val
    ch_match = re.search(r"youtube\.com/channel/(UC[A-Za-z0-9_-]{20,})", val)
    if ch_match:
        return ch_match.group(1)

    target_url = val if val.startswith("http") else f"https://www.youtube.com/{val.lstrip('/')}"
    req = urllib.request.Request(target_url, headers={"User-Agent": "Mozilla/5.0"})
    with urllib.request.urlopen(req, timeout=10) as resp:
        html = resp.read().decode("utf-8", errors="ignore")
    found = re.search(r'"externalId":"(UC[A-Za-z0-9_-]{20,})"', html) or re.search(
        r"youtube\.com/channel/(UC[A-Za-z0-9_-]{20,})", html
    )
    if not found:
        raise ValueError("Could not resolve YouTube channel ID. Paste the UC... channel ID directly.")
    return found.group(1)


def extract_youtube_sound_title(description: str, channel_title: str, video_title: str = "") -> str:
    """Extract track/music attribution from YouTube descriptions when present."""
    desc = (description or "").strip()
    if desc:
        lines = [ln.strip() for ln in desc.splitlines() if ln.strip()]
        for idx, line in enumerate(lines):
            labeled = re.match(r"^(?:music|song|track|sound|audio)\s*[:\-]\s*(.+)$", line, re.IGNORECASE)
            if labeled:
                return labeled.group(1).strip(" -|•")[:90]
            if line.startswith("♪"):
                cleaned = line.lstrip("♪ ").strip()
                if cleaned:
                    return cleaned[:90]
            if "provided to youtube by" in line.lower() and idx + 1 < len(lines):
                track_line = lines[idx + 1].strip()
                if track_line and not track_line.lower().startswith("http"):
                    return track_line[:90]
    base = (channel_title or video_title or "YouTube").strip()
    return f"Original Sound · {base}"[:90]


def fetch_youtube_rss_entries(channel_id: str, limit: int = 8) -> tuple[str, list[dict[str, Any]]]:
    """Fetch and parse recent uploads from a YouTube channel's public Atom RSS feed."""
    feed_url = f"https://www.youtube.com/feeds/videos.xml?channel_id={urllib.parse.quote(channel_id)}"
    req = urllib.request.Request(feed_url, headers={"User-Agent": "CoClipSync/1.0"})
    with urllib.request.urlopen(req, timeout=10) as resp:
        xml_bytes = resp.read()

    root = ET.fromstring(xml_bytes)
    ns = {
        "atom": "http://www.w3.org/2005/Atom",
        "yt": "http://www.youtube.com/xml/schemas/2015",
        "media": "http://search.yahoo.com/mrss/",
    }
    channel_title = (root.findtext("atom:title", default="YouTube Creator", namespaces=ns) or "YouTube Creator").strip()
    entries: list[dict[str, Any]] = []

    for entry in root.findall("atom:entry", ns)[:limit]:
        yt_id = entry.findtext("yt:videoId", default="", namespaces=ns).strip()
        title = entry.findtext("atom:title", default="Untitled Video", namespaces=ns).strip()
        published_str = entry.findtext("atom:published", default="", namespaces=ns).strip()
        desc = entry.findtext("media:group/media:description", default="", namespaces=ns).strip()
        if not yt_id:
            continue
        try:
            pub_ts = int(datetime.fromisoformat(published_str.replace("Z", "+00:00")).timestamp())
        except Exception:
            pub_ts = int(time.time())
        entries.append(
            {
                "external_id": yt_id,
                "title": title,
                "description": desc[:240],
                "music_title": extract_youtube_sound_title(desc, channel_title, title),
                "published_ts": pub_ts,
                "embed_link": f"https://www.youtube.com/embed/{yt_id}?rel=0",
                "share_url": f"https://www.youtube.com/watch?v={yt_id}",
            }
        )
    return channel_title, entries


def ensure_channel_creator(conn: sqlite3.Connection, platform: str, handle: str) -> str:
    """Find or create a creator user row for an external synced channel."""
    slug = re.sub(r"[^a-z0-9._]", "", handle.lower()) or f"{platform}_creator"
    username = f"{platform[:2]}.{slug}"[:28]
    existing = conn.execute("SELECT id FROM users WHERE username = ?", (username,)).fetchone()
    if existing:
        return existing["id"]
    creator_id = f"creator_{uuid.uuid4().hex[:8]}"
    palette = {"youtube": "#ff0033", "instagram": "#e1306c", "facebook": "#1877f2"}.get(platform, "#fe2c55")
    conn.execute(
        """
        INSERT INTO users (
            id, open_id, username, display_name, avatar_color, bio, follower_count, following_count, oauth_connected, created_at
        ) VALUES (?, ?, ?, ?, ?, ?, 0, 0, 1, ?)
        """,
        (creator_id, f"ext_{platform}_{uuid.uuid4().hex[:8]}", username, handle[:32], palette, f"Synced {platform} channel", int(time.time())),
    )
    return creator_id


def _insert_synced_videos(
    conn: sqlite3.Connection,
    platform: str,
    channel_title: str,
    entries: list[dict[str, Any]],
    source_type: str = "embed",
    creator_id: str | None = None,
) -> int:
    """Insert unseen synced videos across any platform, deduplicating by (platform, external_id)."""
    target_creator_id = creator_id or ensure_channel_creator(conn, platform, channel_title)
    palette = {
        "youtube": "#ff0033,#25f4ee",
        "instagram": "#e1306c,#f77737",
        "facebook": "#1877f2,#25f4ee",
        "tiktok": "#fe2c55,#25f4ee",
    }.get(platform, "#fe2c55,#25f4ee")

    inserted = 0
    for item in entries:
        ext_id = item["external_id"]
        exists = conn.execute(
            "SELECT 1 FROM videos WHERE platform = ? AND external_id = ?",
            (platform, ext_id),
        ).fetchone()
        if exists:
            continue
        vid_id = f"vid_{uuid.uuid4().hex[:8]}"
        music_label = (item.get("music_title") or "").strip() or extract_youtube_sound_title(
            item.get("description", ""), channel_title, item.get("title", "")
        ) if platform == "youtube" else (item.get("music_title") or f"{platform.capitalize()} · {channel_title}")
        conn.execute(
            """
            INSERT INTO videos (
                id, creator_id, title, description, hashtags, music_title,
                source_type, platform, external_id, video_url, embed_link, share_url,
                theme_palette, duration_sec, like_count, comment_count, share_count, view_count, created_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, '', ?, ?, ?, 30, 0, 0, 0, 1, ?)
            """,
            (
                vid_id,
                target_creator_id,
                item["title"],
                item.get("description", ""),
                f"#{platform} #autosync",
                music_label,
                source_type,
                platform,
                ext_id,
                item.get("embed_link", ""),
                item.get("share_url", ""),
                palette,
                item.get("published_ts", int(time.time())),
            ),
        )
        inserted += 1
    return inserted


def fetch_instagram_graph_videos(ig_user_id: str, access_token: str, limit: int = 8) -> tuple[str, list[dict[str, Any]]]:
    """Fetch recent Reels/Videos from an authorized Instagram Business/Creator account via Meta Graph API."""
    qs = urllib.parse.urlencode(
        {
            "fields": "id,caption,media_type,permalink,timestamp,username",
            "limit": str(limit),
            "access_token": access_token,
        }
    )
    url = f"https://graph.facebook.com/v21.0/{urllib.parse.quote(ig_user_id)}/media?{qs}"
    req = urllib.request.Request(url, headers={"User-Agent": "CoClipSync/1.0"})
    with urllib.request.urlopen(req, timeout=12) as resp:
        payload = json.loads(resp.read().decode("utf-8"))

    items = payload.get("data", [])
    handle = ig_user_id
    entries: list[dict[str, Any]] = []
    for m in items:
        if m.get("media_type") not in {"VIDEO", "REELS"}:
            continue
        handle = m.get("username") or handle
        permalink = m.get("permalink") or ""
        meta = parse_platform_url(permalink) if permalink else {"embed_link": "", "share_url": ""}
        caption = (m.get("caption") or "Instagram Video").strip()
        try:
            pub_ts = int(datetime.fromisoformat(m["timestamp"].replace("Z", "+00:00")).timestamp())
        except Exception:
            pub_ts = int(time.time())
        entries.append(
            {
                "external_id": m["id"],
                "title": caption.splitlines()[0][:80] or "Instagram Reel",
                "description": caption[:240],
                "published_ts": pub_ts,
                "embed_link": meta["embed_link"],
                "share_url": permalink,
            }
        )
    return handle, entries


def fetch_facebook_graph_videos(page_id: str, access_token: str, limit: int = 8) -> tuple[str, list[dict[str, Any]]]:
    """Fetch recent videos from an authorized Facebook Page via Meta Graph API."""
    qs = urllib.parse.urlencode(
        {
            "fields": "id,title,description,permalink_url,created_time",
            "limit": str(limit),
            "access_token": access_token,
        }
    )
    url = f"https://graph.facebook.com/v21.0/{urllib.parse.quote(page_id)}/videos?{qs}"
    req = urllib.request.Request(url, headers={"User-Agent": "CoClipSync/1.0"})
    with urllib.request.urlopen(req, timeout=12) as resp:
        payload = json.loads(resp.read().decode("utf-8"))

    entries: list[dict[str, Any]] = []
    for v in payload.get("data", []):
        perm = v.get("permalink_url") or ""
        full_url = f"https://www.facebook.com{perm}" if perm.startswith("/") else perm
        meta = parse_platform_url(full_url) if full_url else {"embed_link": "", "share_url": ""}
        try:
            pub_ts = int(datetime.fromisoformat(v["created_time"].replace("Z", "+00:00")).timestamp())
        except Exception:
            pub_ts = int(time.time())
        entries.append(
            {
                "external_id": v["id"],
                "title": (v.get("title") or v.get("description") or "Facebook Page Video").strip()[:80],
                "description": (v.get("description") or "").strip()[:240],
                "published_ts": pub_ts,
                "embed_link": meta["embed_link"],
                "share_url": full_url,
            }
        )
    return page_id, entries


def fetch_tiktok_display_videos(access_token: str, limit: int = 8) -> list[dict[str, Any]]:
    """Fetch recent public videos from an authorized TikTok user via TikTok Display API v2."""
    url = "https://open.tiktokapis.com/v2/video/list/?fields=id,title,video_description,create_time,share_url,embed_link"
    req = urllib.request.Request(
        url,
        data=json.dumps({"max_count": limit}).encode("utf-8"),
        headers={
            "Authorization": f"Bearer {access_token}",
            "Content-Type": "application/json",
            "User-Agent": "CoClipSync/1.0",
        },
        method="POST",
    )
    with urllib.request.urlopen(req, timeout=12) as resp:
        payload = json.loads(resp.read().decode("utf-8"))

    entries: list[dict[str, Any]] = []
    for v in payload.get("data", {}).get("videos", []):
        entries.append(
            {
                "external_id": v["id"],
                "title": (v.get("title") or v.get("video_description") or "TikTok Video").strip()[:80],
                "description": (v.get("video_description") or "").strip()[:240],
                "published_ts": int(v.get("create_time") or time.time()),
                "embed_link": v.get("embed_link") or f"https://www.tiktok.com/embed/v2/{v['id']}",
                "share_url": v.get("share_url") or "",
            }
        )
    return entries


def sync_youtube_channel_row(conn: sqlite3.Connection, channel_row: sqlite3.Row) -> int:
    """Sync unseen videos from a YouTube channel RSS feed into the videos table."""
    channel_id = channel_row["channel_ref"]
    channel_title, entries = fetch_youtube_rss_entries(channel_id)
    inserted = _insert_synced_videos(conn, "youtube", channel_title, entries, source_type="embed")
    conn.execute(
        "UPDATE channels SET last_synced_at = ?, last_error = '' WHERE id = ?",
        (int(time.time()), channel_row["id"]),
    )
    return inserted


def sync_channel_row(conn: sqlite3.Connection, channel_row: sqlite3.Row, allow_demo_sync: bool = False) -> int:
    """Dispatch auto-sync for YouTube, Instagram, Facebook, or TikTok channel/page."""
    platform = channel_row["platform"]
    token = (channel_row["access_token"] or "").strip() if "access_token" in channel_row.keys() else ""
    now = int(time.time())

    if platform == "youtube":
        return sync_youtube_channel_row(conn, channel_row)

    if token:
        if platform == "instagram":
            handle, entries = fetch_instagram_graph_videos(channel_row["channel_ref"], token)
            inserted = _insert_synced_videos(conn, "instagram", handle, entries, source_type="embed")
        elif platform == "facebook":
            handle, entries = fetch_facebook_graph_videos(channel_row["channel_ref"], token)
            inserted = _insert_synced_videos(conn, "facebook", channel_row["channel_handle"] or handle, entries, source_type="embed")
        elif platform == "tiktok":
            entries = fetch_tiktok_display_videos(token)
            inserted = _insert_synced_videos(conn, "tiktok", channel_row["channel_handle"], entries, source_type="embed")
        else:
            raise ValueError(f"Unsupported platform: {platform}")
        conn.execute(
            "UPDATE channels SET last_synced_at = ?, sync_mode = 'live_api', last_error = '' WHERE id = ?",
            (now, channel_row["id"]),
        )
        return inserted

    if not allow_demo_sync:
        msg = "Add OAuth/Graph access token for live auto-sync (or click Test Sync)"
        conn.execute("UPDATE channels SET last_error = ? WHERE id = ?", (msg, channel_row["id"]))
        return 0

    demo_ext_id = f"demo_{platform}_{uuid.uuid4().hex[:6]}"
    demo_entry = [
        {
            "external_id": demo_ext_id,
            "title": f"{platform.capitalize()} Page Auto-Sync: {channel_row['channel_handle']}",
            "description": f"Synced from connected {platform.capitalize()} page ({channel_row['channel_ref']}). Add an official API token to pull live posts.",
            "published_ts": now,
            "embed_link": "",
            "share_url": channel_row["feed_url"] or f"https://www.{platform}.com/",
        }
    ]
    inserted = _insert_synced_videos(conn, platform, channel_row["channel_handle"], demo_entry, source_type="demo_reel")
    conn.execute("UPDATE channels SET last_synced_at = ?, last_error = '' WHERE id = ?", (now, channel_row["id"]))
    return inserted


def serialize_channel(row: sqlite3.Row) -> dict[str, Any]:
    """Serialize channel row safely without exposing stored OAuth access tokens."""
    keys = row.keys()
    return {
        "id": row["id"],
        "platform": row["platform"],
        "channel_handle": row["channel_handle"],
        "channel_ref": row["channel_ref"],
        "feed_url": row["feed_url"],
        "sync_mode": row["sync_mode"] if "sync_mode" in keys else "live_rss",
        "auto_sync": bool(row["auto_sync"]) if "auto_sync" in keys else True,
        "has_token": bool(row["access_token"]) if "access_token" in keys else False,
        "last_error": row["last_error"] if "last_error" in keys else "",
        "last_synced_at": row["last_synced_at"],
        "created_at": row["created_at"],
    }


ACCESS_REQUIREMENTS_DATA = {
    "portal": "TikTok for Developers (https://developers.tiktok.com/)",
    "products": [
        {
            "name": "Login Kit",
            "purpose": "Authenticate creators/users via OAuth 2.0 and obtain consent.",
            "credentials": ["client_key", "client_secret", "redirect_uri (HTTPS required; localhost allowed for local dev)"],
        },
        {
            "name": "Display API (v2)",
            "purpose": "Read authorized user profile info and list their public videos (/v2/video/list/, /v2/video/query/).",
            "scopes": ["user.info.basic", "video.list"],
            "notes": [
                "Returns embed_link, share_url, cover_image_url, title — NOT raw downloadable MP4 files of arbitrary users.",
                "cover_image_url carries a short TTL and must be refreshed via /v2/video/query/.",
            ],
        },
        {
            "name": "Content Posting API (optional)",
            "purpose": "Upload/publish videos to an authorized creator's TikTok account (/v2/post/publish/video/init/).",
            "scopes": ["video.upload", "video.publish"],
        },
        {
            "name": "Webhooks",
            "purpose": "Receive event notifications over HTTPS POST and respond immediately with HTTP 200.",
            "notes": [
                "Callback URL must be publicly reachable over HTTPS.",
                "TikTok retries failed deliveries with exponential backoff for up to 72 hours.",
                "Must handle events idempotently (at-least-once delivery).",
            ],
        },
    ],
    "hard_limits": [
        "No official API lets you bulk-scrape arbitrary public TikTok channels without user OAuth authorization.",
        "Downloading and re-hosting third-party TikTok video files violates TikTok Terms of Service; official apps embed via embed_link.",
        "Production scopes (like video.list and video.publish) require TikTok App Review with screencast demos and privacy/terms URLs.",
    ],
}


class TikTokRequestHandler(BaseHTTPRequestHandler):
    """HTTP request handler serving static UI assets and JSON REST APIs."""

    server_version = "CoClipHTTP/1.0"

    def log_message(self, format: str, *args: Any) -> None:
        """Keep console logging concise."""
        print(f"[{self.address_string()}] {format % args}")

    def send_json(self, payload: Any, status: int = HTTPStatus.OK, extra_headers: list[tuple[str, str]] | None = None) -> None:
        """Serialize payload as UTF-8 JSON response."""
        body = json.dumps(payload).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("X-Frame-Options", "SAMEORIGIN")
        self.send_header("Referrer-Policy", "strict-origin-when-cross-origin")
        for hk, hv in extra_headers or []:
            self.send_header(hk, hv)
        self.end_headers()
        self.wfile.write(body)

    def _get_client_ip(self) -> str:
        cf_ip = (self.headers.get("CF-Connecting-IP") or "").strip()
        if cf_ip:
            return cf_ip
        xff = (self.headers.get("X-Forwarded-For") or "").split(",")[0].strip()
        return xff or (self.client_address[0] if self.client_address else "127.0.0.1")

    def _get_rp_id(self) -> str:
        raw_host = (self.headers.get("X-Forwarded-Host") or self.headers.get("Host") or "127.0.0.1").split(",")[0].strip()
        parsed = urllib.parse.urlparse(f"//{raw_host}")
        return (parsed.hostname or "127.0.0.1").lower()

    def _is_https_request(self) -> bool:
        proto = (self.headers.get("X-Forwarded-Proto") or "").split(",")[0].strip().lower()
        origin = (self.headers.get("Origin") or "").strip().lower()
        return proto == "https" or origin.startswith("https://")

    @staticmethod
    def _verify_webauthn_origin(origin: str, rp_id: str) -> bool:
        try:
            p = urllib.parse.urlparse(origin)
            if not p.hostname or p.hostname.lower() != rp_id.lower():
                return False
            if p.scheme == "https":
                return True
            return p.scheme == "http" and p.hostname.lower() in {"127.0.0.1", "localhost"}
        except Exception:
            return False

    def _cookie_value(self, name: str) -> str:
        raw_cookie = self.headers.get("Cookie", "")
        if not raw_cookie:
            return ""
        cookie = SimpleCookie()
        try:
            cookie.load(raw_cookie)
        except Exception:
            return ""
        morsel = cookie.get(name)
        return morsel.value if morsel else ""

    def get_session_token(self) -> str:
        return self._cookie_value(SESSION_COOKIE_NAME)

    def get_device_token(self) -> str:
        hdr = (self.headers.get("X-CoClip-Device-Token") or "").strip()
        return hdr or self._cookie_value(DEVICE_COOKIE_NAME)

    def _restore_user_from_device_token(self, conn: sqlite3.Connection, now: int) -> tuple[str, str]:
        dev_tok = self.get_device_token()
        payload = verify_device_token(dev_tok)
        if not payload:
            return "", ""
        jti = str(payload.get("jti") or "")
        if jti:
            revoked = conn.execute("SELECT 1 FROM revoked_device_tokens WHERE jti = ?", (jti,)).fetchone()
            if revoked:
                return "", ""

        uid = str(payload["id"])
        u = conn.execute("SELECT * FROM users WHERE id = ?", (uid,)).fetchone()
        if u:
            existing_fp = _password_fingerprint(u["password_hash"] if "password_hash" in u.keys() else "")
            tok_fp = str(payload.get("pw_fp") or "")
            if existing_fp and tok_fp and existing_fp != tok_fp:
                return "", ""
        else:
            conn.execute(
                """
                INSERT OR IGNORE INTO users (
                    id, open_id, username, display_name, avatar_color, bio,
                    follower_count, following_count, oauth_connected, created_at,
                    email, creator_category, password_hash
                ) VALUES (?, ?, ?, ?, ?, ?, 0, 0, 0, ?, ?, ?, '')
                """,
                (
                    uid,
                    str(payload.get("open_id") or f"local_{uuid.uuid4().hex[:10]}"),
                    str(payload["username"]),
                    str(payload.get("display_name") or payload["username"]),
                    str(payload.get("avatar_color") or "#25f4ee"),
                    str(payload.get("bio") or ""),
                    now,
                    str(payload.get("email") or ""),
                    str(payload.get("creator_category") or "Video Creator"),
                ),
            )
            u = conn.execute("SELECT * FROM users WHERE id = ?", (uid,)).fetchone()
            if not u:
                return "", ""

        raw_session = self._create_session_row(conn, uid, now)
        return uid, raw_session

    def get_session_user_id(self) -> str:
        token = self.get_session_token()
        now = int(time.time())
        with get_connection() as conn:
            if token:
                token_digest = hash_session_token(token)
                row = conn.execute(
                    "SELECT user_id FROM sessions WHERE token = ? AND expires_at > ?",
                    (token_digest, now),
                ).fetchone()
                if row:
                    return row["user_id"]
            uid, new_session = self._restore_user_from_device_token(conn, now)
            if uid and new_session:
                self._restored_session_token = new_session
                return uid
        return ""

    def require_auth_user(self) -> str | None:
        uid = self.get_session_user_id()
        if not uid:
            self.send_json(
                {"error": "Please sign in or create an account to continue.", "auth_required": True},
                HTTPStatus.UNAUTHORIZED,
            )
            return None
        return uid

    def _build_cookie_header(self, name: str, value: str, max_age: int) -> tuple[str, str]:
        sec = "; Secure" if self._is_https_request() else ""
        exp_ts = 0 if max_age <= 0 else (time.time() + max_age)
        exp_str = "Thu, 01 Jan 1970 00:00:00 GMT" if max_age <= 0 else formatdate(exp_ts, usegmt=True)
        return ("Set-Cookie", f"{name}={value}; Path=/; HttpOnly; SameSite=Lax; Max-Age={max_age}; Expires={exp_str}{sec}")

    def _session_cookie_header(self, token: str, max_age: int = SESSION_TTL_SEC) -> tuple[str, str]:
        return self._build_cookie_header(SESSION_COOKIE_NAME, token, max_age)

    def _device_cookie_header(self, device_token: str, max_age: int = DEVICE_TTL_SEC) -> tuple[str, str]:
        return self._build_cookie_header(DEVICE_COOKIE_NAME, device_token, max_age)

    def _auth_cookie_headers(self, session_token: str, device_token: str, max_age: int = SESSION_TTL_SEC) -> list[tuple[str, str]]:
        return [
            self._session_cookie_header(session_token, max_age=max_age),
            self._device_cookie_header(device_token, max_age=max_age),
        ]

    def _create_session_row(self, conn: sqlite3.Connection, user_id: str, now: int) -> str:
        raw_token = secrets.token_urlsafe(32)
        conn.execute("DELETE FROM sessions WHERE expires_at <= ?", (now,))
        conn.execute(
            "INSERT INTO sessions (token, user_id, created_at, expires_at) VALUES (?, ?, ?, ?)",
            (hash_session_token(raw_token), user_id, now, now + SESSION_TTL_SEC),
        )
        return raw_token

    @staticmethod
    def _serialize_user_summary(u: sqlite3.Row, passkey_count: int = 0) -> dict[str, Any]:
        return {
            "id": u["id"],
            "username": u["username"],
            "display_name": u["display_name"],
            "email": u["email"] if "email" in u.keys() else "",
            "avatar_color": u["avatar_color"],
            "passkey_count": passkey_count,
        }

    def read_json_body(self) -> dict[str, Any]:
        """Read and parse JSON request body safely."""
        length = int(self.headers.get("Content-Length", "0"))
        if length <= 0:
            return {}
        raw = self.rfile.read(length)
        return json.loads(raw.decode("utf-8"))

    def do_GET(self) -> None:
        parsed = urllib.parse.urlparse(self.path)
        path = parsed.path
        query = urllib.parse.parse_qs(parsed.query)

        if path == "/api/feed":
            self.handle_get_feed(query)
        elif path == "/api/auth/me":
            self.handle_auth_me()
        elif path == "/api/auth/passkeys":
            self.handle_list_passkeys()
        elif path == "/api/channels":
            self.handle_get_channels()
        elif path == "/api/memberships":
            self.handle_get_memberships(query)
        elif path == "/api/profile":
            self.handle_get_profile()
        elif path == "/api/polls":
            self.handle_get_polls()
        elif path == "/api/access-requirements":
            self.send_json(ACCESS_REQUIREMENTS_DATA)
        elif path == "/api/device-info":
            port = self.server.server_address[1] if self.server else int(os.environ.get("PORT", "8765"))
            lan_ip = get_lan_ip()
            self.send_json(
                {
                    "local_url": f"http://127.0.0.1:{port}",
                    "mobile_lan_url": f"http://{lan_ip}:{port}",
                    "pwa_ready": True,
                }
            )
        elif path == "/api/webhooks":
            self.handle_get_webhooks()
        elif path == "/api/ai-bot/feedback":
            self.handle_get_ai_bot_feedback()
        elif path.startswith("/api/videos/") and path.endswith("/comments"):
            video_id = path.split("/")[3]
            self.handle_get_comments(video_id)
        elif path.startswith("/uploads/"):
            self.serve_file(UPLOADS_DIR, path[len("/uploads/") :])
        else:
            rel = "index.html" if path == "/" else path.lstrip("/")
            self.serve_file(STATIC_DIR, rel)

    def do_POST(self) -> None:
        parsed = urllib.parse.urlparse(self.path)
        path = parsed.path

        try:
            if path == "/api/auth/register":
                self.handle_auth_register()
            elif path == "/api/auth/login":
                self.handle_auth_login()
            elif path == "/api/auth/logout":
                self.handle_auth_logout()
            elif path == "/api/auth/change-password":
                self.handle_change_password()
            elif path == "/api/auth/passkey/register/options":
                self.handle_passkey_register_options()
            elif path == "/api/auth/passkey/register/verify":
                self.handle_passkey_register_verify()
            elif path == "/api/auth/passkey/login/options":
                self.handle_passkey_login_options()
            elif path == "/api/auth/passkey/login/verify":
                self.handle_passkey_login_verify()
            elif path == "/api/upload":
                self.handle_file_upload()
            elif path == "/api/videos":
                self.handle_create_video()
            elif path == "/api/feed/signal":
                self.handle_feed_signal()
            elif path == "/api/channels":
                self.handle_add_channel()
            elif path == "/api/channels/sync":
                self.handle_sync_channels()
            elif path.startswith("/api/channels/") and path.endswith("/token"):
                channel_id = path.split("/")[3]
                self.handle_update_channel_token(channel_id)
            elif path.startswith("/api/channels/") and path.endswith("/toggle"):
                channel_id = path.split("/")[3]
                self.handle_toggle_channel_autosync(channel_id)
            elif path == "/api/memberships/subscribe":
                self.handle_subscribe_membership()
            elif path == "/api/memberships/cancel":
                self.handle_cancel_membership()
            elif path == "/api/premium/toggle":
                self.handle_toggle_premium()
            elif path == "/api/profile":
                self.handle_update_profile()
            elif path == "/api/profile/sync-youtube":
                self.handle_sync_profile_youtube()
            elif path.startswith("/api/polls/") and path.endswith("/vote"):
                poll_id = path.split("/")[3]
                self.handle_vote_poll(poll_id)
            elif path == "/api/tiktok/webhook":
                self.handle_webhook_ingest()
            elif path == "/api/ai-bot/feedback":
                self.handle_submit_ai_bot_feedback()
            elif path == "/api/ai-bot/monitor":
                self.handle_run_ai_bot_monitor()
            elif path.startswith("/api/videos/") and path.endswith("/like"):
                video_id = path.split("/")[3]
                self.handle_toggle_like(video_id)
            elif path.startswith("/api/videos/") and path.endswith("/share"):
                video_id = path.split("/")[3]
                self.handle_share_video(video_id)
            elif path.startswith("/api/videos/") and path.endswith("/comments"):
                video_id = path.split("/")[3]
                self.handle_add_comment(video_id)
            elif path.startswith("/api/creators/") and path.endswith("/follow"):
                creator_id = path.split("/")[3]
                self.handle_toggle_follow(creator_id)
            else:
                self.send_json({"error": "Endpoint not found"}, HTTPStatus.NOT_FOUND)
        except json.JSONDecodeError:
            self.send_json({"error": "Invalid JSON body"}, HTTPStatus.BAD_REQUEST)
        except Exception as exc:
            self.send_json({"error": str(exc)}, HTTPStatus.INTERNAL_SERVER_ERROR)

    def do_DELETE(self) -> None:
        parsed = urllib.parse.urlparse(self.path)
        path = parsed.path
        if path.startswith("/api/channels/"):
            if not self.require_auth_user():
                return
            channel_id = path.split("/")[3]
            with get_connection() as conn:
                cur = conn.execute("DELETE FROM channels WHERE id = ?", (channel_id,))
                if cur.rowcount == 0:
                    self.send_json({"error": "Channel not found"}, HTTPStatus.NOT_FOUND)
                    return
            self.send_json({"deleted": True, "id": channel_id})
        elif path.startswith("/api/auth/passkeys/"):
            user_id = self.require_auth_user()
            if not user_id:
                return
            cred_id = urllib.parse.unquote(path.split("/")[4])
            with get_connection() as conn:
                cur = conn.execute(
                    "DELETE FROM webauthn_credentials WHERE credential_id = ? AND user_id = ?",
                    (cred_id, user_id),
                )
                if cur.rowcount == 0:
                    self.send_json({"error": "Passkey not found"}, HTTPStatus.NOT_FOUND)
                    return
            self.send_json({"deleted": True, "credential_id": cred_id})
        else:
            self.send_json({"error": "Endpoint not found"}, HTTPStatus.NOT_FOUND)

    def handle_auth_me(self) -> None:
        self._restored_session_token = ""
        uid = self.get_session_user_id()
        if not uid:
            self.send_json({"authenticated": False, "user": None})
            return
        with get_connection() as conn:
            u = conn.execute("SELECT * FROM users WHERE id = ?", (uid,)).fetchone()
            pk_cnt = (
                conn.execute("SELECT COUNT(*) AS cnt FROM webauthn_credentials WHERE user_id = ?", (uid,)).fetchone()["cnt"]
                if u
                else 0
            )
        if not u:
            self.send_json({"authenticated": False, "user": None})
            return
        device_token = sign_device_token(u)
        extra: list[tuple[str, str]] = []
        restored = getattr(self, "_restored_session_token", "")
        if restored:
            extra = self._auth_cookie_headers(restored, device_token)
        self.send_json(
            {"authenticated": True, "user": self._serialize_user_summary(u, pk_cnt), "device_token": device_token},
            extra_headers=extra,
        )

    def handle_auth_register(self) -> None:
        body = self.read_json_body()
        display_name = (body.get("display_name") or "").strip()
        raw_username = re.sub(r"\s+", "", (body.get("username") or "").strip().lstrip("@"))
        email = (body.get("email") or "").strip().lower()
        password = body.get("password") or ""

        if not display_name:
            self.send_json({"error": "Full / Display Name is required"}, HTTPStatus.BAD_REQUEST)
            return
        if not raw_username or not re.fullmatch(r"[A-Za-z0-9._]{3,30}", raw_username):
            self.send_json(
                {"error": "Username must be 3-30 characters using letters, numbers, dots, or underscores"},
                HTTPStatus.BAD_REQUEST,
            )
            return
        if not email or "@" not in email or "." not in email.split("@", 1)[1]:
            self.send_json({"error": "A valid Email Address is required"}, HTTPStatus.BAD_REQUEST)
            return
        pw_err = validate_strong_password(password)
        if pw_err:
            self.send_json({"error": pw_err}, HTTPStatus.BAD_REQUEST)
            return

        user_id = f"usr_{uuid.uuid4().hex[:10]}"
        now = int(time.time())
        pw_hash = hash_password(password)

        with get_connection() as conn:
            clash = conn.execute(
                "SELECT id FROM users WHERE LOWER(username) = LOWER(?) OR (email != '' AND LOWER(email) = LOWER(?))",
                (raw_username, email),
            ).fetchone()
            if clash:
                self.send_json({"error": "Username or email is already registered"}, HTTPStatus.CONFLICT)
                return

            conn.execute(
                """
                INSERT INTO users (
                    id, open_id, username, display_name, avatar_color, bio,
                    follower_count, following_count, oauth_connected, created_at,
                    email, creator_category, password_hash
                ) VALUES (?, ?, ?, ?, '#25f4ee', '', 0, 0, 0, ?, ?, 'Video Creator', ?)
                """,
                (user_id, f"local_{uuid.uuid4().hex[:10]}", raw_username, display_name, now, email, pw_hash),
            )
            raw_token = self._create_session_row(conn, user_id, now)
            u = conn.execute("SELECT * FROM users WHERE id = ?", (user_id,)).fetchone()

        device_token = sign_device_token(u)
        self.send_json(
            {"authenticated": True, "user": self._serialize_user_summary(u, 0), "device_token": device_token},
            HTTPStatus.CREATED,
            extra_headers=self._auth_cookie_headers(raw_token, device_token),
        )

    def handle_auth_login(self) -> None:
        body = self.read_json_body()
        identifier = (body.get("identifier") or body.get("username") or "").strip().lstrip("@")
        password = body.get("password") or ""
        if not identifier or not password:
            self.send_json({"error": "Username/email and password are required"}, HTTPStatus.BAD_REQUEST)
            return

        now = int(time.time())
        attempt_key = f"{self._get_client_ip()}:{identifier.lower()}"

        with get_connection() as conn:
            att = conn.execute("SELECT * FROM auth_attempts WHERE attempt_key = ?", (attempt_key,)).fetchone()
            if att and att["blocked_until"] > now:
                wait_sec = att["blocked_until"] - now
                self.send_json(
                    {"error": f"Too many failed attempts. Try again in {wait_sec}s or use Face ID / Fingerprint."},
                    HTTPStatus.TOO_MANY_REQUESTS,
                )
                return

            u = conn.execute(
                "SELECT * FROM users WHERE LOWER(username) = LOWER(?) OR (email != '' AND LOWER(email) = LOWER(?))",
                (identifier, identifier),
            ).fetchone()
            valid = bool(u and u["password_hash"] and verify_password(password, u["password_hash"]))
            if not valid:
                prev_count = att["fail_count"] if (att and (now - att["first_fail_at"]) <= LOGIN_WINDOW_SEC) else 0
                first_at = att["first_fail_at"] if (att and prev_count > 0) else now
                new_count = prev_count + 1
                blocked_until = now + LOGIN_LOCK_SEC if new_count >= MAX_LOGIN_FAILURES else 0
                conn.execute(
                    """
                    INSERT INTO auth_attempts (attempt_key, fail_count, first_fail_at, blocked_until)
                    VALUES (?, ?, ?, ?)
                    ON CONFLICT(attempt_key) DO UPDATE SET
                        fail_count = excluded.fail_count,
                        first_fail_at = excluded.first_fail_at,
                        blocked_until = excluded.blocked_until
                    """,
                    (attempt_key, new_count, first_at, blocked_until),
                )
                if not u:
                    self.send_json(
                        {
                            "error": "No account found with that username or email. First time here? Click Create Account below.",
                            "reason": "account_not_found",
                        },
                        HTTPStatus.UNAUTHORIZED,
                    )
                    return
                self.send_json({"error": "Incorrect password. Please try again."}, HTTPStatus.UNAUTHORIZED)
                return

            conn.execute("DELETE FROM auth_attempts WHERE attempt_key = ?", (attempt_key,))
            raw_token = self._create_session_row(conn, u["id"], now)
            pk_cnt = conn.execute(
                "SELECT COUNT(*) AS cnt FROM webauthn_credentials WHERE user_id = ?", (u["id"],)
            ).fetchone()["cnt"]

        device_token = sign_device_token(u)
        self.send_json(
            {"authenticated": True, "user": self._serialize_user_summary(u, pk_cnt), "device_token": device_token},
            HTTPStatus.OK,
            extra_headers=self._auth_cookie_headers(raw_token, device_token),
        )

    def handle_auth_logout(self) -> None:
        token = self.get_session_token()
        dev_tok = self.get_device_token()
        payload = verify_device_token(dev_tok)
        now = int(time.time())
        with get_connection() as conn:
            if token:
                conn.execute("DELETE FROM sessions WHERE token = ?", (hash_session_token(token),))
            if payload and payload.get("jti"):
                conn.execute(
                    "INSERT OR IGNORE INTO revoked_device_tokens (jti, revoked_at) VALUES (?, ?)",
                    (str(payload["jti"]), now),
                )
        self.send_json(
            {"authenticated": False},
            HTTPStatus.OK,
            extra_headers=self._auth_cookie_headers("", "", max_age=0),
        )

    def handle_change_password(self) -> None:
        user_id = self.require_auth_user()
        if not user_id:
            return
        body = self.read_json_body()
        current_pw = body.get("current_password") or ""
        new_pw = body.get("new_password") or ""
        pw_err = validate_strong_password(new_pw)
        if pw_err:
            self.send_json({"error": pw_err}, HTTPStatus.BAD_REQUEST)
            return

        now = int(time.time())
        with get_connection() as conn:
            u = conn.execute("SELECT password_hash FROM users WHERE id = ?", (user_id,)).fetchone()
            if not u or not u["password_hash"] or not verify_password(current_pw, u["password_hash"]):
                self.send_json({"error": "Current password is incorrect"}, HTTPStatus.UNAUTHORIZED)
                return
            conn.execute("UPDATE users SET password_hash = ? WHERE id = ?", (hash_password(new_pw), user_id))
            # Rotate active sessions so any stolen session is invalidated
            conn.execute("DELETE FROM sessions WHERE user_id = ?", (user_id,))
            raw_token = self._create_session_row(conn, user_id, now)
            u_row = conn.execute("SELECT * FROM users WHERE id = ?", (user_id,)).fetchone()

        device_token = sign_device_token(u_row) if u_row else ""
        self.send_json(
            {"changed": True, "device_token": device_token},
            HTTPStatus.OK,
            extra_headers=self._auth_cookie_headers(raw_token, device_token),
        )

    def handle_list_passkeys(self) -> None:
        user_id = self.require_auth_user()
        if not user_id:
            return
        with get_connection() as conn:
            rows = conn.execute(
                "SELECT credential_id, device_label, alg, sign_count, transports_json, created_at, last_used_at FROM webauthn_credentials WHERE user_id = ? ORDER BY created_at DESC",
                (user_id,),
            ).fetchall()
        self.send_json(
            {
                "passkeys": [
                    {
                        "credential_id": r["credential_id"],
                        "device_label": r["device_label"],
                        "sign_count": r["sign_count"],
                        "transports": json.loads(r["transports_json"] or "[]"),
                        "created_at": r["created_at"],
                        "last_used_at": r["last_used_at"],
                    }
                    for r in rows
                ]
            }
        )

    def handle_passkey_register_options(self) -> None:
        user_id = self.require_auth_user()
        if not user_id:
            return
        rp_id = self._get_rp_id()
        now = int(time.time())
        challenge = b64url_encode(secrets.token_bytes(32))

        with get_connection() as conn:
            u = conn.execute("SELECT * FROM users WHERE id = ?", (user_id,)).fetchone()
            if not u:
                self.send_json({"error": "User not found"}, HTTPStatus.NOT_FOUND)
                return
            existing = conn.execute(
                "SELECT credential_id FROM webauthn_credentials WHERE user_id = ?", (user_id,)
            ).fetchall()
            conn.execute("DELETE FROM auth_challenges WHERE expires_at <= ?", (now,))
            conn.execute(
                "INSERT INTO auth_challenges (challenge, purpose, user_id, rp_id, expires_at) VALUES (?, 'register', ?, ?, ?)",
                (challenge, user_id, rp_id, now + AUTH_CHALLENGE_TTL_SEC),
            )

        self.send_json(
            {
                "challenge": challenge,
                "rp": {"name": "CoClip", "id": rp_id},
                "user": {
                    "id": b64url_encode(user_id.encode("utf-8")),
                    "name": u["username"],
                    "displayName": u["display_name"],
                },
                "pubKeyCredParams": [{"type": "public-key", "alg": -7}],
                "timeout": 60000,
                "attestation": "none",
                "excludeCredentials": [
                    {"type": "public-key", "id": r["credential_id"]} for r in existing
                ],
                "authenticatorSelection": {
                    "authenticatorAttachment": "platform",
                    "residentKey": "preferred",
                    "userVerification": "required",
                },
            }
        )

    def handle_passkey_register_verify(self) -> None:
        user_id = self.require_auth_user()
        if not user_id:
            return
        body = self.read_json_body()
        resp = body.get("response") or {}
        client_data_b64 = resp.get("clientDataJSON") or ""
        attestation_b64 = resp.get("attestationObject") or ""
        device_label = (body.get("device_label") or "Face ID / Fingerprint Sensor").strip()[:60]
        transports = resp.get("transports") if isinstance(resp.get("transports"), list) else ["internal"]

        if not client_data_b64 or not attestation_b64:
            self.send_json({"error": "Missing WebAuthn registration payload"}, HTTPStatus.BAD_REQUEST)
            return

        try:
            client_data = json.loads(b64url_decode(client_data_b64).decode("utf-8"))
        except Exception:
            self.send_json({"error": "Invalid clientDataJSON"}, HTTPStatus.BAD_REQUEST)
            return

        if client_data.get("type") != "webauthn.create":
            self.send_json({"error": "Invalid WebAuthn ceremony type"}, HTTPStatus.BAD_REQUEST)
            return

        challenge = client_data.get("challenge") or ""
        rp_id = self._get_rp_id()
        if not self._verify_webauthn_origin(client_data.get("origin") or "", rp_id):
            self.send_json({"error": "Origin mismatch for biometric registration"}, HTTPStatus.FORBIDDEN)
            return

        now = int(time.time())
        with get_connection() as conn:
            ch_row = conn.execute(
                "SELECT * FROM auth_challenges WHERE challenge = ? AND purpose = 'register' AND user_id = ? AND expires_at > ?",
                (challenge, user_id, now),
            ).fetchone()
            if not ch_row:
                self.send_json({"error": "Expired or invalid biometric challenge"}, HTTPStatus.BAD_REQUEST)
                return
            conn.execute("DELETE FROM auth_challenges WHERE challenge = ?", (challenge,))

            try:
                att_obj = cbor_decode(b64url_decode(attestation_b64))
                auth_data = att_obj.get("authData") or b""
                if len(auth_data) < 55:
                    raise ValueError("Truncated authenticatorData")
                expected_rp_hash = hashlib.sha256(ch_row["rp_id"].encode("utf-8")).digest()
                if not hmac.compare_digest(auth_data[:32], expected_rp_hash):
                    raise ValueError("RP ID hash mismatch")
                flags = auth_data[32]
                if not (flags & 0x01) or not (flags & 0x04) or not (flags & 0x40):
                    raise ValueError("Biometric user verification and attested credential required")
                sign_count = struct.unpack(">I", auth_data[33:37])[0]
                cred_id_len = struct.unpack(">H", auth_data[53:55])[0]
                cred_id_bytes = auth_data[55 : 55 + cred_id_len]
                if len(cred_id_bytes) != cred_id_len or cred_id_len == 0:
                    raise ValueError("Invalid credential ID length")
                cose = cbor_decode(auth_data[55 + cred_id_len :])
                if not isinstance(cose, dict) or cose.get(1) != 2 or cose.get(3) != -7 or cose.get(-1) != 1:
                    raise ValueError("Unsupported biometric key algorithm (expected ES256 P-256)")
                pub_x = cose.get(-2)
                pub_y = cose.get(-3)
                if not isinstance(pub_x, bytes) or not isinstance(pub_y, bytes) or len(pub_x) != 32 or len(pub_y) != 32:
                    raise ValueError("Invalid P-256 public key coordinates")
                if not _p256_is_on_curve(int.from_bytes(pub_x, "big"), int.from_bytes(pub_y, "big")):
                    raise ValueError("Public key point is not on P-256 curve")
            except Exception as exc:
                self.send_json({"error": f"Biometric attestation failed: {exc}"}, HTTPStatus.BAD_REQUEST)
                return

            cred_id = b64url_encode(cred_id_bytes)
            conn.execute(
                """
                INSERT INTO webauthn_credentials (
                    credential_id, user_id, device_label, public_key_x, public_key_y,
                    alg, sign_count, transports_json, created_at, last_used_at
                ) VALUES (?, ?, ?, ?, ?, -7, ?, ?, ?, ?)
                ON CONFLICT(credential_id) DO UPDATE SET
                    device_label = excluded.device_label,
                    public_key_x = excluded.public_key_x,
                    public_key_y = excluded.public_key_y,
                    sign_count = excluded.sign_count,
                    last_used_at = excluded.last_used_at
                """,
                (cred_id, user_id, device_label, pub_x, pub_y, sign_count, json.dumps(transports), now, now),
            )

        self.send_json({"registered": True, "credential_id": cred_id, "device_label": device_label}, HTTPStatus.CREATED)

    def handle_passkey_login_options(self) -> None:
        body = self.read_json_body()
        identifier = (body.get("identifier") or "").strip().lstrip("@")
        rp_id = self._get_rp_id()
        now = int(time.time())
        challenge = b64url_encode(secrets.token_bytes(32))
        allow_creds: list[dict[str, Any]] = []
        target_uid = ""

        with get_connection() as conn:
            if identifier:
                u = conn.execute(
                    "SELECT id FROM users WHERE LOWER(username) = LOWER(?) OR (email != '' AND LOWER(email) = LOWER(?))",
                    (identifier, identifier),
                ).fetchone()
                if u:
                    target_uid = u["id"]
                    creds = conn.execute(
                        "SELECT credential_id, transports_json FROM webauthn_credentials WHERE user_id = ?",
                        (target_uid,),
                    ).fetchall()
                    allow_creds = [
                        {"type": "public-key", "id": c["credential_id"], "transports": json.loads(c["transports_json"] or '["internal"]')}
                        for c in creds
                    ]
                    if not allow_creds:
                        self.send_json(
                            {"error": "No Face ID / Fingerprint passkey saved on this account yet. Sign in with password first and enable biometrics in Profile."},
                            HTTPStatus.NOT_FOUND,
                        )
                        return

            conn.execute("DELETE FROM auth_challenges WHERE expires_at <= ?", (now,))
            conn.execute(
                "INSERT INTO auth_challenges (challenge, purpose, user_id, rp_id, expires_at) VALUES (?, 'login', ?, ?, ?)",
                (challenge, target_uid, rp_id, now + AUTH_CHALLENGE_TTL_SEC),
            )

        self.send_json(
            {
                "challenge": challenge,
                "rpId": rp_id,
                "timeout": 60000,
                "userVerification": "required",
                "allowCredentials": allow_creds,
            }
        )

    def handle_passkey_login_verify(self) -> None:
        body = self.read_json_body()
        cred_id = (body.get("id") or body.get("rawId") or "").strip()
        resp = body.get("response") or {}
        client_data_b64 = resp.get("clientDataJSON") or ""
        auth_data_b64 = resp.get("authenticatorData") or ""
        sig_b64 = resp.get("signature") or ""

        if not cred_id or not client_data_b64 or not auth_data_b64 or not sig_b64:
            self.send_json({"error": "Missing WebAuthn login verification payload"}, HTTPStatus.BAD_REQUEST)
            return

        try:
            client_data_bytes = b64url_decode(client_data_b64)
            client_data = json.loads(client_data_bytes.decode("utf-8"))
            auth_data = b64url_decode(auth_data_b64)
            sig_bytes = b64url_decode(sig_b64)
        except Exception:
            self.send_json({"error": "Malformed WebAuthn login payload"}, HTTPStatus.BAD_REQUEST)
            return

        if client_data.get("type") != "webauthn.get":
            self.send_json({"error": "Invalid WebAuthn assertion type"}, HTTPStatus.BAD_REQUEST)
            return

        rp_id = self._get_rp_id()
        if not self._verify_webauthn_origin(client_data.get("origin") or "", rp_id):
            self.send_json({"error": "Origin mismatch during biometric sign-in"}, HTTPStatus.FORBIDDEN)
            return

        challenge = client_data.get("challenge") or ""
        now = int(time.time())

        with get_connection() as conn:
            ch_row = conn.execute(
                "SELECT * FROM auth_challenges WHERE challenge = ? AND purpose = 'login' AND expires_at > ?",
                (challenge, now),
            ).fetchone()
            if not ch_row:
                self.send_json({"error": "Expired or invalid biometric login challenge"}, HTTPStatus.UNAUTHORIZED)
                return
            conn.execute("DELETE FROM auth_challenges WHERE challenge = ?", (challenge,))

            cred = conn.execute(
                "SELECT * FROM webauthn_credentials WHERE credential_id = ?",
                (cred_id,),
            ).fetchone()
            if not cred:
                self.send_json({"error": "Unrecognized Face ID / Fingerprint passkey. Please log in with password and re-link."}, HTTPStatus.UNAUTHORIZED)
                return
            if ch_row["user_id"] and ch_row["user_id"] != cred["user_id"]:
                self.send_json({"error": "Passkey does not match requested account"}, HTTPStatus.UNAUTHORIZED)
                return

            if len(auth_data) < 37:
                self.send_json({"error": "Truncated authenticatorData"}, HTTPStatus.BAD_REQUEST)
                return
            expected_rp_hash = hashlib.sha256(ch_row["rp_id"].encode("utf-8")).digest()
            if not hmac.compare_digest(auth_data[:32], expected_rp_hash):
                self.send_json({"error": "RP ID mismatch"}, HTTPStatus.UNAUTHORIZED)
                return
            flags = auth_data[32]
            if (flags & 0x05) != 0x05:
                self.send_json({"error": "Device biometric verification failed (UV required)"}, HTTPStatus.UNAUTHORIZED)
                return

            new_count = struct.unpack(">I", auth_data[33:37])[0]
            old_count = int(cred["sign_count"])
            if old_count > 0 and new_count <= old_count:
                self.send_json({"error": "Security alert: passkey counter replay detected"}, HTTPStatus.UNAUTHORIZED)
                return

            signed_payload = auth_data + hashlib.sha256(client_data_bytes).digest()
            if not verify_p256_signature(cred["public_key_x"], cred["public_key_y"], sig_bytes, signed_payload):
                self.send_json({"error": "Invalid biometric signature"}, HTTPStatus.UNAUTHORIZED)
                return

            conn.execute(
                "UPDATE webauthn_credentials SET sign_count = ?, last_used_at = ? WHERE credential_id = ?",
                (new_count, now, cred_id),
            )
            u = conn.execute("SELECT * FROM users WHERE id = ?", (cred["user_id"],)).fetchone()
            if not u:
                self.send_json({"error": "User not found"}, HTTPStatus.NOT_FOUND)
                return
            raw_token = self._create_session_row(conn, u["id"], now)
            pk_cnt = conn.execute(
                "SELECT COUNT(*) AS cnt FROM webauthn_credentials WHERE user_id = ?", (u["id"],)
            ).fetchone()["cnt"]

        device_token = sign_device_token(u)
        self.send_json(
            {"authenticated": True, "user": self._serialize_user_summary(u, pk_cnt), "device_token": device_token},
            HTTPStatus.OK,
            extra_headers=self._auth_cookie_headers(raw_token, device_token),
        )

    def handle_get_feed(self, query: dict[str, list[str]]) -> None:
        viewer_id = self.get_session_user_id()
        tab = query.get("tab", ["for_you"])[0]
        platform = query.get("platform", ["all"])[0].strip().lower()
        search = query.get("q", [""])[0].strip().lower()

        sql = """
            SELECT
                v.*,
                u.open_id, u.username, u.display_name, u.avatar_color,
                u.follower_count, u.oauth_connected,
                (
                    SELECT m.tier_code FROM memberships m
                    WHERE m.creator_id = u.id AND m.user_id = ? AND m.status = 'active'
                    LIMIT 1
                ) AS member_tier,
                EXISTS(
                    SELECT 1 FROM likes l
                    WHERE l.video_id = v.id AND l.user_id = ?
                ) AS is_liked,
                EXISTS(
                    SELECT 1 FROM follows f
                    WHERE f.creator_id = u.id AND f.follower_id = ?
                ) AS is_following
            FROM videos v
            JOIN users u ON u.id = v.creator_id
            WHERE 1 = 1
        """
        params: list[Any] = [viewer_id, viewer_id, viewer_id]

        if tab == "following":
            sql += """
                AND EXISTS(
                    SELECT 1 FROM follows f
                    WHERE f.creator_id = u.id AND f.follower_id = ?
                )
            """
            params.append(viewer_id)

        if platform and platform != "all":
            if platform == "uploaded":
                sql += " AND v.source_type = 'uploaded_video'"
            elif platform == "exclusive":
                sql += " AND v.is_exclusive = 1"
            else:
                sql += " AND v.platform = ?"
                params.append(platform)

        if search:
            sql += """
                AND (
                    LOWER(v.title) LIKE ?
                    OR LOWER(v.description) LIKE ?
                    OR LOWER(v.hashtags) LIKE ?
                    OR LOWER(u.username) LIKE ?
                )
            """
            like_term = f"%{search}%"
            params.extend([like_term, like_term, like_term, like_term])

        sql += " ORDER BY v.created_at DESC"

        with get_connection() as conn:
            rows = conn.execute(sql, params).fetchall()
            prem_row = conn.execute("SELECT active FROM platform_premium WHERE user_id = ?", (viewer_id,)).fetchone() if viewer_id else None
            premium_active = bool(prem_row["active"]) if prem_row else False
            interests = (
                {
                    r["feature_key"]: float(r["score"])
                    for r in conn.execute(
                        "SELECT feature_key, score FROM user_interests WHERE user_id = ?",
                        (viewer_id,),
                    ).fetchall()
                }
                if viewer_id
                else {}
            )
            watch_map = (
                {
                    r["video_id"]: r
                    for r in conn.execute(
                        "SELECT video_id, watch_sec, skipped, last_seen_at FROM watch_history WHERE user_id = ?",
                        (viewer_id,),
                    ).fetchall()
                }
                if viewer_id
                else {}
            )
            creators = conn.execute(
                """
                SELECT id, username, display_name, avatar_color, follower_count, oauth_connected,
                    (
                        SELECT m.tier_code FROM memberships m
                        WHERE m.creator_id = users.id AND m.user_id = ? AND m.status = 'active'
                        LIMIT 1
                    ) AS member_tier,
                    EXISTS(
                        SELECT 1 FROM follows f WHERE f.creator_id = users.id AND f.follower_id = ?
                    ) AS is_following
                FROM users
                WHERE id != ?
                ORDER BY follower_count DESC
                """,
                (viewer_id, viewer_id, viewer_id),
            ).fetchall()

        now = int(time.time())
        scored_rows: list[tuple[float, sqlite3.Row]] = []
        for r in rows:
            s = _score_video_for_user(r, interests, watch_map, now)
            scored_rows.append((s, r))

        if tab == "for_you" and not search:
            scored_rows.sort(key=lambda item: (item[0], item[1]["created_at"]), reverse=True)

        self.send_json(
            {
                "videos": [serialize_video(r, algo_score=s, viewer_id=viewer_id) for s, r in scored_rows],
                "premium_active": premium_active,
                "creators": [
                    {
                        "id": c["id"],
                        "username": c["username"],
                        "display_name": c["display_name"],
                        "avatar_color": c["avatar_color"],
                        "follower_count": c["follower_count"],
                        "oauth_connected": bool(c["oauth_connected"]),
                        "is_following": bool(c["is_following"]),
                        "member_tier": c["member_tier"] or "free",
                    }
                    for c in creators
                ],
            }
        )

    def handle_file_upload(self) -> None:
        """Save an uploaded binary video file to uploads/ and return its local URL."""
        if not self.require_auth_user():
            return
        length = int(self.headers.get("Content-Length", "0"))
        if length <= 0 or length > 100 * 1024 * 1024:
            self.send_json({"error": "File size must be between 1 byte and 100 MB"}, HTTPStatus.BAD_REQUEST)
            return

        orig_name = self.headers.get("X-Filename", "upload.mp4")
        safe_name = sanitize_filename(orig_name)
        ext = Path(safe_name).suffix.lower()
        if ext not in {".mp4", ".webm", ".mov", ".m4v"}:
            self.send_json({"error": "Supported formats: .mp4, .webm, .mov, .m4v"}, HTTPStatus.BAD_REQUEST)
            return

        unique_name = f"{uuid.uuid4().hex[:10]}_{safe_name}"
        target = (UPLOADS_DIR / unique_name).resolve()
        if target.parent != UPLOADS_DIR.resolve():
            self.send_json({"error": "Invalid upload path"}, HTTPStatus.BAD_REQUEST)
            return

        data = self.rfile.read(length)
        target.write_bytes(data)
        self.send_json({"video_url": f"/uploads/{unique_name}"}, HTTPStatus.CREATED)

    def handle_create_video(self) -> None:
        """Create a new video post (uploaded file, demo reel, or embedded social URL)."""
        user_id = self.require_auth_user()
        if not user_id:
            return
        body = self.read_json_body()
        title = (body.get("title") or "").strip()
        if not title:
            self.send_json({"error": "Title is required"}, HTTPStatus.BAD_REQUEST)
            return

        creator_id = body.get("creator_id") or user_id
        video_url = (body.get("video_url") or "").strip()
        source_url = (body.get("source_url") or "").strip()

        platform = "tiktok"
        external_id = ""
        embed_link = (body.get("embed_link") or "").strip()
        custom_share_url = ""

        if video_url:
            source_type = "uploaded_video"
            platform = "uploaded"
        elif source_url:
            meta = parse_platform_url(source_url)
            source_type = "embed"
            platform = meta["platform"]
            external_id = meta["external_id"]
            embed_link = meta["embed_link"]
            custom_share_url = meta["share_url"]
        else:
            source_type = "demo_reel"

        video_id = f"vid_{uuid.uuid4().hex[:8]}"
        now = int(time.time())

        with get_connection() as conn:
            creator = conn.execute("SELECT id, username FROM users WHERE id = ?", (creator_id,)).fetchone()
            if not creator:
                self.send_json({"error": "Creator not found"}, HTTPStatus.NOT_FOUND)
                return

            required_tier = (body.get("required_tier") or "free").strip().lower()
            if required_tier not in {"free", "supporter", "vip"}:
                required_tier = "free"
            is_exclusive = 1 if required_tier != "free" else 0

            share_url = custom_share_url or f"https://www.tiktok.com/@{creator['username']}/video/{video_id}"
            raw_desc = (body.get("description") or "").strip()
            raw_music = (body.get("music_title") or "").strip()
            if not raw_music:
                raw_music = (
                    extract_youtube_sound_title(raw_desc, creator["username"], title)
                    if platform == "youtube"
                    else "Original Sound"
                )
            conn.execute(
                """
                INSERT INTO videos (
                    id, creator_id, title, description, hashtags, music_title,
                    source_type, platform, external_id, video_url, embed_link, share_url, theme_palette,
                    duration_sec, is_exclusive, required_tier, like_count, comment_count, share_count, view_count, created_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 0, 0, 0, 1, ?)
                """,
                (
                    video_id,
                    creator_id,
                    title,
                    raw_desc,
                    (body.get("hashtags") or f"#{platform} #fyp").strip(),
                    raw_music,
                    source_type,
                    platform,
                    external_id,
                    video_url,
                    embed_link,
                    share_url,
                    body.get("theme_palette") or "#fe2c55,#25f4ee",
                    int(body.get("duration_sec") or 15),
                    is_exclusive,
                    required_tier,
                    now,
                ),
            )
            row = self._fetch_video_row(conn, video_id, user_id)

        self.send_json({"video": serialize_video(row, viewer_id=user_id)}, HTTPStatus.CREATED)

    def handle_get_channels(self) -> None:
        with get_connection() as conn:
            rows = conn.execute("SELECT * FROM channels ORDER BY created_at DESC").fetchall()
        self.send_json({"channels": [serialize_channel(r) for r in rows]})

    def handle_add_channel(self) -> None:
        if not self.require_auth_user():
            return
        body = self.read_json_body()
        platform = (body.get("platform") or "youtube").strip().lower()
        raw_ref = (body.get("channel_ref") or "").strip()
        access_token = (body.get("access_token") or "").strip()
        if platform not in {"youtube", "facebook", "instagram", "tiktok"}:
            self.send_json({"error": "Supported platforms: youtube, facebook, instagram, tiktok"}, HTTPStatus.BAD_REQUEST)
            return
        if not raw_ref and not (platform == "tiktok" and access_token):
            self.send_json({"error": "Page/Channel handle, ID, or URL is required"}, HTTPStatus.BAD_REQUEST)
            return

        if platform == "youtube":
            try:
                channel_ref = resolve_youtube_channel_id(raw_ref)
            except Exception as exc:
                self.send_json({"error": str(exc)}, HTTPStatus.BAD_REQUEST)
                return
            feed_url = f"https://www.youtube.com/feeds/videos.xml?channel_id={channel_ref}"
            sync_mode = "live_rss"
        else:
            channel_ref = raw_ref.strip("/").split("/")[-1] or raw_ref or f"{platform}_authorized"
            feed_url = raw_ref if raw_ref.startswith("http") else f"https://www.{platform}.com/{channel_ref.lstrip('@')}"
            sync_mode = "live_api" if access_token else "demo_preview"

        row_id = f"chn_{uuid.uuid4().hex[:8]}"
        now = int(time.time())
        handle = (body.get("channel_handle") or raw_ref or f"@{platform}_page").strip()

        with get_connection() as conn:
            existing = conn.execute(
                "SELECT * FROM channels WHERE platform = ? AND channel_ref = ?",
                (platform, channel_ref),
            ).fetchone()
            if existing:
                if access_token:
                    conn.execute(
                        "UPDATE channels SET access_token = ?, sync_mode = 'live_api' WHERE id = ?",
                        (access_token, existing["id"]),
                    )
                channel_row = conn.execute("SELECT * FROM channels WHERE id = ?", (existing["id"],)).fetchone()
            else:
                conn.execute(
                    """
                    INSERT INTO channels (
                        id, platform, channel_handle, channel_ref, feed_url,
                        access_token, sync_mode, auto_sync, last_error, last_synced_at, created_at
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, 1, '', 0, ?)
                    """,
                    (row_id, platform, handle, channel_ref, feed_url, access_token, sync_mode, now),
                )
                channel_row = conn.execute("SELECT * FROM channels WHERE id = ?", (row_id,)).fetchone()

            try:
                imported = sync_channel_row(conn, channel_row, allow_demo_sync=(sync_mode == "demo_preview"))
            except Exception as exc:
                conn.execute("UPDATE channels SET last_error = ? WHERE id = ?", (str(exc), channel_row["id"]))
                self.send_json({"error": f"Page saved, but sync failed: {exc}"}, HTTPStatus.BAD_GATEWAY)
                return

            updated = conn.execute("SELECT * FROM channels WHERE id = ?", (channel_row["id"],)).fetchone()

        self.send_json({"channel": serialize_channel(updated), "imported_count": imported}, HTTPStatus.CREATED)

    def handle_update_channel_token(self, channel_id: str) -> None:
        if not self.require_auth_user():
            return
        body = self.read_json_body()
        token = (body.get("access_token") or "").strip()
        if not token:
            self.send_json({"error": "access_token is required"}, HTTPStatus.BAD_REQUEST)
            return
        with get_connection() as conn:
            cur = conn.execute(
                "UPDATE channels SET access_token = ?, sync_mode = 'live_api', last_error = '' WHERE id = ?",
                (token, channel_id),
            )
            if cur.rowcount == 0:
                self.send_json({"error": "Channel not found"}, HTTPStatus.NOT_FOUND)
                return
            row = conn.execute("SELECT * FROM channels WHERE id = ?", (channel_id,)).fetchone()
        self.send_json({"channel": serialize_channel(row)})

    def handle_toggle_channel_autosync(self, channel_id: str) -> None:
        if not self.require_auth_user():
            return
        with get_connection() as conn:
            row = conn.execute("SELECT * FROM channels WHERE id = ?", (channel_id,)).fetchone()
            if not row:
                self.send_json({"error": "Channel not found"}, HTTPStatus.NOT_FOUND)
                return
            new_val = 0 if row["auto_sync"] else 1
            conn.execute("UPDATE channels SET auto_sync = ? WHERE id = ?", (new_val, channel_id))
            updated = conn.execute("SELECT * FROM channels WHERE id = ?", (channel_id,)).fetchone()
        self.send_json({"channel": serialize_channel(updated)})

    def handle_sync_channels(self) -> None:
        if not self.require_auth_user():
            return
        body = self.read_json_body()
        target_id = body.get("channel_id")
        allow_demo = bool(body.get("allow_demo", False))
        total_imported = 0
        errors: list[str] = []

        with get_connection() as conn:
            if target_id:
                rows = conn.execute("SELECT * FROM channels WHERE id = ?", (target_id,)).fetchall()
            else:
                rows = conn.execute("SELECT * FROM channels WHERE auto_sync = 1").fetchall()

            for ch in rows:
                try:
                    total_imported += sync_channel_row(conn, ch, allow_demo_sync=allow_demo or bool(target_id))
                except Exception as exc:
                    conn.execute("UPDATE channels SET last_error = ? WHERE id = ?", (str(exc), ch["id"]))
                    errors.append(f"{ch['platform']}:{ch['channel_handle']}: {exc}")

        self.send_json({"imported_count": total_imported, "errors": errors})

    def handle_get_memberships(self, query: dict[str, list[str]]) -> None:
        viewer_id = self.get_session_user_id()
        creator_filter = query.get("creator_id", [""])[0].strip()
        with get_connection() as conn:
            plan_sql = """
                SELECT mp.*, u.username, u.display_name, u.avatar_color, u.bio
                FROM membership_plans mp
                JOIN users u ON u.id = mp.creator_id
            """
            params: list[Any] = []
            if creator_filter:
                plan_sql += " WHERE mp.creator_id = ?"
                params.append(creator_filter)
            plan_sql += " ORDER BY u.follower_count DESC, mp.price_monthly_cents ASC"
            plan_rows = conn.execute(plan_sql, params).fetchall()

            active_rows = (
                conn.execute(
                    """
                    SELECT m.*, mp.name AS plan_name, mp.price_monthly_cents, mp.badge_label, mp.perks_json, mp.emojis_json,
                           u.username, u.display_name, u.avatar_color
                    FROM memberships m
                    JOIN membership_plans mp ON mp.id = m.plan_id
                    JOIN users u ON u.id = m.creator_id
                    WHERE m.user_id = ? AND m.status = 'active'
                    ORDER BY m.started_at DESC
                    """,
                    (viewer_id,),
                ).fetchall()
                if viewer_id
                else []
            )

            prem_row = (
                conn.execute("SELECT active FROM platform_premium WHERE user_id = ?", (viewer_id,)).fetchone()
                if viewer_id
                else None
            )
            premium_active = bool(prem_row["active"]) if prem_row else False

        plans = [
            {
                "id": p["id"],
                "creator_id": p["creator_id"],
                "username": p["username"],
                "display_name": p["display_name"],
                "avatar_color": p["avatar_color"],
                "bio": p["bio"],
                "tier_code": p["tier_code"],
                "name": p["name"],
                "price_monthly_cents": p["price_monthly_cents"],
                "badge_label": p["badge_label"],
                "perks": json.loads(p["perks_json"]),
                "custom_emojis": json.loads(p["emojis_json"]) if "emojis_json" in p.keys() else ["🔥", "✨", "🎬", "⚡"],
            }
            for p in plan_rows
        ]
        active = [
            {
                "creator_id": a["creator_id"],
                "username": a["username"],
                "display_name": a["display_name"],
                "avatar_color": a["avatar_color"],
                "plan_id": a["plan_id"],
                "plan_name": a["plan_name"],
                "tier_code": a["tier_code"],
                "price_monthly_cents": a["price_monthly_cents"],
                "badge_label": a["badge_label"],
                "perks": json.loads(a["perks_json"]),
                "custom_emojis": json.loads(a["emojis_json"]) if "emojis_json" in a.keys() else ["🔥", "✨", "🎬", "⚡"],
                "started_at": a["started_at"],
            }
            for a in active_rows
        ]
        self.send_json(
            {
                "plans": plans,
                "active_memberships": active,
                "platform_premium": {
                    "active": premium_active,
                    "name": "CoClip Premium",
                    "price_monthly_cents": 1199,
                    "perks": [
                        "Ad-free feed across all creators & channels",
                        "Offline video downloads for accessible clips",
                        "Picture-in-Picture & background playback",
                        "⚡ Premium badge in comments",
                    ],
                },
            }
        )

    def handle_toggle_premium(self) -> None:
        user_id = self.require_auth_user()
        if not user_id:
            return
        now = int(time.time())
        with get_connection() as conn:
            row = conn.execute("SELECT active FROM platform_premium WHERE user_id = ?", (user_id,)).fetchone()
            new_state = 0 if (row and row["active"]) else 1
            conn.execute(
                """
                INSERT INTO platform_premium (user_id, active, updated_at)
                VALUES (?, ?, ?)
                ON CONFLICT(user_id) DO UPDATE SET active = excluded.active, updated_at = excluded.updated_at
                """,
                (user_id, new_state, now),
            )
        self.send_json({"active": bool(new_state)})

    def handle_get_profile(self) -> None:
        user_id = self.require_auth_user()
        if not user_id:
            return
        with get_connection() as conn:
            u = conn.execute("SELECT * FROM users WHERE id = ?", (user_id,)).fetchone()
            if not u:
                self.send_json({"error": "User not found"}, HTTPStatus.NOT_FOUND)
                return
            following_cnt = conn.execute(
                "SELECT COUNT(*) AS cnt FROM follows WHERE follower_id = ?", (user_id,)
            ).fetchone()["cnt"]
            memberships_cnt = conn.execute(
                "SELECT COUNT(*) AS cnt FROM memberships WHERE user_id = ? AND status = 'active'",
                (user_id,),
            ).fetchone()["cnt"]
            prem = conn.execute("SELECT active FROM platform_premium WHERE user_id = ?", (user_id,)).fetchone()
            my_videos = conn.execute(
                """
                SELECT
                    v.*,
                    u.open_id, u.username, u.display_name, u.avatar_color,
                    u.follower_count, u.oauth_connected,
                    'vip' AS member_tier,
                    EXISTS(SELECT 1 FROM likes l WHERE l.video_id = v.id AND l.user_id = ?) AS is_liked,
                    0 AS is_following
                FROM videos v
                JOIN users u ON u.id = v.creator_id
                WHERE v.creator_id = ?
                ORDER BY v.created_at DESC
                """,
                (user_id, user_id),
            ).fetchall()

        self.send_json(
            {
                "profile": {
                    "id": u["id"],
                    "username": u["username"],
                    "display_name": u["display_name"],
                    "email": u["email"] if "email" in u.keys() else "",
                    "phone": u["phone"] if "phone" in u.keys() else "",
                    "website": u["website"] if "website" in u.keys() else "",
                    "location": u["location"] if "location" in u.keys() else "",
                    "creator_category": u["creator_category"] if "creator_category" in u.keys() else "",
                    "youtube_channel_ref": u["youtube_channel_ref"] if "youtube_channel_ref" in u.keys() else "",
                    "youtube_channel_id": u["youtube_channel_id"] if "youtube_channel_id" in u.keys() else "",
                    "bio": u["bio"],
                    "avatar_color": u["avatar_color"],
                    "follower_count": u["follower_count"],
                    "following_count": following_cnt,
                    "active_memberships_count": memberships_cnt,
                    "premium_active": bool(prem["active"]) if prem else False,
                    "video_count": len(my_videos),
                },
                "videos": [serialize_video(r, viewer_id=user_id) for r in my_videos],
            }
        )

    def handle_update_profile(self) -> None:
        user_id = self.require_auth_user()
        if not user_id:
            return
        body = self.read_json_body()
        display_name = (body.get("display_name") or "").strip()
        raw_username = (body.get("username") or "").strip().lstrip("@")
        email = (body.get("email") or "").strip()

        if not display_name:
            self.send_json({"error": "Full / Display Name is required"}, HTTPStatus.BAD_REQUEST)
            return
        if not raw_username or not re.fullmatch(r"[A-Za-z0-9._]{3,30}", raw_username):
            self.send_json(
                {"error": "Username must be 3-30 characters using letters, numbers, dots, or underscores"},
                HTTPStatus.BAD_REQUEST,
            )
            return
        if not email or "@" not in email or "." not in email.split("@", 1)[1]:
            self.send_json({"error": "A valid Email Address is required"}, HTTPStatus.BAD_REQUEST)
            return

        phone = (body.get("phone") or "").strip()[:30]
        website = (body.get("website") or "").strip()[:200]
        location = (body.get("location") or "").strip()[:80]
        creator_category = (body.get("creator_category") or "Video Creator").strip()[:60]
        youtube_channel_ref = (body.get("youtube_channel_ref") or "").strip()[:200]
        yt_id_match = re.search(r"(UC[A-Za-z0-9_-]{20,})", youtube_channel_ref)
        youtube_channel_id = yt_id_match.group(1) if yt_id_match else ""
        bio = (body.get("bio") or "").strip()[:240]
        avatar_color = (body.get("avatar_color") or "#25f4ee").strip()
        if not re.fullmatch(r"#[0-9A-Fa-f]{6}", avatar_color):
            avatar_color = "#25f4ee"

        with get_connection() as conn:
            clash = conn.execute(
                "SELECT id FROM users WHERE LOWER(username) = LOWER(?) AND id != ?",
                (raw_username, user_id),
            ).fetchone()
            if clash:
                self.send_json({"error": "That username is already taken"}, HTTPStatus.CONFLICT)
                return

            conn.execute(
                """
                UPDATE users
                SET display_name = ?, username = ?, email = ?, phone = ?,
                    website = ?, location = ?, creator_category = ?,
                    youtube_channel_ref = ?, youtube_channel_id = CASE WHEN ? != '' THEN ? ELSE youtube_channel_id END,
                    bio = ?, avatar_color = ?
                WHERE id = ?
                """,
                (
                    display_name,
                    raw_username,
                    email,
                    phone,
                    website,
                    location,
                    creator_category,
                    youtube_channel_ref,
                    youtube_channel_id,
                    youtube_channel_id,
                    bio,
                    avatar_color,
                    user_id,
                ),
            )
        self.handle_get_profile()

    def handle_sync_profile_youtube(self) -> None:
        """Link and sync a user's YouTube channel directly into their own CoClip profile."""
        user_id = self.require_auth_user()
        if not user_id:
            return
        body = self.read_json_body()
        raw_ref = (body.get("youtube_channel_ref") or "").strip()[:200]

        with get_connection() as conn:
            u = conn.execute("SELECT * FROM users WHERE id = ?", (user_id,)).fetchone()
            if not u:
                self.send_json({"error": "User not found"}, HTTPStatus.NOT_FOUND)
                return
            if not raw_ref:
                raw_ref = (u["youtube_channel_ref"] or "").strip() if "youtube_channel_ref" in u.keys() else ""
            if not raw_ref:
                self.send_json(
                    {"error": "Enter your YouTube @handle, channel URL, or UC... channel ID first"},
                    HTTPStatus.BAD_REQUEST,
                )
                return

        try:
            channel_id = resolve_youtube_channel_id(raw_ref)
            channel_title, entries = fetch_youtube_rss_entries(channel_id)
        except Exception as exc:
            self.send_json({"error": f"YouTube profile sync failed: {exc}"}, HTTPStatus.BAD_REQUEST)
            return

        with get_connection() as conn:
            conn.execute(
                "UPDATE users SET youtube_channel_ref = ?, youtube_channel_id = ? WHERE id = ?",
                (raw_ref, channel_id, user_id),
            )
            synced_count = _insert_synced_videos(
                conn,
                "youtube",
                channel_title,
                entries,
                source_type="embed",
                creator_id=user_id,
            )

        self.send_json(
            {
                "synced_count": synced_count,
                "channel_title": channel_title,
                "youtube_channel_ref": raw_ref,
                "youtube_channel_id": channel_id,
            }
        )

    def handle_get_polls(self) -> None:
        viewer_id = self.get_session_user_id()
        with get_connection() as conn:
            rows = conn.execute(
                """
                SELECT p.*, u.username, u.display_name, u.avatar_color,
                    (SELECT m.tier_code FROM memberships m WHERE m.creator_id = p.creator_id AND m.user_id = ? AND m.status = 'active' LIMIT 1) AS member_tier,
                    (SELECT pv.option_idx FROM poll_votes pv WHERE pv.poll_id = p.id AND pv.user_id = ?) AS user_vote
                FROM community_polls p
                JOIN users u ON u.id = p.creator_id
                ORDER BY p.created_at DESC
                """,
                (viewer_id, viewer_id),
            ).fetchall()

            polls = []
            for p in rows:
                options = json.loads(p["options_json"])
                counts_rows = conn.execute(
                    "SELECT option_idx, COUNT(*) AS cnt FROM poll_votes WHERE poll_id = ? GROUP BY option_idx",
                    (p["id"],),
                ).fetchall()
                counts = {r["option_idx"]: r["cnt"] for r in counts_rows}
                total_votes = sum(counts.values())
                is_locked = bool(p["members_only"]) and not bool(p["member_tier"])
                polls.append(
                    {
                        "id": p["id"],
                        "creator_id": p["creator_id"],
                        "username": p["username"],
                        "display_name": p["display_name"],
                        "avatar_color": p["avatar_color"],
                        "question": p["question"],
                        "members_only": bool(p["members_only"]),
                        "locked": is_locked,
                        "user_vote": p["user_vote"],
                        "total_votes": total_votes,
                        "options": [
                            {"index": i, "label": opt, "votes": counts.get(i, 0)}
                            for i, opt in enumerate(options)
                        ],
                    }
                )
        self.send_json({"polls": polls})

    def handle_vote_poll(self, poll_id: str) -> None:
        user_id = self.require_auth_user()
        if not user_id:
            return
        body = self.read_json_body()
        if "option_idx" not in body:
            self.send_json({"error": "option_idx is required"}, HTTPStatus.BAD_REQUEST)
            return
        opt_idx = int(body["option_idx"])

        with get_connection() as conn:
            poll = conn.execute("SELECT * FROM community_polls WHERE id = ?", (poll_id,)).fetchone()
            if not poll:
                self.send_json({"error": "Poll not found"}, HTTPStatus.NOT_FOUND)
                return
            options = json.loads(poll["options_json"])
            if opt_idx < 0 or opt_idx >= len(options):
                self.send_json({"error": "Invalid option index"}, HTTPStatus.BAD_REQUEST)
                return
            if poll["members_only"]:
                mem = conn.execute(
                    "SELECT 1 FROM memberships WHERE user_id = ? AND creator_id = ? AND status = 'active'",
                    (user_id, poll["creator_id"]),
                ).fetchone()
                if not mem:
                    self.send_json({"error": "Join this creator's membership to vote on members-only polls."}, HTTPStatus.FORBIDDEN)
                    return
            conn.execute(
                """
                INSERT INTO poll_votes (poll_id, user_id, option_idx, created_at)
                VALUES (?, ?, ?, ?)
                ON CONFLICT(poll_id, user_id) DO UPDATE SET option_idx = excluded.option_idx, created_at = excluded.created_at
                """,
                (poll_id, user_id, opt_idx, int(time.time())),
            )
        self.send_json({"voted": True, "poll_id": poll_id, "option_idx": opt_idx})

    def handle_subscribe_membership(self) -> None:
        user_id = self.require_auth_user()
        if not user_id:
            return
        body = self.read_json_body()
        plan_id = (body.get("plan_id") or "").strip()
        if not plan_id:
            self.send_json({"error": "plan_id is required"}, HTTPStatus.BAD_REQUEST)
            return

        now = int(time.time())
        with get_connection() as conn:
            plan = conn.execute("SELECT * FROM membership_plans WHERE id = ?", (plan_id,)).fetchone()
            if not plan:
                self.send_json({"error": "Membership plan not found"}, HTTPStatus.NOT_FOUND)
                return

            conn.execute(
                """
                INSERT INTO memberships (user_id, creator_id, plan_id, tier_code, status, started_at)
                VALUES (?, ?, ?, ?, 'active', ?)
                ON CONFLICT(user_id, creator_id) DO UPDATE SET
                    plan_id = excluded.plan_id,
                    tier_code = excluded.tier_code,
                    status = 'active',
                    started_at = excluded.started_at
                """,
                (user_id, plan["creator_id"], plan["id"], plan["tier_code"], now),
            )
            unlocked = conn.execute(
                "SELECT COUNT(*) AS cnt FROM videos WHERE creator_id = ? AND is_exclusive = 1",
                (plan["creator_id"],),
            ).fetchone()["cnt"]

        self.send_json(
            {
                "subscribed": True,
                "creator_id": plan["creator_id"],
                "plan_id": plan["id"],
                "plan_name": plan["name"],
                "tier_code": plan["tier_code"],
                "unlocked_videos_count": unlocked,
            }
        )

    def handle_cancel_membership(self) -> None:
        user_id = self.require_auth_user()
        if not user_id:
            return
        body = self.read_json_body()
        creator_id = (body.get("creator_id") or "").strip()
        if not creator_id:
            self.send_json({"error": "creator_id is required"}, HTTPStatus.BAD_REQUEST)
            return

        with get_connection() as conn:
            cur = conn.execute(
                "DELETE FROM memberships WHERE user_id = ? AND creator_id = ?",
                (user_id, creator_id),
            )
            if cur.rowcount == 0:
                self.send_json({"error": "Active membership not found"}, HTTPStatus.NOT_FOUND)
                return

        self.send_json({"cancelled": True, "creator_id": creator_id})

    def handle_webhook_ingest(self) -> None:
        """
        Simulate receiving a TikTok Webhook / Display API sync notification.
        Demonstrates idempotent webhook handling + immediate HTTP 200 ingestion.
        """
        body = self.read_json_body()
        event_id = body.get("event_id") or f"evt_{uuid.uuid4().hex[:10]}"
        creator_id = body.get("creator_id") or "creator_1"
        title = (body.get("title") or "New TikTok Upload (Webhook Synced)").strip()
        description = (body.get("description") or "Automatically published via TikTok Display API v2 + Webhook trigger.").strip()
        hashtags = (body.get("hashtags") or "#autosync #tiktokapi #live").strip()
        now = int(time.time())

        with get_connection() as conn:
            duplicate = conn.execute("SELECT id FROM webhook_events WHERE id = ?", (event_id,)).fetchone()
            if duplicate:
                self.send_json({"status": "already_processed", "event_id": event_id})
                return

            creator = conn.execute("SELECT id, username FROM users WHERE id = ?", (creator_id,)).fetchone()
            if not creator:
                self.send_json({"error": "Creator not found"}, HTTPStatus.NOT_FOUND)
                return

            video_id = f"vid_{uuid.uuid4().hex[:8]}"
            conn.execute(
                """
                INSERT INTO videos (
                    id, creator_id, title, description, hashtags, music_title,
                    source_type, video_url, embed_link, share_url, theme_palette,
                    duration_sec, like_count, comment_count, share_count, view_count, created_at
                ) VALUES (?, ?, ?, ?, ?, ?, 'demo_reel', '', ?, ?, '#00f2ea,#ff0050', 12, 0, 0, 0, 1, ?)
                """,
                (
                    video_id,
                    creator_id,
                    title,
                    description,
                    hashtags,
                    f"Synced Sound - @{creator['username']}",
                    f"https://www.tiktok.com/embed/v2/{video_id}",
                    f"https://www.tiktok.com/@{creator['username']}/video/{video_id}",
                    now,
                ),
            )
            conn.execute(
                "INSERT INTO webhook_events (id, event_type, payload_json, status, received_at) VALUES (?, ?, ?, ?, ?)",
                (
                    event_id,
                    "video.publish.sync",
                    json.dumps({"event_id": event_id, "creator_id": creator_id, "video_id": video_id, "title": title}),
                    "processed",
                    now,
                ),
            )
            row = self._fetch_video_row(conn, video_id)

        self.send_json({"status": "processed", "event_id": event_id, "video": serialize_video(row)}, HTTPStatus.OK)

    def handle_get_webhooks(self) -> None:
        with get_connection() as conn:
            events = conn.execute(
                "SELECT id, event_type, payload_json, status, received_at FROM webhook_events ORDER BY received_at DESC LIMIT 15"
            ).fetchall()
        self.send_json(
            {
                "events": [
                    {
                        "id": e["id"],
                        "event_type": e["event_type"],
                        "payload": json.loads(e["payload_json"]),
                        "status": e["status"],
                        "received_at": e["received_at"],
                    }
                    for e in events
                ]
            }
        )

    def handle_feed_signal(self) -> None:
        """Record scroll/watch-time signals and update recommendation affinity weights."""
        body = self.read_json_body()
        video_id = (body.get("video_id") or "").strip()
        if not video_id:
            self.send_json({"error": "video_id is required"}, HTTPStatus.BAD_REQUEST)
            return

        watch_sec = max(0.0, float(body.get("watch_sec") or 0.0))
        event = (body.get("event") or "view").strip().lower()
        skipped = 1 if (event == "skip" or (event == "view" and watch_sec < 2.0)) else 0
        now = int(time.time())
        user_id = self.get_session_user_id()

        with get_connection() as conn:
            video = conn.execute(
                "SELECT id, creator_id, hashtags FROM videos WHERE id = ?",
                (video_id,),
            ).fetchone()
            if not video:
                self.send_json({"error": "Video not found"}, HTTPStatus.NOT_FOUND)
                return

            if event in {"view", "complete", "skip"}:
                conn.execute("UPDATE videos SET view_count = view_count + 1 WHERE id = ?", (video_id,))
                if user_id:
                    conn.execute(
                        """
                        INSERT INTO watch_history (user_id, video_id, watch_sec, skipped, last_seen_at)
                        VALUES (?, ?, ?, ?, ?)
                        ON CONFLICT(user_id, video_id) DO UPDATE SET
                            watch_sec = MAX(watch_history.watch_sec, excluded.watch_sec),
                            skipped = excluded.skipped,
                            last_seen_at = excluded.last_seen_at
                        """,
                        (user_id, video_id, watch_sec, skipped, now),
                    )

            delta_map = {
                "skip": -1.5,
                "complete": 2.5,
                "like": 3.0,
                "comment": 4.0,
                "share": 4.5,
            }
            delta = delta_map.get(event, 1.8 if watch_sec >= 4.0 else (-1.2 if skipped else 0.3))
            if user_id:
                _record_interest_delta(conn, user_id, video["creator_id"], video["hashtags"], delta, now)

        self.send_json({"recorded": bool(user_id), "video_id": video_id, "skipped": bool(skipped), "delta": delta if user_id else 0.0})

    def handle_toggle_like(self, video_id: str) -> None:
        user_id = self.require_auth_user()
        if not user_id:
            return
        with get_connection() as conn:
            video = conn.execute("SELECT id, creator_id, hashtags FROM videos WHERE id = ?", (video_id,)).fetchone()
            if not video:
                self.send_json({"error": "Video not found"}, HTTPStatus.NOT_FOUND)
                return

            liked = conn.execute(
                "SELECT 1 FROM likes WHERE user_id = ? AND video_id = ?",
                (user_id, video_id),
            ).fetchone()

            if liked:
                conn.execute("DELETE FROM likes WHERE user_id = ? AND video_id = ?", (user_id, video_id))
                conn.execute("UPDATE videos SET like_count = MAX(0, like_count - 1) WHERE id = ?", (video_id,))
                _record_interest_delta(conn, user_id, video["creator_id"], video["hashtags"], -2.0)
                is_liked = False
            else:
                conn.execute(
                    "INSERT INTO likes (user_id, video_id, created_at) VALUES (?, ?, ?)",
                    (user_id, video_id, int(time.time())),
                )
                conn.execute("UPDATE videos SET like_count = like_count + 1 WHERE id = ?", (video_id,))
                _record_interest_delta(conn, user_id, video["creator_id"], video["hashtags"], 3.0)
                is_liked = True

            count = conn.execute("SELECT like_count FROM videos WHERE id = ?", (video_id,)).fetchone()["like_count"]

        self.send_json({"is_liked": is_liked, "like_count": count})

    def handle_share_video(self, video_id: str) -> None:
        with get_connection() as conn:
            cur = conn.execute("UPDATE videos SET share_count = share_count + 1 WHERE id = ?", (video_id,))
            if cur.rowcount == 0:
                self.send_json({"error": "Video not found"}, HTTPStatus.NOT_FOUND)
                return
            row = conn.execute("SELECT share_count, share_url FROM videos WHERE id = ?", (video_id,)).fetchone()
        self.send_json({"share_count": row["share_count"], "share_url": row["share_url"]})

    def handle_get_comments(self, video_id: str) -> None:
        viewer_id = self.get_session_user_id()
        with get_connection() as conn:
            rows = conn.execute(
                "SELECT id, video_id, author_name, badge_label, text, created_at FROM comments WHERE video_id = ? ORDER BY created_at DESC",
                (video_id,),
            ).fetchall()
            video = conn.execute("SELECT creator_id FROM videos WHERE id = ?", (video_id,)).fetchone()
            unlocked_emojis: list[str] = []
            if video and viewer_id:
                plan = conn.execute(
                    """
                    SELECT mp.emojis_json FROM memberships m
                    JOIN membership_plans mp ON mp.id = m.plan_id
                    WHERE m.user_id = ? AND m.creator_id = ? AND m.status = 'active'
                    """,
                    (viewer_id, video["creator_id"]),
                ).fetchone()
                if plan:
                    unlocked_emojis = json.loads(plan["emojis_json"])
        self.send_json({"comments": [dict(r) for r in rows], "unlocked_emojis": unlocked_emojis})

    def handle_add_comment(self, video_id: str) -> None:
        user_id = self.require_auth_user()
        if not user_id:
            return
        body = self.read_json_body()
        text = (body.get("text") or "").strip()
        if not text:
            self.send_json({"error": "Comment text is required"}, HTTPStatus.BAD_REQUEST)
            return

        comment_id = f"cmt_{uuid.uuid4().hex[:8]}"
        now = int(time.time())
        with get_connection() as conn:
            video = conn.execute("SELECT id, creator_id, hashtags FROM videos WHERE id = ?", (video_id,)).fetchone()
            if not video:
                self.send_json({"error": "Video not found"}, HTTPStatus.NOT_FOUND)
                return

            mem = conn.execute(
                """
                SELECT mp.badge_label FROM memberships m
                JOIN membership_plans mp ON mp.id = m.plan_id
                WHERE m.user_id = ? AND m.creator_id = ? AND m.status = 'active'
                """,
                (user_id, video["creator_id"]),
            ).fetchone()
            prem = conn.execute("SELECT active FROM platform_premium WHERE user_id = ?", (user_id,)).fetchone()
            badge_label = mem["badge_label"] if mem else ("⚡ Premium" if (prem and prem["active"]) else "")

            me = conn.execute("SELECT username FROM users WHERE id = ?", (user_id,)).fetchone()
            author_handle = f"@{me['username']}" if me else "@user"

            conn.execute(
                "INSERT INTO comments (id, video_id, author_name, badge_label, text, created_at) VALUES (?, ?, ?, ?, ?, ?)",
                (comment_id, video_id, author_handle, badge_label, text, now),
            )
            conn.execute("UPDATE videos SET comment_count = comment_count + 1 WHERE id = ?", (video_id,))
            _record_interest_delta(conn, user_id, video["creator_id"], video["hashtags"], 4.0, now)
            count = conn.execute("SELECT comment_count FROM videos WHERE id = ?", (video_id,)).fetchone()["comment_count"]

        self.send_json(
            {
                "comment": {
                    "id": comment_id,
                    "video_id": video_id,
                    "author_name": author_handle,
                    "badge_label": badge_label,
                    "text": text,
                    "created_at": now,
                },
                "comment_count": count,
            },
            HTTPStatus.CREATED,
        )

    def handle_toggle_follow(self, creator_id: str) -> None:
        user_id = self.require_auth_user()
        if not user_id:
            return
        if creator_id == user_id:
            self.send_json({"error": "Cannot follow yourself"}, HTTPStatus.BAD_REQUEST)
            return

        with get_connection() as conn:
            creator = conn.execute("SELECT id FROM users WHERE id = ?", (creator_id,)).fetchone()
            if not creator:
                self.send_json({"error": "Creator not found"}, HTTPStatus.NOT_FOUND)
                return

            following = conn.execute(
                "SELECT 1 FROM follows WHERE follower_id = ? AND creator_id = ?",
                (user_id, creator_id),
            ).fetchone()

            if following:
                conn.execute(
                    "DELETE FROM follows WHERE follower_id = ? AND creator_id = ?",
                    (user_id, creator_id),
                )
                conn.execute("UPDATE users SET follower_count = MAX(0, follower_count - 1) WHERE id = ?", (creator_id,))
                is_following = False
            else:
                conn.execute(
                    "INSERT INTO follows (follower_id, creator_id, created_at) VALUES (?, ?, ?)",
                    (user_id, creator_id, int(time.time())),
                )
                conn.execute("UPDATE users SET follower_count = follower_count + 1 WHERE id = ?", (creator_id,))
                is_following = True

            count = conn.execute("SELECT follower_count FROM users WHERE id = ?", (creator_id,)).fetchone()[
                "follower_count"
            ]

        self.send_json({"is_following": is_following, "follower_count": count})

    @staticmethod
    def _analyze_feedback_with_ai_bot(message: str, category: str) -> dict[str, str]:
        """Classify user feedback and craft an AI triage summary + reply (uses AI Gateway/OpenAI when configured, with deterministic fallback)."""
        lower = message.lower()
        priority = "Medium"
        if any(k in lower for k in ("crash", "error", "broken", "fail", "login", "auth", "security", "bug", "freeze", "payment")):
            priority = "High"
        elif any(k in lower for k in ("nice", "love", "color", "font", "thanks", "great")):
            priority = "Low"

        action_map = {
            "bug": "Inspect failing flow, add regression test coverage, and ship patch update.",
            "sync": "Verify external feed/RSS or webhook parser and refresh auto-sync worker.",
            "ui": "Refine responsive layout spacing and light/dark contrast tokens.",
            "feature": "Scope feature request for next CoClip sprint and notify requester upon release.",
            "general": "Review community feedback and log actionable app improvement.",
        }
        fallback_summary = f"[{category.upper()} · {priority}] {message[:110].strip()} — {action_map.get(category, action_map['general'])}"
        fallback_reply = (
            f"Thanks! CoClip AI Bot logged your {category} feedback with {priority} priority. "
            "Tap 'Run AI Monitor' anytime to triage queued items into tracked app updates."
        )

        api_key = (os.environ.get("AI_GATEWAY_API_KEY") or os.environ.get("OPENAI_API_KEY") or "").strip()
        if api_key:
            try:
                endpoint = (
                    "https://ai-gateway.vercel.sh/v1/chat/completions"
                    if os.environ.get("AI_GATEWAY_API_KEY")
                    else "https://api.openai.com/v1/chat/completions"
                )
                model = "openai/gpt-4o-mini" if os.environ.get("AI_GATEWAY_API_KEY") else "gpt-4o-mini"
                req = urllib.request.Request(
                    endpoint,
                    data=json.dumps(
                        {
                            "model": model,
                            "messages": [
                                {
                                    "role": "system",
                                    "content": (
                                        "Return strict JSON with keys priority (High|Medium|Low), summary (<=160 chars), "
                                        "and reply (<=180 chars) for this CoClip video app feedback."
                                    ),
                                },
                                {"role": "user", "content": f"Category: {category}\nFeedback: {message}"},
                            ],
                            "max_tokens": 180,
                        }
                    ).encode("utf-8"),
                    headers={"Authorization": f"Bearer {api_key}", "Content-Type": "application/json"},
                )
                with urllib.request.urlopen(req, timeout=4) as resp:
                    content = json.loads(resp.read().decode("utf-8"))["choices"][0]["message"]["content"]
                parsed = json.loads(content)
                if isinstance(parsed, dict) and parsed.get("summary") and parsed.get("reply"):
                    return {
                        "priority": parsed.get("priority", priority) if parsed.get("priority") in {"High", "Medium", "Low"} else priority,
                        "summary": str(parsed["summary"])[:220],
                        "reply": str(parsed["reply"])[:260],
                    }
            except Exception:
                pass

        return {"priority": priority, "summary": fallback_summary, "reply": fallback_reply}

    def _collect_ai_bot_payload(self, conn: sqlite3.Connection) -> dict[str, Any]:
        feedbacks = [
            dict(r)
            for r in conn.execute(
                "SELECT * FROM feedback_items ORDER BY created_at DESC LIMIT 30"
            ).fetchall()
        ]
        updates = [
            dict(r)
            for r in conn.execute(
                "SELECT * FROM app_updates ORDER BY created_at DESC LIMIT 20"
            ).fetchall()
        ]
        total = conn.execute("SELECT COUNT(*) AS c FROM feedback_items").fetchone()["c"]
        resolved = conn.execute("SELECT COUNT(*) AS c FROM feedback_items WHERE status = 'resolved'").fetchone()["c"]
        pending = total - resolved
        high_cnt = conn.execute(
            "SELECT COUNT(*) AS c FROM feedback_items WHERE ai_priority = 'High' AND status != 'resolved'"
        ).fetchone()["c"]
        latest_ver = updates[0]["version"] if updates else "v1.2"
        return {
            "feedbacks": feedbacks,
            "updates": updates,
            "stats": {
                "total": total,
                "resolved": resolved,
                "pending": pending,
                "high_priority": high_cnt,
                "latest_version": latest_ver,
            },
        }

    def handle_get_ai_bot_feedback(self) -> None:
        with get_connection() as conn:
            payload = self._collect_ai_bot_payload(conn)
        self.send_json(payload)

    def handle_submit_ai_bot_feedback(self) -> None:
        body = self.read_json_body()
        message = (body.get("message") or "").strip()
        category = (body.get("category") or "general").strip().lower()
        if category not in {"bug", "feature", "ui", "sync", "general"}:
            category = "general"
        if len(message) < 3 or len(message) > 1000:
            self.send_json({"error": "Feedback message must be between 3 and 1000 characters"}, HTTPStatus.BAD_REQUEST)
            return

        uid = self.get_session_user_id() or "guest"
        now = int(time.time())
        analysis = self._analyze_feedback_with_ai_bot(message, category)
        fb_id = f"fb_{uuid.uuid4().hex[:8]}"
        upd_id = f"upd_{uuid.uuid4().hex[:8]}"

        with get_connection() as conn:
            username = "guest"
            if uid != "guest":
                urow = conn.execute("SELECT username FROM users WHERE id = ?", (uid,)).fetchone()
                if urow:
                    username = urow["username"]
            conn.execute(
                """
                INSERT INTO feedback_items (
                    id, user_id, username, category, message, ai_summary,
                    ai_priority, ai_reply, status, created_at, updated_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, 'queued', ?, ?)
                """,
                (fb_id, uid, username, category, message, analysis["summary"], analysis["priority"], analysis["reply"], now, now),
            )
            conn.execute(
                """
                INSERT INTO app_updates (id, title, details, version, source, feedback_id, created_at)
                VALUES (?, ?, ?, ?, 'ai-bot', ?, ?)
                """,
                (
                    upd_id,
                    f"AI Bot Triaged {category.upper()} ({analysis['priority']})",
                    analysis["summary"],
                    "v1.2-monitor",
                    fb_id,
                    now,
                ),
            )
            payload = self._collect_ai_bot_payload(conn)

        self.send_json(
            {
                "feedback": payload["feedbacks"][0],
                "bot_reply": analysis["reply"],
                "stats": payload["stats"],
            },
            HTTPStatus.CREATED,
        )

    def handle_run_ai_bot_monitor(self) -> None:
        now = int(time.time())
        with get_connection() as conn:
            pending_rows = conn.execute(
                "SELECT * FROM feedback_items WHERE status != 'resolved' ORDER BY created_at ASC"
            ).fetchall()
            processed = 0
            for row in pending_rows:
                conn.execute(
                    "UPDATE feedback_items SET status = 'resolved', updated_at = ? WHERE id = ?",
                    (now, row["id"]),
                )
                conn.execute(
                    """
                    INSERT INTO app_updates (id, title, details, version, source, feedback_id, created_at)
                    VALUES (?, ?, ?, ?, 'ai-bot', ?, ?)
                    """,
                    (
                        f"upd_{uuid.uuid4().hex[:8]}",
                        f"Auto-Updated ({row['category'].upper()} · {row['ai_priority']})",
                        f"AI Bot resolved @{row['username']}: {row['ai_summary']}",
                        "v1.3",
                        row["id"],
                        now,
                    ),
                )
                processed += 1
            payload = self._collect_ai_bot_payload(conn)
        self.send_json({"processed_count": processed, **payload})

    def _fetch_video_row(self, conn: sqlite3.Connection, video_id: str, viewer_id: str = "") -> sqlite3.Row:
        return conn.execute(
            """
            SELECT
                v.*,
                u.open_id, u.username, u.display_name, u.avatar_color,
                u.follower_count, u.oauth_connected,
                (
                    SELECT m.tier_code FROM memberships m
                    WHERE m.creator_id = u.id AND m.user_id = ? AND m.status = 'active'
                    LIMIT 1
                ) AS member_tier,
                EXISTS(SELECT 1 FROM likes l WHERE l.video_id = v.id AND l.user_id = ?) AS is_liked,
                EXISTS(SELECT 1 FROM follows f WHERE f.creator_id = u.id AND f.follower_id = ?) AS is_following
            FROM videos v
            JOIN users u ON u.id = v.creator_id
            WHERE v.id = ?
            """,
            (viewer_id, viewer_id, viewer_id, video_id),
        ).fetchone()

    def serve_file(self, root: Path, rel_path: str) -> None:
        """Serve static or uploaded media files safely within root."""
        target = (root / rel_path).resolve()
        if not str(target).startswith(str(root.resolve())) or not target.is_file():
            self.send_json({"error": "File not found"}, HTTPStatus.NOT_FOUND)
            return

        ext_overrides = {
            ".json": "application/manifest+json; charset=utf-8" if target.name == "manifest.json" else "application/json; charset=utf-8",
            ".js": "application/javascript; charset=utf-8",
            ".svg": "image/svg+xml",
            ".png": "image/png",
            ".css": "text/css; charset=utf-8",
            ".html": "text/html; charset=utf-8",
        }
        mime_type = ext_overrides.get(target.suffix.lower()) or mimetypes.guess_type(str(target))[0]
        content = target.read_bytes()
        self.send_response(HTTPStatus.OK)
        self.send_header("Content-Type", mime_type or "application/octet-stream")
        self.send_header("Content-Length", str(len(content)))
        self.send_header("Accept-Ranges", "bytes")
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("X-Frame-Options", "SAMEORIGIN")
        self.send_header("Referrer-Policy", "strict-origin-when-cross-origin")
        if target.suffix.lower() in {".html", ".css", ".js", ".json"}:
            self.send_header("Cache-Control", "no-store")
        if target.name == "sw.js":
            self.send_header("Service-Worker-Allowed", "/")
        self.end_headers()
        self.wfile.write(content)


def get_lan_ip() -> str:
    """Best-effort detection of the host machine's Wi-Fi/LAN IPv4 address for mobile access."""
    try:
        sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        sock.settimeout(0.5)
        sock.connect(("8.8.8.8", 80))
        ip = sock.getsockname()[0]
        sock.close()
        return ip
    except Exception:
        return "127.0.0.1"


def _background_auto_sync_loop(stop_event: threading.Event, interval_sec: int = 60) -> None:
    """Periodically sync all auto_sync-enabled YouTube/Facebook/Instagram/TikTok pages."""
    while not stop_event.wait(interval_sec):
        try:
            with get_connection() as conn:
                rows = conn.execute("SELECT * FROM channels WHERE auto_sync = 1").fetchall()
                for ch in rows:
                    try:
                        sync_channel_row(conn, ch, allow_demo_sync=False)
                    except Exception as exc:
                        conn.execute("UPDATE channels SET last_error = ? WHERE id = ?", (str(exc), ch["id"]))
        except Exception:
            pass


def run_server(host: str = "0.0.0.0", port: int = 8765) -> None:
    """Initialize database, start background auto-sync worker, and start the HTTP server."""
    init_db()
    stop_event = threading.Event()
    worker = threading.Thread(target=_background_auto_sync_loop, args=(stop_event, 60), daemon=True)
    worker.start()
    server = ThreadingHTTPServer((host, port), TikTokRequestHandler)
    lan_ip = get_lan_ip()
    print(f"CoClip Collaborative Video Hub running at http://127.0.0.1:{port} (Mobile Wi-Fi: http://{lan_ip}:{port})")
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        print("\nShutting down server.")
    finally:
        stop_event.set()
        server.server_close()


if __name__ == "__main__":
    host = os.environ.get("HOST", "0.0.0.0")
    port = int(os.environ.get("PORT", "8765"))
    run_server(host=host, port=port)

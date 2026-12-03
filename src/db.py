#!/usr/bin/env python3
"""Shared SQLite schema, policy engine, auth, and settings for wx-archive."""
import json
import os
import secrets
import sqlite3
import time
from pathlib import Path
from typing import Any, Dict, Optional

BASE_DIR = Path(os.environ.get("WX_ARCHIVE_DIR", "/opt/wx-archive"))
DB_PATH = BASE_DIR / "archive.sqlite"
AUTH_PATH = BASE_DIR / "auth.json"
MEDIA_CACHE_DIR = BASE_DIR / "media-cache"
DATA_ROOT = Path(os.environ.get("CHATLOG_WECHAT_DATA_ROOT", "/root/xwechat_files"))
KEY_DIR = Path(os.environ.get("WX_KEY_DIR", "/root/.local/share/chatlog-keeper/secrets/wechat_accounts"))


def resolve_wxid_dir() -> Path:
    explicit = os.environ.get("WX_ACCOUNT_DIR", "").strip()
    if explicit:
        return Path(explicit)
    if DATA_ROOT.is_dir():
        cands = sorted(
            p for p in DATA_ROOT.iterdir()
            if p.is_dir() and p.name != "all_users" and (p / "db_storage").is_dir()
        )
        if cands:
            return cands[0]
    return DATA_ROOT / "wxid_default"


WXID_DIR = resolve_wxid_dir()

DEFAULT_SETTINGS = {
    "api_base_url": "https://dashscope.aliyuncs.com/compatible-mode/v1",
    "api_key": "",
    "vision_model": "qwen3.7-flash",
    "asr_model": "qwen3-asr-flash",
    "text_model": "qwen3.7-flash",
    "daily_media_limit": "200",
    "auto_media_translate": "true",
    "debounce_seconds": "180",
    "public_base_url": "",
}

SYSTEM_USERNAMES = {
    "weixin",
    "fmessage",
    "medianote",
    "floatbottle",
    "newsapp",
    "tmessage",
    "qmessage",
    "qqmail",
    "lbsapp",
    "shakeapp",
    "brandsessionholder",
    "brandservicesessionholder",
    "@placeholder_foldgroup",
    "notifymessage",
    "mphelper",
    "qqsync",
}


def ensure_dirs() -> None:
    BASE_DIR.mkdir(parents=True, exist_ok=True)
    MEDIA_CACHE_DIR.mkdir(parents=True, exist_ok=True)
    try:
        os.chmod(BASE_DIR, 0o700)
        os.chmod(MEDIA_CACHE_DIR, 0o700)
    except OSError:
        pass


def load_or_create_auth() -> Dict[str, str]:
    ensure_dirs()
    if AUTH_PATH.is_file():
        try:
            data = json.loads(AUTH_PATH.read_text(encoding="utf-8"))
            if data.get("api_token") and data.get("web_password"):
                return data
        except Exception:
            pass
    data = {
        "api_token": "wxhub_" + secrets.token_urlsafe(24),
        "web_password": secrets.token_urlsafe(12),
        "created_at": int(time.time()),
    }
    AUTH_PATH.write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")
    os.chmod(AUTH_PATH, 0o600)
    return data


def get_conn(readonly: bool = False) -> sqlite3.Connection:
    ensure_dirs()
    if readonly:
        conn = sqlite3.connect(f"file:{DB_PATH}?mode=ro", uri=True, timeout=30)
    else:
        conn = sqlite3.connect(str(DB_PATH), timeout=30)
    conn.row_factory = sqlite3.Row
    return conn


def init_db(conn: Optional[sqlite3.Connection] = None) -> None:
    owned = conn is None
    if conn is None:
        conn = get_conn(readonly=False)
    try:
        conn.execute("PRAGMA journal_mode=WAL;")
        conn.execute("PRAGMA synchronous=NORMAL;")

        conn.execute("""
            CREATE TABLE IF NOT EXISTS messages (
                dedup_key TEXT PRIMARY KEY,
                account_id TEXT NOT NULL,
                conversation_id TEXT NOT NULL,
                chat_room TEXT NOT NULL DEFAULT '',
                sender_wxid TEXT NOT NULL DEFAULT '',
                sender TEXT NOT NULL DEFAULT '',
                ts REAL NOT NULL,
                msg_type INTEGER NOT NULL DEFAULT 0,
                is_self INTEGER NOT NULL DEFAULT 0,
                server_id TEXT NOT NULL DEFAULT '',
                source_offset TEXT NOT NULL DEFAULT '',
                content TEXT NOT NULL DEFAULT '',
                raw_json TEXT NOT NULL,
                archived_at INTEGER NOT NULL
            );
        """)

        # Non-destructive column upgrades for multimodal enrichment
        existing_cols = {r[1] for r in conn.execute("PRAGMA table_info(messages)").fetchall()}
        migrations = [
            ("media_id", "TEXT NOT NULL DEFAULT ''"),
            ("media_type", "TEXT NOT NULL DEFAULT ''"),
            ("media_transcript", "TEXT NOT NULL DEFAULT ''"),
            ("enriched_content", "TEXT NOT NULL DEFAULT ''"),
        ]
        for col, spec in migrations:
            if col not in existing_cols:
                conn.execute(f"ALTER TABLE messages ADD COLUMN {col} {spec};")

        conn.execute("CREATE INDEX IF NOT EXISTS idx_messages_ts ON messages(ts DESC);")
        conn.execute("CREATE INDEX IF NOT EXISTS idx_messages_conv_ts ON messages(conversation_id, ts DESC);")
        conn.execute("CREATE INDEX IF NOT EXISTS idx_messages_room ON messages(chat_room);")
        conn.execute("CREATE INDEX IF NOT EXISTS idx_messages_media_id ON messages(media_id);")

        conn.execute("""
            CREATE VIRTUAL TABLE IF NOT EXISTS messages_fts USING fts5(
                content, chat_room, sender,
                content='messages', content_rowid='rowid',
                tokenize='unicode61'
            );
        """)
        conn.execute("""
            CREATE TRIGGER IF NOT EXISTS messages_ai AFTER INSERT ON messages BEGIN
                INSERT INTO messages_fts(rowid, content, chat_room, sender)
                VALUES (new.rowid, COALESCE(NULLIF(new.enriched_content, ''), new.content), new.chat_room, new.sender);
            END;
        """)
        conn.execute("""
            CREATE TRIGGER IF NOT EXISTS messages_ad AFTER DELETE ON messages BEGIN
                INSERT INTO messages_fts(messages_fts, rowid, content, chat_room, sender)
                VALUES ('delete', old.rowid, COALESCE(NULLIF(old.enriched_content, ''), old.content), old.chat_room, old.sender);
            END;
        """)
        conn.execute("""
            CREATE TRIGGER IF NOT EXISTS messages_au AFTER UPDATE OF content, enriched_content, chat_room, sender ON messages BEGIN
                INSERT INTO messages_fts(messages_fts, rowid, content, chat_room, sender)
                VALUES ('delete', old.rowid, COALESCE(NULLIF(old.enriched_content, ''), old.content), old.chat_room, old.sender);
                INSERT INTO messages_fts(rowid, content, chat_room, sender)
                VALUES (new.rowid, COALESCE(NULLIF(new.enriched_content, ''), new.content), new.chat_room, new.sender);
            END;
        """)

        conn.execute("""
            CREATE TABLE IF NOT EXISTS conversations (
                conversation_id TEXT PRIMARY KEY,
                conv_type TEXT NOT NULL DEFAULT 'person',
                display_name TEXT NOT NULL DEFAULT '',
                remark TEXT NOT NULL DEFAULT '',
                nick_name TEXT NOT NULL DEFAULT '',
                flag INTEGER NOT NULL DEFAULT 0,
                is_folded INTEGER NOT NULL DEFAULT 0,
                is_muted INTEGER NOT NULL DEFAULT 0,
                is_pinned INTEGER NOT NULL DEFAULT 0,
                policy TEXT NOT NULL DEFAULT 'auto',
                last_session_ts INTEGER NOT NULL DEFAULT 0,
                updated_at INTEGER NOT NULL DEFAULT 0
            );
        """)
        conn.execute("CREATE INDEX IF NOT EXISTS idx_conv_type ON conversations(conv_type);")
        conn.execute("CREATE INDEX IF NOT EXISTS idx_conv_policy ON conversations(policy);")

        conn.execute("""
            CREATE TABLE IF NOT EXISTS media_assets (
                media_id TEXT PRIMARY KEY,
                dedup_key TEXT NOT NULL DEFAULT '',
                conversation_id TEXT NOT NULL DEFAULT '',
                media_type TEXT NOT NULL DEFAULT '',
                sha256 TEXT NOT NULL DEFAULT '',
                local_path TEXT NOT NULL DEFAULT '',
                mime_type TEXT NOT NULL DEFAULT '',
                resolution_tier TEXT NOT NULL DEFAULT 'unknown',
                size_bytes INTEGER NOT NULL DEFAULT 0,
                transcript TEXT NOT NULL DEFAULT '',
                status TEXT NOT NULL DEFAULT 'pending',
                created_at INTEGER NOT NULL DEFAULT 0,
                updated_at INTEGER NOT NULL DEFAULT 0
            );
        """)
        conn.execute("CREATE INDEX IF NOT EXISTS idx_media_sha ON media_assets(sha256);")
        conn.execute("CREATE INDEX IF NOT EXISTS idx_media_status ON media_assets(status);")

        conn.execute("""
            CREATE TABLE IF NOT EXISTS digests (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                scope TEXT NOT NULL DEFAULT 'all',
                conversation_id TEXT NOT NULL DEFAULT '',
                period_hours INTEGER NOT NULL DEFAULT 24,
                message_count INTEGER NOT NULL DEFAULT 0,
                model TEXT NOT NULL DEFAULT '',
                summary_md TEXT NOT NULL DEFAULT '',
                created_at INTEGER NOT NULL
            );
        """)

        conn.execute("""
            CREATE TABLE IF NOT EXISTS settings (
                key TEXT PRIMARY KEY,
                value TEXT NOT NULL DEFAULT '',
                updated_at INTEGER NOT NULL DEFAULT 0
            );
        """)

        conn.execute("""
            CREATE TABLE IF NOT EXISTS sync_runs (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                started_at INTEGER NOT NULL,
                elapsed_s REAL NOT NULL,
                trigger TEXT NOT NULL,
                lookback_days INTEGER NOT NULL,
                exported_count INTEGER NOT NULL,
                inserted_count INTEGER NOT NULL,
                total_count INTEGER NOT NULL,
                latest_msg_ts REAL,
                ok INTEGER NOT NULL,
                error TEXT NOT NULL DEFAULT ''
            );
        """)

        now = int(time.time())
        for k, v in DEFAULT_SETTINGS.items():
            conn.execute(
                "INSERT OR IGNORE INTO settings(key, value, updated_at) VALUES (?, ?, ?)",
                (k, v, now),
            )
        conn.commit()
        try:
            os.chmod(DB_PATH, 0o600)
        except OSError:
            pass
    finally:
        if owned:
            conn.close()


def classify_conversation(username: str, local_type: Optional[int], verify_flag: Optional[int]) -> str:
    u = (username or "").strip()
    if not u:
        return "system"
    if u == "filehelper":
        return "person"
    if u in SYSTEM_USERNAMES or u.startswith("@placeholder"):
        return "system"
    if u.startswith("gh_") or (verify_flag is not None and verify_flag > 0):
        return "official"
    if u.endswith("@chatroom"):
        return "group"
    if u.endswith("@openim") or local_type == 5:
        return "openim"
    if local_type == 2:
        return "group"
    return "person"


def effective_sync_enabled(conv_type: str, is_folded: int, policy: str) -> bool:
    if policy == "blacklist":
        return False
    if policy == "force_include":
        return True
    # policy == 'auto'
    if conv_type in ("system", "official"):
        return False
    if is_folded:
        return False
    return True


def get_settings(conn: sqlite3.Connection) -> Dict[str, str]:
    out = dict(DEFAULT_SETTINGS)
    for row in conn.execute("SELECT key, value FROM settings"):
        out[row["key"]] = row["value"]
    return out


def set_settings(conn: sqlite3.Connection, updates: Dict[str, Any]) -> None:
    now = int(time.time())
    with conn:
        for k, v in updates.items():
            if k in DEFAULT_SETTINGS:
                conn.execute(
                    "INSERT INTO settings(key, value, updated_at) VALUES (?, ?, ?) "
                    "ON CONFLICT(key) DO UPDATE SET value=excluded.value, updated_at=excluded.updated_at",
                    (k, str(v), now),
                )


def load_wechat_key() -> Optional[bytes]:
    if not KEY_DIR.is_dir():
        return None
    keys = sorted(KEY_DIR.glob("*.key"))
    if not keys:
        return None
    raw = keys[0].read_bytes().strip()
    if len(raw) == 64:
        return bytes.fromhex(raw.decode("ascii"))
    return raw

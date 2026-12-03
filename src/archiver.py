#!/usr/bin/env python3
"""
WeChat Linux pure read-only SQLite archiver (v2).
- Syncs contact.db & session.db metadata (auto-detects folded groups via flag & 0x10000000).
- Filters conversations strictly by policy:
    * blacklist -> skip
    * force_include -> include
    * auto (default) -> include all personal/openim/group EXCEPT folded groups & system/official accounts
- Uses Linux inotify on db_storage/message with 180s debounce (--days 1) + daily --days 7 backfill.
"""
import argparse
import ctypes
import hashlib
import json
import os
import select
import shutil
import sqlite3
import struct
import subprocess
import sys
import tempfile
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Dict, Tuple

sys.path.insert(0, str(Path(__file__).resolve().parent))
import db  # noqa: E402

WATCH_DIR = str(db.WXID_DIR / "db_storage/message")
KEEPER_BIN = "/opt/wx-archive/venv/bin/chatlog-keeper"

# Linux inotify constants
IN_MODIFY = 0x00000002
IN_CLOSE_WRITE = 0x00000008
IN_MOVED_TO = 0x00000080
IN_CREATE = 0x00000100
IN_NONBLOCK = 0o0004000
IN_CLOEXEC = 0o2000000

FLAG_FOLDED = 0x10000000
FLAG_PINNED = 0x00000800
FLAG_MUTED = 0x00000200


def log(msg: str) -> None:
    ts = datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M:%S UTC")
    print(f"[{ts}] {msg}", flush=True)


def sync_contacts_metadata(conn: sqlite3.Connection) -> int:
    """Read-only snapshot decrypt of contact.db & session.db to update conversations table."""
    key_bytes = db.load_wechat_key()
    if not key_bytes:
        log("warn: wechat key missing, skipping contact metadata sync")
        return 0

    from chatlog_keeper import wechat_db

    base = db.WXID_DIR / "db_storage"
    contact_src = base / "contact/contact.db"
    session_src = base / "session/session.db"
    if not contact_src.is_file():
        return 0

    tmp = Path(tempfile.mkdtemp(prefix="wx_meta_"))
    try:
        c_out = tmp / "contact.db"
        if not wechat_db._decrypt_db_v4_snapshot(contact_src, key_bytes, c_out):
            log("warn: failed to decrypt contact.db snapshot")
            return 0

        sess_ts: Dict[str, int] = {}
        if session_src.is_file():
            s_out = tmp / "session.db"
            if wechat_db._decrypt_db_v4_snapshot(session_src, key_bytes, s_out):
                sc = sqlite3.connect(f"file:{s_out}?mode=ro", uri=True)
                try:
                    for u, lts in sc.execute("SELECT username, last_timestamp FROM SessionTable"):
                        if u:
                            sess_ts[u] = int(lts or 0)
                finally:
                    sc.close()

        cc = sqlite3.connect(f"file:{c_out}?mode=ro", uri=True)
        now = int(time.time())
        rows = []
        try:
            q = (
                "SELECT username, local_type, flag, delete_flag, verify_flag, remark, nick_name "
                "FROM contact WHERE username IS NOT NULL AND username != ''"
            )
            for u, lt, fl, delf, vf, remark, nick in cc.execute(q):
                if delf:
                    continue
                fl_i = int(fl or 0)
                ctype = db.classify_conversation(u, lt, vf)
                # Keep all groups/openim/sessions, and real personal contacts (bit 0 = contact)
                if ctype == "person" and (fl_i & 1) == 0 and u not in sess_ts and u != "filehelper":
                    continue
                display = (remark or "").strip() or (nick or "").strip() or u
                is_folded = 1 if (fl_i & FLAG_FOLDED) else 0
                is_pinned = 1 if (fl_i & FLAG_PINNED) else 0
                is_muted = 1 if (fl_i & FLAG_MUTED) else 0
                rows.append((
                    u,
                    ctype,
                    display,
                    (remark or "").strip(),
                    (nick or "").strip(),
                    fl_i,
                    is_folded,
                    is_muted,
                    is_pinned,
                    sess_ts.get(u, 0),
                    now,
                ))
        finally:
            cc.close()

        with conn:
            conn.executemany(
                """
                INSERT INTO conversations (
                    conversation_id, conv_type, display_name, remark, nick_name,
                    flag, is_folded, is_muted, is_pinned, last_session_ts, updated_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(conversation_id) DO UPDATE SET
                    conv_type=excluded.conv_type,
                    display_name=CASE WHEN excluded.display_name != excluded.conversation_id THEN excluded.display_name ELSE conversations.display_name END,
                    remark=excluded.remark,
                    nick_name=excluded.nick_name,
                    flag=excluded.flag,
                    is_folded=excluded.is_folded,
                    is_muted=excluded.is_muted,
                    is_pinned=excluded.is_pinned,
                    last_session_ts=MAX(conversations.last_session_ts, excluded.last_session_ts),
                    updated_at=excluded.updated_at
                """,
                rows,
            )
        return len(rows)
    finally:
        shutil.rmtree(tmp, ignore_errors=True)


def load_policy_map(conn: sqlite3.Connection) -> Dict[str, Tuple[str, int, str, str]]:
    """Map conversation_id -> (conv_type, is_folded, policy, display_name)."""
    out = {}
    for r in conn.execute(
        "SELECT conversation_id, conv_type, is_folded, policy, display_name FROM conversations"
    ):
        out[r["conversation_id"]] = (
            r["conv_type"],
            int(r["is_folded"]),
            r["policy"],
            r["display_name"],
        )
    return out


def make_dedup_key(item: dict) -> str:
    acc = str(item.get("account_id") or "")
    conv = str(item.get("conversation_id") or item.get("thread_id") or "")
    sid = str(item.get("server_id") or "")
    if sid:
        return f"{acc}|{conv}|sid:{sid}"
    payload = f"{acc}|{conv}|{item.get('ts')}|{item.get('sender_wxid')}|{item.get('msg_type')}|{item.get('content')}"
    return f"{acc}|{conv}|h:{hashlib.sha256(payload.encode('utf-8', 'replace')).hexdigest()[:32]}"


def infer_media_type(msg_type: int, content: str) -> str:
    if msg_type == 3:
        return "image"
    if msg_type == 34:
        return "voice"
    if msg_type in (43, 62):
        return "video"
    if msg_type == 49:
        c = content or ""
        if "[文件]" in c or "<type>6</type>" in c:
            return "file"
    return ""


def sync_once(days: int, trigger: str, refresh_contacts: bool = True) -> dict:
    t0 = time.time()
    conn = db.get_conn(readonly=False)
    db.init_db(conn)

    tmp_dir = tempfile.mkdtemp(prefix="wx_sync_")
    env = dict(os.environ, CHATLOG_WECHAT_DATA_ROOT=str(db.DATA_ROOT), HOME="/root")
    try:
        if refresh_contacts:
            try:
                sync_contacts_metadata(conn)
            except Exception as e:
                log(f"warn: contact sync failed: {e}")

        policy_map = load_policy_map(conn)

        proc = subprocess.run(
            [KEEPER_BIN, "wechat", "--days", str(days), "--out", tmp_dir, "--data-root", str(db.DATA_ROOT)],
            env=env,
            capture_output=True,
            text=True,
            timeout=180,
        )
        if proc.returncode != 0:
            err = (proc.stderr or proc.stdout or f"rc={proc.returncode}").strip()[:500]
            raise RuntimeError(err)

        json_path = os.path.join(tmp_dir, "wechat_messages.json")
        if not os.path.isfile(json_path):
            raise RuntimeError("wechat_messages.json not produced")

        with open(json_path, "r", encoding="utf-8", errors="replace") as f:
            items = json.load(f)

        now_s = int(time.time())
        rows = []
        skipped = 0
        unknown_convs = {}

        for it in items:
            cid = str(it.get("conversation_id") or "")
            room_name = str(it.get("chat_room") or "")
            meta = policy_map.get(cid)
            if meta is None:
                ctype = db.classify_conversation(cid, None, None)
                meta = (ctype, 0, "auto", room_name or cid)
                if cid and cid not in unknown_convs:
                    unknown_convs[cid] = (ctype, room_name or cid, int(it.get("ts") or 0))

            ctype, is_folded, policy, display_name = meta
            if not db.effective_sync_enabled(ctype, is_folded, policy):
                skipped += 1
                continue

            content = str(it.get("content") or "")
            msg_type = int(it.get("msg_type") or 0)
            mtype = infer_media_type(msg_type, content)

            rows.append((
                make_dedup_key(it),
                str(it.get("account_id") or ""),
                cid,
                display_name or room_name or cid,
                str(it.get("sender_wxid") or ""),
                str(it.get("sender") or ""),
                float(it.get("ts") or 0.0),
                msg_type,
                1 if it.get("is_self") else 0,
                str(it.get("server_id") or ""),
                str(it.get("source_offset") or ""),
                content,
                json.dumps(it, ensure_ascii=False, separators=(",", ":")),
                now_s,
                "",
                mtype,
                "",
                content,
            ))

        if unknown_convs:
            with conn:
                conn.executemany(
                    """
                    INSERT OR IGNORE INTO conversations (
                        conversation_id, conv_type, display_name, last_session_ts, updated_at
                    ) VALUES (?, ?, ?, ?, ?)
                    """,
                    [(cid, ct, dn, lts, now_s) for cid, (ct, dn, lts) in unknown_convs.items()],
                )

        before = conn.execute("SELECT COUNT(*) FROM messages").fetchone()[0]
        with conn:
            conn.executemany(
                """
                INSERT OR IGNORE INTO messages (
                    dedup_key, account_id, conversation_id, chat_room,
                    sender_wxid, sender, ts, msg_type, is_self,
                    server_id, source_offset, content, raw_json, archived_at,
                    media_id, media_type, media_transcript, enriched_content
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                rows,
            )
        after = conn.execute("SELECT COUNT(*) FROM messages").fetchone()[0]
        inserted = after - before
        latest_ts = conn.execute("SELECT MAX(ts) FROM messages").fetchone()[0]
        elapsed = round(time.time() - t0, 2)
        with conn:
            conn.execute(
                """
                INSERT INTO sync_runs (
                    started_at, elapsed_s, trigger, lookback_days,
                    exported_count, inserted_count, total_count, latest_msg_ts, ok, error
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, 1, '')
                """,
                (int(t0), elapsed, trigger, days, len(items), inserted, after, latest_ts),
            )
        res = {
            "ok": True,
            "trigger": trigger,
            "days": days,
            "exported": len(items),
            "skipped_filtered": skipped,
            "inserted": inserted,
            "total": after,
            "elapsed_s": elapsed,
        }
        log(f"sync ok: {json.dumps(res, ensure_ascii=False)}")
        return res
    except Exception as e:
        elapsed = round(time.time() - t0, 2)
        total = conn.execute("SELECT COUNT(*) FROM messages").fetchone()[0]
        latest_ts = conn.execute("SELECT MAX(ts) FROM messages").fetchone()[0]
        with conn:
            conn.execute(
                """
                INSERT INTO sync_runs (
                    started_at, elapsed_s, trigger, lookback_days,
                    exported_count, inserted_count, total_count, latest_msg_ts, ok, error
                ) VALUES (?, ?, ?, ?, 0, 0, ?, ?, 0, ?)
                """,
                (int(t0), elapsed, trigger, days, total, latest_ts, str(e)[:500]),
            )
        log(f"sync FAILED ({trigger}): {e}")
        return {"ok": False, "error": str(e)}
    finally:
        shutil.rmtree(tmp_dir, ignore_errors=True)
        conn.close()


def purge_excluded_messages() -> dict:
    """Remove archived messages belonging to currently excluded (blacklisted/folded/system) conversations."""
    conn = db.get_conn(readonly=False)
    db.init_db(conn)
    try:
        policy_map = load_policy_map(conn)
        excluded_ids = [
            cid for cid, (ct, fld, pol, _) in policy_map.items()
            if not db.effective_sync_enabled(ct, fld, pol)
        ]
        if not excluded_ids:
            return {"deleted": 0, "excluded_conversations": 0}
        before = conn.execute("SELECT COUNT(*) FROM messages").fetchone()[0]
        with conn:
            chunk = 200
            for i in range(0, len(excluded_ids), chunk):
                part = excluded_ids[i:i + chunk]
                placeholders = ",".join("?" for _ in part)
                conn.execute(f"DELETE FROM messages WHERE conversation_id IN ({placeholders})", part)
        after = conn.execute("SELECT COUNT(*) FROM messages").fetchone()[0]
        conn.execute("VACUUM;")
        return {"deleted": before - after, "remaining": after, "excluded_conversations": len(excluded_ids)}
    finally:
        conn.close()


def run_daemon(debounce_s: int, fallback_s: int, inc_days: int, daily_days: int) -> None:
    conn = db.get_conn(readonly=False)
    db.init_db(conn)
    conn.close()

    sync_once(inc_days, "startup", refresh_contacts=True)

    libc = ctypes.CDLL("libc.so.6", use_errno=True)
    fd = libc.inotify_init1(IN_NONBLOCK | IN_CLOEXEC)
    if fd < 0:
        raise OSError(ctypes.get_errno(), "inotify_init1 failed")

    mask = IN_MODIFY | IN_CLOSE_WRITE | IN_MOVED_TO | IN_CREATE
    wd = libc.inotify_add_watch(fd, WATCH_DIR.encode("utf-8"), ctypes.c_uint32(mask))
    if wd < 0:
        os.close(fd)
        raise OSError(ctypes.get_errno(), f"inotify_add_watch failed on {WATCH_DIR}")

    log(f"watching {WATCH_DIR} via Linux inotify (debounce={debounce_s}s, fallback={fallback_s}s, inc_days={inc_days})")
    last_sync = time.monotonic()
    last_daily = time.monotonic()
    dirty_since = None

    try:
        while True:
            now = time.monotonic()
            if dirty_since is not None:
                wait = max(0.5, debounce_s - (now - dirty_since))
            else:
                wait = max(1.0, fallback_s - (now - last_sync))
            r, _, _ = select.select([fd], [], [], min(wait, 30.0))
            if r:
                try:
                    data = os.read(fd, 65536)
                except BlockingIOError:
                    data = b""
                off = 0
                matched = False
                while off + 16 <= len(data):
                    _, _, _, name_len = struct.unpack_from("iIII", data, off)
                    off += 16
                    name = data[off:off + name_len].rstrip(b"\x00").decode("utf-8", "ignore")
                    off += name_len
                    if name.startswith("message_") and (".db" in name):
                        matched = True
                if matched and dirty_since is None:
                    dirty_since = time.monotonic()

            now = time.monotonic()
            did_sync = False
            if (now - last_daily) >= 86400:
                dirty_since = None
                sync_once(daily_days, "daily_backfill", refresh_contacts=True)
                last_sync = time.monotonic()
                last_daily = last_sync
                did_sync = True
            elif dirty_since is not None and (now - dirty_since) >= debounce_s:
                dirty_since = None
                sync_once(inc_days, "inotify", refresh_contacts=True)
                last_sync = time.monotonic()
                did_sync = True
            elif (now - last_sync) >= fallback_s:
                dirty_since = None
                sync_once(inc_days, "periodic", refresh_contacts=True)
                last_sync = time.monotonic()
                did_sync = True
            if did_sync:
                try:
                    import media_worker
                    media_worker.process_batch(limit=10, days=3)
                except Exception as me:
                    log(f"warn: media_worker batch error: {me}")
    finally:
        os.close(fd)


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--once", action="store_true", help="Run one sync and exit")
    ap.add_argument("--purge-excluded", action="store_true", help="Delete archived messages for excluded conversations")
    ap.add_argument("--days", type=int, default=1, help="Incremental lookback days")
    ap.add_argument("--daily-days", type=int, default=7, help="Daily backfill lookback days")
    ap.add_argument("--debounce", type=int, default=180, help="inotify debounce seconds")
    ap.add_argument("--fallback", type=int, default=1800, help="periodic fallback seconds")
    args = ap.parse_args()
    if args.purge_excluded:
        print(json.dumps(purge_excluded_messages(), ensure_ascii=False))
        return
    if args.once:
        res = sync_once(args.days, "manual", refresh_contacts=True)
        print(json.dumps(res, ensure_ascii=False))
        sys.exit(0 if res.get("ok") else 1)
    run_daemon(args.debounce, args.fallback, args.days, args.daily_days)


if __name__ == "__main__":
    main()

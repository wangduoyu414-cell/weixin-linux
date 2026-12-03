#!/usr/bin/env python3
"""
WeChat Archive Hub — Unified FastAPI service on 127.0.0.1:8799.
Provides:
  - Web Console (Blacklist & Folded-group manager, Chat reader + context, Bailian AI config/digests, Clickable live WeChat screen)
  - Bearer-authenticated REST API (/api/*) + OpenAPI (/docs)
  - Streamable HTTP MCP Server (/mcp) for desktop & mobile Agents
  - /agent-guide.md concise integration manual for any external Agent
"""
import asyncio
import base64
import hashlib
import hmac
import json
import os
import shutil
import sqlite3
import subprocess
import sys
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Dict, List, Optional

from fastapi import Depends, FastAPI, Header, HTTPException, Query, Request, Response
from fastapi.responses import FileResponse, HTMLResponse, JSONResponse, PlainTextResponse
from pydantic import BaseModel

sys.path.insert(0, str(Path(__file__).resolve().parent))
import archiver  # noqa: E402
import db  # noqa: E402
import media_worker  # noqa: E402

TZ_CN = timezone(timedelta(hours=8))
STATIC_DIR = Path(__file__).resolve().parent / "static"

WIN_X, WIN_Y, WIN_W, WIN_H = 494, 202, 292, 396
WIN = f"{WIN_X},{WIN_Y},{WIN_W},{WIN_H}"
CROP = "545,258,190,200"
SCREEN_W, SCREEN_H = 1280, 800
CENTER = (640, 358)

db.init_db()
AUTH = db.load_or_create_auth()
COOKIE_NAME = "wxhub_session"

app = FastAPI(
    title="WeChat Archive Hub",
    version="1.0.0",
    description="Personal WeChat archive, blacklist/fold filter, multimodal enrichment & AI Agent API/MCP hub.",
)


def fmt_ts(ts: Optional[float]) -> str:
    if not ts:
        return "-"
    return datetime.fromtimestamp(float(ts), TZ_CN).strftime("%Y-%m-%d %H:%M:%S")


def session_cookie_value() -> str:
    return hmac.new(
        AUTH["api_token"].encode("utf-8"),
        AUTH["web_password"].encode("utf-8"),
        hashlib.sha256,
    ).hexdigest()


def is_local_direct_request(request: Request) -> bool:
    """True only when accessed directly via localhost SSH tunnel (no reverse-proxy headers)."""
    if request.headers.get("cf-connecting-ip") or request.headers.get("x-forwarded-for"):
        return False
    host = (request.headers.get("host") or "").split(":")[0].lower()
    client_host = request.client.host if request.client else ""
    return host in ("127.0.0.1", "localhost") and client_host in ("127.0.0.1", "::1")


def verify_auth(
    request: Request,
    authorization: Optional[str] = Header(default=None),
    token: Optional[str] = Query(default=None),
) -> str:
    if authorization and authorization.lower().startswith("bearer "):
        cand = authorization[7:].strip()
        if hmac.compare_digest(cand, AUTH["api_token"]):
            return "bearer"
    if token and hmac.compare_digest(token.strip(), AUTH["api_token"]):
        return "query_token"
    if request.cookies.get(COOKIE_NAME) and hmac.compare_digest(
        request.cookies.get(COOKIE_NAME, ""), session_cookie_value()
    ):
        return "cookie"
    if is_local_direct_request(request):
        return "local_tunnel"
    raise HTTPException(status_code=401, detail="Unauthorized. Provide Bearer token or sign in.")


# -------------------- Live WeChat Xvfb helpers --------------------

def _capture_screen(mode: str = "full") -> bytes:
    p = f"/tmp/wxqr_{int(time.time() * 1000)}_{os.getpid()}.png"
    env = dict(os.environ, DISPLAY=":99")
    if mode == "screen":
        cmd = ["scrot", "-o", p]
    elif mode == "qr":
        cmd = ["scrot", "-a", CROP, "-o", p]
    else:
        cmd = ["scrot", "-a", WIN, "-o", p]
    subprocess.run(cmd, env=env, check=False, timeout=10)
    try:
        return Path(p).read_bytes()
    finally:
        try:
            os.unlink(p)
        except OSError:
            pass


def _remote_click(x: int, y: int) -> tuple[int, int]:
    cx = max(0, min(SCREEN_W - 1, int(x)))
    cy = max(0, min(SCREEN_H - 1, int(y)))
    env = dict(os.environ, DISPLAY=":99")
    subprocess.run(["xdotool", "mousemove", "--sync", str(cx), str(cy)], env=env, check=False, timeout=5)
    subprocess.run(["xdotool", "click", "1"], env=env, check=False, timeout=5)
    return cx, cy


def _get_wechat_runtime() -> dict:
    info = {"active": False, "memory_mb": 0.0, "likely_logged_in": False, "disk_free_gb": 0.0}
    try:
        out = subprocess.check_output(
            ["systemctl", "show", "wx-app.service", "-p", "ActiveState", "-p", "MemoryCurrent"],
            text=True,
            timeout=5,
        )
        kv = dict(line.split("=", 1) for line in out.strip().splitlines() if "=" in line)
        info["active"] = kv.get("ActiveState") == "active"
        mem_b = int(kv.get("MemoryCurrent", "0") or 0)
        if mem_b > 0 and mem_b < (1 << 50):
            info["memory_mb"] = round(mem_b / (1024 * 1024), 1)
            # Logged-in WeChat desktop reliably uses >150MB; login screen is ~45-80MB
            info["likely_logged_in"] = info["memory_mb"] >= 150.0
    except Exception:
        pass
    try:
        du = shutil.disk_usage("/")
        info["disk_free_gb"] = round(du.free / (1024 ** 3), 2)
        info["disk_used_pct"] = round((du.used / du.total) * 100, 1)
    except Exception:
        pass
    return info


# -------------------- Auth & Web Entry --------------------

class LoginBody(BaseModel):
    password: str


@app.post("/api/login")
def api_login(body: LoginBody, response: Response):
    if not (
        hmac.compare_digest(body.password, AUTH["web_password"])
        or hmac.compare_digest(body.password, AUTH["api_token"])
    ):
        raise HTTPException(status_code=401, detail="Invalid password")
    response.set_cookie(
        COOKIE_NAME,
        session_cookie_value(),
        httponly=True,
        samesite="lax",
        max_age=86400 * 30,
    )
    return {"ok": True}


@app.get("/", response_class=HTMLResponse)
def web_index(request: Request):
    # If accessed remotely without auth cookie, render minimal login gate
    if not is_local_direct_request(request):
        c = request.cookies.get(COOKIE_NAME, "")
        if not (c and hmac.compare_digest(c, session_cookie_value())):
            return HTMLResponse(
                """<!doctype html><html><head><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1">
                <title>WeChat Hub 登录</title>
                <style>body{font-family:-apple-system,sans-serif;background:#f5f6f8;display:flex;align-items:center;justify-content:center;min-height:100vh;margin:0}
                .card{background:#fff;padding:28px;border-radius:14px;box-shadow:0 4px 20px rgba(0,0,0,.08);width:320px}
                input{width:100%;box-sizing:border-box;padding:10px 12px;border:1px solid #d0d5dd;border-radius:8px;margin:12px 0;font-size:14px}
                button{width:100%;padding:10px;border:0;border-radius:8px;background:#0f172a;color:#fff;font-size:14px;cursor:pointer}
                .err{color:#dc2626;font-size:13px;margin-top:8px}</style></head><body>
                <div class="card"><h3 style="margin:0 0 6px">WeChat Archive Hub</h3><p style="margin:0;color:#64748b;font-size:13px">输入访问口令或 API Token</p>
                <input id="pw" type="password" placeholder="Password / Token"><button onclick="go()">登录</button><div id="e" class="err"></div></div>
                <script>async function go(){const r=await fetch('/api/login',{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify({password:document.getElementById('pw').value})});
                if(r.ok)location.reload();else document.getElementById('e').textContent='口令错误';}</script></body></html>""",
                status_code=200,
            )
    return HTMLResponse((STATIC_DIR / "index.html").read_text(encoding="utf-8"))


@app.get("/robots.txt", response_class=PlainTextResponse)
def robots_txt():
    return "User-agent: *\nDisallow: /\n"


# Legacy & live screen endpoints (authenticated)
@app.get("/full.png")
def img_full(_: str = Depends(verify_auth)):
    return Response(content=_capture_screen("full"), media_type="image/png", headers={"Cache-Control": "no-store"})


@app.get("/screen.png")
def img_screen(_: str = Depends(verify_auth)):
    return Response(content=_capture_screen("screen"), media_type="image/png", headers={"Cache-Control": "no-store"})


@app.get("/qr.png")
def img_qr(_: str = Depends(verify_auth)):
    return Response(content=_capture_screen("qr"), media_type="image/png", headers={"Cache-Control": "no-store"})


@app.get("/click", response_class=PlainTextResponse)
def live_click(x: int = 640, y: int = 508, _: str = Depends(verify_auth)):
    cx, cy = _remote_click(x, y)
    return f"OK {cx},{cy}"


@app.get("/refresh", response_class=PlainTextResponse)
def live_refresh(_: str = Depends(verify_auth)):
    _remote_click(CENTER[0], CENTER[1])
    time.sleep(0.8)
    return "OK"


# -------------------- Core Query Helpers (shared by REST & MCP) --------------------

def _build_allowed_filter_sql(include_excluded: bool = False) -> str:
    if include_excluded:
        return "1=1"
    return """
        (
            c.policy = 'force_include'
            OR (
                COALESCE(c.policy, 'auto') = 'auto'
                AND COALESCE(c.is_folded, 0) = 0
                AND COALESCE(c.conv_type, 'person') NOT IN ('system', 'official')
            )
        )
    """


def query_status() -> dict:
    conn = db.get_conn(readonly=True)
    try:
        total_msgs = conn.execute("SELECT COUNT(*) FROM messages").fetchone()[0]
        allowed_msgs = conn.execute(
            f"SELECT COUNT(*) FROM messages m LEFT JOIN conversations c ON m.conversation_id = c.conversation_id "
            f"WHERE {_build_allowed_filter_sql(False)}"
        ).fetchone()[0]
        min_ts, max_ts = conn.execute("SELECT MIN(ts), MAX(ts) FROM messages").fetchone()
        convs = conn.execute("SELECT conv_type, is_folded, policy FROM conversations").fetchall()
        c_stats = {"total": len(convs), "sync_enabled": 0, "blacklisted": 0, "folded_excluded": 0, "groups": 0, "persons": 0}
        for r in convs:
            en = db.effective_sync_enabled(r["conv_type"], int(r["is_folded"]), r["policy"])
            if en:
                c_stats["sync_enabled"] += 1
            if r["policy"] == "blacklist":
                c_stats["blacklisted"] += 1
            if int(r["is_folded"]) == 1 and r["policy"] == "auto":
                c_stats["folded_excluded"] += 1
            if r["conv_type"] == "group":
                c_stats["groups"] += 1
            elif r["conv_type"] in ("person", "openim"):
                c_stats["persons"] += 1
        runs = [
            dict(r)
            for r in conn.execute(
                "SELECT started_at, elapsed_s, trigger, lookback_days, exported_count, inserted_count, total_count, ok, error "
                "FROM sync_runs ORDER BY id DESC LIMIT 8"
            ).fetchall()
        ]
        for r in runs:
            r["started_time"] = fmt_ts(r["started_at"])
        db_mb = round(db.DB_PATH.stat().st_size / (1024 * 1024), 2) if db.DB_PATH.is_file() else 0.0
        media_done = {
            r["media_type"]: r["cnt"]
            for r in conn.execute("SELECT media_type, COUNT(*) AS cnt FROM media_assets WHERE status='done' GROUP BY media_type").fetchall()
        }
        return {
            "wechat": _get_wechat_runtime(),
            "archive": {
                "db_size_mb": db_mb,
                "total_messages": total_msgs,
                "agent_visible_messages": allowed_msgs,
                "time_start": fmt_ts(min_ts),
                "time_end": fmt_ts(max_ts),
                "latest_msg_ts": max_ts,
            },
            "media": {
                "image_done": media_done.get("image", 0),
                "voice_done": media_done.get("voice", 0),
                "video_done": media_done.get("video", 0),
                "total_done": sum(media_done.values()),
            },
            "conversations": c_stats,
            "recent_syncs": runs,
        }
    finally:
        conn.close()


def query_conversations(
    conv_type: str = "all",
    status_filter: str = "all",
    q: str = "",
    limit: int = 300,
) -> List[dict]:
    conn = db.get_conn(readonly=True)
    try:
        rows = conn.execute("""
            SELECT
                c.conversation_id, c.conv_type, c.display_name, c.remark, c.nick_name,
                c.is_folded, c.is_muted, c.is_pinned, c.policy, c.last_session_ts,
                COALESCE(ms.cnt, 0) AS msg_count,
                COALESCE(ms.last_ts, 0) AS last_msg_ts
            FROM conversations c
            LEFT JOIN (
                SELECT conversation_id, COUNT(*) AS cnt, MAX(ts) AS last_ts
                FROM messages GROUP BY conversation_id
            ) ms ON c.conversation_id = ms.conversation_id
            ORDER BY COALESCE(ms.last_ts, c.last_session_ts, 0) DESC, msg_count DESC
        """).fetchall()
        ql = q.strip().lower()
        out = []
        for r in rows:
            ct = r["conv_type"]
            if conv_type == "all" and ct in ("system", "official"):
                continue
            if conv_type != "all" and ct != conv_type:
                continue
            enabled = db.effective_sync_enabled(ct, int(r["is_folded"]), r["policy"])
            if status_filter == "enabled" and not enabled:
                continue
            if status_filter == "blacklisted" and r["policy"] != "blacklist":
                continue
            if status_filter == "folded" and int(r["is_folded"]) != 1:
                continue
            if status_filter == "excluded" and enabled:
                continue
            if ql:
                hay = f"{r['display_name']} {r['remark']} {r['nick_name']} {r['conversation_id']}".lower()
                if ql not in hay:
                    continue
            d = dict(r)
            d["sync_enabled"] = enabled
            d["last_time"] = fmt_ts(max(float(r["last_msg_ts"] or 0), float(r["last_session_ts"] or 0)))
            out.append(d)
            if len(out) >= limit:
                break
        return out
    finally:
        conn.close()


def _format_msg_row(r: sqlite3.Row) -> dict:
    body = r["enriched_content"] or r["content"]
    media_id = r["media_id"] or ""
    return {
        "dedup_key": r["dedup_key"],
        "conversation_id": r["conversation_id"],
        "chat_room": r["display_name"] or r["chat_room"] or r["conversation_id"],
        "conv_type": r["conv_type"] or ("group" if "@chatroom" in r["conversation_id"] else "person"),
        "sender": r["sender"],
        "sender_wxid": r["sender_wxid"],
        "is_self": bool(r["is_self"]),
        "ts": r["ts"],
        "time": fmt_ts(r["ts"]),
        "msg_type": r["msg_type"],
        "content": r["content"],
        "media_type": r["media_type"] or "",
        "media_id": media_id,
        "media_url": f"/api/media/{media_id}" if media_id else "",
        "media_transcript": r["media_transcript"] or "",
        "text": body,
    }


def query_messages(
    q: str = "",
    conversation_id: str = "",
    room: str = "",
    sender: str = "",
    days: int = 0,
    limit: int = 50,
    include_excluded: bool = False,
) -> List[dict]:
    conn = db.get_conn(readonly=True)
    try:
        where = [_build_allowed_filter_sql(include_excluded)]
        params: List[Any] = []
        if q.strip():
            where.append("(m.content LIKE ? OR m.enriched_content LIKE ? OR m.media_transcript LIKE ?)")
            pat = f"%{q.strip()}%"
            params.extend([pat, pat, pat])
        if conversation_id.strip():
            where.append("m.conversation_id = ?")
            params.append(conversation_id.strip())
        if room.strip():
            where.append("(COALESCE(c.display_name, m.chat_room) LIKE ? OR m.conversation_id LIKE ?)")
            rp = f"%{room.strip()}%"
            params.extend([rp, rp])
        if sender.strip():
            where.append("(m.sender LIKE ? OR m.sender_wxid LIKE ?)")
            sp = f"%{sender.strip()}%"
            params.extend([sp, sp])
        if days and days > 0:
            where.append("m.ts >= ?")
            params.append(time.time() - days * 86400)

        sql = f"""
            SELECT m.*, c.display_name, c.conv_type
            FROM messages m
            LEFT JOIN conversations c ON m.conversation_id = c.conversation_id
            WHERE {' AND '.join(where)}
            ORDER BY m.ts DESC
            LIMIT ?
        """
        params.append(max(1, min(500, int(limit))))
        return [_format_msg_row(r) for r in conn.execute(sql, params).fetchall()]
    finally:
        conn.close()


def query_context(dedup_key: str, before: int = 15, after: int = 15) -> dict:
    conn = db.get_conn(readonly=True)
    try:
        target = conn.execute(
            "SELECT m.*, c.display_name, c.conv_type FROM messages m "
            "LEFT JOIN conversations c ON m.conversation_id = c.conversation_id "
            "WHERE m.dedup_key = ?",
            (dedup_key,),
        ).fetchone()
        if not target:
            raise HTTPException(status_code=404, detail="Message not found")
        cid = target["conversation_id"]
        ts = target["ts"]
        prev_rows = conn.execute(
            "SELECT m.*, c.display_name, c.conv_type FROM messages m "
            "LEFT JOIN conversations c ON m.conversation_id = c.conversation_id "
            "WHERE m.conversation_id = ? AND m.ts <= ? AND m.dedup_key != ? "
            "ORDER BY m.ts DESC LIMIT ?",
            (cid, ts, dedup_key, max(0, min(50, before))),
        ).fetchall()
        next_rows = conn.execute(
            "SELECT m.*, c.display_name, c.conv_type FROM messages m "
            "LEFT JOIN conversations c ON m.conversation_id = c.conversation_id "
            "WHERE m.conversation_id = ? AND m.ts >= ? AND m.dedup_key != ? "
            "ORDER BY m.ts ASC LIMIT ?",
            (cid, ts, dedup_key, max(0, min(50, after))),
        ).fetchall()
        ordered = list(reversed(prev_rows)) + [target] + list(next_rows)
        return {
            "target_key": dedup_key,
            "conversation_id": cid,
            "chat_room": target["display_name"] or target["chat_room"] or cid,
            "messages": [_format_msg_row(r) for r in ordered],
        }
    finally:
        conn.close()


def update_conversation_policy(conversation_id: str, policy: str) -> dict:
    if policy not in ("auto", "blacklist", "force_include"):
        raise HTTPException(status_code=400, detail="policy must be auto | blacklist | force_include")
    conn = db.get_conn(readonly=False)
    try:
        row = conn.execute(
            "SELECT conversation_id, conv_type, is_folded, display_name FROM conversations WHERE conversation_id = ?",
            (conversation_id,),
        ).fetchone()
        now = int(time.time())
        if not row:
            ctype = db.classify_conversation(conversation_id, None, None)
            with conn:
                conn.execute(
                    "INSERT INTO conversations(conversation_id, conv_type, display_name, policy, updated_at) VALUES (?, ?, ?, ?, ?)",
                    (conversation_id, ctype, conversation_id, policy, now),
                )
            is_folded = 0
            display = conversation_id
        else:
            ctype = row["conv_type"]
            is_folded = int(row["is_folded"])
            display = row["display_name"]
            with conn:
                conn.execute(
                    "UPDATE conversations SET policy = ?, updated_at = ? WHERE conversation_id = ?",
                    (policy, now, conversation_id),
                )
        return {
            "ok": True,
            "conversation_id": conversation_id,
            "display_name": display,
            "policy": policy,
            "sync_enabled": db.effective_sync_enabled(ctype, is_folded, policy),
        }
    finally:
        conn.close()


# -------------------- REST API Endpoints --------------------

@app.get("/api/status")
def api_status(_: str = Depends(verify_auth)):
    return query_status()


@app.get("/api/auth-info")
def api_auth_info(request: Request, auth_via: str = Depends(verify_auth)):
    conn = db.get_conn(readonly=True)
    try:
        st = db.get_settings(conn)
    finally:
        conn.close()
    origin = st.get("public_base_url") or str(request.base_url).rstrip("/")
    return {
        "api_token": AUTH["api_token"],
        "web_password": AUTH["web_password"],
        "base_url": origin,
        "mcp_url": f"{origin}/mcp",
        "guide_url": f"{origin}/agent-guide.md",
        "docs_url": f"{origin}/docs",
        "auth_via": auth_via,
    }


@app.get("/api/conversations")
def api_conversations(
    type: str = Query(default="all"),
    status: str = Query(default="all"),
    q: str = Query(default=""),
    limit: int = Query(default=300, le=1000),
    _: str = Depends(verify_auth),
):
    items = query_conversations(conv_type=type, status_filter=status, q=q, limit=limit)
    return {"count": len(items), "items": items}


class PolicyBody(BaseModel):
    policy: str


@app.post("/api/conversations/{conversation_id}/policy")
def api_set_policy(conversation_id: str, body: PolicyBody, _: str = Depends(verify_auth)):
    return update_conversation_policy(conversation_id, body.policy)


@app.get("/api/messages/search")
def api_search_messages(
    q: str = Query(default=""),
    conversation_id: str = Query(default=""),
    room: str = Query(default=""),
    sender: str = Query(default=""),
    days: int = Query(default=0),
    limit: int = Query(default=50, le=500),
    include_excluded: bool = Query(default=False),
    _: str = Depends(verify_auth),
):
    items = query_messages(
        q=q,
        conversation_id=conversation_id,
        room=room,
        sender=sender,
        days=days,
        limit=limit,
        include_excluded=include_excluded,
    )
    return {"count": len(items), "items": items}


@app.get("/api/messages/recent")
def api_recent_messages(
    conversation_id: str = Query(default=""),
    room: str = Query(default=""),
    limit: int = Query(default=40, le=500),
    include_excluded: bool = Query(default=False),
    _: str = Depends(verify_auth),
):
    items = query_messages(
        conversation_id=conversation_id,
        room=room,
        limit=limit,
        include_excluded=include_excluded,
    )
    return {"count": len(items), "items": items}


@app.get("/api/messages/context")
def api_message_context(
    dedup_key: str = Query(...),
    before: int = Query(default=15, le=50),
    after: int = Query(default=15, le=50),
    _: str = Depends(verify_auth),
):
    return query_context(dedup_key, before=before, after=after)


@app.get("/api/media/{media_id}/meta")
def api_get_media_meta(media_id: str, _: str = Depends(verify_auth)):
    conn = db.get_conn(readonly=True)
    try:
        row = conn.execute("SELECT * FROM media_assets WHERE media_id = ?", (media_id,)).fetchone()
    finally:
        conn.close()
    if not row:
        raise HTTPException(status_code=404, detail="Media asset not found")
    d = dict(row)
    d["file_exists"] = bool(d.get("local_path") and Path(d["local_path"]).is_file())
    d["download_url"] = f"/api/media/{media_id}"
    d.pop("local_path", None)
    return d


class MediaProcessBody(BaseModel):
    limit: int = 15
    days: int = 7


@app.post("/api/media/process")
async def api_process_media(body: MediaProcessBody = MediaProcessBody(), _: str = Depends(verify_auth)):
    return await asyncio.to_thread(
        media_worker.process_batch,
        max(1, min(60, int(body.limit))),
        max(1, min(365, int(body.days))),
    )


@app.get("/api/media/{media_id}")
def api_get_media(media_id: str, _: str = Depends(verify_auth)):
    conn = db.get_conn(readonly=True)
    try:
        row = conn.execute("SELECT * FROM media_assets WHERE media_id = ?", (media_id,)).fetchone()
    finally:
        conn.close()
    if not row or not row["local_path"] or not Path(row["local_path"]).is_file():
        raise HTTPException(status_code=404, detail="Media asset not found or evicted from cache")
    return FileResponse(
        row["local_path"],
        media_type=row["mime_type"] or "application/octet-stream",
        headers={
            "X-Media-Type": row["media_type"],
            "X-Resolution-Tier": row["resolution_tier"],
        },
    )


class SyncBody(BaseModel):
    days: int = 1


@app.post("/api/sync")
async def api_sync(body: SyncBody = SyncBody(), _: str = Depends(verify_auth)):
    days = max(1, min(3650, int(body.days)))
    return await asyncio.to_thread(archiver.sync_once, days, "web_manual", True)


@app.post("/api/purge-excluded")
async def api_purge_excluded(_: str = Depends(verify_auth)):
    return await asyncio.to_thread(archiver.purge_excluded_messages)


# -------------------- AI Model Settings & Digest --------------------

@app.get("/api/settings")
def api_get_settings(_: str = Depends(verify_auth)):
    conn = db.get_conn(readonly=True)
    try:
        st = db.get_settings(conn)
    finally:
        conn.close()
    masked = dict(st)
    k = masked.get("api_key", "")
    masked["api_key_set"] = bool(k)
    masked["api_key_preview"] = (k[:6] + "..." + k[-4:]) if len(k) > 12 else ("***" if k else "")
    masked["api_key"] = ""
    return masked


class SettingsUpdate(BaseModel):
    api_base_url: Optional[str] = None
    api_key: Optional[str] = None
    vision_model: Optional[str] = None
    asr_model: Optional[str] = None
    text_model: Optional[str] = None
    daily_media_limit: Optional[str] = None
    auto_media_translate: Optional[str] = None
    public_base_url: Optional[str] = None


@app.post("/api/settings")
def api_save_settings(body: SettingsUpdate, _: str = Depends(verify_auth)):
    updates = {k: v for k, v in body.model_dump().items() if v is not None}
    # Don't overwrite saved API key with empty string unless explicitly cleared via special token
    if updates.get("api_key") == "":
        updates.pop("api_key", None)
    conn = db.get_conn(readonly=False)
    try:
        db.set_settings(conn, updates)
        return {"ok": True}
    finally:
        conn.close()


@app.post("/api/ai/test")
async def api_ai_test(_: str = Depends(verify_auth)):
    conn = db.get_conn(readonly=True)
    try:
        st = db.get_settings(conn)
    finally:
        conn.close()
    if not st.get("api_key"):
        raise HTTPException(status_code=400, detail="请先配置并保存 API Key")

    def _run():
        from openai import OpenAI
        client = OpenAI(api_key=st["api_key"], base_url=st["api_base_url"], timeout=25)
        resp = client.chat.completions.create(
            model=st["text_model"],
            messages=[{"role": "user", "content": "只回复 OK 两个字母"}],
            max_tokens=16,
        )
        return {
            "ok": True,
            "model": st["text_model"],
            "reply": (resp.choices[0].message.content or "").strip(),
        }

    try:
        return await asyncio.to_thread(_run)
    except Exception as e:
        raise HTTPException(status_code=502, detail=f"模型调用失败: {e}")


class DigestReq(BaseModel):
    hours: int = 24
    conversation_id: str = ""
    max_messages: int = 400


@app.get("/api/digests")
def api_list_digests(limit: int = 15, _: str = Depends(verify_auth)):
    conn = db.get_conn(readonly=True)
    try:
        rows = [
            dict(r)
            for r in conn.execute(
                "SELECT * FROM digests ORDER BY id DESC LIMIT ?", (max(1, min(50, limit)),)
            ).fetchall()
        ]
        for r in rows:
            r["created_time"] = fmt_ts(r["created_at"])
        return {"items": rows}
    finally:
        conn.close()


@app.post("/api/digests/run")
async def api_run_digest(req: DigestReq, _: str = Depends(verify_auth)):
    conn = db.get_conn(readonly=True)
    try:
        st = db.get_settings(conn)
    finally:
        conn.close()
    if not st.get("api_key"):
        raise HTTPException(status_code=400, detail="请先在「AI 模型与提炼」中配置 API Key")

    def _run():
        c = db.get_conn(readonly=False)
        try:
            since = time.time() - max(1, min(168, req.hours)) * 3600
            where = [_build_allowed_filter_sql(False), "m.ts >= ?"]
            params: List[Any] = [since]
            if req.conversation_id.strip():
                where.append("m.conversation_id = ?")
                params.append(req.conversation_id.strip())
            sql = f"""
                SELECT m.*, c.display_name, c.conv_type
                FROM messages m
                LEFT JOIN conversations c ON m.conversation_id = c.conversation_id
                WHERE {' AND '.join(where)}
                ORDER BY m.ts DESC
                LIMIT ?
            """
            params.append(max(20, min(800, req.max_messages)))
            rows = list(reversed(c.execute(sql, params).fetchall()))
            if not rows:
                return {"ok": False, "error": "该时间范围内没有可提炼的非黑名单消息"}

            lines = []
            for r in rows:
                room = r["display_name"] or r["chat_room"] or r["conversation_id"]
                body = (r["enriched_content"] or r["content"] or "").replace("\n", " ")[:300]
                lines.append(f"[{fmt_ts(r['ts'])[5:16]}] [{room}] {r['sender']}: {body}")
            transcript = "\n".join(lines)[:45000]

            from openai import OpenAI
            client = OpenAI(api_key=st["api_key"], base_url=st["api_base_url"], timeout=90)
            prompt = (
                "以下是最近微信聊天记录（已过滤黑名单与折叠群）。请用简洁中文提炼：\n"
                "1. **重点动态与关键结论**（按人/群归类，跳过寒暄和水话）\n"
                "2. **提到的工具、链接、报价、资源或机会**\n"
                "3. **需要跟进的事项/待办**（注明谁说的、在哪个对话里）\n\n"
                f"聊天记录（共 {len(rows)} 条）：\n{transcript}"
            )
            resp = client.chat.completions.create(
                model=st["text_model"],
                messages=[
                    {"role": "system", "content": "你是一个极简、务实的个人微信信息提炼助手，只输出干货，不编造事实。"},
                    {"role": "user", "content": prompt},
                ],
                temperature=0.2,
            )
            summary = (resp.choices[0].message.content or "").strip()
            now = int(time.time())
            scope = req.conversation_id.strip() or "all"
            with c:
                cur = c.execute(
                    "INSERT INTO digests(scope, conversation_id, period_hours, message_count, model, summary_md, created_at) "
                    "VALUES (?, ?, ?, ?, ?, ?, ?)",
                    (scope, req.conversation_id.strip(), req.hours, len(rows), st["text_model"], summary, now),
                )
            return {
                "ok": True,
                "id": cur.lastrowid,
                "message_count": len(rows),
                "model": st["text_model"],
                "summary_md": summary,
                "created_time": fmt_ts(now),
            }
        finally:
            c.close()

    try:
        return await asyncio.to_thread(_run)
    except Exception as e:
        raise HTTPException(status_code=502, detail=f"提炼失败: {e}")


# -------------------- External Agent Guide (/agent-guide.md) --------------------

@app.get("/agent-guide.md", response_class=PlainTextResponse)
def agent_guide(request: Request, _: str = Depends(verify_auth)):
    conn = db.get_conn(readonly=True)
    try:
        st = db.get_settings(conn)
    finally:
        conn.close()
    base = st.get("public_base_url") or str(request.base_url).rstrip("/")
    return f"""# WeChat Archive Hub — 外部 Agent 快速接入说明

本服务聚合微信小号的非黑名单、非折叠会话聊天记录（个人联系人 + 群聊），并逐步将图片/视频/语音转译并入消息正文，同时保留原图/原视频按需读取接口。

## 1. 鉴权方式
所有 `/api/*` 与 `/mcp` 请求均需携带 Header：
```http
Authorization: Bearer <YOUR_API_TOKEN>
```

## 2. 推荐方式 A：Remote MCP（电脑端 / 移动端支持 MCP 的 Agent 直接接入）
- **Endpoint**: `{base}/mcp` (Streamable HTTP, JSON-RPC 2.0)
- **Headers**: `Authorization: Bearer <YOUR_API_TOKEN>`
- **内置工具**:
  - `wx_status` — 查看微信在线状态、归档总量与同步健康度
  - `wx_list_conversations` — 列出活跃个人与群聊会话（含折叠/黑名单状态）
  - `wx_search_messages` — 按关键词、会话、发送人、天数检索（默认排除黑名单与折叠群）
  - `wx_recent_messages` — 拉取最近 N 条聊天记录
  - `wx_message_context` — 根据 `dedup_key` 拉取某条消息前后上下文
  - `wx_set_blacklist` — 将指定会话设为 `blacklist` / `auto` / `force_include`
  - `wx_get_digests` — 获取 AI 已提炼的重点摘要
  - `wx_get_media` — 按 `media_id` 直接读取高清原图（MCP 原生 image block）或原视频/原语音下载链接与清晰度信息

## 3. 推荐方式 B：REST API（OpenAPI 文档见 `{base}/docs`）
- `GET {base}/api/status` — 系统与微信健康状态
- `GET {base}/api/conversations?type=all&status=enabled&q=关键词` — 会话列表
- `POST {base}/api/conversations/{{conversation_id}}/policy` — Body: `{{"policy":"blacklist"|"auto"|"force_include"}}`
- `GET {base}/api/messages/search?q=显卡&days=7&limit=30` — 全文检索（每条含 `text`、`media_id`、`media_url`）
- `GET {base}/api/messages/recent?room=Vibe&limit=30` — 最新消息
- `GET {base}/api/messages/context?dedup_key=...&before=15&after=15` — 拉取上下文
- `GET {base}/api/media/{{media_id}}` — 按需下载解密后的原图/原视频/原音频做精细分析
- `POST {base}/api/sync` — 触发立即只读同步
- `POST {base}/api/digests/run` — Body: `{{"hours":24,"conversation_id":""}}` 触发 AI 摘要

## 4. 两级多模态分析规范（给外部强模型 Agent）
1. 先用 `wx_search_messages` / `wx_recent_messages` 阅读文字和云端粗转译内容。
2. 当某条消息包含非空 `media_id` 且需要逐字读表/识别精细细节时，直接用 `GET {base}/api/media/{{media_id}}`（带 Bearer Token）拉取原图/原视频自行分析。
"""


# -------------------- Remote MCP Server (/mcp, JSON-RPC 2.0) --------------------

MCP_TOOLS = [
    {
        "name": "wx_status",
        "description": "获取微信采集平台在线状态、归档消息总量、会话数与最近同步日志。",
        "inputSchema": {"type": "object", "properties": {}},
    },
    {
        "name": "wx_list_conversations",
        "description": "列出微信个人联系人、企微联系人与群聊会话清单，含折叠和黑名单策略状态。",
        "inputSchema": {
            "type": "object",
            "properties": {
                "type": {"type": "string", "enum": ["all", "person", "openim", "group"], "default": "all"},
                "status": {"type": "string", "enum": ["all", "enabled", "blacklisted", "folded", "excluded"], "default": "enabled"},
                "q": {"type": "string", "description": "按名称或ID过滤"},
                "limit": {"type": "integer", "default": 50},
            },
        },
    },
    {
        "name": "wx_search_messages",
        "description": "检索允许同步给 Agent 的微信聊天记录（自动排除黑名单与折叠群），返回正文、多媒体转译与原图 media_url。",
        "inputSchema": {
            "type": "object",
            "properties": {
                "q": {"type": "string", "description": "关键词"},
                "room": {"type": "string", "description": "会话/群名称模糊匹配"},
                "conversation_id": {"type": "string", "description": "精确会话 ID"},
                "sender": {"type": "string", "description": "发送人昵称过滤"},
                "days": {"type": "integer", "description": "最近 N 天，0 表示不限", "default": 7},
                "limit": {"type": "integer", "default": 30},
            },
        },
    },
    {
        "name": "wx_recent_messages",
        "description": "获取最近 N 条微信聊天记录（默认只含允许同步的非黑名单、非折叠会话）。",
        "inputSchema": {
            "type": "object",
            "properties": {
                "room": {"type": "string", "description": "可选：按会话名筛选"},
                "conversation_id": {"type": "string", "description": "可选：精确会话 ID"},
                "limit": {"type": "integer", "default": 30},
            },
        },
    },
    {
        "name": "wx_message_context",
        "description": "根据某条消息的 dedup_key 获取该会话中前后若干条完整上下文。",
        "inputSchema": {
            "type": "object",
            "required": ["dedup_key"],
            "properties": {
                "dedup_key": {"type": "string"},
                "before": {"type": "integer", "default": 15},
                "after": {"type": "integer", "default": 15},
            },
        },
    },
    {
        "name": "wx_set_blacklist",
        "description": "修改某个个人或群聊会话的同步策略：blacklist（拉黑）、auto（默认规则：非折叠即同步）、force_include（强制纳入）。",
        "inputSchema": {
            "type": "object",
            "required": ["conversation_id", "policy"],
            "properties": {
                "conversation_id": {"type": "string"},
                "policy": {"type": "string", "enum": ["blacklist", "auto", "force_include"]},
            },
        },
    },
    {
        "name": "wx_get_digests",
        "description": "获取最近由云端模型提炼好的微信聊天精华摘要。",
        "inputSchema": {
            "type": "object",
            "properties": {"limit": {"type": "integer", "default": 5}},
        },
    },
    {
        "name": "wx_get_media",
        "description": "按 media_id 读取原始媒体（图片会直接返回原图 image block 供精细视觉分析；视频/语音返回元信息、清晰度与带鉴权的下载 URL）。",
        "inputSchema": {
            "type": "object",
            "required": ["media_id"],
            "properties": {
                "media_id": {"type": "string", "description": "消息中返回的 media_id"},
            },
        },
    },
]


def _dispatch_mcp_tool(name: str, args: dict) -> Any:
    if name == "wx_status":
        return query_status()
    if name == "wx_list_conversations":
        return query_conversations(
            conv_type=args.get("type", "all"),
            status_filter=args.get("status", "enabled"),
            q=args.get("q", ""),
            limit=int(args.get("limit", 50)),
        )
    if name == "wx_search_messages":
        return query_messages(
            q=args.get("q", ""),
            room=args.get("room", ""),
            conversation_id=args.get("conversation_id", ""),
            sender=args.get("sender", ""),
            days=int(args.get("days", 7)),
            limit=int(args.get("limit", 30)),
        )
    if name == "wx_recent_messages":
        return query_messages(
            room=args.get("room", ""),
            conversation_id=args.get("conversation_id", ""),
            limit=int(args.get("limit", 30)),
        )
    if name == "wx_message_context":
        return query_context(
            dedup_key=args["dedup_key"],
            before=int(args.get("before", 15)),
            after=int(args.get("after", 15)),
        )
    if name == "wx_set_blacklist":
        return update_conversation_policy(args["conversation_id"], args["policy"])
    if name == "wx_get_digests":
        conn = db.get_conn(readonly=True)
        try:
            rows = [
                dict(r)
                for r in conn.execute(
                    "SELECT id, scope, period_hours, message_count, model, summary_md, created_at "
                    "FROM digests ORDER BY id DESC LIMIT ?",
                    (max(1, min(20, int(args.get("limit", 5)))),),
                ).fetchall()
            ]
            for r in rows:
                r["created_time"] = fmt_ts(r["created_at"])
            return rows
        finally:
            conn.close()
    raise ValueError(f"Unknown tool: {name}")


@app.post("/mcp")
async def mcp_endpoint(request: Request, _: str = Depends(verify_auth)):
    try:
        payload = await request.json()
    except Exception:
        return JSONResponse({"jsonrpc": "2.0", "id": None, "error": {"code": -32700, "message": "Parse error"}}, status_code=400)

    req_id = payload.get("id")
    method = payload.get("method", "")
    params = payload.get("params") or {}

    if method == "notifications/initialized":
        return Response(status_code=202)
    if method == "ping":
        return JSONResponse({"jsonrpc": "2.0", "id": req_id, "result": {}})
    if method == "initialize":
        return JSONResponse({
            "jsonrpc": "2.0",
            "id": req_id,
            "result": {
                "protocolVersion": "2025-03-26",
                "capabilities": {"tools": {}},
                "serverInfo": {"name": "wechat-archive-hub", "version": "1.0.0"},
            },
        })
    if method == "tools/list":
        return JSONResponse({"jsonrpc": "2.0", "id": req_id, "result": {"tools": MCP_TOOLS}})
    if method == "tools/call":
        tname = params.get("name", "")
        targs = params.get("arguments") or {}
        try:
            if tname == "wx_get_media":
                mid = str(targs.get("media_id") or "").strip()
                conn = db.get_conn(readonly=True)
                try:
                    row = conn.execute("SELECT * FROM media_assets WHERE media_id = ?", (mid,)).fetchone()
                    st = db.get_settings(conn)
                finally:
                    conn.close()
                if not row:
                    raise ValueError(f"media_id not found: {mid}")
                base = st.get("public_base_url") or str(request.base_url).rstrip("/")
                meta = {
                    "media_id": mid,
                    "media_type": row["media_type"],
                    "mime_type": row["mime_type"],
                    "resolution_tier": row["resolution_tier"],
                    "size_bytes": row["size_bytes"],
                    "transcript": row["transcript"],
                    "download_url": f"{base}/api/media/{mid}",
                }
                blocks = [{"type": "text", "text": json.dumps(meta, ensure_ascii=False, indent=2)}]
                lp = Path(row["local_path"]) if row["local_path"] else None
                if lp and lp.is_file() and (row["mime_type"] or "").startswith("image/") and lp.stat().st_size <= 8 * 1024 * 1024:
                    blocks.append({
                        "type": "image",
                        "data": base64.b64encode(lp.read_bytes()).decode("ascii"),
                        "mimeType": row["mime_type"],
                    })
                return JSONResponse({"jsonrpc": "2.0", "id": req_id, "result": {"content": blocks, "isError": False}})

            res = _dispatch_mcp_tool(tname, targs)
            return JSONResponse({
                "jsonrpc": "2.0",
                "id": req_id,
                "result": {
                    "content": [{"type": "text", "text": json.dumps(res, ensure_ascii=False, indent=2)}],
                    "isError": False,
                },
            })
        except Exception as e:
            return JSONResponse({
                "jsonrpc": "2.0",
                "id": req_id,
                "result": {
                    "content": [{"type": "text", "text": f"Error: {e}"}],
                    "isError": True,
                },
            })

    return JSONResponse(
        {"jsonrpc": "2.0", "id": req_id, "error": {"code": -32601, "message": f"Method not found: {method}"}},
        status_code=200,
    )

#!/usr/bin/env python3
"""
Multimodal media extractor & Bailian transcriber for WeChat Archive Hub.
- Voices (msg_type=34): media_0.db VoiceInfo (SILK v3) -> pilk + ffmpeg -> mp3 (cached) + qwen3-asr-flash transcript
- Images (msg_type=3):  message_0.db packed_info hash -> msg/attach/<md5(conv)>/YYYY-MM/Img/<hex>[_h||_t].dat
                        -> V2 AES/XOR + WXGF decrypt -> original jpg/png (cached) + qwen3.7-flash summary
- Videos (msg_type=43): message_0.db packed_info hash -> msg/video/YYYY-MM/<hex>.mp4 (or _thumb.jpg)
                        -> ffmpeg 3-frame storyboard -> qwen3.7-flash summary; original mp4 cached for deep analysis
- SHA-256 deduplication prevents duplicate API calls across forwarded group media.
- Strictly processes only Agent-visible (non-blacklisted, non-folded) conversations.
"""
import argparse
import base64
import hashlib
import io
import json
import os
import re
import shutil
import sqlite3
import subprocess
import sys
import tempfile
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Dict, List, Optional, Tuple

from PIL import Image

sys.path.insert(0, str(Path(__file__).resolve().parent))
import db  # noqa: E402

HEX32_RE = re.compile(rb"[0-9a-f]{32}")


def log(msg: str) -> None:
    ts = datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M:%S UTC")
    print(f"[{ts}] [media] {msg}", flush=True)


def _detect_img_ext_mime(raw: bytes) -> Tuple[str, str]:
    if raw.startswith(b"\x89PNG"):
        return ".png", "image/png"
    if raw.startswith(b"GIF8"):
        return ".gif", "image/gif"
    if raw.startswith(b"RIFF") and raw[8:12] == b"WEBP":
        return ".webp", "image/webp"
    return ".jpg", "image/jpeg"


def _make_llm_jpeg_b64(raw: bytes, max_side: int = 1024) -> str:
    """Downscale image for cheap cloud coarse summary while preserving full original on disk."""
    img = Image.open(io.BytesIO(raw))
    if img.mode not in ("RGB", "L"):
        img = img.convert("RGB")
    w, h = img.size
    if max(w, h) > max_side:
        scale = max_side / float(max(w, h))
        img = img.resize((max(16, int(w * scale)), max(16, int(h * scale))), Image.Resampling.LANCZOS)
    elif min(w, h) < 16:
        img = img.resize((max(16, w), max(16, h)))
    buf = io.BytesIO()
    img.save(buf, format="JPEG", quality=80)
    return "data:image/jpeg;base64," + base64.b64encode(buf.getvalue()).decode("ascii")


def _extract_video_storyboard_b64(mp4_path: Path) -> Optional[str]:
    """Extract up to 3 evenly spaced frames from mp4 and stitch into one storyboard JPEG."""
    tmp = Path(tempfile.mkdtemp(prefix="wx_vframe_"))
    try:
        # Probe duration
        dur = 0.0
        try:
            out = subprocess.check_output(
                ["ffprobe", "-v", "error", "-show_entries", "format=duration", "-of", "default=nw=1:nk=1", str(mp4_path)],
                text=True,
                timeout=10,
            ).strip()
            dur = max(0.0, float(out or 0))
        except Exception:
            dur = 0.0

        times = [0.2] if dur < 2.0 else [dur * 0.15, dur * 0.5, dur * 0.85]
        frames: List[Image.Image] = []
        for idx, t in enumerate(times):
            fp = tmp / f"f{idx}.jpg"
            subprocess.run(
                ["ffmpeg", "-y", "-ss", f"{t:.2f}", "-i", str(mp4_path), "-frames:v", "1", "-q:v", "4", str(fp)],
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                timeout=15,
                check=False,
            )
            if fp.is_file() and fp.stat().st_size > 100:
                im = Image.open(fp).convert("RGB")
                im.thumbnail((480, 480))
                frames.append(im)
        if not frames:
            return None
        total_w = sum(im.width for im in frames)
        max_h = max(im.height for im in frames)
        canvas = Image.new("RGB", (total_w, max_h), (0, 0, 0))
        x = 0
        for im in frames:
            canvas.paste(im, (x, 0))
            x += im.width
        buf = io.BytesIO()
        canvas.save(buf, format="JPEG", quality=80)
        return "data:image/jpeg;base64," + base64.b64encode(buf.getvalue()).decode("ascii")
    finally:
        shutil.rmtree(tmp, ignore_errors=True)


def _decode_silk_to_mp3_and_wav(silk_bytes: bytes, out_mp3: Path) -> Optional[bytes]:
    """Decode WeChat SILK v3 bytes to cached mp3 and return 16kHz wav bytes for ASR."""
    import pilk

    tmp = Path(tempfile.mkdtemp(prefix="wx_silk_"))
    try:
        silk_in = tmp / "in.silk"
        pcm_out = tmp / "out.pcm"
        wav_out = tmp / "out.wav"
        # Strip leading \x02 byte if present (WeChat prepends 0x02 before #!SILK_V3)
        payload = silk_bytes
        if payload.startswith(b"\x02#!SILK_V3"):
            payload = payload[1:]
        silk_in.write_bytes(payload)
        pilk.decode(str(silk_in), str(pcm_out), 24000)
        if not pcm_out.is_file() or pcm_out.stat().st_size == 0:
            return None
        # Convert 24kHz s16le mono PCM -> 16kHz mono wav (for ASR) and mp3 (for cache)
        subprocess.run(
            ["ffmpeg", "-y", "-f", "s16le", "-ar", "24000", "-ac", "1", "-i", str(pcm_out), "-ar", "16000", "-ac", "1", str(wav_out)],
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            timeout=15,
            check=True,
        )
        subprocess.run(
            ["ffmpeg", "-y", "-f", "s16le", "-ar", "24000", "-ac", "1", "-i", str(pcm_out), "-b:a", "32k", str(out_mp3)],
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            timeout=15,
            check=True,
        )
        os.chmod(out_mp3, 0o600)
        return wav_out.read_bytes()
    except Exception as e:
        log(f"silk decode error: {e}")
        return None
    finally:
        shutil.rmtree(tmp, ignore_errors=True)


def _call_vision(client, model: str, data_url: str, kind: str) -> str:
    if kind == "video":
        prompt = (
            "这是微信聊天视频的画面帧/封面。请用简洁中文（30~100字）说明视频核心内容、"
            "可见关键文字或物体，便于日后搜索定位。不要客套话。"
        )
    else:
        prompt = (
            "这是微信聊天图片。请用简洁中文（30~120字）概括图片核心含义；"
            "若是截图、表格、报价单或文档，请准确提取主题和关键数字/名称，便于日后检索定位。不要客套话。"
        )
    r = client.chat.completions.create(
        model=model,
        messages=[{"role": "user", "content": [{"type": "image_url", "image_url": {"url": data_url}}, {"type": "text", "text": prompt}]}],
        max_tokens=220,
    )
    return (r.choices[0].message.content or "").strip()


def _call_asr(client, model: str, wav_bytes: bytes) -> str:
    wav_url = "data:audio/wav;base64," + base64.b64encode(wav_bytes).decode("ascii")
    r = client.chat.completions.create(
        model=model,
        messages=[{"role": "user", "content": [{"type": "input_audio", "input_audio": {"data": wav_url, "format": "wav"}}]}],
        extra_body={"asr_options": {"enable_itn": True}},
    )
    return (r.choices[0].message.content or "").strip()


def _load_voice_map(key_bytes: bytes) -> Dict[str, bytes]:
    """Snapshot decrypt media_0.db -> map str(svr_id) -> voice_data bytes."""
    from chatlog_keeper import wechat_db

    src = db.WXID_DIR / "db_storage/message/media_0.db"
    if not src.is_file():
        return {}
    tmp = Path(tempfile.mkdtemp(prefix="wx_vdb_"))
    try:
        out = tmp / "media_0.db"
        if not wechat_db._decrypt_db_v4_snapshot(src, key_bytes, out):
            return {}
        c = sqlite3.connect(f"file:{out}?mode=ro", uri=True)
        try:
            return {str(svr_id): bytes(blob) for svr_id, blob in c.execute("SELECT svr_id, voice_data FROM VoiceInfo WHERE voice_data IS NOT NULL")}
        finally:
            c.close()
    finally:
        shutil.rmtree(tmp, ignore_errors=True)


def _load_packed_hashes_for_servers(key_bytes: bytes, needed: Dict[str, set]) -> Dict[str, str]:
    """
    Snapshot decrypt message_*.db and extract 32-hex hash from packed_info_data
    for requested (conversation_id -> set of server_id).
    Returns map str(server_id) -> hex32_hash.
    """
    from chatlog_keeper import wechat_db

    msg_dir = db.WXID_DIR / "db_storage/message"
    dbs = sorted(msg_dir.glob("message_[0-9]*.db"))
    if not dbs or not needed:
        return {}

    result: Dict[str, str] = {}
    tmp = Path(tempfile.mkdtemp(prefix="wx_mdb_"))
    try:
        for dbf in dbs:
            out = tmp / dbf.name
            if not wechat_db._decrypt_db_v4_snapshot(dbf, key_bytes, out):
                continue
            c = sqlite3.connect(f"file:{out}?mode=ro", uri=True)
            try:
                existing_tables = {r[0] for r in c.execute("SELECT name FROM sqlite_master WHERE type='table'")}
                for cid, svr_set in needed.items():
                    if not svr_set:
                        continue
                    tname = "Msg_" + hashlib.md5(cid.encode("utf-8")).hexdigest()
                    if tname not in existing_tables:
                        continue
                    placeholders = ",".join("?" for _ in svr_set)
                    q = f'SELECT server_id, packed_info_data FROM "{tname}" WHERE server_id IN ({placeholders})'
                    for sid, packed in c.execute(q, list(svr_set)):
                        if not packed:
                            continue
                        matches = HEX32_RE.findall(bytes(packed))
                        if matches:
                            result[str(sid)] = matches[0].decode("ascii")
            finally:
                c.close()
    finally:
        shutil.rmtree(tmp, ignore_errors=True)
    return result


def _find_image_dat(conv_id: str, hex_hash: str, ts: float) -> Tuple[Optional[Path], str]:
    """Locate highest-resolution .dat for (conv_id, hex_hash). Returns (path, tier)."""
    conv_md5 = hashlib.md5(conv_id.encode("utf-8")).hexdigest()
    base = db.WXID_DIR / "msg/attach" / conv_md5
    if not base.is_dir():
        return None, "missing"
    ym = datetime.fromtimestamp(ts, timezone.utc).strftime("%Y-%m") if ts else ""
    search_dirs = []
    if ym and (base / ym / "Img").is_dir():
        search_dirs.append(base / ym / "Img")
    for p in sorted(base.glob("*/Img"), reverse=True):
        if p not in search_dirs:
            search_dirs.append(p)

    # Prefer high-res / original before thumbnail
    for d in search_dirs:
        for suffix, tier in [("_h.dat", "original"), (".dat", "standard"), ("_t.dat", "thumb")]:
            cand = d / f"{hex_hash}{suffix}"
            if cand.is_file() and cand.stat().st_size > 128:
                return cand, tier
    return None, "missing"


def _find_video_file(hex_hash: str, ts: float) -> Tuple[Optional[Path], str]:
    """Locate .mp4 (original) or _thumb.jpg (thumb) under msg/video/YYYY-MM/."""
    vroot = db.WXID_DIR / "msg/video"
    if not vroot.is_dir():
        return None, "missing"
    ym = datetime.fromtimestamp(ts, timezone.utc).strftime("%Y-%m") if ts else ""
    search_dirs = []
    if ym and (vroot / ym).is_dir():
        search_dirs.append(vroot / ym)
    for p in sorted(vroot.glob("*"), reverse=True):
        if p.is_dir() and p not in search_dirs:
            search_dirs.append(p)

    for d in search_dirs:
        mp4 = d / f"{hex_hash}.mp4"
        if mp4.is_file() and mp4.stat().st_size > 1024:
            return mp4, "original"
    for d in search_dirs:
        th = d / f"{hex_hash}_thumb.jpg"
        if th.is_file() and th.stat().st_size > 128:
            return th, "thumb"
    return None, "missing"


def _decrypt_image_dat(dat_path: Path) -> Optional[bytes]:
    """Decrypt WeChat 4.x V2/V1/legacy .dat using true attach-root XOR key (fixes chatlog-keeper parent depth bug)."""
    from chatlog_keeper import wechat_image as wi

    raw = dat_path.read_bytes()
    if len(raw) < 16:
        return None
    variant = wi._detect_encrypt_variant(raw[:16])
    if variant != "v2":
        return wi.decrypt_wechat_dat(dat_path)

    v2_key = wi._V2_KEY_CACHE or wi.load_cached_v2_key()
    if not v2_key:
        return None
    # Derive XOR key from msg/attach root (not per-chat subdir), cached on function
    xk = getattr(_decrypt_image_dat, "_cached_xor_key", None)
    if xk is None:
        xk = wi.derive_v2_xor_key(db.WXID_DIR / "msg/attach")
        if xk is not None:
            _decrypt_image_dat._cached_xor_key = xk
    # Try derived xor_key first, then fallback to tail-inferred JPEG FFD9 / PNG IEND / 0x88
    cands = []
    if xk is not None:
        cands.append(xk)
    if len(raw) >= 2:
        cands.append(raw[-2] ^ 0xFF)
    cands.append(0x88)
    for cand in dict.fromkeys(cands):
        dec = wi._decrypt_v1v2(raw, v2_key, cand)
        if not dec:
            continue
        if dec[:4] == b"wxgf":
            jpg = wi.wxgf_to_jpeg(dec)
            if jpg:
                return jpg
            continue
        try:
            im = Image.open(io.BytesIO(dec))
            im.load()
            return dec
        except Exception:
            continue
    return None


def _today_done_count(conn: sqlite3.Connection) -> int:
    day_start = int(time.time()) - 86400
    return conn.execute(
        "SELECT COUNT(*) FROM media_assets WHERE status='done' AND updated_at >= ?",
        (day_start,),
    ).fetchone()[0]


def process_batch(limit: int = 15, days: int = 7) -> dict:
    """Process up to `limit` untranscribed image/voice/video messages in allowed conversations."""
    conn = db.get_conn(readonly=False)
    db.init_db(conn)
    st = db.get_settings(conn)
    if not st.get("api_key"):
        conn.close()
        return {"ok": False, "reason": "no_api_key", "processed": 0}
    if st.get("auto_media_translate", "true").lower() == "false":
        conn.close()
        return {"ok": True, "reason": "disabled", "processed": 0}

    daily_limit = max(0, int(st.get("daily_media_limit") or 200))
    used_today = _today_done_count(conn)
    remaining = max(0, daily_limit - used_today)
    if remaining == 0:
        conn.close()
        return {"ok": True, "reason": "daily_limit_reached", "used_today": used_today, "processed": 0}
    batch_n = min(limit, remaining)

    since_ts = time.time() - days * 86400 if days > 0 else 0
    rows = conn.execute(
        """
        SELECT m.dedup_key, m.conversation_id, m.server_id, m.msg_type, m.ts, m.content
        FROM messages m
        LEFT JOIN conversations c ON m.conversation_id = c.conversation_id
        WHERE m.msg_type IN (3, 34, 43)
          AND (m.media_id = '' OR m.media_id IS NULL)
          AND m.server_id != ''
          AND m.ts >= ?
          AND (
              c.policy = 'force_include'
              OR (
                  COALESCE(c.policy, 'auto') = 'auto'
                  AND COALESCE(c.is_folded, 0) = 0
                  AND COALESCE(c.conv_type, 'person') NOT IN ('system', 'official')
              )
          )
        ORDER BY m.ts DESC
        LIMIT ?
        """,
        (since_ts, batch_n),
    ).fetchall()

    if not rows:
        conn.close()
        return {"ok": True, "processed": 0, "reason": "nothing_pending"}

    key_bytes = db.load_wechat_key()
    if not key_bytes:
        conn.close()
        return {"ok": False, "reason": "missing_wechat_key", "processed": 0}

    from openai import OpenAI
    from chatlog_keeper import wechat_image as wi

    client = OpenAI(api_key=st["api_key"], base_url=st["api_base_url"], timeout=45)
    vision_model = st.get("vision_model") or "qwen3.7-flash"
    asr_model = st.get("asr_model") or "qwen3-asr-flash"

    # Preload voice blobs and packed hashes in bulk (1 snapshot per DB!)
    has_voice = any(r["msg_type"] == 34 for r in rows)
    voice_map = _load_voice_map(key_bytes) if has_voice else {}

    needed_packed: Dict[str, set] = {}
    for r in rows:
        if r["msg_type"] in (3, 43):
            needed_packed.setdefault(r["conversation_id"], set()).add(int(r["server_id"]))
    packed_map = _load_packed_hashes_for_servers(key_bytes, needed_packed) if needed_packed else {}

    stats = {"processed": 0, "voice": 0, "image": 0, "video": 0, "dedup_reused": 0, "missing_file": 0, "errors": 0}
    now = int(time.time())
    db.ensure_dirs()

    for r in rows:
        dkey = r["dedup_key"]
        cid = r["conversation_id"]
        sid = str(r["server_id"])
        mt = int(r["msg_type"])
        ts = float(r["ts"] or 0)
        orig_content = r["content"] or ""
        mid = "m_" + hashlib.sha256(dkey.encode("utf-8")).hexdigest()[:20]

        try:
            # ---------------- VOICE (34) ----------------
            if mt == 34:
                blob = voice_map.get(sid)
                if not blob:
                    stats["missing_file"] += 1
                    continue
                sha = hashlib.sha256(blob).hexdigest()
                cached = conn.execute("SELECT media_id, local_path, transcript FROM media_assets WHERE sha256=? AND status='done' LIMIT 1", (sha,)).fetchone()
                if cached and cached["transcript"]:
                    transcript = cached["transcript"]
                    mid = cached["media_id"]
                    stats["dedup_reused"] += 1
                else:
                    mp3_path = db.MEDIA_CACHE_DIR / f"{mid}.mp3"
                    wav_bytes = _decode_silk_to_mp3_and_wav(blob, mp3_path)
                    if not wav_bytes:
                        stats["errors"] += 1
                        continue
                    transcript = _call_asr(client, asr_model, wav_bytes)
                    with conn:
                        conn.execute(
                            """
                            INSERT OR REPLACE INTO media_assets(
                                media_id, dedup_key, conversation_id, media_type, sha256,
                                local_path, mime_type, resolution_tier, size_bytes, transcript, status, created_at, updated_at
                            ) VALUES (?, ?, ?, 'voice', ?, ?, 'audio/mpeg', 'original', ?, ?, 'done', ?, ?)
                            """,
                            (mid, dkey, cid, sha, str(mp3_path), mp3_path.stat().st_size, transcript, now, now),
                        )
                enriched = f"{orig_content} {transcript}".strip()
                with conn:
                    conn.execute(
                        "UPDATE messages SET media_id=?, media_type='voice', media_transcript=?, enriched_content=? WHERE dedup_key=?",
                        (mid, transcript, enriched, dkey),
                    )
                stats["voice"] += 1
                stats["processed"] += 1

            # ---------------- IMAGE (3) ----------------
            elif mt == 3:
                h32 = packed_map.get(sid)
                if not h32:
                    stats["missing_file"] += 1
                    continue
                dat_path, tier = _find_image_dat(cid, h32, ts)
                if not dat_path:
                    stats["missing_file"] += 1
                    continue
                raw_img = _decrypt_image_dat(dat_path)
                if not raw_img or len(raw_img) < 100:
                    stats["errors"] += 1
                    continue
                sha = hashlib.sha256(raw_img).hexdigest()
                cached = conn.execute("SELECT media_id, local_path, transcript FROM media_assets WHERE sha256=? AND status='done' LIMIT 1", (sha,)).fetchone()
                if cached and cached["transcript"]:
                    transcript = cached["transcript"]
                    mid = cached["media_id"]
                    stats["dedup_reused"] += 1
                else:
                    ext, mime = _detect_img_ext_mime(raw_img)
                    out_path = db.MEDIA_CACHE_DIR / f"{mid}{ext}"
                    out_path.write_bytes(raw_img)
                    os.chmod(out_path, 0o600)
                    data_url = _make_llm_jpeg_b64(raw_img)
                    transcript = _call_vision(client, vision_model, data_url, "image")
                    with conn:
                        conn.execute(
                            """
                            INSERT OR REPLACE INTO media_assets(
                                media_id, dedup_key, conversation_id, media_type, sha256,
                                local_path, mime_type, resolution_tier, size_bytes, transcript, status, created_at, updated_at
                            ) VALUES (?, ?, ?, 'image', ?, ?, ?, ?, ?, ?, 'done', ?, ?)
                            """,
                            (mid, dkey, cid, sha, str(out_path), mime, tier, len(raw_img), transcript, now, now),
                        )
                enriched = f"[图片概要] {transcript}"
                with conn:
                    conn.execute(
                        "UPDATE messages SET media_id=?, media_type='image', media_transcript=?, enriched_content=? WHERE dedup_key=?",
                        (mid, transcript, enriched, dkey),
                    )
                stats["image"] += 1
                stats["processed"] += 1

            # ---------------- VIDEO (43) ----------------
            elif mt == 43:
                h32 = packed_map.get(sid)
                if not h32:
                    stats["missing_file"] += 1
                    continue
                vpath, tier = _find_video_file(h32, ts)
                if not vpath:
                    stats["missing_file"] += 1
                    continue
                raw_v = vpath.read_bytes()
                sha = hashlib.sha256(raw_v).hexdigest()
                cached = conn.execute("SELECT media_id, local_path, transcript FROM media_assets WHERE sha256=? AND status='done' LIMIT 1", (sha,)).fetchone()
                if cached and cached["transcript"]:
                    transcript = cached["transcript"]
                    mid = cached["media_id"]
                    stats["dedup_reused"] += 1
                else:
                    if tier == "original":
                        out_path = db.MEDIA_CACHE_DIR / f"{mid}.mp4"
                        shutil.copy2(vpath, out_path)
                        os.chmod(out_path, 0o600)
                        mime = "video/mp4"
                        data_url = _extract_video_storyboard_b64(out_path)
                    else:
                        out_path = db.MEDIA_CACHE_DIR / f"{mid}.jpg"
                        shutil.copy2(vpath, out_path)
                        os.chmod(out_path, 0o600)
                        mime = "image/jpeg"
                        data_url = _make_llm_jpeg_b64(raw_v)
                    if not data_url:
                        stats["errors"] += 1
                        continue
                    transcript = _call_vision(client, vision_model, data_url, "video")
                    with conn:
                        conn.execute(
                            """
                            INSERT OR REPLACE INTO media_assets(
                                media_id, dedup_key, conversation_id, media_type, sha256,
                                local_path, mime_type, resolution_tier, size_bytes, transcript, status, created_at, updated_at
                            ) VALUES (?, ?, ?, 'video', ?, ?, ?, ?, ?, ?, 'done', ?, ?)
                            """,
                            (mid, dkey, cid, sha, str(out_path), mime, tier, out_path.stat().st_size, transcript, now, now),
                        )
                tag = "视频概要" if tier == "original" else "视频封面概要"
                enriched = f"{orig_content} [{tag}] {transcript}".strip()
                with conn:
                    conn.execute(
                        "UPDATE messages SET media_id=?, media_type='video', media_transcript=?, enriched_content=? WHERE dedup_key=?",
                        (mid, transcript, enriched, dkey),
                    )
                stats["video"] += 1
                stats["processed"] += 1

        except Exception as e:
            log(f"error processing {dkey} (type={mt}): {e}")
            stats["errors"] += 1

    conn.close()
    res = {"ok": True, **stats, "used_today": used_today + stats["processed"], "daily_limit": daily_limit}
    log(f"batch done: {json.dumps(res, ensure_ascii=False)}")
    return res


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--limit", type=int, default=15)
    ap.add_argument("--days", type=int, default=7)
    args = ap.parse_args()
    print(json.dumps(process_batch(limit=args.limit, days=args.days), ensure_ascii=False))


if __name__ == "__main__":
    main()

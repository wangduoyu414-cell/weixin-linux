#!/usr/bin/env python3
"""
Derive and cryptographically verify WeChat 4.x V2 image AES key from local UIN
(no process memory dump required once DB key is cached).
"""
import io
import re
import shutil
import struct
import sys
import tempfile
from pathlib import Path
from PIL import Image

sys.path.insert(0, "/opt/wx-archive")
import db  # noqa: E402
from chatlog_keeper import wechat_db, wechat_image as wi  # noqa: E402


def main() -> None:
    wxid_dir = db.resolve_wxid_dir()
    wxid = re.sub(r"_[0-9a-f]{4}$", "", wxid_dir.name)
    attach_root = wxid_dir / "msg/attach"
    dats = sorted(
        (p for p in attach_root.rglob("*.dat") if p.stat().st_size > 2000),
        key=lambda p: -p.stat().st_size,
    )
    if not dats:
        sys.exit("No .dat image files found yet under msg/attach.")

    samples = [p.read_bytes() for p in dats[:3]]
    xor_key = wi.derive_v2_xor_key(attach_root)
    if xor_key is None:
        sys.exit("Unable to derive V2 XOR key from msg/attach.")
    print(f"Account={wxid}  samples={len(samples)}  xor_key={hex(xor_key)}")

    valid_heads = (b"\xff\xd8\xff", b"\x89PNG", b"GIF8", b"RIFF", b"wxgf")

    def verify_uin(uin: int):
        k = wi.derive_v2_key_from_uin(uin, wxid)
        for s in samples:
            res = wi._decrypt_v1v2(s, k, xor_key)
            if not res or not any(res.startswith(h) for h in valid_heads):
                return None
            if res[:4] != b"wxgf":
                try:
                    im = Image.open(io.BytesIO(res))
                    im.load()
                except Exception:
                    return None
        return k

    cands = set()
    scan_files = (
        list((db.DATA_ROOT / "all_users").rglob("*"))
        + list((wxid_dir / "db_storage/MMKV").glob("*"))
        + list((wxid_dir / "config").rglob("*"))
    )
    for p in scan_files:
        if not p.is_file() or p.stat().st_size > 2 * 1024 * 1024:
            continue
        b = p.read_bytes()
        for m in re.findall(rb"[0-9]{6,10}", b):
            v = int(m)
            if (v & 0xFF) == xor_key:
                cands.add(v)
        for i in range(0, len(b) - 4):
            if b[i] == xor_key:
                v = struct.unpack_from("<I", b, i)[0]
                if 100000 <= v <= 4200000000:
                    cands.add(v)

    key = db.load_wechat_key()
    if key:
        tmp = Path(tempfile.mkdtemp(prefix="wx_uin_"))
        try:
            for rel in ("general/general.db", "contact/contact.db"):
                src = wxid_dir / "db_storage" / rel
                if not src.is_file():
                    continue
                out = tmp / src.name
                if wechat_db._decrypt_db_v4_snapshot(src, key, out):
                    b = out.read_bytes()
                    for m in re.findall(rb"[0-9]{6,10}", b):
                        v = int(m)
                        if (v & 0xFF) == xor_key:
                            cands.add(v)
        finally:
            shutil.rmtree(tmp, ignore_errors=True)

    print(f"Testing {len(cands)} candidate UINs...")
    for uin in cands:
        k = verify_uin(uin)
        if k:
            wi.save_cached_v2_key(k)
            print(f"SUCCESS: V2 image key derived and cached (UIN={uin}).")
            return
    sys.exit("Failed to find matching UIN.")


if __name__ == "__main__":
    main()

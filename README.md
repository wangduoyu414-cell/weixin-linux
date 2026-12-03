# weixin-linux — 无头 Linux 微信长期归档与多模态 AI 记忆中枢

基于 **官方原生 Linux 微信 4.1.13.x（钉版只收不发） + 一次性取钥 + Linux `inotify` 纯文件只读归档 + 多模态转译 + Remote MCP / REST API + Web 控制页** 打造的轻量级个人微信聊天记录采集平台。

专为 **低配 Linux VPS（1 核 2G RAM + 2G Swap）** 设计，全程无重型 Agent 框架、日常零进程注入、支持电脑与移动端外部 Agent 随时通过 HTTPS 安全访问。

---

## 核心特性

1. **钉版只读、极低维护成本**
   - `apt-mark hold wechat` 锁死版本，不追微信更新；
   - 仅首次运行一次 `chatlog-keeper` GDB 硬件断点取钥并缓存；日常采集完全不碰微信进程，通过 Linux 内核 **`inotify`** 事件驱动 + 防抖只读快照增量写入 SQLite + FTS5。
2. **自动排除微信折叠分组 + 网页黑名单管理**
   - 只读同步 `contact.db` / `session.db` 元数据，自动识别微信底层 **`flag & 0x10000000`** 折叠群聊并默认排除；
   - 除黑名单和折叠分组外，所有个人联系人（含新加好友）、企微联系人与群聊自动同步给 Agent；控制页支持一键切换「自动 / 拉黑 / 强制纳入」。
3. **两级多模态架构（云端低成本粗理解 + 外部 Agent 按需拉原图/原视频/原声精析）**
   - **图片**：UIN 确定性派生微信 4.x V2 图片 AES 密钥 + 真实 `msg/attach` 根级 XOR 键（自动处理 WXGF → JPEG），缓存高清原图并调低成本视觉模型生成可检索概要；
   - **语音**：解密 `media_0.db` 提取 SILK v3 → `pilk + ffmpeg` 转为标准 MP3 缓存 + ASR 转写并入原消息；
   - **视频**：优先匹配 `.mp4` 原视频并用 `ffmpeg` 均匀抽帧拼图理解（未下载时自动回退识别 `_thumb.jpg` 封面）；
   - **原件按需读取**：通过 `GET /api/media/{media_id}` 与 MCP `wx_get_media` 直接向外部强模型返回原图 `image` block 或原视频/原音频，并支持 SHA-256 去重与每日上限护栏。
4. **统一轻量 Web 控制页（FastAPI，常驻内存 ~35 MB）**
   - **会话与黑名单**：实时搜索、按类型/折叠/拉黑筛选、一键清理已排除旧消息；
   - **聊天记录查阅**：原文与转译内联呈现、原图查看、原声播放、点击展开前后 15 条上下文；
   - **AI 模型与提炼**：OpenAI 兼容接口（预置阿里云百炼 `qwen3.7-flash` + `qwen3-asr-flash` 低成本组合），支持连通性测试与一键生成精华简报；
   - **微信实时点击窗 & AI 接入**：网页内直接点击虚拟桌面任意坐标操作微信（免开 VNC），展示 Bearer Token、Remote MCP 配置与 `/agent-guide.md`。
5. **外网安全暴露 & 防爆盘护栏**
   - 通过 **Cloudflare Tunnel** 反代 `127.0.0.1:8799`，VPS 零新增开放端口；外网访问强制网页口令门禁与 API `Bearer Token` 校验（无鉴权统一返回 401）；
   - `systemd cgroups` 限制 `wx-app`（950M）、`wx-archiver`（400M）、`wx-hub`（400M）、`wx-tunnel`（180M）；
   - `wx-cleanup.timer` 每日自动清理 >30 天的微信视频/附件大缓存，并将 `media-cache` 控制在 4 GB LRU 上限内（绝不触碰数据库与已生成的文字转译）。

---

## 目录结构

```text
weixin-linux/
├── src/
│   ├── db.py              # SQLite + FTS5 schema、策略引擎、鉴权与配置
│   ├── archiver.py        # Linux inotify 只读采集守护进程 + contact.db 折叠识别
│   ├── media_worker.py    # 图片(V2/WXGF) / 语音(SILK) / 视频(ffmpeg) 解码与百炼转译
│   ├── server.py          # FastAPI 统一控制页、REST API、Remote MCP (/mcp)、实时点击窗
│   └── static/index.html  # 零外链纯原生 4-Tab Web 控制页
├── systemd/               # 全套 systemd 持久化 unit、cgroup 限额、每日缓存清理 timer、CF Tunnel
├── scripts/
│   ├── install.sh         # Ubuntu 24.04 x86_64 一键部署脚本
│   ├── derive_v2_image_key.py  # 确定性派生并校验微信 4.x V2 图片密钥
│   ├── wx-search          # 服务端命令行检索与状态巡检工具
│   └── wx-cleanup-cache   # 定时媒体缓存防爆盘脚本
├── docs/
│   └── AGENT_GUIDE.md     # 外部电脑/移动端 Agent 快速接入说明书
├── requirements.txt
├── .env.example
└── .gitignore
```

---

## 快速部署（Ubuntu 24.04 x86_64）

```bash
# 1. 安装官方 Linux 微信 .deb（如 4.1.13.x）
sudo apt install -y ./WeChatLinux_x86_64.deb
sudo apt-mark hold wechat

# 2. 运行一键安装脚本
sudo bash scripts/install.sh

# 3. 通过本地 SSH 隧道打开 http://127.0.0.1:8799 -> Tab 4「微信实时窗」扫码登录小号
ssh -N -L 8799:127.0.0.1:8799 <your-server>

# 4. 一次性抓取数据库主密钥与图片 V2 密钥
sudo systemctl stop wx-app.service
sudo DISPLAY=:99 HOME=/root CHATLOG_WECHAT_DATA_ROOT=/root/xwechat_files \
  /opt/wx-archive/venv/bin/chatlog-keeper extract-key --source wechat --method active --data-root /root/xwechat_files
sudo /opt/wx-archive/venv/bin/python3 /opt/wx-archive/derive_v2_image_key.py

# 5. 启动全部常驻服务
sudo systemctl enable --now wx-app.service wx-archiver.service

# 6. （可选）配置 Cloudflare Tunnel 外网 HTTPS 访问
sudo cp .env.example /etc/wx-cloudflared.env && sudo chmod 600 /etc/wx-cloudflared.env
# 编辑 /etc/wx-cloudflared.env 填入 TUNNEL_TOKEN 后：
sudo systemctl enable --now wx-tunnel.service
```

---

## 安全声明
- 本仓库**不包含**任何数据库文件、聊天记录、微信号硬编码、API Key、Bearer Token、微信解密密钥或 Cloudflare Tunnel Token。
- 所有敏感凭据均仅保存在目标服务器 `0600` 权限文件中（`/opt/wx-archive/auth.json`、`/opt/wx-archive/archive.sqlite`、`/etc/wx-cloudflared.env`）。
- 仅用于本人或已获明确授权账号的个人聊天记录归档与检索。

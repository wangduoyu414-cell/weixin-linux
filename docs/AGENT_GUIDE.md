# 外部 Agent 快速接入说明（电脑端 / 移动端）

本服务（WeChat Archive Hub）提供 **Remote MCP** 与 **REST API** 两种标准接入方式，支持任何外部强模型 Agent 检索过滤后的微信聊天记录、管理黑名单、阅读云端粗转译摘要，并按需拉取原图/原视频/原语音做精细化视觉/听觉分析。

## 1. 鉴权
所有 `/api/*` 与 `/mcp` 请求统一使用 Bearer Token（由服务端首次启动自动生成在 `/opt/wx-archive/auth.json`，也可在 Web 控制页 Tab 4 复制）：

```http
Authorization: Bearer <YOUR_API_TOKEN>
```

## 2. 方式 A：Remote MCP（推荐，Streamable HTTP / JSON-RPC 2.0）
```json
{
  "mcpServers": {
    "wechat-archive": {
      "url": "https://<YOUR_DOMAIN>/mcp",
      "headers": {
        "Authorization": "Bearer <YOUR_API_TOKEN>"
      }
    }
  }
}
```

### 内置 MCP 工具清单
| 工具名 | 说明 |
|---|---|
| `wx_status` | 查看微信在线状态、归档总量、媒体转译计数与同步日志 |
| `wx_list_conversations` | 列出个人联系人、企微联系人与群聊（含折叠/黑名单状态） |
| `wx_search_messages` | 检索允许同步的聊天记录（自动排除黑名单与折叠分组），返回正文、转译与 `media_id` |
| `wx_recent_messages` | 拉取最新 N 条消息（支持按会话名或 ID 过滤） |
| `wx_message_context` | 按 `dedup_key` 拉取某条消息前后 N 条完整上下文 |
| `wx_set_blacklist` | 修改会话策略：`blacklist` / `auto` / `force_include` |
| `wx_get_digests` | 获取已生成的 AI 精华提炼简报 |
| `wx_get_media` | 按 `media_id` 读取原件（图片直接返回 MCP `image` block 供强模型精细视觉分析；视频/语音返回元信息与下载链接） |

## 3. 方式 B：REST API
服务端同时在线提供 `/docs`（Swagger UI）与 `/agent-guide.md`：
- `GET /api/status`
- `GET /api/conversations?type=all&status=enabled&q=关键词`
- `POST /api/conversations/{conversation_id}/policy` — `{"policy":"blacklist"|"auto"|"force_include"}`
- `GET /api/messages/search?q=关键词&days=7&limit=30`
- `GET /api/messages/recent?room=群名&limit=30`
- `GET /api/messages/context?dedup_key=...&before=15&after=15`
- `GET /api/media/{media_id}` — 按需下载解密后的原图 / 原视频 / 原声 MP3（响应头附 `X-Resolution-Tier`）
- `GET /api/media/{media_id}/meta`
- `POST /api/sync` — 手动触发一次只读增量同步
- `POST /api/media/process` — 手动触发一批多模态转译
- `POST /api/digests/run` — 触发 AI 精华提炼

# Gmail MCP Extend

Google 官方 Gmail MCP 的两个补充工具。使用请求传入的 Google OAuth Bearer token 调用 Gmail API，不保存或刷新 token。

## 部署

可先将 `env.example` 复制为 `.env` 调整配置，然后启动：

```sh
docker compose up -d --build
```

MCP 地址：`http://localhost:3000/mcp`，Streamable HTTP。请求头：

```http
Authorization: Bearer <Google 官方 Gmail MCP 使用的 token>
```

仅挂载 `./data:/data`。默认按照请求的主机地址生成下载链接；使用反向代理或不同下载域名时，在 `.env` 设置 `PUBLIC_BASE_URL=https://你的服务域名`。

`CLEAN_ON_STARTUP=true`（默认）：每次服务启动或重启时清空 `/data` 内的邮件、附件和临时文件，保留挂载目录本身。设为 `false` 则保留下载缓存。修改 `.env` 后执行 `docker compose up -d` 使配置生效。

## 工具

| 工具 | 参数 | 保存内容 |
| --- | --- | --- |
| `save_email` | `id`、`userId="me"` | 原始邮件 EML，包含邮件正文、头部和 MIME 附件 |
| `save_attachment` | `messageId`、`id`、`userId="me"` | 指定附件的原始二进制文件，`id` 是 Gmail `attachmentId` |

参数对应 Google 官方 [messages.get](https://developers.google.com/workspace/gmail/api/reference/rest/v1/users.messages/get) 和 [messages.attachments.get](https://developers.google.com/workspace/gmail/api/reference/rest/v1/users.messages.attachments/get)。

两者都返回 `{"download_url": "http://服务地址:3000/files/..."}`。AI 直接 GET 此地址，将文件保存到工作区；下载无需鉴权或 token，只读取本地文件，不请求 Google。附件按 Gmail 官方 MCP 中的原始文件名保存。**工具不得向用户展示或转交这些链接；向用户展示来源时必须使用 Gmail 官方 MCP 返回的官方邮件地址。**

## 本地保存

- 调用保存工具时使用 Gmail `profile` 确认邮箱，按邮箱隔离文件；缓存命中后不再下载邮件或附件。GET 下载直接返回本地文件，不鉴权、不访问 Google；文件不存在时返回 404。
- 邮件保存到 `/data/<邮箱哈希>/<邮件ID>/message/<邮件ID>`，下载文件名为 `<邮件ID>.eml`。
- 附件保存到 `/data/<邮箱哈希>/<邮件ID>/attachments/<附件ID哈希>`。附件 ID 可能超过文件名长度限制，使用 SHA-256 作为固定文件名；请求 Google 时仍使用原 ID。
- 文件先写入同目录下的 `tmp` 前缀临时文件，完成后以 `os.replace` 原子改名；失败删除临时文件，GET 不提供临时文件。
- 同一次服务运行期间复用本地文件；跨重启保留需设置 `CLEAN_ON_STARTUP=false`。Gmail 返回的 Base64URL 数据在服务器解码，工具仅返回链接。当前实现会在内存中解析 Gmail JSON，再分块解码写盘。

## 验证

```sh
python -m unittest discover -s tests -v
```

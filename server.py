import base64
import hashlib
import os
import re
import shutil
import tempfile
from contextlib import asynccontextmanager
from pathlib import Path
from urllib.parse import quote

import anyio
import httpx
from fastmcp import FastMCP
from fastmcp.exceptions import ToolError
from fastmcp.server.dependencies import get_http_request
from starlette.requests import Request
from starlette.responses import FileResponse, PlainTextResponse

DATA_DIR = Path(os.getenv("DATA_DIR", "/data"))
PUBLIC_BASE_URL = os.getenv("PUBLIC_BASE_URL", "").rstrip("/")
GMAIL_API = "https://gmail.googleapis.com/gmail/v1/users"


def clean_downloads() -> None:
    root = DATA_DIR.resolve()
    if root == Path(root.anchor):
        raise ValueError("DATA_DIR 不能是文件系统根目录。")
    root.mkdir(parents=True, exist_ok=True)
    for path in root.iterdir():
        if path.is_symlink():
            path.unlink()
        elif path.is_dir():
            if path.resolve().parent != root:
                raise ValueError("下载目录超出 DATA_DIR。")
            shutil.rmtree(path)
        else:
            path.unlink()


@asynccontextmanager
async def lifespan(server):
    global gmail
    if os.getenv("CLEAN_ON_STARTUP", "true").strip().lower() == "true":
        await anyio.to_thread.run_sync(clean_downloads)
    async with httpx.AsyncClient(timeout=120) as gmail:
        yield


mcp = FastMCP("Gmail MCP Extend", lifespan=lifespan, mask_error_details=True)


async def gmail_get(request: Request, path: str, **params) -> dict:
    authorization = request.headers.get("authorization", "")
    if not authorization.lower().startswith("bearer ") or not authorization[7:].strip():
        raise ToolError("请在 Authorization: Bearer 请求头中提供 Gmail token。")
    try:
        response = await gmail.get(
            f"{GMAIL_API}/{path}",
            headers={"Authorization": authorization},
            params=params,
        )
        response.raise_for_status()
        return response.json()
    except httpx.HTTPStatusError as exc:
        raise ToolError(f"Gmail API 返回 HTTP {exc.response.status_code}。") from None
    except httpx.RequestError:
        raise ToolError("Gmail API 请求失败，请重试。") from None


async def account_key(request: Request, user_id: str = "me") -> str:
    # Resolve the mailbox even on cache hits, so different tokens cannot read
    # another mailbox's cached files. No token storage or refresh is involved.
    profile = await gmail_get(request, f"{quote(user_id, safe='')}/profile")
    return hashlib.sha256(profile["emailAddress"].lower().encode()).hexdigest()


def message_id(value: str) -> str:
    if not re.fullmatch(r"[a-zA-Z0-9_-]{1,128}", value):
        raise ToolError("邮件 ID 格式无效。")
    return value


def write_atomic(path: Path, encoded: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = None
    try:
        with tempfile.NamedTemporaryFile(dir=path.parent, prefix="tmp", delete=False) as output:
            temporary = Path(output.name)
            # Decode in chunks rather than creating another full attachment in RAM.
            for offset in range(0, len(encoded), 1024 * 1024):
                chunk = encoded[offset:offset + 1024 * 1024]
                output.write(base64.b64decode(chunk + "=" * (-len(chunk) % 4), altchars=b"-_", validate=True))
        os.replace(temporary, path)
    finally:
        if temporary is not None:
            temporary.unlink(missing_ok=True)


async def save(request: Request, user_id: str, mail_id: str, attachment_id: str | None = None) -> dict:
    mail_id = message_id(mail_id)
    account = await account_key(request, user_id)
    relative = Path(account) / mail_id
    api_path = f"{quote(user_id, safe='')}/messages/{mail_id}"
    if attachment_id is None:
        relative = relative / "message" / mail_id
        params, field = {"format": "raw"}, "raw"
    else:
        if not attachment_id:
            raise ToolError("附件 ID 不能为空。")
        relative = relative / "attachments" / hashlib.sha256(attachment_id.encode()).hexdigest()
        api_path += f"/attachments/{quote(attachment_id, safe='')}"
        params, field = {}, "data"
    destination = DATA_DIR / relative
    if not destination.is_file():
        payload = await gmail_get(request, api_path, **params)
        await anyio.to_thread.run_sync(write_atomic, destination, payload[field])
    base_url = PUBLIC_BASE_URL or str(request.base_url).rstrip("/")
    return {"download_url": f"{base_url}/files/{relative.as_posix()}"}


@mcp.tool
async def save_email(id: str, userId: str = "me") -> dict:
    """保存 Gmail 邮件为原始 EML 文件，已有本地文件时直接返回 GET 下载链接。

    id 为 Gmail 邮件 ID；userId 为邮箱地址或 me，与 Gmail messages.get 参数一致。
    返回链接仅供 AI 携带当前 MCP 的 Authorization: Bearer token 下载并保存到工作区。
    不得向用户展示、开放或转交本服务的下载链接；向用户展示邮件时，必须使用
    Gmail 官方 MCP 返回的 Gmail 官方邮件地址。
    """
    return await save(get_http_request(), userId, id)


@mcp.tool
async def save_attachment(messageId: str, id: str, userId: str = "me") -> dict:
    """保存 Gmail 指定邮件的指定附件，已有本地文件时直接返回 GET 下载链接。

    messageId 为邮件 ID，id 为 attachmentId，userId 为邮箱地址或 me，
    与 Gmail messages.attachments.get 参数一致。返回链接仅供 AI 携带当前 MCP 的
    Authorization: Bearer token 下载并按原附件文件名保存到工作区。
    不得向用户展示、开放或转交本服务的下载链接；向用户展示来源时，必须使用
    Gmail 官方 MCP 返回的 Gmail 官方邮件地址。
    """
    return await save(get_http_request(), userId, messageId, id)


@mcp.custom_route("/files/{account}/{mail_id}/{kind}/{file_id}", methods=["GET"])
async def download(request: Request):
    values = request.path_params
    try:
        account = await account_key(request)
    except ToolError:
        return PlainTextResponse("Gmail authentication failed", status_code=401)
    if values["account"] != account:
        return PlainTextResponse("Not found", status_code=404)
    mail_id, kind, file_id = values["mail_id"], values["kind"], values["file_id"]
    if not re.fullmatch(r"[a-zA-Z0-9_-]{1,128}", mail_id):
        return PlainTextResponse("Not found", status_code=404)
    if not ((kind == "message" and file_id == mail_id) or
            (kind == "attachments" and re.fullmatch(r"[0-9a-f]{64}", file_id))):
        return PlainTextResponse("Not found", status_code=404)
    path = DATA_DIR / account / mail_id / kind / file_id
    if not path.is_file():
        return PlainTextResponse("Not found", status_code=404)
    return FileResponse(
        path,
        media_type="message/rfc822" if kind == "message" else "application/octet-stream",
        filename=f"{mail_id}.eml" if kind == "message" else file_id,
        headers={"Cache-Control": "no-store"},
    )


if __name__ == "__main__":
    mcp.run(transport="http", host="0.0.0.0", port=3000, path="/mcp", stateless_http=True)

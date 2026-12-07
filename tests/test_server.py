import base64
import hashlib
import os
import tempfile
import unittest
from concurrent.futures import ThreadPoolExecutor
from contextlib import ExitStack
from pathlib import Path
from unittest.mock import patch

import httpx
from starlette.testclient import TestClient

import server


class StartupCleanupTests(unittest.IsolatedAsyncioTestCase):
    async def test_default_cleans_on_every_start_and_keeps_data_directory(self):
        with tempfile.TemporaryDirectory() as directory, patch.object(server, "DATA_DIR", Path(directory)), patch.dict(os.environ):
            os.environ.pop("CLEAN_ON_STARTUP", None)
            root = Path(directory)
            for _ in range(2):
                nested = root / "account" / "mail" / "attachments"
                nested.mkdir(parents=True)
                (nested / "attachment").write_bytes(b"cached attachment")
                (root / "tmpunfinished").write_bytes(b"partial download")
                async with server.lifespan(server.mcp):
                    self.assertTrue(root.is_dir())
                    self.assertEqual(list(root.iterdir()), [])

    async def test_false_preserves_downloads(self):
        with tempfile.TemporaryDirectory() as directory, patch.object(server, "DATA_DIR", Path(directory)), patch.dict(os.environ, {"CLEAN_ON_STARTUP": "false"}):
            cached = Path(directory) / "mail"
            cached.write_bytes(b"saved email")
            async with server.lifespan(server.mcp):
                self.assertEqual(cached.read_bytes(), b"saved email")

    async def test_true_creates_missing_data_directory(self):
        with tempfile.TemporaryDirectory() as directory, patch.object(server, "DATA_DIR", Path(directory) / "data"), patch.dict(os.environ, {"CLEAN_ON_STARTUP": "true"}):
            async with server.lifespan(server.mcp):
                self.assertTrue(server.DATA_DIR.is_dir())
                self.assertEqual(list(server.DATA_DIR.iterdir()), [])


class ServerTests(unittest.TestCase):
    def setUp(self):
        self.stack = ExitStack()
        self.addCleanup(self.stack.close)
        self.directory = Path(self.stack.enter_context(tempfile.TemporaryDirectory()))
        self.stack.enter_context(patch.object(server, "DATA_DIR", self.directory))
        self.stack.enter_context(patch.object(server, "PUBLIC_BASE_URL", "https://downloads.example"))
        self.requests = []
        self.status = 200
        self.email = b"From: a@example.com\r\nSubject: Test\r\n\r\nHello\r\n"
        self.attachment = bytes(range(256)) * 8193
        real_client = httpx.AsyncClient
        self.stack.enter_context(patch.object(
            server.httpx, "AsyncClient",
            side_effect=lambda **kwargs: real_client(transport=httpx.MockTransport(self.google), **kwargs),
        ))
        self.client = self.stack.enter_context(TestClient(server.mcp.http_app(stateless_http=True, json_response=True)))

    def google(self, request):
        self.requests.append(request)
        token = request.headers.get("authorization")
        if token not in ("Bearer token-a", "Bearer token-b", "Bearer refreshed-a"):
            return httpx.Response(401)
        if request.url.path.endswith("/profile"):
            email = "b@example.com" if token == "Bearer token-b" else "a@example.com"
            return httpx.Response(200, json={"emailAddress": email})
        if self.status != 200:
            return httpx.Response(self.status)
        is_attachment = "/attachments/" in request.url.path
        data = self.attachment if is_attachment else self.email
        if not is_attachment:
            self.assertEqual(request.url.params["format"], "raw")
        return httpx.Response(200, json={
            "data" if is_attachment else "raw": base64.urlsafe_b64encode(data).decode().rstrip("="),
        })

    def rpc(self, method, params=None, token="token-a"):
        headers = {"Accept": "application/json, text/event-stream", "MCP-Protocol-Version": "2025-03-26"}
        if token:
            headers["Authorization"] = f"Bearer {token}"
        response = self.client.post("/mcp", headers=headers, json={
            "jsonrpc": "2.0", "id": 1, "method": method, "params": params or {},
        })
        self.assertEqual(response.status_code, 200, response.text)
        return response.json()["result"]

    def call(self, name, arguments, token="token-a"):
        return self.rpc("tools/call", {"name": name, "arguments": arguments}, token)

    def get_file(self, result, token=None):
        url = result["structuredContent"]["download_url"]
        headers = {"Authorization": f"Bearer {token}"} if token else {}
        return self.client.get(url, headers=headers)

    def test_exactly_two_tools_with_official_parameters_and_instructions(self):
        tools = {tool["name"]: tool for tool in self.rpc("tools/list")["tools"]}
        self.assertEqual(set(tools), {"save_email", "save_attachment"})
        self.assertEqual(set(tools["save_email"]["inputSchema"]["properties"]), {"id", "userId"})
        self.assertEqual(set(tools["save_attachment"]["inputSchema"]["properties"]), {"messageId", "id", "userId"})
        for tool in tools.values():
            self.assertIn("工作区", tool["description"])
            self.assertIn("不得向用户", tool["description"])
            self.assertIn("Gmail 官方", tool["description"])

    def test_email_cache_survives_refreshed_token_and_downloads_as_eml(self):
        first = self.call("save_email", {"id": "18abc"})
        download = self.get_file(first)
        self.assertEqual(download.status_code, 200)
        self.assertEqual(download.content, self.email)
        self.assertIn("18abc.eml", download.headers["content-disposition"])
        second = self.call("save_email", {"id": "18abc", "userId": "a@example.com"}, token="refreshed-a")
        self.assertEqual(first["structuredContent"], second["structuredContent"])
        content_requests = [r for r in self.requests if not r.url.path.endswith("/profile")]
        self.assertEqual(len(content_requests), 1)
        self.assertEqual(content_requests[0].headers["authorization"], "Bearer token-a")
        files = [path for path in self.directory.rglob("*") if path.is_file()]
        self.assertEqual([path.name for path in files], ["18abc"])

    def test_long_attachment_id_binary_cache_and_message_isolation(self):
        attachment_id = "ANG-" + "a" * 600
        result = self.call("save_attachment", {"messageId": "18abc", "id": attachment_id})
        self.assertEqual(self.get_file(result).content, self.attachment)
        repeated = self.call("save_attachment", {"messageId": "18abc", "id": attachment_id})
        self.assertEqual(result["structuredContent"], repeated["structuredContent"])
        other = self.call("save_attachment", {"messageId": "18def", "id": attachment_id})
        self.assertNotEqual(result["structuredContent"], other["structuredContent"])
        attachment_requests = [r for r in self.requests if "/attachments/" in r.url.path]
        self.assertEqual(len(attachment_requests), 2)
        self.assertTrue(attachment_requests[0].url.path.endswith(attachment_id))
        files = [path for path in self.directory.rglob("*") if path.is_file()]
        self.assertEqual(len(files), 2)
        self.assertTrue(all(path.name == hashlib.sha256(attachment_id.encode()).hexdigest() for path in files))

    def test_download_needs_no_auth_and_never_calls_google(self):
        email = self.call("save_email", {"id": "18abc"})
        attachment = self.call("save_attachment", {"messageId": "18abc", "id": "attachment-id"})
        with patch.object(server, "gmail_get", side_effect=AssertionError("GET must not call Google")) as google:
            for result, content in [(email, self.email), (attachment, self.attachment)]:
                for token in (None, "invalid", "token-b"):
                    response = self.get_file(result, token=token)
                    self.assertEqual(response.status_code, 200)
                    self.assertEqual(response.content, content)
            url = email["structuredContent"]["download_url"].replace("/18abc/message/18abc", "/missing/message/missing")
            self.assertEqual(self.client.get(url).status_code, 404)
            google.assert_not_called()

    def test_save_tools_use_token_and_separate_mailbox_caches(self):
        result = self.call("save_email", {"id": "18abc"})
        self.assertTrue(self.call("save_email", {"id": "18abc"}, token=None)["isError"])
        self.assertTrue(self.call("save_email", {"id": "18abc"}, token="invalid")["isError"])
        other = self.call("save_email", {"id": "18abc"}, token="token-b")
        self.assertNotEqual(result["structuredContent"], other["structuredContent"])

    def test_upstream_failure_and_bad_ids_leave_no_saved_files(self):
        self.status = 404
        result = self.call("save_attachment", {"messageId": "18abc", "id": "missing"})
        self.assertTrue(result["isError"])
        self.assertTrue(self.call("save_email", {"id": "../outside"})["isError"])
        self.assertFalse(any(path.is_file() for path in self.directory.rglob("*")))

    def test_atomic_commit_cleanup_and_temporary_files_not_served(self):
        destination = self.directory / "atomic" / "18abc"
        encoded = base64.urlsafe_b64encode(self.email).decode()
        real_replace = server.os.replace

        def check_replace(source, target):
            self.assertTrue(Path(source).name.startswith("tmp"))
            self.assertEqual(Path(source).parent, destination.parent)
            self.assertEqual(Path(source).read_bytes(), self.email)
            self.assertFalse(destination.exists())
            real_replace(source, target)

        with patch.object(server.os, "replace", side_effect=check_replace):
            server.write_atomic(destination, encoded)
        with self.assertRaises(ValueError):
            server.write_atomic(destination, "!invalid!")
        self.assertEqual(destination.read_bytes(), self.email)
        with patch.object(server.os, "replace", side_effect=OSError("disk failure")):
            with self.assertRaises(OSError):
                server.write_atomic(destination, encoded)
        self.assertEqual(list(destination.parent.iterdir()), [destination])
        result = self.call("save_email", {"id": "18abc"})
        url = result["structuredContent"]["download_url"].rsplit("/", 1)[0] + "/tmpunfinished"
        response = self.client.get(url)
        self.assertEqual(response.status_code, 404)

    def test_concurrent_atomic_writes_always_leave_one_complete_file(self):
        destination = self.directory / "concurrent" / "18abc"
        contents = [b"A" * 1100000, b"B" * 1200000]
        with ThreadPoolExecutor(max_workers=2) as pool:
            futures = [pool.submit(server.write_atomic, destination, base64.urlsafe_b64encode(data).decode()) for data in contents]
            for future in futures:
                future.result()
        self.assertIn(destination.read_bytes(), contents)
        self.assertEqual(list(destination.parent.iterdir()), [destination])


if __name__ == "__main__":
    unittest.main()

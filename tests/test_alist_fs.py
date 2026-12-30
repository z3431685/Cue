"""AList 文件系统读写客户端与 HTTP 接口测试。"""

import json
from urllib.parse import unquote, urlsplit

import pytest
from fastapi.testclient import TestClient

from cinebridge.alist_fs import AlistFs, normalize_alist_path


class FakeResponse:
    """模拟 httpx 响应，支持 JSON 与流式读取。"""

    def __init__(self, payload=None, status_code=200, raw=b""):
        self.status_code = status_code
        self.is_success = 200 <= status_code < 300
        self._payload = payload
        self._raw = raw

    def json(self):
        if self._payload is None:
            raise ValueError("no json")
        return self._payload

    def raise_for_status(self):
        if self.status_code >= 400:
            raise RuntimeError(f"http {self.status_code}")

    def iter_bytes(self):
        if self._raw:
            yield self._raw
        elif self._payload is not None:
            yield json.dumps(self._payload).encode()


class FakeHttp:
    """按请求路径返回预置 AList 响应的测试客户端。"""

    def __init__(self):
        self.calls = []
        self.list_items = [{"name": "note.txt", "size": 5, "is_dir": False, "modified": "2026-01-01"}]
        self.raw_text = b"hello"
        self.write_status = 200
        self.expired_once = False
        self.last_auth = []

    def _record(self, method, url, headers=None, **kwargs):
        self.calls.append((method, url, dict(headers or {}), kwargs))
        self.last_auth.append((headers or {}).get("Authorization", ""))
        path = urlsplit(url).path.lstrip("/")
        if self.expired_once and self.last_auth[-1] != "fresh-token":
            self.expired_once = False
            return FakeResponse({"code": 401, "message": "token expired"}, 401)
        if path == "api/auth/login":
            return FakeResponse({"code": 200, "data": {"token": "fresh-token"}})
        if path == "api/fs/list":
            return FakeResponse(
                {"code": 200, "data": {"content": self.list_items, "total": len(self.list_items), "write": True, "provider": "Local"}}
            )
        if path == "api/fs/get":
            return FakeResponse(
                {
                    "code": 200,
                    "data": {"name": "note.txt", "size": len(self.raw_text), "is_dir": False, "raw_url": "http://alist.local/p/note.txt"},
                }
            )
        if path == "api/fs/search":
            return FakeResponse({"code": 200, "data": {"content": self.list_items, "total": 1}})
        if path == "api/fs/mkdir":
            return FakeResponse({"code": 200, "data": None})
        if path == "api/fs/rename":
            return FakeResponse({"code": 200, "data": None})
        if path == "api/fs/remove":
            return FakeResponse({"code": 200, "data": None})
        if path == "api/fs/put":
            return FakeResponse(
                {"code": self.write_status, "message": "not found" if self.write_status != 200 else "success"},
                status_code=self.write_status,
            )
        if path == "api/fs/form":
            return FakeResponse({"code": 200, "data": {"task": {"id": "t1"}}})
        if path == "p/note.txt":
            return FakeResponse(raw=self.raw_text)
        return FakeResponse({"code": 404, "message": "not found"}, 404)

    def post(self, url, **kwargs):
        return self._record("POST", url, **kwargs)

    def get(self, url, **kwargs):
        return self._record("GET", url, **kwargs)

    def request(self, method, url, **kwargs):
        return self._record(method, url, **kwargs)

    def stream(self, method, url, **kwargs):
        resp = self._record(method, url, **kwargs)
        if resp.status_code != 200:
            resp.raise_for_status()
        return _FakeStream(resp)


class _FakeStream:
    def __init__(self, resp):
        self._resp = resp

    def __enter__(self):
        return self._resp

    def __exit__(self, *args):
        return False


def test_normalize_alist_path_rejects_traversal_and_root_escape():
    assert normalize_alist_path("a//b/c", "/") == "/a/b/c"
    assert normalize_alist_path("/cue/notes", "/cue") == "/cue/notes"
    for bad in ("/../etc", "/cue/../../etc", "a//b/../c", "/cue\\notes", "/cue/\x00bad", "/other/path"):
        with pytest.raises(ValueError):
            normalize_alist_path(bad, "/cue")


def test_alist_fs_read_write_and_auth():
    http = FakeHttp()
    cfg = {"url": "http://alist.local:5244/", "token": "Bearer my-token", "root": "/cue"}
    fs = AlistFs(cfg, http=http, connection_id="conn-1")

    assert fs.token == "my-token"
    listed = fs.list("/cue")
    assert listed["path"] == "/cue"
    assert listed["content"][0]["name"] == "note.txt"
    assert listed["write"] is True
    assert http.calls[0][2]["Authorization"] == "my-token"

    content = fs.read("/cue/note.txt")
    assert content["encoding"] == "utf-8"
    assert content["content"] == "hello"
    assert http.last_auth[-1] == "", "令牌不得转发到文件直链"

    written = fs.write("/cue/中文/新文件.txt", "你好")
    assert written["path"] == "/cue/中文/新文件.txt"
    assert written["size"] == 6
    put = next(c for c in http.calls if c[0] == "PUT")
    assert unquote(put[2]["File-Path"]) == "/cue/中文/新文件.txt"
    assert put[3]["content"] == "你好".encode()

    fs.mkdir("/cue/中文")
    fs.rename("/cue/中文/新文件.txt", "改名.txt")
    fs.remove("/cue/中文/改名.txt")
    assert fs.test()["message"] == "AList 连接成功，目录可读且可写"


def test_alist_fs_refreshes_expired_token_with_local_credentials():
    http = FakeHttp()
    http.expired_once = True
    fs = AlistFs(
        {"url": "http://alist.local", "token": "old", "username": "admin", "password": "secret"},
        http=http,
        connection_id="conn-2",
    )
    assert fs.list("/")["total"] == 1
    assert fs.token == "fresh-token"
    assert any(c[1].endswith("/api/auth/login") for c in http.calls)


def test_alist_fs_write_falls_back_to_form():
    http = FakeHttp()
    http.write_status = 404
    fs = AlistFs({"url": "http://alist.local", "token": "tok"}, http=http)
    result = fs.write("/a.txt", b"data")
    assert result["size"] == 4
    assert any(c[1].endswith("/api/fs/form") for c in http.calls)


def _make_client(tmp_path, monkeypatch, fake_http):
    from cinebridge.app import create_app

    def factory(cfg, connection_id=""):
        return AlistFs(cfg, http=fake_http, connection_id=connection_id)

    monkeypatch.setattr("cinebridge.app.AlistFs", factory)
    application = create_app(tmp_path, worker=False, use_default_source=False)
    client = TestClient(application)
    client.headers["Authorization"] = "Bearer " + application.state.store.token
    return client, application


def test_alist_fs_api_config_secret_redaction_and_files(tmp_path, monkeypatch):
    http = FakeHttp()
    c, app = _make_client(tmp_path, monkeypatch, http)

    saved = c.post(
        "/api/alist/fs/config",
        json={"url": "http://alist.local:5244/", "token": "super-secret-token", "root": "/cue"},
    )
    assert saved.status_code == 200
    assert saved.json() == {
        "url": "http://alist.local:5244",
        "root": "/cue",
        "has_token": True,
        "token_masked": "*******",
        "configured": True,
    }
    assert "super-secret-token" not in saved.text
    assert "super-secret-token" not in c.get("/api/alist/fs/config").text
    assert "super-secret-token" not in c.get("/api/diagnostics").text
    db_text = (tmp_path / "cinebridge.db").read_bytes()
    assert b"super-secret-token" not in db_text

    assert c.post("/api/alist/fs/test", json={}).json()["ok"] is True
    assert c.get("/api/alist/fs/list", params={"path": "/cue"}).json()["content"][0]["name"] == "note.txt"
    assert c.get("/api/alist/fs/read", params={"path": "/cue/note.txt"}).json()["content"] == "hello"
    assert c.post("/api/alist/fs/mkdir", json={"path": "/cue/sub"}).status_code == 200
    assert c.post("/api/alist/fs/write", json={"path": "/cue/a.txt", "content": "abc"}).json()["size"] == 3
    assert c.post("/api/alist/fs/rename", json={"path": "/cue/a.txt", "name": "b.txt"}).status_code == 200
    assert c.post("/api/alist/fs/remove", json={"path": "/cue/b.txt"}).status_code == 200
    assert c.post("/api/alist/fs/write", json={"path": "/cue/../etc", "content": "x"}).status_code == 400
    assert c.post("/api/alist/fs/config", json={"url": "http://u:p@alist.local", "token": ""}).status_code == 400
    assert c.get("/api/diagnostics").json()["alist_fs_configured"] is True


def test_alist_fs_test_new_url_does_not_reuse_old_token(tmp_path, monkeypatch):
    http = FakeHttp()
    c, _ = _make_client(tmp_path, monkeypatch, http)
    c.post("/api/alist/fs/config", json={"url": "http://old.local", "token": "old-token"})
    assert c.post("/api/alist/fs/test", json={"url": "http://new.local"}).status_code == 200
    assert "old-token" not in http.last_auth

"""AList v3 文件系统读写客户端，仅连接用户在 Cue 设置中填写的 AList 服务。"""

import base64
import hashlib
import json
import logging
import posixpath
import threading
from urllib.parse import quote, urlsplit

import httpx

from .connectors import pooled_client
from .core import normalize_cloud_path

LOGGER = logging.getLogger(__name__)
LOG_PREFIX = "【AList文件读写】"

MAX_JSON_BYTES = 8 * 1024 * 1024
MAX_READ_BYTES = 2 * 1024 * 1024
MAX_WRITE_BYTES = 32 * 1024 * 1024


def normalize_alist_path(raw: str, root: str = "/") -> str:
    """将用户路径规范化为 AList 绝对路径，并限制在配置的根目录内。"""
    safe_root = normalize_cloud_path(root, default="/")
    value = str(raw if raw is not None else "").strip()
    if not value:
        value = safe_root
    if "\x00" in value or any(ord(ch) < 32 for ch in value):
        raise ValueError("路径包含非法控制字符")
    try:
        safe_path = normalize_cloud_path(value, default=safe_root)
    except ValueError:
        raise ValueError("路径须为合法的 AList 绝对路径") from None
    if safe_root != "/" and safe_path != safe_root and not safe_path.startswith(safe_root.rstrip("/") + "/"):
        raise ValueError("路径超出 AList 配置的根目录范围")
    return safe_path


def _clean_token(raw: str) -> str:
    """规范化 AList 令牌，兼容用户粘贴带 Bearer 前缀的写法。"""
    token = str(raw or "").strip()
    if token.lower().startswith("bearer "):
        token = token[7:].strip()
    return token


class AlistFs:
    """AList v3 文件系统访问封装，提供列目录、读文件、写文件与目录管理能力。"""

    _sessions: dict[str, str] = {}
    _session_lock = threading.Lock()

    def __init__(self, config: dict, http=None, connection_id: str = ""):
        """按连接配置初始化客户端，令牌仅保存在实例内存中。"""
        self.config = dict(config or {})
        self.connection_id = str(connection_id or "")
        self.http = http or pooled_client()
        self.base_url = str(self.config.get("url", "")).strip().rstrip("/")
        if urlsplit(self.base_url).scheme not in ("http", "https") or not urlsplit(self.base_url).hostname:
            raise ValueError("请先在 Cue 设置中填写有效的 AList 暴露地址")
        self.root = normalize_cloud_path(self.config.get("root", "/"), default="/")
        identity = json.dumps([self.base_url, self.config.get("username", ""), self.config.get("password", "")])
        self.session_key = hashlib.sha256(identity.encode()).hexdigest()
        with self._session_lock:
            self.token = _clean_token(self._sessions.get(self.session_key) or self.config.get("token", ""))

    def _log(self, level: str, action: str, detail: str = "") -> None:
        """输出固定前缀的排查日志，只记录连接 ID 与业务参数，不记录令牌与地址。"""
        msg = f"{LOG_PREFIX} connection_id={self.connection_id or '-'} action={action}"
        if detail:
            msg += f" {detail}"
        getattr(LOGGER, level)(msg)

    @staticmethod
    def _json(resp, msg: str = "AList 返回了非 JSON 响应，请检查暴露地址是否正确") -> dict:
        """安全解析 AList 的 JSON 响应体。"""
        try:
            obj = resp.json()
        except (json.JSONDecodeError, ValueError):
            raise ValueError(msg) from None
        if not isinstance(obj, dict):
            raise ValueError(msg)
        return obj

    def _is_expired(self, resp) -> bool:
        """判断 AList 令牌是否已失效。"""
        if resp.status_code == 401:
            return True
        if resp.is_success:
            try:
                return self._json(resp).get("code") == 401
            except ValueError:
                return False
        return False

    def _refresh_token(self) -> None:
        """使用本地配置的 AList 账号密码重新登录并刷新内存令牌。"""
        username = self.config.get("username")
        if not username or "password" not in self.config:
            raise ValueError("AList 访问令牌已失效，请在 Cue 设置中更新令牌")
        try:
            resp = self.http.post(
                self.base_url + "/api/auth/login",
                json={"username": username, "password": self.config["password"]},
            )
            resp.raise_for_status()
            obj = self._json(resp, "AList 登录响应异常，请检查服务地址")
            token = (obj.get("data") or {}).get("token")
            if obj.get("code") != 200 or not token:
                raise ValueError("AList 登录失败，请检查账号与密码")
            self.token = _clean_token(token)
            with self._session_lock:
                if len(self._sessions) > 64:
                    self._sessions.clear()
                self._sessions[self.session_key] = self.token
            self._log("info", "token_refresh", "result=success")
        except httpx.HTTPError:
            self._log("warning", "token_refresh", "result=network_error")
            raise ValueError("AList 令牌刷新失败，请检查网络与服务状态") from None

    def api(self, path: str, body: dict) -> dict:
        """调用 AList JSON API，必要时自动刷新令牌并校验业务返回码。"""
        url = self.base_url + path

        def request():
            return self.http.post(url, json=body, headers={"Authorization": self.token})

        resp = request()
        if self._is_expired(resp):
            self._refresh_token()
            resp = request()
        try:
            resp.raise_for_status()
        except httpx.HTTPError:
            self._log("warning", "api", f"path={path} result=http_error status={resp.status_code}")
            raise ValueError("AList 请求失败，请检查网络、暴露地址与令牌") from None
        obj = self._json(resp)
        if obj.get("code") != 200:
            code = obj.get("code")
            message = str(obj.get("message") or "").strip()[:120]
            self._log("warning", "api", f"path={path} result=business_error code={code}")
            raise ValueError(f"AList 请求失败（code={code}）：{message}" if message else "AList 请求失败，请检查令牌与权限")
        return obj.get("data") or {}

    def _read_json_limited(self, resp) -> dict:
        """以大小上限读取 JSON 响应，避免异常大响应耗尽内存。"""
        raw = bytearray()
        for chunk in resp.iter_bytes():
            raw.extend(chunk)
            if len(raw) > MAX_JSON_BYTES:
                raise ValueError("AList 响应超过大小限制")
        try:
            obj = json.loads(raw)
        except (json.JSONDecodeError, UnicodeDecodeError):
            raise ValueError("AList 返回了非 JSON 响应，请检查暴露地址是否正确") from None
        if not isinstance(obj, dict):
            raise ValueError("AList 返回了非 JSON 响应，请检查暴露地址是否正确")
        return obj

    def list(self, path: str = "", page: int = 1, per_page: int = 200, refresh: bool = False) -> dict:
        """列出 AList 指定目录下的文件与子目录。"""
        target = normalize_alist_path(path, self.root)
        page = max(1, min(int(page or 1), 10000))
        per_page = max(1, min(int(per_page or 200), 500))
        data = self.api(
            "/api/fs/list",
            {"path": target, "password": "", "page": page, "per_page": per_page, "refresh": bool(refresh)},
        )
        items = [
            {
                "name": item.get("name", ""),
                "path": posixpath.join(target, item.get("name", "")),
                "size": item.get("size", 0),
                "is_dir": bool(item.get("is_dir")),
                "modified": item.get("modified", ""),
                "type": item.get("type", 0),
            }
            for item in (data.get("content") or [])
            if isinstance(item, dict)
        ]
        self._log("info", "list", f"path={target} page={page} count={len(items)}")
        return {
            "path": target,
            "content": items,
            "total": data.get("total", len(items)),
            "has_more": bool(data.get("has_more", False)),
            "write": bool(data.get("write", False)),
            "provider": data.get("provider", ""),
        }

    def get(self, path: str) -> dict:
        """获取单个文件或目录的详情，包含直链与可写标志。"""
        target = normalize_alist_path(path, self.root)
        data = self.api("/api/fs/get", {"path": target, "password": "", "page": 1, "per_page": 0, "refresh": False})
        self._log("info", "get", f"path={target} is_dir={bool(data.get('is_dir'))}")
        return {
            "name": data.get("name", posixpath.basename(target)),
            "path": target,
            "size": data.get("size", 0),
            "is_dir": bool(data.get("is_dir")),
            "modified": data.get("modified", ""),
            "raw_url": data.get("raw_url", ""),
            "write": bool(data.get("write", False)),
            "provider": data.get("provider", ""),
        }

    def search(self, keywords: str, parent: str = "/", page: int = 1, per_page: int = 100, scope: int = 0) -> dict:
        """在 AList 指定目录范围内搜索文件或目录。"""
        base = normalize_alist_path(parent, self.root)
        kw = str(keywords or "").strip()
        if not kw or len(kw) > 100:
            raise ValueError("请输入 1 至 100 字的搜索关键词")
        page = max(1, min(int(page or 1), 10000))
        per_page = max(1, min(int(per_page or 100), 500))
        data = self.api(
            "/api/fs/search",
            {
                "parent": base,
                "keywords": kw,
                "scope": max(0, min(int(scope), 2)),
                "page": page,
                "per_page": per_page,
                "password": "",
            },
        )
        items = [
            {
                "name": item.get("name", ""),
                "path": posixpath.join(item.get("parent", base), item.get("name", "")),
                "size": item.get("size", 0),
                "is_dir": bool(item.get("is_dir")),
            }
            for item in (data.get("content") or [])
            if isinstance(item, dict)
        ]
        self._log("info", "search", f"parent={base} keywords_len={len(kw)} count={len(items)}")
        return {"path": base, "content": items, "total": data.get("total", len(items))}

    def read(self, path: str, max_bytes: int = MAX_READ_BYTES) -> dict:
        """读取 AList 文件内容，UTF-8 文本直出，其余以 base64 返回；不转发令牌到直链。"""
        target = normalize_alist_path(path, self.root)
        limit = max(1, min(int(max_bytes or MAX_READ_BYTES), MAX_READ_BYTES))
        info = self.get(target)
        if info["is_dir"]:
            raise ValueError("目标是目录，无法读取文件内容")
        declared = int(info.get("size") or 0)
        if declared > limit:
            raise ValueError(f"文件超过在线读取上限（{limit} 字节），请通过直链下载")
        raw_url = info.get("raw_url", "")
        if urlsplit(raw_url).scheme not in ("http", "https"):
            raise ValueError("AList 未返回可读取的文件直链，请检查存储驱动配置")
        try:
            with self.http.stream("GET", raw_url) as resp:
                resp.raise_for_status()
                data = bytearray()
                for chunk in resp.iter_bytes():
                    data.extend(chunk)
                    if len(data) > limit:
                        raise ValueError(f"文件超过在线读取上限（{limit} 字节），请通过直链下载")
        except httpx.HTTPError:
            self._log("warning", "read", f"path={target} result=download_error")
            raise ValueError("AList 文件直链读取失败，请检查存储驱动与访问权限") from None
        raw = bytes(data)
        try:
            content = raw.decode("utf-8")
            encoding = "utf-8"
        except UnicodeDecodeError:
            content = base64.b64encode(raw).decode("ascii")
            encoding = "base64"
        self._log("info", "read", f"path={target} size={len(raw)} encoding={encoding}")
        return {
            "name": info["name"],
            "path": target,
            "size": len(raw),
            "encoding": encoding,
            "content": content,
            "raw_url": raw_url,
        }

    def mkdir(self, path: str) -> dict:
        """在 AList 中创建目录（服务端自动创建多级父目录）。"""
        target = normalize_alist_path(path, self.root)
        if target == "/":
            raise ValueError("不能创建根目录")
        self.api("/api/fs/mkdir", {"path": target})
        self._log("info", "mkdir", f"path={target}")
        return {"path": target}

    def write(self, path: str, content: bytes | str) -> dict:
        """上传或覆盖写入 AList 文件，优先使用 /api/fs/put 并兼容 /api/fs/form。"""
        target = normalize_alist_path(path, self.root)
        if target == "/":
            raise ValueError("请填写完整的文件路径")
        if isinstance(content, str):
            payload = content.encode("utf-8")
        elif isinstance(content, (bytes, bytearray)):
            payload = bytes(content)
        else:
            raise ValueError("写入内容须为文本或二进制数据")
        if len(payload) > MAX_WRITE_BYTES:
            raise ValueError(f"单次写入不能超过 {MAX_WRITE_BYTES} 字节")
        file_path_header = quote(target, safe="/")

        def put_once():
            url = self.base_url + "/api/fs/put"
            headers = {"Authorization": self.token, "File-Path": file_path_header}
            try:
                return self.http.request("PUT", url, headers=headers, content=payload)
            except httpx.HTTPError:
                self._log("warning", "write", f"path={target} result=network_error")
                raise ValueError("AList 写入失败，请检查网络、暴露地址与令牌") from None

        resp = put_once()
        if resp.status_code in (404, 405):
            url = self.base_url + "/api/fs/form"
            headers = {"Authorization": self.token, "File-Path": file_path_header}
            try:
                resp = self.http.request(
                    "PUT",
                    url,
                    headers=headers,
                    files={"file": (posixpath.basename(target), payload)},
                )
            except httpx.HTTPError:
                self._log("warning", "write", f"path={target} result=form_network_error")
                raise ValueError("AList 写入失败，请检查网络、暴露地址与令牌") from None
        if self._is_expired(resp):
            self._refresh_token()
            resp = put_once()
        try:
            resp.raise_for_status()
        except httpx.HTTPError:
            self._log("warning", "write", f"path={target} result=http_error status={resp.status_code}")
            raise ValueError("AList 写入失败，请检查令牌与存储驱动是否支持写入") from None
        obj = self._read_json_limited(resp)
        if obj.get("code") != 200:
            code = obj.get("code")
            message = str(obj.get("message") or "").strip()[:120]
            self._log("warning", "write", f"path={target} result=business_error code={code}")
            raise ValueError(f"AList 写入失败（code={code}）：{message}" if message else "AList 写入失败，请检查写入权限")
        self._log("info", "write", f"path={target} size={len(payload)}")
        return {"path": target, "size": len(payload), "task": (obj.get("data") or {}).get("task")}

    def rename(self, path: str, name: str) -> dict:
        """重命名 AList 中的文件或目录。"""
        target = normalize_alist_path(path, self.root)
        new_name = str(name or "").strip()
        if not new_name or "/" in new_name or "\\" in new_name or new_name in (".", ".."):
            raise ValueError("目标名称不合法")
        self.api("/api/fs/rename", {"path": target, "name": new_name})
        self._log("info", "rename", f"path={target} new_name_len={len(new_name)}")
        return {"path": posixpath.join(posixpath.dirname(target), new_name)}

    def remove(self, path: str) -> dict:
        """删除 AList 中的文件或目录（包括非空目录）。"""
        target = normalize_alist_path(path, self.root)
        if target == "/":
            raise ValueError("不能删除根目录")
        parent = posixpath.dirname(target) or "/"
        self.api("/api/fs/remove", {"dir": parent, "names": [posixpath.basename(target)]})
        self._log("info", "remove", f"path={target}")
        return {"path": target}

    def test(self) -> dict:
        """测试 AList 连接、令牌有效性与根目录读写权限。"""
        data = self.list(self.root, page=1, per_page=1)
        self._log("info", "test", f"writable={data['write']} count={len(data['content'])}")
        return {
            "ok": True,
            "writable": data["write"],
            "provider": data["provider"],
            "message": "AList 连接成功，目录可读" + ("且可写" if data["write"] else "（当前令牌无写入权限）"),
        }

"""夸克网盘分享转存客户端，参考 quark-nd-mcp (MIT) 的 HTTP 协议实现。"""

import json
import logging
import posixpath
import re
import time
import unicodedata
from urllib.parse import parse_qs, urlsplit

import httpx

from .connectors import pooled_client

LOGGER = logging.getLogger(__name__)
LOG_PREFIX = "【夸克网盘转存】"

API_ENDPOINT = "https://drive.quark.cn/1/clouddrive"
USER_AGENT = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) "
    "quark-cloud-drive/2.5.20 Chrome/100.0.4896.160 Electron/18.3.5.4-b478491100 "
    "Safari/537.36 Channel/pckk_other_ch"
)
REFERER = "https://pan.quark.cn"
INVALID_PATH_CHARS = set('\\:*?"<>|')


class QuarkError(ValueError):
    """夸克网盘业务错误，允许将安全的中文提示展示给用户。"""


def _log(level: str, subject_id: str, action: str, detail: str = "") -> None:
    """输出固定前缀的排查日志，只记录业务 ID 与脱敏参数，不记录 Cookie。"""
    msg = f"{LOG_PREFIX} subject_id={subject_id or '-'} action={action}"
    if detail:
        msg += f" {detail}"
    getattr(LOGGER, level)(msg)


def normalize_quark_path(raw: str, root: str = "/") -> str:
    """将网盘路径规范化为 POSIX 绝对路径，并限制在配置根目录内。"""
    safe_root = posixpath.normpath("/" + str(root or "/").strip().strip("/"))
    value = str(raw or "").strip()
    if not value:
        return safe_root
    if any(ord(ch) < 32 for ch in value) or any(ch in INVALID_PATH_CHARS for ch in value):
        raise QuarkError("夸克目标路径包含非法字符")
    parts = [p for p in value.replace("\\", "/").split("/") if p and p != "."]
    if any(p == ".." for p in parts):
        raise QuarkError("夸克目标路径不允许上级目录穿越")
    path = posixpath.normpath("/" + "/".join(parts))
    if safe_root != "/" and path != safe_root and not path.startswith(safe_root.rstrip("/") + "/"):
        raise QuarkError("夸克目标路径超出配置根目录范围")
    return path


def safe_file_name(raw: str) -> str:
    """清洗模型输出的文件名，阻止路径穿越与非法字符写入网盘。"""
    name = unicodedata.normalize("NFKC", str(raw or "").strip())
    name = name.replace("\\", "/").split("/")[-1].strip().strip(".")
    if not name or name in (".", ".."):
        raise QuarkError("文件名为空或不合法")
    if any(ord(ch) < 32 or ch in INVALID_PATH_CHARS for ch in name):
        raise QuarkError("文件名包含非法字符")
    if len(name) > 160:
        raise QuarkError("文件名过长")
    return name


def extract_share_url(share_url: str, password: str = "") -> tuple[str, str]:
    """从夸克分享链接提取 pwd_id 与提取码 passcode。"""
    url = str(share_url or "").strip()
    match = re.search(r"/s/([A-Za-z0-9_-]+)", url)
    if not match:
        raise QuarkError("夸克分享链接格式不正确（缺少 /s/ 标识）")
    pwd_id = match.group(1)
    query = parse_qs(urlsplit(url).query)
    passcode = str(password or (query.get("pwd") or [""])[0]).strip()
    return pwd_id, passcode


class QuarkClient:
    """夸克网盘 HTTP API 客户端，Cookie 通过提供者函数每次实时获取。"""

    def __init__(self, cookie_provider, http=None, subject_id: str = ""):
        """初始化客户端；cookie_provider 可为函数或字符串，函数版支持实时刷新。"""
        if callable(cookie_provider):
            self.cookie_provider = cookie_provider
        else:
            value = str(cookie_provider or "").strip()
            self.cookie_provider = lambda: value
        self.http = http or pooled_client()
        self.subject_id = str(subject_id or "")

    def _cookie(self) -> str:
        try:
            return str(self.cookie_provider() or "").strip()
        except Exception as exc:
            _log("warning", self.subject_id, "cookie_provider", f"result=failed reason={type(exc).__name__}")
            return ""

    def _request(self, method: str, path: str, *, json_body: dict | None = None, params: dict | None = None) -> dict:
        """发起夸克 API 请求并校验业务状态码。"""
        cookie = self._cookie()
        if not cookie:
            raise QuarkError("尚未获取到夸克网盘 Cookie，请在设置中填写或检查 AList 夸克驱动配置")
        query = {"pr": "ucpro", "fr": "pc"}
        if params:
            query.update(params)
        headers = {
            "Cookie": cookie,
            "Accept": "application/json, text/plain, */*",
            "Referer": REFERER,
            "User-Agent": USER_AGENT,
        }
        url = API_ENDPOINT + path
        try:
            resp = self.http.request(method, url, headers=headers, params=query, json=json_body, timeout=30)
        except httpx.HTTPError:
            _log("warning", self.subject_id, "request", f"path={path} result=network_error")
            raise QuarkError("夸克网盘网络不可用，请稍后重试") from None
        try:
            obj = resp.json()
        except (ValueError, json.JSONDecodeError):
            _log("warning", self.subject_id, "request", f"path={path} status={resp.status_code} result=invalid_json")
            raise QuarkError("夸克网盘返回了异常响应，请检查 Cookie 是否失效") from None
        if not isinstance(obj, dict):
            raise QuarkError("夸克网盘返回了异常响应")
        status = obj.get("status", 0)
        code = obj.get("code", 0)
        if resp.status_code >= 400 or status >= 400 or code not in (0, "0", None):
            _log("warning", self.subject_id, "request", f"path={path} status={status} code={code}")
            msg = str(obj.get("message") or "")[:120]
            if resp.status_code in (401, 403):
                raise QuarkError("夸克网盘 Cookie 已失效或无权限，请更新 Cookie 后重试")
            raise QuarkError(f"夸克网盘请求失败（code={code}）：{msg}")
        return obj

    @staticmethod
    def _data(obj: dict) -> dict:
        data = obj.get("data")
        return data if isinstance(data, dict) else {}

    @staticmethod
    def _normalize_file(item: dict, share: bool = False) -> dict:
        """将夸克原始文件字段规整为统一的 name/fid/dir/fid_token 结构。"""
        is_dir = bool(item.get("dir")) if share else not bool(item.get("file"))
        return {
            "fid": str(item.get("fid") or ""),
            "name": str(item.get("file_name") or item.get("name") or ""),
            "size": int(item.get("size") or 0),
            "dir": is_dir,
            "fid_token": str(item.get("share_fid_token") or item.get("fid_token") or ""),
        }

    def list_files(self, pdir_fid: str = "0") -> list[dict]:
        """列出指定目录下的文件与文件夹。"""
        files: list[dict] = []
        page = 1
        size = 100
        while True:
            obj = self._request(
                "GET",
                "/file/sort",
                params={"pdir_fid": pdir_fid, "_page": page, "_size": size, "_fetch_total": "1"},
            )
            data = self._data(obj)
            batch = [f for f in (data.get("list") or []) if isinstance(f, dict)]
            files.extend(self._normalize_file(f) for f in batch)
            meta = obj.get("metadata") or {}
            total = int(meta.get("_total") or meta.get("total") or 0)
            if not batch or page * size >= total:
                break
            page += 1
        return files

    def resolve_path(self, path: str, root: str = "/") -> str:
        """将路径逐层解析为夸克目录 fid，不存在时返回空串。"""
        safe = normalize_quark_path(path, root)
        parts = [p for p in safe.split("/") if p]
        current = "0"
        for part in parts:
            found = next((f for f in self.list_files(current) if f.get("name") == part and f.get("dir")), None)
            if not found:
                return ""
            current = str(found.get("fid") or found.get("id") or "")
            if not current:
                return ""
        return current

    def ensure_folder(self, path: str, root: str = "/") -> str:
        """确保目标目录及其父目录存在，返回最终目录 fid。"""
        safe = normalize_quark_path(path, root)
        parts = [p for p in safe.split("/") if p]
        current = "0"
        for part in parts:
            existing = next((f for f in self.list_files(current) if f.get("name") == part and f.get("dir")), None)
            if existing:
                current = str(existing.get("fid") or existing.get("id") or "")
                continue
            obj = self._request(
                "POST",
                "/file",
                json_body={
                    "dir_init_lock": False,
                    "dir_path": "",
                    "file_name": part,
                    "pdir_fid": current,
                },
            )
            current = str(self._data(obj).get("fid") or "")
            if not current:
                raise QuarkError("夸克网盘创建目录失败")
        _log("info", self.subject_id, "ensure_folder", f"path={safe} fid={current}")
        return current

    def get_stoken(self, pwd_id: str, passcode: str = "") -> str:
        """获取分享链接的访问令牌 stoken。"""
        obj = self._request("POST", "/share/sharepage/token", json_body={"pwd_id": pwd_id, "passcode": passcode})
        stoken = str(self._data(obj).get("stoken") or "")
        if not stoken:
            raise QuarkError("获取夸克分享令牌失败，请检查分享链接与提取码")
        return stoken

    def share_detail(self, pwd_id: str, stoken: str, pdir_fid: str = "0") -> list[dict]:
        """分页读取分享目录中的文件列表。"""
        files: list[dict] = []
        page = 1
        size = 50
        while True:
            obj = self._request(
                "GET",
                "/share/sharepage/detail",
                params={
                    "pwd_id": pwd_id,
                    "stoken": stoken,
                    "pdir_fid": pdir_fid,
                    "force": "0",
                    "_page": page,
                    "_size": size,
                    "_fetch_banner": "0",
                    "_fetch_share": "0",
                    "_fetch_total": "1",
                    "_sort": "file_type:asc,updated_at:desc",
                    "ver": "2",
                    "fetch_share_full_path": "0",
                },
            )
            batch = [f for f in (self._data(obj).get("list") or []) if isinstance(f, dict)]
            files.extend(self._normalize_file(f, share=True) for f in batch)
            meta = obj.get("metadata") or {}
            total = int(meta.get("_total") or meta.get("total") or 0)
            if not batch or page * size >= total:
                break
            page += 1
        return files

    def save_share(
        self, pwd_id: str, stoken: str, fid_list: list[str], fid_token_list: list[str], to_pdir_fid: str
    ) -> str:
        """将分享中的指定文件保存到目标目录，返回异步任务 ID。"""
        if not fid_list:
            raise QuarkError("没有可保存的夸克分享文件")
        obj = self._request(
            "POST",
            "/share/sharepage/save",
            json_body={
                "fid_list": fid_list,
                "fid_token_list": fid_token_list,
                "to_pdir_fid": to_pdir_fid,
                "pwd_id": pwd_id,
                "stoken": stoken,
                "pdir_fid": "0",
                "scene": "link",
            },
        )
        task_id = str(self._data(obj).get("task_id") or "")
        if not task_id:
            raise QuarkError("夸克网盘转存任务创建失败")
        _log("info", self.subject_id, "save_share", f"task_id={task_id} to_pdir_fid={to_pdir_fid} files={len(fid_list)}")
        return task_id

    def wait_task(self, task_id: str, timeout: float = 60.0, interval: float = 0.5) -> list[str]:
        """轮询转存任务直至完成，返回保存后的文件 fid 列表。"""
        deadline = time.monotonic() + timeout
        while True:
            obj = self._request("GET", "/task", params={"task_id": task_id, "retry_index": "0"})
            data = self._data(obj)
            status = int(data.get("status") or 0)
            if status == 2:
                save_as = data.get("save_as") or {}
                fids = [str(x) for x in (save_as.get("save_as_top_fids") or [])]
                _log("info", self.subject_id, "wait_task", f"task_id={task_id} result=success saved={len(fids)}")
                return fids
            if time.monotonic() >= deadline:
                raise QuarkError("夸克网盘转存超时，可在网盘中查看是否已保存")
            time.sleep(interval)

    def rename(self, fid: str, new_name: str) -> None:
        """按 fid 重命名网盘中的文件或文件夹。"""
        name = safe_file_name(new_name)
        self._request("POST", "/file/rename", json_body={"fid": str(fid), "file_name": name})
        _log("info", self.subject_id, "rename", f"fid={fid} name={name}")

    def rename_saved_files(self, folder_fid: str, name_map: dict[str, str]) -> list[str]:
        """转存完成后按原始文件名匹配并重命名，只处理模型明确指定的文件。"""
        renamed: list[str] = []
        if not name_map:
            return renamed
        for item in self.list_files(folder_fid):
            old_name = str(item.get("name") or "")
            new_name = name_map.get(old_name) or name_map.get(old_name.rsplit("/", 1)[-1])
            if not new_name:
                continue
            fid = str(item.get("fid") or item.get("id") or "")
            if not fid:
                continue
            try:
                self.rename(fid, new_name)
                renamed.append(new_name)
            except QuarkError as exc:
                _log("warning", self.subject_id, "rename_saved_files", f"fid={fid} result=failed reason={exc}")
        return renamed

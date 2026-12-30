"""TA 搜开放平台只读检索客户端，供 AList 模式下的自动任务使用。"""

import json
import logging
import unicodedata
from urllib.parse import urlsplit

import httpx

from .connectors import pooled_client, proxied_client

LOGGER = logging.getLogger(__name__)
LOG_PREFIX = "【TA搜检索】"

API_BASE = "https://so.ataw.top/api/open/v1"
MAX_QUERY_CHARS = 200
MAX_PAGE = 5
MAX_PAGE_SIZE = 20
PLATFORMS = ("ali", "quark", "uc", "baidu", "115", "123", "189", "xunlei", "mobile", "guangya")


class TASearchError(ValueError):
    """TA 搜业务错误，允许将安全的中文提示展示给用户。"""


class TASearchQuotaError(TASearchError):
    """TA 搜额度耗尽或限流错误，调用方应退避而非高频重试。"""


def _log(level: str, subject_id: str, action: str, detail: str = "") -> None:
    """输出固定前缀的排查日志，只记录业务 ID 与脱敏参数，不记录 API Key。"""
    msg = f"{LOG_PREFIX} subject_id={subject_id or '-'} action={action}"
    if detail:
        msg += f" {detail}"
    getattr(LOGGER, level)(msg)


class TASearchClient:
    """TA 搜 REST 开放接口封装，仅读取搜索结果与分享文件目录树。"""

    def __init__(
        self, api_key: str, http=None, base_url: str = API_BASE, subject_id: str = "", proxy_url: str = ""
    ):
        """初始化客户端，API Key 与代理地址仅保存在实例内存中。"""
        key = str(api_key or "").strip()
        if key.lower().startswith("bearer "):
            key = key[7:].strip()
        if not key:
            raise TASearchError("请先在 Cue 设置中填写 TA 搜 API Key")
        self.api_key = key
        self.http = http or (proxied_client(proxy_url) if proxy_url else pooled_client())
        self.base_url = str(base_url or API_BASE).strip().rstrip("/")
        parsed = urlsplit(self.base_url)
        if parsed.scheme not in ("http", "https") or not parsed.hostname:
            raise TASearchError("TA 搜接口地址无效")
        self.subject_id = str(subject_id or "")
        if proxy_url:
            _log("info", self.subject_id, "init", "proxy=enabled")

    def close(self) -> None:
        """释放客户端持有的 HTTP 资源。"""
        if hasattr(self.http, "close"):
            self.http.close()

    def _error_message(self, code: str, message: str, details: dict | None = None) -> TASearchError:
        """将 TA 搜错误码转换为可展示给用户的中文提示。"""
        details = details or {}
        if code in ("UNAUTHORIZED",):
            return TASearchError("TA 搜 API Key 无效或已撤销，请在设置中更新")
        if code in ("ACCESS_DENIED", "PLAN_INACTIVE"):
            return TASearchError("TA 搜账号无搜索权限或未绑定 Telegram，请检查开放平台账号")
        if code in ("RATE_LIMITED", "QUOTA_EXHAUSTED"):
            reset_at = details.get("resetAt") or ""
            suffix = f"，额度恢复时间 {reset_at}" if reset_at else "，请稍后重试"
            return TASearchQuotaError(f"TA 搜请求受限或额度已用尽{suffix}")
        if code == "SETTLEMENT_UNKNOWN":
            return TASearchQuotaError("TA 搜本次用量尚未确认，请暂停自动重试以免重复扣额")
        if code == "NOT_FOUND":
            return TASearchError("TA 搜资源不存在或已下架")
        if code == "PRO_REQUIRED":
            return TASearchQuotaError("TA 搜文件目录预览免费次数已用尽，请开通联合会员或稍后重试")
        return TASearchError(f"TA 搜请求失败（{code or 'HTTP错误'}）：{str(message or '')[:160]}")

    def _request(self, method: str, path: str, *, json_body: dict | None = None, params: dict | None = None) -> dict:
        """统一发起带 Bearer 鉴权的请求并解析业务错误。"""
        url = self.base_url + path
        headers = {
            "Authorization": f"Bearer {self.api_key}",
            "Accept": "application/json",
            "Content-Type": "application/json",
        }
        try:
            resp = self.http.request(method, url, headers=headers, json=json_body, params=params, timeout=20)
        except httpx.HTTPError:
            _log("warning", self.subject_id, "request", f"path={path} result=network_error")
            raise TASearchError("TA 搜网络不可用，请检查连接后重试") from None
        try:
            obj = resp.json()
        except (ValueError, json.JSONDecodeError):
            _log("warning", self.subject_id, "request", f"path={path} status={resp.status_code} result=invalid_json")
            raise TASearchError("TA 搜返回了异常响应，请稍后重试") from None
        if not isinstance(obj, dict):
            raise TASearchError("TA 搜返回了异常响应，请稍后重试")
        if resp.status_code >= 400 or obj.get("code"):
            code = str(obj.get("code") or (f"HTTP_{resp.status_code}" if resp.status_code >= 400 else ""))
            details = obj.get("details") if isinstance(obj.get("details"), dict) else {}
            _log("warning", self.subject_id, "request", f"path={path} code={code}")
            raise self._error_message(code, obj.get("message", ""), details)
        return obj

    def search(
        self,
        q: str,
        platform: str = "quark",
        page: int = 1,
        page_size: int = MAX_PAGE_SIZE,
        rank_mode: str = "default",
        updated_after: str = "",
    ) -> dict:
        """按核心片名检索一页分享资源，默认只查夸克网盘。"""
        query = unicodedata.normalize("NFKC", str(q or "").strip())
        if not query or len(query) > MAX_QUERY_CHARS:
            raise TASearchError("TA 搜查询关键词为空或过长")
        if platform and platform not in PLATFORMS:
            raise TASearchError("TA 搜搜索平台参数无效")
        try:
            page = int(page)
            page_size = int(page_size)
        except (TypeError, ValueError):
            raise TASearchError("TA 搜页码参数无效") from None
        if not 1 <= page <= MAX_PAGE or not 1 <= page_size <= MAX_PAGE_SIZE:
            raise TASearchError("TA 搜页码须在 1–5、每页条数须在 1–20 之间")
        if rank_mode not in ("default", "time_asc", "time_desc"):
            raise TASearchError("TA 搜排序方式无效")
        body = {"q": query, "page": page, "pageSize": page_size, "rankMode": rank_mode}
        if platform:
            body["platform"] = platform
        if updated_after:
            body["updatedAfter"] = str(updated_after).strip()
        result = self._request("POST", "/search", json_body=body)
        items = result.get("items")
        if not isinstance(items, list):
            items = []
        request_id = str(result.get("requestId") or "")
        usage = result.get("usage") if isinstance(result.get("usage"), dict) else {}
        _log(
            "info",
            self.subject_id,
            "search",
            f"requestId={request_id or '-'} page={page} platform={platform or 'all'} count={len(items)} "
            f"billedPages={usage.get('billedPages', 0)} remainingPages={usage.get('remainingPages', '-')}",
        )
        return {
            "items": items,
            "page": result.get("page", page),
            "nextPage": result.get("nextPage"),
            "usage": usage,
            "relaxedQuery": result.get("relaxedQuery") or "",
            "alternativePlatforms": result.get("alternativePlatforms") or {},
            "requestId": request_id,
        }

    def resource_files(self, resource_id: str) -> dict:
        """读取已采集的分享文件目录树，不消耗搜索页额度。"""
        rid = str(resource_id or "").strip()
        if not rid or any(ch in rid for ch in ("/", "?", "#", "\\", "\x00")):
            raise TASearchError("TA 搜资源 ID 无效")
        obj = self._request("GET", f"/resources/{rid}/files")
        _log("info", self.subject_id, "resource_files", f"resource_id={rid} keys={','.join(sorted(obj.keys()))[:80]}")
        return obj

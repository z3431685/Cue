"""The Movie Database (TMDB) 元数据只读客户端，用于补全 Cue 片库的集数与完结状态。"""

import difflib
import json
import logging
import re

import httpx

from .connectors import pooled_client, proxied_client

LOGGER = logging.getLogger(__name__)
LOG_PREFIX = "【TMDB元数据】"

API_BASE = "https://api.themoviedb.org/3"
FINISHED_STATUSES = ("Ended", "Canceled")
MEDIA_TYPES = ("movie", "tv")


class TMDBError(ValueError):
    """TMDB 业务错误，允许将安全的中文提示展示给用户。"""


def _log(level: str, subject_id: str, action: str, detail: str = "") -> None:
    """输出固定前缀的排查日志，只记录业务 ID 与脱敏参数，不记录 API Key 或代理凭据。"""
    msg = f"{LOG_PREFIX} subject_id={subject_id or '-'} action={action}"
    if detail:
        msg += f" {detail}"
    getattr(LOGGER, level)(msg)


def _normalize_title(text: str) -> str:
    """规整片名用于相似度比对，去掉标点与空白差异。"""
    return re.sub(r"[\s\-_:：·•（）()\[\]【】.,，。/\\]+", "", str(text or "").lower())


def _similarity(left: str, right: str) -> float:
    """计算两个片名的相似度，0–1 之间。"""
    a, b = _normalize_title(left), _normalize_title(right)
    if not a or not b:
        return 0.0
    if a == b:
        return 1.0
    return difflib.SequenceMatcher(None, a, b).ratio()


class TMDBClient:
    """TMDB v3 只读元数据客户端，出站请求可单独绑定白名单 HTTP 代理。"""

    def __init__(self, api_key: str, http=None, proxy_url: str = "", subject_id: str = ""):
        """初始化客户端，API Key 与代理地址仅保存在实例内存中。"""
        key = str(api_key or "").strip()
        if key.lower().startswith("bearer "):
            key = key[7:].strip()
        if not key:
            raise TMDBError("请先在 Cue 设置中配置 TMDB API Key")
        self.api_key = key
        self.http = http or (proxied_client(proxy_url) if proxy_url else pooled_client())
        self.subject_id = str(subject_id or "")
        self.base_url = API_BASE
        if proxy_url:
            _log("info", self.subject_id, "init", "proxy=enabled")

    def close(self) -> None:
        """释放客户端持有的 HTTP 资源。"""
        if hasattr(self.http, "close"):
            self.http.close()

    def _request(self, path: str, params: dict | None = None) -> dict:
        """发起带 Bearer 鉴权的 TMDB GET 请求并解析业务错误。"""
        url = self.base_url + path
        query = {"language": "zh-CN"}
        if params:
            query.update(params)
        headers = {"Authorization": f"Bearer {self.api_key}", "Accept": "application/json"}
        try:
            resp = self.http.get(url, headers=headers, params=query, timeout=20)
        except httpx.HTTPError:
            _log("warning", self.subject_id, "request", f"path={path} result=network_error")
            raise TMDBError("TMDB 网络不可用，请检查网络或代理配置") from None
        try:
            obj = resp.json()
        except (ValueError, json.JSONDecodeError):
            _log("warning", self.subject_id, "request", f"path={path} status={resp.status_code} result=invalid_json")
            raise TMDBError("TMDB 返回了异常响应，请稍后重试") from None
        if not isinstance(obj, dict):
            raise TMDBError("TMDB 返回了异常响应")
        if resp.status_code == 401:
            raise TMDBError("TMDB API Key 无效，请在设置中更新")
        if resp.status_code == 429:
            raise TMDBError("TMDB 请求频率受限，请稍后重试")
        if resp.status_code >= 400:
            _log("warning", self.subject_id, "request", f"path={path} status={resp.status_code}")
            raise TMDBError(f"TMDB 请求失败（HTTP {resp.status_code}）")
        return obj

    def lookup(self, title: str, year: int | None = None, media_type: str = "auto") -> dict:
        """按片名与年份匹配 TMDB 条目并获取完结状态、总集数与最新更新集。"""
        query = str(title or "").strip()[:120]
        if not query:
            raise TMDBError("TMDB 查询片名为空")
        kinds = MEDIA_TYPES if media_type not in MEDIA_TYPES else (media_type,)
        best: tuple[float, dict] | None = None
        for kind in kinds:
            obj = self._request(f"/search/{kind}", {"query": query, "include_adult": "false", "page": 1})
            for item in (obj.get("results") or [])[:10]:
                if not isinstance(item, dict):
                    continue
                item_title = str(item.get("name") or item.get("title") or "")
                score = _similarity(query, item_title)
                if score < 0.45:
                    continue
                item_year = _extract_year(item.get("first_air_date") or item.get("release_date"))
                if year and item_year and abs(int(year) - item_year) > 2:
                    score -= 0.35
                if item_year and not year:
                    score -= 0.05
                score += min(float(item.get("popularity") or 0) / 200.0, 0.08)
                if best is None or score > best[0]:
                    best = (score, {"kind": kind, "item": item})
        if best is None or best[0] < 0.45:
            raise TMDBError("TMDB 未找到匹配的影视条目")
        kind = best[1]["kind"]
        tmdb_id = best[1]["item"].get("id")
        try:
            tmdb_id = int(tmdb_id)
        except (TypeError, ValueError):
            raise TMDBError("TMDB 条目 ID 无效") from None
        detail = self._request(f"/{kind}/{tmdb_id}")
        status = str(detail.get("status") or "")
        finished = 1 if status in FINISHED_STATUSES else 0
        total_episodes = 0
        latest_episode = 0
        if kind == "tv":
            try:
                total_episodes = max(0, int(detail.get("number_of_episodes") or 0))
            except (TypeError, ValueError):
                total_episodes = 0
            seasons = [s for s in (detail.get("seasons") or []) if isinstance(s, dict)]
            last_air = detail.get("last_episode_to_air")
            if isinstance(last_air, dict):
                try:
                    ep_no = max(0, int(last_air.get("episode_number") or 0))
                    season_no = int(last_air.get("season_number") or 1)
                    # TMDB 的 episode_number 是季内集号，累计此前各季集数得到全剧已更新集数
                    prior = sum(
                        max(0, int(s.get("episode_count") or 0))
                        for s in seasons
                        if int(s.get("season_number") or 0) < season_no and int(s.get("season_number") or 0) > 0
                    )
                    latest_episode = prior + ep_no
                except (TypeError, ValueError):
                    latest_episode = 0
            if not latest_episode and isinstance(detail.get("next_episode_to_air"), dict):
                try:
                    ep_no = max(0, int(detail["next_episode_to_air"].get("episode_number") or 1) - 1)
                    season_no = int(detail["next_episode_to_air"].get("season_number") or 1)
                    prior = sum(
                        max(0, int(s.get("episode_count") or 0))
                        for s in seasons
                        if int(s.get("season_number") or 0) < season_no and int(s.get("season_number") or 0) > 0
                    )
                    latest_episode = prior + ep_no
                except (TypeError, ValueError):
                    latest_episode = 0
            if total_episodes and latest_episode > total_episodes:
                latest_episode = total_episodes
        else:
            # 电影没有分集概念，按单文件处理；已上映即视为完结
            total_episodes = 1
            latest_episode = 1 if status == "Released" else 0
            finished = 1 if status == "Released" else finished
        out = {
            "tmdb_id": tmdb_id,
            "media_type": kind,
            "title": str(detail.get("name") or detail.get("title") or title),
            "year": _extract_year(detail.get("first_air_date") or detail.get("release_date")) or year,
            "status": status,
            "status_text": _status_text(status, kind),
            "is_finished": finished,
            "total_episodes": total_episodes,
            "latest_episode": latest_episode,
            "vote_average": detail.get("vote_average") or 0,
            "poster_path": str(detail.get("poster_path") or ""),
        }
        _log(
            "info",
            self.subject_id,
            "lookup",
            f"tmdb_id={tmdb_id} type={kind} status={status or '-'} "
            f"total_episodes={total_episodes} latest_episode={latest_episode}",
        )
        return out

    def ping(self) -> dict:
        """连通性探测：不依赖 API Key 是否有效，仅验证 TMDB 接口可达。"""
        url = self.base_url + "/configuration"
        try:
            resp = self.http.get(url, timeout=15)
        except httpx.HTTPError:
            _log("warning", self.subject_id, "ping", "result=network_error")
            raise TMDBError("TMDB 网络不可用，请检查网络或代理配置") from None
        if resp.status_code >= 500:
            raise TMDBError("TMDB 服务暂时不可用")
        return {"status": resp.status_code, "reachable": True}


def _extract_year(date_value) -> int | None:
    """从 TMDB 日期字符串中提取年份。"""
    match = re.match(r"(\d{4})", str(date_value or ""))
    return int(match.group(1)) if match else None


def _status_text(status: str, kind: str) -> str:
    """将 TMDB 英文状态翻译为页面可读中文。"""
    if status in ("Ended", "Canceled"):
        return "已完结"
    if status in ("Returning Series", "In Production"):
        return "连载中"
    if status == "Released":
        return "已上映"
    if status in ("Post Production", "In Post-Production"):
        return "后期制作中"
    if not status and kind == "movie":
        return "已上映"
    return "更新中"

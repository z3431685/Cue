"""基于 OpenAI 兼容接口的影视资源判定与 Jellyfin 规范命名模块。"""

import json
import logging
import re
from urllib.parse import urlsplit

import httpx

from .connectors import pooled_client
from .quark import QuarkError, normalize_quark_path, safe_file_name

LOGGER = logging.getLogger(__name__)
LOG_PREFIX = "【模型资源判定】"

VIDEO_EXTS = (".mkv", ".mp4", ".m2ts", ".ts", ".avi", ".mov", ".wmv", ".rmvb", ".webm", ".iso")
SUB_EXTS = (".srt", ".ass", ".ssa", ".sub", ".vtt")
VALID_MEDIA_TYPES = ("movie", "tv")


class LLMError(ValueError):
    """模型判定错误，允许将安全的中文提示展示给用户。"""


def _log(level: str, subject_id: str, action: str, detail: str = "") -> None:
    """输出固定前缀的排查日志，只记录业务 ID 与脱敏参数，不记录 API Key。"""
    msg = f"{LOG_PREFIX} subject_id={subject_id or '-'} action={action}"
    if detail:
        msg += f" {detail}"
    getattr(LOGGER, level)(msg)


def flatten_files(tree) -> list[dict]:
    """将 TA 搜目录树（可能为嵌套 lists/files 或扁平数组）规整为文件列表。"""
    result: list[dict] = []

    def _visit(node) -> None:
        if isinstance(node, dict):
            if not node.get("dir") and not node.get("is_folder"):
                name = str(node.get("name") or "")
                if name:
                    result.append(
                        {
                            "name": name,
                            "size": int(node.get("size") or 0),
                            "path": str(node.get("path") or name),
                        }
                    )
            for key in ("lists", "files", "children", "items"):
                child = node.get(key)
                if isinstance(child, list):
                    for sub in child:
                        _visit(sub)
        elif isinstance(node, list):
            for sub in node:
                _visit(sub)

    _visit(tree)
    return result[:200]


def _quality_score(text: str) -> int:
    """按常见画质与封装关键词给出规则评分，供模型失败时降级使用。"""
    low = text.lower()
    score = 0
    for token, weight in (
        ("4k", 40),
        ("2160", 40),
        ("uhd", 40),
        ("remux", 30),
        ("bluray", 20),
        ("blu-ray", 20),
        ("hdr", 15),
        ("dolby", 12),
        ("dv", 8),
        ("1080", 20),
        ("720", 8),
        ("web-dl", 5),
        ("国语", 6),
        ("中字", 6),
        ("中英", 4),
    ):
        if token in low:
            score += weight
    return score


def _clean_title(raw: str) -> str:
    return re.sub(r'[\\/:*?"<>|]', "", str(raw or "").strip())[:120] or "未命名"


def fallback_decision(title: str, year: int | None, candidates: list[dict], root: str = "/") -> dict:
    """模型不可用时的规则降级：按画质关键词择优并生成安全 Jellyfin 目录与文件名。"""
    if not candidates:
        raise LLMError("没有可用于判定的影视资源")
    base = normalize_quark_path(root, "/").rstrip("/")
    best = max(
        candidates,
        key=lambda c: _quality_score(
            " ".join(
                [str(c.get("title") or "")]
                + [str(f.get("name") or "") for f in (c.get("files") or [])[:40]]
            )
        ),
    )
    main_title = _clean_title(title or best.get("title") or "未命名")
    year_text = f" ({year})" if year else ""
    files = [f for f in (best.get("files") or []) if str(f.get("name") or "").lower().endswith((VIDEO_EXTS + SUB_EXTS))]
    videos = [f for f in files if str(f.get("name") or "").lower().endswith(VIDEO_EXTS)]
    quality = "4K" if _quality_score(str(best.get("title") or "")) >= 40 else "1080P"
    is_tv = bool(re.search(r"(S\d{1,2}E\d{1,2}|第\d+集|\d{1,2}集全|Season\s*\d+)", " ".join(f["name"] for f in files), re.I))
    if is_tv:
        folder = f"{base}/电视剧/{main_title}{year_text}/Season 01"
        name_map = {}
        for idx, item in enumerate(videos, 1):
            ext = item["name"].rsplit(".", 1)[-1].lower()
            name_map[item["name"]] = f"{main_title}{year_text} - S01E{idx:02d}.{ext}"
    else:
        folder = f"{base}/电影/{main_title}{year_text} [{quality}]"
        name_map = {}
        for item in videos[:1]:
            ext = item["name"].rsplit(".", 1)[-1].lower()
            name_map[item["name"]] = f"{main_title}{year_text} [{quality}].{ext}"
        for item in files:
            if item["name"].lower().endswith(SUB_EXTS) and item["name"] not in name_map:
                name_map[item["name"]] = f"{main_title}{year_text} [{quality}].{item['name'].rsplit('.', 1)[-1].lower()}"
    return {
        "media_type": "tv" if is_tv else "movie",
        "title": main_title,
        "year": year,
        "pick_index": int(best.get("index") or 0),
        "folder": folder,
        "quality": quality,
        "rename_map": name_map,
        "reason": "模型不可用，已按规则择优并生成 Jellyfin 命名",
        "fallback": True,
    }


def _parse_json_object(text: str) -> dict:
    """从模型响应中提取 JSON 对象，兼容 markdown 代码块包裹。"""
    raw = str(text or "").strip()
    match = re.search(r"```(?:json)?\s*(\{[\s\S]*?\})\s*```", raw, re.I)
    if match:
        raw = match.group(1).strip()
    start = raw.find("{")
    end = raw.rfind("}")
    if start < 0 or end <= start:
        raise LLMError("模型未返回有效的 JSON 判定结果")
    try:
        obj = json.loads(raw[start : end + 1])
    except (ValueError, json.JSONDecodeError):
        raise LLMError("模型返回的 JSON 无法解析") from None
    if not isinstance(obj, dict):
        raise LLMError("模型返回的判定结果格式不正确")
    return obj


def _validate_decision(obj: dict, title: str, year: int | None, candidates: list[dict], root: str) -> dict:
    """严格校验模型输出并限制目录与文件名在安全范围内。"""
    media_type = str(obj.get("media_type") or "movie").strip().lower()
    if media_type not in VALID_MEDIA_TYPES:
        raise LLMError("模型返回的影片类型无效")
    try:
        pick_index = int(obj.get("pick_index", 0))
    except (TypeError, ValueError):
        raise LLMError("模型返回的资源序号无效") from None
    if not 0 <= pick_index < len(candidates):
        raise LLMError("模型返回的资源序号超出候选范围")
    folder = normalize_quark_path(str(obj.get("folder") or "").strip(), root)
    if folder in ("/", normalize_quark_path(root, root)):
        raise LLMError("模型未给出有效的存放目录")
    raw_map = obj.get("rename_map")
    if isinstance(raw_map, str):
        try:
            raw_map = json.loads(raw_map)
        except (ValueError, json.JSONDecodeError):
            raw_map = {}
    if not isinstance(raw_map, dict):
        raise LLMError("模型返回的文件命名映射无效")
    name_map: dict[str, str] = {}
    for old, new in raw_map.items():
        old_name = str(old or "").strip()
        new_name = str(new or "").strip()
        if not old_name or not new_name:
            continue
        ext = new_name.rsplit(".", 1)[-1].lower() if "." in new_name else ""
        if ext and "." + ext not in (VIDEO_EXTS + SUB_EXTS):
            continue
        if not ext:
            continue
        name_map[old_name] = safe_file_name(new_name)
    out_year = year
    if obj.get("year") not in (None, ""):
        try:
            parsed_year = int(obj["year"])
            if 1900 <= parsed_year <= 2100:
                out_year = parsed_year
        except (TypeError, ValueError):
            pass
    return {
        "media_type": media_type,
        "title": _clean_title(obj.get("title") or title),
        "year": out_year,
        "pick_index": pick_index,
        "folder": folder,
        "quality": str(obj.get("quality") or "")[:40],
        "rename_map": name_map,
        "reason": str(obj.get("reason") or "")[:300],
        "fallback": False,
    }


class LLMJudge:
    """OpenAI 兼容模型客户端，用于影视类型/画质择优与 Jellyfin 规范命名。"""

    def __init__(self, base_url: str, api_key: str, model: str, http=None, subject_id: str = "", root: str = "/"):
        """初始化模型客户端，API Key 仅保存在实例内存中。"""
        key = str(api_key or "").strip()
        if key.lower().startswith("bearer "):
            key = key[7:].strip()
        if not key:
            raise LLMError("请先填写模型 API Key")
        self.base_url = str(base_url or "").strip().rstrip("/")
        parsed = urlsplit(self.base_url)
        if parsed.scheme not in ("http", "https") or not parsed.hostname:
            raise LLMError("模型 API Base URL 无效")
        self.api_key = key
        self.model = str(model or "").strip()
        if not self.model:
            raise LLMError("请先填写模型名称")
        self.http = http or pooled_client()
        self.subject_id = str(subject_id or "")
        self.root = normalize_quark_path(root, "/")

    def _endpoint(self) -> str:
        return self.base_url if self.base_url.endswith("/chat/completions") else self.base_url + "/chat/completions"

    def _call(self, messages: list[dict], with_json_mode: bool) -> str:
        body = {"model": self.model, "messages": messages, "temperature": 0, "max_tokens": 1200}
        if with_json_mode:
            body["response_format"] = {"type": "json_object"}
        headers = {"Authorization": f"Bearer {self.api_key}", "Content-Type": "application/json"}
        try:
            resp = self.http.post(self._endpoint(), headers=headers, json=body, timeout=60)
        except httpx.HTTPError:
            _log("warning", self.subject_id, "call", "result=network_error")
            raise LLMError("模型接口网络不可用，请检查 Base URL") from None
        if resp.status_code >= 400 and with_json_mode:
            # 部分兼容接口不支持 response_format，去掉后重试一次
            return self._call(messages, False)
        try:
            obj = resp.json()
        except (ValueError, json.JSONDecodeError):
            raise LLMError("模型接口返回了异常响应") from None
        if resp.status_code >= 400:
            msg = str((obj.get("error") or {}).get("message") or "")[:160]
            _log("warning", self.subject_id, "call", f"status={resp.status_code}")
            raise LLMError(f"模型接口请求失败（HTTP {resp.status_code}）：{msg}")
        choices = obj.get("choices") or []
        if not choices:
            raise LLMError("模型接口未返回判定结果")
        return str(((choices[0] or {}).get("message") or {}).get("content") or "")

    def judge(self, title: str, year: int | None, candidates: list[dict]) -> dict:
        """对一页候选资源进行类型、画质与命名判定，失败时降级到规则。"""
        if not candidates:
            raise LLMError("没有可用于判定的影视资源")
        compact = []
        for c in candidates[:20]:
            files = [{"name": f.get("name"), "size": f.get("size")} for f in (c.get("files") or [])[:60]]
            compact.append(
                {
                    "index": c.get("index"),
                    "title": c.get("title"),
                    "updatedAt": c.get("updated_at"),
                    "files": files,
                }
            )
        system = (
            "你是影视资源整理助手，只输出一个严格 JSON 对象，不要输出解释文字。"
            "任务：根据豆瓣影片信息和候选网盘分享目录，判断是电影还是电视剧，选出画质最高、资源最完整的一条，"
            "并按 Jellyfin 规范给出存放目录与文件重命名映射。\n"
            "目录规范：电影为 /电影/{片名} ({年份}) [{画质}]；"
            "电视剧为 /电视剧/{剧名} ({年份})/Season {两位季号}。\n"
            "命名规范：电影为 {片名} ({年份}) [{画质}].{原扩展名}；"
            "电视剧为 {剧名} ({年份}) - S{季号}E{集号}.{原扩展名}；字幕文件保持同主名。\n"
            "输出字段：media_type(movie|tv), title, year, pick_index(整数), "
            "folder(以输入 root 为前缀的绝对路径，不得越界), "
            "quality, rename_map(原始文件名为键、规范文件名为值的对象), reason(不超过80字)。"
            "rename_map 的键必须精确来自候选 files[].name，扩展名保持不变，禁止路径穿越与非法字符。"
        )
        user = json.dumps(
            {"douban_title": title, "douban_year": year, "root": self.root, "candidates": compact},
            ensure_ascii=False,
        )
        try:
            raw = self._call(
                [{"role": "system", "content": system}, {"role": "user", "content": user}],
                True,
            )
            decision = _validate_decision(_parse_json_object(raw), title, year, candidates, self.root)
            _log(
                "info",
                self.subject_id,
                "judge",
                f"media_type={decision['media_type']} pick_index={decision['pick_index']} "
                f"quality={decision['quality'] or '-'} folder={decision['folder']}",
            )
            return decision
        except (LLMError, QuarkError, ValueError) as exc:
            _log("warning", self.subject_id, "judge", f"result=fallback reason={str(exc)[:120]}")
            return fallback_decision(title, year, candidates, self.root)

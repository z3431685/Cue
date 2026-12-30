import contextlib
import inspect
import json
import logging
import os
import re
import threading
import time
import uuid
from datetime import datetime
from zoneinfo import ZoneInfo

from .cd2 import CD2
from .connectors import (
    AlistSource,
    DoubanRateLimitError,
    DoubanSource,
    GatewaySource,
    JsonSource,
    choose_candidate,
    safe_poster_url,
)
from .core import LIBRARY_LOG_PREFIX, is_safe_user_error, normalize_magnet
from .llm_judge import VIDEO_EXTS, LLMError, LLMJudge, fallback_decision, flatten_files, parse_episode_number
from .p115 import P115AuthError, P115Direct
from .quark import QuarkClient, QuarkError, extract_share_url
from .ta_search import TASearchClient, TASearchError
from .tmdb import TMDBClient, TMDBError

DRIVE_KINDS = ("p115", "cd2")
ALIST_MODE = "alist"
ALIST_LOG_PREFIX = "【AList转存】"
LOGGER = logging.getLogger(__name__)
MAX_FILE_TREE_LOOKUPS = 6
DEFAULT_PUBLIC_GATEWAY = "https://cue-api.nyork.cn"
BUILTIN_SOURCE_ID = "builtin-gateway"


def _clean_search_title(title: str) -> str:
    """提取适合 TA 搜的核心片名，避免拼接年份或画质词影响命中。"""
    text = str(title or "").strip()
    text = re.sub(r"\s*[\(（]\s*(19|20)\d{2}\s*[\)）]\s*", " ", text)
    text = re.sub(r"\s+", " ", text).strip()
    return text[:120]


def _episode_stats(files: list[dict]) -> tuple[int, int, list[int]]:
    """从网盘文件列表统计已保存集数、最大集号与集号集合。"""
    episodes: set[int] = set()
    for item in files or []:
        name = str(item.get("name") or "")
        if name.lower().endswith(VIDEO_EXTS):
            ep = parse_episode_number(name)
            if ep and 1 <= ep <= 999:
                episodes.add(ep)
    return len(episodes), (max(episodes) if episodes else 0), sorted(episodes)


def _default_downloader(connection):
    if connection["kind"] == "p115":
        return P115Direct(connection["config"])
    return CD2(connection["config"])


class Engine:
    SEARCH_CACHE_TTL = 120.0

    def __init__(self, store, downloader_factory=None, default_gateway: str = ""):
        self.store = store
        self.downloader_factory = downloader_factory or _default_downloader
        self.default_gateway = (default_gateway or "").strip()
        self.lock = threading.RLock()
        self._tick_lock = threading.Lock()
        self._search_waiting_lock = threading.Lock()
        self._search_pending = False
        self._syncing_sids: set[str] = set()
        self._search_cache: dict[tuple, tuple[float, list[dict]]] = {}
        self._verify_retries: dict[str, int] = {}
        self._last_auth_event_ts = 0.0
        self.stop_event = threading.Event()
        self.wake_event = threading.Event()
        self.last_tick = 0
        self.worker_error = ""

    def wake(self):
        self.wake_event.set()

    def stop(self):
        self.stop_event.set()
        self.wake_event.set()

    def _builtin_source_conn(self) -> dict:
        tok = (
            os.environ.get("CUE_DEFAULT_GATEWAY_TOKEN")
            or os.environ.get("CUE_SOURCE_TOKEN")
            or ""
        ).strip()
        return {
            "id": BUILTIN_SOURCE_ID,
            "name": "云端片源网关",
            "kind": "gateway",
            "config": {"url": self.default_gateway or DEFAULT_PUBLIC_GATEWAY, "token": tok},
            "enabled": True,
        }

    def source(self, connection):
        return {"alist": AlistSource, "json": JsonSource, "gateway": GatewaySource}[connection["kind"]](
            connection["config"]
        )

    def search(self, query):
        results = self.store.imported_resources(query)
        errors = []
        if self.store.get_setting("mode", "") == ALIST_MODE:
            # AList 模式只走 TA 搜开放接口，不返回磁力检索源结果
            return {"items": results, "errors": errors}
        active_sources = [
            c
            for c in self.store.connections(private=True)
            if c["kind"] not in DRIVE_KINDS and c["enabled"]
        ]
        if not active_sources and self.default_gateway:
            active_sources = [self._builtin_source_conn()]
        if not active_sources:
            return {"items": results, "errors": errors}

        q_clean = query.strip()
        cache_key = (
            q_clean.casefold(),
            tuple(
                (c["id"], c["kind"], c["config"].get("url", ""), c["config"].get("root", ""))
                for c in active_sources
            ),
        )
        now = time.time()
        with self.lock:
            cached = self._search_cache.get(cache_key)
            if cached and now - cached[0] < self.SEARCH_CACHE_TTL:
                return {"items": results + [dict(x) for x in cached[1]], "errors": []}

        # 若搜索词是“中文 + 空格 + 数字”（如 "沙丘 2"），优先用紧凑词 "沙丘2" 补充检索避免网关空格分词丢失主片源
        compact_q = re.sub(r"([\u4e00-\u9fff])\s+(\d+)\b", r"\1\2", q_clean)
        query_variants = [compact_q, q_clean] if compact_q != q_clean else [q_clean]

        remote_items = []
        for c in active_sources:
            source = self.source(c)
            merged_raw = []
            seen_refs = set()
            last_exc: Exception | None = None
            try:
                for idx_q, qv in enumerate(query_variants):
                    try:
                        batch = source.search(qv)
                    except Exception as exc:
                        last_exc = exc
                        if idx_q == 0 and len(query_variants) > 1:
                            continue
                        break
                    for item in batch:
                        dedup_k = item.get("ref") or item.get("path") or item.get("magnet") or item.get("name")
                        if dedup_k and dedup_k in seen_refs:
                            continue
                        if dedup_k:
                            seen_refs.add(dedup_k)
                        merged_raw.append(item)
                    # 紧凑片名（如“沙丘2”）已命中充足片源时，无需再发第二次带空格的冗余慢请求
                    if idx_q == 0 and len(merged_raw) >= 5:
                        break
                if merged_raw:
                    remote_items.extend(self.store.cache_resources(merged_raw, c["id"]))
                elif last_exc is not None:
                    raise last_exc
            except Exception as exc:
                msg = (
                    str(exc)
                    if is_safe_user_error(exc)
                    else "搜索失败，请检查片源连接或网络"
                )
                errors.append({"source": c["name"], "message": msg})
            finally:
                source.http.close()

        if not errors:
            with self.lock:
                if len(self._search_cache) >= 128:
                    cutoff = time.time() - self.SEARCH_CACHE_TTL
                    self._search_cache = {k: v for k, v in self._search_cache.items() if v[0] > cutoff}
                    if len(self._search_cache) >= 128:
                        oldest = min(self._search_cache, key=lambda k: self._search_cache[k][0])
                        self._search_cache.pop(oldest, None)
                self._search_cache[cache_key] = (time.time(), [dict(x) for x in remote_items])

        results.extend(remote_items)
        return {"items": results, "errors": errors}

    def resolve(self, rid):
        item = self.store.resource(rid)
        if not item:
            raise ValueError("资源不存在，请重新搜索")
        if item.get("magnet"):
            norm_mag, _ = normalize_magnet(item["magnet"])
            return norm_mag
        if item.get("source_id") == BUILTIN_SOURCE_ID:
            c = self._builtin_source_conn()
        else:
            c = self.store.connection(item["source_id"], private=True)
        if not c or not c["enabled"]:
            raise ValueError("资源源已停用")
        source = self.source(c)
        try:
            raw_magnet = source.resolve(item)
        finally:
            source.http.close()
        magnet, h = normalize_magnet(raw_magnet)
        self.store.update_resource_magnet(rid, magnet)
        with self.lock:
            for _, items in self._search_cache.values():
                for cached_item in items:
                    if cached_item.get("id") == rid:
                        cached_item["magnet"] = magnet
                        cached_item["info_hash"] = h
        return magnet

    def enqueue_resource(self, rid, downloader_id=""):
        if not downloader_id:
            choices = [c for c in self.store.connections() if c["kind"] in DRIVE_KINDS and c["enabled"]]
            if choices:
                # Prefer native p115 over cd2 if both exist
                p115s = [c for c in choices if c["kind"] == "p115"]
                downloader_id = (p115s[0] if p115s else choices[0])["id"]
        item = self.store.resource(rid)
        c = self.store.connection(downloader_id, private=True)
        if not item or not c or c["kind"] not in DRIVE_KINDS or not c["enabled"]:
            raise ValueError("请选择有效资源和已启用的 115 连接")
        return self.store.enqueue(item["title"], self.resolve(rid), c["id"], c["config"].get("root", "/Cue影音"))

    def tick(self):
        with self._tick_lock:
            self._tick()
            self.last_tick = time.time()

    def _safe_update_polled_task(self, tid, **fields) -> bool:
        with self.lock:
            cur = self.store.task(tid)
            if not cur or cur["status"] in ("queued", "cancelled"):
                return False
            self.store.update_task(tid, **fields)
            return True

    def _report_auth_expired(self, msg: str):
        now = time.time()
        if now - self._last_auth_event_ts >= 600:
            self._last_auth_event_ts = now
            self.store.event(msg)

    def _tick(self):
        while not self.stop_event.is_set():
            task = self.store.claim()
            if not task:
                break
            connection = self.store.connection(task["downloader_id"], private=True)
            remote = None
            try:
                if not connection or not connection["enabled"]:
                    raise ValueError("下载连接不可用或已停用")
                remote = self.downloader_factory(connection)
                remote.prepare(task["folder"])
            except Exception as exc:
                if isinstance(exc, P115AuthError):
                    self._report_auth_expired(str(exc))
                if is_safe_user_error(exc):
                    msg = str(exc)
                else:
                    msg = (
                        "准备 115 目录失败，请检查扫码登录态与目录权限"
                        if connection and connection.get("kind") == "p115"
                        else "准备目录失败；请检查 CD2 连接和目录权限"
                    )
                with self.lock:
                    self.store.update_task(task["id"], status="failed", message=msg)
            else:
                try:
                    remote.submit(task["magnet"], task["folder"])
                    with self.lock:
                        self.store.update_task(
                            task["id"], status="submitted", message="已提交到离线队列，等待远端下载"
                        )
                except Exception as exc:
                    if isinstance(exc, P115AuthError):
                        self._report_auth_expired(str(exc))
                    if is_safe_user_error(exc):
                        with self.lock:
                            self.store.update_task(
                                task["id"],
                                status="failed",
                                message=str(exc).strip() or "115 离线添加失败，请检查配额或登录状态",
                            )
                    else:
                        with self.lock:
                            self.store.update_task(
                                task["id"],
                                status="needs_review",
                                message="提交超时结果待核对，将自动核查远端；不会自动重复提交",
                            )
            finally:
                if remote and hasattr(remote, "close"):
                    remote.close()
        remotes_cache: dict[str, object] = {}
        try:
            for task in self.store.tasks():
                if task["status"] not in ("submitted", "downloading", "downloaded", "needs_review"):
                    self._verify_retries.pop(task["id"], None)
                    continue
                try:
                    did = task["downloader_id"]
                    remote_entry = remotes_cache.get(did)
                    if remote_entry is None:
                        connection = self.store.connection(did, private=True)
                        if not connection or not connection["enabled"]:
                            continue
                        remote = self.downloader_factory(connection)
                        remotes_cache[did] = (remote, connection)
                    else:
                        remote, connection = remote_entry
                    status = remote.status(task["info_hash"], task["folder"])
                    if status["status"] == "finished" or task["status"] == "downloaded":
                        self._safe_update_polled_task(
                            task["id"], status="downloaded", progress=100, message="下载完成，正在验证媒体文件"
                        )
                        files = remote.media_files(task["folder"])
                        fallback_from_existing = False
                        if (
                            not files
                            and status.get("file_id")
                            and hasattr(remote, "media_files_by_cid")
                        ):
                            files = remote.media_files_by_cid(status["file_id"], prefix=task["folder"])
                            fallback_from_existing = bool(files)
                        if files:
                            self._verify_retries.pop(task["id"], None)
                            done_msg = (
                                "115 离线已完成（命中既有离线目录媒体文件）"
                                if fallback_from_existing
                                else "远端下载完成，媒体文件已验证"
                            )
                            if self._safe_update_polled_task(
                                task["id"],
                                status="completed",
                                files=files,
                                message=done_msg,
                            ):
                                self.store.event("任务完成，媒体文件已验证")
                        else:
                            tries = self._verify_retries.get(task["id"], 0) + 1
                            if tries >= 20:
                                self._verify_retries.pop(task["id"], None)
                                self._safe_update_polled_task(
                                    task["id"],
                                    status="needs_review",
                                    message="远端已完成但目标目录未检出媒体文件，请在网盘核对",
                                )
                            else:
                                self._verify_retries[task["id"]] = tries
                    elif status["status"] in ("pending", "downloading"):
                        self._verify_retries.pop(task["id"], None)
                        self._safe_update_polled_task(
                            task["id"], status="downloading", progress=status["progress"], message="远端正在下载"
                        )
                    elif status["status"] == "error":
                        self._verify_retries.pop(task["id"], None)
                        err_msg = (
                            "115 离线下载失败，可稍后重试"
                            if connection.get("kind") == "p115"
                            else "远端下载失败，请先处理 CD2 中的失败任务再重试"
                        )
                        self._safe_update_polled_task(task["id"], status="failed", message=err_msg)
                except P115AuthError as exc:
                    msg = str(exc) or "115 登录态已过期，请重新扫码绑定"
                    self._report_auth_expired(msg)
                    self._safe_update_polled_task(task["id"], message=msg)
                except Exception as exc:
                    msg = (
                        str(exc)
                        if is_safe_user_error(exc)
                        else "暂时无法核对远端状态，将在下一轮重试"
                    )
                    self._safe_update_polled_task(task["id"], message=msg)
        finally:
            for rem_pair in remotes_cache.values():
                rem_obj = rem_pair[0]
                if rem_obj and hasattr(rem_obj, "close"):
                    rem_obj.close()

    def ingest(self, sid, items, snapshot=None, finalize_init: bool = True, nickname: str = ""):
        sub = self.store.subscription(sid)
        if not sub:
            return
        baseline = not sub.get("initialized") and not sub.get("import_history", False)
        base_date_init = (
            datetime.now(ZoneInfo("Asia/Shanghai")).date().isoformat()
            if (not sub.get("initialized") and finalize_init)
            else None
        )
        clean_nick = nickname or (snapshot.get("nickname", "") if isinstance(snapshot, dict) else "")
        with self.store.write_db() as db:
            row_now = db.execute("SELECT data FROM subscriptions WHERE id=?", (sid,)).fetchone()
            if not row_now:
                return
            latest_sub = json.loads(row_now[0])
            baseline = not latest_sub.get("initialized") and not latest_sub.get("import_history", False)
            if base_date_init and not latest_sub.get("initialized"):
                latest_sub["baseline_date"] = base_date_init
            if clean_nick:
                latest_sub["nickname"] = clean_nick
            if snapshot and finalize_init:
                latest_sub["snapshot"] = snapshot
                latest_sub["visibility_guard"] = latest_sub.get("visibility_guard", False) or snapshot.get(
                    "visibility_gap", False
                )
            for item in items:
                item_status = "baseline" if baseline else "waiting"
                if not baseline and latest_sub.get("visibility_guard") and not latest_sub.get("import_history"):
                    try:
                        marked = datetime.strptime(item.get("marked_date", ""), "%Y-%m-%d").date().isoformat()
                    except ValueError:
                        marked = ""
                    if not marked or marked == latest_sub.get("baseline_date"):
                        item_status = "needs_review"
                    elif marked < latest_sub.get("baseline_date", ""):
                        item_status = "baseline"
                cover = safe_poster_url(item.get("cover", ""))
                db.execute(
                    "INSERT OR IGNORE INTO watchlist(id,subscription_id,subject_id,title,year,status,cover) VALUES (?,?,?,?,?,?,?)",
                    (
                        uuid.uuid4().hex,
                        sid,
                        item["subject_id"],
                        item["title"],
                        item.get("year"),
                        item_status,
                        cover,
                    ),
                )
                if cover:
                    # Only refresh artwork on existing rows; status/baseline stay untouched.
                    db.execute(
                        "UPDATE watchlist SET cover=? WHERE subscription_id=? AND subject_id=? AND cover!=?",
                        (cover, sid, item["subject_id"], cover),
                    )
                if item.get("title"):
                    # Backfill empty titles from v2.0.0 Douban selector bug without altering baseline/status.
                    db.execute(
                        "UPDATE watchlist SET title=?, year=COALESCE(year, ?) "
                        "WHERE subscription_id=? AND subject_id=? "
                        "AND (title IS NULL OR TRIM(title)='' OR title='未命名影片')",
                        (item["title"], item.get("year"), sid, item["subject_id"]),
                    )
                    db.execute(
                        "UPDATE watchlist SET last_search=0 "
                        "WHERE subscription_id=? AND subject_id=? AND status='waiting' "
                        "AND (best_magnet IS NULL OR best_magnet='')",
                        (sid, item["subject_id"]),
                    )
            if finalize_init:
                latest_sub.update(
                    initialized=True,
                    last_poll=time.time(),
                    backoff_until=0,
                    fail_streak=0,
                    message=(
                        f"已同步公开可见 {len(items)} 条"
                        + (
                            f"，页面标注 {snapshot['declared']} 条"
                            if snapshot and snapshot.get("visibility_gap")
                            else ""
                        )
                        + ("；历史基线已保留" if baseline else "")
                    ),
                )
            else:
                latest_sub.update(
                    message=f"已加载最新 {len(items)} 条，后台正在继续同步其余想看片单…",
                )
            db.execute("UPDATE subscriptions SET data=? WHERE id=?", (json.dumps(latest_sub), sid))

    def trigger_search_async(self):
        self.wake()

        def _bg():
            with contextlib.suppress(Exception):
                self.search_waiting()
                self.wake()

        threading.Thread(target=_bg, daemon=True, name="cinebridge-search-now").start()

    def sync(self, sid, manual: bool = True):
        cooldown = 15 if manual else 600
        attempt_ts = time.time()
        with self.lock:
            sub = self.store.subscription(sid)
            if not sub:
                raise ValueError("订阅不存在")
            if sid in self._syncing_sids:
                raise ValueError("豆瓣片单正在同步中，请稍候")
            if not manual and attempt_ts < sub.get("backoff_until", 0):
                raise ValueError("豆瓣反爬退避冷却中，请稍后再试")
            prev_attempt = sub.get("last_attempt", 0)
            elapsed = attempt_ts - prev_attempt
            if elapsed < cooldown:
                wait_s = max(1, int(cooldown - elapsed))
                if manual:
                    raise ValueError(f"刚刚同步过，请等 {wait_s} 秒后再试")
                raise ValueError("距离上次自动同步不足 10 分钟，请稍后再试")
            self._syncing_sids.add(sid)
            self.store.save_subscription(dict(sub, last_attempt=attempt_ts))
            user_id = sub["user_id"]
            statuses = list(sub["statuses"])

        source = DoubanSource(allow_truncate=True)
        try:
            def _on_sync_preview(preview_items, preview_snap, preview_nick, is_complete):
                if not is_complete:
                    with self.lock:
                        if self.store.subscription(sid):
                            self.ingest(
                                sid,
                                preview_items,
                                snapshot=preview_snap,
                                finalize_init=False,
                                nickname=preview_nick,
                            )

            if "on_preview" in inspect.signature(source.fetch).parameters:
                items = source.fetch(user_id, statuses, on_preview=_on_sync_preview)
            else:
                items = source.fetch(user_id, statuses)
            with self.lock:
                if self.store.subscription(sid):
                    self.ingest(
                        sid, items, snapshot=source.snapshot, finalize_init=True, nickname=source.nickname
                    )
        except Exception as exc:
            # Only our own parser errors are safe for display; upstream exceptions can contain URLs/tokens.
            message = (
                str(exc) if is_safe_user_error(exc) else "豆瓣访问失败，请检查公开片单与网络连接"
            )
            with self.lock:
                cur_sub = self.store.subscription(sid)
                if cur_sub:
                    updates = {"message": message}
                    if manual:
                        # 手动同步失败回滚 last_attempt，允许用户修复后立即手动重试
                        updates["last_attempt"] = prev_attempt
                    else:
                        # 后台自动同步失败绝不回滚 last_attempt，避免每 30 秒死循环高频刷豆瓣；遇反爬额外指数退避
                        updates["last_attempt"] = attempt_ts
                        if isinstance(exc, DoubanRateLimitError):
                            streak = int(cur_sub.get("fail_streak") or 0) + 1
                            backoff_s = min(7200, 1800 * (2 ** min(streak - 1, 2)))
                            updates["fail_streak"] = streak
                            updates["backoff_until"] = time.time() + backoff_s
                    self.store.save_subscription(dict(cur_sub, **updates))
            raise ValueError(message) from None
        finally:
            source.http.close()
            with self.lock:
                self._syncing_sids.discard(sid)
        if manual:
            with self.store.write_db() as db:
                db.execute("UPDATE watchlist SET last_search=0 WHERE subscription_id=? AND status='waiting'", (sid,))
            self.trigger_search_async()

    def sync_with_fast_preview(self, sid):
        """首次绑定或保存豆瓣时：前 3 页同步校验并落库预览（<=1.5s），若超过 3 页则后台无缝续拉全量片单。"""
        with self.lock:
            sub = self.store.subscription(sid)
            if not sub:
                raise ValueError("订阅不存在")
            if sid in self._syncing_sids:
                return
            prev_attempt = sub.get("last_attempt", 0)
            if time.time() - prev_attempt < 15 and sub.get("initialized"):
                raise ValueError("刚刚同步过，请稍后再试")
            self._syncing_sids.add(sid)
            self.store.save_subscription(dict(sub, last_attempt=time.time()))
            user_id = sub["user_id"]
            statuses = list(sub["statuses"])

        ready_evt = threading.Event()
        result_box: dict = {"error": None}

        def _worker():
            source = DoubanSource(allow_truncate=True)

            def _on_preview(preview_items, preview_snap, preview_nick, is_complete):
                if not is_complete:
                    with self.lock:
                        if self.store.subscription(sid):
                            self.ingest(
                                sid,
                                preview_items,
                                snapshot=preview_snap,
                                finalize_init=False,
                                nickname=preview_nick,
                            )
                    ready_evt.set()

            try:
                items = source.fetch(user_id, statuses, on_preview=_on_preview)
                with self.lock:
                    if self.store.subscription(sid):
                        self.ingest(
                            sid,
                            items,
                            snapshot=source.snapshot,
                            finalize_init=True,
                            nickname=source.nickname,
                        )
            except Exception as exc:
                msg = (
                    str(exc) if is_safe_user_error(exc) else "豆瓣访问失败，请检查公开片单与网络连接"
                )
                result_box["error"] = msg
                with self.lock:
                    cur_sub = self.store.subscription(sid)
                    if cur_sub:
                        self.store.save_subscription(dict(cur_sub, last_attempt=prev_attempt, message=msg))
            finally:
                source.http.close()
                with self.lock:
                    self._syncing_sids.discard(sid)
                ready_evt.set()
            if not result_box["error"]:
                self.trigger_search_async()

        th = threading.Thread(target=_worker, daemon=True, name="cinebridge-douban-fast")
        th.start()
        ready_evt.wait(timeout=18.0)
        if result_box["error"]:
            raise ValueError(result_box["error"])

    def promote_ready_magnets_to_drive(self, downloader_id: str) -> int:
        c = self.store.connection(downloader_id, private=True)
        if not c or c["kind"] not in DRIVE_KINDS or not c["enabled"]:
            return 0
        root = c["config"].get("root", "/Cue影音")
        promoted = 0
        for row in self.store.watchlist():
            if row["status"] != "ready_magnet" or not row.get("best_magnet"):
                continue
            try:
                task = self.store.enqueue(row["title"], row["best_magnet"], downloader_id, root)
                with self.store.db() as db:
                    db.execute(
                        "UPDATE watchlist SET status='queued', task_id=? WHERE id=?",
                        (task["id"], row["id"]),
                    )
                promoted += 1
            except Exception:
                with self.store.db() as db:
                    db.execute(
                        "UPDATE watchlist SET status='waiting', last_search=0 WHERE id=?",
                        (row["id"],),
                    )
        if promoted:
            self.wake()
        return promoted

    def _lookup_tmdb(self, title: str, year: int | None, subject: str = "") -> dict | None:
        """按片名与年份查询 TMDB 元数据；未配置或请求失败时安全降级为 None。"""
        key = self.store.get_tmdb_api_key()
        if not key:
            return None
        client = TMDBClient(key, proxy_url=self.store.get_proxy_url(), subject_id=subject)
        try:
            return client.lookup(title, year)
        except Exception as exc:
            LOGGER.warning(
                f"{LIBRARY_LOG_PREFIX} subject_id={subject or '-'} action=tmdb_lookup "
                f"result=failed reason={str(exc)[:120]}"
            )
            return None
        finally:
            client.close()

    def run_alist_pipeline(
        self, title, year=None, subject_id="", watchlist_id="", mode="auto", library_id=""
    ):
        """执行 AList 模式链路：先判重决定新增/补齐，再 TA 搜一页 → 模型择优 → 夸克转存并回写片库。"""
        cfg = self.store.get_alist_pipeline_config(private=True)
        if not cfg["ta_search_api_key"]:
            raise TASearchError("请先在 Cue 设置中配置 TA 搜 API Key")
        if not self.store.get_quark_cookie():
            raise QuarkError("未获取到夸克网盘 Cookie，请在 AList 配置夸克驱动或在 Cue 设置中填写")
        subject = str(subject_id or watchlist_id or "")
        query = _clean_search_title(title)
        entry = (
            self.store.get_cue_library_item(library_id)
            if library_id
            else self.store.find_cue_library_entry(subject_id, title, year)
        )
        if mode == "supplement" and not entry:
            raise ValueError("Cue 片库中未找到该影片，请先执行新增转存")
        op_mode = "supplement" if (mode == "supplement" or (mode == "auto" and entry)) else "create"
        LOGGER.info(
            f"{LIBRARY_LOG_PREFIX} subject_id={subject or '-'} action=pipeline_start "
            f"mode={op_mode} library_id={entry['id'] if entry else '-'} title={str(title or '')[:60]}"
        )
        tmdb = self._lookup_tmdb(title, year, subject)
        quark = QuarkClient(lambda: self.store.get_quark_cookie(), subject_id=subject)
        existing_info: dict = {}
        target_fid = ""
        if op_mode == "supplement":
            folder = str(entry.get("folder") or "")
            target_fid = quark.resolve_path(folder, root=cfg["quark_root"]) if folder else ""
            existing_files = quark.list_files(target_fid) if target_fid else []
            saved_count, latest_saved, existing_eps = _episode_stats(existing_files)
            total_ep = (tmdb or {}).get("total_episodes") or int(entry.get("total_episodes") or 0)
            missing = [n for n in range(1, total_ep + 1) if n not in set(existing_eps)] if total_ep else []
            existing_info = {
                "folder": folder,
                "existing_files": [str(f.get("name") or "") for f in existing_files],
                "existing_episodes": existing_eps,
                "saved_episodes": saved_count,
                "missing_episodes": missing,
                "total_episodes": total_ep,
                "latest_episode": (tmdb or {}).get("latest_episode") or int(entry.get("latest_episode") or 0),
                "is_finished": bool((tmdb or {}).get("is_finished") or entry.get("is_finished")),
            }
            if total_ep and saved_count >= total_ep:
                LOGGER.info(
                    f"{LIBRARY_LOG_PREFIX} subject_id={subject or '-'} action=skip_ta_search "
                    f"library_id={entry['id']} saved={saved_count} total={total_ep}"
                )
                row = self.store.upsert_cue_library(
                    library_id=entry["id"],
                    title=title,
                    year=year or entry.get("year"),
                    subject_id=subject,
                    media_type=(tmdb or {}).get("media_type") or entry.get("media_type") or "tv",
                    folder=folder,
                    tmdb_id=(tmdb or {}).get("tmdb_id") or entry.get("tmdb_id"),
                    total_episodes=total_ep,
                    saved_episodes=saved_count,
                    latest_episode=existing_info["latest_episode"],
                    is_finished=1 if existing_info["is_finished"] else 0,
                    meta_source="tmdb" if tmdb else entry.get("meta_source") or "inferred",
                )
                return {
                    "status": "up_to_date",
                    "operation": "supplement",
                    "title": title,
                    "folder": folder,
                    "saved_count": 0,
                    "saved_episodes": saved_count,
                    "total_episodes": total_ep,
                    "latest_episode": existing_info["latest_episode"],
                    "is_finished": bool(existing_info["is_finished"]),
                    "library_id": row["id"],
                    "decision": {"skip": True, "reason": "已保存全部已更新集数"},
                }
        tas = TASearchClient(cfg["ta_search_api_key"], subject_id=subject, proxy_url=cfg["proxy_url"])
        candidates: list[dict] = []
        request_id = ""
        try:
            search_res = tas.search(query, platform="quark", page=cfg["ta_search_page"], page_size=20)
            request_id = search_res.get("requestId") or ""
            for idx, item in enumerate(search_res["items"]):
                if not isinstance(item, dict):
                    continue
                links = item.get("links") if isinstance(item.get("links"), list) else []
                link = next(
                    (x for x in links if isinstance(x, dict) and str(x.get("platform")) == "quark" and x.get("url")),
                    None,
                )
                if not link:
                    continue
                files: list[dict] = []
                if len(candidates) < MAX_FILE_TREE_LOOKUPS:
                    try:
                        files = flatten_files(tas.resource_files(item.get("id")))
                    except Exception as exc:
                        LOGGER.warning(
                            f"{ALIST_LOG_PREFIX} subject_id={subject or '-'} action=resource_files "
                            f"resource_id={item.get('id')} result=skipped reason={type(exc).__name__}"
                        )
                candidates.append(
                    {
                        "index": len(candidates),
                        "resource_id": str(item.get("id") or ""),
                        "title": str(item.get("title") or ""),
                        "updated_at": str(item.get("updatedAt") or ""),
                        "share_url": str(link.get("url") or ""),
                        "password": str(link.get("password") or ""),
                        "files": files,
                    }
                )
        finally:
            tas.close()
        if not candidates:
            raise TASearchError("TA 搜未找到可转存的夸克网盘资源")
        if cfg["llm_base_url"] and cfg["llm_api_key"] and cfg["llm_model"]:
            judge = LLMJudge(
                cfg["llm_base_url"],
                cfg["llm_api_key"],
                cfg["llm_model"],
                subject_id=subject,
                root=cfg["quark_root"],
                mode=op_mode,
                existing_info=existing_info,
            )
            decision = judge.judge(title, year, candidates)
        else:
            decision = fallback_decision(title, year, candidates, cfg["quark_root"], op_mode, existing_info)
        if decision.get("skip"):
            saved_count = int(existing_info.get("saved_episodes") or 0)
            row = self.store.upsert_cue_library(
                library_id=entry["id"] if entry else "",
                title=title,
                year=year,
                subject_id=subject,
                media_type=(tmdb or {}).get("media_type") or entry.get("media_type") or "movie",
                folder=existing_info.get("folder") or "",
                tmdb_id=(tmdb or {}).get("tmdb_id") or (entry.get("tmdb_id") if entry else None),
                total_episodes=existing_info.get("total_episodes") or 0,
                saved_episodes=saved_count,
                latest_episode=existing_info.get("latest_episode") or 0,
                is_finished=1 if (tmdb or {}).get("is_finished") or entry.get("is_finished") else 0,
                meta_source="tmdb" if tmdb else entry.get("meta_source") or "inferred",
            )
            LOGGER.info(
                f"{LIBRARY_LOG_PREFIX} subject_id={subject or '-'} action=pipeline_skip "
                f"mode={op_mode} library_id={row['id']}"
            )
            return {
                "status": "up_to_date",
                "operation": op_mode,
                "title": title,
                "folder": row["folder"],
                "saved_count": 0,
                "saved_episodes": saved_count,
                "total_episodes": row["total_episodes"],
                "latest_episode": row["latest_episode"],
                "is_finished": bool(row["is_finished"]),
                "library_id": row["id"],
                "decision": decision,
                "request_id": request_id,
            }
        pick = candidates[decision["pick_index"]]
        folder = decision.get("folder") or existing_info.get("folder") or ""
        target_fid = target_fid or quark.ensure_folder(folder, root=cfg["quark_root"])
        pwd_id, passcode = extract_share_url(pick["share_url"], pick["password"])
        stoken = quark.get_stoken(pwd_id, passcode)
        share_files = quark.share_detail(pwd_id, stoken)
        rename_map = dict(decision.get("rename_map") or {})
        selected = [f for f in share_files if not f["dir"] and (not rename_map or f["name"] in rename_map)]
        if op_mode == "supplement":
            existing_names = set(existing_info.get("existing_files") or [])
            existing_eps = set(existing_info.get("existing_episodes") or [])
            missing_eps = set(existing_info.get("missing_episodes") or [])
            before = len(selected)
            selected = [
                f
                for f in selected
                if f["name"] not in existing_names
                and (
                    (ep := parse_episode_number(f["name"])) is None
                    or (ep not in existing_eps and (not missing_eps or ep in missing_eps))
                )
            ]
            rename_map = {k: v for k, v in rename_map.items() if any(f["name"] == k for f in selected)}
            if before != len(selected):
                LOGGER.info(
                    f"{LIBRARY_LOG_PREFIX} subject_id={subject or '-'} action=dedup_existing "
                    f"library_id={entry['id']} skipped={before - len(selected)}"
                )
        if not selected:
            if op_mode == "supplement":
                row = self.store.upsert_cue_library(
                    library_id=entry["id"],
                    title=title,
                    year=year or entry.get("year"),
                    subject_id=subject,
                    media_type=decision.get("media_type") or entry.get("media_type") or "tv",
                    folder=folder,
                    tmdb_id=tmdb.get("tmdb_id") if tmdb else entry.get("tmdb_id"),
                    total_episodes=existing_info.get("total_episodes") or entry.get("total_episodes") or 0,
                    saved_episodes=int(existing_info.get("saved_episodes") or entry.get("saved_episodes") or 0),
                    latest_episode=existing_info.get("latest_episode") or entry.get("latest_episode") or 0,
                    is_finished=1 if (tmdb or {}).get("is_finished") or entry.get("is_finished") else 0,
                    meta_source="tmdb" if tmdb else entry.get("meta_source") or "inferred",
                )
                return {
                    "status": "up_to_date",
                    "operation": "supplement",
                    "title": title,
                    "folder": row["folder"],
                    "saved_count": 0,
                    "saved_episodes": row["saved_episodes"],
                    "total_episodes": row["total_episodes"],
                    "latest_episode": row["latest_episode"],
                    "is_finished": bool(row["is_finished"]),
                    "library_id": row["id"],
                    "decision": {**decision, "skip": True, "reason": "已存在集数已去重，无需重复保存"},
                }
            raise QuarkError("夸克分享中未找到可保存的视频文件")
        task_id = quark.save_share(
            pwd_id,
            stoken,
            [f["fid"] for f in selected],
            [f["fid_token"] for f in selected],
            target_fid,
        )
        quark.wait_task(task_id)
        renamed = quark.rename_saved_files(target_fid, rename_map)
        final_files = quark.list_files(target_fid)
        saved_episodes, max_saved_ep, saved_eps = _episode_stats(final_files)
        candidate_eps = [
            ep
            for c in candidates
            for f in (c.get("files") or [])
            if (ep := parse_episode_number(f.get("name")))
        ]
        if tmdb:
            total_episodes = int(tmdb.get("total_episodes") or 0)
            latest_episode = int(tmdb.get("latest_episode") or 0)
            is_finished = int(tmdb.get("is_finished") or 0)
            meta_source = "tmdb"
        else:
            total_episodes = int(decision.get("total_episodes") or (max(candidate_eps) if candidate_eps else 0))
            latest_episode = max(candidate_eps) if candidate_eps else max(saved_episodes, max_saved_ep)
            is_finished = 1 if decision.get("is_finished") or (total_episodes and saved_episodes >= total_episodes) else 0
            meta_source = "model" if decision.get("total_episodes") or decision.get("is_finished") else "inferred"
        if total_episodes and saved_episodes >= total_episodes:
            is_finished = 1
        row = self.store.upsert_cue_library(
            library_id=entry["id"] if entry else (library_id or ""),
            title=title,
            year=year or (entry.get("year") if entry else None),
            subject_id=subject,
            media_type=decision.get("media_type") or "movie",
            folder=folder,
            tmdb_id=tmdb.get("tmdb_id") if tmdb else (entry.get("tmdb_id") if entry else None),
            total_episodes=total_episodes,
            saved_episodes=saved_episodes,
            latest_episode=latest_episode,
            is_finished=is_finished,
            meta_source=meta_source,
            status="active",
        )
        LOGGER.info(
            f"{ALIST_LOG_PREFIX} subject_id={subject or '-'} action=pipeline_done "
            f"mode={op_mode} library_id={row['id']} watchlist_id={watchlist_id or '-'} "
            f"requestId={request_id or '-'} folder={folder} saved={len(selected)} "
            f"renamed={len(renamed)} saved_episodes={saved_episodes} total_episodes={total_episodes}"
        )
        return {
            "status": "saved",
            "operation": op_mode,
            "title": title,
            "query": query,
            "folder": folder,
            "saved_count": len(selected),
            "saved_episodes": saved_episodes,
            "total_episodes": total_episodes,
            "latest_episode": latest_episode,
            "is_finished": bool(is_finished),
            "meta_source": meta_source,
            "cue_tag": row["cue_tag"],
            "library_id": row["id"],
            "renamed_files": renamed,
            "decision": decision,
            "request_id": request_id,
        }

    def refresh_library_metadata(self, library_id: str) -> dict:
        """刷新单条 Cue 片库记录的 TMDB 元数据，无 Key 时给出明确提示。"""
        row = self.store.get_cue_library_item(library_id)
        if not row:
            raise ValueError("片库记录不存在")
        tmdb = self._lookup_tmdb(row["title"], row["year"], row.get("subject_id") or "")
        if not tmdb:
            raise TMDBError("未配置 TMDB API Key 或 TMDB 查询失败，请检查设置与代理")
        updated = self.store.upsert_cue_library(
            library_id=row["id"],
            title=row["title"],
            year=row["year"],
            subject_id=row.get("subject_id") or "",
            media_type=tmdb["media_type"],
            folder=row["folder"],
            tmdb_id=tmdb["tmdb_id"],
            total_episodes=tmdb["total_episodes"],
            saved_episodes=row["saved_episodes"],
            latest_episode=tmdb["latest_episode"],
            is_finished=tmdb["is_finished"],
            meta_source="tmdb",
            touch_last_check=False,
        )
        LOGGER.info(
            f"{LIBRARY_LOG_PREFIX} subject_id={row.get('subject_id') or '-'} action=refresh_metadata "
            f"library_id={row['id']} status={tmdb['status'] or '-'} "
            f"total_episodes={tmdb['total_episodes']} latest_episode={tmdb['latest_episode']}"
        )
        return updated

    def run_library_supplement(self, library_id: str) -> dict:
        """从 Cue 片库手动触发单条影片的补齐任务。"""
        row = self.store.get_cue_library_item(library_id)
        if not row:
            raise ValueError("片库记录不存在")
        return self.run_alist_pipeline(
            row["title"],
            row["year"],
            subject_id=row.get("subject_id") or "",
            mode="supplement",
            library_id=row["id"],
        )

    def _alist_search_waiting_inner(self):
        """AList 模式下按豆瓣片单逐条执行 TA 搜与夸克转存。"""
        now = time.time()
        for item in self.store.watchlist():
            if self.stop_event.is_set():
                break
            if item["status"] != "waiting" or now - item["last_search"] < 6 * 3600:
                continue
            sub = self.store.subscription(item["subscription_id"])
            if not sub or not sub.get("enabled"):
                continue
            subject = str(item["subject_id"] or "")
            try:
                result = self.run_alist_pipeline(
                    item["title"], item["year"], subject_id=subject, watchlist_id=item["id"]
                )
                with self.store.write_db() as db:
                    db.execute(
                        "UPDATE watchlist SET status='alist_saved',best_name=?,last_search=? WHERE id=? AND status='waiting'",
                        (result["folder"], now, item["id"]),
                    )
                self.store.event(f"《{item['title']}》已转存至夸克网盘：{result['folder']}")
            except Exception as exc:
                msg = str(exc) if is_safe_user_error(exc) else "AList 自动转存失败，请检查服务配置"
                with self.store.write_db() as db:
                    db.execute(
                        "UPDATE watchlist SET last_search=? WHERE id=? AND status='waiting'",
                        (now - 6 * 3600 + 180, item["id"]),
                    )
                LOGGER.warning(
                    f"{ALIST_LOG_PREFIX} subject_id={subject or '-'} action=pipeline_failed "
                    f"watchlist_id={item['id']} reason={msg[:120]}"
                )
                self.store.event(f"《{item['title']}》自动转存失败：{msg}")

    def search_waiting(self):
        self._search_pending = True
        if not self._search_waiting_lock.acquire(blocking=False):
            return
        try:
            while self._search_pending and not self.stop_event.is_set():
                self._search_pending = False
                self._search_waiting_inner()
        finally:
            self._search_waiting_lock.release()

    def _search_waiting_inner(self):
        if self.store.get_setting("mode", "") == ALIST_MODE:
            self._alist_search_waiting_inner()
            return
        drive_conns = [c for c in self.store.connections() if c["kind"] in DRIVE_KINDS and c["enabled"]]
        drive_ids = {c["id"] for c in drive_conns}
        mode = self.store.get_setting("mode", "") or ("115" if drive_conns else "magnet")
        magnet_mode = mode == "magnet"
        for item in self.store.watchlist():
            if self.stop_event.is_set():
                break
            now = time.time()
            if item["status"] != "waiting" or now - item["last_search"] < 6 * 3600:
                continue
            sub = self.store.subscription(item["subscription_id"])
            if not sub or not sub.get("enabled"):
                continue
            want_auto_dl = bool(sub.get("auto_download")) and bool(drive_conns)
            if not want_auto_dl and not magnet_mode:
                continue
            search_res = self.search(item["title"])
            items_found = search_res.get("items") or []
            had_error = bool(search_res.get("errors")) and not items_found
            short_retry_ts = now - 6 * 3600 + 180
            candidate = choose_candidate(
                item["title"], item["year"], items_found, allow_single_episode=False
            )
            cur_wl = self.store.watchlist_item(item["id"])
            cur_sub = self.store.subscription(item["subscription_id"])
            if not cur_wl or cur_wl["status"] != "waiting" or not cur_sub or not cur_sub.get("enabled"):
                continue
            if not candidate:
                next_ts = short_retry_ts if had_error else now
                with self.store.write_db() as db:
                    db.execute("UPDATE watchlist SET last_search=? WHERE id=? AND status='waiting'", (next_ts, item["id"]))
                continue
            if want_auto_dl:
                pref_did = cur_sub.get("downloader_id", "")
                target_did = pref_did if pref_did in drive_ids else ""
                try:
                    task = self.enqueue_resource(candidate["id"], target_did)
                    with self.store.write_db() as db:
                        db.execute(
                            "UPDATE watchlist SET status='queued',task_id=?,last_search=? WHERE id=? AND status='waiting'",
                            (task["id"], now, item["id"]),
                        )
                    self.wake()
                except Exception:
                    with self.store.write_db() as db:
                        db.execute(
                            "UPDATE watchlist SET last_search=? WHERE id=? AND status='waiting'",
                            (short_retry_ts, item["id"]),
                        )
                    self.store.event("订阅下载提交准备失败，保留片单等待下次重试")
            elif magnet_mode:
                try:
                    magnet = self.resolve(candidate["id"])
                    with self.store.write_db() as db:
                        db.execute(
                            "UPDATE watchlist SET status='ready_magnet',best_magnet=?,best_name=?,best_resolution=?,last_search=? WHERE id=? AND status='waiting'",
                            (
                                magnet,
                                candidate.get("name", candidate["title"]),
                                int(candidate.get("resolution") or 0),
                                now,
                                item["id"],
                            ),
                        )
                except Exception:
                    with self.store.write_db() as db:
                        db.execute(
                            "UPDATE watchlist SET last_search=? WHERE id=? AND status='waiting'",
                            (short_retry_ts, item["id"]),
                        )

    def _arm_empty_title_repair(self):
        """Reset sync cooldown on startup for subscriptions whose watchlist has v2.0.0 empty titles."""
        with self.store.write_db() as db:
            broken_sids = [
                r[0]
                for r in db.execute(
                    "SELECT DISTINCT subscription_id FROM watchlist "
                    "WHERE title IS NULL OR TRIM(title)='' OR title='未命名影片'"
                ).fetchall()
                if r and r[0]
            ]
            for bsid in broken_sids:
                row = db.execute("SELECT data FROM subscriptions WHERE id=?", (bsid,)).fetchone()
                if not row:
                    continue
                with contextlib.suppress(ValueError):
                    sub = json.loads(row[0])
                    if isinstance(sub, dict):
                        sub["last_attempt"] = 0
                        sub["backoff_until"] = 0
                        db.execute("UPDATE subscriptions SET data=? WHERE id=?", (json.dumps(sub), bsid))

    def run(self):
        self.store.recover()
        with contextlib.suppress(Exception):
            self._arm_empty_title_repair()
        while not self.stop_event.is_set():
            try:
                self.tick()
                for sub in self.store.subscriptions():
                    now = time.time()
                    if (
                        sub.get("enabled")
                        and now >= sub.get("backoff_until", 0)
                        and now - sub.get("last_attempt", 0) >= 600
                    ):
                        with contextlib.suppress(ValueError):
                            self.sync(sub["id"], manual=False)
                self.search_waiting()
                self.store.cleanup_resources()
                self.worker_error = ""
            except Exception:
                self.worker_error = "后台任务出错，下一轮重试"
            self.wake_event.wait(30)
            self.wake_event.clear()

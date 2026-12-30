"""Cue 片库、TMDB 元数据、新增/补齐判定与白名单代理配置测试。"""

import json as json_mod
from urllib.parse import urlsplit

import pytest
from fastapi.testclient import TestClient

from cinebridge.core import Store
from cinebridge.llm_judge import LLMJudge, parse_episode_number
from cinebridge.quark import QuarkClient
from cinebridge.ta_search import TASearchClient
from cinebridge.tmdb import TMDBClient


class FakeResponse:
    """模拟 httpx 响应。"""

    def __init__(self, payload=None, status_code=200):
        self.status_code = status_code
        self._payload = payload

    def json(self):
        if self._payload is None:
            raise ValueError("no json")
        return self._payload


class FakeHttp:
    """按路径返回预置 TMDB、TA 搜、夸克与模型响应的测试客户端。"""

    def __init__(
        self, *, tmdb_total=2, tmdb_latest=1, tmdb_status="Returning Series", tv=True, air_season=2
    ):
        self.calls = []
        self.tmdb_total = tmdb_total
        self.tmdb_latest = tmdb_latest
        self.tmdb_status = tmdb_status
        self.tv = tv
        self.air_season = air_season
        self.share_files = []
        self.saved_files = []
        self.folders = {"0": []}
        self._fid_seq = 0
        self.llm_reply = None
        self.ta_search_calls = 0

    def _leaf_fid(self):
        return f"dir-{self._fid_seq}" if self._fid_seq else ""

    def request(self, method, url, *, headers=None, params=None, json=None, timeout=0):
        return self._handle(method, url, headers, params, json)

    def get(self, url, *, headers=None, params=None, timeout=0):
        return self._handle("GET", url, headers, params, None)

    def post(self, url, *, headers=None, json=None, timeout=0):
        return self._handle("POST", url, headers, None, json)

    def _handle(self, method, url, headers, params, body):
        self.calls.append((method, url, headers, params, body))
        path = urlsplit(url).path.lstrip("/")
        if path == "3/configuration":
            return FakeResponse({"images": {}})
        if path == "3/search/tv":
            return FakeResponse({"results": [{"id": 123, "name": "漫长的季节", "first_air_date": "2023-04-22", "popularity": 50}]})
        if path == "3/search/movie":
            return FakeResponse({"results": [{"id": 456, "title": "沙丘", "release_date": "2021-10-22", "popularity": 80}]})
        if path == "3/tv/123":
            return FakeResponse(
                {
                    "id": 123,
                    "name": "漫长的季节",
                    "status": self.tmdb_status,
                    "number_of_episodes": self.tmdb_total,
                    "seasons": [
                        {"season_number": 1, "episode_count": 12},
                        {"season_number": 2, "episode_count": 8},
                    ],
                    "last_episode_to_air": {"season_number": self.air_season, "episode_number": self.tmdb_latest},
                }
            )
        if path == "3/movie/456":
            return FakeResponse({"id": 456, "title": "沙丘", "status": "Released", "release_date": "2021-10-22"})
        if path == "api/open/v1/search":
            self.ta_search_calls += 1
            return FakeResponse(
                {
                    "requestId": "osr_lib_1",
                    "items": [
                        {
                            "id": "r_tv",
                            "title": "漫长的季节 4K 全12集",
                            "links": [{"platform": "quark", "url": "https://pan.quark.cn/s/tv123?pwd=aa11"}],
                        }
                    ],
                }
            )
        if path == "api/open/v1/resources/r_tv/files":
            return FakeResponse(
                {
                    "lists": [
                        {"name": f"漫长的季节 (2023) - S01E{i:02d}.mkv", "size": 1024}
                        for i in range(1, self.tmdb_total + 1)
                    ]
                }
            )
        if path == "v1/chat/completions":
            content = json_mod.dumps(
                self.llm_reply
                or {
                    "skip": False,
                    "media_type": "tv",
                    "title": "漫长的季节",
                    "year": 2023,
                    "pick_index": 0,
                    "folder": "/Cue影音/电视剧/漫长的季节 (2023)/Season 01",
                    "quality": "4K",
                    "total_episodes": 0,
                    "is_finished": False,
                    "rename_map": {
                        f"漫长的季节 (2023) - S01E{i:02d}.mkv": f"漫长的季节 (2023) - S01E{i:02d}.mkv"
                        for i in range(1, self.tmdb_total + 1)
                    },
                    "reason": "画质最优",
                },
                ensure_ascii=False,
            )
            return FakeResponse({"choices": [{"message": {"content": content}}]})
        if path == "1/clouddrive/share/sharepage/token":
            return FakeResponse({"status": 200, "code": 0, "data": {"stoken": "stok-lib"}})
        if path == "1/clouddrive/share/sharepage/detail":
            return FakeResponse(
                {"status": 200, "code": 0, "data": {"list": self.share_files}, "metadata": {"_total": len(self.share_files)}}
            )
        if path == "1/clouddrive/file/sort":
            fid = (params or {}).get("pdir_fid") or "0"
            files = list(self.folders.get(fid, []))
            if fid == self._leaf_fid():
                files.extend(self.saved_files)
            return FakeResponse(
                {"status": 200, "code": 0, "data": {"list": files}, "metadata": {"_total": len(files)}}
            )
        if path == "1/clouddrive/file":
            parent = (body or {}).get("pdir_fid") or "0"
            self._fid_seq += 1
            fid = f"dir-{self._fid_seq}"
            self.folders.setdefault(parent, []).append(
                {"fid": fid, "file_name": (body or {}).get("file_name", ""), "dir": True, "file": False}
            )
            self.folders[fid] = []
            return FakeResponse(
                {"status": 200, "code": 0, "data": {"fid": fid, "file_name": (body or {}).get("file_name", "")}}
            )
        if path == "1/clouddrive/share/sharepage/save":
            selected_ids = set((body or {}).get("fid_list") or [])
            names = {f["file_name"] for f in self.saved_files}
            for f in self.share_files:
                if f["fid"] in selected_ids and f["file_name"] not in names:
                    self.saved_files.append(
                        {"fid": f["fid"], "file_name": f["file_name"], "size": f["size"], "file": True}
                    )
                    names.add(f["file_name"])
            return FakeResponse({"status": 200, "code": 0, "data": {"task_id": "task-lib"}})
        if path == "1/clouddrive/task":
            return FakeResponse({"status": 200, "code": 0, "data": {"status": 2, "save_as": {"save_as_top_fids": ["f1"]}}})
        if path == "1/clouddrive/file/rename":
            return FakeResponse({"status": 200, "code": 0, "data": {}})
        return FakeResponse({"status": 200, "code": 0, "data": {}})

    def close(self):
        pass


def _share_file(idx: int) -> dict:
    name = f"漫长的季节 (2023) - S01E{idx:02d}.mkv"
    return {"fid": f"f{idx}", "file_name": name, "size": 1024, "dir": False, "share_fid_token": f"ft{idx}"}


def _saved_file(idx: int) -> dict:
    name = f"漫长的季节 (2023) - S01E{idx:02d}.mkv"
    return {"fid": f"s{idx}", "file_name": name, "size": 1024, "file": True}


def test_tmdb_lookup_tv_and_movie():
    http = FakeHttp(tmdb_total=20, tmdb_latest=4, tmdb_status="Returning Series")
    client = TMDBClient("tmdb-secret", http=http, subject_id="s1")
    meta = client.lookup("漫长的季节", 2023)
    assert meta["tmdb_id"] == 123
    assert meta["media_type"] == "tv"
    assert meta["total_episodes"] == 20
    # 第二季第 4 集 → 第一季 12 集 + 4 = 16
    assert meta["latest_episode"] == 16
    assert meta["is_finished"] == 0
    assert "tmdb-secret" not in json_mod.dumps(meta)

    http2 = FakeHttp()
    meta2 = TMDBClient("tmdb-secret", http=http2, subject_id="s2").lookup("沙丘", 2021)
    assert meta2["media_type"] == "movie"
    assert meta2["is_finished"] == 1
    assert meta2["total_episodes"] == 1
    assert TMDBClient("tmdb-secret", http=http2).ping()["reachable"] is True


def test_proxy_config_encrypted_and_validated(tmp_path):
    store = Store(tmp_path)
    assert store.save_proxy_config("http://127.0.0.1:7890")["configured"] is True
    assert store.get_proxy_url() == "http://127.0.0.1:7890"
    public = store.get_proxy_config(private=False)
    assert public["has_proxy_url"] is True
    assert public["proxy_url"] == ""
    assert public["proxy_host"] == "127.0.0.1:7890"
    raw_db = (tmp_path / "cinebridge.db").read_bytes().decode("utf-8", "ignore")
    assert "127.0.0.1:7890" not in raw_db
    for bad in ("socks5://127.0.0.1:1080", "ftp://proxy.local", "http://127.0.0.1:99999", "http://host/path"):
        with pytest.raises(ValueError):
            store.save_proxy_config(bad)
    assert store.save_proxy_config(clear_proxy_url=True)["configured"] is False


def test_proxy_only_applies_to_ta_search_and_tmdb(tmp_path, monkeypatch):
    created = []

    def fake_proxied(url):
        created.append(("proxy", url))
        return FakeHttp()

    def fake_pooled():
        created.append(("pooled", ""))
        return FakeHttp()

    for mod in ("cinebridge.connectors", "cinebridge.ta_search", "cinebridge.tmdb"):
        monkeypatch.setattr(f"{mod}.proxied_client", fake_proxied, raising=False)
        monkeypatch.setattr(f"{mod}.pooled_client", fake_pooled, raising=False)
    for mod in ("cinebridge.llm_judge", "cinebridge.quark"):
        monkeypatch.setattr(f"{mod}.pooled_client", fake_pooled, raising=False)
    TASearchClient("ta-key", proxy_url="http://127.0.0.1:7890")
    TMDBClient("tmdb-key", proxy_url="http://127.0.0.1:7890")
    LLMJudge("https://llm.local/v1", "llm-key", "demo")
    QuarkClient("cookie")
    assert [kind for kind, _ in created] == ["proxy", "proxy", "pooled", "pooled"]
    assert created[0][1] == "http://127.0.0.1:7890"


def test_episode_number_parsing():
    assert parse_episode_number("漫长的季节 (2023) - S01E02.mkv") == 2
    assert parse_episode_number("剧集 第12集.mp4") == 12
    assert parse_episode_number(" drama E03.ass") == 3
    assert parse_episode_number(" movie.2021.2160p.mkv") is None


def test_engine_create_then_supplement_then_up_to_date(tmp_path, monkeypatch):
    from cinebridge.engine import Engine

    store = Store(tmp_path)
    store.save_alist_fs_config("http://alist.local", "alist-token", "/")
    store.save_alist_pipeline_config(
        ta_search_api_key="ta-secret",
        llm_base_url="https://llm.local/v1",
        llm_api_key="llm-secret",
        llm_model="demo-model",
        quark_cookie="manual-cookie",
        quark_root="/Cue影音",
        tmdb_api_key="tmdb-secret",
    )
    http = FakeHttp(tmdb_total=2, tmdb_latest=1, tmdb_status="Returning Series", air_season=1)
    monkeypatch.setattr(
        "cinebridge.engine.TASearchClient",
        lambda key, subject_id="", proxy_url="": TASearchClient(key, http=http, subject_id=subject_id),
    )
    monkeypatch.setattr(
        "cinebridge.engine.QuarkClient",
        lambda provider, subject_id="": QuarkClient(provider, http=http, subject_id=subject_id),
    )
    monkeypatch.setattr(
        "cinebridge.engine.LLMJudge",
        lambda url, key, model, subject_id="", root="/", mode="create", existing_info=None: LLMJudge(
            url, key, model, http=http, subject_id=subject_id, root=root, mode=mode, existing_info=existing_info
        ),
    )
    monkeypatch.setattr(
        "cinebridge.engine.TMDBClient",
        lambda key, proxy_url="", subject_id="": TMDBClient("tmdb-secret", http=http, subject_id=subject_id),
    )
    monkeypatch.setattr(Store, "get_quark_cookie", lambda self, max_age=300: "manual-cookie")
    engine = Engine(store, default_gateway="")

    # 第 1 轮：未入库 → 新增，仅保存 TMDB 已更新的第 1 集
    http.share_files = [_share_file(1)]
    created = engine.run_alist_pipeline("漫长的季节", 2023, subject_id="douban-1")
    assert created["operation"] == "create"
    assert created["saved_episodes"] == 1
    assert created["total_episodes"] == 2
    assert created["latest_episode"] == 1
    assert created["is_finished"] is False
    assert created["meta_source"] == "tmdb"

    # 第 2 轮：TMDB 已更新至第 2 集 → 补齐，只保存第 2 集
    http.tmdb_latest = 2
    http.share_files = [_share_file(1), _share_file(2)]
    llm_calls = [c for c in http.calls if urlsplit(c[1]).path.endswith("v1/chat/completions")]
    assert len(llm_calls) == 1
    supplemented = engine.run_alist_pipeline("漫长的季节", 2023, subject_id="douban-1")
    assert supplemented["operation"] == "supplement"
    assert supplemented["status"] == "saved"
    assert supplemented["saved_episodes"] == 2
    assert supplemented["saved_count"] == 1
    new_llm_calls = [c for c in http.calls if urlsplit(c[1]).path.endswith("v1/chat/completions")]
    assert len(new_llm_calls) == 2
    assert '"mode": "supplement"' in new_llm_calls[1][4]["messages"][1]["content"]
    assert '"missing_episodes": [2]' in new_llm_calls[1][4]["messages"][1]["content"]

    # 第 3 轮：已保存全部集数 → 直接跳过 TA 搜，不消耗搜索额度
    before = http.ta_search_calls
    up_to_date = engine.run_library_supplement(created["library_id"])
    assert up_to_date["status"] == "up_to_date"
    assert http.ta_search_calls == before
    assert len(store.cue_library()) == 1


def test_library_and_proxy_api(tmp_path, monkeypatch):
    from cinebridge.app import create_app

    application = create_app(tmp_path, worker=False, use_default_source=False)
    client = TestClient(application)
    client.headers["Authorization"] = "Bearer " + application.state.store.token
    store = application.state.store

    proxy_save = client.post("/api/alist/proxy/config", json={"proxy_url": "http://user:secret@127.0.0.1:7890"})
    assert proxy_save.status_code == 200
    assert "user:secret" not in proxy_save.text
    assert proxy_save.json()["proxy_url"] == ""
    assert proxy_save.json()["proxy_host"] == "127.0.0.1:7890"
    assert store.get_proxy_url() == "http://user:secret@127.0.0.1:7890"
    diag = client.get("/api/diagnostics").json()
    assert diag["proxy_configured"] is True
    assert diag["tmdb_configured"] is False
    assert diag["cue_library_count"] == 0

    import cinebridge.connectors as connectors

    monkeypatch.setattr(connectors, "proxied_client", lambda url: FakeHttp())
    test_res = client.post("/api/alist/proxy/test")
    assert test_res.status_code == 200
    assert test_res.json() == {"configured": True, "ta_search": "可达", "tmdb": "可达"}
    assert "127.0.0.1:7890" not in test_res.text

    saved = client.post(
        "/api/alist/pipeline/config",
        json={"tmdb_api_key": "tmdb-secret", "proxy_url": "http://127.0.0.1:7890", "ta_search_page": 1},
    )
    assert saved.status_code == 200
    assert "tmdb-secret" not in saved.text
    assert client.get("/api/diagnostics").json()["tmdb_configured"] is True

    row = store.upsert_cue_library(
        title="漫长的季节",
        year=2023,
        subject_id="douban-1",
        media_type="tv",
        folder="/Cue影音/电视剧/漫长的季节 (2023)/Season 01",
        tmdb_id=123,
        total_episodes=12,
        saved_episodes=6,
        latest_episode=9,
        is_finished=0,
        meta_source="tmdb",
    )
    listed = client.get("/api/cue/library").json()
    assert len(listed["items"]) == 1
    assert listed["items"][0]["cue_tag"] == row["cue_tag"]
    assert listed["items"][0]["saved_episodes"] == 6

    monkeypatch.setattr(
        "cinebridge.engine.TMDBClient",
        lambda key, proxy_url="", subject_id="": TMDBClient(
            "tmdb-secret", http=FakeHttp(tmdb_total=12, tmdb_latest=10, air_season=1), subject_id=subject_id
        ),
    )
    refreshed = client.post(f"/api/cue/library/{row['id']}/refresh")
    assert refreshed.status_code == 200
    assert refreshed.json()["ok"] is True
    assert refreshed.json()["item"]["latest_episode"] == 10

    deleted = client.delete(f"/api/cue/library/{row['id']}")
    assert deleted.status_code == 200
    assert client.get("/api/cue/library").json()["items"] == []

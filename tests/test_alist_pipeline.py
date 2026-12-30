"""AList 自动转存链路（TA 搜、模型判定、夸克转存与配置）测试。"""

import json as json_mod
from urllib.parse import urlsplit

import pytest
from fastapi.testclient import TestClient

from cinebridge.core import Store
from cinebridge.llm_judge import LLMJudge, fallback_decision, flatten_files
from cinebridge.quark import QuarkClient, extract_share_url, normalize_quark_path, safe_file_name
from cinebridge.ta_search import TASearchClient, TASearchQuotaError


class FakeResponse:
    """模拟 httpx 响应。"""

    def __init__(self, payload=None, status_code=200):
        self.status_code = status_code
        self._payload = payload

    def json(self):
        if self._payload is None:
            raise ValueError("no json")
        return self._payload

    def raise_for_status(self):
        if self.status_code >= 400:
            raise RuntimeError(f"http {self.status_code}")


class FakeHttp:
    """按路径返回预置 TA 搜与夸克响应的测试客户端。"""

    def __init__(self):
        self.calls = []
        self.quota_hit = False
        self.cookie_seq = ["cookie-1", "cookie-2"]
        self.saved_files = []

    def request(self, method, url, *, headers=None, params=None, json=None, timeout=0):
        self.calls.append((method, url, dict(headers or {}), params, json))
        path = urlsplit(url).path.lstrip("/")
        if self.quota_hit:
            return FakeResponse({"code": "QUOTA_EXHAUSTED", "message": "额度用尽"}, 429)
        if path == "v1/chat/completions":
            return FakeResponse(
                {
                    "choices": [
                        {
                            "message": {
                                "content": json_mod.dumps(
                                    {
                                        "media_type": "movie",
                                        "title": "沙丘",
                                        "year": 2021,
                                        "pick_index": 0,
                                        "folder": "/Cue影音/电影/沙丘 (2021) [4K HDR]",
                                        "quality": "4K HDR",
                                        "rename_map": {"沙丘.2021.2160p.mkv": "沙丘 (2021) [4K HDR].mkv"},
                                        "reason": "画质最高",
                                    },
                                    ensure_ascii=False,
                                )
                            }
                        }
                    ]
                }
            )
        if path == "api/open/v1/search":
            return FakeResponse(
                {
                    "requestId": "osr_test_1",
                    "items": [
                        {
                            "id": "r1_demo",
                            "botBiz": "quark",
                            "title": "沙丘 (2021) 4K",
                            "updatedAt": "2026-12-01T00:00:00.000Z",
                            "links": [{"platform": "quark", "url": "https://pan.quark.cn/s/abc123?pwd=xy12"}],
                        }
                    ],
                    "page": 1,
                    "nextPage": None,
                    "usage": {"billedPages": 1, "remainingPages": 29},
                }
            )
        if path == "api/open/v1/resources/r1_demo/files":
            return FakeResponse({"lists": [{"name": "沙丘.2021.2160p.mkv", "size": 40 * 1024**3, "file": True}]})
        if path == "1/clouddrive/share/sharepage/token":
            return FakeResponse({"status": 200, "code": 0, "data": {"stoken": "stok-1"}})
        if path == "1/clouddrive/share/sharepage/detail":
            return FakeResponse(
                {
                    "status": 200,
                    "code": 0,
                    "data": {
                        "list": [
                            {
                                "fid": "f1",
                                "file_name": "沙丘.2021.2160p.mkv",
                                "size": 40 * 1024**3,
                                "dir": False,
                                "share_fid_token": "ft1",
                            }
                        ]
                    },
                    "metadata": {"_total": 1},
                }
            )
        if path == "1/clouddrive/file/sort":
            if params and params.get("pdir_fid") == "dir-1" and self.saved_files:
                return FakeResponse(
                    {
                        "status": 200,
                        "code": 0,
                        "data": {"list": self.saved_files},
                        "metadata": {"_total": len(self.saved_files)},
                    }
                )
            return FakeResponse(
                {"status": 200, "code": 0, "data": {"list": []}, "metadata": {"_total": 0}}
            )
        if path == "1/clouddrive/file":
            return FakeResponse({"status": 200, "code": 0, "data": {"fid": "dir-1"}})
        if path == "1/clouddrive/share/sharepage/save":
            if json and json.get("fid_list"):
                self.saved_files.append(
                    {"fid": "f1", "file_name": "沙丘.2021.2160p.mkv", "size": 40 * 1024**3, "file": True}
                )
            return FakeResponse({"status": 200, "code": 0, "data": {"task_id": "task-1"}})
        if path == "1/clouddrive/task":
            return FakeResponse(
                {"status": 200, "code": 0, "data": {"status": 2, "save_as": {"save_as_top_fids": ["f1"]}}}
            )
        if path == "1/clouddrive/file/rename":
            return FakeResponse({"status": 200, "code": 0, "data": {}})
        return FakeResponse({"status": 404, "code": 404, "message": "not found"}, 404)

    def post(self, url, **kwargs):
        return self.request("POST", url, **kwargs)

    def get(self, url, **kwargs):
        return self.request("GET", url, **kwargs)

    def close(self):
        pass


def test_ta_search_client_auth_page_and_quota():
    http = FakeHttp()
    client = TASearchClient("Bearer ta-secret", http=http, subject_id="s1")
    res = client.search("沙丘", platform="quark", page=1, page_size=20)
    assert res["requestId"] == "osr_test_1"
    assert len(res["items"]) == 1
    method, url, headers, _, body = http.calls[0]
    assert method == "POST" and url.endswith("/api/open/v1/search")
    assert headers["Authorization"] == "Bearer ta-secret"
    assert body["platform"] == "quark" and body["page"] == 1
    assert client.resource_files("r1_demo")["lists"][0]["name"] == "沙丘.2021.2160p.mkv"
    http.quota_hit = True
    with pytest.raises(TASearchQuotaError):
        client.search("沙丘")


def test_quark_client_live_cookie_and_save_flow():
    http = FakeHttp()
    calls = {"n": 0}

    def provider():
        calls["n"] += 1
        return http.cookie_seq[min(calls["n"] - 1, len(http.cookie_seq) - 1)]

    client = QuarkClient(provider, http=http, subject_id="s1")
    pwd_id, passcode = extract_share_url("https://pan.quark.cn/s/abc123?pwd=xy12")
    assert (pwd_id, passcode) == ("abc123", "xy12")
    stoken = client.get_stoken(pwd_id, passcode)
    detail = client.share_detail(pwd_id, stoken)
    assert detail[0]["fid"] == "f1" and detail[0]["fid_token"] == "ft1"
    folder_fid = client.ensure_folder("/电影/沙丘 (2021) [4K]")
    assert folder_fid == "dir-1"
    task_id = client.save_share(pwd_id, stoken, ["f1"], ["ft1"], folder_fid)
    assert client.wait_task(task_id) == ["f1"]
    cookies = [c[2]["Cookie"] for c in http.calls]
    assert "cookie-1" in cookies and "cookie-2" in cookies
    with pytest.raises(ValueError):
        normalize_quark_path("/电影/../../etc", "/电影")
    assert safe_file_name("沙丘 (2021) [4K].mkv") == "沙丘 (2021) [4K].mkv"
    assert safe_file_name("../../evil.mkv") == "evil.mkv"
    with pytest.raises(ValueError):
        safe_file_name("a:b.mkv")


def test_llm_judge_validation_and_fallback():
    candidates = [
        {
            "index": 0,
            "title": "沙丘 4K",
            "files": [{"name": "Dune.2021.2160p.mkv", "size": 40 * 1024**3}],
        }
    ]
    fallback = fallback_decision("沙丘", 2021, candidates, "/Cue影音")
    assert fallback["folder"].startswith("/Cue影音/电影/沙丘 (2021)")
    assert "Dune.2021.2160p.mkv" in fallback["rename_map"]
    assert flatten_files({"lists": [{"name": "a.mkv", "file": True}]})[0]["name"] == "a.mkv"

    http = FakeHttp()
    http.request = lambda method, url, **kw: FakeResponse(
        {
            "choices": [
                {
                    "message": {
                        "content": json_mod.dumps(
                            {
                                "media_type": "movie",
                                "title": "沙丘",
                                "year": 2021,
                                "pick_index": 0,
                                "folder": "/Cue影音/电影/沙丘 (2021) [4K HDR]",
                                "quality": "4K HDR",
                                "rename_map": {"Dune.2021.2160p.mkv": "沙丘 (2021) [4K HDR].mkv"},
                                "reason": "4K HDR 画质最佳",
                            },
                            ensure_ascii=False,
                        )
                    }
                }
            ]
        }
    )
    judge = LLMJudge("https://llm.local/v1", "llm-secret", "demo-model", http=http, subject_id="s1")
    decision = judge.judge("沙丘", 2021, candidates)
    assert decision["folder"] == "/Cue影音/电影/沙丘 (2021) [4K HDR]"
    assert decision["rename_map"]["Dune.2021.2160p.mkv"] == "沙丘 (2021) [4K HDR].mkv"
    assert judge.api_key == "llm-secret"


def test_store_pipeline_config_encryption_and_live_quark_cookie(tmp_path, monkeypatch):
    store = Store(tmp_path)
    saved = store.save_alist_pipeline_config(
        ta_search_api_key="ta-secret",
        ta_search_page=2,
        llm_base_url="https://llm.local/v1",
        llm_api_key="llm-secret",
        llm_model="demo-model",
        quark_cookie="manual-cookie",
        quark_root="/Cue影音",
    )
    assert saved["configured"] is True
    assert "ta-secret" not in json_mod.dumps(saved)
    assert "llm-secret" not in json_mod.dumps(saved)
    assert "manual-cookie" not in json_mod.dumps(saved)
    assert "ta-secret" not in (tmp_path / "cinebridge.db").read_bytes().decode("utf-8", "ignore")
    private = store.get_alist_pipeline_config(private=True)
    assert private["ta_search_api_key"] == "ta-secret"
    assert private["ta_search_page"] == 2

    store.save_alist_fs_config("http://alist.local:5244", "alist-token", "/")

    class FakeClient:
        def __init__(self, **kw):
            pass

        def __enter__(self):
            return self

        def __exit__(self, *args):
            return False

        def get(self, url, headers=None):
            assert url.endswith("/api/admin/storage/list")
            assert headers["Authorization"] == "alist-token"
            return FakeResponse(
                {
                    "code": 200,
                    "data": {
                        "content": [
                            {"driver": "Local", "addition": "{}"},
                            {"driver": "Quark", "addition": json_mod.dumps({"cookie": "live-alist-cookie"})},
                        ],
                        "total": 2,
                    },
                }
            )

    monkeypatch.setattr("httpx.Client", FakeClient)
    assert store.get_quark_cookie() == "live-alist-cookie"


def test_alist_pipeline_api_redaction_and_mode(tmp_path, monkeypatch):
    from cinebridge.app import create_app

    monkeypatch.setattr("cinebridge.app.AlistFs.test", lambda self: {"ok": True}, raising=False)
    application = create_app(tmp_path, worker=False, use_default_source=False)
    client = TestClient(application)
    client.headers["Authorization"] = "Bearer " + application.state.store.token

    saved = client.post(
        "/api/alist/pipeline/config",
        json={
            "ta_search_api_key": "ta-secret",
            "ta_search_page": 1,
            "llm_base_url": "https://llm.local/v1",
            "llm_api_key": "llm-secret",
            "llm_model": "demo-model",
            "quark_cookie": "quark-secret",
            "quark_root": "/",
        },
    )
    assert saved.status_code == 200
    assert "ta-secret" not in saved.text
    assert "llm-secret" not in saved.text
    assert "quark-secret" not in saved.text
    assert "ta-secret" not in client.get("/api/diagnostics").text
    assert client.get("/api/diagnostics").json()["alist_pipeline_configured"] is True

    switched = client.post("/api/cue/mode", json={"mode": "alist", "setup_done": True})
    assert switched.status_code == 200
    assert application.state.store.get_setting("mode") == "alist"


def test_engine_alist_pipeline_end_to_end(tmp_path, monkeypatch):
    from cinebridge.engine import Engine

    store = Store(tmp_path)
    store.save_alist_fs_config("http://alist.local", "alist-token", "/")
    store.save_alist_pipeline_config(
        ta_search_api_key="ta-secret",
        ta_search_page=1,
        llm_base_url="https://llm.local/v1",
        llm_api_key="llm-secret",
        llm_model="demo-model",
        quark_cookie="manual-cookie",
        quark_root="/Cue影音",
    )
    http = FakeHttp()
    monkeypatch.setattr(
        "cinebridge.engine.TASearchClient",
        lambda key, subject_id="", proxy_url="": TASearchClient(
            key, http=http, subject_id=subject_id, proxy_url=proxy_url
        ),
    )
    monkeypatch.setattr(
        "cinebridge.engine.QuarkClient",
        lambda provider, subject_id="": QuarkClient(provider, http=http, subject_id=subject_id),
    )
    monkeypatch.setattr(
        "cinebridge.engine.LLMJudge",
        lambda url, key, model, subject_id="", root="/", mode="create", existing_info=None: LLMJudge(
            url,
            key,
            model,
            http=http,
            subject_id=subject_id,
            root=root,
            mode=mode,
            existing_info=existing_info,
        ),
    )
    monkeypatch.setattr(Store, "get_quark_cookie", lambda self, max_age=300: "manual-cookie")
    engine = Engine(store, default_gateway="")
    result = engine.run_alist_pipeline("沙丘", 2021, subject_id="s1", watchlist_id="w1")
    assert result["status"] == "saved"
    assert result["saved_count"] == 1
    assert result["folder"] == "/Cue影音/电影/沙丘 (2021) [4K HDR]"
    assert result["renamed_files"] == ["沙丘 (2021) [4K HDR].mkv"]
    store.set_setting("mode", "alist")
    assert engine.search("沙丘")["items"] == []


def test_alist_fs_and_pipeline_masked_credentials(tmp_path):
    store = Store(tmp_path)
    fs = store.save_alist_fs_config("http://alist.local:5244", "alist-token", "/")
    assert fs["token_masked"] == "*******"
    assert "alist-token" not in json_mod.dumps(fs)
    assert store.get_alist_fs_config()["token_masked"] == "*******"

    saved = store.save_alist_pipeline_config(
        ta_search_api_key="ta-secret",
        ta_search_page=3,
        llm_base_url="https://llm.local/v1",
        llm_api_key="llm-secret",
        llm_model="demo-model",
        quark_cookie="quark-secret",
        quark_root="/Cue影音",
        tmdb_api_key="tmdb-secret",
    )
    for key in ("ta_search_api_key_masked", "llm_api_key_masked", "quark_cookie_masked", "tmdb_api_key_masked"):
        assert saved[key] == "*******"
    assert "ta-secret" not in json_mod.dumps(saved)
    assert "llm-secret" not in json_mod.dumps(saved)
    assert "quark-secret" not in json_mod.dumps(saved)
    assert "tmdb-secret" not in json_mod.dumps(saved)


def test_pipeline_partial_save_keeps_existing_values(tmp_path):
    store = Store(tmp_path)
    store.save_alist_fs_config("http://alist.local:5244", "alist-token", "/")
    store.save_alist_pipeline_config(
        ta_search_api_key="ta-secret",
        ta_search_page=3,
        llm_base_url="https://llm.local/v1",
        llm_api_key="llm-secret",
        llm_model="demo-model",
        quark_cookie="quark-secret",
        quark_root="/Cue影音",
        tmdb_api_key="tmdb-secret",
    )
    saved = store.save_alist_pipeline_config(tmdb_api_key="tmdb-new")
    private = store.get_alist_pipeline_config(private=True)
    assert private["ta_search_api_key"] == "ta-secret"
    assert private["ta_search_page"] == 3
    assert private["llm_base_url"] == "https://llm.local/v1"
    assert private["llm_api_key"] == "llm-secret"
    assert private["llm_model"] == "demo-model"
    assert private["quark_cookie"] == "quark-secret"
    assert private["quark_root"] == "/Cue影音"
    assert private["tmdb_api_key"] == "tmdb-new"
    assert saved["ta_search_api_key_masked"] == "*******"


def test_quark_cookie_legacy_list_shape_and_no_empty_cache(tmp_path, monkeypatch):
    store = Store(tmp_path)
    store.save_alist_fs_config("http://alist.local:5244", "alist-token", "/")
    payloads = [
        {"code": 200, "data": {"content": []}},
        {"code": 200, "data": [{"driver": "Quark", "addition": {"cookie": "legacy-cookie"}}]},
    ]
    calls = []

    class FakeClient:
        def __init__(self, **kw):
            pass

        def __enter__(self):
            return self

        def __exit__(self, *args):
            return False

        def get(self, url, headers=None):
            return FakeResponse(payloads[min(len(calls), len(payloads) - 1)])

    monkeypatch.setattr("httpx.Client", FakeClient)
    assert store.get_quark_cookie() == ""
    calls.append(1)
    assert store.get_quark_cookie() == "legacy-cookie"

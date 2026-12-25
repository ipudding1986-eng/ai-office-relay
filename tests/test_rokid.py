"""Rokid AI 글래스 하이브리드 엔드포인트(/rokid/board, /rokid/ask) 단위 테스트.

실행: pytest -q tests/test_rokid.py
"""

import base64
import io
import json
import os
import re
import sys
import tempfile
import urllib.error

os.environ.setdefault("RELAY_SHARED_KEY", "test-shared-key")
os.environ.setdefault("GOOGLE_CLIENT_ID", "test-client-id")
os.environ.setdefault("ALLOWED_EMAILS", "boss@example.com")
os.environ.setdefault("RATE_LIMIT_PER_MIN", "10000")
os.environ.setdefault("STATE_PATH", os.path.join(tempfile.mkdtemp(), "state.json"))
os.environ.pop("DATABASE_URL", None)

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))

import main  # noqa: E402
import pytest  # noqa: E402
from fastapi.testclient import TestClient  # noqa: E402

client = TestClient(main.app)
API_KEY_HEADERS = {"X-API-Key": os.environ["RELAY_SHARED_KEY"]}

# 44바이트 WAV 헤더(16kHz mono s16le, 데이터 0바이트). STT 경로 확인용.
MINIMAL_WAV = (
    b"RIFF" + b"\x24\x00\x00\x00" + b"WAVEfmt " + b"\x10\x00\x00\x00"
    + b"\x01\x00\x01\x00" + b"\x80\x3e\x00\x00" + b"\x00\x7d\x00\x00"
    + b"\x02\x00\x10\x00" + b"data" + b"\x00\x00\x00\x00"
)


def sample_news_feed():
    return {
        "date": "2026-12-26",
        "weekday": "토",
        "items": [
            {"title": f"기사 {i} 제목", "summary": f"기사 {i} 요약", "comment": f"기사 {i} 논평"}
            for i in range(1, 6)
        ],
    }


class _FakeResp:
    def __init__(self, body: bytes):
        self._body = body

    def read(self, n: int = -1) -> bytes:
        return self._body

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False


@pytest.fixture(autouse=True)
def reset_rokid_state(monkeypatch):
    main.store.state = main._empty_state()
    main._even_widget_cache["feed"] = None
    main._even_widget_cache["fetched_at"] = 0.0
    main._even_widget_lock = main.threading.Lock()
    main._even_outing_cache["feed"] = None
    main._even_outing_cache["fetched_at"] = 0.0
    main._even_outing_cache["source"] = ""
    main._even_outing_lock = main.threading.Lock()
    monkeypatch.delenv("ROKID_APP_KEY", raising=False)
    monkeypatch.delenv("ROKID_GROQ_MODEL", raising=False)
    monkeypatch.delenv("GROQ_API_KEY", raising=False)
    monkeypatch.delenv("GROQ_WHISPER_API_KEY", raising=False)
    yield
    main.store.state = main._empty_state()
    main._even_widget_cache["feed"] = None
    main._even_widget_cache["fetched_at"] = 0.0
    main._even_outing_cache["feed"] = None
    main._even_outing_cache["fetched_at"] = 0.0
    main._even_outing_cache["source"] = ""


@pytest.fixture()
def news_feed(monkeypatch):
    monkeypatch.setattr(main, "_ew_fetch_feed", sample_news_feed)


@pytest.fixture()
def outing_fallback(monkeypatch):
    """GitHub Pages 404 → 내장 2026-12-26 기본 5곳 폴백."""
    def fail():
        raise urllib.error.HTTPError(main.EVEN_OUTING_PLACES_URL, 404, "Not Found", {}, None)

    monkeypatch.setattr(main, "_eo_fetch_places", fail)


# ---------------------------------------------------------------- GET /rokid/board


def test_board_returns_lightweight_board(news_feed, outing_fallback):
    resp = client.get("/rokid/board", headers={"Origin": "https://example.com"})
    assert resp.status_code == 200
    assert resp.headers.get("cache-control") == "no-store"
    assert resp.headers.get("access-control-allow-origin") == "*"
    body = resp.json()
    assert set(body) == {"time", "date", "news", "outings", "status"}
    assert body["status"] == "ready"
    assert re.fullmatch(r"\d{2}:\d{2}", body["time"])
    now = main._ew_kst_now()
    expected_date = f"{now.month}월 {now.day}일 ({main._EW_WEEKDAYS[now.weekday()]})"
    assert body["date"] == expected_date
    # 뉴스: 상위 3개 헤드라인 문자열
    assert body["news"] == ["기사 1 제목", "기사 2 제목", "기사 3 제목"]
    assert all(isinstance(x, str) for x in body["news"])
    # 갈 만한 곳: 상위 2개 제목 + 한 줄 요약 문자열
    assert len(body["outings"]) == 2
    assert all(isinstance(x, str) for x in body["outings"])
    assert body["outings"][0].startswith("가족뮤지컬 산타와 루돌프 · ")
    assert "화곡동 인근 목동 실내 공연" in body["outings"][0]
    assert body["outings"][1].startswith("로봇과 동화의 만남 · ")


def test_board_reuses_even_news_cache(news_feed, outing_fallback):
    calls = {"n": 0}
    original = main._ew_fetch_feed

    def counting():
        calls["n"] += 1
        return original()

    main._ew_fetch_feed = counting
    try:
        assert client.get("/rokid/board").status_code == 200
        assert client.get("/rokid/board").status_code == 200
    finally:
        main._ew_fetch_feed = original
    assert calls["n"] == 1  # 5분 캐시 공유


def test_board_still_ready_when_news_unavailable(monkeypatch, outing_fallback):
    def fail():
        raise OSError("network down")

    monkeypatch.setattr(main, "_ew_fetch_feed", fail)
    resp = client.get("/rokid/board")
    assert resp.status_code == 200
    body = resp.json()
    assert body["news"] == []
    assert body["status"] == "ready"
    assert re.fullmatch(r"\d{2}:\d{2}", body["time"])
    assert len(body["outings"]) == 2


def test_board_and_ask_cors_preflight():
    for path, method, extra_headers in (
        ("/rokid/board", "GET", ""),
        ("/rokid/ask", "POST", "content-type, x-rokid-key"),
    ):
        headers = {
            "Origin": "https://hub.evenrealities.com",
            "Access-Control-Request-Method": method,
        }
        if extra_headers:
            headers["Access-Control-Request-Headers"] = extra_headers
        resp = client.options(path, headers=headers)
        assert resp.status_code in (200, 204)
        assert resp.headers.get("access-control-allow-origin") == "*"
        assert method in resp.headers.get("access-control-allow-methods", "")
        if path == "/rokid/ask":
            assert "x-rokid-key" in resp.headers.get("access-control-allow-headers", "").lower()


# ---------------------------------------------------------------- POST /rokid/ask : 즉답


def test_ask_text_instant_mode(monkeypatch):
    called = {}

    def fake_chat(question, api_key):
        called["question"] = question
        called["key"] = api_key
        return "나트륨이 많은 김치나 젓갈, 가공식품을 피하세요. 싱겁게 드시는 게 좋아요.", "openai/gpt-oss-20b"

    monkeypatch.setenv("GROQ_API_KEY", "test-groq-key")
    monkeypatch.setattr(main, "_rk_groq_chat", fake_chat)
    resp = client.post("/rokid/ask", json={"text": "고혈압에 나쁜 음식이 뭐야?"})
    assert resp.status_code == 200
    assert resp.headers.get("cache-control") == "no-store"
    body = resp.json()
    assert body["ok"] is True
    assert body["mode"] == "instant"
    assert body["transcript"] == "고혈압에 나쁜 음식이 뭐야?"
    assert body["answer"].startswith("나트륨이 많은")
    assert body["provider"] == "groq"
    assert body["model"] == "openai/gpt-oss-20b"
    assert isinstance(body["latency_ms"], int) and body["latency_ms"] >= 0
    assert called == {"question": "고혈압에 나쁜 음식이 뭐야?", "key": "test-groq-key"}


def test_groq_chat_system_prompt_and_model_fallback(monkeypatch):
    seen = []

    def fake_urlopen(req, timeout=None):
        payload = json.loads(req.data.decode("utf-8"))
        seen.append(payload)
        assert req.full_url == main.ROKID_CHAT_URL
        assert req.get_header("Authorization") == "Bearer test-key"
        if payload["model"] == "openai/gpt-oss-20b":
            raise urllib.error.HTTPError(req.full_url, 404, "Not Found", {}, io.BytesIO(b"{}"))
        return _FakeResp(json.dumps({
            "choices": [{"message": {"content": "오늘은 비빔밥 어때요? 가볍고 든든해요."}}]
        }).encode("utf-8"))

    monkeypatch.setattr(main.urllib.request, "urlopen", fake_urlopen)
    answer, model = main._rk_groq_chat("점심 뭐 먹지", "test-key")
    assert answer == "오늘은 비빔밥 어때요? 가볍고 든든해요."
    assert model == "qwen/qwen3.8-27b"
    assert [p["model"] for p in seen] == ["openai/gpt-oss-20b", "qwen/qwen3.8-27b"]
    first = seen[0]
    assert "스마트 안경용 비서" in first["messages"][0]["content"]
    assert "2문장" in first["messages"][0]["content"]
    assert first["messages"][1] == {"role": "user", "content": "점심 뭐 먹지"}
    assert first["reasoning_effort"] == "low"
    assert "reasoning_effort" not in seen[1]


def test_groq_chat_auth_error_is_reported(monkeypatch):
    def fake_urlopen(req, timeout=None):
        raise urllib.error.HTTPError(req.full_url, 401, "Unauthorized", {}, io.BytesIO(b"{}"))

    monkeypatch.setattr(main.urllib.request, "urlopen", fake_urlopen)
    with pytest.raises(main._RkChatError) as exc:
        main._rk_groq_chat("안녕", "bad-key")
    assert exc.value.code == "llm_auth_failed"


def test_ask_instant_llm_failure_returns_friendly_answer(monkeypatch):
    monkeypatch.setenv("GROQ_API_KEY", "test-groq-key")

    def boom(question, api_key):
        raise main._RkChatError("llm_unavailable", "AI 답변 서버에 연결하지 못했어요. 잠시 후 다시 물어봐 주세요.", 502)

    monkeypatch.setattr(main, "_rk_groq_chat", boom)
    resp = client.post("/rokid/ask", json={"text": "점심 뭐 먹지"})
    assert resp.status_code == 502
    body = resp.json()
    assert body["ok"] is False
    assert body["mode"] == "instant"
    assert body["provider"] == "groq"
    assert body["error"] == "llm_unavailable"
    assert "다시 물어봐" in body["answer"]
    assert body["detail"] == body["answer"]


def test_ask_instant_without_groq_key_is_safe(monkeypatch):
    resp = client.post("/rokid/ask", json={"text": "점심 뭐 먹지"})
    assert resp.status_code == 503
    body = resp.json()
    assert body["ok"] is False and body["error"] == "llm_not_configured"
    assert body["answer"]


# ---------------------------------------------------------------- POST /rokid/ask : 뉴스 · 갈 만한 곳


def test_ask_news_mode_uses_even_news_cache(monkeypatch, news_feed):
    def no_llm(*a, **k):
        raise AssertionError("뉴스 질문은 LLM을 호출하지 않는다")

    monkeypatch.setenv("GROQ_API_KEY", "test-groq-key")
    monkeypatch.setattr(main, "_rk_groq_chat", no_llm)
    resp = client.post("/rokid/ask", json={"text": "오늘 뉴스 브리핑해줘"})
    assert resp.status_code == 200
    body = resp.json()
    assert body["ok"] is True
    assert body["mode"] == "news"
    assert body["provider"] == "cache"
    assert body["transcript"] == "오늘 뉴스 브리핑해줘"
    assert "오늘 주요 뉴스예요" in body["answer"]
    for i in (1, 2, 3):
        assert f"기사 {i} 제목" in body["answer"]
    assert "기사 4 제목" not in body["answer"]
    assert [it["title"] for it in body["items"]] == ["기사 1 제목", "기사 2 제목", "기사 3 제목"]
    assert body["items"][0]["summary"] == "기사 1 요약"


def test_ask_news_without_feed_is_friendly(monkeypatch):
    def fail():
        raise OSError("network down")

    monkeypatch.setattr(main, "_ew_fetch_feed", fail)
    resp = client.post("/rokid/ask", json={"text": "뉴스 소식 알려줘"})
    assert resp.status_code == 200
    body = resp.json()
    assert body["mode"] == "news"
    assert body["ok"] is True
    assert "불러오지 못했어요" in body["answer"]


def test_ask_outing_mode_matches_conditions(monkeypatch, outing_fallback):
    def no_llm(*a, **k):
        raise AssertionError("갈 만한 곳 질문은 LLM을 호출하지 않는다")

    monkeypatch.setenv("GROQ_API_KEY", "test-groq-key")
    monkeypatch.setattr(main, "_rk_groq_chat", no_llm)

    resp = client.post("/rokid/ask", json={"text": "오늘 갈 만한 곳 알려줘"})
    assert resp.status_code == 200
    body = resp.json()
    assert body["ok"] is True
    assert body["mode"] == "outing"
    assert body["provider"] == "cache"
    assert "가족뮤지컬 산타와 루돌프" in body["answer"]
    assert "로봇과 동화" in body["answer"]
    assert len(body["items"]) == 2

    resp2 = client.post("/rokid/ask", json={"text": "무료 실내 갈만한 곳 있어?"})
    body2 = resp2.json()
    assert body2["mode"] == "outing"
    assert "실내·무료" in body2["answer"]
    assert "로봇과 동화" in body2["answer"]
    assert "산타와 루돌프" not in body2["answer"]  # 유료 공연은 제외
    assert all(it["link"].startswith("https://") for it in body2["items"])


def test_ask_outing_without_match_falls_back_to_top_places(monkeypatch, outing_fallback):
    # '무료 공연' 조건에 맞는 곳이 없을 때도 상위 2곳을 안내한다
    resp = client.post("/rokid/ask", json={"text": "무료 공연 어디 갈까?"})
    body = resp.json()
    assert body["mode"] == "outing"
    assert "무료·공연 조건에 맞는 곳은 없어요" in body["answer"]
    assert "가족뮤지컬 산타와 루돌프" in body["answer"]


# ---------------------------------------------------------------- POST /rokid/ask : 피클 업무 위임


def test_ask_delegated_records_to_ai_office_for_pickle():
    text = "피클한테 내일 아침 9시 치과 예약 잡아달라고 메모해줘"
    resp = client.post("/rokid/ask", json={"text": text})
    assert resp.status_code == 200
    body = resp.json()
    assert body["ok"] is True
    assert body["mode"] == "delegated"
    assert body["provider"] == "ai-office"
    assert body["answer"] == main.ROKID_DELEGATED_REPLY
    assert body["transcript"] == text
    assert body["meeting_id"]
    assert isinstance(body["latency_ms"], int) and body["latency_ms"] >= 0

    # AI 비서실의 기존 pending API 로 pickle 앞 호출이 생성됐는지 확인
    pending = client.get("/api/chat/pending", params={"source": "pickle"}, headers=API_KEY_HEADERS)
    assert pending.status_code == 200
    items = pending.json()["items"]
    assert len(items) == 1
    item = items[0]
    assert item["status"] == "pending" and item["source"] == "pickle"
    assert item["meeting_id"] == body["meeting_id"]
    assert item["topic"] == f"[로키드 안경] {text}"
    assert text in item["message"]

    # 다른 비서에게는 전달되지 않는다
    others = client.get("/api/chat/pending", params={"source": "muse"}, headers=API_KEY_HEADERS)
    assert others.json()["items"] == []

    # 대표님(web) 메시지가 저장되고, 파일 저장(DB 저장 로직)까지 반영됐다
    web_items = [i for i in main.store.state["items"] if i["source"] == "web"]
    assert len(web_items) == 1 and web_items[0]["message"] == f"[로키드 안경] {text}"
    saved = json.loads(main.store.path.read_text(encoding="utf-8"))
    assert any(i["source"] == "pickle" and i["status"] == "pending" for i in saved["items"])


@pytest.mark.parametrize("text", [
    "비서실에 올려줘: 내일 회의 자료 챙겨",
    "메모해줘. 와이프 생일 선물 사기",
    "기억해줘, 내 차 번호는 곧 바뀐대",
    "내일 모임 예약 좀 해줘",
    "주말 일정 잡아줘",
    "가족한테 메일 보내줘",
])
def test_delegation_signals_route_to_delegated(text):
    resp = client.post("/rokid/ask", json={"text": text})
    body = resp.json()
    assert resp.status_code == 200
    assert body["mode"] == "delegated"
    assert body["provider"] == "ai-office"


def test_delegated_internal_db_error_returns_safe_message(monkeypatch):
    def failing_save():
        raise RuntimeError("database down")

    monkeypatch.setattr(main.store, "save", failing_save)
    resp = client.post("/rokid/ask", json={"text": "피클한테 메모 남겨줘"})
    assert resp.status_code == 200  # 500 대신 안내
    body = resp.json()
    assert body["ok"] is False
    assert body["mode"] == "delegated"
    assert body["provider"] == "ai-office"
    assert body["error"] == "delegation_failed"
    assert "비서실" in body["answer"] and body["answer"]
    # 실패한 위임이 메모리에 유령 pending 으로 남지 않는다
    assert main.store.state["items"] == []
    assert main.store.state["meetings"] == {}
    pending = client.get("/api/chat/pending", params={"source": "pickle"}, headers=API_KEY_HEADERS)
    assert pending.json()["items"] == []


# ---------------------------------------------------------------- POST /rokid/ask : 오디오 · 인증 · 입력 오류


def test_ask_audio_json_transcribes_and_routes_to_news(monkeypatch, news_feed):
    monkeypatch.setenv("GROQ_API_KEY", "test-groq-key")
    captured = {}

    def fake_stt(audio_bytes, filename, content_type, fmt, api_key):
        captured.update(bytes=audio_bytes, filename=filename, content_type=content_type,
                        fmt=fmt, key=api_key)
        return "오늘 뉴스 알려줘"

    monkeypatch.setattr(main, "_eo_groq_transcribe", fake_stt)
    resp = client.post("/rokid/ask", json={
        "audio_b64": base64.b64encode(MINIMAL_WAV).decode("ascii"),
        "mime_type": "audio/wav",
    })
    assert resp.status_code == 200
    body = resp.json()
    assert body["ok"] is True
    assert body["mode"] == "news"
    assert body["transcript"] == "오늘 뉴스 알려줘"
    assert body["provider"] == "cache"
    assert captured["bytes"] == MINIMAL_WAV
    assert captured["fmt"] == "wav"
    assert captured["content_type"] == "audio/wav"
    assert captured["key"] == "test-groq-key"


def test_ask_audio_multipart_transcribes_then_instant(monkeypatch):
    monkeypatch.setenv("GROQ_API_KEY", "test-groq-key")
    captured = {}

    def fake_stt(audio_bytes, filename, content_type, fmt, api_key):
        captured.update(filename=filename, content_type=content_type, fmt=fmt)
        return "점심 뭐 먹지"

    monkeypatch.setattr(main, "_eo_groq_transcribe", fake_stt)
    monkeypatch.setattr(main, "_rk_groq_chat", lambda q, k: ("김치찌개 어때요? 든든해요.", "openai/gpt-oss-20b"))
    resp = client.post("/rokid/ask", files={"audio": ("voice.m4a", MINIMAL_WAV, "audio/mp4")})
    assert resp.status_code == 200
    body = resp.json()
    assert body["ok"] is True
    assert body["mode"] == "instant"
    assert body["transcript"] == "점심 뭐 먹지"
    assert body["answer"] == "김치찌개 어때요? 든든해요."
    assert body["provider"] == "groq"
    assert captured["fmt"] == "m4a"


def test_ask_audio_stt_failure_is_friendly(monkeypatch):
    monkeypatch.setenv("GROQ_API_KEY", "test-groq-key")

    def boom(*a, **k):
        raise main._EoSttError("stt_failed", "음성을 변환하지 못했습니다", 502)

    monkeypatch.setattr(main, "_eo_groq_transcribe", boom)
    resp = client.post("/rokid/ask", json={"audio_b64": base64.b64encode(MINIMAL_WAV).decode("ascii"),
                                           "mime_type": "audio/wav"})
    assert resp.status_code == 502
    body = resp.json()
    assert body["ok"] is False
    assert body["error"] == "stt_failed"
    assert body["answer"] == "잘 못 들었어요. 다시 말해 주세요."


def test_ask_audio_without_groq_key(monkeypatch):
    monkeypatch.delenv("GROQ_API_KEY", raising=False)
    monkeypatch.delenv("GROQ_WHISPER_API_KEY", raising=False)
    resp = client.post("/rokid/ask", json={"audio_b64": base64.b64encode(MINIMAL_WAV).decode("ascii"),
                                           "mime_type": "audio/wav"})
    assert resp.status_code == 503
    assert resp.json()["error"] == "stt_not_configured"


def test_ask_empty_or_invalid_input():
    empty = client.post("/rokid/ask", json={"text": "   "})
    assert empty.status_code == 422
    assert empty.json()["ok"] is False and empty.json()["answer"]

    bad_json = client.post("/rokid/ask", content=b"{not json", headers={"Content-Type": "application/json"})
    assert bad_json.status_code == 400
    assert bad_json.json()["ok"] is False

    bad_audio = client.post("/rokid/ask", json={"audio_b64": None, "text": ""})
    assert bad_audio.status_code == 422


def test_ask_auth_enforced_only_when_rokid_app_key_set(monkeypatch):
    monkeypatch.setenv("GROQ_API_KEY", "test-groq-key")
    monkeypatch.setattr(main, "_rk_groq_chat", lambda q, k: ("네, 준비됐어요.", "openai/gpt-oss-20b"))

    # ROKID_APP_KEY 미설정 → 통과 (초기 연동·테스트 편의)
    assert client.post("/rokid/ask", json={"text": "점심 뭐 먹지"}).status_code == 200

    monkeypatch.setenv("ROKID_APP_KEY", "rokid-secret")
    denied = client.post("/rokid/ask", json={"text": "점심 뭐 먹지"})
    assert denied.status_code == 401
    assert denied.json()["ok"] is False and denied.json()["error"] == "auth_failed"
    wrong = client.post("/rokid/ask", json={"text": "점심 뭐 먹지"}, headers={"X-Rokid-Key": "nope"})
    assert wrong.status_code == 401
    ok_header = client.post("/rokid/ask", json={"text": "점심 뭐 먹지"}, headers={"X-Rokid-Key": "rokid-secret"})
    assert ok_header.status_code == 200 and ok_header.json()["ok"] is True
    ok_bearer = client.post("/rokid/ask", json={"text": "점심 뭐 먹지"},
                            headers={"Authorization": "Bearer rokid-secret"})
    assert ok_bearer.status_code == 200 and ok_bearer.json()["mode"] == "instant"
    # 보드는 공개 유지
    monkeypatch.setattr(main, "_ew_fetch_feed", sample_news_feed)
    monkeypatch.setattr(main, "_eo_fetch_places", lambda: (_ for _ in ()).throw(OSError("down")))
    assert client.get("/rokid/board").status_code == 200


# ---------------------------------------------------------------- 기존 엔드포인트 회귀


def test_existing_endpoints_regression(monkeypatch):
    health = client.get("/healthz")
    assert health.status_code == 200 and health.json()["ok"] is True

    monkeypatch.setattr(main, "_ew_fetch_feed", sample_news_feed)
    widget = client.get("/even-widget")
    assert widget.status_code == 200
    assert set(widget.json()) == {"date", "time", "index", "headline", "summary", "comment"}

    monkeypatch.setattr(main, "_eo_fetch_places", lambda: (_ for _ in ()).throw(OSError("down")))
    outing_widget = client.get("/even-outing-widget")
    assert outing_widget.status_code == 200
    assert set(outing_widget.json()) == {"date", "time", "index", "title", "place", "summary"}

    voice = client.post("/even-outing/voice-query", json={"text": "실내 무료"})
    assert voice.status_code == 200 and voice.json()["ok"] is True

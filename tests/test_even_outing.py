"""Even G2 '오늘 갈 만한 곳' 음성 질의(/even-outing/voice-query) · Widget(/even-outing-widget) 테스트.

실행: pytest -q tests/test_even_outing.py
"""

import base64
import io
import json
import os
import re
import sys
import tempfile
import urllib.error
from datetime import datetime, timedelta, timezone
from zoneinfo import ZoneInfo

os.environ.setdefault("RELAY_SHARED_KEY", "test-shared-key")
os.environ.setdefault("GOOGLE_CLIENT_ID", "test-client-id")
os.environ.setdefault("ALLOWED_EMAILS", "boss@example.com")
os.environ.setdefault("RATE_LIMIT_PER_MIN", "10000")
os.environ["STATE_PATH"] = os.path.join(tempfile.mkdtemp(), "state.json")
os.environ.pop("DATABASE_URL", None)
os.environ.pop("GROQ_API_KEY", None)

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))

import main  # noqa: E402
import pytest  # noqa: E402
from fastapi.testclient import TestClient  # noqa: E402

client = TestClient(main.app)
KST = ZoneInfo("Asia/Seoul")

# 44바이트 WAV 헤더(16kHz mono s16le, 데이터 0바이트). STT 미설정 경로 확인용.
MINIMAL_WAV = (
    b"RIFF" + b"\x24\x00\x00\x00" + b"WAVEfmt " + b"\x10\x00\x00\x00"
    + b"\x01\x00\x01\x00" + b"\x80\x3e\x00\x00" + b"\x00\x7d\x00\x00"
    + b"\x02\x00\x10\x00" + b"data" + b"\x00\x00\x00\x00"
)


@pytest.fixture(autouse=True)
def reset_even_outing_state(monkeypatch):
    main._even_outing_cache["feed"] = None
    main._even_outing_cache["fetched_at"] = 0.0
    main._even_outing_cache["source"] = ""
    main._even_outing_lock = main.threading.Lock()
    monkeypatch.delenv("GROQ_API_KEY", raising=False)
    yield
    main._even_outing_cache["feed"] = None
    main._even_outing_cache["fetched_at"] = 0.0
    main._even_outing_cache["source"] = ""


@pytest.fixture()
def fallback_fetch(monkeypatch):
    """GitHub Pages 404 → 내장 2026-12-26 기본 5곳 폴백."""
    def fail():
        raise urllib.error.HTTPError(main.EVEN_OUTING_PLACES_URL, 404, "Not Found", {}, None)

    monkeypatch.setattr(main, "_eo_fetch_places", fail)


class _FakeResp:
    def __init__(self, body: bytes):
        self._body = body

    def read(self, n: int = -1) -> bytes:
        return self._body

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False


# ---------------------------------------------------------------- 데이터 소스 URL

def test_places_url_uses_lowercase_pages_path():
    """GitHub Pages 경로는 대소문자를 구분한다 — Even-outing(소문자 o)이어야 404가 안 난다."""
    assert main.EVEN_OUTING_PLACES_URL == "https://ipudding1986-eng.github.io/Even-outing/places.json"


# ---------------------------------------------------------------- 음성 질의 · 조건 매칭


def test_voice_query_text_indoor_free(fallback_fetch):
    resp = client.post("/even-outing/voice-query", json={"text": "실내 무료 추천해줘"})
    assert resp.status_code == 200
    body = resp.json()
    assert body["ok"] is True
    assert body["transcript"] == "실내 무료 추천해줘"
    assert body["heard"] == "실내 무료 추천해줘"
    assert body["filter"] == "실내·무료"
    assert body["count"] == 3
    assert [it["id"] for it in body["items"]] == [2, 3, 4]
    assert body["matched_ids"] == [2, 3, 4]
    assert body["provider"] == "text"
    assert body["source"] == "fallback"
    assert body["conditions"]["indoor"] is True
    assert body["conditions"]["free"] is True
    assert "3곳" in body["message"]
    assert resp.headers.get("cache-control") == "no-store"
    assert resp.headers.get("access-control-allow-origin") == "*"


@pytest.mark.parametrize(
    "text,expected_ids,expected_filter",
    [
        ("오늘 공연 볼래", [1], "공연"),
        ("가족 뮤지컬 추천", [1], "공연·아이 동반"),
        ("재밌는 쇼 있어?", [1], "공연"),
        ("야외에서 놀 곳", [5], "야외"),
        ("밤에 갈 만한 곳", [5], "야간"),
        ("야간 축제", [5], "야간"),
        ("빛 축제 어디야", [5], "야간"),
        ("무료인 곳", [2, 3, 4, 5], "무료"),
        ("공짜로 하는 거", [2, 3, 4, 5], "무료"),
        ("돈안드는 곳", [2, 3, 4, 5], "무료"),
        ("전시 보고 싶어", [2, 3, 4], "전시·체험"),
        ("박물관 가고 싶어", [2, 3, 4], "전시·체험"),
        ("과학관", [2, 3, 4], "전시·체험"),
        ("실내", [1, 2, 3, 4], "실내"),
        ("따뜻한 곳", [1, 2, 3, 4], "실내"),
        ("추워서 어디 가지", [1, 2, 3, 4], "실내"),
        ("안추운 실내", [1, 2, 3, 4], "실내"),
        ("오늘 어디 갈까", [1, 2, 3, 4, 5], "전체"),
    ],
)
def test_voice_query_text_condition_matching(fallback_fetch, text, expected_ids, expected_filter):
    resp = client.post("/even-outing/voice-query", json={"text": text})
    assert resp.status_code == 200
    body = resp.json()
    assert body["ok"] is True
    assert body["filter"] == expected_filter
    assert body["matched_ids"] == expected_ids
    assert [it["id"] for it in body["items"]] == expected_ids
    assert body["count"] == len(expected_ids)


def test_voice_query_nearby_priority_and_request_places(monkeypatch):
    def should_not_fetch():
        raise AssertionError("요청에 places가 있으면 GitHub Pages를 조회하지 않는다")

    monkeypatch.setattr(main, "_eo_fetch_places", should_not_fetch)
    places = [
        {"id": 11, "category": "실내·무료", "title": "도봉 전시", "place": "도봉구 과학관",
         "address": "도봉구", "blurb": "실내 전시", "indoor": True, "free": True, "night": False},
        {"id": 12, "category": "실내·공연", "title": "목동 공연", "place": "목동 코바코홀",
         "address": "양천구 목동동로 233", "blurb": "화곡동 인근 공연", "indoor": True, "free": False, "night": False},
        {"id": 13, "category": "야간·무료", "title": "종로 야간축제", "place": "광화문",
         "address": "종로구", "blurb": "야간 축제", "indoor": False, "free": True, "night": True},
    ]

    resp = client.post("/even-outing/voice-query", json={"text": "근처", "places": places})
    assert resp.status_code == 200
    body = resp.json()
    assert body["source"] == "request"
    assert body["filter"] == "근처"
    assert body["matched_ids"] == [12, 11, 13]

    resp2 = client.post("/even-outing/voice-query", json={"text": "실내 근처", "places": places})
    body2 = resp2.json()
    assert body2["matched_ids"] == [12, 11]
    assert body2["filter"] == "실내·근처"

    # 빈 places 배열은 그대로 0곳
    resp3 = client.post("/even-outing/voice-query", json={"text": "실내", "places": []})
    assert resp3.status_code == 200
    assert resp3.json()["count"] == 0
    assert resp3.json()["items"] == []


def test_voice_query_places_multipart_json_string(fallback_fetch):
    places = [{"id": 7, "category": "실내·무료", "title": "테스트 장소",
               "indoor": True, "free": True, "night": False}]
    resp = client.post("/even-outing/voice-query",
                       data={"text": "실내 무료", "places": json.dumps(places, ensure_ascii=False)})
    assert resp.status_code == 200
    body = resp.json()
    assert body["matched_ids"] == [7]
    assert body["source"] == "request"


def test_voice_query_conflicting_conditions_zero(fallback_fetch):
    resp = client.post("/even-outing/voice-query", json={"text": "실내 야외"})
    assert resp.status_code == 200
    body = resp.json()
    assert body["ok"] is True
    assert body["count"] == 0
    assert body["items"] == []
    assert body["matched_ids"] == []
    assert "조건에 맞는 곳이 없어요" in body["message"]


def test_voice_query_requires_audio_or_text():
    resp = client.post("/even-outing/voice-query", json={})
    assert resp.status_code == 400
    body = resp.json()
    assert body["ok"] is False
    assert body["error"] == "no_input"
    assert resp.headers.get("cache-control") == "no-store"


def test_voice_query_invalid_places():
    resp = client.post("/even-outing/voice-query", json={"text": "실내", "places": "nope"})
    assert resp.status_code == 400
    assert resp.json()["error"] == "invalid_places"


# ---------------------------------------------------------------- STT (Groq Whisper)


def test_voice_query_audio_without_groq_key_503(fallback_fetch):
    resp = client.post(
        "/even-outing/voice-query",
        files={"audio": ("voice.wav", MINIMAL_WAV, "audio/wav")},
        data={"format": "wav", "sample_rate": "16000", "channels": "1", "bits": "16"},
    )
    assert resp.status_code == 503
    assert resp.json() == {"ok": False, "error": "stt_not_configured", "message": "음성 서버 설정 대기 중"}
    assert resp.headers.get("cache-control") == "no-store"
    assert resp.headers.get("access-control-allow-origin") == "*"


def test_voice_query_audio_base64_without_groq_key_503():
    resp = client.post(
        "/even-outing/voice-query",
        json={"audio_base64": base64.b64encode(MINIMAL_WAV).decode("ascii"), "format": "wav"},
    )
    assert resp.status_code == 503
    assert resp.json() == {"ok": False, "error": "stt_not_configured", "message": "음성 서버 설정 대기 중"}


def test_groq_transcribe_builds_multipart_request(monkeypatch):
    captured = {}

    def fake_urlopen(request, timeout=None):
        captured["request"] = request
        captured["timeout"] = timeout
        return _FakeResp(json.dumps({"text": " 실내  무료 추천해줘 "}).encode("utf-8"))

    monkeypatch.setattr(main.urllib.request, "urlopen", fake_urlopen)
    text = main._eo_groq_transcribe(MINIMAL_WAV, "voice.wav", "audio/wav", "wav", "test-groq-key")
    assert text == "실내 무료 추천해줘"

    req = captured["request"]
    assert req.full_url == "https://api.groq.com/openai/v1/audio/transcriptions"
    assert req.get_method() == "POST"
    assert req.get_header("Authorization") == "Bearer test-groq-key"
    assert req.headers.get("Content-type", "").startswith("multipart/form-data; boundary=")
    assert req.headers.get("Accept") == "application/json"
    body = req.data
    assert b'name="model"\r\n\r\nwhisper-large-v3-turbo' in body
    assert b'name="language"\r\n\r\nko' in body
    assert b'name="response_format"\r\n\r\njson' in body
    assert b'name="file"; filename="voice.wav"' in body
    assert b"Content-Type: audio/wav" in body
    assert MINIMAL_WAV in body
    assert captured["timeout"] == main.EVEN_OUTING_STT_TIMEOUT


def test_groq_transcribe_http_error_does_not_expose_key(monkeypatch):
    def fake_urlopen(request, timeout=None):
        raise urllib.error.HTTPError(
            request.full_url, 401, "Unauthorized", {},
            io.BytesIO(b'{"error":{"message":"Invalid API Key"}}'),
        )

    monkeypatch.setattr(main.urllib.request, "urlopen", fake_urlopen)
    with pytest.raises(main._EoSttError) as excinfo:
        main._eo_groq_transcribe(MINIMAL_WAV, "voice.wav", "audio/wav", "wav", "test-secret-key")
    assert excinfo.value.code == "stt_auth_failed"
    assert excinfo.value.status_code == 502
    assert "test-secret-key" not in excinfo.value.message


def test_voice_query_audio_success_with_groq(monkeypatch, fallback_fetch):
    monkeypatch.setenv("GROQ_API_KEY", "test-groq-key")
    calls = {}

    def fake_transcribe(audio_bytes, filename, content_type, fmt, api_key):
        calls.update(audio=audio_bytes, filename=filename, ctype=content_type, fmt=fmt, key=api_key)
        return "실내 무료 추천해줘"

    monkeypatch.setattr(main, "_eo_groq_transcribe", fake_transcribe)
    resp = client.post(
        "/even-outing/voice-query",
        files={"audio": ("voice.wav", MINIMAL_WAV, "audio/wav")},
        data={"format": "wav", "client": "even-g2-outing-dashboard", "duration_ms": "0"},
    )
    assert resp.status_code == 200
    body = resp.json()
    assert body["ok"] is True
    assert body["transcript"] == "실내 무료 추천해줘"
    assert body["provider"] == "groq"
    assert body["filter"] == "실내·무료"
    assert body["matched_ids"] == [2, 3, 4]
    assert calls == {"audio": MINIMAL_WAV, "filename": "voice.wav", "ctype": "audio/wav",
                     "fmt": "wav", "key": "test-groq-key"}
    assert "test-groq-key" not in resp.text


def test_voice_query_audio_base64_success(monkeypatch, fallback_fetch):
    monkeypatch.setenv("GROQ_API_KEY", "test-groq-key")
    monkeypatch.setattr(main, "_eo_groq_transcribe", lambda *a, **k: "공연")
    resp = client.post(
        "/even-outing/voice-query",
        json={"audio_base64": base64.b64encode(MINIMAL_WAV).decode("ascii"), "format": "wav"},
    )
    assert resp.status_code == 200
    body = resp.json()
    assert body["matched_ids"] == [1]
    assert body["filter"] == "공연"
    assert body["provider"] == "groq"


def test_voice_query_empty_transcript_returns_no_speech(monkeypatch, fallback_fetch):
    monkeypatch.setenv("GROQ_API_KEY", "test-groq-key")
    monkeypatch.setattr(main, "_eo_groq_transcribe", lambda *a, **k: "")
    resp = client.post("/even-outing/voice-query",
                       files={"audio": ("voice.wav", MINIMAL_WAV, "audio/wav")})
    assert resp.status_code == 422
    assert resp.json()["ok"] is False
    assert resp.json()["error"] == "no_speech"


def test_voice_query_stt_error_is_reported(monkeypatch, fallback_fetch):
    monkeypatch.setenv("GROQ_API_KEY", "test-groq-key")

    def boom(*a, **k):
        raise main._EoSttError("stt_auth_failed", "음성 서비스 인증에 실패했습니다", 502)

    monkeypatch.setattr(main, "_eo_groq_transcribe", boom)
    resp = client.post("/even-outing/voice-query",
                       files={"audio": ("voice.wav", MINIMAL_WAV, "audio/wav")})
    assert resp.status_code == 502
    assert resp.json() == {"ok": False, "error": "stt_auth_failed", "message": "음성 서비스 인증에 실패했습니다"}


def test_voice_query_cors_preflight():
    resp = client.options(
        "/even-outing/voice-query",
        headers={
            "Origin": "https://hub.evenrealities.com",
            "Access-Control-Request-Method": "POST",
            "Access-Control-Request-Headers": "content-type",
        },
    )
    assert resp.status_code in (200, 204)
    assert resp.headers.get("access-control-allow-origin") == "*"
    assert "POST" in resp.headers.get("access-control-allow-methods", "")


# ---------------------------------------------------------------- places 캐시 · 폴백


def test_places_cache_ttl_and_stale_fallback(monkeypatch):
    calls = {"n": 0}
    feed = {
        "date": "2026-12-26", "weekday": "토", "source": "pages",
        "items": [{"id": 1, "title": "원격 장소", "indoor": True, "free": True, "night": False}],
    }

    def fake_fetch():
        calls["n"] += 1
        return feed

    monkeypatch.setattr(main, "_eo_fetch_places", fake_fetch)
    t0 = 1_000_000.0
    assert main._eo_get_places_feed(t0) is feed
    assert calls["n"] == 1
    assert main._eo_get_places_feed(t0 + 299) is feed
    assert calls["n"] == 1
    assert main._eo_get_places_feed(t0 + 300) is feed
    assert calls["n"] == 2

    def failing_fetch():
        calls["n"] += 1
        raise OSError("network down")

    monkeypatch.setattr(main, "_eo_fetch_places", failing_fetch)
    assert main._eo_get_places_feed(t0 + 601) is feed
    assert calls["n"] == 3
    assert main._even_outing_cache["feed"] is feed


def test_places_fallback_when_no_cache_and_fetch_fails(fallback_fetch):
    feed = main._eo_get_places_feed(1_000_000.0)
    assert feed["source"] == "fallback"
    assert feed["date"] == "2026-12-26"
    assert feed["weekday"] == "토"
    assert [it["id"] for it in feed["items"]] == [1, 2, 3, 4, 5]
    assert [it["shortTitle"] for it in feed["items"]] == [
        "가족뮤지컬 산타와 루돌프", "로봇과 동화의 만남", "나무의 비밀", "아기 매머드 디마", "서울빛초롱축제",
    ]
    # 폴백도 5분 캐시 → 5분 안에는 재조회하지 않는다
    assert main._eo_get_places_feed(1_000_000.0 + 100) is feed


def test_places_fetch_parses_pages_feed(monkeypatch):
    doc = {
        "date": "2026-12-27", "weekday": "일",
        "items": [{"id": 3, "title": "원격 장소", "indoor": True, "free": False, "night": False}, "bad"],
    }

    def fake_urlopen(request, timeout=None):
        return _FakeResp(json.dumps(doc, ensure_ascii=False).encode("utf-8"))

    monkeypatch.setattr(main.urllib.request, "urlopen", fake_urlopen)
    feed = main._eo_fetch_places()
    assert feed["date"] == "2026-12-27"
    assert feed["weekday"] == "일"
    assert feed["source"] == "pages"
    assert feed["items"] == [doc["items"][0]]


# ---------------------------------------------------------------- /even-outing-widget


def test_outing_widget_rotation_every_minute():
    feed = main._eo_fallback_feed()
    now_kst = datetime(2026, 12, 26, 7, 30, tzinfo=KST)
    base_ts = 60 * 1000
    indexes = []
    for minute in range(6):
        resp = main._eo_build_widget_response(feed, now_kst, base_ts + minute * 60)
        indexes.append(resp["index"])
        assert resp["title"] and resp["place"] and resp["summary"]
    assert indexes == ["1/5", "2/5", "3/5", "4/5", "5/5", "1/5"]

    # 같은 분 안에서는 장소가 바뀌지 않는다
    same = main._eo_build_widget_response(feed, now_kst, base_ts + 59)
    assert same["index"] == "1/5"

    # offset은 회전 시작점을 옮긴다
    off1 = main._eo_build_widget_response(feed, now_kst, base_ts, offset=1)
    assert off1["index"] == "2/5"
    off5 = main._eo_build_widget_response(feed, now_kst, base_ts, offset=5)
    assert off5["index"] == "1/5"

    first = main._eo_build_widget_response(feed, now_kst, base_ts)
    assert first["date"] == "12월 26일 (토)"
    assert first["time"] == "07:30"
    assert first["title"] == "가족뮤지컬 산타와 루돌프"
    assert first["place"] == "목동 한국방송회관 2층 코바코홀"


def test_outing_widget_empty_feed_default():
    now_kst = datetime(2026, 12, 26, 7, 30, tzinfo=KST)
    resp = main._eo_build_widget_response(None, now_kst, 0)
    assert set(resp) == {"date", "time", "index", "title", "place", "summary"}
    assert resp["index"] == "1/1"
    assert resp["time"] == "07:30"
    assert all(isinstance(v, str) and v for v in resp.values())


def test_outing_widget_container_limits():
    item = {
        "id": 1,
        "title": "아주 긴 제목 " * 20,
        "shortTitle": "아주 긴 제목 " * 20,
        "place": "아주 긴 장소 이름 " * 20,
        "blurb": "아주 긴 요약 설명 " * 30,
        "indoor": True, "free": True, "night": False,
    }
    feed = {"date": "2026-12-26", "weekday": "토", "items": [item]}
    now_kst = datetime(2026, 12, 26, 7, 30, tzinfo=KST)
    resp = main._eo_build_widget_response(feed, now_kst, 0)
    assert len(main._ew_wrap(resp["title"], 320 / 20)) <= 2
    assert len(main._ew_wrap(resp["title"], 528 / 20)) <= 2
    assert len(main._ew_wrap(resp["place"], 320 / 20)) <= 2
    assert len(main._ew_wrap(resp["place"], 528 / 20)) <= 1
    assert len(main._ew_wrap(resp["summary"], 320 / 20)) <= 3
    assert len(main._ew_wrap(resp["summary"], 528 / 20)) <= 3
    for key, value in resp.items():
        assert len(value.encode("utf-8")) <= 512, key


def test_outing_widget_http(monkeypatch):
    feed = main._eo_fallback_feed()
    monkeypatch.setattr(main, "_eo_fetch_places", lambda: dict(feed, source="pages"))
    resp = client.get("/even-outing-widget")
    assert resp.status_code == 200
    assert resp.headers.get("cache-control") == "no-store"
    assert resp.headers.get("access-control-allow-origin") == "*"
    body = resp.json()
    assert set(body) == {"date", "time", "index", "title", "place", "summary"}
    assert body["index"] in {"1/5", "2/5", "3/5", "4/5", "5/5"}
    assert body["date"] == "12월 26일 (토)"
    assert re.fullmatch(r"\d{2}:\d{2}", body["time"])
    now = main._ew_kst_now()
    assert body["time"] in {now.strftime("%H:%M"), (now - timedelta(minutes=1)).strftime("%H:%M")}

    other = client.get("/even-outing-widget", params={"offset": 1})
    assert other.status_code == 200
    expected = (int(body["index"].split("/")[0]) % 5) + 1
    assert other.json()["index"] == f"{expected}/5"


def test_outing_widget_cors_preflight():
    resp = client.options(
        "/even-outing-widget",
        headers={
            "Origin": "https://hub.evenrealities.com",
            "Access-Control-Request-Method": "GET",
        },
    )
    assert resp.status_code in (200, 204)
    assert resp.headers.get("access-control-allow-origin") == "*"
    assert "GET" in resp.headers.get("access-control-allow-methods", "")


# ---------------------------------------------------------------- 기존 엔드포인트 회귀


def test_existing_endpoints_regression(monkeypatch):
    health = client.get("/healthz")
    assert health.status_code == 200
    hbody = health.json()
    assert hbody["ok"] is True
    assert hbody["storage"] in {"postgres", "file"}
    assert hbody["version"].startswith("2026.12.16")

    feed = {"date": "2026-12-26", "weekday": "토",
            "items": [{"title": "기사 1", "summary": "요약", "comment": "논평"}]}
    monkeypatch.setattr(main, "_ew_fetch_feed", lambda: feed)
    main._even_widget_cache["feed"] = None
    main._even_widget_cache["fetched_at"] = 0.0
    resp = client.get("/even-widget")
    assert resp.status_code == 200
    assert set(resp.json()) == {"date", "time", "index", "headline", "summary", "comment"}

    # AI 비서실 API 인증 보호 유지 (세션 없음 → 401)
    assert client.get("/api/chat/feed").status_code == 401

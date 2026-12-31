"""Even G2 애플뮤직 가사·번역용 엔드포인트(/music/developer-token, /music/translate-lyrics) 단위 테스트.

실행: pytest -q tests/test_music_lyrics.py
"""

import base64
import io
import json
import os
import sys
import tempfile
import urllib.error
import urllib.parse

os.environ.setdefault("RELAY_SHARED_KEY", "test-shared-key")
os.environ.setdefault("GOOGLE_CLIENT_ID", "test-client-id")
os.environ.setdefault("ALLOWED_EMAILS", "boss@example.com")
os.environ.setdefault("RATE_LIMIT_PER_MIN", "10000")
os.environ.setdefault("STATE_PATH", os.path.join(tempfile.mkdtemp(), "state.json"))
os.environ.pop("DATABASE_URL", None)
for _name in ("GROQ_API_KEY", "GROQ_WHISPER_API_KEY", "OPENAI_API_KEY", "MUSIC_TRANSLATE_MODEL",
              "MUSICKIT_TEAM_ID", "MUSICKIT_KEY_ID", "MUSICKIT_PRIVATE_KEY"):
    os.environ.pop(_name, None)

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))

import main  # noqa: E402
import pytest  # noqa: E402
from cryptography.hazmat.primitives import hashes, serialization  # noqa: E402
from cryptography.hazmat.primitives.asymmetric import ec  # noqa: E402
from cryptography.hazmat.primitives.asymmetric.utils import encode_dss_signature  # noqa: E402
from fastapi.testclient import TestClient  # noqa: E402

client = TestClient(main.app)

TEAM_ID = "TEAM123456"
KEY_ID = "KEY1234567"
MUSICKIT_ENV = ("MUSICKIT_TEAM_ID", "MUSICKIT_KEY_ID", "MUSICKIT_PRIVATE_KEY")


class _FakeResp:
    def __init__(self, body):
        self._body = body if isinstance(body, bytes) else json.dumps(body).encode("utf-8")

    def read(self, n: int = -1) -> bytes:
        return self._body

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False


def b64url_decode(part: str) -> bytes:
    return base64.urlsafe_b64decode(part + "=" * (-len(part) % 4))


def verify_es256(token: str, public_key) -> None:
    """JWS ES256(R||S 64바이트) 서명을 공개키로 검증한다."""
    head_b64, payload_b64, sig_b64 = token.split(".")
    sig = b64url_decode(sig_b64)
    assert len(sig) == 64
    r = int.from_bytes(sig[:32], "big")
    s = int.from_bytes(sig[32:], "big")
    der = encode_dss_signature(r, s)
    public_key.verify(der, f"{head_b64}.{payload_b64}".encode("ascii"), ec.ECDSA(hashes.SHA256()))


def make_pem(curve=None) -> tuple:
    key = ec.generate_private_key(curve or ec.SECP256R1())
    pem = key.private_bytes(
        serialization.Encoding.PEM,
        serialization.PrivateFormat.PKCS8,
        serialization.NoEncryption(),
    ).decode("utf-8")
    return key, pem


@pytest.fixture(scope="module")
def p256_key():
    return make_pem()


@pytest.fixture(autouse=True)
def reset_music_state(monkeypatch):
    main._musickit_token_cache.update({"token": None, "expires_at": 0, "fingerprint": ""})
    main._musickit_token_lock = main.threading.Lock()
    main._music_lyrics_cache.clear()
    main._music_lyrics_lock = main.threading.Lock()
    for name in MUSICKIT_ENV + ("GROQ_API_KEY", "GROQ_WHISPER_API_KEY", "OPENAI_API_KEY",
                                "MUSIC_TRANSLATE_MODEL"):
        monkeypatch.delenv(name, raising=False)
    yield
    main._musickit_token_cache.update({"token": None, "expires_at": 0, "fingerprint": ""})
    main._music_lyrics_cache.clear()


def install_http(monkeypatch, handler):
    """urllib.request.urlopen 을 가짜 라우터로 바꾸고 호출 기록을 돌려준다."""
    calls = []

    def fake_urlopen(request, timeout=None):
        url = request.full_url if hasattr(request, "full_url") else str(request)
        headers = {k.lower(): v for k, v in (getattr(request, "headers", None) or {}).items()}
        data = getattr(request, "data", None)
        body = None
        if data and headers.get("content-type", "").startswith("application/json"):
            body = json.loads(data.decode("utf-8"))
        calls.append({"url": url, "headers": headers, "body": body, "timeout": timeout})
        return handler(request, url, body)

    monkeypatch.setattr(main.urllib.request, "urlopen", fake_urlopen)
    return calls


def chat_response(lines, model="openai/gpt-oss-20b"):
    return {"choices": [{"message": {"role": "assistant",
                                     "content": json.dumps(lines, ensure_ascii=False)}}],
            "model": model}


def chat_lyrics_response(translations, pronunciations, model="openai/gpt-oss-20b"):
    """새 형식 LLM 응답: {"translations": [...], "pronunciations": [...]}."""
    doc = {"translations": translations, "pronunciations": pronunciations}
    return {"choices": [{"message": {"role": "assistant",
                                     "content": json.dumps(doc, ensure_ascii=False)}}],
            "model": model}


def gtx_response(*segments):
    """translate_a/single 응답 형태: [[[번역, 원문, ...], ...], null, "en", ...]."""
    return [[[seg, seg, None, None, 10] for seg in segments], None, "en"]


def is_google(url: str) -> bool:
    return url.startswith(main.MUSIC_GOOGLE_TRANSLATE_URL)


def is_llm(url: str) -> bool:
    return url in (main.MUSIC_GROQ_CHAT_URL, main.MUSIC_OPENAI_CHAT_URL)


def set_musickit(monkeypatch, pem_text: str):
    monkeypatch.setenv("MUSICKIT_TEAM_ID", TEAM_ID)
    monkeypatch.setenv("MUSICKIT_KEY_ID", KEY_ID)
    monkeypatch.setenv("MUSICKIT_PRIVATE_KEY", pem_text)


# ---------------------------------------------------------------- GET /music/developer-token


def test_developer_token_unconfigured_returns_503_with_missing_list():
    resp = client.get("/music/developer-token", headers={"Origin": "https://example.com"})
    assert resp.status_code == 503
    body = resp.json()
    assert body["ok"] is False
    assert body["error"] == "musickit_not_configured"
    assert body["missing"] == ["MUSICKIT_TEAM_ID", "MUSICKIT_KEY_ID", "MUSICKIT_PRIVATE_KEY"]
    assert resp.headers.get("access-control-allow-origin") == "*"
    assert resp.headers.get("cache-control") == "no-store"


def test_developer_token_lists_only_missing_variables(monkeypatch):
    monkeypatch.setenv("MUSICKIT_TEAM_ID", TEAM_ID)
    monkeypatch.setenv("MUSICKIT_KEY_ID", KEY_ID)
    resp = client.get("/music/developer-token")
    assert resp.status_code == 503
    body = resp.json()
    assert body["error"] == "musickit_not_configured"
    assert body["missing"] == ["MUSICKIT_PRIVATE_KEY"]


def test_developer_token_blank_variable_counts_as_missing(monkeypatch):
    monkeypatch.setenv("MUSICKIT_TEAM_ID", "   ")
    monkeypatch.setenv("MUSICKIT_KEY_ID", KEY_ID)
    resp = client.get("/music/developer-token")
    assert resp.status_code == 503
    assert resp.json()["missing"] == ["MUSICKIT_TEAM_ID", "MUSICKIT_PRIVATE_KEY"]


def test_developer_token_signs_es256_jwt_from_escaped_pem(monkeypatch, p256_key):
    key, pem = p256_key
    set_musickit(monkeypatch, pem.replace("\n", "\\n"))  # Render 환경변수처럼 한 줄에 \n 이스케이프
    resp = client.get("/music/developer-token", headers={"Origin": "https://example.com"})
    assert resp.status_code == 200
    assert resp.headers.get("access-control-allow-origin") == "*"
    assert resp.headers.get("cache-control") == "no-store"
    body = resp.json()
    assert body["ok"] is True
    token = body["token"]
    head_b64, payload_b64, sig_b64 = token.split(".")
    header = json.loads(b64url_decode(head_b64))
    payload = json.loads(b64url_decode(payload_b64))
    assert header == {"alg": "ES256", "kid": KEY_ID}
    assert payload["iss"] == TEAM_ID
    assert isinstance(payload["iat"], int) and isinstance(payload["exp"], int)
    assert payload["exp"] - payload["iat"] == 12 * 60 * 60
    assert body["expires_at"] == payload["exp"]
    assert abs(payload["iat"] - int(main.time.time())) <= 5
    verify_es256(token, key.public_key())


def test_developer_token_accepts_real_newlines_quotes_and_single_line_pem(monkeypatch):
    key, pem = make_pem()
    set_musickit(monkeypatch, f'"{pem}"')
    resp = client.get("/music/developer-token")
    assert resp.status_code == 200
    verify_es256(resp.json()["token"], key.public_key())

    # 헤더/본문이 공백으로 붙은 한 줄 PEM도 복원한다.
    main._musickit_token_cache.update({"token": None, "expires_at": 0, "fingerprint": ""})
    single_line = " ".join(pem.split())
    set_musickit(monkeypatch, single_line)
    resp2 = client.get("/music/developer-token")
    assert resp2.status_code == 200
    verify_es256(resp2.json()["token"], key.public_key())


def test_developer_token_cached_and_reissued_one_hour_before_expiry(monkeypatch, p256_key):
    key, pem = p256_key
    set_musickit(monkeypatch, pem)
    clock = {"now": 1_800_000_000.0}
    monkeypatch.setattr(main, "_mx_now", lambda: clock["now"])

    first = client.get("/music/developer-token").json()
    exp = first["expires_at"]
    assert exp == int(clock["now"]) + 12 * 60 * 60

    # 같은 시각 재호출 → 캐시 재사용(동일 토큰)
    assert client.get("/music/developer-token").json()["token"] == first["token"]

    # 만료 1시간 1초 전 → 아직 캐시 사용
    clock["now"] = exp - 3601
    assert client.get("/music/developer-token").json()["token"] == first["token"]

    # 만료 1시간 전 → 재발급(iat·exp 증가, 새 서명)
    clock["now"] = exp - 3600
    second = client.get("/music/developer-token").json()
    assert second["token"] != first["token"]
    assert second["expires_at"] == int(clock["now"]) + 12 * 60 * 60
    payload = json.loads(b64url_decode(second["token"].split(".")[1]))
    assert payload["iat"] == int(clock["now"])
    verify_es256(second["token"], key.public_key())


def test_developer_token_reissues_when_key_id_changes(monkeypatch, p256_key):
    key, pem = p256_key
    set_musickit(monkeypatch, pem)
    first = client.get("/music/developer-token").json()["token"]
    monkeypatch.setenv("MUSICKIT_KEY_ID", "NEWKEY999")
    second = client.get("/music/developer-token").json()["token"]
    assert second != first
    assert json.loads(b64url_decode(second.split(".")[0]))["kid"] == "NEWKEY999"


def test_developer_token_invalid_or_non_p256_key_returns_503(monkeypatch):
    set_musickit(monkeypatch, "not-a-pem")
    resp = client.get("/music/developer-token")
    assert resp.status_code == 503
    body = resp.json()
    assert body["ok"] is False
    assert body["error"] == "musickit_key_invalid"
    assert body["reason"] == "invalid_pem"

    _key384, pem384 = make_pem(ec.SECP384R1())
    set_musickit(monkeypatch, pem384)
    resp2 = client.get("/music/developer-token")
    assert resp2.status_code == 503
    assert resp2.json()["error"] == "musickit_key_invalid"
    assert resp2.json()["reason"] == "not_p256"


def test_developer_token_preflight_cors():
    resp = client.options("/music/developer-token", headers={
        "Origin": "https://evenhub.example",
        "Access-Control-Request-Method": "GET",
    })
    assert resp.status_code == 204
    assert resp.headers.get("access-control-allow-origin") == "*"
    assert "GET" in resp.headers.get("access-control-allow-methods", "")
    assert "Content-Type" in resp.headers.get("access-control-allow-headers", "")


# ---------------------------------------------------------------- POST /music/translate-lyrics


def test_translate_preflight_cors():
    resp = client.options("/music/translate-lyrics", headers={
        "Origin": "https://evenhub.example",
        "Access-Control-Request-Method": "POST",
        "Access-Control-Request-Headers": "content-type",
    })
    assert resp.status_code == 204
    assert resp.headers.get("access-control-allow-origin") == "*"
    assert "POST" in resp.headers.get("access-control-allow-methods", "")


def test_translate_validation_errors(monkeypatch):
    calls = install_http(monkeypatch, lambda req, url, body: _FakeResp(gtx_response("x")))
    resp = client.post("/music/translate-lyrics", json={"lines": "not a list"})
    assert resp.status_code == 400
    assert resp.json()["error"] == "invalid_lines"
    assert resp.headers.get("access-control-allow-origin") == "*"

    resp = client.post("/music/translate-lyrics", json={"lines": ["a"] * 201})
    assert resp.status_code == 400
    body = resp.json()
    assert body["error"] == "too_many_lines"
    assert body["max_lines"] == 200

    resp = client.post("/music/translate-lyrics", json={"lines": ["ok", 3]})
    assert resp.status_code == 400
    assert resp.json()["error"] == "invalid_lines"

    resp = client.post("/music/translate-lyrics", content=b"{broken",
                       headers={"Content-Type": "application/json"})
    assert resp.status_code == 400
    assert resp.json()["error"] == "invalid_json"

    resp = client.post("/music/translate-lyrics", json=["not", "object"])
    assert resp.status_code == 400
    assert resp.json()["error"] == "invalid_request"

    resp = client.post("/music/translate-lyrics", json={"lines": ["a" * 400] * 60})
    assert resp.status_code == 400
    assert resp.json()["error"] == "lyrics_too_long"
    assert calls == []  # 검증 실패는 업체 호출 없음


def test_translate_empty_lines_only_needs_no_upstream(monkeypatch):
    calls = install_http(monkeypatch, lambda req, url, body: _FakeResp(gtx_response("x")))
    resp = client.post("/music/translate-lyrics", json={"lines": []})
    assert resp.status_code == 200
    assert resp.json() == {"ok": True, "translations": [], "pronunciations": [],
                           "lang": "unknown", "provider": "empty", "cached": False}

    resp = client.post("/music/translate-lyrics", json={"lines": ["", "   "]})
    assert resp.status_code == 200
    assert resp.json()["translations"] == ["", ""]
    assert resp.json()["pronunciations"] == ["", ""]
    assert resp.json()["provider"] == "empty"
    assert calls == []


def test_translate_uses_groq_llm_and_preserves_empty_lines(monkeypatch):
    monkeypatch.setenv("GROQ_API_KEY", "gsk_test_key")
    delivered = []

    def handler(req, url, body):
        assert is_llm(url)
        lines = body["messages"][1]["content"]
        sent = json.loads(lines)["lines"]
        delivered.append(sent)
        return _FakeResp(chat_response([f"번역:{x}" for x in sent]))

    calls = install_http(monkeypatch, handler)
    payload = {"lines": ["Hello world", "", "  ", "Shining star"], "title": "Test Song", "artist": "Tester"}
    resp = client.post("/music/translate-lyrics", json=payload, headers={"Origin": "https://example.com"})
    assert resp.status_code == 200
    assert resp.headers.get("access-control-allow-origin") == "*"
    assert resp.headers.get("cache-control") == "no-store"
    body = resp.json()
    assert body["ok"] is True
    assert body["provider"] == "groq"
    assert body["cached"] is False
    assert body["translations"] == ["번역:Hello world", "", "", "번역:Shining star"]
    assert delivered == [["Hello world", "Shining star"]]

    assert len(calls) == 1
    call = calls[0]
    assert call["url"] == main.MUSIC_GROQ_CHAT_URL
    assert call["headers"]["authorization"] == "Bearer gsk_test_key"
    assert call["body"]["model"] == "openai/gpt-oss-20b"
    assert call["body"]["reasoning_effort"] == "low"
    assert call["body"]["messages"][0]["role"] == "system"
    user_doc = json.loads(call["body"]["messages"][1]["content"])
    assert user_doc["title"] == "Test Song"
    assert user_doc["artist"] == "Tester"


def test_translate_llm_model_override_and_groq_whisper_key_alias(monkeypatch):
    monkeypatch.setenv("GROQ_WHISPER_API_KEY", "gsk_alias")
    monkeypatch.setenv("MUSIC_TRANSLATE_MODEL", "qwen/qwen3.8-27b")
    calls = install_http(monkeypatch, lambda req, url, body: _FakeResp(chat_response(["안녕"])))
    resp = client.post("/music/translate-lyrics", json={"lines": ["Hi"]})
    assert resp.status_code == 200
    assert calls[0]["body"]["model"] == "qwen/qwen3.8-27b"
    assert calls[0]["headers"]["authorization"] == "Bearer gsk_alias"


def test_translate_parses_fenced_and_preamble_json(monkeypatch):
    monkeypatch.setenv("GROQ_API_KEY", "gsk_test_key")
    outputs = [
        "Here you go:\n```json\n[\"안녕\", \"잘 가\"]\n```",
        json.dumps({"translations": ["안녕", "잘 가"]}, ensure_ascii=False),
    ]

    def handler(req, url, body):
        return _FakeResp({"choices": [{"message": {"content": outputs.pop(0)}}]})

    install_http(monkeypatch, handler)
    first = client.post("/music/translate-lyrics", json={"lines": ["Hi", "Bye"], "title": "A"})
    assert first.status_code == 200
    assert first.json()["translations"] == ["안녕", "잘 가"]
    second = client.post("/music/translate-lyrics", json={"lines": ["Hi", "Bye"], "title": "B"})
    assert second.status_code == 200
    assert second.json()["translations"] == ["안녕", "잘 가"]


def test_translate_llm_line_count_mismatch_falls_back_to_google(monkeypatch):
    monkeypatch.setenv("GROQ_API_KEY", "gsk_test_key")

    def handler(req, url, body):
        if is_google(url):
            q = urllib.parse.parse_qs(urllib.parse.urlparse(url).query)["q"][0]
            return _FakeResp(gtx_response(f"구글:{q}"))
        return _FakeResp(chat_response(["줄 하나만"]))  # 2줄 요청에 1줄 → 불일치

    calls = install_http(monkeypatch, handler)
    resp = client.post("/music/translate-lyrics", json={"lines": ["Hello", "World"], "title": "M"})
    assert resp.status_code == 200
    body = resp.json()
    assert body["provider"] == "google"
    assert body["translations"] == ["구글:Hello", "구글:World"]
    llm_calls = [c for c in calls if is_llm(c["url"])]
    google_calls = [c for c in calls if is_google(c["url"])]
    assert len(llm_calls) == len(main.MUSIC_GROQ_MODELS)  # 모든 모델 응답이 불일치 → 전부 시도 후 폴백
    assert len(google_calls) == 2


def test_translate_llm_auth_failure_stops_model_loop_and_falls_back(monkeypatch):
    monkeypatch.setenv("GROQ_API_KEY", "gsk_bad")

    def handler(req, url, body):
        if is_google(url):
            return _FakeResp(gtx_response("구글 번역"))
        raise urllib.error.HTTPError(url, 401, "Unauthorized", {}, io.BytesIO(b'{"error":"invalid"}'))

    calls = install_http(monkeypatch, handler)
    resp = client.post("/music/translate-lyrics", json={"lines": ["Hello"], "title": "Auth"})
    assert resp.status_code == 200
    assert resp.json()["provider"] == "google"
    assert resp.json()["translations"] == ["구글 번역"]
    assert len([c for c in calls if is_llm(c["url"])]) == 1  # 401은 모델을 더 돌지 않는다


def test_translate_llm_model_fallback_on_http_error(monkeypatch):
    monkeypatch.setenv("GROQ_API_KEY", "gsk_test_key")
    seen_models = []

    def handler(req, url, body):
        seen_models.append(body["model"])
        if len(seen_models) == 1:
            raise urllib.error.HTTPError(url, 429, "Too Many Requests", {}, io.BytesIO(b"{}"))
        return _FakeResp(chat_response(["안녕 세계"]))

    install_http(monkeypatch, handler)
    resp = client.post("/music/translate-lyrics", json={"lines": ["Hello world"], "title": "F"})
    assert resp.status_code == 200
    assert resp.json()["provider"] == "groq"
    assert seen_models == ["openai/gpt-oss-20b", "qwen/qwen3.8-27b"]


def test_translate_without_api_key_uses_google_only(monkeypatch):
    def handler(req, url, body):
        assert is_google(url)
        parsed = urllib.parse.urlparse(url)
        qs = urllib.parse.parse_qs(parsed.query)
        assert qs["client"] == ["gtx"] and qs["tl"] == ["ko"] and qs["dt"] == ["t"]
        return _FakeResp(gtx_response(f"번역({qs['q'][0]})"))

    calls = install_http(monkeypatch, handler)
    resp = client.post("/music/translate-lyrics",
                       json={"lines": ["Hello", "", "World"], "title": "NoKey", "artist": "X"})
    assert resp.status_code == 200
    body = resp.json()
    assert body["provider"] == "google"
    assert body["translations"] == ["번역(Hello)", "", "번역(World)"]
    assert all(is_google(c["url"]) for c in calls) and len(calls) == 2


def test_translate_google_joins_multiple_segments(monkeypatch):
    # gtx_response("a", "b") → 세그먼트 2개 → 합쳐진 한 줄
    install_http(monkeypatch, lambda req, url, body: _FakeResp(gtx_response("안녕하세요 ", "세계")))
    resp = client.post("/music/translate-lyrics", json={"lines": ["Hello world"], "title": "Seg"})
    assert resp.status_code == 200
    assert resp.json()["translations"] == ["안녕하세요 세계"]


def test_translate_all_providers_fail_returns_502(monkeypatch):
    monkeypatch.setenv("GROQ_API_KEY", "gsk_test_key")

    def handler(req, url, body):
        raise urllib.error.URLError("offline")

    install_http(monkeypatch, handler)
    resp = client.post("/music/translate-lyrics", json={"lines": ["Hello"], "title": "Down"})
    assert resp.status_code == 502
    body = resp.json()
    assert body["ok"] is False
    assert body["error"] == "translate_failed"
    assert resp.headers.get("access-control-allow-origin") == "*"


def test_translate_cache_hit_and_key_mismatch(monkeypatch):
    monkeypatch.setenv("GROQ_API_KEY", "gsk_test_key")
    counter = {"n": 0}

    def handler(req, url, body):
        counter["n"] += 1
        return _FakeResp(chat_response([f"번역{counter['n']}"]))

    install_http(monkeypatch, handler)
    payload = {"lines": ["Hello"], "title": "Cache Song", "artist": "Singer"}
    first = client.post("/music/translate-lyrics", json=payload).json()
    assert first["cached"] is False
    assert counter["n"] == 1

    second = client.post("/music/translate-lyrics", json=payload).json()
    assert second["cached"] is True
    assert second["translations"] == first["translations"]
    assert second["provider"] == first["provider"]
    assert counter["n"] == 1  # 업체 재호출 없음

    # 대소문자/공백만 다른 메타데이터는 같은 캐시로 본다
    third = client.post("/music/translate-lyrics", json={
        "lines": ["Hello"], "title": "  cache song ", "artist": "singer"}).json()
    assert third["cached"] is True
    assert counter["n"] == 1

    # 다른 곡명 → 새로 번역
    other = client.post("/music/translate-lyrics", json={
        "lines": ["Hello"], "title": "Other Song", "artist": "Singer"}).json()
    assert other["cached"] is False
    assert counter["n"] == 2

    # 다른 가사 → 새로 번역
    other2 = client.post("/music/translate-lyrics", json={
        "lines": ["Hello again"], "title": "Cache Song", "artist": "Singer"}).json()
    assert other2["cached"] is False
    assert counter["n"] == 3


def test_translate_cache_is_lru_with_100_song_limit():
    for i in range(main.MUSIC_CACHE_MAX_SONGS):
        main._mx_cache_put(("song", str(i), f"h{i}"), {"translations": [f"t{i}"], "provider": "groq"})
    assert len(main._music_lyrics_cache) == 100
    # 가장 오래된 항목을 읽어 최신으로 올린다 → 다음 추가 때 두 번째 항목이 밀린다
    assert main._mx_cache_get(("song", "0", "h0"))["translations"] == ["t0"]
    main._mx_cache_put(("song", "new", "hx"), {"translations": ["tx"], "provider": "groq"})
    assert len(main._music_lyrics_cache) == 100
    assert main._mx_cache_get(("song", "0", "h0")) is not None
    assert main._mx_cache_get(("song", "1", "h1")) is None
    assert main._mx_cache_get(("song", "new", "hx"))["translations"] == ["tx"]


def test_translate_batches_long_lyrics_and_keeps_line_order(monkeypatch):
    monkeypatch.setenv("GROQ_API_KEY", "gsk_test_key")
    batch_sizes = []

    def handler(req, url, body):
        sent = json.loads(body["messages"][1]["content"])["lines"]
        batch_sizes.append(len(sent))
        return _FakeResp(chat_response([f"KR:{x}" for x in sent]))

    install_http(monkeypatch, handler)
    lines = []
    for i in range(45):
        lines.append(f"line {i}")
        if i % 5 == 0:
            lines.append("")  # 45줄 + 빈 줄 9개 = 54줄
    resp = client.post("/music/translate-lyrics", json={"lines": lines, "title": "Long"})
    assert resp.status_code == 200
    body = resp.json()
    assert body["provider"] == "groq"
    assert len(body["translations"]) == len(lines)
    assert batch_sizes == [20, 20, 5]
    for src, dst in zip(lines, body["translations"]):
        assert dst == ("" if src == "" else f"KR:{src}")


def test_translate_rate_limit_returns_429(monkeypatch):
    monkeypatch.setenv("RATE_LIMIT_PER_MIN", "1")
    install_http(monkeypatch, lambda req, url, body: _FakeResp(gtx_response("번역")))
    main._rate.clear()
    first = client.post("/music/translate-lyrics", json={"lines": ["one"], "title": "RL1"})
    assert first.status_code == 200
    second = client.post("/music/translate-lyrics", json={"lines": ["two"], "title": "RL2"})
    assert second.status_code == 429
    assert second.json()["error"] == "rate_limited"
    assert second.headers.get("access-control-allow-origin") == "*"
    main._rate.clear()


# ---------------------------------------------------------------- 한글 발음(pronunciations)


def test_translate_english_returns_hangul_pronunciation_and_korean_translation(monkeypatch):
    monkeypatch.setenv("GROQ_API_KEY", "gsk_test_key")
    captured = {}

    def handler(req, url, body):
        captured["system"] = body["messages"][0]["content"]
        sent = json.loads(body["messages"][1]["content"])["lines"]
        assert sent == ["Hello, it's me"]
        return _FakeResp(chat_lyrics_response(["안녕, 나야"], ["헬로, 잇츠 미"]))

    calls = install_http(monkeypatch, handler)
    # 기존 클라이언트처럼 lines만 보낸다(include_pronunciation 미지정 → 기본 true)
    resp = client.post("/music/translate-lyrics", json={"lines": ["Hello, it's me", "", "  "]})
    assert resp.status_code == 200
    body = resp.json()
    assert body["ok"] is True
    assert body["provider"] == "groq"
    assert body["cached"] is False
    assert body["translations"] == ["안녕, 나야", "", ""]
    assert body["pronunciations"] == ["헬로, 잇츠 미", "", ""]
    assert body["lang"] == "en"
    # 프롬프트가 영어·일본어와 한글 발음, JSON 객체 형식을 요구한다
    assert "English and Japanese" in captured["system"]
    assert "Hangul" in captured["system"]
    assert "pronunciations" in captured["system"]
    assert "translations" in captured["system"]
    assert len(calls) == 1


def test_translate_japanese_kanji_kana_returns_pronunciation(monkeypatch):
    monkeypatch.setenv("GROQ_API_KEY", "gsk_test_key")

    def handler(req, url, body):
        sent = json.loads(body["messages"][1]["content"])["lines"]
        assert sent == ["君の名は", "ありがとう", "カタカナ"]
        return _FakeResp(chat_lyrics_response(
            ["너의 이름은", "고마워", "가타카나"],
            ["키미노 나와", "아리가토", "가타카나"]))

    install_http(monkeypatch, handler)
    lines = ["君の名は", "ありがとう", "カタカナ"]
    resp = client.post("/music/translate-lyrics", json={"lines": lines, "title": "君の名は"})
    assert resp.status_code == 200
    body = resp.json()
    assert body["provider"] == "groq"
    assert body["lang"] == "ja"
    assert body["translations"] == ["너의 이름은", "고마워", "가타카나"]
    assert body["pronunciations"] == ["키미노 나와", "아리가토", "가타카나"]

    # 한자만 있는 일본어 줄도 한국어 전용으로 오인하지 않고 LLM에 보낸다
    assert main._mx_detect_lang(["東京"]) == "ja"
    assert main._mx_line_needs_llm("東京") is True


def test_translate_blank_korean_only_and_instrumental_lines_stay_empty(monkeypatch):
    monkeypatch.setenv("GROQ_API_KEY", "gsk_test_key")
    delivered = []

    def handler(req, url, body):
        sent = json.loads(body["messages"][1]["content"])["lines"]
        delivered.append(sent)
        return _FakeResp(chat_lyrics_response(["안녕, 나야"], ["헬로, 잇츠 미"]))

    calls = install_http(monkeypatch, handler)
    lines = ["사랑해", "", "   ", "♪", "[Instrumental]", "Hello, it's me"]
    resp = client.post("/music/translate-lyrics", json={"lines": lines, "title": "Mixed"})
    assert resp.status_code == 200
    body = resp.json()
    assert body["provider"] == "groq"
    assert body["translations"] == ["", "", "", "", "", "안녕, 나야"]
    assert body["pronunciations"] == ["", "", "", "", "", "헬로, 잇츠 미"]
    assert delivered == [["Hello, it's me"]]  # 한국어 전용·빈 줄·간주 줄은 LLM에 보내지 않는다
    assert len(calls) == 1

    assert main._mx_is_korean_only("사랑해") is True
    assert main._mx_is_korean_only("사랑해 Hello") is False
    assert main._mx_is_korean_only("君の名は") is False
    assert main._mx_is_instrumental("♪") is True
    assert main._mx_is_instrumental("[Instrumental]") is True
    assert main._mx_is_instrumental("Hello") is False


def test_translate_korean_only_song_needs_no_upstream(monkeypatch):
    calls = install_http(monkeypatch, lambda req, url, body: _FakeResp(gtx_response("x")))
    resp = client.post("/music/translate-lyrics", json={"lines": ["사랑해", "", "보고 싶어"]})
    assert resp.status_code == 200
    body = resp.json()
    assert body["provider"] == "empty"
    assert body["lang"] == "ko"
    assert body["translations"] == ["", "", ""]
    assert body["pronunciations"] == ["", "", ""]
    assert calls == []


def test_translate_backward_compat_minimal_request_mixed_english_japanese(monkeypatch):
    monkeypatch.setenv("GROQ_API_KEY", "gsk_test_key")

    def handler(req, url, body):
        sent = json.loads(body["messages"][1]["content"])["lines"]
        assert sent == ["Hello, it's me", "君の名は"]
        return _FakeResp(chat_lyrics_response(
            ["안녕, 나야", "너의 이름은"], ["헬로, 잇츠 미", "키미노 나와"]))

    install_http(monkeypatch, handler)
    # 새 필드 없이 예전 요청 모양 그대로 → 응답에 pronunciations가 기본 포함된다
    resp = client.post("/music/translate-lyrics", json={"lines": ["Hello, it's me", "君の名は", ""]})
    assert resp.status_code == 200
    body = resp.json()
    assert body["ok"] is True
    assert body["translations"] == ["안녕, 나야", "너의 이름은", ""]
    assert body["pronunciations"] == ["헬로, 잇츠 미", "키미노 나와", ""]
    assert body["lang"] == "mixed"
    assert body["cached"] is False
    assert body["provider"] == "groq"
    # 응답 길이는 입력 줄 수와 같다
    assert len(body["translations"]) == len(body["pronunciations"]) == 3


def test_translate_legacy_array_only_llm_response_fills_empty_pronunciations(monkeypatch):
    monkeypatch.setenv("GROQ_API_KEY", "gsk_test_key")
    install_http(monkeypatch, lambda req, url, body: _FakeResp(chat_response(["안녕", "잘 가"])))
    resp = client.post("/music/translate-lyrics", json={"lines": ["Hi", "Bye"], "title": "Legacy"})
    assert resp.status_code == 200
    body = resp.json()
    assert body["provider"] == "groq"
    assert body["translations"] == ["안녕", "잘 가"]
    assert body["pronunciations"] == ["", ""]  # 발음 배열이 없는 응답도 번역은 살린다


def test_translate_translations_only_dict_fills_empty_pronunciations(monkeypatch):
    monkeypatch.setenv("GROQ_API_KEY", "gsk_test_key")
    install_http(monkeypatch, lambda req, url, body: _FakeResp(chat_response({"translations": ["안녕"]})))
    resp = client.post("/music/translate-lyrics", json={"lines": ["Hi"], "title": "NoPron"})
    assert resp.status_code == 200
    body = resp.json()
    assert body["translations"] == ["안녕"]
    assert body["pronunciations"] == [""]


def test_translate_include_pronunciation_false_skips_pronunciation(monkeypatch):
    monkeypatch.setenv("GROQ_API_KEY", "gsk_test_key")
    prompts = []

    def handler(req, url, body):
        prompts.append(body["messages"][0]["content"])
        return _FakeResp(chat_lyrics_response(["안녕"], ["하이"]))

    install_http(monkeypatch, handler)
    resp = client.post("/music/translate-lyrics",
                       json={"lines": ["Hi"], "include_pronunciation": False, "title": "NoP"})
    assert resp.status_code == 200
    body = resp.json()
    assert body["ok"] is True
    assert body["translations"] == ["안녕"]
    assert "pronunciations" not in body
    assert prompts == [main.MUSIC_TRANSLATE_SYSTEM_PROMPT_ONLY]
    assert "pronunciations" not in prompts[0]

    # 같은 가사라도 발음 포함 요청은 별도 캐시 키로 계산한다
    resp2 = client.post("/music/translate-lyrics", json={"lines": ["Hi"], "title": "NoP"})
    assert resp2.status_code == 200
    assert resp2.json()["cached"] is False
    assert resp2.json()["pronunciations"] == ["하이"]
    assert len(prompts) == 2


def test_translate_pronunciation_cached_with_translation(monkeypatch):
    monkeypatch.setenv("GROQ_API_KEY", "gsk_test_key")
    counter = {"n": 0}

    def handler(req, url, body):
        counter["n"] += 1
        return _FakeResp(chat_lyrics_response(["너의 이름은"], ["키미노 나와"]))

    install_http(monkeypatch, handler)
    payload = {"lines": ["君の名は"], "title": "CachePron", "artist": "Singer"}
    first = client.post("/music/translate-lyrics", json=payload).json()
    assert first["cached"] is False
    assert first["pronunciations"] == ["키미노 나와"]
    second = client.post("/music/translate-lyrics", json=payload).json()
    assert second["cached"] is True
    assert second["translations"] == ["너의 이름은"]
    assert second["pronunciations"] == ["키미노 나와"]
    assert second["lang"] == "ja"
    assert counter["n"] == 1


def test_translate_google_fallback_leaves_pronunciations_empty(monkeypatch):
    def handler(req, url, body):
        assert is_google(url)
        return _FakeResp(gtx_response("안녕"))

    install_http(monkeypatch, handler)
    resp = client.post("/music/translate-lyrics", json={"lines": ["Hello"], "title": "GFallback"})
    assert resp.status_code == 200
    body = resp.json()
    assert body["provider"] == "google"
    assert body["translations"] == ["안녕"]
    assert body["pronunciations"] == [""]


def test_parse_lyrics_json_variants():
    # 새 객체 형식 (코드 펜스·앞뒤 설명 포함)
    fenced = "Here you go:\n```json\n" + json.dumps(
        {"translations": ["안녕", ""], "pronunciations": ["헬로", ""]}, ensure_ascii=False) + "\n```"
    assert main._mx_parse_lyrics_json(fenced) == (["안녕", ""], ["헬로", ""])
    # 구 배열 형식 → translations만
    assert main._mx_parse_lyrics_json('["안녕", "잘 가"]') == (["안녕", "잘 가"], None)
    # 키 이름 변형·null 항목
    assert main._mx_parse_lyrics_json(
        '{"translation": ["안녕", null], "pronunciation": ["헬로", null]}') == (["안녕", ""], ["헬로", ""])
    # 번역만 있는 형식
    assert main._mx_parse_lyrics_json('{"translations": ["안녕"]}') == (["안녕"], None)
    # 기존 헬퍼(배열 꺼내기)는 그대로 동작
    assert main._mx_parse_translation_array('{"translations": ["안녕"]}') == ["안녕"]
    with pytest.raises(ValueError):
        main._mx_parse_lyrics_json("no json here")
    with pytest.raises(ValueError):
        main._mx_parse_lyrics_json('{"nothing": []}')
    with pytest.raises(ValueError):
        main._mx_parse_lyrics_json('["ok", 3]')


# ---------------------------------------------------------------- 기존 기능 회귀


def test_existing_endpoints_still_ok():
    assert client.get("/healthz").status_code == 200
    assert client.get("/api/chat/feed").status_code == 401

"""Spotify OAuth PKCE 콜백 페이지(/spotify/callback) 단위 테스트.

실행: pytest -q tests/test_spotify_callback.py
"""

import os
import sys
import tempfile

os.environ.setdefault("RELAY_SHARED_KEY", "test-shared-key")
os.environ.setdefault("GOOGLE_CLIENT_ID", "test-client-id")
os.environ.setdefault("ALLOWED_EMAILS", "boss@example.com")
os.environ.setdefault("RATE_LIMIT_PER_MIN", "10000")
os.environ["STATE_PATH"] = os.path.join(tempfile.mkdtemp(), "state.json")
os.environ.pop("DATABASE_URL", None)

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))

import main  # noqa: E402
import pytest  # noqa: E402
from fastapi.testclient import TestClient  # noqa: E402

client = TestClient(main.app)
URL = "/spotify/callback"


def _assert_html_headers(resp):
    assert resp.status_code == 200
    assert resp.headers["content-type"] == "text/html; charset=utf-8"
    assert "no-store" in resp.headers["cache-control"]


# ---------------------------------------------------------------- code

def test_code_success_page():
    resp = client.get(URL, params={"code": "AQD-abc123_XYZ"})
    _assert_html_headers(resp)
    body = resp.text
    assert "Spotify 인증 완료!" in body
    # 받은 code 값이 화면에 그대로 보인다
    assert "AQD-abc123_XYZ" in body
    # 큰 복사 버튼과 안내 문구
    assert "인증 코드 복사" in body
    assert "Even Music Lyrics 앱으로 돌아가" in body
    assert "간편 입력란" in body
    assert "직접 적용" in body
    # 클립보드 복사: navigator.clipboard.writeText + textarea 폴백
    assert "navigator.clipboard.writeText" in body
    assert "textarea" in body
    assert "document.execCommand('copy')" in body


def test_code_page_is_mobile_friendly():
    resp = client.get(URL, params={"code": "TEST123"})
    body = resp.text
    assert '<meta name="viewport"' in body
    assert "width=device-width" in body
    assert "charset=\"utf-8\"" in body.lower() or 'charset="utf-8"' in body


def test_code_page_has_no_cache_and_no_store():
    resp = client.get(URL, params={"code": "TEST123"})
    assert resp.headers.get("pragma") is None or "no-cache" in resp.headers.get("pragma", "")
    assert resp.headers["cache-control"] == "no-store"


# ---------------------------------------------------------------- error

def test_error_page_shows_reason_and_retry():
    resp = client.get(URL, params={"error": "access_denied"})
    _assert_html_headers(resp)
    body = resp.text
    assert "access_denied" in body
    assert "실패" in body
    assert "다시 시도" in body
    # 코드 복사 UI는 나오지 않는다
    assert "copyBtn" not in body
    assert "인증 코드 복사" not in body


# ---------------------------------------------------------------- 빈 요청

def test_empty_request_shows_waiting_page():
    resp = client.get(URL)
    _assert_html_headers(resp)
    body = resp.text
    assert "Spotify 인증 대기 중" in body
    assert "아직 인증 코드가 도착하지 않았습니다" in body
    assert "copyBtn" not in body
    assert "Spotify 인증 완료!" not in body


def test_empty_param_values_treated_as_empty():
    resp = client.get(URL + "?code=&error=")
    _assert_html_headers(resp)
    assert "Spotify 인증 대기 중" in resp.text
    assert "copyBtn" not in resp.text


# ---------------------------------------------------------------- XSS 이스케이프

XSS_CODE = '<script>alert("xss")</script>&\'"><img src=x onerror=alert(1)>'
XSS_ESC_CODE = (
    "&lt;script&gt;alert(&quot;xss&quot;)&lt;/script&gt;&amp;&#x27;&quot;&gt;"
    "&lt;img src=x onerror=alert(1)&gt;"
)


def test_code_is_html_escaped():
    resp = client.get(URL, params={"code": XSS_CODE})
    _assert_html_headers(resp)
    body = resp.text
    # 원본 태그가 그대로 HTML로 들어가면 안 된다
    assert "<script>alert" not in body
    assert "<img src=x" not in body
    # 이스케이프된 값이 화면에 표시된다
    assert XSS_ESC_CODE in body


def test_code_with_script_close_cannot_break_out():
    payload = "</textarea><script>alert(1)</script>"
    resp = client.get(URL, params={"code": payload})
    body = resp.text
    assert "</textarea><script>alert(1)</script>" not in body
    assert "&lt;/textarea&gt;&lt;script&gt;alert(1)&lt;/script&gt;" in body
    # textarea는 화면에 하나만, 스크립트 블록은 복사 스크립트 하나만
    assert body.count("<textarea") == 1
    assert body.count("<script>") == 1


def test_error_is_html_escaped():
    payload = '<script>alert("err")</script>'
    resp = client.get(URL, params={"error": payload})
    _assert_html_headers(resp)
    body = resp.text
    assert "<script>alert(\"err\")</script>" not in body
    assert "&lt;script&gt;alert(&quot;err&quot;)&lt;/script&gt;" in body


def test_error_with_markup_cannot_break_out():
    payload = "</div><img src=x onerror=alert(1)>"
    resp = client.get(URL, params={"error": payload})
    body = resp.text
    assert "<img src=x" not in body
    assert "&lt;/div&gt;&lt;img src=x onerror=alert(1)&gt;" in body


# ---------------------------------------------------------------- 기존 엔드포인트 보존

@pytest.mark.parametrize("path", ["/healthz", "/even-widget", "/even-outing-widget",
                                  "/rokid/board", "/music/developer-token"])
def test_existing_endpoints_still_registered(path):
    paths = {getattr(r, "path", None) for r in main.app.routes}
    assert path in paths


def test_existing_healthz_still_responds():
    resp = client.get("/healthz")
    assert resp.status_code == 200

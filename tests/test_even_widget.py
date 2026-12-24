"""Even G2 대시보드 Widget(/even-widget) 단위 테스트.

실행: pytest -q tests/test_even_widget.py
"""

import json
import os
import sys
import tempfile
from datetime import datetime, timezone
from zoneinfo import ZoneInfo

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
KST = ZoneInfo("Asia/Seoul")


def sample_feed():
    return {
        "date": "2026-12-24",
        "weekday": "목",
        "items": [
            {"title": f"기사 {i} 제목", "summary": f"기사 {i} 요약", "comment": f"기사 {i} 논평"}
            for i in range(1, 6)
        ],
    }


@pytest.fixture(autouse=True)
def reset_widget_cache():
    main._even_widget_cache["feed"] = None
    main._even_widget_cache["fetched_at"] = 0.0
    main._even_widget_lock = main.threading.Lock()
    yield
    main._even_widget_cache["feed"] = None
    main._even_widget_cache["fetched_at"] = 0.0


def test_rotation_every_minute_and_offset():
    feed = sample_feed()
    now_kst = datetime(2026, 12, 24, 20, 35, tzinfo=KST)
    base_ts = 60 * 1000  # 분 경계
    indexes = []
    for minute in range(6):
        resp = main._ew_build_response(feed, now_kst, base_ts + minute * 60)
        indexes.append(resp["index"])
        assert resp["headline"] == f"기사 {minute % 5 + 1} 제목"
    assert indexes == ["1/5", "2/5", "3/5", "4/5", "5/5", "1/5"]

    # 같은 분 안에서는 기사가 바뀌지 않는다
    same = main._ew_build_response(feed, now_kst, base_ts + 59)
    assert same["index"] == "1/5"

    # offset은 회전 시작점을 옮긴다 (테스트 편의용)
    off0 = main._ew_build_response(feed, now_kst, base_ts, offset=0)
    off1 = main._ew_build_response(feed, now_kst, base_ts, offset=1)
    assert off0["index"] == "1/5" and off1["index"] == "2/5"
    assert off1["headline"] == "기사 2 제목"
    wrap = main._ew_build_response(feed, now_kst, base_ts, offset=5)
    assert wrap["index"] == "1/5"


def test_kst_time_and_date_label():
    now_kst = datetime(2026, 12, 24, 20, 35, tzinfo=KST)
    resp = main._ew_build_response(sample_feed(), now_kst, 0)
    assert resp["date"] == "12월 24일 (목)"
    assert resp["time"] == "20:35"

    # news.json에 날짜가 없거나 이상하면 KST 현재 날짜로 폴백
    fallback = main._ew_build_response(None, now_kst, 0)
    assert fallback["date"] == "12월 24일 (목)"
    assert fallback["time"] == "20:35"

    # _ew_kst_now는 실제 KST(UTC+9) 시각
    now = main._ew_kst_now()
    assert now.utcoffset().total_seconds() == 9 * 3600
    delta = abs(now - datetime.now(timezone.utc))
    assert delta.total_seconds() < 5


def test_cache_ttl_and_stale_fallback(monkeypatch):
    calls = {"n": 0}
    feed = sample_feed()

    def fake_fetch():
        calls["n"] += 1
        return feed

    monkeypatch.setattr(main, "_ew_fetch_feed", fake_fetch)
    t0 = 1_000_000.0
    assert main._ew_get_feed(t0) is feed
    assert calls["n"] == 1

    # 5분 안에는 캐시 사용 (재요청 없음)
    assert main._ew_get_feed(t0 + 299) is feed
    assert calls["n"] == 1

    # 5분이 지나면 재요청
    assert main._ew_get_feed(t0 + 300) is feed
    assert calls["n"] == 2

    # 재요청 실패 시 이전 캐시 유지
    def failing_fetch():
        calls["n"] += 1
        raise OSError("network down")

    monkeypatch.setattr(main, "_ew_fetch_feed", failing_fetch)
    assert main._ew_get_feed(t0 + 601) is feed
    assert calls["n"] == 3
    assert main._even_widget_cache["feed"] is feed


def test_default_response_without_cache():
    now_kst = datetime(2026, 12, 24, 20, 35, tzinfo=KST)
    resp = main._ew_build_response(None, now_kst, 0)
    assert set(resp) == {"date", "time", "index", "headline", "summary", "comment"}
    assert resp["index"] == "1/1"
    assert resp["time"] == "20:35"
    assert all(isinstance(v, str) and v for v in resp.values())


def test_utf8_and_container_limits():
    long_item = {
        "title": "트럼프 '칩법 거부권' 시사…美·中 휴전 6개월 연장, 뉴욕증시 반등 지속되며 반도체주 강세",
        "summary": "트럼프, 칩법에 '대규모 무역전쟁' 경고…거부권 시사. 미·중 휴전 6개월 연장, 뉴욕증시 반등(SOX +1.75%). 중국은 희토류 제한 검토.",
        "comment": "'포켓 거부권'으로 시간 벌기 모양새. 휴전은 안도지만 칩법·희토류는 남은 뇌관. 추가 협상까지 긴 시간이 남아 있다.",
    }
    feed = {"date": "2026-12-24", "weekday": "목", "items": [long_item]}
    now_kst = datetime(2026, 12, 24, 20, 35, tzinfo=KST)
    resp = main._ew_build_response(feed, now_kst, 0)

    # Card: headline(320×84), summary(320×84) / Expanded: headline(528×56), summary(528×84), comment(528×56)
    assert len(main._ew_wrap(resp["headline"], 320 / 20)) <= 84 // 28
    assert len(main._ew_wrap(resp["headline"], 528 / 20)) <= 56 // 28
    assert len(main._ew_wrap(resp["summary"], 320 / 20)) <= 84 // 28
    assert len(main._ew_wrap(resp["summary"], 528 / 20)) <= 84 // 28
    assert len(main._ew_wrap(resp["comment"], 528 / 20)) <= 56 // 28

    raw = json.dumps(resp, ensure_ascii=False).encode("utf-8")
    assert len(raw) <= 256 * 1024
    for key, value in resp.items():
        assert len(value.encode("utf-8")) <= 512, key  # 리프레시 content 상한

    # 깨진 UTF-8 없이 그대로 디코딩
    assert json.loads(raw.decode("utf-8")) == resp


def test_endpoint_http(monkeypatch):
    feed = sample_feed()
    monkeypatch.setattr(main, "_ew_fetch_feed", lambda: feed)
    resp = client.get("/even-widget")
    assert resp.status_code == 200
    assert resp.headers.get("cache-control") == "no-store"
    body = resp.json()
    assert set(body) == {"date", "time", "index", "headline", "summary", "comment"}
    assert body["index"] in {"1/5", "2/5", "3/5", "4/5", "5/5"}

    other = client.get("/even-widget", params={"offset": 1})
    assert other.status_code == 200
    body2 = other.json()
    assert body2["index"] != body["index"]
    expected = (int(body["index"].split("/")[0]) % 5) + 1
    assert body2["index"] == f"{expected}/5"

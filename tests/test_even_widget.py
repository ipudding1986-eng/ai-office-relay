"""Even G2 대시보드 Widget(/even-widget) 단위 테스트.

실행: pytest -q tests/test_even_widget.py
"""

import json
import os
import re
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

# widget/layout.json 실측 컨테이너 (폰트 20px · 줄높이 28px)
CARD_COLS = 320 / 20    # 16
EXP_COLS = 528 / 20     # 26.4


def _norm(text):
    """공백 차이를 무시하고 글자 순서만 비교하기 위한 정규화."""
    return re.sub(r"\s+", "", text or "")


def sample_feed():
    return {
        "date": "2026-12-24",
        "weekday": "목",
        "items": [
            {"title": f"기사 {i} 제목", "summary": f"기사 {i} 요약", "comment": f"기사 {i} 논평"}
            for i in range(1, 6)
        ],
    }


def split_feed():
    """긴 제목·요약·논평을 가진 실제 피드와 비슷한 5건 (일부는 2~3슬라이드로 나뉜다)."""
    items = [
        {
            "title": "내년 HBM '엔비디아 비중' 43%로…삼성, HBM4E 승부",
            "summary": '옴디아 "엔비디아 HBM 비중 내년 43%", 삼성 HBM4E 양산 공세. 트렌드포스 "삼성 매출 1위 탈환".',
            "comment": "엔비디아 의존 줄고 AMD·ASIC 확대…HBM4E 주도권 싸움.",
        },
        {
            "title": "삼성·SK하이닉스 4분기 영업익 231조…하루 2.5조",
            "summary": "하루 평균 2.5조 원. 삼성 128조·하이닉스 103.5조로 전년 대비 400~500%대 증가 전망. 다만 일부 증권사는 하향.",
            "comment": "메모리 가격 급등이 견인…컨센서스 하향·환율·스마트폰 부진은 변수.",
        },
        {
            "title": "자영업자 빚 1,100조 육박…0.25%p 오르면 이자 1.9조",
            "summary": "3분기 말 1,097조. 다중채무 58.6%, 저소득 연체율 2.15%로 10년 9개월 만에 최고. 0.25%p에 이자 1.9조.",
            "comment": "한미 금리 추가 인상 전망…취약 차주 이자 부담이 정책 변수.",
        },
        {
            "title": "내년 성장 3.7%·한미 금리 더 오른다…환율 1,300원대",
            "summary": "기관장 6명 성장률 3.4~4.0%. 기준금리 3.5~4.0%·미국 4.50~4.75%, 환율 1,325~1,330원.",
            "comment": "반도체 호황 내년까지 한목소리…2028년 조정·고금리 내수 우려.",
        },
        {
            "title": '李 "AI는 필수생존도구…주권 AI 반드시 필요"',
            "summary": '모두아이 강조. "목숨줄을 타국 민간업체에 의존할 수 없다"…외국 무료 AI 차단·유료화 우려.',
            "comment": "'모두의 AI' 출시 앞두고 명분 강화…외산 의존·비용 논쟁 주목.",
        },
    ]
    return {"date": "2026-12-27", "weekday": "일", "items": items}


@pytest.fixture(autouse=True)
def reset_widget_cache():
    main._even_widget_cache["feed"] = None
    main._even_widget_cache["fetched_at"] = 0.0
    main._even_widget_lock = main.threading.Lock()
    yield
    main._even_widget_cache["feed"] = None
    main._even_widget_cache["fetched_at"] = 0.0


def _article_slides(feed, idx):
    return [s for s in main._ew_build_slides(feed) if s["article"] == idx]


def _assert_slide_fits(slide):
    """Card(352×288)와 Expanded(576×288) 어느 컨테이너에서도 잘리지 않는지 확인."""
    # 실제 컨테이너 폭: Card headline 3줄 · summary 3줄 / Expanded headline 2줄 · summary 3줄 · comment 2줄
    assert len(main._ew_wrap(slide["headline"], CARD_COLS)) <= 3
    assert len(main._ew_wrap(slide["headline"], EXP_COLS)) <= 2
    if slide["summary"]:
        assert len(main._ew_wrap(slide["summary"], CARD_COLS)) <= 3
        assert len(main._ew_wrap(slide["summary"], EXP_COLS)) <= 3
    if slide["comment"]:
        assert len(main._ew_wrap(slide["comment"], EXP_COLS)) <= 2
    # 안전 여유(15·25컬럼)까지 지킨다
    assert main._ew_headline_fits(slide["headline"])
    if slide["summary"]:
        assert main._ew_summary_fits(slide["summary"])
    if slide["comment"]:
        assert main._ew_comment_fits(slide["comment"])
    # 리프레시 content 상한 512 UTF-8 바이트
    for field in ("headline", "summary", "comment"):
        assert len(slide[field].encode("utf-8")) <= 512, field


def _assert_title_delivered(slides, title):
    """제목이 슬라이드들의 headline으로 빠짐없이 전달되는지(반복되는 (계속) 접두 허용)."""
    target = _norm(title)
    pos = 0
    for slide in slides:
        headline = slide["headline"]
        if headline.startswith(main._EW_CONT_PREFIX):
            base = _norm(headline[len(main._EW_CONT_PREFIX):])
        else:
            base = _norm(headline)
        if pos < len(target) and target.startswith(base, pos):
            pos += len(base)  # 제목의 다음 조각
        else:
            # 제목을 다 읽은 뒤에는 제목(또는 조각)을 반복해 보여 줄 수 있다
            assert pos == len(target) and base and base in target
    assert pos == len(target)


def test_rotation_every_minute_and_offset():
    feed = sample_feed()
    now_kst = datetime(2026, 12, 24, 20, 35, tzinfo=KST)
    base_ts = 60 * 1000  # 분 경계
    indexes = []
    for minute in range(6):
        resp = main._ew_build_response(feed, now_kst, base_ts + minute * 60)
        indexes.append(resp["index"])
        assert resp["headline"] == f"기사 {minute % 5 + 1} 제목"
    # 짧은 기사는 슬라이드가 1개: 기사 번호/5·1/1
    assert indexes == [f"{i}/5·1/1" for i in (1, 2, 3, 4, 5, 1)]

    # 같은 분 안에서는 기사가 바뀌지 않는다
    same = main._ew_build_response(feed, now_kst, base_ts + 59)
    assert same["index"] == "1/5·1/1"

    # offset은 회전 시작점을 옮긴다 (테스트 편의용)
    off0 = main._ew_build_response(feed, now_kst, base_ts, offset=0)
    off1 = main._ew_build_response(feed, now_kst, base_ts, offset=1)
    assert off0["index"] == "1/5·1/1" and off1["index"] == "2/5·1/1"
    assert off1["headline"] == "기사 2 제목"
    wrap = main._ew_build_response(feed, now_kst, base_ts, offset=5)
    assert wrap["index"] == "1/5·1/1"
    # 음수 offset도 순환한다
    assert main._ew_build_response(feed, now_kst, base_ts, offset=-1)["index"] == "5/5·1/1"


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

    # 잘려 나가지 않고 여러 슬라이드에 전체 내용이 남는다
    slides = _article_slides(feed, 0)
    assert len(slides) >= 2
    for slide in slides:
        _assert_slide_fits(slide)
    body = " ".join(slide["summary"] + " " + slide["comment"] for slide in slides)
    assert _norm(body) == _norm(long_item["summary"] + " " + long_item["comment"])


def test_split_slides_lossless_and_fit():
    """모든 기사의 요약·논평·제목이 슬라이드들에 빠짐없이, 컨테이너 안에 들어가게 나뉘는지."""
    feed = split_feed()
    slides = main._ew_build_slides(feed)
    total_items = len(feed["items"])
    assert len(slides) > total_items  # 긴 기사들이 여러 슬라이드로 나뉜다

    by_article = {}
    for slide in slides:
        by_article.setdefault(slide["article"], []).append(slide)
    assert set(by_article) == set(range(total_items))

    for idx, item in enumerate(feed["items"]):
        ss = by_article[idx]
        count = len(ss)
        assert [s["slide"] for s in ss] == list(range(count))
        assert [s["index"] for s in ss] == [
            f"{idx + 1}/{total_items}·{k + 1}/{count}" for k in range(count)
        ]
        for slide in ss:
            _assert_slide_fits(slide)
            assert slide["summary"] or slide["comment"]  # 빈 슬라이드 없음
            assert set(slide) == {
                "article", "slide", "slide_count", "index", "headline", "summary", "comment",
            }
        # 슬라이드를 순서대로 읽으면 요약 → 논평 원문이 글자 하나 빠짐없이 나온다
        body = " ".join(slide["summary"] + " " + slide["comment"] for slide in ss)
        assert _norm(body) == _norm(item["summary"] + " " + item["comment"])
        _assert_title_delivered(ss, item["title"])
        # 요약·논평을 합친 글자 수는 원문 그대로 (중복·누락 없음)
        assert len(_norm(body)) == len(_norm(item["summary"] + " " + item["comment"]))


def test_first_article_splits_into_two_pages_in_order():
    """첫 기사가 2슬라이드로 나뉘고, 요약 앞부분 → (계속) 요약 뒷부분·논평 순서로 나오는지."""
    feed = split_feed()
    ss = _article_slides(feed, 0)
    assert len(ss) == 2
    first, second = ss
    assert first["index"] == "1/5·1/2"
    assert second["index"] == "1/5·2/2"
    assert first["headline"] == feed["items"][0]["title"]
    assert second["headline"] == main._EW_CONT_PREFIX + feed["items"][0]["title"]
    # 1페이지: 요약 앞부분, 아직 논평 전
    summary = feed["items"][0]["summary"]
    assert first["summary"] and summary.startswith(first["summary"])
    assert first["comment"] == ""
    # 2페이지: 요약 뒷부분과 논평 전체
    assert first["summary"] + " " + second["summary"] == summary
    assert second["comment"] == feed["items"][0]["comment"]
    # 두 페이지 모두 Card·Expanded 안전폭 안
    _assert_slide_fits(first)
    _assert_slide_fits(second)


def test_offset_walks_every_slide_in_order_and_wraps():
    feed = split_feed()
    slides = main._ew_build_slides(feed)
    expected = [s["index"] for s in slides]
    total = len(expected)
    now_kst = datetime(2026, 12, 27, 8, 0, tzinfo=KST)
    base_ts = 60 * total  # 분 번호가 전체 슬라이드 수의 배수 → 회전 위치 0에서 시작

    # 1분마다 다음 슬라이드 → 마지막 슬라이드 뒤에는 1번 기사 1페이지로 순환
    indexes = [
        main._ew_build_response(feed, now_kst, base_ts + m * 60)["index"]
        for m in range(total + 2)
    ]
    assert indexes == expected + expected[:2]
    assert indexes[0] == "1/5·1/2" and indexes[1] == "1/5·2/2" and indexes[2] == "2/5·1/2"

    # 같은 분 안에서는 슬라이드가 바뀌지 않는다
    assert main._ew_build_response(feed, now_kst, base_ts + 59)["index"] == expected[0]

    # ?offset=N 은 그 슬라이드부터 시작한다 (전체 회전 호환)
    for off in range(total):
        assert main._ew_build_response(feed, now_kst, base_ts, offset=off)["index"] == expected[off]
    assert main._ew_build_response(feed, now_kst, base_ts, offset=total)["index"] == expected[0]

    # 응답의 나머지 필드도 그 슬라이드의 내용과 일치
    for off in range(total):
        resp = main._ew_build_response(feed, now_kst, base_ts, offset=off)
        slide = slides[off]
        assert resp["headline"] == slide["headline"]
        assert resp["summary"] == slide["summary"]
        assert resp["comment"] == slide["comment"]


def test_edge_cases_short_empty_and_overlong():
    long_comment = "기준금리 인상 여파가 가계 이자 부담으로 번지며 취약 차주 연체율이 빠르게 오르고 있다. " * 6
    long_title = "아주 길게 이어지는 특집 제목이 여러 줄을 넘어서도 잘리지 않고 이어서 보여야 한다 " * 5
    long_url = "https://example.com/" + "a" * 120
    feed = {
        "date": "2026-12-27",
        "weekday": "일",
        "items": [
            {"title": "짧은 기사", "summary": "한 줄 요약.", "comment": ""},
            {"title": "논평만 아주 긴 기사", "summary": "짧은 요약.", "comment": long_comment.strip()},
            {"title": long_title.strip(), "summary": "요약 " * 20, "comment": "논평 " * 25},
            {"title": "긴 주소", "summary": long_url, "comment": "주소 논평."},
            {"title": "요약 없는 기사", "summary": "", "comment": "논평만 있는 기사입니다."},
        ],
    }
    slides = main._ew_build_slides(feed)
    by_article = {}
    for slide in slides:
        by_article.setdefault(slide["article"], []).append(slide)

    # 짧은 기사는 1슬라이드, 논평이 비어도 그대로 (comment "")
    short = by_article[0]
    assert len(short) == 1
    assert short[0]["index"] == "1/5·1/1"
    assert (short[0]["summary"], short[0]["comment"]) == ("한 줄 요약.", "")

    # 긴 논평·긴 제목·긴 단어도 버리는 글자 없이 여러 슬라이드에 나뉜다
    for idx, item in enumerate(feed["items"]):
        ss = by_article[idx]
        for slide in ss:
            _assert_slide_fits(slide)
            assert slide["headline"]  # 슬라이드마다 제목(또는 이어지는 제목)은 반드시 있다
        assert ss[0]["summary"] or ss[0]["comment"]  # 첫 슬라이드에 본문이 있다
        body = " ".join(slide["summary"] + " " + slide["comment"] for slide in ss)
        assert _norm(body) == _norm(item["summary"] + " " + item["comment"])
        _assert_title_delivered(ss, item["title"])
    assert len(by_article[1]) >= 2   # 긴 논평 → 여러 슬라이드
    assert len(by_article[2]) >= 2   # 긴 제목·요약·논평 → 여러 슬라이드
    assert len(by_article[3]) >= 2   # 줄바꿈 없는 긴 단어 → 글자 단위 분할
    # 요약이 비면 논평이 Card에서도 보이게 summary 칸으로 나온다
    assert len(by_article[4]) == 1
    assert by_article[4][0]["summary"] == "논평만 있는 기사입니다."
    assert by_article[4][0]["comment"] == ""


def test_endpoint_http(monkeypatch):
    feed = split_feed()
    monkeypatch.setattr(main, "_ew_fetch_feed", lambda: feed)
    expected = [s["index"] for s in main._ew_build_slides(feed)]
    fixed_ts = 60 * len(expected) + 30  # 전체 슬라이드 수의 배수인 분 + 30초 → 같은 분 안
    monkeypatch.setattr(main.time, "time", lambda: fixed_ts)

    bodies = []
    for offset in range(3):
        resp = client.get("/even-widget", params={"offset": offset})
        assert resp.status_code == 200
        assert resp.headers.get("cache-control") == "no-store"
        body = resp.json()
        assert set(body) == {"date", "time", "index", "headline", "summary", "comment"}
        assert all(isinstance(v, str) for v in body.values())
        bodies.append(body)

    # offset=0 → 1번 기사 1/2, offset=1 → 1번 기사 2/2, offset=2 → 2번 기사 1/2
    assert [b["index"] for b in bodies] == expected[:3]
    assert bodies[0]["index"] == "1/5·1/2" and bodies[1]["index"] == "1/5·2/2"
    assert bodies[2]["index"] == "2/5·1/2"

    # offset 없이 부르면 회전 기준(현재 분) 슬라이드
    plain = client.get("/even-widget")
    assert plain.status_code == 200
    assert plain.json()["index"] in set(expected)

    # 1번 기사 두 슬라이드를 순서대로 이어 붙이면 원문 요약·논평 전체
    first_two = bodies[0]["summary"] + " " + bodies[0]["comment"] + " " + bodies[1]["summary"] + " " + bodies[1]["comment"]
    item = feed["items"][0]
    assert _norm(first_two) == _norm(item["summary"] + " " + item["comment"])

"""AI 비서실 릴레이 서버.

대표님(web)과 비서 10명(muse, pickle, rok, click, butjjang, bird, gemini, claude, gpt, nabdori)이 한 방에서 대화하는 중계 서버.
회의 방식은 자유 토론(free, 기본)과 순서제(round)를 지원한다.
자유 토론: 지시가 선택된 비서 전원에게 전달되고, 각 비서는 답하거나
패스할 수 있다. 지목(@졸리 등) 우선 전달, 연속 발언 차단, 합의·상한 종료.

- 에이전트 API(signal/pending/reply/claim/agent-feed/agent-message/conclusion): X-API-Key 헤더 인증 (RELAY_SHARED_KEY)
  conclusion은 회의 결론 카드(결정된 것/보류된 것/담당자/승인 필요 여부) 기록용.
  pending 응답에는 최근 대화 맥락(context, 최근 20개)이 함께 실린다.
  agent-message는 pending 없이 비서가 먼저 발언할 때 쓴다(대표님 초대 인사 등).
- 대시보드 API(send/feed/ack/extend/end/clear/summarize): Google 로그인 후 발급된 세션 토큰 인증
- 첨부 파일(upload/attachment): 사진 10MB·영상 50MB·일반 파일 20MB 상한.
  원본은 Neon Postgres attachments 테이블(bytea)에 영구 저장하고,
  대표님 세션·비서 API 키·첨부별 서명 토큰 중 하나로만 서빙한다.
  Render 디스크에는 저장하지 않는다(재배포 시 유실).
- 상태 저장: DATABASE_URL 있으면 Neon Postgres(영구), 없으면 JSON 파일 폴백
- 비밀값은 전부 환경변수. 코드·채팅에 평문 금지.
"""

import base64
import hashlib
import hmac
import html
import json
import os
import re
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
import uuid
from collections import OrderedDict, defaultdict, deque
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Literal, Optional, Union
from zoneinfo import ZoneInfo

import httpx
from fastapi import Depends, FastAPI, File, Header, HTTPException, Request, UploadFile
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import JSONResponse, Response
from pydantic import BaseModel, Field, model_validator
from starlette.concurrency import run_in_threadpool

AGENTS = ("muse", "pickle", "rok", "click", "butjjang", "bird", "gemini", "claude", "gpt", "nabdori")
NAMES = {"web": "대표님", "muse": "졸리", "pickle": "피클", "rok": "록비서",
         "click": "클릭", "butjjang": "붓짱", "bird": "버드", "gemini": "제미나이",
         "claude": "클로드", "gpt": "챗지피티", "nabdori": "납돌이"}
MAX_TURNS = 30
DEFAULT_TURNS = {"free": 12, "round": 8}
MAX_ITEMS = 1000
SESSION_TTL_SECONDS = 24 * 60 * 60
KST = timezone(timedelta(hours=9))

# 첨부 크기 상한 (무료 DB 0.5GB 보호)
MB = 1024 * 1024
ATTACHMENT_LIMITS = {"image": 10 * MB, "video": 50 * MB, "file": 20 * MB}
ATTACHMENT_TOTAL_LIMIT = 400 * MB  # 전체 첨부 합계 상한
MAX_ATTACHMENTS_PER_MESSAGE = 10

MENTION_PATTERNS = {
    "muse": re.compile(r"@(졸리|뮤즈|muse)\b", re.IGNORECASE),
    "pickle": re.compile(r"@(피클|pickle)\b", re.IGNORECASE),
    "rok": re.compile(r"@(록비서|rok)\b", re.IGNORECASE),
    "click": re.compile(r"@(클릭|click)\b", re.IGNORECASE),
    "butjjang": re.compile(r"@(붓짱|butjjang)\b", re.IGNORECASE),
    "bird": re.compile(r"@(버드|bird)\b", re.IGNORECASE),
    "gemini": re.compile(r"@(제미나이|gemini)\b", re.IGNORECASE),
    "claude": re.compile(r"@(클로드|claude)\b", re.IGNORECASE),
    "gpt": re.compile(r"@(챗지피티|gpt|chatgpt)\b", re.IGNORECASE),
    "nabdori": re.compile(r"@(납돌이|nabdori)\b", re.IGNORECASE),
}


def find_mentions(text: str) -> list[str]:
    return [a for a in AGENTS if MENTION_PATTERNS[a].search(text or "")]


def env(name: str, default: str = "") -> str:
    return os.environ.get(name, default).strip()


def allowed_emails() -> set[str]:
    return {e.strip().lower() for e in env("ALLOWED_EMAILS").split(",") if e.strip()}


def session_secret() -> bytes:
    secret = env("SESSION_SECRET") or env("RELAY_SHARED_KEY")
    return secret.encode()


def now_iso() -> str:
    return datetime.now(timezone.utc).isoformat()


# ---------------------------------------------------------------- 상태 저장

def _empty_state() -> dict:
    return {"items": [], "meetings": {}, "agendas": [],
            "cleared_before_seq": 0, "cleared_at": None, "next_seq": 1,
            "guide_downloads": {"total": 0, "days": {}}}


def _ensure_state(state: dict) -> dict:
    """기존 저장 데이터 마이그레이션. 원본은 보존하고 새 필드만 채운다."""
    state.setdefault("items", [])
    state.setdefault("meetings", {})
    state.setdefault("agendas", [])
    state.setdefault("cleared_before_seq", 0)
    state.setdefault("cleared_at", None)
    # 설치 가이드 PDF 다운로드 카운터(공개 집계). 기존 저장 데이터에는 없을 수 있다.
    downloads = state.setdefault("guide_downloads", {"total": 0, "days": {}})
    if not isinstance(downloads, dict):
        downloads = state["guide_downloads"] = {"total": 0, "days": {}}
    try:
        downloads["total"] = int(downloads.get("total") or 0)
    except (TypeError, ValueError):
        downloads["total"] = 0
    if not isinstance(downloads.get("days"), dict):
        downloads["days"] = {}
    next_seq = state.get("next_seq") or 1
    for idx, item in enumerate(state["items"], start=1):
        item.setdefault("seq", idx)
        item.setdefault("display_seq", item["seq"])
        item.setdefault("reply_to", None)
        item.setdefault("reply_quote", None)
        item.setdefault("agenda_id", None)
        item.setdefault("attachments", [])
        next_seq = max(next_seq, item["display_seq"] + 1, item["seq"] + 1)
    state["next_seq"] = next_seq
    for agenda in state["agendas"]:
        agenda.setdefault("status", "waiting")
        agenda.setdefault("meeting_id", None)
        agenda.setdefault("invitees", [])
        # 목록에서 지우기(soft delete): 데이터는 보존하고 표시만 숨긴다
        agenda.setdefault("hidden", False)
        agenda.setdefault("hidden_at", None)
    return state


def _trim(state: dict) -> None:
    """상한 초과 시 오래된 done+acked부터 정리. pending은 절대 지우지 않는다."""
    items = state["items"]
    if len(items) > MAX_ITEMS:
        removable = [i for i in items if i["status"] == "done" and i.get("acked")]
        excess = len(items) - MAX_ITEMS
        drop_ids = {i["id"] for i in removable[:excess]}
        state["items"] = [i for i in items if i["id"] not in drop_ids]


class FileStore:
    """JSON 파일 원자적 저장 (DATABASE_URL 없을 때 폴백)."""

    backend = "file"

    def __init__(self, path: str):
        self.path = Path(path)
        self.lock = threading.Lock()
        self.state = _empty_state()
        if self.path.exists():
            try:
                self.state = json.loads(self.path.read_text(encoding="utf-8"))
            except (json.JSONDecodeError, OSError):
                self.state = _empty_state()
        _ensure_state(self.state)

    def save(self) -> None:
        _ensure_state(self.state)
        _trim(self.state)
        tmp = self.path.with_suffix(".tmp")
        tmp.parent.mkdir(parents=True, exist_ok=True)
        tmp.write_text(json.dumps(self.state, ensure_ascii=False), encoding="utf-8")
        tmp.replace(self.path)


class PostgresStore:
    """Neon Postgres 단일 행 JSONB 저장. 재배포·재시작해도 대화가 남는다.

    state(id=1, data jsonb, updated_at) 한 행에 전체 상태를 upsert한다.
    단일 인스턴스 전제: 프로세스 내 lock이 쓰기를 직렬화하고,
    upsert 자체가 원자적이라 중간 상태가 저장되지 않는다.
    """

    backend = "postgres"

    def __init__(self, database_url: str):
        import psycopg  # 지연 임포트: 파일 폴백 시 패키지 없어도 동작
        from psycopg.types.json import Jsonb

        self._psycopg = psycopg
        self._Jsonb = Jsonb
        self.url = database_url
        self.lock = threading.Lock()
        self.state = _empty_state()
        with self._connect() as conn:
            conn.execute(
                "CREATE TABLE IF NOT EXISTS state ("
                "id integer PRIMARY KEY, "
                "data jsonb NOT NULL, "
                "updated_at timestamptz NOT NULL DEFAULT now())"
            )
            row = conn.execute("SELECT data FROM state WHERE id = 1").fetchone()
            if row and isinstance(row[0], dict):
                self.state = row[0]
            _ensure_state(self.state)

    def _connect(self):
        return self._psycopg.connect(self.url, autocommit=True, connect_timeout=10)

    def save(self) -> None:
        _ensure_state(self.state)
        _trim(self.state)
        with self._connect() as conn:
            conn.execute(
                "INSERT INTO state (id, data, updated_at) VALUES (1, %s, now()) "
                "ON CONFLICT (id) DO UPDATE "
                "SET data = EXCLUDED.data, updated_at = now()",
                (self._Jsonb(self.state),),
            )


def make_store():
    database_url = env("DATABASE_URL")
    if database_url:
        try:
            return PostgresStore(database_url)
        except Exception as exc:  # 연결 실패 시 서비스 중단 대신 파일 폴백
            print(f"[경고] Postgres 연결 실패, 파일 저장으로 폴백: {exc}")
    return FileStore(env("STATE_PATH", "/tmp/ai-office-state.json"))


store = make_store()

# ---------------------------------------------------------------- 첨부 저장

def attachment_kind(content_type: str) -> str:
    if content_type.startswith("image/"):
        return "image"
    if content_type.startswith("video/"):
        return "video"
    return "file"


def attachment_token(attachment_id: str) -> str:
    """첨부별 서명 토큰. img/video 태그는 헤더를 못 실어 URL 토큰으로 인증한다."""
    return hmac.new(session_secret(), f"attachment:{attachment_id}".encode(),
                    hashlib.sha256).hexdigest()[:32]


def attachment_meta(row: dict) -> dict:
    return {
        "id": row["id"],
        "filename": row["filename"],
        "content_type": row["content_type"],
        "size": row["size"],
        "kind": attachment_kind(row["content_type"]),
        "url": f"/api/chat/attachment/{row['id']}?t={attachment_token(row['id'])}",
    }


class FileAttachments:
    """파일 폴백용 첨부 저장. STATE_PATH 옆 attachments.json에 base64로 둔다.

    운영(Neon)에서는 쓰지 않는다. 테스트와 로컬 실행 전용.
    """

    def __init__(self, path: str):
        self.path = Path(path)
        self.lock = threading.Lock()
        self.rows: dict[str, dict] = {}
        if self.path.exists():
            try:
                self.rows = json.loads(self.path.read_text(encoding="utf-8"))
            except (json.JSONDecodeError, OSError):
                self.rows = {}

    def _save(self) -> None:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        tmp = self.path.with_suffix(".tmp")
        tmp.write_text(json.dumps(self.rows, ensure_ascii=False),
                       encoding="utf-8")
        tmp.replace(self.path)

    def put(self, row: dict, data: bytes) -> None:
        with self.lock:
            self.rows[row["id"]] = {**row, "data": base64.b64encode(data).decode()}
            self._save()

    def get(self, attachment_id: str) -> Optional[tuple[dict, bytes]]:
        row = self.rows.get(attachment_id)
        if row is None:
            return None
        meta = {k: row[k] for k in
                ("id", "filename", "content_type", "size", "created_at",
                 "uploaded_by")}
        return meta, base64.b64decode(row["data"])

    def meta(self, attachment_id: str) -> Optional[dict]:
        row = self.rows.get(attachment_id)
        if row is None:
            return None
        return {k: row[k] for k in
                ("id", "filename", "content_type", "size", "created_at",
                 "uploaded_by")}

    def total_size(self) -> int:
        return sum(r["size"] for r in self.rows.values())

    def delete(self, attachment_id: str) -> bool:
        with self.lock:
            if attachment_id not in self.rows:
                return False
            del self.rows[attachment_id]
            self._save()
            return True


class PostgresAttachments:
    """Neon Postgres attachments 테이블. 원본 바이너리(bytea) 영구 저장."""

    def __init__(self, database_url: str):
        import psycopg

        self._psycopg = psycopg
        self.url = database_url
        with self._connect() as conn:
            conn.execute(
                "CREATE TABLE IF NOT EXISTS attachments ("
                "id text PRIMARY KEY, "
                "filename text NOT NULL, "
                "content_type text NOT NULL, "
                "size bigint NOT NULL, "
                "data bytea NOT NULL, "
                "uploaded_by text NOT NULL DEFAULT '', "
                "created_at timestamptz NOT NULL DEFAULT now())"
            )

    def _connect(self):
        return self._psycopg.connect(self.url, autocommit=True, connect_timeout=10)

    def put(self, row: dict, data: bytes) -> None:
        with self._connect() as conn:
            conn.execute(
                "INSERT INTO attachments "
                "(id, filename, content_type, size, data, uploaded_by) "
                "VALUES (%s, %s, %s, %s, %s, %s)",
                (row["id"], row["filename"], row["content_type"],
                 row["size"], data, row["uploaded_by"]),
            )

    def get(self, attachment_id: str) -> Optional[tuple[dict, bytes]]:
        with self._connect() as conn:
            found = conn.execute(
                "SELECT id, filename, content_type, size, data, uploaded_by, "
                "created_at FROM attachments WHERE id = %s",
                (attachment_id,),
            ).fetchone()
        if found is None:
            return None
        meta = {"id": found[0], "filename": found[1],
                "content_type": found[2], "size": found[3],
                "uploaded_by": found[5],
                "created_at": found[6].isoformat() if found[6] else None}
        return meta, bytes(found[4])

    def meta(self, attachment_id: str) -> Optional[dict]:
        with self._connect() as conn:
            found = conn.execute(
                "SELECT id, filename, content_type, size, uploaded_by, "
                "created_at FROM attachments WHERE id = %s",
                (attachment_id,),
            ).fetchone()
        if found is None:
            return None
        return {"id": found[0], "filename": found[1],
                "content_type": found[2], "size": found[3],
                "uploaded_by": found[4],
                "created_at": found[5].isoformat() if found[5] else None}

    def total_size(self) -> int:
        with self._connect() as conn:
            row = conn.execute(
                "SELECT COALESCE(SUM(size), 0) FROM attachments").fetchone()
        return int(row[0]) if row else 0

    def delete(self, attachment_id: str) -> bool:
        with self._connect() as conn:
            cur = conn.execute(
                "DELETE FROM attachments WHERE id = %s", (attachment_id,))
            return cur.rowcount > 0


def make_attachments():
    if isinstance(store, PostgresStore):
        try:
            return PostgresAttachments(store.url)
        except Exception as exc:
            print(f"[경고] 첨부 테이블 초기화 실패, 파일 저장으로 폴백: {exc}")
    state_path = Path(env("STATE_PATH", "/tmp/ai-office-state.json"))
    return FileAttachments(str(state_path.with_name("attachments.json")))


attachments_store = make_attachments()


def resolve_attachments(ids: list[str]) -> list[dict]:
    """첨부 id 목록 검증 후 메타데이터로 변환. 없는 id는 404."""
    if len(ids) > MAX_ATTACHMENTS_PER_MESSAGE:
        raise HTTPException(
            status_code=422,
            detail=f"첨부는 메시지당 최대 {MAX_ATTACHMENTS_PER_MESSAGE}개까지입니다")
    resolved = []
    for attachment_id in ids:
        row = attachments_store.meta(attachment_id)
        if row is None:
            raise HTTPException(status_code=404,
                                detail="첨부 파일을 찾을 수 없음")
        resolved.append(attachment_meta(row))
    return resolved


def attachment_context(metas: list[dict]) -> str:
    if not metas:
        return ""
    lines = []
    for m in metas:
        kb = max(1, round(m["size"] / 1024))
        lines.append(f"[첨부] {m['filename']} ({m['kind']}, {kb}KB) {m['url']}")
    return "\n" + "\n".join(lines)

# ---------------------------------------------------------------- 요청 제한

_rate: dict[str, deque] = defaultdict(deque)
_rate_lock = threading.Lock()


def rate_limit(request: Request) -> None:
    limit = int(env("RATE_LIMIT_PER_MIN", "120"))
    key = f"{request.client.host if request.client else '?'}:{request.url.path}"
    now = time.time()
    with _rate_lock:
        bucket = _rate[key]
        while bucket and bucket[0] <= now - 60:
            bucket.popleft()
        if len(bucket) >= limit:
            retry_after = max(1, int(bucket[0] + 60 - now))
            raise HTTPException(
                status_code=429,
                detail="요청 제한 초과",
                headers={"Retry-After": str(retry_after)},
            )
        bucket.append(now)


# ---------------------------------------------------------------- 인증

def require_api_key(x_api_key: str = Header(default="")) -> None:
    expected = env("RELAY_SHARED_KEY")
    if not expected or not hmac.compare_digest(x_api_key, expected):
        raise HTTPException(status_code=401, detail="API 키 인증 실패")


def make_session_token(email: str) -> str:
    payload = {"email": email, "exp": int(time.time()) + SESSION_TTL_SECONDS}
    body = base64.urlsafe_b64encode(json.dumps(payload).encode()).decode().rstrip("=")
    sig = hmac.new(session_secret(), body.encode(), hashlib.sha256).hexdigest()
    return f"{body}.{sig}"


def require_session(authorization: str = Header(default="")) -> str:
    if not authorization.startswith("Bearer "):
        raise HTTPException(status_code=401, detail="로그인이 필요합니다")
    token = authorization.removeprefix("Bearer ").strip()
    try:
        body, sig = token.rsplit(".", 1)
    except ValueError:
        raise HTTPException(status_code=401, detail="세션 토큰 형식 오류")
    expected = hmac.new(session_secret(), body.encode(), hashlib.sha256).hexdigest()
    if not hmac.compare_digest(sig, expected):
        raise HTTPException(status_code=401, detail="세션 토큰 검증 실패")
    try:
        payload = json.loads(base64.urlsafe_b64decode(body + "=" * (-len(body) % 4)))
    except (ValueError, json.JSONDecodeError):
        raise HTTPException(status_code=401, detail="세션 토큰 해석 실패")
    if payload.get("exp", 0) < time.time():
        raise HTTPException(status_code=401, detail="세션 만료")
    if payload.get("email", "").lower() not in allowed_emails():
        raise HTTPException(status_code=403, detail="허용되지 않은 계정")
    return payload["email"]


def require_session_or_api_key(
    authorization: str = Header(default=""),
    x_api_key: str = Header(default=""),
) -> str:
    expected = env("RELAY_SHARED_KEY")
    if expected and x_api_key and hmac.compare_digest(x_api_key, expected):
        return "agent"
    return require_session(authorization)


async def verify_google_token(id_token: str) -> dict:
    """Google tokeninfo 엔드포인트로 ID 토큰 검증. 테스트에서 monkeypatch 대상."""
    async with httpx.AsyncClient(timeout=10) as client:
        resp = await client.get(
            "https://oauth2.googleapis.com/tokeninfo", params={"id_token": id_token}
        )
    if resp.status_code != 200:
        raise HTTPException(status_code=401, detail="Google 토큰 검증 실패")
    return resp.json()


# ---------------------------------------------------------------- 스키마

class GoogleAuthIn(BaseModel):
    id_token: str


class SendIn(BaseModel):
    message: str = Field(default="", max_length=8000)
    attachments: list[str] = Field(default_factory=list,
                                   max_length=MAX_ATTACHMENTS_PER_MESSAGE)
    participants: list[Literal["muse", "pickle", "rok", "click", "butjjang", "bird", "gemini", "claude", "gpt", "nabdori"]] = Field(
        default=["muse", "pickle", "rok"], min_length=1
    )
    # free: 자유 토론(발언 수 상한), round: 순서제(턴 수)
    mode: Literal["free", "round"] = "free"
    meeting_turns: Optional[int] = Field(default=None, ge=1, le=MAX_TURNS)
    target: Optional[Literal["muse", "pickle", "rok", "click", "butjjang", "bird", "gemini", "claude", "gpt", "nabdori"]] = None
    # 진행 중 회의에 대표님이 끼어들 때 기존 meeting_id 지정
    meeting_id: Optional[str] = None
    # 말풍선 답글: 원본 메시지 id
    reply_to: Optional[str] = None
    # 회의 시작 시 선택한 안건 id
    agenda_id: Optional[str] = None

    @model_validator(mode="after")
    def _message_or_attachment(self):
        if not self.message.strip() and not self.attachments:
            raise ValueError("메시지 또는 첨부 파일이 필요합니다")
        return self


class ReplyIn(BaseModel):
    id: str
    reply: str = Field(default="", max_length=16000)
    reply_to: Optional[str] = None
    attachments: list[str] = Field(default_factory=list,
                                   max_length=MAX_ATTACHMENTS_PER_MESSAGE)
    consensus: bool = False
    # 자유 토론 패스: 할 말이 없으면 pass=true (reply 비워도 됨)
    pass_: bool = Field(default=False, alias="pass")

    model_config = {"populate_by_name": True}

    @model_validator(mode="after")
    def _reply_required_unless_pass(self):
        if not self.pass_ and not self.reply.strip() and not self.attachments:
            raise ValueError("패스(pass=true)가 아니면 reply가 필요합니다")
        return self


class ExtendIn(BaseModel):
    meeting_id: str
    add_turns: int = Field(default=4, ge=1, le=MAX_TURNS)


class EndIn(BaseModel):
    meeting_id: str


class ClaimIn(BaseModel):
    # meeting_id 또는 item_id 중 하나로 회의 특정
    meeting_id: Optional[str] = None
    item_id: Optional[str] = None
    source: Literal["muse", "pickle", "rok", "click", "butjjang", "bird", "gemini", "claude", "gpt", "nabdori"]


class AckIn(BaseModel):
    ids: list[str] = Field(default_factory=list)


class ConclusionIn(BaseModel):
    """회의 결론 카드. 회의 종료 시 담당 비서가 1장 고정한다."""
    meeting_id: Optional[str] = None
    source: Optional[Literal["muse", "pickle", "rok", "click", "butjjang", "bird", "gemini", "claude", "gpt", "nabdori"]] = None
    decided: list[str] = Field(default_factory=list, max_length=50)
    held: list[str] = Field(default_factory=list, max_length=50)
    owners: dict[str, str] = Field(default_factory=dict)
    approval_needed: Union[bool, str] = False


class AgentMessageIn(BaseModel):
    source: Literal["muse", "pickle", "rok", "click", "butjjang", "bird", "gemini", "claude", "gpt", "nabdori"]
    message: str = Field(default="", max_length=16000)
    reply_to: Optional[str] = None
    attachments: list[str] = Field(default_factory=list,
                                   max_length=MAX_ATTACHMENTS_PER_MESSAGE)


class AgendaIn(BaseModel):
    title: str = Field(min_length=1, max_length=300)
    # 안건으로 회의 시작 시 바로 초대할 비서들 (참가자로 켜지고 @지목 전달)
    invitees: list[Literal["muse", "pickle", "rok", "click", "butjjang", "bird", "gemini", "claude", "gpt", "nabdori"]] = Field(default_factory=list)


class AgendaStatusIn(BaseModel):
    id: str
    status: Literal["waiting", "active", "done"]


class AgendaDeleteIn(BaseModel):
    id: str


# ---------------------------------------------------------------- 앱

class _EvenOutingPreflightMiddleware:
    """공개 Even 아웃팅 엔드포인트의 CORS preflight(OPTIONS)를 CORSMiddleware보다 먼저 처리한다.

    기존 CORSMiddleware는 ALLOWED_ORIGINS 밖의 origin preflight를 400으로 끊는다.
    Even Hub WebView·GitHub Pages 등 어떤 origin에서도 음성 질의/위젯을 호출할 수 있도록
    이 두 경로만 * 로 연다(다른 API의 CORS 설정은 그대로 둔다).
    """

    _PATHS = {
        "/even-outing/voice-query": "POST, OPTIONS",
        "/even-outing-widget": "GET, OPTIONS",
        "/rokid/ask": "POST, OPTIONS",
        "/rokid/board": "GET, OPTIONS",
        "/music/developer-token": "GET, OPTIONS",
        "/music/translate-lyrics": "POST, OPTIONS",
    }

    def __init__(self, app):
        self.app = app

    async def __call__(self, scope, receive, send):
        if scope.get("type") == "http" and scope.get("method") == "OPTIONS":
            allow_methods = self._PATHS.get(scope.get("path") or "")
            if allow_methods:
                headers = [
                    (b"access-control-allow-origin", b"*"),
                    (b"access-control-allow-methods", allow_methods.encode("ascii")),
                    (b"access-control-allow-headers", b"Content-Type, X-Rokid-Key, Authorization"),
                    (b"access-control-max-age", b"600"),
                    (b"cache-control", b"no-store"),
                    (b"content-length", b"0"),
                ]
                await send({"type": "http.response.start", "status": 204, "headers": headers})
                await send({"type": "http.response.body", "body": b""})
                return
        await self.app(scope, receive, send)


app = FastAPI(title="AI 비서실 릴레이")

_origins = [o.strip() for o in env("ALLOWED_ORIGINS").split(",") if o.strip()]
app.add_middleware(
    CORSMiddleware,
    allow_origins=_origins or ["http://localhost:8000"],
    allow_methods=["GET", "POST", "DELETE"],
    allow_headers=["Authorization", "Content-Type", "X-API-Key"],
)
# 나중에 추가한 미들웨어가 바깥쪽 → 공개 아웃팅 preflight를 먼저 받는다.
app.add_middleware(_EvenOutingPreflightMiddleware)


def new_item(**kwargs) -> dict:
    _ensure_state(store.state)
    seq = store.state["next_seq"]
    store.state["next_seq"] = seq + 1
    item = {
        "id": uuid.uuid4().hex,
        "seq": seq,
        "display_seq": seq,
        "message": "",
        "source": "web",
        "kind": "chat",  # chat | summary (요약 카드) | conclusion (결론 카드)
        "status": "done",
        "reply": None,
        "passed": False,
        "mentioned": [],
        "mode": "free",
        "created_at": now_iso(),
        "replied_at": None,
        "acked": False,
        "meeting_id": None,
        "topic": None,
        "turn_index": None,
        "meeting_turns": None,
        "participants": [],
        "target": None,
        "conclusion": None,
        "reply_to": None,
        "reply_quote": None,
        "agenda_id": None,
        "attachments": [],
    }
    item.update(kwargs)
    return item


def find_item(item_id: Optional[str]) -> Optional[dict]:
    if not item_id:
        return None
    return next((i for i in store.state["items"] if i["id"] == item_id), None)


def item_text(item: dict) -> str:
    if item["source"] == "web":
        return item.get("message") or ""
    if item.get("kind") == "conclusion" and item.get("conclusion"):
        c = item["conclusion"]
        parts = []
        if c.get("decided"):
            parts.append("결정: " + "; ".join(c["decided"]))
        if c.get("held"):
            parts.append("보류: " + "; ".join(c["held"]))
        return " / ".join(parts)
    return item.get("reply") or item.get("message") or ""


def resolve_reply(reply_to: Optional[str]) -> tuple[Optional[str], Optional[dict]]:
    """reply_to 검증 + 인용 스냅샷. 원본이 화면에서 숨겨져도 인용은 남는다."""
    if not reply_to:
        return None, None
    original = find_item(reply_to)
    if original is None:
        raise HTTPException(status_code=404, detail="답글 원본 메시지를 찾을 수 없음")
    text = " ".join(item_text(original).split())
    quote = {
        "id": original["id"],
        "source": original["source"],
        "name": NAMES.get(original["source"], original["source"]),
        "text": text[:200] + ("…" if len(text) > 200 else ""),
    }
    return reply_to, quote


def quote_context(quote: Optional[dict]) -> str:
    if not quote:
        return ""
    return f"\n[답글 대상] {quote['name']}: {quote['text']}"


def is_visible(item: dict) -> bool:
    """화면 비우기 이후 표시 여부. 원본 삭제가 아니라 표시 기준선이다."""
    return item.get("display_seq", item.get("seq", 0)) >= store.state.get(
        "cleared_before_seq", 0)


def visible_items() -> list[dict]:
    _ensure_state(store.state)
    return [i for i in store.state["items"] if is_visible(i)]


def touch_display(item: dict) -> None:
    """비우기 전에 만들어진 pending이 비운 뒤 답변되면 화면에 보이게 한다."""
    _ensure_state(store.state)
    item["display_seq"] = store.state["next_seq"]
    store.state["next_seq"] += 1


def visible_agendas() -> list[dict]:
    """목록에 표시할 안건. 숨김(soft delete) 안건은 데이터만 보존한다."""
    _ensure_state(store.state)
    return [a for a in store.state["agendas"] if not a.get("hidden")]


def find_agenda(agenda_id: Optional[str]) -> Optional[dict]:
    if not agenda_id:
        return None
    _ensure_state(store.state)
    return next((a for a in store.state["agendas"]
                 if a["id"] == agenda_id and not a.get("hidden")), None)


def set_agenda_status(agenda: Optional[dict], status: str,
                      meeting_id: Optional[str] = None) -> None:
    if agenda is None:
        return
    agenda["status"] = status
    if meeting_id:
        agenda["meeting_id"] = meeting_id
    agenda["updated_at"] = now_iso()


def claim_wait_seconds() -> float:
    try:
        return float(env("CLAIM_WAIT_SECONDS", "60"))
    except ValueError:
        return 60.0


def queue_turn(meeting: dict, turn_index: int, message: str) -> dict:
    """순서제(round) 전용: 다음 차례 비서에게 턴 큐잉."""
    participants = meeting["participants"]
    assignee = participants[(turn_index - 1) % len(participants)]
    item = new_item(
        message=message,
        source=assignee,
        status="pending",
        mode="round",
        meeting_id=meeting["meeting_id"],
        topic=meeting["topic"],
        turn_index=turn_index,
        meeting_turns=meeting["meeting_turns"],
        participants=participants,
        target=meeting.get("target"),
        agenda_id=meeting.get("agenda_id"),
    )
    store.state["items"].append(item)
    return item


def has_pending(meeting_id: str, source: str) -> bool:
    return any(
        i["meeting_id"] == meeting_id
        and i["source"] == source
        and i["status"] == "pending"
        for i in store.state["items"]
    )


def queue_free(meeting: dict, message: str, mentioned: list[str]) -> list[dict]:
    """자유 토론: 선택된 비서 전원에게 전달 (이미 pending 있으면 지목만 갱신)."""
    created = []
    for agent in meeting["participants"]:
        if has_pending(meeting["meeting_id"], agent):
            if agent in mentioned:
                for i in store.state["items"]:
                    if (
                        i["meeting_id"] == meeting["meeting_id"]
                        and i["source"] == agent
                        and i["status"] == "pending"
                    ):
                        i["mentioned"] = sorted(set(i.get("mentioned", [])) | {agent})
            continue
        item = new_item(
            message=message,
            source=agent,
            status="pending",
            mode="free",
            mentioned=[agent] if agent in mentioned else [],
            meeting_id=meeting["meeting_id"],
            topic=meeting["topic"],
            turn_index=meeting.get("speech_count", 0) + 1,
            meeting_turns=meeting["meeting_turns"],
            participants=meeting["participants"],
            target=meeting.get("target"),
            agenda_id=meeting.get("agenda_id"),
        )
        store.state["items"].append(item)
        created.append(item)
    return created


def queue_mentioned(meeting: Optional[dict], mentioned: list[str],
                    prompt: str) -> list[dict]:
    """@지목 호출: 차례와 관계없이 지목받은 비서에게 pending 호출을 만든다.

    이미 pending이 있으면 새로 만들지 않고 지목 표시만 갱신한다.
    meeting이 None이면 회의 밖 단독 호출로 만든다.
    """
    created = []
    meeting_id = meeting["meeting_id"] if meeting else None
    for agent in mentioned:
        existing = [
            i for i in store.state["items"]
            if i["meeting_id"] == meeting_id
            and i["source"] == agent
            and i["status"] == "pending"
        ]
        if existing:
            for i in existing:
                i["mentioned"] = sorted(set(i.get("mentioned", [])) | {agent})
            continue
        item = new_item(
            message=prompt,
            source=agent,
            status="pending",
            mode=meeting.get("mode", "free") if meeting else "free",
            mentioned=[agent],
            meeting_id=meeting_id,
            topic=meeting["topic"] if meeting else None,
            turn_index=(meeting.get("speech_count", 0) + 1) if meeting else None,
            meeting_turns=meeting["meeting_turns"] if meeting else None,
            participants=meeting["participants"] if meeting else [agent],
            target=meeting.get("target") if meeting else None,
            agenda_id=meeting.get("agenda_id") if meeting else None,
        )
        store.state["items"].append(item)
        created.append(item)
    return created


def free_prompt(meeting: dict, context: str) -> str:
    return (
        f"[자유 토론 발언 {meeting.get('speech_count', 0)}/{meeting['meeting_turns']}] "
        f"주제: {meeting['topic']}\n{context}\n"
        "규칙: 할 말이 있으면 먼저 POST /api/chat/claim 으로 손을 드세요. "
        "발언권 큐 맨 앞이거나 지목(@비서)받았을 때 발언할 수 있습니다. "
        "할 말이 없으면 pass=true로 패스하세요. "
        "발언할 때는 직전 의견에 무엇을 보태는지와 결론 후보 한 줄을 함께 제시하세요. "
        "합의에 도달하면 consensus=true를 보내고, 회의 종료 후 결론 카드"
        "(POST /api/chat/conclusion)를 남기세요."
    )


def end_meeting(meeting: dict, consensus: bool = False) -> None:
    meeting["ended"] = True
    set_agenda_status(find_agenda(meeting.get("agenda_id")), "done",
                      meeting["meeting_id"])
    if consensus:
        meeting["consensus"] = True
    meeting["claim_queue"] = []
    # 남은 pending은 패스 처리로 정리
    for i in store.state["items"]:
        if i["meeting_id"] == meeting["meeting_id"] and i["status"] == "pending":
            i["status"] = "done"
            i["passed"] = True
            i["replied_at"] = now_iso()


APP_VERSION = "2026.12.16-mention-call+even-widget-split"


@app.get("/healthz")
def healthz():
    return {"ok": True, "storage": store.backend, "version": APP_VERSION}


# ---------------------------------------------------------------- Even G2 대시보드 위젯
# Even G2 Widget(1분 자동 회전)이 읽는 공개 GET 엔드포인트.
# 소스: GitHub Pages news.json — 5분 인메모리 캐시, 실패 시 이전 캐시 유지.
# 표준 라이브러리만 사용한다(urllib.request, zoneinfo, time, json).

EVEN_WIDGET_SOURCE_URL = "https://ipudding1986-eng.github.io/Even/news.json"
EVEN_WIDGET_CACHE_TTL = 300  # 5분
EVEN_WIDGET_FETCH_TIMEOUT = 10  # 초
EVEN_WIDGET_MAX_BYTES = 1024 * 1024

# Widget 컨테이너 기준 (widget/layout.json: Card 352×288 · Expanded 576×288,
# 폰트 20px · 줄높이 28px). headline은 Card 3줄·Expanded 2줄, summary는 3줄,
# comment는 Expanded 2줄이 상한이다.
_EW_FONT_PX = 20
_EW_CARD_TEXT_WIDTH = 320   # x=16, width=320
_EW_EXP_TEXT_WIDTH = 528    # x=24, width=528
_EW_WEEKDAYS = ("월", "화", "수", "목", "금", "토", "일")

_even_widget_cache: dict = {"feed": None, "fetched_at": 0.0}
_even_widget_lock = threading.Lock()


def _ew_is_wide(ch: str) -> bool:
    o = ord(ch)
    return (
        0x1100 <= o <= 0x115F or 0x2E80 <= o <= 0xA4CF or 0xAC00 <= o <= 0xD7A3
        or 0xF900 <= o <= 0xFAFF or 0xFE30 <= o <= 0xFE4F or 0xFF00 <= o <= 0xFF60
        or 0xFFE0 <= o <= 0xFFE6 or 0x2190 <= o <= 0x27BF or 0x2500 <= o <= 0x257F
        or 0x25A0 <= o <= 0x25FF
    )


def _ew_char_cols(ch: str) -> float:
    return 1.0 if _ew_is_wide(ch) else 0.55


def _ew_width(text: str) -> float:
    return sum(_ew_char_cols(c) for c in text)


def _ew_wrap(text: str, max_cols: float) -> list[str]:
    lines, cur, cur_w = [], "", 0.0
    for word in text.split(" "):
        add = _ew_width(word) + (0.55 if cur else 0.0)
        if cur_w + add <= max_cols:
            cur = (cur + " " + word) if cur else word
            cur_w += add
            continue
        if cur:
            lines.append(cur)
            cur, cur_w = "", 0.0
        for ch in word:
            cw = _ew_char_cols(ch)
            if cur_w + cw > max_cols:
                lines.append(cur)
                cur, cur_w = "", 0.0
            cur += ch
            cur_w += cw
    if cur:
        lines.append(cur)
    return lines or [""]


def _ew_fit(text: str, max_cols: float, max_lines: int) -> str:
    """컨테이너 컬럼/줄 수 안에 들어가도록 문장 경계 우선으로 다듬는다."""
    if len(_ew_wrap(text, max_cols)) <= max_lines:
        return text
    sentences = re.split(r"(?<=[.])\s+", text.strip())
    if len(sentences) > 1:
        acc = ""
        for s in sentences:
            candidate = (acc + " " + s).strip() if acc else s
            if len(_ew_wrap(candidate, max_cols)) <= max_lines:
                acc = candidate
            else:
                break
        if acc:
            return acc
    trimmed = text
    while len(trimmed) > 1 and len(_ew_wrap(trimmed + "…", max_cols)) > max_lines:
        trimmed = trimmed[:-1]
    return trimmed.rstrip(" ,·…") + "…"


# 안전 여유를 둔 컬럼 폭: Card 16→15, Expanded 26.4→25 (한 줄이 꽉 차면 더 접힐 수 있음).
_EW_CARD_SAFE_COLS = _EW_CARD_TEXT_WIDTH / _EW_FONT_PX - 1.0    # 15.0
_EW_EXP_SAFE_COLS = _EW_EXP_TEXT_WIDTH / _EW_FONT_PX - 1.4      # 25.0
_EW_CARD_HEADLINE_LINES = 3
_EW_EXP_HEADLINE_LINES = 2
_EW_CARD_SUMMARY_LINES = 3
_EW_EXP_SUMMARY_LINES = 3
_EW_EXP_COMMENT_LINES = 2
_EW_CONT_PREFIX = "(계속) "


def _ew_headline_fits(text: str) -> bool:
    """Card(320×84, 3줄)와 Expanded(528×56, 2줄) 양쪽에 잘리지 않고 들어가는지."""
    return (len(_ew_wrap(text, _EW_CARD_SAFE_COLS)) <= _EW_CARD_HEADLINE_LINES
            and len(_ew_wrap(text, _EW_EXP_SAFE_COLS)) <= _EW_EXP_HEADLINE_LINES)


def _ew_summary_fits(text: str) -> bool:
    """Card summary(320×84, 3줄)와 Expanded summary(528×84, 3줄) 양쪽에 들어가는지."""
    return (len(_ew_wrap(text, _EW_CARD_SAFE_COLS)) <= _EW_CARD_SUMMARY_LINES
            and len(_ew_wrap(text, _EW_EXP_SAFE_COLS)) <= _EW_EXP_SUMMARY_LINES)


def _ew_comment_fits(text: str) -> bool:
    """Expanded comment(528×56, 2줄)에 들어가는지."""
    return len(_ew_wrap(text, _EW_EXP_SAFE_COLS)) <= _EW_EXP_COMMENT_LINES


def _ew_split_long_word(word: str, fits) -> list[str]:
    """한 단어가 컨테이너를 통째로 넘을 때 글자 단위로 쪼갠다(버리는 글자 없음)."""
    pieces, cur = [], ""
    for ch in word:
        if cur and not fits(cur + ch):
            pieces.append(cur)
            cur = ""
        cur += ch
    if cur:
        pieces.append(cur)
    return pieces or [word]


def _ew_paginate(text: str, fits) -> list[str]:
    """텍스트를 컨테이너에 들어가는 슬라이드 조각으로 순서대로 나눈다.

    - 조각을 순서대로 이어 붙이면 원문과 같다(글자·단어를 버리지 않음).
    - 가능하면 단어 경계에서 끊고, 한 단어가 통째로 넘을 때만 글자 단위로 쪼갠다.
    - 마지막 조각이 너무 짧으면 앞 조각에서 단어를 옮겨 균형을 맞춘다.
    """
    text = " ".join(str(text or "").split())
    if not text:
        return []
    words = text.split(" ")
    pages: list = []
    cur: list = []
    split_word = False
    i = 0
    while i < len(words):
        word = words[i]
        candidate = " ".join(cur + [word]) if cur else word
        if fits(candidate):
            cur.append(word)
            i += 1
            continue
        if cur:
            pages.append(cur)
            cur = []
            continue
        pieces = _ew_split_long_word(word, fits)
        split_word = True
        pages.extend([piece] for piece in pieces[:-1])
        cur = [pieces[-1]]
        i += 1
    if cur:
        pages.append(cur)

    if len(pages) >= 2 and not split_word:
        min_fill = _EW_CARD_SAFE_COLS * _EW_CARD_SUMMARY_LINES * 0.45
        while len(pages[-2]) > 1 and _ew_width(" ".join(pages[-1])) < min_fill:
            moved = pages[-2][-1]
            candidate = moved + " " + " ".join(pages[-1])
            if not fits(candidate):
                break
            pages[-2].pop()
            pages[-1].insert(0, moved)
    return [" ".join(page) for page in pages]


def _ew_build_slides(feed: Optional[dict]) -> list:
    """피드의 모든 기사를 잘림 없는 슬라이드 목록으로 펼친다.

    한 기사가 여러 슬라이드로 나뉘면
      - headline: 제목(이어지는 슬라이드는 들어가면 "(계속) " 접두), 제목 자체가 길면 제목도 분할
      - summary : 요약을 Card 3줄(15컬럼)에 들어가게 나눈 조각 — Card·Expanded 모두 표시
      - comment : 논평 첫 조각을 마지막 요약 슬라이드의 Expanded comment(2줄·25컬럼)에 싣고,
                  남은 논평은 뒤 슬라이드의 summary 칸(Card·Expanded 공통)에 이어 싣는다.
    Expanded에서 summary를 먼저 읽고 comment를 나중에 읽으므로, 슬라이드를 순서대로
    넘기면 요약 → 논평이 글자 하나 버려지지 않고 이어서 읽힌다.
    """
    items = (feed or {}).get("items") or []
    slides: list = []
    total = len(items)
    for idx, item in enumerate(items):
        title = " ".join(str(item.get("title") or "").split())
        if not title:
            continue
        summary = " ".join(str(item.get("summary") or "").split())
        comment = " ".join(str(item.get("comment") or "").split())
        title_pages = _ew_paginate(title, _ew_headline_fits)
        summary_pages = _ew_paginate(summary, _ew_summary_fits)
        if summary_pages:
            comment_pages = _ew_paginate(comment, _ew_comment_fits) if comment else []
            first_comment = comment_pages[0] if comment_pages else ""
            rest = " ".join(comment_pages[1:]) if len(comment_pages) > 1 else ""
            tail_pages = _ew_paginate(rest, _ew_summary_fits)
        else:
            # 요약이 없으면 논평 전체를 Card에서도 보이는 summary 칸에 싣는다.
            first_comment = ""
            tail_pages = _ew_paginate(comment, _ew_summary_fits)
        body_slides = len(summary_pages) + len(tail_pages)
        count = max(body_slides, len(title_pages), 1)
        last_summary_slide = len(summary_pages) - 1
        for k in range(count):
            if len(title_pages) == 1:
                base = title_pages[0]
                if k == 0:
                    headline = base
                else:
                    cont = _EW_CONT_PREFIX + base
                    headline = cont if _ew_headline_fits(cont) else base
            elif k < len(title_pages):
                headline = title_pages[k]
            else:
                base = title_pages[-1]
                cont = _EW_CONT_PREFIX + base
                headline = cont if _ew_headline_fits(cont) else base
            if k < len(summary_pages):
                summary_text = summary_pages[k]
            elif k - len(summary_pages) < len(tail_pages):
                summary_text = tail_pages[k - len(summary_pages)]
            else:
                summary_text = ""
            comment_text = first_comment if k == last_summary_slide else ""
            slides.append({
                "article": idx,
                "slide": k,
                "slide_count": count,
                "index": f"{idx + 1}/{total}·{k + 1}/{count}",
                "headline": headline,
                "summary": summary_text,
                "comment": comment_text,
            })
    return slides


def _ew_kst_now() -> datetime:
    try:
        return datetime.now(ZoneInfo("Asia/Seoul"))
    except Exception:  # noqa: BLE001 — tzdata 없는 환경은 고정 KST(UTC+9)로 폴백
        return datetime.now(KST)


def _ew_fetch_feed() -> dict:
    request = urllib.request.Request(
        EVEN_WIDGET_SOURCE_URL,
        headers={
            "Accept": "application/json",
            "User-Agent": "ai-office-relay-even-widget/1.0",
        },
    )
    with urllib.request.urlopen(request, timeout=EVEN_WIDGET_FETCH_TIMEOUT) as resp:
        raw = resp.read(EVEN_WIDGET_MAX_BYTES + 1)
    if len(raw) > EVEN_WIDGET_MAX_BYTES:
        raise ValueError("news.json 응답이 너무 큼")
    doc = json.loads(raw.decode("utf-8"))
    if not isinstance(doc, dict):
        raise ValueError("news.json 형식 오류")
    items = doc.get("items")
    if not isinstance(items, list) or not items:
        raise ValueError("news.json에 items가 없음")
    clean_items = []
    for item in items:
        if not isinstance(item, dict):
            continue
        title = " ".join(str(item.get("title") or "").split())
        if not title:
            continue
        clean_items.append({
            "title": title,
            "summary": " ".join(str(item.get("summary") or "").split()),
            "comment": " ".join(str(item.get("comment") or "").split()),
        })
    if not clean_items:
        raise ValueError("news.json에 표시할 기사가 없음")
    return {
        "date": str(doc.get("date") or ""),
        "weekday": str(doc.get("weekday") or ""),
        "items": clean_items,
    }


def _ew_get_feed(now: Optional[float] = None) -> Optional[dict]:
    """5분 캐시. 신선하면 캐시 반환, 만료 시 재요청, 실패 시 이전 캐시 유지."""
    now = time.time() if now is None else now
    with _even_widget_lock:
        cached = _even_widget_cache.get("feed")
        fetched_at = float(_even_widget_cache.get("fetched_at") or 0.0)
        if cached is not None and (now - fetched_at) < EVEN_WIDGET_CACHE_TTL:
            return cached
        try:
            feed = _ew_fetch_feed()
        except Exception:  # noqa: BLE001 — 네트워크/파싱 실패 시 이전 캐시 유지
            return cached
        _even_widget_cache["feed"] = feed
        _even_widget_cache["fetched_at"] = now
        return feed


def _ew_date_label(feed: Optional[dict], now_kst: datetime) -> str:
    if feed:
        parts = str(feed.get("date") or "").split("-")
        if len(parts) == 3:
            try:
                label = f"{int(parts[1])}월 {int(parts[2])}일"
                weekday = str(feed.get("weekday") or "").strip()
                return label + (f" ({weekday})" if weekday else "")
            except ValueError:
                pass
    return f"{now_kst.month}월 {now_kst.day}일 ({_EW_WEEKDAYS[now_kst.weekday()]})"


def _ew_build_response(feed: Optional[dict], now_kst: datetime, now_ts: float,
                       offset: int = 0) -> dict:
    """1분마다 다음 슬라이드로 회전하는 Widget 응답(manifest responseMap과 동일 스키마).

    기사를 Card 3줄·Expanded 2~3줄에 들어가는 조각(슬라이드)으로 나누어, 1분마다
    기사 1의 1/2 → 1의 2/2 → 기사 2의 1/2 … 순서로 끝까지 순환한다.
    """
    date_label = _ew_date_label(feed, now_kst)
    time_label = now_kst.strftime("%H:%M")
    slides = _ew_build_slides(feed)
    if not slides:
        return {
            "date": date_label,
            "time": time_label,
            "index": "1/1",
            "headline": "뉴스 브리핑 준비 중",
            "summary": "잠시 후 자동으로 다시 표시됩니다",
            "comment": "피드 연결을 다시 시도하고 있습니다",
        }
    position = (int(now_ts // 60) + int(offset)) % len(slides)
    slide = slides[position]
    return {
        "date": date_label,
        "time": time_label,
        "index": slide["index"],
        "headline": slide["headline"],
        "summary": slide["summary"],
        "comment": slide["comment"],
    }


@app.get("/even-widget")
def even_widget(offset: int = 0):
    """Even G2 Widget용 공개 JSON (로그인 없음, 1분마다 다음 기사로 자동 회전)."""
    now_ts = time.time()
    now_kst = _ew_kst_now()
    feed = _ew_get_feed(now_ts)
    payload = _ew_build_response(feed, now_kst, now_ts, offset)
    return JSONResponse(content=payload, headers={"Cache-Control": "no-store"})


# ---------------------------------------------------------------- Even G2 '오늘 갈 만한 곳' 음성 질의 · 위젯
# POST /even-outing/voice-query : Groq Whisper(whisper-large-v3-turbo, ko) STT → 한국어 조건 매칭
#   - multipart/form-data: audio 파일(WAV 16kHz mono s16le) + 선택 필드 format·places
#   - JSON: {"audio_base64": "...", "format": "wav", "places": [...]} 또는 {"text": "..."}
#   - 텍스트 직접 질의({"text": "..."})는 STT 없이 바로 조건 매칭한다(프리뷰·테스트용).
#   - GROQ_API_KEY 미설정 + 오디오 요청이면 503 stt_not_configured.
# GET /even-outing-widget : Even G2 Widget(1분 자동 회전)용 공개 JSON — 1/5 → ... → 5/5 순환.
# 소스: GitHub Pages Even-outing/places.json — 5분 인메모리 캐시, 404/실패 시 내장 2026-12-26 5곳 폴백.
# 표준 라이브러리만 사용한다(urllib.request, base64, uuid, zoneinfo, time, json).

EVEN_OUTING_PLACES_URL = "https://ipudding1986-eng.github.io/Even-outing/places.json"
EVEN_OUTING_CACHE_TTL = 300  # 5분
EVEN_OUTING_FETCH_TIMEOUT = 10  # 초
EVEN_OUTING_MAX_BYTES = 1024 * 1024
EVEN_OUTING_MAX_AUDIO_BYTES = 10 * 1024 * 1024  # Whisper 업로드 상한(10MB)
EVEN_OUTING_STT_URL = "https://api.groq.com/openai/v1/audio/transcriptions"
EVEN_OUTING_STT_MODEL = "whisper-large-v3-turbo"
EVEN_OUTING_STT_TIMEOUT = 25  # 초
EVEN_OUTING_AUDIO_TYPES = {
    "wav": ("audio/wav", "wav"),
    "mp3": ("audio/mpeg", "mp3"),
    "m4a": ("audio/mp4", "m4a"),
    "mp4": ("audio/mp4", "mp4"),
    "ogg": ("audio/ogg", "ogg"),
    "webm": ("audio/webm", "webm"),
    "flac": ("audio/flac", "flac"),
}

# 2026-12-26(토) 오늘 갈 만한 곳 5곳 — GitHub Pages 배포 전/조회 실패 시 폴백.
EVEN_OUTING_FALLBACK_FEED = json.loads(r'''{
  "date": "2026-12-26",
  "weekday": "토",
  "label": "12월 26일(토) 오늘 갈 만한 곳 5곳",
  "updated": "2026-12-26T07:30:00+09:00",
  "weather": "강서구 화곡동 강추위 · 최저 -13°C / 최고 -6°C",
  "note": "강추위 예보로 실내 위주 + 대표 야간 축제 1곳. 미확인 사항은 사전 확인 필요.",
  "items": [
    {
      "id": 1,
      "category": "실내·공연",
      "title": "크리스마스 가족뮤지컬 〈산타와 루돌프〉",
      "shortTitle": "가족뮤지컬 산타와 루돌프",
      "place": "목동 한국방송회관 2층 코바코홀",
      "address": "양천구 목동동로 233",
      "time": "12/2~12/27 · 토 11:00·13:00·15:00 (60분)",
      "price": "24개월 이상 · 전석 40,000원 (할인 18,000~22,000원)",
      "priceShort": "40,000원 (할인 18,000~22,000원)",
      "booking": "예스24 예매",
      "note": "3시간 무료 주차(매표소 등록) · 내일 마지막 날",
      "blurb": "화곡동 인근 목동 실내 공연. 60분 가족뮤지컬, 내일이 마지막 날.",
      "source": "popga.co.kr",
      "link": "https://popga.co.kr/content/magazine/648",
      "indoor": true,
      "free": false,
      "night": false
    },
    {
      "id": 2,
      "category": "실내·무료",
      "title": "안데르센 인사이드 아웃: 로봇과 동화의 만남",
      "shortTitle": "로봇과 동화의 만남",
      "place": "서울로봇인공지능과학관 4층 (도봉구)",
      "address": "도봉구",
      "time": "2026/12/11~2027/9/30 · 주말 운영",
      "price": "전 연령 · 무료",
      "priceShort": "무료",
      "booking": "주말 4층 키오스크 현장 접수",
      "note": "협동로봇 동화 인형극·로봇 게임 체험 · 회차·대기 시간 사전 확인 필요",
      "blurb": "도봉구 로봇과학관 4층 무료 체험. 협동로봇 동화 인형극과 로봇 게임.",
      "source": "injoys.com",
      "link": "https://injoys.com/ko/articles/seoul-december-weekend-light-festival-sky-deck-exhibitions",
      "indoor": true,
      "free": true,
      "night": false
    },
    {
      "id": 3,
      "category": "실내·무료",
      "title": "나무의 비밀 (어린이박물관)",
      "shortTitle": "나무의 비밀",
      "place": "서울공예박물관 교육동 3층 (종로구)",
      "address": "종로구 율곡로3길 4",
      "time": "2026/11/3~2027/9/19 · 회차 10:00/13:10/14:50/16:30 (80분)",
      "price": "2017~2023년생 어린이와 보호자 · 무료",
      "priceShort": "무료 (온라인 예약 필수)",
      "booking": "온라인 사전 예약 필수",
      "note": "나무 짜맞춤 놀이·글자판 체험 · 주차장 없음",
      "blurb": "종로 공예박물관 어린이 체험. 나무 짜맞춤 놀이, 무료지만 예약 필수.",
      "source": "popga.co.kr",
      "link": "https://popga.co.kr/content/magazine/648",
      "indoor": true,
      "free": true,
      "night": false
    },
    {
      "id": 4,
      "category": "실내·무료",
      "title": "특별전시: 아기 매머드 디마와 빙하기 탐험",
      "shortTitle": "아기 매머드 디마",
      "place": "서울백제어린이박물관 (송파구)",
      "address": "송파구",
      "time": "2026/11/17~2027/3/7 · 주말 회차별 관람",
      "price": "전 연령 · 무료",
      "priceShort": "무료",
      "booking": "방문 전 예약 상태 확인 필요",
      "note": "회차별 관람 여부·예약 상태 방문 전 확인",
      "blurb": "송파 백제어린이박물관 무료 특별전. 아기 매머드 디마와 빙하기 탐험.",
      "source": "eollanote.com",
      "link": "https://eollanote.com/outing/2026-12",
      "indoor": true,
      "free": true,
      "night": false
    },
    {
      "id": 5,
      "category": "야간·무료",
      "title": "2026 서울빛초롱축제 & 서울라이트 광화문",
      "shortTitle": "서울빛초롱축제",
      "place": "청계천(청계광장~삼일교)·광화문광장 (종로구)",
      "address": "종로구 청계천·광화문광장",
      "time": "빛초롱 12/11~1/31 18:00~23:00 · 서울라이트 12/11~1/10",
      "price": "전 연령 · 무료",
      "priceShort": "무료",
      "booking": "사전 확인 필요",
      "note": "강추위(-10°C 안팎) 방한 필수 · 저녁 6시 점등",
      "blurb": "청계천·광화문 무료 야간 축제. 강추위라 방한 필수, 저녁 6시 점등.",
      "source": "seoul.go.kr",
      "link": "https://www.seoul.go.kr/thismteventfstvl/list.do",
      "indoor": false,
      "free": true,
      "night": true
    }
  ]
}''')

_even_outing_cache: dict = {"feed": None, "fetched_at": 0.0, "source": ""}
_even_outing_lock = threading.Lock()

_EO_RE_INDOOR = re.compile(r"실내|따뜻|추워|추운|추위|추울|안\s*추운|안\s*추워|강추위")
_EO_RE_OUTDOOR = re.compile(r"야외|바깥|밖|공원|산책")
_EO_RE_FREE = re.compile(r"무료|공짜|돈\s*안\s*드|돈\s*안\s*들|공돈")
_EO_RE_PAID = re.compile(r"유료|돈\s*내|돈\s*드는")
_EO_RE_NIGHT = re.compile(r"야간|밤|저녁|빛|축제|라이트|야경|불빛")
_EO_RE_SHOW = re.compile(r"공연|뮤지컬|연극|콘서트|무대|쇼(?!핑)")
_EO_RE_EXHIBIT = re.compile(r"전시|박물관|과학관|체험")
_EO_RE_NEARBY = re.compile(r"근처|가까|목동|화곡|강서|양천")
_EO_RE_KID = re.compile(r"아이|어린이|아들|딸|가족|키즈|초등")
_EO_RE_NEARBY_PLACE = re.compile(r"목동|화곡|양천|강서|인근")
_EO_RE_KID_PLACE = re.compile(r"어린이|가족|뮤지컬|체험|박물관|과학관|아이")


def _eo_extract_places_items(doc) -> list[dict]:
    if isinstance(doc, list):
        raw_items = doc
    elif isinstance(doc, dict) and isinstance(doc.get("items"), list):
        raw_items = doc["items"]
    else:
        raise ValueError("places 형식 오류")
    items: list[dict] = []
    for it in raw_items:
        if not isinstance(it, dict):
            continue
        if not str(it.get("title") or it.get("shortTitle") or "").strip():
            continue
        items.append(it)
    if not items:
        raise ValueError("places에 표시할 장소가 없음")
    return items


def _eo_fetch_places() -> dict:
    request = urllib.request.Request(
        EVEN_OUTING_PLACES_URL,
        headers={
            "Accept": "application/json",
            "User-Agent": "ai-office-relay-even-outing/1.0",
        },
    )
    with urllib.request.urlopen(request, timeout=EVEN_OUTING_FETCH_TIMEOUT) as resp:
        raw = resp.read(EVEN_OUTING_MAX_BYTES + 1)
    if len(raw) > EVEN_OUTING_MAX_BYTES:
        raise ValueError("places.json 응답이 너무 큼")
    doc = json.loads(raw.decode("utf-8"))
    items = _eo_extract_places_items(doc)
    if isinstance(doc, dict):
        date = str(doc.get("date") or "")
        weekday = str(doc.get("weekday") or "")
    else:
        date, weekday = "", ""
    return {"date": date, "weekday": weekday, "items": items, "source": "pages"}


def _eo_fallback_feed() -> dict:
    return {
        "date": str(EVEN_OUTING_FALLBACK_FEED.get("date") or "2026-12-26"),
        "weekday": str(EVEN_OUTING_FALLBACK_FEED.get("weekday") or "토"),
        "items": list(EVEN_OUTING_FALLBACK_FEED.get("items") or []),
        "source": "fallback",
    }


def _eo_get_places_feed(now: Optional[float] = None) -> dict:
    """5분 캐시. 신선하면 캐시 반환, 만료 시 재요청, 실패 시 이전 캐시 → 내장 폴백."""
    now = time.time() if now is None else now
    with _even_outing_lock:
        cached = _even_outing_cache.get("feed")
        fetched_at = float(_even_outing_cache.get("fetched_at") or 0.0)
        if cached is not None and (now - fetched_at) < EVEN_OUTING_CACHE_TTL:
            return cached
        try:
            feed = _eo_fetch_places()
        except Exception:  # noqa: BLE001 — 네트워크/404/파싱 실패
            if cached is not None:
                return cached
            feed = _eo_fallback_feed()
            _even_outing_cache["feed"] = feed
            _even_outing_cache["fetched_at"] = now
            _even_outing_cache["source"] = "fallback"
            return feed
        _even_outing_cache["feed"] = feed
        _even_outing_cache["fetched_at"] = now
        _even_outing_cache["source"] = feed.get("source") or "pages"
        return feed


def _eo_parse_conditions(text: str) -> dict:
    q = str(text or "").lower()
    return {
        "indoor": bool(_EO_RE_INDOOR.search(q)),
        "outdoor": bool(_EO_RE_OUTDOOR.search(q)),
        "free": bool(_EO_RE_FREE.search(q)),
        "paid": bool(_EO_RE_PAID.search(q)),
        "night": bool(_EO_RE_NIGHT.search(q)),
        "show": bool(_EO_RE_SHOW.search(q)),
        "exhibit": bool(_EO_RE_EXHIBIT.search(q)),
        "nearby": bool(_EO_RE_NEARBY.search(q)),
        "kid": bool(_EO_RE_KID.search(q)),
    }


def _eo_item_flags(item: dict) -> tuple[bool, bool, bool]:
    category = str(item.get("category") or "")
    indoor = item.get("indoor")
    if not isinstance(indoor, bool):
        indoor = "실내" in category
    free = item.get("free")
    if not isinstance(free, bool):
        free = "무료" in category or "무료" in str(item.get("price") or "")
    night = item.get("night")
    if not isinstance(night, bool):
        night = "야간" in category
    return indoor, free, night


def _eo_item_id(item: dict, position: int) -> int:
    raw = item.get("id")
    if isinstance(raw, bool):
        return position
    if isinstance(raw, int):
        return raw
    if isinstance(raw, str) and raw.strip().isdigit():
        return int(raw.strip())
    return position


def _eo_match_items(items: list[dict], cond: dict) -> list[tuple[int, dict]]:
    matched: list[tuple[int, dict]] = []
    for idx, item in enumerate(items):
        if not isinstance(item, dict):
            continue
        indoor, free, night = _eo_item_flags(item)
        category = str(item.get("category") or "")
        title = str(item.get("title") or item.get("shortTitle") or "")
        place = str(item.get("place") or "")
        blurb = str(item.get("blurb") or "")
        if cond["indoor"] and not indoor:
            continue
        if cond["outdoor"] and indoor:
            continue
        if cond["free"] and not free:
            continue
        if cond["paid"] and free:
            continue
        if cond["night"] and not night:
            continue
        if cond["show"] and not _EO_RE_SHOW.search(category + " " + title):
            continue
        if cond["exhibit"] and not _EO_RE_EXHIBIT.search(" ".join((category, title, place, blurb))):
            continue
        matched.append((idx, item))

    if cond["nearby"] or cond["kid"]:
        def score(entry: tuple[int, dict]) -> int:
            _, it = entry
            s = 0
            near_hay = " ".join(str(it.get(k) or "") for k in ("place", "address", "blurb"))
            if cond["nearby"] and _EO_RE_NEARBY_PLACE.search(near_hay):
                s += 1
            if cond["kid"]:
                kid_hay = " ".join(str(it.get(k) or "") for k in ("category", "title", "blurb"))
                if _EO_RE_KID_PLACE.search(kid_hay):
                    s += 1
            return -s
        matched = sorted(matched, key=score)  # 안정 정렬 → 동점은 원래 순서 유지
    return matched


def _eo_filter_label(cond: dict) -> str:
    labels = []
    if cond["indoor"]:
        labels.append("실내")
    if cond["outdoor"]:
        labels.append("야외")
    if cond["free"]:
        labels.append("무료")
    if cond["paid"]:
        labels.append("유료")
    if cond["night"]:
        labels.append("야간")
    if cond["show"]:
        labels.append("공연")
    if cond["exhibit"]:
        labels.append("전시·체험")
    if cond["nearby"]:
        labels.append("근처")
    if cond["kid"]:
        labels.append("아이 동반")
    return "·".join(labels) if labels else "전체"


def _eo_build_voice_response(text: str, feed: dict, provider: str) -> dict:
    items = [it for it in (feed.get("items") or []) if isinstance(it, dict)]
    cond = _eo_parse_conditions(text)
    matched = _eo_match_items(items, cond)
    filter_label = _eo_filter_label(cond)
    result_items = [item for _idx, item in matched]
    matched_ids = [_eo_item_id(item, idx + 1) for idx, item in matched]
    count = len(result_items)
    if count:
        message = f"{filter_label} {count}곳을 찾았어요"
    else:
        message = f"{filter_label} 조건에 맞는 곳이 없어요"
    return {
        "ok": True,
        "transcript": text,
        "heard": text,
        "filter": filter_label,
        "message": message,
        "count": count,
        "items": result_items,
        "matched_ids": matched_ids,
        "conditions": cond,
        "provider": provider,
        "source": str(feed.get("source") or "pages"),
    }


class _EoSttError(Exception):
    def __init__(self, code: str, message: str, status_code: int):
        super().__init__(message)
        self.code = code
        self.message = message
        self.status_code = status_code


def _eo_audio_meta(fmt: str, filename: str, content_type: str) -> tuple[str, str]:
    ext = ""
    f = str(fmt or "").strip().lower().lstrip(".")
    if f in EVEN_OUTING_AUDIO_TYPES:
        ext = f
    else:
        name = str(filename or "").strip().lower()
        if "." in name:
            cand = name.rsplit(".", 1)[1]
            if cand in EVEN_OUTING_AUDIO_TYPES:
                ext = cand
        if not ext:
            ctype = str(content_type or "").lower()
            for _key, (mime, candidate) in EVEN_OUTING_AUDIO_TYPES.items():
                if ctype == mime:
                    ext = candidate
                    break
    ext = ext or "wav"
    mime, ext = EVEN_OUTING_AUDIO_TYPES[ext]
    return mime, ext


def _eo_groq_transcribe(audio_bytes: bytes, filename: str, content_type: str,
                        fmt: str, api_key: str) -> str:
    """Groq Whisper STT. 표준 라이브러리(urllib)로 multipart/form-data 업로드."""
    mime, ext = _eo_audio_meta(fmt, filename, content_type)
    safe_name = re.sub(r"[^A-Za-z0-9._-]", "_", str(filename or "").strip()) or f"voice.{ext}"
    if "." not in safe_name:
        safe_name = f"{safe_name}.{ext}"
    boundary = "----evenouting" + uuid.uuid4().hex
    b = boundary.encode("ascii")
    chunks = []
    for name, value in (
        ("model", EVEN_OUTING_STT_MODEL),
        ("language", "ko"),
        ("response_format", "json"),
        ("temperature", "0"),
    ):
        chunks.append(b"--" + b + b"\r\n")
        chunks.append(f'Content-Disposition: form-data; name="{name}"\r\n\r\n'.encode("utf-8"))
        chunks.append(str(value).encode("utf-8") + b"\r\n")
    chunks.append(b"--" + b + b"\r\n")
    chunks.append(
        (
            f'Content-Disposition: form-data; name="file"; filename="{safe_name}"\r\n'
            f"Content-Type: {mime}\r\n\r\n"
        ).encode("utf-8")
    )
    chunks.append(audio_bytes)
    chunks.append(b"\r\n--" + b + b"--\r\n")
    body = b"".join(chunks)
    request = urllib.request.Request(
        EVEN_OUTING_STT_URL,
        data=body,
        method="POST",
        headers={
            "Authorization": f"Bearer {api_key}",
            "Content-Type": f"multipart/form-data; boundary={boundary}",
            "Accept": "application/json",
            "User-Agent": "ai-office-relay-even-outing/1.0",
        },
    )
    try:
        with urllib.request.urlopen(request, timeout=EVEN_OUTING_STT_TIMEOUT) as resp:
            raw = resp.read(EVEN_OUTING_MAX_BYTES + 1)
    except urllib.error.HTTPError as exc:
        # 오류 본문의 메시지만 짧게 취한다. 키 값은 로그·응답 어디에도 남기지 않는다.
        detail = ""
        try:
            err_doc = json.loads(exc.read(2048).decode("utf-8", "ignore"))
            err = err_doc.get("error") if isinstance(err_doc, dict) else None
            if isinstance(err, dict):
                detail = " ".join(str(err.get("message") or "").split())[:160]
            elif isinstance(err, str):
                detail = " ".join(err.split())[:160]
        except Exception:  # noqa: BLE001
            detail = ""
        if exc.code in (401, 403):
            raise _EoSttError("stt_auth_failed", "음성 서비스 인증에 실패했습니다", 502) from None
        if exc.code == 429:
            raise _EoSttError("stt_rate_limited", "음성 변환 요청이 많습니다. 잠시 후 다시 시도해 주세요", 503) from None
        if exc.code == 413:
            raise _EoSttError("audio_too_large", "음성이 너무 깁니다", 413) from None
        msg = "음성을 변환하지 못했습니다" + (f" ({detail})" if detail else "")
        raise _EoSttError("stt_failed", msg, 502) from None
    except Exception:  # noqa: BLE001 — URLError/타임아웃 등
        raise _EoSttError("stt_unavailable", "음성 서비스에 연결하지 못했습니다", 502) from None
    if len(raw) > EVEN_OUTING_MAX_BYTES:
        raise _EoSttError("stt_failed", "음성 변환 응답이 너무 큽니다", 502)
    try:
        doc = json.loads(raw.decode("utf-8"))
    except Exception:  # noqa: BLE001
        raise _EoSttError("stt_failed", "음성 변환 응답을 읽지 못했습니다", 502) from None
    if isinstance(doc, dict):
        text = doc.get("text")
    elif isinstance(doc, str):
        text = doc
    else:
        text = ""
    return " ".join(str(text or "").split())


def _eo_cors_headers(request: Request) -> dict:
    """공개 엔드포인트용 헤더. ALLOWED_ORIGINS 밖의 origin은 * 로 허용한다."""
    headers = {"Cache-Control": "no-store"}
    origin = request.headers.get("origin")
    if not (origin and origin in _origins):
        headers["Access-Control-Allow-Origin"] = "*"
    return headers


def _eo_json_error(status_code: int, code: str, message: str, headers: dict, **extra) -> JSONResponse:
    content = {"ok": False, "error": code, "message": message}
    content.update(extra)
    return JSONResponse(status_code=status_code, content=content, headers=headers)


@app.post("/even-outing/voice-query")
async def even_outing_voice_query(request: Request):
    """Even G2 '오늘 갈 만한 곳' 음성 질의 — Whisper STT 후 조건 매칭."""
    headers = _eo_cors_headers(request)
    content_type = (request.headers.get("content-type") or "").lower()

    text = ""
    audio_bytes: Optional[bytes] = None
    audio_filename = "voice.wav"
    audio_content_type = "audio/wav"
    audio_format = ""
    places_raw = None
    has_audio_part = False

    if "multipart/form-data" in content_type or "application/x-www-form-urlencoded" in content_type:
        try:
            form = await request.form()
        except Exception:  # noqa: BLE001 — 깨진 multipart
            return _eo_json_error(400, "invalid_request", "요청 형식을 읽지 못했습니다", headers)
        upload = form.get("audio")
        if upload is not None and hasattr(upload, "read"):
            has_audio_part = True
            try:
                audio_bytes = await upload.read()
            except Exception:  # noqa: BLE001
                return _eo_json_error(400, "invalid_audio", "오디오를 읽지 못했습니다", headers)
            audio_filename = str(getattr(upload, "filename", None) or "voice.wav")
            audio_content_type = str(getattr(upload, "content_type", None) or "audio/wav")
        ab64 = form.get("audio_base64")
        if not has_audio_part and isinstance(ab64, str) and ab64.strip():
            has_audio_part = True
            try:
                audio_bytes = base64.b64decode(ab64, validate=False)
            except Exception:  # noqa: BLE001
                return _eo_json_error(400, "invalid_audio", "audio_base64를 디코딩하지 못했습니다", headers)
        t = form.get("text")
        if isinstance(t, str):
            text = " ".join(t.split())
        f = form.get("format")
        if isinstance(f, str):
            audio_format = f.strip().lower()
        p = form.get("places")
        if isinstance(p, str) and p.strip():
            try:
                places_raw = json.loads(p)
            except Exception:  # noqa: BLE001
                return _eo_json_error(400, "invalid_places", "places는 JSON 배열이어야 합니다", headers)
    else:
        try:
            body = await request.json()
        except Exception:  # noqa: BLE001
            return _eo_json_error(400, "invalid_json", "JSON 요청을 읽지 못했습니다", headers)
        if not isinstance(body, dict):
            return _eo_json_error(400, "invalid_request", "JSON 객체가 필요합니다", headers)
        t = body.get("text")
        if isinstance(t, str):
            text = " ".join(t.split())
        places_raw = body.get("places")
        f = body.get("format")
        if isinstance(f, str):
            audio_format = f.strip().lower()
        ab64 = body.get("audio_base64")
        if isinstance(ab64, str) and ab64.strip():
            has_audio_part = True
            try:
                audio_bytes = base64.b64decode(ab64, validate=False)
            except Exception:  # noqa: BLE001
                return _eo_json_error(400, "invalid_audio", "audio_base64를 디코딩하지 못했습니다", headers)
            audio_filename = str(body.get("filename") or f"voice.{audio_format or 'wav'}")
            audio_content_type = str(body.get("content_type") or "")

    if has_audio_part:
        if audio_bytes is None or not audio_bytes:
            return _eo_json_error(400, "invalid_audio", "오디오가 비어 있습니다", headers)
        if len(audio_bytes) > EVEN_OUTING_MAX_AUDIO_BYTES:
            return _eo_json_error(413, "audio_too_large", "음성이 너무 깁니다", headers)
        api_key = env("GROQ_API_KEY")
        if not api_key:
            return _eo_json_error(503, "stt_not_configured", "음성 서버 설정 대기 중", headers)
        try:
            text = _eo_groq_transcribe(audio_bytes, audio_filename, audio_content_type, audio_format, api_key)
        except _EoSttError as exc:
            return _eo_json_error(exc.status_code, exc.code, exc.message, headers)
        if not text:
            return _eo_json_error(422, "no_speech", "잘 못 들었어요. 다시 말해 주세요.", headers,
                                  transcript="", heard="")
        provider = "groq"
    else:
        if not text:
            return _eo_json_error(400, "no_input", "audio 또는 text가 필요합니다", headers)
        provider = "text"

    if isinstance(places_raw, dict) and isinstance(places_raw.get("items"), list):
        places_raw = places_raw["items"]
    if isinstance(places_raw, list):
        feed = {
            "date": "",
            "weekday": "",
            "items": [it for it in places_raw if isinstance(it, dict)],
            "source": "request",
        }
    elif places_raw is None:
        feed = _eo_get_places_feed()
    else:
        return _eo_json_error(400, "invalid_places", "places는 장소 객체 배열이어야 합니다", headers)

    payload = _eo_build_voice_response(text, feed, provider)
    return JSONResponse(content=payload, headers=headers)


def _eo_date_label(feed: Optional[dict], now_kst: datetime) -> str:
    if feed:
        parts = str(feed.get("date") or "").split("-")
        if len(parts) == 3:
            try:
                label = f"{int(parts[1])}월 {int(parts[2])}일"
                weekday = str(feed.get("weekday") or "").strip()
                return label + (f" ({weekday})" if weekday else "")
            except ValueError:
                pass
    return f"{now_kst.month}월 {now_kst.day}일 ({_EW_WEEKDAYS[now_kst.weekday()]})"


def _eo_build_widget_response(feed: Optional[dict], now_kst: datetime, now_ts: float,
                              offset: int = 0) -> dict:
    """1분마다 다음 장소로 회전하는 '오늘 갈 만한 곳' Widget 응답(manifest responseMap 스키마)."""
    date_label = _eo_date_label(feed, now_kst)
    time_label = now_kst.strftime("%H:%M")
    items = [it for it in ((feed or {}).get("items") or []) if isinstance(it, dict)]
    if not items:
        return {
            "date": date_label,
            "time": time_label,
            "index": "1/1",
            "title": "오늘 갈 만한 곳 준비 중",
            "place": "잠시 후 다시 확인해 주세요",
            "summary": "장소 목록을 불러오고 있습니다",
        }
    idx = (int(now_ts // 60) + int(offset)) % len(items)
    item = items[idx]
    card_cols = _EW_CARD_TEXT_WIDTH / _EW_FONT_PX      # 16
    exp_cols = _EW_EXP_TEXT_WIDTH / _EW_FONT_PX        # 26.4
    title = _ew_fit(str(item.get("shortTitle") or item.get("title") or ""), card_cols - 1, 2)
    title = _ew_fit(title, exp_cols - 1.4, 2)
    place = _ew_fit(str(item.get("place") or ""), card_cols - 1, 2)
    place = _ew_fit(place, exp_cols - 1.4, 1)
    summary = _ew_fit(str(item.get("blurb") or item.get("note") or ""), card_cols - 1, 3)
    summary = _ew_fit(summary, exp_cols - 1.4, 3)
    return {
        "date": date_label,
        "time": time_label,
        "index": f"{idx + 1}/{len(items)}",
        "title": title,
        "place": place,
        "summary": summary,
    }


@app.get("/even-outing-widget")
def even_outing_widget(request: Request, offset: int = 0):
    """'오늘 갈 만한 곳' Even G2 Widget용 공개 JSON (1분마다 다음 장소로 회전)."""
    now_ts = time.time()
    now_kst = _ew_kst_now()
    feed = _eo_get_places_feed(now_ts)
    payload = _eo_build_widget_response(feed, now_kst, now_ts, offset)
    return JSONResponse(content=payload, headers=_eo_cors_headers(request))


# ---------------------------------------------------------------- Rokid AI 글래스 하이브리드 엔드포인트
# Rokid AI Glasses(YodaOS-Sprite, 480×640 단색) 단독 앱이 직접 호출하는 엔드포인트.
# GET  /rokid/board : 안경 홈 화면용 초경량 공개 JSON (KST 시각·날짜, 뉴스 헤드라인 3건, 갈 만한 곳 2곳)
#                     news·outings 는 안경 앱이 한 줄씩 그대로 그리는 문자열 배열이다.
# POST /rokid/ask   : JSON {text?, audio_b64?, mime_type?} 또는 multipart(audio 파일 또는 audio_b64 + text)
#   → 오디오면 Groq Whisper(whisper-large-v3-turbo, ko) STT → 한국어 의도 라우팅
#     · delegated : 피클 업무 위임 → AI 비서실 /api/chat/send 저장 로직(chat_send)을 재사용해
#                   pickle 앞 pending 으로 기록 (DB 오류가 나도 500 대신 안내 메시지로 안전 응답)
#     · news      : 오늘 Even news.json 상위 3건 요약 (기존 5분 캐시 재사용)
#     · outing    : 오늘 갈 만한 곳 조건 매칭 요약 (기존 places 데이터 5분 캐시/내장 폴백)
#     · instant   : Groq Chat Completions 즉답 (스마트 안경용 2문장·80자 시스템 프롬프트)
# 표준 라이브러리만 사용한다(urllib.request, base64, hmac, time, re).
# ROKID_APP_KEY 가 설정된 경우에만 X-Rokid-Key / Authorization: Bearer 를 검사한다
# (미설정 시 테스트·초기 연동 편의를 위해 통과).

ROKID_BOARD_NEWS_LIMIT = 3
ROKID_BOARD_OUTING_LIMIT = 2
ROKID_MAX_AUDIO_BYTES = 10 * 1024 * 1024
ROKID_MAX_TEXT_LEN = 1000
ROKID_CHAT_URL = "https://api.groq.com/openai/v1/chat/completions"
ROKID_CHAT_TIMEOUT = 12
# /v1/models 에서 확인되는 빠른 모델을 앞에 둔다. 키·카탈로그에 따라 모델이 없을 수 있어 순서대로 폴백.
ROKID_CHAT_MODELS = (
    "openai/gpt-oss-20b",
    "qwen/qwen3.8-27b",
    "llama-3.3-70b-versatile",
    "llama-3.1-8b-instant",
)
ROKID_SYSTEM_PROMPT = (
    "스마트 안경용 비서입니다. 항상 존댓말로, 한국어로 2문장 이내, 80자 내외로 핵심만 짧고 친근하게 답하세요. "
    "마크다운·이모지·목록 기호 없이 음성으로 읽기 좋은 문장으로만 답하세요. "
    "날씨·주가처럼 실시간 확인이 필요한 정보는 추측하지 말고 확인할 수 없다고 짧게 말하세요. "
    "뉴스는 '뉴스 보여줘', 갈 만한 곳은 '갈 만한 곳 알려줘'라고 물으면 브리핑해 준다고 안내하세요."
)
ROKID_DELEGATED_REPLY = "비서실에 접수했어요. 5분 내로 피클이 확인해서 처리할게요."
ROKID_DELEGATED_PREFIX = "[로키드 안경] "

# 위임 신호(우선) → 뉴스 → 갈 만한 곳 → 일반 질문 순으로 판단한다.
_ROKID_RE_DELEGATED = re.compile(
    r"피클|비서실|메모|기억|예약|메일|일정\s*잡아|보내\s*(?:줘|줄래|주세요)|"
    r"리마인드|알림\s*(?:걸어|해)|기록해|저장해|잊지\s*말|전해\s*줘|챙겨\s*줘|등록해|올려\s*줘"
)
_ROKID_RE_NEWS = re.compile(r"뉴스|브리핑|소식")
_ROKID_RE_OUTING = re.compile(r"갈\s*만한|갈만한|나들이|행사|어디\s*갈|갈\s*곳|놀\s*거리")

_ROKID_STT_ANSWERS = {
    "stt_auth_failed": "음성 인식 설정을 확인하고 있어요. 잠시 후 다시 말해 주세요.",
    "stt_rate_limited": "음성 요청이 많아요. 잠시 후 다시 말해 주세요.",
    "audio_too_large": "말이 너무 길었어요. 짧게 다시 말해 주세요.",
    "stt_unavailable": "음성 서버에 연결하지 못했어요. 잠시 후 다시 말해 주세요.",
    "stt_failed": "잘 못 들었어요. 다시 말해 주세요.",
}


class _RkChatError(Exception):
    def __init__(self, code: str, message: str, status_code: int):
        super().__init__(message)
        self.code = code
        self.message = message
        self.status_code = status_code


def _rk_short(text, limit: int) -> str:
    t = " ".join(str(text or "").split())
    if len(t) <= limit:
        return t
    return t[: max(1, limit - 1)].rstrip(" ,·.") + "…"


def _rk_first_sentence(text) -> str:
    t = " ".join(str(text or "").split())
    if not t:
        return ""
    m = re.match(r"^(.+?[.!?。])(?:\s|$)", t)
    return m.group(1) if m else t


def _rk_date_label(now_kst: datetime) -> str:
    return f"{now_kst.month}월 {now_kst.day}일 ({_EW_WEEKDAYS[now_kst.weekday()]})"


def _rk_build_board(news_feed: Optional[dict], outing_feed: Optional[dict], now_kst: datetime) -> dict:
    """안경 홈 화면 보드. news·outings 는 한 줄씩 그리는 문자열 배열이다."""
    news: list[str] = []
    for it in ((news_feed or {}).get("items") or []):
        if not isinstance(it, dict):
            continue
        title = " ".join(str(it.get("title") or "").split())
        if not title:
            continue
        news.append(_rk_short(title, 48))
        if len(news) >= ROKID_BOARD_NEWS_LIMIT:
            break
    outings: list[str] = []
    for it in ((outing_feed or {}).get("items") or []):
        if not isinstance(it, dict):
            continue
        title = " ".join(str(it.get("shortTitle") or it.get("title") or "").split())
        if not title:
            continue
        summary = _rk_first_sentence(it.get("blurb") or it.get("note") or "")
        line = f"{title} · {summary}" if summary else title
        outings.append(_rk_short(line, 60))
        if len(outings) >= ROKID_BOARD_OUTING_LIMIT:
            break
    return {
        "time": now_kst.strftime("%H:%M"),
        "date": _rk_date_label(now_kst),
        "news": news,
        "outings": outings,
        "status": "ready",
    }


def _rk_authorized(request: Request) -> bool:
    """ROKID_APP_KEY 가 설정된 경우에만 X-Rokid-Key / Authorization: Bearer 를 검사한다.
    미설정이면 통과(테스트·초기 연동 편의). 운영에서 키를 넣으면 그때부터 강제된다."""
    expected = env("ROKID_APP_KEY")
    if not expected:
        return True
    supplied = (request.headers.get("x-rokid-key") or "").strip()
    if not supplied:
        auth = request.headers.get("authorization") or ""
        if auth.lower().startswith("bearer "):
            supplied = auth[7:].strip()
    return bool(supplied) and hmac.compare_digest(supplied, expected)


def _rk_clean_answer(text) -> str:
    t = str(text or "").strip()
    t = re.sub(r"^```.*?```$", "", t, flags=re.S).strip()
    t = t.replace("**", "").replace("__", "").replace("`", "")
    t = re.sub(r"(?m)^\s*(?:[-*•]|\d+[.)])\s+", "", t)
    t = re.sub(r"\s+", " ", t).strip()
    return t.strip("\"'“”‘’ ")


def _rk_chat_model_candidates() -> list[str]:
    preferred = env("ROKID_GROQ_MODEL")
    candidates = ([preferred] if preferred else []) + list(ROKID_CHAT_MODELS)
    return list(dict.fromkeys(candidates))


def _rk_groq_chat(question: str, api_key: str) -> tuple[str, str]:
    """Groq Chat Completions 즉답. (answer, model) 반환. 실패 시 _RkChatError."""
    last_error: Optional[_RkChatError] = None
    for model in _rk_chat_model_candidates():
        is_oss = "gpt-oss" in model
        payload = {
            "model": model,
            "messages": [
                {"role": "system", "content": ROKID_SYSTEM_PROMPT},
                {"role": "user", "content": question},
            ],
            "temperature": 0.4,
            "max_tokens": 400 if is_oss else 180,
        }
        if is_oss:
            payload["reasoning_effort"] = "low"  # 추론 모델: 짧은 즉답을 위해 최소 추론
        request = urllib.request.Request(
            ROKID_CHAT_URL,
            data=json.dumps(payload).encode("utf-8"),
            method="POST",
            headers={
                "Authorization": f"Bearer {api_key}",
                "Content-Type": "application/json",
                "Accept": "application/json",
                "User-Agent": "ai-office-relay-rokid/1.0",
            },
        )
        try:
            with urllib.request.urlopen(request, timeout=ROKID_CHAT_TIMEOUT) as resp:
                raw = resp.read(EVEN_OUTING_MAX_BYTES + 1)
        except urllib.error.HTTPError as exc:
            try:
                exc.read(2048)
            except Exception:  # noqa: BLE001
                pass
            if exc.code in (401, 403):
                raise _RkChatError("llm_auth_failed", "AI 답변 서비스 인증에 실패했어요", 502) from None
            if exc.code == 429:
                last_error = _RkChatError("llm_rate_limited", "질문이 많아요. 잠시 후 다시 물어봐 주세요.", 503)
            else:
                last_error = _RkChatError("llm_failed", "지금은 답을 못 가져왔어요. 잠시 후 다시 물어봐 주세요.", 502)
            continue  # 모델 없음·과부하 → 다음 모델로 한 번 더 시도
        except Exception:  # noqa: BLE001 — URLError/타임아웃 등 네트워크 장애
            raise _RkChatError("llm_unavailable", "AI 답변 서버에 연결하지 못했어요. 잠시 후 다시 물어봐 주세요.", 502) from None
        try:
            doc = json.loads(raw.decode("utf-8"))
            content = doc["choices"][0]["message"].get("content") or ""
        except Exception:  # noqa: BLE001
            last_error = _RkChatError("llm_failed", "지금은 답을 못 가져왔어요. 잠시 후 다시 물어봐 주세요.", 502)
            continue
        answer = _rk_clean_answer(content)
        if answer:
            return answer, model
        last_error = _RkChatError("llm_failed", "지금은 답을 못 가져왔어요. 잠시 후 다시 물어봐 주세요.", 502)
    raise last_error or _RkChatError("llm_failed", "지금은 답을 못 가져왔어요. 잠시 후 다시 물어봐 주세요.", 502)


def _rk_news_answer(news_feed: Optional[dict]) -> tuple[str, list[dict]]:
    items = [it for it in ((news_feed or {}).get("items") or []) if isinstance(it, dict)]
    top = [it for it in items if str(it.get("title") or "").strip()][:ROKID_BOARD_NEWS_LIMIT]
    if not top:
        return "지금은 뉴스를 불러오지 못했어요. 잠시 후 다시 물어봐 주세요.", []
    ordinals = ("첫째", "둘째", "셋째")
    parts = [f"{ordinals[i]}, {_rk_short(it.get('title') or '', 50)}" for i, it in enumerate(top)]
    answer = "오늘 주요 뉴스예요. " + ". ".join(parts) + "."
    extra = [{
        "title": _rk_short(it.get("title") or "", 80),
        "summary": _rk_short(it.get("summary") or "", 120),
    } for it in top]
    return answer, extra


def _rk_outing_answer(text: str, outing_feed: Optional[dict]) -> tuple[str, list[dict]]:
    items = [it for it in ((outing_feed or {}).get("items") or []) if isinstance(it, dict)]
    cond = _eo_parse_conditions(text)
    matched = [it for _idx, it in _eo_match_items(items, cond)]
    label = _eo_filter_label(cond)

    def headline(it: dict) -> str:
        title = " ".join(str(it.get("shortTitle") or it.get("title") or "").split())
        place = " ".join(str(it.get("place") or "").split())
        return f"{title}, {place}" if place else title

    if not matched:
        top = items[:ROKID_BOARD_OUTING_LIMIT]
        if not top:
            return "지금은 갈 만한 곳을 불러오지 못했어요. 잠시 후 다시 물어봐 주세요.", []
        parts = [f"{label} 조건에 맞는 곳은 없어요. 대신 오늘은 {headline(top[0])}."]
    else:
        top = matched[:ROKID_BOARD_OUTING_LIMIT]
        if label == "전체":
            parts = [f"오늘 갈 만한 곳이에요. {headline(top[0])}."]
        else:
            parts = [f"{label} 기준으로는 {headline(top[0])}."]
    first_blurb = _rk_first_sentence(top[0].get("blurb") or top[0].get("note") or "")
    if first_blurb:
        parts.append(first_blurb if first_blurb.endswith((".", "!", "?", "。")) else first_blurb + ".")
    if len(top) > 1:
        parts.append(f"그리고 {headline(top[1])}도 있어요.")
    answer = " ".join(parts)
    extra = [{
        "title": " ".join(str(it.get("title") or it.get("shortTitle") or "").split()),
        "place": " ".join(str(it.get("place") or "").split()),
        "summary": " ".join(str(it.get("blurb") or it.get("note") or "").split()),
        "link": str(it.get("link") or ""),
    } for it in top]
    return answer, extra


def _rk_delegate_to_office(transcript: str) -> Optional[str]:
    """피클 업무 위임: AI 비서실 chat_send 저장 로직을 그대로 써서 대표님 메시지와
    pickle 앞 pending 을 만든다. 저장이 실패하면 메모리 상태를 되돌리고 예외를 올린다."""
    message = (ROKID_DELEGATED_PREFIX + transcript).strip()[:8000]
    state = store.state
    _ensure_state(state)
    with store.lock:
        prev_items_len = len(state["items"])
        prev_next_seq = state["next_seq"]
        prev_meetings = set(state["meetings"].keys())
    try:
        result = chat_send(SendIn(message=message, target="pickle", participants=["pickle"]),
                           email="rokid-glasses")
    except Exception:  # noqa: BLE001 — HTTPException 포함
        with store.lock:
            del state["items"][prev_items_len:]
            state["next_seq"] = prev_next_seq
            for mid in [m for m in state["meetings"] if m not in prev_meetings]:
                del state["meetings"][mid]
        raise
    return result.get("meeting_id")


def _rk_audio_format(mime_type: str, fmt: str = "") -> str:
    """mime_type/format → Whisper 업로드 확장자. 모르면 빈 문자열(파일명·기본 wav 폴백)."""
    f = str(fmt or "").strip().lower().lstrip(".")
    if f in EVEN_OUTING_AUDIO_TYPES:
        return f
    m = str(mime_type or "").split(";")[0].strip().lower()
    aliases = {
        "audio/x-wav": "wav", "audio/wave": "wav", "audio/vnd.wave": "wav",
        "audio/mp3": "mp3", "audio/x-m4a": "m4a", "audio/m4a": "m4a", "audio/x-flac": "flac",
    }
    if m in aliases:
        return aliases[m]
    for key, (mime, _ext) in EVEN_OUTING_AUDIO_TYPES.items():
        if m == mime:
            return key
    return ""


def _rk_payload(ok: bool, mode: str, transcript: str, answer: str, t0: float,
                provider: str, **extra) -> dict:
    payload = {
        "ok": bool(ok),
        "mode": mode,
        "transcript": transcript,
        "answer": answer,
        "latency_ms": int(round((time.perf_counter() - t0) * 1000)),
        "provider": provider,
    }
    payload.update(extra)
    return payload


def _rk_error_json(headers: dict, t0: float, status_code: int, code: str, answer: str,
                   mode: str = "instant", provider: str = "cache",
                   transcript: str = "", **extra) -> JSONResponse:
    return JSONResponse(
        status_code=status_code,
        content=_rk_payload(False, mode, transcript, answer, t0, provider,
                            error=code, detail=answer, **extra),
        headers=headers,
    )


@app.get("/rokid/board")
def rokid_board(request: Request):
    """Rokid AI 글래스 홈 화면용 공개 보드 (시계·날짜·뉴스 3건·갈 만한 곳 2곳)."""
    now_kst = _ew_kst_now()
    news_feed = _ew_get_feed()
    outing_feed = _eo_get_places_feed()
    payload = _rk_build_board(news_feed, outing_feed, now_kst)
    return JSONResponse(content=payload, headers=_eo_cors_headers(request))


@app.post("/rokid/ask")
async def rokid_ask(request: Request):
    """Rokid AI 글래스 하이브리드 질의 — STT → 의도 라우팅(위임·뉴스·갈 만한 곳·즉답)."""
    t0 = time.perf_counter()
    headers = _eo_cors_headers(request)
    if not _rk_authorized(request):
        return _rk_error_json(headers, t0, 401, "auth_failed", "안경 인증 키가 필요해요.")
    try:
        rate_limit(request)  # 공개 엔드포인트의 Groq 비용 보호
    except HTTPException:
        return _rk_error_json(headers, t0, 429, "rate_limited", "질문이 너무 많아요. 잠시 후 다시 물어봐 주세요.")

    content_type = (request.headers.get("content-type") or "").lower()
    text = ""
    audio_bytes: Optional[bytes] = None
    audio_filename = "voice.wav"
    audio_mime = ""
    audio_format = ""

    if "multipart/form-data" in content_type or "application/x-www-form-urlencoded" in content_type:
        try:
            form = await request.form()
        except Exception:  # noqa: BLE001 — 깨진 multipart
            return _rk_error_json(headers, t0, 400, "invalid_request", "요청을 읽지 못했어요. 다시 말해 주세요.")
        upload = form.get("audio")
        if upload is None:
            upload = form.get("file")
        if upload is not None and hasattr(upload, "read"):
            try:
                audio_bytes = await upload.read()
            except Exception:  # noqa: BLE001
                return _rk_error_json(headers, t0, 400, "invalid_audio", "녹음을 읽지 못했어요. 다시 말해 주세요.")
            audio_filename = str(getattr(upload, "filename", None) or "voice.wav")
            audio_mime = str(getattr(upload, "content_type", None) or "")
        t = form.get("text")
        if isinstance(t, str):
            text = " ".join(t.split())
        m = form.get("mime_type") or form.get("content_type")
        if isinstance(m, str) and m.strip():
            audio_mime = m.strip()
        f = form.get("format")
        if isinstance(f, str):
            audio_format = f.strip().lower()
        if audio_bytes is None:
            ab64 = form.get("audio_b64") or form.get("audio_base64")
            if isinstance(ab64, str) and ab64.strip():
                try:
                    audio_bytes = base64.b64decode(ab64, validate=False)
                except Exception:  # noqa: BLE001
                    return _rk_error_json(headers, t0, 400, "invalid_audio", "녹음을 읽지 못했어요. 다시 말해 주세요.")
                audio_filename = f"voice.{audio_format or 'wav'}"
    else:
        try:
            body = await request.json()
        except Exception:  # noqa: BLE001
            return _rk_error_json(headers, t0, 400, "invalid_json", "요청을 읽지 못했어요. 다시 말해 주세요.")
        if not isinstance(body, dict):
            return _rk_error_json(headers, t0, 400, "invalid_request", "요청을 읽지 못했어요. 다시 말해 주세요.")
        t = body.get("text")
        if isinstance(t, str):
            text = " ".join(t.split())
        m = body.get("mime_type") or body.get("content_type")
        if isinstance(m, str):
            audio_mime = m.strip()
        f = body.get("format")
        if isinstance(f, str):
            audio_format = f.strip().lower()
        ab64 = body.get("audio_b64") or body.get("audio_base64")
        if isinstance(ab64, str) and ab64.strip():
            try:
                audio_bytes = base64.b64decode(ab64, validate=False)
            except Exception:  # noqa: BLE001
                return _rk_error_json(headers, t0, 400, "invalid_audio", "녹음을 읽지 못했어요. 다시 말해 주세요.")
            audio_filename = str(body.get("filename") or f"voice.{audio_format or 'wav'}")
            if not audio_mime:
                audio_mime = str(body.get("content_type") or "")

    text = text.strip()[:ROKID_MAX_TEXT_LEN]
    transcript = ""

    if audio_bytes:
        if len(audio_bytes) > ROKID_MAX_AUDIO_BYTES:
            return _rk_error_json(headers, t0, 413, "audio_too_large", "말이 너무 길었어요. 짧게 다시 말해 주세요.")
        api_key = env("GROQ_API_KEY") or env("GROQ_WHISPER_API_KEY")
        if not api_key:
            return _rk_error_json(headers, t0, 503, "stt_not_configured",
                                  "지금은 음성 인식을 쓰기 어려워요. 글로 물어봐 주세요.")
        stt_format = _rk_audio_format(audio_mime, audio_format)
        try:
            transcript = await run_in_threadpool(
                _eo_groq_transcribe, audio_bytes, audio_filename,
                audio_mime or "audio/wav", stt_format, api_key,
            )
        except _EoSttError as exc:
            if not text:  # 글이 함께 들어왔으면 글로 처리한다
                return _rk_error_json(
                    headers, t0, exc.status_code, exc.code,
                    _ROKID_STT_ANSWERS.get(exc.code, "잘 못 들었어요. 다시 말해 주세요."),
                    provider="groq",
                )
        transcript = " ".join(str(transcript or "").split())[:ROKID_MAX_TEXT_LEN] or text
    else:
        transcript = text

    if not transcript:
        return _rk_error_json(headers, t0, 422, "no_speech", "잘 못 들었어요. 다시 말해 주세요.")

    # 1) 피클 업무 위임 → AI 비서실 기록
    if _ROKID_RE_DELEGATED.search(transcript):
        try:
            meeting_id = await run_in_threadpool(_rk_delegate_to_office, transcript)
        except Exception:  # noqa: BLE001 — 내부 DB 오류도 500 대신 안내 메시지로 안전 응답
            return JSONResponse(
                status_code=200,
                content=_rk_payload(False, "delegated", transcript,
                                    "지금은 비서실 연결이 원활하지 않아요. 잠시 후 다시 말해 주세요.",
                                    t0, "ai-office", error="delegation_failed",
                                    detail="지금은 비서실 연결이 원활하지 않아요. 잠시 후 다시 말해 주세요."),
                headers=headers,
            )
        return JSONResponse(
            content=_rk_payload(True, "delegated", transcript, ROKID_DELEGATED_REPLY,
                                t0, "ai-office", meeting_id=meeting_id),
            headers=headers,
        )

    # 2) 뉴스 질문 → 오늘 Even news.json 상위 3건
    if _ROKID_RE_NEWS.search(transcript):
        feed = await run_in_threadpool(_ew_get_feed)
        answer, news_items = _rk_news_answer(feed)
        return JSONResponse(
            content=_rk_payload(True, "news", transcript, answer, t0, "cache", items=news_items),
            headers=headers,
        )

    # 3) 갈 만한 곳 → 오늘 갈 만한 곳 데이터 매칭
    if _ROKID_RE_OUTING.search(transcript):
        feed = await run_in_threadpool(_eo_get_places_feed)
        answer, places = _rk_outing_answer(transcript, feed)
        return JSONResponse(
            content=_rk_payload(True, "outing", transcript, answer, t0, "cache", items=places),
            headers=headers,
        )

    # 4) 일반 질문 → Groq Chat Completions 즉답
    api_key = env("GROQ_API_KEY") or env("GROQ_WHISPER_API_KEY")
    if not api_key:
        return _rk_error_json(headers, t0, 503, "llm_not_configured",
                              "지금은 답변 기능을 준비 중이에요. 잠시 후 다시 물어봐 주세요.",
                              mode="instant", provider="groq", transcript=transcript)
    try:
        answer, model = await run_in_threadpool(_rk_groq_chat, transcript, api_key)
    except _RkChatError as exc:
        return JSONResponse(
            status_code=exc.status_code,
            content=_rk_payload(False, "instant", transcript, exc.message, t0, "groq",
                                error=exc.code, detail=exc.message),
            headers=headers,
        )
    return JSONResponse(
        content=_rk_payload(True, "instant", transcript, answer, t0, "groq", model=model),
        headers=headers,
    )


# ---------------------------------------------------------------- Even G2 애플뮤직 가사·번역 (MusicKit)
# GET  /music/developer-token : Apple MusicKit JS용 ES256 Developer Token 발급.
#   환경변수 MUSICKIT_TEAM_ID · MUSICKIT_KEY_ID · MUSICKIT_PRIVATE_KEY(.p8 PEM, \n 이스케이프 복원).
#   하나라도 없으면 503 {"ok": false, "error": "musickit_not_configured", "missing": [...]}.
#   토큰 유효기간 12시간, 만료 1시간 전부터 재발급(인메모리 캐시).
# POST /music/translate-lyrics : 가사 줄별 한국어 번역 + 한글 발음(음역).
#   요청 {"lines": [...], "title": "...", "artist": "...", "include_pronunciation": true} (최대 200줄, 빈 줄 유지).
#   응답 {"ok": true, "translations": [...], "pronunciations": [...], "lang": "en|ja|ko|mixed|unknown",
#         "provider": "...", "cached": false}.
#   - translations: 줄별 자연스러운 한국어 번역(빈 줄·한국어 전용 줄·간주 줄은 "").
#   - pronunciations: 영어·일본어 원문의 한글 발음(빈 줄·한국어 전용 줄·간주 줄은 "").
#     include_pronunciation=false 로 보내면 LLM에 발음을 요청하지 않고 응답에서도 생략한다.
#   우선순위: Groq Chat Completions(GROQ_API_KEY) → Google 공개 번역 폴백(발음은 빈 문자열).
#   (title, artist, sha256(lines), include_pronunciation) 기준 인메모리 LRU 100곡 캐시.

MUSICKIT_TOKEN_ENV_KEYS = ("MUSICKIT_TEAM_ID", "MUSICKIT_KEY_ID", "MUSICKIT_PRIVATE_KEY")
MUSICKIT_TOKEN_TTL = 12 * 60 * 60          # 12시간
MUSICKIT_TOKEN_REFRESH_MARGIN = 60 * 60    # 만료 1시간 전부터 재발급

MUSIC_MAX_LINES = 200
MUSIC_MAX_TOTAL_CHARS = 20000
MUSIC_MAX_META_CHARS = 120
MUSIC_CACHE_MAX_SONGS = 100
MUSIC_LLM_BATCH_LINES = 20
MUSIC_LLM_TIMEOUT = 15                     # 모델 1회 호출 타임아웃(초)
MUSIC_LLM_TOTAL_BUDGET = 25                # 요청 1건의 LLM 전체 시간 예산(초)
MUSIC_GOOGLE_TRANSLATE_URL = "https://translate.googleapis.com/translate_a/single"
MUSIC_GOOGLE_TIMEOUT = 8
MUSIC_GOOGLE_CONCURRENCY = 6
MUSIC_MAX_RESPONSE_BYTES = 1024 * 1024
MUSIC_GROQ_CHAT_URL = "https://api.groq.com/openai/v1/chat/completions"
MUSIC_OPENAI_CHAT_URL = "https://api.openai.com/v1/chat/completions"
# Groq 키에서 /v1/models 로 확인된 모델 우선(openai/gpt-oss-20b · qwen/qwen3.8-27b · openai/gpt-oss-120b).
# MUSIC_TRANSLATE_MODEL 환경변수로 맨 앞 모델을 바꿀 수 있다.
MUSIC_GROQ_MODELS = (
    "openai/gpt-oss-20b",
    "qwen/qwen3.8-27b",
    "openai/gpt-oss-120b",
    "llama-3.3-70b-versatile",
    "llama-3.1-8b-instant",
)
MUSIC_OPENAI_MODELS = (
    "gpt-4o-mini",
    "gpt-4.1-mini",
    "gpt-4o",
)
MUSIC_TRANSLATE_SYSTEM_PROMPT = (
    "You are a professional lyric translator and pronunciation guide for English and Japanese songs. "
    "For every lyric line produce two things: (1) a natural, idiomatic Korean translation that can be shown "
    "on smart-glasses subtitles, and (2) the Korean Hangul pronunciation (transliteration) of the ORIGINAL "
    "line written the way a Korean speaker would sing it. "
    "Pronunciation rules: write the original English or Japanese sound in Hangul letters, never in Latin letters; "
    "for Japanese read kanji the Japanese way and write kana phonetically in Hangul. "
    "Examples: \"Hello, it's me\" -> translations \"안녕, 나야\", pronunciations \"헬로, 잇츠 미\"; "
    "\"君の名は\" -> \"너의 이름은\", \"키미노 나와\"; \"ありがとう\" -> \"고마워\", \"아리가토\". "
    "Keep the meaning, emotion and tone of each line; keep the same order and the exact same number of lines. "
    "Do not merge or split lines, do not add notes, numbering, quotes or explanations. "
    "If an input line is blank, already Korean only, or an instrumental/music-symbol line, output an empty string "
    "for both fields of that line. "
    "Reply with ONLY a strict JSON object (no markdown code fence) of the form "
    "{\"translations\": [\"...\"], \"pronunciations\": [\"...\"]} with exactly one string per input line in each array."
)
MUSIC_TRANSLATE_SYSTEM_PROMPT_ONLY = (
    "You are a professional lyric translator for English and Japanese songs. "
    "Translate every lyric line into natural, idiomatic Korean that can be shown on smart-glasses subtitles. "
    "Keep the meaning, emotion and tone of each line; keep the same order and the exact same number of lines. "
    "Do not merge or split lines, do not add notes, numbering, quotes or explanations. "
    "If an input line is blank, already Korean only, or an instrumental/music-symbol line, output an empty string for it. "
    "Reply with ONLY a strict JSON object (no markdown code fence) of the form "
    "{\"translations\": [\"...\"]} with exactly one string per input line."
)

_musickit_token_cache: dict = {"token": None, "expires_at": 0, "fingerprint": ""}
_musickit_token_lock = threading.Lock()
_music_lyrics_cache: "OrderedDict[tuple, dict]" = OrderedDict()
_music_lyrics_lock = threading.Lock()


class _MusicKitNotConfigured(Exception):
    def __init__(self, missing: list[str]):
        super().__init__("musickit_not_configured")
        self.missing = missing


class _MusicKitKeyError(Exception):
    def __init__(self, reason: str):
        super().__init__(reason)
        self.reason = reason


class _MxTranslateError(Exception):
    def __init__(self, code: str, message: str, status_code: int):
        super().__init__(message)
        self.code = code
        self.message = message
        self.status_code = status_code


class _MxLlmUnavailable(Exception):
    """이번 요청에서 LLM 번역을 쓸 수 없음 → Google 폴백."""


def _mx_now() -> float:
    return time.time()


def _mx_restore_pem(raw: str) -> str:
    """환경변수에 담긴 PEM 문자열을 복원한다. 리터럴 \\n 이스케이프·앞뒤 따옴표·한 줄 PEM 모두 허용."""
    pem = str(raw or "").strip()
    if len(pem) >= 2 and pem[0] == pem[-1] and pem[0] in ("'", '"'):
        pem = pem[1:-1].strip()
    pem = (pem.replace("\\r\\n", "\n").replace("\\n", "\n")
              .replace("\r\n", "\n").replace("\r", "\n"))
    if "-----BEGIN" in pem and "\n" not in pem:
        m = re.search(r"-----BEGIN ([A-Z0-9 ]+)-----(.*?)-----END \1-----", pem)
        if m:
            body = re.sub(r"\s+", "", m.group(2))
            wrapped = "\n".join(body[i:i + 64] for i in range(0, len(body), 64))
            pem = f"-----BEGIN {m.group(1)}-----\n{wrapped}\n-----END {m.group(1)}-----"
    pem = pem.strip()
    if pem and not pem.endswith("\n"):
        pem += "\n"
    return pem


def _mx_b64url(data: bytes) -> str:
    return base64.urlsafe_b64encode(data).rstrip(b"=").decode("ascii")


def _mx_sign_developer_token(team_id: str, key_id: str, pem_text: str, now_ts: float) -> tuple[str, int]:
    """ES256(ECDSA P-256/SHA-256) JWT 생성. Apple MusicKit 요구 형식(header alg·kid, payload iss·iat·exp)."""
    try:
        from cryptography.hazmat.primitives import hashes, serialization
        from cryptography.hazmat.primitives.asymmetric import ec
        from cryptography.hazmat.primitives.asymmetric.utils import decode_dss_signature
    except Exception:  # noqa: BLE001 — 라이브러리 미설치
        raise RuntimeError("cryptography_unavailable") from None
    try:
        private_key = serialization.load_pem_private_key(pem_text.encode("utf-8"), password=None)
    except Exception:  # noqa: BLE001 — 깨진 PEM·암호화된 키
        raise _MusicKitKeyError("invalid_pem") from None
    if not isinstance(private_key, ec.EllipticCurvePrivateKey) or not isinstance(private_key.curve, ec.SECP256R1):
        raise _MusicKitKeyError("not_p256")
    now_i = int(now_ts)
    expires_at = now_i + MUSICKIT_TOKEN_TTL
    header = {"alg": "ES256", "kid": key_id}
    payload = {"iss": team_id, "iat": now_i, "exp": expires_at}
    signing_input = (
        _mx_b64url(json.dumps(header, separators=(",", ":"), ensure_ascii=False).encode("utf-8"))
        + "."
        + _mx_b64url(json.dumps(payload, separators=(",", ":"), ensure_ascii=False).encode("utf-8"))
    )
    der_sig = private_key.sign(signing_input.encode("ascii"), ec.ECDSA(hashes.SHA256()))
    r, s = decode_dss_signature(der_sig)
    raw_sig = r.to_bytes(32, "big") + s.to_bytes(32, "big")  # JWS ES256 = R||S 64바이트
    return f"{signing_input}.{_mx_b64url(raw_sig)}", expires_at


def _mx_get_developer_token(now_ts: Optional[float] = None) -> tuple[str, int]:
    """(token, expires_at) 반환. 캐시가 유효하면 재사용하고 만료 1시간 전부터 재발급한다."""
    now = float(_mx_now() if now_ts is None else now_ts)
    team_id = env("MUSICKIT_TEAM_ID")
    key_id = env("MUSICKIT_KEY_ID")
    raw_key = env("MUSICKIT_PRIVATE_KEY")
    values = {"MUSICKIT_TEAM_ID": team_id, "MUSICKIT_KEY_ID": key_id, "MUSICKIT_PRIVATE_KEY": raw_key}
    missing = [name for name in MUSICKIT_TOKEN_ENV_KEYS if not values[name]]
    if missing:
        raise _MusicKitNotConfigured(missing)
    pem = _mx_restore_pem(raw_key)
    fingerprint = hashlib.sha256(f"{team_id}\n{key_id}\n{pem}".encode("utf-8")).hexdigest()
    with _musickit_token_lock:
        cached = _musickit_token_cache
        expires_at = float(cached.get("expires_at") or 0)
        if (cached.get("token") and cached.get("fingerprint") == fingerprint
                and now < expires_at - MUSICKIT_TOKEN_REFRESH_MARGIN):
            return str(cached["token"]), int(expires_at)
        token, new_expires_at = _mx_sign_developer_token(team_id, key_id, pem, now)
        _musickit_token_cache.update({"token": token, "expires_at": new_expires_at, "fingerprint": fingerprint})
        return token, new_expires_at


@app.get("/music/developer-token")
def music_developer_token(request: Request):
    """Apple MusicKit JS용 Developer Token(ES256 JWT) 공개 발급."""
    headers = _eo_cors_headers(request)
    try:
        token, expires_at = _mx_get_developer_token()
    except _MusicKitNotConfigured as exc:
        return _eo_json_error(503, "musickit_not_configured", "MusicKit 토큰 설정이 필요합니다",
                              headers, missing=exc.missing)
    except _MusicKitKeyError as exc:
        return _eo_json_error(503, "musickit_key_invalid", "MusicKit 개인 키를 읽지 못했습니다",
                              headers, reason=exc.reason)
    except RuntimeError:
        return _eo_json_error(503, "musickit_crypto_unavailable", "MusicKit 서명 라이브러리를 사용할 수 없습니다", headers)
    return JSONResponse(content={"ok": True, "token": token, "expires_at": expires_at}, headers=headers)


# ---------------------------------------------------------------- 가사 번역

# 한글 음절·자모, 라틴 문자, 가나, CJK 한자 감지.
_MX_HANGUL_RE = re.compile(r"[\u1100-\u11ff\u3130-\u318f\uac00-\ud7a3]")
_MX_LATIN_RE = re.compile(r"[A-Za-z]")
_MX_KANA_RE = re.compile(r"[\u3040-\u30ff\u31f0-\u31ff\uff66-\uff9f]")
_MX_CJK_RE = re.compile(r"[\u3400-\u4dbf\u4e00-\u9fff\uf900-\ufaff]")
_MX_MUSIC_SYMBOL_RE = re.compile(r"[\u266a\u266b\u2669\u266c\U0001f3b5\U0001f3b6\U0001f3bc]")
_MX_INSTRUMENTAL_WORD_RE = re.compile(
    r"^[\[\(\u3010\uff08]?\s*(instrumental|inst\.?|interlude|musical\s+break|music|\ubc18\uc8fc|\uac04\uc8fc|\u524d\u594f|\u9593\u594f|\u30bd\ub85c)\s*[\]\)\u3011\uff09]?$",
    re.IGNORECASE,
)


def _mx_is_korean_only(line: str) -> bool:
    """한글만으로 된 줄(영어·일본어 문자가 섞이지 않음). 번역·발음 모두 빈 문자열로 둔다."""
    if not _MX_HANGUL_RE.search(line):
        return False
    return not (_MX_LATIN_RE.search(line) or _MX_KANA_RE.search(line) or _MX_CJK_RE.search(line))


def _mx_is_instrumental(line: str) -> bool:
    """음표 기호뿐이거나 [Instrumental]·간주 같은 간주 표기인 줄."""
    s = line.strip()
    if not s:
        return False
    if _MX_INSTRUMENTAL_WORD_RE.match(s):
        return True
    if _MX_MUSIC_SYMBOL_RE.search(s) and not (_MX_LATIN_RE.search(s) or _MX_HANGUL_RE.search(s)
                                              or _MX_KANA_RE.search(s) or _MX_CJK_RE.search(s) or re.search(r"\d", s)):
        return True
    return False


def _mx_line_needs_llm(line: str) -> bool:
    """LLM에 보내는 줄: 비어 있지 않고, 한국어 전용도 간주 줄도 아닌 줄."""
    return bool(line.strip()) and not _mx_is_korean_only(line) and not _mx_is_instrumental(line)


def _mx_detect_lang(lines: list[str]) -> str:
    """줄들에서 감지한 노래 언어: en · ja · ko · mixed · unknown."""
    seen: list[str] = []
    for line in lines:
        if not _mx_line_needs_llm(line):
            continue
        if _MX_KANA_RE.search(line) or _MX_CJK_RE.search(line):
            seen.append("ja")
        elif _MX_LATIN_RE.search(line):
            seen.append("en")
    if not seen:
        if any(_MX_HANGUL_RE.search(line) for line in lines):
            return "ko"
        return "unknown"
    return seen[0] if len(set(seen)) == 1 else "mixed"


def _mx_system_prompt(include_pronunciation: bool) -> str:
    return MUSIC_TRANSLATE_SYSTEM_PROMPT if include_pronunciation else MUSIC_TRANSLATE_SYSTEM_PROMPT_ONLY


def _mx_cache_key(lines: list[str], title: str, artist: str, include_pronunciation: bool = True) -> tuple:
    digest = hashlib.sha256("\n".join(lines).encode("utf-8")).hexdigest()
    return (title.strip().lower(), artist.strip().lower(), digest, bool(include_pronunciation))


def _mx_cache_get(key: tuple) -> Optional[dict]:
    with _music_lyrics_lock:
        hit = _music_lyrics_cache.get(key)
        if hit is None:
            return None
        _music_lyrics_cache.move_to_end(key)
        translations = list(hit["translations"])
        pronunciations = hit.get("pronunciations")
        if pronunciations is None:
            pronunciations = [""] * len(translations)
        return {"translations": translations, "pronunciations": list(pronunciations), "provider": hit["provider"]}


def _mx_cache_put(key: tuple, value: dict) -> None:
    translations = list(value["translations"])
    pronunciations = value.get("pronunciations")
    if pronunciations is None:
        pronunciations = [""] * len(translations)
    with _music_lyrics_lock:
        _music_lyrics_cache[key] = {"translations": translations,
                                    "pronunciations": list(pronunciations),
                                    "provider": value["provider"]}
        _music_lyrics_cache.move_to_end(key)
        while len(_music_lyrics_cache) > MUSIC_CACHE_MAX_SONGS:
            _music_lyrics_cache.popitem(last=False)


def _mx_llm_backends() -> list[dict]:
    """설정된 LLM 백엔드 목록(우선순위 순). Render에는 GROQ_API_KEY가 설정되어 있다."""
    backends: list[dict] = []
    preferred = env("MUSIC_TRANSLATE_MODEL")
    groq_key = env("GROQ_API_KEY") or env("GROQ_WHISPER_API_KEY")
    if groq_key:
        models = ([preferred] if preferred else []) + list(MUSIC_GROQ_MODELS)
        backends.append({"provider": "groq", "url": MUSIC_GROQ_CHAT_URL, "key": groq_key,
                         "models": list(dict.fromkeys(models))})
    openai_key = env("OPENAI_API_KEY")
    if openai_key:
        models = ([preferred] if preferred else []) + list(MUSIC_OPENAI_MODELS)
        backends.append({"provider": "openai", "url": MUSIC_OPENAI_CHAT_URL, "key": openai_key,
                         "models": list(dict.fromkeys(models))})
    return backends


def _mx_coerce_string_list(value: list) -> list[str]:
    out: list[str] = []
    for item in value:
        if item is None:
            out.append("")
        elif isinstance(item, str):
            out.append(item)
        else:
            raise ValueError("non_string_item")
    return out


def _mx_parse_lyrics_json(content: str) -> tuple[Optional[list[str]], Optional[list[str]]]:
    """LLM 응답에서 (translations, pronunciations) 를 꺼낸다.

    - 새 형식: {"translations": [...], "pronunciations": [...]} (키 이름 변형 허용)
    - 구 형식(모델이 배열만 준 경우): JSON 배열 → translations 로 보고 pronunciations 는 None
    - 앞뒤 설명·마크다운 코드 펜스가 붙어도 JSON 부분만 추출.
    """
    text = str(content or "").strip()
    text = re.sub(r"^```(?:json)?\s*", "", text)
    text = re.sub(r"\s*```$", "", text).strip()
    doc = None
    try:
        doc = json.loads(text)
    except Exception:  # noqa: BLE001 — 앞뒤에 설명이 붙은 응답
        doc = None
    if doc is None:
        candidates: list[str] = []
        for open_ch, close_ch in (("{", "}"), ("[", "]")):
            start, end = text.find(open_ch), text.rfind(close_ch)
            if 0 <= start < end:
                candidates.append(text[start:end + 1])
        for cand in candidates:
            try:
                doc = json.loads(cand)
                break
            except Exception:  # noqa: BLE001
                doc = None
        if doc is None:
            raise ValueError("no_json") from None
    if isinstance(doc, list):
        return _mx_coerce_string_list(doc), None
    if not isinstance(doc, dict):
        raise ValueError("not_json_object")
    translations: Optional[list[str]] = None
    for field in ("translations", "translation", "lines", "result", "items"):
        value = doc.get(field)
        if isinstance(value, list):
            translations = _mx_coerce_string_list(value)
            break
    pronunciations: Optional[list[str]] = None
    for field in ("pronunciations", "pronunciation", "pronunciation_ko", "romanizations",
                  "romanization", "transliterations", "transliteration", "phonetics"):
        value = doc.get(field)
        if isinstance(value, list):
            pronunciations = _mx_coerce_string_list(value)
            break
    if translations is None and pronunciations is None:
        raise ValueError("missing_arrays")
    return translations, pronunciations


def _mx_parse_translation_array(content: str) -> list[str]:
    """구 이름 유지: 번역 배열만 꺼낸다(발음은 무시)."""
    translations, _pronunciations = _mx_parse_lyrics_json(content)
    if translations is None:
        raise ValueError("not_a_list")
    return translations


def _mx_clean_translation(text: str) -> str:
    return re.sub(r"\s*\n\s*", " ", str(text or "")).strip()


def _mx_llm_chat(url: str, key: str, model: str, lines: list[str], title: str, artist: str,
                 include_pronunciation: bool = True) -> tuple[list[str], list[str]]:
    """LLM 1회 호출로 (한국어 번역 배열, 한글 발음 배열)을 받는다. 번역 줄 수가 다르면 ValueError.

    모델이 예전처럼 배열 하나만 주거나 발음 배열이 없으면 번역만 살리고 발음은 빈 문자열로 둔다.
    """
    is_oss = "gpt-oss" in model
    payload = {
        "model": model,
        "messages": [
            {"role": "system", "content": _mx_system_prompt(include_pronunciation)},
            {"role": "user", "content": json.dumps(
                {"title": title, "artist": artist, "lines": lines}, ensure_ascii=False)},
        ],
        "temperature": 0.3,
        "max_tokens": max(512, min(6000, len(lines) * 160 + 300)),
    }
    if is_oss:
        payload["reasoning_effort"] = "low"
    request = urllib.request.Request(
        url,
        data=json.dumps(payload).encode("utf-8"),
        method="POST",
        headers={
            "Authorization": f"Bearer {key}",
            "Content-Type": "application/json",
            "Accept": "application/json",
            "User-Agent": "ai-office-relay-music-lyrics/1.0",
        },
    )
    with urllib.request.urlopen(request, timeout=MUSIC_LLM_TIMEOUT) as resp:
        raw = resp.read(MUSIC_MAX_RESPONSE_BYTES + 1)
    if len(raw) > MUSIC_MAX_RESPONSE_BYTES:
        raise ValueError("response_too_large")
    doc = json.loads(raw.decode("utf-8"))
    content = doc["choices"][0]["message"].get("content") or ""
    parsed_translations, parsed_pronunciations = _mx_parse_lyrics_json(content)
    if parsed_translations is None or len(parsed_translations) != len(lines):
        raise ValueError("line_count_mismatch")
    translations = [_mx_clean_translation(x) for x in parsed_translations]
    if not include_pronunciation:
        return translations, [""] * len(lines)
    if parsed_pronunciations is None or len(parsed_pronunciations) != len(lines):
        pronunciations = [""] * len(lines)   # 한 배열만 온 응답은 번역만 살리고 발음은 비운다
    else:
        pronunciations = [_mx_clean_translation(x) for x in parsed_pronunciations]
    return translations, pronunciations


def _mx_llm_translate(lines: list[str], title: str, artist: str, backends: list[dict],
                      deadline: float, include_pronunciation: bool = True
                      ) -> tuple[list[str], list[str], str, str]:
    """(translations, pronunciations, provider, model). 모든 후보 실패 시 _MxLlmUnavailable."""
    for backend in backends:
        for model in backend["models"]:
            if _mx_now() >= deadline:
                raise _MxLlmUnavailable("time_budget")
            try:
                translations, pronunciations = _mx_llm_chat(
                    backend["url"], backend["key"], model, lines, title, artist, include_pronunciation)
                return translations, pronunciations, backend["provider"], model
            except urllib.error.HTTPError as exc:
                try:
                    exc.read(2048)
                except Exception:  # noqa: BLE001
                    pass
                if exc.code in (401, 403):
                    break  # 이 백엔드 키 인증 실패 → 다음 백엔드
                continue      # 모델 없음·과부하·429 → 다음 모델
            except ValueError:
                continue      # JSON 파싱 실패·줄 수 불일치 → 다음 모델
            except Exception:  # noqa: BLE001 — URLError·타임아웃 등 네트워크 장애
                raise _MxLlmUnavailable("network") from None
    raise _MxLlmUnavailable("all_models_failed")


def _mx_google_translate_line(text: str) -> str:
    params = urllib.parse.urlencode({"client": "gtx", "sl": "auto", "tl": "ko", "dt": "t", "q": text})
    request = urllib.request.Request(
        f"{MUSIC_GOOGLE_TRANSLATE_URL}?{params}",
        headers={"User-Agent": "ai-office-relay-music-lyrics/1.0", "Accept": "application/json"},
    )
    with urllib.request.urlopen(request, timeout=MUSIC_GOOGLE_TIMEOUT) as resp:
        raw = resp.read(MUSIC_MAX_RESPONSE_BYTES + 1)
    if len(raw) > MUSIC_MAX_RESPONSE_BYTES:
        raise ValueError("response_too_large")
    doc = json.loads(raw.decode("utf-8"))
    segments = doc[0] if isinstance(doc, list) and doc else None
    if not isinstance(segments, list) or not segments:
        raise ValueError("unexpected_response")
    out = "".join(str(seg[0]) for seg in segments
                  if isinstance(seg, list) and seg and isinstance(seg[0], str))
    out = _mx_clean_translation(out)
    if not out:
        raise ValueError("empty_translation")
    return out


def _mx_google_translate_lines(lines: list[str]) -> list[str]:
    if not lines:
        return []
    try:
        if len(lines) == 1:
            return [_mx_google_translate_line(lines[0])]
        with ThreadPoolExecutor(max_workers=min(MUSIC_GOOGLE_CONCURRENCY, len(lines))) as pool:
            return list(pool.map(_mx_google_translate_line, lines))
    except _MxTranslateError:
        raise
    except Exception:  # noqa: BLE001 — HTTP·파싱·네트워크 오류 모두 폴백 실패
        raise _MxTranslateError("translate_failed", "가사 번역에 실패했습니다. 잠시 후 다시 시도해 주세요", 502) from None


def _mx_translate_lines(lines: list[str], title: str, artist: str,
                        include_pronunciation: bool = True) -> tuple[list[str], list[str], str]:
    """(translations, pronunciations, provider).

    빈 줄·한국어 전용 줄·간주 줄은 두 배열에서 모두 빈 문자열로 두고,
    그 밖의 줄만 LLM(Groq → OpenAI) → Google 공개 번역 순으로 처리한다.
    Google 폴백에서는 발음을 만들 수 없어 빈 문자열로 둔다.
    """
    indexes = [i for i, line in enumerate(lines) if _mx_line_needs_llm(line)]
    translations = ["" for _ in lines]
    pronunciations = ["" for _ in lines]
    if not indexes:
        return translations, pronunciations, "empty"
    backends = _mx_llm_backends()
    deadline = _mx_now() + MUSIC_LLM_TOTAL_BUDGET
    llm_disabled = not backends
    providers: list[str] = []
    batches = [indexes[i:i + MUSIC_LLM_BATCH_LINES] for i in range(0, len(indexes), MUSIC_LLM_BATCH_LINES)]
    for batch in batches:
        batch_lines = [lines[i] for i in batch]
        values: Optional[list[str]] = None
        batch_pronunciations: Optional[list[str]] = None
        if not llm_disabled:
            try:
                values, batch_pronunciations, provider, _model = _mx_llm_translate(
                    batch_lines, title, artist, backends, deadline, include_pronunciation)
                providers.append(provider)
            except _MxLlmUnavailable:
                llm_disabled = True  # 이번 요청에서는 다시 시도하지 않고 바로 Google 폴백
                values = None
        if values is None:
            values = _mx_google_translate_lines(batch_lines)
            providers.append("google")
            batch_pronunciations = [""] * len(batch)
        for pos, idx in enumerate(batch):
            translations[idx] = values[pos] if pos < len(values) else ""
            if include_pronunciation and batch_pronunciations is not None and pos < len(batch_pronunciations):
                pronunciations[idx] = batch_pronunciations[pos]
    return translations, pronunciations, "+".join(dict.fromkeys(providers))


def _mx_parse_bool(value, default: bool = True) -> bool:
    if value is None:
        return default
    if isinstance(value, bool):
        return value
    if isinstance(value, (int, float)):
        return bool(value)
    if isinstance(value, str):
        text = value.strip().lower()
        if text in ("0", "false", "no", "off", ""):
            return False
        if text in ("1", "true", "yes", "on"):
            return True
    return default


@app.post("/music/translate-lyrics")
async def music_translate_lyrics(request: Request):
    """Even G2 애플뮤직 가사 앱용 줄별 한국어 번역·한글 발음(공개·CORS 허용·LRU 캐시)."""
    headers = _eo_cors_headers(request)
    try:
        rate_limit(request)  # 공개 엔드포인트의 Groq 비용 보호
    except HTTPException:
        return _eo_json_error(429, "rate_limited", "요청이 너무 많습니다. 잠시 후 다시 시도해 주세요", headers)
    try:
        body = await request.json()
    except Exception:  # noqa: BLE001
        return _eo_json_error(400, "invalid_json", "JSON 요청을 읽지 못했습니다", headers)
    if not isinstance(body, dict):
        return _eo_json_error(400, "invalid_request", "JSON 객체가 필요합니다", headers)
    raw_lines = body.get("lines")
    if not isinstance(raw_lines, list):
        return _eo_json_error(400, "invalid_lines", "lines는 문자열 배열이어야 합니다", headers)
    if len(raw_lines) > MUSIC_MAX_LINES:
        return _eo_json_error(400, "too_many_lines",
                              f"lines는 최대 {MUSIC_MAX_LINES}줄까지 번역할 수 있습니다",
                              headers, max_lines=MUSIC_MAX_LINES)
    lines: list[str] = []
    for item in raw_lines:
        if item is None:
            lines.append("")
        elif isinstance(item, str):
            lines.append(item)
        else:
            return _eo_json_error(400, "invalid_lines", "lines는 문자열 배열이어야 합니다", headers)
    if sum(len(line) for line in lines) > MUSIC_MAX_TOTAL_CHARS:
        return _eo_json_error(400, "lyrics_too_long", "가사가 너무 깁니다", headers, max_chars=MUSIC_MAX_TOTAL_CHARS)
    title = str(body.get("title") or "").strip()[:MUSIC_MAX_META_CHARS]
    artist = str(body.get("artist") or "").strip()[:MUSIC_MAX_META_CHARS]
    include_pronunciation = _mx_parse_bool(body.get("include_pronunciation"), True)
    lang = _mx_detect_lang(lines)

    key = _mx_cache_key(lines, title, artist, include_pronunciation)
    cached = _mx_cache_get(key)
    if cached is not None:
        content = {"ok": True, "translations": cached["translations"], "lang": lang,
                   "provider": cached["provider"], "cached": True}
        if include_pronunciation:
            content["pronunciations"] = cached["pronunciations"]
        return JSONResponse(content=content, headers=headers)
    try:
        translations, pronunciations, provider = await run_in_threadpool(
            _mx_translate_lines, lines, title, artist, include_pronunciation)
    except _MxTranslateError as exc:
        return _eo_json_error(exc.status_code, exc.code, exc.message, headers)
    if lines:
        _mx_cache_put(key, {"translations": translations, "pronunciations": pronunciations,
                            "provider": provider})
    content = {"ok": True, "translations": translations, "lang": lang,
               "provider": provider, "cached": False}
    if include_pronunciation:
        content["pronunciations"] = pronunciations
    return JSONResponse(content=content, headers=headers)


# ---------------------------------------------------------------- Spotify OAuth 콜백
# Even Music Lyrics 앱이 Spotify 인증(PKCE) 후 브라우저로 돌아오는 공개 HTML 페이지.
# 쿼리 ?code=... 를 큰 글씨로 보여 주고 복사 버튼으로 앱의 '간편 입력란'에 붙여넣게 한다.
# 받은 code/error 값은 반드시 HTML 이스케이프해서 출력한다(XSS 방지).

_SPOTIFY_CALLBACK_CSS = """
*{box-sizing:border-box;-webkit-tap-highlight-color:transparent}
html,body{margin:0;padding:0}
body{min-height:100vh;display:flex;align-items:center;justify-content:center;
  background:linear-gradient(160deg,#0f1f17 0%,#13261c 45%,#0b1410 100%);
  font-family:-apple-system,BlinkMacSystemFont,'Apple SD Gothic Neo','Noto Sans KR',
  'Malgun Gothic',Roboto,Helvetica,Arial,sans-serif;color:#122018;padding:20px}
.card{width:100%;max-width:430px;background:#ffffff;border-radius:22px;
  padding:28px 22px 26px;box-shadow:0 18px 48px rgba(0,0,0,.38);text-align:center}
.badge{width:62px;height:62px;border-radius:50%;margin:0 auto 16px;display:flex;
  align-items:center;justify-content:center;font-size:32px;font-weight:700;color:#fff;
  background:#1DB954}
.badge.err{background:#e5484d}
.badge.wait{background:#7a8b82}
h1{margin:0 0 8px;font-size:24px;line-height:1.3;letter-spacing:-.02em}
.sub{margin:0 0 18px;font-size:15px;line-height:1.55;color:#4c5c53}
.code-label{display:block;text-align:left;font-size:13px;font-weight:600;
  color:#4c5c53;margin:0 0 6px 2px}
textarea#code{display:block;width:100%;min-height:92px;resize:none;border:2px solid #d7e5dc;
  border-radius:14px;background:#f4f9f6;color:#0e1a13;font-size:20px;line-height:1.4;
  font-weight:600;font-family:ui-monospace,SFMono-Regular,Menlo,Consolas,monospace;
  padding:14px 12px;text-align:center;word-break:break-all;outline:none}
textarea#code:focus{border-color:#1DB954}
.copy-btn{display:block;width:100%;margin-top:14px;padding:18px 16px;border:0;
  border-radius:16px;background:#1DB954;color:#06210f;font-size:19px;font-weight:800;
  letter-spacing:-.01em;cursor:pointer;font-family:inherit;transition:transform .08s,background .2s}
.copy-btn:active{transform:scale(.985);background:#19a64b}
.copy-btn.copied{background:#0e1a13;color:#fff}
.guide{margin:18px 0 0;padding:14px 14px;border-radius:14px;background:#f1f6f3;
  font-size:15px;line-height:1.65;color:#2a3a31;text-align:left}
.guide strong{color:#0e1a13;font-weight:800;background:#d6f5e0;padding:1px 5px;border-radius:5px}
.errbox{display:block;width:100%;border:2px solid #f3c7c9;border-radius:14px;background:#fdf2f2;
  color:#8c1d22;font-size:14px;line-height:1.5;font-family:ui-monospace,SFMono-Regular,Menlo,monospace;
  padding:12px;text-align:left;word-break:break-all;margin-bottom:14px}
.note{margin:18px 0 0;font-size:13px;color:#7a8b82;line-height:1.5}
"""

_SPOTIFY_COPY_SCRIPT = """
(function(){
  var btn = document.getElementById('copyBtn');
  var ta = document.getElementById('code');
  if(!btn || !ta) return;
  var label = '인증 코드 복사';
  var timer = null;
  function show(text, cls){
    btn.textContent = text;
    btn.className = 'copy-btn' + (cls ? ' ' + cls : '');
    if(timer) clearTimeout(timer);
    timer = setTimeout(function(){ btn.textContent = label; btn.className = 'copy-btn'; }, 2200);
  }
  function fallbackCopy(){
    var ok = false;
    try{
      ta.focus(); ta.select(); ta.setSelectionRange(0, ta.value.length);
      ok = document.execCommand('copy');
      if(window.getSelection) window.getSelection().removeAllRanges();
      ta.blur();
    }catch(e){ ok = false; }
    if(ok){ show('복사됨 ✓', 'copied'); }
    else { show('코드를 길게 눌러 직접 복사해 주세요'); }
  }
  btn.addEventListener('click', function(){
    var text = ta.value;
    if(!text) return;
    if(navigator.clipboard && navigator.clipboard.writeText){
      navigator.clipboard.writeText(text).then(function(){ show('복사됨 ✓', 'copied'); }, fallbackCopy);
    } else {
      fallbackCopy();
    }
  });
})();
"""


@app.get("/spotify/callback")
def spotify_callback(request: Request):
    """Spotify OAuth PKCE 리다이렉트를 받는 공개 HTML 페이지 (code/error/대기)."""
    code = request.query_params.get("code") or ""
    error = request.query_params.get("error") or ""
    esc = lambda value: html.escape(str(value), quote=True)

    if code:
        title = "Spotify 인증 완료!"
        body_html = (
            "<div class=\"badge\">✓</div>\n"
            "<h1>Spotify 인증 완료!</h1>\n"
            "<p class=\"sub\">아래 인증 코드를 복사해 앱에 붙여넣어 주세요.</p>\n"
            "<label class=\"code-label\" for=\"code\">인증 코드</label>\n"
            f"<textarea id=\"code\" readonly spellcheck=\"false\" autocomplete=\"off\" "
            f"onclick=\"this.select()\">{esc(code)}</textarea>\n"
            "<button type=\"button\" id=\"copyBtn\" class=\"copy-btn\">인증 코드 복사</button>\n"
            "<p class=\"guide\">Even Music Lyrics 앱으로 돌아가 <strong>간편 입력란</strong>에 "
            "붙여넣고 <strong>직접 적용</strong>을 눌러 주세요.</p>\n"
            "<p class=\"note\">이 창은 닫으셔도 됩니다.</p>"
        )
        script = f"<script>{_SPOTIFY_COPY_SCRIPT}</script>"
    elif error:
        title = "Spotify 인증 실패"
        body_html = (
            "<div class=\"badge err\">!</div>\n"
            "<h1>Spotify 인증에 실패했어요</h1>\n"
            "<p class=\"sub\">Spotify가 인증을 거부했거나 취소되었습니다. 아래 사유를 확인해 주세요.</p>\n"
            f"<div class=\"errbox\" role=\"alert\">{esc(error)}</div>\n"
            "<p class=\"guide\">Even Music Lyrics 앱으로 돌아가 Spotify 인증을 "
            "<strong>다시 시도</strong>해 주세요. 계속 실패하면 잠시 후 다시 시도해 주세요.</p>"
        )
        script = ""
    else:
        title = "Spotify 인증 대기 중"
        body_html = (
            "<div class=\"badge wait\">…</div>\n"
            "<h1>Spotify 인증 대기 중</h1>\n"
            "<p class=\"sub\">아직 인증 코드가 도착하지 않았습니다.</p>\n"
            "<p class=\"guide\">이 페이지는 Spotify 인증을 마친 뒤 자동으로 돌아오는 화면입니다. "
            "Even Music Lyrics 앱에서 <strong>Spotify로 로그인</strong>을 다시 시작해 주세요.</p>"
        )
        script = ""

    page = ("<!DOCTYPE html>\n<html lang=\"ko\">\n<head>\n"
            "<meta charset=\"utf-8\">\n"
            "<meta name=\"viewport\" content=\"width=device-width, initial-scale=1, viewport-fit=cover\">\n"
            "<meta name=\"robots\" content=\"noindex, nofollow\">\n"
            f"<title>{esc(title)}</title>\n"
            f"<style>{_SPOTIFY_CALLBACK_CSS}</style>\n"
            f"</head>\n<body>\n<main class=\"card\">\n{body_html}\n</main>\n"
            f"{script}\n</body>\n</html>\n")
    return Response(
        content=page,
        media_type="text/html; charset=utf-8",
        headers={"Cache-Control": "no-store", "X-Content-Type-Options": "nosniff"},
    )


# ---------------------------------------------------------------- 공개 카운터
# 설치 가이드 PDF 다운로드 수. 로그인 없이 읽고 올릴 수 있는 공개 집계이며,
# 대화 상태와 같은 저장소(Postgres JSONB 또는 파일 폴백)에 영구 보존된다.

def kst_day() -> str:
    return datetime.now(KST).strftime("%Y-%m-%d")


def guide_download_stats() -> dict:
    downloads = store.state["guide_downloads"]
    days = downloads.get("days") or {}
    day = kst_day()
    return {"total": int(downloads.get("total") or 0),
            "today": int(days.get(day) or 0), "day": day}


@app.get("/api/public/guide-downloads")
def guide_downloads_get():
    """설치 가이드 다운로드 누적·오늘 수 (공개, 인증 없음)."""
    with store.lock:
        _ensure_state(store.state)
        return {"ok": True, **guide_download_stats()}


@app.post("/api/public/guide-downloads", dependencies=[Depends(rate_limit)])
def guide_downloads_hit():
    """다운로드 1회 집계. 누적과 KST 날짜별로 1씩 올린다."""
    with store.lock:
        _ensure_state(store.state)
        downloads = store.state["guide_downloads"]
        day = kst_day()
        days = downloads.setdefault("days", {})
        downloads["total"] = int(downloads.get("total") or 0) + 1
        days[day] = int(days.get(day) or 0) + 1
        if len(days) > 400:
            for old in sorted(days)[:-400]:
                days.pop(old, None)
        store.save()
        return {"ok": True, **guide_download_stats()}


@app.post("/api/auth/google", dependencies=[Depends(rate_limit)])
async def auth_google(body: GoogleAuthIn):
    info = await verify_google_token(body.id_token)
    if info.get("aud") != env("GOOGLE_CLIENT_ID"):
        raise HTTPException(status_code=401, detail="클라이언트 ID 불일치")
    email = (info.get("email") or "").lower()
    if info.get("email_verified") not in (True, "true"):
        raise HTTPException(status_code=401, detail="이메일 미인증 계정")
    if email not in allowed_emails():
        raise HTTPException(status_code=403, detail="허용되지 않은 계정")
    return {"session_token": make_session_token(email), "email": email}


@app.post("/api/chat/send", dependencies=[Depends(rate_limit)])
def chat_send(body: SendIn, email: str = Depends(require_session)):
    with store.lock:
        _ensure_state(store.state)
        reply_to, reply_quote = resolve_reply(body.reply_to)
        attached = resolve_attachments(body.attachments)
        message = body.message.strip() or "(첨부 파일)"
        # 대표님 개입: 진행 중 회의에 끼어들기
        if body.meeting_id:
            meeting = store.state["meetings"].get(body.meeting_id)
            if meeting is None:
                raise HTTPException(status_code=404, detail="회의를 찾을 수 없음")
            # 중간 합류: 개입 시 선택된 참가자 토글과 @지목된 비서를
            # 진행 중 회의 참가자로 추가한다 (기존 참가자는 유지).
            # participants를 명시하지 않은 개입은 기본값으로 기존 회의를
            # 오염시키지 않도록 @지목만 합류시킨다.
            selected = (list(body.participants)
                        if "participants" in body.model_fields_set else [])
            wanted = list(dict.fromkeys(
                selected + find_mentions(body.message)))
            added_participants = [a for a in wanted
                                  if a not in meeting["participants"]]
            meeting["participants"] = (list(meeting["participants"])
                                       + added_participants)
            mentioned = [a for a in find_mentions(body.message)
                         if a in meeting["participants"]]
            store.state["items"].append(
                new_item(
                    message=message, source="web", status="done", acked=True,
                    mode=meeting.get("mode", "free"), mentioned=mentioned,
                    meeting_id=meeting["meeting_id"], topic=meeting["topic"],
                    meeting_turns=meeting["meeting_turns"],
                    participants=meeting["participants"],
                    target=meeting.get("target"),
                    reply_to=reply_to, reply_quote=reply_quote,
                    agenda_id=meeting.get("agenda_id"),
                    attachments=attached,
                )
            )
            meeting["ended"] = False
            set_agenda_status(find_agenda(meeting.get("agenda_id")), "active",
                              meeting["meeting_id"])
            meeting["last_speaker"] = None  # 대표님 개입 후 연속 발언 제한 해제
            meeting["passes"] = []
            meeting["mentioned"] = mentioned
            meeting["last_activity"] = time.time()
            if meeting.get("mode") == "free":
                queue_free(meeting, free_prompt(
                    meeting, f"대표님: {message}" + quote_context(reply_quote)
                    + attachment_context(attached)),
                    mentioned)
            elif mentioned:
                # 순서제 회의에서도 대표님 @지목은 차례와 관계없이 바로 호출한다
                queue_mentioned(meeting, mentioned, (
                    f"대표님이 회의 중 직접 지목했습니다: {message}"
                    + quote_context(reply_quote)
                    + attachment_context(attached)
                    + "\n차례를 기다리지 말고 바로 답해 주세요. "
                    "합의에 도달하면 consensus=true를 보내세요."
                ))
            store.save()
            return {"meeting_id": meeting["meeting_id"], "interjected": True,
                    "mentioned": mentioned, "reply_to": reply_to,
                    "participants": list(meeting["participants"]),
                    "added_participants": added_participants,
                    "agenda_id": meeting.get("agenda_id")}

        agenda = None
        if body.agenda_id:
            agenda = find_agenda(body.agenda_id)
            if agenda is None:
                raise HTTPException(status_code=404, detail="안건을 찾을 수 없음")
        participants = list(dict.fromkeys(body.participants))
        if body.target:
            participants = [body.target]
        invitees = []
        if agenda and not body.target:
            invitees = [a for a in agenda.get("invitees", [])
                        if a in AGENTS]
            participants = list(dict.fromkeys(participants + invitees))
        turns = body.meeting_turns or DEFAULT_TURNS[body.mode]
        meeting_id = uuid.uuid4().hex
        mentioned = [a for a in find_mentions(body.message) if a in participants]
        # 초대 비서는 @지목받은 것으로 전달돼 바로 합류한다
        mentioned = list(dict.fromkeys(mentioned + invitees))
        meeting = {
            "meeting_id": meeting_id,
            "topic": message,
            "participants": participants,
            "mode": body.mode,
            "meeting_turns": turns,
            "target": body.target,
            "ended": False,
            "consensus": False,
            "speech_count": 0,
            "last_speaker": None,
            "passes": [],
            "claim_queue": [],
            "mentioned": mentioned,
            "last_activity": time.time(),
            "conclusion_id": None,
            "agenda_id": agenda["id"] if agenda else None,
            "agenda_title": agenda["title"] if agenda else None,
            "seq": store.state["next_seq"],
        }
        set_agenda_status(agenda, "active", meeting_id)
        store.state["meetings"][meeting_id] = meeting
        store.state["items"].append(
            new_item(
                message=message, source="web", status="done", acked=True,
                mode=body.mode, mentioned=mentioned,
                meeting_id=meeting_id, topic=message,
                meeting_turns=turns, participants=participants,
                target=body.target,
                reply_to=reply_to, reply_quote=reply_quote,
                agenda_id=agenda["id"] if agenda else None,
                attachments=attached,
            )
        )
        if body.mode == "free":
            agenda_line = f"\n[안건] {agenda['title']}" if agenda else ""
            if invitees:
                agenda_line += "\n[초대] " + " ".join(
                    f"@{NAMES[a]}" for a in invitees) + " 님, 이 안건 회의에 초대됐습니다. 바로 합류해 주세요."
            created = queue_free(
                meeting,
                free_prompt(meeting, f"대표님 지시: {message}"
                            + agenda_line + quote_context(reply_quote)
                            + attachment_context(attached)),
                mentioned,
            )
            store.save()
            return {"meeting_id": meeting_id, "mode": "free",
                    "delivered_to": [i["source"] for i in created],
                    "mentioned": mentioned, "reply_to": reply_to,
                    "agenda_id": agenda["id"] if agenda else None}
        if turns > 1:
            prompt = (
                f"[자동 회의 1/{turns}] 주제: {message}\n"
                f"참가자: {', '.join(participants)}. 첫 의견을 내주세요. "
                "합의에 도달했다고 판단하면 reply와 함께 consensus=true를 보내세요."
            )
        else:
            prompt = message
        if agenda:
            prompt += f"\n[안건] {agenda['title']}"
        if invitees:
            prompt += "\n[초대] " + " ".join(
                f"@{NAMES[a]}" for a in invitees) + " 님, 이 안건 회의에 초대됐습니다."
        prompt += quote_context(reply_quote)
        prompt += attachment_context(attached)
        first = queue_turn(meeting, 1, prompt)
        store.save()
    return {"meeting_id": meeting_id, "mode": "round",
            "first_turn_id": first["id"], "assignee": first["source"],
            "reply_to": reply_to,
            "agenda_id": agenda["id"] if agenda else None}


@app.get("/api/chat/signal", dependencies=[Depends(rate_limit), Depends(require_api_key)])
def chat_signal(source: Literal["muse", "pickle", "rok", "click", "butjjang", "bird", "gemini", "claude", "gpt", "nabdori"]):
    count = sum(
        1
        for i in store.state["items"]
        if i["source"] == source and i["status"] == "pending"
    )
    return {"has_pending": count > 0, "count": count}


CONTEXT_LIMIT = 20


def recent_context(limit: int = CONTEXT_LIMIT, agenda_id=None) -> list[dict]:
    """최근 대화 맥락. 비서가 직전 발언들을 보고 답할 수 있게 pending에 동봉.

    대표님 지시와 비서 발언(요약 카드 포함)만 담고, 패스·답변 대기는 제외한다.
    """
    messages = []
    for i in visible_items():
        if agenda_id is not None and i.get("agenda_id") != agenda_id:
            continue
        if i["source"] == "web":
            messages.append({
                "id": i["id"], "reply_to": i.get("reply_to"),
                "source": "web", "name": NAMES["web"],
                "at": i["created_at"], "text": i["message"],
                "attachments": i.get("attachments", []),
            })
        elif i.get("kind") == "conclusion" and i.get("conclusion"):
            c = i["conclusion"]
            parts = []
            if c.get("decided"):
                parts.append("결정: " + "; ".join(c["decided"]))
            if c.get("held"):
                parts.append("보류: " + "; ".join(c["held"]))
            messages.append({
                "id": i["id"], "reply_to": i.get("reply_to"),
                "source": i["source"], "name": "결론 카드",
                "at": i["created_at"], "text": " / ".join(parts),
            })
        elif i.get("reply") or i.get("attachments"):
            messages.append({
                "id": i["id"], "reply_to": i.get("reply_to"),
                "source": i["source"],
                "name": "요약" if i.get("kind") == "summary"
                        else NAMES.get(i["source"], i["source"]),
                "at": i.get("replied_at"), "text": i.get("reply") or "",
                "attachments": i.get("attachments", []),
            })
    return messages[-limit:]


@app.get("/api/chat/pending", dependencies=[Depends(rate_limit), Depends(require_api_key)])
def chat_pending(source: Literal["muse", "pickle", "rok", "click", "butjjang", "bird", "gemini", "claude", "gpt", "nabdori"]):
    items = [
        i
        for i in store.state["items"]
        if i["source"] == source and i["status"] == "pending"
    ]
    # 지목받은 항목 우선
    items.sort(key=lambda i: 0 if source in i.get("mentioned", []) else 1)
    return {"items": items, "context": recent_context(
        agenda_id=items[0].get("agenda_id") if items else None)}


@app.post("/api/chat/claim", dependencies=[Depends(rate_limit), Depends(require_api_key)])
def chat_claim(body: ClaimIn):
    """발언권 신청(손들기). 먼저 신청한 순서대로 큐 형성."""
    with store.lock:
        meeting = None
        if body.meeting_id:
            meeting = store.state["meetings"].get(body.meeting_id)
        elif body.item_id:
            item = next((i for i in store.state["items"] if i["id"] == body.item_id),
                        None)
            if item:
                meeting = store.state["meetings"].get(item["meeting_id"] or "")
        if meeting is None:
            raise HTTPException(status_code=404, detail="회의를 찾을 수 없음")
        if meeting.get("mode") != "free":
            raise HTTPException(status_code=422, detail="순서제 회의에서는 손들기가 없습니다")
        if meeting["ended"]:
            raise HTTPException(status_code=409, detail="이미 종료된 회의입니다")
        if body.source not in meeting["participants"]:
            raise HTTPException(status_code=403, detail="참가 비서가 아닙니다")
        queue = meeting.setdefault("claim_queue", [])
        if body.source not in queue:
            queue.append(body.source)
        meeting["last_activity"] = time.time()
        store.save()
        return {"ok": True, "claim_queue": list(queue),
                "position": queue.index(body.source) + 1}


def _free_reply(body: ReplyIn, item: dict, meeting: dict) -> dict:
    source = item["source"]
    queue = meeting.setdefault("claim_queue", [])
    mentioned = meeting.get("mentioned", [])

    if body.pass_:
        item["status"] = "done"
        item["passed"] = True
        item["replied_at"] = now_iso()
        touch_display(item)
        if source in queue:
            queue.remove(source)
        if source in mentioned:
            mentioned.remove(source)
        passes = meeting.setdefault("passes", [])
        if source not in passes:
            passes.append(source)
        # 마지막 발언자를 제외한 전원이 패스하면 토론 종료
        others = [p for p in meeting["participants"]
                  if p != meeting.get("last_speaker")]
        if others and all(p in passes for p in others) and not queue:
            end_meeting(meeting)
        meeting["last_activity"] = time.time()
        return {"ok": True, "passed": True, "duplicate": False,
                "claim_queue": list(queue),
                "meeting_ended": meeting["ended"]}

    # 연속 발언 차단: 직전 발언자는 다른 발언/대표님 개입 전 재발언 불가
    if (len(meeting["participants"]) > 1
            and meeting.get("last_speaker") == source):
        raise HTTPException(
            status_code=409,
            detail="연속 발언은 허용되지 않습니다. 다른 비서 발언이나 대표님 개입 후 발언하세요",
        )
    # 발언권: 지목 우선 > 손들기 큐 맨 앞 > 큐 비고 대기 시간 경과 시 자유 발언
    # 1:1(참가자 1명)은 손들기 없이 바로 발언
    if len(meeting["participants"]) == 1 or source in mentioned:
        pass  # 지목받으면 큐보다 우선
    elif queue:
        if queue[0] != source:
            raise HTTPException(
                status_code=409,
                detail=f"발언권 대기 중입니다. 현재 차례: {queue[0]}",
            )
    else:
        waited = time.time() - meeting.get("last_activity", 0)
        if waited < claim_wait_seconds():
            raise HTTPException(
                status_code=409,
                detail="먼저 손들기(claim)를 하거나 대기 시간이 지난 뒤 발언하세요",
            )

    item["status"] = "done"
    item["reply"] = body.reply
    item["replied_at"] = now_iso()
    touch_display(item)
    if source in queue:
        queue.remove(source)
    meeting["speech_count"] = meeting.get("speech_count", 0) + 1
    meeting["last_speaker"] = source
    meeting["passes"] = []
    meeting["last_activity"] = time.time()
    # 발언 속 지목은 다음 발언 우선권으로
    new_mentioned = [a for a in find_mentions(body.reply)
                     if a in meeting["participants"] and a != source]
    meeting["mentioned"] = new_mentioned

    if body.consensus:
        end_meeting(meeting, consensus=True)
    elif meeting["speech_count"] >= meeting["meeting_turns"]:
        end_meeting(meeting)
    else:
        # 후속 발언 기회: 발언자 제외 전원에게 전달
        context = (f"직전 발언({source}): {body.reply}"
                   + attachment_context(item.get("attachments", [])))
        targets = [p for p in meeting["participants"] if p != source] \
            or meeting["participants"]
        saved = meeting["participants"]
        meeting["participants"] = targets
        queue_free(meeting, free_prompt(meeting, context), new_mentioned)
        meeting["participants"] = saved
    return {"ok": True, "passed": False, "duplicate": False,
            "speech_count": meeting["speech_count"],
            "claim_queue": list(queue), "mentioned": new_mentioned,
            "meeting_ended": meeting["ended"]}


@app.post("/api/chat/reply", dependencies=[Depends(rate_limit), Depends(require_api_key)])
def chat_reply(body: ReplyIn):
    with store.lock:
        item = next((i for i in store.state["items"] if i["id"] == body.id), None)
        if item is None:
            raise HTTPException(status_code=404, detail="항목을 찾을 수 없음")
        if item["status"] == "done":
            return {"ok": True, "duplicate": True, "next_turn_id": None}

        if body.reply_to:
            item["reply_to"], item["reply_quote"] = resolve_reply(body.reply_to)
        if body.attachments:
            item["attachments"] = resolve_attachments(body.attachments)
        meeting = store.state["meetings"].get(item["meeting_id"] or "")
        if meeting and meeting.get("mode") == "free" and not meeting["ended"]:
            result = _free_reply(body, item, meeting)
            store.save()
            return result

        item["status"] = "done"
        item["reply"] = body.reply
        item["replied_at"] = now_iso()
        touch_display(item)

        next_item = None
        if meeting and not meeting["ended"]:
            turn_index = item["turn_index"] or 1
            if body.consensus:
                meeting["ended"] = True
                meeting["consensus"] = True
                set_agenda_status(find_agenda(meeting.get("agenda_id")), "done",
                                  meeting["meeting_id"])
            elif turn_index >= meeting["meeting_turns"]:
                meeting["ended"] = True
                set_agenda_status(find_agenda(meeting.get("agenda_id")), "done",
                                  meeting["meeting_id"])
            else:
                has_pending = any(
                    i["meeting_id"] == meeting["meeting_id"] and i["status"] == "pending"
                    for i in store.state["items"]
                )
                if not has_pending:
                    next_index = turn_index + 1
                    prompt = (
                        f"[자동 회의 {next_index}/{meeting['meeting_turns']}] "
                        f"주제: {meeting['topic']}\n"
                        f"직전 의견({item['source']}): {body.reply}\n"
                        "흐름을 이어서 보완·반박·결론을 내주세요. "
                        "직전 의견에 무엇을 보태는지와 결론 후보 한 줄을 함께 제시하세요. "
                        "합의에 도달하면 consensus=true를 보내세요."
                    )
                    next_item = queue_turn(meeting, next_index, prompt)
        store.save()
    return {
        "ok": True,
        "duplicate": False,
        "next_turn_id": next_item["id"] if next_item else None,
        "next_assignee": next_item["source"] if next_item else None,
        "meeting_ended": bool(meeting and meeting["ended"]),
    }


@app.post("/api/chat/extend", dependencies=[Depends(rate_limit)])
def chat_extend(body: ExtendIn, email: str = Depends(require_session)):
    with store.lock:
        meeting = store.state["meetings"].get(body.meeting_id)
        if meeting is None:
            raise HTTPException(status_code=404, detail="회의를 찾을 수 없음")
        new_total = meeting["meeting_turns"] + body.add_turns
        if new_total > MAX_TURNS:
            raise HTTPException(
                status_code=422, detail=f"회의 턴은 최대 {MAX_TURNS}턴까지입니다"
            )
        meeting["meeting_turns"] = new_total
        for i in store.state["items"]:
            if i["meeting_id"] == body.meeting_id:
                i["meeting_turns"] = new_total

        revived = None
        if meeting["ended"] and not meeting["consensus"]:
            meeting["ended"] = False
            set_agenda_status(find_agenda(meeting.get("agenda_id")), "active",
                              meeting["meeting_id"])
            meeting["passes"] = []
            meeting["last_activity"] = time.time()
            if meeting.get("mode") == "free":
                if meeting.get("speech_count", 0) < new_total:
                    created = queue_free(
                        meeting,
                        free_prompt(meeting, "대표님이 토론을 연장했습니다. 결론을 향해 이어가 주세요."),
                        meeting.get("mentioned", []),
                    )
                    revived = created[0] if created else None
                else:
                    meeting["ended"] = True
            else:
                done_turns = [
                    i
                    for i in store.state["items"]
                    if i["meeting_id"] == body.meeting_id and i["turn_index"]
                ]
                last = max(done_turns, key=lambda i: i["turn_index"], default=None)
                if last and last["turn_index"] < new_total:
                    next_index = last["turn_index"] + 1
                    prompt = (
                        f"[자동 회의 {next_index}/{new_total}] 주제: {meeting['topic']}\n"
                        f"직전 의견({last['source']}): {last['reply']}\n"
                        "대표님이 회의를 연장했습니다. 결론을 향해 이어가 주세요."
                    )
                    revived = queue_turn(meeting, next_index, prompt)
                else:
                    meeting["ended"] = True
        store.save()
    return {
        "ok": True,
        "meeting_turns": new_total,
        "revived_turn_id": revived["id"] if revived else None,
    }


@app.post("/api/chat/end", dependencies=[Depends(rate_limit)])
def chat_end(body: EndIn, email: str = Depends(require_session)):
    """대표님 종료 버튼."""
    with store.lock:
        meeting = store.state["meetings"].get(body.meeting_id)
        if meeting is None:
            raise HTTPException(status_code=404, detail="회의를 찾을 수 없음")
        end_meeting(meeting)
        store.save()
    return {"ok": True, "meeting_ended": True}


def feed_payload(agent: bool = False) -> dict:
    _ensure_state(store.state)
    # 안건 대화는 화면 비우기와 무관하게 보존·복원된다(안건별 분리 표시).
    # 일반 대화(agenda_id 없음)만 비우기 기준선을 따른다.
    shown_items = store.state["items"] if agent else [
        i for i in store.state["items"]
        if is_visible(i) or i.get("agenda_id")]
    meetings = store.state["meetings"]
    active = [
        {
            "meeting_id": m["meeting_id"],
            "topic": m["topic"],
            "participants": m["participants"],
            "mode": m.get("mode", "free"),
            "meeting_turns": m["meeting_turns"],
            "speech_count": m.get("speech_count", 0),
            "claim_queue": m.get("claim_queue", []),
            "mentioned": m.get("mentioned", []),
            "waiting_for_claim": (
                m.get("mode") == "free" and not m.get("claim_queue")
                and not m.get("mentioned")
            ),
            "ended": m["ended"],
            "consensus": m["consensus"],
            "agenda_id": m.get("agenda_id"),
            "agenda_title": m.get("agenda_title"),
        }
        for m in meetings.values()
        if not m["ended"]
    ]
    for entry in active:
        m = meetings[entry["meeting_id"]]
        entry["conclusion_missing"] = not m.get("conclusion_id")
    conclusions = [i for i in shown_items
                   if i.get("kind") == "conclusion" and i.get("conclusion")]
    latest_conclusion = None
    if conclusions:
        last = conclusions[-1]
        latest_conclusion = {
            "id": last["id"],
            "meeting_id": last["meeting_id"],
            "source": last["source"],
            "created_at": last["created_at"],
            **last["conclusion"],
        }
    ended = [
        {
            "meeting_id": m["meeting_id"],
            "topic": m["topic"],
            "participants": m["participants"],
            "mode": m.get("mode", "free"),
            "consensus": m["consensus"],
            "conclusion_missing": not m.get("conclusion_id"),
            "agenda_id": m.get("agenda_id"),
            "agenda_title": m.get("agenda_title"),
        }
        for m in meetings.values() if m["ended"] and (
            agent or m.get("seq", 0) >= store.state.get("cleared_before_seq", 0))
    ]
    return {"items": shown_items, "active_meetings": active,
            "latest_conclusion": latest_conclusion,
            "ended_meetings": ended[-5:],
            "agendas": visible_agendas(),
            "cleared_at": store.state.get("cleared_at"),
            "cleared_before_seq": store.state.get("cleared_before_seq", 0),
            "hidden_count": len(store.state["items"]) - len(visible_items()),
            "total_items": len(store.state["items"])}


@app.get("/api/chat/feed", dependencies=[Depends(rate_limit)])
def chat_feed(email: str = Depends(require_session)):
    return feed_payload()


@app.get("/api/chat/agent-feed",
         dependencies=[Depends(rate_limit), Depends(require_api_key)])
def chat_agent_feed():
    """에이전트용 피드. 화면에서 숨긴 원본까지 포함한다(아카이브용)."""
    return feed_payload(agent=True)


AGENT_MESSAGE_LIMIT_PER_MIN = 5
_agent_message_rate: dict[str, deque] = defaultdict(deque)


def check_agent_message_rate(source: str) -> None:
    """같은 비서의 주도 발언 스팸 방지: 분당 5회."""
    now = time.time()
    with _rate_lock:
        bucket = _agent_message_rate[source]
        while bucket and bucket[0] <= now - 60:
            bucket.popleft()
        if len(bucket) >= AGENT_MESSAGE_LIMIT_PER_MIN:
            retry_after = max(1, int(bucket[0] + 60 - now))
            raise HTTPException(
                status_code=429,
                detail="주도 발언은 분당 5회까지입니다",
                headers={"Retry-After": str(retry_after)},
            )
        bucket.append(now)


@app.post("/api/chat/agent-message",
          dependencies=[Depends(rate_limit), Depends(require_api_key)])
def chat_agent_message(body: AgentMessageIn):
    """비서 주도 발언. pending이 없어도 먼저 말을 걸 수 있다.

    대표님이 방에서 "대화에 참여해"라고 초대하셨을 때 참여 인사를 남기는 용도.
    진행 중 회의가 있고 발언자가 참가자면 회의 발언으로 연결해 발언 수를
    올리고, 없으면 단독 발언으로 기록한다. 피드에는 기존 reply 말풍선과
    같은 형태로 표시된다.
    """
    if not body.message.strip() and not body.attachments:
        raise HTTPException(status_code=422, detail="message가 비어 있습니다")
    check_agent_message_rate(body.source)
    with store.lock:
        reply_to, reply_quote = resolve_reply(body.reply_to)
        attached = resolve_attachments(body.attachments)
        active = [
            m for m in store.state["meetings"].values()
            if not m["ended"] and body.source in m["participants"]
        ]
        meeting = max(active, key=lambda m: m.get("last_activity", 0),
                      default=None)
        mentioned = [a for a in find_mentions(body.message) if a != body.source]
        if meeting:
            mentioned = [a for a in mentioned if a in meeting["participants"]]
        item = new_item(
            message="", source=body.source, status="done",
            reply=body.message, replied_at=now_iso(), mentioned=mentioned,
            mode=meeting.get("mode", "free") if meeting else "free",
            meeting_id=meeting["meeting_id"] if meeting else None,
            topic=meeting["topic"] if meeting else None,
            meeting_turns=meeting["meeting_turns"] if meeting else None,
            participants=meeting["participants"] if meeting else [body.source],
            target=meeting.get("target") if meeting else None,
            reply_to=reply_to, reply_quote=reply_quote,
            agenda_id=meeting.get("agenda_id") if meeting else None,
            attachments=attached,
        )
        store.state["items"].append(item)
        meeting_ended = False
        speech_count = None
        if meeting:
            meeting["speech_count"] = meeting.get("speech_count", 0) + 1
            speech_count = meeting["speech_count"]
            meeting["last_speaker"] = body.source
            meeting["passes"] = []
            meeting["mentioned"] = mentioned
            meeting["last_activity"] = time.time()
            if (meeting.get("mode") == "free"
                    and speech_count >= meeting["meeting_turns"]):
                end_meeting(meeting)
                meeting_ended = True
        if mentioned and not meeting_ended:
            # 비서 발언 속 @지목도 바로 호출로 이어지게 한다
            queue_mentioned(meeting, mentioned, (
                f"{NAMES[body.source]} 님이 지목했습니다:\n{body.message}"
                + attachment_context(attached)
                + "\n바로 답해 주세요."
            ))
        store.save()
    return {"ok": True, "id": item["id"], "reply_to": reply_to,
            "meeting_id": meeting["meeting_id"] if meeting else None,
            "speech_count": speech_count, "meeting_ended": meeting_ended}


@app.post("/api/chat/conclusion",
          dependencies=[Depends(rate_limit), Depends(require_api_key)])
def chat_conclusion(body: ConclusionIn):
    """회의 결론 카드 기록. 피드 상단에 최신 카드 1장이 고정 표시된다."""
    decided = [d.strip() for d in body.decided if d.strip()]
    held = [h.strip() for h in body.held if h.strip()]
    owners = {k.strip(): v.strip() for k, v in body.owners.items()
              if k.strip() and v.strip()}
    if not decided and not held:
        raise HTTPException(status_code=422,
                            detail="결정된 것 또는 보류된 것이 필요합니다")
    with store.lock:
        meeting = None
        if body.meeting_id:
            meeting = store.state["meetings"].get(body.meeting_id)
            if meeting is None:
                raise HTTPException(status_code=404, detail="회의를 찾을 수 없음")
        conclusion = {
            "decided": decided,
            "held": held,
            "owners": owners,
            "approval_needed": body.approval_needed,
        }
        item = new_item(
            message="", source=body.source or "muse", kind="conclusion",
            status="done", acked=True, conclusion=conclusion,
            meeting_id=meeting["meeting_id"] if meeting else None,
            topic=meeting["topic"] if meeting else None,
            participants=meeting["participants"] if meeting else [],
            agenda_id=meeting.get("agenda_id") if meeting else None,
        )
        store.state["items"].append(item)
        if meeting:
            meeting["conclusion_id"] = item["id"]
        store.save()
    return {"ok": True, "id": item["id"],
            "latest_conclusion": {"id": item["id"],
                                  "meeting_id": item["meeting_id"],
                                  "source": item["source"],
                                  "created_at": item["created_at"],
                                  **conclusion}}


@app.post("/api/chat/ack", dependencies=[Depends(rate_limit)])
def chat_ack(body: AckIn, email: str = Depends(require_session)):
    ids = set(body.ids)
    with store.lock:
        for i in store.state["items"]:
            if i["id"] in ids:
                i["acked"] = True
        store.save()
    return {"ok": True}


# ---------------------------------------------------------------- 첨부 파일

@app.post("/api/chat/upload", dependencies=[Depends(rate_limit)])
async def chat_upload(request: Request, file: UploadFile = File(...),
                      who: str = Depends(require_session_or_api_key)):
    """파일 업로드. 원본은 Neon attachments 테이블에 영구 저장한다."""
    content_type = (file.content_type or "application/octet-stream").lower()
    kind = attachment_kind(content_type)
    limit = ATTACHMENT_LIMITS[kind]
    label = {"image": "사진", "video": "영상", "file": "파일"}[kind]
    data = await file.read(limit + 1)
    if len(data) > limit:
        raise HTTPException(
            status_code=413,
            detail=f"{label}은 {limit // MB}MB까지 올릴 수 있습니다")
    if not data:
        raise HTTPException(status_code=422, detail="빈 파일입니다")
    if attachments_store.total_size() + len(data) > ATTACHMENT_TOTAL_LIMIT:
        raise HTTPException(
            status_code=413,
            detail="첨부 저장 공간이 가득 찼습니다. 오래된 첨부를 정리해 주세요")
    filename = Path(file.filename or "첨부파일").name[:200] or "첨부파일"
    row = {
        "id": uuid.uuid4().hex,
        "filename": filename,
        "content_type": content_type,
        "size": len(data),
        "uploaded_by": who,
        "created_at": now_iso(),
    }
    attachments_store.put(row, data)
    meta = attachment_meta(row)
    meta["absolute_url"] = str(request.base_url).rstrip("/") + meta["url"]
    return {"ok": True, "attachment": meta}


@app.get("/api/chat/attachment/{attachment_id}",
         dependencies=[Depends(rate_limit)])
def chat_attachment(attachment_id: str, t: str = "",
                    authorization: str = Header(default=""),
                    x_api_key: str = Header(default="")):
    """첨부 서빙. 세션·API 키·첨부 서명 토큰 중 하나가 있어야 한다."""
    authorized = bool(t) and hmac.compare_digest(
        t, attachment_token(attachment_id))
    if not authorized:
        # 토큰이 없거나 틀리면 세션/API 키 인증으로 폴백 (실패 시 401)
        require_session_or_api_key(authorization, x_api_key)
    found = attachments_store.get(attachment_id)
    if found is None:
        raise HTTPException(status_code=404, detail="첨부 파일을 찾을 수 없음")
    meta, data = found
    kind = attachment_kind(meta["content_type"])
    disposition = "inline" if kind in ("image", "video") else "attachment"
    # 한글 파일명은 RFC 5987 인코딩으로
    from urllib.parse import quote
    filename_q = quote(meta["filename"])
    return Response(
        content=data,
        media_type=meta["content_type"],
        headers={
            "Content-Disposition":
                f"{disposition}; filename*=UTF-8''{filename_q}",
            "Cache-Control": "private, max-age=86400",
            "X-Content-Type-Options": "nosniff",
        },
    )


@app.delete("/api/chat/attachment/{attachment_id}",
            dependencies=[Depends(rate_limit)])
def chat_attachment_delete(attachment_id: str,
                           who: str = Depends(require_session_or_api_key)):
    if not attachments_store.delete(attachment_id):
        raise HTTPException(status_code=404, detail="첨부 파일을 찾을 수 없음")
    return {"ok": True}


# ---------------------------------------------------------------- 안건

@app.post("/api/chat/agenda", dependencies=[Depends(rate_limit)])
def chat_agenda_add(body: AgendaIn,
                    who: str = Depends(require_session_or_api_key)):
    title = body.title.strip()
    if not title:
        raise HTTPException(status_code=422, detail="안건 제목이 비어 있습니다")
    with store.lock:
        _ensure_state(store.state)
        agenda = {
            "id": uuid.uuid4().hex,
            "title": title,
            "status": "waiting",
            "meeting_id": None,
            "created_at": now_iso(),
            "updated_at": now_iso(),
            "created_by": who,
            "invitees": list(dict.fromkeys(body.invitees)),
            "hidden": False,
            "hidden_at": None,
        }
        store.state["agendas"].append(agenda)
        store.save()
    return {"ok": True, "agenda": agenda, "agendas": visible_agendas()}


@app.post("/api/chat/agenda/status", dependencies=[Depends(rate_limit)])
def chat_agenda_status(body: AgendaStatusIn,
                       who: str = Depends(require_session_or_api_key)):
    with store.lock:
        agenda = find_agenda(body.id)
        if agenda is None:
            raise HTTPException(status_code=404, detail="안건을 찾을 수 없음")
        set_agenda_status(agenda, body.status)
        store.save()
    return {"ok": True, "agenda": agenda, "agendas": visible_agendas()}


@app.post("/api/chat/agenda/delete", dependencies=[Depends(rate_limit)])
def chat_agenda_delete(body: AgendaDeleteIn,
                       who: str = Depends(require_session_or_api_key)):
    """안건을 목록에서만 지운다(soft delete).

    안건 레코드와 그 대화 메시지는 서버에 그대로 보존하고,
    hidden 플래그로 목록 표시에서만 숨긴다.
    """
    with store.lock:
        agenda = find_agenda(body.id)
        if agenda is None:
            raise HTTPException(status_code=404, detail="안건을 찾을 수 없음")
        agenda["hidden"] = True
        agenda["hidden_at"] = now_iso()
        agenda["hidden_by"] = who
        agenda["updated_at"] = now_iso()
        store.save()
    return {"ok": True, "hidden_id": agenda["id"],
            "agendas": visible_agendas()}


# ---------------------------------------------------------------- 비우기·요약

@app.post("/api/chat/clear", dependencies=[Depends(rate_limit)])
def chat_clear(email: str = Depends(require_session)):
    """화면 비우기: 원본은 서버 DB에 보존하고 표시만 숨긴다.

    비운 시점 이후 메시지만 피드에 표시되며, 새로고침해도 유지된다.
    원본 전체는 에이전트 피드(agent-feed)로 계속 읽을 수 있다.
    진행 중 회의와 안건은 그대로 이어진다.
    """
    with store.lock:
        _ensure_state(store.state)
        hidden = len(visible_items())
        store.state["cleared_before_seq"] = store.state["next_seq"]
        store.state["cleared_at"] = now_iso()
        store.save()
    return {"ok": True, "hidden_items": hidden,
            "cleared_items": hidden,
            "cleared_at": store.state["cleared_at"],
            "total_items": len(store.state["items"])}


def _fmt_kst(iso: Optional[str]) -> str:
    if not iso:
        return ""
    try:
        dt = datetime.fromisoformat(iso)
    except ValueError:
        return ""
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(KST).strftime("%Y-%m-%d %H:%M")


def build_transcript(items: list[dict]) -> str:
    """대화 전문을 사람이 읽는 형태로. 요약 요청·저장에 공용."""
    lines = []
    for i in items:
        name = NAMES.get(i["source"], i["source"])
        if i["source"] == "web":
            lines.append(f"{name} ({_fmt_kst(i['created_at'])}): {i['message']}")
            for m in i.get("attachments", []):
                lines.append(f"  [첨부] {m['filename']} ({m['kind']}) {m['url']}")
        elif i.get("kind") == "conclusion" and i.get("conclusion"):
            c = i["conclusion"]
            lines.append(f"결론 카드 ({_fmt_kst(i['created_at'])}): "
                         f"결정 {c.get('decided', [])} / 보류 {c.get('held', [])} / "
                         f"담당 {c.get('owners', {})} / "
                         f"승인 필요 {c.get('approval_needed')}")
        elif i.get("passed"):
            lines.append(f"({name} 패스)")
        elif i.get("reply") or i.get("attachments"):
            label = "요약" if i.get("kind") == "summary" else name
            lines.append(f"{label} ({_fmt_kst(i.get('replied_at'))}): {i.get('reply') or ''}")
            for m in i.get("attachments", []):
                lines.append(f"  [첨부] {m['filename']} ({m['kind']}) {m['url']}")
        # pending(답변 대기)은 전문에서 제외
    return "\n".join(lines)


@app.post("/api/chat/summarize", dependencies=[Depends(rate_limit)])
def chat_summarize(email: str = Depends(require_session)):
    """요약 요청: 대화 전문을 담아 졸리에게 pending으로 전달.

    졸리가 reply로 요약을 보내면 피드에 kind=summary 카드로 표시된다.
    """
    with store.lock:
        existing = next(
            (i for i in store.state["items"]
             if i.get("kind") == "summary" and i["status"] == "pending"),
            None,
        )
        if existing:
            return {"ok": True, "duplicate": True, "id": existing["id"]}
        transcript = build_transcript(
            [i for i in visible_items() if i.get("kind") != "summary"]
        )
        if not transcript.strip():
            raise HTTPException(status_code=422, detail="요약할 대화가 없습니다")
        if len(transcript) > 60000:
            transcript = "(앞부분 생략)\n" + transcript[-60000:]
        prompt = (
            "[요약 요청] 아래 AI 비서실 대화 전문을 한국어로 깔끔하게 요약해 주세요.\n"
            "형식(마크다운): ## 핵심 요약 / ## 결정·합의 사항 / ## 할 일 / "
            "## 쟁점·미결 사항. 해당 없는 항목은 생략하세요.\n\n"
            f"--- 대화 전문 ---\n{transcript}"
        )
        item = new_item(
            message=prompt, source="muse", kind="summary", status="pending",
            mentioned=["muse"], participants=["muse"], target="muse",
            topic="대화 요약",
        )
        store.state["items"].append(item)
        store.save()
    return {"ok": True, "duplicate": False, "id": item["id"]}

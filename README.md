# AI 비서실 릴레이

대표님 + 뮤즈(muse) · 피클(pickle) · 록비서(rok)가 한 방에서 대화하고,
비서들이 돌아가며 자동 회의를 하는 구조의 중계 서버 (FastAPI, Render 무료).

## API

| 메서드 | 경로 | 인증 | 설명 |
|---|---|---|---|
| POST | `/api/auth/google` | — | Google ID 토큰 검증 → 24시간 세션 토큰 |
| POST | `/api/chat/send` | 세션 | 대표님 지시 등록. `participants`, `meeting_turns`(1~30, 기본 8), `target`(1:1) |
| GET | `/api/chat/signal?source=muse` | API 키 | 자기 몫 pending 존재 여부 (토큰 절약용 경량 확인) |
| GET | `/api/chat/pending?source=muse` | API 키 | 자기 몫 pending 항목 + 최근 대화 맥락(context, 최근 20개) |
| POST | `/api/chat/reply` | API 키 | `{id, reply, reply_to?, consensus?, pass?}` — 발언·패스·합의 종료, `reply_to`로 말풍선 답글 |
| POST | `/api/chat/extend` | 세션 | `{meeting_id, add_turns}` — 회의 연장 |
| GET | `/api/chat/feed` | 세션 | 전체 대화 + 진행 중 회의 |
| GET | `/api/chat/agent-feed` | API 키 | 에이전트용 피드 (세션 피드와 동일 내용) |
| POST | `/api/chat/agent-message` | API 키 | `{source, message}` — 비서 주도 발언 (대표님 초대 시 참여 인사, 분당 5회) |
| POST | `/api/chat/conclusion` | API 키 | `{meeting_id?, source?, decided[], held[], owners{}, approval_needed}` — 회의 결론 카드 기록, 피드 상단 고정 |
| POST | `/api/chat/ack` | 세션 | 대시보드 표시 확인 |
| POST | `/api/chat/clear` | 세션 | 화면 비우기 — 원본은 보존하고 표시만 숨김(회의·안건 유지, agent-feed에서 계속 읽힘) |
| POST | `/api/chat/summarize` | 세션 | 대화 전문을 뮤즈에게 요약 요청 (pending 전달) |
| GET | `/api/public/guide-downloads` | — | 설치 가이드 PDF 다운로드 누적·오늘 수 (공개 카운터) |
| POST | `/api/public/guide-downloads` | — | 다운로드 1회 집계 (`total`·KST 날짜별 +1, 분당 상한) |
| POST | `/even-outing/voice-query` | — | Even G2 '오늘 갈 만한 곳' 음성 질의 — multipart `audio`(WAV 16kHz mono s16le) 또는 JSON `text`/`audio_base64` → Groq Whisper(`whisper-large-v3-turbo`, `ko`) STT → 조건 매칭. `GROQ_API_KEY` 미설정 + 오디오면 503 `stt_not_configured` |
| GET | `/even-outing-widget` | — | Even G2 '오늘 갈 만한 곳' Widget — 1분마다 다음 장소(`1/5 → … → 5/5`)로 회전. 소스 `Even-outing/places.json` 5분 캐시, 404/실패 시 내장 2026-12-26 5곳 폴백 |
| GET | `/rokid/board` | — | Rokid AI 글래스 홈 화면 보드(공개, `Cache-Control: no-store`) — KST `time`·`date`, `news`(Even news.json 상위 3개 헤드라인), `outings`(오늘 갈 만한 곳 상위 2곳 제목·한 줄 요약), `status: "ready"` |
| POST | `/rokid/ask` | (선택) `X-Rokid-Key` | Rokid 하이브리드 질의 — 오디오(`audio_b64`/multipart)면 Groq Whisper STT 후 `delegated`(피클 업무 위임→AI 비서실 pending)·`news`·`outing`·`instant`(Groq Chat Completions 즉답)으로 라우팅 |
| GET | `/music/developer-token` | — | Even G2 애플뮤직 가사 앱용 MusicKit Developer Token(ES256 JWT, 12시간 유효, 만료 1시간 전 재발급·인메모리 캐시). `MUSICKIT_TEAM_ID`·`MUSICKIT_KEY_ID`·`MUSICKIT_PRIVATE_KEY` 미설정 시 503 `musickit_not_configured` + `missing` |
| POST | `/music/translate-lyrics` | — | 가사 줄별 한국어 번역 + 한/영/일 한글 발음 — `{"lines": [...], "title", "artist", "include_pronunciation"}` (최대 200줄, 빈 줄 유지) → `{"ok", "translations", "pronunciations", "lang", "provider"}`. Groq Chat Completions(`GROQ_API_KEY`) → Google 공개 번역 폴백, (title, artist, hash(lines), include_pronunciation) LRU 100곡 캐시 |
| POST | `/api/chat/upload` | 세션/API 키 | 파일 업로드 (multipart). 사진 10MB·영상 50MB·파일 20MB, Neon attachments 테이블 영구 저장 |
| GET | `/api/chat/attachment/{id}?t=토큰` | 세션/API 키/서명 토큰 | 첨부 서빙 (사진·영상 inline, 파일 다운로드) |
| DELETE | `/api/chat/attachment/{id}` | 세션/API 키 | 첨부 삭제 |

무한루프 방지: 턴 상한 30, 중복 reply 시 다음 턴 재생성 금지, 같은 회의 pending 중복 생성 금지.
첨부는 send/reply/agent-message의 `attachments: [id]`로 메시지에 연결되고, pending 맥락에도 메타데이터가 실린다.
상태 저장은 `DATABASE_URL`이 있으면 Neon Postgres 단일 행 JSONB(영구 저장,
재배포·재시작해도 대화 유지), 없으면 `/tmp` JSON 파일 폴백. 최대 1000건(pending 보존).
`/healthz` 응답의 `storage` 필드로 현재 백엔드(postgres/file) 확인 가능.

## 환경변수

`.env.example` 참조. 비밀값은 Render 환경변수에만 넣고 코드·채팅에 평문 금지.

- `RELAY_SHARED_KEY` — 에이전트 공용 키 (32자 이상 랜덤)
- `GOOGLE_CLIENT_ID` — Google OAuth 클라이언트 ID
- `ALLOWED_EMAILS` — 로그인 허용 이메일 (콤마 구분)
- `ALLOWED_ORIGINS` — 대시보드 주소 (CORS)
- `DATABASE_URL` — Neon Postgres 연결 문자열 (선택, 없으면 파일 폴백)
- `GROQ_API_KEY` — Groq Whisper STT·Chat Completions 키 (`/even-outing/voice-query` 음성 변환, `/rokid/ask` 음성 인식·즉답용, 선택. 없으면 오디오 요청에 503 `stt_not_configured`, 즉답에 503 `llm_not_configured`, 텍스트 뉴스·아웃팅 질의는 정상 동작)
- `ROKID_APP_KEY` — Rokid 안경 인증 키(선택). 설정된 경우에만 `/rokid/ask`가 `X-Rokid-Key` 또는 `Authorization: Bearer` 헤더를 검사한다. 미설정 시 통과(테스트·초기 연동 편의)
- `ROKID_GROQ_MODEL` — `/rokid/ask` 즉답에 먼저 시도할 Groq 모델 지정(선택). 미설정 시 `openai/gpt-oss-20b` → `qwen/qwen3.8-27b` → `llama-3.3-70b-versatile` → `llama-3.1-8b-instant` 순 폴백
- `MUSICKIT_TEAM_ID` · `MUSICKIT_KEY_ID` · `MUSICKIT_PRIVATE_KEY` — Apple Developer MusicKit 키(팀 ID·Key ID·`.p8` PEM). `/music/developer-token`용. PEM은 실제 줄바꿈, 리터럴 `\n` 이스케이프, 한 줄 PEM 모두 허용. 하나라도 없으면 503 `musickit_not_configured`(+ `missing` 배열)
- `MUSIC_TRANSLATE_MODEL` — `/music/translate-lyrics` LLM 번역에 먼저 시도할 모델 지정(선택). 미설정 시 Groq `openai/gpt-oss-20b` → `qwen/qwen3.8-27b` → `openai/gpt-oss-120b` → `llama-3.3-70b-versatile` → `llama-3.1-8b-instant` 순 폴백
- `OPENAI_API_KEY` — (선택) Groq 키가 없을 때 `/music/translate-lyrics` LLM 번역 백엔드로 사용

## Even G2 '오늘 갈 만한 곳' 음성 질의

`POST /even-outing/voice-query` (공개, CORS `*`, `Cache-Control: no-store`)

- multipart/form-data: `audio` 파일(WAV 16kHz mono s16le) + 선택 `format`·`places`
- JSON: `{"audio_base64": "...", "format": "wav", "places": [...]}` 또는 텍스트 직접 질의 `{"text": "실내 무료 추천해줘"}`
- 오디오 + `GROQ_API_KEY` 설정 시 Groq Whisper(`https://api.groq.com/openai/v1/audio/transcriptions`, 모델 `whisper-large-v3-turbo`, `language=ko`)로 전사 후 한국어 조건 매칭:
  - 실내/따뜻/추워/안추운 → `indoor: true` · 야외/밤/야간/빛/축제 → `outdoor`·`night` · 무료/공짜/돈안드는 → `free: true`
  - 공연/뮤지컬/쇼 → 공연 · 전시/박물관/과학관 → 전시·체험 · 근처/화곡/목동/강서/양천 → 인근 우선 정렬
- 응답: `{"ok": true, "transcript", "filter", "count", "items": [...], "matched_ids", "conditions", "message", "provider", "source"}`
- 장소 데이터: 요청 `places` 배열 → 없으면 `https://ipudding1986-eng.github.io/Even-outing/places.json` 5분 캐시 → 404/실패 시 내장 2026-12-26 기본 5곳 폴백
- `GET /even-outing-widget`: 1분마다 다음 장소로 회전하는 Widget JSON (`date`, `time`, `index`, `title`, `place`, `summary`, KST `HH:MM`)

## Rokid AI 글래스 하이브리드 엔드포인트

Rokid AI Glasses(YodaOS-Sprite, 480×640 단색) 단독 앱이 직접 호출한다. 표준 라이브러리만 사용, 공개 CORS(`*`), `Cache-Control: no-store`.

- `GET /rokid/board` → `{"time": "08:30", "date": "12월 26일 (토)", "news": ["헤드라인1", ...], "outings": ["장소 제목 · 한 줄 요약", ...], "status": "ready"}`
  - `news`: Even `news.json` 5분 캐시의 상위 3개 헤드라인(문자열)
  - `outings`: 오늘 갈 만한 곳 데이터 상위 2곳(문자열, 제목 + 첫 문장 요약)
- `POST /rokid/ask` — JSON `{"text": "..."}` 또는 `{"audio_b64": "...", "mime_type": "audio/wav"}` (`audio_base64` 별칭, multipart `audio` 파일도 가능)
  - 오디오가 있으면 Groq Whisper(`whisper-large-v3-turbo`, `language=ko`)로 한국어 전사
  - 의도 라우팅(우선순위):
    1. `delegated` — `피클`·`비서실`·`메모`·`기억`·`예약`·`메일`·`일정 잡아`·`보내줘` 등 → `/api/chat/send`의 `chat_send` 로직을 재사용해 `[로키드 안경] <문장>`을 대표님 메시지로 저장하고 `pickle` 앞 pending 생성. 안경엔 `"비서실에 접수했어요. 5분 내로 피클이 확인해서 처리할게요."` 반환. 내부 저장이 실패해도 500 대신 200 `{ok: false, error: "delegation_failed"}` 안내 메시지
    2. `news` — `뉴스`·`브리핑`·`소식` → 오늘 뉴스 상위 3건 요약(`provider: "cache"`)
    3. `outing` — `갈 만한`·`나들이`·`행사`·`어디 갈` 등 → 오늘 갈 만한 곳 조건 매칭 요약(`provider: "cache"`)
    4. `instant` — 그 외 일반 질문 → Groq Chat Completions(`openai/gpt-oss-20b` 우선, `provider: "groq"`). 시스템 프롬프트로 2문장·80자 내외 한국어 즉답
  - 응답: `{"ok", "mode", "transcript", "answer", "latency_ms", "provider", ...}` (`provider`: `groq` | `cache` | `ai-office`). 오류에는 `error` 코드와 `detail`·`answer` 안내 문구
  - `ROKID_APP_KEY` 가 설정된 경우에만 `X-Rokid-Key` / `Authorization: Bearer` 검사

## Even G2 애플뮤직 가사·번역 엔드포인트 (MusicKit)

Even Realities G2용 `even-g2-lyrics-player`(Apple Music 내장 플레이어 + 싱크 가사 + 한국어 번역) 앱이 호출한다. 공개 CORS(`*`), `Cache-Control: no-store`.

- `GET /music/developer-token` → `{"ok": true, "token": "<ES256 JWT>", "expires_at": <unix>}`
  - 헤더 `{alg: "ES256", kid: MUSICKIT_KEY_ID}`, 페이로드 `{iss: MUSICKIT_TEAM_ID, iat, exp: iat + 43200}`
  - 서명: `cryptography`로 ECDSA P-256/SHA-256 → JWS 형식 R||S 64바이트(32+32, base64url)
  - 토큰은 인메모리 캐시, 만료 1시간 전부터 재발급. 키/팀 ID가 바뀌면 즉시 새로 서명
  - 환경변수 하나라도 없으면 **503** `{"ok": false, "error": "musickit_not_configured", "missing": ["MUSICKIT_PRIVATE_KEY", ...]}`
  - PEM을 읽을 수 없으면 503 `musickit_key_invalid`(`reason`: `invalid_pem` | `not_p256`)
- `POST /music/translate-lyrics` — JSON `{"lines": ["line1", ...], "title": "...", "artist": "...", "include_pronunciation": true}`
  - 최대 200줄 · 전체 20,000자 · 줄당 빈 문자열/`null`은 빈 줄로 유지(번역·발음 결과에서도 `""`)
  - 응답: `{"ok": true, "translations": ["번역1", ...], "pronunciations": ["발음1", ...], "lang": "en" | "ja" | "ko" | "mixed" | "unknown", "provider": "groq" | "google" | "groq+google" | "empty", "cached": true|false}` (배열은 모두 입력과 같은 길이)
  - `translations`: 줄별 자연스러운 한국어 번역. `pronunciations`: 영어·일본어(한자·히라가나·가타카나) 원문의 한글 발음 — 예 `"Hello, it's me"` → `"헬로, 잇츠 미"`, `"君の名は"` → `"키미노 나와"`, `"ありがとう"` → `"아리가토"`
  - 빈 줄 · 한국어 전용 줄 · 간주 줄(`♪`, `[Instrumental]` 등)은 두 배열 모두 `""`. 한국어 전용·간주 줄은 업체에 보내지 않는다
  - `include_pronunciation`(기본 `true`): 기존처럼 `{"lines": [...]}`만 보내도 발음이 함께 온다. `false`면 LLM에 번역만 요청하고 응답에서 `pronunciations`를 생략한다
  - 번역기 우선순위: ① LLM — `GROQ_API_KEY`(또는 `GROQ_WHISPER_API_KEY`)가 있으면 Groq Chat Completions로 20줄씩 나눠 `{"translations": [...], "pronunciations": [...]}` JSON 객체를 강제(줄 수가 다르면 다음 모델 → 그래도 실패하면 Google). 모델이 배열 하나만 주거나 발음 배열이 없으면 번역은 살리고 발음은 `""`. ② Google 공개 번역 `translate.googleapis.com/translate_a/single?client=gtx&sl=auto&tl=ko&dt=t` 줄별 폴백(동시 6요청, 이때 발음은 `""`)
  - 인메모리 LRU 캐시: 키 `(title, artist, sha256(\n으로 이은 lines), include_pronunciation)`, 최대 100곡. 번역·발음을 함께 저장하고 캐시 적중 시 `cached: true`로 업체를 다시 호출하지 않는다
  - 오류: 400 `invalid_json` / `invalid_request` / `invalid_lines` / `too_many_lines` / `lyrics_too_long`, 429 `rate_limited`(분당 상한), 502 `translate_failed`(LLM·Google 모두 실패)

## 테스트

```bash
pip install -r requirements-dev.txt
pytest -q
```

## 비서 연결

토큰 절약 폴링 방식은 [docs/agent-polling.md](docs/agent-polling.md) 참조.

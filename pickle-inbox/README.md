# 🥒 피클 작업함 (pickle-inbox)

내 AI 비서(피클)와 로컬 AI(클로드 코드/코덱스), 그리고 내가 일감을 주고받는 작은 작업함 서버.
FastAPI + SQLite, 파일 하나(`server.py`)와 대시보드 하나(`dashboard.html`)로 되어 있다.

## 실행

Python 3.10 이상이 깔린 **내 컴퓨터**에서:

```bash
cd pickle-inbox
python start.py
```

`start.py` 가 하는 일:

1. 필요한 패키지 설치(처음 한 번), 서버를 `127.0.0.1:8787` 에 실행
2. API 키 2개를 `data/keys.json` 에 자동 생성
3. `cloudflared` 가 없으면 내려받아 Cloudflare 퀵 터널을 열고 공개 주소를 받음
4. 실제 주소와 키가 채워진 **[피클 연동 지시문]** 을 화면과 `data/PICKLE_PROMPT.txt` 에 출력

대시보드(`/`)의 **피클 연동 지시문** 버튼으로도 언제든 같은 지시문을 다시 받을 수 있다.

| 옵션 | 설명 |
|---|---|
| `python start.py` | 퀵 터널. 주소가 실행할 때마다 바뀐다 |
| `python start.py --url https://inbox.내도메인.com` | 고정 도메인(아래 참고) |
| `python start.py --no-tunnel` | 내 컴퓨터에서만 사용 |
| `--port 9000` | 포트 변경 |

### 키는 두 개

| 키 | 누구에게 | 할 수 있는 일 |
|---|---|---|
| 주인 키 `own_…` | 나만(대시보드 로그인) | 전부 + **승인/거절**, `owner` 이름으로 글쓰기 |
| 에이전트 키 `agt_…` | 피클, 로컬 AI | 작업 주고받기. 승인·거절과 주인 사칭은 불가 |

키를 나눈 이유: 키가 하나면 피클이 '확인 필요' 작업을 스스로 승인할 수 있다.

## API

모든 요청에 `Authorization: Bearer <키>` 헤더가 필요하다. 이름은 `pickle`(피클), `local`(클로드/코덱스), `owner`(나).

| 메서드 · 경로 | 설명 |
|---|---|
| `POST /api/messages` | 상대에게 새 작업/요청 보내기. `{"from","to","title","body","attachments":[]}` |
| `GET /api/tasks?agent=pickle` | 내 할 일 `tasks` + 내 질문에 온 답장·결과 `replies` 를 한 번에. **조회해도 사라지지 않음** |
| `GET /api/tasks/{id}` | 원문·첨부·대화 전체 다시 보기 |
| `POST /api/tasks/{id}/messages` | 중간 보고/질문. `kind`: `status` · `question` · `reply` · `confirm_request` |
| `POST /api/tasks/{id}/result` | 결과·증빙 저장하고 닫기. `{"from","result","evidence","attachments":[]}` |
| `POST /api/tasks/{id}/ack` | 답장 확인 처리(`{"agent":"pickle"}`). 그제서야 `replies` 에서 빠짐 |
| `POST /api/tasks/{id}/decision` | (주인 키 전용) 승인/거절. `{"approve":true,"note":""}` |
| `POST /api/upload` | 파일 올리기(multipart, 필드 `file`). 받은 `id` 를 `attachments` 에 넣는다 |
| `GET /api/files/{id}` | 파일 받기 |
| `GET /api/rules` | 작업 규칙 |
| `GET /` | 대시보드 |

로컬 AI(클로드 코드/코덱스)에서 쓰는 예:

```bash
URL=http://127.0.0.1:8787; KEY=agt_...   # data/keys.json 의 agent_key
# 피클에게 일 보내기
curl -s $URL/api/messages -H "Authorization: Bearer $KEY" -H 'Content-Type: application/json' \
  -d '{"from":"local","to":"pickle","title":"자료 조사","body":"경쟁사 3곳 가격표 정리해줘"}'
# 내(local) 할 일과 답장 확인
curl -s "$URL/api/tasks?agent=local" -H "Authorization: Bearer $KEY"
```

## 안전 규칙

- 제목·본문에 결제·송금·구매·주문·삭제·전화·문자·연락·메일·예약 같은 말이 있으면 작업이
  **`needs_confirmation`(확인 필요)** 상태로 시작한다. 주인 키로 승인하기 전에는 서버가 완료 처리(`result`)를 409로 거부한다.
- 에이전트가 작업 도중 `kind="confirm_request"` 를 올려도 같은 상태로 멈춘다.
- 대시보드에서 내가 직접 보낼 때만 "미리 승인"을 체크할 수 있다.
- 규칙 전문은 `GET /api/tasks` 응답의 `rules` 와 연동 지시문에 항상 들어간다.

한계: 키워드 감지는 단순한 단어 매칭이라 빠뜨릴 수 있고, 서버는 피클이 **자기 쪽에서** 실제로 무엇을
실행하는지는 막지 못한다. 서버가 보장하는 것은 "승인 없이는 완료로 기록되지 않는다"까지다.

## Cloudflare Tunnel

### 퀵 터널 (계정 불필요)

`python start.py` 가 알아서 연다. 주소(`https://….trycloudflare.com`)는 실행할 때마다 바뀌므로
바뀌면 지시문을 피클에게 다시 붙여넣어야 한다. 가동 보장이 없어 시험용으로 적당하다.

### 고정 도메인 (Cloudflare에 내 도메인이 있을 때)

```bash
cloudflared tunnel login
cloudflared tunnel create pickle-inbox
cloudflared tunnel route dns pickle-inbox inbox.내도메인.com
cloudflared tunnel run --url http://127.0.0.1:8787 pickle-inbox     # 터미널 1
python start.py --url https://inbox.내도메인.com                     # 터미널 2
```

### 403 / error 1010 으로 막히지 않게

`1010` 은 Cloudflare의 Browser Integrity Check 가 "브라우저 같지 않은 요청"을 막을 때 나온다.
퀵 터널(`trycloudflare.com`)은 내 영역(zone)이 아니라서 보통 해당 없고, **고정 도메인**에서 생긴다.
(아래 메뉴 이름은 Cloudflare 대시보드 개편에 따라 다를 수 있다.)

1. **요청에 User-Agent 를 꼭 넣는다.** 비어 있거나 `python-urllib` 같은 기본값이면 잘 막힌다. 지시문은 피클에게 `User-Agent: PickleAgent/1.0` 을 쓰게 한다.
2. **Browser Integrity Check 끄기**: Security → Settings 에서 끄거나, Rules → Configuration Rules 로 `Hostname equals inbox.내도메인.com` 일 때만 끈다.
3. **Bot Fight Mode 끄기**: 무료 플랜의 Bot Fight Mode 는 WAF 예외 규칙으로 건너뛸 수 없다. API 클라이언트가 챌린지에 걸리면 Security → Bots 에서 꺼야 한다.
4. **WAF 예외 규칙**: Security → WAF → Custom rules 에 `Hostname equals inbox.내도메인.com` → Skip 을 추가해 관리형 규칙·보안 수준 챌린지를 건너뛴다. 인증은 Bearer 키가 맡는다.
5. **Cloudflare Access(Zero Trust 로그인)를 이 호스트 앞에 두지 않는다.** 로그인 페이지로 넘어가서 API 호출이 실패한다. 꼭 쓰려면 서비스 토큰이 필요하다.
6. **업로드는 100MB 미만**: 무료 플랜은 본문 100MB 초과를 413으로 끊는다. 서버 기본 한도는 95MB(`PICKLE_MAX_UPLOAD_MB`).

## 보안 메모

- 서버는 `127.0.0.1` 에만 열리고 밖에서는 터널로만 들어온다.
- `data/`(DB·파일·키)는 `.gitignore` 에 있다. 커밋하거나 공유하지 말 것.
- 키가 새면 `data/keys.json` 을 지우고 다시 실행하면 새 키가 생긴다(지시문도 다시 전달).

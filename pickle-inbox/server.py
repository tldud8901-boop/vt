"""피클 작업함 — 로컬 AI(클로드/코덱스) ↔ 피클 양방향 작업 API 서버.

실행:  python start.py        (서버 + Cloudflare 터널 + 연동 지시문 출력)
직접:  uvicorn server:app --host 127.0.0.1 --port 8787
"""
import hmac
import json
import os
import re
import secrets
import sqlite3
from contextlib import contextmanager
from datetime import datetime, timezone
from pathlib import Path
from typing import Optional

from fastapi import Depends, FastAPI, File, Form, HTTPException, Query, Request, UploadFile
from fastapi.responses import FileResponse, HTMLResponse
from pydantic import BaseModel, ConfigDict, Field

BASE_DIR = Path(__file__).resolve().parent
DATA_DIR = Path(os.environ.get("PICKLE_DATA_DIR", BASE_DIR / "data"))
FILES_DIR = DATA_DIR / "files"
DB_PATH = DATA_DIR / "inbox.db"
KEYS_PATH = DATA_DIR / "keys.json"
# Cloudflare 무료 플랜은 요청 본문이 100MB를 넘으면 413으로 끊는다.
MAX_UPLOAD_BYTES = int(os.environ.get("PICKLE_MAX_UPLOAD_MB", "95")) * 1024 * 1024

OPEN_STATUSES = ("pending", "in_progress", "needs_confirmation")
CLOSED_STATUSES = ("done", "rejected")
AGENT_RE = re.compile(r"^[a-z0-9_-]{1,32}$")
INLINE_TYPES = ("image/", "video/", "audio/")

RULES = [
    "결제·송금·구매·삭제·외부인에게 대신 연락(전화/문자/메일/메신저/예약 문의 포함)하는 작업은 "
    "절대 바로 실행하지 않는다.",
    "그런 작업은 POST /api/tasks/{id}/messages 에 kind=\"confirm_request\" 로 '무엇을, 누구에게, "
    "얼마에' 할지 적어 올리고, 주인이 승인할 때까지 멈춘다.",
    "status 가 needs_confirmation 인 작업은 실행 금지. 주인이 승인하면 status 가 pending 으로 "
    "돌아오고 approved=true 가 된다.",
    "승인받은 범위(금액·대상·횟수)를 벗어나면 다시 confirm_request 를 올린다.",
    "막히거나 애매하면 추측하지 말고 kind=\"question\" 으로 물어본다.",
    "끝나면 POST /api/tasks/{id}/result 에 결과와 증빙(영수증·캡처·링크 등)을 남기고 닫는다.",
]

# 작업 본문에 이런 말이 있으면 자동으로 '확인 필요' 상태로 시작한다(휴리스틱).
SENSITIVE_KO = [
    "결제", "송금", "이체", "입금", "구매", "주문", "환불", "삭제", "탈퇴", "해지",
    "전화", "문자", "연락", "메일", "카톡", "디엠", "예약",
]
SENSITIVE_EN = re.compile(
    r"\b(pay|payment|purchase|buy|order|transfer|wire|refund|delete|remove|cancel|"
    r"call|phone|email|e-mail|sms|text|dm|contact|book|reserve)\b",
    re.IGNORECASE,
)


def now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def load_keys() -> dict:
    DATA_DIR.mkdir(parents=True, exist_ok=True)
    FILES_DIR.mkdir(parents=True, exist_ok=True)
    keys = {}
    if KEYS_PATH.exists():
        keys = json.loads(KEYS_PATH.read_text())
    changed = False
    for name, prefix in (("owner_key", "own_"), ("agent_key", "agt_")):
        if not keys.get(name):
            keys[name] = prefix + secrets.token_urlsafe(32)
            changed = True
    if changed:
        KEYS_PATH.write_text(json.dumps(keys, indent=2))
        try:
            KEYS_PATH.chmod(0o600)
        except OSError:
            pass
    keys["owner_key"] = os.environ.get("PICKLE_OWNER_KEY") or keys["owner_key"]
    keys["agent_key"] = os.environ.get("PICKLE_AGENT_KEY") or keys["agent_key"]
    return keys


KEYS = load_keys()


@contextmanager
def db():
    conn = sqlite3.connect(DB_PATH, timeout=10)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA foreign_keys=ON")
    try:
        yield conn
        conn.commit()
    finally:
        conn.close()


def init_db() -> None:
    with db() as c:
        c.execute("PRAGMA journal_mode=WAL")
        c.executescript(
            """
            CREATE TABLE IF NOT EXISTS tasks(
              id TEXT PRIMARY KEY, from_agent TEXT NOT NULL, to_agent TEXT NOT NULL,
              title TEXT NOT NULL, body TEXT NOT NULL, attachments TEXT NOT NULL DEFAULT '[]',
              status TEXT NOT NULL, sensitive INTEGER NOT NULL DEFAULT 0,
              sensitive_reason TEXT NOT NULL DEFAULT '', approved INTEGER NOT NULL DEFAULT 0,
              result TEXT, evidence TEXT, result_attachments TEXT NOT NULL DEFAULT '[]',
              created_at TEXT NOT NULL, updated_at TEXT NOT NULL, closed_at TEXT);
            CREATE TABLE IF NOT EXISTS messages(
              id INTEGER PRIMARY KEY AUTOINCREMENT, task_id TEXT NOT NULL REFERENCES tasks(id),
              from_agent TEXT NOT NULL, kind TEXT NOT NULL, body TEXT NOT NULL,
              attachments TEXT NOT NULL DEFAULT '[]', created_at TEXT NOT NULL);
            CREATE TABLE IF NOT EXISTS acks(
              task_id TEXT NOT NULL, agent TEXT NOT NULL,
              last_message_id INTEGER NOT NULL DEFAULT 0, result_acked INTEGER NOT NULL DEFAULT 0,
              PRIMARY KEY(task_id, agent));
            CREATE TABLE IF NOT EXISTS files(
              id TEXT PRIMARY KEY, filename TEXT NOT NULL, content_type TEXT NOT NULL,
              size INTEGER NOT NULL, uploaded_by TEXT NOT NULL, created_at TEXT NOT NULL);
            CREATE INDEX IF NOT EXISTS idx_tasks_to ON tasks(to_agent, status);
            CREATE INDEX IF NOT EXISTS idx_msg_task ON messages(task_id, id);
            """
        )


init_db()
app = FastAPI(title="Pickle Inbox", docs_url=None, redoc_url=None, openapi_url=None)


# ---------- 인증 ----------
def auth(request: Request) -> str:
    """Bearer 토큰 검사. 'owner'(대시보드) 또는 'agent'(피클·로컬 AI) 역할을 돌려준다."""
    header = request.headers.get("authorization", "")
    scheme, _, token = header.partition(" ")
    token = token.strip()
    if scheme.lower() == "bearer" and token:
        if hmac.compare_digest(token.encode(), KEYS["owner_key"].encode()):
            return "owner"
        if hmac.compare_digest(token.encode(), KEYS["agent_key"].encode()):
            return "agent"
    raise HTTPException(401, "Authorization: Bearer <API 키> 헤더가 필요합니다.",
                        headers={"WWW-Authenticate": "Bearer"})


def clean_agent(name: str, role: str, acting: bool = True) -> str:
    """acting=True 면 '그 이름으로 행동'하는 것이라 owner 사칭을 막는다."""
    name = (name or "").strip().lower()
    if not AGENT_RE.match(name):
        raise HTTPException(422, "agent 이름은 영문 소문자·숫자·-·_ 1~32자여야 합니다.")
    if acting and name == "owner" and role != "owner":
        raise HTTPException(403, "'owner' 이름은 주인 키로만 쓸 수 있습니다.")
    return name


# ---------- 요청 모델 ----------
class Base(BaseModel):
    model_config = ConfigDict(populate_by_name=True)


class NewMessage(Base):
    from_: str = Field(alias="from")
    to: str
    title: str = Field("", max_length=200)
    body: str = Field(min_length=1, max_length=20000)
    attachments: list[str] = []
    requires_confirmation: bool = False
    pre_approved: bool = False  # 주인 키로 보낼 때만 인정


class ThreadMessage(Base):
    from_: str = Field(alias="from")
    body: str = Field(min_length=1, max_length=20000)
    kind: str = "status"  # status | question | reply | confirm_request
    attachments: list[str] = []


class Result(Base):
    from_: str = Field(alias="from")
    result: str = Field(min_length=1, max_length=50000)
    evidence: str = Field("", max_length=50000)
    attachments: list[str] = []


class Ack(Base):
    agent: str
    message_id: Optional[int] = None


class Decision(Base):
    approve: bool
    note: str = Field("", max_length=5000)


# ---------- 헬퍼 ----------
def sensitive_hits(text: str) -> list[str]:
    hits = [w for w in SENSITIVE_KO if w in text]
    hits += sorted({m.group(0).lower() for m in SENSITIVE_EN.finditer(text)})
    return hits


def check_files(c: sqlite3.Connection, ids: list[str]) -> str:
    for fid in ids:
        if not c.execute("SELECT 1 FROM files WHERE id=?", (fid,)).fetchone():
            raise HTTPException(422, f"첨부파일 {fid} 이(가) 없습니다. 먼저 POST /api/upload 하세요.")
    return json.dumps(ids)


def file_infos(c: sqlite3.Connection, ids_json: str) -> list[dict]:
    out = []
    for fid in json.loads(ids_json or "[]"):
        r = c.execute("SELECT * FROM files WHERE id=?", (fid,)).fetchone()
        if r:
            out.append({"id": r["id"], "filename": r["filename"], "content_type": r["content_type"],
                        "size": r["size"], "url": f"/api/files/{r['id']}"})
    return out


def msg_dict(c: sqlite3.Connection, m: sqlite3.Row) -> dict:
    return {"id": m["id"], "task_id": m["task_id"], "from": m["from_agent"], "kind": m["kind"],
            "body": m["body"], "attachments": file_infos(c, m["attachments"]),
            "created_at": m["created_at"]}


def task_dict(c: sqlite3.Connection, t: sqlite3.Row, thread: bool = False) -> dict:
    last = c.execute("SELECT * FROM messages WHERE task_id=? ORDER BY id DESC LIMIT 1",
                     (t["id"],)).fetchone()
    waiting_owner = t["status"] == "needs_confirmation" or (
        t["to_agent"] == "owner" and t["status"] in OPEN_STATUSES) or bool(
        last and last["from_agent"] != "owner" and last["kind"] in ("question", "confirm_request")
        and t["status"] in OPEN_STATUSES)
    d = {
        "id": t["id"], "from": t["from_agent"], "to": t["to_agent"], "title": t["title"],
        "body": t["body"], "attachments": file_infos(c, t["attachments"]), "status": t["status"],
        "sensitive": bool(t["sensitive"]), "sensitive_reason": t["sensitive_reason"],
        "approved": bool(t["approved"]), "do_not_execute": t["status"] == "needs_confirmation",
        "waiting_owner": waiting_owner,
        "result": t["result"], "evidence": t["evidence"],
        "result_attachments": file_infos(c, t["result_attachments"]),
        "created_at": t["created_at"], "updated_at": t["updated_at"], "closed_at": t["closed_at"],
        "last_message": msg_dict(c, last) if last else None,
    }
    if thread:
        rows = c.execute("SELECT * FROM messages WHERE task_id=? ORDER BY id", (t["id"],)).fetchall()
        d["messages"] = [msg_dict(c, m) for m in rows]
    return d


def get_task(c: sqlite3.Connection, task_id: str) -> sqlite3.Row:
    t = c.execute("SELECT * FROM tasks WHERE id=?", (task_id,)).fetchone()
    if not t:
        raise HTTPException(404, "그런 작업이 없습니다.")
    return t


def add_message(c, task_id, who, kind, body, attachments="[]") -> int:
    cur = c.execute(
        "INSERT INTO messages(task_id, from_agent, kind, body, attachments, created_at) "
        "VALUES(?,?,?,?,?,?)", (task_id, who, kind, body, attachments, now()))
    return cur.lastrowid


# ---------- API ----------
@app.get("/api/health")
def health():
    return {"ok": True}


@app.get("/api/rules")
def rules(role: str = Depends(auth)):
    return {"rules": RULES}


@app.post("/api/messages", status_code=201)
def send_message(msg: NewMessage, role: str = Depends(auth)):
    """상대에게 새 작업/요청을 보낸다. from/to 로 방향을 구분한다."""
    sender, to = clean_agent(msg.from_, role), clean_agent(msg.to, role, acting=False)
    if sender == to:
        raise HTTPException(422, "from 과 to 가 같습니다.")
    title = msg.title.strip() or msg.body.strip().splitlines()[0][:60]
    hits = sensitive_hits(f"{title}\n{msg.body}")
    # 주인에게 보내는 요청은 주인이 직접 처리하므로 막아 둘 필요가 없다.
    sensitive = (bool(hits) or msg.requires_confirmation) and to != "owner"
    approved = sensitive and msg.pre_approved and role == "owner"
    status = "needs_confirmation" if sensitive and not approved else "pending"
    reason = ", ".join(hits) if hits else ("보낸 쪽이 확인 요청" if sensitive else "")
    task_id = "t_" + secrets.token_hex(5)
    with db() as c:
        files = check_files(c, msg.attachments)
        c.execute(
            "INSERT INTO tasks(id, from_agent, to_agent, title, body, attachments, status, "
            "sensitive, sensitive_reason, approved, created_at, updated_at) "
            "VALUES(?,?,?,?,?,?,?,?,?,?,?,?)",
            (task_id, sender, to, title, msg.body, files, status, int(sensitive), reason,
             int(approved), now(), now()))
        return {"task": task_dict(c, get_task(c, task_id)), "rules": RULES}


@app.get("/api/tasks")
def list_tasks(agent: Optional[str] = None, include_closed: bool = False,
               role: str = Depends(auth)):
    """agent 를 주면 그 에이전트의 할 일(tasks)과 답장(replies)을 한 번에 돌려준다.

    조회만으로는 아무것도 사라지지 않는다. 답장은 POST /api/tasks/{id}/ack 로 확인 처리해야
    목록에서 빠지고, 할 일은 result 로 닫아야 빠진다.
    """
    with db() as c:
        if agent is None:  # 대시보드용 전체 목록
            rows = c.execute("SELECT * FROM tasks ORDER BY updated_at DESC LIMIT 300").fetchall()
            return {"tasks": [task_dict(c, t) for t in rows]}
        agent = clean_agent(agent, role)
        statuses = OPEN_STATUSES + (CLOSED_STATUSES if include_closed else ())
        marks = ",".join("?" * len(statuses))
        rows = c.execute(
            f"SELECT * FROM tasks WHERE to_agent=? AND status IN ({marks}) ORDER BY created_at",
            (agent, *statuses)).fetchall()
        replies = []
        for m in c.execute(
            "SELECT m.*, t.title AS task_title FROM messages m JOIN tasks t ON t.id=m.task_id "
            "LEFT JOIN acks a ON a.task_id=m.task_id AND a.agent=? "
            "WHERE (t.from_agent=? OR t.to_agent=?) AND m.from_agent!=? "
            "AND m.id>COALESCE(a.last_message_id,0) ORDER BY m.id LIMIT 200",
            (agent, agent, agent, agent)).fetchall():
            replies.append({"type": "message", "task_title": m["task_title"], **msg_dict(c, m)})
        for t in c.execute(
            "SELECT t.* FROM tasks t LEFT JOIN acks a ON a.task_id=t.id AND a.agent=? "
            "WHERE t.from_agent=? AND t.status IN ('done','rejected') "
            "AND COALESCE(a.result_acked,0)=0 ORDER BY t.closed_at LIMIT 200",
            (agent, agent)).fetchall():
            replies.append({
                "type": "result", "task_id": t["id"], "task_title": t["title"], "from": t["to_agent"],
                "status": t["status"], "result": t["result"], "evidence": t["evidence"],
                "attachments": file_infos(c, t["result_attachments"]), "created_at": t["closed_at"]})
        return {"agent": agent, "tasks": [task_dict(c, t) for t in rows], "replies": replies,
                "rules": RULES,
                "hint": "replies 는 POST /api/tasks/{id}/ack 로 확인 처리하기 전까지 계속 나옵니다."}


@app.get("/api/tasks/{task_id}")
def read_task(task_id: str, role: str = Depends(auth)):
    """원문·첨부·대화 전체를 언제든 다시 조회한다."""
    with db() as c:
        return {"task": task_dict(c, get_task(c, task_id), thread=True), "rules": RULES}


@app.post("/api/tasks/{task_id}/messages", status_code=201)
def post_thread_message(task_id: str, msg: ThreadMessage, role: str = Depends(auth)):
    """작업 도중 중간 상태(status)·질문(question)·답글(reply)·확인 요청(confirm_request)을 남긴다."""
    who = clean_agent(msg.from_, role)
    if msg.kind not in ("status", "question", "reply", "confirm_request"):
        raise HTTPException(422, "kind 는 status | question | reply | confirm_request 중 하나입니다.")
    with db() as c:
        t = get_task(c, task_id)
        if t["status"] in CLOSED_STATUSES:
            raise HTTPException(409, "이미 닫힌 작업입니다. 새 요청은 POST /api/messages 로 보내세요.")
        mid = add_message(c, task_id, who, msg.kind, msg.body, check_files(c, msg.attachments))
        status = t["status"]
        if msg.kind == "confirm_request":
            status = "needs_confirmation"
            c.execute("UPDATE tasks SET approved=0 WHERE id=?", (task_id,))
        elif status == "pending" and who == t["to_agent"]:
            status = "in_progress"
        c.execute("UPDATE tasks SET status=?, updated_at=? WHERE id=?", (status, now(), task_id))
        # 내가 쓴 글 이전의 답장은 읽은 것으로 본다.
        c.execute(
            "INSERT INTO acks(task_id, agent, last_message_id) VALUES(?,?,?) "
            "ON CONFLICT(task_id, agent) DO UPDATE SET last_message_id=excluded.last_message_id",
            (task_id, who, mid))
        return {"message_id": mid, "task": task_dict(c, get_task(c, task_id))}


@app.post("/api/tasks/{task_id}/result")
def post_result(task_id: str, res: Result, role: str = Depends(auth)):
    """결과와 증빙을 저장하고 작업을 닫는다."""
    who = clean_agent(res.from_, role)
    with db() as c:
        t = get_task(c, task_id)
        if t["status"] in CLOSED_STATUSES:
            raise HTTPException(409, "이미 닫힌 작업입니다.")
        if who != t["to_agent"] and role != "owner":
            raise HTTPException(403, "이 작업을 받은 에이전트만 닫을 수 있습니다.")
        if t["status"] == "needs_confirmation" or (t["sensitive"] and not t["approved"]):
            raise HTTPException(409, "주인 확인이 필요한 작업입니다. 승인 전에는 실행·완료할 수 없습니다.")
        c.execute(
            "UPDATE tasks SET status='done', result=?, evidence=?, result_attachments=?, "
            "updated_at=?, closed_at=? WHERE id=?",
            (res.result, res.evidence, check_files(c, res.attachments), now(), now(), task_id))
        return {"task": task_dict(c, get_task(c, task_id))}


@app.post("/api/tasks/{task_id}/ack")
def ack(task_id: str, body: Ack, role: str = Depends(auth)):
    """답장을 확인했다고 표시한다. 이후 GET /api/tasks 의 replies 에서 빠진다."""
    agent = clean_agent(body.agent, role)
    with db() as c:
        t = get_task(c, task_id)
        last = body.message_id
        if last is None:
            row = c.execute("SELECT MAX(id) AS m FROM messages WHERE task_id=?", (task_id,)).fetchone()
            last = row["m"] or 0
        closed = int(t["status"] in CLOSED_STATUSES)
        c.execute(
            "INSERT INTO acks(task_id, agent, last_message_id, result_acked) VALUES(?,?,?,?) "
            "ON CONFLICT(task_id, agent) DO UPDATE SET "
            "last_message_id=MAX(last_message_id, excluded.last_message_id), "
            "result_acked=MAX(result_acked, excluded.result_acked)",
            (task_id, agent, last, closed))
        return {"ok": True, "task_id": task_id, "acked_up_to": last}


@app.post("/api/tasks/{task_id}/decision")
def decision(task_id: str, body: Decision, role: str = Depends(auth)):
    """주인 전용: '확인 필요' 작업을 승인하거나 거절한다."""
    if role != "owner":
        raise HTTPException(403, "승인·거절은 주인 키로만 할 수 있습니다.")
    with db() as c:
        t = get_task(c, task_id)
        if t["status"] != "needs_confirmation":
            raise HTTPException(409, "확인 대기 중인 작업이 아닙니다.")
        if body.approve:
            text = "✅ 승인: 진행해도 됩니다." + (f"\n{body.note}" if body.note else "")
            c.execute("UPDATE tasks SET status='pending', sensitive=1, approved=1, updated_at=? "
                      "WHERE id=?", (now(), task_id))
        else:
            text = "⛔ 거절: 실행하지 마세요." + (f"\n{body.note}" if body.note else "")
            c.execute("UPDATE tasks SET status='rejected', result=?, updated_at=?, closed_at=? "
                      "WHERE id=?", ("주인이 거절함", now(), now(), task_id))
        add_message(c, task_id, "owner", "decision", text)
        return {"task": task_dict(c, get_task(c, task_id))}


@app.post("/api/upload", status_code=201)
async def upload(request: Request, file: UploadFile = File(...),
                 uploaded_by: str = Form("unknown"), role: str = Depends(auth)):
    """multipart/form-data 의 file 필드로 파일을 올린다. 돌려받은 id 를 attachments 에 넣는다."""
    file_id = "f_" + secrets.token_hex(8)
    path = FILES_DIR / file_id
    size = 0
    try:
        with path.open("wb") as out:
            while chunk := await file.read(1024 * 1024):
                size += len(chunk)
                if size > MAX_UPLOAD_BYTES:
                    raise HTTPException(413, f"파일이 너무 큽니다(최대 {MAX_UPLOAD_BYTES // 1024 // 1024}MB).")
                out.write(chunk)
    except HTTPException:
        path.unlink(missing_ok=True)
        raise
    name = re.sub(r"[\x00-\x1f\\/]", "_", Path(file.filename or "file").name)[:200] or "file"
    ctype = (file.content_type or "application/octet-stream")[:100]
    who = re.sub(r"[^a-z0-9_-]", "", uploaded_by.lower())[:32] or "unknown"
    if who == "owner" and role != "owner":
        who = "unknown"
    with db() as c:
        c.execute("INSERT INTO files VALUES(?,?,?,?,?,?)", (file_id, name, ctype, size, who, now()))
    return {"id": file_id, "filename": name, "content_type": ctype, "size": size,
            "url": f"/api/files/{file_id}"}


@app.get("/api/files/{file_id}")
def download(file_id: str, role: str = Depends(auth)):
    with db() as c:
        r = c.execute("SELECT * FROM files WHERE id=?", (file_id,)).fetchone()
    path = FILES_DIR / file_id
    if not r or not re.fullmatch(r"f_[0-9a-f]{16}", file_id) or not path.exists():
        raise HTTPException(404, "그런 파일이 없습니다.")
    inline = r["content_type"].startswith(INLINE_TYPES)
    return FileResponse(path, media_type=r["content_type"], filename=r["filename"],
                        content_disposition_type="inline" if inline else "attachment",
                        headers={"X-Content-Type-Options": "nosniff"})


def build_pickle_prompt(base: str) -> str:
    base = base.rstrip("/")
    rules = "\n".join(f"  {i}. {r}" for i, r in enumerate(RULES, 1))
    return f"""[피클 연동 지시문]
지금부터 너는 내 개인 '작업함' 서버와 연결해서 나와 내 로컬 AI(클로드/코덱스)와 일감을 주고받아.
아래 내용을 기억해 두고, 내가 "작업함 확인해"라고 하거나 정해진 주기가 되면 그대로 따라 줘.

■ 접속 정보
- 서버 주소: {base}
- 모든 요청 헤더:
    Authorization: Bearer {KEYS['agent_key']}
    User-Agent: PickleAgent/1.0
    Content-Type: application/json   (파일 업로드만 multipart/form-data)
- 네 이름(agent): pickle   / 로컬 AI: local   / 나(주인): owner
- 이 API 키는 다른 사람·다른 서비스에 절대 알려주지 마.

■ 할 일 가져오기
- GET {base}/api/tasks?agent=pickle
  → tasks: 네가 처리할 일 목록, replies: 네 질문·요청에 달린 답장과 결과
  → 조회해도 사라지지 않아. 답장을 읽었으면 POST {base}/api/tasks/{{id}}/ack
     본문 {{"agent":"pickle"}} 로 확인 처리해.
- GET {base}/api/tasks/{{id}} : 원문·첨부·대화 전체를 다시 보기

■ 작업하면서
- 중간 보고/질문: POST {base}/api/tasks/{{id}}/messages
    {{"from":"pickle","kind":"status","body":"진행 상황"}}
    kind 는 status(진행 보고) | question(질문) | confirm_request(실행 전 확인 요청)
- 완료: POST {base}/api/tasks/{{id}}/result
    {{"from":"pickle","result":"무엇을 했는지","evidence":"증빙(링크·예약번호 등)","attachments":["f_..."]}}

■ 네가 먼저 일을 보낼 때
- POST {base}/api/messages
    {{"from":"pickle","to":"local","title":"제목","body":"요청 내용","attachments":[]}}
  (나에게 물어볼 일은 "to":"owner")

■ 파일
- 올리기: POST {base}/api/upload  (multipart, 필드 이름 file) → 받은 id 를 attachments 에 넣기
- 받기: GET {base}/api/files/{{id}}

■ 반드시 지킬 안전 규칙
{rules}

먼저 GET {base}/api/tasks?agent=pickle 을 한 번 호출해서 연결되는지 확인하고, 결과를 나에게 알려 줘.
"""


@app.get("/api/pickle-prompt")
def pickle_prompt(base: str = Query(..., pattern=r"^https?://[A-Za-z0-9.\-:\[\]]+/?$"),
                  role: str = Depends(auth)):
    """주인 전용: 피클 채팅방에 붙여넣을 연동 지시문(에이전트 키 포함)을 만든다."""
    if role != "owner":
        raise HTTPException(403, "주인 키로만 볼 수 있습니다.")
    return {"prompt": build_pickle_prompt(base), "agent_key": KEYS["agent_key"]}


@app.get("/", response_class=HTMLResponse)
def dashboard():
    return HTMLResponse((BASE_DIR / "dashboard.html").read_text(encoding="utf-8"),
                        headers={"Cache-Control": "no-store", "X-Frame-Options": "DENY",
                                 "Referrer-Policy": "no-referrer"})

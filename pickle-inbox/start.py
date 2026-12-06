#!/usr/bin/env python3
"""피클 작업함 실행기: 서버 실행 → Cloudflare 터널 연결 → [피클 연동 지시문] 출력.

  python start.py                 퀵 터널(주소가 실행할 때마다 바뀜)
  python start.py --url https://inbox.내도메인.com   고정 도메인(이름 있는 터널을 따로 실행 중일 때)
  python start.py --no-tunnel     로컬에서만 쓰기
"""
import argparse
import json
import os
import platform
import re
import shutil
import stat
import subprocess
import sys
import tarfile
import threading
import time
import urllib.request
from pathlib import Path

HERE = Path(__file__).resolve().parent
BIN = HERE / "bin"
UA = "pickle-inbox-start/1.0"


def ensure_deps() -> None:
    try:
        import fastapi, multipart, uvicorn  # noqa: F401
    except ImportError:
        print("필요한 패키지를 설치합니다…")
        subprocess.check_call([sys.executable, "-m", "pip", "install", "-q", "-r",
                               str(HERE / "requirements.txt")])


def find_cloudflared() -> str:
    exe = "cloudflared.exe" if os.name == "nt" else "cloudflared"
    found = shutil.which("cloudflared") or (str(BIN / exe) if (BIN / exe).exists() else None)
    if found:
        return found
    system = platform.system().lower()
    machine = platform.machine().lower()
    arch = "arm64" if machine in ("arm64", "aarch64") else "amd64"
    base = "https://github.com/cloudflare/cloudflared/releases/latest/download/"
    name = {"linux": f"cloudflared-linux-{arch}", "windows": "cloudflared-windows-amd64.exe",
            "darwin": f"cloudflared-darwin-{arch}.tgz"}.get(system)
    if not name:
        sys.exit("cloudflared 를 직접 설치해 주세요: https://developers.cloudflare.com/cloudflare-one/connections/connect-networks/downloads/")
    print(f"cloudflared 를 내려받습니다… ({name})")
    BIN.mkdir(exist_ok=True)
    target = BIN / exe
    tmp = BIN / name
    req = urllib.request.Request(base + name, headers={"User-Agent": UA})
    with urllib.request.urlopen(req, timeout=120) as res, tmp.open("wb") as out:
        shutil.copyfileobj(res, out)
    if name.endswith(".tgz"):
        with tarfile.open(tmp) as tar:
            member = tar.getmember("cloudflared")
            with tar.extractfile(member) as src, target.open("wb") as out:
                shutil.copyfileobj(src, out)
        tmp.unlink()
    else:
        tmp.replace(target)
    target.chmod(target.stat().st_mode | stat.S_IEXEC)
    return str(target)


def wait_health(url: str, tries: int, headers: dict | None = None) -> bool:
    for _ in range(tries):
        try:
            req = urllib.request.Request(url + "/api/health", headers=headers or {"User-Agent": UA})
            with urllib.request.urlopen(req, timeout=5) as res:
                if res.status == 200:
                    return True
        except Exception:
            time.sleep(1)
    return False


def start_quick_tunnel(port: int):
    proc = subprocess.Popen(
        [find_cloudflared(), "tunnel", "--no-autoupdate", "--url", f"http://127.0.0.1:{port}"],
        stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True)
    found: dict = {}

    def pump():
        for line in proc.stdout:
            m = re.search(r"https://(?!api\.)[a-z0-9-]+\.trycloudflare\.com", line)
            if m and "url" not in found:
                found["url"] = m.group(0)
            found.setdefault("log", []).append(line.rstrip())

    threading.Thread(target=pump, daemon=True).start()
    for _ in range(60):
        if "url" in found or proc.poll() is not None:
            break
        time.sleep(0.5)
    if "url" not in found:
        proc.terminate()
        print("\n".join(found.get("log", [])[-15:]))
        return None, None
    return proc, found["url"]


def main() -> None:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawTextHelpFormatter)
    ap.add_argument("--port", type=int, default=int(os.environ.get("PICKLE_PORT", "8787")))
    ap.add_argument("--url", default=os.environ.get("PICKLE_PUBLIC_URL"), help="고정 공개 주소")
    ap.add_argument("--no-tunnel", action="store_true")
    args = ap.parse_args()

    # Windows 콘솔(cp949)이 못 찍는 글자 때문에 죽지 않게 한다.
    for stream in (sys.stdout, sys.stderr):
        try:
            stream.reconfigure(errors="replace")
        except (AttributeError, ValueError):
            pass
    ensure_deps()
    os.chdir(HERE)
    server = subprocess.Popen([sys.executable, "-m", "uvicorn", "server:app", "--host", "127.0.0.1",
                               "--port", str(args.port), "--proxy-headers", "--no-server-header"])
    local = f"http://127.0.0.1:{args.port}"
    tunnel = None
    try:
        if not wait_health(local, 30):
            sys.exit("서버가 뜨지 않았습니다. 위 오류를 확인하세요.")
        keys = json.loads((Path(os.environ.get("PICKLE_DATA_DIR", HERE / "data")) / "keys.json").read_text())
        owner_key = os.environ.get("PICKLE_OWNER_KEY") or keys["owner_key"]

        public = (args.url or "").rstrip("/") or None
        if not public and not args.no_tunnel:
            tunnel, public = start_quick_tunnel(args.port)
            if not public:
                print("\n⚠️  Cloudflare 퀵 터널을 열지 못했습니다. 로컬 주소로만 실행합니다.")
        if public and not wait_health(public, 30):
            print(f"\n⚠️  {public} 로 아직 접속이 안 됩니다(DNS 전파 중일 수 있음). 잠시 뒤 다시 확인하세요.")

        base = public or local
        req = urllib.request.Request(
            f"{local}/api/pickle-prompt?base={urllib.request.quote(base, safe='')}",
            headers={"Authorization": f"Bearer {owner_key}", "User-Agent": UA})
        prompt = json.loads(urllib.request.urlopen(req, timeout=10).read())["prompt"]
        out = HERE / "data" / "PICKLE_PROMPT.txt"
        out.write_text(prompt, encoding="utf-8")

        line = "=" * 64
        print(f"\n{line}\n대시보드:  {base}/\n주인 키(대시보드 로그인용, 나만 보기):  {owner_key}\n{line}")
        print("아래를 그대로 복사해서 피클 채팅방에 붙여넣으세요.")
        print(f"(같은 내용이 {out} 에도 저장됐습니다)\n{line}\n")
        print(prompt)
        print(f"{line}\n서버 실행 중… 끄려면 Ctrl+C")
        if tunnel:
            print("퀵 터널 주소는 다시 실행하면 바뀝니다. 바뀌면 지시문을 피클에게 다시 붙여넣으세요.")
        while server.poll() is None and (tunnel is None or tunnel.poll() is None):
            time.sleep(1)
        print("서버 또는 터널이 종료됐습니다.")
    except KeyboardInterrupt:
        pass
    finally:
        for p in (tunnel, server):
            if p and p.poll() is None:
                p.terminate()


if __name__ == "__main__":
    main()

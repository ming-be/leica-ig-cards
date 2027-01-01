"""GitHub Actions 에서 도는 발행기 — 예약 시각이 된 게시물을 인스타에 올린다.

PC 가 꺼져 있어도 이 파일이 GitHub 서버에서 15분마다 실행되어 발행한다.
이 저장소의 `queue/<id>.json` 에 예약이 들어 있고, 사진은 `queue/<id>/01.jpg…` 에 있다.
사진 주소는 지금 커밋 번호(SHA)를 붙여 만든다 — 캐시 때문에 옛 사진이 넘어가는 일을 막는다.
"""

from __future__ import annotations

import difflib
import json
import os
import random
import re
import shutil
import subprocess
import time
import uuid
import urllib.parse
import urllib.request
from datetime import datetime, timedelta, timezone
from pathlib import Path

API = "https://graph.instagram.com"
ROOT = Path(__file__).resolve().parent.parent
QUEUE = ROOT / "queue"
DONE = ROOT / "published"
TOKEN = os.environ["IG_ACCESS_TOKEN"]
USER_ID = os.environ["IG_USER_ID"]
REPO = os.environ.get("GITHUB_REPOSITORY", "")
SHA = os.environ.get("GITHUB_SHA", "main")


CLAIM_MIN, RETRY_MIN, MAX_TRIES = 60, 25, 3        # PC 쪽 igauto/host.py 와 같은 값


class Busy(RuntimeError):
    """다른 쪽이 게시 중이거나 이미 처리했다."""


def utc() -> datetime:
    return datetime.now(timezone.utc)


def age_min(text: str) -> float:
    return (utc() - datetime.fromisoformat(text)).total_seconds() / 60


def git(*args: str, check: bool = True) -> str:
    r = subprocess.run(["git", *args], cwd=ROOT, capture_output=True, text=True, encoding="utf-8", errors="replace")
    if check and r.returncode:
        raise RuntimeError(f"git {args[0]} 실패: {r.stderr.strip()[:200]}")
    return r.stdout.strip()


def fresh() -> str:
    """원격의 지금 상태를 받아 온다."""
    git("fetch", "-q", "--depth", "1", "--force", "origin", "+refs/heads/main:refs/remotes/origin/main")
    git("checkout", "-q", "-f", "-B", "work", "origin/main")
    git("clean", "-qfd")
    return git("rev-parse", "origin/main")


def change(message: str, edit) -> str:
    """새로 받아 고치고, 그 사이 아무도 안 바꿨을 때만 덮어쓴다. PC 가 먼저 바꿨으면 다시 한다."""
    for n in range(6):
        if n:
            time.sleep(n * random.uniform(0.5, 1.5))
        base = fresh()
        edit()
        git("checkout", "-q", "--orphan", f"tmp-{uuid.uuid4().hex[:8]}")
        git("add", "-A")
        if not git("diff", "--cached", "--name-only", "origin/main"):
            return base
        git("-c", "user.name=ig-auto", "-c", "user.email=actions@users.noreply.github.com", "commit", "-q", "-m", message)
        sha, branch = git("rev-parse", "HEAD"), git("branch", "--show-current")
        git("push", "-q", f"--force-with-lease=main:{base}", "origin", f"{branch}:main", check=False)
        for wait in (0, 1.5, 3.0, 5.0):
            time.sleep(wait)
            now = git("ls-remote", "origin", "refs/heads/main", check=False).split("\t")[0].strip()
            if now == sha:
                return sha
            if now and now != base:
                break
    raise RuntimeError("저장소에 올리지 못했습니다")


def read(post_id: str) -> dict | None:
    f = QUEUE / f"{post_id}.json"
    return json.loads(f.read_text(encoding="utf-8")) if f.is_file() else None


def write(e: dict) -> None:
    (QUEUE / f"{e['id']}.json").write_text(json.dumps(e, ensure_ascii=False, indent=1), encoding="utf-8")


def blocked(e: dict) -> str:
    c = e.get("claim")
    if e.get("held"):
        return "멈춘 예약"
    if c and age_min(c["at"]) < CLAIM_MIN:
        return f"{c['by']} 쪽에서 게시 중"
    if e.get("retry_at") and age_min(e["retry_at"]) < 0:
        return "다시 시도할 시각을 기다림"
    return ""


class Similar(RuntimeError):
    """예약한 뒤에 비슷하지만 같지는 않은 글이 올라가 있다 — 사람이 확인해야 한다."""


def same_text(a: str, b: str) -> str:
    """두 본문이 "같음" | "비슷함" | "" (다름). PC 쪽 igauto/instagram.py 와 같은 기준."""
    a, b = (re.sub(r"\s+", " ", t or "").strip() for t in (a, b))
    if a == b:
        return "같음"
    if a[:40] == b[:40] or difflib.SequenceMatcher(None, a, b, autojunk=False).ratio() >= 0.8:
        return "비슷함"
    return ""


def find_posted(e: dict) -> dict | None:
    """예약한 뒤에 같은 글이 이미 올라갔는가 (본문 전체). 비슷하기만 하면 Similar, 조회에 실패하면 예외 → 게시하지 않는다."""
    since = (datetime.fromisoformat(e["queued_at"]) if e.get("queued_at")
             else datetime.fromisoformat(e["publish_at"].replace("Z", "+00:00")) - timedelta(minutes=10))
    near = None
    for m in call("GET", f"{USER_ID}/media", fields="id,permalink,timestamp,caption", limit=25).get("data", []):
        if datetime.fromisoformat(m["timestamp"].replace("+0000", "+00:00")) < since:
            continue
        how = same_text(m.get("caption") or "", e["caption"])
        if how == "같음":
            return m
        if how:
            near = near or m
    if near and not e.get("similar_ok"):
        raise Similar(f"비슷한 글이 이미 올라가 있어 확인이 필요합니다: {near.get('permalink')}")
    return None


def guard(post_id: str, token: str) -> None:
    """게시 단추를 누르기 바로 전에 표시가 아직 내 것인지 본다."""
    fresh()
    e = read(post_id)
    if not e or (e.get("claim") or {}).get("token") != token:
        raise Busy("표시가 내 것이 아님")


def call(method: str, path: str, **params) -> dict:
    params["access_token"] = TOKEN
    data = urllib.parse.urlencode(params).encode()
    url = f"{API}/{path}"
    req = urllib.request.Request(url + ("?" + data.decode() if method == "GET" else ""),
                                 data=None if method == "GET" else data, method=method)
    with urllib.request.urlopen(req, timeout=60) as r:
        body = json.loads(r.read().decode())
    if "error" in body:
        raise RuntimeError(body["error"].get("message", str(body["error"])))
    return body


def wait_ready(cid: str, timeout_s: int = 300) -> None:
    end = time.time() + timeout_s
    while time.time() < end:
        st = call("GET", cid, fields="status_code").get("status_code")
        if st == "FINISHED":
            return
        if st in ("ERROR", "EXPIRED"):
            raise RuntimeError(f"컨테이너 상태 {st}")
        time.sleep(5)
    raise RuntimeError("컨테이너 처리 시간 초과")


def publish_reel(entry: dict, token: str) -> dict:
    """릴스 — 영상도 사진처럼 이 저장소의 raw 주소로 넘긴다 (2026-10-30, 처리 확인됨)."""
    url = f"https://raw.githubusercontent.com/{REPO}/{SHA}/{entry['images'][0]}"
    extra = {}
    if entry.get("cover"):      # 안건-023 버그 수정: 예약에 표지(cover.jpg)가 있으면 cover_url 로 넘긴다 (없으면 예전과 같음)
        extra["cover_url"] = f"https://raw.githubusercontent.com/{REPO}/{SHA}/{entry['cover']}"
    box = call("POST", f"{USER_ID}/media", media_type="REELS", video_url=url,
               caption=entry["caption"], share_to_feed="true", **extra)
    wait_ready(box["id"], timeout_s=900)
    guard(entry["id"], token)
    media = call("POST", f"{USER_ID}/media_publish", creation_id=box["id"])
    return call("GET", media["id"], fields="id,permalink,timestamp")


def publish(entry: dict, token: str) -> dict:
    if entry.get("media") == "reel":
        return publish_reel(entry, token)
    urls = [f"https://raw.githubusercontent.com/{REPO}/{SHA}/{p}" for p in entry["images"]]
    if len(urls) == 1:
        cid = call("POST", f"{USER_ID}/media", image_url=urls[0], caption=entry["caption"])["id"]
        wait_ready(cid)
        parent = cid
    else:
        children = []
        for u in urls:
            c = call("POST", f"{USER_ID}/media", image_url=u, is_carousel_item="true")["id"]
            children.append(c)
        for c in children:
            wait_ready(c)
        parent = call("POST", f"{USER_ID}/media", media_type="CAROUSEL",
                      children=",".join(children), caption=entry["caption"])["id"]
        wait_ready(parent)
    guard(entry["id"], token)
    media = call("POST", f"{USER_ID}/media_publish", creation_id=parent)
    info = call("GET", media["id"], fields="id,permalink,timestamp")
    return info


def main() -> None:
    global SHA

    fresh()
    due = []
    for f in sorted(QUEUE.glob("*.json")) if QUEUE.is_dir() else []:
        entry = json.loads(f.read_text(encoding="utf-8"))
        at = datetime.fromisoformat(entry["publish_at"].replace("Z", "+00:00"))
        why = "아직 아님" if at > utc() else blocked(entry)
        print(f"{entry['id']}: 예약 {at.isoformat()} — {why or '게시할 차례'}")
        if not why:
            due.append((at, entry["id"]))
    if not due:
        return
    post_id, token, box = min(due)[1], uuid.uuid4().hex, {}      # 한 번에 한 건만 (하루 1건 원칙)

    def take() -> None:
        e = read(post_id)
        why = "대기열에 없음" if e is None else (blocked(e) if (e.get("claim") or {}).get("token") != token else "")
        if why:
            raise Busy(why)
        e["claim"] = {"by": "GitHub", "token": token, "at": utc().isoformat(timespec="seconds")}
        write(e)
        box["e"] = e

    try:
        SHA = change(f"게시 중 표시 {post_id}", take)
    except Busy as exc:
        print(f"{post_id}: 건너뜀 — {exc}")
        return
    entry = box["e"]
    try:
        info = find_posted(entry)
        print(f"{post_id}: " + ("이미 계정에 있어 기록만 맞춤" if info else f"발행 시작 — 파일 {len(entry['images'])}개"))
        info = info or publish(entry, token)
    except Busy as exc:
        print(f"{post_id}: 게시하지 않음 — {exc}")
        return
    except Exception as exc:  # noqa: BLE001
        print(f"실패: {exc}")
        hold = isinstance(exc, Similar)
        error = str(exc)

        def note() -> None:
            e = read(post_id)
            if not e or (e.get("claim") or {}).get("token") != token:
                return
            e.pop("claim")
            e["tries"] = e.get("tries", 0) + 1
            e["last_error"] = error[:300]
            e["retry_at"] = (utc() + timedelta(minutes=RETRY_MIN)).isoformat(timespec="seconds")
            if hold:
                e["held"] = error[:300]
            elif e["tries"] >= MAX_TRIES:
                e["held"] = f"{e['tries']}번 실패: {error[:200]}"
            write(e)

        change(f"게시 실패 기록 {post_id}", note)
        return

    def finish() -> None:
        DONE.mkdir(exist_ok=True)
        rec = {k: v for k, v in entry.items() if k != "claim"}
        (DONE / f"{post_id}.json").write_text(json.dumps(
            {**rec, "status": "published", "result": info, "finished": utc().isoformat(timespec="seconds")},
            ensure_ascii=False, indent=1), encoding="utf-8")
        (QUEUE / f"{post_id}.json").unlink(missing_ok=True)
        shutil.rmtree(QUEUE / post_id, ignore_errors=True)

    change(f"게시 완료 정리 {post_id}", finish)
    print(f"published: {info.get('permalink', '')}")


if __name__ == "__main__":
    main()

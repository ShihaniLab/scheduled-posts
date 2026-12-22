"""GitHub side of scheduled posting: publishes the post that is due from the private queue. Standard library only.

    python -m engine.cloud_publish <queue checkout>            # post what is due (one post per run)
    python -m engine.cloud_publish <queue checkout> --check    # read-only: is the Instagram key valid?

Never posts twice: the job is marked and pushed BEFORE Instagram is called, and Instagram's own recent posts are checked
before any retry. When it is not certain whether a post went out, it stops and asks for a human instead of guessing.
"""
from __future__ import annotations

import json
import os
import subprocess
import sys
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Callable, List, Optional

from .integrations.instagram.client import InstagramClient

MAX_ATTEMPTS = 3
TOO_LATE = timedelta(hours=12)      # GitHub was down for hours: do not dump an old post at a random time
UNSURE = timedelta(hours=1)


def _norm(t: str) -> str:
    return " ".join((t or "").split())[:300]


def live_match(client, job: dict) -> Optional[dict]:
    """The post on Instagram that already carries this caption, if any."""
    want = _norm(job["caption"])
    return next((m for m in client.recent() if want and _norm(m.get("caption")) == want), None)


def step(d: Path, client, save: Callable[[str], None], now: datetime = None) -> dict:
    now = now or datetime.now(timezone.utc)
    files = {f: json.loads(f.read_text()) for f in (Path(d) / "jobs").glob("*.json")}

    def write(f: Path, j: dict, note: str, **kw) -> dict:
        j.update(kw)
        j["log"] = (j.get("log") or []) + [f"{datetime.now(timezone.utc).isoformat(timespec='seconds')} {note}"[:400]]
        f.write_text(json.dumps(j, indent=1, ensure_ascii=False))
        save(f"{j['package_id']}: {j['status']}")
        return j

    def published(f: Path, j: dict, m: dict, note: str) -> dict:
        return write(f, j, note, status="published", media_id=m["id"], permalink=m.get("permalink"), published_at=now.isoformat())

    # 1 an earlier run ended without knowing the result
    for f, j in files.items():
        if j["status"] == "publishing":
            m = live_match(client, j)
            if m:
                return published(f, j, m, "found live on Instagram")
            if now - datetime.fromisoformat(j["started_at"]) > UNSURE:
                return write(f, j, "result unknown: check Instagram by hand", status="needs_review")
            return j        # give Instagram time; nothing else is posted meanwhile
    # 2 the oldest post that is due
    due = sorted(((f, j) for f, j in files.items() if j["status"] in ("scheduled", "failed")
                  and datetime.fromisoformat(j["due_at"]) <= now), key=lambda x: x[1]["due_at"])
    if not due:
        return {"status": "nothing due"}
    f, j = due[0]
    if now - datetime.fromisoformat(j["due_at"]) > TOO_LATE:
        return write(f, j, "more than 12 hours late: not posted", status="missed")
    m = live_match(client, j)
    if m:
        return published(f, j, m, "was already live")
    write(f, j, "posting", status="publishing", started_at=now.isoformat(), attempts=j.get("attempts", 0) + 1)
    client.submitted = False
    try:
        u = j["urls"]
        res = client.publish_carousel(u["media"], j["caption"]) if j["format"] == "carousel" \
            else client.publish_reel(u["video"], j["caption"], u.get("cover"))
    except Exception as e:  # noqa: BLE001
        if client.submitted:      # the publish call was sent: it may be live, so leave it for step 1 of the next run
            return write(f, j, f"unsure after publish call: {e}")
        return write(f, j, f"attempt {j['attempts']} failed: {e}",
                     status="failed" if j["attempts"] < MAX_ATTEMPTS else "needs_review")
    return published(f, j, res, "posted")


def git_save(d: Path) -> Callable[[str], None]:
    def save(msg: str) -> None:
        g = lambda *a: subprocess.run(["git", "-C", str(d), *a], check=True, timeout=120)  # noqa: E731
        g("add", "-A")
        g("commit", "-qm", msg)
        for i in range(3):   # the Mac may have pushed a new job in the meantime
            try:
                g("push", "-q")
                return
            except subprocess.CalledProcessError:
                if i == 2:
                    raise
                g("pull", "-q", "--rebase")
    return save


def switched_on(d: Path) -> bool:
    """The founder's switch, read at posting time. A missing or unreadable switch means off."""
    f = Path(d) / "switch"
    return f.exists() and f.read_text().strip() == "on"


def refresh(d: Path) -> None:
    subprocess.run(["git", "-C", str(d), "pull", "-q", "--rebase"], check=True, timeout=120)


def wait_until_due(d: Path, now: datetime = None, sleep: Callable = time.sleep, longest: float = 5 * 3600) -> float:
    """GitHub's timer counts whole minutes: wait the last seconds here (or longer, if the timer was not applied)."""
    now = now or datetime.now(timezone.utc)
    jobs = [json.loads(f.read_text()) for f in (Path(d) / "jobs").glob("*.json")]
    left = [(datetime.fromisoformat(j["due_at"]) - now).total_seconds() for j in jobs if j["status"] in ("scheduled", "failed")]
    if not left or min(left) <= 0 or min(left) > longest:
        return 0
    sleep(min(left) + 1)
    return min(left)


def main(argv: List[str]) -> int:
    if "--timed" in argv and "--check" not in argv and not switched_on(Path(argv[0])):
        print("posting is switched off: nothing posted")
        return 0
    client = InstagramClient(os.environ.get("IG_BUSINESS_ACCOUNT_ID", ""), os.environ.get("IG_ACCESS_TOKEN", ""))
    if "--check" in argv:
        print("Instagram key works for @" + str(client.me().get("username")))
        return 0
    d = Path(argv[0])
    if "--timed" in argv:      # the public posting repository: a run that GitHub held back until the posting time
        wait_until_due(d)
        refresh(d)
        if not switched_on(d):     # switched off during the wait
            print("posting is switched off: nothing posted")
            return 0
    res = step(d, client, git_save(d))
    for _ in range(MAX_ATTEMPTS - 1):
        if "--timed" not in argv or res["status"] != "failed":
            break
        time.sleep(300)        # nothing was sent to the profile yet: Instagram often accepts the same post a little later
        refresh(d)
        if not switched_on(d):
            break
        res = step(d, client, git_save(d))
    print(json.dumps({k: res.get(k) for k in ("package_id", "status", "permalink") if res.get(k)}))
    if res["status"] in ("needs_review", "missed", "failed"):
        print((res.get("log") or [""])[-1])
        return 1            # a red run: GitHub e-mails the founder
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))

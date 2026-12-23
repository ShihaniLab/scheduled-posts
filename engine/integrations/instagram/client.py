"""Instagram API with Instagram Login (graph.instagram.com). Free; needs a Meta app + professional account.

Required permissions: instagram_business_basic, instagram_business_content_publish, instagram_business_manage_insights.
Flow: media must be at public HTTPS URLs → create container(s) → wait until status FINISHED → media_publish.
Not exercised against the real API yet (no credentials). Every call goes through `transport`, so tests use a fake.
"""
from __future__ import annotations

import json
import os
import time
import urllib.parse
import urllib.request
from typing import Callable, Dict, List, Optional

API = "https://graph.instagram.com"
FB_API = "https://graph.facebook.com"
VERSION = os.environ.get("IG_API_VERSION", "v23.0")
REEL_METRICS = ["reach", "views", "saved", "shares", "comments", "likes", "total_interactions", "ig_reels_avg_watch_time",
                "reels_skip_rate"]   # share of views that left in the first 3 seconds: the number that judges a hook
POST_METRICS = ["reach", "views", "saved", "shares", "comments", "likes", "total_interactions", "profile_visits", "follows"]


class InstagramError(RuntimeError):
    pass


def http_transport(method: str, url: str, params: Dict[str, str]) -> dict:
    data = urllib.parse.urlencode(params).encode()
    if method == "GET":
        req = urllib.request.Request(f"{url}?{data.decode()}")
    else:
        req = urllib.request.Request(url, data=data, method=method)
    try:
        with urllib.request.urlopen(req, timeout=60) as r:  # noqa: S310
            return json.loads(r.read().decode())
    except urllib.error.HTTPError as e:
        body = e.read().decode(errors="replace")
        raise InstagramError(f"HTTP {e.code}: {body[:400]}") from e


class InstagramClient:
    def __init__(self, user_id: str, token: str, transport: Callable = http_transport, sleep: Callable = time.sleep):
        if not user_id or not token:
            raise InstagramError("IG_BUSINESS_ACCOUNT_ID and IG_ACCESS_TOKEN are required")
        self.uid, self.token, self.t, self.sleep = user_id, token, transport, sleep
        # Unified login (all new Meta apps since 2026) issues Facebook Graph tokens ("EAA..."); the older Instagram
        # Login issues "IG..." tokens. Same Instagram endpoints, different host.
        self.api = FB_API if token.startswith("EAA") else API

    def _call(self, method: str, path: str, **params) -> dict:
        res = self.t(method, f"{self.api}/{VERSION}/{path}", {**{k: str(v) for k, v in params.items()}, "access_token": self.token})
        if "error" in res:
            raise InstagramError(json.dumps(res["error"])[:400])
        return res

    # ---- readiness ----
    def me(self) -> dict:
        if self.api == FB_API:   # a system-user token's "me" is the system user, so read the Instagram account itself
            return self._call("GET", self.uid, fields="id,username,name,followers_count,media_count")
        return self._call("GET", "me", fields="user_id,username,account_type")

    def publishing_limit(self) -> dict:
        return self._call("GET", f"{self.uid}/content_publishing_limit", fields="quota_usage,config")

    def refresh_token(self) -> dict:
        """Long-lived tokens last 60 days; refresh when ≥24 h old and before expiry."""
        return self.t("GET", f"{API}/refresh_access_token", {"grant_type": "ig_refresh_token", "access_token": self.token})

    # ---- publishing ----
    def _wait(self, container: str, timeout_s: int = 600, every: int = 10) -> None:
        waited = 0
        while waited <= timeout_s:
            got = self._call("GET", container, fields="status_code,status")
            st = got.get("status_code")
            if st == "FINISHED":
                return
            if st in ("ERROR", "EXPIRED"):
                raise InstagramError(f"container {container} {st}: {got.get('status', '')}")
            self.sleep(every)
            waited += every
        raise InstagramError(f"container {container} not ready after {timeout_s}s")

    def _item(self, url: str, tries: int = 5) -> str:
        """Carousel child container. Instagram sometimes can't fetch a freshly published GitHub Pages file yet
        (error 2207052 'media could not be fetched'); wait and retry instead of failing the whole post (2026-11-20/21).
        It can also hold on to a failed fetch, so each retry uses a fresh address for the same file (2026-12-22)."""
        for i in range(tries):
            try:
                return self._call("POST", f"{self.uid}/media", image_url=url if i == 0 else f"{url}?r={i}", is_carousel_item="true")["id"]
            except Exception as e:  # noqa: BLE001
                if "2207052" not in str(e) or i == tries - 1:
                    raise
                self.sleep((20, 40, 60, 120)[min(i, 3)])

    def publish_carousel(self, image_urls: List[str], caption: str) -> dict:
        if not 2 <= len(image_urls) <= 10:
            raise InstagramError("Carousel needs 2-10 images")
        kids = [self._item(u) for u in image_urls]
        for k in kids:
            self._wait(k)
        parent = self._call("POST", f"{self.uid}/media", media_type="CAROUSEL", children=",".join(kids), caption=caption)["id"]
        self._wait(parent)
        return self._finish(parent)

    def publish_reel(self, video_url: str, caption: str, cover_url: Optional[str] = None) -> dict:
        """A video Instagram could not read is offered again under a fresh address for the same file: it holds on to a failed
        fetch (2026-12-23, a 43 MB Reel was refused three times). Nothing is on the profile before _finish, so this never posts twice."""
        for i in range(3):
            new = f"?r={int(time.time())}" if i else ""
            p = {"media_type": "REELS", "video_url": video_url + new, "caption": caption, "share_to_feed": "true"}
            if cover_url:
                p["cover_url"] = cover_url + new
            c = self._call("POST", f"{self.uid}/media", **p)["id"]
            try:
                self._wait(c, timeout_s=900)
                break
            except InstagramError as e:
                if " ERROR" not in str(e) or i == 2:
                    raise
                self.sleep((30, 90)[i])
        return self._finish(c)

    submitted = False   # True once the publish call itself was sent: from then on a failure may still mean "it is live"

    def recent(self, limit: int = 12) -> List[dict]:
        return self._call("GET", f"{self.uid}/media", fields="id,caption,permalink,timestamp", limit=limit).get("data", [])

    def _finish(self, container: str) -> dict:
        self.submitted = True
        mid = self._call("POST", f"{self.uid}/media_publish", creation_id=container)["id"]
        info = self._call("GET", mid, fields="id,permalink,timestamp")
        return {"id": mid, "permalink": info.get("permalink"), "timestamp": info.get("timestamp")}

    # ---- insights ----
    def insights(self, media_id: str, reel: bool) -> Dict[str, float]:
        want = REEL_METRICS if reel else POST_METRICS
        try:
            res = self._call("GET", f"{media_id}/insights", metric=",".join(want))
        except InstagramError:
            if "reels_skip_rate" not in want:
                raise
            res = self._call("GET", f"{media_id}/insights", metric=",".join(m for m in want if m != "reels_skip_rate"))   # not offered for every Reel
        return {d["name"]: (d.get("values") or [{}])[0].get("value", d.get("total_value", {}).get("value")) for d in res["data"]}


class GraphPublisher:
    """Adapter for pipeline.run_publish_jobs: manifest (+ public URLs from a MediaHost) → API publish."""

    def __init__(self, client: InstagramClient, host):
        self.client, self.host = client, host

    def publish(self, manifest: dict) -> dict:
        urls = self.host.public_urls(manifest)
        if manifest["format"] == "carousel":
            return self.client.publish_carousel(urls["media"], manifest["caption"])
        if not urls.get("video"):
            raise InstagramError("Reel has no rendered video")
        return self.client.publish_reel(urls["video"], manifest["caption"], urls.get("cover"))


def readiness(brand=None, live: bool = False) -> List[dict]:
    """Every dependency for real publishing, with its state. `live=True` also calls the API (read-only)."""
    from ...config import settings
    env = os.environ
    s = settings()
    repo = env.get("IG_MEDIA_REPO_DIR", "")
    checks = [
        {"item": "IG_BUSINESS_ACCOUNT_ID (Instagram professional account user id)", "ok": bool(env.get("IG_BUSINESS_ACCOUNT_ID"))},
        {"item": "IG_ACCESS_TOKEN (long-lived, Instagram Login, 3 permissions)", "ok": bool(env.get("IG_ACCESS_TOKEN"))},
        {"item": "META_APP_ID / META_APP_SECRET (Meta developer app, for token exchange)", "ok": bool(env.get("META_APP_ID") and env.get("META_APP_SECRET"))},
        {"item": "IG_MEDIA_REPO_DIR (local clone of a public GitHub Pages repo for media)", "ok": bool(repo) and os.path.isdir(os.path.join(repo, ".git"))},
        {"item": "IG_MEDIA_BASE_URL (https://<user>.github.io/<repo>)", "ok": env.get("IG_MEDIA_BASE_URL", "").startswith("https://")},
        {"item": "publishing_enabled in publishing-rules.yaml (founder decision)", "ok": bool(brand and brand["publishing-rules"].get("publishing_enabled"))},
        {"item": "SCE_PUBLISHING_KILL_SWITCH=false (founder decision)", "ok": not s.kill_switch},
    ]
    if live and env.get("IG_ACCESS_TOKEN") and env.get("IG_BUSINESS_ACCOUNT_ID"):
        try:
            c = InstagramClient(env["IG_BUSINESS_ACCOUNT_ID"], env["IG_ACCESS_TOKEN"])
            me = c.me()
            checks.append({"item": f"API: token valid for @{me.get('username')} ({me.get('account_type')})", "ok": True})
            checks.append({"item": f"API: publishing quota {c.publishing_limit().get('data')}", "ok": True})
        except Exception as e:  # noqa: BLE001
            checks.append({"item": f"API check failed: {e}", "ok": False})
    return checks

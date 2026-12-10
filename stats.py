#!/usr/bin/env python3
"""Writes stats.json to this repo's side branch ("state") about once an hour, for the dashboard page.

What goes in: Instagram followers and each reel's likes and comments (views too, when the key is allowed to read them),
YouTube subscribers and each Short's views, the reels still waiting, and a short history for the little chart.
It only READS from Instagram and YouTube. It posts nothing, and if anything here fails the posting job is not affected
(the workflow runs it as its own step with "continue-on-error").

Uses the same secrets as poster.py: IG_TOKEN, GITHUB_TOKEN and, when stored, YT_CLIENT_ID / YT_CLIENT_SECRET /
YT_REFRESH_TOKEN. Nothing secret is printed or written to the file.
"""
import base64
import datetime as dt
import json
import os
import sys
import urllib.error
import urllib.parse
import urllib.request

GRAPH = os.environ.get("GRAPH_BASE", "https://graph.facebook.com/v27.0")
GH_API = os.environ.get("GITHUB_API", "https://api.github.com")
YT_API = os.environ.get("YT_API", "https://www.googleapis.com/youtube/v3")
YT_TOKEN_URL = os.environ.get("YT_TOKEN_URL", "https://oauth2.googleapis.com/token")
TOKEN = os.environ.get("IG_TOKEN", "")
GH_TOKEN = os.environ.get("GITHUB_TOKEN", "")
REPO = os.environ.get("GITHUB_REPOSITORY", "")
YT = [os.environ.get(k, "") for k in ("YT_CLIENT_ID", "YT_CLIENT_SECRET", "YT_REFRESH_TOKEN")]
EVERY_MIN = int(os.environ.get("STATS_EVERY_MIN", "50"))
KEEP_HISTORY = 500
_HIDE = [TOKEN, GH_TOKEN, *YT]


def now():
    return dt.datetime.now(dt.timezone.utc)


def iso(t):
    return t.strftime("%Y-%m-%dT%H:%M:%SZ")


def parse(ts):
    return dt.datetime.fromisoformat(str(ts).replace("Z", "+00:00").replace("+0000", "+00:00"))


def scrub(text):
    text = str(text)
    for s in _HIDE:
        if s:
            text = text.replace(s, "***")
    return text


def http(method, url, headers=None, data=None, timeout=30):
    req = urllib.request.Request(url, method=method, data=data, headers={"User-Agent": "reels-stats", **(headers or {})})
    try:
        with urllib.request.urlopen(req, timeout=timeout) as r:
            return json.loads(r.read().decode() or "{}")
    except urllib.error.HTTPError as e:
        body = e.read().decode(errors="replace")[:300]
        raise RuntimeError(scrub(f"HTTP {e.code}: {body}")) from None
    except Exception as e:
        raise RuntimeError(scrub(f"{type(e).__name__}")) from None


def graph(path, **params):
    return http("GET", f"{GRAPH}/{path}?" + urllib.parse.urlencode({**params, "access_token": TOKEN}))


def gh(method, path, body=None):
    return http(method, f"{GH_API}/repos/{REPO}/{path}",
                {"Authorization": f"Bearer {GH_TOKEN}", "Accept": "application/vnd.github+json", "X-GitHub-Api-Version": "2022-11-28"},
                json.dumps(body).encode() if body is not None else None)


def first_line(caption):
    return (str(caption or "").strip().splitlines() or [""])[0][:90]


def instagram(ig):
    u = graph(ig, fields="username,name,followers_count,media_count")
    media = graph(f"{ig}/media", fields="id,caption,permalink,timestamp,like_count,comments_count", limit="50").get("data", [])
    posts, can_views = [], True
    for m in media:
        views = None
        if can_views:
            try:
                got = graph(f"{m['id']}/insights", metric="views").get("data", [])
                views = int(got[0]["values"][0]["value"]) if got else None
            except Exception:
                can_views = False  # the key has no insights permission (or Instagram said no): stop asking for this run
        posts.append({"id": m["id"], "title": first_line(m.get("caption")), "link": m.get("permalink"),
                      "at": iso(parse(m["timestamp"])) if m.get("timestamp") else None,
                      "likes": int(m.get("like_count") or 0), "comments": int(m.get("comments_count") or 0), "views": views})
    if not can_views:
        for p in posts:
            p["views"] = None
    return {"username": u.get("username"), "name": u.get("name"), "followers": int(u.get("followers_count") or 0),
            "posts_count": int(u.get("media_count") or 0), "views_available": bool(can_views and posts), "posts": posts}


def youtube():
    form = {"client_id": YT[0], "client_secret": YT[1], "refresh_token": YT[2], "grant_type": "refresh_token"}
    access = http("POST", YT_TOKEN_URL, {"Content-Type": "application/x-www-form-urlencoded"}, urllib.parse.urlencode(form).encode())["access_token"]
    _HIDE.append(access)
    auth = {"Authorization": f"Bearer {access}"}
    ch = (http("GET", f"{YT_API}/channels?part=snippet,statistics,contentDetails&mine=true", auth).get("items") or [None])[0]
    if not ch:
        return None
    st = ch.get("statistics") or {}
    uploads = ((ch.get("contentDetails") or {}).get("relatedPlaylists") or {}).get("uploads")
    ids = []
    if uploads:
        items = http("GET", f"{YT_API}/playlistItems?part=contentDetails&maxResults=50&playlistId={uploads}", auth).get("items") or []
        ids = [i["contentDetails"]["videoId"] for i in items if (i.get("contentDetails") or {}).get("videoId")]
    videos = []
    if ids:
        for v in http("GET", f"{YT_API}/videos?part=snippet,statistics,status&id={','.join(ids)}", auth).get("items") or []:
            if (v.get("status") or {}).get("privacyStatus") != "public":
                continue  # hidden or private videos are not part of the public numbers
            s = v.get("statistics") or {}
            videos.append({"id": v["id"], "title": (v.get("snippet") or {}).get("title", "")[:110], "link": f"https://www.youtube.com/shorts/{v['id']}",
                           "at": (v.get("snippet") or {}).get("publishedAt"), "views": int(s.get("viewCount") or 0),
                           "likes": int(s.get("likeCount") or 0), "comments": int(s.get("commentCount") or 0)})
    videos.sort(key=lambda v: str(v.get("at") or ""), reverse=True)
    return {"title": (ch.get("snippet") or {}).get("title"), "handle": (ch.get("snippet") or {}).get("customUrl"),
            "subscribers": int(st.get("subscriberCount") or 0), "total_views": int(st.get("viewCount") or 0),
            "videos_count": len(videos), "videos": videos}


def main():
    if not (GH_TOKEN and REPO):
        print("stats: not running on GitHub; nothing to do")
        return 0
    old, sha = {}, None
    try:
        got = gh("GET", "contents/stats.json?ref=state")
        old, sha = json.loads(base64.b64decode(got["content"]).decode() or "{}"), got.get("sha")
    except Exception as e:
        if "HTTP 404" not in str(e):
            print("stats: could not read the old file:", e)
    t = now()
    if old.get("updated") and not os.environ.get("STATS_FORCE"):
        try:
            if (t - parse(old["updated"])) < dt.timedelta(minutes=EVERY_MIN):
                print("stats: fresh enough, skipped")
                return 0
        except Exception:
            pass
    q = json.load(open(os.environ.get("QUEUE_FILE", "queue.json"), encoding="utf-8"))
    out = {"updated": iso(t), "channel": REPO.split("/")[-1].replace("-queue", ""), "instagram": None, "youtube": None,
           "queue": [], "paused": None, "errors": [], "history": []}
    try:
        mem = json.loads(base64.b64decode(gh("GET", "contents/state.json?ref=state")["content"]).decode() or "{}")
    except Exception:
        mem = {}
    out["paused"] = str(mem["paused"])[:200] if mem.get("paused") else None
    done = set((mem.get("done") or {}).keys())
    out["queue"] = [{"id": i["id"], "title": first_line(i.get("caption")), "due": i.get("due"), "youtube": bool(i.get("yt"))}
                    for i in (q.get("items") or []) if i.get("id") not in done]
    ig = str(q.get("ig_user_id") or "")
    if TOKEN and ig:
        try:
            out["instagram"] = instagram(ig)
        except Exception as e:
            out["errors"].append("Instagram numbers could not be read this hour.")
            out["instagram"] = old.get("instagram")
            print("stats: instagram:", scrub(e)[:200])
    if all(YT):
        try:
            out["youtube"] = youtube()
        except Exception as e:
            out["errors"].append("YouTube numbers could not be read this hour.")
            out["youtube"] = old.get("youtube")
            print("stats: youtube:", scrub(e)[:200])
    point = {"t": iso(t), "followers": (out["instagram"] or {}).get("followers"), "subscribers": (out["youtube"] or {}).get("subscribers"),
             "yt_views": (out["youtube"] or {}).get("total_views"),
             "ig_likes": sum(p.get("likes") or 0 for p in (out["instagram"] or {}).get("posts") or []) if out["instagram"] else None}
    out["history"] = ([h for h in old.get("history") or [] if isinstance(h, dict)] + [point])[-KEEP_HISTORY:]
    body = {"message": "stats", "branch": "state", "content": base64.b64encode(json.dumps(out, indent=1, ensure_ascii=False).encode()).decode()}
    if sha:
        body["sha"] = sha
    gh("PUT", "contents/stats.json", body)
    print("stats: written;", "instagram" if out["instagram"] else "no instagram,", "youtube" if out["youtube"] else "no youtube")
    return 0


if __name__ == "__main__":
    try:
        sys.exit(main())
    except Exception as e:  # never fail the run because of numbers
        print("stats: problem:", scrub(e)[:300])
        sys.exit(0)

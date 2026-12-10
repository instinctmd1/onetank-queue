#!/usr/bin/env python3
"""Posts the next due reel from queue.json to Instagram through Meta's official API.

Runs on GitHub's computers on a timer, so posting carries on while the Mac that made the reels is off.
Safety rules, in order:
  1. Before every post it asks Instagram what is already up. A reel whose caption is already there is never sent again.
  2. Never two posts closer than min_gap_min, never more than max_24h in a day (both counted from Instagram's own list).
  3. A reel that fails is tried at most 3 times, at least 30 minutes apart, then skipped.
  4. If Meta's answer looks like an account restriction, everything pauses until a person clears it.
Every reel carries Instagram's AI label (is_ai_generated). The key comes from the IG_TOKEN secret and is never printed.

After a reel is up on Instagram, the same video is also uploaded to YouTube as a Short (the official YouTube Data
API), but only when its queue item carries a "yt" block and the three YT_* secrets are set. YouTube rules:
  5. Instagram always comes first. Nothing in the YouTube step can stop, delay, repeat or fail an Instagram post.
  6. Before an upload the reel is noted as "sending". A run that finds that note left behind never sends the reel
     again: it is marked "unknown" for a person to check.
  7. A clear "no" is tried at most 3 times, 30 minutes apart, then given up. A login problem pauses YouTube only.
     A used-up quota or our own daily limit just waits for a later run. The one end to waiting: a copy that could
     not go up for 3 days is dropped, so YouTube cannot fall ever further behind and the repo cannot fill up with
     videos kept for it (that would put the Instagram posting itself at risk).
  8. What still has to go to YouTube is kept in the memory file, so it is finished even after the Mac has handed
     over a newer queue file without that reel.
Every upload carries YouTube's own "altered or synthetic content" label."""
import base64
import datetime as dt
import json
import os
import re
import sys
import time
import urllib.error
import urllib.parse
import urllib.request

GRAPH = os.environ.get("GRAPH_BASE", "https://graph.facebook.com/v27.0")
GH_API = os.environ.get("GITHUB_API", "https://api.github.com")
TOKEN = os.environ.get("IG_TOKEN", "")
GH_TOKEN = os.environ.get("GITHUB_TOKEN", "")
REPO = os.environ.get("GITHUB_REPOSITORY", "")
MAX_TRIES, RETRY_MIN = 3, 30
POLL_SECONDS, POLL_TRIES = float(os.environ.get("POLL_SECONDS", "15")), 36
RESTRICTION_SIGNS = ("restricted", "temporarily blocked", "temporarily limited", "action blocked", "community guidelines",
                     "spam", "suspended", "account has been disabled", "checkpoint")
# ---- YouTube: only used when all three secrets are set AND a queue item asks for a copy
YT_ID = os.environ.get("YT_CLIENT_ID", "")
YT_SECRET = os.environ.get("YT_CLIENT_SECRET", "")
YT_REFRESH = os.environ.get("YT_REFRESH_TOKEN", "")
YT_TOKEN_URL = os.environ.get("YT_TOKEN_URL", "https://oauth2.googleapis.com/token")
YT_UPLOAD_URL = os.environ.get("YT_UPLOAD_URL", "https://www.googleapis.com/upload/youtube/v3/videos")
YT_UPLOAD_TIMEOUT = 300           # seconds; a reel is about 11 MB and normally takes a few seconds
YT_WAIT_DAYS, YT_KEEP_DAYS = 3, 30  # a copy that could not go up for 3 days is dropped; finished notes are kept a month for the Mac to read
YT_NOTES = ("pending", "sending", "done", "unknown", "gave_up")
YT_QUOTA_SIGNS = ("quotaExceeded", "uploadLimitExceeded", "rateLimitExceeded", "dailyLimitExceeded")
_ACCESS = []  # the short-lived YouTube logins handed out during this run, so scrub() hides them too


class MetaError(Exception):
    def __init__(self, msg, code=None, body=""):
        super().__init__(msg)
        self.code, self.body = code, body


def now():
    return dt.datetime.now(dt.timezone.utc)


def parse(ts):
    """'2026-11-29T00:00:00Z' or Instagram's '2026-11-29T00:00:00+0000' -> aware UTC time."""
    ts = str(ts).replace("Z", "+0000")
    if len(ts) > 5 and ts[-3] == ":":
        ts = ts[:-3] + ts[-2:]
    return dt.datetime.strptime(ts, "%Y-%m-%dT%H:%M:%S%z").astimezone(dt.timezone.utc)


def key(caption):
    """What we compare to decide 'this reel is already up': the start of the caption, with spacing evened out."""
    return " ".join(str(caption or "").split())[:120]


def scrub(text):
    """Keys and logins never reach the log or the memory file."""
    text = str(text)
    for secret in sorted((s for s in (TOKEN, YT_SECRET, YT_REFRESH, YT_ID, *_ACCESS) if s), key=len, reverse=True):
        text = text.replace(secret, "***")
    return re.sub(r"\b(ya29\.[\w.\-]+|1//[\w\-]{20,}|GOCSPX-[\w\-]+)", "***", text)  # what Google logins look like, in case one is echoed back


def api(method, path, **params):
    params["access_token"] = TOKEN
    data = urllib.parse.urlencode(params).encode()
    url = f"{GRAPH}/{path}"
    if method == "GET":
        req = urllib.request.Request(url + "?" + data.decode())
    else:
        req = urllib.request.Request(url, data=data, method="POST")
    try:
        with urllib.request.urlopen(req, timeout=60) as r:
            return json.loads(r.read().decode())
    except urllib.error.HTTPError as e:
        body = e.read().decode(errors="replace")
        raise MetaError(scrub(f"Meta said no ({e.code}) on {path}: {body[:500]}"), e.code, scrub(body))
    except (OSError, ValueError) as e:  # timeouts, dropped connections, an answer that is not JSON
        raise MetaError(scrub(f"could not reach Meta on {path}: {type(e).__name__}: {e}"))


def is_restriction(e):
    text = (str(e) + " " + str(getattr(e, "body", ""))).lower()
    squashed = text.replace(" ", "")
    return (any(w in text for w in RESTRICTION_SIGNS) or '"code":368' in squashed
            or any(f'"error_subcode":{n}' in squashed for n in (2207050, 2207051)))


# ---- a little memory kept on a side branch of this repo ("state"), so a failing reel is not retried forever ----
def _gh(method, path, body=None):
    req = urllib.request.Request(f"{GH_API}/repos/{REPO}/{path}", method=method,
                                 data=json.dumps(body).encode() if body is not None else None,
                                 headers={"Authorization": f"Bearer {GH_TOKEN}", "Accept": "application/vnd.github+json",
                                          "X-GitHub-Api-Version": "2022-11-28", "User-Agent": "reels-poster"})
    with urllib.request.urlopen(req, timeout=30) as r:
        return json.loads(r.read().decode() or "{}")


class MemoryError_(Exception):
    """The memory file could not be read or written. Without it we cannot know about a pause, so nothing is posted."""


def load_memory():
    try:
        got = _gh("GET", "contents/state.json?ref=state")
        return json.loads(base64.b64decode(got["content"]).decode() or "{}"), got.get("sha")
    except urllib.error.HTTPError as e:
        if e.code == 404:
            return {}, None  # no memory file yet
        raise MemoryError_(f"GitHub answered {e.code} when reading the memory file")
    except Exception as e:
        raise MemoryError_(f"could not read the memory file: {type(e).__name__}")


def keep_pause(mem, newest):
    """While this run was busy, the Mac may have written a pause into the memory file (STOP file, hand-off switched
    off). Our copy of the memory is older, so writing it back as it is would wipe that pause. Carry it over instead."""
    try:
        theirs = json.loads(base64.b64decode(newest.get("content") or "").decode() or "{}").get("paused")
        if theirs and not mem.get("paused"):
            mem["paused"] = theirs
    except Exception:
        pass  # an unreadable file must not stop our own note from being saved


def save_memory(mem, sha, fresh=False):
    body = {"message": "poster memory", "branch": "state"}
    last = None
    for attempt in range(3):
        try:
            if attempt or fresh:  # someone else wrote in between (or this run has saved once already): look at the newest version
                try:
                    newest = _gh("GET", "contents/state.json?ref=state")
                    sha = newest.get("sha")
                    keep_pause(mem, newest)
                except urllib.error.HTTPError as e:
                    if e.code != 404:
                        raise
                    sha = None
            body["content"] = base64.b64encode(json.dumps(mem, indent=1).encode()).decode()
            body.pop("sha", None)
            if sha:
                body["sha"] = sha
            _gh("PUT", "contents/state.json", body)
            return
        except Exception as e:
            last = e
            time.sleep(2 * attempt)
    raise MemoryError_(f"could not save the memory file: {type(last).__name__}")


def reachable(url):
    try:
        with urllib.request.urlopen(urllib.request.Request(url, method="HEAD"), timeout=30) as r:
            return r.status == 200
    except Exception:
        return False


def _container(ig, item, base_url, with_cover):
    """Hands Meta the video (and, if asked, our own cover picture) and waits until it is processed. Nothing is public yet."""
    params = dict(media_type="REELS", video_url=base_url + item["file"], caption=item["caption"],
                  share_to_feed="true", is_ai_generated="true")
    if with_cover:
        params["cover_url"] = base_url + item["cover"]  # the cover picture made for this reel (headline + PART N)
    else:
        params["thumb_offset"] = str(int(item.get("thumb_offset_ms", 300)))  # otherwise a moment of the video is the cover
    cid = api("POST", f"{ig}/media", **params)["id"]
    for _ in range(POLL_TRIES):
        st = api("GET", cid, fields="status_code,status")
        if st.get("status_code") == "FINISHED":
            return cid
        if st.get("status_code") in ("ERROR", "EXPIRED"):
            raise MetaError(f"Meta could not process the video: {st}", 400, json.dumps(st))
        time.sleep(POLL_SECONDS)
    raise MetaError("Meta was still processing the video after 9 minutes")


def publish(ig, item, base_url):
    """Create the reel, wait until Meta has processed it, publish it. Returns the new media id.
    Why the cover is tried first and dropped on trouble: pointing Instagram at a moment of the video (thumb_offset)
    proved inexact (29 Nov 2026: it showed the end card, not the cover), so the cover goes up as its own picture.
    If Meta refuses that picture, the reel still goes out with a frame of the video: the reel matters more."""
    if item.get("cover"):
        try:
            cid = _container(ig, item, base_url, True)
        except MetaError as e:
            if not (e.code and 400 <= e.code < 500) or is_restriction(e):
                raise
            print("Meta did not take the cover picture; posting with a frame of the video instead")
            cid = _container(ig, item, base_url, False)
    else:
        cid = _container(ig, item, base_url, False)
    return api("POST", f"{ig}/media_publish", creation_id=cid)["id"]


# ---- YouTube: the same reel as a Short, once it is up on Instagram ----
class YtError(Exception):
    def __init__(self, msg, code=None, body=""):
        super().__init__(msg)
        self.code, self.body, self.login = code, body, False


class Gone(YtError):
    """The video file can no longer be had, so this reel's YouTube copy can never be made."""


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, *a, **k):  # a login is never forwarded to wherever a redirect points
        return None


_YT_OPEN = urllib.request.build_opener(_NoRedirect)


def yt_ready():
    return bool(YT_ID and YT_SECRET and YT_REFRESH)


def when(ts):
    """A time from the memory file, or None when it is missing or unreadable. One odd note must not stall the rest."""
    try:
        return parse(ts)
    except Exception:
        return None


def yt_http(method, url, headers, data, timeout=60):
    where = url.split("?")[0]
    try:
        with _YT_OPEN.open(urllib.request.Request(url, data=data, method=method, headers=headers), timeout=timeout) as r:
            return r.headers, r.read()
    except urllib.error.HTTPError as e:
        body = e.read().decode(errors="replace")
        raise YtError(scrub(f"YouTube said no ({e.code}) at {where}: {body[:500]}"), e.code, scrub(body))
    except (OSError, ValueError) as e:  # timeouts, dropped connections
        raise YtError(scrub(f"could not reach YouTube at {where}: {type(e).__name__}: {e}"))


def yt_token():
    """Swaps the long-lasting login for a short one (good for about an hour). Publishes nothing."""
    form = {"client_id": YT_ID, "client_secret": YT_SECRET, "refresh_token": YT_REFRESH, "grant_type": "refresh_token"}
    try:
        _, body = yt_http("POST", YT_TOKEN_URL, {"Content-Type": "application/x-www-form-urlencoded"},
                          urllib.parse.urlencode(form).encode())
    except YtError as e:
        e.login = bool(e.code and 400 <= e.code < 500 and e.code != 429)  # Google answered and said no: that is about the login, not the reel
        raise
    access = json.loads(body)["access_token"]
    _ACCESS.append(access)
    return access


def yt_start(access, y, size):
    """Opens an upload with the words and the labels (the same ones the Mac sends, see engine/crosspost.py).
    Publishes nothing yet. Returns the address the video itself has to be sent to."""
    meta = {
        "snippet": {"title": y["title"], "description": y.get("description", ""), "tags": y.get("tags") or [],
                    "categoryId": str(y.get("category", "24"))},
        "status": {"privacyStatus": y.get("privacy", "public"), "selfDeclaredMadeForKids": bool(y.get("made_for_kids")),
                   "containsSyntheticMedia": True},  # YouTube's own "altered or synthetic content" label, always on
        # since 16 Nov 2026 an upload must say whether it contains paid promotion; ours never does
        "paidProductPlacementDetails": {"hasPaidProductPlacement": False},
    }
    headers, _ = yt_http("POST", f"{YT_UPLOAD_URL}?uploadType=resumable&part=snippet,status,paidProductPlacementDetails",
                         {"Authorization": f"Bearer {access}", "Content-Type": "application/json; charset=UTF-8",
                          "X-Upload-Content-Type": "video/mp4", "X-Upload-Content-Length": str(size)}, json.dumps(meta).encode())
    where = headers.get("Location") or ""
    u = urllib.parse.urlparse(where)
    if os.environ.get("YT_UPLOAD_URL"):  # only in tests: the pretend YouTube lives on this computer
        ok = bool(u.netloc) and u.netloc == urllib.parse.urlparse(YT_UPLOAD_URL).netloc
    else:  # the login and the video are only ever sent to Google's own site, over https
        ok = u.scheme == "https" and bool(re.fullmatch(r"[a-z0-9.-]+", u.hostname or "")) and ("." + u.hostname).endswith(".googleapis.com")
    if not ok:
        raise YtError("YouTube gave an upload address on an unexpected site; nothing was sent there")
    return where


def video_bytes(q, file):
    """The video: from the checked-out repo, or, when the Mac has since handed over a queue without it, from the
    repo's public web copy. Raises Gone when it is in neither place."""
    file = str(file or "")
    if not re.fullmatch(r"[\w.-]+(/[\w.-]+)*", file) or ".." in file:
        raise Gone("the note of this reel names a file this job did not make")
    here = os.path.dirname(os.path.abspath(os.environ.get("QUEUE_FILE", "queue.json")))
    try:
        with open(os.path.join(here, file), "rb") as f:
            return f.read()
    except OSError:
        pass
    try:
        with urllib.request.urlopen(str(q.get("base_url") or "") + file, timeout=120) as r:
            return r.read()
    except urllib.error.HTTPError as e:
        if e.code in (404, 410):
            raise Gone("the video is no longer in the queue repo, so it cannot be copied to YouTube")
        raise YtError(f"could not fetch the video ({e.code})")
    except (OSError, ValueError) as e:
        raise YtError(f"could not fetch the video: {type(e).__name__}")


def remember_for_youtube(mem, item, stamp):
    """Notes that this reel, now on Instagram, still needs its YouTube copy. The note holds all the upload needs (the
    words, the labels, the file name), because the Mac may hand over a newer queue file without this reel before
    YouTube lets us upload. A reel that already has any YouTube note is left alone, so it can never be lined up twice.
    Never raises: it is called in the middle of recording an Instagram post."""
    try:
        yt = item.get("yt")
        if not isinstance(yt, dict) or not yt.get("title"):
            return False
        y = mem.setdefault("yt", {})
        if any(item["id"] in (y.get(k) or {}) for k in YT_NOTES):
            return False
        y.setdefault("pending", {})[item["id"]] = {"yt": yt, "file": item["file"], "at": stamp}
        return True
    except Exception:
        return False


def yt_no(y, iid, e, t, stamp):
    """A clear failure with nothing published. Decides what happens to this reel's YouTube copy next."""
    pending, fails = y.setdefault("pending", {}), y.setdefault("fails", {})
    f = fails.get(iid) or {}
    text = str(e) + " " + str(e.body)
    why = str(e)[:300]

    def give_up():
        y.setdefault("gave_up", {})[iid] = {"at": stamp, "error": why}
        pending.pop(iid, None)
        fails.pop(iid, None)
        print("YouTube: GAVE UP on", iid, "-", why)

    if isinstance(e, Gone):
        give_up()
    elif e.login or e.code == 401 or "invalid_grant" in text.replace(" ", ""):
        # The login no longer works, so every reel would fail the same way. Stop asking (YouTube only; Instagram
        # carries on) and keep the first message, so the Mac tells the person once. Checked again every 30 minutes.
        y.setdefault("paused", f"{t:%Y-%m-%d %H:%M} UTC: YouTube did not accept the login. Connect YouTube again on the Mac, "
                               f"then run: python -m engine.cloud youtube on. {why[:160]}")
        y["login_checked"] = stamp
        print("YouTube: PAUSED:", y["paused"])
    elif any(w in text for w in YT_QUOTA_SIGNS):
        # Today's allowance is used up. It starts again at midnight Pacific time (08:00 UTC in winter), so wait for that.
        nxt = t.replace(hour=8, minute=10, second=0, microsecond=0)
        if nxt <= t:
            nxt += dt.timedelta(days=1)
        y["wait_until"] = nxt.strftime("%Y-%m-%dT%H:%M:%SZ")
        print("YouTube: today's quota is used up;", iid, "waits until", y["wait_until"])
    elif e.code and 400 <= e.code < 500 and e.code != 429:
        # YouTube looked at this reel and said no: that is a strike. Three strikes and its copy is given up.
        n = int(f.get("n", 0)) + 1
        if n >= MAX_TRIES:
            give_up()
        else:
            fails[iid] = {"n": n, "at": stamp, "error": why}
            print("YouTube: refused", iid, f"({n} of {MAX_TRIES}):", why)
    else:
        # YouTube was busy or unreachable: not the reel's fault. Wait before the next try, but no strike.
        fails[iid] = {"n": int(f.get("n", 0)), "at": stamp, "error": why}
        print("YouTube: could not upload", iid, "this time:", why)


def youtube(q, mem):
    """The YouTube step. Runs after Instagram is finished for this run, whatever happened there. At most one upload
    per run, the oldest waiting reel first. Everything it knows is in the memory file under "yt"."""
    if mem.get("paused"):
        return  # a pause (a restriction on Instagram, or the Mac's STOP switch) stops YouTube as well
    t = now()
    stamp = t.strftime("%Y-%m-%dT%H:%M:%SZ")
    changed = False
    for it in q.get("items") or []:
        # a reel this job posted from an older queue file, before the Mac asked for YouTube copies, and still listed
        if it.get("id") in (mem.get("done") or {}):
            changed = remember_for_youtube(mem, it, stamp) or changed
    y = mem.get("yt")
    if not isinstance(y, dict) or not (y.get("pending") or y.get("sending")):
        return
    pending, fails = y.setdefault("pending", {}), y.setdefault("fails", {})

    def keep():
        """Writes the memory file now. False when that did not work."""
        try:
            save_memory(mem, None, fresh=True)
            return True
        except MemoryError_ as m:
            print("YouTube: the note could not be saved:", m)
            return False

    for iid, began in list((y.get("sending") or {}).items()):
        # An earlier run stopped in the middle of this upload. It may or may not be on YouTube and there is no safe
        # way to tell from here, so it is never sent again: a person looks.
        y.setdefault("unknown", {})[iid] = {"at": stamp, "error": f"the run that began this upload at {began} never finished"}
        y["sending"].pop(iid)
        pending.pop(iid, None)
        fails.pop(iid, None)
        changed = True
        print("YouTube:", iid, "was being uploaded when an earlier run stopped. Check the channel by hand; it is not sent again.")
    listed = {i.get("id") for i in q.get("items") or []}
    for iid, p in list(pending.items()):
        born = when(p.get("at")) if isinstance(p, dict) and isinstance(p.get("yt"), dict) else None
        if born is None:  # a note nobody can read: there is nothing to upload from it
            pending.pop(iid)
            changed = True
        elif t - born > dt.timedelta(days=YT_WAIT_DAYS):
            # e.g. the login was broken for days. Without an end, YouTube would run further and further behind
            # Instagram and the repo would fill up with videos kept for it.
            y.setdefault("gave_up", {})[iid] = {"at": stamp, "error": f"waited more than {YT_WAIT_DAYS} days for YouTube; too old to copy now"}
            pending.pop(iid)
            fails.pop(iid, None)
            changed = True
    for k in ("done", "unknown", "gave_up"):  # keep the file short, but only forget what the Mac has had a month to read
        for iid, d in list((y.get(k) or {}).items()):
            seen = when(d.get("at")) if isinstance(d, dict) else None
            if iid not in listed and seen and t - seen > dt.timedelta(days=YT_KEEP_DAYS):
                y[k].pop(iid)
                changed = True

    def within(ts, span):
        seen = when(ts)
        return bool(seen and t - seen < span)

    wait, retry = None, dt.timedelta(minutes=RETRY_MIN)
    if not pending:
        wait = ""
    elif not yt_ready():
        wait = f"{len(pending)} reel(s) waiting, but the YouTube secrets are not set in this repo"
    elif y.get("paused") and within(y.get("login_checked"), retry):
        wait = "PAUSED: " + str(y["paused"])
    elif when(y.get("wait_until")) and when(y["wait_until"]) > t:
        wait = "today's quota is used up; waiting until " + str(y["wait_until"])
    else:
        iid, p = min(pending.items(), key=lambda kv: (str(kv[1].get("at") or ""), kv[0]))  # strictly oldest first
        f = fails.get(iid) or {}
        cap = p["yt"].get("max_per_day")
        cap = 12 if cap is None else int(cap)
        day = sum(1 for k in ("done", "unknown") for d in (y.get(k) or {}).values()
                  if isinstance(d, dict) and within(d.get("at"), dt.timedelta(hours=24)))  # "unknown" may be up, so it counts
        if within(f.get("at"), retry):
            wait = f"waiting before trying {iid} again"
        elif day >= cap:
            wait = f"daily limit of {cap} reached; {iid} waits for a later run"  # it waits, it is not dropped
    if wait is not None:
        if wait:
            print("YouTube:", wait)
        if changed:
            keep()
        return

    print("YouTube: uploading", iid)
    try:  # three steps that cannot publish anything by themselves
        access = yt_token()
        blob = video_bytes(q, p.get("file"))
        where = yt_start(access, p["yt"], len(blob))
    except Exception as e:
        yt_no(y, iid, e if isinstance(e, YtError) else YtError(scrub(f"{type(e).__name__}: {e}")), t, stamp)
        keep()
        return
    for k in ("paused", "login_checked", "wait_until"):
        y.pop(k, None)  # YouTube took the login and opened an upload, so an earlier pause or wait is over
    y.setdefault("sending", {})[iid] = stamp
    if not keep():
        return  # without this note a crash could lead to a second upload, so nothing is sent this run
    if mem.get("paused"):
        # that save found a pause the Mac wrote while this run was getting ready (see keep_pause): stop here
        y["sending"].pop(iid, None)
        keep()
        print("YouTube: paused from the Mac just now;", iid, "waits")
        return
    vid = err = None
    try:  # this is the step that publishes
        _, body = yt_http("PUT", where, {"Authorization": f"Bearer {access}", "Content-Type": "video/mp4"}, blob, YT_UPLOAD_TIMEOUT)
        got = json.loads(body)
        vid = got["id"] if isinstance(got["id"], str) and got["id"] else None  # anything else is not a clear yes
    except Exception as e:
        err = e
    y["sending"].pop(iid, None)
    if vid:
        y.setdefault("done", {})[iid] = {"id": vid, "at": stamp}
        saved_as = (got.get("status") or {}).get("privacyStatus")
        if saved_as and saved_as != p["yt"].get("privacy", "public"):
            y["done"][iid]["privacy"] = saved_as  # e.g. YouTube keeps uploads private until the Google project is reviewed
        pending.pop(iid, None)
        fails.pop(iid, None)
        print("YouTube: UPLOADED", iid, vid)
    elif isinstance(err, YtError) and err.code and 400 <= err.code < 500 and err.code != 408:
        yt_no(y, iid, err, t, stamp)  # YouTube looked at it and said no: nothing went up (408 is a time-out, so not that)
    else:
        y.setdefault("unknown", {})[iid] = {"at": stamp, "error": scrub(f"{type(err).__name__}: {err}")[:300] if err else "YouTube answered without a video id"}
        pending.pop(iid, None)
        fails.pop(iid, None)
        print("YouTube: the upload of", iid, "ended without a clear answer. Check the channel by hand; it is not sent again.")
    keep()  # if this save fails, the "sending" note is still there, and the next run marks the reel "unknown": never a second upload


def instagram(q, mem, sha):
    """Posts at most one due reel to Instagram. Returns the run's exit code (0 fine, 1 something went wrong)."""
    items, ig = q.get("items") or [], str(q.get("ig_user_id") or "")
    recent = api("GET", f"{ig}/media", fields="id,caption,timestamp", limit="30").get("data", [])
    up = {key(m.get("caption")) for m in recent}
    times = sorted(parse(m["timestamp"]) for m in recent if m.get("timestamp"))
    last = mem.get("last") or {}
    if last.get("at"):
        times.append(parse(last["at"]))  # our own note of the last post, in case Instagram's list is slow to show it
        times.sort()
    t = now()
    if times and (t - times[-1]) < dt.timedelta(minutes=int(q.get("min_gap_min", 90))):
        print(f"last post was {int((t - times[-1]).total_seconds() // 60)} minutes ago: too soon")
        return 0
    if sum(1 for x in times if t - x < dt.timedelta(hours=24)) >= int(q.get("max_24h", 13)):
        print("daily limit reached")
        return 0
    fails = mem.setdefault("fails", {})
    done = mem.setdefault("done", {})
    for old in [k for k in done if k not in {i["id"] for i in items}]:
        done.pop(old)  # keep the list short: only reels still in the queue file matter
    pick, dead_stories = None, set()
    for it in items:  # strictly in order: a later reel never jumps over an earlier one that is still waiting
        story = it.get("story") or it["id"]
        if it["id"] in done or key(it["caption"]) in up:
            continue
        f = fails.get(it["id"]) or {}
        if int(f.get("n", 0)) >= MAX_TRIES:
            dead_stories.add(story)  # given up: the rest of that story is not posted without it
            continue
        if story in dead_stories:
            continue
        if parse(it["due"]) > t:
            break
        if f.get("at") and (t - parse(f["at"])) < dt.timedelta(minutes=RETRY_MIN):
            print("waiting before trying", it["id"], "again")
            break
        pick = it
        break
    if not pick:
        print("nothing due")
        return 0
    if not reachable(q["base_url"] + pick["file"]):
        print("the video file is not online yet; trying again next run")
        return 0
    print("posting", pick["id"])
    stamp = t.strftime("%Y-%m-%dT%H:%M:%SZ")
    try:
        mid = publish(ig, pick, q["base_url"])
    except MetaError as e:
        # did it go up anyway? (a timeout can hide a success)
        try:
            again = api("GET", f"{ig}/media", fields="id,caption", limit="10").get("data", [])
        except MetaError:
            again = []
        hit = next((m for m in again if key(m.get("caption")) == key(pick["caption"])), None)
        f = fails.get(pick["id"]) or {}
        text = (str(e) + str(e.body)).replace(" ", "")
        if hit:
            print("Meta reported a problem but the reel is up; counted as posted")
            done[pick["id"]] = hit.get("id")
            mem["last"] = {"id": pick["id"], "media_id": hit.get("id"), "at": stamp}
            fails.pop(pick["id"], None)
            remember_for_youtube(mem, pick, stamp)
        elif is_restriction(e):
            mem["paused"] = f"{t:%Y-%m-%d %H:%M} UTC: Instagram refused a post and it looks like a restriction. {str(e)[:200]}"
        elif '"code":190' in text or "OAuth" in text:
            mem["paused"] = f"{t:%Y-%m-%d %H:%M} UTC: Instagram did not accept the key. Connect again on the Mac. {str(e)[:160]}"
        elif e.code and 400 <= e.code < 500 and e.code != 429:
            # Meta looked at this reel and said no: that is a strike. Three strikes and it is skipped.
            fails[pick["id"]] = {"n": int(f.get("n", 0)) + 1, "at": stamp, "error": str(e)[:300]}
        else:
            # Meta was busy or unreachable: not the reel's fault. Wait before the next try, but no strike.
            fails[pick["id"]] = {"n": int(f.get("n", 0)), "at": stamp, "error": str(e)[:300]}
        try:
            save_memory(mem, sha)
        except MemoryError_ as m:
            print("ALSO:", m)
            return 1
        if hit:
            return 0
        print("FAILED:", str(e)[:400])
        return 1
    done[pick["id"]] = mid
    mem["last"] = {"id": pick["id"], "media_id": mid, "at": stamp}
    fails.pop(pick["id"], None)
    remember_for_youtube(mem, pick, stamp)  # saved together with the note of the post, a few lines down
    print("POSTED", pick["id"], mid)
    try:
        save_memory(mem, sha)
    except MemoryError_ as m:
        print("POSTED, but the note of it could not be saved:", m)
        return 1
    return 0


def main():
    if not TOKEN:
        print("no IG_TOKEN secret: nothing to do")
        return 0
    q = json.load(open(os.environ.get("QUEUE_FILE", "queue.json"), encoding="utf-8"))
    empty = not (q.get("items") and str(q.get("ig_user_id") or ""))
    if empty:
        print("queue is empty")
        if not yt_ready():
            return 0  # as it always was; with YouTube switched on, a copy may still be waiting in the memory file
    try:
        mem, sha = load_memory()
    except MemoryError_ as e:
        print("STOPPING, nothing posted:", e)
        return 0 if empty else 1  # an empty queue never failed a run before, and still does not
    if mem.get("paused"):
        print("PAUSED:", mem["paused"])
        return 0

    def then_youtube():
        try:
            youtube(q, mem)
        except Exception as e:
            print("YouTube step hit a problem (Instagram is not affected):", scrub(f"{type(e).__name__}: {e}")[:300])

    try:
        code = 0 if empty else instagram(q, mem, sha)
    except Exception:
        # Instagram's own trouble still ends the run exactly as before, but a copy that is owed is not held up by it.
        # (Not on a cancel or a time-out, which are not "Exception": an upload must never be started while being stopped.)
        then_youtube()
        raise
    then_youtube()
    return code  # Instagram's outcome is the run's outcome, whatever YouTube did


if __name__ == "__main__":
    sys.exit(main())

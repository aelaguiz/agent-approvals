"""Thin wrapper over Slack's Web API, as ops_bot."""
import functools
import html
import os
import random
import re
import subprocess
import time
import urllib.request
from http.client import RemoteDisconnected
from urllib.error import URLError
from pathlib import Path
from urllib.parse import urlparse, parse_qs

from slack_sdk import WebClient
from slack_sdk.errors import SlackApiError
from slack_sdk.http_retry.builtin_handlers import RateLimitErrorRetryHandler

from . import config



@functools.lru_cache(maxsize=1)
def client():
    c = WebClient(token=config.bot_token())
    c.retry_handlers.append(RateLimitErrorRetryHandler(max_retry_count=5))
    return c


def channel():
    return config.require()["channel"]


def _has_slack_file(blocks):
    """True when any block (image or carousel slide) references a Slack file."""
    if not blocks:
        return False
    for b in blocks:
        if not isinstance(b, dict):
            continue
        if b.get("slack_file"):
            return True
        for elem in b.get("elements") or ():
            if isinstance(elem, dict) and (elem.get("slack_file") or (elem.get("hero_image") or {}).get("slack_file")):
                return True
    return False


def _is_retryable_media_error(err, has_media=False):
    if "slack_file" in str(err):
        return True
    if not has_media:
        return False
    resp = getattr(err, "response", None)
    if isinstance(resp, dict) or hasattr(resp, "get"):
        if resp.get("error") == "invalid_blocks":
            return True
    return "invalid_blocks" in str(err)


# Slack's errors about the card itself. Any other (an outage, a sign-in, a missing channel) can clear with the card as it is.
CARD_ERRORS = {"invalid_blocks", "invalid_blocks_format", "msg_blocks_too_long", "msg_too_long", "no_text", "invalid_arguments"}


def card_refusal(err):
    """Slack's reason, when it refused what the card holds, or None."""
    resp = err.response
    if resp.get("error") not in CARD_ERRORS:
        return None
    details = resp.get("errors") or (resp.get("response_metadata") or {}).get("messages") or []
    return "; ".join([resp["error"], *(" ".join(str(d).split()) for d in details)])[:600]


def picture_ids(value):
    """The Slack files shown anywhere in the blocks."""
    if isinstance(value, dict):
        own = {value["slack_file"]["id"]} if (value.get("slack_file") or {}).get("id") else set()
        return own.union(*map(picture_ids, value.values()))
    return set().union(*map(picture_ids, value)) if isinstance(value, list) else set()


def pictures_ready(file_ids):
    infos = [client().files_info(file=file_id)["file"] for file_id in file_ids]
    return all(info.get("original_w") or info.get("thumb_360") for info in infos)


def _media_retry(call, *, has_media=False):
    """An image uploaded a moment ago can be refused with invalid_blocks until Slack finishes processing it."""
    for attempt in range(8):
        try:
            return call()
        except SlackApiError as e:
            if not _is_retryable_media_error(e, has_media=has_media) or attempt == 7:
                raise
            time.sleep(2)


POST_AS = None

def _sender(value):
    return {"username": value["name"], "icon_url": value["icon_url"]} if value else {}


def post(blocks, text, thread_ts=None, broadcast=False, channel_id=None, sender=None, *, verify_thread=False, once=False):
    """once: don't send again when Slack's reply is lost, since it may have the post; the caller looks before it retries."""
    kw = dict(channel=channel_id or channel(), blocks=blocks, text=text, unfurl_links=False, unfurl_media=False, **_sender(sender or POST_AS))
    if thread_ts:
        kw["thread_ts"] = thread_ts
        if broadcast:
            kw["reply_broadcast"] = True
    if verify_thread:
        # Slack can silently turn a reply to a missing thread into a channel post.
        replies = client().conversations_replies(channel=kw["channel"], ts=thread_ts, limit=1)["messages"]
        if not replies or replies[0].get("ts") != thread_ts:
            raise RuntimeError("Slack could not confirm the original thread.")
    web = client() if not once else WebClient(token=config.bot_token(), retry_handlers=[RateLimitErrorRetryHandler(max_retry_count=5)])
    posted = _media_retry(lambda: web.chat_postMessage(**kw), has_media=_has_slack_file(blocks))
    if verify_thread and (posted.get("message") or {}).get("thread_ts") != thread_ts:
        raise RuntimeError("Slack did not confirm the reply in the original thread.")
    return posted["ts"]


def post_outage_notice(channel_id, text):
    # Do not retry a lost response. Slack may already have posted the notice.
    posted = WebClient(token=config.bot_token(), retry_handlers=[]).chat_postMessage(
        channel=channel_id, text=text, unfurl_links=False, unfurl_media=False)
    if not posted.get("ts"):
        raise RuntimeError("Slack did not return a timestamp for the notice")
    return posted["ts"]


def update(ts, blocks, text, channel_id=None):
    _media_retry(
        lambda: client().chat_update(channel=channel_id or channel(), ts=ts, blocks=blocks, text=text),
        has_media=_has_slack_file(blocks),
    )


class RedrawRetry(RuntimeError):
    """A redraw may retry the latest saved card after this delay."""

    def __init__(self, error, delay, quick_retries):
        super().__init__(str(error))
        self.delay = delay
        self.quick_retries = quick_retries


@functools.lru_cache(maxsize=1)
def redraw_client():
    # Retries belong to the card's worker, which rereads the card before sending
    # again. The SDK would otherwise resend the old blocks after Retry-After.
    return WebClient(token=config.bot_token(), retry_handlers=[])


def redraw_update(ts, blocks, text, channel_id=None):
    try:
        redraw_client().chat_update(channel=channel_id or channel(), ts=ts, blocks=blocks, text=text)
    except SlackApiError as error:
        if getattr(error.response, "status_code", None) == 429:
            headers = error.response.headers or {}
            after = next((value for key, value in headers.items() if key.lower() == "retry-after"), "1")
            if isinstance(after, (list, tuple)):
                after = next(iter(after), "1")
            try:
                delay = max(0, int(after))
            except (ValueError, TypeError):
                delay = 1
            raise RedrawRetry(error, delay + random.random(), 5) from error
        if _is_retryable_media_error(error, has_media=_has_slack_file(blocks)):
            raise RedrawRetry(error, 2, 7) from error
        raise
    except (URLError, ConnectionResetError, RemoteDisconnected) as error:
        raise RedrawRetry(error, .5 + random.random(), 1) from error


def note(thread_ts, text, channel_id=None, sender=None):
    """A plain one-line reply in a thread."""
    return client().chat_postMessage(channel=channel_id or channel(), thread_ts=thread_ts, text=text, unfurl_links=False, **_sender(sender or POST_AS))["ts"]


def react(ts, name, channel_id=None):
    try:
        client().reactions_add(channel=channel_id or channel(), timestamp=ts, name=name)
    except Exception as e:  # already_reacted is fine
        if "already_reacted" not in str(e):
            raise


def unreact(ts, name, channel_id=None):
    try:
        client().reactions_remove(channel=channel_id or channel(), timestamp=ts, name=name)
    except Exception as e:  # no_reaction is fine
        if "no_reaction" not in str(e):
            raise


def ephemeral(user, text, thread_ts=None, channel_id=None):
    kw = dict(channel=channel_id or channel(), user=user, text=text)
    if thread_ts:
        kw["thread_ts"] = thread_ts
    client().chat_postEphemeral(**kw)


def history(oldest, channel_id=None):
    return client().conversations_history(channel=channel_id or channel(), oldest=oldest, limit=200)["messages"]


def open_dm(user):
    return client().conversations_open(users=user)["channel"]["id"]


def replies(ts, oldest=None, channel_id=None):
    kw = dict(channel=channel_id or channel(), ts=ts, limit=200)
    if oldest:
        kw["oldest"] = oldest
    return client().conversations_replies(**kw)["messages"]


def thread_reply(thread_ts, message_ts, channel_id):
    """Read an exact reply, including the thread Slack says it belongs to."""
    messages = client().conversations_replies(channel=channel_id, ts=thread_ts, oldest=message_ts,
                                              latest=message_ts, inclusive=True)["messages"]
    return next((message for message in messages
                 if message.get("ts") == message_ts and message.get("thread_ts") == thread_ts), None)


def permalink(ts, channel_id=None):
    return client().chat_getPermalink(channel=channel_id or channel(), message_ts=ts)["permalink"]


@functools.lru_cache(maxsize=1)
def _team_url():
    return client().auth_test()["url"]


def message_url(ts, channel_id=None):
    """A link to a message in the approvals channel, without an API call per message."""
    return f"{_team_url()}archives/{channel_id or channel()}/p{ts.replace('.', '')}"


def thread_link(link):
    """Validate a link before any card in the set is posted."""
    if not isinstance(link, str):
        raise ValueError("thread must be a Slack message link")
    u = urlparse(link)
    match = re.fullmatch(r"/archives/([A-Za-z0-9]+)/p(\d+)", u.path)
    query = parse_qs(u.query, keep_blank_values=True)
    root = (query.get("thread_ts") or [None])[0]   # Slack's link to a reply carries thread_ts, and cid beside it
    if (u.scheme != "https" or not re.fullmatch(r"[a-zA-Z0-9-]+\.slack\.com", u.netloc) or not match
            or (root is not None and not re.fullmatch(r"\d+\.\d+", root))):
        raise ValueError("thread must be an https Slack message link in this workspace")
    if u.netloc.lower() != urlparse(_team_url()).netloc.lower():
        raise ValueError("thread is in a different Slack workspace")
    digits = match[2]
    if len(digits) <= 6:
        raise ValueError("thread link has an invalid message timestamp")
    thread = {"link": link, "channel": match[1], "ts": digits[:-6] + "." + digits[-6:]}
    thread["root_ts"] = root
    return thread


def read_thread(thread):
    c = client()
    args = dict(channel=thread["channel"], oldest=thread["ts"], latest=thread["ts"], inclusive=True)
    if thread.get("root_ts"):
        # replies also returns the thread's first message, so a limit of one would be only that
        messages = c.conversations_replies(ts=thread["root_ts"], limit=5, **args)["messages"]
    else:
        messages = c.conversations_history(limit=1, **args)["messages"]
    msg = next((m for m in messages if m.get("ts") == thread["ts"]), None)
    if not msg:
        raise ValueError("the linked message could not be read")
    info = c.conversations_info(channel=thread["channel"])["channel"]
    thread["root_ts"] = msg.get("thread_ts") or thread.get("root_ts") or msg["ts"]
    thread["channel_name"] = info.get("name") or thread["channel"]
    text = (msg.get("text") or "") if msg.get("user") and not msg.get("bot_id") and msg.get("subtype") != "bot_message" else ""
    def mention(m):
        if m[2]:
            return "@" + m[2]
        try:
            user = c.users_info(user=m[1])["user"]
            return "@" + (user.get("real_name") or user.get("name") or m[1])
        except Exception:
            return "@" + m[1]
    text = re.sub(r"<@([A-Z0-9]+)(?:\|([^>]*))?>", mention, text)
    def channel_name(m):
        if m[2]:
            return "#" + m[2]
        try:
            return "#" + (c.conversations_info(channel=m[1])["channel"].get("name") or m[1])
        except Exception:
            return "#" + m[1]
    text = re.sub(r"<#([A-Z0-9]+)(?:\|([^>]*))?>", channel_name, text)
    text = re.sub(r"<(https?://[^>|]+)\|([^>]+)>", r"\2 (\1)", text)
    text = re.sub(r"<(https?://[^>]+)>", r"\1", text)
    text = html.unescape(text)
    thread["text"] = text
    thread["user"] = msg.get("user")
    if thread["user"] and not msg.get("bot_id") and msg.get("subtype") != "bot_message":
        try:
            user = c.users_info(user=thread["user"])["user"]
            thread["requester"] = user.get("real_name") or (user.get("profile") or {}).get("display_name") or user.get("name")
        except Exception:
            pass
    thread["approver"] = msg.get("user") == config.settings().get("approver")
    thread["readable"] = True
    return thread


def views_open(trigger_id, view):
    client().views_open(trigger_id=trigger_id, view=view)


def views_update(view_id, view, hash_=None):
    client().views_update(view_id=view_id, view=view, **({"hash": hash_} if hash_ else {}))


def delete(ts, channel_id=None):
    client().chat_delete(channel=channel_id or channel(), ts=ts)


def upload_private_image(path, title):
    """Upload without sharing anywhere; the card shows it through an image block."""
    r = client().files_upload_v2(file=str(path), title=title[:200])
    return r["file"]["id"]


def _wait_for_file_ready(file_id, deadline):
    """Wait until Slack finishes processing an uploaded image (original_w or thumb_360 populated)."""
    while time.monotonic() < deadline:
        info = client().files_info(file=file_id)["file"]
        if info.get("original_w") or info.get("thumb_360"):
            return info
        time.sleep(1)
    return {}


def upload_private_picture(data, name, title):
    """A picture's bytes uploaded without sharing anywhere; a post shows it through an image block.
    Waits for Slack to finish processing the image before returning its file id so chat.postMessage
    does not reject the image block with invalid_blocks."""
    r = client().files_upload_v2(file=data, filename=name, title=title[:200])
    file_id = r["file"]["id"]
    _wait_for_file_ready(file_id, time.monotonic() + 30)
    return file_id


def upload_pictures_to_thread(items, thread_ts, comment, channel_id=None):
    """Post pictures in a thread, in one message: items are (path, title). Slack shows a picture inside a carousel
    card only once it's shared where the card is, so a card's pictures go in its thread, full size, which is also
    where the approver can open them. Returns [{"id", "url"}] in order, once Slack has processed them."""
    r = client().files_upload_v2(file_uploads=[{"file": str(p), "title": t[:200]} for p, t in items],
                                 channel=channel_id or channel(), thread_ts=thread_ts, initial_comment=comment)
    files = r.get("files") or [r["file"]]
    out = [{"id": f["id"], "url": f.get("permalink")} for f in files]
    deadline = time.monotonic() + 30
    for f in out:
        while time.monotonic() < deadline:
            info = client().files_info(file=f["id"])["file"]
            f["url"] = info.get("permalink") or f["url"]
            if info.get("original_w") or info.get("thumb_360"):
                break
            time.sleep(1)
    return out


def upload_to_thread(path, thread_ts, title, comment=None, channel_id=None):
    """Returns the uploaded file's permalink."""
    r = client().files_upload_v2(file=str(path), title=title[:200], channel=channel_id or channel(), thread_ts=thread_ts, initial_comment=comment)
    f = r.get("file") or (r.get("files") or [{}])[0]
    return f.get("permalink")


def download(file_id, folder, name):
    """Save an uploaded file into folder as name plus its own extension; returns the path."""
    f = client().files_info(file=file_id)["file"]
    path = Path(folder) / (name + (Path(f.get("name") or "").suffix or f".{f.get('filetype') or 'bin'}"))
    req = urllib.request.Request(f["url_private_download"], headers={"Authorization": f"Bearer {config.bot_token()}"})
    with urllib.request.urlopen(req, timeout=60) as r:
        path.write_bytes(r.read())
    return path


@functools.lru_cache(maxsize=1)
def bot_user():
    return client().auth_test()["user_id"]


@functools.lru_cache(maxsize=1)
def bot_id():
    """A post made under a sender's name comes back from Slack with no user, only the app's bot id."""
    return client().auth_test().get("bot_id")


def share_video(path, title, description):
    """Publish a video with the configured share command and return the page that plays it, or None if none is set."""
    return _share(config.settings().get("video_share_command"), path, title, description)


def share_page(folder, title, description, slug=None):
    """Publish a page folder and return its URL, or None if no command is set."""
    s = config.settings()
    flags = [s["page_slug_flag"], slug] if slug and s.get("page_slug_flag") else []
    return _share(s.get("page_share_command"), folder, title, description, flags)


def _share(cmd, path, title, description, flags=()):
    if not cmd:
        return None
    out = subprocess.run([*(os.path.expanduser(c) for c in cmd), "--title", title[:90], "--description", description[:200], *flags, str(path)],
                         capture_output=True, text=True, timeout=600)
    m = re.search(r"^URL: (\S+)", out.stdout, re.M)
    if out.returncode != 0 or not m:
        detail = (out.stderr or out.stdout).strip()[-500:]
        if not detail:
            detail = f"command exited with status {out.returncode}" if out.returncode else "command did not print URL: <link>"
        raise RuntimeError("cf-share failed: " + detail)
    return m.group(1)

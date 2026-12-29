"""Posting the finished workout to one Mattermost channel.

Where to post lives in config.toml under [mattermost]. How to get in, an
access token or an incoming webhook URL, is a secret: it comes from the
environment or from its own private file, and no error text, repr or command
line here ever contains it. That is why failures are described from their
type and never with str(exc), which can quote a header or a URL.

A post has three outcomes. It arrived; it certainly did not, and may be
queued and sent again; or nobody knows, because the connection broke after
the request went out. The third is never sent again on its own: a missing
workout is easy to notice and repeat, a doubled one is not.
"""

import datetime as dt
import fcntl
import getpass
import hashlib
import http.client
import json
import os
import re
import ssl
import tempfile
import time
import urllib.error
import urllib.request
import warnings
from collections.abc import Callable
from contextlib import contextmanager, suppress
from dataclasses import dataclass
from pathlib import Path
from urllib.parse import quote, unquote, urlsplit

from . import settings

SECRET_ENV = "EXERCISE_COACH_MATTERMOST_TOKEN"
DEFAULT_COUNTDOWN = 8
MAX_COUNTDOWN = 60
TIMEOUT = 8.0
MAX_REPLY = 1 << 20
# A send still marked as running after this belongs to a process that died.
SEND_EXPIRES = 300

_LOCAL_HOSTS = ("localhost", "127.0.0.1", "::1")
_TOKEN_RE = re.compile(r"[A-Za-z0-9._~+/=-]+")
_WEBHOOK_RE = re.compile(r"https?://[A-Za-z0-9.:\[\]_-]+/[A-Za-z0-9._~/-]*hooks/[A-Za-z0-9_-]+")


@dataclass(frozen=True)
class MattermostConfig:
    """Where to post. Deliberately without the secret."""

    url: str
    team: str
    channel: str
    channel_id: str = ""  # empty with a webhook, which needs only the name
    auto_post: bool = False
    countdown_seconds: int = DEFAULT_COUNTDOWN


@dataclass(frozen=True)
class PostResult:
    ok: bool
    error: str = ""  # one line for the screen
    permalink: str = ""
    ambiguous: bool = False  # may have arrived: do not send again unasked
    status: int | None = None  # HTTP status, when there was an answer


# ---------------------------------------------------------------------------
# Config and secret
# ---------------------------------------------------------------------------

def load_config() -> MattermostConfig | None:
    """The [mattermost] table, or None when posting is not set up.

    Posting by itself needs an explicit auto_post = true. A missing secret or
    a bad address is not hidden as "not set up": post() reports it."""
    table = settings.load_data().get("mattermost")
    if not isinstance(table, dict):
        return None

    def text(key: str) -> str:
        value = table.get(key)
        return value.strip() if isinstance(value, str) else ""

    url, team, channel = text("url").rstrip("/"), text("team"), text("channel")
    if not url or not channel:
        return None
    # The id is what decides where a post goes. After an edit by hand of the
    # names beside it, it would still be that of the old channel.
    looked_up = text("channel_id_for") in ("", f"{team}/{channel}")
    countdown = table.get("countdown_seconds")
    if not isinstance(countdown, int) or isinstance(countdown, bool):
        countdown = DEFAULT_COUNTDOWN
    return MattermostConfig(
        url=url, team=team, channel=channel, channel_id=text("channel_id") if looked_up else "",
        auto_post=table.get("auto_post") is True,
        countdown_seconds=min(max(countdown, 0), MAX_COUNTDOWN),
    )


def _save_config(config: MattermostConfig) -> bool:
    table = settings.load_data().get("mattermost")
    known = dict(table) if isinstance(table, dict) else {}
    settings.save_data({"mattermost": {
        **known, **vars(config), "channel_id_for": f"{config.team}/{config.channel}",
    }})
    return load_config() == config  # save_data is silent about a failure


def secret_file() -> Path:
    return settings.config_file().with_name("mattermost_token")


def _usable_secret(raw: str) -> str:
    """The token or webhook URL, or "" for anything that is neither. A stray
    line break would otherwise surface in an http.client error, quoted."""
    secret = raw.strip()
    pattern = _WEBHOOK_RE if _is_webhook(secret) else _TOKEN_RE
    return secret if pattern.fullmatch(secret) else ""


def _is_webhook(secret: str) -> bool:
    return "://" in secret


def _load_secret(url: str) -> str:
    """The secret for the server at `url`. The file has it on its first line
    and, on the second, the server it was saved for: no other one gets it."""
    from_env = os.environ.get(SECRET_ENV, "").strip()
    if from_env:
        return _usable_secret(from_env)
    try:
        secret, *server = secret_file().read_text(encoding="utf-8").split("\n")[:2]
    except (OSError, ValueError):
        return ""
    return _usable_secret(secret) if "".join(server).strip() in ("", url) else ""


def _save_all(config: MattermostConfig, secret: str) -> None:
    """Save the secret and the config, or neither: the old address must not be
    left with the new secret. An empty secret is not saved."""
    path = secret_file()
    try:
        before = path.read_text(encoding="utf-8")
    except (OSError, ValueError):
        before = ""
    if secret:
        try:
            _write_private(path, f"{secret}\n{config.url}\n")
        except OSError:
            raise _SetupError(f"Could not write {path}") from None
    if _save_config(config):
        return
    if secret:
        with suppress(OSError):
            if before:
                _write_private(path, before)
            else:
                path.unlink()
    raise _SetupError(f"Could not write {settings.config_file()}")


def _write_private(path: Path, text: str) -> None:
    """Replace `path` with a file only its owner can read. mkstemp creates it
    that way, so the text is never on disk with wider permissions."""
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp = tempfile.mkstemp(dir=path.parent, prefix=f".{path.name}.")
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            f.write(text)
        os.replace(tmp, path)
    except BaseException:
        Path(tmp).unlink(missing_ok=True)
        raise


# ---------------------------------------------------------------------------
# HTTP
# ---------------------------------------------------------------------------

class _NoRedirect(urllib.request.HTTPRedirectHandler):
    """Following a redirect would carry the token to wherever it points, and
    turn a POST into a GET. Every 3xx is an error instead."""

    def redirect_request(self, *_args):
        return None


@dataclass(frozen=True)
class _Reply:
    status: int | None = None
    body: bytes | None = b""  # None: the answer broke off
    error: str = ""  # no usable answer, and why
    maybe_sent: bool = False


def host_of(url: str) -> str:
    """The server in `url`, "" when it cannot be made out."""
    try:
        return urlsplit(url).hostname or ""
    except ValueError:
        return ""


def _address_error(url: str) -> str:
    """Why nothing secret may be sent to `url`; "" when it is fine."""
    try:
        parts = urlsplit(url)
        host, _port = parts.hostname, parts.port
    except ValueError:
        return "The Mattermost address is not valid"
    if not host or "@" in parts.netloc or not re.fullmatch(r"[A-Za-z0-9.:_-]+", host):
        return "The Mattermost address is not valid"
    if parts.scheme == "https" or (parts.scheme == "http" and host in _LOCAL_HOSTS):
        return ""
    return "The Mattermost address must start with https://"


def _call(method: str, url: str, *, token: str = "", payload: dict | None = None) -> _Reply:
    """One request. Never raises, and never quotes the URL or the token."""
    problem = _address_error(url)
    if problem:
        return _Reply(error=problem)
    host = host_of(url)
    handlers: list = [_NoRedirect]
    if host in _LOCAL_HOSTS:
        handlers.append(urllib.request.ProxyHandler({}))
    data = None if payload is None else json.dumps(payload).encode("ascii")
    try:
        request = urllib.request.Request(url, data=data, method=method, headers={
            "Accept": "application/json",
            "Content-Type": "application/json",
            "User-Agent": "exercise-coach",
        })
        if token:
            request.add_unredirected_header("Authorization", f"Bearer {token}")
        with urllib.request.build_opener(*handlers).open(request, timeout=TIMEOUT) as answer:
            return _Reply(answer.status, _read_body(answer))
    except urllib.error.HTTPError as e:
        with e:
            if 300 <= e.code < 400:
                return _Reply(e.code, error=_redirect_error(host, e.headers))
            return _Reply(e.code, _read_body(e))
    except urllib.error.URLError as e:
        # urllib wraps only errors from connecting and from sending the
        # request, so the server never had all of it.
        if isinstance(e.reason, ssl.SSLCertVerificationError):
            return _Reply(error=f"{host} has a certificate this computer does not trust")
        return _Reply(error=f"Could not reach {host}")
    except (http.client.InvalidURL, ValueError):
        return _Reply(error="The Mattermost address is not valid")
    except (OSError, http.client.HTTPException):
        return _Reply(error=f"No answer from {host}. Check the channel", maybe_sent=True)


def _read_body(answer) -> bytes | None:
    try:
        body = answer.read(MAX_REPLY)
    except (OSError, http.client.HTTPException):
        return None
    # read(n) returns a cut-off body without complaint; what is still owed
    # of the Content-Length is the only sign.
    return None if answer.length else body


def _redirect_error(host: str, headers) -> str:
    target = host_of(headers.get("Location") or "")
    if target and target != host and re.fullmatch(r"[A-Za-z0-9.-]+", target):
        return f"{host} points to {target}. Set up with that address"
    return f"{host} redirects. Set up with the address the browser shows"


def _json_object(body: bytes | None) -> dict:
    try:
        value = json.loads(body or b"")
    except (ValueError, RecursionError):
        return {}
    return value if isinstance(value, dict) else {}


# ---------------------------------------------------------------------------
# Posting
# ---------------------------------------------------------------------------

def _pending_id(post_id: str, text: str) -> str:
    """What Mattermost uses for a short while to recognise a repeat. The same
    text under the same id gives the same value; an edited workout gives a
    new one, or the server would answer with the old post and drop the edit."""
    return hashlib.sha256(f"{post_id}\n{text}".encode("utf-8", "replace")).hexdigest()[:32]


def _refusal(reply: _Reply, config: MattermostConfig, *, webhook: bool) -> PostResult:
    """The result for an answer that is not a success."""
    host, status = host_of(config.url), reply.status
    if reply.error:
        return PostResult(False, reply.error, ambiguous=reply.maybe_sent, status=status)
    unclear = PostResult(False, f"No clear answer from {host}. Check the channel",
                         ambiguous=True, status=status)
    if status < 300 and reply.body is None:
        return unclear
    if status >= 500:
        # Mattermost reports its own errors as JSON. Any other 5xx is a proxy
        # that lost track of the request, except 503, which never passed it
        # on. The deduplicate errors mean the first try is still under way.
        error_id = str(_json_object(reply.body).get("id") or "")
        own = bool(error_id) and "deduplicate" not in error_id
        if own or (status == 503 and not error_id):
            return PostResult(False, f"{host} has a problem (HTTP {status})", status=status)
        return unclear
    if webhook and status in (400, 401, 403, 404):
        error = f"The webhook was not accepted for #{config.channel} (HTTP {status})"
    elif status == 401:
        error = "The Mattermost token was not accepted"
    elif status == 403:
        error = f"This account may not post in #{config.channel}"
    elif status == 404:
        error = f"#{config.channel} was not found"
    elif status < 300:
        error = f"{host} did not answer like Mattermost"
    else:
        error = f"{host} refused the message (HTTP {status})"
    return PostResult(False, error, status=status)


def _send(config: MattermostConfig, text: str, post_id: str, secret: str) -> PostResult:
    try:
        return _request_post(config, text, post_id, secret)
    except Exception:  # not quoted: it may contain the secret
        return PostResult(False, "Something went wrong while posting", ambiguous=True)


def _request_post(config: MattermostConfig, text: str, post_id: str, secret: str) -> PostResult:
    if not secret:
        return PostResult(False, "No usable Mattermost token. Set it up again")
    if _is_webhook(secret):
        reply = _call("POST", secret, payload={"text": text, "channel": config.channel})
        if reply.status == 200 and (reply.body or b"").strip() == b"ok":
            return PostResult(True, status=200)
        return _refusal(reply, config, webhook=True)

    if not config.channel_id:
        return PostResult(False, f"No channel id for #{config.channel}. Set it up again")
    reply = _call("POST", f"{config.url}/api/v4/posts", token=secret, payload={
        "channel_id": config.channel_id,
        "message": text,
        "pending_post_id": _pending_id(post_id, text),
    })
    created = _json_object(reply.body).get("id") if reply.status in (200, 201) else None
    if created or reply.status == 201:
        link = f"{config.url}/{quote(config.team, safe='')}/pl/{created}"
        known = config.team and isinstance(created, str) and created.isalnum()
        return PostResult(True, permalink=link if known else "", status=reply.status)
    return _refusal(reply, config, webhook=False)


def post(config: MattermostConfig, text: str, *, post_id: str) -> PostResult:
    """Post `text` as it is. Never raises; can block for some seconds, so
    call it off the UI thread.

    `post_id` names the workout and stays the same for every attempt, also
    after an edit. On a definite failure call queue_failed; on an ambiguous
    one do not. If the workout was already queued, success takes it out."""
    entry = _claim(post_id)
    result = _send(config, text, post_id, _load_secret(config.url))
    if entry:
        _settle(entry, result)
    return result


# ---------------------------------------------------------------------------
# Outbox
# ---------------------------------------------------------------------------
# Entries are {"id", "text", "state", "at", "day", "pid"}. "waiting" may be sent.
# "sending" is written before the request goes out, so a crash or a second coach
# in another terminal cannot send it twice. "unsure" may have arrived.

def outbox_file() -> Path:
    # Lazy import: state.py's DATA_DIR is patched in tests, read it live.
    from . import state
    return state.DATA_DIR / "mattermost_outbox.json"


def _read_outbox() -> list[dict]:
    try:
        entries = json.loads(outbox_file().read_text(encoding="utf-8"))
    except (OSError, ValueError, RecursionError):
        return []
    if not isinstance(entries, list):
        return []
    return [
        e for e in entries
        if isinstance(e, dict) and isinstance(e.get("id"), str) and isinstance(e.get("text"), str)
        and e.get("state") in ("waiting", "sending", "unsure")
        and isinstance(e.get("at"), (int, float))
    ]


@contextmanager
def _outbox():
    """The entries, locked against other threads and processes. Changes to
    the list are written back on the way out; raises OSError if they cannot."""
    path = outbox_file()
    path.parent.mkdir(parents=True, exist_ok=True)
    with open(path.with_suffix(".lock"), "w") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        entries = _read_outbox()
        before = json.dumps(entries)
        yield entries
        if json.dumps(entries) != before:
            _write_private(path, json.dumps(entries, indent=2))


def queue_failed(text: str, post_id: str, day: str = "") -> bool:
    """Keep a workout that was definitely not posted, for flush_outbox. The
    same id again replaces its text. `day` is the ISO date it was done on, by
    default today. False when it could not be written."""
    return _queue(text, post_id, day, "waiting")


def queue_unsure(text: str, post_id: str, day: str = "") -> bool:
    """Keep a workout that may or may not have been posted, for take_unsure."""
    return _queue(text, post_id, day, "unsure")


def _queue(text: str, post_id: str, day: str, state: str) -> bool:
    try:
        with _outbox() as entries:
            before = next((e.get("day") for e in entries if e["id"] == post_id), None)
            _put(entries, {
                "id": post_id, "text": text, "state": state, "at": time.time(),
                "day": before or day or dt.date.today().isoformat(),
            })
    except OSError:
        return False
    return True


def is_queued(post_id: str) -> bool:
    return any(entry["id"] == post_id for entry in _read_outbox())


def is_waiting(post_id: str) -> bool:
    """Is it queued, and certain not to have been posted?"""
    return any(e["id"] == post_id and e["state"] == "waiting" for e in _read_outbox())


def being_sent() -> bool:
    """Is a queued workout on its way right now?"""
    return any(e["state"] == "sending" for e in _read_outbox())


def _put(entries: list[dict], entry: dict) -> None:
    for i, old in enumerate(entries):
        if old["id"] == entry["id"]:
            entries[i] = entry
            return
    entries.append(entry)


def _claim(post_id: str, *, only_waiting: bool = False) -> dict | None:
    """Mark an entry as being sent. None when it is not there to be sent, or
    when that could not be written down."""
    if not outbox_file().exists():
        return None
    try:
        with _outbox() as entries:
            for entry in entries:
                if entry["id"] == post_id and (not only_waiting or entry["state"] == "waiting"):
                    entry.update(state="sending", at=time.time(), pid=os.getpid())
                    return dict(entry)
    except OSError:
        pass
    return None


def _settle(entry: dict, result: PostResult) -> None:
    try:
        with _outbox() as entries:
            if result.ok:
                entries[:] = [e for e in entries if e["id"] != entry["id"]]
            else:
                _put(entries, {**entry, "state": "unsure" if result.ambiguous else "waiting"})
    except OSError:
        pass  # stays "sending", which is never sent again unasked


def dated(text: str, iso_day: str | None) -> str:
    """The text, under the day it is from when that is not today: the channel
    would show it as today's workout otherwise."""
    try:
        day = dt.date.fromisoformat(iso_day)
    except (TypeError, ValueError):
        return text
    return text if day == dt.date.today() else f"{day:%a} {day.day} {day:%b}\n{text}"


def flush_outbox(config: MattermostConfig) -> tuple[int, int]:
    """Send the workouts queued earlier, oldest first: (sent, still waiting).

    Stops at the first failure that would hit the others too, so an
    unreachable server costs one timeout. One whose fate is unknown is in
    neither number; take_unsure has it. Blocks like post()."""
    sent = 0
    secret = _load_secret(config.url)
    for post_id in [e["id"] for e in _read_outbox() if e["state"] == "waiting"]:
        entry = _claim(post_id, only_waiting=True)
        if entry is None:
            continue
        result = _send(config, dated(entry["text"], entry.get("day")), post_id, secret)
        _settle(entry, result)
        sent += result.ok
        if not result.ok and result.status not in (400, 413):
            break
    return sent, sum(e["state"] == "waiting" for e in _read_outbox())


def _is_running(pid: object) -> bool:
    if not isinstance(pid, int) or pid <= 0:
        return True  # an entry from before they were noted
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except (OSError, OverflowError):
        pass
    return True


def take_unsure(
    now: float | None = None, *, show: Callable[[list[str]], None] = lambda _texts: None,
) -> list[str]:
    """The queued workouts that may or may not have been posted, for the user
    to check and repeat. They leave the outbox once `show` has shown them; if
    it raises OSError, for the terminal is gone, they stay for another time."""
    now = time.time() if now is None else now

    def unsure(entry: dict) -> bool:
        return entry["state"] == "unsure" or (
            entry["state"] == "sending"
            and (now - entry["at"] > SEND_EXPIRES or not _is_running(entry.get("pid")))
        )

    if not outbox_file().exists():
        return []
    try:
        with _outbox() as entries:
            taken = [dated(e["text"], e.get("day")) for e in entries if unsure(e)]
            if taken:
                show(taken)
            entries[:] = [e for e in entries if not unsure(e)]
        return taken
    except OSError:
        return []


# ---------------------------------------------------------------------------
# Setup
# ---------------------------------------------------------------------------

class _SetupError(Exception):
    """Carries a message for the user, never the secret."""


def parse_channel_link(link: str) -> tuple[str, str, str]:
    """(server url, team, channel) from https://host/team/channels/name.

    Raises ValueError with a message for the user. Servers that live under a
    path (https://host/chat/team/channels/name) work too."""
    link = link.strip().strip("<>\"'")
    if "://" not in link:
        link = f"https://{link}"
    problem = _address_error(link)
    if problem:
        raise ValueError(problem)
    parts = urlsplit(link)
    segments = [unquote(s) for s in parts.path.split("/") if s]
    at = segments.index("channels", 1) if "channels" in segments[1:] else 0
    names = segments[at - 1:at + 2:2] if at else []
    if len(names) < 2 or not all(re.fullmatch(r"[\w.-]+", name) for name in names):
        raise ValueError("That is not a channel link. It looks like "
                         "https://chat.example.com/team/channels/training")
    base = "".join(f"/{quote(s, safe='')}" for s in segments[:at - 1])
    return f"{parts.scheme}://{parts.netloc.lower()}{base}", names[0], names[1]


def _printable(value) -> str:
    """Server text without anything that could steer the terminal."""
    return "".join(ch for ch in str(value or "") if ch.isprintable())[:64]


def _look_up(url: str, path: str, token: str) -> tuple[int, dict]:
    reply = _call("GET", f"{url}/api/v4/{path}", token=token)
    if reply.error:
        raise _SetupError(f"No answer from {host_of(url)}" if reply.maybe_sent else reply.error)
    found = _json_object(reply.body)
    if reply.status == 200 and not found.keys() & {"id", "user_id"}:
        raise _SetupError(f"{host_of(url)} did not answer like Mattermost")
    return reply.status, found


def _check_token(url: str, team: str, channel: str, token: str, say) -> str:
    """Look up the user and the channel. Returns the channel id."""
    status, user = _look_up(url, "users/me", token)
    if status == 401:
        raise _SetupError("The server did not accept that token")
    if status != 200:
        raise _SetupError(f"{host_of(url)} could not look up the account (HTTP {status})")
    status, found = _look_up(
        url, f"teams/name/{quote(team, safe='')}/channels/name/{quote(channel, safe='')}", token)
    name = _printable(user.get("username"))
    if status in (403, 404):
        raise _SetupError(f"{name} cannot see #{channel} in team {team}")
    channel_id = found.get("id")
    if status != 200 or not isinstance(channel_id, str) or not channel_id.isalnum():
        raise _SetupError(f"{host_of(url)} could not look up the channel (HTTP {status})")
    if found.get("delete_at"):
        raise _SetupError(f"#{channel} is archived")
    say(f"Signed in as {name}. Found #{channel}.")
    status, _member = _look_up(url, f"channels/{channel_id}/members/me", token)
    if status in (403, 404):
        say(f"Note: {name} is not a member of #{channel}. Posting may fail until it joins.")
    return channel_id


def _check_webhook(config: MattermostConfig, webhook: str, ask, say) -> None:
    """A webhook answers nothing but posts, so checking it takes one."""
    ours, theirs = urlsplit(config.url), urlsplit(webhook)
    if (theirs.scheme, theirs.netloc.lower()) != (ours.scheme, ours.netloc):
        raise _SetupError(f"That webhook does not belong to {host_of(config.url)}")
    if not _yes(ask(f"Send a test message to #{config.channel} now? (Y/n) ")):
        return
    result = _send(config, "Exercise coach is connected.", "setup", webhook)
    if not result.ok:
        raise _SetupError(result.error)
    say(f"Test message sent to #{config.channel}.")


def _yes(answer: str) -> bool:
    return answer.strip().lower() in ("", "y", "yes")


def _hidden_input(prompt: str) -> str:
    """getpass, but refusing where it would fall back to a visible prompt."""
    with warnings.catch_warnings():
        warnings.simplefilter("error", getpass.GetPassWarning)
        try:
            return getpass.getpass(prompt)
        except getpass.GetPassWarning:
            raise _SetupError(
                f"This terminal would show the token. Put it in {SECRET_ENV} instead") from None


def _ask_channel(ask, say) -> tuple[str, str, str] | None:
    while True:
        link = ask("Channel link, copied from the browser: ")
        if not link.strip():
            return None
        try:
            return parse_channel_link(link)
        except ValueError as e:
            say(f"{e}.")


def _ask_secret(ask_secret, say, saved: str) -> str:
    """A usable token or webhook URL; "" when the user gives up."""
    hint = " (Enter keeps the saved one)" if saved else ""
    while True:
        raw = ask_secret(f"Access token or incoming webhook URL, hidden while you paste{hint}: ")
        if not raw.strip():
            return saved
        secret = _usable_secret(raw)
        if secret and not (_is_webhook(secret) and _address_error(secret)):
            return secret
        say("That is neither an access token nor an https webhook URL.")


def _set_up(ask, ask_secret, say) -> int:
    say("Post finished workouts to a Mattermost channel. Enter on an empty line stops.")
    target = _ask_channel(ask, say)
    if target is None:
        say("Nothing changed.")
        return 1
    url, team, channel = target
    old = load_config()
    from_env = bool(os.environ.get(SECRET_ENV, "").strip())
    if from_env:
        secret = _load_secret(url)
        if not secret:
            raise _SetupError(f"{SECRET_ENV} holds neither a token nor a webhook URL")
        say("Using the token from the environment.")
    else:
        # A saved token is only ever offered to the server it was saved for.
        saved = _load_secret(url) if old and old.url == url else ""
        secret = _ask_secret(ask_secret, say, saved)
        if not secret:
            say("Nothing changed.")
            return 1

    countdown = old.countdown_seconds if old else DEFAULT_COUNTDOWN
    config = MattermostConfig(url, team, channel, countdown_seconds=countdown)
    channel_id = ""
    if _is_webhook(secret):
        _check_webhook(config, secret, ask, say)
    else:
        channel_id = _check_token(url, team, channel, secret, say)
    auto = _yes(ask("Post by itself when a workout is done? (Y/n) "))
    config = MattermostConfig(url, team, channel, channel_id, auto, countdown)

    _save_all(config, "" if from_env else secret)
    if not from_env:
        say(f"Token saved in {secret_file()}, readable only by you.")
    say(f"Done. Workouts go to #{channel}" + (
        f", {countdown} seconds after you finish." if auto else " when you ask for it."))
    return 0


def setup_interactive(*, ask=None, ask_secret=None, say=None) -> int:
    """Ask for the channel and the secret, check both, save. Returns an exit
    code. Nothing is written until every question is answered and checked."""
    say = say or print
    try:
        return _set_up(ask or input, ask_secret or _hidden_input, say)
    except _SetupError as e:
        say(f"{e}. Setup is not finished.")
        return 1
    except (EOFError, KeyboardInterrupt):
        say("\nStopped. Nothing changed.")
        return 130

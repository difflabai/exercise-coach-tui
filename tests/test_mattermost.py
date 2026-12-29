"""Tests for exercise_coach.mattermost against a stub server on 127.0.0.1."""

import datetime as dt
import getpass
import http.client
import json
import socket
import socketserver
import ssl
import stat
import threading
import urllib.error
import urllib.request
import warnings
from http.server import BaseHTTPRequestHandler

import pytest

from exercise_coach import mattermost as mm
from exercise_coach import settings, state

TOKEN = "s3cr3ttok3nabcdefghijklmno"
HOOK_KEY = "h00kk3yabcdefghijklmnopqrs"
CHANNEL_ID = "chan1chan1chan1chan1chan1c"
TEXT = "```\nGoblet Squat              3×10 | 40 lbs\n```"


# ---------------------------------------------------------------------------
# Stub server
# ---------------------------------------------------------------------------

class Stub:
    """Answers by (method, path). An answer is (status, body, headers), where
    body is a dict, bytes, or a function of the handler that does it all."""

    def __init__(self):
        self.requests = []
        self.answers = {}
        self.release = threading.Event()
        stub = self

        class Handler(BaseHTTPRequestHandler):
            def handle_any(self):
                raw = self.rfile.read(int(self.headers.get("Content-Length") or 0))
                stub.requests.append({
                    "method": self.command, "path": self.path, "headers": dict(self.headers),
                    "json": json.loads(raw) if raw else None,
                })
                status, body, headers = stub.answers.get(
                    (self.command, self.path), (404, {"id": "not_found"}, {}))
                if callable(body):
                    body(self)
                    return
                data = body if isinstance(body, bytes) else json.dumps(body).encode()
                self.send_response(status)
                for name, value in headers.items():
                    self.send_header(name, value)
                self.send_header("Content-Length", str(len(data)))
                self.end_headers()
                self.wfile.write(data)

            do_GET = do_POST = handle_any

            def log_message(self, *_args):
                pass

        class Server(socketserver.ThreadingTCPServer):
            daemon_threads = True
            allow_reuse_address = True

            def handle_error(self, *_args):
                pass  # the client hanging up is part of some tests

        self.server = Server(("127.0.0.1", 0), Handler)
        self.url = f"http://127.0.0.1:{self.server.server_address[1]}"
        self.thread = threading.Thread(target=self.server.serve_forever, args=(0.005,), daemon=True)
        self.thread.start()

    def answer(self, method, path, status, body=b"", headers=None):
        self.answers[(method, path)] = (status, body, headers or {})

    def accept_posts(self):
        self.answer("POST", "/api/v4/posts", 201, {"id": "post1"})

    def posts(self):
        return [r["json"] for r in self.requests if r["path"] == "/api/v4/posts"]

    def close(self):
        self.release.set()
        self.server.shutdown()
        self.server.server_close()


@pytest.fixture
def stub():
    server = Stub()
    yield server
    server.close()


@pytest.fixture(autouse=True)
def clean_env(monkeypatch):
    for var in (mm.SECRET_ENV, "http_proxy", "https_proxy", "HTTP_PROXY", "HTTPS_PROXY", "all_proxy"):
        monkeypatch.delenv(var, raising=False)
    monkeypatch.setattr(mm, "TIMEOUT", 2.0)


@pytest.fixture
def token(monkeypatch):
    monkeypatch.setenv(mm.SECRET_ENV, TOKEN)


def make_config(url, **extra):
    return mm.MattermostConfig(url=url, team="fitness", channel="training",
                               channel_id=CHANNEL_ID, **extra)


def outbox_states():
    return [(e["id"], e["state"]) for e in mm._read_outbox()]


def dead_url():
    """An address on this machine where nothing listens."""
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return f"http://127.0.0.1:{s.getsockname()[1]}"


# ---------------------------------------------------------------------------
# Config
# ---------------------------------------------------------------------------

class TestLoadConfig:
    def test_nothing_configured(self):
        assert mm.load_config() is None

    @pytest.mark.parametrize("table", [
        "a string", 3, {}, {"url": "https://chat.example.com"}, {"channel": "training"},
        {"url": 5, "channel": "training"},
    ])
    def test_unusable_table_is_not_set_up(self, table):
        settings.save_data({"mattermost": table})
        assert mm.load_config() is None

    def test_full_table(self):
        settings.save_data({"mattermost": {
            "url": "https://chat.example.com/", "team": "fitness", "channel": "training",
            "channel_id": CHANNEL_ID, "auto_post": True, "countdown_seconds": 12,
        }})
        assert mm.load_config() == mm.MattermostConfig(
            "https://chat.example.com", "fitness", "training", CHANNEL_ID, True, 12)

    @pytest.mark.parametrize("edit", [{"channel": "elsewhere"}, {"team": "elsewhere"}])
    def test_the_channel_id_goes_with_the_names_it_was_looked_up_for(self, stub, token, edit):
        """Posts went on to the old channel after an edit of config.toml."""
        mm._save_config(make_config(stub.url))
        assert mm.load_config().channel_id == CHANNEL_ID
        settings.save_data({"mattermost": {**settings.load_data()["mattermost"], **edit}})
        config = mm.load_config()
        assert config.channel_id == ""
        result = mm.post(config, TEXT, post_id="w1")
        assert not result.ok and not result.ambiguous
        assert f"#{config.channel}" in result.error
        assert stub.requests == []

    @pytest.mark.parametrize("value", ["yes", 1, None])
    def test_auto_post_needs_a_real_true(self, value):
        table = {"url": "https://chat.example.com", "channel": "training"}
        if value is not None:
            table["auto_post"] = value
        settings.save_data({"mattermost": table})
        assert mm.load_config().auto_post is False

    @pytest.mark.parametrize("value,expected", [
        (0, 0), (5, 5), (-3, 0), (9999, mm.MAX_COUNTDOWN),
        ("5", mm.DEFAULT_COUNTDOWN), (True, mm.DEFAULT_COUNTDOWN), (2.5, mm.DEFAULT_COUNTDOWN),
    ])
    def test_countdown_is_kept_sane(self, value, expected):
        settings.save_data({"mattermost": {
            "url": "https://chat.example.com", "channel": "training", "countdown_seconds": value}})
        assert mm.load_config().countdown_seconds == expected

    def test_saving_keeps_unknown_keys_and_other_settings(self):
        settings.save_data({"volume": 0.4, "mattermost": {"custom": "kept"}})
        assert mm._save_config(make_config("https://chat.example.com"))
        data = settings.load_data()
        assert data["volume"] == 0.4
        assert data["mattermost"]["custom"] == "kept"
        assert data["mattermost"]["channel_id"] == CHANNEL_ID


class TestSecret:
    def test_environment_wins_over_the_file(self, monkeypatch):
        mm._write_private(mm.secret_file(), "fromfile\n")
        assert mm._load_secret("https://chat.example.com") == "fromfile"
        monkeypatch.setenv(mm.SECRET_ENV, f" {TOKEN}\n")
        assert mm._load_secret("https://chat.example.com") == TOKEN

    def test_only_the_server_it_was_saved_for_gets_it(self, stub):
        mm._write_private(mm.secret_file(), f"{TOKEN}\nhttps://chat.example.com\n")
        assert mm._load_secret("https://chat.example.com") == TOKEN
        result = mm.post(make_config(stub.url), TEXT, post_id="w1")
        assert not result.ok and "token" in result.error
        assert stub.requests == []

    def test_file_sits_next_to_the_config(self):
        assert mm.secret_file().parent == settings.config_file().parent

    def test_file_is_private_even_when_it_replaces_an_open_one(self):
        path = mm.secret_file()
        path.parent.mkdir(parents=True)
        path.write_text("old")
        path.chmod(0o644)
        mm._write_private(path, TOKEN)
        assert stat.S_IMODE(path.stat().st_mode) == 0o600
        assert path.read_text() == TOKEN

    def test_file_is_private_before_it_holds_anything(self, monkeypatch):
        """Checked on the open temporary file, before the text goes in."""
        modes = []
        real = mm.os.fdopen

        def fdopen(fd, *args, **kwargs):
            modes.append(stat.S_IMODE(mm.os.fstat(fd).st_mode))
            return real(fd, *args, **kwargs)

        monkeypatch.setattr(mm.os, "fdopen", fdopen)
        old = mm.os.umask(0)
        try:
            mm._write_private(mm.secret_file(), TOKEN)
        finally:
            mm.os.umask(old)
        assert modes == [0o600]

    def test_failed_write_leaves_no_copy_behind(self, monkeypatch):
        def fail(*_args):
            raise OSError("disk full")

        monkeypatch.setattr(mm.os, "replace", fail)
        with pytest.raises(OSError):
            mm._write_private(mm.secret_file(), TOKEN)
        assert list(mm.secret_file().parent.iterdir()) == []

    @pytest.mark.parametrize("raw", ["two words", "line\r\nX-Evil: 1", "tök", "\x1b[31m",
                                     "https://chat.example.com/nothing", "ftp://x/hooks/a"])
    def test_malformed_secrets_are_never_used(self, monkeypatch, raw):
        monkeypatch.setenv(mm.SECRET_ENV, raw)
        assert mm._load_secret("https://chat.example.com") == ""

    def test_config_repr_and_file_do_not_hold_it(self, token):
        mm._save_config(make_config("https://chat.example.com"))
        assert TOKEN not in repr(mm.load_config())
        assert TOKEN not in settings.config_file().read_text()


# ---------------------------------------------------------------------------
# Posting with a token
# ---------------------------------------------------------------------------

class TestPost:
    def test_success(self, stub, token):
        stub.accept_posts()
        result = mm.post(make_config(stub.url), TEXT, post_id="w1")
        assert result == mm.PostResult(
            True, permalink=f"{stub.url}/fitness/pl/post1", status=201)
        [request] = stub.requests
        assert request["headers"]["Authorization"] == f"Bearer {TOKEN}"
        assert request["json"]["channel_id"] == CHANNEL_ID
        assert request["json"]["message"] == TEXT

    def test_pending_post_id_is_stable_for_a_repeat_and_new_after_an_edit(self, stub, token):
        stub.accept_posts()
        config = make_config(stub.url)
        for text, post_id in [(TEXT, "w1"), (TEXT, "w1"), (TEXT + "!", "w1"), (TEXT, "w2")]:
            mm.post(config, text, post_id=post_id)
        first, repeat, edited, other = (p["pending_post_id"] for p in stub.posts())
        assert first == repeat
        assert len({first, edited, other}) == 3

    def test_server_under_a_path(self, stub, token):
        stub.answer("POST", "/chat/api/v4/posts", 201, {"id": "post1"})
        result = mm.post(make_config(f"{stub.url}/chat"), TEXT, post_id="w1")
        assert result.permalink == f"{stub.url}/chat/fitness/pl/post1"

    @pytest.mark.parametrize("body", [b"", b"<html>", {"id": "../../evil"}, {"id": 4}, [1]])
    def test_created_with_a_strange_body_still_counts(self, stub, token, body):
        stub.answer("POST", "/api/v4/posts", 201, body)
        result = mm.post(make_config(stub.url), TEXT, post_id="w1")
        assert (result.ok, result.permalink) == (True, "")

    @pytest.mark.parametrize("status,words", [
        (400, "refused the message (HTTP 400)"),
        (401, "token was not accepted"),
        (403, "may not post in #training"),
        (404, "#training was not found"),
        (413, "refused the message (HTTP 413)"),
        (429, "refused the message (HTTP 429)"),
        (500, "has a problem (HTTP 500)"),
    ])
    def test_refusals_are_definite(self, stub, token, status, words):
        stub.answer("POST", "/api/v4/posts", status, {"id": "api.some.error", "message": "no"})
        result = mm.post(make_config(stub.url), TEXT, post_id="w1")
        assert not result.ok and not result.ambiguous
        assert words in result.error
        assert result.status == status

    @pytest.mark.parametrize("status,body,ambiguous", [
        (502, b"<html>Bad Gateway</html>", True),
        (504, b"<html>Gateway Timeout</html>", True),
        (500, b"", True),
        (503, b"<html>Service Unavailable</html>", False),
        (500, {"id": "api.post.deduplicate_create_post.pending"}, True),
    ])
    def test_a_proxy_that_lost_track_is_ambiguous(self, stub, token, status, body, ambiguous):
        stub.answer("POST", "/api/v4/posts", status, body)
        result = mm.post(make_config(stub.url), TEXT, post_id="w1")
        assert not result.ok
        assert result.ambiguous is ambiguous

    def test_login_page_instead_of_mattermost(self, stub, token):
        stub.answer("POST", "/api/v4/posts", 200, b"<html>Log in to the hotel wifi</html>")
        result = mm.post(make_config(stub.url), TEXT, post_id="w1")
        assert not result.ok and not result.ambiguous
        assert "did not answer like Mattermost" in result.error

    def test_connection_refused_is_definite(self, token):
        result = mm.post(make_config(dead_url()), TEXT, post_id="w1")
        assert result == mm.PostResult(False, "Could not reach 127.0.0.1")

    def test_timeout_after_sending_is_ambiguous(self, stub, token, monkeypatch):
        monkeypatch.setattr(mm, "TIMEOUT", 0.05)
        stub.answer("POST", "/api/v4/posts", 201, lambda _handler: stub.release.wait(5))
        result = mm.post(make_config(stub.url), TEXT, post_id="w1")
        assert not result.ok and result.ambiguous
        assert len(stub.posts()) == 1
        assert "Check the channel" in result.error

    def test_hang_up_after_sending_is_ambiguous(self, stub, token):
        stub.answer("POST", "/api/v4/posts", 201, lambda _handler: None)
        assert mm.post(make_config(stub.url), TEXT, post_id="w1").ambiguous

    def test_answer_that_breaks_off(self, stub, token):
        def cut(status):
            def body(handler):
                handler.send_response(status)
                handler.send_header("Content-Length", "500")
                handler.end_headers()
                handler.wfile.write(b'{"id"')
            return body

        stub.answer("POST", "/api/v4/posts", 0, cut(201))
        assert mm.post(make_config(stub.url), TEXT, post_id="w1").ok
        stub.answer("POST", "/api/v4/posts", 0, cut(200))
        assert mm.post(make_config(stub.url), TEXT, post_id="w1").ambiguous

    @pytest.mark.parametrize("reason,words", [
        (TimeoutError("timed out"), "Could not reach chat.example.com"),
        (socket.gaierror(-2, "Name or service not known"), "Could not reach chat.example.com"),
        (ssl.SSLCertVerificationError("self-signed"), "certificate this computer does not trust"),
    ])
    def test_failures_before_sending_are_definite(self, token, monkeypatch, reason, words):
        def fail(*_args, **_kwargs):
            raise urllib.error.URLError(reason)

        monkeypatch.setattr(urllib.request.OpenerDirector, "open", fail)
        result = mm.post(make_config("https://chat.example.com"), TEXT, post_id="w1")
        assert not result.ambiguous
        assert words in result.error

    def test_without_a_secret_nothing_is_sent(self, stub):
        result = mm.post(make_config(stub.url), TEXT, post_id="w1")
        assert not result.ok and "token" in result.error
        assert stub.requests == []

    def test_without_a_channel_id_nothing_is_sent(self, stub, token):
        result = mm.post(mm.MattermostConfig(stub.url, "fitness", "training"), TEXT, post_id="w1")
        assert not result.ok and "channel id" in result.error
        assert stub.requests == []


class TestWhereTheSecretGoes:
    @pytest.mark.parametrize("url", [
        "http://chat.example.com", "http://127.0.0.1.example.com", "ftp://localhost",
        "https://user:pw@chat.example.com", "https://", "chat.example.com", "https://[::1",
        "http://localhost:99999", "https://a b",
    ])
    def test_only_https_or_this_machine(self, token, monkeypatch, url):
        monkeypatch.setattr(urllib.request.OpenerDirector, "open",
                            lambda *_a, **_k: pytest.fail("a request went out"))
        result = mm.post(make_config(url), TEXT, post_id="w1")
        assert not result.ok and not result.ambiguous
        assert "address" in result.error

    @pytest.mark.parametrize("url", ["https://chat.example.com", "http://localhost:8065",
                                     "http://127.0.0.1", "http://[::1]:8065"])
    def test_good_addresses(self, url):
        assert mm._address_error(url) == ""

    @pytest.mark.parametrize("status", [301, 302, 303, 307, 308])
    def test_redirects_are_not_followed(self, stub, token, status):
        other = Stub()
        try:
            other.accept_posts()
            stub.answer("POST", "/api/v4/posts", status, b"",
                        {"Location": f"{other.url}/api/v4/posts"})
            result = mm.post(make_config(stub.url), TEXT, post_id="w1")
            assert not result.ok and not result.ambiguous
            assert "redirects" in result.error
            assert other.requests == []
            assert len(stub.requests) == 1
        finally:
            other.close()

    def test_redirect_to_another_host_names_it(self):
        headers = {"Location": "https://login.example.com/x?token=abc"}
        error = mm._redirect_error("chat.example.com", headers)
        assert error == "chat.example.com points to login.example.com. Set up with that address"
        assert "\x1b" not in mm._redirect_error("chat.example.com", {"Location": "https://\x1b[31m/"})

    def test_proxy_is_bypassed_for_this_machine(self, stub, token, monkeypatch):
        monkeypatch.setenv("http_proxy", dead_url())
        stub.accept_posts()
        assert mm.post(make_config(stub.url), TEXT, post_id="w1").ok

    @pytest.mark.parametrize("secret", [
        TOKEN, f"https://chat.example.com/hooks/{HOOK_KEY}"])
    @pytest.mark.parametrize("error", [
        ValueError(f"Invalid header value b'Bearer {TOKEN}'"),
        http.client.InvalidURL(f"/hooks/{HOOK_KEY} is bad"),
        http.client.BadStatusLine(HOOK_KEY + TOKEN),
        urllib.error.URLError(f"{TOKEN} {HOOK_KEY}"),
        OSError(f"{TOKEN} {HOOK_KEY}"),
    ])
    def test_errors_never_quote_it(self, monkeypatch, capsys, secret, error):
        monkeypatch.setenv(mm.SECRET_ENV, secret)

        def fail(*_args, **_kwargs):
            raise error

        monkeypatch.setattr(urllib.request.OpenerDirector, "open", fail)
        result = mm.post(make_config("https://chat.example.com"), TEXT, post_id="w1")
        shown = repr(result) + "".join(capsys.readouterr())
        assert result.error
        assert TOKEN not in shown and HOOK_KEY not in shown


# ---------------------------------------------------------------------------
# Posting with a webhook
# ---------------------------------------------------------------------------

class TestWebhook:
    @pytest.fixture
    def hook(self, stub, monkeypatch):
        monkeypatch.setenv(mm.SECRET_ENV, f"{stub.url}/hooks/{HOOK_KEY}")
        return f"/hooks/{HOOK_KEY}"

    def test_success(self, stub, hook):
        stub.answer("POST", hook, 200, b"ok")
        result = mm.post(mm.MattermostConfig(stub.url, "fitness", "training"), TEXT, post_id="w1")
        assert result == mm.PostResult(True, status=200)
        [request] = stub.requests
        assert request["json"] == {"text": TEXT, "channel": "training"}
        assert "Authorization" not in request["headers"]

    @pytest.mark.parametrize("status", [400, 403, 404])
    def test_refused(self, stub, hook, status):
        stub.answer("POST", hook, status, {"id": "web.incoming_webhook.invalid.app_error"})
        result = mm.post(make_config(stub.url), TEXT, post_id="w1")
        assert "webhook was not accepted" in result.error
        assert not result.ambiguous and HOOK_KEY not in repr(result)

    def test_page_that_is_not_mattermost(self, stub, hook):
        stub.answer("POST", hook, 200, b"<html>welcome</html>")
        result = mm.post(make_config(stub.url), TEXT, post_id="w1")
        assert not result.ok and not result.ambiguous


# ---------------------------------------------------------------------------
# Outbox
# ---------------------------------------------------------------------------

class TestOutbox:
    def test_empty_outbox_needs_no_network_and_no_files(self):
        assert mm.flush_outbox(make_config("https://chat.example.com")) == (0, 0)
        assert mm.take_unsure() == []
        assert not state.DATA_DIR.exists()

    def test_queued_workouts_are_sent_oldest_first(self, stub, token):
        stub.accept_posts()
        assert mm.queue_failed("first", "w1") and mm.queue_failed("second", "w2")
        assert mm.flush_outbox(make_config(stub.url)) == (2, 0)
        assert [p["message"] for p in stub.posts()] == ["first", "second"]
        assert mm.flush_outbox(make_config(stub.url)) == (0, 0)
        assert len(stub.posts()) == 2

    def test_one_sent_on_a_later_day_says_from_when_it_is(self, stub, token):
        stub.accept_posts()
        mm.queue_failed("today", "w1")
        mm.queue_failed("then", "w2")
        with mm._outbox() as entries:
            entries[1]["day"] = "2026-03-07"
            entries.append({**entries[0], "id": "w3", "text": "from an older version"})
            del entries[2]["day"]
        mm.flush_outbox(make_config(stub.url))
        assert [p["message"] for p in stub.posts()] == [
            "today", "Sat 7 Mar\nthen", "from an older version",
        ]

    def test_a_replaced_one_keeps_its_day(self):
        mm.queue_failed("done late", "w1", "2026-03-07")
        mm.queue_failed("corrected the day after", "w1")
        mm.queue_failed("another", "w2", "")
        assert [e["day"] for e in mm._read_outbox()] == [
            "2026-03-07", dt.date.today().isoformat(),
        ]

    def test_is_queued_until_it_is_sent(self, stub, token):
        stub.accept_posts()
        assert not mm.is_queued("w1")
        mm.queue_failed("text", "w1")
        assert mm.is_queued("w1")
        mm.flush_outbox(make_config(stub.url))
        assert not mm.is_queued("w1")

    def test_same_id_replaces_the_text(self):
        mm.queue_failed("before the edit", "w1")
        mm.queue_failed("after the edit", "w1")
        assert [e["text"] for e in mm._read_outbox()] == ["after the edit"]

    def test_unreachable_server_keeps_everything_after_one_try(self, token, monkeypatch):
        tries = []

        def refuse(*args):
            tries.append(args)
            return mm.PostResult(False, "Could not reach chat.example.com")

        monkeypatch.setattr(mm, "_send", refuse)
        for i in range(3):
            mm.queue_failed("text", f"w{i}")
        assert mm.flush_outbox(make_config("https://chat.example.com")) == (0, 3)
        assert len(tries) == 1
        assert {s for _, s in outbox_states()} == {"waiting"}

    def test_one_refused_message_does_not_block_the_next(self, stub, token, monkeypatch):
        stub.accept_posts()
        real = mm._send

        def send(config, text, post_id, secret):
            if text == "too long":
                return mm.PostResult(False, "refused", status=400)
            return real(config, text, post_id, secret)

        monkeypatch.setattr(mm, "_send", send)
        mm.queue_failed("too long", "w1")
        mm.queue_failed("fine", "w2")
        assert mm.flush_outbox(make_config(stub.url)) == (1, 1)
        assert outbox_states() == [("w1", "waiting")]

    def test_ambiguous_send_is_never_repeated(self, stub, token):
        stub.answer("POST", "/api/v4/posts", 504, b"")
        mm.queue_failed("maybe there", "w1")
        config = make_config(stub.url)
        assert mm.flush_outbox(config) == (0, 0)
        stub.accept_posts()
        assert mm.flush_outbox(config) == (0, 0)
        assert len(stub.posts()) == 1
        assert mm.take_unsure() == ["maybe there"]
        assert mm.take_unsure() == []

    def test_crash_while_sending_is_never_repeated(self, stub, token, monkeypatch):
        """The entry is marked on disk before the request goes out."""
        def crash(*_args):
            assert outbox_states() == [("w1", "sending")]
            raise KeyboardInterrupt

        mm.queue_failed("maybe there", "w1")
        config = make_config(stub.url)
        with monkeypatch.context() as patch, pytest.raises(KeyboardInterrupt):
            patch.setattr(mm, "_send", crash)
            mm.flush_outbox(config)

        stub.accept_posts()
        assert mm.flush_outbox(config) == (0, 0)
        assert stub.posts() == []
        began = mm._read_outbox()[0]["at"]
        assert mm.take_unsure(now=began + 1) == []  # may still be under way elsewhere
        assert mm.take_unsure(now=began + mm.SEND_EXPIRES + 1) == ["maybe there"]

    def test_a_send_of_a_dead_process_is_not_waited_for(self, monkeypatch):
        mm.queue_failed("maybe there", "w1")
        mm._claim("w1")
        assert mm.being_sent() and not mm.is_waiting("w1")

        def gone(_pid, _signal):
            raise ProcessLookupError

        monkeypatch.setattr(mm.os, "kill", gone)
        assert mm.take_unsure() == ["maybe there"]
        assert not mm.being_sent()

    def test_successful_retry_by_hand_leaves_the_outbox(self, stub, token):
        stub.accept_posts()
        mm.queue_failed(TEXT, "w1")
        config = make_config(stub.url)
        assert mm.post(config, TEXT, post_id="w1").ok
        assert mm.flush_outbox(config) == (0, 0)
        assert len(stub.posts()) == 1

    def test_failed_retry_by_hand_stays_queued(self, token):
        mm.queue_failed(TEXT, "w1")
        assert not mm.post(make_config(dead_url()), TEXT, post_id="w1").ok
        assert outbox_states() == [("w1", "waiting")]

    def test_two_coaches_flushing_at_once_send_once(self, stub, token):
        stub.accept_posts()
        for i in range(6):
            mm.queue_failed(f"workout {i}", f"w{i}")
        config = make_config(stub.url)
        results = []
        threads = [threading.Thread(target=lambda: results.append(mm.flush_outbox(config)))
                   for _ in range(4)]
        for t in threads:
            t.start()
        for t in threads:
            t.join()
        assert sorted(p["message"] for p in stub.posts()) == [f"workout {i}" for i in range(6)]
        assert sum(sent for sent, _left in results) == 6

    @pytest.mark.parametrize("content", [
        "", "{", "{}", "[" * 100_000, '[1, null, {"id": "w1"}, {"id": "w", "text": "t", "state": "odd", "at": 1}]'])
    def test_damaged_file_is_survived(self, token, content):
        state.DATA_DIR.mkdir(parents=True)
        mm.outbox_file().write_text(content)
        assert mm.flush_outbox(make_config("https://chat.example.com")) == (0, 0)
        assert mm.queue_failed("new", "w9")
        assert outbox_states() == [("w9", "waiting")]

    def test_unwritable_outbox(self, token, monkeypatch):
        """A send that cannot be marked first is not made at all."""
        mm.queue_failed("kept", "w1")

        def fail(*_args):
            raise OSError("read-only")

        monkeypatch.setattr(mm, "_write_private", fail)
        monkeypatch.setattr(mm, "_send", lambda *_a: pytest.fail("sent without a mark"))
        assert mm.queue_failed("new", "w2") is False
        assert mm.flush_outbox(make_config("https://chat.example.com")) == (0, 1)

    def test_an_unsure_one_is_there_until_it_was_shown(self):
        def closed(_texts):
            raise OSError(5, "Input/output error")

        assert mm.queue_unsure("maybe there", "w1", "2026-03-04")
        assert not mm.is_waiting("w1")
        assert mm.take_unsure(show=closed) == []
        shown = []
        expected = [mm.dated("maybe there", "2026-03-04")]
        assert mm.take_unsure(show=shown.extend) == expected
        assert (shown, mm.take_unsure(show=closed)) == (expected, [])

    def test_outbox_holds_no_secret(self, token):
        mm.queue_failed(TEXT, "w1")
        mm.post(make_config(dead_url()), TEXT, post_id="w1")
        assert TOKEN not in mm.outbox_file().read_text()


# ---------------------------------------------------------------------------
# Setup
# ---------------------------------------------------------------------------

@pytest.mark.parametrize(("url", "host"), [
    ("https://Chat.example.com:8443/tools", "chat.example.com"), ("https://[chat", ""), ("", ""),
])
def test_host_of_never_fails(url, host):
    assert mm.host_of(url) == host


class TestParseChannelLink:
    @pytest.mark.parametrize("link,expected", [
        ("https://chat.example.com/fitness/channels/training",
         ("https://chat.example.com", "fitness", "training")),
        ("  <https://Chat.Example.com:8443/fitness/channels/training/>  ",
         ("https://chat.example.com:8443", "fitness", "training")),
        ("chat.example.com/fitness/channels/training?x=1#y",
         ("https://chat.example.com", "fitness", "training")),
        ("https://example.com/tools/chat/fitness/channels/training",
         ("https://example.com/tools/chat", "fitness", "training")),
        ("https://chat.example.com/channels/channels/channels",
         ("https://chat.example.com", "channels", "channels")),
        ("http://localhost:8065/fitness/channels/training",
         ("http://localhost:8065", "fitness", "training")),
    ])
    def test_good_links(self, link, expected):
        assert mm.parse_channel_link(link) == expected

    @pytest.mark.parametrize("link,words", [
        ("https://chat.example.com", "not a channel link"),
        ("https://chat.example.com/fitness/messages/@sam", "not a channel link"),
        ("https://chat.example.com/fitness/pl/abc", "not a channel link"),
        ("https://chat.example.com/channels/training", "not a channel link"),
        ("https://chat.example.com/fitness/channels/", "not a channel link"),
        ("https://chat.example.com/fitness/channels/%1b%5b31m", "not a channel link"),
        ("http://chat.example.com/fitness/channels/training", "https://"),
        ("https://sam:pw@chat.example.com/fitness/channels/training", "not valid"),
        ("", "not valid"),
    ])
    def test_bad_links(self, link, words):
        with pytest.raises(ValueError, match=words):
            mm.parse_channel_link(link)


class Dialog:
    """Scripted answers for setup_interactive, and everything it printed."""

    def __init__(self, answers=(), secrets=()):
        self.answers, self.secrets = list(answers), list(secrets)
        self.shown = []

    def _next(self, queue, prompt):
        self.shown.append(prompt)
        if not queue:
            raise EOFError
        return queue.pop(0)

    def run(self):
        return mm.setup_interactive(
            ask=lambda prompt: self._next(self.answers, prompt),
            ask_secret=lambda prompt: self._next(self.secrets, prompt),
            say=self.shown.append,
        )

    @property
    def text(self):
        return "\n".join(self.shown)


class TestSetup:
    @pytest.fixture
    def server(self, stub):
        stub.answer("GET", "/api/v4/users/me", 200, {"id": "user1", "username": "sam"})
        stub.answer("GET", "/api/v4/teams/name/fitness/channels/name/training", 200,
                    {"id": CHANNEL_ID, "delete_at": 0})
        stub.answer("GET", f"/api/v4/channels/{CHANNEL_ID}/members/me", 200, {"user_id": "user1"})
        stub.link = f"{stub.url}/fitness/channels/training"
        return stub

    def assert_nothing_saved(self):
        assert mm.load_config() is None
        assert not mm.secret_file().exists()

    def test_token(self, server):
        dialog = Dialog([server.link, ""], [TOKEN])
        assert dialog.run() == 0
        assert mm.load_config() == make_config(server.url, auto_post=True)
        assert mm.secret_file().read_text() == f"{TOKEN}\n{server.url}\n"
        assert stat.S_IMODE(mm.secret_file().stat().st_mode) == 0o600
        assert "Signed in as sam. Found #training." in dialog.text
        assert "not a member" not in dialog.text
        assert TOKEN not in dialog.text + settings.config_file().read_text()
        assert {r["method"] for r in server.requests} == {"GET"}  # checking posts nothing

    def test_saved_setup_can_post(self, server):
        Dialog([server.link, "y"], [TOKEN]).run()
        server.accept_posts()
        assert mm.post(mm.load_config(), TEXT, post_id="w1").ok

    def test_declining_automatic_posting(self, server):
        dialog = Dialog([server.link, "n"], [TOKEN])
        assert dialog.run() == 0
        assert mm.load_config().auto_post is False
        assert "when you ask for it" in dialog.text

    def test_bad_link_and_bad_secret_are_asked_again(self, server):
        dialog = Dialog(["nonsense", server.link, "y"], ["two words", TOKEN])
        assert dialog.run() == 0
        assert "not a channel link" in dialog.text
        assert "neither an access token" in dialog.text

    def test_token_from_the_environment_is_used_and_not_written(self, server, token):
        dialog = Dialog([server.link, "y"])
        assert dialog.run() == 0
        assert not mm.secret_file().exists()
        assert "from the environment" in dialog.text and TOKEN not in dialog.text

    def test_running_again_keeps_the_saved_token_and_countdown(self, server):
        Dialog([server.link, "y"], [TOKEN]).run()
        table = settings.load_data()["mattermost"]
        settings.save_data({"mattermost": {**table, "countdown_seconds": 20}})
        dialog = Dialog([server.link, "n"], [""])
        assert dialog.run() == 0
        assert "keeps the saved one" in dialog.text
        assert mm.load_config() == make_config(server.url, countdown_seconds=20)
        assert mm.secret_file().read_text() == f"{TOKEN}\n{server.url}\n"

    def test_saved_token_is_not_offered_to_another_server(self, server):
        mm._save_config(make_config("https://chat.example.com"))
        mm._write_private(mm.secret_file(), TOKEN)
        dialog = Dialog([server.link], [""])
        assert dialog.run() == 1
        assert "keeps the saved one" not in dialog.text
        assert server.requests == []

    @pytest.mark.parametrize("path,status,body,words", [
        ("/api/v4/users/me", 401, {"id": "x"}, "did not accept that token"),
        ("/api/v4/users/me", 200, b"<html>", "did not answer like Mattermost"),
        ("/api/v4/users/me", 500, {"id": "x"}, "HTTP 500"),
        ("/api/v4/teams/name/fitness/channels/name/training", 404, {"id": "x"},
         "sam cannot see #training"),
        ("/api/v4/teams/name/fitness/channels/name/training", 200,
         {"id": CHANNEL_ID, "delete_at": 5}, "archived"),
        ("/api/v4/teams/name/fitness/channels/name/training", 200, {"id": "../x"}, "channel"),
    ])
    def test_failed_check_saves_nothing(self, server, path, status, body, words):
        server.answer("GET", path, status, body)
        dialog = Dialog([server.link, "y"], [TOKEN])
        assert dialog.run() == 1
        assert words in dialog.text
        assert TOKEN not in dialog.text
        self.assert_nothing_saved()

    def test_unreachable_server_saves_nothing(self):
        dialog = Dialog([f"{dead_url()}/fitness/channels/training"], [TOKEN])
        assert dialog.run() == 1
        assert "Could not reach 127.0.0.1" in dialog.text
        self.assert_nothing_saved()

    def test_account_outside_the_channel_is_warned(self, server):
        server.answer("GET", f"/api/v4/channels/{CHANNEL_ID}/members/me", 404, {"id": "x"})
        dialog = Dialog([server.link, "y"], [TOKEN])
        assert dialog.run() == 0
        assert "sam is not a member of #training" in dialog.text

    def test_server_names_cannot_steer_the_terminal(self, server):
        server.answer("GET", "/api/v4/users/me", 200, {"id": "u", "username": "s\x1b[2Jam"})
        dialog = Dialog([server.link, "y"], [TOKEN])
        dialog.run()
        assert "\x1b" not in dialog.text

    @pytest.mark.parametrize("answers,secrets,code", [
        ([""], [], 1),       # empty link
        ([], [], 130),       # Ctrl-D at the link
        (["LINK"], [""], 1),  # empty token
        (["LINK"], [], 130),  # Ctrl-D at the token
        (["LINK"], [TOKEN], 130),  # Ctrl-D at the last question
    ])
    def test_giving_up_saves_nothing(self, server, answers, secrets, code):
        answers = [server.link if a == "LINK" else a for a in answers]
        assert Dialog(answers, secrets).run() == code
        self.assert_nothing_saved()

    def test_unwritable_config_is_reported(self, server, monkeypatch):
        monkeypatch.setattr(settings, "save_data", lambda updates: None)
        dialog = Dialog([server.link, "y"], [TOKEN])
        assert dialog.run() == 1
        assert "Could not write" in dialog.text
        assert "Token saved" not in dialog.text
        assert not mm.secret_file().exists()

    def test_unwritable_config_leaves_the_old_setup_as_it_was(self, server, monkeypatch):
        """The new token must not end up beside the old server's address."""
        mm._save_config(make_config("https://chat.example.com"))
        mm._write_private(mm.secret_file(), "oldtoken\nhttps://chat.example.com\n")
        monkeypatch.setattr(settings, "save_data", lambda updates: None)
        assert Dialog([server.link, "y"], [TOKEN]).run() == 1
        assert mm.load_config() == make_config("https://chat.example.com")
        assert mm._load_secret("https://chat.example.com") == "oldtoken"

    def test_webhook_with_test_message(self, server):
        server.answer("POST", f"/hooks/{HOOK_KEY}", 200, b"ok")
        dialog = Dialog([server.link, "y", "y"], [f"{server.url}/hooks/{HOOK_KEY}"])
        assert dialog.run() == 0
        assert [r["path"] for r in server.requests] == [f"/hooks/{HOOK_KEY}"]
        assert "Test message sent to #training" in dialog.text
        assert mm.load_config().channel_id == ""
        assert HOOK_KEY not in dialog.text + settings.config_file().read_text()
        assert HOOK_KEY in mm.secret_file().read_text()

    def test_webhook_test_message_can_be_declined(self, server):
        dialog = Dialog([server.link, "n", "y"], [f"{server.url}/hooks/{HOOK_KEY}"])
        assert dialog.run() == 0
        assert server.requests == []

    def test_refused_webhook_saves_nothing(self, server):
        server.answer("POST", f"/hooks/{HOOK_KEY}", 400, {"id": "x"})
        dialog = Dialog([server.link, "y", "y"], [f"{server.url}/hooks/{HOOK_KEY}"])
        assert dialog.run() == 1
        assert HOOK_KEY not in dialog.text
        self.assert_nothing_saved()

    def test_webhook_of_another_server_is_refused(self, server):
        dialog = Dialog([server.link, "y", "y"], [f"https://chat.example.com/hooks/{HOOK_KEY}"])
        assert dialog.run() == 1
        assert "does not belong to" in dialog.text
        self.assert_nothing_saved()

    def test_defaults_are_input_getpass_and_print(self, server, monkeypatch, capsys):
        answers = [server.link, "y"]
        monkeypatch.setattr("builtins.input", lambda prompt: answers.pop(0))
        monkeypatch.setattr(getpass, "getpass", lambda prompt: TOKEN)
        assert mm.setup_interactive() == 0
        shown = "".join(capsys.readouterr())
        assert "Found #training" in shown and TOKEN not in shown

    def test_terminal_that_would_show_the_token_is_refused(self, server, monkeypatch, capsys):
        def visible(prompt):
            warnings.warn("Password input may be echoed.", getpass.GetPassWarning, stacklevel=2)
            pytest.fail("the prompt was shown anyway")

        monkeypatch.setattr("builtins.input", lambda prompt: server.link)
        monkeypatch.setattr(getpass, "getpass", visible)
        assert mm.setup_interactive() == 1
        assert mm.SECRET_ENV in capsys.readouterr().out
        self.assert_nothing_saved()

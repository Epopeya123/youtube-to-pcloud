"""Tests for yt2pcloud, against the fake pCloud in mock_pcloud.py.

    python3 -m unittest discover -s yt2pcloud/tests -v

The share-script tests also need yt-dlp and ffmpeg; they are skipped without them.
Nothing here talks to the real pCloud or the real YouTube.
"""

import base64
import functools
import http.server
import json
import os
import re
import shutil
import signal
import struct
import subprocess
import sys
import tempfile
import threading
import time
import unittest
import urllib.parse

from mock_pcloud import EMAIL, NO_ANSWER, PASSWORD, TFA_CODE, MockPCloud, id3_frames, id3_picture, id3_text

HERE = os.path.dirname(os.path.abspath(__file__))
YT2PCLOUD = os.path.dirname(HERE)
PCLOUD_PY = os.path.join(YT2PCLOUD, "pcloud.py")
LOGIN = f"{EMAIL}\n{PASSWORD}\n"

sys.path.insert(0, YT2PCLOUD)
import pcloud  # noqa: E402  (only its pure helpers are called directly; commands run as a subprocess)


class FakeYouTube:
    """Stands in for YouTube's quick title lookup (oEmbed)."""

    def __init__(self):
        self.titles = {}  # video id -> title
        self.status = {}  # video id -> HTTP error to answer with (401: embedding switched off)
        self.asked = []
        fake = self

        class Handler(http.server.BaseHTTPRequestHandler):
            def log_message(self, *args):
                pass

            def do_GET(self):
                query = urllib.parse.parse_qs(urllib.parse.urlsplit(self.path).query)
                watch = urllib.parse.urlsplit((query.get("url") or [""])[0])
                video = (urllib.parse.parse_qs(watch.query).get("v") or [""])[0]
                fake.asked.append(video)
                if video in fake.status or video not in fake.titles:
                    self.send_error(fake.status.get(video, 404))
                    return
                body = json.dumps({"title": fake.titles[video], "author_name": "Somebody"}).encode()
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

        self.server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        threading.Thread(target=self.server.serve_forever, daemon=True).start()
        self.url = f"http://127.0.0.1:{self.server.server_address[1]}/oembed"

    def close(self):
        self.server.shutdown()
        self.server.server_close()


class Base(unittest.TestCase):
    account_region = "eu"
    tfa_type = None
    wrong_region_error = 2321

    def setUp(self):
        self.mock = MockPCloud(self.account_region, self.tfa_type, self.wrong_region_error)
        self.addCleanup(self.mock.close)
        self.youtube = FakeYouTube()
        self.addCleanup(self.youtube.close)
        self.tmp = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, self.tmp)
        self.config = os.path.join(self.tmp, "config", "pcloud.json")
        self.env = dict(os.environ,
                        YT2PCLOUD_CONFIG=self.config,
                        YT2PCLOUD_SCHEME="http",
                        YT2PCLOUD_HOSTS=f"{self.mock.hosts['eu']},{self.mock.hosts['us']}",
                        YT2PCLOUD_OEMBED=self.youtube.url,
                        YT2PCLOUD_PICK_DIRS=os.path.join(self.tmp, "nothing-here"),
                        HOME=self.tmp)
        self.env.pop("YT2PCLOUD_DEBUG", None)

    def run_cli(self, *args, stdin=""):
        # piped stdin: pcloud.py reads the password with input(), as it does for any script
        return subprocess.run([sys.executable, PCLOUD_PY, *args], input=stdin, text=True,
                              capture_output=True, env=self.env, timeout=60, start_new_session=True)

    def saved(self):
        with open(self.config) as f:
            return json.load(f)

    def song(self, name="Song.m4a", data=b"fake audio " * 100, folder=None):
        folder = folder or self.tmp
        os.makedirs(folder, exist_ok=True)
        path = os.path.join(folder, name)
        with open(path, "wb") as f:
            f.write(data)
        return path

    def logged_in(self):
        r = self.run_cli("login", stdin=LOGIN)
        self.assertEqual(r.returncode, 0, r.stderr)

    def calls_since(self, mark):
        return self.mock.calls[mark:]


class LoginTests(Base):
    def test_login_saves_token_and_host(self):
        r = self.run_cli("login", stdin=LOGIN)
        self.assertEqual(r.returncode, 0, r.stderr)
        saved = self.saved()
        self.assertEqual(saved["host"], self.mock.hosts["eu"])
        self.assertIn(saved["auth"], self.mock.tokens)
        with open(self.config) as f:
            self.assertNotIn(PASSWORD, f.read())
        if os.name == "posix":  # Windows has no owner-only file mode
            self.assertEqual(oct(os.stat(self.config).st_mode & 0o777), "0o600")
        # the password itself never went over the wire
        sent = json.dumps([p for _, _, p in self.mock.calls])
        self.assertNotIn(PASSWORD, sent)

    def test_signs_in_the_way_pclouds_own_app_does(self):
        # userinfo stopped taking the digest form (it answers "Log in required."), "login" still takes it
        self.logged_in()
        self.assertEqual(self.mock.sign_ins(), [("login", "digest")])
        sign_in = [p for _, m, p in self.mock.calls if m == "login"][0]
        self.assertEqual(sign_in["getauth"], "1")
        self.assertEqual(sign_in["deviceid"], self.saved()["deviceid"])
        # the token is asked to last as long as pCloud allows, used or not
        self.assertEqual(int(sign_in["authexpire"]), pcloud.TOKEN_LIFETIME)
        self.assertEqual(int(sign_in["authinactiveexpire"]), pcloud.TOKEN_IDLE_LIFETIME)

    def test_the_old_userinfo_sign_in_would_be_refused(self):
        # keeps the fake honest about what the real server does today
        digest = pcloud._password_digest(EMAIL, PASSWORD, "x")
        answer = self.mock.handle("eu", "userinfo", {"getauth": "1", "username": EMAIL, "digest": "x",
                                                     "passworddigest": digest}, None)
        self.assertEqual(answer["result"], 1000)

    def test_wrong_password(self):
        r = self.run_cli("login", stdin=f"{EMAIL}\nnope\n")
        self.assertEqual(r.returncode, 1)
        self.assertIn("did not accept that email and password", r.stderr)
        self.assertFalse(os.path.exists(self.config))
        # A "no" to the digest is checked once the way pCloud's website signs in, and only on the
        # server that pCloud named as this account's. More tries than that would risk a lock-out.
        self.assertEqual(self.mock.sign_ins(), [("login", "digest")] * 2 + [("login", "password")])
        self.assertEqual([region for region, m, _ in self.mock.calls if m == "login"], ["eu", "us", "eu"])
        self.assertNotIn("Traceback", r.stderr)

    def test_a_failed_sign_in_says_what_was_tried_without_secrets(self):
        r = self.run_cli("login", stdin=f"{EMAIL}\nnope-secret\n")
        self.assertIn("What was tried", r.stderr)
        self.assertIn("login (digest) -> 2000 Log in failed.", r.stderr)
        self.assertIn("characters long", r.stdout)
        self.assertNotIn("nope-secret", r.stdout + r.stderr)

    def test_wrong_password_then_the_right_one(self):
        # Enter = yes, show the password this time; Enter = keep the email
        r = self.run_cli("login", stdin=f"{EMAIL}\nnope\n\n\n{PASSWORD}\n")
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertIn("see the password while you type", r.stdout)
        self.assertIn("shown as you type", r.stdout)
        self.assertIn(self.saved()["auth"], self.mock.tokens)

    def test_three_wrong_tries_end_it(self):
        r = self.run_cli("login", stdin=f"{EMAIL}\nnope\n\n\nnope\nn\n\nnope\n")
        self.assertEqual(r.returncode, 1)
        self.assertIn("did not accept that email and password", r.stderr)
        self.assertEqual(r.stdout.count("pCloud email"), 3)
        # every typed password is tried once each way, on the account's own server: never more
        self.assertEqual([(region, way) for (region, m, _), (_, way) in
                          zip([c for c in self.mock.calls if c[1] == "login"], self.mock.sign_ins())],
                         [("eu", "digest"), ("us", "digest"), ("eu", "password")]
                         + [("eu", "digest"), ("eu", "password")] * 2)

    def test_the_right_password_after_a_wrong_one_is_tried_the_usual_way_first(self):
        # A "no" to a mistyped password says nothing about which way pCloud takes.
        r = self.run_cli("login", stdin=f"{EMAIL}\nnope\n\n\n{PASSWORD}\n")
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertEqual(self.mock.sign_ins()[-1], ("login", "digest"))
        self.assertEqual(self.saved()["signin"], "digest")
        sent = json.dumps([p for _, m, p in self.mock.calls if p.get("password") == PASSWORD])
        self.assertEqual(sent, "[]")  # the right password itself was never sent

    def test_the_right_password_gets_through_whichever_way_pcloud_takes(self):
        # ... also right after a typing slip, and also if pCloud takes only one of the two ways
        for only_way in ("digest", "password"):
            with self.subTest(only_way=only_way):
                self.mock.digest_login = only_way == "digest"
                self.mock.plain_login = only_way == "password"
                self.mock.calls.clear()
                if os.path.exists(self.config):
                    os.remove(self.config)
                r = self.run_cli("login", stdin=f"{EMAIL}\nnope\n\n\n{PASSWORD}\n")
                self.assertEqual(r.returncode, 0, r.stderr)
                self.assertEqual(self.saved()["signin"], only_way)

    def test_a_space_added_by_the_keyboard_is_left_out(self):
        r = self.run_cli("login", stdin=f"{EMAIL}\n {PASSWORD} \n")
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertEqual(self.mock.sign_ins(), [("login", "digest")])  # no try was spent on the space

    def test_one_letter_is_not_called_characters(self):
        r = self.run_cli("login", stdin=f"{EMAIL}\nx\n")
        self.assertIn("(what was typed is 1 character long).", r.stdout)

    def test_a_left_out_space_is_mentioned_when_the_password_is_refused(self):
        r = self.run_cli("login", stdin=f"{EMAIL}\nnope \n")
        self.assertIn("4 characters long; a space at its start or end was left out", r.stdout)
        self.assertEqual(len(self.mock.sign_ins()), 3)  # as for any wrong password: no extra tries

    def test_a_control_key_in_the_password_is_not_sent_to_pcloud(self):
        # CTRL left on in Termux's extra keys turns the next letter into a control character
        r = self.run_cli("login", stdin=f"{EMAIL}\ncorrect\x15 horse\n\n{PASSWORD}\n")
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertIn("If CTRL or ALT is lit", r.stdout)
        self.assertEqual(self.mock.sign_ins(), [("login", "digest")])

    def test_the_saved_email_is_offered_and_only_its_own_server_is_asked(self):
        self.logged_in()
        self.run_cli("logout")
        mark = len(self.mock.calls)
        r = self.run_cli("login", stdin=f"\n{PASSWORD}\n")
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertIn(f"Enter for {EMAIL}", r.stdout)
        mark = len(self.mock.calls)
        r = self.run_cli("login", stdin="\nnope\n")
        self.assertEqual(r.returncode, 1)
        self.assertEqual({region for region, _, _ in self.calls_since(mark)}, {"eu"})

    def test_an_email_typed_with_capitals_signs_in_all_the_same(self):
        # a phone keyboard likes to start with a capital; pCloud's proof of the password uses the small letters
        typed = EMAIL.capitalize()
        r = self.run_cli("login", stdin=f"{typed}\n{PASSWORD}\n")
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertEqual(self.mock.sign_ins(), [("login", "digest")])
        # ... and typed in small letters the next time, it is still the same account on the same server
        self.run_cli("logout")
        mark = len(self.mock.calls)
        r = self.run_cli("login", stdin=f"{EMAIL}\nnope\n")
        self.assertEqual({region for region, _, _ in self.calls_since(mark)}, {"eu"})

    def test_empty_answers_are_not_sent_to_pcloud(self):
        r = self.run_cli("login", stdin="\n\n")
        self.assertEqual(r.returncode, 1)
        self.assertIn("Both the email and the password are needed", r.stderr)
        self.assertEqual(self.mock.sign_ins(), [])


@unittest.skipUnless(os.name == "posix", "needs a pseudo-terminal")
class PasswordPromptTests(unittest.TestCase):
    """The password prompt as it is on the phone: typed into a real (pseudo-)terminal."""

    def type_into(self, call, keys, term="xterm-256color"):
        import pty
        import select
        pid, fd = pty.fork()
        if pid == 0:  # the child: its screen and keyboard are the pseudo-terminal
            os.chdir(YT2PCLOUD)
            os.environ["TERM"] = term
            os.execv(sys.executable, [sys.executable, "-c", f"import pcloud; print('GOT', repr({call}))"])
        screen, sent, deadline = b"", False, time.time() + 20
        while time.time() < deadline:
            if select.select([fd], [], [], 0.2)[0]:
                try:
                    data = os.read(fd, 4096)
                except OSError:
                    break
                if not data:
                    break
                screen += data
            if not sent and b"pCloud password" in screen and screen.rstrip().endswith(b":"):
                os.write(fd, keys)
                sent = True
        os.waitpid(pid, 0)
        os.close(fd)
        return screen

    def test_a_password_typed_in_sight_is_wiped_from_the_screen_again(self):
        screen = self.type_into("pcloud._read_password(True)", b"MyRealPassw0rd\r")
        self.assertIn(b"GOT 'MyRealPassw0rd'", screen)
        # it was typed on the terminal's second screen, and that screen was left again
        enter, leave = screen.index(b"\x1b[?1049h"), screen.index(b"\x1b[?1049l")
        typed = screen.index(b"MyRealPassw0rd")
        self.assertTrue(enter < typed < leave, screen)
        rest = screen[leave:].replace(b"GOT 'MyRealPassw0rd'", b"")  # (the line this test prints itself)
        self.assertNotIn(b"MyRealPassw0rd", rest)
        self.assertIn(b"wiped from the screen", rest)

    def test_a_terminal_without_a_second_screen_still_gets_the_prompt(self):
        screen = self.type_into("pcloud._read_password(True)", b"MyRealPassw0rd\r", term="dumb")
        self.assertIn(b"GOT 'MyRealPassw0rd'", screen)
        self.assertNotIn(b"\x1b[", screen)

    def test_the_hidden_prompt_never_shows_the_password(self):
        screen = self.type_into("pcloud._read_password(False)", b"MyRealPassw0rd\r")
        self.assertIn(b"GOT 'MyRealPassw0rd'", screen)
        self.assertNotIn(b"MyRealPassw0rd", screen.replace(b"GOT 'MyRealPassw0rd'", b""))
        if sys.version_info >= (3, 14):
            self.assertIn(b"*" * len("MyRealPassw0rd"), screen)


class UsAccountTests(Base):
    account_region = "us"

    def test_wrong_region_answer_redirects_to_the_right_host(self):
        r = self.run_cli("login", stdin=LOGIN)
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertEqual(self.saved()["host"], self.mock.hosts["us"])
        self.assertEqual([c[0] for c in self.mock.calls if c[1] == "login"], ["eu", "us"])


class UsAccountPlainRejectionTests(Base):
    account_region = "us"
    wrong_region_error = 2000  # in case pCloud just says "login failed" on the wrong host

    def test_falls_back_to_the_other_host(self):
        r = self.run_cli("login", stdin=LOGIN)
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertEqual(self.saved()["host"], self.mock.hosts["us"])


class DigestRefusedTests(Base):
    """If pCloud ever refuses the digest form for an account, sign in the way its website does."""

    def setUp(self):
        super().setUp()
        self.mock.digest_login = False

    def test_a_refused_digest_is_followed_by_the_websites_way_at_once(self):
        r = self.run_cli("login", stdin=LOGIN)  # the password is typed once
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertEqual([way for _, way in self.mock.sign_ins()], ["digest", "digest", "password"])
        self.assertEqual(self.saved()["signin"], "password")
        with open(self.config) as f:
            self.assertNotIn(PASSWORD, f.read())  # sent to pCloud, still never saved
        # ... and the next sign-in of this account goes straight to what worked
        mark = len(self.mock.calls)
        r = self.run_cli("login", stdin=f"\n{PASSWORD}\n")
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertEqual([m for _, m, _ in self.calls_since(mark)], ["login"])

    def test_an_unexpected_answer_to_the_digest_tries_the_password_at_once(self):
        self.mock.digest_login_error = 1000  # "Log in required.", as userinfo answers today
        r = self.run_cli("login", stdin=LOGIN)
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertEqual(self.saved()["signin"], "password")

    def test_passwords_and_codes_travel_in_the_body_of_a_request_never_in_its_address(self):
        # Addresses end up in the logs of servers and proxies. This sign-in uses every step there is.
        self.mock.tfa_type, self.mock.email_code = 1, "424242"
        r = self.run_cli("login", stdin=LOGIN + "424242\n" + TFA_CODE + "\n")
        self.assertEqual(r.returncode, 0, r.stderr)
        private = {"login", "tfa_login", "tfa_sendcodeviasms", "user/sendemailtfamail", "user/checkemailtfacode"}
        self.assertEqual({m for m, _ in self.mock.queries} & private, private)  # each of them was used
        self.assertEqual([(m, q) for m, q in self.mock.queries if m in private and q], [])
        self.assertIn(("login", "password"), self.mock.sign_ins())  # the password itself did travel
        addresses = urllib.parse.unquote_plus(" ".join(q for _, q in self.mock.queries))
        for secret in (PASSWORD, TFA_CODE, "424242", EMAIL):
            self.assertNotIn(secret, addresses)

    def test_the_password_only_travels_encrypted(self):
        self.assertTrue(pcloud._plain_password_allowed("127.0.0.1:8080"))
        original = pcloud.SCHEME
        try:
            pcloud.SCHEME = "http"
            self.assertFalse(pcloud._plain_password_allowed("eapi.pcloud.com"))
            pcloud.SCHEME = "https"
            self.assertTrue(pcloud._plain_password_allowed("eapi.pcloud.com"))
        finally:
            pcloud.SCHEME = original


class NoDigestTests(Base):
    """If pCloud ever stops handing out the value a password is proved with, the website's way still works."""

    def test_a_digest_method_that_is_gone_does_not_stop_the_sign_in(self):
        for answer in (404, 1000):  # the method is gone, or it answers with an error
            with self.subTest(answer=answer):
                self.mock.digest_error = answer
                self.mock.calls.clear()
                if os.path.exists(self.config):
                    os.remove(self.config)
                r = self.run_cli("login", stdin=LOGIN)
                self.assertEqual(r.returncode, 0, r.stderr)
                self.assertEqual(self.mock.sign_ins(), [("login", "password")])
                self.assertEqual(self.saved()["signin"], "password")

    def test_a_wrong_password_is_still_called_a_wrong_password(self):
        self.mock.digest_error = 404
        r = self.run_cli("login", stdin=f"{EMAIL}\nnope\n")
        self.assertEqual(r.returncode, 1)
        self.assertIn("did not accept that email and password", r.stderr)
        self.assertIn("getdigest -> HTTP 404", r.stderr)

    def test_no_connection_is_not_tried_twice(self):
        # nothing answers at all: sending the password another way would not help either
        self.env["YT2PCLOUD_HOSTS"] = "127.0.0.1:1"
        r = self.run_cli("login", stdin=LOGIN)
        self.assertEqual(r.returncode, 1)
        self.assertIn("Could not reach pCloud", r.stderr)
        self.assertEqual(r.stderr.count(" -> no answer"), 1)

    def test_a_block_by_pcloud_at_the_digest_is_not_followed_by_the_password(self):
        self.mock.digest_error = 4000
        r = self.run_cli("login", stdin=LOGIN)
        self.assertEqual(r.returncode, 1)
        self.assertIn("Wait an hour", r.stderr)
        self.assertEqual(self.mock.sign_ins(), [])


class OddAnswerTests(Base):
    """Answers bent out of shape on purpose (no real server has sent them): never a crash."""
    account_region = "us"
    tfa_type = 1

    def bend(self, change):
        """change(method, answer) edits a copy of every answer the fake pCloud sends."""
        def garble(method, answer):
            answer = dict(answer)
            change(method, answer)
            return answer
        self.mock.garble = garble

    def known_on_the_wrong_server(self):
        os.makedirs(os.path.dirname(self.config))
        with open(self.config, "w") as f:
            json.dump({"host": self.mock.hosts["eu"], "auth": "dead", "email": EMAIL, "deviceid": "abc"}, f)

    def assertNoCrash(self, r):
        self.assertNotIn("Traceback", r.stderr)
        self.assertNotIn("Traceback", r.stdout)

    def test_error_numbers_sent_as_text_are_read_as_numbers(self):
        def as_text(method, answer):
            if answer.get("result"):
                answer["result"] = str(answer["result"])
        self.bend(as_text)
        r = self.run_cli("login", stdin=f"{EMAIL}\nnope\n")
        self.assertNoCrash(r)
        self.assertEqual(r.returncode, 1)
        self.assertIn("did not accept that email and password", r.stderr)
        r = self.run_cli("login", stdin=LOGIN + TFA_CODE + "\n")  # wrong server, then the code: all still followed
        self.assertNoCrash(r)
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertEqual(self.saved()["host"], self.mock.hosts["us"])

    def test_an_answer_whose_result_is_not_a_number_is_called_unreadable(self):
        for odd in ("oops", None, True, [2000], {"code": 2000}, 2000.5):
            with self.subTest(result=odd):
                self.bend(lambda method, answer, odd=odd: answer.update(result=odd) if method == "login" else None)
                r = self.run_cli("login", stdin=LOGIN)
                self.assertNoCrash(r)
                self.assertEqual(r.returncode, 1)
                self.assertIn("pCloud sent an unreadable answer to login.", r.stderr)

    def test_an_error_without_readable_words_is_shown_by_its_number(self):
        self.bend(lambda method, answer: answer.update(error=None) if answer.get("result") else None)
        r = self.run_cli("login", stdin=f"{EMAIL}\nnope\n")
        self.assertNoCrash(r)
        self.assertEqual(r.returncode, 1)
        self.assertIn("login (digest) -> 2000\n", r.stderr)
        self.assertNotIn("None", r.stderr)

    def test_another_location_without_a_readable_server_tries_the_other_server(self):
        for location in ("us", 2, ["api"], {"api": 7}, {"api": "evil.example.com"}, None):
            with self.subTest(location=location):
                self.bend(lambda method, answer, location=location:
                          answer.update(location=location) if answer.get("result") == 2321 else None)
                if os.path.exists(self.config):
                    os.remove(self.config)
                self.mock.calls.clear()
                self.mock.trusted_devices.clear()
                r = self.run_cli("login", stdin=LOGIN + TFA_CODE + "\n")
                self.assertNoCrash(r)
                self.assertEqual(r.returncode, 0, r.stderr)
                self.assertEqual(self.saved()["host"], self.mock.hosts["us"])
                self.assertEqual([c[0] for c in self.mock.calls if c[1] == "login"], ["eu", "us"])

    def test_a_saved_server_that_says_another_location_without_saying_which(self):
        # the account was moved, and the answer does not name its new server in a way that can be read
        self.known_on_the_wrong_server()
        self.bend(lambda method, answer: answer.update(location="us") if answer.get("result") == 2321 else None)
        r = self.run_cli("check", stdin=f"\n{PASSWORD}\n{TFA_CODE}\n")
        self.assertNoCrash(r)
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertEqual(self.saved()["host"], self.mock.hosts["us"])
        self.assertEqual([c[0] for c in self.mock.calls if c[1] == "login"], ["eu", "us"])

    def test_a_wrong_password_after_such_an_answer_stays_within_two_tries(self):
        self.known_on_the_wrong_server()
        self.bend(lambda method, answer: answer.update(location="us") if answer.get("result") == 2321 else None)
        r = self.run_cli("login", stdin=f"\nnope\n\n\n{PASSWORD}\n{TFA_CODE}\n")
        self.assertNoCrash(r)
        self.assertEqual(r.returncode, 0, r.stderr)
        # the first password: the saved server (not here), the other one (no), the other one the second way (no);
        # the second password: only the server that knows the account
        self.assertEqual([c[0] for c in self.mock.calls if c[1] == "login"], ["eu", "us", "us", "us"])

    def test_the_kind_of_two_factor_sent_as_text_still_gets_its_sms(self):
        self.bend(lambda method, answer: answer.update(tfatype="1") if answer.get("result") == 2297 else None)
        r = self.run_cli("login", stdin=LOGIN + TFA_CODE + "\n")
        self.assertNoCrash(r)
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertIn("tfa_sendcodeviasms", self.mock.methods())
        self.assertIn("Login code: ", r.stdout)

    def test_check_names_the_account_even_when_pcloud_leaves_the_email_out(self):
        self.bend(lambda method, answer: answer.pop("email", None) if method == "userinfo" else None)
        r = self.run_cli("check", stdin=LOGIN + TFA_CODE + "\n")
        self.assertNoCrash(r)
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertIn(f"Signed in to pCloud as {EMAIL} ", r.stdout)


class AuthenticatorTests(Base):
    tfa_type = 2

    def test_two_factor_with_app_code(self):
        r = self.run_cli("login", stdin=LOGIN + TFA_CODE + "\n")
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertIn("authenticator app", r.stdout)
        tfa = [p for _, m, p in self.mock.calls if m == "tfa_login"][0]
        self.assertEqual(tfa["trustdevice"], "1")
        self.assertEqual(tfa["deviceid"], self.saved()["deviceid"])  # so "trust this device" sticks
        self.assertEqual(int(tfa["authinactiveexpire"]), pcloud.TOKEN_IDLE_LIFETIME)
        self.assertNotIn("tfa_sendcodeviasms", self.mock.methods())

    def test_two_factor_wrong_code(self):
        r = self.run_cli("login", stdin=LOGIN + "000000\n")
        self.assertEqual(r.returncode, 1)
        self.assertIn("Incorrect security code", r.stderr)

    def test_a_code_typed_with_spaces_is_understood(self):
        r = self.run_cli("login", stdin=LOGIN + f" {TFA_CODE[:3]} {TFA_CODE[3:]} \n")
        self.assertEqual(r.returncode, 0, r.stderr)

    def test_enter_alone_is_not_sent_as_a_code(self):
        r = self.run_cli("login", stdin=LOGIN + "\n" + TFA_CODE + "\n")
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertIn("Type the code", r.stdout)
        self.assertEqual(self.mock.methods().count("tfa_login"), 1)

    def test_a_code_that_came_too_late_restarts_the_step_once(self):
        self.mock.tfa_timeouts = 1
        r = self.run_cli("login", stdin=LOGIN + TFA_CODE + "\n" + TFA_CODE + "\n")
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertIn("Starting that step again", r.stdout)
        self.assertEqual(self.mock.methods().count("login"), 2)  # the password was not asked for again
        self.assertEqual(r.stdout.count("pCloud password"), 1)

    def test_always_too_late_gives_up_instead_of_going_round_in_circles(self):
        self.mock.tfa_timeouts = 5
        r = self.run_cli("login", stdin=LOGIN + (TFA_CODE + "\n") * 5)
        self.assertEqual(r.returncode, 1)
        self.assertIn("timed out", r.stderr)
        self.assertEqual(self.mock.methods().count("login"), 2)
        self.assertEqual(self.mock.sign_ins(), [("login", "digest")] * 2)  # and never the password itself

    def test_a_second_code_can_be_typed_without_starting_over(self):
        r = self.run_cli("login", stdin=LOGIN + "000000\n" + TFA_CODE + "\n")
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertEqual(self.mock.methods().count("login"), 1)

    def test_wrong_codes_never_make_it_send_the_password(self):
        r = self.run_cli("login", stdin=LOGIN + "000000\n" * 5)
        self.assertEqual(r.returncode, 1)
        self.assertIn("Incorrect security code", r.stderr)
        self.assertEqual(self.mock.sign_ins(), [("login", "digest")])
        self.assertEqual(self.mock.methods().count("tfa_login"), pcloud.SIGN_IN_TRIES)

    def test_a_trusted_device_is_not_asked_for_a_code_again(self):
        r = self.run_cli("login", stdin=LOGIN + TFA_CODE + "\n")
        self.assertEqual(r.returncode, 0, r.stderr)
        self.mock.expire_tokens()
        r = self.run_cli("check", stdin=f"\n{PASSWORD}\n")
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertEqual(self.mock.methods().count("tfa_login"), 1)

    def test_two_factor_without_a_token_explains_instead_of_crashing(self):
        self.mock.send_tfa_token = False
        r = self.run_cli("login", stdin=LOGIN)
        self.assertEqual(r.returncode, 1)
        self.assertIn("sent no login token", r.stderr)
        self.assertNotIn("Traceback", r.stderr)
        # the password was right, so the other way of sending it got its one try too
        self.assertEqual(self.mock.sign_ins(), [("login", "digest"), ("login", "password")])

    def test_a_block_by_pcloud_at_the_code_is_explained_and_not_hammered(self):
        self.mock.code_error = 4000
        r = self.run_cli("login", stdin=LOGIN + (TFA_CODE + "\n") * 3)
        self.assertEqual(r.returncode, 1)
        self.assertIn("Wait an hour", r.stderr)
        self.assertEqual(self.mock.methods().count("tfa_login"), 1)
        self.assertEqual(self.mock.sign_ins(), [("login", "digest")])

    def test_no_more_codes_for_now_ends_the_step(self):
        self.mock.code_error = 2255
        r = self.run_cli("login", stdin=LOGIN + (TFA_CODE + "\n") * 3)
        self.assertEqual(r.returncode, 1)
        self.assertEqual(self.mock.methods().count("tfa_login"), 1)
        self.assertIn("What was tried", r.stderr)


class SmsTests(Base):
    tfa_type = 1

    def test_two_factor_by_sms(self):
        r = self.run_cli("login", stdin=LOGIN + TFA_CODE + "\n")
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertIn("tfa_sendcodeviasms", self.mock.methods())
        self.assertIn("SMS", r.stdout)
        self.assertNotIn("tfa_sendcodeviasysnotification", self.mock.methods())

    def test_when_the_sms_cannot_be_sent_the_pcloud_app_gets_the_code(self):
        self.mock.sms_error, self.mock.has_devices = 2255, True
        r = self.run_cli("login", stdin=LOGIN + TFA_CODE + "\n")
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertIn("could not send the login code", r.stdout)
        self.assertIn("notification from the pCloud app", r.stdout)

    def test_when_no_code_can_be_sent_enter_ends_the_step_with_pclouds_reason(self):
        self.mock.sms_error = 2255  # and no pCloud app signed in anywhere
        r = self.run_cli("login", stdin=LOGIN + "\n\n\n")
        self.assertEqual(r.returncode, 1)
        self.assertIn("If a code from pCloud reached you a moment ago, type it.", r.stdout)
        self.assertEqual(r.stdout.count("Login code: "), 1)  # not asked three times for a code that is not coming
        self.assertIn("pCloud did not send a login code (", r.stderr)
        self.assertIn("Try again later with:", r.stderr)
        self.assertNotIn("No two-factor code was typed", r.stderr)
        self.assertNotIn("tfa_login", self.mock.methods())
        self.assertEqual(self.mock.sign_ins(), [("login", "digest")])  # and the password is not sent again

    def test_no_way_to_send_the_code_still_lets_one_be_typed(self):
        self.mock.sms_error = 2255  # and no pCloud app signed in anywhere
        r = self.run_cli("login", stdin=LOGIN + TFA_CODE + "\n")
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertNotIn("tfa_sendcodeviasysnotification", self.mock.methods())


class EmailCodeTests(Base):
    """pCloud's website has a step where a code is sent by email. Not seen on a real account yet."""

    def setUp(self):
        super().setUp()
        self.mock.email_code = "424242"

    def test_the_code_from_the_email_completes_the_sign_in(self):
        r = self.run_cli("login", stdin=LOGIN + "424242\n")
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertIn(f"sent a code by email to {EMAIL}", r.stdout)
        self.assertEqual(self.mock.methods().count("user/sendemailtfamail"), 1)
        self.assertEqual([p.get("emailtfacode") for _, m, p in self.mock.calls if m == "login"][-1], "424242")
        self.assertIn(self.saved()["auth"], self.mock.tokens)

    def test_a_wrong_email_code_can_be_typed_again(self):
        r = self.run_cli("login", stdin=LOGIN + "111111\n424242\n")
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertIn("newest email", r.stdout)

    def test_wrong_email_codes_end_it_without_trying_other_ways(self):
        r = self.run_cli("login", stdin=LOGIN + "111111\n" * 5)
        self.assertEqual(r.returncode, 1)
        self.assertIn("Incorrect security code", r.stderr)
        self.assertEqual(self.mock.sign_ins(), [("login", "digest")])
        self.assertEqual(self.mock.methods().count("user/checkemailtfacode"), pcloud.SIGN_IN_TRIES)

    def test_email_code_and_then_two_factor(self):
        self.mock.tfa_type = 2
        r = self.run_cli("login", stdin=LOGIN + "424242\n" + TFA_CODE + "\n")
        self.assertEqual(r.returncode, 0, r.stderr)

    def test_enter_alone_is_not_sent_as_the_email_code(self):
        r = self.run_cli("login", stdin=LOGIN + "\n424242\n")
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertIn("Type the code from the email", r.stdout)
        self.assertEqual(self.mock.methods().count("user/checkemailtfacode"), 1)

    def test_one_email_is_enough_when_the_password_has_to_go_the_other_way(self):
        self.mock.digest_login = False
        r = self.run_cli("login", stdin=LOGIN + "424242\n")
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertEqual(self.mock.emails_sent, 1)
        self.assertEqual(r.stdout.count("Code from the email"), 1)

    def test_one_email_is_enough_when_the_password_was_mistyped(self):
        # wrong password, the email code, then (Enter, Enter) the right password typed visibly
        r = self.run_cli("login", stdin=f"{EMAIL}\nnope\n424242\n\n\n{PASSWORD}\n")
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertEqual(self.mock.emails_sent, 1)
        self.assertEqual(r.stdout.count("Code from the email"), 1)

    def test_a_block_by_pcloud_at_the_email_code_is_not_hammered(self):
        self.mock.code_error = 4000
        r = self.run_cli("login", stdin=LOGIN + "424242\n" * 3)
        self.assertEqual(r.returncode, 1)
        self.assertIn("Wait an hour", r.stderr)
        self.assertEqual(self.mock.methods().count("user/checkemailtfacode"), 1)
        self.assertEqual(self.mock.sign_ins(), [("login", "digest")])

    def test_the_email_code_also_works_when_pcloud_asks_for_it_after_the_password(self):
        self.mock.email_code_first = False
        r = self.run_cli("login", stdin=f"{EMAIL}\nnope\n\n\n{PASSWORD}\n424242\n")
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertEqual(self.mock.emails_sent, 1)


class TooManyTriesTests(Base):
    def test_a_block_by_pcloud_is_explained_and_not_hammered(self):
        self.mock.login_error = 4000
        r = self.run_cli("login", stdin=LOGIN + "\n\n" + PASSWORD + "\n")
        self.assertEqual(r.returncode, 1)
        self.assertIn("Wait an hour", r.stderr)
        self.assertEqual(len(self.mock.sign_ins()), 1)


class CheckTests(Base):
    def test_check_when_signed_in(self):
        self.logged_in()
        self.mock.add_file("/My Music/One.m4a")
        self.mock.add_file("/My Music/Albums/Two.mp3")
        self.mock.add_file("/My Music/cover.jpg")
        mark = len(self.mock.calls)
        r = self.run_cli("check")
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertIn(f"yt2pcloud {pcloud.VERSION}", r.stdout)
        self.assertIn(f"Signed in to pCloud as {EMAIL}", r.stdout)
        self.assertIn("/My Music: 2 songs (pCloud has a small picture for 0 of them). Playlists: 2.", r.stdout)
        self.assertIn("All good.", r.stdout)
        self.assertNotIn("login", [m for _, m, _ in self.calls_since(mark)])

    def test_check_with_an_empty_upload_folder_does_not_count_pictures(self):
        self.logged_in()
        r = self.run_cli("check")
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertIn("Upload folder /My Music: no songs yet. Playlists: 2.", r.stdout)

    def lifetime_line(self):
        """The line "check" should print about the login this test signed in with."""
        mine = self.mock.tokens[self.saved()["auth"]]
        return (f"This login lasts until {pcloud._day(mine['expires'])}. Unused, it would end on "
                f"{pcloud._day(mine['expires_inactive'])}; every use moves that date on.")

    def other_login(self, created):
        """Another device signed in to the same account with this script, and pCloud gave that login one day."""
        self.mock.tokens["the-computer"] = {"tokenid": 1, "device": "yt2pcloud", "created": created,
                                            "expires": created + 86400, "expires_inactive": created + 86400}

    def test_check_says_how_long_the_login_will_last(self):
        self.logged_in()
        mine = self.mock.tokens[self.saved()["auth"]]
        self.assertEqual(mine["expires"] - mine["created"], pcloud.TOKEN_LIFETIME)  # what was asked for
        self.assertEqual(mine["expires_inactive"] - mine["created"], pcloud.TOKEN_IDLE_LIFETIME)
        self.assertEqual(mine["device"], "yt2pcloud")
        r = self.run_cli("check")
        self.assertIn(self.lifetime_line(), r.stdout)

    def test_check_shows_the_login_pcloud_marks_as_the_one_asking(self):
        self.logged_in()
        self.other_login(self.mock.tokens[self.saved()["auth"]]["created"])  # made in the very same second
        r = self.run_cli("check")
        self.assertIn(self.lifetime_line(), r.stdout)

    def test_check_works_when_pcloud_does_not_tell_how_long(self):
        self.logged_in()
        self.mock.marks_current = False
        for token in self.mock.tokens.values():  # nothing in pCloud's list looks like this device's login
            token.update(device="something else", created=token["created"] - 5 * 86400)
        r = self.run_cli("check")
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertNotIn("This login lasts", r.stdout)
        self.assertIn("All good.", r.stdout)

    def test_without_pclouds_mark_the_login_made_at_sign_in_is_the_one_shown(self):
        self.logged_in()
        self.mock.marks_current = False
        self.other_login(int(time.time()) + 7200)  # the computer signed in two hours later
        r = self.run_cli("check")
        self.assertIn(self.lifetime_line(), r.stdout)

    def test_check_finds_its_login_even_if_pcloud_does_not_keep_the_device_name(self):
        self.logged_in()
        self.mock.marks_current = False
        for token in self.mock.tokens.values():
            token["device"] = "Python-urllib/3.14"
        r = self.run_cli("check")
        self.assertIn(self.lifetime_line(), r.stdout)

    def test_check_signs_in_again_when_the_saved_login_died(self):
        self.logged_in()
        self.mock.expire_tokens()
        r = self.run_cli("check", stdin=f"\n{PASSWORD}\n")
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertIn("no longer works", r.stdout)
        self.assertIn("All good.", r.stdout)
        self.assertIn(self.saved()["auth"], self.mock.tokens)

    def test_check_on_a_device_that_never_signed_in(self):
        r = self.run_cli("check", stdin=LOGIN)
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertIn("No pCloud login is saved", r.stdout)
        self.assertIn("All good.", r.stdout)

    def test_check_that_fails_says_what_was_tried(self):
        r = self.run_cli("check", stdin=f"{EMAIL}\nnope\n")
        self.assertEqual(r.returncode, 1)
        self.assertNotIn("All good.", r.stdout)
        self.assertIn("What was tried", r.stderr)

    def test_no_command_lists_the_commands(self):
        r = self.run_cli()
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertIn("python3 pcloud.py check", r.stdout)
        self.assertIn("python3 pcloud.py upload", r.stdout)

    def test_hints_name_the_command_the_way_it_is_typed_on_this_device(self):
        r = self.run_cli("whoami")
        self.assertIn("Run: python3 pcloud.py check", r.stderr)
        self.env["YT2PCLOUD_COMMAND"] = "pcloud"
        r = self.run_cli("whoami")
        self.assertIn("Run: pcloud check", r.stderr)


class CoversTests(Base):
    """"pcloud covers": which songs pCloud can show a small picture for. It only reads."""

    def setUp(self):
        super().setUp()
        self.logged_in()

    def test_covers_reports_what_pcloud_has_pictures_for(self):
        self.mock.add_file("/My Music/Old.m4a", created=1_700_000_000)
        self.mock.add_file("/My Music/New.m4a", created=1_800_000_000, thumb=True,
                           tags={"title": "New", "artist": "Somebody"})
        self.mock.add_file("/My Music/Album/Track.mp3", created=1_750_000_000, thumb=True)
        self.mock.add_file("/My Music/folder.jpg", thumb=True)  # not a song: not counted
        mark = len(self.mock.calls)
        r = self.run_cli("covers")
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertIn("Songs in pCloud /My Music: 3. pCloud has a small picture for 2.", r.stdout)
        self.assertIn("  m4a: picture for 1 of 2; title or artist read from inside the file for 1\n"
                      "  mp3: picture for 1 of 1; title or artist read from inside the file for 0\n", r.stdout)
        self.assertNotIn("other songs that have a picture", r.stdout)  # all of them are among the newest ten
        newest = r.stdout.split("The newest songs:\n")[1].splitlines()
        self.assertTrue(newest[0].startswith("  picture     /My Music/New.m4a"), newest)
        self.assertTrue(newest[2].startswith("  no picture  /My Music/Old.m4a"), newest)
        self.assertIn("a song marked as having a picture: pCloud gave a link to a small picture.", r.stdout)
        self.assertIn("a song marked as having none: pCloud could not make one (code 1014", r.stdout)
        self.assertEqual({m for _, m, _ in self.calls_since(mark)}, {"listfolder", "getthumblink"})

    def test_covers_does_not_take_an_error_that_is_not_about_the_picture_for_no_picture(self):
        # Only 1014 and 3001 say that no picture can be made. A busy server says nothing about the picture.
        self.mock.add_file("/My Music/One.mp3", thumb=True)
        self.mock.add_file("/My Music/Two.m4a")

        def busy(method, answer):  # the link to the marked song's picture does not come: pCloud is busy
            if method == "getthumblink" and answer["result"] == 0:
                return {"result": 5002, "error": "Internal error, no servers available. Try again later."}
            return answer
        self.mock.garble = busy
        r = self.run_cli("covers")
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertIn("Asked pCloud for the picture of a song marked as having a picture: pCloud's answer says "
                      "nothing about the picture (code 5002: Internal error, no servers available. Try again "
                      "later.).", r.stdout)
        self.assertIn("Asked pCloud for the picture of a song marked as having none: pCloud could not make one "
                      "(code 1014: Thumb can not be created from this file type.).", r.stdout)

    def test_covers_names_older_songs_that_do_have_a_picture(self):
        # the owner's list, 4 Dec 2026: the ten newest had no picture, 84 older mp3 files had one
        for n in range(12):
            self.mock.add_file(f"/My Music/New {n:02}.m4a", created=1_800_000_000 + n, thumb=n == 11)
        for n in range(7):
            self.mock.add_file(f"/My Music/Old {n}.mp3", created=1_700_000_000 + n, thumb=True,
                               tags={"title": f"Old {n}"})
        self.mock.add_file("/My Music/Oldest.mp3", created=1_600_000_000)
        r = self.run_cli("covers")
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertIn("  m4a: picture for 1 of 12; title or artist read from inside the file for 0\n"
                      "  mp3: picture for 7 of 8; title or artist read from inside the file for 7\n", r.stdout)
        newest, older = r.stdout.split("The newest songs:\n")[1].split(
            "The newest of the other songs that have a picture:\n")
        self.assertEqual([line.split("/My Music/")[1].split(" (")[0] for line in newest.splitlines()],
                         [f"New {n:02}.m4a" for n in range(11, 1, -1)])
        self.assertEqual([line.split("/My Music/")[1].split(" (")[0] for line in older.splitlines()[:5]],
                         [f"Old {n}.mp3" for n in range(6, 1, -1)])  # not New 11 again: it is shown above
        self.assertTrue(older.splitlines()[5].startswith("Asked pCloud"), older)

    def test_covers_before_anything_was_uploaded(self):
        r = self.run_cli("covers")
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertIn("No songs in pCloud /My Music yet.", r.stdout)

    def test_check_counts_the_pictures_too(self):
        self.mock.add_file("/My Music/One.m4a", thumb=True)
        self.mock.add_file("/My Music/Two.m4a")
        r = self.run_cli("check")
        self.assertIn("2 songs (pCloud has a small picture for 1 of them)", r.stdout)

    def test_one_song_is_not_called_songs(self):
        fileid = self.mock.add_file("/My Music/One.m4a")
        r = self.run_cli("check")
        self.assertIn("/My Music: 1 song (pCloud has no small picture for it). Playlists: 2.", r.stdout)
        self.mock.files[fileid]["thumb"] = True
        r = self.run_cli("check")
        self.assertIn("/My Music: 1 song (pCloud has a small picture for it). Playlists: 2.", r.stdout)
        self.mock.playlist("Gym")["files"].append(fileid)
        r = self.run_cli("playlists")
        self.assertEqual(r.stdout.splitlines(), ["Chill  (0 songs)", "Gym  (1 song)"])


def opus_picture(data):
    """The picture in an opus file: (its type, such as "image/jpeg"; its role, 3 = front cover; its bytes), or None."""
    packets, packet, pos = [], b"", 0
    while pos + 27 <= len(data) and data[pos:pos + 4] == b"OggS" and len(packets) < 2:  # page by page
        sizes = data[pos + 27:pos + 27 + data[pos + 26]]
        pos += 27 + len(sizes)
        for size in sizes:
            packet += data[pos:pos + size]
            pos += size
            if size < 255:  # a packet ends with a piece shorter than 255 bytes
                packets.append(packet)
                packet = b""
    if len(packets) < 2 or not packets[1].startswith(b"OpusTags"):
        return None
    tags = packets[1]
    pos = 12 + struct.unpack("<I", tags[8:12])[0]  # past the name of the program that wrote them
    count = struct.unpack("<I", tags[pos:pos + 4])[0]
    pos += 4
    for _ in range(count):
        size = struct.unpack("<I", tags[pos:pos + 4])[0]
        name, _, value = tags[pos + 4:pos + 4 + size].partition(b"=")
        pos += 4 + size
        if name.upper() == b"METADATA_BLOCK_PICTURE":
            block = base64.b64decode(value)
            role, kind_size = struct.unpack(">II", block[:8])
            kind = block[8:8 + kind_size].decode()
            at = 8 + kind_size
            at += 4 + struct.unpack(">I", block[at:at + 4])[0] + 16  # the words about it, then four numbers
            return kind, role, block[at + 4:at + 4 + struct.unpack(">I", block[at:at + 4])[0]]
    return None


class CoverTestTests(Base):
    """"pcloud covertest": tiny test sounds show which kinds of song pCloud makes a small picture for."""

    SOUNDS = os.path.join(YT2PCLOUD, "covertest")
    FOLDER = pcloud.COVER_TEST_FOLDER
    NAMES = [name for name, _ in pcloud.COVER_TESTS]
    # the two sentences after the table, always both and in this order: the fifth line (the kind of file a download
    # is by default), then the first (an MP3)
    DEFAULT = "The fifth line is the kind of file a download is by default (m4a, JPEG cover): "
    MP3 = 'The first line is an MP3 as AUDIO_FORMAT="mp3" makes it: '
    LEFT = "Running pcloud covertest again removes what is left."
    # when pCloud may have made the folder and its number never came
    MAYBE = (f"The folder {FOLDER} may be in pCloud now. Running pcloud covertest again removes it if nothing but "
             "test sounds is in it.")
    # after the count of the marks, when a list of the folder left a test sound out
    NOT_LISTED = "How many were not in pCloud's list of the folder at those times (not counted above): "

    def setUp(self):
        super().setUp()
        self.logged_in()
        self.env["YT2PCLOUD_COVERTEST_QUICK"] = "1"  # the waits between its looks, a hundred times shorter
        self.env["YT2PCLOUD_COMMAND"] = "pcloud"

    def sound(self, name):
        with open(os.path.join(self.SOUNDS, name), "rb") as f:
            return f.read()

    def table(self, r):
        """What was printed for each test sound: (picture?, title?, which kind of file)."""
        lines = r.stdout.split("What pCloud made of them")[1].splitlines()[1:len(self.NAMES) + 1]
        return [(line[2:12].strip(), line[14:22].strip(), line[24:]) for line in lines]

    def marked(self, r):
        """The line that counts the marks at each of the four looks."""
        return re.search(r"How many were marked as having a picture right after the uploads, then 4, 10 and 20 "
                         r"seconds later: (.*)\.", r.stdout).group(1)

    def nothing_left(self):
        self.assertEqual(self.mock.files, {})
        self.assertNotIn(self.FOLDER, self.mock.folders)

    def assertVerdicts(self, r, fifth, first):
        """The two sentences after the table, each one whole and one after the other: the fifth line's, then the
        first's."""
        self.assertIn(f"\n{self.DEFAULT}{fifth}\n{self.MP3}{first}\n", r.stdout)

    def asked_about(self):
        """For a garble function: the name of the file that the request being answered is about."""
        return self.mock.files[int(self.mock.calls[-1][2]["fileid"])]["name"]

    def clean_up_line(self, r):
        """The line that says the clean-up did not finish."""
        return next(line for line in r.stdout.splitlines() if line.startswith("The clean-up did not finish"))

    def test_each_kind_is_reported_and_nothing_is_left_behind(self):
        mine = self.mock.add_file("/My Music/Mine.mp3")
        mark = len(self.mock.calls)
        r = self.run_cli("covertest")
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        asked = "  (asked for one anyway: code 1014)"  # what pCloud said when asked to make the picture all the same
        self.assertEqual(self.table(r), [  # with the fake's rule: an mp3 with a picture in an ID3 v2.3 tag
            ("picture", "title", 'mp3, JPEG cover (a download with AUDIO_FORMAT="mp3")'),
            ("no picture", "no title", "mp3, JPEG cover, tag in ID3 version 2.4" + asked),
            ("picture", "title", "mp3, PNG cover"),
            ("no picture", "title", "mp3, no cover" + asked),
            ("no picture", "no title", "m4a, JPEG cover (a download by default)" + asked),
            ("no picture", "no title", "m4a, PNG cover (downloads until 3 Dec 2026)" + asked),
            ("no picture", "no title", "opus, JPEG cover" + asked),
        ])
        self.assertEqual(r.stdout.count('Code 1014 is pCloud\'s answer "Thumb can not be created from this file '
                                        'type."'), 1)
        self.assertEqual(self.marked(r), "2, 2, 2, 2")
        self.assertNotIn("still changing", r.stdout)
        self.assertNotIn("not in pCloud's list", r.stdout)  # every list of the folder had every test sound
        # the two sentences, and right after them the clean-up: nothing else is said about the pictures
        self.assertIn(f"\n{self.DEFAULT}pCloud has no small picture for it.\n{self.MP3}pCloud has a small picture "
                      "for it.\nThe test sounds are removed again", r.stdout)
        self.assertNotIn("[", r.stdout.split("What pCloud made of them")[1])  # no mark and picture that disagree
        self.assertIn("The test sounds are removed again", r.stdout)
        self.assertNotIn("clean-up", r.stdout)
        self.assertNotIn("still has something in it", r.stdout)
        self.assertTrue(r.stdout.rstrip().endswith('Copy everything from "What pCloud made of them" on to Claude.'))
        # only the test sounds were touched, and they are gone again, with their folder
        self.assertEqual(list(self.mock.files), [mine])
        self.assertNotIn(self.FOLDER, self.mock.folders)
        self.assertEqual(self.mock.removed, self.NAMES)
        calls = self.calls_since(mark)
        methods = [m for _, m, _ in calls]
        self.assertEqual({m: methods.count(m) for m in methods},
                         {"userinfo": 1, "createfolderifnotexists": 1, "listfolder": 6, "uploadfile": 7,
                          "getthumblink": 7, "deletefile": 7, "deletefolder": 1})
        # the login is tried before anything else: a sign-in, if one is needed, comes before the folder
        self.assertEqual(methods[:2], ["userinfo", "createfolderifnotexists"])
        # the marks are read four times before pCloud is asked to make any picture
        self.assertEqual(methods[9:21], ["uploadfile"] + ["listfolder"] * 4 + ["getthumblink"] * 7)
        # nothing is removed, listed or uploaded anywhere but in the test's own folder, by its number
        folderid = next(p for _, m, p in calls if m == "listfolder")["folderid"]
        for _, method, params in calls:
            if method in ("listfolder", "uploadfile", "deletefolder"):
                self.assertEqual(params["folderid"], folderid, method)
                self.assertNotIn("path", params)
            elif method == "deletefile":
                self.assertEqual(sorted(k for k in params if k != "auth"), ["fileid"])

    def test_the_test_sounds_are_what_they_are_called(self):
        self.assertEqual(sorted(n for n in os.listdir(self.SOUNDS) if n != "README.md"), sorted(self.NAMES))
        told = {}
        for name in self.NAMES:
            data = self.sound(name)
            self.assertLess(len(data), 100_000, name)  # tiny: seven of them go to pCloud and back
            if name.endswith(".mp3"):
                kind, role, picture = id3_picture(data) or (None, None, b"")
                told[name] = (f"ID3 v2.{id3_frames(data)[0]}", kind, role, picture[:4],
                              id3_text(data, "TIT2"), id3_text(data, "TPE1"), data[-128:-125])
            elif name.endswith(".m4a"):
                kind, picture = cover_of(os.path.join(self.SOUNDS, name))
                told[name] = (kind, picture[:4])
            else:
                kind, role, picture = opus_picture(data)
                told[name] = (kind, role, picture[:4])
        jpeg, png = b"\xff\xd8\xff\xe0", b"\x89PNG"
        words = ("yt2pcloud cover test", "yt2pcloud", b"TAG")  # the last: the old kind of tag at the file's end
        self.assertEqual(told, {
            "test1-mp3-jpeg.mp3": ("ID3 v2.3", "image/jpeg", 3, jpeg, *words),
            "test2-mp3-jpeg-id3v24.mp3": ("ID3 v2.4", "image/jpeg", 3, jpeg, *words),
            "test3-mp3-png.mp3": ("ID3 v2.3", "image/png", 3, png, *words),
            "test4-mp3-no-cover.mp3": ("ID3 v2.3", None, None, b"", *words),
            "test5-m4a-jpeg.m4a": ("JPEG", jpeg),
            "test6-m4a-png.m4a": ("PNG", png),
            "test7-opus-jpeg.opus": ("image/jpeg", 3, jpeg),
        })
        # the two the verdict lines speak of
        self.assertEqual(self.NAMES[0], "test1-mp3-jpeg.mp3")
        self.assertEqual(self.NAMES[4], "test5-m4a-jpeg.m4a")
        # the second differs from the first in the version of its tag and in nothing else: the same picture, sound
        one, two = self.sound(self.NAMES[0]), self.sound(self.NAMES[1])
        self.assertEqual(id3_picture(one), id3_picture(two))

        def after_the_tag(data):  # the sound itself, and the old kind of tag at the end
            return data[10 + ((data[6] & 127) << 21 | (data[7] & 127) << 14 | (data[8] & 127) << 7 | data[9] & 127):]
        self.assertEqual(after_the_tag(one), after_the_tag(two))

    def test_a_file_of_the_owners_in_that_folder_is_never_removed(self):
        mine = self.mock.add_file(f"{self.FOLDER}/My own.mp3")
        namesake = self.mock.add_file(f"{self.FOLDER}/test1-mp3-jpeg.mp3", data=b"something else under that name")
        r = self.run_cli("covertest")
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertEqual(self.table(r)[0][:2], ("picture", "title"))  # sent under another name, and still found
        self.assertEqual(sorted(self.mock.files), sorted([mine, namesake]))
        self.assertEqual(self.mock.files[namesake]["size"], len(b"something else under that name"))
        self.assertIn(self.FOLDER, self.mock.folders)
        self.assertIn("The test sounds are removed again", r.stdout)
        self.assertIn(f"The folder {self.FOLDER} still has something in it, so it was left in pCloud.", r.stdout)
        self.assertEqual(len(self.mock.removed), 7)

    def test_what_a_run_that_was_cut_short_left_is_cleared_away(self):
        for name in ("test1-mp3-jpeg.mp3", "test5-m4a-jpeg.m4a"):
            self.mock.add_file(f"{self.FOLDER}/{name}", data=self.sound(name))
        r = self.run_cli("covertest")
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.nothing_left()
        self.assertEqual(len(self.mock.removed), 9)
        self.assertEqual(len(self.table(r)), 7)

    def test_marks_that_come_late_are_waited_for(self):
        for listings, counted, changing in ((1, "0, 2, 2, 2", False), (2, "0, 0, 2, 2", False),
                                            (3, "0, 0, 0, 2", True)):
            with self.subTest(listings=listings):
                self.mock.slow_thumbs = listings  # this many looks show no mark yet
                r = self.run_cli("covertest")
                self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
                self.assertEqual([line[0] for line in self.table(r)][:4],
                                 ["picture", "no picture", "picture", "no picture"])
                self.assertEqual(self.marked(r), counted)
                self.assertEqual("The marks were still changing at the end, so the lines above may not be pCloud's "
                                 "last word." in r.stdout, changing)
                self.assertVerdicts(r, "pCloud has no small picture for it.", "pCloud has a small picture for it.")
                self.nothing_left()

    def test_a_mark_that_comes_later_than_the_others_is_still_seen(self):
        # the m4a gets its mark two looks after the mp3 files: a single early look would have called it "no picture"
        self.mock.thumb_rule = lambda name, data: name.endswith((".mp3", ".m4a"))
        self.mock.slow_thumbs = {"test5-m4a-jpeg.m4a": 2}
        r = self.run_cli("covertest")
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertEqual(self.marked(r), "5, 5, 6, 6")
        self.assertEqual(self.table(r)[4][0], "picture")
        self.assertVerdicts(r, "pCloud has a small picture for it.", "pCloud has a small picture for it.")

    def test_a_mark_that_never_came_does_not_hide_a_picture_pcloud_can_make(self):
        self.mock.slow_thumbs = 9  # no mark in any of the four looks; the fake makes the picture all the same
        r = self.run_cli("covertest")
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertEqual(self.marked(r), "0, 0, 0, 0")
        self.assertEqual(self.table(r)[0], ("no picture", "title", 'mp3, JPEG cover (a download with '
                                            'AUDIO_FORMAT="mp3")  [not marked as having a picture, yet pCloud gave a '
                                            "picture link when asked]"))
        # the m4a never gets the mark from the fake, and no picture either
        self.assertVerdicts(r, "pCloud has no small picture for it.", "pCloud does not mark it as having a small "
                            "picture, yet gave a link to one when asked.")

    def test_when_pcloud_makes_no_picture_at_all_it_says_so(self):
        self.mock.thumb_rule = lambda name, data: False
        r = self.run_cli("covertest")
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertEqual({line[0] for line in self.table(r)}, {"no picture"})
        self.assertEqual(self.marked(r), "0, 0, 0, 0")
        self.assertVerdicts(r, "pCloud has no small picture for it.", "pCloud has no small picture for it.")
        self.nothing_left()

    def test_a_picture_for_m4a_is_pointed_out(self):
        self.mock.thumb_rule = lambda name, data: name.endswith((".mp3", ".m4a"))
        r = self.run_cli("covertest")
        self.assertEqual([line[0] for line in self.table(r)], ["picture"] * 6 + ["no picture"])
        self.assertVerdicts(r, "pCloud has a small picture for it.", "pCloud has a small picture for it.")

    def test_a_picture_for_m4a_alone_does_not_speak_of_mp3_as_having_one(self):
        self.mock.thumb_rule = lambda name, data: name.endswith(".m4a")
        r = self.run_cli("covertest")
        self.assertEqual([line[0] for line in self.table(r)], ["no picture"] * 4 + ["picture"] * 2 + ["no picture"])
        self.assertVerdicts(r, "pCloud has a small picture for it.", "pCloud has no small picture for it.")

    def test_a_mark_and_a_picture_that_disagree_are_shown(self):
        self.mock.unmakeable = {"test1-mp3-jpeg.mp3"}  # marked, but the picture cannot be made

        def unmark(method, answer):  # not marked in the list, and yet the picture can be made
            if method == "listfolder":
                for item in answer["metadata"].get("contents") or []:
                    if item.get("name") == "test3-mp3-png.mp3":
                        item["thumb"] = False
            return answer
        self.mock.garble = unmark
        r = self.run_cli("covertest")
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        table = self.table(r)
        self.assertEqual(table[0], ("picture", "title", 'mp3, JPEG cover (a download with AUDIO_FORMAT="mp3")'
                                    "  [marked as having a picture, but pCloud could not make it: code 1014]"))
        self.assertEqual(table[2], ("no picture", "title", "mp3, PNG cover"
                                    "  [not marked as having a picture, yet pCloud gave a picture link when asked]"))
        self.assertVerdicts(r, "pCloud has no small picture for it.", "pCloud marks it as having a small picture, "
                            "but could not make one.")

    def asking(self, plan):
        """Run it while pCloud answers the questions about these sounds' pictures with these errors, one per
        question (then as usual). Returns what it printed and the methods it called; self.asked_at holds when
        (time.monotonic()) each sound was asked about."""
        words = {5002: "Internal error, no servers available. Try again later.", 2000: "Log in failed.",
                 4000: "Too many login tries from this IP address.",
                 3001: "Could not create thumb from the given file."}  # pCloud's docs, getthumblink
        self.asked_at = {}

        def answer(method, answer):
            if method != "getthumblink":
                return answer
            name = self.asked_about()
            self.asked_at.setdefault(name, []).append(time.monotonic())
            if plan.get(name):
                code = plan[name].pop(0)
                return {"result": code, "error": words[code]}
            return answer
        self.mock.garble = answer
        mark = len(self.mock.calls)
        r = self.run_cli("covertest")
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.nothing_left()
        return r, [m for _, m, _ in self.calls_since(mark)]

    def test_an_error_that_is_not_about_the_picture_is_asked_again_and_never_taken_for_no_picture(self):
        # Only 1014 and 3001 say that no picture can be made. A busy server or a login fault says nothing about
        # it: pCloud is asked once more, and when that fails too, the line and the sentence say just that.
        first, fifth = pcloud.COVER_TESTS[0][1], pcloud.COVER_TESTS[4][1]
        failed = ("asking pCloud about its small picture failed (code {}), so the test cannot tell. Run pcloud "
                  "covertest again.")
        # pCloud is busy, twice, when asked about the first sound; it cannot make the fifth one's (3001)
        r, methods = self.asking({"test1-mp3-jpeg.mp3": [5002, 5002], "test5-m4a-jpeg.m4a": [3001]})
        table = self.table(r)
        self.assertEqual(table[0], ("picture", "title", first + "  (asking failed: code 5002)"))
        self.assertEqual(table[4], ("no picture", "no title", fifth + "  (asked for one anyway: code 3001)"))
        # pCloud did answer about the fifth: no picture
        self.assertVerdicts(r, "pCloud has no small picture for it.", failed.format(5002))
        self.assertIn('Code 5002 is pCloud\'s answer "Internal error, no servers available. Try again later."',
                      r.stdout)
        self.assertIn('Code 3001 is pCloud\'s answer "Could not create thumb from the given file."', r.stdout)
        self.assertNotIn("could not make", r.stdout)
        self.assertEqual(methods.count("getthumblink"), 8)  # the first sound twice; a 3001 is not asked again
        # the second question comes after a pause: 5 seconds, 0.05 in the tests (without it: a few thousandths)
        first_two = self.asked_at["test1-mp3-jpeg.mp3"]
        self.assertEqual(len(first_two), 2)
        self.assertGreaterEqual(first_two[1] - first_two[0], 0.045)
        # busy once, then the link: the second answer is the one that counts
        r, methods = self.asking({"test1-mp3-jpeg.mp3": [5002]})
        self.assertEqual(self.table(r)[0], ("picture", "title", first))
        self.assertVerdicts(r, "pCloud has no small picture for it.", "pCloud has a small picture for it.")
        self.assertNotIn("5002", r.stdout)
        self.assertEqual(methods.count("getthumblink"), 8)
        # login errors, for the first and the fifth sound: no new sign-in, the login worked a moment before
        r, methods = self.asking({"test1-mp3-jpeg.mp3": [2000, 2000], "test5-m4a-jpeg.m4a": [4000, 4000]})
        table = self.table(r)
        self.assertEqual(table[0][2], first + "  (asking failed: code 2000)")
        self.assertEqual(table[4][2], fifth + "  (asking failed: code 4000)")
        self.assertVerdicts(r, failed.format(4000), failed.format(2000))
        self.assertNotIn("Sign in", r.stdout)
        self.assertNotIn("login", methods)
        self.assertEqual(methods.count("getthumblink"), 9)

    def test_a_sound_missing_from_pclouds_list_is_pointed_out_and_not_judged(self):
        hidden = {"test1-mp3-jpeg.mp3", "test5-m4a-jpeg.m4a"}

        def hide(method, answer):  # pCloud's list of the folder leaves out two of the test sounds
            if method == "listfolder":
                contents = answer["metadata"].get("contents") or []
                answer["metadata"]["contents"] = [item for item in contents if item.get("name") not in hidden]
            return answer
        self.mock.garble = hide
        mark = len(self.mock.calls)
        r = self.run_cli("covertest")
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        table = self.table(r)
        missing = "  [not in pCloud's list of the folder]"
        # the columns come from pCloud's answer to the upload (the fake's has the mark, and no title)
        self.assertEqual(table[0], ("picture", "no title", pcloud.COVER_TESTS[0][1] + missing))
        self.assertEqual(table[4], ("no picture", "no title", pcloud.COVER_TESTS[4][1] + missing))
        unseen = "it was not in pCloud's list of the folder, so the test could not see it. Run pcloud covertest again."
        self.assertVerdicts(r, unseen, unseen)
        self.assertNotIn("pCloud has a small picture for it", r.stdout)
        self.assertEqual(self.marked(r), "1, 1, 1, 1")  # only what pCloud's list showed is counted
        self.assertIn(self.NOT_LISTED + "2, 2, 2, 2.", r.stdout)
        # what the test cannot see is not asked about; it is removed by its number all the same
        self.assertEqual([m for _, m, _ in self.calls_since(mark)].count("getthumblink"), 5)
        self.nothing_left()

    def hiding(self, name, looks):
        """A garble function: at these of the four looks at the marks (1 to 4), pCloud's list of the folder leaves
        out this test sound."""
        listings = []

        def hide(method, answer):
            if method == "listfolder":
                listings.append(method)
                if len(listings) - 1 in looks:  # the first list of the folder is the one before the uploads
                    contents = answer["metadata"].get("contents") or []
                    answer["metadata"]["contents"] = [item for item in contents if item.get("name") != name]
            return answer
        return hide

    def test_a_sound_missing_from_some_of_pclouds_lists_is_shown_as_the_last_list_that_had_it(self):
        # A list of the folder that leaves out a test sound says nothing about it: its line shows what the last list
        # that had it showed, the counts leave it out and a line says so, a mark is compared only between two lists
        # that both have the sound, and there is a verdict only for a sound that the last list has.
        last = "  [not in pCloud's last list of the folder]"
        # left out at the last look: shown as the third look showed it (mark and title), not judged, not asked about
        self.mock.garble = self.hiding("test3-mp3-png.mp3", {4})
        mark = len(self.mock.calls)
        r = self.run_cli("covertest")
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertEqual(self.table(r)[2], ("picture", "title", "mp3, PNG cover" + last))
        self.assertEqual(self.marked(r), "2, 2, 2, 1")
        self.assertIn(self.NOT_LISTED + "0, 0, 0, 1.", r.stdout)
        self.assertNotIn("still changing", r.stdout)  # no mark changed
        self.assertVerdicts(r, "pCloud has no small picture for it.", "pCloud has a small picture for it.")
        self.assertEqual([m for _, m, _ in self.calls_since(mark)].count("getthumblink"), 6)
        self.nothing_left()
        # left out at the second look only: the counts and that line say so, and nothing else changes
        self.mock.garble = self.hiding("test1-mp3-jpeg.mp3", {2})
        r = self.run_cli("covertest")
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertEqual(self.table(r)[0], ("picture", "title", 'mp3, JPEG cover (a download with AUDIO_FORMAT="mp3")'))
        self.assertEqual(self.marked(r), "2, 1, 2, 2")
        self.assertIn(self.NOT_LISTED + "0, 1, 0, 0.", r.stdout)
        self.assertNotIn("still changing", r.stdout)
        self.assertVerdicts(r, "pCloud has no small picture for it.", "pCloud has a small picture for it.")
        self.nothing_left()
        # the first sound left out at the last look, while the third gets its mark at that look: that change is seen
        self.mock.slow_thumbs = {"test3-mp3-png.mp3": 3}
        self.mock.garble = self.hiding("test1-mp3-jpeg.mp3", {4})
        r = self.run_cli("covertest")
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        table = self.table(r)
        self.assertEqual(table[0], ("picture", "title", 'mp3, JPEG cover (a download with AUDIO_FORMAT="mp3")' + last))
        self.assertEqual(table[2], ("picture", "title", "mp3, PNG cover"))
        self.assertEqual(self.marked(r), "1, 1, 1, 1")
        self.assertIn(self.NOT_LISTED + "0, 0, 0, 1.", r.stdout)
        self.assertIn("The marks were still changing at the end", r.stdout)
        self.assertVerdicts(r, "pCloud has no small picture for it.", "it was not in pCloud's last list of the "
                            "folder, so the test cannot tell. Run pcloud covertest again.")
        self.nothing_left()
        # the LAST list that had it, not the first: its mark comes at the third look, and the fourth leaves it out
        self.mock.slow_thumbs = {"test1-mp3-jpeg.mp3": 2}
        self.mock.garble = self.hiding("test1-mp3-jpeg.mp3", {4})
        r = self.run_cli("covertest")
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertEqual(self.table(r)[0], ("picture", "title", 'mp3, JPEG cover (a download with AUDIO_FORMAT="mp3")'
                                            + last))
        self.assertEqual(self.marked(r), "1, 1, 2, 1")
        self.assertNotIn("still changing", r.stdout)  # it is not in both of the last two lists
        self.nothing_left()
        # left out of the last two lists: still shown as the list before them showed it, not as the upload answer
        self.mock.slow_thumbs = 0
        self.mock.garble = self.hiding("test1-mp3-jpeg.mp3", {3, 4})
        r = self.run_cli("covertest")
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertEqual(self.table(r)[0], ("picture", "title", 'mp3, JPEG cover (a download with AUDIO_FORMAT="mp3")'
                                            + last))
        self.assertIn(self.NOT_LISTED + "0, 0, 1, 1.", r.stdout)
        self.assertVerdicts(r, "pCloud has no small picture for it.", "it was not in pCloud's last list of the "
                            "folder, so the test cannot tell. Run pcloud covertest again.")
        self.nothing_left()

    def test_a_lost_answer_about_a_picture_ends_the_test(self):
        # No answer is no connection: the test ends there, the question is not asked again and nothing is said
        # about the picture. The clean-up removes the test sounds all the same.
        def lose(method, answer):
            return NO_ANSWER if method == "getthumblink" else answer
        self.mock.garble = lose
        mark = len(self.mock.calls)
        r = self.run_cli("covertest")
        self.assertEqual(r.returncode, 1, r.stdout + r.stderr)
        self.assertIn("Could not reach pCloud", r.stderr)
        self.assertEqual([m for _, m, _ in self.calls_since(mark)].count("getthumblink"), 1)
        self.assertNotIn("(asking failed", r.stdout)
        self.assertIn("The test sounds are removed again", r.stdout)
        self.nothing_left()

    def test_an_upload_that_fails_still_removes_what_was_sent(self):
        self.mock.upload_error = (3, 2008)  # the fourth upload is refused
        r = self.run_cli("covertest")
        self.assertEqual(r.returncode, 1, r.stdout + r.stderr)
        self.assertIn("pCloud says: User is over quota.", r.stderr)
        self.assertNotIn("What pCloud made of them", r.stdout)
        self.assertEqual(self.mock.removed, self.NAMES[:3])
        self.nothing_left()
        self.assertIn("The test sounds are removed again", r.stdout)

    def test_when_nothing_was_sent_nothing_is_said_to_be_removed(self):
        self.mock.upload_error = (0, 2008)  # the very first upload is refused
        r = self.run_cli("covertest")
        self.assertEqual(r.returncode, 1, r.stdout + r.stderr)
        self.assertIn("pCloud says: User is over quota.", r.stderr)
        self.assertEqual(self.mock.removed, [])
        self.nothing_left()  # the folder it made is gone again
        self.assertNotIn("The test sounds are removed again", r.stdout)
        self.assertNotIn("clean-up", r.stdout)

    def test_an_upload_that_arrived_although_its_answer_was_lost_is_removed_too(self):
        seen = []

        def lose(method, answer):  # the third upload is stored, and then the connection goes without an answer
            if method == "uploadfile":
                seen.append(method)
                if len(seen) == 3:
                    return NO_ANSWER
            return answer
        self.mock.garble = lose
        r = self.run_cli("covertest")
        self.assertEqual(r.returncode, 1, r.stdout + r.stderr)
        self.assertIn("Could not reach pCloud", r.stderr)
        self.assertEqual(self.mock.removed, self.NAMES[:3])  # the third one by its name and size
        self.nothing_left()
        self.assertIn("The test sounds are removed again", r.stdout)
        self.assertNotIn("still has something in it", r.stdout)
        self.assertNotIn("clean-up", r.stdout)

    def test_an_upload_whose_answer_was_lost_counts_when_the_clean_up_fails(self):
        # An upload whose answer never came may be in pCloud all the same, until the clean-up has looked through the
        # folder for it; an upload that pCloud refused is not. pCloud refuses removals from the start here (none is
        # asked for before the clean-up).
        refused = "The clean-up did not finish (pCloud says: Internal error. Try again later.): "
        for lose_it, refuse, where, files, removed in (
                # three uploads were answered and the fourth may be there too: up to four, and not for sure
                (True, 5000, f"up to 4 of the test sounds may still be in pCloud, in {self.FOLDER}", 4, False),
                # the fourth upload was refused: exactly three, for sure
                (False, 5000, f"3 of the test sounds are still in pCloud, in {self.FOLDER}", 3, False),
                # the fourth was found and removed by its name and size: only the folder is left
                (True, {"deletefolder": 5000}, f"the folder {self.FOLDER} is still in pCloud", 0, True)):
            with self.subTest(lose_it=lose_it, refuse=refuse):
                seen = []

                def lose(method, answer, seen=seen):  # the fourth upload is stored and its answer is lost
                    if method == "uploadfile":
                        seen.append(method)
                        if len(seen) == 4:
                            return NO_ANSWER
                    return answer
                self.mock.garble = lose if lose_it else None
                self.mock.upload_error = None if lose_it else (3, 2008)  # or the fourth upload is refused
                self.mock.delete_error = refuse
                r = self.run_cli("covertest")
                self.assertEqual(r.returncode, 1, r.stdout + r.stderr)
                self.assertIn("Could not reach pCloud" if lose_it else "pCloud says: User is over quota.", r.stderr)
                self.assertEqual(self.clean_up_line(r), f"{refused}{where}. {self.LEFT}")
                self.assertEqual(len(self.mock.files), files)
                self.assertEqual("The test sounds are removed again" in r.stdout, removed)
                self.mock.garble, self.mock.upload_error, self.mock.delete_error = None, None, None
                r = self.run_cli("covertest")
                self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
                self.nothing_left()

    def test_a_test_sound_that_pcloud_stored_under_another_name_is_removed_too(self):
        # A file of the owner's has the first sound's name, so pCloud stores that upload as "test1-mp3-jpeg (1).mp3",
        # and the answer is lost on the way: its size and pCloud's way of changing a name tell it apart.
        namesake = self.mock.add_file(f"{self.FOLDER}/test1-mp3-jpeg.mp3", data=b"something else under that name")
        sound = self.sound("test1-mp3-jpeg.mp3")
        others = [self.mock.add_file(f"{self.FOLDER}/{name}", data=data) for name, data in (
            ("test1-mp3-jpeg (2).mp3", sound[:-1]),  # pCloud's kind of name, another size
            ("test1-mp3-jpeg (2a).mp3", sound),  # the same sound, under names that pCloud does not give
            ("test1-mp3-jpeg(3).mp3", sound),
            ("test1-mp3-jpeg (4).m4a", sound),
            ("test1-mp3-jpeg.mp3 (5)", sound),
            ("test1-mp3-jpeg (١).mp3", sound),  # an Arabic-Indic one: pCloud's digits are 0 to 9
        )]

        def lose(method, answer):
            if method == "uploadfile" and answer["metadata"][0]["name"] == "test1-mp3-jpeg (1).mp3":
                return NO_ANSWER
            return answer
        self.mock.garble = lose
        r = self.run_cli("covertest")
        self.assertEqual(r.returncode, 1, r.stdout + r.stderr)
        self.assertIn("Could not reach pCloud", r.stderr)
        self.assertEqual(self.mock.removed, ["test1-mp3-jpeg (1).mp3"])
        self.assertEqual(sorted(self.mock.files), sorted([namesake, *others]))
        self.assertIn("The test sounds are removed again", r.stdout)
        self.assertIn(f"The folder {self.FOLDER} still has something in it, so it was left in pCloud.", r.stdout)
        # ones that a run cut short left there under such names go at the start of the next run, with more than
        # one digit too
        self.mock.add_file(f"{self.FOLDER}/test5-m4a-jpeg (1).m4a", data=self.sound("test5-m4a-jpeg.m4a"))
        self.mock.add_file(f"{self.FOLDER}/test1-mp3-jpeg (10).mp3", data=sound)
        self.mock.garble = None
        r = self.run_cli("covertest")
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertEqual(self.mock.removed[1:3], ["test5-m4a-jpeg (1).m4a", "test1-mp3-jpeg (10).mp3"])
        self.assertEqual(len(self.mock.removed), 10)
        self.assertEqual(sorted(self.mock.files), sorted([namesake, *others]))

    def test_a_folder_whose_number_never_came_is_mentioned_and_the_next_run_removes_it(self):
        def lose(method, answer):  # pCloud makes the folder, and its answer is lost on the way
            return NO_ANSWER if method == "createfolderifnotexists" else answer
        self.mock.garble = lose
        r = self.run_cli("covertest")
        self.assertEqual(r.returncode, 1, r.stdout + r.stderr)
        self.assertIn("Could not reach pCloud", r.stderr)
        self.assertIn(self.MAYBE, r.stdout)
        self.assertNotIn("Uploading", r.stdout)
        self.assertIn(self.FOLDER, self.mock.folders)
        self.mock.garble = None
        r = self.run_cli("covertest")
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertNotIn("may be in pCloud", r.stdout)
        self.nothing_left()
        # An error answer made no folder, a login error too (and the folder is asked for without signing in again).
        # (The fake does make the folder before its answer is bent here; a real refusal would not.)
        for code, words in ((2003, "Access denied. You do not have permissions to preform this operation."),
                            (2000, "Log in failed.")):
            with self.subTest(code=code):
                def refuse(method, answer, code=code, words=words):
                    return {"result": code, "error": words} if method == "createfolderifnotexists" else answer
                self.mock.garble = refuse
                r = self.run_cli("covertest")
                self.assertEqual(r.returncode, 1, r.stdout + r.stderr)
                self.assertIn(f"pCloud says: {words}", r.stderr)
                self.assertNotIn("may be in pCloud", r.stdout)
                self.assertNotIn("Sign in again", r.stdout)

    def test_a_folder_whose_number_never_came_is_kept_when_a_file_of_the_owners_is_in_it(self):
        # The folder may hold more than test sounds, so the line does not call it empty or promise to remove it.
        mine = self.mock.add_file(f"{self.FOLDER}/My own notes.mp3", data=b"the owner's own file")

        def lose(method, answer):  # pCloud answers the request for the folder, and the answer is lost on the way
            return NO_ANSWER if method == "createfolderifnotexists" else answer
        self.mock.garble = lose
        r = self.run_cli("covertest")
        self.assertEqual(r.returncode, 1, r.stdout + r.stderr)
        self.assertIn("Could not reach pCloud", r.stderr)
        self.assertIn(self.MAYBE, r.stdout)
        self.assertNotIn("empty", r.stdout)
        self.assertNotIn("pCloud app", r.stdout)
        # the next run, as that line says: the folder stays, with his file in it
        self.mock.garble = None
        r = self.run_cli("covertest")
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertIn(f"The folder {self.FOLDER} still has something in it, so it was left in pCloud.", r.stdout)
        self.assertEqual(list(self.mock.files), [mine])
        self.assertIn(self.FOLDER, self.mock.folders)

    def test_a_sign_in_that_loses_its_connection_says_nothing_about_a_folder(self):
        # The saved login has lapsed and the sign-in loses its connection: pCloud was never asked for the folder.
        self.mock.expire_tokens()

        def lose(method, answer):
            return NO_ANSWER if method in ("getdigest", "login") else answer
        self.mock.garble = lose
        mark = len(self.mock.calls)
        r = self.run_cli("covertest", stdin=LOGIN)
        self.assertEqual(r.returncode, 1, r.stdout + r.stderr)
        self.assertIn("Your pCloud login has expired. Sign in again.", r.stdout)
        self.assertIn("Could not reach pCloud", r.stderr)
        self.assertNotIn("may be in pCloud", r.stdout)
        self.assertNotIn("createfolderifnotexists", [m for _, m, _ in self.calls_since(mark)])
        self.assertNotIn(self.FOLDER, self.mock.folders)

    def test_a_clean_up_that_fails_says_what_is_left_and_the_next_run_clears_it(self):
        self.mock.delete_error = 5000
        r = self.run_cli("covertest")
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertEqual(len(self.table(r)), 7)
        self.assertIn("The clean-up did not finish (pCloud says: Internal error. Try again later.): 7 of the test "
                      f"sounds are still in pCloud, in {self.FOLDER}. {self.LEFT}", r.stdout)
        self.assertNotIn("The test sounds are removed again", r.stdout)
        self.assertEqual(len(self.mock.files), 7)
        self.mock.delete_error = None
        r = self.run_cli("covertest")
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.nothing_left()
        self.assertEqual(len(self.mock.removed), 14)

    def test_when_only_the_folder_cannot_be_removed_it_says_just_that(self):
        self.mock.delete_error = {"deletefolder": 5000}
        r = self.run_cli("covertest")
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertIn("The test sounds are removed again", r.stdout)
        self.assertIn("The clean-up did not finish (pCloud says: Internal error. Try again later.): the folder "
                      f"{self.FOLDER} is still in pCloud. {self.LEFT}", r.stdout)
        self.assertEqual(self.mock.files, {})
        self.assertIn(self.FOLDER, self.mock.folders)
        self.mock.delete_error = None
        r = self.run_cli("covertest")
        self.assertNotIn("clean-up", r.stdout)
        self.nothing_left()

    def test_a_removal_whose_answer_never_came_may_have_gone_through(self):
        # pCloud removes the file (or the folder) and its answer is lost on the way: the clean-up cannot know
        # whether that one went through, so it says "may".
        for lost, where, files in ((3, f"up to 5 of the test sounds may still be in pCloud, in {self.FOLDER}", 4),
                                   (7, f"1 of the test sounds may still be in pCloud, in {self.FOLDER}", 0),
                                   ("deletefolder", f"the folder {self.FOLDER} may still be in pCloud", 0)):
            with self.subTest(lost=lost):
                removals = []

                def lose(method, answer, lost=lost, removals=removals):
                    if method == "deletefile":
                        removals.append(method)
                    if method in ("deletefile", "deletefolder") and lost in (method, len(removals)):
                        return NO_ANSWER
                    return answer
                self.mock.garble = lose
                r = self.run_cli("covertest")
                self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
                line = self.clean_up_line(r)
                self.assertTrue(line.startswith("The clean-up did not finish (Could not reach pCloud"), line)
                self.assertTrue(line.endswith(f"): {where}. {self.LEFT}"), line)
                self.assertEqual(len(self.mock.files), files)  # the one whose answer was lost went through
                self.assertEqual(self.FOLDER in self.mock.folders, lost != "deletefolder")
                self.mock.garble = None
                r = self.run_cli("covertest")
                self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
                self.nothing_left()
        # a removal that pCloud refuses did not go through: then it is sure, here about the last test sound
        removals = []

        def refuse_the_last(method, answer):
            if method == "deletefile":
                removals.append(method)
                if len(removals) == 6:
                    self.mock.delete_error = {"deletefile": 5000}  # the next removal is refused
            return answer
        self.mock.garble = refuse_the_last
        r = self.run_cli("covertest")
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertEqual(self.clean_up_line(r), "The clean-up did not finish (pCloud says: Internal error. Try again "
                                                f"later.): 1 of the test sounds is still in pCloud, in {self.FOLDER}. "
                                                f"{self.LEFT}")
        self.assertEqual(len(self.mock.files), 1)
        self.mock.garble, self.mock.delete_error = None, None
        r = self.run_cli("covertest")
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.nothing_left()

    def test_what_is_gone_already_counts_as_removed(self):
        def gone(method, answer):  # pCloud removes it and then says it is not there (or someone else removed it)
            if method == "deletefile":
                return {"result": 2009, "error": "File not found."}
            if method == "deletefolder":
                return {"result": 2005, "error": "Directory does not exist."}
            return answer
        self.mock.garble = gone
        r = self.run_cli("covertest")
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertIn("The test sounds are removed again", r.stdout)
        self.assertNotIn("clean-up", r.stdout)
        self.assertEqual(self.mock.files, {})

    def test_an_answer_out_of_shape_ends_with_a_plain_message_and_what_was_sent_is_removed(self):
        seen = []

        def bend(method, answer):  # the second upload is answered without the file's details
            if method == "uploadfile":
                seen.append(method)
                if len(seen) == 2:
                    answer["metadata"] = []
            return answer
        self.mock.garble = bend
        r = self.run_cli("covertest")
        self.assertEqual(r.returncode, 1, r.stdout + r.stderr)
        self.assertIn("pCloud answered in a way this test does not expect (IndexError", r.stderr)
        self.assertNotIn("Traceback", r.stderr)
        # the first sound is removed by its number, the second (whose number never arrived) by its name and size
        self.assertEqual(self.mock.removed, self.NAMES[:2])
        self.nothing_left()
        self.assertIn("The test sounds are removed again", r.stdout)

    def test_an_upload_answered_without_the_files_number_is_removed_by_its_name_and_size(self):
        seen = []

        def bend(method, answer):  # the second upload is answered without the number pCloud gave the file
            if method == "uploadfile":
                seen.append(method)
                if len(seen) == 2:
                    del answer["metadata"][0]["fileid"]
            return answer
        self.mock.garble = bend
        r = self.run_cli("covertest")
        self.assertEqual(r.returncode, 1, r.stdout + r.stderr)
        self.assertIn("pCloud answered in a way this test does not expect (KeyError", r.stderr)
        self.assertNotIn("Traceback", r.stderr)
        # no more uploads after it; the first is removed by its number, the second by its name and size
        self.assertEqual(self.mock.methods().count("uploadfile"), 2)
        self.assertEqual(self.mock.removed, self.NAMES[:2])
        self.nothing_left()
        self.assertIn("The test sounds are removed again", r.stdout)

    def test_the_clean_up_waits_at_most_30_seconds_for_each_answer(self):
        # A connection that hangs at the clean-up would otherwise keep him waiting two minutes per request: for
        # seven test sounds, a quarter of an hour. The test itself waits as long as any other command.
        code = ("import sys, pcloud\n"
                "real = pcloud._call\n"
                "def told(host, method, params=None, upload=None, timeout=120, *args, **kwargs):\n"
                "    print('CALL', method, timeout, file=sys.stderr, flush=True)\n"
                "    return real(host, method, params, upload, timeout, *args, **kwargs)\n"
                "pcloud._call = told\n"
                "sys.exit(pcloud.main(['covertest']))\n")
        mark = len(self.mock.calls)
        r = subprocess.run([sys.executable, "-c", code], cwd=YT2PCLOUD, input="", text=True, capture_output=True,
                           env=self.env, timeout=60, start_new_session=True)
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertIn("The test sounds are removed again", r.stdout)
        calls = [line.split()[1:] for line in r.stderr.splitlines() if line.startswith("CALL ")]
        self.assertEqual([m for m, _ in calls], [m for _, m, _ in self.calls_since(mark)])  # all of them, in order
        first_removal = [m for m, _ in calls].index("deletefile")  # no test sound of an earlier run was there
        self.assertEqual({m for m, _ in calls[first_removal:]}, {"deletefile", "listfolder", "deletefolder"})
        self.assertEqual({t for _, t in calls[first_removal:]}, {"30"})
        self.assertEqual({t for m, t in calls[:first_removal] if m in ("uploadfile", "listfolder")}, {"120"})
        self.nothing_left()

    def test_a_clean_up_that_cannot_read_pclouds_answer_says_so_plainly(self):
        seen = []

        def bend(method, answer):  # the list of the folder comes without its contents' details, at the clean-up
            if method == "listfolder":
                seen.append(method)
                if len(seen) == 6:
                    answer["metadata"] = "?"
            return answer
        self.mock.garble = bend
        r = self.run_cli("covertest")
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertNotIn("Traceback", r.stderr)
        self.assertIn("The clean-up did not finish (pCloud answered in a way this test does not expect): the folder "
                      f"{self.FOLDER} is still in pCloud. {self.LEFT}", r.stdout)
        self.assertNotIn("The test sounds are removed again", r.stdout)  # it could not look whether one is left
        self.assertEqual(self.mock.files, {})  # its own uploads went first, by their numbers

    def stopped(self, wait_for, stdin=subprocess.DEVNULL):
        """Run it for real, press Ctrl+C once wait_for() says so, and return (exit code, what it printed after
        what wait_for() read). stdin=subprocess.PIPE: a keyboard that types nothing, so a question waits."""
        run = subprocess.Popen([sys.executable, PCLOUD_PY, "covertest"], stdin=stdin, text=True,
                               stdout=subprocess.PIPE, stderr=subprocess.PIPE, env=self.env, start_new_session=True,
                               preexec_fn=lambda: signal.signal(signal.SIGINT, signal.SIG_DFL))
        self.addCleanup(run.kill)
        wait_for(run)
        # Half a second on, it is waiting (for pCloud, or for the time to pass) and not in the middle of
        # tidying up after a request: Python drops a Ctrl+C that lands just there, whatever the script does.
        time.sleep(0.5)
        run.send_signal(signal.SIGINT)
        rest, errors = run.communicate(timeout=60)
        self.assertNotIn("Traceback", errors)
        return run.returncode, rest

    def test_ctrl_c_in_the_middle_still_removes_the_test_sounds(self):
        del self.env["YT2PCLOUD_COVERTEST_QUICK"]  # so that it really waits, and can be stopped while it does

        def until_it_waits(run):
            shown = ""
            while "Giving pCloud 20 seconds to look at them" not in shown:
                line = run.stdout.readline()
                self.assertTrue(line, shown)  # it ended before it got there
                shown += line
            self.assertEqual(len(self.mock.files), 7)
        code, rest = self.stopped(until_it_waits)
        self.assertEqual(code, 130, rest)
        self.assertNotIn("What pCloud made of them", rest)
        self.assertIn("The test sounds are removed again", rest)
        self.nothing_left()

    def test_ctrl_c_during_the_clean_up_says_what_is_left_and_the_next_run_clears_it(self):
        removing = threading.Event()

        def slow(method, answer):  # the third removal takes its time
            if method == "deletefile" and len(self.mock.removed) == 3:
                removing.set()
                time.sleep(3)
            return answer
        self.mock.garble = slow
        code, rest = self.stopped(lambda run: self.assertTrue(removing.wait(60)))
        self.assertEqual(code, 130, rest)
        self.assertIn("What pCloud made of them", rest)
        # the removal that was cut off may have gone through (here it did), so it is "up to"
        self.assertIn(f"The clean-up did not finish (it was stopped): up to 5 of the test sounds may still be in "
                      f"pCloud, in {self.FOLDER}. {self.LEFT}", rest)
        self.assertNotIn("The test sounds are removed again", rest)
        self.assertNotIn("Copy everything", rest)
        self.assertEqual(len(self.mock.files), 4)  # the third went through at pCloud's end after all
        self.mock.garble = None
        r = self.run_cli("covertest")
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.nothing_left()

    def test_ctrl_c_while_the_folder_is_made_says_the_folder_may_be_there(self):
        making = threading.Event()

        def slow(method, answer):  # pCloud has made the folder, and its answer takes its time
            if method == "createfolderifnotexists":
                making.set()
                time.sleep(3)
            return answer
        self.mock.garble = slow
        code, rest = self.stopped(lambda run: self.assertTrue(making.wait(60)))
        self.assertEqual(code, 130, rest)
        self.assertIn(self.MAYBE, rest)
        self.assertNotIn("Uploading", rest)
        self.assertIn(self.FOLDER, self.mock.folders)
        self.mock.garble = None
        r = self.run_cli("covertest")
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.nothing_left()

    def test_ctrl_c_at_the_sign_in_says_nothing_about_a_folder(self):
        # Not signed in: pCloud is asked for the folder only after the sign-in, so stopping it at the question for
        # the email leaves no folder, and nothing is said about one.
        os.remove(self.config)
        mark = len(self.mock.calls)

        def at_the_email_question(run):
            shown = ""
            while "pCloud email" not in shown:
                letter = run.stdout.read(1)
                self.assertTrue(letter, shown)  # it ended before it asked
                shown += letter
            self.assertIn("You are not signed in to pCloud yet.", shown)
        code, rest = self.stopped(at_the_email_question, stdin=subprocess.PIPE)
        self.assertEqual(code, 130, rest)
        self.assertNotIn("may be in pCloud", rest)
        self.assertNotIn("clean-up", rest)
        self.assertEqual(self.calls_since(mark), [])
        self.assertNotIn(self.FOLDER, self.mock.folders)

    def test_without_the_test_sounds_nothing_is_sent(self):
        alone = os.path.join(self.tmp, "elsewhere", "pcloud.py")
        os.makedirs(os.path.dirname(alone))
        shutil.copy(PCLOUD_PY, alone)
        mark = len(self.mock.calls)
        r = subprocess.run([sys.executable, alone, "covertest"], input="", text=True, capture_output=True,
                           env=self.env, timeout=60)
        self.assertEqual(r.returncode, 1, r.stdout + r.stderr)
        self.assertIn(f"The test sounds are not in {os.path.join(os.path.dirname(alone), 'covertest')}.", r.stderr)
        self.assertEqual(self.calls_since(mark), [])


class UploadTests(Base):
    def setUp(self):
        super().setUp()
        self.logged_in()

    def test_ask_no_uploads_nothing(self):
        r = self.run_cli("ask", self.song(), stdin="\n")
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertNotIn("uploadfile", self.mock.methods())
        self.assertIn("stays on the phone", r.stdout)

    def test_ask_yes_uploads_to_my_music_and_adds_to_playlists(self):
        song = self.song("Transformers ⧸ Cello Cover.m4a")
        r = self.run_cli("ask", song, stdin="y\n1,n\nRoad trip\n")
        self.assertEqual(r.returncode, 0, r.stderr)
        files = self.mock.files_in("/My Music")
        self.assertEqual(list(files), ["Transformers ⧸ Cello Cover.m4a"])
        fileid = files["Transformers ⧸ Cello Cover.m4a"]["id"]
        with open(song, "rb") as f:
            self.assertEqual(files["Transformers ⧸ Cello Cover.m4a"]["data"], f.read())
        # a broken-off upload must not leave half a song behind, and the song keeps its own date
        self.assertEqual(files["Transformers ⧸ Cello Cover.m4a"]["nopartial"], "1")
        self.assertEqual(files["Transformers ⧸ Cello Cover.m4a"]["mtime"], str(int(os.path.getmtime(song))))
        self.assertEqual(self.mock.playlist("Chill")["files"], [fileid])
        self.assertEqual(self.mock.playlist("Road trip")["files"], [fileid])
        self.assertEqual(self.mock.playlist("Gym")["files"], [])
        self.assertNotIn("Most Listened", r.stdout)  # pCloud's own automatic playlists are hidden

    def test_ask_enter_means_no_playlist(self):
        r = self.run_cli("ask", self.song(), stdin="y\n\n")
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertEqual(len(self.mock.files_in("/My Music")), 1)
        self.assertNotIn("collection_linkfiles", self.mock.methods())

    def test_a_long_recording_arrives_intact(self):
        data = os.urandom(900_000) + b"the end"  # several pieces of the piece-by-piece upload
        song = self.song("Long mix.m4a", data)
        r = self.run_cli("send", song)
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertEqual(self.mock.files_in("/My Music")["Long mix.m4a"]["data"], data)

    def test_same_file_twice_is_not_uploaded_twice(self):
        song = self.song()
        self.run_cli("ask", song, stdin="y\n\n")
        # the second time there is nothing to upload, so it goes straight to the playlists
        r = self.run_cli("ask", song, stdin="2\n")
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertIn("Already in pCloud: /My Music/Song.m4a", r.stdout)
        self.assertNotIn("Upload", r.stdout)
        self.assertEqual(self.mock.methods().count("uploadfile"), 1)
        self.assertEqual(len(self.mock.playlist("Gym")["files"]), 1)

    def test_different_file_with_same_name_is_kept_as_a_copy(self):
        self.run_cli("ask", self.song(data=b"one"), stdin="y\n\n")
        r = self.run_cli("ask", self.song(data=b"two two"), stdin="y\n\n")
        self.assertIn("A song with this name is already in pCloud: /My Music/Song.m4a", r.stdout)
        self.assertIn("again, as a second copy", r.stdout)
        self.assertEqual(sorted(self.mock.files_in("/My Music")), ["Song (1).m4a", "Song.m4a"])

    def test_declining_a_second_copy_still_offers_the_playlists(self):
        self.run_cli("ask", self.song(data=b"one"), stdin="y\n\n")
        first = self.mock.files_in("/My Music")["Song.m4a"]["id"]
        r = self.run_cli("ask", self.song(data=b"two two"), stdin="n\n1\n")
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertEqual(self.mock.methods().count("uploadfile"), 1)
        self.assertEqual(self.mock.playlist("Chill")["files"], [first])

    def test_the_same_song_is_recognised_despite_punctuation_folder_and_format(self):
        # yt-dlp saved the title "Song: Live?" as "Song： Live？"; an older upload is an .mp3 in a sub-folder
        existing = self.mock.add_file("/My Music/Old stuff/Song： Live？.mp3", b"old", created=1793664000)
        r = self.run_cli("ask", self.song("song - live.m4a"), stdin="\n2\n")
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertIn("already in pCloud: /My Music/Old stuff/Song： Live？.mp3", r.stdout)
        self.assertIn("Upload song - live.m4a as well? pCloud will then have both. [y/N]", r.stdout)
        self.assertIn("uploaded ", r.stdout)
        self.assertIn(" Nov 2026", r.stdout)
        self.assertNotIn("uploadfile", self.mock.methods())
        self.assertEqual(self.mock.playlist("Gym")["files"], [existing])

    def test_an_mp3_of_a_song_that_pcloud_has_as_m4a_is_not_called_a_second_copy(self):
        # downloads are mp3 now; the same song from before that is in pCloud as an m4a
        self.mock.add_file("/My Music/Song.m4a", b"the older download")
        r = self.run_cli("ask", self.song("Song.mp3"), stdin="y\n\n")
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertIn("A song with this name is already in pCloud: /My Music/Song.m4a", r.stdout)
        self.assertIn("\nUpload Song.mp3 as well? pCloud will then have both. [y/N] ", r.stdout)
        self.assertNotIn("again", r.stdout)
        self.assertNotIn("in pCloud it is called", r.stdout)  # it keeps its own name
        self.assertEqual(sorted(self.mock.files_in("/My Music")), ["Song.m4a", "Song.mp3"])

    def test_saying_no_to_the_mp3_uses_the_m4a_that_is_there(self):
        first = self.mock.add_file("/My Music/Song.m4a", b"the older download")
        r = self.run_cli("ask", self.song("Song.mp3"), stdin="\n1\n")
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertIn("Not uploaded. Using what is already in pCloud.", r.stdout)
        self.assertNotIn("again", r.stdout)
        self.assertNotIn("uploadfile", self.mock.methods())
        self.assertEqual(self.mock.playlist("Chill")["files"], [first])

    def test_a_file_of_the_very_same_name_counts_before_one_of_another_kind(self):
        # pCloud has the song as m4a and as an mp3 of another size: a new mp3 would be a second copy
        self.mock.add_file("/My Music/Song.m4a", b"the older download")
        self.mock.add_file("/My Music/Song.mp3", b"an mp3 of another size")
        r = self.run_cli("ask", self.song("Song.mp3"), stdin="y\n\n")
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertIn("A song with this name is already in pCloud: /My Music/Song.mp3", r.stdout)
        self.assertIn("Upload Song.mp3 again, as a second copy? [y/N]", r.stdout)
        self.assertIn("done (in pCloud it is called Song (1).mp3)", r.stdout)

    def test_several_songs_that_pcloud_has_as_another_kind_of_file(self):
        self.mock.add_file("/My Music/One.m4a", b"1")
        self.mock.add_file("/My Music/Two.m4a", b"2")
        one, two = self.song("One.mp3"), self.song("Two.mp3")
        r = self.run_cli("ask", one, two, stdin="y\n\n")
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertIn("\nUpload these 2 files as well? pCloud will then have both of each. [y/N] ", r.stdout)
        self.assertEqual(sorted(self.mock.files_in("/My Music")), ["One.m4a", "One.mp3", "Two.m4a", "Two.mp3"])

    def test_second_copies_and_other_kinds_of_file_are_asked_about_apart(self):
        # Two.mp3 would be a second copy of the Two.mp3 in pCloud; Three.mp3 and Four.mp3 were never sent
        there = {name: self.mock.add_file(f"/My Music/{name}", name.encode())
                 for name in ("Two.mp3", "Three.m4a", "Four.m4a")}
        songs = [self.song(name, b"another recording") for name in ("Three.mp3", "Two.mp3", "Four.mp3")]
        r = self.run_cli("ask", *songs, stdin="\ny\n1\n")  # no second copy; yes to the other two; into Chill
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertIn("\nUpload Two.mp3 again, as a second copy? [y/N] ", r.stdout)
        self.assertIn("Not uploaded again. Using what is already in pCloud.", r.stdout)
        self.assertIn("\nUpload Three.mp3, Four.mp3 as well? pCloud will then have both of each. [y/N] ", r.stdout)
        self.assertLess(r.stdout.index("as a second copy?"), r.stdout.index("as well?"))
        files = self.mock.files_in("/My Music")
        self.assertEqual(sorted(files), ["Four.m4a", "Four.mp3", "Three.m4a", "Three.mp3", "Two.mp3"])
        self.assertEqual(sorted(self.mock.playlist("Chill")["files"]),
                         sorted([there["Two.mp3"], files["Three.mp3"]["id"], files["Four.mp3"]["id"]]))
        # the other way round: a second copy of Two.mp3, and the mp3 of Five is not wanted
        five = self.mock.add_file("/My Music/Five.m4a", b"5")
        r = self.run_cli("ask", self.song("Five.mp3"), self.song("Two.mp3", b"a third recording"), stdin="y\n\n2\n")
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertIn("\nUpload Two.mp3 again, as a second copy? [y/N] ", r.stdout)
        self.assertIn("\nUpload Five.mp3 as well? pCloud will then have both. [y/N] ", r.stdout)
        self.assertIn("Not uploaded. Using what is already in pCloud.", r.stdout)
        self.assertNotIn("Not uploaded again.", r.stdout)
        files = self.mock.files_in("/My Music")
        self.assertIn("Two (1).mp3", files)
        self.assertNotIn("Five.mp3", files)
        self.assertEqual(sorted(self.mock.playlist("Gym")["files"]), sorted([five, files["Two (1).mp3"]["id"]]))

    def test_a_new_file_and_a_second_copy_are_two_questions(self):
        # picked together: one song is new, the other has the name of a song in pCloud but is another file
        self.mock.add_file("/My Music/Old.m4a", b"the older download")
        new, old = self.song("New.m4a"), self.song("Old.m4a")
        r = self.run_cli("ask", new, old, stdin="y\n\n\n")  # yes to the new one; Enter = no second copy
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertIn("Upload New.m4a to pCloud /My Music? [y/N]", r.stdout)
        self.assertIn("Upload Old.m4a again, as a second copy? [y/N]", r.stdout)
        self.assertEqual(sorted(self.mock.files_in("/My Music")), ["New.m4a", "Old.m4a"])
        r = self.run_cli("ask", old, stdin="y\n\n")  # and when the second copy is wanted, it gets pCloud's name
        self.assertIn("done (in pCloud it is called Old (1).m4a)", r.stdout)
        self.assertEqual(sorted(self.mock.files_in("/My Music")), ["New.m4a", "Old (1).m4a", "Old.m4a"])

    def test_no_to_the_new_file_is_not_called_not_uploaded_again(self):
        twin = self.mock.add_file("/My Music/Old.m4a", b"the older download")
        r = self.run_cli("ask", self.song("New.m4a"), self.song("Old.m4a"), stdin="n\nn\n1\n")
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertIn("Not uploaded: New.m4a.", r.stdout)
        self.assertNotIn("uploadfile", self.mock.methods())
        self.assertEqual(self.mock.playlist("Chill")["files"], [twin])  # the copy he said to use instead

    def test_two_different_files_with_one_name_are_not_both_sent_in_one_go(self):
        first = self.song("Song.m4a", b"a" * 1000, folder=os.path.join(self.tmp, "Music"))
        second = self.song("Song.m4a", b"b" * 2000, folder=os.path.join(self.tmp, "Podcasts"))
        r = self.run_cli("ask", first, second, stdin="y\n\n")
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertIn("Two of these files are called Song.m4a. Only the one in Music is taken", r.stdout)
        self.assertEqual({n: f["size"] for n, f in self.mock.files_in("/My Music").items()}, {"Song.m4a": 1000})

    def test_send_uses_the_very_same_file_wherever_it_is_in_the_upload_folder(self):
        song = self.song("Old.m4a", b"x" * 500)
        fileid = self.mock.add_file("/My Music/Rock/Old.m4a", b"x" * 500)  # he moved it into a folder of its own
        r = self.run_cli("send", song, self.song("New.m4a"), "-p", "Chill")
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertIn("Already in pCloud: /My Music/Rock/Old.m4a", r.stdout)
        self.assertEqual(list(self.mock.files_in("/My Music")), ["New.m4a"])  # only the new one was sent
        self.assertEqual(self.mock.methods().count("uploadfile"), 1)
        new_id = self.mock.files_in("/My Music")["New.m4a"]["id"]
        self.assertEqual(self.mock.playlist("Chill")["files"], [fileid, new_id])  # both, in the order given

    def test_send_says_so_when_pcloud_kept_the_file_under_another_name(self):
        self.mock.add_file("/My Music/Song.m4a", b"the older download")
        r = self.run_cli("send", self.song())
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertIn("done (in pCloud it is called Song (1).m4a)", r.stdout)

    def test_playlist_numbers_can_be_separated_by_a_space(self):
        r = self.run_cli("ask", self.song(), stdin="y\n1 2\n")
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertEqual(len(self.mock.playlist("Chill")["files"]), 1)
        self.assertEqual(len(self.mock.playlist("Gym")["files"]), 1)

    def test_bad_playlist_choice_is_skipped(self):
        r = self.run_cli("ask", self.song(), stdin="y\n9,x,\u00b2\n")  # (a raised 2 is a digit, but not a number)
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertIn("skipped '9'", r.stdout)
        self.assertIn("skipped 'x'", r.stdout)
        self.assertIn("skipped '\u00b2'", r.stdout)

    def test_expired_login_asks_again_and_carries_on(self):
        self.mock.expire_tokens()
        r = self.run_cli("ask", self.song(), stdin="y\n" + LOGIN + "1\n")
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertIn("expired", r.stdout)
        self.assertEqual(len(self.mock.playlist("Chill")["files"]), 1)
        # the question about uploading came before any sign-in question
        self.assertLess(r.stdout.index("Upload Song.m4a"), r.stdout.index("pCloud email"))

    def test_an_expired_login_still_gets_the_question_about_a_second_copy(self):
        # Without a login the look into pCloud has to wait until after "yes": it must still happen.
        existing = self.mock.add_file("/My Music/Song.m4a", b"the same song with its old, bigger cover")
        self.mock.expire_tokens()
        r = self.run_cli("ask", self.song(), stdin="y\n" + LOGIN + "\n1\n")  # yes; sign in; no second copy; Chill
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertIn("A song with this name is already in pCloud: /My Music/Song.m4a", r.stdout)
        self.assertIn("again, as a second copy", r.stdout)
        self.assertNotIn("uploadfile", self.mock.methods())
        self.assertEqual(list(self.mock.files_in("/My Music")), ["Song.m4a"])
        self.assertEqual(self.mock.playlist("Chill")["files"], [existing])

    def test_an_expired_login_and_a_wanted_second_copy(self):
        self.mock.add_file("/My Music/Song.m4a", b"the same song with its old, bigger cover")
        self.mock.expire_tokens()
        r = self.run_cli("ask", self.song(), stdin="y\n" + LOGIN + "y\n\n")
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertEqual(sorted(self.mock.files_in("/My Music")), ["Song (1).m4a", "Song.m4a"])

    def test_an_expired_login_and_the_very_same_file_in_a_sub_folder(self):
        song = self.song()
        with open(song, "rb") as f:
            existing = self.mock.add_file("/My Music/Albums/Song.m4a", f.read())
        self.mock.expire_tokens()
        r = self.run_cli("ask", song, stdin="y\n" + LOGIN + "2\n")
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertIn("Already in pCloud: /My Music/Albums/Song.m4a", r.stdout)
        self.assertNotIn("uploadfile", self.mock.methods())
        self.assertEqual(self.mock.playlist("Gym")["files"], [existing])

    def test_the_same_file_named_twice_is_one_file(self):
        song = self.song()
        r = self.run_cli("ask", song, song, stdin="y\n1\n")
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertNotIn("these 2 files", r.stdout)
        self.assertEqual(self.mock.methods().count("uploadfile"), 1)
        self.assertEqual(len(self.mock.playlist("Chill")["files"]), 1)

    def test_a_song_that_is_already_in_the_playlist_is_said_so(self):
        song = self.song()
        r = self.run_cli("ask", song, stdin="y\n1\n")
        self.assertIn("added to Chill", r.stdout)
        r = self.run_cli("ask", song, stdin="1,2\n")
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertIn("already in Chill", r.stdout)
        self.assertIn("added to Gym", r.stdout)
        self.assertEqual(len(self.mock.playlist("Chill")["files"]), 1)
        r = self.run_cli("send", song, self.song("Other.m4a"), "-p", "Chill")
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertIn("Chill: 1 added, 1 already there", r.stdout)

    @unittest.skipUnless(sys.platform.startswith("linux"), "needs a file system that takes any bytes in a name")
    def test_a_file_name_that_is_not_text_is_explained_not_crashed_on(self):
        folder = os.path.join(self.tmp, "odd")
        os.makedirs(folder)
        path = os.path.join(os.fsencode(folder), b"Caf\xe9.m4a")  # Latin-1 bytes, not UTF-8
        try:
            with open(path, "wb") as f:
                f.write(b"audio")
        except OSError:
            self.skipTest("this file system refuses such a name")
        r = subprocess.run([sys.executable, PCLOUD_PY, "send", path], capture_output=True, env=self.env, timeout=60)
        self.assertEqual(r.returncode, 1)
        self.assertIn(b"cannot take the name of this file", r.stderr)
        self.assertNotIn(b"Traceback", r.stderr)
        self.assertNotIn("uploadfile", self.mock.methods())

    @unittest.skipUnless(os.name == "posix", "needs a file system that takes a quote in a name")
    def test_a_quote_in_a_file_name_is_sent_as_the_look_alike_that_yt_dlp_writes(self):
        # a straight quote cannot travel inside a file's name; the same file must still be one file in pCloud
        song = self.song('My "Song" live.m4a')
        r = self.run_cli("send", song)
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertEqual(list(self.mock.files_in("/My Music")), ["My \uff02Song\uff02 live.m4a"])
        r = self.run_cli("ask", song, stdin="1\n")
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertIn("Already in pCloud: /My Music/My \uff02Song\uff02 live.m4a", r.stdout)
        self.assertEqual(self.mock.methods().count("uploadfile"), 1)
        # a backslash would be lost on the way too
        other = self.song("AC\\DC.m4a")
        self.run_cli("send", other)
        r = self.run_cli("send", other)
        self.assertIn("Already in pCloud: /My Music/AC\u29f9DC.m4a", r.stdout)
        self.assertIn("AC\u29f9DC.m4a", self.mock.files_in("/My Music"))
        self.assertEqual(self.mock.methods().count("uploadfile"), 2)

    def test_send_with_playlist_name_any_case(self):
        r = self.run_cli("send", self.song(), "-p", "gym")
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertEqual(len(self.mock.playlist("Gym")["files"]), 1)

    def test_send_unknown_playlist_uploads_nothing_and_lists_names(self):
        r = self.run_cli("send", self.song(), "-p", "Nope")
        self.assertEqual(r.returncode, 1)
        self.assertIn("Chill, Gym", r.stderr)
        self.assertNotIn("uploadfile", self.mock.methods())

    def test_several_files_one_question(self):
        a, b = self.song("A.m4a"), self.song("B.m4a")
        r = self.run_cli("ask", a, b, stdin="y\n1\n")
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertIn("these 2 files", r.stdout)
        self.assertEqual(len(self.mock.playlist("Chill")["files"]), 2)

    def test_folder_can_be_changed(self):
        r = self.run_cli("folder", "Music/From YouTube")
        self.assertEqual(r.returncode, 0, r.stderr)
        self.run_cli("send", self.song())
        self.assertEqual(list(self.mock.files_in("/Music/From YouTube")), ["Song.m4a"])

    def test_playlists_and_whoami(self):
        r = self.run_cli("playlists")
        self.assertEqual(r.stdout.splitlines(), ["Chill  (0 songs)", "Gym  (0 songs)"])
        r = self.run_cli("whoami")
        self.assertIn(EMAIL, r.stdout)

    def test_missing_file(self):
        r = self.run_cli("send", os.path.join(self.tmp, "nothere.m4a"))
        self.assertEqual(r.returncode, 1)
        self.assertIn("There is no such file on this device", r.stderr)
        self.assertNotIn("pCloud says", r.stderr)  # it is the phone that does not have it

    def test_logout(self):
        r = self.run_cli("logout")
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertNotIn("auth", self.saved())
        self.assertFalse(self.mock.tokens)

    def test_find(self):
        self.mock.add_file("/My Music/Daft Punk - Around the World.m4a")
        self.mock.add_file("/My Music/Live/Daft Punk - One More Time.m4a")
        r = self.run_cli("find", "daft", "PUNK")
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertEqual(len(r.stdout.splitlines()), 2)
        self.assertIn("/My Music/Live/Daft Punk - One More Time.m4a", r.stdout)
        r = self.run_cli("find", "around the world!")
        self.assertEqual(len(r.stdout.splitlines()), 1)
        r = self.run_cli("find", "beatles")
        self.assertEqual(r.returncode, 1)
        self.assertIn("Nothing in pCloud /My Music", r.stdout)

    def test_find_does_not_need_the_accents(self):
        self.mock.add_file("/My Music/Entrevista： Señor García.m4a")
        for words in (["garcia"], ["senor", "GARCIA"], ["García"]):
            r = self.run_cli("find", *words)
            self.assertEqual(r.returncode, 0, words)
            self.assertIn("Señor García.m4a", r.stdout)


class SignedOutTests(Base):
    def test_ask_asks_about_the_upload_before_any_sign_in(self):
        r = self.run_cli("ask", self.song(), stdin="n\n")
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertIn("stays on the phone", r.stdout)
        self.assertEqual(self.mock.calls, [])

    def test_ask_yes_signs_in_then_uploads(self):
        r = self.run_cli("ask", self.song(), stdin="y\n" + LOGIN + "\n")
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertEqual(list(self.mock.files_in("/My Music")), ["Song.m4a"])


class PickerTests(Base):
    """pcloud.py ask (or upload) without a file: choose from the audio files on the device."""

    def setUp(self):
        super().setUp()
        self.logged_in()
        self.music = os.path.join(self.tmp, "Music")
        old = self.song("Old tune.mp3", folder=self.music)
        os.utime(old, (time.time() - 3600, time.time() - 3600))
        self.song("New tune.m4a", folder=os.path.join(self.music, "Album"))
        self.song("notes.txt", folder=self.music)
        self.env["YT2PCLOUD_PICK_DIRS"] = self.music

    def test_newest_first_and_pick_by_number(self):
        r = self.run_cli("ask", stdin="1\ny\n\n")
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertLess(r.stdout.index("1) New tune.m4a"), r.stdout.index("2) Old tune.mp3"))
        self.assertNotIn("notes.txt", r.stdout)
        self.assertEqual(list(self.mock.files_in("/My Music")), ["New tune.m4a"])

    def test_upload_is_another_word_for_ask_and_enter_cancels(self):
        r = self.run_cli("upload", stdin="\n")
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertIn("Enter to cancel", r.stdout)
        self.assertNotIn("uploadfile", self.mock.methods())

    def test_the_same_number_twice_is_one_file(self):
        r = self.run_cli("ask", stdin="1,1\ny\n1\n")
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertNotIn("these 2 files", r.stdout)
        self.assertEqual(self.mock.methods().count("uploadfile"), 1)
        self.assertEqual(len(self.mock.playlist("Chill")["files"]), 1)

    def test_search_by_a_word_then_pick(self):
        r = self.run_cli("ask", stdin="OLD\n1\ny\n\n")
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertEqual(list(self.mock.files_in("/My Music")), ["Old tune.mp3"])

    def test_a_number_that_is_not_listed_and_a_word_that_matches_nothing(self):
        self.song("Track 02.m4a", folder=self.music)
        r = self.run_cli("ask", stdin="7\nzzz\n\u00b2\n1 \u00b3\n\n")
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertIn("That number is not in the list: 7.", r.stdout)
        self.assertIn('No audio file has "zzz"', r.stdout)
        # a raised 2 is a digit but no number: not a pick, and not a search for names with a 2 in them either
        self.assertIn("That number is not in the list: \u00b2.", r.stdout)
        self.assertNotIn('with "\u00b2" in the name', r.stdout)
        # next to a number that is in the list, only the one that is not gets named
        self.assertIn("That number is not in the list: \u00b3.", r.stdout)
        self.assertNotIn("uploadfile", self.mock.methods())

    def test_a_number_from_the_longer_list_is_not_dropped_without_a_word(self):
        # after a search the list is shorter: "2" was the old tune before, now it is nothing
        r = self.run_cli("ask", stdin="new\n1,2\n\n")
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertIn("That number is not in the list: 2.", r.stdout)
        self.assertNotIn("uploadfile", self.mock.methods())

    def test_numbers_can_be_separated_by_a_space(self):
        r = self.run_cli("ask", stdin="1 2\ny\n\n")
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertIn("these 2 files", r.stdout)
        self.assertEqual(sorted(self.mock.files_in("/My Music")), ["New tune.m4a", "Old tune.mp3"])

    def test_a_year_can_be_searched_for(self):
        self.song("Live 2024.m4a", folder=self.music)
        r = self.run_cli("ask", stdin="2024\n1\ny\n\n")
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertIn('Audio files with "2024" in the name:', r.stdout)
        self.assertEqual(list(self.mock.files_in("/My Music")), ["Live 2024.m4a"])

    def test_a_long_list_says_that_there_is_more(self):
        for number in range(1, 18):
            self.song(f"Take {number:02}.m4a", folder=self.music)
        r = self.run_cli("ask", stdin="take\n\n")
        self.assertIn("... and 4 more. Type a word from the name", r.stdout)  # 19 files, 15 shown
        self.assertIn("... and 2 more. Type a word from the name", r.stdout)  # 17 takes, 15 shown
        r = self.run_cli("ask", stdin="take 1\n\n")
        self.assertEqual(r.stdout.count("... and"), 1)  # "take 1" finds ten: nothing is left out of that list

    def test_a_search_does_not_need_the_accents(self):
        self.song("Señor García.m4a", folder=self.music)
        r = self.run_cli("ask", stdin="garcia\n\n")
        self.assertIn('Audio files with "garcia" in the name:', r.stdout)
        self.assertIn("1) Señor García.m4a", r.stdout)

    def test_no_audio_files_at_all(self):
        self.env["YT2PCLOUD_PICK_DIRS"] = os.path.join(self.tmp, "empty")
        r = self.run_cli("ask")
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertIn("No audio files were found", r.stdout)


class SeenTests(Base):
    """pcloud.py seen URL: the quick look before a download."""

    URL = "https://youtu.be/abcdefghijk?si=xyz"

    def setUp(self):
        super().setUp()
        self.logged_in()
        self.youtube.titles["abcdefghijk"] = 'AC/DC: "Thunderstruck" (Live?)'
        self.mark = len(self.mock.calls)

    def test_not_in_pcloud_yet(self):
        self.mock.add_file("/My Music/Something else.m4a")
        r = self.run_cli("seen", self.URL)
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertIn("Not in pCloud yet", r.stdout)

    def test_already_there_and_not_wanted_again(self):
        # the name yt-dlp gave the file when it was first downloaded
        self.mock.add_file("/My Music/AC⧸DC： ＂Thunderstruck＂ (Live？).m4a")
        r = self.run_cli("seen", self.URL, stdin="\n")
        self.assertEqual(r.returncode, pcloud.ALREADY_THERE, r.stderr)
        self.assertIn("Already in pCloud: /My Music/AC⧸DC： ＂Thunderstruck＂ (Live？).m4a", r.stdout)

    def test_already_there_can_go_into_a_playlist_without_a_download(self):
        existing = self.mock.add_file("/My Music/AC⧸DC： ＂Thunderstruck＂ (Live？).m4a")
        r = self.run_cli("seen", self.URL, stdin="n\n1\n")
        self.assertEqual(r.returncode, pcloud.ALREADY_THERE, r.stderr)
        self.assertIn("Not downloaded again.", r.stdout)
        self.assertIn("Add the copy in pCloud to a playlist?", r.stdout)
        self.assertEqual(self.mock.playlist("Chill")["files"], [existing])

    def test_already_there_but_wanted_again(self):
        self.mock.add_file("/My Music/AC⧸DC： ＂Thunderstruck＂ (Live？).m4a")
        r = self.run_cli("seen", self.URL, stdin="y\n")
        self.assertEqual(r.returncode, 0, r.stderr)

    def test_other_sites_are_not_looked_up(self):
        r = self.run_cli("seen", "https://example.com/watch?v=abcdefghijk")
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertEqual(self.youtube.asked, [])
        self.assertEqual(self.calls_since(self.mark), [])

    def test_no_quick_title_means_no_check(self):
        self.youtube.status["abcdefghijk"] = 401  # the uploader switched embedding off
        r = self.run_cli("seen", self.URL)
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertEqual(r.stdout, "")
        self.assertEqual(self.calls_since(self.mark), [])

    def test_an_expired_login_is_mentioned_but_never_asked_for(self):
        self.mock.add_file("/My Music/AC⧸DC： ＂Thunderstruck＂ (Live？).m4a")
        self.mock.expire_tokens()
        r = self.run_cli("seen", self.URL, stdin=LOGIN)
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertIn("expired", r.stdout)
        self.assertNotIn("pCloud email", r.stdout)
        self.assertNotIn("login", [m for _, m, _ in self.calls_since(self.mark)])

    def test_signed_out_means_no_check(self):
        self.run_cli("logout")
        mark = len(self.mock.calls)
        r = self.run_cli("seen", self.URL)
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertEqual(self.youtube.asked, [])
        self.assertEqual(self.calls_since(mark), [])

    def test_pcloud_out_of_reach_never_blocks_the_download(self):
        self.mock.close()
        r = self.run_cli("seen", self.URL)
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertEqual(r.stderr, "")


class NameTests(unittest.TestCase):
    def test_video_id(self):
        for url in ("https://www.youtube.com/watch?v=dQw4w9WgXcQ",
                    "https://youtube.com/watch?v=dQw4w9WgXcQ&list=PL123&index=2",
                    "https://m.youtube.com/watch?feature=share&v=dQw4w9WgXcQ",
                    "https://music.youtube.com/watch?v=dQw4w9WgXcQ&si=abc",
                    "https://youtu.be/dQw4w9WgXcQ?si=abc",
                    "https://www.youtube.com/shorts/dQw4w9WgXcQ?feature=share",
                    "https://www.youtube.com/live/dQw4w9WgXcQ",
                    "https://www.youtube.com/embed/dQw4w9WgXcQ",
                    "  https://youtu.be/dQw4w9WgXcQ\n"):
            self.assertEqual(pcloud.video_id(url), "dQw4w9WgXcQ", url)
        for url in ("https://www.youtube.com/playlist?list=PL123",
                    "https://www.youtube.com/@somechannel",
                    "https://youtu.be/short",
                    "https://vimeo.com/123456789",
                    "https://notyoutube.com/watch?v=dQw4w9WgXcQ",
                    "not a link", ""):
            self.assertIsNone(pcloud.video_id(url), url)

    def test_name_key_ignores_what_a_file_name_cannot_keep(self):
        key = pcloud.name_key
        self.assertEqual(key('AC/DC: "Thunderstruck" (Live?)'), key("AC⧸DC： ＂Thunderstruck＂ (Live？)"))
        self.assertEqual(key("Beyoncé – Halo"), key("BEYONCÉ - HALO"))
        self.assertEqual(key("  Song   Title  "), key("song title"))
        self.assertNotEqual(key("Song 1"), key("Song 2"))
        self.assertEqual(key("東京 - 夜"), key("東京-夜"))
        self.assertEqual(key("???"), "")

    def test_name_key_keeps_the_marks_that_make_a_different_word(self):
        key = pcloud.name_key
        # in Hindi, Thai and Hebrew a vowel is a mark on the letter before it
        for one, other in (("दिल", "दल"), ("तुम", "तम"), ("กิน", "กน")):
            self.assertNotEqual(key(one), key(other), (one, other))
        # the same accent, stored as one character or as letter + mark, is still the same name
        self.assertEqual(key("Cafe\u0301 del Mar"), key("Caf\u00e9 del Mar"))
        # a mark that sits on a sign, not on a letter, goes with the sign: the emoji's "colour" mark here
        self.assertEqual(key("Love \u2764\ufe0f song"), key("Love song"))

    def test_name_key_leaves_out_what_yt_dlp_leaves_out(self):
        key = pcloud.name_key
        # yt-dlp drops a control character, so the letter and its accent end up next to each other
        self.assertEqual(key("e\t\u0301te"), key("\u00e9te"))
        # ... and makes a line break a space
        self.assertEqual(key("one\ntwo"), key("one two"))

    def test_names_without_letters_never_match(self):
        library = [{"name": "!!!.m4a"}, {"name": "Song.m4a"}]
        self.assertEqual(pcloud._matches(library, pcloud.name_key("???")), [])
        self.assertEqual(pcloud._matches(library, pcloud.name_key("song")), [{"name": "Song.m4a"}])

    def test_a_dot_in_a_title_is_not_taken_for_a_file_extension(self):
        self.assertEqual(pcloud._song_key("Mr. Brightside.m4a"), pcloud.name_key("Mr. Brightside"))
        self.assertEqual(pcloud._song_key("Vol. 2"), pcloud.name_key("Vol. 2"))


class TagReaderTests(unittest.TestCase):
    """The fake pCloud reads an mp3's tag itself, to mark the file as pCloud would. It must not trip on a broken one."""

    def test_a_tag_that_ends_too_soon_is_read_as_far_as_it_goes(self):
        for version in (3, 4):  # the tag says that an extended header follows, and the file ends there
            cut_short = b"ID3" + bytes([version]) + b"\x00\x40\x00\x00\x00\x05"
            self.assertEqual(id3_frames(cut_short), (version, []))
            self.assertIsNone(id3_picture(cut_short))
            self.assertIsNone(id3_text(cut_short, "TIT2"))
        self.assertEqual(id3_frames(b"ID3"), (None, []))


def _tools_present():
    return shutil.which("yt-dlp") and shutil.which("ffmpeg") and shutil.which("bash")


# The share scripts and installer are Termux (Linux) shell scripts.
TERMUX_LIKE = os.name == "posix"


def cover_of(path):
    """The picture stored inside an m4a file: ("JPEG" or "PNG", its bytes), or None when it has none."""
    with open(path, "rb") as f:
        data = f.read()

    def boxes(start, end):
        while start + 8 <= end:
            size, kind = struct.unpack(">I4s", data[start:start + 8])
            head = 8
            if size == 1:
                size, head = struct.unpack(">Q", data[start + 8:start + 16])[0], 16
            elif size == 0:
                size = end - start
            yield kind, start + head, start + size
            start += max(size, 8)

    span = (0, len(data))
    for wanted in (b"moov", b"udta", b"meta", b"ilst", b"covr", b"data"):
        span = next(((s, e) for kind, s, e in boxes(*span) if kind == wanted), None)
        if span is None:
            return None
        if wanted == b"meta":
            span = (span[0] + 4, span[1])  # "meta" starts with four bytes of its own
    kind = struct.unpack(">I", data[span[0]:span[0] + 4])[0]
    return {13: "JPEG", 14: "PNG"}.get(kind, kind), data[span[0] + 8:span[1]]


def picture_in(path):
    """The cover inside a downloaded song, mp3 or m4a: ("JPEG" or "PNG", its bytes), or None when it has none."""
    if not path.endswith(".mp3"):
        return cover_of(path)
    with open(path, "rb") as f:
        found = id3_picture(f.read())
    return found and ({"image/jpeg": "JPEG", "image/png": "PNG"}.get(found[0], found[0]), found[2])


class ScriptBase(Base):
    def setUp(self):
        super().setUp()
        self.downloads = os.path.join(self.tmp, "storage", "shared", "Podcasts")
        self.settings = os.path.join(self.tmp, ".config", "yt2pcloud", "settings.sh")
        os.makedirs(os.path.dirname(self.settings), exist_ok=True)
        with open(self.settings, "w") as f:
            f.write(f'DOWNLOAD_DIR="{self.downloads}"\nYT2PCLOUD_HOME="{YT2PCLOUD}"\n')

    def setting(self, line):
        """Add a line to settings.sh, the way the owner would by hand."""
        with open(self.settings, "a") as f:
            f.write(line + "\n")

    def script(self, name, argument, stdin):
        return subprocess.run(["bash", os.path.join(YT2PCLOUD, name), argument],
                              input=stdin, text=True, capture_output=True, env=self.env, timeout=180,
                              start_new_session=True)


@unittest.skipUnless(TERMUX_LIKE and _tools_present(), "needs Linux/macOS with yt-dlp, ffmpeg and bash")
class ShareScriptTests(ScriptBase):
    """Runs the real termux-url-opener: yt-dlp downloads from a local web server."""

    def setUp(self):
        super().setUp()
        # Most of these tests ask for MP3, the way AUDIO_FORMAT="mp3" in settings.sh does: the MP3 way has the most
        # steps (a conversion, a tag of its own), and moving a song out of the work folder is the same for both kinds
        # of file. A test that sets the format itself adds its line after this one (settings.sh is read from top to
        # bottom: the last line wins). The tests of the default (m4a) take this line out: default_format().
        self.setting('AUDIO_FORMAT="mp3"')
        self.logged_in()
        media = os.path.join(self.tmp, "www")
        os.makedirs(media)
        subprocess.run(["ffmpeg", "-loglevel", "error", "-f", "lavfi", "-i", "sine=frequency=440:duration=2",
                        "-c:a", "aac", os.path.join(media, "test_tone.m4a")], check=True, stdin=subprocess.DEVNULL)

        stalled = threading.Event()
        self.addCleanup(stalled.set)

        class Quiet(http.server.SimpleHTTPRequestHandler):
            def log_message(self, *args):
                pass

            def do_GET(self):
                if "stalled" in self.path:  # a download that gets nowhere, for the tests that stop one
                    stalled.wait(120)
                else:
                    super().do_GET()

            def do_HEAD(self):
                if "stalled" in self.path:
                    stalled.wait(120)
                else:
                    super().do_HEAD()

        handler = functools.partial(Quiet, directory=media)
        self.web = http.server.ThreadingHTTPServer(("127.0.0.1", 0), handler)
        threading.Thread(target=self.web.serve_forever, daemon=True).start()
        self.addCleanup(self.web.server_close)
        self.addCleanup(self.web.shutdown)
        self.url = f"http://127.0.0.1:{self.web.server_address[1]}/test_tone.m4a"

    def share(self, stdin):
        return self.script("termux-url-opener", self.url, stdin)

    def default_format(self):
        """A settings file without any AUDIO_FORMAT line, as on a phone where it was never set."""
        with open(self.settings) as f:
            kept = [line for line in f if not line.startswith("AUDIO_FORMAT=")]
        with open(self.settings, "w") as f:
            f.writelines(kept)

    def test_download_then_upload_and_playlist(self):
        self.default_format()
        r = self.share("y\n2\n\n")
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertEqual(os.listdir(self.downloads), ["test_tone.m4a"])
        self.assertIn("Saved: test_tone.m4a", r.stdout)
        self.assertEqual(list(self.mock.files_in("/My Music")), ["test_tone.m4a"])
        self.assertEqual(len(self.mock.playlist("Gym")["files"]), 1)
        self.assertIn("Done. Press Enter to close.", r.stdout)

    def test_download_only(self):
        self.default_format()
        r = self.share("n\n\n")
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertEqual(os.listdir(self.downloads), ["test_tone.m4a"])
        self.assertNotIn("uploadfile", self.mock.methods())

    def page_with_cover(self, picture):
        """A web page with the tone and a cover picture, the way a video page offers its thumbnail."""
        media, base = os.path.join(self.tmp, "www"), self.url.rsplit("/", 1)[0]
        made = subprocess.run(["ffmpeg", "-loglevel", "error", "-y", "-f", "lavfi", "-i", "testsrc=size=640x360",
                               "-frames:v", "1", os.path.join(media, picture)], stdin=subprocess.DEVNULL)
        if made.returncode:
            self.skipTest(f"this ffmpeg cannot write {picture}")
        with open(os.path.join(media, "song.html"), "w") as f:
            f.write(f'<html><head><title>Cover Song</title><meta property="og:image" content="{base}/{picture}">'
                    '</head><body><audio src="test_tone.m4a"></audio></body></html>')
        self.url = f"{base}/song.html"

    def downloaded_song(self, r, kind=".mp3"):
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        files = os.listdir(self.downloads)
        self.assertEqual(len(files), 1, files)  # the song, and no picture file left beside it
        self.assertTrue(files[0].startswith("Cover Song") and files[0].endswith(kind), files)
        return os.path.join(self.downloads, files[0])

    def test_an_mp3_has_its_cover_where_pcloud_looks_for_it(self):
        # pCloud made small pictures only for mp3 files (the owner's account, 4 Dec 2026). The cover goes
        # where the old downloader put it: a JPEG front cover in an ID3 version 2.3 tag.
        # YouTube hands out WebP pictures; left to itself yt-dlp stores them as a PNG ten times the size.
        self.page_with_cover("cover.webp")
        song = self.downloaded_song(self.share("n\n\n"))
        with open(song, "rb") as f:
            data = f.read()
        self.assertEqual(data[:4], b"ID3\x03")
        kind, role, picture = id3_picture(data)
        self.assertEqual((kind, role), ("image/jpeg", 3))  # 3: the front cover
        self.assertEqual(picture[:3], b"\xff\xd8\xff")
        self.assertEqual(id3_text(data, "TIT2"), os.path.basename(song)[:-len(".mp3")])  # the title, as in the name
        self.assertEqual([name for name, _ in id3_frames(data)[1]].count("APIC"), 1)
        heard = subprocess.run(["ffprobe", "-v", "error", "-select_streams", "a:0", "-show_entries",
                                "stream=codec_name", "-of", "csv=p=0", song], capture_output=True, text=True)
        self.assertEqual(heard.stdout.strip(), "mp3", heard.stderr)

    def test_pcloud_has_a_small_picture_for_a_song_downloaded_as_mp3_and_none_for_m4a(self):
        # the whole way: download, upload, then what "pcloud covers" says about the new song
        # (the fake's rule, read from the owner's account: an mp3 with a picture in an ID3 v2.3 tag)
        self.page_with_cover("cover.webp")
        r = self.share("y\n\n\n")
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.default_format()
        r = self.share("y\n\n\n")
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        stored = self.mock.files_in("/My Music")
        self.assertEqual({name.rsplit(".", 1)[1]: f["thumb"] for name, f in stored.items()},
                         {"mp3": True, "m4a": False})
        r = self.run_cli("covers")
        self.assertIn("  m4a: picture for 0 of 1; title or artist read from inside the file for 0\n"
                      "  mp3: picture for 1 of 1; title or artist read from inside the file for 1\n", r.stdout)

    def test_a_download_is_an_m4a_with_youtubes_own_sound_and_its_cover_as_a_jpeg(self):
        # The default since 5 Dec 2026, the owner's choice: the sound as YouTube sends it, not converted.
        self.page_with_cover("cover.webp")
        self.default_format()
        r = self.share("n\n\n")
        song = self.downloaded_song(r, ".m4a")
        self.assertNotIn("AUDIO_FORMAT", r.stdout)
        kind, picture = cover_of(song)
        self.assertEqual(kind, "JPEG")
        self.assertEqual(picture[:3], b"\xff\xd8\xff")

        def sound(path):  # the sound's packets, as they are stored in the file
            return subprocess.run(["ffmpeg", "-nostdin", "-y", "-loglevel", "error", "-i", path, "-map", "0:a", "-c",
                                   "copy", "-f", "md5", "-"], capture_output=True, text=True, check=True,
                                  stdin=subprocess.DEVNULL).stdout
        self.assertEqual(sound(song), sound(os.path.join(self.tmp, "www", "test_tone.m4a")))

    def test_the_format_setting_is_read_the_way_a_person_types_it(self):
        for value, saved in ((" MP3 ", "test_tone.mp3"), (" M4A ", "test_tone.m4a")):
            with self.subTest(value=value):
                shutil.rmtree(self.downloads, ignore_errors=True)
                self.default_format()
                self.setting(f"AUDIO_FORMAT='{value}'")
                r = self.share("n\n\n")
                self.assertEqual(os.listdir(self.downloads), [saved])
                self.assertNotIn("AUDIO_FORMAT", r.stdout)

    @unittest.skipIf(sys.platform == "darwin", "the README's sed line is written for Termux (GNU sed)")
    def test_the_two_lines_in_the_readme_switch_to_mp3_and_back(self):
        with open(os.path.join(YT2PCLOUD, "README.md"), encoding="utf-8") as f:
            readme = f.read().splitlines()
        to_mp3 = [line for line in readme if 'AUDIO_FORMAT="mp3"' in line and ">>" in line]
        back = [line for line in readme if line.startswith("sed ") and "AUDIO_FORMAT" in line]
        self.assertEqual((len(to_mp3), len(back)), (1, 1), (to_mp3, back))
        # each line stands in a block of its own: pasted together, the second would undo the first
        self.assertNotEqual(readme[readme.index(to_mp3[0]) + 1], back[0])
        for ending in ("\n", ""):  # a settings file that was changed by hand may lack its last line break
            with open(self.settings, "w") as f:  # as the installer writes it: no AUDIO_FORMAT line
                f.write(f'DOWNLOAD_DIR="{self.downloads}"\nYT2PCLOUD_HOME="{YT2PCLOUD}"{ending}')
            for line, saved in ((to_mp3[0], "test_tone.mp3"), (to_mp3[0], "test_tone.mp3"),  # pasted twice
                                (back[0], "test_tone.m4a")):
                with self.subTest(ending=ending, line=line):
                    subprocess.run(["bash", "-c", line], env=self.env, check=True, stdin=subprocess.DEVNULL)
                    shutil.rmtree(self.downloads, ignore_errors=True)
                    r = self.share("n\n\n")
                    self.assertEqual(os.listdir(self.downloads), [saved])
                    self.assertNotIn("AUDIO_FORMAT", r.stdout)
                    self.assertIn(f"Upload {saved} to pCloud", r.stdout)  # ... and pcloud.py is still found

    def test_a_format_nobody_knows_is_pointed_out_and_m4a_is_used(self):
        self.setting('AUDIO_FORMAT="flac"')
        r = self.share("n\n\n")
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertIn(f'AUDIO_FORMAT in {self.settings} is "flac": only m4a and mp3 are known. Using m4a.', r.stdout)
        self.assertEqual(os.listdir(self.downloads), ["test_tone.m4a"])

    def older_download(self, name):
        """Five seconds of another tone, left in the download folder under the name the next download gets."""
        os.makedirs(self.downloads, exist_ok=True)
        subprocess.run(["ffmpeg", "-loglevel", "error", "-y", "-f", "lavfi", "-i", "sine=frequency=880:duration=5",
                        os.path.join(self.downloads, name)], check=True, stdin=subprocess.DEVNULL)

    def seconds(self, path):
        told = subprocess.run(["ffprobe", "-v", "error", "-show_entries", "format=duration", "-of", "csv=p=0", path],
                              capture_output=True, text=True, stdin=subprocess.DEVNULL)
        return float(told.stdout)

    def test_a_download_takes_the_place_of_an_older_file_of_the_very_same_name_only(self):
        # Left to itself yt-dlp takes a file that is already there for the song it was asked for and fetches
        # nothing: the same video downloaded before, or another video with the same title. An older file of the
        # other kind (the mp3 of a download made with AUDIO_FORMAT="mp3", the m4a of a default one) stays beside it.
        for setting, old, new, left in (
                (None, "test_tone.mp3", "test_tone.m4a", ["test_tone.m4a", "test_tone.mp3"]),  # the default
                (None, "test_tone.m4a", "test_tone.m4a", ["test_tone.m4a"]),
                ('AUDIO_FORMAT="mp3"', "test_tone.m4a", "test_tone.mp3", ["test_tone.m4a", "test_tone.mp3"]),
                ('AUDIO_FORMAT="mp3"', "test_tone.mp3", "test_tone.mp3", ["test_tone.mp3"])):
            with self.subTest(setting=setting, old=old):
                shutil.rmtree(self.downloads, ignore_errors=True)
                self.older_download(old)
                self.default_format()
                if setting:
                    self.setting(setting)
                r = self.share("n\n\n")
                self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
                self.assertEqual(sorted(os.listdir(self.downloads)), left)
                self.assertLess(self.seconds(os.path.join(self.downloads, new)), 3)  # the two seconds on the web
                if old != new:  # another kind of file is not this download's to replace
                    self.assertGreater(self.seconds(os.path.join(self.downloads, old)), 4)
                self.assertNotIn("one step went wrong", r.stdout)
                self.assertIn(f"Upload {new} to pCloud", r.stdout)

    def test_a_download_that_fails_costs_nothing_that_was_there(self):
        self.page_with_cover("cover.webp")
        os.remove(os.path.join(self.tmp, "www", "test_tone.m4a"))  # the page is there, its sound is not
        self.older_download("Cover Song (1).mp3")
        self.older_download("Cover Song (1).m4a")
        r = self.share("\n")
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertIn("Download failed", r.stdout)
        self.assertEqual(sorted(os.listdir(self.downloads)), ["Cover Song (1).m4a", "Cover Song (1).mp3"])
        for name in os.listdir(self.downloads):
            self.assertGreater(self.seconds(os.path.join(self.downloads, name)), 4)
        self.assertNotIn("uploadfile", self.mock.methods())

    def test_what_is_yours_beside_the_song_is_left_alone_when_a_step_fails(self):
        # the cover cannot be read: yt-dlp leaves "Cover Song (1).webp" behind, in its work folder
        self.page_with_cover("cover.webp")
        with open(os.path.join(self.tmp, "www", "cover.webp"), "wb") as f:
            f.write(b"this is not a picture")
        os.makedirs(self.downloads)
        mine = {"Cover Song (1).jpg": b"my own picture", "Cover Song (1).webp": b"mine too",
                "Cover Song (1).png": b"and this", "Cover Song (1).temp.mp3": b"my notes"}
        for name, data in mine.items():
            with open(os.path.join(self.downloads, name), "wb") as f:
                f.write(data)
        r = self.share("n\n\n")
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertIn("The sound was saved, but one step went wrong", r.stdout)
        self.assertEqual(sorted(os.listdir(self.downloads)), sorted([*mine, "Cover Song (1).mp3"]))
        for name, data in mine.items():
            with open(os.path.join(self.downloads, name), "rb") as f:
                self.assertEqual(f.read(), data, name)

    def test_a_work_folder_left_by_a_download_that_was_killed_is_cleared_a_day_later(self):
        two_days_ago = time.time() - 2 * 86400
        for name, when in ((".yt2pcloud-work.killed", two_days_ago), (".yt2pcloud-work.running", None),
                           (".thumbnails", two_days_ago), ("yt2pcloud-work.mine", two_days_ago)):
            folder = os.path.join(self.downloads, name)
            os.makedirs(folder)
            with open(os.path.join(folder, "half a song.m4a.part"), "wb") as f:
                f.write(b"half")
            if when:
                os.utime(folder, (when, when))
        r = self.share("n\n\n")
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertEqual(sorted(os.listdir(self.downloads)),
                         [".thumbnails", ".yt2pcloud-work.running", "test_tone.mp3", "yt2pcloud-work.mine"])

    def test_a_folder_that_has_the_songs_name_does_not_cost_the_download(self):
        os.makedirs(os.path.join(self.downloads, "test_tone.mp3", "something of mine"))
        r = self.share("y\n\n\n")
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertIn("Saved: test_tone (new).mp3", r.stdout)
        self.assertEqual(sorted(os.listdir(self.downloads)), ["test_tone (new).mp3", "test_tone.mp3"])
        self.assertEqual(os.listdir(os.path.join(self.downloads, "test_tone.mp3")), ["something of mine"])
        self.assertEqual(list(self.mock.files_in("/My Music")), ["test_tone (new).mp3"])

    def assertUploaded(self, path):
        """pCloud got this very file, under its own name: the path handed to the upload was the right one."""
        stored = self.mock.files_in("/My Music").get(os.path.basename(path))
        self.assertIsNotNone(stored, list(self.mock.files_in("/My Music")))
        with open(path, "rb") as f:
            self.assertEqual(stored["data"], f.read())

    def test_a_file_of_yours_with_the_name_the_song_would_take_instead_is_never_replaced(self):
        # A folder has the song's name, so the song is saved as "test_tone (new).mp3", unless that name is
        # taken too: by a file of his, or even by a link that leads nowhere.
        for link, his, new in ((None, "test_tone (new).mp3", "test_tone (new 2).mp3"),
                               ("test_tone (new).mp3", "test_tone (new 2).mp3", "test_tone (new 3).mp3")):
            with self.subTest(his=his, link=link):
                shutil.rmtree(self.downloads, ignore_errors=True)
                os.makedirs(os.path.join(self.downloads, "test_tone.mp3"))
                self.older_download(his)
                if link:
                    os.symlink("nowhere", os.path.join(self.downloads, link))
                r = self.share("y\n\n\n")
                self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
                self.assertEqual(sorted(os.listdir(self.downloads)),
                                 sorted(name for name in ("test_tone.mp3", his, link, new) if name))
                self.assertGreater(self.seconds(os.path.join(self.downloads, his)), 4)  # his file, as it was
                if link:
                    self.assertEqual(os.readlink(os.path.join(self.downloads, link)), "nowhere")
                song = os.path.join(self.downloads, new)
                self.assertLess(self.seconds(song), 3)  # the two seconds on the web
                self.assertIn(f"\nSaved: {new}\n", r.stdout)
                self.assertUploaded(song)

    def test_the_same_video_shared_again_is_not_saved_or_uploaded_a_second_time(self):
        # A folder has the song's name, so the first share saves the song as "test_tone (new).mp3" and uploads it.
        # The second share finds that name taken by the very same song, to the last byte: that file is the song.
        os.makedirs(os.path.join(self.downloads, "test_tone.mp3"))
        for share in (1, 2):
            r = self.share("y\n\n\n")  # y to the upload, should he be asked: the second time he is not
            self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
            self.assertIn("\nSaved: test_tone (new).mp3\n", r.stdout, f"share {share}")
        self.assertEqual(sorted(os.listdir(self.downloads)), ["test_tone (new).mp3", "test_tone.mp3"])  # no (new 2)
        self.assertIn("Already in pCloud: /My Music/test_tone (new).mp3", r.stdout)
        self.assertNotIn("Upload test_tone", r.stdout)  # not even asked
        self.assertEqual(list(self.mock.files_in("/My Music")), ["test_tone (new).mp3"])
        self.assertEqual(self.mock.methods().count("uploadfile"), 1)
        self.assertUploaded(os.path.join(self.downloads, "test_tone (new).mp3"))

    def test_the_same_video_is_found_under_a_later_new_name_while_an_earlier_one_is_free(self):
        # His own "test_tone (new).mp3" pushes the first share to "(new 2)". He then removes his file: the second
        # share finds the very same song at "(new 2)" before it would take the free "(new)".
        os.makedirs(os.path.join(self.downloads, "test_tone.mp3"))
        self.older_download("test_tone (new).mp3")
        r = self.share("y\n\n\n")
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertIn("\nSaved: test_tone (new 2).mp3\n", r.stdout)
        os.remove(os.path.join(self.downloads, "test_tone (new).mp3"))
        r = self.share("y\n\n\n")
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertIn("\nSaved: test_tone (new 2).mp3\n", r.stdout)
        self.assertEqual(sorted(os.listdir(self.downloads)), ["test_tone (new 2).mp3", "test_tone.mp3"])
        self.assertIn("Already in pCloud: /My Music/test_tone (new 2).mp3", r.stdout)
        self.assertEqual(self.mock.methods().count("uploadfile"), 1)

    def test_a_file_of_yours_of_the_songs_very_size_is_not_taken_for_the_song(self):
        # Only a file that is the song to the last byte is taken for it: his file of the same size stays his.
        r = self.share("n\n\n")
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        size = os.path.getsize(os.path.join(self.downloads, "test_tone.mp3"))
        shutil.rmtree(self.downloads)
        os.makedirs(os.path.join(self.downloads, "test_tone.mp3"))
        his = os.path.join(self.downloads, "test_tone (new).mp3")
        with open(his, "wb") as f:
            f.write(b"m" * size)
        r = self.share("y\n\n\n")
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertIn("\nSaved: test_tone (new 2).mp3\n", r.stdout)
        with open(his, "rb") as f:
            self.assertEqual(f.read(), b"m" * size)
        self.assertUploaded(os.path.join(self.downloads, "test_tone (new 2).mp3"))

    def stub_mv(self, body):
        """An mv of the test's own, found before the real one; the script's other commands are the real ones."""
        stub = os.path.join(self.tmp, "stub-mv")
        os.makedirs(stub)
        with open(os.path.join(stub, "mv"), "w") as f:
            f.write("#!/bin/sh\n" + body)
        os.chmod(os.path.join(stub, "mv"), 0o755)
        self.env["PATH"] = stub + os.pathsep + self.env["PATH"]

    def test_a_file_of_yours_that_takes_that_name_just_before_the_move_is_not_replaced_either(self):
        # The name was free when it was looked at, and a file of his has it by the time the song is moved.
        os.makedirs(os.path.join(self.downloads, "test_tone.mp3"))
        his = os.path.join(self.downloads, "test_tone (new).mp3")
        self.stub_mv('for last in "$@"; do :; done\n'
                     f'[ "$last" = "{his}" ] && [ ! -e "$last" ] && printf mine > "$last"\n'
                     f'exec "{shutil.which("mv")}" "$@"\n')
        r = self.share("y\n\n\n")
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertEqual(sorted(os.listdir(self.downloads)),
                         ["test_tone (new 2).mp3", "test_tone (new).mp3", "test_tone.mp3"])
        with open(his, "rb") as f:
            self.assertEqual(f.read(), b"mine")
        song = os.path.join(self.downloads, "test_tone (new 2).mp3")
        self.assertLess(self.seconds(song), 3)
        self.assertIn("\nSaved: test_tone (new 2).mp3\n", r.stdout)
        self.assertUploaded(song)

    def kept_song(self, r, folder=None):
        """The song in the one "yt2pcloud kept ..." folder, once the screen and the upload were checked.

        folder: the download folder as the screen names it, when that is not the way self.downloads writes it.
        """
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        kept = [name for name in os.listdir(self.downloads) if name.startswith("yt2pcloud kept ")]
        self.assertEqual(len(kept), 1, os.listdir(self.downloads))
        self.assertRegex(kept[0], r"^yt2pcloud kept [A-Za-z0-9]{6}$")  # the random part of the work folder's name
        self.assertEqual(os.listdir(os.path.join(self.downloads, kept[0])), ["test_tone.mp3"])
        self.assertEqual([name for name in os.listdir(self.downloads) if name.startswith(".yt2pcloud-work.")], [])
        song = os.path.join(self.downloads, kept[0], "test_tone.mp3")
        self.assertLess(self.seconds(song), 3)
        self.assertIn(f"\nSaved: {kept[0]}/test_tone.mp3\n"
                      f"test_tone.mp3 could not be moved into {folder or self.downloads} itself, "
                      f'so it is kept in the folder "{kept[0]}" there.\n', r.stdout)
        self.assertUploaded(song)
        return song

    def test_a_song_that_finds_every_name_taken_is_kept_where_the_clean_up_leaves_it_alone(self):
        taken = ["test_tone.mp3", "test_tone (new).mp3", *(f"test_tone (new {n}).mp3" for n in range(2, 10))]
        for name in taken:
            os.makedirs(os.path.join(self.downloads, name))
        song = self.kept_song(self.share("y\n\n\n"))
        kept = os.path.dirname(song)
        self.assertEqual(sorted(os.listdir(self.downloads)), sorted([*taken, os.path.basename(kept)]))
        for name in taken:
            self.assertEqual(os.listdir(os.path.join(self.downloads, name)), [])
        # Two days later, the next share clears away the work folder of a download that was killed, not this one.
        with open(song, "rb") as f:
            sound = f.read()
        killed = os.path.join(self.downloads, ".yt2pcloud-work.killed")
        os.makedirs(killed)
        two_days_ago = time.time() - 2 * 86400
        for folder in (kept, killed):
            os.utime(folder, (two_days_ago, two_days_ago))
        for name in taken:
            os.rmdir(os.path.join(self.downloads, name))
        r = self.share("\n\n\n")
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertEqual(sorted(os.listdir(self.downloads)), sorted(["test_tone.mp3", os.path.basename(kept)]))
        with open(song, "rb") as f:
            self.assertEqual(f.read(), sound)

    def test_a_kept_folder_holds_the_song_and_not_what_yt_dlp_left_beside_it(self):
        # The cover cannot be converted, and yt-dlp leaves the picture in the work folder. Nothing clears a kept
        # folder later, so the picture goes before the folder is kept: it would stay there for good.
        self.page_with_cover("cover.webp")
        with open(os.path.join(self.tmp, "www", "cover.webp"), "wb") as f:
            f.write(b"this is not a picture")
        name = os.path.basename(self.downloaded_song(self.share("n\n\n")))
        shutil.rmtree(self.downloads)
        self.every_name_taken(name)
        r = self.share("y\n\n\n")
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertIn("The sound was saved, but one step went wrong", r.stdout)
        kept = [entry for entry in os.listdir(self.downloads) if entry.startswith("yt2pcloud kept ")]
        self.assertEqual(len(kept), 1, os.listdir(self.downloads))
        self.assertEqual(os.listdir(os.path.join(self.downloads, kept[0])), [name])
        self.assertUploaded(os.path.join(self.downloads, kept[0], name))

    def test_a_song_that_mv_will_not_move_is_kept_in_a_folder_of_its_own(self):
        # mv refuses the song (a file) wherever it is to go, and still renames folders
        self.stub_mv(f'for a in "$@"; do [ -f "$a" ] && exit 1; done\nexec "{shutil.which("mv")}" "$@"\n')
        song = self.kept_song(self.share("y\n\n\n"))
        self.assertEqual(os.listdir(self.downloads), [os.path.basename(os.path.dirname(song))])

    def every_name_taken(self, song="test_tone.mp3"):
        """Folders with the song's name and with every name it could take instead. Returns those names."""
        stem = song[:-len(".mp3")]
        taken = [song, f"{stem} (new).mp3", *(f"{stem} (new {n}).mp3" for n in range(2, 10))]
        for name in taken:
            os.makedirs(os.path.join(self.downloads, name))
        return taken

    def test_a_download_folder_written_with_a_slash_at_its_end_is_the_same_folder(self):
        # yt-dlp gives the path of the song with one slash after the folder's name: the song that is kept in a
        # folder of its own is still found where it is, and the screen names the folder without the slash
        self.setting(f'DOWNLOAD_DIR="{self.downloads}/"')
        self.every_name_taken()
        self.kept_song(self.share("y\n\n\n"))

    def test_a_kept_song_is_found_even_when_the_download_folder_has_two_slashes_in_a_row(self):
        # yt-dlp gives the path of the song with one slash there: the kept song's new path is made from its name
        written = os.path.dirname(self.downloads) + "//" + os.path.basename(self.downloads)
        self.setting(f'DOWNLOAD_DIR="{written}"')
        self.every_name_taken()
        self.kept_song(self.share("y\n\n\n"), folder=written)

    def two_songs(self):
        """A web page with two sounds, which one share saves as two songs. Returns their names, in that order."""
        media, base = os.path.join(self.tmp, "www"), self.url.rsplit("/", 1)[0]
        subprocess.run(["ffmpeg", "-nostdin", "-y", "-loglevel", "error", "-f", "lavfi", "-i",
                        "sine=frequency=660:duration=2", "-c:a", "aac", os.path.join(media, "other.m4a")],
                       check=True, stdin=subprocess.DEVNULL)
        with open(os.path.join(media, "two.html"), "w") as f:
            f.write('<html><head><title>Two Songs</title></head><body><audio src="test_tone.m4a"></audio>'
                    '<audio src="other.m4a"></audio></body></html>')
        self.url = f"{base}/two.html"
        return "Two Songs (1).mp3", "Two Songs (2).mp3"

    def test_a_song_that_cannot_take_its_name_does_not_cost_the_next_song_of_the_same_share(self):
        # The work folder gets its new name once every song has been moved, not when the first song is found stuck:
        # the second song is still in it, under the folder's old name.
        first, second = self.two_songs()
        taken = self.every_name_taken(first)
        r = self.share("y\n\n\n")
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        kept = [name for name in os.listdir(self.downloads) if name.startswith("yt2pcloud kept ")]
        self.assertEqual(len(kept), 1, os.listdir(self.downloads))
        self.assertEqual(sorted(os.listdir(self.downloads)), sorted([*taken, kept[0], second]))
        self.assertEqual(os.listdir(os.path.join(self.downloads, kept[0])), [first])
        self.assertIn(f"\nSaved: {kept[0]}/{first}\nSaved: {second}\n"
                      f"{first} could not be moved into {self.downloads} itself, "
                      f'so it is kept in the folder "{kept[0]}" there.\n', r.stdout)
        self.assertEqual(r.stdout.count("could not be moved"), 1)  # nothing about the second song: it was moved
        self.assertUploaded(os.path.join(self.downloads, kept[0], first))
        self.assertUploaded(os.path.join(self.downloads, second))

    def assertStillInTheHiddenFolder(self, r, names=("test_tone.mp3",)):
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        work = os.listdir(self.downloads)
        self.assertEqual(len(work), 1, work)
        self.assertTrue(work[0].startswith(".yt2pcloud-work."), work)
        songs = [os.path.join(self.downloads, work[0], name) for name in names]
        for song in songs:
            self.assertLess(self.seconds(song), 3)  # still there once the script has ended
        shown = [f"Saved: {work[0]}/{name}" for name in names]
        shown += [f"{name} could not be moved out of the hidden folder it was downloaded into." for name in names]
        shown += ["A download a day or more from now clears that folder away."]  # once
        shown += [f"To keep it on the phone, move it out of there: {song}" for song in songs]
        self.assertIn("\n" + "\n".join(shown) + "\n", r.stdout)
        for song in songs:
            self.assertUploaded(song)

    def test_a_song_that_cannot_leave_the_hidden_work_folder_is_said_to_be_there_with_its_full_path(self):
        self.stub_mv("exit 1\n")  # nothing can be moved at all, not even the folder
        self.assertStillInTheHiddenFolder(self.share("y\n\n\n"))

    def test_an_mv_that_moves_nothing_without_a_word_does_not_cost_the_song(self):
        # An older mv -n ends without an error when it leaves a file where it is. Taken at its word, it would
        # have the song counted as moved, and the work folder cleared away with the song in it.
        self.stub_mv("exit 0\n")
        self.assertStillInTheHiddenFolder(self.share("y\n\n\n"))

    def test_each_song_left_in_the_hidden_work_folder_is_named(self):
        # one share, two songs: what is said about each names it, and what is said about the folder comes once
        names = self.two_songs()
        self.stub_mv("exit 1\n")
        self.assertStillInTheHiddenFolder(self.share("y\n\n\n"), names)

    def test_a_song_left_in_the_hidden_work_folder_is_not_said_to_stay_on_the_phone(self):
        r = self.share("n\n\n")  # an ordinary download, not uploaded: it does stay
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertIn("[y/N] Not uploaded. The file stays on the phone.\n", r.stdout)
        shutil.rmtree(self.downloads)
        self.stub_mv("exit 1\n")  # the song stays in the hidden work folder, which a download a day later clears
        r = self.share("n\n\n")
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertIn("A download a day or more from now clears that folder away.\n", r.stdout)
        self.assertIn("[y/N] Not uploaded.\n", r.stdout)
        self.assertNotIn("stays on the phone", r.stdout)
        self.assertNotIn("uploadfile", self.mock.methods())

    def test_without_a_work_folder_nothing_is_downloaded_and_nothing_of_yours_is_touched(self):
        # Straight into the download folder, yt-dlp would take an older file of the song's name for the download,
        # or, told to overwrite, remove it before the download starts: a download that then failed (the phone's
        # storage is full, say) would cost both of these songs.
        stub = os.path.join(self.tmp, "no-mktemp-d")
        os.makedirs(stub)
        with open(os.path.join(stub, "mktemp"), "w") as f:
            f.write(f'#!/bin/sh\n[ "$1" = -d ] && exit 1\nexec "{shutil.which("mktemp")}" "$@"\n')
        os.chmod(os.path.join(stub, "mktemp"), 0o755)
        self.env["PATH"] = stub + os.pathsep + self.env["PATH"]
        self.env["TMPDIR"] = os.path.join(self.tmp, "termux-tmp")  # where the script keeps its list of saved songs
        os.makedirs(self.env["TMPDIR"])
        self.older_download("test_tone.m4a")
        self.older_download("test_tone.mp3")
        before = {}
        for name in os.listdir(self.downloads):
            with open(os.path.join(self.downloads, name), "rb") as f:
                before[name] = f.read()
        r = self.share("y\n\n\n")
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertIn(f"Nothing was downloaded: no folder could be made in {self.downloads}.\n"
                      "Is the phone's storage full? If not, type  termux-setup-storage  and allow Termux access to "
                      "your files.\n", r.stdout)
        self.assertNotIn("[download]", r.stdout)  # yt-dlp never ran
        self.assertIn("Done. Press Enter to close.", r.stdout)
        after = {}
        for name in os.listdir(self.downloads):
            with open(os.path.join(self.downloads, name), "rb") as f:
                after[name] = f.read()
        self.assertEqual(after, before)  # both of his songs, as they were, and nothing beside them
        self.assertEqual(os.listdir(self.env["TMPDIR"]), [])
        self.assertNotIn("uploadfile", self.mock.methods())

    def test_two_videos_of_one_title_in_a_shared_playlist_are_never_mixed_into_one_song(self):
        # The second one has the first one's file name in the work folder. Told not to overwrite, yt-dlp keeps
        # the first one's sound and writes the second one's title and cover into it: a song that is neither.
        media, base = os.path.join(self.tmp, "www"), self.url.rsplit("/", 1)[0]
        subprocess.run(["ffmpeg", "-nostdin", "-loglevel", "error", "-y", "-f", "lavfi", "-i",
                        "sine=frequency=880:duration=5", "-c:a", "aac", os.path.join(media, "longer_tone.m4a")],
                       check=True, stdin=subprocess.DEVNULL)
        items = "".join(f"<item><title>Same Song</title><description>{words}</description><guid>{guid}</guid>"
                        f'<enclosure url="{base}/{sound}" type="audio/mp4"/></item>'
                        for words, guid, sound in (("first video", "a", "test_tone.m4a"),
                                                   ("second video", "b", "longer_tone.m4a")))
        with open(os.path.join(media, "feed.xml"), "w") as f:
            f.write(f'<?xml version="1.0"?><rss version="2.0"><channel><title>Two of one title</title>{items}'
                    "</channel></rss>")
        self.url = f"{base}/feed.xml"
        for kind in ("mp3", "m4a"):  # as setUp asks, then the default: it would happen with either kind of file
            with self.subTest(kind=kind):
                shutil.rmtree(self.downloads, ignore_errors=True)
                if kind == "m4a":
                    self.default_format()
                r = self.share("n\n\n")
                self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
                self.assertEqual(r.stdout.count("Saved: "), 1, r.stdout)
                self.assertEqual(os.listdir(self.downloads), [f"Same Song.{kind}"])
                song = os.path.join(self.downloads, f"Same Song.{kind}")
                told = subprocess.run(["ffprobe", "-v", "error", "-show_entries", "format_tags=description", "-of",
                                       "csv=p=0", song], capture_output=True, text=True, stdin=subprocess.DEVNULL)
                # the sound and the words of one and the same video: the later one, whole
                self.assertEqual((round(self.seconds(song)), told.stdout.strip()), (5, "second video"))

    def test_a_download_that_is_stopped_half_way_leaves_no_work_folder(self):
        self.url = self.url.replace("test_tone", "stalled_tone")
        for stop in (signal.SIGINT, signal.SIGHUP, signal.SIGTERM):  # Ctrl+C; Termux closed; the session ended
            with self.subTest(stop=stop.name):
                shutil.rmtree(self.downloads, ignore_errors=True)
                run = subprocess.Popen(["bash", os.path.join(YT2PCLOUD, "termux-url-opener"), self.url],
                                       stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                                       text=True, env=self.env, start_new_session=True,
                                       preexec_fn=lambda: signal.signal(signal.SIGINT, signal.SIG_DFL))
                self.addCleanup(run.kill)
                waited = time.time()
                while not (os.path.isdir(self.downloads) and os.listdir(self.downloads)):
                    self.assertLess(time.time() - waited, 60, "the download never started")
                    time.sleep(0.1)
                self.assertTrue(os.listdir(self.downloads)[0].startswith(".yt2pcloud-work."))
                time.sleep(1)  # yt-dlp is now waiting for the web server
                os.killpg(run.pid, stop)
                shown, _ = run.communicate(timeout=60)
                self.assertEqual(os.listdir(self.downloads), [], shown)

    def ffmpeg_without_mp3(self, leaves_a_piece):
        """An ffmpeg that cannot write MP3, as some builds cannot; everything else goes to the real one."""
        stub = os.path.join(self.tmp, "no-mp3")
        os.makedirs(stub, exist_ok=True)
        piece = ('        for last in "$@"; do :; done\n        printf broken > "${last#file:}"\n'
                 f'        echo "${{last#file:}}" > "{stub}/piece"\n')
        with open(os.path.join(stub, "ffmpeg"), "w") as f:
            f.write('#!/bin/sh\nfor a in "$@"; do\n    if [ "$a" = libmp3lame ]; then\n'
                    + (piece if leaves_a_piece else "")
                    + "        echo \"Unknown encoder 'libmp3lame'\" >&2\n        exit 1\n    fi\ndone\n"
                    + f'exec "{shutil.which("ffmpeg")}" "$@"\n')
        os.chmod(os.path.join(stub, "ffmpeg"), 0o755)
        if stub not in self.env["PATH"].split(os.pathsep):
            self.env["PATH"] = stub + os.pathsep + self.env["PATH"]

    def test_a_song_that_cannot_be_made_an_mp3_is_kept_as_it_came_and_said_so(self):
        self.page_with_cover("cover.webp")
        for leaves_a_piece in (False, True):  # ... of the mp3 it could not finish
            with self.subTest(leaves_a_piece=leaves_a_piece):
                shutil.rmtree(self.downloads, ignore_errors=True)
                self.ffmpeg_without_mp3(leaves_a_piece)
                r = self.share("n\n\n")
                song = self.downloaded_song(r, ".m4a")  # ... and no piece of an mp3 beside it
                if leaves_a_piece:  # there was one: the stand-in wrote down where it put it
                    with open(os.path.join(self.tmp, "no-mp3", "piece")) as f:
                        self.assertTrue(f.read().strip().endswith("/" + os.path.basename(song)[:-len(".m4a")] + ".mp3"))
                self.assertIn("ERROR: audio conversion failed", r.stdout + r.stderr)
                self.assertIn("The sound was saved, but one step went wrong", r.stdout)
                self.assertIn("It could not be turned into an MP3, so the song is kept the way it came (m4a).\n"
                              "pCloud may show no small picture for it.", r.stdout)
                self.assertNotIn("Most often that is the cover picture", r.stdout)
                self.assertEqual(cover_of(song)[0], "JPEG")  # the steps after the failed one were still done
                self.assertIn(f"Upload {os.path.basename(song)} to pCloud", r.stdout)

    def test_a_cover_that_is_already_a_jpeg_is_kept(self):
        self.page_with_cover("cover.jpg")
        with open(os.path.join(self.tmp, "www", "cover.jpg"), "rb") as f:
            original = f.read()
        self.assertEqual(picture_in(self.downloaded_song(self.share("n\n\n"))), ("JPEG", original))
        shutil.rmtree(self.downloads)
        self.default_format()
        self.assertEqual(picture_in(self.downloaded_song(self.share("n\n\n"), ".m4a")), ("JPEG", original))

    def test_a_cover_that_cannot_be_read_does_not_cost_the_song(self):
        for kind in (".mp3", ".m4a"):
            for picture in ("cover.jpg", "cover.webp"):  # one fails when it is put into the song, one when converted
                with self.subTest(kind=kind, picture=picture):
                    shutil.rmtree(self.downloads, ignore_errors=True)
                    self.page_with_cover(picture)
                    with open(os.path.join(self.tmp, "www", picture), "wb") as f:
                        f.write(b"this is not a picture")
                    r = self.share("n\n\n")
                    song = self.downloaded_song(r, kind)  # ... and nothing is left lying beside it
                    self.assertIn("The sound was saved, but one step went wrong on the way: see the lines with "
                                  "ERROR above.\nMost often that is the cover picture, and the song then simply has "
                                  "none.\n", r.stdout)
                    self.assertNotIn("turned into an MP3", r.stdout)  # it is the kind of file that was asked for
                    self.assertIsNone(picture_in(song))
                    self.assertIn(f"Upload {os.path.basename(song)} to pCloud", r.stdout)
                    if kind == ".mp3":  # the title is still in the kind of tag pCloud says it reads
                        with open(song, "rb") as f:
                            data = f.read()
                        self.assertEqual((data[:4], id3_text(data, "TIT2")),
                                         (b"ID3\x03", os.path.basename(song)[:-len(".mp3")]))
            self.default_format()

    def test_ctrl_c_at_the_already_there_question_does_not_start_the_download(self):
        # pcloud.py ends with 130 when Ctrl+C is pressed at one of its questions
        stub = os.path.join(self.tmp, "stub")
        os.makedirs(stub)
        with open(os.path.join(stub, "python3"), "w") as f:
            f.write("#!/bin/sh\nexit 130\n")
        os.chmod(os.path.join(stub, "python3"), 0o755)
        self.env["PATH"] = stub + os.pathsep + self.env["PATH"]
        r = self.share("\n")
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertNotIn("[download]", r.stdout)
        self.assertFalse(os.path.exists(self.downloads))
        self.assertIn("Done. Press Enter to close.", r.stdout)

    def test_failed_download_says_so(self):
        self.url += ".missing"
        r = self.share("\n")
        self.assertIn("Download failed", r.stdout)
        self.assertNotIn("uploadfile", self.mock.methods())

    def test_a_song_that_is_already_in_pcloud_is_not_downloaded_again(self):
        self.youtube.titles["abcdefghijk"] = "Test: Tone"
        self.mock.add_file("/My Music/Test： Tone.m4a")
        self.url = "https://www.youtube.com/watch?v=abcdefghijk"
        r = self.share("\n2\n\n")  # Enter = do not download it again; 2 = add it to Gym; Enter = close
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertIn("Already in pCloud: /My Music/Test： Tone.m4a", r.stdout)
        self.assertIn("Not downloaded again.", r.stdout)
        self.assertEqual(len(self.mock.playlist("Gym")["files"]), 1)
        self.assertIn("Done. Press Enter to close.", r.stdout)
        self.assertNotIn("[download]", r.stdout)  # yt-dlp never started
        self.assertFalse(os.path.exists(self.downloads))


@unittest.skipUnless(TERMUX_LIKE and shutil.which("bash"), "needs Linux/macOS with bash")
class ShareFileTests(ScriptBase):
    """Runs the real termux-file-editor, as Termux does after saving a shared file in ~/downloads."""

    def setUp(self):
        super().setUp()
        self.logged_in()
        self.received = self.song("Voice memo.m4a", folder=os.path.join(self.tmp, "downloads"))

    def test_shared_file_is_uploaded_and_the_copy_removed(self):
        r = self.script("termux-file-editor", self.received, "y\n1\n\n")
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertIn("Received: Voice memo.m4a", r.stdout)
        self.assertEqual(list(self.mock.files_in("/My Music")), ["Voice memo.m4a"])
        self.assertEqual(len(self.mock.playlist("Chill")["files"]), 1)
        self.assertFalse(os.path.exists(self.received))  # Termux's copy; the original is elsewhere
        self.assertIn("Done. Press Enter to close.", r.stdout)

    def test_saying_no_uploads_nothing_and_still_removes_the_copy(self):
        r = self.script("termux-file-editor", self.received, "n\n\n")
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertNotIn("uploadfile", self.mock.methods())
        self.assertFalse(os.path.exists(self.received))

    def test_a_file_from_somewhere_else_is_never_deleted(self):
        elsewhere = self.song("Keep me.m4a", folder=os.path.join(self.tmp, "storage", "shared", "Music"))
        r = self.script("termux-file-editor", elsewhere, "y\n\n\n")
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertEqual(list(self.mock.files_in("/My Music")), ["Keep me.m4a"])
        self.assertTrue(os.path.exists(elsewhere))

    def test_nothing_received(self):
        r = self.script("termux-file-editor", os.path.join(self.tmp, "downloads", "gone.m4a"), "\n")
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertIn("No file was received", r.stdout)
        self.assertIn("Done. Press Enter to close.", r.stdout)

    def test_a_file_that_is_not_audio_is_pointed_out_before_the_question(self):
        photo = self.song("Holiday.jpg", folder=os.path.join(self.tmp, "downloads"))
        r = self.script("termux-file-editor", photo, "n\n\n")
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertIn("Holiday.jpg does not look like an audio file.", r.stdout)
        self.assertNotIn("uploadfile", self.mock.methods())
        self.assertFalse(os.path.exists(photo))

    def test_shared_words_without_a_link_are_not_uploaded(self):
        # Termux saves shared text that is not a bare link as a .txt file and hands it over like any file
        note = self.song("Shopping.txt", data=b"milk, eggs", folder=os.path.join(self.tmp, "downloads"))
        r = self.script("termux-file-editor", note, "\n")
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertIn("That is text, not a sound file", r.stdout)
        self.assertNotIn("uploadfile", self.mock.methods())
        self.assertNotIn("Upload", r.stdout)  # not even asked
        self.assertFalse(os.path.exists(note))

    def test_a_link_shared_inside_a_sentence_is_treated_as_the_link(self):
        self.youtube.titles["abcdefghijk"] = "Test: Tone"
        self.mock.add_file("/My Music/Test： Tone.m4a")
        text = 'Watch "Test: Tone" on YouTube\n(https://youtu.be/abcdefghijk?si=XyZ).\n'.encode()
        note = self.song("Watch this.TXT", data=text, folder=os.path.join(self.tmp, "downloads"))
        r = self.script("termux-file-editor", note, "\n\n\n")  # Enter: not again; Enter: no playlist; Enter: close
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertIn("That is a link", r.stdout)
        self.assertEqual(self.youtube.asked, ["abcdefghijk"])  # the link arrived whole, without the ")."
        self.assertIn("Already in pCloud: /My Music/Test： Tone.m4a", r.stdout)
        self.assertEqual(r.stdout.count("Done. Press Enter to close."), 1)
        self.assertFalse(os.path.exists(note))
        self.assertNotIn("uploadfile", self.mock.methods())


@unittest.skipUnless(TERMUX_LIKE and shutil.which("bash"), "needs Linux/macOS with bash")
class InstallerTests(Base):
    """Runs install.sh with fake pkg/pip/termux-setup-storage."""

    def setUp(self):
        super().setUp()
        fake_bin = os.path.join(self.tmp, "fakebin")
        os.makedirs(fake_bin)
        for tool in ("pkg", "pip", "termux-setup-storage"):
            path = os.path.join(fake_bin, tool)
            with open(path, "w") as f:
                f.write(f'#!/bin/sh\necho "{tool} $*" >> "$HOME/fake-calls.log"\n')
            os.chmod(path, 0o755)
        os.makedirs(os.path.join(self.tmp, "storage", "shared"))
        self.prefix = os.path.join(self.tmp, "usr")  # Termux's $PREFIX, where commands live
        os.makedirs(os.path.join(self.prefix, "bin"))
        self.env["PREFIX"] = self.prefix
        self.env["PATH"] = fake_bin + os.pathsep + self.env["PATH"]
        self.opener = os.path.join(self.tmp, "bin", "termux-url-opener")
        self.file_hook = os.path.join(self.tmp, "bin", "termux-file-editor")
        self.command = os.path.join(self.prefix, "bin", "pcloud")

    def install(self, stdin=""):
        return subprocess.run(["bash", os.path.join(YT2PCLOUD, "install.sh")], input=stdin, text=True,
                              capture_output=True, env=self.env, timeout=60, start_new_session=True)

    def settings(self):
        with open(os.path.join(self.tmp, ".config", "yt2pcloud", "settings.sh")) as f:
            return f.read()

    def assertSameFile(self, installed, source):
        with open(installed) as f, open(os.path.join(YT2PCLOUD, source)) as g:
            self.assertEqual(f.read(), g.read())
        self.assertTrue(os.access(installed, os.X_OK))

    def test_keeps_the_old_download_folder_and_backs_up_the_old_script(self):
        os.makedirs(os.path.dirname(self.opener))
        with open(self.opener, "w") as f:
            f.write('#!/bin/bash\nout="$HOME/storage/shared/Podcasts"\nyt-dlp "$1"\n')
        r = self.install(stdin=LOGIN)
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertIn('DOWNLOAD_DIR="$HOME/storage/shared/Podcasts"', self.settings())
        self.assertIn(f'YT2PCLOUD_HOME="{YT2PCLOUD}"', self.settings())
        with open(self.opener + ".bak") as f:
            self.assertIn('yt-dlp "$1"', f.read())
        self.assertSameFile(self.opener, "termux-url-opener")
        self.assertSameFile(self.file_hook, "termux-file-editor")
        self.assertIn(self.saved()["auth"], self.mock.tokens)
        with open(os.path.join(self.tmp, "fake-calls.log")) as f:
            calls = f.read()
        self.assertIn("pkg install -y python ffmpeg nodejs", calls)
        self.assertIn("pip install -U yt-dlp[default] mutagen", calls)
        self.assertIn("All set.", r.stdout)

    def test_fresh_phone_defaults_to_music_and_rerun_skips_login(self):
        r = self.install(stdin=LOGIN)
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertIn('DOWNLOAD_DIR="$HOME/storage/shared/Music"', self.settings())
        r = self.install(stdin="")  # already logged in: no questions
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertIn(EMAIL, r.stdout)
        self.assertEqual(self.settings().count("YT2PCLOUD_HOME="), 1)
        self.assertFalse(os.path.exists(self.opener + ".bak"))

    def test_a_settings_file_without_a_final_line_break_is_not_garbled(self):
        folder = os.path.join(self.tmp, ".config", "yt2pcloud")
        os.makedirs(folder)
        with open(os.path.join(folder, "settings.sh"), "w") as f:
            f.write('DOWNLOAD_DIR="$HOME/storage/shared/Podcasts"')  # edited by hand, no Enter at the end
        r = self.install(stdin=LOGIN)
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertEqual(self.settings().splitlines(),
                         ['DOWNLOAD_DIR="$HOME/storage/shared/Podcasts"', f'YT2PCLOUD_HOME="{YT2PCLOUD}"'])
        r = self.install()
        self.assertEqual(len(self.settings().splitlines()), 2)  # and running it again adds no empty lines

    def test_a_settings_file_with_windows_line_ends_keeps_its_folder_name_clean(self):
        folder = os.path.join(self.tmp, ".config", "yt2pcloud")
        os.makedirs(folder)
        with open(os.path.join(folder, "settings.sh"), "wb") as f:  # edited on a computer
            f.write(b'DOWNLOAD_DIR="$HOME/storage/shared/Podcasts"\r\nYT2PCLOUD_HOME="/old"\r\n')
        r = self.install(stdin=LOGIN)
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        with open(os.path.join(folder, "settings.sh"), "rb") as f:
            self.assertEqual(f.read().decode(), 'DOWNLOAD_DIR="$HOME/storage/shared/Podcasts"\n'
                                                f'YT2PCLOUD_HOME="{YT2PCLOUD}"\n')
        # ... so the share script does not make a second folder called "Podcasts\r"
        self.assertIn(f"== Downloads go to: {self.tmp}/storage/shared/Podcasts\n", r.stdout)

    def test_a_line_added_by_hand_stays_after_an_update(self):
        folder = os.path.join(self.tmp, ".config", "yt2pcloud")
        os.makedirs(folder)
        with open(os.path.join(folder, "settings.sh"), "w") as f:  # the README's line for MP3 instead of m4a
            f.write('DOWNLOAD_DIR="$HOME/storage/shared/Podcasts"\nYT2PCLOUD_HOME="/old"\nAUDIO_FORMAT="mp3"\n')
        r = self.install(stdin=LOGIN)
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertEqual(self.settings().splitlines(), ['DOWNLOAD_DIR="$HOME/storage/shared/Podcasts"',
                                                        'AUDIO_FORMAT="mp3"', f'YT2PCLOUD_HOME="{YT2PCLOUD}"'])

    def test_a_settings_file_that_names_no_folder_shows_the_folder_the_share_script_will_use(self):
        folder = os.path.join(self.tmp, ".config", "yt2pcloud")
        os.makedirs(folder)
        open(os.path.join(folder, "settings.sh"), "w").close()  # emptied by hand
        r = self.install(stdin=LOGIN)
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertIn(f"== Downloads go to: {self.tmp}/storage/shared/Music\n", r.stdout)
        self.assertEqual(self.settings(), f'YT2PCLOUD_HOME="{YT2PCLOUD}"\n')

    def test_updating_replaces_our_own_older_script_without_touching_the_backup(self):
        os.makedirs(os.path.dirname(self.opener))
        with open(self.opener, "w") as f:  # what an earlier version of this installer left
            f.write("#!/bin/bash\n# Installed to ~/bin/termux-url-opener by yt2pcloud/install.sh.\necho old\n")
        with open(self.opener + ".bak", "w") as f:  # the owner's own script from before that
            f.write("precious\n")
        r = self.install(stdin=LOGIN)
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertSameFile(self.opener, "termux-url-opener")
        with open(self.opener + ".bak") as f:
            self.assertEqual(f.read(), "precious\n")
        self.assertEqual(sorted(os.listdir(os.path.dirname(self.opener))),
                         ["termux-file-editor", "termux-url-opener", "termux-url-opener.bak"])

    def test_the_short_command_is_installed_and_works(self):
        r = self.install(stdin=LOGIN)
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertSameFile(self.command, "pcloud.sh")
        r = subprocess.run(["bash", self.command, "whoami"], text=True, capture_output=True, env=self.env,
                           timeout=60)
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertIn(EMAIL, r.stdout)
        # ... and what it tells the owner to type is what works on the phone
        r = subprocess.run(["bash", self.command], text=True, capture_output=True, env=self.env, timeout=60)
        self.assertIn("pcloud check ", r.stdout)
        self.assertIn("pcloud upload [FILE...]", r.stdout)
        self.assertNotIn("python3", r.stdout)

    def test_a_command_called_pcloud_that_is_not_ours_is_left_alone(self):
        with open(self.command, "w") as f:
            f.write("#!/bin/sh\necho somebody else's pcloud\n")
        r = self.install(stdin=LOGIN)
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        with open(self.command) as f:
            self.assertIn("somebody else's", f.read())

    def test_a_sign_in_that_fails_is_said_plainly_and_everything_else_is_installed(self):
        r = self.install(stdin=f"{EMAIL}\nnope\n")
        self.assertEqual(r.returncode, 1)
        self.assertIn("the pCloud check did not get through", r.stdout)
        self.assertIn("pcloud check", r.stdout)
        self.assertNotIn("All set.", r.stdout)
        self.assertSameFile(self.opener, "termux-url-opener")
        self.assertSameFile(self.file_hook, "termux-file-editor")

    def test_a_check_stopped_with_ctrl_c_is_not_called_a_failure_with_a_message_above(self):
        r = self.install(stdin=LOGIN)  # everything in place and signed in
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.fake_tool("python3", "exit 130\n")  # what pcloud.py ends with when Ctrl+C is pressed
        r = self.install()
        self.assertEqual(r.returncode, 1)
        self.assertIn("the pCloud check was stopped before it finished", r.stdout)
        self.assertIn("pcloud check", r.stdout)
        self.assertNotIn("the message above says why", r.stdout)
        self.assertNotIn("All set.", r.stdout)

    def test_no_internet_during_the_install_is_not_blamed_on_the_sign_in(self):
        self.env["YT2PCLOUD_HOSTS"] = "127.0.0.1:9"  # nothing answers there
        r = self.install(stdin=LOGIN)
        self.assertEqual(r.returncode, 1)
        self.assertIn("Could not reach pCloud", r.stderr)
        self.assertNotIn("sign-in did not work", r.stdout)
        self.assertSameFile(self.opener, "termux-url-opener")

    def fake_tool(self, name, body=""):
        path = os.path.join(self.tmp, "fakebin", name)
        with open(path, "w") as f:
            f.write("#!/bin/sh\n" + body)
        os.chmod(path, 0o755)

    def break_tool(self, name):
        """From now on the fake pkg or pip fails, as on a day when the download server is down."""
        with open(os.path.join(self.tmp, "fakebin", name), "a") as f:
            f.write(f'echo "{name}: unable to reach the download server" >&2\nexit 1\n')

    def only_these_tools(self, *names):
        """A phone that has nothing but the fakes and these few programs."""
        only = os.path.join(self.tmp, "onlybin")
        os.makedirs(only)
        for name in names:
            os.symlink(sys.executable if name == "python3" else shutil.which(name), os.path.join(only, name))
        self.env["PATH"] = os.path.join(self.tmp, "fakebin") + os.pathsep + only

    def test_a_tool_update_that_fails_does_not_stop_the_update_of_the_scripts(self):
        # python, ffmpeg, node and yt-dlp are on the phone already; only their update fails today
        for tool in ("ffmpeg", "node", "yt-dlp"):
            self.fake_tool(tool)
        self.break_tool("pkg")
        self.break_tool("pip")
        r = self.install(stdin=LOGIN)
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertIn("Termux could not update its tools just now", r.stdout)
        self.assertIn("yt-dlp could not be updated just now", r.stdout)
        self.assertSameFile(self.opener, "termux-url-opener")
        self.assertSameFile(self.command, "pcloud.sh")
        self.assertIn(self.saved()["auth"], self.mock.tokens)
        self.assertIn("All set.", r.stdout)

    def test_a_tool_that_is_missing_and_cannot_be_installed_stops_it_in_plain_words(self):
        self.break_tool("pkg")
        self.only_these_tools("bash", "sh", "dirname", "python3")  # no ffmpeg, no node
        r = self.install(stdin=LOGIN)
        self.assertEqual(r.returncode, 1)
        self.assertIn("Termux could not install ffmpeg", r.stdout)
        self.assertIn("run this again", r.stdout)
        self.assertFalse(os.path.exists(self.opener))

    def test_no_yt_dlp_at_all_stops_it_in_plain_words(self):
        self.break_tool("pip")
        self.only_these_tools("bash", "sh", "dirname", "python3")
        r = self.install(stdin=LOGIN)
        self.assertEqual(r.returncode, 1)
        self.assertIn("yt-dlp could not be installed", r.stdout)
        self.assertFalse(os.path.exists(self.opener))

    def test_falls_back_to_plain_yt_dlp_when_the_default_extra_fails(self):
        with open(os.path.join(self.tmp, "fakebin", "pip"), "a") as f:
            f.write('case "$*" in *"[default]"*) exit 1 ;; esac\n')
        r = self.install(stdin=LOGIN)
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        with open(os.path.join(self.tmp, "fake-calls.log")) as f:
            self.assertIn("pip install -U yt-dlp yt-dlp-ejs mutagen", f.read())


if __name__ == "__main__":
    unittest.main()

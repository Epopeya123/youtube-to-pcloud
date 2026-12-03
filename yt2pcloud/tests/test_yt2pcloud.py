"""Tests for yt2pcloud, against the fake pCloud in mock_pcloud.py.

    python3 -m unittest discover -s yt2pcloud/tests -v

The share-script tests also need yt-dlp and ffmpeg; they are skipped without them.
Nothing here talks to the real pCloud or the real YouTube.
"""

import functools
import http.server
import json
import os
import shutil
import struct
import subprocess
import sys
import tempfile
import threading
import time
import unittest
import urllib.parse

from mock_pcloud import EMAIL, PASSWORD, TFA_CODE, MockPCloud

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
        # after the first "no", each further password costs a single try
        self.assertEqual([way for _, way in self.mock.sign_ins()],
                         ["digest", "digest", "password", "password", "password"])

    def test_a_typing_slip_does_not_change_the_way_of_signing_in(self):
        r = self.run_cli("login", stdin=f"{EMAIL}\nnope\n\n\n{PASSWORD}\n")
        self.assertEqual(r.returncode, 0, r.stderr)
        self.run_cli("logout")
        mark = len(self.mock.calls)
        r = self.run_cli("login", stdin=f"\n{PASSWORD}\n")
        self.assertEqual(r.returncode, 0, r.stderr)
        sent = json.dumps([p for _, _, p in self.calls_since(mark)])
        self.assertNotIn(PASSWORD, sent)  # the digest way still works, so it is still the first choice

    def test_a_space_typed_by_the_keyboard_is_mentioned(self):
        r = self.run_cli("login", stdin=f"{EMAIL}\nnope \n")
        self.assertIn("starts or ends with a space", r.stdout)

    def test_a_stray_space_after_the_password_is_forgiven(self):
        r = self.run_cli("login", stdin=f"{EMAIL}\n{PASSWORD} \n")
        self.assertEqual(r.returncode, 0, r.stderr)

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

    def test_empty_answers_are_not_sent_to_pcloud(self):
        r = self.run_cli("login", stdin="\n\n")
        self.assertEqual(r.returncode, 1)
        self.assertIn("Both the email and the password are needed", r.stderr)
        self.assertEqual(self.mock.sign_ins(), [])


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

    def test_check_says_how_long_the_login_will_last(self):
        self.logged_in()
        r = self.run_cli("check")
        ends = time.localtime(time.time() + pcloud.TOKEN_LIFETIME)
        unused = time.localtime(time.time() + pcloud.TOKEN_IDLE_LIFETIME)
        self.assertIn(f"This login lasts until {ends.tm_mday} {pcloud.MONTHS[ends.tm_mon - 1]} {ends.tm_year}.",
                      r.stdout)
        self.assertIn(f"would end on {unused.tm_mday} {pcloud.MONTHS[unused.tm_mon - 1]} {unused.tm_year}", r.stdout)

    def test_check_works_when_pcloud_does_not_tell_how_long(self):
        self.logged_in()
        for token in self.mock.tokens.values():
            token["device"] = "something else"  # the login cannot be told apart from the phone's other ones
        r = self.run_cli("check")
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertNotIn("This login lasts", r.stdout)
        self.assertIn("All good.", r.stdout)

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
        self.assertIn("pcloud.py check", r.stdout)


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
        self.assertIn("  m4a: 1 of 2\n  mp3: 1 of 1\n", r.stdout)
        self.assertIn("pCloud read a title or artist from inside the file for 1 of them.", r.stdout)
        newest = r.stdout.split("The newest songs:\n")[1].splitlines()
        self.assertTrue(newest[0].startswith("  picture     /My Music/New.m4a"), newest)
        self.assertTrue(newest[2].startswith("  no picture  /My Music/Old.m4a"), newest)
        self.assertIn("a song marked as having a picture: pCloud made the picture.", r.stdout)
        self.assertIn("a song marked as having none: pCloud could not make one (code 1014", r.stdout)
        self.assertEqual({m for _, m, _ in self.calls_since(mark)}, {"listfolder", "getthumblink"})

    def test_covers_before_anything_was_uploaded(self):
        r = self.run_cli("covers")
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertIn("No songs in pCloud /My Music yet.", r.stdout)

    def test_check_counts_the_pictures_too(self):
        self.mock.add_file("/My Music/One.m4a", thumb=True)
        self.mock.add_file("/My Music/Two.m4a")
        r = self.run_cli("check")
        self.assertIn("2 songs (pCloud has a small picture for 1 of them)", r.stdout)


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
        self.assertIn("uploaded ", r.stdout)
        self.assertIn(" Nov 2026", r.stdout)
        self.assertNotIn("uploadfile", self.mock.methods())
        self.assertEqual(self.mock.playlist("Gym")["files"], [existing])

    def test_bad_playlist_choice_is_skipped(self):
        r = self.run_cli("ask", self.song(), stdin="y\n9,x\n")
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertIn("skipped '9'", r.stdout)
        self.assertIn("skipped 'x'", r.stdout)

    def test_expired_login_asks_again_and_carries_on(self):
        self.mock.expire_tokens()
        r = self.run_cli("ask", self.song(), stdin="y\n" + LOGIN + "1\n")
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertIn("expired", r.stdout)
        self.assertEqual(len(self.mock.playlist("Chill")["files"]), 1)
        # the question about uploading came before any sign-in question
        self.assertLess(r.stdout.index("Upload Song.m4a"), r.stdout.index("pCloud email"))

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
        self.assertIn("File not found", r.stderr)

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

    def test_search_by_a_word_then_pick(self):
        r = self.run_cli("ask", stdin="OLD\n1\ny\n\n")
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertEqual(list(self.mock.files_in("/My Music")), ["Old tune.mp3"])

    def test_a_number_that_is_not_listed_and_a_word_that_matches_nothing(self):
        r = self.run_cli("ask", stdin="7\nzzz\n\n")
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertIn("That number is not in the list", r.stdout)
        self.assertIn('No audio file has "zzz"', r.stdout)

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

    def test_names_without_letters_never_match(self):
        library = [{"name": "!!!.m4a"}, {"name": "Song.m4a"}]
        self.assertEqual(pcloud._matches(library, pcloud.name_key("???")), [])
        self.assertEqual(pcloud._matches(library, pcloud.name_key("song")), [{"name": "Song.m4a"}])

    def test_a_dot_in_a_title_is_not_taken_for_a_file_extension(self):
        self.assertEqual(pcloud._song_key("Mr. Brightside.m4a"), pcloud.name_key("Mr. Brightside"))
        self.assertEqual(pcloud._song_key("Vol. 2"), pcloud.name_key("Vol. 2"))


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


class ScriptBase(Base):
    def setUp(self):
        super().setUp()
        self.downloads = os.path.join(self.tmp, "storage", "shared", "Podcasts")
        os.makedirs(os.path.join(self.tmp, ".config", "yt2pcloud"), exist_ok=True)
        with open(os.path.join(self.tmp, ".config", "yt2pcloud", "settings.sh"), "w") as f:
            f.write(f'DOWNLOAD_DIR="{self.downloads}"\nYT2PCLOUD_HOME="{YT2PCLOUD}"\n')

    def script(self, name, argument, stdin):
        return subprocess.run(["bash", os.path.join(YT2PCLOUD, name), argument],
                              input=stdin, text=True, capture_output=True, env=self.env, timeout=180,
                              start_new_session=True)


@unittest.skipUnless(TERMUX_LIKE and _tools_present(), "needs Linux/macOS with yt-dlp, ffmpeg and bash")
class ShareScriptTests(ScriptBase):
    """Runs the real termux-url-opener: yt-dlp downloads from a local web server."""

    def setUp(self):
        super().setUp()
        self.logged_in()
        media = os.path.join(self.tmp, "www")
        os.makedirs(media)
        subprocess.run(["ffmpeg", "-loglevel", "error", "-f", "lavfi", "-i", "sine=frequency=440:duration=2",
                        "-c:a", "aac", os.path.join(media, "test_tone.m4a")], check=True)

        class Quiet(http.server.SimpleHTTPRequestHandler):
            def log_message(self, *args):
                pass

        handler = functools.partial(Quiet, directory=media)
        self.web = http.server.ThreadingHTTPServer(("127.0.0.1", 0), handler)
        threading.Thread(target=self.web.serve_forever, daemon=True).start()
        self.addCleanup(self.web.server_close)
        self.addCleanup(self.web.shutdown)
        self.url = f"http://127.0.0.1:{self.web.server_address[1]}/test_tone.m4a"

    def share(self, stdin):
        return self.script("termux-url-opener", self.url, stdin)

    def test_download_then_upload_and_playlist(self):
        r = self.share("y\n2\n\n")
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertEqual(os.listdir(self.downloads), ["test_tone.m4a"])
        self.assertIn("Saved: test_tone.m4a", r.stdout)
        self.assertEqual(list(self.mock.files_in("/My Music")), ["test_tone.m4a"])
        self.assertEqual(len(self.mock.playlist("Gym")["files"]), 1)
        self.assertIn("Done. Press Enter to close.", r.stdout)

    def test_download_only(self):
        r = self.share("n\n\n")
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertEqual(os.listdir(self.downloads), ["test_tone.m4a"])
        self.assertNotIn("uploadfile", self.mock.methods())

    def page_with_cover(self, picture):
        """A web page with the tone and a cover picture, the way a video page offers its thumbnail."""
        media, base = os.path.join(self.tmp, "www"), self.url.rsplit("/", 1)[0]
        made = subprocess.run(["ffmpeg", "-loglevel", "error", "-f", "lavfi", "-i", "testsrc=size=640x360",
                               "-frames:v", "1", os.path.join(media, picture)])
        if made.returncode:
            self.skipTest(f"this ffmpeg cannot write {picture}")
        with open(os.path.join(media, "song.html"), "w") as f:
            f.write(f'<html><head><title>Cover Song</title><meta property="og:image" content="{base}/{picture}">'
                    '</head><body><audio src="test_tone.m4a"></audio></body></html>')
        self.url = f"{base}/song.html"

    def downloaded_song(self, r):
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        files = os.listdir(self.downloads)
        self.assertEqual(len(files), 1, files)  # the song, and no picture file left beside it
        self.assertTrue(files[0].startswith("Cover Song") and files[0].endswith(".m4a"), files)
        return os.path.join(self.downloads, files[0])

    def test_the_cover_is_stored_as_a_jpeg_and_the_sound_is_left_alone(self):
        # YouTube hands out WebP pictures; left to itself yt-dlp stores them as a PNG ten times the size
        self.page_with_cover("cover.webp")
        song = self.downloaded_song(self.share("n\n\n"))
        kind, picture = cover_of(song)
        self.assertEqual(kind, "JPEG")
        self.assertEqual(picture[:3], b"\xff\xd8\xff")

        def sound(path):
            return subprocess.run(["ffmpeg", "-loglevel", "error", "-i", path, "-map", "0:a", "-c", "copy",
                                   "-f", "md5", "-"], capture_output=True, text=True, check=True).stdout
        self.assertEqual(sound(song), sound(os.path.join(self.tmp, "www", "test_tone.m4a")))

    def test_a_cover_that_is_already_a_jpeg_is_kept(self):
        self.page_with_cover("cover.jpg")
        kind, picture = cover_of(self.downloaded_song(self.share("n\n\n")))
        self.assertEqual(kind, "JPEG")
        with open(os.path.join(self.tmp, "www", "cover.jpg"), "rb") as f:
            self.assertEqual(picture, f.read())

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
        self.assertIn("the pCloud sign-in did not work", r.stdout)
        self.assertNotIn("All set.", r.stdout)
        self.assertSameFile(self.opener, "termux-url-opener")
        self.assertSameFile(self.file_hook, "termux-file-editor")

    def test_falls_back_to_plain_yt_dlp_when_the_default_extra_fails(self):
        with open(os.path.join(self.tmp, "fakebin", "pip"), "a") as f:
            f.write('case "$*" in *"[default]"*) exit 1 ;; esac\n')
        r = self.install(stdin=LOGIN)
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        with open(os.path.join(self.tmp, "fake-calls.log")) as f:
            self.assertIn("pip install -U yt-dlp yt-dlp-ejs mutagen", f.read())


if __name__ == "__main__":
    unittest.main()

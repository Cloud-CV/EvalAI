"""How the website's logs reach CloudWatch: deploy/website/send_logs.py."""

import importlib.util
import json
import os
import re
import stat
import subprocess
import sys
import tempfile
import time
from pathlib import Path
from unittest import TestCase, mock

import yaml

from tests.unit.settings.test_website_start import FOLDER, _Loader

ROOT = FOLDER.parents[1]

# Stand-ins for the two programs. The journal's lines are in a file, and each
# line's number is its cursor. AWS notes every request, or fails when told to.
JOURNALCTL = """
import json, os, sys
after = [a.split("=")[1] for a in sys.argv if a.startswith("--after-cursor=")]
names = [a.split("=")[1] for a in sys.argv if a.startswith("--identifier=")]
assert bool(after) != ("--boot" in sys.argv)
for number, line in enumerate(open(os.environ["FAKE"] + "/journal"), 1):
    entry = json.loads(line)
    if number > int(after[0] if after else 0) and entry["SYSLOG_IDENTIFIER"] in names:
        print(json.dumps(dict(entry, __CURSOR=str(number))))
"""
AWS = """
import json, os, sys
folder = os.environ["FAKE"]
if os.path.exists(folder + "/aws-is-down"):
    sys.exit("Could not connect")
request = {"action": sys.argv[2], "stream": sys.argv[sys.argv.index("--log-stream-name") + 1]}
if "--log-events" in sys.argv:
    request["lines"] = json.load(sys.stdin)
with open(folder + "/requests", "a") as file:
    file.write(json.dumps(request) + "\\n")
for problem in ("tooOldLogEventEndIndex", "tooNewLogEventStartIndex"):
    if os.path.exists(folder + "/" + problem):
        print(json.dumps({"rejectedLogEventsInfo": {problem: 1}}, indent=4))
if request["action"] == "create-log-stream" and os.path.exists(folder + "/stream-exists"):
    sys.exit("ResourceAlreadyExistsException")
"""


def _module():
    spec = importlib.util.spec_from_file_location(
        "send_logs", FOLDER / "send_logs.py"
    )
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


class TestSendLogs(TestCase):
    def setUp(self):
        self.module = _module()
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.folder = Path(folder.name)
        (self.folder / "journal").touch()
        for name, code in (("journalctl", JOURNALCTL), ("aws", AWS)):
            program = self.folder / name
            program.write_text("#!%s\n%s" % (sys.executable, code))
            program.chmod(program.stat().st_mode | stat.S_IXUSR)
        environment = {"PATH": str(self.folder), "FAKE": str(self.folder)}
        patch = mock.patch.dict(os.environ, environment)
        patch.start()
        self.addCleanup(patch.stop)

    def write(self, *messages, source="django-1", at=1_750_000_000_000):
        with open(self.folder / "journal", "a") as journal:
            for number, message in enumerate(messages):
                entry = {
                    "SYSLOG_IDENTIFIER": "evalai-website-" + source,
                    "MESSAGE": message,
                    "__REALTIME_TIMESTAMP": str((at + number) * 1000),
                }
                journal.write(json.dumps(entry) + "\n")

    def send(self):
        self.module.send_new_lines("group", "i-1", self.folder / "cursor")

    def requests(self):
        path = self.folder / "requests"
        text = path.read_text() if path.exists() else ""
        return [json.loads(line) for line in text.splitlines()]

    def sent(self):
        return [
            line["message"]
            for request in self.requests()
            for line in request.get("lines", [])
        ]

    def test_each_line_is_sent_once(self):
        self.write("one\n", "two\n")
        self.write("three", source="nodejs-1", at=1_750_000_000_500)
        self.write("something else on the server", source="other")
        self.send()
        self.send()
        self.write("four", source="server")
        self.send()

        self.assertEqual(
            self.sent(),
            ["django one", "django two", "nodejs three", "server four"],
        )
        self.assertEqual(
            [request["action"] for request in self.requests()],
            ["create-log-stream", "put-log-events", "put-log-events"],
        )

    def test_nothing_is_asked_of_aws_when_nothing_was_printed(self):
        self.send()
        self.assertEqual(self.requests(), [])

    def test_lines_wait_while_aws_does_not_answer(self):
        self.write("one")
        down = self.folder / "aws-is-down"
        down.touch()
        with self.assertRaises(RuntimeError):
            self.send()
        self.write("two")
        down.unlink()
        self.send()
        self.assertEqual(self.sent(), ["django one", "django two"])

    def test_a_stream_that_exists_is_used(self):
        (self.folder / "stream-exists").touch()
        self.write("one")
        self.send()
        self.assertEqual(self.sent(), ["django one"])

    def test_every_request_is_one_that_cloudwatch_accepts(self):
        day = 24 * 3600 * 1000
        self.write(*["short"] * 12_000)
        self.write(*["é" * 400_000] * 12, at=1_750_000_100_000)
        self.write("next day", at=1_750_000_000_000 + day)
        self.send()

        batches = [r["lines"] for r in self.requests() if "lines" in r]
        self.assertEqual(sum(map(len, batches)), 12_013)
        for lines in batches:
            times = [line["timestamp"] for line in lines]
            size = sum(len(line["message"].encode()) + 26 for line in lines)
            self.assertLessEqual(len(lines), 10_000)
            self.assertLessEqual(size, 1_048_576)
            self.assertEqual(times, sorted(times))
            self.assertLess(times[-1] - times[0], day)

    def test_bytes_that_are_not_text_do_not_stop_it(self):
        self.write([104, 105, 255], None, "after")
        self.send()
        self.assertEqual(
            self.sent(), ["django hi\ufffd", "django ", "django after"]
        )

    def test_one_time_codes_and_passwords_are_hidden(self):
        code = "MTI:1abcDEF-0123456789_xyz"
        for text in (
            "GET /api/auth/registration/account-confirm-email/%s/ HTTP/1.1",
            "GET /accounts/confirm-email/%s HTTP/1.1",
            "GET /accounts/password/reset/key/%s/ HTTP/1.1",
            "GET /accept-invitation/%s HTTP/1.1",
            "POST /api/challenges/%s/accept-invitation/ HTTP/1.1",
            "/auth/login?next=%%2Faccept-invitation%%2F%s&page=2",
            "GET /file?X-Amz-Signature=%s&page=2 HTTP/1.1",
            "GET /file?page=2&refresh_token=%s HTTP/1.1",
            "GET /go?to=https%%3A%%2F%%2Fa.b%%2F%%3Fpassword%%3D%s HTTP/1.1",
            "Authorization: Bearer %s",
            # The same, with some letters written as codes.
            "GET /accounts/confirm-email/%s HTTP/1.1".replace("c", "%%63", 2),
            "GET /accept-invitation/%s HTTP/1.1".replace("-", "%%252D"),
            "GET /file?refresh_token=%s HTTP/1.1".replace("_", "%%5f"),
            "Authorization: Bearer abcdefghijklmnop%%3D%s",
        ):
            with self.subTest(text):
                hidden = self.module.without_secrets(text % code)
                plain = text.replace("%%63", "c").replace("%%252D", "-")
                plain = plain.replace("%%5f", "_").replace(
                    "abcdefghijklmnop%%3D", ""
                )
                self.assertEqual(hidden, plain % "[hidden]")
        # A link inside a link, inside a link.
        for depth in ("", "25", "2525", "252525"):
            for text in (
                "GET /go?to=confirm-email%{0}2F{1} HTTP/1.1",
                "GET /go?to=x%{0}3Frefresh_token%{0}3D{1} HTTP/1.1",
                "GET /go?to=reset%{0}2Fconfirm%{0}2FMQ%{0}2F{1} HTTP/1.1",
            ):
                with self.subTest(text, depth=depth):
                    hidden = self.module.without_secrets(
                        text.format(depth, code)
                    )
                    self.assertNotIn(code, hidden)
                    self.assertTrue(hidden.endswith("[hidden] HTTP/1.1"))
        # The user's ID goes too: it is half of the link.
        self.assertEqual(
            self.module.without_secrets(
                '"https://eval.ai/auth/api/password/reset/confirm/MQ/%s" Safari'
                % code
            ),
            '"https://eval.ai/auth/api/password/reset/confirm/[hidden]" Safari',
        )

    def test_no_line_takes_long(self):
        for piece in (
            "a",
            "é",
            "/",
            "%2F",
            "a/",
            "?token",
            "&a",
            "confirm-email/",
            "/reset/confirm/a",
            "a/accept-invitation",
            "Bearer ",
            "Token a",
            "%25",
            "%2525",
            "%25252F",
            "%63",
            "%",
        ):
            with self.subTest(piece):
                line = (piece * 30_000)[: self.module.LONGEST_LINE]
                start = time.perf_counter()
                self.module.without_secrets(line)
                self.assertLess(time.perf_counter() - start, 1)

    def test_lines_from_the_future_get_the_time_they_are_sent(self):
        now = time.time() * 1000
        self.write("before", at=int(now) - 5_000)
        self.write("after", at=int(now) + 9 * 3600 * 1000)
        self.send()
        (before, after) = self.requests()[-1]["lines"]
        self.assertEqual(before["timestamp"], int(now) - 5_000)
        self.assertLess(abs(after["timestamp"] - now), 60_000)

    def test_refused_lines_are_reported_and_not_sent_again(self):
        (self.folder / "tooOldLogEventEndIndex").touch()
        self.write("old", "new")
        with mock.patch("builtins.print") as said:
            self.send()
            self.send()
        (call,) = said.call_args_list
        self.assertIn("too old", call.args[0])
        self.assertEqual(self.sent(), ["django old", "django new"])

    def test_lines_refused_as_too_new_are_sent_again(self):
        (self.folder / "tooNewLogEventStartIndex").touch()
        self.write("one", "two")
        with self.assertRaisesRegex(RuntimeError, "clock"):
            self.send()
        self.assertFalse((self.folder / "cursor").exists())
        self.assertEqual(self.sent(), ["django one", "django two"])

        (self.folder / "tooNewLogEventStartIndex").unlink()
        self.send()
        self.assertEqual(self.sent(), ["django one", "django two"] * 2)
        self.assertEqual((self.folder / "cursor").read_text(), "2")

    def test_no_batch_covers_too_much_time(self):
        hour = 3600 * 1000
        for hours, batches in (
            ((-26, -13, 0), 2),
            # The clock went back, then forward.
            ((-13, -26, 0), 2),
            ((0, -13, -26), 2),
            ((-13, -6, 0), 1),
        ):
            with self.subTest(hours):
                lines = [
                    (str(n), 1_750_000_000_000 + at * hour, "x")
                    for n, at in enumerate(hours)
                ]
                made = list(self.module.in_batches(lines))
                self.assertEqual(len(made), batches)
                self.assertEqual(sum(len(b) for _, b in made), 3)
                for _, batch in made:
                    times = [line["timestamp"] for line in batch]
                    self.assertLess(max(times) - min(times), 24 * hour)

    def test_a_token_at_the_longest_line_s_end_is_hidden(self):
        start = "Authorization: Bearer "
        filler = "." * (self.module.LONGEST_LINE - len(start) - 10) + " "
        self.write(filler + start + "SECRETSECRETSECRETSECRET")
        self.send()
        (line,) = self.sent()
        self.assertNotIn("SECRET", line)

    def test_a_problem_is_reported_once(self):
        results = [
            OSError("a"),
            OSError("a"),
            None,
            OSError("a"),
            OSError("b"),
        ]
        rounds = mock.Mock()
        rounds.wait.side_effect = [False, False, False, False, True]
        with mock.patch.object(
            self.module, "send_new_lines", side_effect=results
        ), mock.patch.object(
            self.module.threading, "Event", return_value=rounds
        ), mock.patch.object(self.module.signal, "signal"), mock.patch.dict(
            os.environ, {"STATE_DIRECTORY": "/nowhere"}
        ), mock.patch("builtins.print") as said:
            self.module.main("group", "stream")
        self.assertEqual(
            [call.args[0][-1] for call in said.call_args_list], ["a", "a", "b"]
        )

    def test_ordinary_lines_stay_as_they_are(self):
        for text in (
            "GET /api/challenges/challenge/97/?page=2&page_size=10 HTTP/1.1",
            "GET /web/challenges/challenge-page/97/leaderboard/ HTTP/1.1",
            "POST /api/auth/password/reset/ HTTP/1.1",
            "GET /auth/reset-password HTTP/1.1",
            "Token is invalid",
        ):
            with self.subTest(text):
                self.assertEqual(self.module.without_secrets(text), text)


class TestWebsiteLogs(TestCase):
    def test_every_container_prints_to_the_journal(self):
        compose = yaml.safe_load((FOLDER / "compose.yml").read_text())
        for name, service in compose["services"].items():
            with self.subTest(name):
                # Plain text. nerdctl refuses most of Docker's {{fields}} here,
                # and nginx stops at once when it cannot print.
                tag = f"{compose['name']}-{name}-1"
                self.assertEqual(
                    service["logging"],
                    {"driver": "journald", "options": {"tag": tag}},
                )
        module = _module()
        self.assertEqual(module.PREFIX, compose["name"] + "-")
        self.assertEqual(
            set(module.SOURCES),
            {"server"} | {name + "-1" for name in compose["services"]},
        )

    def test_logs_cannot_stop_the_website(self):
        script = (FOLDER / "start-server.sh").read_text()
        (start,) = re.findall(
            r"^systemd-run --quiet --unit=evalai-send-logs.*?[^\\]\n",
            script,
            re.M | re.S,
        )
        self.assertTrue(start.endswith("||\n"), start)
        # The AWS command stops without a home folder.
        self.assertIn("--setenv=HOME=/var/lib/evalai-send-logs ", start)
        # It starts before the containers, to send what they print when they fail.
        self.assertLess(
            script.index("evalai-send-logs"), script.index("\nstart memcached")
        )

    def test_starting_a_container_prints_only_problems(self):
        # As nerdctl prints it, with every setting of the container.
        ran = (
            'time="2026-12-26T08:01:15Z" level=info msg="Running [nerdctl run'
            ' -e=RDS_PASSWORD=hunter2 -e=NOTE=\\" level=error -d]"'
        )
        problem = 'time="2026-12-26T08:01:15Z" level=fatal msg="no such image"'
        script = (FOLDER / "start-server.sh").read_text()
        (start,) = re.findall(r"^start\(\) \{\n.*?^\}\n", script, re.M | re.S)
        self.assertNotIn("compose up", script.replace(start, ""))
        for result in (0, 1):
            with self.subTest(result):
                done = subprocess.run(
                    [
                        "bash",
                        "-c",
                        "set -euo pipefail\n"
                        'compose() { printf "%s\\n" "$RAN" "$PROBLEM" >&2; '
                        f"return {result}; }}\n{start}start nodejs\necho went on",
                    ],
                    env={**os.environ, "RAN": ran, "PROBLEM": problem},
                    capture_output=True,
                    text=True,
                    timeout=20,
                )
                self.assertEqual(done.returncode, result)
                self.assertEqual(
                    done.stdout,
                    problem + "\n" + ("" if result else "went on\n"),
                )
                self.assertEqual(done.stderr, "")

    def test_servers_can_only_add_lines(self):
        logs = yaml.load((FOLDER / "logs.yaml").read_text(), _Loader)
        (statement,) = logs["Resources"]["SendLogs"]["Properties"][
            "PolicyDocument"
        ]["Statement"]
        self.assertEqual(
            statement["Action"], ["logs:CreateLogStream", "logs:PutLogEvents"]
        )
        self.assertTrue(
            statement["Resource"].endswith(
                ":log-group:/evalai/${Environment}/website:*"
            )
        )
        self.assertEqual(
            statement["Condition"],
            {"IpAddress": {"aws:SourceIp": "GatewayAddresses"}},
        )

    def test_the_gateway_cannot_be_forgotten(self):
        logs = yaml.load((FOLDER / "logs.yaml").read_text(), _Loader)
        gateway = logs["Parameters"]["GatewayAddresses"]
        self.assertNotIn("Default", gateway)
        for address, accepted in (
            ("192.0.2.1/32", True),
            ("0.0.0.0/0", True),
            ("192.0.2.0/24", False),
        ):
            with self.subTest(address):
                match = re.match(gateway["AllowedPattern"], address)
                self.assertEqual(bool(match), accepted)

    def test_sending_can_be_stopped(self):
        logs = yaml.load((FOLDER / "logs.yaml").read_text(), _Loader)
        self.assertEqual(logs["Resources"]["SendLogs"]["Condition"], "Send")
        self.assertNotIn("Condition", logs["Resources"]["Logs"])

    def test_logs_outlive_their_stack(self):
        logs = yaml.load((FOLDER / "logs.yaml").read_text(), _Loader)
        group = logs["Resources"]["Logs"]
        self.assertEqual(group["DeletionPolicy"], "Retain")
        self.assertEqual(
            group["Properties"]["LogGroupName"],
            "/evalai/${Environment}/website",
        )
        self.assertIn(
            '"/evalai/$ENVIRONMENT/website"',
            (FOLDER / "start-server.sh").read_text(),
        )
        self.assertEqual(logs["Mappings"]["Keep"]["production"]["Days"], 90)

    def test_the_applications_messages_are_printed(self):
        compose = yaml.safe_load((FOLDER / "compose.yml").read_text())
        name = "PRINT_MESSAGES"
        # What the containers get, with a word for each of the server's values.
        environment = {
            key: re.sub(r"\$\{[^}]+\}", "x", value)
            for key, value in compose["services"]["django"][
                "environment"
            ].items()
        }
        wanted = environment[name]
        code = (
            "import django, logging; django.setup(); "
            "logging.getLogger('apps.base').info('hello')"
        )
        for value, printed in ((wanted, True), ("", False)):
            with self.subTest(value):
                ran = subprocess.run(
                    [sys.executable, "-c", code],
                    cwd=ROOT,
                    env={
                        **environment,
                        "PATH": os.environ["PATH"],
                        "DJANGO_SETTINGS_MODULE": "settings.prod",
                        "RDS_SSL_ROOT_CERT": __file__,
                        "SECRET_KEY": "k" * 64,
                        "TRUSTED_PROXY_COUNT": "2",
                        name: value,
                    },
                    capture_output=True,
                    text=True,
                    timeout=60,
                )
                self.assertEqual(ran.returncode, 0, ran.stderr[-2000:])
                self.assertEqual("INFO hello" in ran.stderr, printed)

    def test_requests_name_the_visitor(self):
        # The connection's own address is the load balancer's.
        text = (ROOT / "docker/prod/nodejs/nginx_production.conf").read_text()
        self.assertIn("log_format visits '$http_x_forwarded_for ", text)
        self.assertIn("access_log /var/log/nginx/access.log visits;", text)

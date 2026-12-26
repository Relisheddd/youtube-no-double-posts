"""The real adapter speaking real HTTP to a fake YouTube. No Google calls.

Connections are socket pairs rather than TCP ports, so this also runs in sandboxes that
forbid listening. DNS, TCP and TLS are therefore not exercised.
"""
import contextlib
import http.client
import io
import json
import os
import re
import signal
import socket
import sqlite3
import subprocess
import sys
import tempfile
import threading
import unittest
from http.server import BaseHTTPRequestHandler
from pathlib import Path
from unittest import mock
from urllib.parse import parse_qs, urlsplit

SCRIPTS = Path(__file__).resolve().parents[1] / "scripts"
sys.path.insert(0, str(SCRIPTS))

import upload as cli
from ledger import (AuthError, DuplicateContent, DuplicateRemoteMatch, LedgerBusy, LedgerError,
                    ManualIntervention, RemoteRejected, ScheduleMissed, TransientError,
                    UploadInterrupted, UploadLedger, WrongChannel)
from youtube_api import TokenFile, YouTubeAPI

UNIT = 256 * 1024
DATA = os.urandom(UNIT * 3 + 17)
META = {"snippet": {"title": "Fixture", "description": "hello"}, "status": {"privacyStatus": "private"}}


class FakeGoogle:
    base = "http://fake.invalid"

    def __init__(self):
        self.sessions, self.videos, self.log, self.faults = {}, {}, [], []
        self.hidden = self.empty_404 = False
        self.channel, self.valid_token, self.page_size, self.range_prefix = "UC1", "good", 50, "bytes="

    def connect(self):
        client, server = socket.socketpair()
        threading.Thread(target=self.serve, args=(server,), daemon=True).start()
        return client

    def serve(self, connection):
        with connection, contextlib.suppress(OSError):  # killed clients are part of the tests
            Handler(connection, ("fake", 0), self)

    def fault(self, kind):
        """Pop the next planned fault if it applies to this kind of request."""
        if self.faults and self.faults[0][0] == kind:
            return self.faults.pop(0)[1]

    def puts(self):
        return [r for m, p, r in self.log if m == "PUT" and not r.startswith("bytes */")]


class Handler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"

    def log_message(self, *args):
        pass

    def reply(self, status, body=None, **headers):
        data = json.dumps(body).encode() if body is not None else b""
        self.send_response(status)
        for name, value in headers.items():
            self.send_header(name.replace("_", "-"), value)
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)

    def error(self, status, reason):
        self.reply(status, {"error": {"message": reason, "errors": [{"reason": reason}]}})

    def drop(self):
        self.close_connection = True
        self.connection.shutdown(2)

    def handle_any(self):
        s, url = self.server, urlsplit(self.path)
        body = self.rfile.read(int(self.headers.get("Content-Length", 0)))
        content_range = self.headers.get("Content-Range", "")
        s.log.append((self.command, url.path, content_range))
        if url.path == "/token":
            if parse_qs(body.decode())["refresh_token"] == ["revoked"]:
                return self.reply(400, {"error": "invalid_grant"})
            return self.reply(200, {"access_token": s.valid_token, "expires_in": 3600})
        if self.headers.get("Authorization") != f"Bearer {s.valid_token}":
            return self.error(401, "authError")
        query = {k: v[0] for k, v in parse_qs(url.query).items()}
        if self.command == "POST":
            fault = s.fault("begin")
            if fault:
                return self.error(fault, "planned")
            meta = json.loads(body)
            assert set(query["part"].split(",")) == set(meta), "part must match the body"
            sid = str(len(s.sessions) + 1)
            s.sessions[sid] = {"data": bytearray(), "meta": meta, "id": None, "gone": False,
                               "total": int(self.headers["X-Upload-Content-Length"])}
            return self.reply(200, Location=f"{s.base}/session/{sid}?upload_id=secret")
        if self.command == "PUT":
            return self.put(s, s.sessions[url.path.rsplit("/", 1)[1]], content_range, body)
        fault = s.fault("get")
        if fault:
            return self.error(fault, "planned")
        if url.path.endswith("/channels"):
            return self.reply(200, {"kind": "c", "items": [{"id": s.channel, "contentDetails": {
                "relatedPlaylists": {"uploads": "UU1"}}}]})
        if url.path.endswith("/playlistItems"):
            if s.empty_404 and not s.videos:
                return self.error(404, "playlistNotFound")
            ids, start = [] if s.hidden else list(s.videos), int(query.get("pageToken", 0))
            result = {"kind": "p", "items": [{"contentDetails": {"videoId": i}}
                                             for i in ids[start:start + s.page_size]]}
            if start + s.page_size < len(ids):
                result["nextPageToken"] = str(start + s.page_size)
            return self.reply(200, result)
        self.reply(200, {"kind": "v", "items": [
            {"id": i, "snippet": {"channelId": s.channel, "description": s.videos[i]}}
            for i in query["id"].split(",") if i in s.videos]})

    do_GET = do_POST = do_PUT = handle_any

    def put(self, s, session, content_range, body):
        asking = content_range.startswith("bytes */")
        fault = s.fault("query" if asking else "chunk")
        if session["gone"] or fault == "expire":
            session["gone"] = True
            return self.error(404, "notFound")
        if isinstance(fault, int):
            return self.error(fault, "planned")
        if not asking and not session["id"]:
            first, last, total = map(int, re.fullmatch(r"bytes (\d+)-(\d+)/(\d+)", content_range).groups())
            assert total == session["total"] and last - first + 1 == len(body)
            if first != len(session["data"]):
                return self.error(400, "badOffset")
            if fault == "partial":
                body = body[:1000]
            session["data"] += body
            if len(session["data"]) == total:
                session["id"] = f"vid{len(s.videos) + 1}"
                s.videos[session["id"]] = session["meta"]["snippet"]["description"]
            if fault == "drop":
                return self.drop()
        if session["id"]:
            return self.reply(201, {"id": session["id"]})
        headers = {"Range": f"{s.range_prefix}0-{len(session['data']) - 1}"} if session["data"] else {}
        self.reply(308, **headers)


CHILD = """
import http.client, os, signal, socket, sys
sys.path.insert(0, sys.argv[1])
from ledger import *
from youtube_api import YouTubeAPI
import json
fds = [int(n) for n in sys.argv[7].split(",")]
http.client.HTTPConnection.connect = lambda c: setattr(c, "sock", socket.socket(fileno=fds.pop()))
def hook(stage):
    if stage == sys.argv[5]:
        os.kill(os.getpid(), signal.SIGKILL)
print(UploadLedger(sys.argv[2]).run(YouTubeAPI(lambda force: "good", base=sys.argv[3]), job_key="k",
      content=sys.argv[4], metadata=json.loads(sys.argv[6]), chunk_size=262144, crash_hook=hook))
"""


class AdapterTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.dir = Path(temp.name)
        self.google = FakeGoogle()
        google = self.google
        patch = mock.patch.object(http.client.HTTPConnection, "connect",
                                  lambda c: setattr(c, "sock", google.connect()))
        patch.start()
        self.addCleanup(patch.stop)
        self.video = self.dir / "v.mp4"
        self.video.write_bytes(DATA)
        self.sleeps = []
        self.ledger = UploadLedger(self.dir / "l.db", sleep=self.sleeps.append)

    def api(self, token=lambda force: "good"):
        return YouTubeAPI(token, base=self.google.base)

    def run_job(self, key="k", meta=META, ledger=None, api=None, **options):
        return (ledger or self.ledger).run(api or self.api(), job_key=key, content=self.video,
                                           metadata=meta, chunk_size=UNIT, **options)

    def child(self, stage):
        sockets = [self.google.connect() for _ in range(14)]
        fds = [s.fileno() for s in sockets]
        process = subprocess.Popen(
            [sys.executable, "-c", CHILD, str(SCRIPTS), str(self.dir / "l.db"), self.google.base,
             str(self.video), stage, json.dumps(META), ",".join(map(str, fds))],
            stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True, pass_fds=fds)
        for item in sockets:
            item.close()
        return process

    def lose_outcome(self):
        """Video is created, the response is lost, and the session then expires."""
        self.google.faults = [("chunk", None)] * 3 + [("chunk", "drop"), ("query", "expire")]

    def test_happy_path_sends_exact_bytes_marker_and_ranges(self):
        self.assertEqual(self.run_job(), "vid1")
        self.assertEqual(self.run_job(), "vid1")
        self.assertEqual(bytes(self.google.sessions["1"]["data"]), DATA)
        self.assertEqual(self.google.videos["vid1"], "hello\n\nref: " + UploadLedger.marker_for("k"))
        self.assertEqual(self.google.puts()[0], f"bytes 0-{UNIT - 1}/{len(DATA)}")
        self.assertNotIn("idempotency_marker", self.google.sessions["1"]["meta"])

    def test_sigkill_at_every_stage_then_rerun_posts_once(self):
        for stage in ("after_claim", "after_session_created", "after_session_saved",
                      "before_final_chunk", "after_remote_chunk", "after_remote_complete"):
            with self.subTest(stage):
                self.doCleanups(), self.setUp()
                process = self.child(stage)
                process.communicate(timeout=60)
                self.assertEqual(process.returncode, -signal.SIGKILL)
                self.assertEqual(self.run_job(), "vid1")
                self.assertEqual(len(self.google.videos), 1)
                self.assertEqual(bytes(list(self.google.sessions.values())[-1]["data"]), DATA)

    def test_two_processes_at_once_post_once(self):
        children = [self.child("never") for _ in range(3)]
        outputs = [c.communicate(timeout=60) for c in children]
        self.assertEqual([o[0].strip() for o in outputs], ["vid1"] * 3, outputs)
        self.assertEqual(len(self.google.sessions), 1)

    def test_nonwaiting_ledger_reports_busy_but_status_works(self):
        with self.ledger._locked():
            other = UploadLedger(self.dir / "l.db", wait=False)
            self.assertEqual(other.jobs(), [])
            with self.assertRaises(LedgerBusy):
                self.run_job(ledger=other)

    def test_lost_responses_5xx_and_partial_chunks_resume_from_server_offset(self):
        for prefix in ("bytes=", ""):  # the guide shows both header styles
            with self.subTest(prefix):
                self.doCleanups(), self.setUp()
                self.google.range_prefix = prefix
                self.google.faults = [("begin", 503), ("chunk", 503), ("chunk", "partial"), ("chunk", "drop")]
                self.assertEqual(self.run_job(), "vid1")
                self.assertEqual(bytes(self.google.sessions["1"]["data"]), DATA)
                self.assertIn(f"bytes 1000-{1000 + UNIT - 1}/{len(DATA)}", self.google.puts())
                self.assertEqual(len(self.sleeps), 3)

    def test_lost_final_response_is_recovered_from_session(self):
        self.google.faults = [("chunk", None)] * 3 + [("chunk", "drop")]
        self.assertEqual(self.run_job(), "vid1")
        self.assertEqual(len(self.google.sessions), 1)

    def test_expired_before_final_chunk_restarts_even_if_listing_is_empty(self):
        self.google.faults = [("chunk", None), ("chunk", "expire")]
        self.assertEqual(self.run_job(), "vid1")
        self.assertEqual(len(self.google.sessions), 2)

    def test_expired_after_final_chunk_uses_marker(self):
        self.lose_outcome()
        self.assertEqual(self.run_job(), "vid1")
        self.assertEqual(len(self.google.sessions), 1)

    def test_expired_after_final_chunk_and_hidden_listing_never_reuploads(self):
        # The original draft created a second video here.
        self.lose_outcome()
        self.google.hidden = True
        for _ in range(3):
            with self.assertRaises(ManualIntervention):
                self.run_job()
        self.assertEqual((len(self.google.videos), len(self.google.sessions)), (1, 1))
        with self.assertRaises(DuplicateContent):
            self.run_job(key="renamed")
        self.google.hidden = False  # the listing catches up
        self.assertEqual(self.run_job(), "vid1")

    def test_rejected_final_chunk_blocks_then_human_resolves(self):
        self.google.faults = [("chunk", None)] * 3 + [("chunk", 400)]
        with self.assertRaises(ManualIntervention):
            self.run_job()
        self.google.sessions["1"]["gone"] = True
        with self.assertRaises(LedgerError):
            self.ledger.resolve(self.api(), "k", video_id="someone-elses")
        self.assertIsNone(self.ledger.resolve(self.api(), "k", not_uploaded=True))
        self.assertEqual(self.run_job(), "vid1")

    def test_wrong_human_answer_is_caught(self):
        self.lose_outcome()
        self.google.hidden = True
        with self.assertRaises(ManualIntervention):
            self.run_job()
        self.google.hidden = False
        with self.assertRaises(DuplicateRemoteMatch):
            self.ledger.resolve(self.api(), "k", not_uploaded=True)

    def test_failed_scan_never_counts_as_no_match(self):
        self.lose_outcome()
        self.google.hidden = True
        with self.assertRaises(ManualIntervention):
            self.run_job()
        self.google.faults = [("get", None), ("get", 403)]
        with self.assertRaises(RemoteRejected):
            self.run_job()
        self.assertEqual(len(self.google.sessions), 1)

    def test_deleted_ledger_finds_existing_video(self):
        self.run_job()
        self.assertEqual(self.run_job(ledger=UploadLedger(self.dir / "new.db")), "vid1")
        self.assertEqual(len(self.google.videos), 1)

    def test_pagination_exact_marker_and_conflict(self):
        marker = UploadLedger.marker_for("k")
        self.google.page_size = 2
        self.google.videos = {f"o{i}": "other" for i in range(5)}
        self.google.videos.update(longer=marker + "0", a=f"x\n\nref: {marker}")
        self.assertEqual(self.api().find_by_marker(marker), ["a"])
        self.google.videos["b"] = marker
        for _ in range(2):
            with self.assertRaises(DuplicateRemoteMatch):
                self.run_job()
        self.assertEqual(self.google.sessions, {})

    def test_brand_new_channel_with_no_uploads_playlist(self):
        self.google.empty_404 = True
        self.assertEqual(self.run_job(), "vid1")

    def test_wrong_channel_is_refused(self):
        self.run_job()
        self.google.channel = "UC2"
        self.video.write_bytes(b"other")
        with self.assertRaises(WrongChannel):
            self.run_job(key="k2")

    def test_same_file_under_new_key_needs_permission(self):
        self.run_job()
        with self.assertRaises(DuplicateContent):
            self.run_job(key="k2")
        self.assertEqual(self.run_job(key="k2", allow_duplicate_content=True), "vid2")

    def test_outage_gives_up_then_next_run_resumes_same_session(self):
        self.google.faults = [("chunk", None), ("chunk", 503)] + [("query", 503)] * 5
        with self.assertRaises(UploadInterrupted):
            self.run_job()
        self.assertEqual(self.run_job(), "vid1")
        self.assertEqual(len(self.google.sessions), 1)

    def test_missed_schedule_is_not_published_late(self):
        late = {**META, "status": {"privacyStatus": "private", "publishAt": "2020-01-01T00:00:00Z"}}
        with self.assertRaises(ScheduleMissed):
            self.run_job(meta=late)
        self.assertEqual(self.google.sessions, {})
        self.assertEqual(self.run_job(meta=late, allow_late_publish=True), "vid1")

    def test_file_changed_during_upload_stops_before_final_chunk(self):
        def hook(stage):
            if stage == "after_session_saved":
                self.video.write_bytes(DATA + b"more")
        with self.assertRaises(LedgerError):
            self.run_job(crash_hook=hook)
        self.assertEqual(self.google.videos, {})

    def test_bad_metadata_is_refused_before_claiming_the_key(self):
        def meta(status=None, **snippet):
            return {"snippet": {**META["snippet"], **snippet}, "status": status or META["status"]}
        for bad in (meta(title=""), meta(title="x" * 101), meta(description="<b>"), meta(description="x" * 4999),
                    meta(description="ref: ytndp-abc"), {"snippet": META["snippet"]}, {**META, "id": "x"},
                    meta({"privacyStatus": "public", "publishAt": "2099-01-01T00:00:00Z"}),
                    meta({"privacyStatus": "private", "publishAt": "2099-01-01T00:00:00"})):
            with self.subTest(bad=str(bad)[:60]), self.assertRaises(ValueError):
                self.run_job(meta=bad)
        self.assertEqual(self.ledger.jobs(), [])

    def test_token_refresh_and_revocation(self):
        path = self.dir / "token.json"
        path.write_text(json.dumps({"client_id": "c", "client_secret": "s", "refresh_token": "r"}))
        token = TokenFile(path, self.google.base + "/token")
        token._token, token._expires = "stale", 9e12  # server says 401, adapter refreshes once
        self.assertEqual(self.run_job(api=self.api(token)), "vid1")
        path.write_text(json.dumps({"client_id": "c", "refresh_token": "revoked"}))
        with self.assertRaises(AuthError):
            token(True)

    def test_auth_failure_mid_upload_keeps_session(self):
        def hook(stage):
            if stage == "after_remote_chunk":
                self.google.valid_token = "rotated"
        with self.assertRaises(AuthError):
            self.run_job(crash_hook=hook)
        self.google.valid_token = "good"
        self.assertEqual(self.run_job(), "vid1")
        self.assertEqual(len(self.google.sessions), 1)

    def test_token_is_never_sent_to_another_host(self):
        for uri in ("https://evil.example/x", "http://www.googleapis.com/x", "https://xgoogleapis.com/x", ""):
            with self.assertRaises(RemoteRejected):
                self.api().query_upload(uri, 1)

    def test_errors_and_files_do_not_expose_the_session(self):
        with contextlib.closing(sqlite3.connect(self.dir / "l.db")):
            self.assertEqual(os.stat(self.dir / "l.db").st_mode & 0o777, 0o600)
        refuse = mock.patch.object(http.client.HTTPConnection, "connect", side_effect=OSError("secret"))
        with refuse, self.assertRaises(TransientError) as caught:
            self.api().query_upload(self.google.base + "/secret", 1)
        self.assertNotIn("secret", str(caught.exception))
        self.run_job()
        self.assertNotIn("upload_id", json.dumps(self.ledger.jobs()))

    def test_adopted_video_is_never_uploaded_again(self):
        old = self.run_job("old")  # stands in for a video the old bot posted
        self.google.log.clear()
        ledger = UploadLedger(self.dir / "new.db", sleep=self.sleeps.append)
        job = {"job_key": "k", "content": self.video, "metadata": META}
        with self.assertRaises(LedgerError):
            ledger.adopt(self.api(), video_id="not-mine", **job)
        self.assertEqual(ledger.jobs(), [])
        for _ in range(2):  # repeating it is harmless
            self.assertEqual(ledger.adopt(self.api(), video_id=old, **job), old)
        with self.assertRaises(LedgerError):
            ledger.adopt(self.api(), video_id="other", **job)
        self.assertEqual(self.run_job("k", ledger=ledger), old)
        with self.assertRaises(DuplicateContent):
            self.run_job("renamed", ledger=ledger)
        self.assertEqual({m for m, _, _ in self.google.log}, {"GET"})

    def test_adopt_command_and_verify(self):
        old = self.run_job("old")
        meta = self.dir / "m.json"
        meta.write_text(json.dumps(META))
        job = ("--token", "unused", "--key", "k")

        def run(command, *extra):
            out, err = io.StringIO(), io.StringIO()
            with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
                code = cli.main(["--ledger", str(self.dir / "new.db"), command, *job, *extra], api=self.api())
            return code, out.getvalue().strip(), err.getvalue()
        files = ("--file", str(self.video), "--metadata", str(meta))
        self.assertEqual(run("adopt", *files, "--video-id", old)[:2], (0, old))
        self.assertEqual(run("upload", *files)[:2], (0, old))
        code, _, message = run("verify")
        self.assertEqual(code, 1)
        self.assertIn("adopted", message)

    def test_command_line_exit_codes(self):
        meta = self.dir / "m.json"
        meta.write_text(json.dumps(META))

        def run(command, *extra):
            out, err = io.StringIO(), io.StringIO()
            with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
                code = cli.main(["--ledger", str(self.dir / "l.db"), command, *extra], api=self.api())
            return code, out.getvalue().strip()
        job = ("--token", "unused", "--key", "k")
        files = ("--file", str(self.video), "--metadata", str(meta))
        self.assertEqual(run("upload", *job, *files), (0, "vid1"))
        self.assertEqual(run("verify", *job), (0, "verified vid1"))
        self.google.hidden = True
        self.assertEqual(run("verify", *job)[0], 3)
        self.assertEqual(run("status")[0], 0)
        with self.ledger._locked():
            self.assertEqual(run("upload", *job, *files)[0], 75)
        self.video.write_bytes(b"changed")
        self.assertEqual(run("upload", *job, *files)[0], 3)


if __name__ == "__main__":
    unittest.main()

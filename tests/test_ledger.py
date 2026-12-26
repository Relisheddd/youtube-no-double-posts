import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))

from ledger import (
    DuplicateRemoteMatch,
    ManualIntervention,
    PayloadChanged,
    SessionExpired,
    UploadAPI,
    UploadLedger,
    UploadStatus,
)


class SimulatedCrash(BaseException):
    pass


class FakeYouTube(UploadAPI):
    """In-memory resumable endpoint; creates at most one resource per completed session."""
    def __init__(self, chunk_size=3):
        self.chunk_size = chunk_size
        self.sessions = {}
        self.videos = {}
        self.session_count = 0
        self.insert_count = 0
        self.omit_from_reconcile = False
        self.drop_final_response = False
        self.expired_sessions = set()

    def channel_id(self):
        return "UC-fake"

    def begin_upload(self, metadata, total_bytes):
        self.session_count += 1
        uri = f"fake-session-{self.session_count}"
        self.sessions[uri] = {
            "bytes": bytearray(), "total": total_bytes,
            "marker": metadata["idempotency_marker"], "video_id": None,
        }
        return uri

    def query_upload(self, session_uri, total_bytes):
        if session_uri in self.expired_sessions:
            raise SessionExpired(session_uri)
        session = self.sessions[session_uri]
        if session["video_id"]:
            return UploadStatus("complete", total_bytes, session["video_id"])
        return UploadStatus("active", len(session["bytes"]))

    def upload_chunk(self, session_uri, chunk, start, total):
        session = self.sessions[session_uri]
        assert start == len(session["bytes"])
        session["bytes"].extend(chunk)
        if len(session["bytes"]) == session["total"]:
            video_id = f"video-{self.insert_count + 1}"
            self.insert_count += 1
            session["video_id"] = video_id
            self.videos[video_id] = session["marker"]
            if self.drop_final_response:
                self.drop_final_response = False
                raise SimulatedCrash("server completed; client died before receiving response")
            return UploadStatus("complete", len(session["bytes"]), video_id)
        return UploadStatus("active", len(session["bytes"]))

    def find_by_marker(self, marker):
        if self.omit_from_reconcile:
            return []
        return [video_id for video_id, found_marker in self.videos.items() if found_marker == marker]


class LedgerCrashTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.ledger = UploadLedger(Path(self.tmp.name) / "uploads.sqlite3")
        self.api = FakeYouTube()
        self.content = b"abcdefghijk"
        self.metadata = {"snippet": {"title": "Fixture", "description": "test"},
                         "status": {"privacyStatus": "private"}}

    def tearDown(self):
        self.tmp.cleanup()

    def crash_once_at(self, target):
        crashed = False
        def hook(stage):
            nonlocal crashed
            if stage == target and not crashed:
                crashed = True
                raise SimulatedCrash(stage)
        return hook

    def test_crash_after_each_durable_boundary_recovers_one_video(self):
        for stage in ("after_claim", "after_session_created", "after_session_saved",
                      "after_remote_chunk", "after_remote_complete"):
            with self.subTest(stage=stage):
                tmp = tempfile.TemporaryDirectory()
                ledger = UploadLedger(Path(tmp.name) / "db.sqlite3")
                api = FakeYouTube()
                try:
                    with self.assertRaises(SimulatedCrash):
                        ledger.run(api, job_key="episode-17", content=self.content,
                                   metadata=self.metadata, chunk_size=3,
                                   crash_hook=self.crash_once_at(stage))
                    video_id = ledger.run(api, job_key="episode-17", content=self.content,
                                          metadata=self.metadata, chunk_size=3)
                    self.assertEqual(video_id, "video-1")
                    self.assertEqual(api.insert_count, 1)
                    self.assertEqual(ledger.run(api, job_key="episode-17", content=self.content,
                                                metadata=self.metadata), video_id)
                    self.assertEqual(api.insert_count, 1)
                finally:
                    tmp.cleanup()

    def test_server_finishes_but_response_is_lost_then_status_recovers(self):
        self.api.drop_final_response = True
        with self.assertRaises(SimulatedCrash):
            self.ledger.run(self.api, job_key="lost-response", content=self.content,
                            metadata=self.metadata, chunk_size=3)
        video_id = self.ledger.run(self.api, job_key="lost-response", content=self.content,
                                   metadata=self.metadata, chunk_size=3)
        self.assertEqual(video_id, "video-1")
        self.assertEqual(self.api.insert_count, 1)

    def test_uncertain_remote_search_with_no_match_blocks_reinsert(self):
        # Model loss of the session URI after the remote commit: only the upload-list
        # reconciliation remains, and its temporarily missing result is not safe to retry.
        def crash_after_server_write(stage):
            if stage == "after_remote_complete":
                raise SimulatedCrash(stage)
        with self.assertRaises(SimulatedCrash):
            self.ledger.run(self.api, job_key="delayed-listing", content=self.content,
                            metadata=self.metadata, chunk_size=64,
                            crash_hook=crash_after_server_write)
        import sqlite3
        with sqlite3.connect(self.ledger.path) as db:
            db.execute("UPDATE jobs SET state='uncertain',session_uri=NULL WHERE job_key=?",
                       ("delayed-listing",))
        self.api.omit_from_reconcile = True
        with self.assertRaises(ManualIntervention):
            self.ledger.run(self.api, job_key="delayed-listing", content=self.content,
                            metadata=self.metadata, chunk_size=64)
        self.assertEqual(self.api.insert_count, 1)
        self.assertEqual(self.api.session_count, 1)

    def test_reconciliation_finds_marker_and_completes_ledger(self):
        def crash_after_server_write(stage):
            if stage == "after_remote_complete":
                raise SimulatedCrash(stage)
        with self.assertRaises(SimulatedCrash):
            self.ledger.run(self.api, job_key="reconcile-me", content=self.content,
                            metadata=self.metadata, chunk_size=64, crash_hook=crash_after_server_write)
        self.assertEqual(self.ledger.reconcile(self.api, "reconcile-me"), "video-1")
        self.assertEqual(self.ledger.run(self.api, job_key="reconcile-me", content=self.content,
                                         metadata=self.metadata), "video-1")
        self.assertEqual(self.api.insert_count, 1)

    def test_job_key_cannot_be_reused_for_changed_payload(self):
        self.ledger.run(self.api, job_key="stable-key", content=self.content, metadata=self.metadata)
        with self.assertRaises(PayloadChanged):
            self.ledger.run(self.api, job_key="stable-key", content=b"different", metadata=self.metadata)
        self.assertEqual(self.api.insert_count, 1)

    def test_expired_partial_session_starts_over_without_duplicate(self):
        with self.assertRaises(SimulatedCrash):
            self.ledger.run(self.api, job_key="expired-session", content=self.content,
                            metadata=self.metadata, chunk_size=3,
                            crash_hook=self.crash_once_at("after_remote_chunk"))
        old_session = "fake-session-1"
        self.api.expired_sessions.add(old_session)
        video_id = self.ledger.run(self.api, job_key="expired-session", content=self.content,
                                   metadata=self.metadata, chunk_size=3)
        self.assertEqual(video_id, "video-1")
        self.assertEqual(self.api.session_count, 2)
        self.assertEqual(self.api.insert_count, 1)

    def test_multiple_remote_marker_matches_are_sticky_conflict(self):
        with self.assertRaises(SimulatedCrash):
            self.ledger.run(self.api, job_key="conflicted", content=self.content,
                            metadata=self.metadata, crash_hook=self.crash_once_at("after_claim"))
        marker = self.ledger.marker_for("conflicted")
        self.api.videos.update({"remote-a": marker, "remote-b": marker})
        import sqlite3
        with sqlite3.connect(self.ledger.path) as db:
            db.execute("UPDATE jobs SET state='uncertain' WHERE job_key=?", ("conflicted",))
        with self.assertRaises(DuplicateRemoteMatch):
            self.ledger.run(self.api, job_key="conflicted", content=self.content,
                            metadata=self.metadata)
        with self.assertRaises(DuplicateRemoteMatch):
            self.ledger.run(self.api, job_key="conflicted", content=self.content,
                            metadata=self.metadata)
        self.assertEqual(self.api.insert_count, 0)
        self.assertEqual(self.api.session_count, 0)

    def test_marker_is_stable_and_payload_is_bound_to_key(self):
        self.assertEqual(UploadLedger.marker_for("episode-1"), UploadLedger.marker_for("episode-1"))
        self.assertNotEqual(UploadLedger.marker_for("episode-1"), UploadLedger.marker_for("episode-2"))


if __name__ == "__main__":
    unittest.main()

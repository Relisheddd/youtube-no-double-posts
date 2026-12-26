"""Crash-safe upload ledger. No network code here: see youtube_api.py for the adapter.

The one rule that prevents double posts: a resumable upload cannot become a video until
its last byte is sent. So the ledger durably writes final_sent=1 BEFORE sending the last
chunk. If final_sent is 0, no video can exist and starting over is safe. If it is 1, a
new upload is never started automatically; only the session, a marker match, or a human
can settle the job.
"""
from __future__ import annotations

import fcntl
import hashlib
import json
import os
import sqlite3
import time
from contextlib import closing, contextmanager
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Iterator

SCHEMA_VERSION = 2
ADOPTED = "adopted: posted by another tool, has no reference line"


class LedgerError(RuntimeError):
    pass


class PayloadChanged(LedgerError):
    """A stable job key was reused for different content or metadata."""


class DuplicateContent(LedgerError):
    """The same video bytes were already (or may have been) posted under another key."""


class WrongChannel(LedgerError):
    """The credentials belong to a different channel than this ledger."""


class ScheduleMissed(LedgerError):
    """publishAt is in the past; YouTube would publish the video immediately."""


class ManualIntervention(LedgerError):
    """The remote outcome cannot be proven; automatic insert is unsafe."""


class DuplicateRemoteMatch(ManualIntervention):
    pass


class LedgerBusy(LedgerError):
    """Another process holds the ledger lock. Try again later."""


class UploadInterrupted(LedgerError):
    """Retries ran out. Progress is saved; run the same job again later."""


class SessionExpired(LedgerError):
    """Adapter reports that the session URI is no longer known (HTTP 404)."""


class RemoteRejected(LedgerError):
    """Adapter reports a permanent (non-retryable) API error."""


class AuthError(LedgerError):
    """Credentials are missing, revoked or expired. A human must authorize again."""


class TransientError(LedgerError):
    """Adapter reports a network failure or retryable status. Outcome unknown."""

    def __init__(self, message: str, retry_after: float | None = None):
        super().__init__(message)
        self.retry_after = retry_after


@dataclass(frozen=True)
class UploadStatus:
    state: str  # "active" or "complete"
    offset: int = 0  # bytes the SERVER confirmed
    video_id: str | None = None


class UploadAPI:
    """Adapter contract; youtube_api.YouTubeAPI is the real implementation.

    validate(metadata) -> None                 raise ValueError before anything is claimed
    channel_id() -> str
    begin_upload(metadata, total) -> session_uri
    query_upload(session_uri, total) -> UploadStatus
    upload_chunk(session_uri, chunk, start, total) -> UploadStatus
    find_by_marker(marker) -> list[str]        raise on any failed read
    owns_video(video_id) -> bool

    Each method makes a single attempt and raises TransientError, SessionExpired,
    RemoteRejected or AuthError; the ledger owns retries.
    """

    def validate(self, metadata: dict[str, Any]) -> None:
        pass


class Source:
    """Video bytes, from a path (streamed, never loaded whole) or from memory."""

    def __init__(self, content: bytes | str | os.PathLike[str]):
        self._data = content if isinstance(content, bytes) else None
        self._file = None if self._data is not None else open(content, "rb")
        try:
            self._stat = self._signature()
            self.size = len(self._data) if self._data is not None else self._stat[0]
            if not self.size:
                raise ValueError("content must not be empty")
            digest = hashlib.sha256()
            for start in range(0, self.size, 1 << 20):
                digest.update(self.read(start, min(1 << 20, self.size - start)))
            self.sha = digest.hexdigest()
        except BaseException:
            self.close()
            raise

    def _signature(self):
        if self._file is None:
            return None
        info = os.fstat(self._file.fileno())
        return info.st_size, info.st_mtime_ns

    def read(self, start: int, length: int) -> bytes:
        if self._data is not None:
            return self._data[start:start + length]
        self._file.seek(start)
        data = self._file.read(length)
        if len(data) != length or self._signature() != self._stat:
            raise LedgerError("video file changed while it was being read; is it still being rendered?")
        return data

    def close(self) -> None:
        if self._file:
            self._file.close()


def check_schedule(metadata: dict[str, Any]) -> None:
    value = (metadata.get("status") or {}).get("publishAt")
    if value and datetime.fromisoformat(value.replace("Z", "+00:00")) <= datetime.now(timezone.utc):
        raise ScheduleMissed(
            f"publishAt {value} has passed; YouTube would publish immediately. Pass "
            "allow_late_publish (--allow-late-publish) if that is what you want."
        )


class UploadLedger:
    """SQLite state machine serialized by an advisory file lock.

    One ledger file per channel, on local disk, shared by every worker for that channel.
    Never delete the ledger or its .lock file while a worker might be running.
    """

    def __init__(self, path: str | os.PathLike[str], *, wait: bool = True,
                 max_retries: int = 5, sleep=time.sleep):
        self.path = Path(path)
        self.lock_path = Path(str(self.path) + ".lock")
        self.wait, self.max_retries, self.sleep = wait, max_retries, sleep
        self.path.parent.mkdir(parents=True, exist_ok=True)
        for item in (self.path, self.lock_path):  # private from the first byte
            os.close(os.open(item, os.O_CREAT | os.O_RDWR, 0o600))
            os.chmod(item, 0o600)
        with self._connect() as db:  # lets status work while an upload holds the lock
            if db.execute("PRAGMA user_version").fetchone()[0] == SCHEMA_VERSION:
                return
        with self._locked(), self._connect() as db:
            version = db.execute("PRAGMA user_version").fetchone()[0]
            exists = db.execute("SELECT 1 FROM sqlite_master WHERE name='jobs'").fetchone()
            if exists and version != SCHEMA_VERSION:
                raise LedgerError(f"ledger schema {version} is not supported; do not delete it, migrate it")
            if not exists:
                db.executescript(f"""BEGIN;
                    CREATE TABLE jobs (
                        job_key TEXT PRIMARY KEY,
                        fingerprint TEXT NOT NULL,
                        content_sha TEXT NOT NULL,
                        total INTEGER NOT NULL,
                        marker TEXT NOT NULL,
                        state TEXT NOT NULL,
                        session_uri TEXT,
                        final_sent INTEGER NOT NULL DEFAULT 0,
                        offset INTEGER NOT NULL DEFAULT 0,
                        video_id TEXT,
                        note TEXT,
                        updated_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP);
                    CREATE TABLE meta (name TEXT PRIMARY KEY, value TEXT NOT NULL);
                    PRAGMA user_version={SCHEMA_VERSION};
                    COMMIT;""")

    @contextmanager
    def _connect(self) -> Iterator[sqlite3.Connection]:
        with closing(sqlite3.connect(self.path, timeout=30)) as db:
            db.row_factory = sqlite3.Row
            # Commits must survive power loss: final_sent is only a proof if it is on disk.
            db.execute("PRAGMA journal_mode=DELETE")
            db.execute("PRAGMA synchronous=EXTRA")
            db.execute("PRAGMA fullfsync=ON")
            yield db

    @contextmanager
    def _locked(self) -> Iterator[None]:
        # Held for the whole upload, not just SQL writes. The OS drops it if we die.
        with self.lock_path.open("rb") as lock_file:
            try:
                fcntl.flock(lock_file, fcntl.LOCK_EX | (0 if self.wait else fcntl.LOCK_NB))
            except BlockingIOError:
                raise LedgerBusy("another process is using this ledger") from None
            yield

    @staticmethod
    def marker_for(job_key: str) -> str:
        return "ytndp-" + hashlib.sha256(job_key.encode("utf-8")).hexdigest()[:24]

    @staticmethod
    def _fingerprint(source: Source, metadata: dict[str, Any]) -> str:
        canonical = json.dumps(metadata, sort_keys=True, separators=(",", ":"))
        return hashlib.sha256(f"{source.sha}\n{canonical}".encode()).hexdigest()

    @staticmethod
    def _row(db: sqlite3.Connection, job_key: str) -> sqlite3.Row | None:
        return db.execute("SELECT * FROM jobs WHERE job_key=?", (job_key,)).fetchone()

    def _need(self, db: sqlite3.Connection, job_key: str) -> sqlite3.Row:
        row = self._row(db, job_key)
        if row is None:
            raise LedgerError(f"unknown job key {job_key!r}")
        return row

    def jobs(self) -> list[dict[str, Any]]:
        """Every job, without the secret session URI. Readable while an upload runs."""
        with self._connect() as db:
            return [dict(row) for row in db.execute(
                "SELECT job_key,state,video_id,offset,total,final_sent,marker,note,updated_at "
                "FROM jobs ORDER BY rowid")]

    @staticmethod
    def _set(db: sqlite3.Connection, job_key: str, **values: Any) -> None:
        columns = ",".join(f"{name}=?" for name in values)
        db.execute(f"UPDATE jobs SET {columns},updated_at=CURRENT_TIMESTAMP WHERE job_key=?",
                   (*values.values(), job_key))
        db.commit()

    def _finish(self, db: sqlite3.Connection, job_key: str, video_id: str) -> str:
        self._set(db, job_key, state="complete", video_id=video_id, note=None)
        return video_id

    def _backoff(self, failures: int, error: Exception | None) -> None:
        if failures > self.max_retries:
            raise UploadInterrupted(f"gave up for now, progress is saved: {error or 'no progress'}") from error
        self.sleep(getattr(error, "retry_after", None) or min(64, 2 ** failures))

    def _retry(self, call, *args):
        """For calls that cannot create a video: reads, and starting an empty session."""
        failures = 0
        while True:
            try:
                return call(*args)
            except TransientError as error:
                failures += 1
                self._backoff(failures, error)

    def run(self, api: UploadAPI, *, job_key: str, content: bytes | str | os.PathLike[str],
            metadata: dict[str, Any], chunk_size: int = 8 * 1024 * 1024,
            allow_duplicate_content: bool = False, allow_late_publish: bool = False,
            crash_hook=None) -> str:
        """Upload or safely resume one stable job; return its YouTube video ID.

        content is a file path or bytes. crash_hook is a test seam; omit it.
        """
        if not isinstance(job_key, str) or not job_key.strip():
            raise ValueError("job_key must be a stable, non-empty string")
        if chunk_size < 1:
            raise ValueError("chunk_size must be positive")
        if not isinstance(metadata, dict):
            raise ValueError("metadata must be a JSON object")
        metadata = json.loads(json.dumps(metadata))
        api.validate(metadata)
        crash = crash_hook or (lambda stage: None)
        marker = self.marker_for(job_key)

        with self._locked(), closing(Source(content)) as source, self._connect() as db:
            fingerprint = self._fingerprint(source, metadata)
            row = self._row(db, job_key)
            if row is None:
                db.execute("INSERT INTO jobs(job_key,fingerprint,content_sha,total,marker,state) "
                           "VALUES(?,?,?,?,?,'ready')",
                           (job_key, fingerprint, source.sha, source.size, marker))
                db.commit()
                crash("after_claim")
            elif row["fingerprint"] != fingerprint:
                raise PayloadChanged(f"job key {job_key!r} already belongs to different content/metadata")
            elif row["state"] == "complete":
                return row["video_id"]
            elif row["state"] == "conflict":
                raise DuplicateRemoteMatch(f"job {job_key!r} matches several videos; resolve it manually")

            if not allow_duplicate_content:
                other = db.execute(
                    "SELECT job_key FROM jobs WHERE content_sha=? AND job_key!=? AND "
                    "(final_sent=1 OR state IN ('complete','uncertain','conflict'))",
                    (source.sha, job_key)).fetchone()
                if other:
                    raise DuplicateContent(f"this exact file was or may have been posted as job {other[0]!r}")
            self._check_channel(db, api)

            def guard() -> None:
                if not allow_late_publish:
                    check_schedule(metadata)

            for _ in range(3):  # a session may expire and be replaced; do not loop forever
                row = self._row(db, job_key)
                if not row["session_uri"]:
                    if row["final_sent"]:
                        return self._reconcile_or_block(db, api, row, "no session to ask")
                    guard()
                    # Catches a deleted ledger or one restored from an old backup.
                    found = self._retry(api.find_by_marker, marker)
                    if found:
                        return self._settle(db, row, found)
                    uri = self._retry(api.begin_upload, {**metadata, "idempotency_marker": marker}, source.size)
                    crash("after_session_created")  # lost here = empty orphan session, no video
                    self._set(db, job_key, session_uri=uri, offset=0, state="uploading")
                    crash("after_session_saved")
                    row = self._row(db, job_key)
                try:
                    status = self._send(db, api, row, source, chunk_size, guard, crash)
                except (SessionExpired, RemoteRejected) as error:
                    if self._row(db, job_key)["final_sent"]:
                        return self._reconcile_or_block(db, api, row, str(error))
                    # Last byte never sent, so no video exists: this session is disposable.
                    self._set(db, job_key, session_uri=None, offset=0, state="ready")
                    if isinstance(error, RemoteRejected):
                        raise
                    continue
                if not status.video_id:
                    return self._reconcile_or_block(db, api, row, "completed without a video ID")
                crash("after_remote_complete")
                return self._finish(db, job_key, status.video_id)
            raise UploadInterrupted("upload sessions keep expiring; try again later")

    def _send(self, db, api, row, source, chunk_size, guard, crash) -> UploadStatus:
        """Ask the server where it is, then send chunks until it reports completion."""
        job_key, uri, total = row["job_key"], row["session_uri"], source.size
        offset, best, failures, ask = 0, 0, 0, True
        while True:
            try:
                if ask:
                    status = api.query_upload(uri, total)
                else:
                    guard()
                    chunk = source.read(offset, min(chunk_size, total - offset))
                    if offset + len(chunk) == total:
                        self._set(db, job_key, final_sent=1)  # write-ahead: see module docstring
                        crash("before_final_chunk")
                    status = api.upload_chunk(uri, chunk, offset, total)
                    crash("after_remote_chunk")
            except TransientError as error:
                failures += 1
                self._backoff(failures, error)
                ask = True  # never guess what arrived
                continue
            if status.state == "complete":
                return status
            if status.state != "active" or not 0 <= status.offset <= total:
                raise LedgerError(f"invalid upload status from adapter: {status.state!r} at {status.offset}")
            stuck = status.offset == total or (not ask and status.offset <= offset)
            offset, ask = status.offset, stuck
            if offset > best:
                best = offset
                if not stuck:
                    failures = 0
                self._set(db, job_key, offset=offset)
            if stuck:
                failures += 1
                self._backoff(failures, None)

    def _check_channel(self, db, api) -> None:
        channel = self._retry(api.channel_id)
        row = db.execute("SELECT value FROM meta WHERE name='channel_id'").fetchone()
        if row is None:
            db.execute("INSERT INTO meta VALUES('channel_id',?)", (channel,))
            db.commit()
        elif row[0] != channel:
            raise WrongChannel(f"ledger belongs to channel {row[0]}, credentials are for {channel}")

    def _settle(self, db, row, found: list[str]) -> str:
        if len(found) == 1:
            return self._finish(db, row["job_key"], found[0])
        self._set(db, row["job_key"], state="conflict", note="matches: " + ", ".join(found))
        raise DuplicateRemoteMatch(f"several videos contain marker {row['marker']}: {', '.join(found)}")

    def _reconcile_or_block(self, db, api, row, reason: str) -> str:
        self._set(db, row["job_key"], state="uncertain", note=reason)
        found = self._retry(api.find_by_marker, row["marker"])
        if found:
            return self._settle(db, row, found)
        raise ManualIntervention(
            f"cannot tell whether job {row['job_key']!r} was posted ({reason}). A missing marker is not "
            "proof: listings may lag. Nothing will be re-uploaded. Look in YouTube Studio, then resolve it."
        )

    def reconcile(self, api: UploadAPI, job_key: str) -> str:
        """Look for the job's marker on the channel. Never uploads anything."""
        with self._locked(), self._connect() as db:
            row = self._need(db, job_key)
            if row["state"] == "complete":
                return row["video_id"]
            if row["state"] == "conflict":
                raise DuplicateRemoteMatch(f"job {job_key!r}: {row['note']}; resolve it manually")
            self._check_channel(db, api)
            if row["final_sent"]:
                return self._reconcile_or_block(db, api, row, row["note"] or "final chunk was sent")
            found = self._retry(api.find_by_marker, row["marker"])
            if found:
                return self._settle(db, row, found)
            raise LedgerError(f"job {job_key!r} never sent its last chunk, so it is not posted; run it again")

    def adopt(self, api: UploadAPI, *, job_key: str, content: bytes | str | os.PathLike[str],
              metadata: dict[str, Any], video_id: str) -> str:
        """Record a video that an older tool already posted. Never uploads anything."""
        if not isinstance(job_key, str) or not job_key.strip() or not video_id:
            raise ValueError("job_key and video_id must be non-empty")
        if not isinstance(metadata, dict):
            raise ValueError("metadata must be a JSON object")
        metadata = json.loads(json.dumps(metadata))
        api.validate(metadata)
        with self._locked(), closing(Source(content)) as source, self._connect() as db:
            fingerprint = self._fingerprint(source, metadata)
            row = self._row(db, job_key)
            if row:
                if (row["state"], row["video_id"], row["fingerprint"]) == ("complete", video_id, fingerprint):
                    return video_id
                raise LedgerError(f"job {job_key!r} already exists as {row['state']}; adopt is only for new keys")
            self._check_channel(db, api)
            if not self._retry(api.owns_video, video_id):
                raise LedgerError(f"video {video_id!r} was not found on this channel")
            db.execute("INSERT INTO jobs(job_key,fingerprint,content_sha,total,marker,state,video_id,note) "
                       "VALUES(?,?,?,?,?,'complete',?,?)",
                       (job_key, fingerprint, source.sha, source.size, self.marker_for(job_key),
                        video_id, ADOPTED))
            db.commit()
            return video_id

    def resolve(self, api: UploadAPI, job_key: str, *, video_id: str | None = None,
                not_uploaded: bool = False) -> str | None:
        """Record a HUMAN's decision after checking YouTube Studio."""
        if bool(video_id) == bool(not_uploaded):
            raise ValueError("give exactly one of video_id or not_uploaded")
        with self._locked(), self._connect() as db:
            row = self._need(db, job_key)
            if row["state"] == "complete":
                raise LedgerError(f"job {job_key!r} is already complete as {row['video_id']}")
            self._check_channel(db, api)
            if video_id:
                if not self._retry(api.owns_video, video_id):
                    raise LedgerError(f"video {video_id!r} was not found on this channel")
                return self._finish(db, job_key, video_id)
            if row["session_uri"]:  # YouTube may know better than the human
                try:
                    status = self._retry(api.query_upload, row["session_uri"], row["total"])
                    if status.state == "complete" and status.video_id:
                        return self._finish(db, job_key, status.video_id)
                except (SessionExpired, RemoteRejected):
                    pass
            found = self._retry(api.find_by_marker, row["marker"])
            if found:
                raise DuplicateRemoteMatch(f"it WAS uploaded: {', '.join(found)}")
            self._set(db, job_key, state="ready", session_uri=None, final_sent=0, offset=0,
                      note="human confirmed not uploaded")
            return None

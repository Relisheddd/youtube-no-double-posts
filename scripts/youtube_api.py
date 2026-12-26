"""YouTube Data API v3 adapter for ledger.UploadLedger. Standard library only.

http.client is used on purpose: urllib treats 308 as a redirect, but in the resumable
upload protocol 308 means "keep going".
"""
from __future__ import annotations

import http.client
import json
import re
import time
from datetime import datetime
from pathlib import Path
from typing import Any
from urllib.parse import urlencode, urlsplit

from ledger import AuthError, RemoteRejected, SessionExpired, TransientError, UploadAPI, UploadStatus

API = "https://www.googleapis.com"
TOKEN_URL = "https://oauth2.googleapis.com/token"
RETRYABLE = {408, 429, 500, 502, 503, 504}
CHUNK_UNIT = 256 * 1024
WRITABLE_PARTS = {"snippet", "status", "localizations", "recordingDetails",
                  "paidProductPlacementDetails", "brandPartner"}
MARKER_TEXT = "ytndp-"


def _http(method: str, url: str, headers: dict[str, str], body: bytes, timeout: float):
    parts = urlsplit(url)
    kind = http.client.HTTPSConnection if parts.scheme == "https" else http.client.HTTPConnection
    connection = kind(parts.netloc, timeout=timeout)
    try:
        connection.request(method, parts.path + (f"?{parts.query}" if parts.query else ""), body, headers)
        response = connection.getresponse()
        return response.status, response.headers, response.read()
    except (OSError, http.client.HTTPException) as error:
        # Type name only: messages must never leak the session URI or token.
        raise TransientError(f"network error ({type(error).__name__})") from None
    finally:
        connection.close()


def _json(body: bytes) -> dict[str, Any]:
    try:
        value = json.loads(body)
    except ValueError:
        return {}
    return value if isinstance(value, dict) else {}


class TokenFile:
    """Access tokens from an authorized-user JSON file (see authorize.py). Never logs them."""

    def __init__(self, path, token_url: str = TOKEN_URL):
        self.path, self.token_url = Path(path), token_url
        self._token, self._expires = "", 0.0

    def __call__(self, force: bool = False) -> str:
        if force or time.time() > self._expires - 120:
            saved = _json(self.path.read_bytes())
            fields = {name: saved.get(name) for name in ("client_id", "client_secret", "refresh_token")}
            if not fields["client_id"] or not fields["refresh_token"]:
                raise AuthError("token file has no client_id/refresh_token; run authorize.py")
            form = urlencode({**{k: v for k, v in fields.items() if v}, "grant_type": "refresh_token"})
            status, _, body = _http("POST", self.token_url,
                                    {"Content-Type": "application/x-www-form-urlencoded"}, form.encode(), 60)
            reply = _json(body)
            if status in RETRYABLE:
                raise TransientError(f"token server returned {status}")
            if status != 200 or not reply.get("access_token"):
                raise AuthError(f"token refresh failed ({status} {reply.get('error', '')}); run authorize.py "
                                "again. Refresh tokens last 7 days while the OAuth app is in Testing")
            self._token = reply["access_token"]
            self._expires = time.time() + float(reply.get("expires_in", 3600))
        return self._token


class YouTubeAPI(UploadAPI):
    """token(force: bool) -> str. base is only changed by tests."""

    def __init__(self, token, *, base: str = API, mime: str = "application/octet-stream",
                 notify_subscribers: bool = True, timeout: float = 300):
        self.token, self.base, self.mime = token, base.rstrip("/"), mime
        self.notify, self.timeout = notify_subscribers, timeout
        self._channel: tuple[str, str] | None = None

    def _call(self, method: str, url: str, headers: dict[str, str] | None = None, body: bytes = b""):
        for force in (False, True):
            sent = {"Authorization": f"Bearer {self.token(force)}", "Content-Length": str(len(body)),
                    **(headers or {})}
            status, reply_headers, reply = _http(method, url, sent, body, self.timeout)
            if status != 401:
                break
        else:
            raise AuthError("YouTube refused the credentials (401); run authorize.py again")
        if status in RETRYABLE:
            wait = reply_headers.get("Retry-After", "")
            raise TransientError(f"YouTube returned {status}", float(wait) if wait.isdigit() else None)
        return status, reply_headers, reply

    @staticmethod
    def _reason(body: bytes) -> str:
        error = _json(body).get("error")
        error = error if isinstance(error, dict) else {}
        details = error.get("errors") or [{}]
        return f"{details[0].get('reason', '')} {error.get('message', '')}".strip()[:300]

    def _reject(self, status: int, body: bytes) -> RemoteRejected:
        return RemoteRejected(f"YouTube returned {status}: {self._reason(body) or 'no details'}")

    # --- metadata -------------------------------------------------------------------

    @staticmethod
    def _footer(marker: str) -> str:
        return f"\n\nref: {marker}"

    def validate(self, metadata: dict[str, Any]) -> None:
        unknown = set(metadata) - WRITABLE_PARTS
        if unknown:
            raise ValueError(f"not writable by videos.insert: {sorted(unknown)}")
        snippet, status = metadata.get("snippet") or {}, metadata.get("status") or {}
        title, description = snippet.get("title") or "", snippet.get("description") or ""
        if not title.strip() or len(title) > 100:
            raise ValueError("snippet.title must be 1-100 characters")
        if re.search("[<>]", title + description):
            raise ValueError("title and description cannot contain < or >")
        if MARKER_TEXT in description:
            raise ValueError("description already contains a ytndp- reference; remove the copied footer")
        room = 5000 - len(self._footer(MARKER_TEXT + "0" * 24))
        if len(description) > room:
            raise ValueError(f"description must be at most {room} characters to leave room for the reference")
        if status.get("privacyStatus") not in ("private", "unlisted", "public"):
            raise ValueError("set status.privacyStatus explicitly; YouTube's default is public")
        if status.get("publishAt"):
            if status["privacyStatus"] != "private":
                raise ValueError("publishAt requires privacyStatus private")
            if datetime.fromisoformat(status["publishAt"].replace("Z", "+00:00")).tzinfo is None:
                raise ValueError("publishAt needs a timezone, for example 2027-01-31T15:00:00Z")

    # --- resumable upload -----------------------------------------------------------

    def begin_upload(self, metadata: dict[str, Any], total: int) -> str:
        body = dict(metadata)
        marker = body.pop("idempotency_marker")
        self.validate(body)
        body["snippet"] = {**body["snippet"]}
        body["snippet"]["description"] = (body["snippet"].get("description") or "") + self._footer(marker)
        query = urlencode({"uploadType": "resumable", "part": ",".join(sorted(body)),
                           "notifySubscribers": str(self.notify).lower()})
        status, headers, reply = self._call(
            "POST", f"{self.base}/upload/youtube/v3/videos?{query}",
            {"Content-Type": "application/json; charset=UTF-8", "X-Upload-Content-Length": str(total),
             "X-Upload-Content-Type": self.mime}, json.dumps(body).encode())
        if status != 200:
            raise self._reject(status, reply)
        return self._trusted(headers.get("Location") or "")

    def _trusted(self, uri: str) -> str:
        """The access token goes to this URI, so only accept Google (or the test server)."""
        here, there = urlsplit(self.base), urlsplit(uri)
        google = there.scheme == "https" and (there.hostname or "").endswith(".googleapis.com")
        if not google and (here.scheme, here.netloc) != (there.scheme, there.netloc):
            raise RemoteRejected("upload session has no Location or an unexpected host")
        return uri

    def _session(self, uri: str, content_range: str, chunk: bytes, total: int) -> UploadStatus:
        headers = {"Content-Range": content_range}
        if chunk:
            headers["Content-Type"] = self.mime
        status, reply_headers, reply = self._call("PUT", self._trusted(uri), headers, chunk)
        if status in (200, 201):
            video_id = _json(reply).get("id")
            return UploadStatus("complete", total, video_id if isinstance(video_id, str) else None)
        if status == 308:
            value = reply_headers.get("Range")
            if value is None:
                return UploadStatus("active", 0)  # documented: nothing received yet
            match = re.fullmatch(r"(?:bytes=)?0-(\d+)", value.strip())
            if not match:
                raise TransientError("unreadable Range header in 308 response")
            return UploadStatus("active", int(match[1]) + 1)
        if status in (404, 410):
            raise SessionExpired("the upload session has expired")
        raise self._reject(status, reply)

    def query_upload(self, session_uri: str, total: int) -> UploadStatus:
        return self._session(session_uri, f"bytes */{total}", b"", total)

    def upload_chunk(self, session_uri: str, chunk: bytes, start: int, total: int) -> UploadStatus:
        end = start + len(chunk)
        if end != total and len(chunk) % CHUNK_UNIT:
            raise ValueError("chunk_size must be a multiple of 256 KiB")
        return self._session(session_uri, f"bytes {start}-{end - 1}/{total}", chunk, total)

    # --- reconciliation (needs a read scope; youtube.upload alone is not enough) ------

    def _get(self, resource: str, **params: str) -> dict[str, Any]:
        status, _, body = self._call("GET", f"{self.base}/youtube/v3/{resource}?{urlencode(params)}")
        if status != 200:
            raise self._reject(status, body)
        reply = _json(body)
        if not isinstance(reply.get("items", []), list) or "kind" not in reply:
            raise TransientError(f"unreadable {resource} response")
        return reply

    def _me(self) -> tuple[str, str]:
        if self._channel is None:
            items = self._get("channels", part="contentDetails", mine="true").get("items", [])
            if len(items) != 1:
                raise RemoteRejected(f"expected one channel for these credentials, got {len(items)}")
            self._channel = items[0]["id"], items[0]["contentDetails"]["relatedPlaylists"]["uploads"]
        return self._channel

    def channel_id(self) -> str:
        return self._me()[0]

    def find_by_marker(self, marker: str) -> list[str]:
        """Read every upload's full description. Costs about 2 quota units per 50 videos."""
        channel, playlist = self._me()
        pattern = re.compile(rf"(?<![\w-]){re.escape(marker)}(?![\w-])")
        found: list[str] = []
        page, seen = "", set()
        while True:
            params = {"part": "contentDetails", "playlistId": playlist, "maxResults": "50"}
            try:
                reply = self._get("playlistItems", **params, **({"pageToken": page} if page else {}))
            except RemoteRejected as error:
                if not page and "playlistNotFound" in str(error):
                    return []  # a channel with no uploads yet; never treated as proof of absence
                raise
            ids = [item["contentDetails"]["videoId"] for item in reply.get("items", [])]
            if ids:
                videos = self._get("videos", part="snippet", id=",".join(ids), maxResults="50")
                for video in videos.get("items", []):
                    snippet = video["snippet"]
                    if snippet["channelId"] == channel and pattern.search(snippet.get("description", "")):
                        found.append(video["id"])
            page = reply.get("nextPageToken", "")
            if not page:
                return sorted(set(found))
            if page in seen:
                raise TransientError("playlist pagination is looping")
            seen.add(page)

    def owns_video(self, video_id: str) -> bool:
        items = self._get("videos", part="snippet", id=video_id).get("items", [])
        return any(v["id"] == video_id and v["snippet"]["channelId"] == self.channel_id() for v in items)

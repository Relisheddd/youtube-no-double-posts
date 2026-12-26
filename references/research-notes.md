# Sources and open questions

Checked 2026-12-25 through a page-summarizing fetch tool, not a live API. Re-check before relying on quotas or policy.

## Documented by Google

- **[Resumable uploads](https://developers.google.com/youtube/v3/guides/using_resumable_upload_protocol):** `Location` holds the session URI. An empty PUT with `Content-Range: bytes */TOTAL` asks for status. 308 with `Range` gives received bytes; no `Range` means none. Asking after completion returns the original response, success or failure. Sessions expire after an unstated time and return 404. Retry 500, 502, 503, 504. Chunks are multiples of 256 KB except the last.
- **[videos.insert](https://developers.google.com/youtube/v3/docs/videos/insert):** 1 unit in its own bucket, 100 uploads a day by default; omitted privacy defaults to public; no idempotency key appears.
- **[Video resource](https://developers.google.com/youtube/v3/docs/videos):** description up to 5,000 characters without `<` or `>`; `publishAt` needs a private, never-published video, and a past time publishes immediately; `containsSyntheticMedia` is not returned by `videos.list`, so it cannot be a marker.
- **[videos.list](https://developers.google.com/youtube/v3/docs/videos/list):** up to 50 IDs; private videos need OAuth; inaccessible IDs are silently omitted; `youtube.upload` is not an accepted scope.
- **[playlistItems](https://developers.google.com/youtube/v3/docs/playlistItems):** private videos the caller cannot access show placeholder text instead of the description.
- **[Quota](https://developers.google.com/youtube/v3/determine_quota_cost):** list calls cost 1 unit each from a shared 10,000 a day; invalid requests also cost quota.
- **[Revision history](https://developers.google.com/youtube/v3/revision_history):** separate insert and search buckets since 2026-06-01; unverified projects no longer forced to private since 2026-11-02.
- **[OAuth](https://developers.google.com/identity/protocols/oauth2):** 7-day refresh tokens for External apps in Testing.

## Not documented, so not assumed

- That the uploads playlist includes the owner's private videos, is complete, or updates promptly. `upload.py verify` tests this on the real channel. Safety does not depend on it: no match never permits a re-upload.
- That a new channel's uploads playlist returns 404 `playlistNotFound`. The adapter treats that as "no match", never as proof.
- That a video cannot exist before its last byte is sent. This is inferred from the protocol: the total size is declared and 308 means incomplete.
- That YouTube keeps the reference line unchanged. `verify` checks this too.

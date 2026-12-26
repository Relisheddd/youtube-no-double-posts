---
name: youtube-no-double-posts
description: "Upload videos to YouTube from a script that can crash and be re-run without posting twice. Use when building, scheduling or fixing an automated YouTube Data API uploader, resuming an interrupted videos.insert upload, or deciding what to do after a timeout with an unknown result."
---

# YouTube uploads without double posts

Use the bundled scripts; do not write a new uploader. YouTube documents no idempotency key for `videos.insert`, so never promise "exactly once". The promise is: never start a second upload automatically unless the first provably cannot have become a video.

## Why it is safe

A resumable upload cannot complete until its last byte is sent. `scripts/ledger.py` saves `final_sent=1` to disk **before** sending the last chunk.

| What the ledger and YouTube say | What happens |
|---|---|
| Job complete | Returns the saved video ID, no upload |
| Session alive | Asks YouTube which bytes arrived, continues from there |
| Session expired, last chunk never sent | Starts over (no video can exist) |
| Session expired, last chunk sent, reference found on the channel | Saves that video ID |
| Same, reference **not** found | Stops for a human. "Not found" is not proof |
| Reference found on several videos | Stops for a human |

The reference is a visible last line in the description, such as `ref: ytndp-3f…`. It must stay there until the job is complete.

## Fixing an existing bot

The ledger starts empty and old videos have no reference line. **Pointing it at the old bot's folder would post everything already online again.** So:

1. Tell the user to pause the bot's schedule (cron, launchd, CI). Look for the cause, usually a retry around `videos.insert` or a loop that never records what was posted.
2. Replace every direct `videos.insert` call with the `upload` command, run as a subprocess, one stable key per video. Remove the old retry loop. Do not fall back to the old code on errors.
3. Keep the bot's title and privacy, unless the user says otherwise. Tell them the reference line will be visible in descriptions.
4. Make the new bot refuse to upload until the user confirms the switch is done. Before that, the user must check **every** file still in the queue against YouTube Studio. Not posted: leave it. Already posted: move it out, or record it (this never uploads):

```bash
python3 $S/upload.py --ledger yt.db adopt --token token.json --key episode-012 --file ep12.mp4 --metadata ep12.json --video-id ID
```

5. The old bot's token usually lacks the read scope, so the user must run `authorize.py` (Set up, step 2).
6. In a loop over files: on 3, skip that job, continue, and exit 3 at the end; on any other non-zero code, stop.

If the user is away, make the code change, leave the switch unconfirmed, and list what they must do. Existing duplicates are theirs to delete in Studio; never delete videos.

## Set up

In the commands here, `$S` is this skill's `scripts` folder, for example `S=.claude/skills/youtube-no-double-posts/scripts`. Run from the project folder.

1. Ask the user for the video file, title, description, privacy, schedule and channel. Do not guess privacy.
2. The **user** creates a Google Cloud OAuth desktop client with the YouTube Data API enabled, then runs `python3 $S/authorize.py client_secret.json token.json` themselves (needs `pip install google-auth-oauthlib`). Never open, print or commit either file. Both scopes it requests matter: `youtube.upload` alone cannot list videos, so recovery would fail.
3. Choose one ledger path per channel, on local disk (not iCloud, Dropbox or a network drive). Add the ledger, its `.lock` file and the token to `.gitignore`.
4. Choose a job key that never changes for this video, such as a database ID or `episode-017`. Never use a timestamp, random value or attempt number.
5. Write the metadata file:

```json
{"snippet": {"title": "Episode 17", "description": "…", "categoryId": "22"},
 "status": {"privacyStatus": "private", "selfDeclaredMadeForKids": false, "containsSyntheticMedia": false}}
```

`privacyStatus` is required here because YouTube's default is public. To schedule, keep it `private` and add `"publishAt": "2027-01-31T15:00:00Z"`. Ask the user about `containsSyntheticMedia` (realistic altered or synthetic content) and made-for-kids; do not decide for them.

## Run

```bash
python3 $S/upload.py --ledger yt.db upload --token token.json --key episode-017 --file ep17.mp4 --metadata ep17.json
```

After a crash, run the **same command** again. Uploading is a real action: get the user's approval for the first one and make it private.

**Before unattended use**, run `verify` on that first private upload:

```bash
python3 $S/upload.py --ledger yt.db verify --token token.json --key episode-017
```

It checks that the reference can be read back from the real channel. Google does not document that private uploads appear in the uploads list, or how soon. If `verify` still fails after a wait, do not run unattended.

## Exit codes

| Code | Meaning | Do |
|---|---|---|
| 0 | Done | Use the printed video ID |
| 75 | Another run is active, or network/server trouble | Run the same command later |
| 3 | A human must decide | Stop the schedule for this job and tell the user |
| 1, 2 | Other error, bad usage | Read the message; fix the cause. Quota exhausted (403) lands here: wait for the daily reset, then rerun |

## When it stops for a human

1. Run `status` (no `--token` needed), then `reconcile --token … --key …`, which only reads.
2. Ask the user to look in YouTube Studio, including private videos and ones still processing.
3. If it is there: `resolve … --video-id ID`. If the user says it is not: `resolve … --i-checked-studio-and-it-is-not-there`, then upload again.

**Never** run `resolve` without the user's explicit answer. Never delete the ledger, edit its rows, change the key or add `--allow-duplicate-content` to get past a stop. Those are the ways to cause a double post.

Other stops: *payload changed* (the key was used with another file or metadata; restore the original. Only if `status` shows `final_sent` 0 and no `video_id` can no video exist, so a new key is safe), *duplicate content* (same file under another key), *wrong channel*, *publishAt has passed* (YouTube would publish at once; ask before `--allow-late-publish`), *token refresh failed* (user re-runs `authorize.py`).

## Changing the code

Keep the write-ahead order in `_send`, never treat an empty or failed scan as absence, and run `python3 -m unittest discover -s tests`. Tests use a fake YouTube; never point them at a real channel. Sources and open questions: `references/research-notes.md`.

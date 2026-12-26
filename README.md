# youtube-no-double-posts

**Quick install:**

```bash
git clone https://github.com/Relisheddd/youtube-no-double-posts ~/.claude/skills/youtube-no-double-posts
```

A Claude Code skill with a working YouTube uploader you can re-run after a crash without posting the same video twice. When it cannot tell whether a video was posted, it stops and asks you.

> **Status:** tested only against a fake YouTube. It has never uploaded to a real channel. Do one private upload and run `verify` before you automate anything.

## What you need

- macOS or Linux with Python 3.9 or newer (Windows is not supported; WSL is untested)
- A YouTube channel and a Google Cloud project with **YouTube Data API v3** enabled
- An OAuth client of type **Desktop app**, downloaded as `client_secret.json`

The uploader uses only Python's standard library. The one-time sign-in needs `google-auth-oauthlib`.

## Install

From your project folder:

```bash
mkdir -p .claude/skills
cp -R /path/to/youtube-no-double-posts .claude/skills/
python3 -m venv .venv && .venv/bin/pip install google-auth-oauthlib
.venv/bin/python .claude/skills/youtube-no-double-posts/scripts/authorize.py client_secret.json token.json
printf '%s\n' client_secret.json token.json 'yt.db*' .venv >> .gitignore
```

The sign-in asks for permission to upload and to read your channel. Reading is how it finds a video after a lost reply. Keep both JSON files private.

If your OAuth app is External and in "Testing", Google expires its refresh token after 7 days, so unattended uploads will stop until you sign in again.

## Use it

Ask Claude Code:

- "Upload `ep17.mp4` as a private video with the no-double-posts skill, then verify it."
- "Make my nightly YouTube script safe to re-run after a crash."
- "The uploader says it needs a human. Help me check what happened."

Or run it yourself. Save this as `ep17.json`:

```json
{"snippet": {"title": "Episode 17", "description": "My description"},
 "status": {"privacyStatus": "private"}}
```

```bash
S=.claude/skills/youtube-no-double-posts/scripts
python3 $S/upload.py --ledger yt.db upload --token token.json --key episode-017 --file ep17.mp4 --metadata ep17.json
python3 $S/upload.py --ledger yt.db verify --token token.json --key episode-017
python3 $S/upload.py --ledger yt.db status
```

**Replacing an older bot?** Pause it first. The ledger does not know what the old bot posted, so record each posted file still in its folder with `adopt` (same options as `upload`, plus `--video-id ID`), or move it out. Otherwise it is posted again.

If it crashes, run the same `upload` command again. `--key` is the video's permanent name: reuse it on every retry, and never build it from the time or a random number.

Exit codes: `0` done, `75` try later, `3` you need to decide, `1` or `2` an error to fix.

## How it avoids double posts

1. A small database (the ledger) records each job and its upload address before any video data is sent.
2. After an interruption, it asks YouTube which bytes arrived and continues from there.
3. It records "about to send the last chunk" before doing so. Without that chunk no video can exist, so starting over is safe.
4. If the last chunk was sent and the reply was lost, it asks the upload session, then searches your channel for a reference line (`ref: ytndp-…`) it added to the description.
5. If it still cannot tell, it stops. A missing video in a list is not proof, because lists may lag.

A second copy running at the same time exits with code 75. The same file under a new key is refused.

## If it stops and asks you

Look in YouTube Studio, including private and processing videos. Then use one of:

```bash
python3 $S/upload.py --ledger yt.db resolve --token token.json --key episode-017 --video-id VIDEO_ID
python3 $S/upload.py --ledger yt.db resolve --token token.json --key episode-017 --i-checked-studio-and-it-is-not-there
```

A wrong "it is not there" can cause a double post. The tool checks once more first, but your answer decides.

## Limits

- Viewers can see the reference line. You can remove it after the job is complete, but then a lost ledger can no longer be recovered from your channel.
- It cannot stop uploads made by hand, by another tool, or from another computer with its own ledger.
- Keep the ledger on a local disk and back it up while nothing is running. It holds upload addresses, so treat it as private.
- "Done" means YouTube accepted the upload. Processing, copyright and policy checks happen later.
- It does not set thumbnails, add playlists, edit posted videos or use a network proxy.
- Large files are hashed on every run, which takes time.
- Google's documented defaults are 100 uploads a day per project, plus 10,000 units a day for most other calls. Each new upload first scans the channel, at about 2 units per 50 videos.

## Tests

```bash
python3 -m unittest discover -s tests
```

36 tests; no Google calls or credentials. They cover killing the process at six stages, three processes at once, lost replies, expired sessions, server errors, missing listings, wrong channel, lost ledger, adopted videos and expired sign-in. Real network connections, `authorize.py` and YouTube's live behavior are not tested.

Sources are in [references/research-notes.md](references/research-notes.md). MIT license.

## License

MIT. See [LICENSE](LICENSE).

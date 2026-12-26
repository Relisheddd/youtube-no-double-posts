#!/usr/bin/env python3
"""Command line for the crash-safe uploader. Safe to run again with the same arguments.

Exit codes: 0 done, 75 try again later, 3 a human must decide, 1 other error, 2 bad usage.
"""
from __future__ import annotations

import argparse
import json
import mimetypes
import sys
from pathlib import Path

from ledger import (ADOPTED, AuthError, DuplicateContent, LedgerBusy, LedgerError, ManualIntervention,
                    PayloadChanged, ScheduleMissed, TransientError, UploadInterrupted, UploadLedger, WrongChannel)
from youtube_api import TokenFile, YouTubeAPI

HUMAN = (ManualIntervention, PayloadChanged, DuplicateContent, WrongChannel, ScheduleMissed, AuthError)


def parse(argv):
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawTextHelpFormatter)
    parser.add_argument("--ledger", required=True, help="SQLite file: one per channel, on local disk")
    commands = parser.add_subparsers(dest="command", required=True)
    commands.add_parser("status", help="list jobs (no network)")

    def add(name, text):
        command = commands.add_parser(name, help=text)
        command.add_argument("--token", required=True, help="file written by authorize.py")
        command.add_argument("--key", required=True, help="stable ID of this video, never a timestamp")
        return command

    upload = add("upload", "upload or resume one video")
    upload.add_argument("--file", required=True)
    upload.add_argument("--metadata", required=True, help="JSON file with snippet and status")
    upload.add_argument("--no-notify", action="store_true", help="do not notify subscribers")
    upload.add_argument("--allow-duplicate-content", action="store_true")
    upload.add_argument("--allow-late-publish", action="store_true")
    adopt = add("adopt", "record a video an older tool already posted; never uploads")
    adopt.add_argument("--file", required=True)
    adopt.add_argument("--metadata", required=True, help="the same JSON file upload will use")
    adopt.add_argument("--video-id", required=True)
    add("reconcile", "look for the video on the channel; never uploads")
    add("verify", "check that a finished job's reference can be read back from YouTube")
    resolve = add("resolve", "record what a human saw in YouTube Studio")
    choice = resolve.add_mutually_exclusive_group(required=True)
    choice.add_argument("--video-id")
    choice.add_argument("--i-checked-studio-and-it-is-not-there", action="store_true", dest="absent")
    return parser.parse_args(argv)


def verify(ledger, api, key) -> str:
    job = next((j for j in ledger.jobs() if j["job_key"] == key), None)
    if not job or job["state"] != "complete":
        raise LedgerError(f"job {key!r} is not complete, so there is nothing to verify")
    if job["note"] == ADOPTED:
        raise LedgerError(f"job {key!r} was adopted and has no reference; verify a job this tool uploaded")
    found = api.find_by_marker(job["marker"])
    if found != [job["video_id"]]:
        raise ManualIntervention(f"expected {job['video_id']} but the channel scan found {found or 'nothing'}; "
                                 "wait and retry, and do not run unattended until this passes")
    return f"verified {job['video_id']}"


def main(argv=None, api=None) -> int:
    args = parse(argv)
    try:
        ledger = UploadLedger(args.ledger, wait=False)
        if args.command == "status":
            print(json.dumps(ledger.jobs(), indent=2))
            return 0
        if api is None:
            mime = mimetypes.guess_type(getattr(args, "file", ""))[0] or ""
            api = YouTubeAPI(TokenFile(args.token), notify_subscribers=not getattr(args, "no_notify", False),
                             mime=mime if mime.startswith("video/") else "application/octet-stream")
        if args.command == "upload":
            print(ledger.run(api, job_key=args.key, content=Path(args.file),
                             metadata=json.loads(Path(args.metadata).read_text("utf-8")),
                             allow_duplicate_content=args.allow_duplicate_content,
                             allow_late_publish=args.allow_late_publish))
        elif args.command == "adopt":
            print(ledger.adopt(api, job_key=args.key, content=Path(args.file), video_id=args.video_id,
                               metadata=json.loads(Path(args.metadata).read_text("utf-8"))))
        elif args.command == "reconcile":
            print(ledger.reconcile(api, args.key))
        elif args.command == "verify":
            print(verify(ledger, api, args.key))
        else:
            print(ledger.resolve(api, args.key, video_id=args.video_id, not_uploaded=args.absent)
                  or "marked as not uploaded; run upload again")
        return 0
    except (LedgerBusy, UploadInterrupted, TransientError) as error:
        print(f"TRY AGAIN LATER: {error}", file=sys.stderr)
        return 75
    except HUMAN as error:
        print(f"NEEDS A HUMAN: {error}", file=sys.stderr)
        return 3
    except (LedgerError, ValueError, OSError) as error:
        print(f"ERROR: {error}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    sys.exit(main())

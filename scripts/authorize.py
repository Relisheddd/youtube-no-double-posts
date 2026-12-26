#!/usr/bin/env python3
"""One-time browser sign-in. The channel owner runs this, not Claude.

    pip install google-auth-oauthlib
    python3 authorize.py client_secret.json token.json
"""
import os
import sys

# youtube.upload can upload but cannot list videos; readonly is what makes recovery possible.
SCOPES = ["https://www.googleapis.com/auth/youtube.upload",
          "https://www.googleapis.com/auth/youtube.readonly"]


def main() -> None:
    if len(sys.argv) != 3:
        sys.exit(__doc__)
    from google_auth_oauthlib.flow import InstalledAppFlow

    flow = InstalledAppFlow.from_client_secrets_file(sys.argv[1], SCOPES)
    credentials = flow.run_local_server(port=0, prompt="consent")
    if not credentials.refresh_token:
        sys.exit("Google returned no refresh token; nothing was saved")
    descriptor = os.open(sys.argv[2], os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    os.fchmod(descriptor, 0o600)
    with os.fdopen(descriptor, "w") as output:
        output.write(credentials.to_json())
    print("Saved. Keep this file private and out of git.")


if __name__ == "__main__":
    main()

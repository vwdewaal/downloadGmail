#!/usr/bin/env python3
import os
import sys
import json
import time
import base64
import argparse
from pathlib import Path
from datetime import datetime, timezone

from tqdm import tqdm

from google.auth.transport.requests import Request
from google.oauth2.credentials import Credentials
from google_auth_oauthlib.flow import InstalledAppFlow
from googleapiclient.discovery import build
from googleapiclient.errors import HttpError


# Read-only is safest for backups
SCOPES = ["https://www.googleapis.com/auth/gmail.readonly"]


def ensure_dir(p: Path) -> None:
    p.mkdir(parents=True, exist_ok=True)


def load_state(state_path: Path) -> dict:
    if state_path.exists():
        try:
            return json.loads(state_path.read_text(encoding="utf-8"))
        except Exception:
            pass
    return {"downloaded_ids": {}}


def save_state(state_path: Path, state: dict) -> None:
    tmp = state_path.with_suffix(".tmp")
    tmp.write_text(json.dumps(state, indent=2, sort_keys=True), encoding="utf-8")
    tmp.replace(state_path)


def gmail_auth(creds_path: Path, token_path: Path):
    creds = None
    if token_path.exists():
        creds = Credentials.from_authorized_user_file(str(token_path), SCOPES)

    if not creds or not creds.valid:
        if creds and creds.expired and creds.refresh_token:
            creds.refresh(Request())
        else:
            # This will open a local web flow. If you're SSH'd into Unraid,
            # run this on a machine with a browser once and copy token.json over.
            flow = InstalledAppFlow.from_client_secrets_file(str(creds_path), SCOPES)
            creds = flow.run_local_server(port=0)
        token_path.write_text(creds.to_json(), encoding="utf-8")

    return build("gmail", "v1", credentials=creds, cache_discovery=False)


def list_all_message_ids(service, user_id="me", q=None, label_ids=None, page_size=500):
    msg_ids = []
    page_token = None

    while True:
        req = service.users().messages().list(
            userId=user_id,
            q=q,
            labelIds=label_ids,
            maxResults=page_size,
            pageToken=page_token,
            includeSpamTrash=True,  # include everything
        )
        resp = req.execute()
        messages = resp.get("messages", [])
        msg_ids.extend([m["id"] for m in messages])

        page_token = resp.get("nextPageToken")
        if not page_token:
            break

    return msg_ids


def get_internal_date_dt(message_obj: dict) -> datetime:
    # internalDate is ms since epoch (UTC)
    ms = int(message_obj.get("internalDate", "0"))
    return datetime.fromtimestamp(ms / 1000, tz=timezone.utc)


def download_message_raw(service, msg_id: str, user_id="me"):
    # format=raw gives the full RFC822 message, base64url encoded
    msg = service.users().messages().get(userId=user_id, id=msg_id, format="raw").execute()
    raw_b64 = msg["raw"]
    raw_bytes = base64.urlsafe_b64decode(raw_b64.encode("utf-8"))
    return msg, raw_bytes


def main():
    ap = argparse.ArgumentParser(description="Download all Gmail messages as .eml to a folder on Unraid.")
    #uncomment the next line for your unraid run
    ap.add_argument("--out", required=True, help="Output directory (e.g. /mnt/user/gmailBackup/gmail/mailstore)")
    #uncomment the next line for your macbook run
    #ap.add_argument("--out", required=True, help="Output directory (e.g. /Users/johnBoothPowers/development/unraidgmail/gmail/mailstore)")
    ap.add_argument("--credentials", default="credentials.json", help="OAuth credentials JSON file")
    ap.add_argument("--token", default="token.json", help="OAuth token cache (created after login)")
    ap.add_argument("--state", default="state.json", help="Download state file for resuming")
    ap.add_argument("--query", default=None, help='Optional Gmail search query (e.g. "after:2010/01/01")')
    ap.add_argument("--label", action="append", default=None, help="Optional label ID(s) (repeatable).")
    ap.add_argument("--sleep", type=float, default=0.0, help="Sleep seconds between downloads (rate-limit safety).")
    args = ap.parse_args()

    out_dir = Path(args.out).expanduser().resolve()
    ensure_dir(out_dir)

    creds_path = Path(args.credentials).expanduser().resolve()
    token_path = Path(args.token).expanduser().resolve()
    state_path = Path(args.state).expanduser().resolve()

    if not creds_path.exists():
        print(f"ERROR: credentials file not found: {creds_path}")
        sys.exit(1)

    state = load_state(state_path)
    downloaded_ids = state.setdefault("downloaded_ids", {})  # dict for O(1)

    service = gmail_auth(creds_path, token_path)

    try:
        msg_ids = list_all_message_ids(service, q=args.query, label_ids=args.label)
    except HttpError as e:
        print("ERROR listing messages:", e)
        sys.exit(2)

    total = len(msg_ids)
    print(f"Found {total} messages.")

    skipped = 0
    saved = 0

    for msg_id in tqdm(msg_ids, desc="Downloading", unit="msg"):
        if msg_id in downloaded_ids:
            skipped += 1
            continue

        try:
            msg_meta, raw_bytes = download_message_raw(service, msg_id)
            dt = get_internal_date_dt(msg_meta)

            # Folder: YYYY/MM
            subdir = out_dir / f"{dt.year:04d}" / f"{dt.month:02d}"
            ensure_dir(subdir)

            # File name: <message-id>.eml
            eml_path = subdir / f"{msg_id}.eml"
            eml_path.write_bytes(raw_bytes)

            # mark state
            downloaded_ids[msg_id] = {
                "saved_at": datetime.now(timezone.utc).isoformat(),
                "internalDate": msg_meta.get("internalDate"),
                "threadId": msg_meta.get("threadId"),
                "sizeEstimate": msg_meta.get("sizeEstimate"),
            }
            saved += 1

            # flush state periodically so you can resume after interruption
            if saved % 200 == 0:
                save_state(state_path, state)

            if args.sleep > 0:
                time.sleep(args.sleep)

        except HttpError as e:
            # keep going; record error
            downloaded_ids[msg_id] = {"error": str(e)}
            save_state(state_path, state)
        except Exception as e:
            downloaded_ids[msg_id] = {"error": repr(e)}
            save_state(state_path, state)

    save_state(state_path, state)

    print(f"Done. Saved: {saved}, skipped (already downloaded): {skipped}")
    print(f"Mail store: {out_dir}")
    print(f"State file: {state_path}")
    print(f"Token file: {token_path}")


if __name__ == "__main__":
    main()


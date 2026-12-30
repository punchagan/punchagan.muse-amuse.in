#!/usr/bin/env -S uv run --script
# /// script
# requires-python = ">=3.11"
# dependencies = ["requests", "html2text"]
# ///
"""Build this week's digest and send it as a Resend broadcast.

Run it from anywhere; it operates on the repo it lives in. Meant to be run
either by hand after ./scripts/deploy.sh, or on a schedule via
.github/workflows/newsletter.yml - missing a week or occasionally sending
twice is acceptable here, so there's deliberately no locking or retry
logic.

Subscribers sign up via a Google Form; responses land in a Sheet shared
"anyone with the link" (viewer), so no service account is needed - just
the CSV export endpoint. Columns are matched by the Form's actual
headers (Timestamp, Name, Email) - if the Form's questions ever get
renamed, this exits with an error rather than silently guessing.

Sync only runs on an actual send (after the empty-digest and --dry-run
early exits). It tracks its own cutoff - last_synced_row_timestamp in
data/newsletter.json, kept in the Sheet's own timestamp format - rather
than reusing last_sent, since last_sent is in whatever timezone the
sending machine happens to be in (UTC from GitHub Actions, local time by
hand), which isn't safely comparable to the Sheet's own, differently-
timezoned timestamp column. Sync doing nothing during a quiet week with
no new posts is fine: broadcasts go out to whoever's in the segment at
send time, not at signup time, so a subscriber ends up in the same first
digest either way, however late their Resend contact gets created.

Every row newer than the stored cutoff gets explicitly upserted with
unsubscribed=False - deliberately, not by omission - so refilling the
form is how someone resubscribes after unsubscribing via Resend's own
link. Each row is judged by its own timestamp, not its position, so
adding or removing unrelated rows elsewhere in the sheet never changes
what counts as already-synced - an unsubscribe always stays put.

    ./scripts/newsletter-send.py --dry-run   # build + preview, no API calls
    ./scripts/newsletter-send.py             # build, sync, create broadcast, send (asks to confirm)
    ./scripts/newsletter-send.py --yes       # same, but sends without asking (for CI)
    ./scripts/newsletter-send.py --test      # real send to RESEND_TEST_SEGMENT_ID only,
                                              # no sync, no last_sent update

--test is for checking the actual pipeline (rendering, personalization,
links, images) lands correctly in a real inbox, without touching real
subscribers or the "what's already been sent" bookkeeping: it skips
sync_subscribers() entirely, sends to RESEND_TEST_SEGMENT_ID instead of
RESEND_SEGMENT_ID, and never calls write_last_sent().

Expects RESEND_API_KEY, RESEND_SEGMENT_ID, RESEND_FROM and GOOGLE_SHEET_ID
already in the environment - via .envrc (gitignored, direnv) locally, or
via a workflow's secrets: -> env: mapping in CI. Nothing here cares which.
--test needs RESEND_TEST_SEGMENT_ID too, instead of RESEND_SEGMENT_ID and
GOOGLE_SHEET_ID (sync doesn't run, so the Sheet is never touched).

Run directly (the uv shebang resolves and installs `requests` into an
ephemeral venv on first run - no manual pip install/venv setup needed):

    ./scripts/newsletter-send.py --dry-run
"""

import csv
import io
import json
import os
import re
import subprocess
import sys
import tempfile
from datetime import datetime
from pathlib import Path
from urllib.parse import quote

import html2text
import requests

REPO_ROOT = Path(__file__).resolve().parent.parent
NEWSLETTER_JSON = REPO_ROOT / "data" / "newsletter.json"
UNSUBSCRIBE_PLACEHOLDER = "https://unsubscribe.invalid/"
UNSUBSCRIBE_MERGE_TAG = "{{{RESEND_UNSUBSCRIBE_URL}}}"
GREETING_PLACEHOLDER = "__SUBSCRIBER_FIRST_NAME__"
GREETING_MERGE_TAG = "{{{contact.first_name|there}}}"
EMAIL_RE = re.compile(r"^[^@\s]+@[^@\s]+\.[^@\s]+$")
# Google Forms' own timestamp column, as observed - not locale-proof, but
# explicit and no longer guessed by a C library the way `date -d` was.
FORM_TIMESTAMP_FORMAT = "%m/%d/%Y %H:%M:%S"


def read_last_sent() -> str:
    return json.loads(NEWSLETTER_JSON.read_text())["last_sent"]


def write_last_sent(value: str) -> None:
    data = json.loads(NEWSLETTER_JSON.read_text())
    data["last_sent"] = value
    NEWSLETTER_JSON.write_text(json.dumps(data, indent=2) + "\n")


def read_last_synced_row_timestamp() -> str | None:
    return json.loads(NEWSLETTER_JSON.read_text()).get("last_synced_row_timestamp")


def write_last_synced_row_timestamp(value: str) -> None:
    data = json.loads(NEWSLETTER_JSON.read_text())
    data["last_synced_row_timestamp"] = value
    NEWSLETTER_JSON.write_text(json.dumps(data, indent=2) + "\n")


def require_env(names: list[str]) -> dict[str, str]:
    env = {}
    missing = []
    for name in names:
        value = os.environ.get(name, "")
        if not value:
            missing.append(name)
        env[name] = value
    if missing:
        for name in missing:
            print(f"{name} is not set - see .envrc", file=sys.stderr)
        sys.exit(1)
    return env


def resend(
    session: requests.Session, method: str, path: str, body: dict | None = None
) -> requests.Response:
    return session.request(method, f"https://api.resend.com{path}", json=body)


def build_digest(dry_run: bool) -> dict | None:
    print("Building digest...")
    with tempfile.TemporaryDirectory() as build_dir:
        subprocess.run(
            [
                "./hugo.sh",
                "--config",
                "config.toml,config-newsletter.toml",
                "-d",
                build_dir,
            ],
            cwd=REPO_ROOT,
            check=True,
            stdout=subprocess.DEVNULL,
        )
        digest_path = Path(build_dir) / "newsletter.html"
        # Hugo writes no file at all when the template renders empty, so a
        # missing file and an empty one both mean "nothing new since last_sent".
        if not digest_path.exists() or digest_path.stat().st_size == 0:
            print(f"Nothing new since {read_last_sent()} - not sending.")
            return None
        # Raw HTML, not JSON - subject rides along as a leading HTML
        # comment (see layouts/index.newsletter.html) rather than a JSON
        # wrapper, so Hugo's own canonifyURLs machinery (which only
        # understands literal HTML quotes, not JSON-escaped ones) can
        # absolutize root-relative src/href from post content itself.
        raw = digest_path.read_text()
        match = re.match(r"<!-- subject: (.*) -->\n?", raw)
        if not match:
            print(
                f"newsletter.html doesn't start with the expected subject comment: {raw[:200]!r}",
                file=sys.stderr,
            )
            sys.exit(1)
        digest = {"subject": match.group(1), "html": raw[match.end() :]}
        # Optional, unlike the subject: without it, replies go to the From
        # address, which still reaches us.
        reply_to = re.match(r"<!-- reply-to: (.*?) -->\n?", digest["html"])
        if reply_to and reply_to.group(1).strip():
            digest["reply_to"] = reply_to.group(1).strip()
            digest["html"] = digest["html"][reply_to.end() :]
        else:
            print(
                "No reply-to in newsletter.html; replies will go to the From address.",
                file=sys.stderr,
            )

    print(f"Subject: {digest['subject']}")
    if "reply_to" in digest:
        print(f"Reply-to: {mask_email(digest['reply_to'])}")
    # Swap placeholders for Resend's actual merge tags; they can't be
    # written directly in the template - see the comments in
    # layouts/partials/newsletter-body.html for why (a hard parse error
    # either way, or html/template's contextual autoescaping mangling
    # braces inside href specifically for the unsubscribe link).
    digest["html"] = digest["html"].replace(
        UNSUBSCRIBE_PLACEHOLDER, UNSUBSCRIBE_MERGE_TAG
    )
    digest["html"] = digest["html"].replace(GREETING_PLACEHOLDER, GREETING_MERGE_TAG)

    # A plain-text alternative alongside the HTML - multipart emails tend to
    # score better with spam filters than HTML-only. Converted from the
    # rendered HTML (not raw markdown, which would leave literal **/[]()
    # syntax in it) so links survive as "text (url)" instead of Hugo's
    # .Plain, which would strip the href and keep only the anchor text.
    converter = html2text.HTML2Text()
    converter.body_width = 0  # don't hard-wrap - let email clients do it
    # Without the hidden preview text (see newsletter-body.html), which
    # html2text would otherwise put at the top of the plain-text version.
    visible = re.sub(r"<div data-preheader[^>]*>.*?</div>", "", digest["html"], flags=re.S)
    digest["text"] = converter.handle(visible)

    if dry_run:
        preview = REPO_ROOT / "public" / "newsletter-preview.html"
        preview.parent.mkdir(parents=True, exist_ok=True)
        preview.write_text(digest["html"])
        preview.with_suffix(".txt").write_text(digest["text"])
        print(f"Dry run - wrote preview to {preview} (and .txt), no API calls made.")
        return None

    return digest


def mask_email(email: str) -> str:
    """user@example.com -> u***@example.com - enough to eyeball in logs that
    look right (right shape, right domain) without the log itself becoming
    a leak of real subscriber addresses. This now runs in a public GitHub
    Actions log, not just a local terminal. Fixed-width ***, not sized to
    match the local part's length - that length is itself a (small) thing
    about a real address that doesn't need to be in a public log either."""
    local, _, domain = email.partition("@")
    return f"{local[0]}***@{domain}"


def fetch_sheet_csv(sheet_id: str) -> str:
    url = f"https://docs.google.com/spreadsheets/d/{sheet_id}/export?format=csv"
    resp = requests.get(url)  # follows redirects by default
    # Never echo resp.text here, in any branch - it's the sheet's real
    # content (names, emails), and this runs in a public GitHub Actions log
    # now. Status code and length are enough to tell "it fetched garbage"
    # from "it fetched the real sheet".
    if not resp.ok or "," not in resp.text.splitlines()[0]:
        print(
            f"Failed to fetch the signup sheet as CSV: HTTP {resp.status_code}, {len(resp.text)} bytes.",
            file=sys.stderr,
        )
        sys.exit(1)
    return resp.text


def sync_subscribers(session: requests.Session, env: dict[str, str]) -> int:
    print("Syncing subscribers...")
    csv_text = fetch_sheet_csv(env["GOOGLE_SHEET_ID"])

    marker = read_last_synced_row_timestamp()
    if marker is not None:
        cutoff = datetime.strptime(marker, FORM_TIMESTAMP_FORMAT)
    else:
        # No native-clock marker recorded yet (first run after it was
        # introduced) - fall back to the old cross-clock comparison
        # against last_sent for just this one run, so nothing
        # already-pending gets silently dropped at the switchover. Every
        # run after this one uses the marker instead.
        cutoff = datetime.fromisoformat(read_last_sent()).replace(tzinfo=None)
    latest_seen = cutoff
    synced = 0

    # Matched by the Form's actual column headers - if the Form's
    # questions ever get renamed, fail with a clear message (and a
    # non-zero exit, so the GitHub Action shows it as failed) rather
    # than silently guessing at some other column.
    reader = csv.DictReader(io.StringIO(csv_text))
    required_columns = {"Timestamp", "Name", "Email"}
    missing = required_columns - set(reader.fieldnames or [])
    if missing:
        print(
            f"Sheet is missing expected column(s): {', '.join(sorted(missing))} "
            f"(found: {reader.fieldnames}) - did a Form question get renamed?",
            file=sys.stderr,
        )
        sys.exit(1)

    for row in reader:
        ts = row["Timestamp"]
        email = row["Email"]
        name = row["Name"]

        try:
            row_time = datetime.strptime(ts, FORM_TIMESTAMP_FORMAT)
        except ValueError:
            print(f"  skip (unparseable timestamp): ts=[{ts}]", file=sys.stderr)
            continue
        latest_seen = max(latest_seen, row_time)

        if row_time <= cutoff:
            print(f"  skip (already synced): ts=[{ts}]", file=sys.stderr)
            continue

        # Never log the raw email or name - both are real submitted data
        # (or arbitrary spam/honeypot content from a public form) and
        # this runs in a public GitHub Actions log now.
        if not EMAIL_RE.match(email):
            print(
                f"  skip (Email column doesn't look like an email): ts=[{ts}]",
                file=sys.stderr,
            )
            continue

        elif email.endswith("example.com"):
            print(f"  skip (example.com address): {email} (ts={ts})", file=sys.stderr)
            continue

        print(f"  syncing: {mask_email(email)} (ts={ts})", file=sys.stderr)

        # Try updating an existing contact first (this is the resubscribe
        # path - unsubscribed is set explicitly, never left to whatever an
        # unspecified field would default to); fall back to creating a new
        # one. quote() the email into the path rather than trusting it's
        # URL-safe - Google's own Form validation happens to reject
        # anything with a "/" in it today, but that's Google's behavior to
        # change, not a guarantee this code should lean on.
        resp = resend(
            session,
            "PATCH",
            f"/contacts/{quote(email, safe='')}",
            {"unsubscribed": False, "first_name": name},
        )
        if resp.status_code != 200:
            resend(
                session,
                "POST",
                "/contacts",
                {
                    "email": email,
                    "unsubscribed": False,
                    "first_name": name,
                    "segments": [{"id": env["RESEND_SEGMENT_ID"]}],
                },
            )
        synced += 1

    write_last_synced_row_timestamp(latest_seen.strftime(FORM_TIMESTAMP_FORMAT))
    print(f"Synced {synced} subscriber row(s).")
    return synced


def create_and_send_broadcast(
    session: requests.Session,
    env: dict[str, str],
    digest: dict,
    auto_confirm: bool,
    test_mode: bool,
) -> None:
    print("Creating broadcast...")
    segment_id = (
        env["RESEND_TEST_SEGMENT_ID"] if test_mode else env["RESEND_SEGMENT_ID"]
    )
    subject = f"[TEST] {digest['subject']}" if test_mode else digest["subject"]
    resp = resend(
        session,
        "POST",
        "/broadcasts",
        {
            "segment_id": segment_id,
            "from": env["RESEND_FROM"],
            "subject": subject,
            # "name" is purely a dashboard label ("internal reference" per
            # Resend's docs), separate from the subject line recipients see -
            # reusing the same string just means broadcasts are easy to find
            # in the list by the same name subscribers saw. Resend caps it at
            # 70 characters (the subject itself has no such limit).
            "name": subject if len(subject) <= 70 else subject[:69] + "…",
            "html": digest["html"],
            "text": digest["text"],
            # Only when the digest names one (see build_digest).
            **({"reply_to": digest["reply_to"]} if "reply_to" in digest else {}),
        },
    )
    broadcast_id = resp.json().get("id") if resp.ok else None
    if not broadcast_id:
        print("Failed to create broadcast. Resend said:", file=sys.stderr)
        print(resp.text, file=sys.stderr)
        sys.exit(1)

    print(
        f"Created broadcast {broadcast_id} (check the Audience has the right subscribers before confirming)."
    )
    if auto_confirm:
        print("--yes passed, sending without prompting.")
    else:
        answer = input("Send it? [y/N] ").strip().lower()
        if answer not in ("y", "yes"):
            print(
                f"Not sending. Broadcast {broadcast_id} is saved as a draft in Resend."
            )
            return

    resp = resend(session, "POST", f"/broadcasts/{broadcast_id}/send")
    # A successful send echoes the same broadcast id back.
    if not resp.ok or resp.json().get("id") != broadcast_id:
        print("Failed to send broadcast. Resend said:", file=sys.stderr)
        print(resp.text, file=sys.stderr)
        sys.exit(1)

    print("Sent.")

    if test_mode:
        print("--test passed - not touching last_sent.")
        return

    # Only after a successful send, so a failure part-way through just
    # means the same posts go out next run.
    sent_at = datetime.now().astimezone().isoformat()
    write_last_sent(sent_at)
    print(
        f"Updated {NEWSLETTER_JSON.relative_to(REPO_ROOT)} last_sent to {sent_at} - commit it."
    )


def main() -> None:
    dry_run = "--dry-run" in sys.argv[1:]
    test_mode = "--test" in sys.argv[1:]
    # For CI (GitHub Actions) - there's no stdin to prompt on. Interactive
    # runs always still get the confirmation; this only skips it when
    # explicitly asked to.
    auto_confirm = "--yes" in sys.argv[1:]

    # Credentials are only needed for a real send - a dry run builds and
    # previews the digest without touching Resend. --test doesn't sync,
    # so it needs RESEND_TEST_SEGMENT_ID instead of RESEND_SEGMENT_ID and
    # GOOGLE_SHEET_ID.
    if dry_run:
        env = {}
    elif test_mode:
        env = require_env(["RESEND_API_KEY", "RESEND_TEST_SEGMENT_ID", "RESEND_FROM"])
    else:
        env = require_env(
            ["RESEND_API_KEY", "RESEND_SEGMENT_ID", "RESEND_FROM", "GOOGLE_SHEET_ID"]
        )

    digest = build_digest(dry_run)
    if digest is None:
        return

    with requests.Session() as session:
        if not dry_run:
            session.headers.update(
                {
                    "Authorization": f"Bearer {env['RESEND_API_KEY']}",
                    "Content-Type": "application/json",
                }
            )
        if not test_mode:
            sync_subscribers(session, env)
        create_and_send_broadcast(session, env, digest, auto_confirm, test_mode)


if __name__ == "__main__":
    main()

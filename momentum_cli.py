#!/usr/bin/env python3
"""Momentum Grids from the terminal: focus timers and today's habit logs.

The commands call the same /api/v1/mobile/ endpoints as the iOS app, so a timer
started here appears in the app and on the web (one active timer per account).
Run `momentum` or `momentum ui` for the interactive focus timer. Habits, focus
history, and tasks are available as individual commands.
Standard library only (Python 3.9+). Install with
`brew install gokdenizinan/tap/momentum`, or link this file onto PATH as
`momentum`. Then `momentum login` and `momentum`; see `momentum --help`.
Tokens live in ~/.config/momentum-grids/session.json, readable only by you.
MOMENTUM_BASE_URL points the CLI at another server (local, Preview).
"""

from __future__ import annotations

import argparse
import contextlib
import csv
import fcntl
import getpass
import http.client
import json
import os
import platform
import select
import socket
import subprocess
import sys
import tempfile
import threading
import time
import unicodedata
import uuid
import webbrowser
from dataclasses import dataclass, field
from datetime import date, datetime, timedelta, timezone
from decimal import Decimal, InvalidOperation
from pathlib import Path
from urllib.error import HTTPError, URLError
from urllib.parse import urlencode
from urllib.request import Request, urlopen

DEFAULT_BASE_URL = "https://momentumgrids.com"
API_PREFIX = "/api/v1/mobile/"
VERSION = "1.3.0"
CLIENT_VERSION = f"cli-{VERSION}"
# Refresh early so a request never races the 15-minute access-token expiry.
REFRESH_MARGIN = timedelta(seconds=60)
WATCH_POLL_SECONDS = 30
# The interactive view ticks locally; a slower server poll keeps hosting costs down.
UI_POLL_SECONDS = 60
GET_STARTED = '''Get started:
  momentum login            sign in once (approve in your browser)
  momentum                  open the interactive focus timer
  momentum start "FIN 401"  start a timer for a tag
  momentum log water +2     add 2 to a numeric habit'''


class CLIError(Exception):
    """A message for the user; main() prints it and exits with status 1."""


class APIError(CLIError):
    def __init__(self, status, code, message):
        super().__init__(message)
        self.status = status
        self.code = code


def urllib_transport(method, url, headers, body, *, timeout=20):
    request = Request(url, data=body, method=method, headers=headers)
    try:
        try:
            with urlopen(request, timeout=timeout) as response:
                return response.status, response.read()
        except HTTPError as error:
            return error.code, error.read()
    except URLError as error:
        raise CLIError(f"Could not reach {url}: {error.reason}") from error
    except (OSError, http.client.HTTPException) as error:
        raise CLIError(f"Could not reach {url}: {error}") from error


def default_config_dir():
    override = os.environ.get("MOMENTUM_CONFIG_DIR")
    if override:
        return Path(override).expanduser()
    base = os.environ.get("XDG_CONFIG_HOME") or Path.home() / ".config"
    return Path(base) / "momentum-grids"


class SessionStore:
    """The token file, plus a lock around refreshes.

    The server revokes the whole device session when a used refresh token is
    presented again, so two commands must never refresh with the same token.
    """

    def __init__(self, directory):
        self.directory = Path(directory)
        self.path = self.directory / "session.json"
        self.lock_depth = 0
        self.lock_owner = None

    def load(self):
        try:
            return json.loads(self.path.read_text())
        except FileNotFoundError:
            return {}
        except (OSError, ValueError) as error:
            raise CLIError(f"Could not read {self.path}: {error}") from error

    def save(self, data):
        self.directory.mkdir(mode=0o700, parents=True, exist_ok=True)
        temporary = self.path.with_name(self.path.name + ".tmp")
        descriptor = os.open(temporary, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
        os.fchmod(descriptor, 0o600)
        with os.fdopen(descriptor, "w") as handle:
            json.dump(data, handle, indent=2)
        os.replace(temporary, self.path)

    @contextlib.contextmanager
    def locked(self, *, blocking=True):
        owner = threading.get_ident()
        if self.lock_depth and self.lock_owner == owner:
            self.lock_depth += 1
            try:
                yield True
            finally:
                self.lock_depth -= 1
            return
        self.directory.mkdir(mode=0o700, parents=True, exist_ok=True)
        with open(self.directory / "session.lock", "a") as handle:
            try:
                fcntl.flock(handle, fcntl.LOCK_EX | (0 if blocking else fcntl.LOCK_NB))
            except BlockingIOError:
                yield False
                return
            self.lock_depth = 1
            self.lock_owner = owner
            try:
                yield True
            finally:
                self.lock_depth = 0
                self.lock_owner = None
                fcntl.flock(handle, fcntl.LOCK_UN)


def parse_time(value):
    return datetime.fromisoformat(value.replace("Z", "+00:00")) if value else None


class Client:
    def __init__(self, store, *, base_url=None, transport=urllib_transport):
        self.store = store
        self.transport = transport
        self.base_url = (
            base_url
            or os.environ.get("MOMENTUM_BASE_URL")
            or store.load().get("base_url")
            or DEFAULT_BASE_URL
        ).rstrip("/")

    def call(self, method, path, body=None, *, query=None):
        """Send an authenticated request, refreshing the access token as needed."""
        token = self._access_token()
        status, payload = self._send(method, path, body, query=query, token=token)
        if status == 401:
            # Revoked or expired early; one refresh decides whether to sign in again.
            token = self._access_token(rejected=token)
            status, payload = self._send(method, path, body, query=query, token=token)
        if status >= 400:
            raise self._error(status, payload)
        self.cache_response(method, path, query, payload)
        return payload

    def cache_response(self, method, path, query, payload):
        # Cache writes must never make an otherwise successful command fail.
        with contextlib.suppress(Exception):
            if method == "GET" and path == "automations/habits/":
                self.habits = payload["habits"]
                update_prompt_cache(self, habits=self.habits)
            elif path == "focus/sessions/" and method == "GET" and (query or {}).get("status") == "active":
                update_prompt_cache(self, timer=payload["sessions"][0] if payload["sessions"] else None)
            elif path.startswith("focus/sessions/") and method == "POST" and isinstance(payload, dict):
                if "status" in payload:
                    update_prompt_cache(self, timer=payload if payload["status"] in ("running", "paused") else None)
                elif path.endswith("/discard/"):
                    update_prompt_cache(self, timer=None)

    def _device(self):
        # A stable device identifier makes the server reuse this terminal's
        # session row on every sign-in instead of adding a new one.
        return {
            "device_identifier": self.store.load().get("device_identifier") or str(uuid.uuid4()),
            "device_name": device_name(),
            "app_version": CLIENT_VERSION,
            "system_version": platform.platform(terse=True)[:32],
        }

    def login(self, account, password):
        device = self._device()
        body = {"password": password, **device}
        body["email" if "@" in account else "username"] = account
        status, payload = self._send("POST", "auth/login/", body)
        if status >= 400:
            error = self._error(status, payload)
            if error.code == "invalid_credentials":
                error.args = (
                    f"{error} Signed up with Apple or Google? Run `momentum login` "
                    "without --password and approve in your browser.",
                )
            raise error
        with self.store.locked():
            self._remember(payload, {"account": account, "device_identifier": device["device_identifier"]})
        return payload

    def login_in_browser(self, announce, *, sleep=None):
        """Approve this terminal on the website (works for Apple and Google accounts).

        `announce` receives the start payload so the caller can show the code.
        """
        device = self._device()
        status, start = self._send("POST", "auth/terminal/", device)
        if status == 404:
            raise CLIError(
                f"{self.base_url} doesn't support browser sign-in yet. Use: momentum login --password"
            )
        if status >= 400:
            raise self._error(status, start)
        announce(start)
        sleep = sleep or time.sleep
        interval = start.get("interval", 5)
        deadline = time.monotonic() + start.get("expires_in", 600)
        while time.monotonic() < deadline:
            sleep(interval)
            status, payload = self._send(
                "POST", "auth/terminal/token/", {"device_code": start["device_code"]}
            )
            if status < 400:
                with self.store.locked():
                    self._remember(payload, {"device_identifier": device["device_identifier"]})
                return payload
            error = self._error(status, payload)
            if error.code == "slow_down":
                interval += 5
            elif error.code == "access_denied":
                raise CLIError("Sign-in was denied in the browser.")
            elif error.code != "authorization_pending":
                break
        raise CLIError("The sign-in code expired. Run momentum login again.")

    def logout(self):
        saved = self.store.load()
        if saved.get("session_id") and saved.get("base_url") == self.base_url:
            # Revoke only this device session. auth/logout/ would also discard
            # the account's running timer, including one started on the phone.
            with contextlib.suppress(CLIError):
                self.call("DELETE", f"sessions/{saved['session_id']}/")
        with self.store.locked():
            self.store.save(self._signed_out(self.store.load()))
            clear_prompt_cache(self.store)

    def _access_token(self, *, rejected=None):
        saved = self.store.load()
        self._require_session(saved)
        if saved.get("access_token") != rejected and not self._expiring(saved):
            return saved["access_token"]
        with self.store.locked():
            saved = self.store.load()  # another command may have refreshed meanwhile
            self._require_session(saved)
            if saved.get("access_token") != rejected and not self._expiring(saved):
                return saved["access_token"]
            status, payload = self._send(
                "POST", "auth/refresh/", {"refresh_token": saved["refresh_token"]}
            )
            if status >= 400:
                error = self._error(status, payload)
                if status in (400, 401):
                    self.store.save(self._signed_out(saved))
                    raise CLIError(
                        "Your terminal sign-in expired or was revoked. Run: momentum login"
                    ) from error
                raise error
            self._remember(payload)
            return payload["access_token"]

    def _require_session(self, saved):
        if not saved.get("refresh_token") or saved.get("base_url") != self.base_url:
            raise CLIError(f"Not signed in to {self.base_url}. Run: momentum login")

    @staticmethod
    def _expiring(saved):
        expires = parse_time(saved.get("access_token_expires_at"))
        return expires is None or expires - REFRESH_MARGIN <= datetime.now(timezone.utc)

    @staticmethod
    def _signed_out(saved):
        keep = ("base_url", "device_identifier", "account")
        return {key: saved[key] for key in keep if key in saved}

    def _remember(self, payload, saved=None):
        saved = self.store.load() if saved is None else saved
        if saved.get("session_id") != str(payload["session"]["id"]):
            clear_prompt_cache(self.store)
        saved.update(
            base_url=self.base_url,
            access_token=payload["access_token"],
            access_token_expires_at=payload["access_token_expires_at"],
            refresh_token=payload["refresh_token"],
            refresh_token_expires_at=payload["refresh_token_expires_at"],
            session_id=str(payload["session"]["id"]),
        )
        self.store.save(saved)

    def _send(self, method, path, body=None, *, query=None, token=None):
        url = self.base_url + API_PREFIX + path
        if query:
            url += "?" + urlencode(query)
        headers = {
            "Accept": "application/json",
            "User-Agent": f"MomentumGridsCLI/{CLIENT_VERSION}",
        }
        if token:
            headers["Authorization"] = f"Bearer {token}"
        data = None
        if body is not None:
            data = json.dumps(body).encode()
            headers["Content-Type"] = "application/json"
        status, raw = self.transport(method, url, headers, data)
        try:
            payload = json.loads(raw) if raw else None
        except ValueError:
            payload = None
        return status, payload

    @staticmethod
    def _error(status, payload):
        error = payload.get("error") if isinstance(payload, dict) else None
        if isinstance(error, dict):
            message = error.get("message") or "Request failed."
            details = error.get("details")
            if message == "Request validation failed." and isinstance(details, dict):
                message = "; ".join(
                    f"{field}: {' '.join(map(str, problems)) if isinstance(problems, list) else problems}"
                    for field, problems in details.items()
                )
            return APIError(status, error.get("code") or "error", message)
        return APIError(status, "http_error", f"The server answered with HTTP {status}.")


def device_name():
    host = socket.gethostname().split(".")[0] or "this Mac"
    return f"Terminal ({host})"[:100]


def fold(text):
    """Case- and accent-insensitive key, so "kairos" finds "Kaïros" and "ışık" finds "Işık"."""
    decomposed = unicodedata.normalize("NFKD", text.casefold().replace("ı", "i"))
    return "".join(char for char in decomposed if not unicodedata.combining(char)).strip()


def pick(items, query, kind):
    """Exact name, then unique prefix, then unique substring; a habit also matches its id."""
    if kind == "habit" and query.isdigit():
        for item in items:
            if str(item["id"]) == query:
                return item
    wanted = fold(query)
    for matches_name in (
        lambda name: name == wanted,
        lambda name: name.startswith(wanted),
        lambda name: wanted in name,
    ):
        found = [item for item in items if matches_name(fold(item["name"]))]
        if len(found) == 1:
            return found[0]
        if found:
            names = ", ".join(item["name"] for item in found)
            raise CLIError(f'"{query}" matches several {kind}s: {names}. Be more specific.')
    available = ", ".join(item["name"] for item in items) or "none yet"
    raise CLIError(f'No {kind} matches "{query}". Available: {available}')


def clock(seconds):
    hours, remainder = divmod(max(0, int(seconds)), 3600)
    minutes, seconds = divmod(remainder, 60)
    return f"{hours}:{minutes:02}:{seconds:02}" if hours else f"{minutes:02}:{seconds:02}"


def number(value):
    """API decimals ("8.00") without trailing zeros, for display."""
    return format(Decimal(value or "0").normalize(), "f")


def timer_title(session):
    association = session["association"]
    parts = [session["name"]] if session["name"] else []
    if association["kind"] != "none":
        parts.append(association["name"])
    return " · ".join(parts) or "Untitled timer"


def timer_line(session, elapsed=None):
    elapsed = session["elapsed_seconds"] if elapsed is None else elapsed
    target = session.get("target_duration_seconds")
    state = "Running" if session["status"] == "running" else "Paused"
    timing = clock(elapsed)
    if target:
        timing += f" of {clock(target)} ({clock(target - elapsed)} left)"
    return f"{state}: {timer_title(session)}  {timing}"


def active_timer(client):
    sessions = client.call(
        "GET", "focus/sessions/", query={"status": "active", "page_size": 1}
    )["sessions"]
    return sessions[0] if sessions else None


def require_active_timer(client):
    session = active_timer(client)
    if session is None:
        raise CLIError("No timer is running. Start one with: momentum start <tag>")
    return session


def today_habits(client):
    return client.call("GET", "automations/habits/")["habits"]


def focus_tags(client, *, include_archived=False):
    tags = client.call("GET", "focus/tags/")["tags"]
    return [tag for tag in tags if include_archived or not tag["archived"]]


def watch(client, session, out):
    """Redraw the timer every second until Ctrl-C; the timer itself keeps running."""
    fetched = time.monotonic()
    try:
        while True:
            if time.monotonic() - fetched >= WATCH_POLL_SECONDS:
                session = active_timer(client)
                fetched = time.monotonic()
                if session is None:
                    print("\nThe timer was finished or discarded elsewhere.", file=out)
                    return
            elapsed = session["elapsed_seconds"]
            if session["status"] == "running":
                elapsed += int(time.monotonic() - fetched)
            target = session.get("target_duration_seconds")
            if target:
                elapsed = min(elapsed, target)
            out.write("\r\033[K" + timer_line(session, elapsed))
            out.flush()
            if target and elapsed >= target:
                print("\a\nTime's up. Save it with: momentum stop", file=out)
                notify_done(session)
                return
            time.sleep(1)
    except KeyboardInterrupt:
        print("\nStopped watching; the timer keeps running.", file=out)


def ask(prompt, *, secret=False, default=""):
    """Prompt in the terminal, or in a macOS dialog when there is no terminal.

    Claude Code's `!` commands have no stdin, and the dialog keeps the password
    out of the transcript.
    """
    if sys.stdin.isatty():
        if secret:
            return getpass.getpass(f"{prompt}: ")
        return input(f"{prompt}{f' [{default}]' if default else ''}: ").strip() or default
    if sys.platform != "darwin":
        raise CLIError(
            "momentum login needs an interactive terminal, or --email with --password-stdin."
        )
    hidden = " with hidden answer" if secret else ""
    script = (
        "on run argv",
        "set reply to display dialog (item 1 of argv) default answer (item 2 of argv)"
        f' with title "Momentum Grids"{hidden}',
        "return text returned of reply",
        "end run",
    )
    command = ["osascript"]
    for line in script:
        command += ["-e", line]
    result = subprocess.run(
        [*command, f"{prompt}:", default], capture_output=True, text=True, check=False
    )
    if result.returncode != 0:
        if "-128" in result.stderr:
            raise CLIError("Sign-in canceled.")
        raise CLIError(f"Could not show the sign-in dialog: {result.stderr.strip()}")
    answer = result.stdout.rstrip("\n")
    return answer if secret else answer.strip()


def show_code_dialog(code):
    """Show the code while polling; Claude Code's `!` may print output only at the end."""
    script = (
        "on run argv",
        'display dialog ("Enter this code on the page that just opened in your browser:"'
        ' & return & return & item 1 of argv) with title "Momentum Grids" buttons {"OK"} default button 1',
        "end run",
    )
    command = ["osascript"]
    for line in script:
        command += ["-e", line]
    return subprocess.Popen(
        [*command, code], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL
    )


def wait_for_enter(seconds):
    """Return True as soon as Enter is pressed, or False after `seconds`."""
    started = time.monotonic()
    with contextlib.suppress(OSError, ValueError):
        if select.select([sys.stdin], [], [], seconds)[0] and sys.stdin.readline():
            return True
    # Timed out, or stdin is closed or unselectable: finish the wait unread.
    time.sleep(max(0, seconds - (time.monotonic() - started)))
    return False


def open_page(url):
    with contextlib.suppress(Exception):
        webbrowser.open(url)


def login_in_browser(client, out):
    dialogs = []
    interactive = sys.stdin.isatty()
    page = {}

    def announce(start):
        code, url = start["user_code"], start["verification_uri"]
        page["url"] = url
        print(f"Your code: {code}", file=out)
        print(f"Approve this terminal at {url} (sign in there if asked).", file=out)
        if interactive:
            print("Press Enter to open the page in your browser.", file=out)
        elif sys.platform == "darwin":
            with contextlib.suppress(OSError):
                dialogs.append(show_code_dialog(code))
        print("Waiting for approval… (Ctrl-C to cancel)", file=out)
        out.flush()
        if not interactive:
            open_page(url)

    def wait(seconds):
        # Keep polling while Enter is optional: people often open the link
        # themselves, and their approval must still reach this terminal.
        deadline = time.monotonic() + seconds
        while wait_for_enter(max(0, deadline - time.monotonic())):
            open_page(page["url"])

    try:
        client.login_in_browser(announce, sleep=wait if interactive else None)
    finally:
        for dialog in dialogs:
            dialog.terminate()
    account = client.call("GET", "account/")
    name = account.get("verified_email") or account.get("username") or "your account"
    with client.store.locked():
        saved = client.store.load()
        saved["account"] = name
        client.store.save(saved)
    return name


def cmd_login(client, args, out):
    if not (args.password or args.email or args.password_stdin):
        name = login_in_browser(client, out)
        print(f"Signed in to {client.base_url} as {name} ({device_name()}).", file=out)
        print("Next: run `momentum` to open the interactive view.", file=out)
        return
    account = args.email or ask("Email", default=client.store.load().get("account", ""))
    if args.password_stdin:
        password = sys.stdin.readline().rstrip("\n")
    else:
        password = ask("Password", secret=True)
    if not account or not password:
        raise CLIError("Enter your email and password.")
    client.login(account, password)
    print(f"Signed in to {client.base_url} as {account} ({device_name()}).", file=out)


def cmd_logout(client, args, out):
    client.logout()
    print("Signed out of this terminal. Running timers were left untouched.", file=out)


def cmd_tags(client, args, out):
    shown = focus_tags(client, include_archived=args.all)
    if args.json:
        print_json({"tags": shown}, out)
        return
    if not shown:
        print("No focus tags yet. Create one with: momentum start <name> --new-tag", file=out)
    for tag in shown:
        print(tag["name"] + ("  (archived)" if tag["archived"] else ""), file=out)


def start_timer(client, *, tag=None, habit=None, name=None, minutes=None):
    """Shared timer creation for the command and interactive picker."""
    body = {"client_session_id": str(uuid.uuid4())}
    if tag:
        body.update(association_kind="tag", tag_id=tag["id"])
    elif habit:
        body.update(association_kind="habit", habit_id=habit["id"])
    if name:
        body["name"] = name
    if minutes:
        body["target_duration_seconds"] = max(1, round(minutes * 60))
    try:
        return client.call("POST", "focus/sessions/", body)
    except APIError as error:
        running = active_timer(client) if error.code == "active_session_exists" else None
        if running is None:
            raise
        raise CLIError(
            f"Another timer is active. {timer_line(running)}\n"
            "Finish it with `momentum stop` or drop it with `momentum discard` first."
        ) from error


def change_timer(client, session, action):
    result = client.call("POST", f"focus/sessions/{session['id']}/{action}/")
    if action == "discard":
        with contextlib.suppress(Exception):
            update_prompt_cache(client, timer=None)
    return result


def cmd_start(client, args, out):
    if args.tag and args.habit:
        raise CLIError("Choose a tag or a habit, not both.")
    tag = habit = None
    if args.tag:
        tags = focus_tags(client)
        same_name = [tag for tag in tags if fold(tag["name"]) == fold(args.tag)]
        if args.new_tag and not same_name:
            tag = client.call("POST", "focus/tags/", {"name": args.tag})
        else:
            tag = pick(tags, args.tag, "tag")
    elif args.habit:
        habit = pick(today_habits(client), args.habit, "habit")
    session = start_timer(client, tag=tag, habit=habit, name=args.name, minutes=args.minutes)
    print(f"Started {timer_title(session)}.", file=out)
    if args.watch:
        watch(client, session, out)


def cmd_status(client, args, out):
    session = active_timer(client)
    if args.json:
        print_json({"session": session}, out)
    elif session is None:
        print("No timer is running.", file=out)
    elif args.watch:
        watch(client, session, out)
    else:
        print_lines([(timer_line(session), "accent")], args, out)


def transition(action, verb):
    def command(client, args, out):
        session = require_active_timer(client)
        session = change_timer(client, session, action)
        if action == "finish":
            print(f"Saved {clock(session['duration_seconds'])} for {timer_title(session)}.", file=out)
        else:
            print(f"{verb} {timer_title(session)} at {clock(session['elapsed_seconds'])}.", file=out)
    return command


def cmd_discard(client, args, out):
    session = require_active_timer(client)
    if not args.yes:
        if not sys.stdin.isatty():
            raise CLIError("Discarding deletes the timer. Re-run with --yes to confirm.")
        answer = input(f"Delete {timer_title(session)} ({clock(session['elapsed_seconds'])}) without saving? [y/N] ")
        if answer.strip().lower() not in ("y", "yes"):
            print("Kept the timer.", file=out)
            return
    change_timer(client, session, "discard")
    print(f"Discarded {timer_title(session)}.", file=out)


def habit_mark(habit):
    today = habit["today"]
    if today["frozen"]:
        return "❄"
    if today["completed"]:
        return "✓"
    return "·" if today["scheduled"] else " "


def habit_line(habit):
    today = habit["today"]
    mark = habit_mark(habit)
    label = f"{habit['emoji']} {habit['name']}".strip()
    if habit["habit_type"] == "numeric":
        unit = f" {habit['unit']}" if habit["unit"] else ""
        label += f"  {number(today['value'])} / {number(habit['target_value'])}{unit}"
    if not today["scheduled"]:
        label += "  (not scheduled today)"
    return f"{mark} {label}"


def cmd_habits(client, args, out):
    habits = today_habits(client)
    if args.json:
        print_json({"habits": habits}, out)
        return
    if not habits:
        print("No active habits.", file=out)
    for habit in habits:
        print(habit_line(habit), file=out)


def set_today(client, habit, *, completed=None, value=None):
    """Write today's absolute state (retries never double-count) and mirror it locally."""
    if habit["habit_type"] == "binary":
        payload = client.call("PUT", f"habits/{habit['id']}/today/", {"completed": completed})
    else:
        payload = client.call("PUT", f"habits/{habit['id']}/today/numeric/", {"value": str(value)})
        habit["today"]["value"] = payload["value"]
    habit["today"]["completed"] = payload["completed"]
    if hasattr(client, "habits"):
        with contextlib.suppress(Exception):
            update_prompt_cache(client, habits=client.habits)


def numeric_value(habit, raw):
    current = Decimal(habit["today"]["value"] or "0")
    try:
        if raw is None:
            new = current + Decimal(habit.get("quick_step") or "1")
        elif raw[0] in "+-":
            new = current + Decimal(raw)
        else:
            new = Decimal(raw)
    except InvalidOperation as error:
        raise CLIError(f'"{raw}" is not a number. Use 5, +2 or -1.') from error
    return max(Decimal("0"), new)


def cmd_log(client, args, out):
    habit = pick(today_habits(client), args.habit, "habit")
    if habit["habit_type"] == "binary":
        if args.value is not None:
            raise CLIError(f"{habit['name']} is a done/not-done habit; leave out the value.")
        set_today(client, habit, completed=True)
    else:
        set_today(client, habit, value=numeric_value(habit, args.value))
    print(habit_line(habit), file=out)


def cmd_undo(client, args, out):
    habit = pick(today_habits(client), args.habit, "habit")
    set_today(client, habit, completed=False, value=Decimal("0"))
    print(f"Cleared today's log for {habit['name']}.", file=out)


PALETTES = {
    "dark": {"normal": ("EFE6DA", 223), "secondary": ("A08C78", 137),
             "accent": ("F0913A", 214), "gold": ("E9B949", 179),
             "partial": ("B8692A", 130), "missed": ("7A6552", 95),
             "frozen": ("9CC0D3", 152), "warning": ("E3826A", 173),
             "rest": ("6FC7B4", 79), "key_bg": ("3A2C20", 237)},
    "light": {"normal": ("2A1D12", 235), "secondary": ("6F5A47", 58),
              "accent": ("A84E0C", 130), "gold": ("7F5700", 94),
              "partial": ("E39D52", 179), "missed": ("9C8874", 138),
              "frozen": ("2C6A8A", 24), "warning": ("A63E26", 124),
              "rest": ("17705F", 29), "key_bg": ("D7D7AF", 188)},
}
DAY_STYLES = {"d": "gold", "p": "partial", "m": "missed", "f": "frozen",
              "o": "secondary", "-": "accent"}


def theme_name():
    theme = os.environ.get("MOMENTUM_THEME")
    if theme in PALETTES:
        return theme
    return "light" if os.environ.get("COLORFGBG", "").split(";")[-1] in ("7", "15") else "dark"


def use_ascii(out=None):
    if os.environ.get("MOMENTUM_ASCII") == "1":
        return True
    try:
        "■".encode(getattr(out or sys.stdout, "encoding", None) or "utf-8")
        return False
    except (UnicodeError, LookupError):
        return True


class StyledText(str):
    """A plain string with optional (cell offset, text, style) drawing spans."""

    def __new__(cls, parts):
        parts = [(clip(text, 10000), style) for text, style in parts]
        obj = super().__new__(cls, "".join(text for text, _ in parts))
        obj.spans = []
        offset = 0
        for text, style in parts:
            obj.spans.extend((offset + x, fragment, color) for x, fragment, color in getattr(text, "spans", []))
            if style and text:
                obj.spans.append((offset, text, style))
            offset += display_width(text)
        return obj


def day_glyph(code, *, ascii=False, monochrome=False):
    glyphs = dict(zip("dpmfo-", "#+o*.o")) if ascii else dict(zip("dpmfo-", "■■□❄·□"))
    # The prescribed colour glyph for partial is also a square. Give partial
    # its own mark when colour cannot distinguish it from done.
    if monochrome and not ascii:
        glyphs["p"] = "+"
    return glyphs.get(code, " ")


def history_strip(habit, *, ascii=False, monochrome=False, days=14):
    return StyledText([(day_glyph(code, ascii=ascii, monochrome=monochrome), DAY_STYLES.get(code))
                       for code in (habit.get("recent_days") or "")[-days:]])


def history_counts(habit):
    history = (habit.get("recent_days") or "")[-112:]
    return history.count("d"), sum(code in "dpm" for code in history), history.count("f")


def eligible_habits(habits):
    return [h for h in habits if h["today"]["completed"] or
            (h["today"]["scheduled"] and not h["today"]["frozen"])]


def today_counts(habits):
    eligible = eligible_habits(habits)
    return sum(bool(h["today"]["completed"]) for h in eligible), len(eligible)


def today_mark(habit, *, ascii=False):
    today = habit["today"]
    if today["completed"]:
        return ("#" if ascii else "✓"), "gold"
    if today["frozen"]:
        return ("*" if ascii else "❄"), "frozen"
    if not today["scheduled"]:
        return ("." if ascii else "·"), "secondary"
    if Decimal(today.get("value") or "0"):
        return "+", "partial"
    return ("o" if ascii else "○"), "accent"


def grid_lines(habit, today, *, ascii=False, monochrome=False):
    """The 112 local dates occupy 17 Monday-aligned week columns."""
    if isinstance(today, datetime):
        today = today.date()
    first = today - timedelta(days=111)
    monday = first - timedelta(days=first.weekday())
    history = (habit.get("recent_days") or "")[-112:].rjust(112)
    done, eligible, frozen = history_counts(habit)
    sep = " | " if ascii else " · "
    heading = sep.join([habit["name"], "last 16 weeks", f"{done} of {eligible} days", f"{frozen} frozen"])
    labels = list(" " * 39)
    months = ("Jan", "Feb", "Mar", "Apr", "May", "Jun", "Jul", "Aug", "Sep", "Oct", "Nov", "Dec")
    for offset in range(112):
        day = first + timedelta(days=offset)
        if day.day == 1:
            column = 5 + (day - monday).days // 7 * 2
            for index, char in enumerate(months[day.month - 1]):
                if column + index < len(labels):
                    labels[column + index] = char
    lines = [(heading, "title"), ("".join(labels), "secondary")]
    for weekday, label in enumerate(("Mon", "", "Wed", "", "Fri", "", "Sun")):
        parts = [(f" {label:3} ", "secondary")]
        for week in range(17):
            day = monday + timedelta(days=week * 7 + weekday)
            code = history[(day - first).days] if first <= day <= today else " "
            parts.append((day_glyph(code, ascii=ascii, monochrome=monochrome) + " ", DAY_STYLES.get(code)))
        lines.append((StyledText(parts), "normal"))
    return lines


def ansi_enabled(out, color="auto"):
    if color == "never" or "NO_COLOR" in os.environ:
        return False
    return color == "always" or (out.isatty() and os.environ.get("TERM") != "dumb")


def ansi_style(style):
    palette = PALETTES[theme_name()]
    if style == "tab_active":
        return "\033[1;4m" + ansi_style("accent")
    hex_color, index = palette.get(style, palette["normal"])
    if style.startswith("group_"):
        indexes = GROUP_LIGHT_INDEXES if theme_name() == "light" else GROUP_INDEXES
        index = indexes.get(style[6:], 103)
        level = index - 16
        components = (level // 36, level // 6 % 6, level % 6)
        hex_color = "".join(f"{(0, 95, 135, 175, 215, 255)[c]:02x}" for c in components)
    if os.environ.get("COLORTERM", "").lower() in ("truecolor", "24bit"):
        rgb = ";".join(str(int(hex_color[i:i + 2], 16)) for i in (0, 2, 4))
        return f"\033[38;2;{rgb}m"
    return f"\033[38;5;{index}m"


def print_lines(lines, args, out):
    colored = ansi_enabled(out, getattr(args, "color", "auto"))
    for line, style in lines:
        line = clip(line, 10000)  # sanitize control characters from user names
        if use_ascii(out):
            line = ascii_line(line)
        if colored:
            # Spans use display-cell offsets, including wide habit names.
            parts, cursor = [], 0
            for offset, text, span_style in getattr(line, "spans", []):
                parts.append(ansi_style(style) + cell_slice(line, cursor, offset))
                parts.append(ansi_style(span_style) + text)
                cursor = offset + display_width(text)
            parts.append(ansi_style(style) + cell_slice(line, cursor, display_width(line)))
            line = "".join(parts) + "\033[0m"
        print(line, file=out)


def print_json(payload, out):
    print(json.dumps(payload, ensure_ascii=True, sort_keys=True), file=out)


def cmd_today(client, args, out):
    habits = today_habits(client)
    done, total = today_counts(habits)
    if args.json:
        print_json({"done": done, "total": total, "habits": habits}, out)
        return
    eligible = eligible_habits(habits)
    ascii = use_ascii(out)
    dots = ("#" * done + "o" * (total - done)) if ascii else ("●" * done + "○" * (total - done))
    lines = [(f" {datetime.now().strftime('%a %d %b')} · {done} of {total} done  {dots}", "title")]
    lines += habit_rows(eligible, 99, ascii=ascii, monochrome=not ansi_enabled(out, args.color))
    excluded = [h for h in habits if h not in eligible]
    if excluded:
        lines.append(("   + " + " · ".join(f"{h['name']} ({habit_detail(h)})" for h in excluded), "secondary"))
    print_lines(lines, args, out)


def cmd_grid(client, args, out):
    habit = pick(today_habits(client), args.habit, "habit")
    if args.json:
        print_json({"habit": habit}, out)
    else:
        print_lines(grid_lines(habit, datetime.now().date(), ascii=use_ascii(out),
                               monochrome=not ansi_enabled(out, args.color)), args, out)


def fetch_year(client, year):
    """Dashboard pages are explicit reads, never part of the regular poll."""
    result, habits, page = None, [], 1
    while True:
        payload = client.call("GET", "dashboard/", query={"year": year, "page": page, "page_size": 20})
        result = result or dict(payload)
        habits.extend(payload["habits"])
        if not payload["pagination"]["has_next"]:
            break
        page += 1
    result["habits"] = habits
    result["streaks"] = ({str(h["id"]): h.get("streak", 0) for h in today_habits(client)}
                         if year == datetime.now().date().year else {})
    return result


def scheduled_on(habit, day):
    # Habit.weekdays_on starts with daily scheduling before the first rule.
    history = habit.get("schedule_history")
    weekdays = list(range(1, 8)) if history is not None else habit.get("scheduled_weekdays", list(range(1, 8)))
    for rule in history or []:
        if rule["effective_from"] > day.isoformat():
            break
        weekdays = rule["weekdays"]
    return day.isoweekday() in weekdays


def year_states(habit, year, today):
    entries = {e["date"]: e for e in habit["entries"]}
    frozen = set(habit["frozen_dates"])
    states, day = {}, date(year, 1, 1)
    while day.year == year:
        key = day.isoformat()
        entry = entries.get(key) or {}
        if day > today:
            code = " "
        elif entry.get("completed"):
            code = "d"
        elif key < habit["start_date"]:
            code = "o"
        elif Decimal(entry.get("value") or "0"):
            code = "p"
        elif key in frozen:
            code = "f"
        elif not scheduled_on(habit, day):
            code = "o"
        else:
            code = "-" if day == today else "m"
        states[day] = code
        if day == date(year, 12, 31):
            break
        day += timedelta(days=1)
    return states


def year_stats(habit, states):
    best = run = 0
    months = []
    for code in states.values():
        if code == "d":
            run += 1
            best = max(best, run)
        elif code not in ("f", "o", " "):
            run = 0
    for month in range(1, 13):
        dates = [(d, s) for d, s in states.items() if d.month == month]
        done = sum(s == "d" for _, s in dates)
        frozen = set(habit["frozen_dates"])
        eligible = sum(s == "d" or (s != " " and d.isoformat() >= habit["start_date"]
                                   and scheduled_on(habit, d) and d.isoformat() not in frozen) for d, s in dates)
        months.append({"month": month, "done": done, "eligible": eligible,
                       "rate": round(100 * done / eligible) if eligible else 0})
    # The server's year_summary is authoritative for eligibility (including
    # completed off-schedule days and historical schedule changes).
    summary = habit["year_summary"]
    done, eligible = summary["completed_days"], summary["eligible_days"]
    return {"done": done, "eligible": eligible, "rate": round(100 * done / eligible) if eligible else 0,
            "best_run": best, "frozen": list(states.values()).count("f"), "months": months}


def half_year_lines(states, year, half, *, ascii=False, monochrome=False):
    first, last = date(year, half * 6 + 1, 1), date(year, half * 6 + 6, 30 if half == 0 else 31)
    monday = first - timedelta(days=first.weekday())
    weeks = (last - monday).days // 7 + 1
    labels = list(" " * (4 + weeks * 2 + 2))
    for month in range(first.month, last.month + 1):
        start = date(year, month, 1)
        pos = 4 + (start - monday).days // 7 * 2
        labels[pos:pos + 3] = list(start.strftime("%b"))
    rows = [("".join(labels).rstrip(), "secondary")]
    for weekday in range(7):
        parts = [(date(2026, 11, 16 + weekday).strftime("%a") + " ", "secondary")]
        for week in range(weeks):
            day = monday + timedelta(days=week * 7 + weekday)
            code = states.get(day, " ") if first <= day <= last else " "
            glyph = day_glyph(code, ascii=ascii, monochrome=monochrome)
            parts.append((glyph, DAY_STYLES.get(code)))
            if week < weeks - 1:
                parts.append((" ", None))
        rows.append((StyledText(parts), "normal"))
    return rows


def year_stat_lines(stats, streak=None, *, ascii=False):
    lines = [(f" {stats['done']} of {stats['eligible']} eligible days", "title"),
             (f" {stats['rate']}% completion rate", "gold")]
    if streak is not None:
        lines.append((f" Streak {streak}d", "gold"))
    lines += [(f" Best run {stats['best_run']}d", "normal"), (f" Frozen {stats['frozen']}", "frozen"), ("", "normal")]
    for month in stats["months"]:
        if not month["eligible"]:
            continue  # months that haven't started (or had nothing scheduled)
        label = date(2000, month["month"], 1).strftime("%b")
        bar = progress_bar(month["done"], max(1, month["eligible"]), 10, ascii=ascii)
        lines.append((f" {label} {bar} {month['rate']:3}%", "secondary"))
    return lines


def year_lines(habit, payload, today, *, width=100, ascii=False, monochrome=False):
    year = payload["year"]
    states = year_states(habit, year, today)
    stats = year_stats(habit, states)
    streak = payload.get("streaks", {}).get(str(habit["id"])) if year == today.year else None
    halves = [0, 1] if width >= 60 else [(today.month - 1) // 6]
    grids = []
    for half in halves:
        if grids:
            grids.append(("", "normal"))
        grids += half_year_lines(states, year, half, ascii=ascii, monochrome=monochrome)
    if width >= 96:
        panel = year_stat_lines(stats, streak, ascii=ascii)
        lines = []
        for index in range(max(len(grids), len(panel))):
            left = grids[index][0] if index < len(grids) else ""
            right, style = panel[index] if index < len(panel) else ("", "normal")
            lines.append((StyledText([(left, None), (" " * max(1, 61 - display_width(left)), None), (right, style)]), "normal"))
        return lines
    summary = f" {stats['done']}/{stats['eligible']} done · {stats['rate']}%"
    detail = (f" Streak {streak} · " if streak is not None else " ") + f"best {stats['best_run']} · frozen {stats['frozen']}"
    return grids + [(summary, "gold"), (detail, "secondary")]


def cmd_year(client, args, out):
    year = args.year if args.year is not None else datetime.now().year
    payload = fetch_year(client, year)
    habit = pick(payload["habits"], args.habit, "habit")
    today = datetime.now().date()
    stats = year_stats(habit, year_states(habit, year, today))
    if args.json:
        print_json({"year": year, "habit": habit, "stats": stats,
                    "streak": payload["streaks"].get(str(habit["id"]))}, out)
    else:
        print_lines([(f"{habit['name']} · {year}", "title")] +
                    year_lines(habit, payload, today, ascii=use_ascii(out), monochrome=not ansi_enabled(out, args.color)), args, out)


def focus_history(client, today, days):
    sessions = []
    cutoff = today - timedelta(days=days - 1)
    for page in range(1, 21):
        payload = client.call("GET", "focus/sessions/", query={"status": "completed", "page_size": 100, "page": page})
        older = False
        for session in payload["sessions"]:
            ended = parse_time(session["ended_at"]).astimezone().date()
            if ended < cutoff:
                older = True
                break
            if ended <= today:
                sessions.append(session)
        if older or not payload["pagination"]["has_next"]:
            return sessions, False
    return sessions, True


def focus_summary(sessions, today, days=7, *, timer=None, elapsed=0):
    first = today - timedelta(days=days - 1)
    before = first - timedelta(days=days)
    daily = {first + timedelta(days=i): 0 for i in range(days)}
    tags, previous = {}, 0
    values = [(s, s["duration_seconds"], parse_time(s["ended_at"]).astimezone().date()) for s in sessions]
    if timer:
        values.append((timer, elapsed, today))
    for session, seconds, day in values:
        if before <= day < first:
            previous += seconds
        elif day in daily:
            daily[day] += seconds
            association = session["association"]
            name = association["name"] if association["kind"] != "none" else "No tag"
            tags[name] = tags.get(name, 0) + seconds
    total = sum(daily.values())
    return {"days": days, "total_seconds": total, "previous_seconds": previous, "delta_seconds": total - previous,
            "daily": [{"date": d.isoformat(), "seconds": n} for d, n in daily.items()],
            "tags": [{"name": name, "seconds": seconds, "percent": round(100 * seconds / total) if total else 0}
                     for name, seconds in sorted(tags.items(), key=lambda pair: (-pair[1], pair[0]))]}


def short_duration(seconds):
    minutes = max(0, int(seconds)) // 60
    hours, minutes = divmod(minutes, 60)
    return f"{hours}h{minutes:02}" if hours else f"{minutes}m"


def focus_buckets(summary):
    days = summary["daily"]
    if summary["days"] == 7:
        return [(date.fromisoformat(d["date"]).strftime("%a"), d["seconds"], i == 6) for i, d in enumerate(days)]
    buckets = {}
    for item in days:
        day = date.fromisoformat(item["date"])
        start = day - timedelta(days=day.weekday()) if summary["days"] == 30 else day.replace(day=1)
        buckets[start] = buckets.get(start, 0) + item["seconds"]
    latest = max(buckets)
    return [(d.strftime("%d%b" if summary["days"] == 30 else "%b"), seconds, d == latest) for d, seconds in buckets.items()]


def focus_chart(summary, width, *, rows=8, ascii=False):
    buckets = focus_buckets(summary)
    # Seven five-cell bars still fit at 40 columns by shedding their gaps.
    # Longer windows pan to the latest buckets if even gapless bars won't fit.
    gap = 3 if len(buckets) * 8 - 3 <= width else 1 if len(buckets) * 6 - 1 <= width else 0
    buckets = buckets[-max(1, (width + gap) // (5 + gap)):]
    maximum = max(1, max(seconds for _, seconds, _ in buckets))
    average = sum(item["seconds"] for item in summary["daily"]) / len(focus_buckets(summary))
    avg_row = min(rows - 1, rows - 1 - int(average / maximum * (rows - 1)))
    lines = [(StyledText([(clip(short_duration(n), 5).center(5) + " " * gap, "accent" if current else "secondary")
                         for _, n, current in buckets]), "normal")]
    for row in range(rows):
        parts = []
        for _, seconds, current in buckets:
            eighths = round(seconds / maximum * rows * 8)
            level = max(0, min(8, eighths - (rows - row - 1) * 8))
            glyph = ("#" if ascii else "▁▂▃▄▅▆▇█"[level - 1]) if level else ("-" if row == avg_row else " ")
            # The dashed average line runs through empty space only, never through a bar.
            cell = glyph * 5
            parts.append((cell + ("-" if row == avg_row else " ") * gap, "accent" if current else "secondary"))
        lines.append((StyledText(parts), "normal"))
    lines.append((StyledText([(name.center(5) + " " * gap, "accent" if current else "secondary")
                              for name, _, current in buckets]), "normal"))
    lines.append((f" avg {short_duration(average)} per {'day' if summary['days'] == 7 else 'week' if summary['days'] == 30 else 'month'}", "secondary"))
    return lines


def write_focus_csv(sessions, out):
    writer = csv.writer(out)
    writer.writerow(("start", "end", "seconds", "tag_or_habit", "name", "status"))
    for session in sessions:
        association = session["association"]
        writer.writerow((session["started_at"], session["ended_at"], session["duration_seconds"],
                         association["name"] if association["kind"] != "none" else "", session["name"], session["status"]))


def export_focus(sessions, output, out=None):
    if output is None:
        write_focus_csv(sessions, out or sys.stdout)
        return
    # A new file avoids following symlinks or silently replacing another export.
    try:
        descriptor = os.open(os.path.expanduser(output), os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
        with os.fdopen(descriptor, "w", encoding="utf-8", newline="") as handle:
            os.fchmod(handle.fileno(), 0o600)
            write_focus_csv(sessions, handle)
    except OSError as error:
        raise CLIError(f"Could not export to {output}: {error}") from error


def positive_days(raw):
    value = int(raw)
    if value < 1 or value > 36500:
        raise argparse.ArgumentTypeError("Choose 1 to 36500 days.")
    return value


def cmd_export(client, args, out):
    sessions, capped = focus_history(client, datetime.now().date(), args.days)
    export_focus(sessions, args.output, out)
    if capped:
        print("Export capped at 20 pages (2000 sessions).", file=sys.stderr)


def cmd_week(client, args, out):
    today = datetime.now().date()
    sessions, capped = focus_history(client, today, 14)
    timer = active_timer(client)
    summary = focus_summary(sessions, today, timer=timer, elapsed=timer["elapsed_seconds"] if timer else 0)
    if args.json:
        print_json(dict(summary, capped=capped), out)
    else:
        delta = summary["delta_seconds"]
        lines = [(f"LAST 7 DAYS {short_duration(summary['total_seconds'])} focused · {'▲' if delta >= 0 else '▼'} {short_duration(abs(delta))} vs the 7 days before", "title")]
        lines += focus_chart(summary, 100, ascii=use_ascii(out)) + [("BY TAG", "title")]
        lines += [(f" {t['name']}  {progress_bar(t['seconds'], max(1, summary['total_seconds']), 24, ascii=use_ascii(out))}  {short_duration(t['seconds'])}  {t['percent']}%", "normal") for t in summary["tags"]]
        if capped:
            lines.append(("History capped at 20 pages (2000 sessions).", "warning"))
        print_lines(lines, args, out)


# Nearest xterm colours to the existing Kairos identities in static/css/kairos.css.
# Light green/teal and coral reserve adjacent choices to avoid collisions with
# another group and the Momentum orange (130).
GROUP_INDEXES = {"blue": 111, "purple": 183, "green": 115, "rose": 211, "amber": 180,
                 "teal": 116, "indigo": 147, "coral": 216, "olive": 150, "slate": 146}
GROUP_LIGHT_INDEXES = {"blue": 25, "purple": 97, "green": 29, "rose": 131, "amber": 94,
                       "teal": 23, "indigo": 61, "coral": 95, "olive": 58, "slate": 60}


def task_sections(payload):
    day = date.fromisoformat(payload["day"])
    tomorrow = (day + timedelta(days=1)).isoformat()
    sections = {"TODAY": [], "TOMORROW": [], "LATER": []}
    for task in payload["tasks"]:
        if task["state"] == "done":
            completed = parse_time(task["completed_at"])
            if completed and completed.astimezone().date() == day:
                sections["TODAY"].append(task)
        elif task["state"] == "open":
            planned = task["planned_for"]
            section = "TODAY" if planned and planned <= payload["day"] else "TOMORROW" if planned == tomorrow else "LATER"
            sections[section].append(task)
    for tasks in sections.values():
        tasks.sort(key=lambda t: (t["state"] == "done", t["created_at"], t["id"]))
    return sections


def change_task(client, task, action, **fields):
    return client.call("POST", f"kairos/{task['id']}/", dict(fields, action=action, version=task["version"]))


def add_task(client, title, destination="today", *, identity=None):
    task = client.call("POST", "kairos/", {"id": identity or str(uuid.uuid4()), "title": title})
    # CaptureSerializer creates an unplanned task. Planning is a versioned change.
    return task if destination == "later" else change_task(client, task, destination)


def cmd_tasks(client, args, out):
    payload = client.call("GET", "kairos/")
    if args.json:
        print_json(payload, out)
        return
    groups = {g["id"]: g for g in payload["groups"]}
    lines = []
    for section, tasks in task_sections(payload).items():
        lines.append((section, "title"))
        for task in tasks:
            group = groups.get(task.get("group_id"), {})
            mark = "✓" if task["state"] == "done" else "○"
            reminder = parse_time(task.get("remind_at"))
            detail = (" · " + group["name"]) if group else ""
            detail += (" · " + reminder.astimezone().strftime("%d %b %H:%M")) if reminder else ""
            lines.append((f" {mark} {task['title']}{detail}", "secondary" if task["state"] == "done" else "normal"))
    print_lines(lines, args, out)


def cmd_task(client, args, out):
    if args.task_command == "add":
        try:
            task = add_task(client, args.title, "tomorrow" if args.tomorrow else "later" if args.later else "today")
        except APIError as error:
            if error.status == 409:
                client.call("GET", "kairos/")
            raise
        print(f"Added {task['title']}.", file=out)
    else:
        payload = client.call("GET", "kairos/")
        tasks = [dict(t, name=t["title"]) for t in payload["tasks"] if t["state"] == "open"]
        task = pick(tasks, args.query, "task")
        try:
            change_task(client, task, "done")
        except APIError as error:
            if error.status == 409:
                client.call("GET", "kairos/")
            raise
        print(f"Done {task['title']}.", file=out)


_MISSING = object()
TIMER_CACHE_KEYS = ("id", "name", "status", "association", "elapsed_seconds", "target_duration_seconds")


def clear_prompt_cache(store):
    with contextlib.suppress(OSError):
        (store.directory / "prompt-cache.json").unlink()


def load_prompt_cache(client):
    try:
        saved = client.store.load()
        data = json.loads((client.store.directory / "prompt-cache.json").read_text())
        if (data.get("base_url") == client.base_url and data.get("session_id") == saved.get("session_id")
                and data.get("date") == datetime.now().date().isoformat()):
            return data
    except (OSError, ValueError, CLIError, AttributeError):
        pass
    return {}


def update_prompt_cache(client, *, timer=_MISSING, habits=None):
    store = client.store
    store.directory.mkdir(mode=0o700, parents=True, exist_ok=True)
    # Separate nonblocking cache lock prevents lost updates between commands.
    with open(store.directory / "prompt-cache.lock", "a") as lock:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            return
        data = load_prompt_cache(client)
        now = time.time()
        if timer is not _MISSING:
            data["timer"] = {key: timer[key] for key in TIMER_CACHE_KEYS if key in timer} if timer else None
            data["timer_fetched_at"] = now
        if habits is not None:
            data["done"], data["total"] = today_counts(habits)
            data["habits_fetched_at"] = now
        data.update(base_url=client.base_url, session_id=store.load().get("session_id"),
                    date=datetime.now().date().isoformat())
        data["fetched_at"] = min(data.get("timer_fetched_at", 0), data.get("habits_fetched_at", 0))
        path = None
        try:
            with tempfile.NamedTemporaryFile(mode="w", dir=store.directory, prefix=".prompt-", delete=False) as handle:
                path = Path(handle.name)
                os.fchmod(handle.fileno(), 0o600)
                json.dump(data, handle)
            os.replace(path, store.directory / "prompt-cache.json")
        finally:
            if path is not None:
                with contextlib.suppress(OSError):
                    path.unlink()


def prompt_payload(cache):
    session = dict(cache["timer"]) if cache.get("timer") else None
    if session and session["status"] == "running":
        session["elapsed_seconds"] += max(0, int(time.time() - cache["timer_fetched_at"]))
        if session.get("target_duration_seconds"):
            session["elapsed_seconds"] = min(session["elapsed_seconds"], session["target_duration_seconds"])
    return {"session": session, "done": cache.get("done", 0), "total": cache.get("total", 0)}


def print_prompt(cache, args, out):
    if not cache:
        return
    payload = prompt_payload(cache)
    if args.json:
        print_json(payload, out)
        return
    session = payload["session"]
    mark = ("*" if use_ascii(out) else "●") if session and session["status"] == "running" else ("||" if use_ascii(out) else "❚❚")
    timer = f"{mark} {timer_title(session)}" if session else ""
    elapsed = clock(session["elapsed_seconds"]) if session else ""
    default = "{timer} {elapsed} · {done}/{total}" if session else "{done}/{total}"
    text = (args.format or default).format(timer=timer, elapsed=elapsed, done=payload["done"], total=payload["total"])
    text = clip(text, 10000)
    if args.tmux:
        style = "accent" if session else "gold"
        tmux_color = args.color != "never" and "NO_COLOR" not in os.environ
        text = ascii_line(text) if use_ascii(out) else text
        text = text.replace("#", "##")
        if tmux_color:
            text = f"#[fg=colour{PALETTES[theme_name()][style][1]}]{text}#[default]"
        print(text, file=out)
    else:
        print_lines([(text, "accent" if session else "gold")], args, out)


def cmd_prompt(client, args, out):
    cache = {}
    try:
        client._require_session(client.store.load())
        cache = load_prompt_cache(client)
        if time.time() - cache.get("fetched_at", 0) > args.max_age:
            # Own the session lock for the entire refresh; nested token refresh
            # uses this same lock. Never wait behind another shell command.
            with client.store.locked(blocking=False) as acquired:
                if acquired:
                    deadline = time.monotonic() + 2
                    original = client.transport

                    def short_transport(method, url, headers, body):
                        remaining = deadline - time.monotonic()
                        if remaining <= 0:
                            raise CLIError("Prompt refresh timed out.")
                        if url.endswith(API_PREFIX + "auth/refresh/"):
                            # The server spends the old refresh token as soon as it
                            # answers; abandoning a slow reply would sign this
                            # terminal out, so token rotation gets the usual timeout.
                            return original(method, url, headers, body)
                        if original is urllib_transport:
                            return urllib_transport(method, url, headers, body, timeout=remaining)
                        return original(method, url, headers, body)

                    client.transport = short_transport
                    try:
                        active_timer(client)
                        today_habits(client)
                    finally:
                        client.transport = original
        client._require_session(client.store.load())
        cache = load_prompt_cache(client) or cache
    except Exception:
        # A locally revoked session must not expose an old account's status.
        try:
            client._require_session(client.store.load())
            cache = load_prompt_cache(client) or cache
        except Exception:
            return
    try:
        print_prompt(cache, args, out)
    except Exception:
        # Invalid custom formats still get the ordinary cached status.
        args.format = None
        with contextlib.suppress(Exception):
            print_prompt(cache, args, out)


def notify_desktop(text, *, enabled=None):
    enabled = os.environ.get("MOMENTUM_NOTIFY") != "0" if enabled is None else enabled
    if not enabled or sys.platform != "darwin":
        return
    script = ('on run argv', 'display notification (item 1 of argv) with title "Momentum"', 'end run')
    command = ["osascript"]
    for line in script:
        command += ["-e", line]
    with contextlib.suppress(Exception):
        subprocess.run([*command, text], capture_output=True, timeout=2, check=False)


def notify_done(session, *, enabled=None):
    text = f"Time's up · {timer_title(session)} · {clock(session['target_duration_seconds'])}"
    notify_desktop(text, enabled=enabled)


def completed_today(client, today):
    sessions, page = [], 1
    while True:
        payload = client.call("GET", "focus/sessions/", query={"status": "completed", "page_size": 100, "page": page})
        older = False
        for session in payload["sessions"]:
            ended = parse_time(session["ended_at"]).astimezone().date()
            if ended < today:
                older = True
                break
            if ended == today:
                sessions.append(session)
        if older or not payload["pagination"]["has_next"]:
            return sessions
        page += 1


@dataclass
class UIState:
    """Plain presentation data; monotonic timestamps keep the local clock steady."""

    timer: dict | None = None
    status: str = ""
    status_error: bool = False
    now: float = 0
    timer_fetched_at: float = 0
    date: datetime = field(default_factory=lambda: datetime.now().astimezone())
    overlay: str | None = None
    tags: list = field(default_factory=list)
    filter_text: str = ""
    picker_selection: int = 0
    pending_tag: dict | None = None
    minutes: str = ""
    pending_discard: dict | None = None
    discard_elapsed: int = 0
    ascii: bool = field(default_factory=use_ascii)
    completed_sessions: list = field(default_factory=list)
    completed_date: date | None = None
    focus_break: dict | None = None
    notify: bool = field(default_factory=lambda: os.environ.get("MOMENTUM_NOTIFY") != "0")


class UIApp:
    def __init__(self, client, *, color="auto"):
        self.client = client
        self.color = color
        self.state = UIState()
        self.last_refresh = -UI_POLL_SECONDS
        self.quit = False
        self.notified = set()

    def feedback(self, message, *, error=False):
        self.state.status = message
        self.state.status_error = error

    def set_timer(self, timer):
        state = self.state
        state.timer = timer
        state.timer_fetched_at = state.now = time.monotonic()
        if timer:
            state.focus_break = None

    def refresh(self, message=None):
        """Keep the last good data on failure and throttle even failed polls."""
        state = self.state
        errors = []
        try:
            self.set_timer(active_timer(self.client))
        except CLIError as error:
            errors.append(str(error))
        today = datetime.now().astimezone().date()
        try:
            state.completed_sessions = completed_today(self.client, today)
            state.completed_date = today
        except CLIError as error:
            errors.append(str(error))
        self.last_refresh = state.now = time.monotonic()
        state.date = datetime.now().astimezone()
        if errors:
            self.feedback(" · ".join(dict.fromkeys(errors)), error=True)
        elif message is not None or state.status_error:
            self.feedback(message or "")

    def check_done(self):
        state = self.state
        timer = state.timer
        if (timer and timer.get("target_duration_seconds") and
                ui_elapsed(state) >= timer["target_duration_seconds"] and timer["id"] not in self.notified):
            self.notified.add(timer["id"])
            notify_done(timer, enabled=state.notify)
            return True
        rest = state.focus_break
        if rest and not rest["notified"] and break_elapsed(state) >= rest["seconds"]:
            rest["notified"] = True
            if state.notify:
                notify_desktop(f"Break over · round {rest['next_round']} of 4 is next", enabled=True)
                return True
        return False

    def begin_focus_break(self, saved):
        state = self.state
        saved_round = focus_round(state)
        self.set_timer(None)
        state.focus_break = {
            "started": state.now, "seconds": break_minutes(saved_round) * 60,
            "saved_round": saved_round, "next_round": saved_round % 4 + 1,
            "association": {key: saved["association"][key] for key in ("kind", "id", "name")},
            "name": saved["name"], "target_seconds": saved.get("target_duration_seconds"),
            "notified": False,
        }
        if state.completed_date != state.date.date():
            state.completed_date = state.date.date()
            state.completed_sessions = []
        state.completed_sessions.append(saved)
        self.feedback(f"Saved {focus_title(saved, default='Untitled timer')}")

    def start_focus_round(self):
        rest = self.state.focus_break
        association = rest["association"]
        target = rest["target_seconds"]
        session = start_timer(self.client,
                              tag=association if association["kind"] == "tag" else None,
                              habit=association if association["kind"] == "habit" else None,
                              name=rest["name"] or None, minutes=target / 60 if target else None)
        self.set_timer(session)
        title = focus_title(session, default="Untitled timer")
        self.feedback(f"Started round {rest['next_round']} · {title}")


def display_width(text):
    """Terminal cells, including wide emoji/CJK and zero-width combining marks."""
    return sum(
        0 if unicodedata.category(char) in ("Mn", "Me", "Cf", "Cc", "Cs")
        else 2 if unicodedata.east_asian_width(char) in ("W", "F") else 1
        for char in text
    )


def clip(text, width):
    """A safe single line, truncated by cells rather than Python character count."""
    source = text
    text = "".join(" " if unicodedata.category(c) in ("Cc", "Cs") else c for c in str(text))
    if width <= 0:
        return ""
    if display_width(text) <= width:
        return source if text == source else text
    result = ""
    used = 0
    for char in text:
        cells = display_width(char)
        if used + cells > width - 1:
            break
        result += char
        used += cells
    result += "…"
    if getattr(source, "spans", None):
        styled = str.__new__(StyledText, result)
        styled.spans = [(offset, cell_slice(fragment, 0, max(0, display_width(result) - 1 - offset)), style)
                        for offset, fragment, style in source.spans if offset < display_width(result) - 1]
        return styled
    return result


def cell_slice(text, start, end):
    result, offset = "", 0
    for char in text:
        size = display_width(char)
        if (size == 0 and result and start < offset <= end) or (size and start <= offset < end and offset + size <= end):
            result += char
        offset += size
    return result


def progress_bar(value, target, width=8, *, ascii=False):
    fraction = min(1, max(0, float(value or 0) / float(target))) if target else 0
    filled = int(fraction * width)
    return ("#" if ascii else "█") * filled + ("." if ascii else "░") * (width - filled)


def ui_elapsed(state):
    if not state.timer:
        return 0
    elapsed = state.timer["elapsed_seconds"]
    if state.timer["status"] == "running":
        elapsed += max(0, int(state.now - state.timer_fetched_at))
    target = state.timer.get("target_duration_seconds")
    return min(elapsed, target) if target else elapsed


def tag_choices(state):
    choices = [None] + state.tags
    query = fold(state.filter_text)
    return [tag for tag in choices if query in fold(tag["name"] if tag else "No tag")]


def habit_detail(habit):
    parts = []
    if habit["habit_type"] == "numeric":
        unit = f" {habit['unit']}" if habit["unit"] else ""
        parts.append(f"{number(habit['today']['value'])} / {number(habit['target_value'])}{unit}")
    if habit["today"]["frozen"]:
        parts.append("frozen today")
    elif not habit["today"]["scheduled"]:
        parts.append("not today")
    elif habit["habit_type"] != "numeric":
        parts.append("done" if habit["today"]["completed"] else "to do")
    return " · ".join(parts)


def habit_layout(habits, width, *, ascii=False):
    labels = [clip(f"{h['emoji']} {h['name']}".strip(), 10000) for h in habits]
    details = [habit_detail(h) for h in habits]
    if ascii:
        labels = [ascii_line(label) for label in labels]
        details = [ascii_line(detail) for detail in details]
    strip_width = 16 if width >= 74 else 0
    bar_width = 10 if width >= 55 else 0
    streak_width = 7 if width >= 48 else 0
    fixed = 4 + strip_width + bar_width + streak_width
    detail_width = min(max(map(display_width, details), default=5), max(0, width - fixed - 8))
    name_width = max(1, min(max(map(display_width, labels), default=8), width - detail_width - fixed - 2))
    if strip_width:
        name_width = max(name_width, min(20, max(1, width - detail_width - fixed - 2)))
    return labels, details, name_width, detail_width, strip_width, bar_width, streak_width


def habit_rows(habits, width, *, ascii=False, monochrome=False):
    labels, details, name_width, detail_width, strip_width, bar_width, streak_width = habit_layout(habits, width, ascii=ascii)
    lines = []
    for habit, label, detail in zip(habits, labels, details):
        name = clip(label, name_width)
        mark, mark_style = today_mark(habit, ascii=ascii)
        parts = [(" ", "accent"), (mark + " ", mark_style), (name, None),
                 (" " * (name_width - display_width(name) + 2), None)]
        if strip_width:
            strip = history_strip(habit, ascii=ascii, monochrome=monochrome)
            parts += [(strip, None), (" " * (16 - display_width(strip)), None)]
        if streak_width:
            streak = habit.get("streak") or 0
            parts.append(((f"{streak}d" if streak else "-" if ascii else "–").rjust(5) + "  ", "gold" if streak >= 7 else "secondary"))
        detail = clip(detail, detail_width)
        parts.append((detail, mark_style))
        if bar_width and habit["habit_type"] == "numeric":
            parts.append((" " * (detail_width - display_width(detail) + 2) +
                          progress_bar(habit["today"]["value"], habit["target_value"], ascii=ascii), mark_style))
        style = "secondary" if habit["today"]["frozen"] or not habit["today"]["scheduled"] else "normal"
        lines.append((StyledText(parts), style))
    return lines


PIXEL_FONT = {
    "0": ("###", "#.#", "#.#", "#.#", "###"),
    "1": (".#.", "##.", ".#.", ".#.", "###"),
    "2": ("###", "..#", "###", "#..", "###"),
    "3": ("###", "..#", ".##", "..#", "###"),
    "4": ("#.#", "#.#", "###", "..#", "..#"),
    "5": ("###", "#..", "###", "..#", "###"),
    "6": ("###", "#..", "###", "#.#", "###"),
    "7": ("###", "..#", "..#", "..#", "..#"),
    "8": ("###", "#.#", "###", "#.#", "###"),
    "9": ("###", "#.#", "###", "..#", "###"),
    ":": (".", "#", ".", "#", "."),
}


def big_clock(text, width, height, *, ascii=False):
    pixels = [".".join(PIXEL_FONT[char][row] for char in text) for row in range(5)]
    for horizontal, vertical in ((10, 5), (8, 4), (6, 3), (4, 2), (2, 1)):
        if len(pixels[0]) * horizontal <= width and 5 * vertical <= height:
            rows = []
            for row in pixels:
                line = "".join(("#" if ascii else "█") * horizontal if pixel == "#" else " " * horizontal for pixel in row)
                rows.extend([line] * vertical)
            return rows
    return [text]


def focus_round(state):
    rounds_done = len(state.completed_sessions) if state.completed_date == state.date.date() else 0
    return rounds_done % 4 + 1


def break_minutes(round_number):
    return 15 if round_number == 4 else 5


def break_elapsed(state):
    rest = state.focus_break
    return min(rest["seconds"], max(0, int(state.now - rest["started"])))


def ascii_line(line, *, timer_ui=False):
    table = str.maketrans({"·": ".", "─": "-", "↑": "^", "↓": "v", "⏎": "Enter",
                           "−": "-", "±": "+/-", "…": "~", "●": "*", "❚": "|",
                           "○": "o", "◉": "@", "✓": "x", "⇥": "Tab", "←": "<", "→": ">",
                           "▲": "^", "▼": "v", "›": ">"})
    if timer_ui:
        table.update(str.maketrans({"■": "#", "━": "=", "█": "#", "▌": "|", "│": "|",
                                    "╭": "+", "╮": "+", "╰": "+", "╯": "+"}))
    convert = lambda text: str(text).translate(table).encode("ascii", "replace").decode("ascii")
    if not getattr(line, "spans", None):
        return convert(line)
    parts, cursor = [], 0
    for offset, fragment, style in line.spans:
        parts.append((convert(cell_slice(line, cursor, offset)), None))
        parts.append((convert(fragment), style))
        cursor = offset + display_width(fragment)
    parts.append((convert(cell_slice(line, cursor, display_width(line))), None))
    return StyledText(parts)


HELP_LINES = (
    ("t", "start"),
    ("space/p", "pause/resume"),
    ("s", "save and start a break"),
    ("d", "discard / end break"),
    ("n", "notifications on/off ({notify})"),
    ("r", "refresh"),
    ("q/Ctrl-C", "quit, timer keeps running"),
)


def focus_title(timer, *, default=""):
    association = timer["association"]
    tag = association["name"] if association["kind"] != "none" else None
    return " · ".join(part for part in (tag, timer["name"]) if part) or default


def focus_totals(state):
    sessions = state.completed_sessions if state.completed_date == state.date.date() else []
    return sum(session["duration_seconds"] for session in sessions) + ui_elapsed(state), len(sessions) + bool(state.timer)


def ui_text(state, line, width):
    if state.ascii:
        return ascii_line(clip(ascii_line(line, timer_ui=True), width), timer_ui=True)
    return clip(line, width)


def centered(state, line, width, style="normal"):
    line = ui_text(state, line, width)
    padding = " " * ((width - display_width(line)) // 2)
    return StyledText([(padding, None), (line, None)]), style


def timer_header(state, width, boxed):
    date_text = state.date.strftime("%a %-d %b")
    title = [("■", "accent"), (" Momentum", "normal_bold")]
    if boxed and display_width(date_text) + 17 <= width:
        padding = " " * (width - display_width(date_text) - 14)
        middle = [("│ ", "secondary"), *title, (padding + date_text + " │", "secondary")]
        return [("╭" + "─" * (width - 2) + "╮", "secondary"),
                (StyledText(middle), "normal"), ("╰" + "─" * (width - 2) + "╯", "secondary")]
    return [(StyledText(title + [(" · " + date_text, "secondary")]), "normal")]


def timer_footer(state, width):
    overlay, timer, rest = state.overlay, state.timer, state.focus_break
    if overlay == "tags":
        hints = [("↑↓", "choose"), ("⏎", "next"), ("esc", "cancel")]
    elif overlay == "minutes":
        hints = [("digits", ""), ("⏎", "start"), ("esc", "cancel")]
    elif overlay == "discard":
        hints = [("y", "discard"), ("n", "keep")]
    elif overlay == "help":
        hints = [("any key", "closes")]
    else:
        if rest:
            hints = [("space", f"start round {rest['next_round']}"), ("d", "end break")]
        elif timer:
            hints = [("space", "pause" if timer["status"] == "running" else "resume"),
                     ("s", "save"), ("d", "discard")]
        else:
            hints = [("t", "start")]
        hints += [("?", "keys"), ("q", "quit")]

    def footer(compact=False):
        # Narrow windows tighten the spacing and the space key's name; labels
        # never change, so every key always reads the same.
        gap = "  " if compact else "   "
        parts = []
        for key, label in hints:
            if parts:
                parts.append((gap, None))
            if compact and key == "space":
                key = "spc" if state.ascii else "␣"
            parts += [(key, "normal_bold"), (" " + label if label else "", "secondary")]
        line = StyledText(parts)
        return ascii_line(line, timer_ui=True) if state.ascii else line

    line = footer()
    if display_width(line) > width:
        hints = [hint for hint in hints if hint[0] != "?"]
        line = footer()
    if display_width(line) > width:
        line = footer(compact=True)
    while len(hints) > 1 and display_width(line) > width:
        # Keep the first action and the exit hint when there is no room.
        hints.pop(-2 if len(hints) > 2 else -1)
        line = footer(compact=True)
    return line, "normal"


def spaced_lines(groups, height):
    """Distribute spare rows between groups in proportion to their gap weights."""
    gaps = height - sum(len(lines) for _, lines in groups)
    weight = sum(weight for weight, _ in groups)
    rows = []
    for units, lines in groups:
        padding = (gaps * units + weight // 2) // weight if weight else 0
        rows.extend([("", "normal")] * padding)
        rows.extend(lines)
        gaps, weight = gaps - padding, weight - units
    return rows


def timer_rounds(number, on_break):
    parts = []
    for index in range(1, 5):
        if index < number or (index == number and on_break):
            parts.append(("●", "gold"))
        elif index == number:
            parts.append(("◉", "accent"))
        else:
            parts.append(("○", "secondary"))
        if index < 4:
            parts.append((" ", None))
    return StyledText(parts + [(f"   round {number} of 4", "secondary")])


def timer_clock_lines(state, width, height, footer):
    timer, rest = state.timer, state.focus_break
    idle = not timer and not rest
    elapsed, target = 0, None
    if rest:
        elapsed, target = break_elapsed(state), rest["seconds"]
        label = "Break over" if elapsed >= target else "Break"
        status = f"● {label} · next: round {rest['next_round']} of 4"
        tone = "rest"
    elif timer:
        elapsed, target = ui_elapsed(state), timer.get("target_duration_seconds")
        title = focus_title(timer)
        suffix = " · " + title if title else ""
        if target and elapsed >= target:
            status, tone = "● Time's up" + suffix, "gold"
        elif timer["status"] == "paused":
            status, tone = "❚❚ Paused" + suffix, "secondary"
        else:
            status = StyledText([("●", "accent"), (" " + (title or "Running"), "normal_bold")])
            tone = "accent"
    else:
        status, tone = "No timer running", "secondary"

    total, count = focus_totals(state)
    hours, minutes = divmod(max(0, total) // 60, 60)
    duration = f"{hours}h {minutes}m" if hours else f"{minutes}m"
    today = StyledText([("Today  ", "secondary"), (duration, "normal_bold"),
                        (f" focused · {count} session{'' if count == 1 else 's'}", "secondary")])
    today_lines = [centered(state, today, width)]
    feedback = [centered(state, state.status, width, "warning" if state.status_error else "secondary")] if state.status else []
    status_lines = [centered(state, status, width, "normal" if tone == "accent" else tone)]
    round_lines = [] if idle else [centered(state, timer_rounds(rest["saved_round"] if rest else focus_round(state), bool(rest)), width)]
    progress = []
    if target:
        if elapsed >= target and not rest:
            progress = [centered(state, "Time's up · s saves", width, "gold")]
        else:
            remaining = f"{clock(target - elapsed).removeprefix('0')} left"
            bar_width = min(56, max(0, width - display_width(remaining) - 2))
            done = elapsed * bar_width // target
            bar = StyledText([("━" * done, tone), ("─" * (bar_width - done), "secondary"),
                              (("  " if bar_width else "") + remaining, "secondary")])
            progress = [centered(state, bar, width)]

    clock_text = clock(target - elapsed if rest else elapsed)
    clock_tone = "secondary" if timer and timer["status"] == "paused" else tone
    header = timer_header(state, width, boxed=True)
    fixed = len(header) + len(progress) + len(round_lines) + len(today_lines) + len(feedback) + 2
    # Retain the smallest pixel clock through the compact layout, shedding
    # decoration first. A narrow window may already require the one-line clock.
    minimum = len(big_clock(clock_text, width, 5))
    if height - fixed < minimum:
        compact = timer_header(state, width, boxed=False)
        fixed -= len(header) - len(compact)
        header = compact
    for optional in (today_lines, round_lines):
        if height - fixed < minimum:
            fixed -= len(optional)
            optional.clear()
    for optional in (progress, feedback, header):
        if height - fixed < 1:
            fixed -= len(optional)
            optional.clear()

    clock_lines = []
    if height > fixed:
        available = height - fixed
        spacing = min(4, max(0, available - minimum)) if height >= 20 else 0
        clock_lines = [centered(state, row, width, clock_tone)
                       for row in big_clock(clock_text, width, available - spacing)]

    if height < 3:
        return (status_lines + [footer])[-height:]
    groups = [(0, header)]
    if idle:
        groups += [(3, clock_lines), (2, status_lines)]
    else:
        groups += [(2, status_lines), (1, clock_lines), (1, progress + round_lines)]
    groups += [(1, today_lines + feedback), (1, [footer])]
    return spaced_lines(groups, height)


def prompt_lines(state, width, height, footer):
    overlay = state.overlay
    header = timer_header(state, width, boxed=True)
    if height < len(header) + 1 + {"tags": 3, "help": len(HELP_LINES)}.get(overlay, 2):
        header = timer_header(state, width, boxed=False) if height >= 3 else []
    feedback = [centered(state, state.status, width, "warning")] if state.status and state.status_error else []
    available = max(0, height - len(header) - len(feedback) - 1)
    if overlay == "tags":
        choices = tag_choices(state)
        count = max(0, available - 2 - (2 if available > 6 else 0))
        start = max(0, state.picker_selection - count + 1)
        inset = " " * max(0, (width - 48) // 2)
        field_width = max(0, width - len(inset) - 3)
        query = ui_text(state, state.filter_text, 10000)
        query = cell_slice(query, max(0, display_width(query) - field_width), display_width(query))
        body = [(inset + "Start a timer", "normal_bold"),
                (StyledText([(inset, None), ("› ", "accent"), (query + "▌", "normal")]), "normal")]
        for index, tag in enumerate(choices[start:start + count], start):
            selected = index == state.picker_selection
            body.append((inset + ("› " if selected else "  ") + (tag["name"] if tag else "No tag"),
                         "accent" if selected else "secondary"))
        if not choices and count:
            body.append((inset + "  No matching tags", "secondary"))
    elif overlay == "minutes":
        field = StyledText([("› ", "accent"), (state.minutes + "▌", "normal")])
        label = "Countdown minutes (⏎ for none)"
        line = StyledText([(label + " ", "normal"), (field, None)])
        if display_width(ui_text(state, line, 10000)) <= width:
            body = [centered(state, line, width)]
        else:
            body = [centered(state, label, width), centered(state, field, width)] if available >= 2 else [centered(state, field, width)]
    elif overlay == "discard":
        title = ui_text(state, focus_title(state.pending_discard, default="Untitled timer"), 10000)
        timing = f" ({clock(state.discard_elapsed)})"
        question = "without saving?"
        line = f"Discard {title}{timing} {question}"
        if display_width(line) <= width or available < 2:
            body = [centered(state, line, width, "warning")]
        else:
            title = ui_text(state, title, width - display_width("Discard " + timing))
            body = [centered(state, f"Discard {title}{timing}", width, "warning"),
                    centered(state, question, width, "warning")]
    else:
        # One centred block: keys right-aligned in a column, labels after it.
        entries = [(key, label.format(notify="on" if state.notify else "off")) for key, label in HELP_LINES]
        key_width = max(display_width(ui_text(state, key, 10000)) for key, _ in entries)
        block = max(key_width + 2 + display_width(ui_text(state, label, 10000)) for _, label in entries)
        inset = " " * max(0, (width - block) // 2)
        body = [(StyledText([(inset + " " * (key_width - display_width(ui_text(state, key, 10000))), None),
                             (key, "normal_bold"), ("  " + label, "secondary")]), "normal")
                for key, label in entries]
        if available < len(body):
            body = body[:max(0, available - 1)] + body[-1:]
    return spaced_lines([(0, header), (1, body[:available] + feedback[:height - len(header) - 1]),
                         (1, [footer])], height)


def render(state, width, height):
    """Build (text, style) rows without I/O, leaving the last column unused."""
    if width <= 1 or height <= 0:
        return []
    gutter = "  " if width >= 24 else ""
    width -= 1 + 2 * len(gutter)
    # The footer is left-aligned, so it may run into the right gutter.
    footer_width = width + len(gutter)
    footer = timer_footer(state, footer_width)
    rows = prompt_lines(state, width, height, footer) if state.overlay else timer_clock_lines(state, width, height, footer)
    return [(StyledText([(gutter, None), (ui_text(state, line, footer_width if row is footer else width), None)]), style)
            if line else (line, style)
            for row in rows for line, style in (row,)]


def handle_key(app, key):
    """Translate terminal keys and handle timer input."""
    state = app.state
    if isinstance(key, int):
        import curses

        key = {curses.KEY_UP: "UP", curses.KEY_DOWN: "DOWN", curses.KEY_ENTER: "ENTER",
               curses.KEY_BACKSPACE: "BACKSPACE", curses.KEY_RESIZE: "RESIZE"}.get(key, key)
    key = {"\n": "ENTER", "\r": "ENTER", "\x1b": "ESC", "\x7f": "BACKSPACE", "\b": "BACKSPACE"}.get(key, key)
    if key in ("RESIZE", -1):
        return
    if key == "\x03" or (key == "q" and state.overlay != "tags"):
        state.focus_break = None
        app.quit = True
        return
    if state.overlay == "help":
        state.overlay = None
        return
    if key == "ESC" and state.overlay in ("tags", "minutes"):
        state.overlay = None
        app.feedback("")
        return
    try:
        if state.overlay == "tags":
            choices = tag_choices(state)
            if key in ("UP", "DOWN"):
                delta = 1 if key == "DOWN" else -1
                state.picker_selection = min(max(0, state.picker_selection + delta), max(0, len(choices) - 1))
            elif key == "ENTER" and choices:
                state.pending_tag = choices[state.picker_selection]
                state.minutes = ""
                state.overlay = "minutes"
            elif key == "BACKSPACE" or (isinstance(key, str) and len(key) == 1 and key.isprintable()):
                state.filter_text = state.filter_text[:-1] if key == "BACKSPACE" else state.filter_text + key
                state.picker_selection = 0
            return
        if state.overlay == "minutes":
            if key == "BACKSPACE":
                state.minutes = state.minutes[:-1]
            elif key == "ENTER":
                session = start_timer(app.client, tag=state.pending_tag, minutes=int(state.minutes or "0"))
                app.set_timer(session)
                state.overlay = None
                app.feedback(f"Started {focus_title(session, default='Untitled timer')}")
            elif isinstance(key, str) and len(key) == 1 and key in "0123456789":
                state.minutes = (state.minutes + key)[:6]
            return
        if state.overlay == "discard":
            session = state.pending_discard
            state.pending_discard = state.overlay = None
            if key in ("y", "Y"):
                change_timer(app.client, session, "discard")
                if state.timer and state.timer["id"] == session["id"]:
                    app.set_timer(None)
                app.feedback(f"Discarded {focus_title(session, default='Untitled timer')}")
            else:
                app.feedback("Kept the timer")
            return
        if key == "?":
            state.overlay = "help"
        elif key == "n":
            state.notify = not state.notify
            app.feedback(f"Notifications {'on' if state.notify else 'off'}")
        elif key == "r":
            app.refresh("Refreshed")
        elif key == "t" and not state.focus_break:
            if not state.timer:
                app.set_timer(active_timer(app.client))
            if state.timer:
                app.feedback("Save (s) or discard (d) first")
            else:
                state.tags = focus_tags(app.client)
                state.filter_text, state.picker_selection = "", 0
                state.overlay = "tags"
                app.feedback("")
        elif state.focus_break:
            if key in (" ", "p"):
                app.start_focus_round()
            elif key == "d":
                state.focus_break = None
                app.feedback("Ended the break")
            elif key == "s":
                app.feedback("Breaks aren't saved")
        elif state.timer:
            session = state.timer
            if key == "d":
                state.pending_discard, state.discard_elapsed = session, ui_elapsed(state)
                state.overlay = "discard"
                app.feedback("")
            elif key == "s":
                app.begin_focus_break(change_timer(app.client, session, "finish"))
            elif key in (" ", "p"):
                action = "pause" if session["status"] == "running" else "resume"
                app.set_timer(change_timer(app.client, session, action))
                app.feedback(f"{action.title()}d {focus_title(session, default='Untitled timer')}")
    except CLIError as error:
        app.feedback(str(error), error=True)


def curses_ui(screen, app):
    """The thin terminal adapter: styles, safe drawing, and input."""
    import curses

    with contextlib.suppress(curses.error):
        curses.curs_set(0)
    screen.keypad(True)
    screen.timeout(1000)
    styles = {
        "normal": 0, "secondary": curses.A_DIM,
        "accent": curses.A_BOLD, "gold": curses.A_BOLD, "warning": curses.A_BOLD,
        "rest": curses.A_BOLD,
    }
    # Keep pair zero on the terminal's background, even without colour.
    with contextlib.suppress(curses.error):
        curses.use_default_colors()
    if app.color != "never" and "NO_COLOR" not in os.environ and curses.has_colors():
        with contextlib.suppress(curses.error):
            palette = PALETTES[theme_name()]
            basics = {
                "accent": curses.COLOR_YELLOW, "secondary": None, "gold": curses.COLOR_YELLOW,
                "warning": curses.COLOR_RED, "rest": curses.COLOR_CYAN, "normal": None,
            }
            for pair, (style, basic) in enumerate(basics.items(), 1):
                foreground = palette[style][1] if curses.COLORS >= 256 else basic
                if foreground is not None:
                    curses.init_pair(pair, foreground, -1)
                    styles[style] |= curses.color_pair(pair)
    styles["normal_bold"] = styles["normal"] | curses.A_BOLD
    app.refresh()
    while not app.quit:
        app.state.now = time.monotonic()
        app.state.date = datetime.now().astimezone()
        if app.state.now - app.last_refresh >= UI_POLL_SECONDS:
            app.refresh()
        if app.check_done():
            with contextlib.suppress(curses.error):
                curses.beep()
        height, width = screen.getmaxyx()
        screen.erase()
        for row, (line, style) in enumerate(render(app.state, width, height)):
            with contextlib.suppress(curses.error):
                screen.addstr(row, 0, line, styles[style])
                for column, fragment, span_style in getattr(line, "spans", []):
                    if fragment:
                        screen.addstr(row, column, fragment, styles[span_style])
        screen.refresh()
        try:
            key = screen.get_wch()
        except curses.error:  # timeout: redraw the local timer
            continue
        handle_key(app, key)


def curses_term_override(term, has_rep, ncurses_version, fallback_available):
    """Old ncurses repeats only a wide glyph's low byte when terminfo has rep."""
    if (term and term != "xterm-256color" and has_rep and fallback_available
            and (ncurses_version is None or tuple(ncurses_version[:2]) < (6, 1))):
        return "xterm-256color"
    return None


def prepare_curses_terminal(fd=-1):
    """Choose a safe process-local TERM before wrapper/initscr reads it."""
    import curses

    term = os.environ.get("TERM")
    version = getattr(curses, "ncurses_version", None)
    if os.environ.get("MOMENTUM_KEEP_TERM") == "1" or not curses_term_override(term, True, version, True):
        return
    try:
        curses.setupterm(term, fd)
        has_rep = bool(curses.tigetstr("rep"))
        if not has_rep:
            return
        # Python caches its first setupterm(), so inspect the fallback in a
        # fresh interpreter. initscr() will re-read our final TERM in this one.
        probe = subprocess.run(
            [sys.executable, "-c", "import curses, sys; curses.setupterm('xterm-256color'); "
             "sys.exit(bool(curses.tigetstr('rep')))"],
            stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
            timeout=2,
        )
        override = curses_term_override(term, has_rep, version, probe.returncode == 0)
        if override:
            os.environ["TERM"] = override
    except (curses.error, OSError, subprocess.SubprocessError):
        pass  # Compatibility detection must never prevent opening the UI.


def cmd_ui(client, args, out):
    if not sys.stdin.isatty() or not out.isatty():
        raise CLIError("The interactive view needs a terminal. Run: momentum --help")
    saved = client.store.load()
    if not saved.get("refresh_token") or saved.get("base_url") != client.base_url:
        print("Welcome to Momentum Grids in your terminal. Sign in once to get started.", file=out)
        cmd_login(client, argparse.Namespace(email=None, password_stdin=False, password=False), out)
    import curses

    out.flush()
    os.environ.setdefault("ESCDELAY", "25")  # Esc closes overlays without curses' 1 s wait
    prepare_curses_terminal()
    try:
        curses.wrapper(curses_ui, UIApp(client, color=args.color))
    except KeyboardInterrupt:
        pass
    except curses.error as error:
        raise CLIError(f"Could not open the interactive view: {error}") from error


def cmd_completion(client, args, out):
    parser = build_parser()
    commands = next(action.choices for action in parser._actions if isinstance(action, argparse._SubParsersAction))
    global_options = [option for action in parser._actions for option in action.option_strings]
    options = {name: sorted({option for action in command._actions for option in action.option_strings})
               for name, command in commands.items()}
    task_commands = next(action.choices for action in commands["task"]._actions if isinstance(action, argparse._SubParsersAction))
    options["task"] = sorted(set(options["task"] + list(task_commands) +
                                 [option for command in task_commands.values() for action in command._actions for option in action.option_strings]))
    names = " ".join(commands)
    if args.shell == "bash":
        lines = ["_momentum() {", '  local cur="${COMP_WORDS[COMP_CWORD]}" cmd="" word choices',
                 '  for word in "${COMP_WORDS[@]:1:COMP_CWORD-1}"; do',
                 f'    case " {names} " in *" $word "*) cmd="$word"; break;; esac', '  done',
                 '  case "${COMP_WORDS[COMP_CWORD-1]}" in',
                 '    --color) COMPREPLY=( $(compgen -W "auto always never" -- "$cur") ); return;;',
                 '    completion) COMPREPLY=( $(compgen -W "zsh bash fish" -- "$cur") ); return;;',
                 '  esac', '  case "$cmd" in']
        lines += [f'    {name}) choices="{" ".join(flags)}";;' for name, flags in options.items()]
        lines += [f'    *) choices="{names} {" ".join(global_options)}";;', '  esac',
                  '  COMPREPLY=( $(compgen -W "$choices" -- "$cur") )', '}', 'complete -F _momentum momentum']
    elif args.shell == "zsh":
        lines = ['#compdef momentum', '_momentum() {', '  local command="" word',
                 '  for word in ${words[2,-1]}; do', f'    case " {names} " in *" $word "*) command="$word"; break;; esac',
                 '  done', '  if [[ ${words[CURRENT-1]} == --color ]]; then',
                 "    _values 'color' auto always never; return", '  fi',
                 '  if [[ $command == completion && ${words[CURRENT]} != -* ]]; then',
                 "    _values 'shell' zsh bash fish; return", '  fi', '  case $command in']
        lines += [f"    {name}) _values 'option' {' '.join(chr(39) + flag + chr(39) for flag in flags)};;" for name, flags in options.items()]
        lines += [f"    *) _values 'command' {names} {' '.join(chr(39) + flag + chr(39) for flag in global_options)};;", '  esac', '}', 'compdef _momentum momentum']
    else:
        lines = ['complete -c momentum -f', f"complete -c momentum -n '__fish_use_subcommand' -a '{names}'"]
        for name, flags in options.items():
            for flag in flags:
                if not flag.startswith("-"):
                    lines.append(f"complete -c momentum -n '__fish_seen_subcommand_from {name}' -a '{flag}'")
                    continue
                flag_option = ("-l " + flag[2:]) if flag.startswith("--") else ("-s " + flag[1:])
                values = " -x -a 'auto always never'" if flag == "--color" else ""
                lines.append(f"complete -c momentum -n '__fish_seen_subcommand_from {name}' {flag_option}{values}")
        lines += ["complete -c momentum -l color -x -a 'auto always never'",
                  "complete -c momentum -l version",
                  "complete -c momentum -n '__fish_seen_subcommand_from completion' -a 'zsh bash fish'"]
    print("\n".join(lines), file=out)


def build_parser():
    parser = argparse.ArgumentParser(
        prog="momentum",
        description="Momentum Grids focus timers and habit logs from the terminal.",
        epilog=GET_STARTED,
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    parser.add_argument("--version", action="version", version=f"momentum {VERSION}")
    parser.add_argument("--color", choices=("auto", "always", "never"), default="auto", help="terminal colour (default: auto)")
    parser.set_defaults(handler=cmd_ui)
    commands = parser.add_subparsers(dest="command", metavar="command")

    commands.add_parser(
        "ui", help="open the interactive focus timer",
        description="Open the interactive focus timer.",
    ).set_defaults(handler=cmd_ui)

    login = commands.add_parser("login", help="sign in once (approve in your browser)")
    login.add_argument("--password", action="store_true", help="use email and password instead of the browser")
    login.add_argument("--email", help="account email for password sign-in (prompted if left out)")
    login.add_argument("--password-stdin", action="store_true", help="read the password from stdin")
    login.set_defaults(handler=cmd_login)

    logout = commands.add_parser("logout", help="sign this terminal out; timers keep running")
    logout.set_defaults(handler=cmd_logout)

    tags = commands.add_parser("tags", help="list focus tags")
    tags.add_argument("--all", action="store_true", help="include archived tags")
    tags.set_defaults(handler=cmd_tags)

    start = commands.add_parser("start", help="start a timer")
    start.add_argument("tag", nargs="?", help="tag name; a unique prefix or part is enough")
    start.add_argument("--habit", help="track the timer against a habit instead of a tag")
    start.add_argument("--new-tag", action="store_true", help="create the tag first")
    start.add_argument("-m", "--minutes", type=float, help="countdown length in minutes")
    start.add_argument("-n", "--name", help="what you are working on")
    start.add_argument("-w", "--watch", action="store_true", help="show a live clock (Ctrl-C to leave)")
    start.set_defaults(handler=cmd_start)

    status = commands.add_parser("status", help="show the active timer")
    status.add_argument("-w", "--watch", action="store_true", help="show a live clock (Ctrl-C to leave)")
    status.set_defaults(handler=cmd_status)

    for name, action, verb, help_text in (
        ("pause", "pause", "Paused", "pause the active timer"),
        ("resume", "resume", "Resumed", "resume the paused timer"),
        ("stop", "finish", "Saved", "finish and save the active timer"),
    ):
        commands.add_parser(name, help=help_text).set_defaults(handler=transition(action, verb))

    discard = commands.add_parser("discard", help="delete the active timer without saving")
    discard.add_argument("-y", "--yes", action="store_true", help="skip the confirmation")
    discard.set_defaults(handler=cmd_discard)

    habits = commands.add_parser("habits", help="list today's habits")
    habits.set_defaults(handler=cmd_habits)

    log = commands.add_parser("log", help="log a habit for today")
    log.add_argument("habit", help="habit name (a unique prefix or part) or id")
    log.add_argument("value", nargs="?", help="numeric habits: +2 / -1 to adjust, 5 to set; default adds one step")
    log.set_defaults(handler=cmd_log)

    undo = commands.add_parser("undo", help="clear today's log for a habit")
    undo.add_argument("habit", help="habit name (a unique prefix or part) or id")
    undo.set_defaults(handler=cmd_undo)

    today = commands.add_parser("today", help="today's habits, history and completion summary")
    today.set_defaults(handler=cmd_today)
    grid = commands.add_parser("grid", help="show a habit's last 16 weeks")
    grid.add_argument("habit", help="habit name (a unique prefix or part) or id")
    grid.set_defaults(handler=cmd_grid)
    year = commands.add_parser("year", help="show a habit's year grid and stats")
    year.add_argument("habit", help="habit name or id")
    year.add_argument("--year", type=int, help="calendar year (default: current)")
    year.set_defaults(handler=cmd_year)
    week = commands.add_parser("week", help="last seven days of focus, bars and tags")
    week.set_defaults(handler=cmd_week)
    export = commands.add_parser("export", help="export completed focus sessions as CSV")
    export.add_argument("--days", type=positive_days, default=7)
    export.add_argument("--output", help="create a private CSV file (default: stdout)")
    export.set_defaults(handler=cmd_export)
    tasks = commands.add_parser("tasks", help="list Kairos tasks by planned day")
    tasks.set_defaults(handler=cmd_tasks)
    task = commands.add_parser("task", help="add or complete a Kairos task")
    task_commands = task.add_subparsers(dest="task_command", required=True)
    add = task_commands.add_parser("add", help="capture and plan a task")
    add.add_argument("title")
    destination = add.add_mutually_exclusive_group()
    destination.add_argument("--tomorrow", action="store_true")
    destination.add_argument("--later", action="store_true")
    add.set_defaults(handler=cmd_task)
    done = task_commands.add_parser("done", help="complete a task by title")
    done.add_argument("query")
    done.set_defaults(handler=cmd_task)
    prompt = commands.add_parser("prompt", help="cached one-line status for shells and tmux")
    prompt.add_argument("--max-age", type=float, default=60, help="refresh cache after this many seconds (default: 60)")
    prompt.add_argument("--format", help="template: {timer}, {elapsed}, {done}, {total}")
    prompt.add_argument("--tmux", action="store_true", help="emit tmux styles instead of ANSI")
    prompt.set_defaults(handler=cmd_prompt)
    completion = commands.add_parser("completion", help="print a shell completion script")
    completion.add_argument("shell", choices=("zsh", "bash", "fish"))
    completion.set_defaults(handler=cmd_completion)
    for command in commands.choices.values():
        command.add_argument("--color", choices=("auto", "always", "never"), default=argparse.SUPPRESS)
    for command in task_commands.choices.values():
        command.add_argument("--color", choices=("auto", "always", "never"), default=argparse.SUPPRESS)
    for command in (status, tags, habits, today, grid, prompt, year, week, tasks):
        command.add_argument("--json", action="store_true", help="print stable JSON without presentation styles")
    return parser


def main(argv=None, *, transport=urllib_transport, config_dir=None, out=None):
    out = out or sys.stdout
    args = build_parser().parse_args(argv)
    if args.command is None and (not sys.stdin.isatty() or not out.isatty()):
        print(GET_STARTED, file=out)
        return 0
    try:
        if args.command == "completion":
            args.handler(None, args, out)
            return 0
        client = Client(SessionStore(config_dir or default_config_dir()), transport=transport)
        args.handler(client, args, out)
    except CLIError as error:
        if args.command == "prompt":
            return 0
        print(f"momentum: {error}", file=sys.stderr)
        return 1
    except KeyboardInterrupt:
        if args.command == "prompt":
            return 0
        return 130
    except Exception:
        if args.command == "prompt":
            return 0
        raise
    return 0


if __name__ == "__main__":
    sys.exit(main())

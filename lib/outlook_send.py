"""Prepare one Outlook mail or calendar draft, or dispatch it when requested.

A default call leaves a field-verified draft open. Explicit send intent requires
native confirmation unless the app already submitted the exact mail. Both paths
retain suppression, the ten-item daily limit, duplicate checks and idle checks.
A local delivery latch prevents ambiguous effects from being
repeated. Successful delivery is confirmed against Sent Items or the calendar
before logging an activity. Diagnostics contain no addresses, subjects or bodies.

Attachments ride only on partner-submitted mail. They must be regular files under the configured
attachment root and within its size cap, and are sent by one AppleScript run that refuses a partial
set. The ledger records their sha256 inside the fingerprint, never their names.
"""
from __future__ import annotations

from contextlib import contextmanager
from dataclasses import dataclass, replace
from datetime import datetime, timezone
from enum import Enum
import fcntl
import ctypes
import hashlib
import json
import os
from pathlib import Path
import plistlib
import re
import subprocess
import stat
import sqlite3
import tempfile
import time
from typing import Callable, Protocol
from urllib.parse import quote
import uuid

from lib import outlook_ui as ui
from lib.outlook_settings import load_settings

OUT = Path('out/outlook-send')
LEDGER = 'ledger.jsonl'
NOT_DISPATCHED = ('aborted_before_dispatch', 'abort_cleanup_failed')
IDLE_SECONDS = 300
DUPLICATE_WINDOW = 24 * 3600
CLOCK_SKEW = 5
RECORD_REF = re.compile(r'^(?:[CL]-\d+|V-[A-Z0-9]+(?:-[A-Z0-9]+)*)$')
ADDRESS = re.compile(r"^[\w.+'-]+@[\w-]+(?:\.[\w-]+)+$")
BUNDLE = 'com.microsoft.Outlook'
FORM_WALK = 600
MENU_ROLES = ('AXMenuBar', 'AXMenuBarItem', 'AXMenu', 'AXMenuItem')
BODY_ROLE, BODY_LABEL = 'AXTextArea', 'Message body'


class State(Enum):
    DRAFT = 'draft'
    DONE = 'done'
    ACTIVITY_LOG_FAILED = 'activity_log_failed'
    PRESSED_UNCONFIRMED = 'pressed_unconfirmed'
    WINDOW_NOT_CLOSED = 'window_not_closed'
    DUPLICATE_KEY = 'duplicate_key'
    ALREADY_IN_MAILBOX = 'already_in_mailbox'
    FIELD_MISMATCH = 'field_mismatch'
    NOT_IDLE = 'not_idle'
    NOT_SUBMITTED = 'not_submitted'
    FAILED = 'failed'
    REFUSED = 'refused'

    @property
    def pressed(self) -> bool:
        return self in (State.DONE, State.ACTIVITY_LOG_FAILED, State.PRESSED_UNCONFIRMED, State.WINDOW_NOT_CLOSED)


@dataclass(frozen=True)
class Result:
    state: State
    reason: str
    mode: str | None = None
    logged: tuple[str, ...] = ()
    sent_item_id: str | None = None
    sent_at: str | None = None

    @property
    def ok(self) -> bool:
        return self.state in (State.DONE, State.DRAFT)

    def line(self, kind: str) -> str:
        logged = f' logged={",".join(self.logged)}' if self.logged else ''
        return f'outlook-{kind} {self.state.value} {self.reason} mode={self.mode or "-"}{logged}'


@dataclass(frozen=True)
class Attachment:
    path: Path
    sha256: str
    size: int


@dataclass(frozen=True)
class Mail:
    to: tuple[str, ...]
    cc: tuple[str, ...]
    bcc: tuple[str, ...]
    subject: str
    body: str
    attachments: tuple[Attachment, ...] = ()

    @property
    def recipients(self) -> tuple[str, ...]:
        return self.to + self.cc + self.bcc


class SendRoute(Enum):
    BACKGROUND = 'background'  # Accessibility click on the compose Send button.
    FOREGROUND = 'foreground'  # Draft > Send in the foreground compose window.
    SAVED_ITEM = 'saved-item'  # AppleScript send of the prepared outgoing message.


@dataclass(frozen=True)
class AttemptIdentity:
    attempt_id: str
    draft_id: str
    approved_revision: int
    mailbox_user_id: str


@dataclass(frozen=True)
class PreparedMail:
    item_id: str
    binding_id: str
    mailbox_user_id: str
    mail: Mail


@dataclass(frozen=True)
class ManagedTransport:
    """Prepare saves and reads back the draft, including ordered attachments and the Sent marker."""

    prepare: Callable[[Mail, AttemptIdentity], PreparedMail]
    submit: Callable[[PreparedMail], None]


class NotSubmitted(Exception):
    """A route verified that Outlook never submitted this attempt."""


@dataclass(frozen=True)
class ManagedDispatch:
    attempt: AttemptIdentity
    transport: ManagedTransport | None
    authorize: Callable[[PreparedMail], bool]


@dataclass(frozen=True)
class Event:
    subject: str
    start: datetime
    end: datetime
    location: str
    body: str
    attendees: tuple[str, ...]


@dataclass(frozen=True)
class SentRow:
    sender: str
    recipients: str | None
    subject: str
    sent_unix: int
    item_id: str | None = None
    body_fingerprint: str | None = None

    @property
    def sent_at(self) -> str:
        return datetime.fromtimestamp(self.sent_unix, timezone.utc).isoformat()


@dataclass(frozen=True)
class EventRow:
    subject: str
    start_unix: int


@dataclass(frozen=True)
class Snapshot:
    sent: tuple[SentRow, ...]
    events: tuple[EventRow, ...]


class Mailbox(Protocol):
    def snapshot(self) -> Snapshot: ...


class Form(Protocol):
    """One open compose or event window in Outlook."""

    def read(self) -> dict[str, str]: ...
    def discard(self) -> None: ...
    def press(self, *, approved_at: float | None = None) -> str: ...
    def closed(self) -> bool: ...


@dataclass
class Ports:
    open_form: Callable[[Mail | Event], Form]
    mailbox: Mailbox
    idle_seconds: Callable[[], float | None]
    carr: Callable[[str, dict], dict]
    now: Callable[[], float] = time.time
    sleep: Callable[[float], None] = time.sleep
    out: Path = OUT
    contacts: Callable[[], list[tuple[str, str, str]]] = lambda: []
    script_send: Callable[[Mail], str] | None = None
    close_seconds: float = 30
    confirm_seconds: float = 300
    poll_seconds: float = 20
    saved_item: ManagedTransport | None = None


class UiFailure(Exception):
    """The window did not show the shape this module relies on; the message is a short code."""


class UserActive(UiFailure):
    """Foreground fallback stopped before dispatch because input resumed."""


def _transport_failure(exc: Exception) -> UiFailure:
    digest = hashlib.sha256(str(exc).encode()).hexdigest()[:12]
    return UiFailure(f'transport_{type(exc).__name__}_{digest}')


def _run(command: list[str], **kwargs) -> subprocess.CompletedProcess:
    try:
        return subprocess.run(command, check=True, **kwargs)
    except (OSError, subprocess.SubprocessError) as exc:
        raise _transport_failure(exc) from None


def account() -> str:
    return load_settings().account


def _norm(text: str) -> str:
    return re.sub(r'\s+', ' ', text or '').strip().casefold()


def _addresses(values) -> tuple[str, ...]:
    if isinstance(values, str):
        values = [values]
    found = tuple(v.strip().lower() for v in values or () if v and v.strip())
    bad = [a for a in found if not ADDRESS.match(a)]
    if bad:
        raise ValueError('invalid address')
    return found


def fields(item: Mail | Event) -> dict[str, str]:
    """The exact text each form field must read back."""
    if isinstance(item, Mail):
        shown = {'to': '; '.join(item.to), 'cc': '; '.join(item.cc), 'bcc': '; '.join(item.bcc),
                 'subject': item.subject, 'body': item.body}
        if item.attachments:
            shown['attachments'] = ','.join(a.sha256 for a in item.attachments)
        return shown
    return {'subject': item.subject, 'start': item.start.isoformat(), 'end': item.end.isoformat(),
            'location': item.location, 'body': item.body, 'attendees': '; '.join(item.attendees)}


def fingerprint(item: Mail | Event) -> str:
    identity = (['send', account(), _norm(item.subject), sorted(item.recipients)] if isinstance(item, Mail)
                else ['event', account(), _norm(item.subject), int(item.start.timestamp())])
    if isinstance(item, Mail) and item.attachments:
        identity.append(sorted(a.sha256 for a in item.attachments))
    return hashlib.sha256(json.dumps(identity).encode()).hexdigest()


def _digest(path: Path) -> str:
    digest = hashlib.sha256()
    with open(path, 'rb') as handle:
        for block in iter(lambda: handle.read(1 << 20), b''):
            digest.update(block)
    return digest.hexdigest()


def attachments(paths) -> tuple[Attachment, ...]:
    """Regular files under the configured attachment root, within the size cap. Errors carry no path."""
    if not paths:
        return ()
    settings = load_settings()
    if settings.attachment_root is None or not settings.attachment_max_bytes:
        raise ValueError('attachment_settings_missing')
    try:
        root = settings.attachment_root.resolve(strict=True)
    except OSError:
        raise ValueError('attachment_root_missing') from None
    found = []
    for raw in paths:
        if not isinstance(raw, (str, Path)) or not Path(raw).is_absolute():
            raise ValueError('attachment_path_not_absolute')
        try:
            real = Path(raw).resolve(strict=True)
            info = real.stat()
        except OSError:
            raise ValueError('attachment_missing') from None
        if root not in real.parents:
            raise ValueError('attachment_outside_root')
        if not stat.S_ISREG(info.st_mode):
            raise ValueError('attachment_not_regular_file')
        try:
            digest = _digest(real)
        except OSError:
            raise ValueError('attachment_unreadable') from None
        found.append(Attachment(real, digest, info.st_size))
    if sum(a.size for a in found) > settings.attachment_max_bytes:
        raise ValueError('attachments_too_large')
    return tuple(found)


# ---- ledger ------------------------------------------------------------------

class Ledger:
    """Append-only 0600 JSONL of keys that reached the press. A key on it is never pressed again."""

    def __init__(self, path: Path):
        self.path = path

    def states(self, key: str) -> list[str]:
        try:
            lines = self.path.read_text().splitlines()
        except FileNotFoundError:
            return []
        return [row['state'] for row in map(json.loads, lines) if row.get('key') == key]

    def contains_item(self, print_: str, since: float) -> bool:
        if not self.path.exists():
            return False
        latest = {}
        for row in map(json.loads, self.path.read_text().splitlines()):
            latest[row['key']] = row
        return any(row.get('fingerprint') == print_ and row['at'] >= since
                   and row['state'] not in NOT_DISPATCHED for row in latest.values())

    def append(self, key: str, kind: str, state: str, print_: str, at: float,
               sent_item_id: str | None = None, attachments: tuple[Attachment, ...] = (),
               sent_at: str | None = None, body_status: str | None = None) -> None:
        row = {'key': key, 'kind': kind, 'state': state, 'fingerprint': print_,
               'at': int(at), 'sent_item_id': sent_item_id}
        if body_status:
            row['body_status'] = body_status
        if sent_at:
            row['sent_at'] = sent_at
        if attachments:
            row['attachments'] = {'count': len(attachments), 'sha256': [a.sha256 for a in attachments]}
        fd = os.open(self.path, os.O_WRONLY | os.O_CREAT | os.O_APPEND, 0o600)
        try:
            os.fchmod(fd, 0o600)
            os.write(fd, (json.dumps(row) + '\n').encode())
            os.fsync(fd)
        finally:
            os.close(fd)
        directory = os.open(self.path.parent, os.O_RDONLY)
        try:
            os.fsync(directory)
        finally:
            os.close(directory)


# ---- mailbox matching --------------------------------------------------------

def mail_in_mailbox(snapshot: Snapshot, mail: Mail, since: float) -> bool:
    """A message sent since `since` with this subject to any of these recipients.

    hxprobe sometimes leaves recipients empty or misreads them, so an unreadable
    recipient list counts as a match: a refused send is safe, a duplicate is not.
    A draft decodes with its first recipient as sender, so it never matches.
    """
    wanted = set(mail.recipients)
    for row in snapshot.sent:
        if row.sender.lower() != account() or row.sent_unix < since or _norm(row.subject) != _norm(mail.subject):
            continue
        listed = set(re.findall(r"[\w.+'-]+@[\w-]+(?:\.[\w-]+)+", (row.recipients or '').lower()))
        if not listed or listed & wanted:
            return True
    return False


def body_fingerprint(body: str) -> str:
    return hashlib.sha256(body.encode()).hexdigest()


def _mail_confirmation(snapshot: Snapshot, mail: Mail, since: float) -> tuple[str | None, str]:
    for row in snapshot.sent:
        listed = set(re.findall(r"[\w.+'-]+@[\w-]+(?:\.[\w-]+)+", (row.recipients or '').lower()))
        if (row.sender.lower() == account()
                and since <= row.sent_unix <= since + DUPLICATE_WINDOW + CLOCK_SKEW
                and row.subject == mail.subject
                and listed == set(mail.recipients) and row.item_id):
            if row.body_fingerprint is not None and row.body_fingerprint != body_fingerprint(mail.body):
                return row.item_id, 'body_mismatch'
            return row.item_id, 'body_verified' if row.body_fingerprint is not None else 'body_unverified'
    return None, 'not_in_mailbox_yet'


def confirmed_mail(snapshot: Snapshot, mail: Mail, since: float) -> str | None:
    """Require exact recipients and Sent Items identity."""
    return _mail_confirmation(snapshot, mail, since)[0]


def _sent_time(snapshot: Snapshot, item_id: str) -> str:
    row = next(r for r in snapshot.sent if r.item_id == item_id)
    return row.sent_at


def event_in_mailbox(snapshot: Snapshot, event: Event) -> bool:
    start = int(event.start.timestamp())
    return any(_norm(row.subject) == _norm(event.subject) and row.start_unix == start for row in snapshot.events)


def _in_mailbox(snapshot: Snapshot, item: Mail | Event, since: float) -> bool:
    return mail_in_mailbox(snapshot, item, since) if isinstance(item, Mail) else event_in_mailbox(snapshot, item)


# ---- one write ---------------------------------------------------------------

def _kind(item: Mail | Event) -> str:
    return 'send' if isinstance(item, Mail) else 'event'


def _confirm_dispatch(item: Mail | Event) -> bool:
    try:
        shown = fields(item)
        text = (f'Account: {account()}\nTo: {shown.get("to", shown.get("attendees", ""))}\n'
                f'Cc: {shown.get("cc", "")}\nBcc: {shown.get("bcc", "")}\nSubject: {item.subject}')
        if isinstance(item, Event):
            text += f'\nStart: {shown["start"]}\nEnd: {shown["end"]}\nLocation: {item.location}'
        script = (f'set answer to display dialog {json.dumps(text, ensure_ascii=False)} '
                  'with title "Confirm Outlook send" buttons {"Cancel", "Send"} '
                  'default button "Cancel" cancel button "Cancel" giving up after 120\n'
                  'return (not (gave up of answer)) and (button returned of answer is "Send")')
        reply = _run(['osascript', '-'], input=script, capture_output=True, text=True, timeout=125)
        return reply.stdout.strip() == 'true'
    except (UiFailure, OSError, ValueError):
        return False


@contextmanager
def sender_lock(out: Path):
    out.mkdir(parents=True, exist_ok=True)
    os.chmod(out, 0o700)
    with open(out / 'lock', 'a') as lock:
        os.chmod(out / 'lock', 0o600)
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError:
            yield False
        else:
            yield True


def _write_transport(item: Mail | Event, key: str, ports: Ports, record: str | None = None,
                     *, send_requested: bool = False, submitted: bool = False) -> Result:
    """Send one mail or save one event, at most once per key and per mailbox match."""
    if not isinstance(key, str) or not key.strip():
        raise ValueError('idempotency_key is required')
    if isinstance(item, Mail) and item.attachments and not submitted:
        return Result(State.REFUSED, 'attachments_require_submission')
    with sender_lock(ports.out) as locked:
        if not locked:
            return Result(State.FAILED, 'another_write_running')
        result = _write(item, key, ports, Ledger(ports.out / LEDGER), send_requested, submitted)
    if result.state is State.DONE and not submitted:
        result = replace(result, logged=_log_matches(item, key, record, ports, result.sent_item_id))
        if 'log_failed' in result.logged:
            result = replace(result, state=State.ACTIVITY_LOG_FAILED, reason='confirmed_in_mailbox:log_failed')
    return result


def reconcile_submitted(draft, *, ports: Ports) -> Result:
    """Read Sent evidence only. Missing ledger can never enter dispatch."""
    from lib.outlook_outbox import managed_path
    with sender_lock(ports.out) as locked:
        if not locked:
            return Result(State.PRESSED_UNCONFIRMED, 'another_write_running')
        if managed_path(ports.out, draft.key).exists():
            return Result(State.PRESSED_UNCONFIRMED, 'managed_revision')
        ledger = Ledger(ports.out / LEDGER)
        if not ledger.states(draft.key):
            return Result(State.PRESSED_UNCONFIRMED, 'reconciliation_ledger_missing')
        return _reconcile(draft.mail, draft.key, ports, ledger)


def _reconcile(item: Mail, key: str, ports: Ports, ledger: Ledger) -> Result:
    rows = [r for r in map(json.loads, ledger.path.read_text().splitlines()) if r.get('key') == key]
    done = next((r for r in reversed(rows) if r['state'] == State.DONE.value and r.get('sent_item_id')), None)
    if done and done.get('sent_at'):
        return Result(State.DONE, done.get('body_status', 'confirmed_in_mailbox'), sent_item_id=done['sent_item_id'], sent_at=done['sent_at'])
    if rows[-1]['state'] in NOT_DISPATCHED:
        return Result(State.FAILED, rows[-1]['state'])
    body_status = 'not_in_mailbox_yet'
    try:
        snapshot = ports.mailbox.snapshot()
        item_id, body_status = _mail_confirmation(snapshot, item, min(r['at'] for r in rows) - CLOCK_SKEW)
    except Exception:
        item_id = None
    if item_id:
        sent_at = _sent_time(snapshot, item_id)
        ledger.append(key, 'send', State.DONE.value, fingerprint(item), ports.now(), item_id, sent_at=sent_at, body_status=body_status)
        return Result(State.DONE, body_status, sent_item_id=item_id, sent_at=sent_at)
    if done:
        return Result(State.PRESSED_UNCONFIRMED, 'sent_time_unavailable')
    if ports.now() - min(r['at'] for r in rows) >= DUPLICATE_WINDOW:
        return Result(State.FAILED, f'unconfirmed_after_{DUPLICATE_WINDOW}')
    return Result(State.PRESSED_UNCONFIRMED, 'previous_attempt_unconfirmed')


def _write(item: Mail | Event, key: str, ports: Ports, ledger: Ledger, send_requested: bool,
           submitted: bool = False) -> Result:
    from lib.outlook_outbox import managed_path
    if submitted and managed_path(ports.out, key).exists():
        return Result(State.REFUSED, 'managed_revision')
    if submitted and isinstance(item, Mail) and ledger.states(key):
        return _reconcile(item, key, ports, ledger)
    if send_requested and (ledger.states(key) or ledger.contains_item(fingerprint(item),
            ports.now() - DUPLICATE_WINDOW if isinstance(item, Mail) else 0)):
        return Result(State.DUPLICATE_KEY, 'key_already_pressed')
    if send_requested:
        refused = _send_refusal(item, ports, ledger)
        if refused:
            return Result(State.REFUSED, refused)
        try:
            before = ports.mailbox.snapshot()
        except Exception:
            return Result(State.FAILED, 'mailbox_unreadable')
        if _in_mailbox(before, item, ports.now() - DUPLICATE_WINDOW):
            return Result(State.ALREADY_IN_MAILBOX, 'matching_item_found')
    idle = ports.idle_seconds()
    if idle is None:
        return Result(State.FAILED, 'idle_time_unreadable')
    if idle < IDLE_SECONDS:
        return Result(State.NOT_IDLE, 'user_active')
    if isinstance(item, Mail) and item.attachments:
        return _script_write(item, key, ports, ledger)
    try:
        form = ports.open_form(item)
    except UiFailure as exc:
        return Result(State.FAILED, str(exc))
    try:
        shown = form.read()
    except UiFailure as exc:
        return _discard(form, Result(State.FAILED, str(exc)))
    if shown != fields(item):
        wrong = ','.join(sorted(k for k in fields(item) if shown.get(k) != fields(item)[k]))
        return _discard(form, Result(State.FIELD_MISMATCH, f'mismatch:{wrong}'))
    if not send_requested:
        return Result(State.DRAFT, 'draft_ready')
    idle = ports.idle_seconds()
    if idle is None or idle < IDLE_SECONDS:
        return _discard(form, Result(State.NOT_IDLE, 'user_active'))
    approved_at = None
    if not submitted:
        dialog_started = time.monotonic()
        if not _confirm_dispatch(item):
            return Result(State.DRAFT, 'send_not_confirmed')
        confirmed_at = time.monotonic()
        idle = _idle_seconds()
        approved_at = confirmed_at if idle is not None and idle <= confirmed_at - dialog_started else None
    try:
        if form.read() != shown:
            return Result(State.DRAFT, 'approval_fields_changed')
    except UiFailure:
        return Result(State.DRAFT, 'approval_fields_unreadable')

    kind, print_ = _kind(item), fingerprint(item)
    ledger.append(key, kind, 'pressing', print_, ports.now())
    pressed_at = ports.now()
    try:
        mode = form.press(approved_at=approved_at)
    except UserActive:
        if submitted:
            ledger.append(key, kind, 'aborted_before_dispatch', print_, ports.now())
            return _discard(form, Result(State.FAILED, 'aborted_before_dispatch'))
        return _discard(form, Result(State.NOT_IDLE, 'user_active'))
    except (UiFailure, ui.CuaError, OSError, subprocess.SubprocessError) as exc:
        mode = None
        reason = str(exc) if isinstance(exc, UiFailure) else str(_transport_failure(exc))
        if submitted:
            ledger.append(key, kind, State.PRESSED_UNCONFIRMED.value, print_, ports.now())
    else:
        reason = 'pressed'
    if submitted:
        return _await_sent(item, key, print_, ports, ledger, pressed_at, mode, submitted)
    if not _wait(form.closed, ports.close_seconds, ports):
        ledger.append(key, kind, State.WINDOW_NOT_CLOSED.value, print_, ports.now())
        return Result(State.WINDOW_NOT_CLOSED, reason if mode is None else 'window_still_open', mode)
    return _await_sent(item, key, print_, ports, ledger, pressed_at, mode, submitted)


def default_sender(profile: Path | None = None) -> str | None:
    """New Outlook's default account identifier (`<address>_<transport>`). Its scripting dictionary
    exposes no accounts, so this profile preference is the only pre-dispatch evidence of the account a
    scripted message sends from."""
    try:
        prefs = (profile or load_settings().profile) / 'ProfilePreferences.plist'
        ident = plistlib.loads(prefs.read_bytes()).get('DefaultAccountIdentifier')
    except (OSError, plistlib.InvalidFileException, ValueError, AttributeError):
        return None
    return ident if isinstance(ident, str) else None


def _script_write(mail: Mail, key: str, ports: Ports, ledger: Ledger) -> Result:
    """Compose, attach, verify and send in one AppleScript run; a partial attachment set never sends."""
    for attached in mail.attachments:
        try:
            unchanged = attached.path.stat().st_size == attached.size and _digest(attached.path) == attached.sha256
        except OSError:
            unchanged = False
        if not unchanged:
            return Result(State.FAILED, 'attachment_changed')
    if any(ord(c) < 32 and c not in '\n\r\t' for c in mail.subject + mail.body):
        return Result(State.FAILED, 'unscriptable_text')
    if not (default_sender() or '').lower().startswith(f'{account()}_'):
        return Result(State.FAILED, 'default_sender_mismatch')
    print_ = fingerprint(mail)
    ledger.append(key, 'send', 'pressing', print_, ports.now(), attachments=mail.attachments)
    pressed_at = ports.now()
    try:
        outcome = (ports.script_send or applescript_send)(mail)
    except UiFailure:
        outcome = None
    if outcome in ('aborted', 'cleanup_failed'):
        state = 'aborted_before_dispatch' if outcome == 'aborted' else 'abort_cleanup_failed'
        ledger.append(key, 'send', state, print_, ports.now(), attachments=mail.attachments)
        return Result(State.FAILED, state, 'script')
    return _await_sent(mail, key, print_, ports, ledger, pressed_at, 'script', True)


def _await_sent(item: Mail | Event, key: str, print_: str, ports: Ports, ledger: Ledger, pressed_at: float,
                mode: str | None, submitted: bool) -> Result:
    kind = _kind(item)
    sent_item_id, sent_at = None, None
    body_status = None

    def confirmed() -> bool:
        nonlocal sent_item_id, sent_at, body_status
        try:
            snapshot = ports.mailbox.snapshot()
            if submitted and isinstance(item, Mail):
                sent_item_id, body_status = _mail_confirmation(snapshot, item, pressed_at - CLOCK_SKEW)
            elif isinstance(item, Mail):
                sent_item_id = confirmed_mail(snapshot, item, pressed_at - CLOCK_SKEW)
            else:
                return _in_mailbox(snapshot, item, pressed_at - CLOCK_SKEW)
            if sent_item_id:
                sent_at = _sent_time(snapshot, sent_item_id)
            return sent_item_id is not None
        except Exception:
            return False

    attached = item.attachments if isinstance(item, Mail) else ()
    if not _wait(confirmed, ports.confirm_seconds, ports):
        ledger.append(key, kind, State.PRESSED_UNCONFIRMED.value, print_, ports.now(), attachments=attached, body_status=body_status)
        return Result(State.PRESSED_UNCONFIRMED, body_status or 'not_in_mailbox_yet', mode)
    ledger.append(key, kind, State.DONE.value, print_, ports.now(), sent_item_id, attached, sent_at, body_status)
    return Result(State.DONE, body_status or 'confirmed_in_mailbox', mode, sent_item_id=sent_item_id, sent_at=sent_at)


def _send_refusal(item: Mail | Event, ports: Ports, ledger: Ledger) -> str | None:
    recipients = sorted(set(item.recipients if isinstance(item, Mail) else item.attendees))
    settings = load_settings()
    if recipients:
        try:
            rows = ports.carr('mail-contact-policy', {'emails': recipients}).get('recipients')
        except Exception:
            return 'contact_policy_unreadable'
        if (not isinstance(rows, list) or len(rows) != len(recipients)
                or any(not isinstance(row, dict) or not isinstance(row.get('email'), str)
                       or type(row.get('blocked')) is not bool for row in rows)
                or {row['email'] for row in rows} != set(recipients)):
            return 'contact_policy_unreadable'
        if any(row['blocked'] for row in rows):
            return 'do_not_contact'
    zone = settings.timezone
    today = datetime.fromtimestamp(ports.now(), zone).date()
    if ledger.path.exists():
        attempts = [json.loads(line) for line in ledger.path.read_text().splitlines()]
        if sum(row['state'] == 'pressing' and datetime.fromtimestamp(row['at'], zone).date() == today
               for row in attempts) >= 10:
            return 'daily_cap'
    return None


def _discard(form: Form, result: Result) -> Result:
    try:
        form.discard()
        if form.closed():
            return result
    except (UiFailure, ui.CuaError):
        pass
    return Result(State.FAILED, 'discard_failed:' + result.reason)


def _wait(check: Callable[[], bool], seconds: float, ports: Ports) -> bool:
    deadline = ports.now() + seconds
    while True:
        if check():
            return True
        if ports.now() >= deadline:
            return False
        ports.sleep(ports.poll_seconds if seconds > ports.poll_seconds else 1)


# ---- record layer ------------------------------------------------------------

def resolve_record(record: str, carr: Callable[[str, dict], dict]) -> str | None:
    """An L-/C-/V- ref as given, else the one live record whose name is exactly `record`."""
    if RECORD_REF.match(record):
        return record
    hits = {p['ref'] for p in carr('find', {'query': record}).get('parties') or []
            if p.get('name') == record and not p.get('merged') and RECORD_REF.match(p.get('ref') or '')}
    return hits.pop() if len(hits) == 1 else None


def _log_matches(item: Mail | Event, key: str, record: str | None, ports: Ports,
                 sent_item_id: str | None = None) -> tuple[str, ...]:
    if record:
        return _log(item, key, record, ports, sent_item_id)
    addresses = set(item.recipients if isinstance(item, Mail) else item.attendees)
    try:
        matched: dict[str, set[tuple[str, str]]] = {}
        for email, name, ref in ports.contacts():
            if email in addresses:
                matched.setdefault(email, set()).add((name, ref))
        records = set()
        for matches in matched.values():
            if len(matches) == 1:
                name, expected_ref = next(iter(matches))
                if resolve_record(name, ports.carr) == expected_ref:
                    records.add(expected_ref)
    except (Exception, SystemExit):
        return ('record_lookup_failed',)
    if not records:
        return ('record_not_matched',)
    return tuple(value for ref in sorted(records) for value in _log(item, key, ref, ports, sent_item_id))


def _log(item: Mail | Event, key: str, record: str, ports: Ports,
         sent_item_id: str | None = None) -> tuple[str, ...]:
    try:
        ref = resolve_record(record, ports.carr)
    except Exception:
        return ('record_lookup_failed',)
    if ref is None:
        return ('record_not_matched',)
    if isinstance(item, Mail):
        kind, summary = 'email_out', f'Email to {", ".join(item.recipients)}: {item.subject}'
        detail, occurred = item.body, datetime.fromtimestamp(ports.now(), timezone.utc)
    else:
        kind, summary = 'meeting', f'Calendar event: {item.subject}'
        detail, occurred = (f'Start: {item.start.isoformat()}\nEnd: {item.end.isoformat()}\n'
                            f'Location: {item.location}\nAttendees: {", ".join(item.attendees)}\n\n{item.body}'), item.start
    args: dict[str, object] = {'idempotency_key': str(uuid.uuid5(uuid.NAMESPACE_URL, f'log-activity|{ref}|outlook-{_kind(item)}|{key}')),
            'ref': ref, 'kind': kind, 'summary': summary, 'detail': detail,
            'occurred_at': occurred.isoformat()}
    if isinstance(item, Mail) and sent_item_id:
        settings = load_settings()
        args['email_identity'] = {'mailbox_owner': settings.owner, 'mailbox_account': settings.account,
                                  'item_id': sent_item_id}
    try:
        reply = ports.carr('log-activity', args)
    except Exception:
        return ('log_failed',)
    return (ref,) if reply.get('ok') is True else ('log_failed',)


# ---- the Outlook window ------------------------------------------------------

def _cua(tool: str, args: dict) -> dict:
    try:
        result = ui.cua(tool, args)
    except (ui.CuaError, OSError, subprocess.SubprocessError) as exc:
        raise _transport_failure(exc) from None
    if result.get('status') in ('refused', 'failed', 'error') or result.get('refusal') or result.get('error'):
        raise UiFailure('cua_action_refused')
    return result


def _frontmost() -> str | None:
    done = _run(['osascript', '-e', 'tell application "System Events" to get bundle identifier '
                           'of first process whose frontmost is true'], capture_output=True, text=True, timeout=30)
    return done.stdout.strip() or None


def _activate(bundle: str) -> None:
    _run(['osascript', '-e', f'tell application id "{bundle}" to activate'],
                   capture_output=True, timeout=30)


def mailto(mail: Mail) -> str:
    query = '&'.join(f'{k}={quote(v, safe="@")}' for k, v in
                     (('cc', ','.join(mail.cc)), ('bcc', ','.join(mail.bcc)),
                      ('subject', mail.subject), ('body', mail.body)) if v)
    return f'mailto:{quote(",".join(mail.to), safe="@,")}?{query}'


def _mailto_handler() -> str:
    """Read LaunchServices without changing the registered handler."""
    core = ctypes.CDLL('/System/Library/Frameworks/CoreFoundation.framework/CoreFoundation')
    services = ctypes.CDLL('/System/Library/Frameworks/CoreServices.framework/CoreServices')
    core.CFStringCreateWithCString.argtypes = [ctypes.c_void_p, ctypes.c_char_p, ctypes.c_uint32]
    core.CFStringCreateWithCString.restype = ctypes.c_void_p
    core.CFStringGetCString.argtypes = [ctypes.c_void_p, ctypes.c_char_p, ctypes.c_long, ctypes.c_uint32]
    core.CFRelease.argtypes = [ctypes.c_void_p]
    services.LSCopyDefaultHandlerForURLScheme.argtypes = [ctypes.c_void_p]
    services.LSCopyDefaultHandlerForURLScheme.restype = ctypes.c_void_p
    scheme = core.CFStringCreateWithCString(None, b'mailto', 0x08000100)
    handler = None
    try:
        handler = services.LSCopyDefaultHandlerForURLScheme(scheme)
        buffer = ctypes.create_string_buffer(1024)
        return buffer.value.decode().lower() if handler and core.CFStringGetCString(handler, buffer, 1024, 0x08000100) else ''
    finally:
        if handler:
            core.CFRelease(handler)
        core.CFRelease(scheme)


def _open_url(url: str) -> None:
    _run(['open', '-g', url], capture_output=True, timeout=60)


def applescript(mail: Mail) -> str:
    """The script that makes, addresses and attaches one message, then sends it only if every
    attachment landed. Outlook's dictionary cannot find a message again, so `m` is the only handle."""
    lit = lambda text: json.dumps(text, ensure_ascii=False)
    lines = [f'set f{i} to POSIX file {lit(str(a.path))}' for i, a in enumerate(mail.attachments)]
    lines += ['tell application "Microsoft Outlook"',
              f'set m to make new outgoing message with properties {{subject:{lit(mail.subject)}, '
              f'plain text content:{lit(mail.body)}}}', 'try']
    for kind, addresses in (('to', mail.to), ('cc', mail.cc), ('bcc', mail.bcc)):
        lines += [f'make new {kind} recipient at m with properties {{email address:{{address:{lit(a)}}}}}'
                  for a in addresses]
    lines += [f'make new attachment at m with properties {{file:f{i}}}' for i in range(len(mail.attachments))]
    lines += [f'if (count of attachments of m) is not {len(mail.attachments)} then error "partial"',
              'on error', 'try', 'delete m', 'on error', 'return "cleanup_failed"', 'end try',
              'return "aborted"', 'end try',
              'send m', 'return "sent"', 'end tell']
    return '\n'.join(lines)


def applescript_send(mail: Mail) -> str:
    """Run the script on stdin so no address, subject or path reaches argv."""
    return _run(['osascript', '-'], input=applescript(mail), capture_output=True, text=True,
                timeout=120).stdout.strip()


class Window:
    """One compose or event window, read and pressed by accessibility only."""

    commit_label: str

    def __init__(self, pid: int, window_id: int, waits: ui.Waits):
        self.pid, self.window_id, self.waits = pid, window_id, waits

    def elements(self) -> list[dict]:
        state = _cua('get_window_state', {'pid': self.pid, 'window_id': self.window_id,
                                            'include_screenshot': False, 'max_elements': FORM_WALK})
        if str(state.get('degraded_reason') or '').startswith('ax_window_unresolved'):
            raise UiFailure('ax_window_unresolved')
        return [e for e in state.get('elements') or [] if e.get('role') not in MENU_ROLES]

    def closed(self) -> bool:
        try:
            return all(w['window_id'] != self.window_id for w in _cua('list_windows', {'pid': self.pid})
                       .get('windows') or [])
        except ui.CuaError:
            return False

    def _button(self, elements: list[dict], label: str) -> dict:
        hits = [e for e in elements if ui.button_matches(e, label) and e.get('depth') == 1]
        if len(hits) != 1:
            raise UiFailure(f'{label.lower().replace(" ", "_")}_button_not_found')
        return hits[0]

    def discard(self) -> None:
        """Press Discard and confirm the window went; a draft left behind is a failure to report."""
        try:
            _cua('click', {'pid': self.pid, 'element_token': self._button(self.elements(), 'Discard')['element_token']})
            time.sleep(self.waits.settle_seconds)
            if not self.closed():
                confirm = [e for e in self.elements() if ui.button_matches(e, 'Discard')
                           and e.get('depth', 0) > 1]
                if len(confirm) == 1:
                    _cua('click', {'pid': self.pid, 'element_token': confirm[0]['element_token']})
                    time.sleep(self.waits.settle_seconds)
        except (ui.CuaError, UiFailure):
            pass

    def press(self, *, approved_at: float | None = None) -> str:
        """One accepted press. Only an explicit pre-dispatch refusal allows front fallback."""
        target = self._button(self.elements(), self.commit_label)
        try:
            result = ui.cua('click', {'pid': self.pid, 'element_token': target['element_token']})
        except (ui.CuaError, OSError, subprocess.SubprocessError) as exc:
            raise _transport_failure(exc) from None
        refusal = result.get('refusal') or {}
        if not isinstance(refusal, dict):
            raise UiFailure('press_reply_unreadable')
        if not refusal and result.get('status') not in ('refused', 'failed', 'error') and not result.get('error'):
            return 'background'
        if refusal.get('code') != 'background_unavailable':
            raise UiFailure('press_refused')
        required = IDLE_SECONDS if approved_at is None else min(IDLE_SECONDS, time.monotonic() - approved_at)
        idle = _idle_seconds()
        if idle is None or idle < required:
            raise UserActive('user_active')
        previous = _frontmost()
        if previous is None:
            raise UiFailure('frontmost_unreadable')
        required = IDLE_SECONDS if approved_at is None else min(IDLE_SECONDS, time.monotonic() - approved_at)
        idle = _idle_seconds()
        if idle is None or idle < required:
            raise UserActive('user_active')
        try:
            _cua('bring_to_front', {'pid': self.pid, 'window_id': self.window_id})
            time.sleep(self.waits.settle_seconds)
            if not isinstance(self, ComposeWindow):
                target = self._button(self.elements(), self.commit_label)
            required = IDLE_SECONDS if approved_at is None else min(IDLE_SECONDS, time.monotonic() - approved_at)
            idle = _idle_seconds()
            if idle is None or idle < required:
                raise UserActive('user_active')
            if isinstance(self, ComposeWindow):
                _cua('invoke_menu', {'pid': self.pid, 'window_id': self.window_id, 'path': ['Draft', 'Send']})
            else:
                _cua('click', {'pid': self.pid, 'element_token': target['element_token']})
        finally:
            if previous and previous != BUNDLE:
                _activate(previous)
        return 'front'


def _idle_seconds() -> float | None:
    from lib.outlook_triage import hid_idle_seconds
    return hid_idle_seconds()


def _recipients(elements: list[dict], label: str) -> str:
    field = [e for e in elements if e.get('role') == 'AXTextField' and e.get('label') == label]
    if len(field) != 1:
        return ''
    chips = [e.get('label') or '' for e in elements
             if e.get('parent_index') == field[0]['element_index'] and e.get('role') == 'AXStaticText']
    return '; '.join(c.split(',', 1)[0].strip().lower() for c in chips)


def _value(elements: list[dict], role: str, label: str) -> str:
    hits = [e for e in elements if e.get('role') == role and e.get('label') == label]
    return (hits[0].get('value') or '') if len(hits) == 1 else ''


class ComposeWindow(Window):
    commit_label = 'Send'

    def fill(self, item: Mail) -> None:
        for key, value in fields(item).items():
            label = {'to': 'To Recipients', 'cc': 'Cc Recipients', 'bcc': 'Bcc Recipients',
                     'subject': 'Subject', 'body': BODY_LABEL}[key]
            hits = [e for e in self.elements() if e.get('label') == label
                    and e.get('role') in ('AXTextField', 'AXTextArea')]
            if not hits and key in ('cc', 'bcc'):
                toggles = [e for e in self.elements() if ui.button_matches(e, key.capitalize())]
                if len(toggles) == 1:
                    _cua('click', {'pid': self.pid, 'element_token': toggles[0]['element_token']})
                    hits = [e for e in self.elements() if e.get('label') == label and e.get('role') == 'AXTextField']
            if len(hits) != 1:
                raise UiFailure('compose_field_not_found:' + key)
            _cua('set_value', {'pid': self.pid, 'element_token': hits[0]['element_token'], 'value': value})
            if key in ('to', 'cc', 'bcc') and value:
                _cua('press_key', {'pid': self.pid, 'window_id': self.window_id, 'key': 'tab'})

    def read(self) -> dict[str, str]:
        elements = self.elements()
        title = next((e.get('label') or '' for e in elements if e.get('role') == 'AXWindow'), '')
        if not title.endswith(f' • {account()}'):
            raise UiFailure('wrong_account')
        return {'to': _recipients(elements, 'To Recipients'), 'cc': _recipients(elements, 'Cc Recipients'),
                'bcc': _recipients(elements, 'Bcc Recipients'),
                'subject': _value(elements, 'AXTextField', 'Subject'),
                'body': _value(elements, BODY_ROLE, BODY_LABEL)}


class EventWindow(Window):
    """AX event form. Unknown/ambiguous fields fail closed before Save or invitations.

    This field contract still requires a discard-only live verification on the
    installed Outlook version; offline fixtures do not establish native labels.
    """
    LABELS = {'subject': 'Subject', 'start': 'Start', 'end': 'End', 'location': 'Location',
              'body': 'Message body', 'attendees': 'Required attendees'}

    def __init__(self, pid: int, window_id: int, waits: ui.Waits, item: Event):
        super().__init__(pid, window_id, waits)
        self.item = item
        self.commit_label = 'Send' if item.attendees else 'Save'

    def _field(self, elements: list[dict], key: str) -> dict:
        hits = [e for e in elements if e.get('label') == self.LABELS[key]
                and e.get('role') in ('AXTextField', 'AXTextArea', 'AXDateTimeArea')]
        if len(hits) != 1:
            raise UiFailure('event_field_not_found:' + key)
        return hits[0]

    def fill(self) -> None:
        for key, value in fields(self.item).items():
            target = self._field(self.elements(), key)
            _cua('set_value', {'pid': self.pid, 'element_token': target['element_token'], 'value': value})
            if self._field(self.elements(), key).get('value', '') != value:
                raise UiFailure('event_field_mismatch:' + key)

    def read(self) -> dict[str, str]:
        elements = self.elements()
        title = next((e.get('label', '') for e in elements if e.get('role') == 'AXWindow'), '')
        if not title.endswith(f' • {account()}'):
            raise UiFailure('wrong_account')
        return {key: self._field(elements, key).get('value') or '' for key in self.LABELS}


def _main_window(waits: ui.Waits) -> tuple[int, dict]:
    pid = ui.outlook_pid()
    found = ui.usable_window(pid) if pid else None
    if not found:
        blocked = ui.prepare_outlook(waits)
        if blocked:
            raise UiFailure(blocked.reason)
        pid = ui.outlook_pid()
        found = ui.usable_window(pid) if pid else None
    if not found or pid is None:
        raise UiFailure('no_usable_main_window')
    return pid, found


def _new_window(pid: int, before: set[int], waits: ui.Waits) -> int:
    deadline = time.monotonic() + waits.new_window_seconds
    while True:
        fresh = [w for w in _cua('list_windows', {'pid': pid}).get('windows') or []
                 if w['window_id'] not in before and w.get('on_current_space')
                 and min((w.get('bounds') or {}).get(k, 0) for k in ('width', 'height')) >= 400]
        if len(fresh) == 1:
            return fresh[0]['window_id']
        if len(fresh) > 1 or time.monotonic() >= deadline:
            raise UiFailure('form_window_not_found')
        time.sleep(waits.poll_seconds)


def open_form(item: Mail | Event, waits: ui.Waits = ui.Waits()) -> ComposeWindow | EventWindow:
    try:
        pid, main = _main_window(waits)
        windows = _cua('list_windows', {'pid': pid}).get('windows') or []
        if ui.compose_window_open(pid, [w for w in windows if w['window_id'] != main['window_id']]):
            raise UiFailure('compose_window_open')
        before = {w['window_id'] for w in windows}
        window: ComposeWindow | EventWindow
        if isinstance(item, Mail):
            handler = _mailto_handler()
            if handler == BUNDLE.lower():
                _open_url(mailto(item))
                window = ComposeWindow(pid, _new_window(pid, before, waits), waits)
            else:
                main_form = Window(pid, main['window_id'], waits)
                target = main_form._button(main_form.elements(), 'New Mail')
                _cua('click', {'pid': pid, 'element_token': target['element_token']})
                window = ComposeWindow(pid, _new_window(pid, before, waits), waits)
                try:
                    window.fill(item)
                except UiFailure as exc:
                    failure = _discard(window, Result(State.FAILED, str(exc)))
                    raise UiFailure(failure.reason) from None
        else:
            _cua('invoke_menu', {'pid': pid, 'window_id': main['window_id'], 'path': ['File', 'New', 'Event']})
            window = EventWindow(pid, _new_window(pid, before, waits), waits, item)
            try:
                window.fill()
            except UiFailure as exc:
                failure = _discard(window, Result(State.FAILED, str(exc)))
                raise UiFailure(failure.reason) from None
        time.sleep(waits.settle_seconds)
        return window
    except (ui.CuaError, OSError, subprocess.SubprocessError) as exc:
        raise _transport_failure(exc) from None


class DecodedMailbox:
    """Read confirmation metadata through intake's existing private snapshot helper."""

    def __init__(self, home: Path, repo: Path | None = None):
        self.home = home
        self.repo = repo or load_settings().repo

    def snapshot(self) -> Snapshot:
        from lib.outlook_intake import OUT, WORK_PREFIX, _snapshot, _decoder

        out = (self.repo / OUT).resolve()
        out.mkdir(mode=0o700, parents=True, exist_ok=True)
        os.chmod(out, 0o700)
        with tempfile.TemporaryDirectory(prefix=WORK_PREFIX, dir=out) as folder:
            work = Path(folder)
            copy, db = work / 'store.hxd', work / 'store.db'
            _snapshot(self.home, work)
            fd = os.open(db, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
            os.close(fd)
            _decoder(self.home)(copy, work / 'Files', db)
            os.chmod(db, 0o600)
            con = sqlite3.connect(f'file:{db}?mode=ro', uri=True)
            try:
                sent = tuple(SentRow(row[0], row[1], row[2], row[3], row[4], body_fingerprint(row[5])
                                     if row[6] == 'full' and (row[5] or '').strip() else None)
                             for row in con.execute(
                    'SELECT DISTINCT m.sender, m.recipients, m.subject, m.sent_unix, '
                    "CASE WHEN m.local_keys <> '' "
                    "AND m.local_keys NOT GLOB '*[^0-9]*' THEN 'hxstore-key:' || m.local_keys END, m.body, m.body_kind FROM messages m "
                    'JOIN message_folders mf ON mf.message_id=m.id JOIN folders f ON f.id=mf.folder_id '
                    "WHERE lower(f.name) IN ('sent', 'sent items') AND m.sender IS NOT NULL "
                    'AND m.subject IS NOT NULL AND m.sent_unix IS NOT NULL'))
                events = tuple(EventRow(*row) for row in con.execute(
                    'SELECT subject, start_unix FROM events WHERE subject IS NOT NULL'))
                return Snapshot(sent, events)
            finally:
                con.close()


def default_ports(repo: Path | None = None) -> Ports:
    from lib import outlook_triage
    settings = load_settings()
    repo = repo or settings.repo
    settings.require_repo(repo)

    def carr(verb: str, args: dict) -> dict:
        # stdin keeps message text and addresses out of argv/process listings.
        done = _run([str(repo / 'run.sh'), 'call', verb, '-'], input=json.dumps(args),
                              cwd=repo, capture_output=True, text=True, timeout=120,
                              env=settings.transport_environment())
        return json.loads(done.stdout)

    def contacts() -> list[tuple[str, str, str]]:
        from lib.loadpy import load_module_from_path
        matcher = load_module_from_path('outlook_send_contacts', str(repo / 'tools/calendar-touch-matcher.py'))
        rows = []
        for view, id_col, name_col, org_col in matcher.RECORD_VIEWS:
            _, found = matcher.read_view(view, credential_file=settings.database_credentials)
            for row in found:
                if not row.get('_out_of_market'):
                    rows.append((str(row.get('Email') or '').strip().lower(),
                                 str(row.get(name_col) or row.get(org_col) or '').strip(),
                                 str(row.get(id_col) or '').strip()))
        return rows

    return Ports(open_form=open_form, mailbox=DecodedMailbox(Path.home(), repo),
                 idle_seconds=outlook_triage.hid_idle_seconds, carr=carr, contacts=contacts,
                 out=settings.send_state)


# ---- public interface --------------------------------------------------------

def partner_copied(mail: Mail, settings) -> bool:
    """A partner submission goes to one person and copies exactly the other partner."""
    return (len(mail.to) == 1 and not mail.bcc and bool(settings.partner_cc)
            and settings.partner_cc != settings.account and mail.cc == (settings.partner_cc,))


def _send_managed(mail: Mail, key: str, ports: Ports, dispatch: ManagedDispatch) -> Result:
    transport = dispatch.transport
    if transport is None:
        return Result(State.REFUSED, 'managed_route_disabled')
    with sender_lock(ports.out) as locked:
        if not locked:
            return Result(State.NOT_IDLE, 'another_write_running')
        ledger = Ledger(ports.out / LEDGER)
        if ledger.states(key):
            return Result(State.PRESSED_UNCONFIRMED, 'legacy_attempt_unresolved')
        refused = _send_refusal(mail, ports, ledger)
        if refused:
            return Result(State.REFUSED, refused)
        idle = ports.idle_seconds()
        if idle is None or idle < IDLE_SECONDS:
            return Result(State.NOT_IDLE, 'user_active')
        try:
            prepared = transport.prepare(mail, dispatch.attempt)
        except NotSubmitted as proof:
            return Result(State.NOT_SUBMITTED, str(proof))
        except (TimeoutError, subprocess.TimeoutExpired):
            return Result(State.REFUSED, 'managed_preparation_timeout')
        if mail.attachments and prepared.mail.attachments != mail.attachments:
            return Result(State.NOT_SUBMITTED, 'reply_attachment_unavailable')
        if (prepared.mailbox_user_id != dispatch.attempt.mailbox_user_id or prepared.mail != mail
                or not prepared.item_id.strip() or not prepared.binding_id.strip()):
            return Result(State.REFUSED, 'prepared_binding_unverified')
        idle = ports.idle_seconds()
        if idle is None or idle < IDLE_SECONDS:
            return Result(State.NOT_IDLE, 'user_active')
        try:
            if not dispatch.authorize(prepared):
                return Result(State.PRESSED_UNCONFIRMED, 'managed_send_not_granted')
        except NotSubmitted as proof:
            return Result(State.NOT_SUBMITTED, str(proof))
        ledger.append(dispatch.attempt.attempt_id, 'send', 'pressing', fingerprint(mail), ports.now())
        try:
            transport.submit(prepared)
        except NotSubmitted as proof:
            return Result(State.NOT_SUBMITTED, str(proof))
        except (TimeoutError, subprocess.TimeoutExpired):
            return Result(State.PRESSED_UNCONFIRMED, 'managed_submit_timeout')
        return Result(State.PRESSED_UNCONFIRMED, 'awaiting_intake')


def send_submitted(draft, *, ports: Ports, managed: ManagedDispatch | None = None) -> Result:
    """Dispatch a validated partner submission (outlook_outbox.SubmittedDraft), retaining all transport
    safeguards. Submitted mail skips the native confirmation dialog: the partner's submit is the approval.
    Attachments come only from the validated submission or its frozen release."""
    from lib.outlook_outbox import SubmittedDraft  # the outbox imports this module
    if not isinstance(draft, SubmittedDraft):
        return Result(State.REFUSED, 'submission_required')
    if not partner_copied(draft.mail, load_settings()):
        return Result(State.REFUSED, 'partner_copy_required')
    if managed is not None:
        return _send_managed(draft.mail, draft.key, ports, managed)
    return _write_transport(draft.mail, draft.key, ports, send_requested=True, submitted=True)


def send(to, cc, bcc, subject: str, body: str, *, idempotency_key: str, record: str | None = None,
         ports: Ports | None = None, send_requested: bool = False, attachments=()) -> Result:
    """Prepare one email; send it only when requested for this item. Attachments travel only with a
    partner-submitted draft (send_submitted), so here they are refused before anything runs."""
    if attachments:
        return Result(State.REFUSED, 'attachments_require_submission')
    mail = Mail(_addresses(to), _addresses(cc), _addresses(bcc), subject, body)
    if not mail.to or not subject.strip():
        raise ValueError('an email needs a To address and a subject')
    if type(send_requested) is not bool:
        raise ValueError('send_requested must be a boolean')
    return _write_transport(mail, idempotency_key, ports or default_ports(), record,
                            send_requested=send_requested)


def create_event(subject: str, start: datetime, end: datetime, location: str, body: str,
                 attendees=(), *, idempotency_key: str, record: str | None = None,
                 ports: Ports | None = None, send_requested: bool = False) -> Result:
    """Prepare one event; an explicitly requested save sends its invitations."""
    if start.tzinfo is None or end.tzinfo is None or end <= start or not subject.strip():
        raise ValueError('an event needs a subject and a timezone-aware start before its end')
    event = Event(subject, start, end, location, body, _addresses(attendees))
    if type(send_requested) is not bool:
        raise ValueError('send_requested must be a boolean')
    return _write_transport(event, idempotency_key, ports or default_ports(), record,
                            send_requested=send_requested)


EXIT = {State.DRAFT: 0, State.DONE: 0, State.ACTIVITY_LOG_FAILED: 4, State.NOT_IDLE: 75, State.PRESSED_UNCONFIRMED: 3, State.WINDOW_NOT_CLOSED: 3}


def main(argv: list[str]) -> int:
    """`run.sh outlook-send|outlook-event --json FILE`: one item from a 0600 JSON file, so no address
    or body sits in argv or shell history. The status line names the state only."""
    import argparse
    parser = argparse.ArgumentParser(prog='run.sh outlook-send')
    parser.add_argument('kind', choices=('send', 'event'))
    parser.add_argument('--json', required=True, type=Path)
    parser.add_argument('--send', action='store_true', help="send or save only when requested for this item; default is draft")
    args = parser.parse_args(argv)
    info = args.json.lstat()
    if not stat.S_ISREG(info.st_mode) or stat.S_IMODE(info.st_mode) != 0o600 or info.st_uid != os.getuid():
        print('outlook-' + args.kind + ' failed input_must_be_owned_0600_file')
        return 1
    spec = json.loads(args.json.read_text())
    key, record = spec.pop('idempotency_key'), spec.pop('record', None)
    if args.kind == 'send':
        result = send(spec.get('to', ()), spec.get('cc', ()), spec.get('bcc', ()), spec['subject'],
                      spec.get('body', ''), idempotency_key=key, record=record, send_requested=args.send,
                      attachments=spec.get('attachments', ()))
    else:
        result = create_event(spec['subject'], datetime.fromisoformat(spec['start']),
                              datetime.fromisoformat(spec['end']), spec.get('location', ''),
                              spec.get('body', ''), spec.get('attendees', ()), idempotency_key=key, record=record,
                              send_requested=args.send)
    print(result.line(args.kind))
    return EXIT.get(result.state, 1)

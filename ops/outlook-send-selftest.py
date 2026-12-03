"""Offline tests for lib/outlook_send.py. A fake cua-driver plays Outlook and a fake decoded mailbox
plays Sent Items and the calendar; nothing real is touched and no Send is ever pressed.

The fake mirrors the observed compose window shape. It has the
title "SUBJECT • account", AXTextFields "To Recipients", "Cc Recipients" and
"Bcc Recipients" whose AXStaticText children read "ADDRESS, Presence Unknown", an
AXTextField "Subject", depth-1 Send and Discard buttons, and a Draft > Send menu.
"""
from contextlib import redirect_stderr, redirect_stdout
from io import StringIO
import logging
import traceback
from dataclasses import replace
from datetime import datetime, timedelta, timezone
import fcntl
import hashlib
import json
import plistlib
import importlib.util
import os
from pathlib import Path
import runpy
import stat
import sqlite3
import subprocess
import sys
import tempfile
import time
import unittest
import uuid
from unittest.mock import Mock, patch
from urllib.parse import parse_qs, unquote, urlsplit

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
from lib import outlook_send as send_mod
from lib import outlook_ui as ui
from lib.outlook_settings import load_settings
from outlook_test_support import write_settings
from lib.outlook_send import EventRow, Ports, SentRow, Snapshot, State

ACCOUNT = 'sender@example.test'
NOW = 1_800_000_000.0
MAIN = {'window_id': 1, 'title': f'Inbox • {ACCOUNT}', 'on_current_space': True, 'is_on_screen': True,
        'bounds': {'x': 0, 'y': 33, 'width': 1230, 'height': 768}}


class Clock:
    def __init__(self):
        self.t = NOW

    def now(self) -> float:
        return self.t

    def sleep(self, seconds: float) -> None:
        self.t += seconds


class FakeMailbox:
    def __init__(self, sent=(), events=()):
        self.sent, self.events, self.reads, self.broken = list(sent), list(events), 0, False

    def snapshot(self) -> Snapshot:
        self.reads += 1
        if self.broken:
            raise OSError('decode failed')
        return Snapshot(tuple(self.sent), tuple(self.events))


class FakeOutlook:
    """A cua-driver stand-in: windows, an accessibility walk per window, clicks and menus."""

    def __init__(self, clock: Clock, mailbox: FakeMailbox, on_send='sends', corrupt=None):
        self.clock, self.mailbox, self.on_send, self.corrupt = clock, mailbox, on_send, corrupt
        self.windows = {1: dict(MAIN)}
        self.forms: dict[int, dict] = {}
        self.calls: list[tuple] = []
        self.next_id = 100
        self.front = False
        self.background = False
        self.press_count = 0
        self.unresolved: set[int] = set()
        self.new_mail_label = 'New Mail'

    def open_url(self, url: str) -> None:
        parts = urlsplit(url)
        query = {k: v[0] for k, v in parse_qs(parts.query).items()}
        form = {'to': unquote(parts.path).split(','), 'cc': query.get('cc', '').split(','),
                'bcc': query.get('bcc', '').split(','), 'subject': query.get('subject', ''),
                'body': query.get('body', '')}
        form = {k: [a for a in v if a] if isinstance(v, list) else v for k, v in form.items()}
        if self.corrupt:
            form[self.corrupt[0]] = self.corrupt[1]
        wid = self.next_id
        self.next_id += 1
        self.forms[wid] = form
        self.windows[wid] = {'window_id': wid, 'title': f'{form["subject"]} • {ACCOUNT}', 'on_current_space': True, 'is_on_screen': True,
                             'bounds': {'x': 298, 'y': 52, 'width': 917, 'height': 911}}

    def elements(self, wid: int) -> list[dict]:
        if wid == 1:
            return [{'element_index': 0, 'role': 'AXWindow', 'label': MAIN['title'], 'depth': 0},
                    {'element_index': 1, 'role': 'AXButton', 'label': self.new_mail_label, 'depth': 1,
                     'element_token': '1:1'},
                    {'role': 'AXTable', 'label': 'Message List', 'depth': 4}]
        form = self.forms[wid]
        out: list[dict] = []

        def add(role, label, value=None, parent=None, depth=1):
            out.append({'element_index': len(out), 'role': role, 'label': label, 'value': value,
                        'parent_index': parent, 'depth': depth, 'element_token': f'{wid}:{len(out)}'})
            return len(out) - 1

        root = add('AXWindow', self.windows[wid]['title'], depth=0)
        if 'start' in form:
            add('AXButton', 'Send' if form['attendees'] else 'Save', parent=root)
            add('AXButton', 'Discard', parent=root)
            for key, label in {'subject': 'Subject', 'start': 'Start', 'end': 'End', 'location': 'Location', 'body': 'Message body', 'attendees': 'Required attendees'}.items():
                add('AXTextField', label, form[key], root, 2)
            return out
        add('AXButton', 'Send', parent=root)
        add('AXButton', 'Discard', parent=root)
        for field, label in (('to', 'To Recipients'), ('cc', 'Cc Recipients'), ('bcc', 'Bcc Recipients')):
            index = add('AXTextField', label, '￼', root, 2)
            for address in form[field]:
                add('AXStaticText', f'{address}, Presence Unknown', parent=index, depth=3)
        add('AXTextField', 'Subject', form['subject'], root, 2)
        add(send_mod.BODY_ROLE, send_mod.BODY_LABEL, form['body'], root, 2)
        add('AXMenuItem', 'Send', depth=3)
        return out

    def __call__(self, tool: str, args: dict) -> dict:
        self.calls.append((tool, args))
        if tool == 'list_windows':
            return {'windows': list(self.windows.values())}
        if tool == 'get_window_state':
            if args['window_id'] in self.unresolved:
                return {'elements': [], 'degraded_reason': 'ax_window_unresolved'}
            return {'elements': self.elements(args['window_id'])}
        if tool == 'click':
            wid, index = map(int, args['element_token'].split(':'))
            label = self.elements(wid)[index]['label']
            if wid == 1 and index == 1:
                self.open_url('mailto:?subject=&body=')
                return {'ok': True}
            if label in ('Save', 'Send'):
                if not self.front and not self.background:
                    return {'status': 'refused', 'refusal': {'code': 'background_unavailable'}}
                self.press(wid)
                return {'ok': True}
            if label == 'Discard':
                self.windows.pop(wid)
                self.forms.pop(wid)
                return {'ok': True}
            raise AssertionError(f'unexpected click on {label}')
        if tool == 'set_value':
            wid, index = map(int, args['element_token'].split(':'))
            label = self.elements(wid)[index]['label']
            if 'start' in self.forms[wid]:
                key = {'Subject': 'subject', 'Start': 'start', 'End': 'end', 'Location': 'location',
                       'Message body': 'body', 'Required attendees': 'attendees'}[label]
                self.forms[wid][key] = args['value']
            else:
                key = {'To Recipients': 'to', 'Cc Recipients': 'cc', 'Bcc Recipients': 'bcc',
                       'Subject': 'subject', 'Message body': 'body'}[label]
                self.forms[wid][key] = args['value'].split('; ') if key in ('to', 'cc', 'bcc') and args['value'] else ([] if key in ('to', 'cc', 'bcc') else args['value'])
            if self.corrupt and self.corrupt[0] == key:
                self.forms[wid][key] = self.corrupt[1]
            return {'ok': True}
        if tool == 'press_key' and args['key'] == 'tab':
            return {'ok': True}
        if tool == 'bring_to_front':
            self.front = True
            return {'ok': True}
        if tool == 'invoke_menu':
            if args['path'] == ['File', 'New', 'Event']:
                wid = self.next_id
                self.next_id += 1
                self.forms[wid] = {k: '' for k in ('subject', 'start', 'end', 'location', 'body', 'attendees')}
                self.windows[wid] = {'window_id': wid, 'title': f'New Event • {ACCOUNT}',
                                    'on_current_space': True, 'is_on_screen': True, 'bounds': {'width': 900, 'height': 800}}
                return {'ok': True}
            if args['path'] == ['Draft', 'Send']:
                self.press(args['window_id'])
                return {'ok': True}
            raise AssertionError(f'unexpected menu {args["path"]}')
        raise AssertionError(f'unexpected tool {tool}')

    def press(self, wid: int) -> None:
        self.press_count += 1
        form = self.forms[wid]
        if self.on_send == 'stays_open':
            return
        self.windows.pop(wid)
        if self.on_send == 'sends' and 'start' in form:
            self.mailbox.events.append(EventRow(form['subject'], int(datetime.fromisoformat(form['start']).timestamp())))
        elif self.on_send == 'sends':
            self.mailbox.sent.append(SentRow(ACCOUNT, ', '.join(form['to'] + form['cc'] + form['bcc']), form['subject'],
                                             int(self.clock.t) + 30, 'hxstore-key:42'))

    def presses(self) -> int:
        return self.press_count


MAIL = dict(to=['person-a@example.test'], cc=[ACCOUNT], bcc=[ACCOUNT],
            subject='subject-001', body='Line one.\nLine two.')


class Harness:
    def __init__(self, out: Path, on_send='sends', corrupt=None, idle=600.0, sent=(), events=()):
        self.clock = Clock()
        self.mailbox = FakeMailbox(sent, events)
        self.fake = FakeOutlook(self.clock, self.mailbox, on_send, corrupt)
        self.idle = [idle]
        self.handler = send_mod.BUNDLE.lower()
        self.transport = None
        self.previous = 'com.example.editor'
        self.front_idle = 600
        self.frontmost = lambda: self.previous
        self.carr_calls: list[tuple[str, dict]] = []
        self.ports = Ports(open_form=lambda item: send_mod.open_form(item, ui.Waits(settle_seconds=0,
                                                                                   poll_seconds=0,
                                                                                   new_window_seconds=0)),
                           mailbox=self.mailbox, idle_seconds=lambda: self.idle[0] if len(self.idle) == 1
                           else self.idle.pop(0), carr=self.carr, now=self.clock.now, sleep=self.clock.sleep,
                           out=out, close_seconds=30, confirm_seconds=300, poll_seconds=20)

    def carr(self, verb: str, args: dict) -> dict:
        self.carr_calls.append((verb, args))
        if verb == 'next-signals':
            return {'count': 0}
        if verb == 'mail-contact-policy':
            return {'recipients': [{'email': email, 'blocked': False} for email in args['emails']]}
        if verb == 'get-call-context':
            return {'deals': [{'id': '11111111-2222-3333-4444-555555555555', 'name': 'Synthetic deal',
                               'participants': [{'email': 'person-a@example.test'}]}]}
        if verb == 'find':
            return {'parties': [{'name': 'client-001', 'ref': 'C-1', 'merged': False}]}
        return {'ok': True}

    def send(self, key='key-1', record=None, send_requested=True, **overrides):
        spec = {**MAIL, **overrides}
        with patch.object(send_mod, 'account', lambda: ACCOUNT), patch.object(ui, 'cua', self.transport or self.fake), patch.object(ui, 'outlook_pid', lambda: 42), \
                patch.object(send_mod, '_mailto_handler', lambda: self.handler), \
                patch.object(send_mod, '_open_url', self.fake.open_url), \
                patch.object(send_mod, '_idle_seconds', lambda: self.front_idle() if callable(self.front_idle) else self.front_idle), patch.object(send_mod, '_frontmost', lambda: self.frontmost()), \
                patch.object(send_mod, '_activate', lambda bundle: self.fake.calls.append(('activate', bundle))), \
                patch.object(send_mod.time, 'sleep', lambda s: None):
            return send_mod.send(spec['to'], spec['cc'], spec['bcc'], spec['subject'], spec['body'],
                                 idempotency_key=key, record=record, ports=self.ports,
                                 **({} if send_requested is None else {'send_requested': send_requested}))


EVENT = dict(subject='event-001', start=datetime(2030, 1, 2, 15, tzinfo=timezone.utc),
             end=datetime(2030, 1, 2, 16, tzinfo=timezone.utc), location='Room 1', body='Event details.',
             attendees=['person-a@example.test'])


def event(h, key='event-key', send_requested=True, **overrides):
    with patch.object(send_mod, 'account', lambda: ACCOUNT), patch.object(ui, 'cua', h.fake), \
            patch.object(ui, 'outlook_pid', lambda: 42), patch.object(send_mod.time, 'sleep', lambda _: None), \
            patch.object(send_mod, '_idle_seconds', lambda: 600), patch.object(send_mod, '_frontmost', lambda: 'com.example.editor'), \
            patch.object(send_mod, '_activate', lambda _: None):
        return send_mod.create_event(**{**EVENT, **overrides}, idempotency_key=key,
                                     record='client-001', ports=h.ports,
                                     **({} if send_requested is None else {'send_requested': send_requested}))


class SendTests(unittest.TestCase):
    def setUp(self):
        self.enterContext(patch.object(ui, 'screen_locked', return_value=False))
        self.tmp = tempfile.TemporaryDirectory()
        self.out = Path(self.tmp.name) / 'out'
        self.home = Path(self.tmp.name) / 'home'
        self.repo = self.home.parent / 'repo'
        self.config = write_settings(self.home, self.repo, account=ACCOUNT, internal_domain='company.test')
        self.enterContext(patch.object(send_mod, 'load_settings', lambda: load_settings(home=self.home)))
        self.enterContext(patch.object(ui, 'load_settings', lambda: load_settings(home=self.home)))
        self.enterContext(patch.object(ui, 'screen_locked', return_value=False))
        self.dialog = self.enterContext(patch.object(send_mod.subprocess, 'run',
            return_value=subprocess.CompletedProcess(['osascript'], 0, 'true\n', '')))

    def tearDown(self):
        self.tmp.cleanup()

    def ledger(self) -> list[dict]:
        path = self.out / send_mod.LEDGER
        return [json.loads(line) for line in path.read_text().splitlines()] if path.exists() else []

    def test_pressed_new_mail_button_completes_the_send_flow(self):
        h = Harness(self.out)
        h.handler = 'com.example.browser'
        h.fake.new_mail_label = 'New Mail, pressed'
        self.assertEqual(h.send().state, State.DONE)
        self.assertEqual(h.fake.presses(), 1)
        self.assertEqual(h.mailbox.sent[0].subject, MAIL['subject'])

    def test_new_mail_rule_button_does_not_open_a_compose_window(self):
        h = Harness(self.out)
        h.handler = 'com.example.browser'
        h.fake.new_mail_label = 'New Mail Rule'
        self.assertEqual(h.send().state, State.FAILED)
        self.assertEqual(h.fake.forms, {})
        self.assertEqual(h.fake.presses(), 0)

    def test_default_call_prepares_a_draft_without_pressing_send(self):
        h = Harness(self.out)
        result = h.send(send_requested=None)
        self.assertEqual(result.state.value, 'draft')
        self.assertEqual(h.fake.presses(), 0)
        self.assertEqual(len(h.fake.forms), 1)
        self.assertEqual(self.ledger(), [])
        self.dialog.assert_not_called()

    def test_cancel_confirmation_leaves_draft_without_dispatch(self):
        self.dialog.return_value.stdout = 'false\n'
        h = Harness(self.out)
        result = h.send()
        self.assertEqual(result.state, State.DRAFT)
        self.assertEqual(h.fake.presses(), 0)
        self.assertEqual(len(h.fake.forms), 1)
        self.assertEqual(self.ledger(), [])
        self.assertFalse(any(verb == 'log-activity' for verb, _ in h.carr_calls))

    def test_confirmation_failures_leave_drafts_for_mail_and_events(self):
        for i, failure in enumerate((subprocess.CalledProcessError(1, 'osascript'),
                subprocess.TimeoutExpired('osascript', 125), OSError('dialog unavailable'))):
            for dispatch in (lambda h: h.send(), lambda h: event(h)):
                with self.subTest(failure=type(failure).__name__, dispatch=dispatch):
                    h = Harness(self.out / f'{i}-{id(dispatch)}')
                    self.dialog.side_effect = failure
                    self.assertEqual(dispatch(h).state, State.DRAFT)
                    self.assertEqual(h.fake.presses(), 0)
                    self.assertEqual(len(h.fake.forms), 1)
                    self.assertFalse((h.ports.out / send_mod.LEDGER).exists())

    def test_dialog_timeout_or_unrecognized_reply_never_dispatches(self):
        for i, reply in enumerate(('false\n', '', 'Send', 'true\nfalse')):
            with self.subTest(reply=reply):
                self.dialog.return_value.stdout = reply
                h = Harness(self.out / str(i))
                self.assertEqual(h.send().state, State.DRAFT)
                self.assertEqual(h.fake.presses(), 0)
                self.assertEqual(len(h.fake.forms), 1)

    def test_approval_shows_exact_account_recipients_and_subject_before_send(self):
        h = Harness(self.out)
        subject = 'Synthetic "quote" \\ path café'
        def approve(command, **kwargs):
            self.assertEqual(command, ['osascript', '-'])
            self.assertEqual(kwargs['timeout'], 125)
            script = kwargs['input']
            message = json.loads(script.split('display dialog ', 1)[1].split(' with title ', 1)[0])
            self.assertEqual(message, 'Account: sender@example.test\nTo: person-a@example.test\n'
                             'Cc: sender@example.test\nBcc: sender@example.test\nSubject: ' + subject)
            self.assertIn('buttons {"Cancel", "Send"} default button "Cancel"', script)
            self.assertIn('cancel button "Cancel" giving up after 120', script)
            self.assertIn('not (gave up of answer)', script)
            self.assertIn('button returned of answer is "Send"', script)
            self.assertEqual(h.fake.presses(), 0)
            self.assertEqual(next(iter(h.fake.forms.values())), dict(to=['person-a@example.test'],
                cc=['sender@example.test'], bcc=['sender@example.test'], subject=subject, body=MAIL['body']))
            return subprocess.CompletedProcess(command, 0, 'true\n', '')
        self.dialog.side_effect = approve
        self.assertEqual(h.send(subject=subject, cc=['sender@example.test'], bcc=['sender@example.test']).state, State.DONE)
        self.assertEqual(h.fake.presses(), 1)
        self.dialog.assert_called_once()

    def test_edit_during_confirmation_invalidates_approval(self):
        for field, value in (('subject', 'changed'), ('body', 'changed'), ('to', ['other@example.test'])):
            with self.subTest(field=field):
                h = Harness(self.out / field)
                def approve(command, **kwargs):
                    next(iter(h.fake.forms.values()))[field] = value
                    return subprocess.CompletedProcess(command, 0, 'true\n', '')
                self.dialog.side_effect = approve
                self.assertEqual(h.send().state, State.DRAFT)
                self.assertEqual(h.fake.presses(), 0)

    def test_approval_click_allows_fallback_but_later_input_blocks_it(self):
        sleep = time.sleep
        for resumed in (False, True):
            with self.subTest(resumed=resumed):
                h = Harness(self.out / str(resumed))
                def approve(command, **kwargs):
                    clicked = time.monotonic()
                    def idle():
                        sampled = time.monotonic() - clicked
                        sleep(0.01)
                        return sampled
                    h.front_idle = idle
                    return subprocess.CompletedProcess(command, 0, 'true\n', '')
                self.dialog.side_effect = approve
                original = h.fake.__call__
                def transport(tool, args):
                    if resumed and tool == 'bring_to_front':
                        h.front_idle = 0
                    return original(tool, args)
                h.transport = transport
                result = h.send()
                self.assertEqual(result.state, State.NOT_IDLE if resumed else State.DONE)
                self.assertEqual(h.fake.presses(), 0 if resumed else 1)


    def test_eleventh_requested_send_is_refused_by_daily_cap(self):
        h = Harness(self.out)
        for i in range(10):
            self.assertTrue(h.send(key=f'cap-{i}', subject=f'Individual note {i}').ok)
        result = h.send(key='cap-11', subject='Individual note eleven')
        self.assertEqual(result.reason, 'daily_cap')
        self.assertEqual(h.fake.press_count, 10)

    def test_daily_cap_uses_the_configured_local_date(self):
        write_settings(self.home, self.repo, account=ACCOUNT, internal_domain='company.test', timezone='Asia/Tokyo')
        h = Harness(self.out)
        h.clock.t = datetime(2030, 1, 2, 14, 59, tzinfo=timezone.utc).timestamp()
        for i in range(10):
            self.assertTrue(h.send(key=f'cap-{i}', subject=f'Individual note {i}').ok)
        self.assertEqual(h.send(key='eleventh', subject='Eleventh').reason, 'daily_cap')
        h.clock.t = datetime(2030, 1, 2, 15, 1, tzinfo=timezone.utc).timestamp()
        self.assertEqual(h.send(key='next-day', subject='Next local day').state, State.DONE)

    def test_do_not_contact_refuses_every_recipient_field(self):
        for field in ('to', 'cc', 'bcc'):
            with self.subTest(field=field):
                h = Harness(self.out / field)
                original = h.ports.carr
                def verb(name, args):
                    if name == 'mail-contact-policy':
                        return {'recipients': [
                            {'email': email, 'blocked': email == 'person-a@example.test'}
                            for email in args['emails']]}
                    return original(name, args)
                h.ports.carr = verb
                spec = {'to': [ACCOUNT], 'cc': [], 'bcc': [], field: ['person-a@example.test']}
                result = h.send(**spec)
                self.assertEqual(result.reason, 'do_not_contact')
                self.assertEqual(h.fake.press_count, 0)
                self.assertEqual(h.mailbox.reads, 0)




    def test_several_external_recipients_send(self):
        h = Harness(self.out)
        result = h.send(to=['person-a@example.test', 'other@example.test'], cc=['third@example.test'])
        self.assertEqual(result.state, State.DONE)
        self.assertEqual(h.fake.press_count, 1)

    def test_unreadable_suppression_fails_closed_for_mail_and_invites(self):
        replies = [None, {}, {'recipients': []}, {'recipients': [{'email': 'person-a@example.test'}]},
                   {'recipients': [{'email': 'person-a@example.test', 'blocked': 'false'}]}]
        for i, reply in enumerate(replies):
            for kind in ('mail', 'invite'):
                with self.subTest(reply=reply, kind=kind):
                    h = Harness(self.out / f'{i}-{kind}')
                    original = h.ports.carr
                    h.ports.carr = lambda name, args: (reply if
                        name == 'mail-contact-policy' else original(name, args))
                    result = h.send() if kind == 'mail' else event(h)
                    self.assertEqual(result.reason, 'contact_policy_unreadable')
                    self.assertEqual(h.fake.press_count, 0)
                    self.assertEqual(h.mailbox.reads, 0)

    def test_do_not_contact_blocks_invite(self):
        h = Harness(self.out)
        original = h.ports.carr
        h.ports.carr = lambda name, args: ({'recipients': [
            {'email': 'person-a@example.test', 'blocked': True}]} if
            name == 'mail-contact-policy' else original(name, args))
        self.assertEqual(event(h).reason, 'do_not_contact')
        self.assertEqual(h.fake.press_count, 0)



    def test_default_calendar_call_prepares_a_draft_without_inviting(self):
        h = Harness(self.out)
        result = event(h, send_requested=None)
        self.assertEqual(result.state, State.DRAFT)
        self.assertEqual(h.fake.presses(), 0)
        self.assertEqual(h.mailbox.reads, 0)
        self.assertEqual(self.ledger(), [])

    def test_send_intent_must_be_a_boolean(self):
        with self.assertRaises(ValueError):
            Harness(self.out).send(send_requested='false')

    def test_transport_timeout_never_exposes_message_in_diagnostics(self):
        h = Harness(self.out)
        h.fake.open_url = send_mod._open_url
        stderr, stdout, logs = StringIO(), StringIO(), StringIO()
        handler = logging.StreamHandler(logs)
        logging.getLogger().addHandler(handler)
        def timeout(command, **kwargs):
            raise subprocess.TimeoutExpired(command, 60, output=MAIL['body'], stderr=MAIL['subject'])
        path = Path(self.tmp.name) / 'input.json'
        path.write_text(json.dumps({**MAIL, 'idempotency_key': 'timeout-key'}))
        path.chmod(0o600)
        sender = send_mod.send
        def dispatch(*args, **kwargs):
            with patch.object(send_mod, 'send', sender):
                return h.send()
        try:
            with redirect_stderr(stderr), redirect_stdout(stdout), \
                    patch.object(send_mod.subprocess, 'run', timeout), \
                    patch.object(send_mod, 'send', dispatch):
                try:
                    code = send_mod.main(['send', '--send', '--json', str(path)])
                except Exception:
                    traceback.print_exc()
                    code = 1
        finally:
            logging.getLogger().removeHandler(handler)
        diagnostics = stderr.getvalue() + stdout.getvalue() + logs.getvalue()
        diagnostics += ''.join(p.read_text() for p in self.out.glob('*') if p.is_file())
        for sentinel in (*MAIL['to'], *MAIL['cc'], *MAIL['bcc'], MAIL['subject'],
                         'Line one.', 'Line two.', 'mailto:'):
            self.assertNotIn(sentinel, diagnostics)
        self.assertEqual(code, 1)
        self.assertRegex(stdout.getvalue(), r'transport_TimeoutExpired_[0-9a-f]{12}')

    def test_configured_internal_domain_allows_one_external_recipient(self):
        write_settings(self.home, self.repo, account=ACCOUNT, internal_domain='practice.test')
        result = Harness(self.out).send(to=['person-a@example.test', 'colleague@practice.test'])
        self.assertEqual(result.state, State.DONE)

    def test_account_comes_from_private_settings(self):
        self.assertEqual(send_mod.account(), ACCOUNT)
        write_settings(self.home, self.repo, account='another@practice.test')
        self.assertEqual(send_mod.account(), 'another@practice.test')
        self.config.chmod(0o644)
        with self.assertRaises(ValueError) as refusal:
            send_mod.account()
        self.assertIn(str(self.config), str(refusal.exception))

    def test_sends_once_and_confirms_from_sent_items(self):
        h = Harness(self.out)
        result = h.send(record='client-001')
        self.assertEqual((result.state, result.mode), (State.DONE, 'front'))
        self.assertEqual(h.fake.presses(), 1)
        self.assertEqual([r['state'] for r in self.ledger()], ['pressing', 'done'])
        self.assertEqual(stat.S_IMODE(os.stat(self.out / send_mod.LEDGER).st_mode), 0o600)
        self.assertIn(('activate', 'com.example.editor'), h.fake.calls)
        logged = [args for verb, args in h.carr_calls if verb == 'log-activity']
        self.assertEqual(len(logged), 1)
        self.assertEqual((logged[0]['ref'], logged[0]['kind'], logged[0]['detail']),
                         ('C-1', 'email_out', MAIL['body']))
        self.assertEqual(result.logged, ('C-1',))
        self.assertEqual(logged[0].get('email_identity'),
                         {'mailbox_owner': 'fixture-owner', 'mailbox_account': ACCOUNT, 'item_id': 'hxstore-key:42'})

    def test_send_waits_for_store_identity_before_logging(self):
        h = Harness(self.out)
        snapshot = h.mailbox.snapshot
        h.mailbox.snapshot = lambda: replace(snapshot(),
            sent=tuple(replace(row, item_id=None) for row in h.mailbox.sent))
        result = h.send(record='client-001')
        self.assertEqual(result.state, State.PRESSED_UNCONFIRMED)
        self.assertFalse(any(verb == 'log-activity' for verb, _ in h.carr_calls))

    def test_field_read_back_mismatch_discards_and_never_presses(self):
        h = Harness(self.out, corrupt=('subject', 'subject-00'))
        result = h.send()
        self.assertEqual((result.state, result.reason), (State.FIELD_MISMATCH, 'mismatch:subject'))
        self.assertEqual(h.fake.presses(), 0)
        self.assertEqual(h.fake.forms, {})
        self.assertEqual(self.ledger(), [])

    def test_dropped_recipient_is_a_mismatch(self):
        h = Harness(self.out, corrupt=('bcc', []))
        self.assertEqual(h.send().reason, 'mismatch:bcc')
        self.assertEqual(h.fake.presses(), 0)

    def test_duplicate_key_is_refused_before_outlook_is_touched(self):
        h = Harness(self.out)
        self.assertEqual(h.send().state, State.DONE)
        calls = len(h.fake.calls)
        again = h.send(subject='subject-002')
        self.assertEqual(again.state, State.DUPLICATE_KEY)
        self.assertEqual(len(h.fake.calls), calls)
        self.assertEqual(h.fake.presses(), 1)

    def test_uncertain_send_with_new_key_is_still_refused(self):
        h = Harness(self.out, on_send='closes_without_sending')
        self.assertEqual(h.send().state, State.PRESSED_UNCONFIRMED)
        self.assertEqual(h.send(key='new-key', body='changed body').state, State.DUPLICATE_KEY)
        self.assertEqual(h.fake.presses(), 1)

    def test_message_already_in_sent_items_is_refused(self):
        earlier = SentRow(ACCOUNT, 'person-a@example.test', 'Subject-001', int(NOW) - 3600)
        h = Harness(self.out, sent=[earlier])
        result = h.send(key='key-2')
        self.assertEqual(result.state, State.ALREADY_IN_MAILBOX)
        self.assertEqual(h.fake.calls, [])

    def test_sent_row_with_unreadable_recipients_still_refuses(self):
        h = Harness(self.out, sent=[SentRow(ACCOUNT, None, 'subject-001', int(NOW) - 60)])
        self.assertEqual(h.send().state, State.ALREADY_IN_MAILBOX)

    def test_old_or_other_sender_rows_do_not_refuse(self):
        rows = [SentRow(ACCOUNT, 'person-a@example.test', 'subject-001', int(NOW) - 2 * 86400),
                SentRow('person-a@example.test', None, 'subject-001', int(NOW) - 60),
                SentRow(ACCOUNT, 'person-z@example.test', 'subject-001', int(NOW) - 60)]
        self.assertEqual(Harness(self.out, sent=rows).send().state, State.DONE)

    def test_compose_not_closing_after_the_press_is_not_retried(self):
        h = Harness(self.out, on_send='stays_open')
        result = h.send()
        self.assertEqual(result.state, State.WINDOW_NOT_CLOSED)
        self.assertEqual(h.fake.presses(), 1)
        self.assertEqual(len(h.fake.forms), 1)
        self.assertEqual([r['state'] for r in self.ledger()], ['pressing', 'window_not_closed'])
        self.assertEqual(h.send(key='key-1').state, State.DUPLICATE_KEY)
        self.assertEqual(h.fake.presses(), 1)

    def test_pressed_but_not_in_sent_items_is_its_own_result(self):
        h = Harness(self.out, on_send='closes_without_sending')
        result = h.send(record='client-001')
        self.assertEqual((result.state, result.reason), (State.PRESSED_UNCONFIRMED, 'not_in_mailbox_yet'))
        self.assertEqual([r['state'] for r in self.ledger()], ['pressing', 'pressed_unconfirmed'])
        self.assertGreaterEqual(h.mailbox.reads, 300 // 20)
        self.assertFalse([v for v, _ in h.carr_calls if v == 'log-activity'])
        self.assertEqual(h.send().state, State.DUPLICATE_KEY)

    def test_a_draft_row_does_not_confirm_a_send(self):
        draft = SentRow('person-a@example.test', None, 'subject-001', int(NOW))
        h = Harness(self.out, on_send='closes_without_sending')
        h.mailbox.sent.append(draft)
        self.assertEqual(h.send().state, State.PRESSED_UNCONFIRMED)

    def test_idle_guard_blocks_before_the_window_opens(self):
        h = Harness(self.out, idle=120.0)
        self.assertEqual((h.send().state, h.fake.calls), (State.NOT_IDLE, []))

    def test_idle_guard_rechecks_before_the_press(self):
        h = Harness(self.out)
        h.idle[:] = [600.0, 10.0]
        result = h.send()
        self.assertEqual(result.state, State.NOT_IDLE)
        self.assertEqual((h.fake.presses(), h.fake.forms, self.ledger()), (0, {}, []))
        h.idle[:] = [600.0]
        self.assertEqual(h.send().state, State.DONE)

    def test_unreadable_idle_time_fails_closed(self):
        h = Harness(self.out)
        h.ports.idle_seconds = lambda: None
        self.assertEqual(h.send().reason, 'idle_time_unreadable')

    def test_unreadable_mailbox_fails_closed(self):
        h = Harness(self.out)
        h.mailbox.broken = True
        self.assertEqual((h.send().reason, h.fake.calls), ('mailbox_unreadable', []))

    def test_wrong_account_compose_is_discarded(self):
        h = Harness(self.out)
        original = h.fake.open_url

        def other_account(url):
            original(url)
            wid = max(h.fake.windows)
            h.fake.windows[wid]['title'] = 'subject-001 • other@example.test'
        h.fake.open_url = other_account
        result = h.send()
        self.assertEqual((result.state, result.reason), (State.FAILED, 'wrong_account'))
        self.assertEqual((h.fake.presses(), h.fake.forms), (0, {}))

    def test_failed_activity_log_exits_nonzero_and_never_resends(self):
        for failure in ('reply', 'exception'):
            with self.subTest(failure=failure):
                h = Harness(self.out / failure)
                original = h.ports.carr
                def failed_log(verb, args):
                    if verb == 'log-activity':
                        if failure == 'exception':
                            raise OSError('synthetic-log-failure')
                        return {'ok': False}
                    return original(verb, args)
                h.ports.carr = failed_log
                result = h.send(record='client-001')
                self.assertFalse(result.ok)
                self.assertTrue(result.state.pressed)
                self.assertEqual(result.state.value, 'activity_log_failed')
                self.assertEqual(result.reason, 'confirmed_in_mailbox:log_failed')
                self.assertEqual(result.logged, ('log_failed',))
                path = Path(self.tmp.name) / 'input.json'
                path.write_text(json.dumps({**MAIL, 'idempotency_key': 'key-1'}))
                path.chmod(0o600)
                stdout = StringIO()
                with redirect_stdout(stdout), patch.object(send_mod, 'send', return_value=result):
                    self.assertEqual(send_mod.main(['send', '--json', str(path)]), 4)
                self.assertIn('activity_log_failed confirmed_in_mailbox:log_failed', stdout.getvalue())
                self.assertEqual(h.send().state, State.DUPLICATE_KEY)
                self.assertEqual(h.send(key='new-key').state, State.DUPLICATE_KEY)
                self.assertEqual(h.fake.presses(), 1)
                self.assertEqual(len(h.mailbox.sent), 1)

    def test_unmatched_record_still_reports_the_send(self):
        h = Harness(self.out)
        original = h.carr
        h.carr = lambda verb, args: ({'parties': []} if verb == 'find' else original(verb, args))
        h.ports.carr = h.carr
        result = h.send(record='client-404')
        self.assertEqual((result.state, result.logged), (State.DONE, ('record_not_matched',)))

    def test_default_adapter_provides_mailbox_and_record_ports(self):
        ports = send_mod.default_ports(self.repo)
        self.assertTrue(callable(ports.carr))
        self.assertTrue(callable(ports.mailbox.snapshot))

    def test_default_adapter_uses_configured_state_and_credential_pointer(self):
        ports = send_mod.default_ports()
        self.assertEqual(ports.out, self.home / '.local/state/carr/outlook-send')
        self.dialog.return_value.stdout = '{"ok": true}'
        self.assertEqual(ports.carr('find', {'query': 'fixture'}), {'ok': True})
        self.assertEqual(self.dialog.call_args.kwargs['env']['CARR_MCP_ENV'],
                         str((self.home / '.config/carr/mcp-tokens.env').resolve()))
        self.assertEqual(self.dialog.call_args.kwargs['cwd'], self.repo)

    def test_legacy_draft_keeps_mailto_bytes_and_refuses_missing_settings_before_open(self):
        spec = importlib.util.spec_from_file_location('outlook_draft_fixture', ROOT / 'bin/outlook-draft.py')
        draft = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(draft)
        self.assertEqual(draft.build_url({'to': ['recipient@example.test'], 'subject': 'A test',
                                          'body': 'One.\nTwo.', 'cc': ACCOUNT}),
                         'mailto:recipient@example.test?subject=A%20test&body=One.%0ATwo.&cc=sender%40example.test')
        self.config.unlink()
        with patch.object(draft, 'load_settings', lambda: load_settings(home=self.home)), \
                patch.object(sys, 'argv', ['outlook-draft.py', '--to', 'recipient@example.test', '--subject', 'A test']), \
                patch.object(draft.subprocess, 'run') as command:
            with self.assertRaises(ValueError) as refusal:
                draft.main()
            self.assertIn(str(self.config), str(refusal.exception))
        command.assert_not_called()

    def test_cua_refusal_is_a_failure_before_press(self):
        h = Harness(self.out)
        original = h.fake.__call__
        def refused(tool, args):
            if tool == 'get_window_state' and args['window_id'] != 1:
                return {'status': 'refused', 'refusal': {'code': 'window_unavailable'}}
            return original(tool, args)
        with patch.object(ui, 'cua', refused), patch.object(send_mod, 'account', lambda: ACCOUNT):
            with self.assertRaises(send_mod.UiFailure):
                send_mod.ComposeWindow(42, 100, ui.Waits()).elements()

    def test_event_with_attendees_is_saved_once_and_logged(self):
        h = Harness(self.out)
        result = event(h)
        self.assertEqual(result.state, State.DONE)
        logs = [args for verb, args in h.carr_calls if verb == 'log-activity']
        self.assertEqual(len(logs), 1)
        self.assertEqual(logs[0]['kind'], 'meeting')
        self.assertIn(EVENT['body'], logs[0]['detail'])
        self.assertEqual(event(h).state, State.DUPLICATE_KEY)
        self.assertEqual(len(h.mailbox.events), 1)

    def test_event_without_attendees_saves_without_invitations(self):
        h = Harness(self.out)
        self.assertEqual(event(h, attendees=[]).state, State.DONE)
        self.assertEqual(h.fake.presses(), 1)
        labels = [h.fake.calls[i][1] for i in range(len(h.fake.calls)) if h.fake.calls[i][0] == 'click']
        self.assertTrue(labels)

    def test_existing_calendar_event_prevents_opening_form(self):
        h = Harness(self.out, events=[EventRow(EVENT['subject'], int(EVENT['start'].timestamp()))])
        self.assertEqual(event(h).state, State.ALREADY_IN_MAILBOX)
        self.assertEqual(h.fake.calls, [])

    def test_event_mismatch_discards_without_inviting(self):
        h = Harness(self.out, corrupt=('location', 'wrong room'))
        result = event(h)
        self.assertEqual((result.state, result.reason), (State.FAILED, 'event_field_mismatch:location'))
        self.assertEqual((h.fake.presses(), h.fake.forms, self.ledger()), (0, {}, []))

    def test_event_unconfirmed_is_never_repeated_under_another_key(self):
        h = Harness(self.out, on_send='closes_without_sending')
        self.assertEqual(event(h).state, State.PRESSED_UNCONFIRMED)
        self.assertEqual(event(h, key='other', body='changed').state, State.DUPLICATE_KEY)
        self.assertEqual(h.fake.presses(), 1)

    def test_background_send_does_not_front_the_app(self):
        h = Harness(self.out)
        h.fake.background = True
        self.assertEqual(h.send().mode, 'background')
        self.assertFalse(any(tool == 'bring_to_front' for tool, _ in h.fake.calls))
        self.assertEqual(h.fake.presses(), 1)

    def test_accepted_background_noop_never_falls_back_to_another_press(self):
        h = Harness(self.out, on_send='stays_open')
        h.fake.background = True
        self.assertEqual(h.send().state, State.WINDOW_NOT_CLOSED)
        self.assertEqual(h.fake.presses(), 1)
        self.assertFalse(any(tool == 'bring_to_front' for tool, _ in h.fake.calls))

    def test_invalid_event_times_do_not_open_a_form(self):
        h = Harness(self.out)
        for overrides in ({'end': EVENT['start']}, {'start': EVENT['start'].replace(tzinfo=None)}):
            with self.assertRaises(ValueError):
                event(h, **overrides)
        self.assertEqual(h.fake.calls, [])

    def test_cli_refuses_a_public_message_file(self):
        path = Path(self.tmp.name) / 'message.json'
        path.write_text(json.dumps({**MAIL, 'idempotency_key': 'cli-key'}))
        path.chmod(0o644)
        with patch.object(send_mod, 'send') as sender:
            self.assertEqual(send_mod.main(['send', '--json', str(path)]), 1)
            sender.assert_not_called()

    def test_empty_idempotency_key_is_rejected(self):
        with self.assertRaises(ValueError):
            Harness(self.out).send(key='')

    def test_send_finds_the_exact_recipient_record_when_not_supplied(self):
        h = Harness(self.out)
        h.ports.contacts = lambda: [('person-a@example.test', 'client-001', 'C-1')]
        result = h.send()
        self.assertEqual(result.logged, ('C-1',))
        self.assertTrue(any(verb == 'find' for verb, _ in h.carr_calls))

    def test_non_outlook_handler_uses_new_mail_button(self):
        h = Harness(self.out)
        h.handler = 'com.example.browser'
        self.assertEqual(h.send().state, State.DONE)
        self.assertEqual(h.fake.presses(), 1)
        self.assertTrue(any(tool == 'click' and args.get('element_token') == '1:1'
                            for tool, args in h.fake.calls))

    def test_mailbox_with_twelve_toolbar_strips_allows_send(self):
        h = Harness(self.out)
        for wid in range(20, 32):
            h.fake.windows[wid] = {'window_id': wid, 'title': '', 'is_on_screen': False,
                                   'bounds': {'width': 1920, 'height': 30}}
        self.assertEqual(h.send().state, State.DONE)
        self.assertEqual(h.fake.presses(), 1)

    def test_mailbox_requires_both_controls(self):
        for missing in ('New Mail', 'Message List'):
            with self.subTest(missing=missing):
                h = Harness(self.out / missing)
                elements = h.fake.elements
                with patch.object(h.fake, 'elements', side_effect=lambda wid: [
                        e for e in elements(wid) if e.get('label') != missing]):
                    self.assertEqual(h.send().state, State.FAILED)
                self.assertEqual(h.fake.presses(), 0)

    def test_lone_draft_is_refused_without_quit_or_send(self):
        for kind in ('mail', 'event'):
            with self.subTest(kind=kind):
                h = Harness(self.out / kind)
                if kind == 'mail':
                    h.fake.open_url('mailto:person-z@example.test?subject=leave-alone')
                else:
                    h.fake('invoke_menu', {'path': ['File', 'New', 'Event']})
                del h.fake.windows[1]
                before = json.dumps(h.fake.forms, sort_keys=True)
                self.assertEqual(h.send().state, State.FAILED)
                self.assertEqual(h.fake.presses(), 0)
                self.assertEqual(json.dumps(h.fake.forms, sort_keys=True), before)
                self.assertFalse(any(tool == 'invoke_menu' and args.get('path') == ui.QUIT
                                     for tool, args in h.fake.calls))

    def test_existing_compose_is_left_untouched(self):
        h = Harness(self.out)
        h.fake.open_url('mailto:person-z@example.test?subject=other-draft&body=leave-alone')
        result = h.send()
        self.assertEqual((result.state, result.reason), (State.FAILED, 'compose_window_open'))
        self.assertEqual(h.fake.presses(), 0)
        self.assertEqual(len(h.fake.forms), 1)

    def test_unreadable_unassigned_window_does_not_hold_send(self):
        h = Harness(self.out)
        h.fake.windows[15] = {'window_id': 15, 'title': '', 'is_on_screen': False, 'on_current_space': None,
                              'bounds': {'x': 0, 'y': 580, 'width': 500, 'height': 500}}
        h.fake.unresolved.add(15)
        self.assertEqual(h.send().state, State.DONE)
        self.assertEqual(h.fake.presses(), 1)

    def test_untitled_compose_and_unassigned_shape_with_draft_controls_hold_send(self):
        for title, bounds, on_screen, space in (
                ('', {'x': 298, 'y': 52, 'width': 917, 'height': 911}, True, True),
                ('', {'x': 0, 'y': 580, 'width': 500, 'height': 500}, False, None)):
            with self.subTest(bounds=bounds):
                h = Harness(self.out / str(bounds['width']))
                h.fake.open_url('mailto:person-z@example.test?subject=&body=leave-alone')
                h.fake.windows[100].update(title=title, bounds=bounds, is_on_screen=on_screen,
                                           on_current_space=space)
                result = h.send()
                self.assertEqual((result.state, result.reason), (State.FAILED, 'compose_window_open'))
                self.assertEqual(h.fake.presses(), 0)
                self.assertEqual(len(h.fake.forms), 1)

    def test_failed_discard_is_reported(self):
        h = Harness(self.out, corrupt=('subject', 'changed'))
        with patch.object(send_mod.ComposeWindow, 'discard', lambda _: None):
            self.assertEqual(h.send().reason, 'discard_failed:mismatch:subject')
        self.assertEqual(h.fake.presses(), 0)

    def test_vendor_reference_is_accepted(self):
        h = Harness(self.out)
        self.assertEqual(h.send(record='V-CPA-001').logged, ('V-CPA-001',))

    def test_decoder_reads_only_sent_items_and_removes_private_copy(self):
        home = Path(self.tmp.name) / 'home'
        repo = Path(self.tmp.name) / 'checkout'
        (repo / '.git').mkdir(parents=True)
        workspaces = []
        write_settings(home, repo, account=ACCOUNT, internal_domain='company.test')
        vendor = home / 'carr-local/hxstore-reverse-engineering'
        vendor.mkdir(parents=True)
        store = home / 'Library/Group Containers/UBF8T346G9.Office/Outlook/Outlook 15 Profiles/Main Identity/HxStore.hxd'
        store.parent.mkdir(parents=True)
        store.write_bytes(b'fixture-store')
        def decode(command, **kwargs):
            work = Path(command[2]).parent
            workspaces.append(work)
            self.assertTrue(work.is_relative_to((repo / 'out/outlook-intake').resolve()))
            self.assertTrue(work.name.startswith('work-'))
            self.assertEqual(stat.S_IMODE(work.stat().st_mode), 0o700)
            self.assertEqual(stat.S_IMODE(Path(command[3]).stat().st_mode), 0o600)
            self.assertEqual(Path(command[2]).read_bytes(), b'fixture-store')
            self.assertEqual(stat.S_IMODE(Path(command[2]).stat().st_mode), 0o600)
            con = sqlite3.connect(command[3])
            con.executescript("""
                CREATE TABLE messages(id, sender, recipients, subject, sent_unix, message_id, local_keys, body, body_kind);
                CREATE TABLE message_folders(message_id, folder_id);
                CREATE TABLE folders(id, name);
                CREATE TABLE events(subject, start_unix);
                INSERT INTO folders VALUES(1, 'Sent Items'), (2, 'Drafts');
                INSERT INTO messages VALUES(1, 'sender@example.test', 'person-a@example.test', 'sent-001', 1800000000, '<sent-001@example.test>', '42', 'Synthetic body', 'full'),
                    (2, 'sender@example.test', 'person-a@example.test', 'draft-001', 1800000000, null, '43', null, 'preview'),
                    (3, 'sender@example.test', 'person-a@example.test', 'sent-001', 1800000001, '<sent-001@example.test>', '44', 'Synthetic preview', 'preview'),
                    (4, 'sender@example.test', 'person-a@example.test', 'header-001', 1800000000, '<header@example.test>', '45', null, null);
                INSERT INTO message_folders VALUES(1, 1), (2, 2), (3, 1), (4, 1);
                INSERT INTO events VALUES('event-001', 1893596400);
            """)
            con.close()
            return subprocess.CompletedProcess(command, 0)
        def copy(home_arg, work):
            self.assertEqual(home_arg, home)
            (work / 'store.hxd').write_bytes(b'fixture-store')
            (work / 'store.hxd').chmod(0o600)
        with patch('lib.outlook_intake._snapshot', side_effect=copy) as copier, patch.object(send_mod.subprocess, 'run', decode):
            snap = send_mod.DecodedMailbox(home, repo).snapshot()
        copier.assert_called_once()
        self.assertEqual([m.subject for m in snap.sent], ['sent-001', 'sent-001', 'header-001'])
        self.assertEqual([m.item_id for m in snap.sent], ['hxstore-key:42', 'hxstore-key:44', 'hxstore-key:45'])
        self.assertEqual(snap.sent[0].body_fingerprint, send_mod.body_fingerprint('Synthetic body'))
        self.assertIsNone(snap.sent[1].body_fingerprint)
        self.assertIsNone(snap.sent[2].body_fingerprint)
        mail = send_mod.Mail(('person-a@example.test',), (), (), 'sent-001', 'Synthetic body')
        with patch.object(send_mod, 'account', return_value=ACCOUNT):
            self.assertEqual(send_mod.confirmed_mail(snap, mail, NOW), 'hxstore-key:42')
            self.assertEqual(send_mod.confirmed_mail(snap, mail, NOW + 1), 'hxstore-key:44')
        self.assertEqual(snap.events, (EventRow('event-001', 1893596400),))
        self.assertFalse(any(work.exists() for work in workspaces))
        self.assertEqual(list((repo / 'out/outlook-intake').iterdir()), [])
        self.assertEqual(store.read_bytes(), b'fixture-store')

    def test_decoder_failure_removes_copies_outside_git(self):
        home = Path(self.tmp.name) / 'home'
        repo = Path(self.tmp.name) / 'checkout'
        repo.mkdir()
        write_settings(home, repo, account=ACCOUNT, internal_domain='company.test')
        vendor = home / 'carr-local/hxstore-reverse-engineering'
        vendor.mkdir(parents=True)
        store = home / 'Library/Group Containers/UBF8T346G9.Office/Outlook/Outlook 15 Profiles/Main Identity/HxStore.hxd'
        store.parent.mkdir(parents=True)
        store.write_bytes(b'synthetic-mailbox')
        workspaces = []
        def timeout(command, **kwargs):
            workspaces.append(Path(command[2]).parent)
            raise subprocess.TimeoutExpired(command, 1)
        from lib.outlook_intake import DecodeError
        with patch('lib.outlook_intake._snapshot'), patch.object(send_mod.subprocess, 'run', timeout):
            with self.assertRaises(DecodeError):
                send_mod.DecodedMailbox(home, repo).snapshot()
        self.assertTrue(workspaces)
        self.assertFalse(any(work.exists() for work in workspaces))
        self.assertEqual(list((repo / 'out/outlook-intake').iterdir()), [])



    def test_transport_exception_after_latching_key_is_not_retried(self):
        h = Harness(self.out)
        with patch.object(send_mod.ComposeWindow, 'press', side_effect=ui.CuaError('lost reply')):
            self.assertEqual(h.send().state, State.WINDOW_NOT_CLOSED)
        self.assertEqual(h.send().state, State.DUPLICATE_KEY)

    def test_typing_during_foreground_lookup_discards_without_taking_focus(self):
        h = Harness(self.out)
        def resumed_typing():
            h.front_idle = 0
            return h.previous
        h.frontmost = resumed_typing
        result = h.send()
        self.assertEqual(result.state, State.NOT_IDLE)
        self.assertEqual(h.fake.presses(), 0)
        self.assertEqual(h.fake.forms, {})
        self.assertFalse(any(tool == 'bring_to_front' for tool, _ in h.fake.calls))

    def test_typing_after_taking_focus_discards_and_restores_previous_app(self):
        h = Harness(self.out)
        original = h.fake.__call__
        def resumed_typing(tool, args):
            result = original(tool, args)
            if tool == 'bring_to_front':
                h.front_idle = 0
            return result
        h.transport = resumed_typing
        result = h.send()
        self.assertEqual(result.state, State.NOT_IDLE)
        self.assertEqual(h.fake.presses(), 0)
        self.assertEqual(h.fake.forms, {})
        self.assertIn(('activate', h.previous), h.fake.calls)

    def test_foreground_failures_always_restore_previous_app(self):
        for failed_tool in ('bring_to_front', 'invoke_menu'):
            with self.subTest(tool=failed_tool):
                h = Harness(self.out / failed_tool)
                original = h.fake.__call__
                def failure(tool, args):
                    result = original(tool, args) if tool != failed_tool else None
                    if tool == failed_tool:
                        raise subprocess.TimeoutExpired(['synthetic-transport'], 1)
                    return result
                h.transport = failure
                self.assertEqual(h.send().state, State.WINDOW_NOT_CLOSED)
                self.assertEqual(h.fake.presses(), 0)
                self.assertIn(('activate', h.previous), h.fake.calls)

    def test_front_fallback_requires_readable_previous_app(self):
        h = Harness(self.out)
        h.previous = None
        self.assertEqual(h.send().state, State.WINDOW_NOT_CLOSED)
        self.assertEqual(h.fake.presses(), 0)
        self.assertFalse(any(tool == 'bring_to_front' for tool, _ in h.fake.calls))

    def test_front_fallback_rechecks_idle_after_background_refusal(self):
        h = Harness(self.out)
        h.front_idle = 10
        self.assertEqual(h.send().state, State.NOT_IDLE)
        self.assertEqual(h.fake.forms, {})
        self.assertEqual(h.fake.presses(), 0)
        self.assertFalse(any(tool == 'bring_to_front' for tool, _ in h.fake.calls))

    def test_status_line_carries_no_address_or_subject(self):
        result = Harness(self.out).send(record='client-001')
        line = result.line('send')
        self.assertEqual(line, 'outlook-send done confirmed_in_mailbox mode=front logged=C-1')

    def test_invalid_address_is_refused_before_anything_runs(self):
        with self.assertRaises(ValueError):
            Harness(self.out).send(to=['not an address'])


class OutboxTests(unittest.TestCase):
    def test_module_entry_point_sends_submitted_reply_and_refuses_plain_mail(self):
        script = '''
import json
import runpy
import sys
from unittest.mock import Mock, patch
from lib import outlook_settings, outlook_runtime

sys.path.insert(0, 'ops')
fixtures = runpy.run_path('ops/outlook-send-selftest.py')
case = fixtures['OutboxTests']()
try:
    case.setUp()
    send = fixtures['send_mod']
    refused = send.send_submitted(send.Mail(('client@example.test',),
        ('partner@example.test',), (), 'Subject', 'Body'), ports=case.ports)
    assert (refused.state, refused.reason) == (send.State.REFUSED, 'submission_required')
    assert not case.sent
    with patch.object(outlook_settings, 'load_settings', return_value=case.settings), \\
         patch.object(case.worker, 'load_settings', return_value=case.settings), \\
         patch.object(send, 'default_ports', return_value=case.ports), \\
         patch.object(outlook_runtime, 'receipt_line', return_value='fixture receipt'), \\
         patch.object(case.worker, 'receipt_line', return_value='fixture receipt'):
        try:
            runpy.run_module('lib.outlook_outbox', run_name='__main__', alter_sys=True)
        except SystemExit as exc:
            code = exc.code
    receipts = [args for verb, args in case.calls if verb == 'record-email-sent']
    assert len(case.sent) == 1, receipts
    assert case.sent[0] == send.Mail(('client@example.test',),
        ('partner@example.test',), (), 'Submitted subject', 'Submitted final text.')
    assert receipts[0]['status'] == 'sent', receipts
    assert receipts[0]['sent_item_id'] == 'sent-42', receipts
    assert code == 0, code
finally:
    case.doCleanups()
'''
        child = subprocess.run([sys.executable, '-c', script], cwd=ROOT,
                               capture_output=True, text=True, timeout=30)
        self.assertEqual(child.returncode, 0, child.stdout + child.stderr)

    def setUp(self):
        self.enterContext(patch.object(ui, 'screen_locked', return_value=False))
        from lib import outlook_outbox
        self.worker = outlook_outbox
        self.tmp = self.enterContext(tempfile.TemporaryDirectory())
        self.home = Path(self.tmp) / 'home'
        self.repo = self.home.parent / 'repo'
        write_settings(self.home, self.repo, owner='joe', account=ACCOUNT,
                       internal_domain='example.test', services=['outbox'],
                       partner_cc='partner@example.test',
                       send_state=str(Path(self.tmp) / 'send'))
        self.settings = replace(load_settings(self.home), repo=ROOT)
        self.enterContext(patch.object(send_mod, 'load_settings', lambda: self.settings))
        self.mailbox = FakeMailbox()
        self.sent = []
        self.sent_body_fingerprint = None
        self.calls = []
        self.draft = dict(proposal_id='11111111-2222-4333-8444-555555555555', version=2,
                          subject='Submitted subject', body='Submitted final text.',
                          to=['client@example.test'], cc=['partner@example.test'])
        import hashlib
        self.draft['sha256'] = hashlib.sha256(json.dumps(
            dict(subject=self.draft['subject'], body=self.draft['body']),
            ensure_ascii=False, separators=(',', ':')).encode()).hexdigest()

        def open_form(item):
            test = self
            class Form:
                def read(self):
                    return send_mod.fields(item)
                def press(self, **kwargs):
                    test.sent.append(item)
                    test.mailbox.sent.append(SentRow(ACCOUNT, '; '.join(item.recipients),
                                                    item.subject, int(NOW), 'sent-42',
                                                    test.sent_body_fingerprint))
                    return 'fake'
                def closed(self):
                    return True
                def discard(self):
                    pass
            return Form()
        self.clock = Clock()
        self.ports = Ports(open_form, self.mailbox, lambda: 600, self.carr,
                           now=self.clock.now, sleep=self.clock.sleep, out=self.settings.send_state)

    def carr(self, verb, args):
        if verb == 'outbox-for-sender' and args.get('mode') == 'reconcile':
            return dict(schema_version='email-outbox.v1', owner='joe', mode='reconcile', drafts=[])
        self.calls.append((verb, dict(args)))
        if verb == 'outbox-for-sender':
            return dict(schema_version='email-outbox.v1', owner='joe', drafts=[self.draft])
        if verb == 'mail-contact-policy':
            return {'recipients': [{'email': e, 'blocked': False} for e in args['emails']]}
        return dict(ok=True, proposal_id=self.draft['proposal_id'], status=args.get('status'))

    def test_unreadable_send_and_window_replies_reconcile_without_another_press(self):
        draft = self.worker.SubmittedDraft.parse(self.draft, self.settings)
        clicks = []
        test = self

        class Form(send_mod.ComposeWindow):
            def read(self):
                return send_mod.fields(draft.mail)

            def elements(self):
                return [{'role': 'AXButton', 'label': 'Send', 'depth': 1, 'element_token': 'send'}]

            def closed(self):
                raise send_mod.UiFailure('window_reply_unreadable')

        def driver(tool, args):
            self.assertEqual(tool, 'click')
            clicks.append(args)
            test.mailbox.sent.append(SentRow(ACCOUNT, '; '.join(draft.mail.recipients),
                                            draft.mail.subject, int(NOW), 'sent-42'))
            return 'Send action completed'  # Strict cua must reject this reply.

        self.ports.open_form = lambda item: Form(42, 100, ui.Waits())
        snapshot = self.mailbox.snapshot

        def observe():
            if clicks:
                states = send_mod.Ledger(self.ports.out / send_mod.LEDGER).states(draft.key)
                self.assertIn('pressed_unconfirmed', states)
            return snapshot()

        self.mailbox.snapshot = observe
        with patch.object(ui, '_call', driver):
            self.assertEqual(self.worker.run(self.settings, self.ports)['sent'], 1)
            self.assertEqual(self.worker.run(self.settings, self.ports)['sent'], 1)
        self.assertEqual(len(clicks), 1)
        self.assertEqual(self.calls[-1][1]['status'], 'sent')
        self.assertEqual(self.calls[-1][1]['sent_item_id'], 'sent-42')

    def test_uncertain_click_checks_parser_on_reentry_and_never_represses_a_miss(self):
        for index, reply in enumerate(('', 'done', 'null', '[]', '{"status":"error"}', '{"refusal":"unknown"}')):
            with self.subTest(reply=reply):
                self.ports.out = Path(self.tmp) / str(index)
                self.mailbox.sent.clear()
                self.clock.t = NOW
                draft = self.worker.SubmittedDraft.parse(self.draft, self.settings)
                clicks = []

                class Form(send_mod.ComposeWindow):
                    def read(self):
                        return send_mod.fields(draft.mail)

                    def elements(self):
                        return [{'role': 'AXButton', 'label': 'Send', 'depth': 1, 'element_token': 'send'}]

                    def closed(self):
                        raise AssertionError('uncertain send must use parser reconciliation')

                def driver(tool, args):
                    self.assertEqual(tool, 'click')
                    clicks.append(args)
                    return reply

                self.ports.open_form = lambda item: Form(42, 100, ui.Waits())
                with patch.object(ui, '_call', driver):
                    self.assertEqual(self.worker.run(self.settings, self.ports)['failed'], 1)
                    states = send_mod.Ledger(self.ports.out / send_mod.LEDGER).states(draft.key)
                    self.assertIn('pressed_unconfirmed', states)
                    before = self.mailbox.reads
                    self.assertEqual(self.worker.run(self.settings, self.ports)['failed'], 1)
                    self.assertGreater(self.mailbox.reads, before)
                    self.mailbox.broken = True
                    self.worker.run(self.settings, self.ports)
                    self.mailbox.broken = False
                    self.mailbox.sent.append(SentRow(ACCOUNT, '; '.join(draft.mail.recipients),
                                                    draft.mail.subject, int(NOW), 'late-sent'))
                    self.assertEqual(self.worker.run(self.settings, self.ports)['sent'], 1)
                self.assertEqual(len(clicks), 1)
                self.assertEqual(self.calls[-1][1]['sent_item_id'], 'late-sent')

    def test_sent_confirmation_survives_unreadable_close_after_an_accepted_click(self):
        original = self.ports.open_form

        def open_form(item):
            form = original(item)
            def unreadable():
                raise send_mod.UiFailure('window_reply_unreadable')
            form.closed = unreadable
            return form

        self.ports.open_form = open_form
        self.assertEqual(self.worker.run(self.settings, self.ports)['sent'], 1)
        self.assertEqual(self.worker.run(self.settings, self.ports)['sent'], 1)
        self.assertEqual(len(self.sent), 1)

    def test_sent_match_is_bounded_to_the_attempt_time_window(self):
        draft = self.worker.SubmittedDraft.parse(self.draft, self.settings)
        row = SentRow(ACCOUNT, '; '.join(draft.mail.recipients), draft.mail.subject,
                      int(NOW + 2 * send_mod.DUPLICATE_WINDOW), 'unrelated-future-send')
        self.assertIsNone(send_mod.confirmed_mail(Snapshot((row,), ()), draft.mail, NOW - 5))

    def test_plain_submission_cannot_bypass_partner_copy_at_transport_seam(self):
        draft = self.worker.SubmittedDraft.parse(self.draft, self.settings)
        for mail in (replace(draft.mail, cc=()), replace(draft.mail, cc=(ACCOUNT,)),
                     replace(draft.mail, bcc=('hidden@example.test',))):
            with self.subTest(mail=mail):
                result = send_mod.send_submitted(replace(draft, mail=mail), ports=self.ports)
                self.assertEqual((result.state, result.reason), (State.REFUSED, 'partner_copy_required'))
        self.assertEqual(self.sent, [])

    def test_first_send_proof_requires_one_press_sent_entry_and_record_with_partner_cc(self):
        self.assertEqual(self.worker.run(self.settings, self.ports)['sent'], 1)
        from lib.loadpy import load_module_from_path
        proof = load_module_from_path('first_send_proof', str(ROOT / 'tools/outlook-first-send-proof.py'))
        receipt = self.calls[-1][1]
        row = dict(proposal_id=self.draft['proposal_id'], version=3, status='sent',
                   partner_submitted=True, account=ACCOUNT, partner_cc=self.settings.partner_cc,
                   subject=self.draft['subject'], body=self.draft['body'], to=self.draft['to'], cc=self.draft['cc'],
                   send_result=receipt, correspondence=[dict(send_id=self.draft['proposal_id'],
                   sent_item_id='sent-42', sent_at=receipt['sent_at'], sender=dict(email=ACCOUNT),
                   recipients=[dict(email=self.draft['to'][0], kind='to'),
                               dict(email=self.settings.partner_cc, kind='cc')])])
        ledger = [json.loads(line) for line in (self.ports.out / send_mod.LEDGER).read_text().splitlines()]
        result = proof.prove(row, ledger, self.mailbox.snapshot(), self.settings)
        self.assertFalse(result['ok'], result)
        self.assertTrue(result['dispatch_verified'])
        row['send_result'] = dict(receipt, reason='body_verified')
        for body in ('Different text', self.draft['body'] + '\n'):
            snapshot = Snapshot((replace(self.mailbox.sent[0], body_fingerprint=send_mod.body_fingerprint(body)),), ())
            self.assertFalse(proof.prove(row, ledger, snapshot, self.settings)['ok'])
        self.mailbox.sent[0] = replace(self.mailbox.sent[0], body_fingerprint=send_mod.body_fingerprint(self.draft['body']))
        row['send_result'] = dict(receipt, reason='body_verified')
        result = proof.prove(row, ledger, self.mailbox.snapshot(), self.settings)
        self.assertTrue(result['ok'], result)
        self.assertTrue(proof.prove(dict(row, version=4, send_result=dict(row['send_result'], reconciled_from_uncertainty=True)), ledger, self.mailbox.snapshot(), self.settings)['ok'])
        for reason in ('body_unverified', 'body_mismatch'):
            self.assertFalse(proof.prove(dict(row, send_result=dict(receipt, reason=reason)), ledger, self.mailbox.snapshot(), self.settings)['ok'])
        for value in (self.draft['subject'], self.draft['body'], *self.draft['to'], *self.draft['cc']):
            self.assertNotIn(value, json.dumps(result))
        for change in (dict(status='approved_to_send'), dict(partner_submitted=False),
                       dict(cc=[]), dict(correspondence=[]),
                       dict(correspondence=row['correspondence'] * 2)):
            self.assertFalse(proof.prove(dict(row, **change), ledger, self.mailbox.snapshot(), self.settings)['ok'])
        self.assertFalse(proof.prove(row, ledger + [ledger[0]], self.mailbox.snapshot(), self.settings)['ok'])
        self.mailbox.sent.append(replace(self.mailbox.sent[0], item_id='duplicate-send'))
        self.assertFalse(proof.prove(row, ledger, self.mailbox.snapshot(), self.settings)['ok'])
        self.assertFalse(proof.prove(None, [], Snapshot((), ()), self.settings)['ok'])

    def test_corrupt_receipt_does_not_block_unrelated_submission(self):
        root = self.ports.out / 'outbox'
        root.mkdir(parents=True)
        corrupt = root / 'aaaaaaaa-aaaa-4aaa-8aaa-aaaaaaaaaaaa.json'
        corrupt.write_text('{')
        result = self.worker.run(self.settings, self.ports)
        self.assertEqual(result['sent'], 1)
        self.assertEqual(result['recovery_blocked'], 1)
        self.assertEqual(corrupt.read_text(), '{')
        self.assertEqual(corrupt.stat().st_mode & 0o777, 0o600)

    def test_late_reconciliation_with_empty_send_queue_never_presses(self):
        draft = self.worker.SubmittedDraft.parse(self.draft, self.settings)
        ledger = send_mod.Ledger(self.ports.out / send_mod.LEDGER)
        self.ports.out.mkdir(parents=True)
        ledger.append(draft.key, 'send', 'pressing', send_mod.fingerprint(draft.mail), NOW)
        self.clock.t = NOW + send_mod.DUPLICATE_WINDOW + 1
        self.assertEqual(self.worker.run(self.settings, self.ports)['failed'], 1)
        original = self.carr
        lost_ack = []
        def carr(verb, args):
            if verb == 'record-email-sent' and args.get('status') == 'sent' and not lost_ack:
                lost_ack.append(original(verb, args))
                raise OSError('synthetic_lost_ack')
            if verb == 'outbox-for-sender':
                return dict(schema_version='email-outbox.v1', owner='joe',
                            mode=args.get('mode'), drafts=[self.draft] if args.get('mode') == 'reconcile' else [])
            return original(verb, args)
        self.ports.carr = carr
        self.mailbox.broken = True
        self.worker.run(self.settings, self.ports)
        self.mailbox.broken = False
        self.mailbox.sent.append(SentRow(ACCOUNT, '; '.join(draft.mail.recipients),
                                        draft.mail.subject, int(NOW), 'late-sent'))
        self.worker.run(self.settings, self.ports)
        self.worker.run(self.settings, self.ports)
        self.assertEqual(self.calls[-1][1]['status'], 'sent')
        self.assertEqual(self.calls[-1][1]['sent_item_id'], 'late-sent')
        self.assertNotEqual(self.calls[-1][1]['idempotency_key'], draft.key)
        self.assertEqual(len(lost_ack), 1)
        self.assertEqual(self.sent, [])

    def test_legacy_reconciliation_cursor_can_advance_after_rollback(self):
        draft = self.worker.SubmittedDraft.parse(self.draft, self.settings)
        self.ports.out.mkdir(parents=True)
        send_mod.Ledger(self.ports.out / send_mod.LEDGER).append(
            draft.key, 'send', 'pressing', send_mod.fingerprint(draft.mail), NOW)
        self.clock.t += send_mod.DUPLICATE_WINDOW + 1
        next_cursor = self.draft['proposal_id']

        def carr(verb, args):
            self.assertEqual(verb, 'outbox-for-sender')
            response = dict(schema_version='email-outbox.v1', owner='joe', drafts=[])
            if args.get('mode') != 'reconcile':
                return response
            if not args.get('after'):
                return dict(response, mode='reconcile', drafts=[self.draft], next_cursor=next_cursor)
            validator = subprocess.run(['node', '--input-type=module', '-e', """
import { readFileSync } from 'node:fs';
import { emailProposalTools } from './mcp-server/src/email-proposals.js';
import { assertClosedTopLevel } from './mcp-server/src/mutation-registry.ts';
const verb = 'outbox-for-sender';
assertClosedTopLevel(verb, emailProposalTools({})[verb], JSON.parse(readFileSync(0, 'utf8')));
"""], input=json.dumps(args), text=True, capture_output=True, cwd=ROOT, timeout=10)
            self.assertEqual(validator.returncode, 0, validator.stderr)
            self.assertEqual(args['after'], next_cursor)
            return dict(response, mode='reconcile')

        self.ports.carr = carr
        self.assertGreater(self.worker.run(self.settings, self.ports)['deferred'], 0)
        saved = json.loads((self.ports.out / 'outbox' / 'reconcile-cursor').read_text())
        reader = self.worker.RecordLayer(carr, self.settings.owner, self.ports.out)
        self.assertEqual(reader.unconfirmed(saved), ([], {}))
        self.assertEqual(saved, {'after': next_cursor})
        self.assertEqual(self.sent, [])

    def test_corrupt_receipt_fences_its_key_and_preserves_other_press_fences(self):
        draft = self.worker.SubmittedDraft.parse(self.draft, self.settings)
        root = self.ports.out / 'outbox'
        root.mkdir(parents=True)
        corrupt = root / f'{draft.key}.json'
        corrupt.write_text('{')
        self.assertEqual(self.worker.run(self.settings, self.ports)['recovery_blocked'], 1)
        self.assertEqual(self.sent, [])
        self.assertEqual(corrupt.read_text(), '{')

    def test_corrupt_receipt_invalid_payload_stays_fenced_across_recovery(self):
        draft = self.worker.SubmittedDraft.parse(self.draft, self.settings)
        root = self.ports.out / 'outbox'
        root.mkdir(parents=True)
        corrupt = root / f'{draft.key}.json'
        evidence = b'{original-corrupt-evidence\x00'
        corrupt.write_bytes(evidence)
        invalid = dict(self.draft, attachments=[dict(path=str(Path(self.tmp) / 'missing.pdf'),
                                                   sha256='a' * 64, size=10)])
        unrelated = dict(self.draft, proposal_id='22222222-2222-4333-8444-555555555555')
        original = self.carr
        def carr(verb, args):
            if verb == 'outbox-for-sender':
                return dict(schema_version='email-outbox.v1', owner='joe', mode=args.get('mode'),
                            drafts=[invalid] if args.get('mode') else [invalid, unrelated])
            return original(verb, args)
        self.ports.carr = carr
        for attempt in range(3):
            if attempt == 2:
                invalid.pop('attachments')
            result = self.worker.run(self.settings, self.ports)
            self.assertEqual(result['recovery_blocked'], 1)
            self.assertTrue(corrupt.exists(), 'corrupt recovery evidence was removed')
            self.assertEqual(corrupt.read_bytes(), evidence)
            self.assertEqual(corrupt.stat().st_mode & 0o777, 0o600)
        self.assertEqual(len(self.sent), 1)
        receipts = [a for v, a in self.calls if v == 'record-email-sent']
        self.assertTrue(receipts)
        self.assertTrue(all(r['proposal_id'] == unrelated['proposal_id'] for r in receipts))

    def test_reconciliation_without_ledger_cannot_send_even_with_sent_match(self):
        draft = self.worker.SubmittedDraft.parse(self.draft, self.settings)
        self.mailbox.sent.append(SentRow(ACCOUNT, '; '.join(draft.mail.recipients),
                                        draft.mail.subject, int(NOW), 'observed-only'))
        result = send_mod.reconcile_submitted(draft, ports=self.ports)
        self.assertEqual(result.reason, 'reconciliation_ledger_missing')
        self.assertEqual(self.sent, [])
        self.assertFalse((self.ports.out / send_mod.LEDGER).exists())

    def test_every_send_outcome_is_classified(self):
        outcomes = {
            State.DRAFT: 'failed', State.DONE: 'sent', State.ACTIVITY_LOG_FAILED: 'failed',
            State.PRESSED_UNCONFIRMED: 'failed', State.WINDOW_NOT_CLOSED: 'failed',
            State.DUPLICATE_KEY: 'failed', State.ALREADY_IN_MAILBOX: 'failed',
            State.FIELD_MISMATCH: 'failed', State.NOT_IDLE: 'deferred',
            State.NOT_SUBMITTED: 'failed', State.FAILED: 'failed', State.REFUSED: 'failed',
        }
        self.assertEqual(set(outcomes), set(State))
        for state, expected in outcomes.items():
            with self.subTest(state=state), patch.object(send_mod, 'send_submitted', return_value=send_mod.Result(
                    state, 'synthetic', sent_item_id='sent-42', sent_at='2026-01-01T00:00:00+00:00')):
                counts = self.worker.run(self.settings, self.ports)
                self.assertEqual(counts[expected], 1)

    def test_daily_cap_escalates_only_after_consecutive_runs_on_different_days(self):
        result = send_mod.Result(State.REFUSED, 'daily_cap')
        with patch.object(send_mod, 'send_submitted', return_value=result):
            first = self.worker.run(self.settings, self.ports)
            same_day = self.worker.run(self.settings, self.ports)
            self.assertEqual((first['daily_cap_reached'], first['failed']), (1, 0))
            self.assertEqual((same_day['daily_cap_reached'], same_day['failed']), (1, 0))
            self.clock.t += 86400
            second = self.worker.run(self.settings, self.ports)
            self.assertEqual((second['daily_cap_reached'], second['failed']), (1, 1))
            with patch.object(self.worker, 'load_settings', return_value=self.settings), \
                    patch.object(type(self.settings), 'require_repo'), \
                    patch.object(self.worker.send, 'default_ports', return_value=self.ports), \
                    patch('sys.stdout', new_callable=StringIO) as output:
                self.assertEqual(self.worker.main(), 1)
            receipt = json.loads(output.getvalue().split('outlook-outbox-receipt ', 1)[1])
            self.assertEqual(receipt['reason'], 'daily_cap_reached')

    def test_cap_streak_resets_after_a_run_without_cap(self):
        with patch.object(send_mod, 'send_submitted', return_value=send_mod.Result(State.REFUSED, 'daily_cap')):
            self.worker.run(self.settings, self.ports)
        with patch.object(send_mod, 'send_submitted', return_value=send_mod.Result(State.NOT_IDLE, 'user_active')):
            self.worker.run(self.settings, self.ports)
        self.clock.t += 86400
        with patch.object(send_mod, 'send_submitted', return_value=send_mod.Result(State.REFUSED, 'daily_cap')):
            counts = self.worker.run(self.settings, self.ports)
        self.assertEqual((counts['daily_cap_reached'], counts['failed']), (1, 0))

    def test_try_later_reasons_are_deferred(self):
        for reason in ('daily_cap', 'another_write_running', 'compose_window_open'):
            with self.subTest(reason=reason), patch.object(send_mod, 'send_submitted', return_value=send_mod.Result(State.REFUSED, reason)):
                counts = self.worker.run(self.settings, self.ports)
                self.assertEqual((counts['deferred'], counts['failed']), (1, 0))

    def test_unreadable_attachment_fails_one_draft_and_next_draft_still_sends(self):
        root = Path(self.tmp).resolve() / 'approved'
        root.mkdir()
        packet = root / 'synthetic-unreadable.pdf'
        packet.write_bytes(b'synthetic bytes')
        self.settings = replace(self.settings, attachment_root=root, attachment_max_bytes=1000)
        self.draft['attachments'] = [dict(path=str(packet), sha256=send_mod._digest(packet), size=packet.stat().st_size)]
        second = {**self.draft, 'proposal_id': '22222222-2222-4333-8444-555555555555', 'attachments': []}
        carr = self.ports.carr
        def two_drafts(verb, args):
            if verb == 'outbox-for-sender':
                return dict(schema_version='email-outbox.v1', owner='joe', drafts=[self.draft, second])
            return carr(verb, args)
        self.ports.carr = two_drafts
        real_open = open
        def unreadable(path, *args, **kwargs):
            if Path(path) == packet:
                raise PermissionError('synthetic private path must not escape')
            return real_open(path, *args, **kwargs)
        packet.chmod(0)
        output = StringIO()
        with patch('builtins.open', side_effect=unreadable), redirect_stdout(output), redirect_stderr(output):
            counts = self.worker.run(self.settings, self.ports)
        self.assertEqual((counts['failed'], counts['sent']), (1, 1))
        receipts = [args for verb, args in self.calls if verb == 'record-email-sent']
        self.assertEqual([(r['proposal_id'], r['status']) for r in receipts], [
            (self.draft['proposal_id'], 'failed'), (second['proposal_id'], 'sent')])
        self.assertEqual(receipts[0]['reason'], 'attachment_unreadable')
        self.assertEqual(len(self.sent), 1)
        private = json.dumps(receipts) + output.getvalue()
        for value in (packet.name, str(packet), self.draft['subject'], 'synthetic private path'):
            self.assertNotIn(value, private)

    def test_recovered_older_ledger_retains_the_observed_sent_time(self):
        self.worker.run(self.settings, self.ports)
        ledger = self.ports.out / send_mod.LEDGER
        rows = [json.loads(line) for line in ledger.read_text().splitlines()]
        for row in rows:
            row.pop('sent_at', None)
        ledger.write_text(''.join(json.dumps(row) + '\n' for row in rows))
        self.assertEqual(self.worker.run(self.settings, self.ports)['sent'], 1)
        self.mailbox.sent.clear()
        self.assertEqual(self.worker.run(self.settings, self.ports)['sent'], 1)
        self.assertEqual(len(self.sent), 1)

    def test_old_confirmed_sent_without_time_never_records_failed_after_a_day(self):
        with patch.object(self.worker, '_save', side_effect=OSError('synthetic crash before receipt')):
            with self.assertRaises(OSError):
                self.worker.run(self.settings, self.ports)
        ledger = self.ports.out / send_mod.LEDGER
        rows = [json.loads(line) for line in ledger.read_text().splitlines()]
        for row in rows:
            row.pop('sent_at', None)
        ledger.write_text(''.join(json.dumps(row) + '\n' for row in rows))
        self.mailbox.sent.clear()
        self.clock.t += 25 * 3600
        for broken in (False, True):
            self.mailbox.broken = broken
            output = StringIO()
            logger = logging.getLogger('lib.outlook_outbox')
            handler = logging.StreamHandler(output)
            logger.addHandler(handler)
            try:
                counts = self.worker.run(self.settings, self.ports)
            finally:
                logger.removeHandler(handler)
            self.assertEqual(counts['failed'], 1)
            self.assertEqual((counts['deferred'], counts['sent_unrecorded']), (0, 1))
            self.assertIn('sent_time_unavailable', output.getvalue())
            for value in (self.draft['subject'], *self.draft['to'], *self.draft['cc']):
                self.assertNotIn(value, output.getvalue())
        self.assertEqual(len(self.sent), 1)
        self.assertFalse(any(verb == 'record-email-sent' for verb, _ in self.calls))
        self.assertFalse(list((self.ports.out / 'outbox').glob('*.json')))

    def test_pending_sent_receipt_recovers_observed_time_without_resending(self):
        draft = self.worker.SubmittedDraft.parse(self.draft, self.settings)
        root = self.ports.out / 'outbox'
        root.mkdir(parents=True)
        receipt = dict(idempotency_key=draft.key, proposal_id=draft.proposal_id,
                       base_version=draft.version, sha256=draft.sha256,
                       status='sent', sent_item_id='synthetic-old-receipt')
        path = root / f'{draft.key}.json'
        path.write_text(json.dumps(receipt))
        self.mailbox.sent.append(SentRow(ACCOUNT, '; '.join(draft.mail.recipients), draft.mail.subject,
                                         int(NOW), 'synthetic-old-receipt'))
        self.worker.run(self.settings, self.ports)
        [recorded] = [args for verb, args in self.calls if verb == 'record-email-sent']
        self.assertEqual(recorded['sent_at'], datetime.fromtimestamp(NOW, timezone.utc).isoformat())
        self.assertEqual(recorded['sender_account'], ACCOUNT)
        self.assertFalse(path.exists())
        self.assertEqual(self.sent, [])

    def test_unconfirmed_submitted_files_fail_without_a_sent_receipt(self):
        root = Path(self.tmp).resolve() / 'approved'
        root.mkdir()
        packet = root / 'synthetic-packet.pdf'
        packet.write_bytes(b'synthetic attachment')
        from dataclasses import replace
        self.settings = replace(self.settings, attachment_root=root, attachment_max_bytes=1000)
        self.draft['attachments'] = [dict(path=str(packet), sha256=send_mod._digest(packet), size=packet.stat().st_size)]
        self.ports.script_send = lambda mail: 'sent'
        with patch.object(send_mod, 'default_sender', lambda: f'{ACCOUNT}_ActiveSyncExchange_HxS'):
            counts = self.worker.run(self.settings, self.ports)
        self.assertEqual(counts['failed'], 1)
        self.assertFalse(any(v == 'record-email-sent' for v, _ in self.calls))

    def test_approved_attachment_identity_cannot_change_before_sending(self):
        from dataclasses import replace
        root = Path(self.tmp).resolve() / 'approved'
        root.mkdir()
        packet = root / 'synthetic-packet.pdf'
        packet.write_bytes(b'original synthetic bytes')
        self.settings = replace(self.settings, attachment_root=root, attachment_max_bytes=1000)
        digest = send_mod._digest(packet)
        self.draft['attachments'] = [dict(path=str(packet), sha256=digest, size=packet.stat().st_size)]
        packet.write_bytes(b'changed synthetic bytes')
        counts = self.worker.run(self.settings, self.ports)
        self.assertEqual(counts['failed'], 1)
        self.assertEqual(self.sent, [])
        packet.write_bytes(b'original synthetic bytes')
        alias = root / 'alias.pdf'
        alias.symlink_to(packet)
        self.draft['attachments'] = [dict(path=str(alias), sha256=digest, size=packet.stat().st_size)]
        with self.assertRaisesRegex(ValueError, '^submission_attachment_mismatch$'):
            self.worker.SubmittedDraft.parse(self.draft, self.settings)

    def test_submitted_attachment_size_must_match_frozen_submission(self):
        from dataclasses import replace
        root = Path(self.tmp).resolve() / 'approved'
        root.mkdir()
        packet = root / 'synthetic.pdf'
        packet.write_bytes(b'synthetic attachment')
        self.settings = replace(self.settings, attachment_root=root, attachment_max_bytes=1000)
        self.draft['attachments'] = [dict(path=str(packet), sha256=send_mod._digest(packet), size=20)]
        draft = self.worker.SubmittedDraft.parse(self.draft, self.settings)
        self.assertEqual(draft.mail.attachments[0].size, 20)
        for size in (19, True, -1, '20'):
            with self.subTest(size=size):
                self.draft['attachments'][0]['size'] = size
                with self.assertRaisesRegex(ValueError, '^submission_attachment_mismatch$'):
                    self.worker.SubmittedDraft.parse(self.draft, self.settings)
        del self.draft['attachments'][0]['size']
        with self.assertRaisesRegex(ValueError, '^invalid_submission$'):
            self.worker.SubmittedDraft.parse(self.draft, self.settings)

    def test_confirmed_attachment_receipt_replays_after_file_changes(self):
        root = Path(self.tmp).resolve() / 'approved'
        root.mkdir()
        packet = root / 'synthetic.pdf'
        packet.write_bytes(b'abc')
        digest = 'ba7816bf8f01cfea414140de5dae2223b00361a396177a9cb410ff61f20015ad'
        self.settings = replace(self.settings, attachment_root=root, attachment_max_bytes=1000)
        self.draft['attachments'] = [dict(path=str(packet), sha256=digest, size=3)]
        def dispatch(mail):
            self.assertEqual(mail.attachments[0].path.read_bytes(), b'abc')
            self.sent.append(mail)
            self.mailbox.sent.append(SentRow(ACCOUNT, '; '.join(mail.recipients), mail.subject,
                                             int(NOW), 'synthetic-changed-file'))
            packet.write_bytes(b'changed after dispatch')
            return 'sent'
        self.ports.script_send = dispatch
        carr = self.ports.carr
        def offline_receipt(verb, args):
            reply = carr(verb, args)
            if verb == 'record-email-sent':
                raise OSError('synthetic outage')
            return reply
        self.ports.carr = offline_receipt
        with patch.object(send_mod, 'default_sender', lambda: f'{ACCOUNT}_ActiveSyncExchange_HxS'):
            first = self.worker.run(self.settings, self.ports)
        self.assertEqual((first['sent'], first['receipt_failed']), (1, 1))
        self.ports.carr = carr
        self.worker.run(self.settings, self.ports)
        self.assertEqual(len(self.sent), 1)
        self.assertEqual((self.sent[0].attachments[0].sha256, self.sent[0].attachments[0].size), (digest, 3))
        receipts = [a for v, a in self.calls if v == 'record-email-sent']
        self.assertEqual(len(receipts), 2)
        self.assertEqual(receipts[0], receipts[1])
        self.assertEqual(receipts[0]['status'], 'sent')
        self.assertEqual(list((self.ports.out / 'outbox').glob('*.json')), [])

    def test_confirmed_files_keep_names_out_of_ledger_receipts_and_diagnostics(self):
        from dataclasses import replace
        import contextlib
        import io
        root = Path(self.tmp).resolve() / 'approved'
        root.mkdir()
        paths = [root / 'synthetic-packet.pdf', root / 'synthetic-plan.pdf']
        for path in paths:
            path.write_bytes(b'synthetic attachment')
        self.settings = replace(self.settings, attachment_root=root, attachment_max_bytes=1000)
        self.draft['attachments'] = [dict(path=str(p), sha256=send_mod._digest(p), size=p.stat().st_size) for p in paths]
        def dispatch(mail):
            self.sent.append(mail)
            self.mailbox.sent.append(SentRow(ACCOUNT, '; '.join(mail.recipients), mail.subject,
                                             int(NOW), 'synthetic-files-sent'))
            return 'sent'
        self.ports.script_send = dispatch
        output = io.StringIO()
        with contextlib.redirect_stdout(output), contextlib.redirect_stderr(output), patch.object(
                send_mod, 'default_sender', lambda: f'{ACCOUNT}_ActiveSyncExchange_HxS'):
            counts = self.worker.run(self.settings, self.ports)
            self.worker.run(self.settings, self.ports)
        self.assertEqual(counts['sent'], 1)
        self.assertEqual(len(self.sent), 1)
        receipts = [args for verb, args in self.calls if verb == 'record-email-sent']
        self.assertEqual(receipts[0]['sender_account'], ACCOUNT)
        self.assertEqual(receipts[0]['sent_at'], datetime.fromtimestamp(NOW, timezone.utc).isoformat())
        ledger = (self.ports.out / send_mod.LEDGER).read_text()
        self.assertIn('"count": 2', ledger)
        for path in paths:
            self.assertIn(send_mod._digest(path), ledger)
            self.assertNotIn(path.name, ledger + json.dumps(receipts) + output.getvalue())

    def test_submitted_reply_sends_exact_text_once_with_partner_copy_and_receipt(self):
        with patch.object(send_mod, '_confirm_dispatch', side_effect=AssertionError('native dialog')):
            self.assertEqual(self.worker.run(self.settings, self.ports)['sent'], 1)
            self.worker.run(self.settings, self.ports)
        self.assertEqual(len(self.sent), 1)
        self.assertEqual(self.sent[0], send_mod.Mail(('client@example.test',),
            ('partner@example.test',), (), 'Submitted subject', 'Submitted final text.'))
        receipts = [args for verb, args in self.calls if verb == 'record-email-sent']
        self.assertEqual(receipts[0]['status'], 'sent')
        self.assertEqual(receipts[0]['sent_item_id'], 'sent-42')
        self.assertEqual(receipts[0]['base_version'], 2)
        self.assertEqual(receipts[0]['sha256'], self.draft['sha256'])

    def test_open_partner_draft_defers_without_quit_relaunch_or_failure_receipt(self):
        for title in (f'Partner draft • {ACCOUNT}', '', None):
            for recovery in (False, True):
                with self.subTest(title=title, recovery=recovery):
                    fake = FakeOutlook(self.clock, self.mailbox)
                    fake.open_url('mailto:other@example.test?subject=Partner%20draft&body=keep')
                    fake.windows[100]['title'] = title
                    fake.windows[1]['is_on_screen'] = not recovery
                    fake.windows[100]['is_on_screen'] = not recovery
                    self.calls.clear()
                    self.ports.open_form = lambda item: send_mod.open_form(item, ui.Waits(
                        quit_seconds=0, sync_seconds=0, new_window_seconds=0))
                    with patch.object(ui, 'cua', fake), \
                            patch.object(ui, 'outlook_pid', return_value=42), \
                            patch.object(ui.subprocess, 'run', return_value=
                                subprocess.CompletedProcess([], 1, b'', b'')) as command:
                        counts = self.worker.run(self.settings, self.ports)
                    self.assertEqual(counts['deferred'], 1)
                    self.assertEqual(counts['compose_window_open'], 1)
                    self.assertEqual((counts['failed'], counts['sent']), (0, 0))
                    self.assertEqual([v for v, _ in self.calls if v == 'record-email-sent'], [])
                    self.assertEqual(fake.presses(), 0)
                    self.assertEqual(len(fake.forms), 1)
                    self.assertFalse(any(tool == 'invoke_menu' for tool, _ in fake.calls))
                    command.assert_not_called()

    def test_locked_screen_defers_without_failure_receipt(self):
        locked = send_mod.Result(send_mod.State.FAILED, 'screen_locked')
        with patch.object(send_mod, 'send_submitted', return_value=locked):
            counts = self.worker.run(self.settings, self.ports)
        self.assertEqual((counts['deferred'], counts['failed'], counts['sent']), (1, 0, 0))
        self.assertEqual([v for v, _ in self.calls if v == 'record-email-sent'], [])

    def test_invalid_rows_record_failure_and_do_not_block_later_draft(self):
        bad = dict(self.draft, cc=['wrong@example.test'])
        good = dict(self.draft, proposal_id='22222222-2222-4222-8222-222222222222')
        carr = self.ports.carr
        self.ports.carr = lambda verb, args: (dict(schema_version='email-outbox.v1', owner='joe', drafts=[bad, {'version': 0}, good]) if verb == 'outbox-for-sender' else carr(verb, args))
        counts = self.worker.run(self.settings, self.ports)
        self.assertEqual((counts['failed'], counts['sent']), (2, 1))
        receipts = [args for verb, args in self.calls if verb == 'record-email-sent']
        self.assertEqual(receipts[0]['reason'], 'submission_recipients_invalid')
        self.assertEqual(receipts[1]['status'], 'sent')
        self.assertEqual(len(self.sent), 1)

    def test_tampered_and_malformed_rows_fail_without_sending(self):
        for change, reason in ((dict(body='tampered'), 'submission_hash_mismatch'),
                               (dict(subject=''), 'invalid_submission'),
                               (dict(to=[42]), 'invalid_submission')):
            with self.subTest(change=change):
                original = self.draft
                self.draft = dict(original, **change)
                self.assertEqual(self.worker.run(self.settings, self.ports)['failed'], 1)
                self.assertEqual(self.calls[-1][1]['reason'], reason)
                self.draft = original
        self.assertEqual(self.sent, [])

    def test_aborted_press_records_failure(self):
        original = self.ports.open_form
        def open_form(item):
            form = original(item)
            def abort(**kwargs):
                raise send_mod.UserActive('user_active')
            form.press = abort
            return form
        self.ports.open_form = open_form
        self.assertEqual(self.worker.run(self.settings, self.ports)['failed'], 1)
        [receipt] = [args for verb, args in self.calls if verb == 'record-email-sent']
        self.assertEqual(receipt['reason'], 'aborted_before_dispatch')
        self.assertEqual(self.sent, [])

    def test_aborted_reply_resubmission_sends_once_and_blocks_another(self):
        original = self.ports.open_form
        def abort_form(item):
            form = original(item)
            def abort(**kwargs):
                raise send_mod.UserActive('user_active')
            form.press = abort
            return form
        self.ports.open_form = abort_form
        self.assertEqual(self.worker.run(self.settings, self.ports)['failed'], 1)
        self.assertEqual(self.calls[-1][1]['reason'], 'aborted_before_dispatch')
        self.ports.open_form = original
        self.draft['version'] = 4
        counts = self.worker.run(self.settings, self.ports)
        self.assertEqual(counts['sent'], 1, self.calls[-1][1].get('reason'))
        self.draft['version'] = 6
        self.assertEqual(self.worker.run(self.settings, self.ports)['failed'], 1)
        self.assertEqual(len(self.sent), 1)
        self.assertEqual(self.calls[-1][1]['reason'], 'duplicate_key:key_already_pressed')

    def test_ambiguous_latch_expires_without_resending(self):
        self.settings.send_state.mkdir(parents=True)
        draft = self.worker.SubmittedDraft.parse(self.draft, self.settings)
        send_mod.Ledger(self.settings.send_state / send_mod.LEDGER).append(
            draft.key, 'send', 'pressing', send_mod.fingerprint(draft.mail), NOW)
        self.assertEqual(self.worker.run(self.settings, self.ports)['failed'], 1)
        self.clock.t += send_mod.DUPLICATE_WINDOW
        self.assertEqual(self.worker.run(self.settings, self.ports)['failed'], 1)
        [receipt] = [args for verb, args in self.calls if verb == 'record-email-sent']
        self.assertEqual(receipt['reason'], f'unconfirmed_after_{send_mod.DUPLICATE_WINDOW}')
        self.assertEqual(self.sent, [])

    def test_press_refusal_remains_ambiguous_until_window_expires(self):
        original = self.ports.open_form
        def open_form(item):
            form = original(item)
            def refuse(**kwargs):
                raise send_mod.UiFailure('press_refused')
            form.press = refuse
            form.closed = lambda: False
            return form
        self.ports.open_form = open_form
        self.assertEqual(self.worker.run(self.settings, self.ports)['failed'], 1)
        self.clock.t += send_mod.DUPLICATE_WINDOW
        self.assertEqual(self.worker.run(self.settings, self.ports)['failed'], 1)
        [receipt] = [args for verb, args in self.calls if verb == 'record-email-sent']
        self.assertEqual(receipt['reason'], f'unconfirmed_after_{send_mod.DUPLICATE_WINDOW}')
        self.assertEqual(self.sent, [])

    def test_aborted_latch_survives_receipt_save_failure(self):
        original = self.ports.open_form
        def open_form(item):
            form = original(item)
            def abort(**kwargs):
                raise send_mod.UserActive('user_active')
            form.press = abort
            return form
        self.ports.open_form = open_form
        with patch.object(self.worker, '_save', side_effect=OSError('crash')):
            with self.assertRaises(OSError):
                self.worker.run(self.settings, self.ports)
        self.assertEqual(self.worker.run(self.settings, self.ports)['failed'], 1)
        [receipt] = [args for verb, args in self.calls if verb == 'record-email-sent']
        self.assertEqual(receipt['reason'], 'aborted_before_dispatch')
        self.assertEqual(self.sent, [])

    def test_freshness_stamp_failure_does_not_change_completed_outbox_outcome(self):
        with patch.object(self.worker, 'load_settings', return_value=self.settings), \
                patch.object(type(self.settings), 'require_repo'), \
                patch.object(self.worker.send, 'default_ports', return_value=self.ports), \
                patch('lib.outlook_runtime.stamp', side_effect=RuntimeError('synthetic stamp failure')):
            self.assertEqual(self.worker.main(), 0)
        self.assertEqual(len(self.sent), 1)
        self.assertEqual([args['status'] for verb, args in self.calls if verb == 'record-email-sent'], ['sent'])

    def test_main_reports_real_failure_reason(self):
        import io
        output = io.StringIO()
        with patch.object(self.worker, 'load_settings', return_value=self.settings), \
                patch.object(type(self.settings), 'require_repo'), \
                patch.object(self.worker, 'run', return_value=dict(sent=1, failed=1, deferred=1, receipt_failed=0)), \
                patch('sys.stdout', output):
            self.assertEqual(self.worker.main(), 1)
        receipt = json.loads(output.getvalue().split('outlook-outbox-receipt ', 1)[1])
        self.assertEqual((receipt['state'], receipt['reason']), ('failed', 'send_failed'))

    def test_identityless_row_alerts_once_and_stays_quarantined(self):
        row = {'subject': 'private malformed subject', 'to': ['private@example.test']}
        carr = self.ports.carr
        valid = [self.draft]
        self.ports.carr = lambda verb, args: (dict(schema_version='email-outbox.v1', owner='joe',
            drafts=[row, *valid]) if verb == 'outbox-for-sender' else carr(verb, args))
        first = self.worker.run(self.settings, self.ports)
        self.assertEqual((first['failed'], first.get('quarantined')), (1, 1))
        self.assertEqual(first['sent'], 1)
        valid.clear()
        row = dict(reversed(list(row.items())))
        second = self.worker.run(self.settings, self.ports)
        self.assertEqual((second['failed'], second['quarantined']), (0, 1))
        stored = ''.join(p.read_text() for p in (self.ports.out / 'outbox' / 'quarantine').iterdir())
        self.assertNotIn('private', stored)
        self.assertEqual(len(self.sent), 1)

    def test_main_reports_deferred(self):
        import io
        output = io.StringIO()
        with patch.object(self.worker, 'load_settings', return_value=self.settings), \
                patch.object(type(self.settings), 'require_repo'), \
                patch.object(self.worker, 'run', return_value=dict(sent=0, failed=0, deferred=1, receipt_failed=0)), \
                patch('sys.stdout', output):
            self.assertEqual(self.worker.main(), 78)
        receipt = json.loads(output.getvalue().split('outlook-outbox-receipt ', 1)[1])
        self.assertEqual((receipt['state'], receipt['reason']), ('skipped', 'deferred'))
        self.assertEqual(receipt['counts']['deferred'], 1)

    def test_other_partner_identity_cannot_send_on_this_machine(self):
        carr = self.ports.carr
        self.ports.carr = lambda verb, args: (dict(schema_version='email-outbox.v1', owner='dell',
            drafts=[self.draft]) if verb == 'outbox-for-sender' else carr(verb, args))
        with self.assertRaises(ValueError):
            self.worker.run(self.settings, self.ports)
        self.assertEqual(self.sent, [])

    def test_lost_receipt_ack_replays_exact_receipt_after_draft_leaves_outbox(self):
        carr = self.ports.carr
        receipts = []
        def flaky(verb, args):
            if verb == 'record-email-sent':
                receipts.append(dict(args))
                if len(receipts) == 1:
                    raise OSError('lost acknowledgement')
            if verb == 'outbox-for-sender' and receipts:
                return dict(schema_version='email-outbox.v1', owner='joe', drafts=[])
            return carr(verb, args)
        self.ports.carr = flaky
        self.assertEqual(self.worker.run(self.settings, self.ports)['receipt_failed'], 1)
        [pending] = (self.settings.send_state / 'outbox').glob('*.json')
        self.assertEqual(stat.S_IMODE(pending.stat().st_mode), 0o600)
        text = pending.read_text()
        self.assertNotIn(self.draft['body'], text)
        self.worker.run(self.settings, self.ports)
        self.assertEqual(receipts, [receipts[0], receipts[0]])
        self.assertEqual(len(self.sent), 1)
        self.assertFalse(pending.exists())

    def test_crash_after_send_before_receipt_recovers_without_sending_again(self):
        with patch.object(self.worker, '_save', side_effect=OSError('crash')):
            with self.assertRaises(OSError):
                self.worker.run(self.settings, self.ports)
        self.assertEqual(self.worker.run(self.settings, self.ports)['sent'], 1)
        self.assertEqual(len(self.sent), 1)
        [receipt] = [args for verb, args in self.calls if verb == 'record-email-sent']
        self.assertEqual(receipt['sent_item_id'], 'sent-42')

    def test_crash_after_press_recovers_only_with_exact_sent_confirmation(self):
        append = send_mod.Ledger.append
        def crash_on_done(ledger, key, kind, state, *args):
            if state == 'done':
                raise OSError('crash before done latch')
            append(ledger, key, kind, state, *args)
        with patch.object(send_mod.Ledger, 'append', crash_on_done):
            with self.assertRaises(OSError):
                self.worker.run(self.settings, self.ports)
        self.assertEqual(self.worker.run(self.settings, self.ports)['sent'], 1)
        self.assertEqual(len(self.sent), 1)

    def test_ambiguous_attempt_waits_without_another_send_or_false_receipt(self):
        self.settings.send_state.mkdir(parents=True)
        draft = self.worker.SubmittedDraft.parse(self.draft, self.settings)
        send_mod.Ledger(self.settings.send_state / send_mod.LEDGER).append(
            draft.key, 'send', 'pressing', send_mod.fingerprint(draft.mail), NOW)
        self.mailbox.sent.append(SentRow(ACCOUNT, 'wrong@example.test; partner@example.test',
                                        draft.mail.subject, int(NOW), 'unrelated-42'))
        self.assertEqual(self.worker.run(self.settings, self.ports)['failed'], 1)
        self.assertEqual(self.sent, [])
        self.assertFalse(any(verb == 'record-email-sent' for verb, _ in self.calls))

    def test_delayed_sent_items_visibility_reconciles_next_run_without_resending(self):
        self.ports.mailbox = FakeMailbox()
        self.assertEqual(self.worker.run(self.settings, self.ports)['failed'], 1)
        self.ports.mailbox = self.mailbox
        self.assertFalse(any(verb == 'record-email-sent' for verb, _ in self.calls))
        self.assertEqual(self.worker.run(self.settings, self.ports)['sent'], 1)
        self.assertEqual(len(self.sent), 1)
        [receipt] = [args for verb, args in self.calls if verb == 'record-email-sent']
        self.assertEqual(receipt['sent_item_id'], 'sent-42')

    def test_whitespace_changed_body_is_metadata_only(self):
        self.sent_body_fingerprint = send_mod.body_fingerprint('  Submitted\n final\ttext.  ')
        self.assertEqual(self.worker.run(self.settings, self.ports)['sent'], 1)
        [receipt] = [args for verb, args in self.calls if verb == 'record-email-sent']
        self.assertEqual(receipt['status'], 'sent')
        self.assertEqual(receipt['reason'], 'body_mismatch')
        ledger = (self.settings.send_state / send_mod.LEDGER).read_text()
        self.assertIn('body_mismatch', ledger)
        self.assertNotIn(self.draft['body'], ledger)

    def test_preview_only_confirmation_receipt_survives_reconciliation(self):
        self.assertEqual(self.worker.run(self.settings, self.ports)['sent'], 1)
        [receipt] = [args for verb, args in self.calls if verb == 'record-email-sent']
        self.assertEqual(receipt['reason'], 'body_unverified')
        draft = self.worker.SubmittedDraft.parse(self.draft, self.settings)
        result = send_mod.send_submitted(draft, ports=self.ports)
        self.assertEqual(draft.receipt(result), receipt)
        self.assertNotIn(self.draft['body'], json.dumps(receipt))

    def test_altered_body_confirms_without_resending_after_duplicate_window(self):
        self.settings.send_state.mkdir(parents=True)
        draft = self.worker.SubmittedDraft.parse(self.draft, self.settings)
        send_mod.Ledger(self.settings.send_state / send_mod.LEDGER).append(
            draft.key, 'send', 'pressing', send_mod.fingerprint(draft.mail),
            NOW - send_mod.DUPLICATE_WINDOW)
        self.mailbox.sent.append(SentRow(
            ACCOUNT, '; '.join(draft.mail.recipients), draft.mail.subject, int(NOW),
            'sent-42', send_mod.body_fingerprint('Altered text.')))
        self.assertEqual(self.worker.run(self.settings, self.ports)['sent'], 1)
        [receipt] = [args for verb, args in self.calls if verb == 'record-email-sent']
        self.assertEqual(receipt['reason'], 'body_mismatch')
        self.assertEqual(self.sent, [])
        self.assertNotIn('Altered text.', (self.settings.send_state / send_mod.LEDGER).read_text())

    def test_short_body_with_decoder_preview_substitution_confirms(self):
        self.draft['body'] = 'Thanks.'
        self.draft['sha256'] = __import__('hashlib').sha256(json.dumps(
            dict(subject=self.draft['subject'], body=self.draft['body']),
            ensure_ascii=False, separators=(',', ':')).encode()).hexdigest()
        self.sent_body_fingerprint = send_mod.body_fingerprint('Thanks. Outlook preview footer')
        self.assertEqual(self.worker.run(self.settings, self.ports)['sent'], 1)
        [receipt] = [args for verb, args in self.calls if verb == 'record-email-sent']
        self.assertEqual(receipt['reason'], 'body_mismatch')
        self.assertEqual(len(self.sent), 1)

    def test_existing_done_receipt_keeps_original_reason(self):
        self.settings.send_state.mkdir(parents=True)
        draft = self.worker.SubmittedDraft.parse(self.draft, self.settings)
        send_mod.Ledger(self.settings.send_state / send_mod.LEDGER).append(
            draft.key, 'send', 'done', send_mod.fingerprint(draft.mail), NOW,
            'sent-42', sent_at='2026-01-01T00:00:00Z')
        result = send_mod.send_submitted(draft, ports=self.ports)
        self.assertEqual(result.reason, 'confirmed_in_mailbox')
        self.assertNotIn('reason', draft.receipt(result))

    def test_contact_policy_refusal_records_failed_receipt_without_sending(self):
        carr = self.ports.carr
        def blocked(verb, args):
            if verb == 'mail-contact-policy':
                return {'recipients': [{'email': e, 'blocked': True} for e in args['emails']]}
            return carr(verb, args)
        self.ports.carr = blocked
        self.assertEqual(self.worker.run(self.settings, self.ports)['failed'], 1)
        self.assertEqual(self.sent, [])
        [receipt] = [args for verb, args in self.calls if verb == 'record-email-sent']
        self.assertEqual(receipt['status'], 'failed')
        self.assertEqual(receipt['reason'], 'refused:do_not_contact')

    def test_failed_receipt_ack_replays_without_retrying_the_send(self):
        self.ports.open_form = lambda mail: (_ for _ in ()).throw(send_mod.UiFailure('synthetic_failure'))
        carr = self.ports.carr
        receipts = []
        def flaky(verb, args):
            if verb == 'record-email-sent':
                receipts.append(dict(args))
                if len(receipts) == 1:
                    raise OSError('lost acknowledgement')
            if verb == 'outbox-for-sender' and receipts:
                return dict(schema_version='email-outbox.v1', owner='joe', drafts=[])
            return carr(verb, args)
        self.ports.carr = flaky
        self.assertEqual(self.worker.run(self.settings, self.ports)['failed'], 1)
        self.worker.run(self.settings, self.ports)
        self.assertEqual(receipts[0]['status'], 'failed')
        self.assertEqual(receipts, [receipts[0], receipts[0]])
        self.assertEqual(self.sent, [])

    def test_existing_sent_message_blocks_a_new_submission_without_false_success(self):
        self.mailbox.sent.append(SentRow(ACCOUNT, 'client@example.test; partner@example.test',
            self.draft['subject'], int(NOW) - 60, 'earlier-message'))
        self.assertEqual(self.worker.run(self.settings, self.ports)['failed'], 1)
        self.assertEqual(self.sent, [])
        [receipt] = [args for verb, args in self.calls if verb == 'record-email-sent']
        self.assertEqual(receipt['reason'], 'already_in_mailbox:matching_item_found')

    def test_confirmation_requires_a_stable_identifier_and_exact_subject(self):
        draft = self.worker.SubmittedDraft.parse(self.draft, self.settings)
        for row in (SentRow(ACCOUNT, '; '.join(draft.mail.recipients), draft.mail.subject, int(NOW)),
                    SentRow(ACCOUNT, '; '.join(draft.mail.recipients), 'submitted subject', int(NOW), 'other')):
            with self.subTest(row=row):
                self.assertIsNone(send_mod.confirmed_mail(Snapshot((row,), ()), draft.mail, NOW - 5))

    def test_user_activity_and_existing_daily_cap_defer_submitted_drafts(self):
        self.ports.idle_seconds = lambda: 10
        self.assertEqual(self.worker.run(self.settings, self.ports)['deferred'], 1)
        self.ports.idle_seconds = lambda: 600
        ledger = send_mod.Ledger(self.settings.send_state / send_mod.LEDGER)
        for number in range(10):
            ledger.append(str(number), 'send', 'pressing', str(number), NOW)
        self.assertEqual(self.worker.run(self.settings, self.ports)['deferred'], 1)
        self.assertEqual(self.sent, [])
        self.assertFalse(any(verb == 'record-email-sent' for verb, _ in self.calls))

    def test_overlapping_worker_does_not_send(self):
        import fcntl
        root = self.settings.send_state / 'outbox'
        root.mkdir(parents=True)
        with open(root / 'lock', 'a') as lock:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
            self.assertEqual(self.worker.run(self.settings, self.ports)['deferred'], 1)
        self.assertEqual(self.sent, [])
        self.assertEqual(self.calls, [])


class FakeReplyDoor:
    """Door 22 as the engine answers it (src/reply-drafts.ts), for one partner's job."""

    def __init__(self, owner, *drafts):
        self.owner, self.page_size = owner, 100
        self.drafts = {d['draft_id']: dict(d, status='approved') for d in drafts}
        self.calls, self.keys, self.refuse = [], {}, []

    def __call__(self, method, path, body):
        from lib.engine_mail import Reply
        self.calls.append((method, path, json.loads(body) if body else None))
        if self.refuse and path.startswith(self.refuse[0][0]):
            _, status, error = self.refuse.pop(0)
            return Reply(status, {'error': error, 'correlation_id': 'c-1', 'hint': ''})
        if method == 'GET':
            query = {k: v[0] for k, v in parse_qs(urlsplit(path).query).items()}
            listed = sorted(d['draft_id'] for d in self.drafts.values() if d['draft_id'] > query.get('after', '') and (
                d['status'] == 'failed' and d.get('reason', '').startswith('unconfirmed_after_')
                if query.get('unconfirmed') == 'true' else d['status'] == 'approved'))
            page = listed[:min(int(query['limit']), self.page_size)]
            return Reply(200, {'owner': self.owner, 'next_cursor': page[-1] if len(listed) > len(page) else None,
                               'drafts': [{k: self.drafts[i][k] for k in ('draft_id', 'version', 'to', 'cc', 'subject',
                                                                         'body', 'sha256', 'document_ids')} for i in page]})
        request = json.loads(body)
        key, args = request.pop('idempotency_key'), json.dumps(request, sort_keys=True)
        if key in self.keys:
            if self.keys[key][0] != args:
                return Reply(409, {'error': 'key_reuse'})
            return Reply(200, {**self.keys[key][1].body, 'replayed': True})
        draft = self.drafts.get(path.split('/')[3])
        if draft is None:
            return Reply(404, {'error': 'not_found'})
        fields = {'sent': {'version', 'sha256', 'status', 'sent_item_id', 'sent_at'},
                  'failed': {'version', 'sha256', 'status', 'reason'}}.get(request.get('status'))
        if set(request) != fields:
            return Reply(400, {'error': 'invalid_field_value'})
        if request['version'] != draft['version'] or request['sha256'] != draft['sha256']:
            return Reply(409, {'error': 'draft_changed', 'version': draft['version']})
        if draft['status'] == 'sent' and request['status'] == 'sent' and draft['sent_item_id'] != request['sent_item_id']:
            return Reply(409, {'error': 'already_sent', 'sent_item_id': draft['sent_item_id']})
        draft.update(status=request['status'], reason=request.get('reason', ''), sent_item_id=request.get('sent_item_id'))
        reply = Reply(200, {'draft_id': draft['draft_id'], 'version': draft['version'], 'status': request['status']})
        self.keys[key] = (args, reply)
        return reply

    def deliveries(self):
        return [body for method, path, body in self.calls if method == 'POST' and path.endswith('/delivery')]


class EngineOutboxTests(unittest.TestCase):
    """engine_outbox on: door 22 replaces outbox-for-sender and record-email-sent."""
    setUp = OutboxTests.setUp
    carr = OutboxTests.carr

    def door(self, **draft):
        row = dict(draft_id=self.draft['proposal_id'], version=self.draft['version'], to='client@example.test',
                   cc='partner@example.test', subject=self.draft['subject'], body=self.draft['body'],
                   sha256=self.draft['sha256'], document_ids=[])
        return FakeReplyDoor('joe', dict(row, **draft))

    def run_outbox(self, door):
        return self.worker.run(self.settings, self.ports, door)

    def key(self, version=2):
        return str(uuid.uuid5(uuid.NAMESPACE_URL, f"outlook-outbox|{self.draft['proposal_id']}|{version}"))

    def receipts(self):
        return list((self.settings.send_state / 'outbox').glob('*.json'))

    def test_sends_an_approved_draft_and_records_it_through_door_22_only(self):
        door = self.door()
        counts = self.run_outbox(door)
        self.assertEqual((counts['sent'], counts['failed'], counts['receipt_failed']), (1, 0, 0))
        self.assertEqual(self.sent, [send_mod.Mail(('client@example.test',), ('partner@example.test',), (),
                                                   'Submitted subject', 'Submitted final text.')])
        self.assertEqual(door.deliveries(), [dict(
            idempotency_key=str(uuid.uuid5(uuid.UUID(self.key()), 'sent:sent-42')), version=2,
            sha256=self.draft['sha256'], status='sent', sent_item_id='sent-42',
            sent_at=datetime.fromtimestamp(int(NOW), timezone.utc).isoformat())])
        self.assertEqual({verb for verb, _ in self.calls}, {'mail-contact-policy'})
        self.assertEqual([p for m, p, _ in door.calls if m == 'GET'],
                         ['/jobs/reply-drafts?limit=100', '/jobs/reply-drafts?unconfirmed=true&limit=100'])
        self.assertEqual(self.receipts(), [])
        self.assertEqual(self.run_outbox(door)['sent'], 0)
        self.assertEqual(len(self.sent), 1)

    def test_failed_uncertain_send_requests_followup_until_late_sent_evidence_arrives(self):
        door = self.door()
        settings = replace(self.settings, engine_outbox=True, engine_credentials=Path('/fixture/engine.env'))
        self.ports.mailbox = FakeMailbox()
        with patch.object(self.worker, 'load_settings', return_value=settings), \
             patch.object(self.worker.engine_mail, 'connect', return_value=door), \
             patch.object(send_mod, 'default_ports', return_value=self.ports), \
             patch.object(self.worker, 'receipt_line', return_value=''), redirect_stdout(StringIO()):
            self.assertEqual(self.worker.main(), 1)
            self.clock.t += send_mod.DUPLICATE_WINDOW + 1
            self.assertEqual(self.worker.main(), 1)
            self.assertEqual(door.drafts[self.draft['proposal_id']]['status'], 'failed')
            self.assertEqual(self.worker.main(), 78)
            self.ports.mailbox = self.mailbox
            self.assertEqual(self.worker.main(), 0)
        self.assertEqual(door.drafts[self.draft['proposal_id']]['status'], 'sent')
        self.assertEqual(len(self.sent), 1)

    def test_unresolved_send_keeps_short_followup_across_a_clean_final_page(self):
        door = self.door()
        settings = replace(self.settings, engine_outbox=True, engine_credentials=Path('/fixture/engine.env'))
        self.ports.mailbox = FakeMailbox()
        with patch.object(self.worker, 'load_settings', return_value=settings), \
             patch.object(self.worker.engine_mail, 'connect', return_value=door), \
             patch.object(send_mod, 'default_ports', return_value=self.ports), \
             patch.object(self.worker, 'receipt_line', return_value=''), redirect_stdout(StringIO()):
            self.assertEqual(self.worker.main(), 1)
            self.clock.t += send_mod.DUPLICATE_WINDOW + 1
            self.assertEqual(self.worker.main(), 1)
            original = door.drafts[self.draft['proposal_id']]
            for index in range(100):
                draft_id = f'22222222-2222-4222-8222-{index:012x}'
                door.drafts[draft_id] = dict(original, draft_id=draft_id)

            self.assertEqual(self.worker.main(), 78)
            self.ports.mailbox = self.mailbox
            self.assertEqual(self.worker.main(), 78)
            self.assertEqual(original['status'], 'failed')
            self.assertEqual(self.worker.main(), 78)
            self.assertEqual(original['status'], 'sent')
            self.assertEqual(self.worker.main(), 0)
        self.assertEqual(len(self.sent), 1)

    def test_unconfirmed_pages_resume_without_retrying_rows_missing_local_evidence(self):
        door = self.door()
        first = next(iter(door.drafts.values()))
        first.update(status='failed', reason=f'unconfirmed_after_{send_mod.DUPLICATE_WINDOW}')
        other = dict(first, draft_id='22222222-2222-4222-8222-222222222222')
        door.drafts[other['draft_id']] = other
        door.page_size = 1

        self.assertEqual(self.run_outbox(door)['deferred'], 1)
        self.assertEqual(self.run_outbox(door)['deferred'], 0)
        self.assertEqual(door.deliveries(), [])
        self.assertEqual(self.sent, [])

    def test_body_check_is_counted_because_door_22_takes_no_reason_on_sent(self):
        counts = self.run_outbox(self.door())
        self.assertEqual(counts['sent_body_unverified'], 1)
        self.sent_body_fingerprint = send_mod.body_fingerprint('Other text.')
        self.mailbox.sent.clear()
        self.ports.out = Path(self.tmp) / 'second'
        counts = self.run_outbox(self.door(draft_id='22222222-2222-4333-8444-555555555555'))
        self.assertEqual(counts['sent_body_mismatch'], 1)
        self.assertIn('body_mismatch', (self.ports.out / send_mod.LEDGER).read_text())

    def test_crash_between_send_and_record_converges_without_a_second_send(self):
        door = self.door()
        door.refuse.append(('/jobs/reply-drafts/' + self.draft['proposal_id'], 503, 'database_unavailable'))
        self.assertEqual(self.run_outbox(door)['receipt_failed'], 1)
        [saved] = self.receipts()
        self.assertEqual(saved.stem, self.key())
        saved.unlink()  # The crash also lost the receipt; only the send ledger remembers the press.
        self.clock.t += 120
        counts = self.run_outbox(door)
        self.assertEqual((counts['sent'], counts['receipt_failed']), (1, 0))
        self.assertEqual(len(self.sent), 1)
        first, second = door.deliveries()
        self.assertEqual(first, second)
        self.assertEqual(door.drafts[self.draft['proposal_id']]['status'], 'sent')

    def test_saved_receipt_replays_with_the_same_key(self):
        door = self.door()
        door.refuse.append(('/jobs/reply-drafts/' + self.draft['proposal_id'], 503, 'database_unavailable'))
        self.run_outbox(door)
        counts = self.run_outbox(door)
        self.assertEqual((counts['sent'], counts['receipt_failed']), (0, 0))
        self.assertEqual(len(self.sent), 1)
        first, second = door.deliveries()
        self.assertEqual(first, second)
        self.assertEqual(self.receipts(), [])

    def test_final_refusal_is_not_retried_and_keeps_its_draft_fenced(self):
        door = self.door()
        door.refuse.append(('/jobs/reply-drafts/' + self.draft['proposal_id'], 409, 'draft_changed'))
        counts = self.run_outbox(door)
        self.assertEqual((counts['receipt_failed'], counts['receipt_refused']), (1, 1))
        door.drafts[self.draft['proposal_id']]['version'] = 3  # The partner approved it again.
        counts = self.run_outbox(door)
        self.assertEqual((counts['sent'], counts['receipt_refused']), (0, 1))
        self.assertEqual(len(self.sent), 1)
        self.assertEqual(len(door.deliveries()), 1)
        [saved] = self.receipts()
        self.assertEqual(json.loads(saved.read_text())['refused'], 'draft_changed')

    def reapprove_after_unpressed_refusal(self, door, status, refusal):
        door.refuse.append(('/jobs/reply-drafts/' + self.draft['proposal_id'], status, refusal))
        self.assertEqual(self.run_outbox(door)['sent'], 0)
        self.assertEqual(self.sent, [])
        door.drafts[self.draft['proposal_id']].update(version=3, cc='partner@example.test')
        counts = self.run_outbox(door)
        self.assertEqual((counts['sent'], counts['failed'], counts['receipt_failed']), (1, 0, 0))
        self.assertEqual(len(self.sent), 1)
        self.assertEqual(self.receipts(), [])
        return [(d['version'], d['status']) for d in door.deliveries()]

    def test_unsendable_draft_refused_as_changed_lets_its_reapproval_send(self):
        self.assertEqual(self.reapprove_after_unpressed_refusal(
            self.door(cc='someone-else@example.test'), 409, 'draft_changed'), [(2, 'failed'), (3, 'sent')])

    def test_replayed_unsendable_receipt_refused_as_changed_lets_its_reapproval_send_that_run(self):
        self.assertEqual(self.reapprove_after_unpressed_refusal(
            self.door(cc='someone-else@example.test'), 503, 'database_unavailable'),
            [(2, 'failed'), (2, 'failed'), (3, 'sent')])

    def test_aborted_press_refused_as_stale_lets_its_reapproval_send(self):
        original = self.ports.open_form

        def abort_once(item):
            form = original(item)
            def abort(**kwargs):
                self.ports.open_form = original
                raise send_mod.UserActive('user_active')
            form.press = abort
            return form
        self.ports.open_form = abort_once
        self.assertEqual(self.reapprove_after_unpressed_refusal(self.door(), 409, 'version_conflict'),
                         [(2, 'failed'), (3, 'sent')])

    def test_access_refusal_is_tried_again_next_run(self):
        door = self.door()
        door.refuse.append(('/jobs/reply-drafts/' + self.draft['proposal_id'], 401, 'unauthorized'))
        self.assertEqual(self.run_outbox(door)['receipt_failed'], 1)
        self.assertEqual(self.run_outbox(door)['receipt_failed'], 0)
        self.assertEqual(len(door.deliveries()), 2)
        self.assertEqual(self.receipts(), [])

    def test_failure_reason_goes_to_the_door(self):
        door = self.door(cc='someone-else@example.test')
        counts = self.run_outbox(door)
        self.assertEqual((counts['sent'], counts['failed']), (0, 1))
        self.assertEqual(door.deliveries(), [dict(idempotency_key=self.key(), version=2, sha256=self.draft['sha256'],
                                                  status='failed', reason='submission_recipients_invalid')])
        self.assertEqual(self.sent, [])

    def test_unconfirmed_draft_found_in_sent_items_records_sent(self):
        door = self.door()
        self.ports.confirm_seconds = 0
        self.ports.open_form = self.press_without_sent_copy()
        self.run_outbox(door)
        self.clock.t += send_mod.DUPLICATE_WINDOW + 60
        self.assertEqual(self.run_outbox(door)['failed'], 1)
        self.assertEqual(door.drafts[self.draft['proposal_id']]['status'], 'failed')
        self.assertEqual(door.drafts[self.draft['proposal_id']]['reason'], f'unconfirmed_after_{send_mod.DUPLICATE_WINDOW}')
        self.mailbox.sent.append(SentRow(ACCOUNT, 'client@example.test; partner@example.test',
                                         self.draft['subject'], int(NOW), 'sent-77'))
        self.run_outbox(door)
        self.assertEqual(door.drafts[self.draft['proposal_id']]['status'], 'sent')
        self.assertEqual(door.deliveries()[-1]['sent_item_id'], 'sent-77')
        self.assertEqual(len(self.pressed), 1)

    def press_without_sent_copy(self):
        self.pressed = []
        test = self

        class Form:
            def read(self):
                return send_mod.fields(test.pressed_item)

            def press(self, **kwargs):
                test.pressed.append(1)
                return 'fake'

            def closed(self):
                return True

            def discard(self):
                pass

        def open_form(item):
            self.pressed_item = item
            return Form()
        return open_form

    def test_draft_with_documents_stays_approved_and_unsent(self):
        door = self.door(document_ids=['33333333-2222-4333-8444-555555555555'])
        counts = self.run_outbox(door)
        self.assertEqual((counts['sent'], counts['failed'], counts['attachments_unsupported']), (0, 1, 1))
        self.assertEqual((self.sent, door.deliveries()), ([], []))
        self.assertEqual(door.drafts[self.draft['proposal_id']]['status'], 'approved')

    def test_every_page_of_approved_drafts_is_read(self):
        door = self.door()
        door.page_size = 1
        other = dict(door.drafts[self.draft['proposal_id']], draft_id='22222222-2222-4333-8444-555555555555',
                     to='other@example.test')
        door.drafts[other['draft_id']] = other
        self.run_outbox(door)
        self.assertEqual(sorted(p.split('/')[3] for m, p, _ in door.calls if m == 'POST'), sorted(door.drafts))

    def test_queue_for_another_partner_is_refused(self):
        door = self.door()
        door.owner = 'dell'
        with self.assertRaisesRegex(ValueError, 'outbox_identity_or_schema_mismatch'):
            self.run_outbox(door)
        self.assertEqual(self.sent, [])

    def test_main_reads_the_switch(self):
        from lib import outlook_runtime
        door = self.door()
        on = replace(self.settings, engine_mail=True, engine_outbox=True, engine_credentials=Path('/x/engine.env'))
        for settings, expected in ((self.settings, None), (on, door)):
            with self.subTest(engine_outbox=settings.engine_outbox), \
                 patch.object(self.worker, 'load_settings', return_value=settings), \
                 patch.object(type(settings), 'require_repo'), \
                 patch.object(send_mod, 'default_ports', return_value=self.ports), \
                 patch.object(self.worker.engine_mail, 'connect', return_value=door) as connect, \
                 patch.object(self.worker, 'run', return_value=dict(failed=0, receipt_failed=0, deferred=0)) as run, \
                 patch.object(self.worker, 'receipt_line', return_value=''), redirect_stdout(StringIO()):
                self.assertEqual(self.worker.main(), 0)
                self.assertEqual(run.call_args.args[2], expected)
                self.assertEqual(connect.call_count, int(expected is not None))

    def test_settings_switch_needs_engine_mail(self):
        def settings(**values):
            write_settings(self.home, self.repo, owner='joe', account=ACCOUNT, internal_domain='example.test',
                           services=['outbox'], partner_cc='partner@example.test', **values)
            return load_settings(self.home)
        with self.assertRaisesRegex(ValueError, 'engine_outbox.*requires engine_mail'):
            settings(engine_outbox=True)
        with self.assertRaisesRegex(ValueError, 'engine_outbox.*true or false'):
            settings(engine_outbox='yes', engine_mail=True, engine_credentials='/x/engine.env')
        self.assertFalse(settings().engine_outbox)
        self.assertTrue(settings(engine_outbox=True, engine_mail=True, engine_credentials='/x/engine.env').engine_outbox)


class AttachmentTests(unittest.TestCase):
    """Attachments ride only on submitted mail and go out through one fake AppleScript run."""

    def setUp(self):
        self.tmp = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.home, self.root = self.tmp / 'home', self.tmp / 'deals'
        self.repo = self.tmp / 'repo'
        (self.root / 'deal-001').mkdir(parents=True)
        self.file = self.root / 'deal-001' / 'packet-001.pdf'
        self.file.write_bytes(b'%PDF-synthetic')
        self.settings_for(attachment_root=str(self.root), attachment_max_bytes=1000)
        self.enterContext(patch.object(send_mod, 'account', lambda: ACCOUNT))
        self.default, self.real_default_sender = f'{ACCOUNT}_ActiveSyncExchange_HxS', send_mod.default_sender
        self.enterContext(patch.object(send_mod, 'default_sender', lambda: self.default))
        self.mailbox, self.clock, self.scripts, self.forms = FakeMailbox(), Clock(), [], []
        self.reply = 'sent'
        self.ports = Ports(lambda item: self.forms.append(item), self.mailbox, lambda: 600,
                           lambda verb, args: {'recipients': [{'email': e, 'blocked': False} for e in args['emails']]},
                           now=self.clock.now, sleep=self.clock.sleep, out=self.tmp / 'send',
                           script_send=self.script_send)

    def settings_for(self, **overrides):
        write_settings(self.home, self.repo, account=ACCOUNT, internal_domain='example.test',
                       partner_cc='partner@example.test', **overrides)
        self.settings = load_settings(self.home)
        self.enterContext(patch.object(send_mod, 'load_settings', lambda: self.settings))

    def script_send(self, mail):
        self.scripts.append(mail)
        if self.reply == 'sent':
            self.mailbox.sent.append(SentRow(ACCOUNT, '; '.join(mail.recipients), mail.subject,
                                             int(self.clock.t) + 30, 'sent-7'))
        if isinstance(self.reply, Exception):
            raise self.reply
        return self.reply

    def mail(self, *paths):
        return send_mod.Mail(('person-a@example.test',), ('partner@example.test',), (), 'subject-001',
                             'Body text.', send_mod.attachments(paths or [str(self.file)]))

    def ledger_text(self):
        return (self.tmp / 'send' / send_mod.LEDGER).read_text()

    def dispatch(self, mail, key):
        return send_mod._write_transport(mail, key, self.ports, send_requested=True, submitted=True)

    def test_submitted_mail_sends_through_one_script_and_confirms(self):
        result = self.dispatch(self.mail(), 'k1')
        self.assertEqual((result.state, result.mode, result.sent_item_id), (State.DONE, 'script', 'sent-7'))
        self.assertEqual(len(self.scripts), 1)
        self.assertEqual(self.forms, [])
        self.assertNotIn('packet-001', self.ledger_text())
        self.assertNotIn('deal-001', self.ledger_text())
        rows = [json.loads(line) for line in self.ledger_text().splitlines()]
        self.assertEqual([r['attachments'] for r in rows],
                         [{'count': 1, 'sha256': [send_mod._digest(self.file)]}] * 2)
        again = self.dispatch(self.mail(), 'k1')
        self.assertEqual(again.state, State.DONE)
        self.assertEqual(len(self.scripts), 1)

    def test_plain_send_and_cli_refuse_attachments_before_anything_runs(self):
        result = send_mod.send(['person-a@example.test'], [], [], 'subject-001', 'Body.',
                               idempotency_key='k2', ports=self.ports, send_requested=True,
                               attachments=[str(self.file)])
        self.assertEqual((result.state, result.reason), (State.REFUSED, 'attachments_require_submission'))
        direct = send_mod._write_transport(self.mail(), 'k3', self.ports, send_requested=True)
        self.assertEqual(direct.reason, 'attachments_require_submission')
        self.assertEqual((self.scripts, self.forms), ([], []))
        self.assertFalse((self.tmp / 'send' / send_mod.LEDGER).exists())

    def test_partial_attachment_set_aborts_without_sending(self):
        self.reply = 'aborted'
        result = self.dispatch(self.mail(), 'k4')
        self.assertEqual((result.state, result.reason), (State.FAILED, 'aborted_before_dispatch'))
        self.assertEqual(self.mailbox.sent, [])
        self.assertIn('aborted_before_dispatch', self.ledger_text())

    def test_only_a_validated_submission_reaches_the_transport(self):
        mail = self.mail()
        self.assertTrue(send_mod.partner_copied(mail, self.settings))
        result = send_mod.send_submitted(mail, ports=self.ports)
        self.assertEqual((result.state, result.reason), (State.REFUSED, 'submission_required'))
        self.assertEqual((self.scripts, self.forms), ([], []))
        self.assertFalse((self.tmp / 'send' / send_mod.LEDGER).exists())

    def test_partner_copy_rule(self):
        for cc in ((), ('someone@example.test',), ('partner@example.test', 'someone@example.test')):
            with self.subTest(cc=cc):
                self.assertFalse(send_mod.partner_copied(replace(self.mail(), cc=cc), self.settings))
        self.assertFalse(send_mod.partner_copied(replace(self.mail(), bcc=('x@example.test',)), self.settings))

    def test_another_default_sender_is_refused_before_dispatch(self):
        for default in ('someone@example.test_ActiveSyncMicrosoft_HxS', None, ACCOUNT):
            with self.subTest(default=default):
                self.default = default
                result = self.dispatch(self.mail(), 'k10')
                self.assertEqual((result.state, result.reason), (State.FAILED, 'default_sender_mismatch'))
        self.assertEqual(self.scripts, [])
        self.assertFalse((self.tmp / 'send' / send_mod.LEDGER).exists())

    def test_default_sender_reads_the_profile_preference(self):
        profile = self.tmp / 'profile-a'
        self.assertIsNone(self.real_default_sender(profile))
        profile.mkdir()
        prefs = profile / 'ProfilePreferences.plist'
        prefs.write_bytes(plistlib.dumps({'DefaultAccountIdentifier': 'a@example.test_ActiveSyncExchange_HxS'}))
        self.assertEqual(self.real_default_sender(profile), 'a@example.test_ActiveSyncExchange_HxS')
        prefs.write_bytes(b'not a plist')
        self.assertIsNone(self.real_default_sender(profile))

    def test_configured_profile_controls_the_sender_check(self):
        main, alternate = self.tmp / 'Main Identity', self.tmp / 'Alternate Identity'
        for profile, default in ((main, 'someone@example.test_ActiveSyncMicrosoft_HxS'),
                                 (alternate, f'{ACCOUNT}_ActiveSyncExchange_HxS')):
            profile.mkdir()
            (profile / 'ProfilePreferences.plist').write_bytes(
                plistlib.dumps({'DefaultAccountIdentifier': default}))
        self.enterContext(patch.object(send_mod, 'default_sender', self.real_default_sender))
        for profile, state, k in ((main, State.FAILED, 'k12'), (alternate, State.DONE, 'k11')):
            with self.subTest(profile=profile.name):
                self.settings_for(attachment_root=str(self.root), attachment_max_bytes=1000, profile=str(profile))
                self.assertEqual(self.dispatch(self.mail(), k).state, state)
        self.assertEqual(len(self.scripts), 1)

    def test_failed_cleanup_is_its_own_failure_and_never_resends(self):
        self.ports.script_send = None
        with patch.object(send_mod.subprocess, 'run',
                          return_value=subprocess.CompletedProcess([], 0, 'cleanup_failed\n', '')) as run:
            first = self.dispatch(self.mail(), 'k9')
            second = self.dispatch(self.mail(), 'k9')
        self.assertEqual((first.state, first.reason), (State.FAILED, 'abort_cleanup_failed'))
        self.assertEqual((second.state, second.reason), (State.FAILED, 'abort_cleanup_failed'))
        self.assertEqual(run.call_count, 1)
        self.assertEqual(self.mailbox.sent, [])
        script = run.call_args.kwargs['input']
        self.assertIn('delete m\non error\nreturn "cleanup_failed"', script)

    def test_transport_failure_is_unconfirmed_and_never_retried(self):
        self.reply = send_mod.UiFailure('transport_TimeoutExpired_000000000000')
        first = self.dispatch(self.mail(), 'k5')
        self.assertEqual(first.state, State.PRESSED_UNCONFIRMED)
        second = self.dispatch(self.mail(), 'k5')
        self.assertEqual(second.state, State.PRESSED_UNCONFIRMED)
        self.assertEqual(len(self.scripts), 1)

    def test_file_changed_after_admission_is_refused_before_dispatch(self):
        mail = self.mail()
        self.file.write_bytes(b'%PDF-changed!!')
        result = self.dispatch(mail, 'k6')
        self.assertEqual((result.state, result.reason), (State.FAILED, 'attachment_changed'))
        self.assertEqual(self.scripts, [])

    def test_admission_resolves_links_and_dots_before_the_root_check(self):
        outside = self.tmp / 'outside.pdf'
        outside.write_bytes(b'x')
        (self.root / 'deal-001' / 'link.pdf').symlink_to(outside)
        for path, reason in ((str(self.root / 'deal-001' / '..' / '..' / 'outside.pdf'), 'attachment_outside_root'),
                             (str(self.root / 'deal-001' / 'link.pdf'), 'attachment_outside_root'),
                             (str(self.root / 'deal-001' / 'missing.pdf'), 'attachment_missing'),
                             (str(self.root / 'deal-001'), 'attachment_not_regular_file'),
                             ('deal-001/packet-001.pdf', 'attachment_path_not_absolute')):
            with self.subTest(reason=reason), self.assertRaisesRegex(ValueError, f'^{reason}$'):
                send_mod.attachments([path])

    def test_size_cap_and_missing_settings_fail_closed(self):
        self.file.write_bytes(b'x' * 1001)
        with self.assertRaisesRegex(ValueError, '^attachments_too_large$'):
            send_mod.attachments([str(self.file)])
        self.settings_for()
        with self.assertRaisesRegex(ValueError, '^attachment_settings_missing$'):
            send_mod.attachments([str(self.file)])
        self.settings_for(attachment_root=str(self.tmp / 'gone'), attachment_max_bytes=1000)
        with self.assertRaisesRegex(ValueError, '^attachment_root_missing$'):
            send_mod.attachments([str(self.file)])

    def test_settings_reject_relative_root_and_nonpositive_cap(self):
        for overrides in (dict(attachment_root='deals'), dict(attachment_root=str(self.root) + '/../x'),
                          dict(attachment_max_bytes=0), dict(attachment_max_bytes='10')):
            with self.subTest(overrides=overrides):
                write_settings(self.home, self.repo, **overrides)
                with self.assertRaises(ValueError):
                    load_settings(self.home)

    def test_fingerprint_binds_content_and_leaves_plain_mail_unchanged(self):
        with_file = self.mail()
        plain = replace(with_file, attachments=())
        self.assertNotEqual(send_mod.fingerprint(with_file), send_mod.fingerprint(plain))
        identity = ['send', ACCOUNT, 'subject-001', sorted(plain.recipients)]
        self.assertEqual(send_mod.fingerprint(plain),
                         __import__('hashlib').sha256(json.dumps(identity).encode()).hexdigest())

    def test_script_attaches_every_file_verifies_count_and_keeps_paths_off_argv(self):
        mail = replace(self.mail(), subject='Quote " and \\ slash')
        script = send_mod.applescript(mail)
        self.assertIn('set f0 to POSIX file "' + str(self.file.resolve()) + '"', script)
        self.assertIn('subject:"Quote \\" and \\\\ slash"', script)
        self.assertLess(script.index('is not 1 then error'), script.index('send m'))
        self.assertLess(script.index('delete m'), script.index('send m'))
        self.assertIn('make new cc recipient at m', script)
        with patch.object(send_mod.subprocess, 'run',
                          return_value=subprocess.CompletedProcess([], 0, 'sent\n', '')) as run:
            self.assertEqual(send_mod.applescript_send(mail), 'sent')
        self.assertEqual(run.call_args.args[0], ['osascript', '-'])
        self.assertIn(str(self.file.resolve()), run.call_args.kwargs['input'])

    def test_control_characters_are_refused_before_dispatch(self):
        mail = replace(self.mail(), body='Bad \x07 bell')
        result = self.dispatch(mail, 'k7')
        self.assertEqual((result.state, result.reason), (State.FAILED, 'unscriptable_text'))
        self.assertEqual(self.scripts, [])


class ManagedSendTests(unittest.TestCase):
    setUp = OutboxTests.setUp
    carr = OutboxTests.carr

    def job(self, route='background', copy='confirmed', claim='initial'):
        fixture = json.loads((ROOT / 'ops/fixtures/home-mail/send-outcomes.json').read_text())
        attempt = send_mod.AttemptIdentity(**fixture['attempts'][copy])
        self.draft = dict(self.draft, proposal_id=attempt.draft_id, version=attempt.approved_revision)
        draft = self.worker.SubmittedDraft.parse(self.draft, self.settings)
        return self.worker.ManagedJob(draft, attempt, claim, send_mod.SendRoute(route)), fixture

    def run_managed(self, job, routes, grant, door=None):
        batch = self.worker.ManagedBatch(job.attempt.mailbox_user_id, (job,), routes, grant)
        return self.worker.run(self.settings, self.ports, door, managed=batch)

    def bindings(self):
        return self.worker.managed_bindings(self.settings, self.ports.out)

    def transport(self, job, fixture, crash=None):
        capture = fixture['capture']
        prepared = send_mod.PreparedMail('synthetic-prepared-item', capture['binding_id'],
                                         job.attempt.mailbox_user_id, job.draft.mail)

        def prepare(mail, attempt):
            self.assertEqual((mail, attempt), (job.draft.mail, job.attempt))
            if crash == 'preparation':
                raise InterruptedError('before binding')
            return prepared

        def submit(item):
            self.assertEqual(item, prepared)
            self.assertEqual(self.bindings(), [dict(vars(job.attempt), binding_id=item.binding_id,
                                                     prepared_item_id=item.item_id, route=job.route.value)])
            if crash == 'before-send':
                raise InterruptedError('before Send')
            self.sent.append(item.item_id)
            self.mailbox.sent.append(dict(capture, binding_id=item.binding_id))
            if crash == 'after-send':
                raise InterruptedError('before receipt')

        return send_mod.ManagedTransport(prepare, submit)

    def test_route_crash_matrix_uses_the_same_binding_after_restart(self):
        for route in ('background', 'foreground', 'saved-item'):
            for crash in ('grant', 'before-send', 'after-send'):
                with self.subTest(route=route, crash=crash):
                    self.ports.out = self.settings.send_state / route / crash
                    self.sent.clear()
                    job, fixture = self.job(route)
                    lookalike = dict(fixture['capture'], binding_id=None, sent_item_id='independent-copy',
                                     subject=job.draft.mail.subject, body=job.draft.mail.body)
                    foreign = dict(fixture['capture'], mailbox_user_id=str(uuid.UUID(int=42)))
                    self.mailbox.sent = [lookalike, foreign]
                    transport = self.transport(job, fixture, crash)
                    grants = []

                    def grant(request, binding):
                        grants.append(request.claim)
                        self.assertEqual(self.bindings()[0]['binding_id'], binding.binding_id)
                        if crash == 'grant':
                            raise InterruptedError('after the fence, before Send')
                        return self.worker.Grant.FRESH

                    transport = send_mod.ManagedTransport(Mock(wraps=transport.prepare), Mock(wraps=transport.submit))
                    with self.assertRaises(InterruptedError):
                        self.run_managed(job, {job.route: transport}, grant)
                    at_crash = self.bindings()
                    self.assertEqual(len(at_crash), 1)
                    self.run_managed(replace(job, claim='replacement'), {job.route: transport}, grant)
                    self.worker.run(self.settings, self.ports)
                    self.assertEqual(grants, ['initial'])
                    self.assertEqual(transport.prepare.call_count, 1)
                    self.assertEqual(transport.submit.call_count, int(crash != 'grant'))
                    self.assertEqual(self.bindings(), at_crash)
                    captures = [row for row in self.mailbox.sent
                                if row['mailbox_user_id'] == at_crash[0]['mailbox_user_id']
                                and row['binding_id'] == at_crash[0]['binding_id']]
                    if crash == 'after-send':
                        self.assertEqual(self.sent, ['synthetic-prepared-item'])
                        self.assertEqual(captures, [fixture['capture']])
                    else:
                        self.assertEqual(self.sent, [])
                        self.assertEqual(captures, [])
        self.assertNotIn('record-email-sent', [verb for verb, _ in self.calls])

    def test_preparation_can_be_reclaimed_and_a_replayed_grant_never_sends(self):
        job, fixture = self.job()
        transport = self.transport(job, fixture, 'preparation')
        grants = []

        def grant(request, binding):
            grants.append(request.claim)
            return self.worker.Grant.REPLAYED

        with self.assertRaises(InterruptedError):
            self.run_managed(job, {job.route: transport}, grant)
        self.assertEqual(self.bindings(), [])
        fresh = replace(job, claim='replacement')
        self.run_managed(fresh, {fresh.route: self.transport(fresh, fixture)}, grant)
        self.run_managed(fresh, {fresh.route: self.transport(fresh, fixture)}, grant)
        self.assertEqual(grants, ['replacement'])
        self.assertEqual(self.sent, [])

    def test_definitive_grant_refusal_allows_fresh_claim_but_keeps_legacy_fence(self):
        job, fixture = self.job()
        transport = self.transport(job, fixture)
        self.run_managed(job, {job.route: transport}, lambda *_: self.worker.Grant.REFUSED)
        self.assertEqual(self.bindings(), [])
        self.assertEqual(send_mod.send_submitted(job.draft, ports=self.ports).state, State.REFUSED)
        fresh = replace(job, claim='replacement')
        self.run_managed(fresh, {fresh.route: self.transport(fresh, fixture)}, lambda *_: self.worker.Grant.FRESH)
        self.assertEqual(self.sent, ['synthetic-prepared-item'])
        self.assertEqual(self.mailbox.sent, [fixture['capture']])

    def test_binding_write_failure_cannot_request_grant_or_send(self):
        job, fixture = self.job()
        save = self.worker._save

        def fail_on_binding(path, row):
            if row.get('binding') is not None:
                raise OSError('binding storage unavailable')
            save(path, row)

        with patch.object(self.worker, '_save', fail_on_binding), self.assertRaises(OSError):
            self.run_managed(job, {job.route: self.transport(job, fixture)}, self.fail)
        self.assertEqual(self.bindings(), [])
        self.assertEqual(self.sent, [])

    def test_same_mailbox_cannot_bind_a_second_attempt_to_the_same_item_or_marker(self):
        first, fixture = self.job()
        self.run_managed(first, {first.route: self.transport(first, fixture)}, lambda *_: self.worker.Grant.REPLAYED)
        second, _ = self.job(copy='pending')
        transport = self.transport(second, fixture)
        for changes in (dict(item_id='different-prepared-item'), dict(binding_id='different-marker')):
            with self.subTest(changes=changes):
                def prepare(mail, attempt):
                    return replace(transport.prepare(mail, attempt), **changes)

                self.run_managed(second, {second.route: replace(transport, prepare=prepare)}, self.fail)
        self.assertEqual([row['attempt_id'] for row in self.bindings()], [first.attempt.attempt_id])
        self.assertEqual(self.sent, [])

    def test_disabled_route_never_prepares_or_grants(self):
        job, _ = self.job('foreground', 'pending')
        transport = send_mod.ManagedTransport(self.fail, self.fail)
        self.run_managed(job, {send_mod.SendRoute.BACKGROUND: transport}, self.fail)
        self.assertEqual(self.sent, [])
        self.assertEqual(self.bindings(), [])

    def test_wrong_mailbox_or_prepared_content_never_requests_grant(self):
        job, fixture = self.job()
        for wrong in (dict(mailbox_user_id='foreign-mailbox'), dict(binding_id=''),
                      dict(mail=replace(job.draft.mail, body='Different synthetic content.'))):
            with self.subTest(field=next(iter(wrong))):
                transport = self.transport(job, fixture)
                invalid = lambda mail, attempt: replace(transport.prepare(mail, attempt), **wrong)
                self.run_managed(job, {job.route: send_mod.ManagedTransport(invalid, self.fail)}, self.fail)
        self.assertEqual(self.bindings(), [])
        self.assertEqual(self.sent, [])

    def test_drained_mailboxes_keep_cached_batches_and_receipts_fenced_on_restart(self):
        for engine in (False, True):
            for owner, account, copy in (('joe', ACCOUNT, 'confirmed'),
                                         ('dell', 'other@example.test', 'pending')):
                with self.subTest(engine=engine, owner=owner):
                    self.settings = replace(self.settings, owner=owner, account=account)
                    self.ports.out = Path(self.tmp) / str(engine) / owner
                    self.calls.clear()
                    self.ports.carr = self.carr
                    job, _ = self.job(copy=copy)
                    if owner == 'dell':
                        job = replace(job, attempt=replace(job.attempt, mailbox_user_id=str(uuid.UUID(int=42))))
                    record = self.carr

                    def carr(verb, args):
                        response = record(verb, args)
                        if verb == 'outbox-for-sender':
                            response['owner'] = owner
                        return response

                    self.ports.carr = carr
                    row = dict(self.draft, draft_id=job.attempt.draft_id, document_ids=[])
                    door = FakeReplyDoor(owner, row) if engine else None
                    root = self.ports.out / 'outbox'
                    root.mkdir(parents=True)
                    receipt_file = root / f'{job.draft.key}.json'
                    receipt_file.write_text(json.dumps(job.draft.receipt(send_mod.Result(
                        State.DONE, 'confirmed_in_mailbox', sent_item_id='legacy-observation', sent_at='synthetic'))))
                    with (root / 'lock').open('a') as lock:
                        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
                        self.assertEqual(self.run_managed(job, {}, self.fail, door)['deferred'], 1)
                    self.run_managed(job, {}, self.fail, door)
                    book = (self.worker.Engine(door, owner, {}, self.ports.out) if door
                            else self.worker.RecordLayer(carr, owner, self.ports.out))
                    self.assertEqual(book.approved(), [])
                    self.worker.run(self.settings, self.ports, door)
                    self.assertEqual(send_mod.send_submitted(job.draft, ports=self.ports).state, State.REFUSED)
                    self.assertTrue(receipt_file.exists())
                    self.assertEqual(self.sent, [])
                    self.assertNotIn('record-email-sent', [verb for verb, _ in self.calls])
                    if door:
                        self.assertEqual(door.deliveries(), [])

    def test_fenced_legacy_attempt_stays_pending_and_other_profile_can_dispatch(self):
        job, fixture = self.job()
        self.ports.out.mkdir()
        ledger = send_mod.Ledger(self.ports.out / send_mod.LEDGER)
        ledger.append(job.draft.key, 'send', 'pressing', send_mod.fingerprint(job.draft.mail), NOW)
        self.run_managed(job, {job.route: self.transport(job, fixture)}, self.fail)
        self.assertEqual(self.bindings(), [])
        self.assertEqual(self.sent, [])
        self.ports.out = Path(self.tmp) / 'other-profile'
        self.settings = replace(self.settings, owner='dell', account='other@example.test')
        door = FakeReplyDoor('dell', dict(self.draft, draft_id=job.attempt.draft_id, document_ids=[]))
        self.worker.run(self.settings, self.ports, door)
        self.assertEqual(self.sent, [job.draft.mail])

    def test_saved_legacy_receipt_fences_managed_send_without_sender_ledger(self):
        job, fixture = self.job()
        root = self.ports.out / 'outbox'
        root.mkdir(parents=True)
        receipt_file = root / f'{job.draft.key}.json'
        receipt = job.draft.receipt(send_mod.Result(
            State.DONE, 'confirmed_in_mailbox', sent_item_id='legacy-observation',
            sent_at='2026-10-20T14:00:00+00:00'))
        receipt_file.write_text(json.dumps(receipt))
        grants = []

        def grant(*args):
            grants.append(args)
            return self.worker.Grant.FRESH

        self.run_managed(job, {job.route: self.transport(job, fixture)}, grant)
        self.assertEqual(self.sent, [])
        self.assertEqual(grants, [])
        self.assertEqual(json.loads(receipt_file.read_text()), receipt)


class ManagedReplyDoor(FakeReplyDoor):
    def __init__(self, jobs):
        super().__init__('joe')
        self.current = {job.attempt.draft_id: job for job in jobs}
        self.outcomes = {job.attempt.attempt_id: 'pending' for job in jobs}
        self.bindings = {}
        self.grants = []
        self.captures = []
        self.stale_failures = 0
        self.lose_binding_ack = False
        self.lose_failure_ack = False

    def grant(self, job, prepared):
        from lib.outlook_outbox import Grant
        self.grants.append(job.attempt.attempt_id)
        return Grant.FRESH

    def retry(self, job, attempt_id):
        attempt = job.attempt
        current = self.current[attempt.draft_id]
        if current != job:
            return current
        if self.outcomes[attempt.attempt_id] != 'failed':
            return None
        successor = replace(attempt, attempt_id=attempt_id, approved_revision=attempt.approved_revision + 1)
        fresh = replace(job, draft=replace(job.draft, version=successor.approved_revision),
                        attempt=successor, claim=str(uuid.UUID(int=92)))
        self.current[attempt.draft_id] = fresh
        self.outcomes[attempt_id] = 'pending'
        return fresh

    def __call__(self, method, path, body):
        from lib.engine_mail import Reply
        if path == '/jobs/leads/sources':
            return Reply(200, {'senders': []})
        if path == '/jobs/calendar/agenda':
            return Reply(200, {'observed_at': json.loads(body)['observed_at']})
        if method == 'GET':
            return super().__call__(method, path, body)
        request = json.loads(body)
        self.calls.append((method, path, request))
        if path == '/jobs/activities':
            capture = request['email'].get('sent_capture')
            if capture:
                self.captures.append(capture)
                attempt_id = self.bindings.get(capture['binding_id'])
                if self.outcomes.get(attempt_id) == 'pending':
                    self.outcomes[attempt_id] = 'confirmed_sent'
            return Reply(201, {'activity_id': str(uuid.UUID(int=93)), 'existing': False,
                               'about': [], 'unmatched': []})
        _, _, _, draft_id, action = path.split('/')
        job = self.current[draft_id]
        attempt = job.attempt
        identity = dict(draft_id=draft_id, version=attempt.approved_revision, attempt_id=attempt.attempt_id)
        if any(request[field] != identity[field] for field in ('version', 'attempt_id')):
            self.stale_failures += int(action == 'failure')
            return Reply(409, {'error': 'draft_changed', 'version': identity['version']})
        if action == 'binding' and attempt.attempt_id in self.grants:
            self.bindings[request['binding_id']] = attempt.attempt_id
            if self.lose_binding_ack:
                return Reply(0, {})
            return Reply(200, {**identity, 'binding_id': request['binding_id']})
        if (action == 'failure' and request['kind'] == 'not_submitted'
                and (attempt.attempt_id in self.grants or request.get('claim_token') == job.claim)):
            self.outcomes[attempt.attempt_id] = 'failed'
            if self.lose_failure_ack:
                self.lose_failure_ack = False
                return Reply(0, {})
            return Reply(200, {**identity, 'outcome': 'failed'})
        raise AssertionError((path, request))

    def failures(self):
        return [request for _, path, request in self.calls if path.endswith('/failure')]


class ManagedRetryTests(unittest.TestCase):
    setUp = OutboxTests.setUp
    carr = OutboxTests.carr
    job = ManagedSendTests.job

    def run_batch(self, jobs, transport, door):
        batch = self.worker.ManagedBatch(jobs[0].attempt.mailbox_user_id, jobs,
                                         {jobs[0].route: transport}, door.grant)
        return self.worker.run(self.settings, self.ports, door, managed=batch)

    def observe(self, door, messages):
        support = runpy.run_path(str(ROOT / 'ops/outlook-intake-selftest.py'))
        case = support['IntakeTest']()
        self.addCleanup(case.doCleanups)
        case.setUp()
        intake, router = support['intake'], support['email_router']
        settings = replace(load_settings(case.home), account=ACCOUNT, send_state=self.ports.out,
                           engine_mail=True, engine_credentials=case.tmp / 'synthetic')
        rows = []
        for item, sent_item_id, marker in messages:
            row = support['mail'](ACCOUNT if marker else 'postmaster@example.test', -timedelta(hours=1),
                                  recipients=item.mail.to[0] if item else ACCOUNT,
                                  subject=item.mail.subject if item else 'Delivery status notification',
                                  message_id=f'<{sent_item_id}@example.test>')
            if marker:
                row.update(sent_folder=True, mailbox_user_id=item.mailbox_user_id,
                           sent_item_id=sent_item_id, binding_id=marker, sent_at=None)
            else:
                row['body'] = ('Reporting-MTA: dns; mx.example.test\n'
                               'Original-Message-ID: <ambiguous-one@example.test>\n'
                               'Final-Recipient: rfc822; pending@example.test\nAction: failed\nStatus: 5.7.520\n'
                               'Diagnostic-Code: smtp; 550 5.7.520 Message rejected')
            rows.append(row)
        support['write_db'](case.fake.fixture, rows)
        attachments = [(index, file.path.name, file.size) for index, (item, _, marker) in enumerate(messages, 1)
                       if marker for file in item.mail.attachments]
        if attachments:
            with sqlite3.connect(case.fake.fixture) as store:
                store.executescript("""
                    CREATE TABLE message_keys (message_id INTEGER, local_key INTEGER);
                    CREATE TABLE attachments (id INTEGER PRIMARY KEY, message_key INTEGER, name TEXT,
                      size INTEGER, content_type TEXT, content_id TEXT);
                """)
                store.executemany('INSERT INTO message_keys VALUES (?,?)',
                                  [(index, index) for index in sorted({record[0] for record in attachments})])
                store.executemany("INSERT INTO attachments VALUES (NULL, ?, ?, ?, 'application/pdf', NULL)",
                                  attachments)
        with patch.object(intake, '__file__', str(case.repo / 'lib/outlook_intake.py')), \
                patch.object(Path, 'home', return_value=case.home), \
                patch.object(intake, 'load_settings', return_value=settings), \
                patch.object(intake, 'datetime', wraps=datetime) as clock, \
                patch.object(intake, '_carr', return_value=case.fake.carr), \
                patch.object(intake, '_contacts', return_value=case.fake.contacts), \
                patch.object(intake, '_decoder', return_value=case.fake.decode), \
                patch.object(intake.engine_mail, 'connect', return_value=door), \
                patch.object(router, 'step'), redirect_stdout(StringIO()):
            clock.now.return_value = support['NOW']
            self.assertEqual(intake.main(), 0)
        case.doCleanups()

    def test_mixed_copies_retry_one_attempt_and_ignore_stale_outcomes(self):
        confirmed, fixture = self.job(copy='confirmed')
        pending, _ = self.job(copy='pending')
        failed, _ = self.job(copy='failed')
        jobs = (confirmed, pending, failed)
        door = ManagedReplyDoor(jobs)
        door.lose_failure_ack = True
        prepared, submissions = {}, []
        fixture_capture = fixture['capture']
        ids = {attempt['attempt_id']: copy for copy, attempt in fixture['attempts'].items()}
        ids[fixture['retry_attempt_id']] = 'retry'

        def prepare(mail, attempt):
            copy = ids.get(attempt.attempt_id, 'ineligible')
            binding = fixture_capture['binding_id'] if copy == 'confirmed' else 'sample-binding-' + copy
            item = send_mod.PreparedMail('prepared-' + copy, binding, attempt.mailbox_user_id, mail)
            prepared[copy] = item
            return item

        def submit(item):
            submissions.append(item.item_id)
            if item == prepared.get('pending'):
                raise TimeoutError('Outlook acknowledgement was lost')
            if item == prepared.get('failed'):
                raise send_mod.NotSubmitted(fixture['failure']['reason'])
            if item == prepared.get('retry'):
                self.assertEqual(self.run_batch((fresh,), transport, door)['deferred'], 1)

        transport = send_mod.ManagedTransport(prepare, submit)
        self.run_batch(jobs, transport, door)
        initial = ['prepared-confirmed', 'prepared-pending', 'prepared-failed']
        self.assertEqual(submissions, initial)
        bound, uncertain = prepared['confirmed'], prepared['pending']
        self.observe(door, [(bound, fixture_capture['sent_item_id'], bound.binding_id),
                            (uncertain, 'ambiguous-one', uncertain.binding_id),
                            (uncertain, 'ambiguous-two', uncertain.binding_id),
                            (None, 'late-delivery-report', None)])
        self.assertEqual({capture['sent_item_id']: capture['binding_id'] for capture in door.captures},
                         {fixture_capture['sent_item_id']: bound.binding_id, 'ambiguous-one': None,
                          'ambiguous-two': None})
        self.assertFalse(any(body and body.get('email', {}).get('message_id') == 'late-delivery-report@example.test'
                             for _, _, body in door.calls))
        self.assertEqual(list(door.outcomes.values()), ['confirmed_sent', 'pending', 'failed'])
        self.assertEqual(door.failures()[0]['reason'], fixture['failure']['reason'])
        self.assertEqual(len(door.failures()), 1)
        self.assertNotIn('claim_token', door.failures()[0])
        fresh = door.retry(failed, fixture['retry_attempt_id'])
        self.assertEqual(door.retry(failed, str(uuid.uuid4())), fresh)
        self.run_batch((fresh,), transport, door)
        self.assertEqual(door.outcomes[fresh.attempt.attempt_id], 'pending')
        self.assertEqual(door.stale_failures, 1)
        for neighbor in (confirmed, pending):
            with self.subTest(copy=neighbor.attempt.draft_id):
                self.assertIsNone(door.retry(neighbor, str(uuid.uuid4())))
                ineligible = replace(neighbor, draft=replace(neighbor.draft, version=3),
                                     attempt=replace(neighbor.attempt, approved_revision=3,
                                                     attempt_id=str(uuid.uuid4())))
                self.run_batch((ineligible,), transport, door)
        self.run_batch((fresh, *jobs), transport, door)
        self.assertEqual(submissions, initial + ['prepared-retry'])
        self.assertNotIn('ineligible', prepared)
        self.assertEqual(door.grants.count(fresh.attempt.attempt_id), 1)
        old, new = prepared['failed'], prepared['retry']
        self.assertNotEqual(old.binding_id, new.binding_id)
        self.assertEqual(door.failures()[1:], door.failures()[:1])
        self.observe(door, [(old, 'stale-old-attempt', old.binding_id)])
        self.assertEqual(door.captures[-1]['binding_id'], old.binding_id)
        self.assertEqual(door.outcomes[fresh.attempt.attempt_id], 'pending')
        self.observe(door, [(new, 'fresh-retry-attempt', new.binding_id)])
        self.assertEqual(door.outcomes[fresh.attempt.attempt_id], 'confirmed_sent')
        self.assertEqual(door.outcomes[failed.attempt.attempt_id], 'failed')

    def test_only_proven_abort_before_send_can_fail_without_a_fence(self):
        job, fixture = self.job(copy='failed', claim=str(uuid.UUID(int=91)))
        door = ManagedReplyDoor((job,))
        timeout = send_mod.ManagedTransport(Mock(side_effect=TimeoutError), self.fail)
        self.run_batch((job,), timeout, door)
        timeout.prepare.assert_called_once()
        self.assertEqual(door.outcomes[job.attempt.attempt_id], 'pending')
        self.assertEqual(door.failures(), [])
        self.assertIsNone(door.retry(job, fixture['retry_attempt_id']))
        aborted = send_mod.ManagedTransport(Mock(side_effect=send_mod.NotSubmitted(fixture['failure']['reason'])),
                                            self.fail)
        self.run_batch((job,), aborted, door)
        aborted.prepare.assert_called_once()
        self.assertEqual(door.grants, [])
        self.assertEqual(door.outcomes[job.attempt.attempt_id], 'failed')
        [failure] = door.failures()
        self.assertEqual((failure['attempt_id'], failure['claim_token']), (job.attempt.attempt_id, job.claim))
        fresh = door.retry(job, fixture['retry_attempt_id'])
        self.assertIsNotNone(fresh)
        item = send_mod.PreparedMail('retry-item', 'retry-marker', fresh.attempt.mailbox_user_id, fresh.draft.mail)
        transport = send_mod.ManagedTransport(Mock(return_value=item), Mock())
        self.run_batch((fresh, job), transport, door)
        self.run_batch((fresh,), transport, door)
        transport.submit.assert_called_once_with(item)

    def test_lost_engine_binding_ack_leaves_the_attempt_pending(self):
        job, fixture = self.job()
        door = ManagedReplyDoor((job,))
        door.lose_binding_ack = True
        item = send_mod.PreparedMail('prepared-copy', fixture['capture']['binding_id'],
                                     job.attempt.mailbox_user_id, job.draft.mail)
        transport = send_mod.ManagedTransport(Mock(return_value=item), self.fail)
        self.run_batch((job,), transport, door)
        self.run_batch((job,), transport, door)
        transport.prepare.assert_called_once()
        self.assertEqual(door.grants, [job.attempt.attempt_id])
        self.assertEqual(door.failures(), [])
        self.assertIsNone(door.retry(job, fixture['retry_attempt_id']))


class DueReleaseTests(unittest.TestCase):
    carr = OutboxTests.carr
    job = ManagedSendTests.job
    observe = ManagedRetryTests.observe

    def setUp(self):
        OutboxTests.setUp(self)
        from lib.engine_mail import Reply
        self.reply = Reply
        self.settings = replace(self.settings, attachment_max_bytes=1000)
        self.approved, _ = self.job('saved-item')
        self.version = self.approved.draft.version
        self.files = [b'second by name', b'first by name']
        self.documents = [
            dict(document_id=str(uuid.UUID(int=i)), name=name, content_type='application/pdf',
                 bytes=len(data), sha256=hashlib.sha256(data).hexdigest())
            for i, (name, data) in enumerate(zip(('Z plan.pdf', 'A plan.pdf'), self.files), 101)
        ]
        self.order, self.requests, self.prepared = [], [], []
        self.available, self.fenced, self.partial = True, False, False
        self.outcome, self.download_fault, self.submit_fault = 'pending', None, None
        self.dispatch_fault = None
        self.stale, self.bad_hash, self.pin = False, False, None
        self.lease_seconds = 300
        self.claim_expires_at = self.ports.now()
        self.token = str(uuid.UUID(int=200))
        self.legacy = FakeReplyDoor('joe')

    def manifest(self):
        mail = self.approved.draft.mail
        return dict(draft_id=self.approved.draft.proposal_id, approved_revision=self.version,
                    mailbox_user_id=self.approved.attempt.mailbox_user_id,
                    subject=mail.subject, body=mail.body, to=mail.to[0], cc=mail.cc[0],
                    attachments=self.documents)

    def door(self, method, path, body):
        split = urlsplit(path)
        request = json.loads(body) if body else None
        self.requests.append((method, path, request))
        if split.path == '/jobs/reply-draft-releases':
            releases = ([dict(draft_id=self.approved.draft.proposal_id, version=self.version)]
                        if (self.available and not self.fenced and self.outcome == 'pending'
                            and self.ports.now() >= self.claim_expires_at) else [])
            return self.reply(200, dict(releases=releases, next_cursor=None))
        if split.path in ('/jobs/leads/sources', '/jobs/calendar/agenda'):
            return self.reply(200, {'senders': []} if method == 'GET' else {'observed_at': request['observed_at']})
        if split.path == '/jobs/filed-emails':
            return self.reply(200, {'emails': []})
        if split.path == '/jobs/activities':
            capture = request['email']['sent_capture']
            if capture['binding_id'] == self.binding:
                self.outcome = 'confirmed_sent'
            return self.reply(201, {'activity_id': str(uuid.UUID(int=93)), 'existing': False,
                                    'about': [], 'unmatched': []})
        if split.path == '/jobs/reply-drafts':
            return self.legacy(method, path, body)
        action = split.path.split('/')[4]
        if action == 'claim':
            self.assertEqual(request['version'], self.version)
            self.assertEqual(set(request), {'idempotency_key', 'version'})
            if self.fenced or self.ports.now() < self.claim_expires_at:
                return self.reply(409, dict(error='draft_changed', version=self.version))
            self.claim_expires_at = self.ports.now() + self.lease_seconds
            manifest = self.manifest()
            digest = hashlib.sha256(json.dumps(manifest, sort_keys=True, ensure_ascii=False,
                                              separators=(',', ':')).encode()).hexdigest()
            self.digest = digest
            return self.reply(200, dict(manifest=manifest, manifest_sha256='a' * 64 if self.bad_hash else digest,
                                        claim_token=self.token, attempt_id=self.pin,
                                        claim_expires_at=datetime.fromtimestamp(self.claim_expires_at,
                                                                                 timezone.utc).isoformat()))
        if action == 'documents':
            self.assertEqual(parse_qs(split.query), {'version': [str(self.version)], 'claim_token': [self.token]})
            index = [doc['document_id'] for doc in self.documents].index(split.path.split('/')[-1])
            self.order.append(('download', index))
            if index == 1 and self.download_fault is not None:
                return self.download_fault
            return self.reply(200, {}, data=self.files[index], content_type='application/pdf')
        identity = dict(draft_id=self.approved.draft.proposal_id, version=self.version,
                        attempt_id=request['attempt_id'])
        self.assertEqual(request['version'], self.version)
        if self.pin is not None:
            self.assertEqual(request['attempt_id'], self.pin)
        if action == 'dispatch':
            self.assertEqual(self.order[-1], ('save', self.version))
            self.assertEqual(request['staged_attachments'], self.documents)
            self.assertEqual(request['manifest_sha256'], self.digest)
            self.assertEqual(request['claim_token'], self.token)
            if self.stale:
                return self.reply(409, dict(error='draft_changed', version=self.version))
            if self.dispatch_fault == 'before_commit':
                return self.reply(0, {})
            self.order.append(('dispatch', self.version))
            self.fenced = True
            if self.dispatch_fault == 'after_commit':
                return self.reply(0, {})
            return self.reply(200, {**identity, 'granted': True})
        if action == 'binding':
            self.assertTrue(self.fenced)
            self.binding = request['binding_id']
            self.order.append(('bind', self.version))
            return self.reply(200, {**identity, 'binding_id': self.binding})
        if action == 'failure':
            self.assertEqual(request['kind'], 'not_submitted')
            self.assertEqual(request['reason'], 'reply_attachment_unavailable')
            self.assertEqual(request['claim_token'], self.token)
            self.assertIn('failed_at', request)
            self.failure_attempt = request['attempt_id']
            self.outcome = 'failed'
            self.claim_expires_at = self.ports.now()
            return self.reply(200, {**identity, 'outcome': 'failed'})
        self.fail(path)

    def prepare(self, mail, attempt):
        self.assertEqual([(a.path.name, a.path.read_bytes()) for a in mail.attachments],
                         list(zip((doc['name'] for doc in self.documents), self.files)))
        self.order.append(('save', self.version))
        if self.partial:
            mail = replace(mail, attachments=mail.attachments[:-1])
        prepared = send_mod.PreparedMail(f'synthetic-saved-{len(self.prepared)}',
                                         f'synthetic-marker-{len(self.prepared)}',
                                         attempt.mailbox_user_id, mail)
        self.prepared.append(prepared)
        return prepared

    def submit(self, item):
        self.assertEqual(item, self.prepared[-1])
        self.assertEqual(self.order[-1], ('bind', self.version))
        self.sent.append(item)
        if self.submit_fault:
            raise self.submit_fault

    def run_due(self):
        ports = replace(self.ports, saved_item=send_mod.ManagedTransport(self.prepare, self.submit))
        return self.worker.run(self.settings, ports, self.door)

    def test_default_runner_does_not_claim_managed_releases(self):
        self.worker.run(self.settings, self.ports, self.door)
        self.assertEqual(self.requests, [
            ('GET', '/jobs/reply-drafts?limit=100', None),
            ('GET', '/jobs/reply-drafts?unconfirmed=true&limit=100', None),
        ])
        self.assertEqual(self.sent, [])

    def test_scheduled_send_saves_all_files_in_order_before_dispatch_and_send(self):
        self.available = False
        self.run_due()
        self.assertEqual(self.order, [])
        self.assertEqual(self.sent, [])
        staged = self.ports.out / 'outbox' / 'staging' / 'abandoned-preparation'
        staged.mkdir()
        (staged / 'abandoned.pdf').write_bytes(b'abandoned synthetic file')
        self.available = True
        self.run_due()
        self.assertFalse(staged.exists())
        self.assertEqual(self.order, [('download', 0), ('download', 1), ('save', self.version),
                                     ('dispatch', self.version), ('bind', self.version)])
        [item] = self.sent
        self.assertEqual(self.outcome, 'pending')
        self.assertTrue(all(not a.path.exists() for a in item.mail.attachments))
        self.run_due()
        self.assertEqual(self.sent, [item])

    def test_partial_save_is_failed_and_send_again_restarts_with_the_full_order(self):
        self.partial = True
        self.run_due()
        self.assertEqual(self.outcome, 'failed')
        self.assertEqual(self.sent, [])
        self.assertFalse(self.fenced)
        self.version += 1
        self.outcome, self.partial = 'pending', False
        self.pin = str(uuid.UUID(int=300))
        self.assertNotEqual(self.pin, self.failure_attempt)
        self.run_due()
        self.assertEqual(self.order[-5:], [('download', 0), ('download', 1), ('save', self.version),
                                          ('dispatch', self.version), ('bind', self.version)])
        self.assertEqual(len(self.sent), 1)

    def test_missing_changed_wrong_size_and_wrong_type_never_save_or_send(self):
        faults = (self.reply(422, {'error': 'reply_attachment_unavailable'}),
                  self.reply(404, {'error': 'not_found'}),
                  self.reply(200, {}, data=b'wrong by name', content_type='application/pdf'),
                  self.reply(200, {}, data=self.files[1] + b'!', content_type='application/pdf'),
                  self.reply(200, {}, data=self.files[1], content_type='text/plain'))
        for fault in faults:
            with self.subTest(status=fault.status, data=fault.data, content_type=fault.content_type):
                self.download_fault = fault
                self.run_due()
                self.assertEqual(self.outcome, 'failed')
                self.assertFalse(self.fenced)
                self.assertEqual(self.prepared, [])
                self.assertEqual(self.sent, [])
                self.outcome = 'pending'
                self.version += 1

    def test_wrong_manifest_and_stale_claim_never_send_and_reclaim_can_prepare_again(self):
        self.bad_hash = True
        self.run_due()
        self.assertEqual(self.order, [])
        self.bad_hash, self.lease_seconds = False, -1
        self.clock.t = self.claim_expires_at
        self.run_due()
        self.assertEqual(self.order, [])
        self.stale, self.lease_seconds = True, 300
        self.run_due()
        self.assertEqual(self.order, [('download', 0), ('download', 1), ('save', self.version)])
        self.assertEqual(self.sent, [])
        self.assertEqual(self.outcome, 'pending')
        self.stale, self.token = False, str(uuid.UUID(int=201))
        self.clock.t = self.claim_expires_at
        self.run_due()
        self.assertEqual(len(self.sent), 1)

    def test_lost_dispatch_before_commit_reprepares_after_claim_expires(self):
        self.dispatch_fault = 'before_commit'
        initial_token = self.token
        self.run_due()
        [old_item] = self.prepared
        self.assertEqual(self.sent, [])
        self.assertFalse(self.fenced)
        self.assertEqual(self.outcome, 'pending')
        [binding] = self.worker.managed_bindings(self.settings, self.ports.out)
        self.assertEqual(binding['binding_id'], old_item.binding_id)

        self.dispatch_fault, self.token = None, str(uuid.UUID(int=201))
        self.clock.t = self.claim_expires_at
        self.run_due()
        self.run_due()
        self.assertEqual(self.order, [('download', 0), ('download', 1), ('save', self.version),
                                     ('download', 0), ('download', 1), ('save', self.version),
                                     ('dispatch', self.version), ('bind', self.version)])
        self.assertEqual([request['claim_token'] for _, path, request in self.requests
                          if path.endswith('/dispatch')], [initial_token, self.token])
        [item] = self.sent
        self.assertEqual(item, self.prepared[-1])
        self.assertNotEqual(item.binding_id, old_item.binding_id)
        [binding] = self.worker.managed_bindings(self.settings, self.ports.out)
        self.assertEqual(binding['binding_id'], item.binding_id)
        self.assertTrue(all(not a.path.exists() for attempt in self.prepared for a in attempt.mail.attachments))

    def test_lost_dispatch_response_after_commit_keeps_binding_pending(self):
        self.dispatch_fault = 'after_commit'
        self.run_due()
        self.assertTrue(self.fenced)
        self.assertEqual(self.sent, [])
        self.assertEqual(self.outcome, 'pending')
        before = self.worker.managed_bindings(self.settings, self.ports.out)
        self.assertEqual([binding['binding_id'] for binding in before], [self.prepared[0].binding_id])

        self.clock.t = self.claim_expires_at
        self.run_due()
        self.assertEqual(sum(path.endswith('/claim') for _, path, _ in self.requests), 1)

        current_door = self.door

        def stale_due_list(method, path, body):
            if path == '/jobs/reply-draft-releases':
                return self.reply(200, dict(releases=[dict(draft_id=self.approved.draft.proposal_id,
                                                           version=self.version)], next_cursor=None))
            return current_door(method, path, body)

        with patch.object(self, 'door', stale_due_list):
            self.assertEqual(self.run_due()['deferred'], 1)
        self.assertEqual(sum(path.endswith('/claim') for _, path, _ in self.requests), 2)
        self.assertEqual(self.worker.managed_bindings(self.settings, self.ports.out), before)
        self.assertEqual(len(self.prepared), 1)
        self.assertEqual(self.sent, [])
        self.assertEqual(self.outcome, 'pending')

    def test_lost_send_result_and_ambiguous_intake_stay_pending(self):
        self.submit_fault = TimeoutError()
        self.run_due()
        self.run_due()
        [item] = self.sent
        self.assertEqual(self.outcome, 'pending')
        self.observe(self.door, [(item, 'ambiguous-one', item.binding_id),
                                 (item, 'ambiguous-two', item.binding_id)])
        self.assertEqual(self.outcome, 'pending')

    def test_process_crash_after_send_does_not_send_again_on_restart(self):
        self.submit_fault = InterruptedError('crashed after Outlook Send')
        with self.assertRaises(InterruptedError):
            self.run_due()
        self.run_due()
        [item] = self.sent
        self.assertEqual(self.outcome, 'pending')
        self.observe(self.door, [(item, 'exact-copy-after-crash', item.binding_id)])
        self.assertEqual(self.outcome, 'confirmed_sent')
        self.observe(self.door, [(item, 'exact-copy-after-crash', item.binding_id)])
        self.assertEqual(self.outcome, 'confirmed_sent')
        self.assertEqual(self.sent, [item])

if __name__ == '__main__':
    unittest.main()

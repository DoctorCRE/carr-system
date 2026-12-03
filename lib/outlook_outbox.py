"""Consume app-submitted Outlook drafts and durably replay delivery receipts.

The drafts and their delivery live in the record layer, or with engine_outbox set, behind the
engine's door 22 ("Reply drafts and their delivery" in its docs/new-database.md). The sent copy
then reaches the engine through intake's door 19, so nothing here logs the sent mail.
"""
from __future__ import annotations

from contextlib import ExitStack
from dataclasses import asdict, dataclass, replace
from datetime import datetime, timezone
from enum import Enum
import fcntl
import hashlib
import json
import logging
import os
import re
import shutil
import tempfile
from pathlib import Path
from typing import Callable, Iterator, Mapping
from urllib.parse import urlencode
import uuid

from lib import engine_mail, outlook_send as send
from lib.outlook_attachments import ReplyAttachment, stage_reply_attachment
from lib.outlook_settings import OutlookSettings, load_settings
from lib.outlook_runtime import receipt_line

BEFORE_SEND = ('invalid_submission', 'submission_hash_mismatch', 'submission_recipients_invalid',
               'submission_attachment_mismatch', 'attachment_settings_missing', 'attachment_root_missing',
               'attachment_path_not_absolute', 'attachment_missing', 'attachment_outside_root',
               'attachment_not_regular_file', 'attachment_unreadable', 'attachments_too_large')
NOT_PRESSED = frozenset(BEFORE_SEND + ('aborted_before_dispatch',))


def _text_digest(subject: str, body: str) -> str:
    return hashlib.sha256(json.dumps(dict(subject=subject, body=body),
                                    ensure_ascii=False, separators=(',', ':')).encode()).hexdigest()


def _legacy_key(ident: str, version: int) -> str:
    return str(uuid.uuid5(uuid.NAMESPACE_URL, f'outlook-outbox|{ident}|{version}'))


def managed_path(out: Path, key: str) -> Path:
    return out / 'outbox' / 'managed' / f'{key}.json'


def _receipt_path(out: Path, key: str) -> Path:
    return out / 'outbox' / f'{key}.json'


@dataclass(frozen=True)
class SubmittedDraft:
    proposal_id: str
    version: int
    sha256: str
    mail: send.Mail

    @classmethod
    def parse(cls, row: dict, settings: OutlookSettings, *, reconciliation=False):
        ident = str(uuid.UUID(row['proposal_id']))
        version = row['version']
        subject, body = row['subject'], row['body']
        if (type(version) is not int or version < 1 or not isinstance(subject, str)
                or not subject.strip() or len(subject) > 998 or '\r' in subject or '\n' in subject
                or not isinstance(body, str) or not body.strip() or len(body) > 20000):
            raise ValueError('invalid_submission')
        text_hash = _text_digest(subject, body)
        if row['sha256'] != text_hash:
            raise ValueError('submission_hash_mismatch')
        to, cc = send._addresses(row['to']), send._addresses(row['cc'])
        approved = row.get('attachments', [])
        if not isinstance(approved, list) or any(not isinstance(a, dict) or set(a) != {'path', 'sha256', 'size'} for a in approved):
            raise ValueError('invalid_submission')
        attached = (tuple(send.Attachment(Path(a['path']), a['sha256'], a['size']) for a in approved)
                    if reconciliation else send.attachments([a['path'] for a in approved]))
        if any(a.sha256 != expected['sha256'] or str(a.path) != expected['path']
               or type(expected['size']) is not int or a.size != expected['size']
               for a, expected in zip(attached, approved)):
            raise ValueError('submission_attachment_mismatch')
        mail = send.Mail(to, cc, (), subject, body, attached)
        if not send.partner_copied(mail, settings):
            raise ValueError('submission_recipients_invalid')
        return cls(ident, version, text_hash, mail)

    @property
    def key(self):
        return _legacy_key(self.proposal_id, self.version)

    def receipt(self, result: send.Result):
        args = dict(idempotency_key=self.key, proposal_id=self.proposal_id,
                    base_version=self.version, sha256=self.sha256)
        if result.state is send.State.DONE and result.sent_item_id and result.sent_at:
            args['idempotency_key'] = str(uuid.uuid5(uuid.UUID(self.key), 'sent:' + result.sent_item_id))
            return dict(args, status='sent', sent_item_id=result.sent_item_id,
                        sent_at=result.sent_at, sender_account=send.account(),
                        **({'reason': result.reason} if result.reason in ('body_unverified', 'body_mismatch') else {}))
        reason = result.reason if (result.reason == 'aborted_before_dispatch' or result.reason.startswith('unconfirmed_after_')) else f'{result.state.value}:{result.reason}'
        return dict(args, status='failed', reason=reason)


@dataclass(frozen=True)
class ClaimedRelease:
    sha256: str
    expires_at: datetime
    attachments: tuple[ReplyAttachment, ...]


@dataclass(frozen=True)
class ManagedJob:
    draft: SubmittedDraft
    attempt: send.AttemptIdentity
    claim: str
    route: send.SendRoute
    release: ClaimedRelease | None = None


class Grant(Enum):
    FRESH = 'fresh'
    REPLAYED = 'replayed'
    REFUSED = 'refused'  # The claim service verified that it did not commit a fence.


@dataclass(frozen=True)
class ManagedBatch:
    mailbox_user_id: str
    jobs: tuple[ManagedJob, ...]
    routes: Mapping[send.SendRoute, send.ManagedTransport]
    grant: Callable[[ManagedJob, send.PreparedMail], Grant]


def _profile(settings: OutlookSettings) -> dict[str, str]:
    return dict(owner=settings.owner, account=settings.account)


def managed_bindings(settings: OutlookSettings, out: Path) -> list[dict]:
    bindings = []
    for path in sorted((out / 'outbox' / 'managed').glob('*.json')):
        row = json.loads(path.read_text())
        if row['profile'] == _profile(settings) and row['binding'] is not None:
            bindings.append(dict(row['attempt'], **row['binding']))
    return bindings


def _register_managed(batch: ManagedBatch, settings: OutlookSettings, out: Path) -> list[ManagedJob]:
    registered = []
    for job in batch.jobs:
        attempt, draft = job.attempt, job.draft
        if (attempt.mailbox_user_id != batch.mailbox_user_id
                or attempt.draft_id != draft.proposal_id or attempt.approved_revision != draft.version
                or not job.claim.strip()):
            raise ValueError('managed_claim_identity_mismatch')
        for value in (attempt.attempt_id, attempt.draft_id, attempt.mailbox_user_id):
            if str(uuid.UUID(value)) != value:
                raise ValueError('managed_claim_identity_mismatch')
        path = managed_path(out, draft.key)
        if path.exists():
            row = json.loads(path.read_text())
            if (row['profile'], row['attempt']) != (_profile(settings), asdict(attempt)):
                raise ValueError('managed_attempt_changed')
        else:
            previous = managed_path(out, _legacy_key(draft.proposal_id, draft.version - 1))
            if previous.exists():
                older = json.loads(previous.read_text())
                if (older['profile'] != _profile(settings)
                        or older['attempt']['mailbox_user_id'] != attempt.mailbox_user_id
                        or older['attempt']['attempt_id'] == attempt.attempt_id
                        or (older['binding'] is not None and 'failure' not in older)):
                    continue
            path.parent.mkdir(exist_ok=True, mode=0o700)
            _sync_directory(path.parent.parent)
            _save(path, dict(profile=_profile(settings), attempt=asdict(attempt), binding=None))
        registered.append(job)
    return registered


def _dispatch_managed(batch: ManagedBatch, settings: OutlookSettings, ports: send.Ports,
                      job: ManagedJob, engine: Engine | None) -> send.Result:
    path = managed_path(ports.out, job.draft.key)
    row = json.loads(path.read_text())
    if failure := row.get('failure'):
        if not row.get('failure_recorded') and 'claim_token' in failure and failure['claim_token'] != job.claim:
            _save(path, dict(row, failure=dict(failure, claim_token=job.claim)))
        return send.Result(send.State.NOT_SUBMITTED, failure['reason'])
    release = job.release
    if row['binding'] is not None and (engine is None or release is None):
        return send.Result(send.State.PRESSED_UNCONFIRMED, 'managed_attempt_pending')
    if os.path.lexists(_receipt_path(ports.out, job.draft.key)):
        return send.Result(send.State.PRESSED_UNCONFIRMED, 'legacy_attempt_unresolved')
    if release and release.expires_at.timestamp() <= ports.now():
        return send.Result(send.State.REFUSED, 'claim_expired')
    if row['binding'] is not None:
        # The Engine writer only issues a new claim if the revision has no dispatch fence.
        row = dict(row, binding=None)
        _save(path, row)

    def authorize(prepared: send.PreparedMail) -> bool:
        if any(binding['mailbox_user_id'] == job.attempt.mailbox_user_id
               and (binding['binding_id'] == prepared.binding_id or binding['prepared_item_id'] == prepared.item_id)
               for binding in managed_bindings(settings, ports.out)):
            return False
        # A missing grant reply may hide a committed fence, so retain the binding on any uncertainty.
        _save(path, dict(row, binding=dict(binding_id=prepared.binding_id,
                                          prepared_item_id=prepared.item_id, route=job.route.value)))
        try:
            grant = batch.grant(job, prepared)
        except send.NotSubmitted:
            _save(path, row)
            raise
        if grant is Grant.REFUSED:
            _save(path, row)
        return grant is Grant.FRESH and (engine is None or engine.bind_attempt(job.attempt, prepared.binding_id))

    dispatch = send.ManagedDispatch(job.attempt, batch.routes.get(job.route), authorize)
    with ExitStack() as cleanup:
        draft = job.draft
        try:
            if engine is not None and release and release.attachments:
                directory = Path(cleanup.enter_context(tempfile.TemporaryDirectory(
                    prefix=job.attempt.attempt_id + '-', dir=path.parent.parent / 'staging')))
                staged = engine.stage(job, release, directory, settings.attachment_max_bytes)
                draft = replace(draft, mail=replace(draft.mail, attachments=staged))
            result = send.send_submitted(draft, ports=ports, managed=dispatch)
        except send.NotSubmitted as proof:
            result = send.Result(send.State.NOT_SUBMITTED, str(proof))
        except Refused as refusal:
            return send.Result(send.State.REFUSED, str(refusal))
    if result.state is send.State.NOT_SUBMITTED:
        row = json.loads(path.read_text())
        failure = dict(reason=result.reason,
                       failed_at=datetime.fromtimestamp(ports.now(), timezone.utc).isoformat(timespec='milliseconds'))
        if row['binding'] is None:
            failure['claim_token'] = job.claim
        _save(path, dict(row, failure=failure))
    return result


def _managed_row(out: Path, row, id_field: str) -> bool:
    try:
        key = _legacy_key(str(uuid.UUID(row[id_field])), row['version'])
    except (AttributeError, KeyError, TypeError, ValueError):
        return False
    return managed_path(out, key).exists()


class Refused(Exception):
    """The delivery record refused this receipt for good; it stays on disk to fence its draft."""


class RecordLayer:
    """Today's record-layer verbs."""
    cursor_file = 'reconcile-cursor'

    def __init__(self, carr, owner: str, out: Path):
        self.carr, self.owner, self.out = carr, owner, out

    def approved(self) -> list:
        box = self.carr('outbox-for-sender', {})
        if (box.get('schema_version') != 'email-outbox.v1' or box.get('owner') != self.owner
                or not isinstance(box.get('drafts'), list)):
            raise ValueError('outbox_identity_or_schema_mismatch')
        return [row for row in box['drafts'] if not _managed_row(self.out, row, 'proposal_id')]

    def unconfirmed(self, cursor: dict) -> tuple[list, dict]:
        late = self.carr('outbox-for-sender', dict(mode='reconcile', **cursor))
        if (late.get('schema_version') != 'email-outbox.v1' or late.get('owner') != self.owner
                or not isinstance(late.get('drafts'), list) or len(late['drafts']) > 100):
            raise ValueError('reconciliation_identity_or_schema_mismatch')
        rows = [row for row in late['drafts'] if not _managed_row(self.out, row, 'proposal_id')]
        return (rows if late.get('mode') == 'reconcile' else [],
                dict(after=late['next_cursor']) if late.get('next_cursor') else {})

    def record(self, receipt: dict) -> None:
        if self.carr('record-email-sent', receipt).get('ok') is not True:
            raise ValueError('receipt_refused')


class Engine:
    """Door 22: approved and unconfirmed drafts in, one delivery record per draft version out."""
    cursor_file = 'engine-reconcile-cursor'
    # Refusals of this receipt itself; any other 4xx refuses the job's access and is tried next run.
    FINAL = frozenset({'draft_changed', 'already_sent', 'not_mailbox_owner', 'not_found', 'key_reuse',
                       'version_conflict', 'invalid_json', 'missing_required', 'invalid_field_value',
                       'database_refused_the_statement'})
    SUPERSEDED = frozenset({'draft_changed', 'version_conflict'})

    def __init__(self, door: engine_mail.Door, owner: str, counts: dict[str, int], out: Path):
        self.door, self.owner, self.counts, self.out = door, owner, counts, out

    def due_batches(self, settings: OutlookSettings, transport: send.ManagedTransport) -> Iterator[ManagedBatch]:
        cursor = None
        while True:
            query = '?' + urlencode({'after': cursor}) if cursor else ''
            reply = self.door('GET', '/jobs/reply-draft-releases' + query, None)
            rows = reply.body.get('releases')
            if reply.status != 200 or not isinstance(rows, list) or len(rows) > 100:
                raise ValueError('release_list_unavailable')
            for row in rows:
                job = self.claim(row, settings)
                if job:
                    yield ManagedBatch(job.attempt.mailbox_user_id, (job,),
                                       {send.SendRoute.SAVED_ITEM: transport}, self.grant)
            after = reply.body.get('next_cursor')
            if after is None:
                return
            if _uuid(after) <= (cursor or ''):
                raise ValueError('outbox_cursor_repeated')
            cursor = after

    def claim(self, row: dict, settings: OutlookSettings) -> ManagedJob | None:
        draft_id, version = _uuid(row['draft_id']), row['version']
        if type(version) is not int or version < 1:
            raise ValueError('invalid_release_version')
        request = dict(idempotency_key=str(uuid.uuid4()), version=version)
        reply = self.door('POST', f'/jobs/reply-drafts/{draft_id}/claim', json.dumps(request).encode())
        if reply.status != 200:
            if reply.error == 'reply_attachment_unavailable' and reply.status == 422:
                self.counts['failed'] += 1
            else:
                self.counts['deferred'] += 1
            return None
        try:
            return _claimed_job(reply.body, draft_id, version, settings)
        except (KeyError, TypeError, ValueError):
            self.counts['deferred'] += 1
            return None

    def stage(self, job: ManagedJob, release: ClaimedRelease, directory: Path,
              max_bytes: int) -> tuple[send.Attachment, ...]:
        if sum(entry['bytes'] for entry in release.attachments) > max_bytes:
            raise send.NotSubmitted('reply_attachment_unavailable')
        query = urlencode(dict(version=job.attempt.approved_revision, claim_token=job.claim))
        attachments = []
        for index, entry in enumerate(release.attachments):
            path = f"/jobs/reply-drafts/{job.attempt.draft_id}/documents/{entry['document_id']}?{query}"
            reply = self.door('GET', path, None)
            if reply.status != 200:
                if reply.status == 404 or (reply.status == 422 and reply.error == 'reply_attachment_unavailable'):
                    raise send.NotSubmitted('reply_attachment_unavailable')
                raise Refused('attachment_download_deferred')
            folder = directory / str(index)
            try:
                folder.mkdir(mode=0o700)
                local = stage_reply_attachment(folder, entry, reply.data, reply.content_type)
            except (ValueError, OSError):
                raise send.NotSubmitted('reply_attachment_unavailable') from None
            attachments.append(send.Attachment(local, entry['sha256'], entry['bytes']))
        return tuple(attachments)

    def grant(self, job: ManagedJob, _prepared: send.PreparedMail) -> Grant:
        release = job.release
        assert release is not None
        evidence: dict[str, object] = dict(claim_token=job.claim, manifest_sha256=release.sha256)
        if release.attachments:
            evidence['staged_attachments'] = release.attachments
        reply, exact = self._attempt_post(job.attempt, 'dispatch', 'dispatch', evidence)
        if reply.status == 422 and reply.error == 'reply_attachment_unavailable':
            raise send.NotSubmitted('reply_attachment_unavailable')
        if reply.status == 409 and reply.error == 'draft_changed':
            return Grant.REFUSED
        return Grant.FRESH if exact and reply.body.get('granted') is True else Grant.REPLAYED

    def approved(self) -> list:
        drafts, after, seen = [], None, set()
        while True:
            page, after = self.page({'limit': 100, **({'after': after} if after else {})})
            drafts += page
            if not after:
                return drafts
            if after in seen:
                raise ValueError('outbox_cursor_repeated')
            seen.add(after)

    def unconfirmed(self, cursor: dict) -> tuple[list, dict]:
        drafts, after = self.page({'unconfirmed': 'true', 'limit': 100, **cursor})
        return drafts, dict(after=after) if after else {}

    def page(self, query: dict) -> tuple[list, str | None]:
        reply = self.door('GET', '/jobs/reply-drafts?' + urlencode(query), None)
        drafts = reply.body.get('drafts')
        if reply.status != 200 or reply.body.get('owner') != self.owner or not isinstance(drafts, list) or len(drafts) > 100:
            raise ValueError('outbox_identity_or_schema_mismatch')
        rows = []
        for draft in drafts:
            if _managed_row(self.out, draft, 'draft_id'):
                continue
            if isinstance(draft, dict) and draft.get('document_ids'):
                # Only the managed release contract authorizes fetching approved files.
                self.counts['attachments_unsupported'] = self.counts.get('attachments_unsupported', 0) + 1
                self.counts['failed'] += 1
                continue
            rows.append({('proposal_id' if k == 'draft_id' else k): v for k, v in draft.items() if k != 'document_ids'}
                        if isinstance(draft, dict) else draft)
        return rows, reply.body.get('next_cursor')

    def record(self, receipt: dict) -> None:
        body = dict(idempotency_key=receipt['idempotency_key'], version=receipt['base_version'],
                    sha256=receipt['sha256'], status=receipt['status'])
        if receipt['status'] == 'sent':
            body.update(sent_item_id=receipt['sent_item_id'], sent_at=receipt['sent_at'])
        else:
            body['reason'] = receipt['reason']
        reply = self.door('POST', f"/jobs/reply-drafts/{receipt['proposal_id']}/delivery", json.dumps(body).encode())
        if 200 <= reply.status < 300:
            if receipt['status'] == 'sent' and receipt.get('reason'):
                # Door 22 takes no reason on a sent record; the send ledger keeps the body check.
                name = 'sent_' + receipt['reason']
                self.counts[name] = self.counts.get(name, 0) + 1
            return
        if reply.status == 0 or reply.status >= 500 or reply.error not in self.FINAL:
            raise ValueError('receipt_not_recorded')
        raise Refused(reply.error)

    def _attempt_post(self, attempt: send.AttemptIdentity, action: str, key: str,
                      evidence: Mapping[str, object]) -> tuple[engine_mail.Reply, bool]:
        identity = dict(draft_id=attempt.draft_id, version=attempt.approved_revision,
                        attempt_id=attempt.attempt_id)
        body = dict(idempotency_key=str(uuid.uuid5(uuid.UUID(attempt.attempt_id), key)),
                    version=attempt.approved_revision, attempt_id=attempt.attempt_id, **evidence)
        reply = self.door('POST', f'/jobs/reply-drafts/{attempt.draft_id}/{action}', json.dumps(body).encode())
        return reply, 200 <= reply.status < 300 and all(reply.body.get(k) == v for k, v in identity.items())

    def bind_attempt(self, attempt: send.AttemptIdentity, binding_id: str) -> bool:
        reply, exact = self._attempt_post(attempt, 'binding', 'binding', dict(binding_id=binding_id))
        return exact and reply.body.get('binding_id') == binding_id

    def record_managed_failures(self, settings: OutlookSettings) -> None:
        for path in sorted((self.out / 'outbox' / 'managed').glob('*.json')):
            row = json.loads(path.read_text())
            failure = row.get('failure')
            if not failure or row.get('failure_recorded') or row['profile'] != _profile(settings):
                continue
            attempt = send.AttemptIdentity(**row['attempt'])
            key = 'not_submitted:' + failure.get('claim_token', '')
            reply, exact = self._attempt_post(attempt, 'failure', key, dict(failure, kind='not_submitted'))
            current_version = reply.body.get('version')
            superseded = (reply.error == 'draft_changed' and type(current_version) is int
                          and current_version > attempt.approved_revision)
            if (exact and reply.body.get('outcome') == 'failed') or superseded:
                _save(path, dict(row, failure_recorded=True))
            else:
                self.counts['receipt_failed'] += 1


def _uuid(value: str) -> str:
    if not isinstance(value, str) or str(uuid.UUID(value)) != value:
        raise ValueError('invalid_release_identity')
    return value


def _claimed_job(reply: dict, draft_id: str, version: int, settings: OutlookSettings) -> ManagedJob:
    manifest = reply['manifest']
    digest = hashlib.sha256(json.dumps(manifest, sort_keys=True, ensure_ascii=False,
                                      separators=(',', ':')).encode()).hexdigest()
    if (digest != reply['manifest_sha256'] or manifest['draft_id'] != draft_id
            or type(manifest['approved_revision']) is not int or manifest['approved_revision'] != version):
        raise ValueError('release_manifest_mismatch')
    expires_at = datetime.fromisoformat(reply['claim_expires_at'])
    if expires_at.utcoffset() is None:
        raise ValueError('invalid_claim_expiry')
    documents = manifest['attachments']
    if not isinstance(documents, list):
        raise ValueError('invalid_release_attachments')
    attachments = tuple(_manifest_attachment(entry) for entry in documents)
    text = dict(subject=manifest['subject'], body=manifest['body'])
    text_hash = _text_digest(**text)
    draft = SubmittedDraft.parse(dict(proposal_id=draft_id, version=version, sha256=text_hash,
                                     to=[manifest['to']], cc=[manifest['cc']], **text), settings)
    claim = _uuid(reply['claim_token'])
    reserved = reply['attempt_id']
    attempt_id = _uuid(reserved) if reserved is not None else str(uuid.uuid5(uuid.UUID(draft.key), 'managed'))
    attempt = send.AttemptIdentity(attempt_id, draft_id, version, _uuid(manifest['mailbox_user_id']))
    return ManagedJob(draft, attempt, claim, send.SendRoute.SAVED_ITEM, ClaimedRelease(digest, expires_at, attachments))


def _manifest_attachment(entry: dict) -> ReplyAttachment:
    if (not isinstance(entry, dict) or set(entry) != {'document_id', 'name', 'content_type', 'bytes', 'sha256'}
            or not all(isinstance(entry[key], str) and entry[key] for key in ('name', 'content_type', 'sha256'))
            or not re.fullmatch(r'[a-f0-9]{64}', entry['sha256'])
            or type(entry['bytes']) is not int or entry['bytes'] <= 0):
        raise ValueError('invalid_release_attachment')
    return ReplyAttachment(document_id=_uuid(entry['document_id']), name=entry['name'],
                           content_type=entry['content_type'], bytes=entry['bytes'], sha256=entry['sha256'])


def _record(book, path: Path, receipt: dict, counts: dict[str, int]) -> bool:
    """Record one saved receipt; it leaves disk only once recorded, and a refused one is never sent again.
    True when the door refused it because the draft moved on before Send was pressed, so a later version may go."""
    try:
        if receipt.get('refused'):
            raise Refused(receipt['refused'])
        book.record(receipt)
    except Refused as refusal:
        if str(refusal) in Engine.SUPERSEDED and receipt.get('reason') in NOT_PRESSED:
            path.unlink()
            counts['receipt_superseded'] = counts.get('receipt_superseded', 0) + 1
            return True
        if not receipt.get('refused'):
            _save(path, dict(receipt, refused=str(refusal)))
            logging.getLogger(__name__).error('outlook-outbox receipt_refused %s', refusal)
        counts['receipt_failed'] += 1
        counts['receipt_refused'] = counts.get('receipt_refused', 0) + 1
    except Exception:
        counts['receipt_failed'] += 1
    else:
        path.unlink()
    return False


def _save(path: Path, receipt: dict):
    temp = path.with_suffix('.tmp')
    fd = os.open(temp, os.O_CREAT | os.O_WRONLY | os.O_TRUNC, 0o600)
    with os.fdopen(fd, 'w') as handle:
        os.fchmod(handle.fileno(), 0o600)
        json.dump(receipt, handle)
        handle.flush()
        os.fsync(handle.fileno())
    os.replace(temp, path)
    _sync_directory(path.parent)


def _sync_directory(directory: Path):
    fd = os.open(directory, os.O_RDONLY)
    try:
        os.fsync(fd)
    finally:
        os.close(fd)


def run(settings: OutlookSettings, ports: send.Ports, engine: engine_mail.Door | None = None,
        *, managed: ManagedBatch | None = None) -> dict[str, int]:
    """One fakeable run. Receipt failures never cause another Outlook send. With engine, door 22
    replaces the record layer's outbox-for-sender and record-email-sent. The managed ports
    stay disabled unless a transport is supplied with an exact Sent intake binding."""
    settings.require_service('outbox')
    if (send._addresses([settings.partner_cc]) != (settings.partner_cc,)
            or not settings.partner_cc or settings.partner_cc == settings.account):
        raise ValueError('partner_copy_required')
    counts = dict(sent=0, failed=0, deferred=0, receipt_failed=0, compose_window_open=0, sent_unrecorded=0, quarantined=0, daily_cap_reached=0, daily_cap_escalated=0, recovery_blocked=0)
    book = (Engine(engine, settings.owner, counts, ports.out) if engine
            else RecordLayer(ports.carr, settings.owner, ports.out))
    ports.out.mkdir(parents=True, exist_ok=True, mode=0o700)
    os.chmod(ports.out, 0o700)
    root = ports.out / 'outbox'
    root.mkdir(parents=True, exist_ok=True, mode=0o700)
    os.chmod(root, 0o700)
    with open(root / 'lock', 'a') as lock:
        os.chmod(root / 'lock', 0o600)
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError:
            counts['deferred'] += 1
            return counts
        batches: Iterator[ManagedBatch] = iter(())
        if managed is not None:
            batches = iter((managed,))
        elif isinstance(book, Engine) and ports.saved_item is not None:
            staging = root / 'staging'
            if staging.exists():
                # The outbox lock excludes every other preparer using this directory.
                shutil.rmtree(staging)
            staging.mkdir(mode=0o700)
            batches = book.due_batches(settings, ports.saved_item)
        for batch in batches:
            with send.sender_lock(ports.out) as locked:
                if not locked:
                    counts['deferred'] += 1
                    return counts
                jobs = _register_managed(batch, settings, ports.out)
            counts['deferred'] += len(batch.jobs) - len(jobs)
            for job in jobs:
                result = _dispatch_managed(batch, settings, ports, job, book if isinstance(book, Engine) else None)
                if result.state in (send.State.NOT_IDLE, send.State.REFUSED):
                    counts['deferred'] += 1
                if result.state is send.State.NOT_SUBMITTED:
                    counts['failed'] += 1
        if isinstance(book, Engine):
            book.record_managed_failures(settings)
        pending = set()
        fenced_keys = set()
        for path in sorted(root.glob('*.json')):
            fenced_keys.add(path.stem)
            if managed_path(ports.out, path.stem).exists():
                continue
            try:
                os.chmod(path, 0o600)
                receipt = json.loads(path.read_text())
                if (not isinstance(receipt, dict) or not isinstance(receipt.get('proposal_id'), str)
                        or receipt.get('status') not in ('sent', 'failed')
                        or type(receipt.get('base_version')) is not int or receipt['base_version'] < 1
                        or not isinstance(receipt.get('sha256'), str)
                        or not isinstance(receipt.get('idempotency_key'), str)):
                    raise ValueError('invalid_receipt')
                ident = str(uuid.UUID(receipt['proposal_id']))
                uuid.UUID(receipt['idempotency_key'])
                expected_key = _legacy_key(ident, receipt['base_version'])
                if path.stem != expected_key or not re.fullmatch(r'[a-f0-9]{64}', receipt['sha256']):
                    raise ValueError('invalid_receipt_identity')
            except (ValueError, OSError, TypeError):
                counts['recovery_blocked'] += 1
                counts['receipt_failed'] += 1
                logging.getLogger(__name__).error('outlook-outbox corrupt_receipt_recovery_required')
                continue
            try:
                if receipt.get('status') == 'sent' and not receipt.get('sent_at'):
                    snapshot = ports.mailbox.snapshot()
                    item = next(r for r in snapshot.sent if r.item_id == receipt['sent_item_id']
                                and r.sender.lower() == settings.account)
                    receipt = dict(receipt, sent_at=item.sent_at,
                                   sender_account=settings.account)
                    _save(path, receipt)
            except Exception:
                counts['receipt_failed'] += 1
                pending.add(receipt['proposal_id'])
                continue
            if not _record(book, path, receipt, counts):
                pending.add(receipt['proposal_id'])
        drafts = book.approved()
        quarantine = root / 'quarantine'
        quarantine.mkdir(exist_ok=True, mode=0o700)
        os.chmod(quarantine, 0o700)
        for row in drafts:
            row_hash = hashlib.sha256(json.dumps(row, sort_keys=True, ensure_ascii=False,
                separators=(',', ':')).encode()).hexdigest()
            quarantined = quarantine / f'{row_hash}.json'
            if quarantined.exists():
                counts['quarantined'] += 1
                continue
            if isinstance(row, dict) and isinstance(row.get('proposal_id'), str) and row['proposal_id'] in pending:
                continue
            try:
                ident = str(uuid.UUID(row['proposal_id']))
                version = row['version']
                if type(version) is not int or version < 1:
                    raise ValueError('invalid_identity')
            except (ValueError, KeyError, TypeError, AttributeError):
                counts['failed'] += 1
                _save(quarantined, dict(row_sha256=row_hash, reason='invalid_submission'))
                counts['quarantined'] += 1
                continue
            key = _legacy_key(ident, version)
            if key in fenced_keys or managed_path(ports.out, key).exists():
                continue
            try:
                draft = SubmittedDraft.parse(row, settings)
            except (ValueError, KeyError, TypeError, AttributeError) as exc:
                counts['failed'] += 1
                try:
                    digest = row['sha256']
                    if not isinstance(digest, str) or not re.fullmatch(r'[a-f0-9]{64}', digest):
                        raise ValueError('invalid_identity')
                except (ValueError, KeyError, TypeError, AttributeError):
                    _save(quarantined, dict(row_sha256=row_hash, reason='invalid_submission'))
                    counts['quarantined'] += 1
                    continue
                reason = str(exc) if str(exc) in BEFORE_SEND else 'invalid_submission'
                receipt = dict(idempotency_key=key, proposal_id=ident, base_version=version,
                               sha256=digest, status='failed', reason=reason)
            else:
                result = send.send_submitted(draft, ports=ports)
                if result.state in (send.State.PRESSED_UNCONFIRMED, send.State.WINDOW_NOT_CLOSED):
                    counts['failed'] += 1
                    if result.reason == 'sent_time_unavailable':
                        counts['sent_unrecorded'] += 1
                        logging.getLogger(__name__).warning('outlook-outbox sent_time_unavailable')
                    continue
                if (result.state is send.State.NOT_IDLE
                        or result.reason in ('daily_cap', 'another_write_running', 'compose_window_open', 'screen_locked')):
                    counts['deferred'] += 1
                    if result.reason == 'daily_cap':
                        counts['daily_cap_reached'] += 1
                    if result.reason == 'compose_window_open':
                        counts['compose_window_open'] += 1
                    continue
                receipt = draft.receipt(result)
                key = draft.key
                counts[receipt['status']] += 1
            path = _receipt_path(ports.out, key)
            _save(path, receipt)
            _record(book, path, receipt, counts)
        cursor_path = root / book.cursor_file
        cursor = json.loads(cursor_path.read_text()) if cursor_path.exists() else {}
        unresolved = cursor.pop('unresolved', False)
        late, after = book.unconfirmed(cursor)
        for row in late:
            try:
                draft = SubmittedDraft.parse(row, settings, reconciliation=True)
                if draft.key in fenced_keys or draft.proposal_id in pending:
                    continue
                result = send.reconcile_submitted(draft, ports=ports)
                if result.state is not send.State.DONE:
                    if result.reason in ('another_write_running', 'sent_time_unavailable',
                                         'previous_attempt_unconfirmed', f'unconfirmed_after_{send.DUPLICATE_WINDOW}'):
                        unresolved = True
                    continue
                receipt = draft.receipt(result)
                path = _receipt_path(ports.out, draft.key)
                _save(path, receipt)
            except Exception:
                counts['receipt_failed'] += 1
                continue
            _record(book, path, receipt, counts)
        if after or unresolved:
            counts['deferred'] += 1
        # The legacy reader forwards its saved cursor to CARR verbatim.
        if isinstance(book, Engine) and after and unresolved:
            after['unresolved'] = True
        _save(cursor_path, after)
        cap_path = root / 'daily-cap-state'
        today = datetime.fromtimestamp(ports.now(), settings.timezone).date().isoformat()
        previous = json.loads(cap_path.read_text()) if cap_path.exists() else {}
        if counts['daily_cap_reached']:
            escalated = previous.get('escalated', False) or bool(previous.get('date') and previous['date'] != today)
            _save(cap_path, dict(date=today, escalated=escalated))
            if escalated:
                counts['daily_cap_escalated'] = 1
                counts['failed'] += 1
        else:
            cap_path.unlink(missing_ok=True)
    return counts


def main() -> int:
    repo = Path(__file__).resolve().parents[1]
    counts = {}
    failed, reason = True, 'setup_failed'
    try:
        settings = load_settings()
        settings.require_repo(repo)
        repo = settings.repo
        engine = None
        if settings.engine_outbox:
            if settings.engine_credentials is None:
                raise ValueError('engine_credentials_required')
            engine = engine_mail.connect(settings.engine_credentials, settings.owner,
                                         attachment_max_bytes=settings.attachment_max_bytes)
        counts = run(settings, send.default_ports(), engine)
        print('outlook-outbox ' + ' '.join(f'{key}={value}' for key, value in counts.items()))
        failed = bool(counts['failed'] or counts['receipt_failed'])
        reason = 'daily_cap_reached' if counts.get('daily_cap_escalated') else ('send_failed' if counts['failed'] else ('receipt_failed' if counts['receipt_failed']
                  else ('deferred' if counts['deferred'] else 'processed')))
    except Exception as exc:
        print(f'outlook-outbox failed {type(exc).__name__}')
    try:
        print(receipt_line('outlook-outbox', 'failed' if failed else ('skipped' if counts.get('deferred') else 'succeeded'), reason, counts, repo))
    except Exception:
        pass
    return 1 if failed else (78 if counts.get('deferred') else 0)


if __name__ == '__main__':
    from lib.outlook_outbox import main as outbox_main
    raise SystemExit(outbox_main())

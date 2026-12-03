"""Report scheduled exits and scan for missed work and low disk."""
from __future__ import annotations

import hashlib
import json
import os
import tempfile
from pathlib import Path
import plistlib
import re
import shutil
import subprocess
from subprocess import run as git_run
import sys
import time
from datetime import date, datetime, timedelta, timezone
from zoneinfo import ZoneInfo

from email_outcomes import business_day_deadline
from outlook_settings import load_settings

from local_jobs import append, command, epoch, locked, path_at, read_latest, stamp, tail

SOURCE = Path(__file__).resolve().parents[1]
OUTLOOK_CALENDAR = SOURCE / "ops/launchd/com.carr.outlook-intake.plist"
MISSING_VERDICT = "job_degraded:outlook:coverage_verdict_missing"
KINDS = {"job_failed", "job_degraded", "disk_low"}
SCHEDULED_EXIT = "scheduled-exit"
RECEIPT = re.compile(r"^([a-z][a-z-]*-receipt) (\{.*\})$")
SOCIAL_BATCH_REPORT_KEY = "job_failed:social-batch-weekly:batch-output"
SOCIAL_BATCH_FAILURES = {"no_output", "zero_drafts", "zero_duration"}


def load_config(path):
    config = json.loads(Path(path).read_text())
    if config["schema_version"] != 1:
        raise ValueError("unsupported watchdog config")
    return config


def collect(root, config):
    loaded = set()
    for line in command(["launchctl", "list"], config).splitlines()[1:]:
        _, _, label = line.split(maxsplit=2)
        loaded.add(label)
    jobs = []
    for path in sorted((SOURCE / "ops/launchd").glob("*.plist")):
        definition = plistlib.loads(path.read_bytes())
        if not any(k in definition for k in ("StartCalendarInterval", "StartInterval")):
            continue
        label = definition["Label"]
        if label not in loaded:
            continue
        degraded = None
        for key in ("StandardErrorPath", "StandardOutPath"):
            configured = definition.get(key)
            if not configured:
                continue
            log = Path(configured.replace("{{REPO}}", str(root)).replace("{{HOME}}", str(Path.home()))).expanduser()
            try:
                lines = [line.strip() for line in tail(log, config["thresholds"]["log_tail_bytes"]).splitlines() if line.strip()]
            except OSError:
                continue
            if lines:
                degraded = degraded_receipt(lines)
                break
        jobs.append({"label": label, "degraded": degraded})
    total, _, free = shutil.disk_usage(root)
    facts = {"jobs": jobs, "disk_free_percent": free / total * 100}
    if "com.carr.outlook-intake" in loaded:
        # A failed outcome read is its own finding; it must not silence every other alarm.
        try:
            facts["outlook"] = collect_outlook(config)
        except (OSError, ValueError, subprocess.SubprocessError) as exc:
            facts["outlook"] = {"read_error": str(exc)}
    return facts


def collect_outlook(config):
    settings = load_settings()
    state = json.loads((settings.repo / "out/outlook-intake/state.json").read_text())
    schedule = plistlib.loads(OUTLOOK_CALENDAR.read_bytes())["StartCalendarInterval"]
    last_slot = max(entry["Hour"] * 3600 + entry["Minute"] * 60 for entry in schedule)
    local = {"timezone": str(settings.timezone),
             "coverage_deadline_seconds": last_slot + config["thresholds"]["scan_grace_seconds"],
             **{field: state.get(field) for field in
                ("filing_observed_at", "coverage_failed", "coverage_check_day", "coverage_run_day")}}
    try:
        result = subprocess.run(
            [str(settings.repo / "run.sh"), "call", "email-router-queue", "-"],
            input=json.dumps({"purpose": "outcomes", "account": settings.account}),
            cwd=settings.repo, env=settings.transport_environment(), capture_output=True,
            text=True, timeout=config["thresholds"]["command_timeout_seconds"])
        if result.returncode:
            raise ValueError("outlook outcome read failed")
        reply = json.loads(result.stdout)
        if reply.get("schema_version") != "email-outcomes.v1":
            raise ValueError("outlook outcome contract unavailable")
        for field in ("journey_live_at", "last_email_in_filed_at"):
            if reply[field] is not None:
                datetime.fromisoformat(reply[field].replace("Z", "+00:00"))
        if type(reply["reply_draft_count"]) is not int or reply["reply_draft_count"] < 0:
            raise ValueError("outlook outcome count invalid")
    except (KeyError, TypeError, AttributeError, ValueError, OSError, subprocess.SubprocessError):
        return {**local, "read_error": "outlook outcome read invalid or unavailable"}
    return {**local, **{field: reply[field] for field in
               ("journey_live_at", "last_email_in_filed_at", "reply_draft_count")}}


def degraded_receipt(lines):
    """The latest receipt of each kind; a degraded one names its reason and rates.

    A degraded job keeps exiting 0 after its first alarm, so its exit status
    alone would clear the finding while the degradation continues.
    """
    latest = {}
    reconcile_failures = 0
    coverage_failure = None
    for line in lines:
        match = RECEIPT.match(line)
        if match:
            try:
                receipt = json.loads(match.group(2))
                latest[match.group(1)] = receipt
                if match.group(1) == "outlook-intake-receipt":
                    if isinstance(receipt, dict) and receipt.get("state") == "failed" and receipt.get("reason") == "reconcile_failed":
                        reconcile_failures += 1
                    else:
                        reconcile_failures = 0
                if match.group(1) == "outlook-intake-receipt" and isinstance(receipt, dict):
                    counts = receipt.get("counts", {})
                    run = counts.get("run", counts) if isinstance(counts, dict) else {}
                    if receipt.get("reason") == "coverage_failed":
                        reasons = []
                        if run.get("coverage_missed_verdict"):
                            reasons.append("previous day's verdict was missed")
                        if run.get("coverage_held_recipients_over_limit"):
                            reasons.append("more than 20 Sent items have unknown recipients")
                        if not reasons:
                            reasons.append("mail coverage fell short")
                        coverage_failure = "; ".join(reasons)
                    elif isinstance(run, dict) and run.get("coverage_checked") == 1:
                        coverage_failure = None
            except ValueError:
                continue
    if reconcile_failures >= 3:
        return "reconciliation failed three consecutive times; mail is not being filed"
    if coverage_failure:
        return f"(coverage_failed): {coverage_failure}"
    for receipt in latest.values():
        if isinstance(receipt, dict) and receipt.get("state") == "degraded":
            counts = receipt.get("counts") if isinstance(receipt.get("counts"), dict) else {}
            if isinstance(counts.get("run"), dict):
                counts = counts["run"]
            rates = ", ".join(f"{k[:-3].removeprefix('decoder_')} {v / 100:.1f}%" for k, v in counts.items()
                              if k.endswith("_bp") and type(v) is int)
            return f"({receipt.get('reason')}): {rates or 'no rates reported'}"
    return None


def coverage_day(value, today):
    if value is None:
        return None
    parsed = date.fromisoformat(value)
    if parsed.isoformat() != value or parsed > today:
        raise ValueError("invalid coverage day")
    return parsed


def coverage_findings(facts, now):
    if not any(facts.get(field) is not None for field in ("coverage_run_day", "coverage_check_day")):
        return []
    local = now.astimezone(ZoneInfo(facts["timezone"]))
    today = local.date()
    deadline = datetime.combine(today, datetime.min.time(), local.tzinfo) + timedelta(
        seconds=facts["coverage_deadline_seconds"])
    due = today if local > deadline else today - timedelta(days=1)
    try:
        checked = coverage_day(facts.get("coverage_check_day"), today)
        started = coverage_day(facts.get("coverage_run_day"), today) or checked
        missing = checked < due if checked is not None else started <= due or facts.get("coverage_failed") is True
        reason = f"daily coverage verdict missing for {due}"
    except (TypeError, ValueError):
        missing = True
        reason = "daily coverage verdict missing; invalid or future coverage day"
    if not missing:
        return []
    return [{"key": MISSING_VERDICT, "kind": "job_degraded", "subject": "com.carr.outlook-intake",
             "source": "outlook-outcomes", "coverage_due_day": due.isoformat(),
             "reason": f"Outlook intake: {reason}"}]


def outlook_findings(facts, now):
    found = coverage_findings(facts, now)
    if facts.get("coverage_failed") is True:
        found.append({"key": "job_degraded:outlook:coverage_failed", "kind": "job_degraded",
                      "subject": "com.carr.outlook-intake", "source": "outlook-outcomes",
                      "reason": "Outlook intake: daily coverage check failed"})
    if "read_error" in facts:
        return found + [{"key": "job_degraded:outlook:outcome_read_failed", "kind": "job_degraded",
                         "subject": "com.carr.outlook-intake", "source": "outlook-outcomes",
                         "reason": f"Outlook intake: outcome read failed ({facts['read_error']})"}]

    def instant(value):
        if isinstance(value, (int, float)):
            return datetime.fromtimestamp(value, timezone.utc)
        return datetime.fromisoformat(value.replace("Z", "+00:00"))

    last = facts.get("last_email_in_filed_at") or facts.get("filing_observed_at")
    overdue = last is not None and now > business_day_deadline(instant(last), ZoneInfo(facts["timezone"]))
    alarms = {
        "no_email_in": (overdue, "no email_in filed for more than one business day"),
        "no_reply_draft": ((facts.get("journey_live_at") or facts.get("filing_observed_at")) is not None and facts["reply_draft_count"] == 0,
                           "zero reply_draft rows since the email journey went live"),
    }
    return found + [{"key": f"job_degraded:outlook:{code}", "kind": "job_degraded",
             "subject": "com.carr.outlook-intake", "source": "outlook-outcomes",
             "reason": f"Outlook intake: {reason}"}
            for code, (alarm, reason) in alarms.items() if alarm]


def detect(facts, now=None):
    found = []
    for job in facts["jobs"]:
        if job.get("degraded"):
            label = job["label"]
            found.append({"key": f"job_degraded:{label}", "kind": "job_degraded", "subject": label,
                          "reason": f"{label} degraded {job['degraded']}"})
    free = facts["disk_free_percent"]
    if free < 10:
        found.append({"key": "disk_low:local", "kind": "disk_low", "subject": "local disk",
                      "reason": f"disk free {free:.1f}% (below 10%)"})
    if facts.get("outlook") is not None:
        found.extend(outlook_findings(facts["outlook"],
                     datetime.fromtimestamp(time.time() if now is None else now, timezone.utc)))
    return found


def reconcile(root, config, found, observed_jobs, now=None, outlook=None):
    path = path_at(root, config["paths"]["findings"])
    previous = read_latest(path)
    current = {f["key"]: f for f in found}
    for key, finding in current.items():
        prior = previous.get(key, {})
        if prior.get("cleared_at") or any(prior.get(k) != v for k, v in finding.items()):
            append(path, {**finding, "first_seen": stamp(now) if prior.get("cleared_at") else prior.get("first_seen", stamp(now)),
                          "cleared_at": None})
    for key, prior in previous.items():
        if prior.get("source") in {"social-batch-report", SCHEDULED_EXIT}:
            continue
        # Runtime refresh clears its breaker when it verifies recovery.
        if prior.get("subject") == "com.carr.studio-runtime-auto-refresh" and "release_sha" in prior:
            continue
        if prior.get("source") == "outlook-outcomes" and prior["subject"] not in observed_jobs:
            continue
        if key == MISSING_VERDICT and key not in current:
            try:
                local = datetime.fromtimestamp(now, ZoneInfo(outlook["timezone"]))
                checked = coverage_day(outlook.get("coverage_check_day"), local.date())
                if checked is None or checked < date.fromisoformat(prior["coverage_due_day"]):
                    continue
            except (KeyError, TypeError, ValueError):
                continue
        if key not in current and not prior.get("cleared_at"):
            append(path, {**prior, "cleared_at": stamp(now)})


def report_scheduled_exit(root: Path, config, service: str, run_key: str, exit_code: int,
                          now: float | None = None) -> None:
    path = path_at(root, config["paths"]["findings"])
    key = f"job_failed:scheduled:{service}:{run_key}"
    # Keep exit reports independent of the scan lock, which covers the Outlook request.
    with locked(path.with_suffix(".scheduled-exit.lock")):
        previous = read_latest(path).get(key, {})
        if not exit_code and not previous:
            return
        now = time.time() if now is None else now
        if exit_code:
            first_seen = stamp(now) if previous.get("cleared_at") else previous.get("first_seen", stamp(now))
            finding = {"key": key, "kind": "job_failed", "source": SCHEDULED_EXIT,
                       "subject": service, "run_key": run_key, "exit_code": exit_code,
                       "reason": f"{service}/{run_key} exit {exit_code}",
                       "first_seen": first_seen, "cleared_at": None}
            if finding != previous:
                append(path, finding)
        elif not previous.get("cleared_at"):
            append(path, {**previous, "cleared_at": stamp(now)})
        deliver_findings(root, config, now)


def report_social_batch(root, config, *, week_start, queue_count=None,
                        queue_complete=False, failure=None, now=None):
    try:
        week = date.fromisoformat(week_start)
    except (TypeError, ValueError) as exc:
        raise ValueError("week_start must be an ISO Monday date") from exc
    if week.isoformat() != week_start or week.weekday() != 0:
        raise ValueError("week_start must be an ISO Monday date")

    if failure is None:
        if not queue_complete or type(queue_count) is not int or queue_count < 0:
            raise ValueError("a complete queue observation with a nonnegative count is required")
        state = "failed" if queue_count == 0 else "succeeded"
        failure_class = "zero_drafts" if queue_count == 0 else None
    else:
        if failure not in {"no_output", "zero_duration"} or queue_count is not None or queue_complete:
            raise ValueError("failure must be no_output or zero_duration without queue counts")
        state = "failed"
        failure_class = failure

    path = path_at(root, config["paths"]["findings"])
    previous = read_latest(path).get(SOCIAL_BATCH_REPORT_KEY, {})
    previous_week = previous.get("week_start")
    if previous_week and previous_week > week_start:
        return {"state": state, "week_start": week_start, "queue_count": queue_count,
                "queue_complete": queue_complete, "failure_class": failure_class}

    if state == "succeeded":
        if previous and not previous.get("cleared_at"):
            append(path, {**previous, "cleared_at": stamp(now)})
    else:
        reason = {
            "no_output": "the run produced no batch output or complete-week queue result",
            "zero_drafts": f"zero drafts were scheduled for the following week starting {week_start}",
            "zero_duration": "the scheduled run completed with zero duration",
        }[failure_class]
        finding = {
            "key": SOCIAL_BATCH_REPORT_KEY,
            "kind": "job_failed",
            "subject": "social-batch-weekly",
            "exit_code": 1,
            "failure_class": failure_class,
            "source": "social-batch-report",
            "week_start": week_start,
            "queue_count": queue_count,
            "reason": f"social-batch-weekly failed: {reason}",
            "first_seen": previous.get("first_seen") if previous_week == week_start and previous.get("first_seen") and not previous.get("cleared_at") else stamp(now),
            "cleared_at": None,
        }
        if any(previous.get(key) != value for key, value in finding.items()):
            append(path, finding)

    return {"state": state, "week_start": week_start, "queue_count": queue_count,
            "queue_complete": queue_complete, "failure_class": failure_class}


def social_delivery_findings(root, now=None):
    folder = root / 'out/social-batch'
    if not folder.exists():
        return []
    now = time.time() if now is None else now
    found = []

    def finding(key, reason):
        return {'key': 'social-delivery:' + key, 'kind': 'job_degraded',
                'source': 'social-delivery', 'subject': 'social-delivery-check', 'reason': reason}

    try:
        receipt = json.loads((folder / 'delivery.json').read_text())
        if receipt['schema'] != 'carr-social-delivery/v1':
            raise ValueError('unsupported receipt')
        if now - receipt['observed_at'] > receipt['interval_seconds'] + 3600:
            found.append(finding('freshness', 'Social delivery coverage unknown: observer run is overdue.'))
        if receipt['coverage'] != 'observed':
            found.append(finding('coverage', 'Social delivery coverage unknown: batch evidence is incomplete.'))
        if receipt['deferred'] or receipt['stop_reason']:
            found.append(finding('deferred', 'Social delivery checks deferred: ' +
                                 (receipt['stop_reason'] or 'request budget') + '.'))
        for key, post in receipt['posts'].items():
            if post.get('visibility') == 'cannot_verify':
                found.append(finding(key + ':visibility',
                                     f"Social delivery cannot verify public link: {post['platform']} "
                                     f"{post['topic']} ({post['submission_id']}): {post['publicUrl']}"))
            if post['status'] in ('failed', 'unresolved'):
                found.append(finding(key, f"Social delivery {post['status']}: {post['platform']} "
                                     f"{post['topic']} ({post['submission_id'] or 'missing submission ID'}): "
                                     f"{post['errorMessage'] or 'publisher supplied no error detail'}"))
    except (OSError, ValueError, KeyError, TypeError, AttributeError):
        return [finding('coverage', 'Social delivery coverage unknown: observer receipt missing or malformed.')]
    return found


def active_findings(root, config):
    persisted = [f for f in read_latest(path_at(root, config["paths"]["findings"])).values()
                   if f.get("kind") in KINDS and (f["kind"] != "job_failed" or "exit_code" in f)
                   and not f.get("cleared_at")]
    return sorted(persisted + social_delivery_findings(root), key=lambda f: f['key'])


def deliver_findings(root, config, now):
    inbox = path_at(root, config["paths"]["orchestrator_inbox"])
    with locked(inbox.with_suffix(".lock")):
        previous = {}
        lines = []
        if inbox.exists():
            lines = inbox.read_bytes().splitlines(keepends=True)
            for index, line in enumerate(lines):
                try:
                    row = json.loads(line)
                except (json.JSONDecodeError, UnicodeDecodeError):
                    if index == len(lines) - 1 and not line.endswith(b"\n"):
                        break
                    raise
                previous[row["key"]] = row
        current = {}
        for finding in active_findings(root, config):
            content = {k: v for k, v in finding.items() if k not in {"last_seen", "cleared_at"}}
            signature = hashlib.sha256(json.dumps(content, sort_keys=True).encode()).hexdigest()
            prior = previous.get(finding["key"], {})
            if (prior.get("signature") == signature
                    and (finding.get('source') == 'social-delivery'
                         or now - epoch(prior["delivered_at"]) < config["thresholds"]["reminder_seconds"])):
                current[finding["key"]] = prior
            else:
                current[finding["key"]] = {"key": finding["key"], "owner": "orchestrator", "signature": signature,
                                           "delivered_at": stamp(now), "finding": finding}
        if current != previous or len(lines) != len(previous) or (lines and not lines[-1].endswith(b"\n")):
            fd, temporary = tempfile.mkstemp(prefix=f".{inbox.name}.", dir=inbox.parent)
            try:
                with os.fdopen(fd, "w") as handle:
                    for row in current.values():
                        handle.write(json.dumps(row, separators=(",", ":")) + "\n")
                    handle.flush()
                    os.fsync(handle.fileno())
                os.replace(temporary, inbox)
                directory = os.open(inbox.parent, os.O_RDONLY)
                try:
                    os.fsync(directory)
                finally:
                    os.close(directory)
            finally:
                if os.path.exists(temporary):
                    os.unlink(temporary)



def digest(root, config):
    active = active_findings(root, config)
    if not active:
        return ""
    lines = [f"Orchestrator watchdog: {len(active)} open finding(s)."]
    visibility = [f for f in active if f.get('source') == 'social-delivery'
                  and f['key'].endswith(':visibility')]
    visibility_keys = {f['key'] for f in visibility}
    actionable = [f for f in active if f['key'] not in visibility_keys]
    # Keep main's non-social key order; rank only inside the social group.
    social = [f for f in actionable if f.get('source') == 'social-delivery']
    social.sort(key=lambda f: f['key'], reverse=True)
    social.sort(key=lambda f: 0 if f['key'] == 'social-delivery:freshness' else
                1 if '/' in f['key'] else 2)
    actionable = [f for f in actionable if f.get('source') != 'social-delivery'] + social
    entries = [" ".join(f['reason'].split())[:300] for f in actionable]
    if visibility:
        entries.append(f"{len(visibility)} public links cannot be verified; see out/social-batch/delivery.json")
    limit = 4 if len(entries) <= 4 else 3
    lines.extend('- ' + entry for entry in entries[:limit])
    if len(entries) > limit:
        hidden = actionable[limit:]
        paths = []
        if any(f.get('source') != 'social-delivery' for f in hidden):
            paths.append(config['paths']['findings'])
        if visibility or any(f.get('source') == 'social-delivery' for f in hidden):
            paths.append('out/social-batch/delivery.json')
        count = f"; {len(visibility)} public links cannot be verified" if visibility else ''
        lines.append(f"- {len(actionable) - limit} more{count}; see {', '.join(paths)}")
    return "\n".join(lines)


def scan(root, config):
    ledger = path_at(root, config["paths"]["scan_ledger"])
    try:
        with locked(path_at(root, config["paths"]["scan_lock"]), blocking=False):
            now = time.time()
            try:
                facts = collect(root, config)
                found = detect(facts, now)
            except (OSError, ValueError, RuntimeError, subprocess.SubprocessError) as exc:
                append(ledger, {"key": "scan", "status": "failed", "at": stamp(), "error": str(exc)})
                print(f"Watchdog scan failed: {exc}", file=sys.stderr)
                return 1
            observed = {job["label"] for job in facts["jobs"]}
            if facts.get("outlook") is not None:
                observed.add("com.carr.outlook-intake")
            reconcile(root, config, found, observed, now, facts.get("outlook"))
            deliver_findings(root, config, now)
            try:
                revision = git_run(["git", "rev-parse", "HEAD"], cwd=SOURCE, check=True,
                                   capture_output=True, text=True,
                                   timeout=config["thresholds"]["command_timeout_seconds"]).stdout.strip()
            except (OSError, RuntimeError, subprocess.SubprocessError):
                revision = None
            append(ledger, {"key": "scan", "status": "completed", "at": stamp(),
                            "findings": len(found), "runtime_sha": revision})
            print("job-watchdog-receipt " + json.dumps({"state": "succeeded", "reason": "scanned",
                  "runtime_sha": revision, "counts": {"scans": 1, "findings": len(found)}}))
            return 0
    except BlockingIOError:
        return 0

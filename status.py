#!/usr/bin/env python3
"""Bounded, local-only view of the installed XPS backup evidence.

No NAS calls, logs, private manifests, keys, or shell interpolation. The runner
and systemd remain the only authorities for starting a due backup.
"""
import json
import fcntl
from datetime import datetime, timedelta
from pathlib import Path
import re
import subprocess

STATE = Path.home() / '.local/state/xps-nas-backup'
MAX_JSON = 256 * 1024


def read_json(name, state=STATE):
    path = state / name
    try:
        if path.stat().st_size > MAX_JSON:
            return None
        value = json.loads(path.read_text())
        return value if isinstance(value, dict) else None
    except (OSError, UnicodeError, ValueError):
        return None


def parse_time(value):
    try:
        result = datetime.fromisoformat(value)
        return result if result.tzinfo else None
    except (TypeError, ValueError):
        return None


def units_properties(units):
    if not units:
        return {}
    try:
        result = subprocess.run(
            ['systemctl', '--user', 'show', *units, '--timestamp=unix', '--property=Id,LoadState,ActiveState,SubState,UnitFileState,NextElapseUSecRealtime,Result'],
            capture_output=True, text=True, timeout=3, check=False)
        if result.returncode or len(result.stdout) > 32768:
            return {}
        out = {}
        current = {}
        for line in result.stdout.splitlines() + ['']:
            if not line.strip():
                uid = current.get('Id')
                if uid and current.get('LoadState') == 'loaded':
                    out[uid] = current
                current = {}
            elif '=' in line:
                k, v = line.split('=', 1)
                current[k] = v
        return out
    except (OSError, subprocess.TimeoutExpired):
        return {}


def unit_properties(unit):
    return units_properties([unit]).get(unit)


def stamp(value, now):
    dt = parse_time(value)
    if not dt:
        return 'Unknown'
    local = dt.astimezone(now.tzinfo)
    if local.date() == now.date():
        prefix = 'Today'
    elif local.date() == (now - timedelta(days=1)).date():
        prefix = 'Yesterday'
    else:
        prefix = local.strftime('%b %-d')
    return f'{prefix}, {local:%H:%M}'


def absolute(value, now):
    dt = parse_time(value)
    return dt.astimezone(now.tzinfo).strftime('%Y-%m-%d %H:%M %Z') if dt else 'Unknown'


def slot_at(now):
    slot = now.replace(hour=18, minute=0, second=0, microsecond=0)
    return slot if now >= slot else slot - timedelta(days=1)


def receipt_valid(receipt):
    if not isinstance(receipt, dict) or not parse_time(receipt.get('finished')):
        return False
    size = receipt.get('archive_bytes')
    return (type(size) is int and 0 < size <= 20 * 1024**3 and
            isinstance(receipt.get('generation'), str) and
            re.fullmatch(r'\d{8}T\d{6}Z-[0-9a-f]{8}', receipt['generation']) is not None and
            isinstance(receipt.get('sha256'), str) and
            re.fullmatch(r'[0-9a-f]{64}', receipt['sha256']) is not None)


def checks_passed(receipt):
    samples = receipt.get('samples', {})
    return (receipt.get('NAS_digest_match') is True and
            receipt.get('full_download_match') is True and
            receipt.get('zstd_integrity') is True and
            isinstance(samples, dict) and
            all(isinstance(samples.get(key), dict) and samples[key].get('pass') is True
                for key in ('project', 'config')))


def next_check(props, now):
    raw = props.get('NextElapseUSecRealtime', '')
    if not raw or raw == 'n/a':
        return None
    if re.fullmatch(r'@[0-9]+(?:\.[0-9]+)?', raw):
        try:return datetime.fromtimestamp(float(raw[1:]),tz=now.tzinfo)
        except (ValueError,OverflowError,OSError):return None
    parsed = parse_time(raw)
    if parsed:
        return parsed
    try:
        return datetime.strptime(raw, '%a %Y-%m-%d %H:%M:%S %Z').astimezone(now.tzinfo)
    except ValueError:
        return None


def build(current, receipt, last_failure, retention, service, timer, now, retention_observed=None):
    slot = slot_at(now)
    valid_receipt = receipt_valid(receipt) and checks_passed(receipt)
    receipt_time = parse_time(receipt.get('finished')) if valid_receipt else None
    # A future-dated file is not proof that today's backup has happened.
    good_receipt = receipt if receipt_time and receipt_time <= now else None
    success_at = parse_time(good_receipt['finished']) if good_receipt else None
    covered = success_at is not None and success_at.astimezone(now.tzinfo) >= slot
    due = not covered
    result = {
        'state': 'unavailable', 'headline': 'Backup status unavailable',
        'reason': 'Local backup status is missing or stale.',
        'lastSuccess': stamp(good_receipt['finished'], now) if good_receipt else 'None recorded',
        'lastSuccessAbsolute': absolute(good_receipt['finished'], now) if good_receipt else 'None recorded',
        'lastSize': f"{good_receipt['archive_bytes'] / 1e9:.2f} GB" if good_receipt else '—',
        'dueLabel': 'Next backup due' if covered else 'Backup due since',
        'dueValue': stamp((slot + timedelta(days=1) if covered else slot).isoformat(), now) if covered else stamp(slot.isoformat(), now),
        'nextCheck': 'Unavailable', 'checksPassed': checks_passed(good_receipt) if good_receipt else False,
        'verificationLabel': 'Previous backup checks passed' if good_receipt else 'No verified receipt',
        'canStart': False, 'actionHint': 'Checks whether a backup is due; requires AC power and NAS access.',
        'serviceRunning': False, 'managerAvailable': False,
        'timerState': 'Unavailable', 'lastAttempt': 'Unknown', 'lastAttemptAbsolute': 'Unknown', 'currentActivity': '', 'lastCheckTime': '',
        'retention': 'Last reported inventory unavailable',
    }
    if not good_receipt:
        result['dueValue'] = 'Unknown'
    if isinstance(retention, dict):
        generations = retention.get('generations')
        partial = retention.get('partial_generations')
        if isinstance(generations, list) and type(partial) is int:
            when = absolute(retention_observed, now) if retention_observed else 'time unknown'
            result['retention'] = (f'Last reported {when}: {len(generations)} daily generations; '
                                   f'{partial} partial. All retained; pruning off.')
    if not service:
        result.update(state='manager', headline='Automatic checks unavailable',
                      reason='The user service manager is unavailable. Checks resume when you are logged in.')
        return result
    result['managerAvailable'] = True
    stopping = service.get('ActiveState') == 'deactivating'
    running = service.get('ActiveState') in ('activating', 'active', 'deactivating')
    result['serviceRunning'] = running
    timer = timer or {}
    timer_active = timer.get('ActiveState') == 'active'
    timer_enabled = timer.get('UnitFileState') in ('enabled', 'enabled-runtime')
    result['timerState'] = 'Active' if timer_active and timer_enabled else 'Disabled or inactive'
    next_dt = next_check(timer, now) if timer_active and timer_enabled else None
    result['nextCheck'] = stamp(next_dt.isoformat(), now) if next_dt else 'Unavailable'

    status = current.get('status') if isinstance(current, dict) else None
    reason = current.get('reason', '') if isinstance(current, dict) else ''
    reason = reason if isinstance(reason, str) else ''
    attempt_at = parse_time(current.get('time')) if isinstance(current, dict) else None
    result['lastAttempt'] = stamp(current.get('time'), now) if attempt_at else 'Unknown'
    result['lastAttemptAbsolute'] = absolute(current.get('time'), now) if attempt_at else 'Unknown'
    result['lastCheckTime'] = attempt_at.isoformat() if attempt_at else ''
    recent = attempt_at is not None and timedelta(0) <= now - attempt_at.astimezone(now.tzinfo) < timedelta(hours=3)
    if running:
        result['state'] = 'stopping' if stopping else 'running'
        result['headline'] = 'Stopping backup…' if stopping else 'Backing up…'
        phases = {'capturing': 'Capturing files', 'uploading': 'Uploading archive',
                  'retrieving and restoring samples': 'Checking download & sample restores'}
        result['reason'] = phases.get(reason, 'Backup service is running') if status == 'running' and recent else 'Backup service is running'
        result['currentActivity'] = 'Stopping' if stopping else {'capturing': 'Capturing', 'uploading': 'Uploading', 'retrieving and restoring samples': 'Checking download'}.get(reason, 'Service running')
        size = current.get('bytes') if isinstance(current, dict) else None
        if reason == 'uploading' and type(size) is int and size > 0:
            result['reason'] += f' · {size / 1e9:.2f} GB archive'
        if stopping:
            result['reason'] = 'The service is stopping. No new request can be sent yet.'
        result['actionHint'] = 'Backup in progress'
        result['verificationLabel'] = 'Previous backup checks passed' if result['checksPassed'] else 'Previous checks unconfirmed'
        return result
    if not timer_active or not timer_enabled:
        result.update(state='manager', headline='Automatic checks unavailable',
                      reason='The backup timer is disabled or inactive. No next check is scheduled.')
        return result
    if not good_receipt or not recent or status not in ('skipped', 'success', 'failed'):
        result['verificationLabel'] = 'Previous backup checks passed' if result['checksPassed'] else 'Previous checks unconfirmed'
        return result
    cancellation = current.get('cancellation') if isinstance(current, dict) else None
    cancelled = (status == 'skipped' and isinstance(cancellation, dict)
                 and cancellation.get('requested_by') == 'user'
                 and cancellation.get('uploaded') is False
                 and parse_time(cancellation.get('cancelled_at')) is not None)
    failure_time = parse_time(last_failure.get('time')) if isinstance(last_failure, dict) else None
    if not failure_time and isinstance(current, dict) and isinstance(current.get('last_failure'), dict):
        failure_time = parse_time(current['last_failure'].get('time'))
    failed = (due and failure_time is not None and
              (success_at is None or failure_time > success_at.astimezone(now.tzinfo)))
    if status == 'failed' and (success_at is None or attempt_at > success_at.astimezone(now.tzinfo)):
        failed = True
    if cancelled:
        result.update(state='cancelled', headline='Backup cancelled',
                      reason='Cancelled by user. No new backup was completed; the normal schedule remains.')
    elif failed:
        result.update(state='failure', headline='Backup needs attention',
                      reason='Last attempt failed. Retry at the next eligible check.' +
                      (' Latest check found AC power unavailable or unknown.' if status == 'skipped' and reason == 'AC power unavailable or unknown' else
                       ' Latest check could not reach Synology.' if status == 'skipped' and reason == 'NAS unreachable; retry at next timer check' else ''))
    elif due and status == 'skipped' and reason == 'AC power unavailable or unknown':
        result.update(state='power', headline='Waiting for power',
                      reason='Last check could not confirm external AC power.')
    elif due and status == 'skipped' and reason == 'NAS unreachable; retry at next timer check':
        result.update(state='nas', headline='Waiting for Synology',
                      reason='The NAS was unreachable at the last check.')
    elif due:
        result.update(state='due', headline='Backup needs attention',
                      reason='The current daily slot is due and has not completed.')
    else:
        result.update(state='complete', headline='Backup complete',
                      reason='Your daily backup is saved. The next check runs automatically.')
    if failed and status == 'failed':
        if reason.startswith('Capture exceeds ') and reason.endswith(' uncompressed safety bound'):
            result['reason'] = 'Selected files exceed the capture size limit. Review backup capacity before retrying.'
        elif reason in ('Insufficient local staging headroom', 'Less than 12 GiB local staging headroom'):
            result['reason'] = 'Not enough free disk space to stage and verify a backup.'
        elif reason.startswith('Capture rejected:') or 'Git state changed during capture' in reason or 'files changed during read' in reason:
            result['reason'] = 'Files or Git state could not be captured consistently. Retry when activity settles; see the service log if it persists.'
        elif reason == 'Archive exceeds gateway 20 GiB bound':
            result['reason'] = 'Compressed archive exceeds the NAS upload limit. Review backup capacity.'
    result['verificationLabel'] = ('Last backup checks passed' if covered else 'Previous backup checks passed') if result['checksPassed'] else 'Backup checks unconfirmed'
    result['canStart'] = due
    if covered:
        result['actionHint'] = 'Current daily backup already complete'
    return result


def legacy_main():
    now = datetime.now().astimezone()
    try:
        observed = datetime.fromtimestamp((STATE / 'retention-report.json').stat().st_mtime).astimezone().isoformat()
    except OSError:
        observed = None
    data = build(read_json('status.json'), read_json('last-success.json'),
                 read_json('last-failure.json'), read_json('retention-report.json'),
                 unit_properties('xps-nas-backup.service'),
                 unit_properties('xps-nas-backup.timer'), now, observed)
    print(json.dumps(data, ensure_ascii=False))


def borg_view(current, receipt, check, c, service, timer, now, extra=(), dest_status=None, now_service=None, trigger=None):
    # Keep saved evidence independent of later failed, skipped or checking runs.
    from backend.backup import due
    primary_saved = receipt if isinstance(receipt, dict) and receipt.get('profile') == c['profile'] else {}
    saved = primary_saved
    # Extra destinations: (target, receipt, check). The newest save anywhere counts as saved.
    others = [(t, r if isinstance(r, dict) and r.get('profile') == t['profile'] else {}, k) for t, r, k in extra]
    for t, r, _ in others:
        if parse_time(r.get('finished')) and (not parse_time(saved.get('finished')) or parse_time(r['finished']) > parse_time(saved['finished'])):
            saved = r
    saved_at = parse_time(saved.get('finished'))
    if not saved_at or saved_at > now: saved = {}; saved_at = None
    stats = saved.get('stats', {})
    new_bytes = stats.get('deduplicated_size') if isinstance(stats, dict) else None
    if type(new_bytes) is not int or new_bytes < 0: new_bytes = None
    checked = check if isinstance(check, dict) and check.get('profile') == c['profile'] else {}
    checked_at = parse_time(checked.get('finished'))
    # The data check and restore drill run monthly, so a recent pass covers the daily backups after it.
    primary_passed = bool(checked_at and checked_at <= now and now - checked_at <= timedelta(days=c.get('verify_days', 30) + 5))
    overdue_others = []
    for t, r, k in others:
        if not parse_time(r.get('finished')):
            continue
        vk = k if isinstance(k, dict) and k.get('profile') == t['profile'] else {}
        v_at = parse_time(vk.get('finished'))
        v_days = t.get('verify_days', c.get('verify_days', 30)) + 5
        if not (v_at and v_at <= now and now - v_at <= timedelta(days=v_days)):
            overdue_others.append(t['name'])
    passed = primary_passed and not overdue_others
    drill = checked.get('drill') if isinstance(checked.get('drill'), dict) else {}
    full_verified = checked.get('verify_data', True) is not False
    current = current if isinstance(current, dict) and current.get('profile') == c['profile'] else {}
    service_loaded = bool(service or now_service)
    service = service or {}; timer = timer or {}; now_service = now_service or {}
    running = any(s.get('ActiveState') in ('active','activating','deactivating') for s in (service, now_service))
    stopping = any(s.get('ActiveState') == 'deactivating' for s in (service, now_service))
    enabled = timer.get('ActiveState') == 'active' and timer.get('UnitFileState') in ('enabled','enabled-runtime')
    primary_due = due(primary_saved, c, now)
    is_due = primary_due and all(due(r, t, now) for t, r, _ in others)
    slot = now.replace(hour=c.get('due_hour',18),minute=0,second=0,microsecond=0)
    if now < slot: slot -= timedelta(days=1)
    next_dt = next_check(timer, now) if enabled else None
    phases = {'snapshot':'Freezing files','scan':'Scanning files','backup':'Saving changed data','verify':'Checking repository','drill':'Restore drill'}
    state = 'due' if is_due else 'complete'
    headline = 'Backup due' if is_due else 'Backup complete'
    reason = 'A backup is due. Requires configured power and repository access.' if is_due else 'Your daily backup is saved. The next check runs automatically.'
    if not service_loaded or not enabled:
        state,headline,reason = 'manager','Automatic checks unavailable','Finish setup and enable the backup timer when recovery is verified.'
    elif current.get('state') == 'failed' and current.get('transient') is True and current.get('consecutive_failures', 2) < 2:
        state,headline,reason = 'interrupted','Temporary connection drop','A destination lost its connection and will retry automatically at the next check.'
    elif current.get('state') == 'failed':
        state,headline,reason = 'failure','Backup needs attention','The latest operation failed. Previous saved backups remain available; inspect the private runner logs.'
    elif is_due and current.get('reason') == 'power':
        if not c.get('require_ac', True) and c.get('min_battery_percent'):
            state,headline,reason = 'power','Waiting for power',f"Waiting for AC power or at least {c['min_battery_percent']}% battery."
        else:
            state,headline,reason = 'power','Waiting for power','The last check could not confirm external AC power.'
    elif is_due and current.get('reason') == 'metered':
        state,headline,reason = 'metered','Paused on metered network','Automatic backups pause on hotspots and metered connections. Use Back up now to run anyway.'
    elif is_due and current.get('reason') == 'interrupted':
        state,headline,reason = 'interrupted','Paused for sleep','The previous backup stopped cleanly when the laptop went to sleep and will resume automatically.'
    elif is_due and current.get('reason') == 'network':
        state,headline,reason = 'nas','Waiting for network','No backup destination was reachable at the last check.'
    if running:
        state,headline = ('stopping','Stopping backup…') if stopping else ('running','Backup operation running…')
        reason = 'Waiting for the operation to stop.' if stopping else phases.get(current.get('reason'),'Checking service status')
    elif current.get('state') == 'running':
        state,headline,reason = 'failure','Backup needs attention','The previous operation stopped without a confirmed outcome. Inspect the runner logs and snapshot cleanup.'
    dest_lines = []
    if others:
        for dname, rec in [(c.get('name', 'nas'), primary_saved)] + [(t['name'], r) for t, r, _ in others]:
            line = f"{dname}: {stamp(rec.get('finished'), now) if rec else 'None recorded'}"
            ds = dest_status.get(dname) if isinstance(dest_status, dict) else None
            if isinstance(ds, dict) and ds.get('state') in ('failed', 'interrupted', 'skipped') and ds.get('reason') and ds.get('reason') != 'covered':
                ds_time = parse_time(ds.get('time'))
                rec_time = parse_time(rec.get('finished')) if rec else None
                if not rec_time or (ds_time and ds_time > rec_time):
                    line += f" ({ds['state']}: {ds['reason']})"
            dest_lines.append(line)
    recovery_lines = []
    for dname, prof, chk in [(c.get('name', 'nas'), c['profile'], check)] + [(t['name'], t['profile'], k) for t, _, k in others]:
        valid_chk = chk if isinstance(chk, dict) and chk.get('profile') == prof else {}
        chk_at = parse_time(valid_chk.get('finished'))
        if chk_at and chk_at <= now:
            kd = valid_chk.get('drill') if isinstance(valid_chk.get('drill'), dict) else {}
            if kd:
                recovery_lines.append(f"{dname} verify: {stamp(valid_chk['finished'], now)} ({kd.get('compared', 0)}/{kd.get('sampled', 0)} drill files matched)")
            else:
                recovery_lines.append(f"{dname} verify: {stamp(valid_chk['finished'], now)}")
        else:
            recovery_lines.append(f"{dname} verify: not run yet")
    timer_state = 'Active (event + timer)' if (enabled and trigger and trigger.get('ActiveState') == 'active') else ('Active' if enabled else 'Disabled or inactive')
    return dict(backend='borg',state=state,headline=headline,reason=reason,
        lastSuccess=stamp(saved.get('finished'),now) if saved else 'None recorded',
        lastSuccessAbsolute=absolute(saved.get('finished'),now) if saved else 'None recorded',
        lastSize=f'{new_bytes/1e9:.2f} GB' if new_bytes is not None else '—',
        dueLabel='Backup due since' if is_due else 'Next backup due',
        dueValue=stamp((slot if is_due else slot+timedelta(days=1)).isoformat(),now),
        nextCheck=stamp(next_dt.isoformat(),now) if next_dt else 'Unavailable',
        checksPassed=passed,verificationSummary=(('✓ Data check and restore drill passed' if full_verified else '✓ Repository check and restore drill passed') if drill
                                               else ('✓ Repository data check passed' if full_verified else '✓ Repository check passed')) if passed
            else (f"Monthly data check overdue ({', '.join(overdue_others)})" if (primary_passed and overdue_others)
                  else ('Monthly data check overdue' if checked_at else 'Monthly data check not run yet')),
        verificationTime=stamp(checked.get('finished'),now) if passed else 'Runs monthly after a backup, on AC power',
        verificationTimeAbsolute=absolute(checked.get('finished'),now) if checked_at else 'Not yet run',
        recoverySummary='\n'.join(recovery_lines),
        canStart=service_loaded and not running,serviceRunning=running,managerAvailable=service_loaded,
        timerState=timer_state,lastAttempt=stamp(current.get('time'),now),
        lastAttemptAbsolute=absolute(current.get('time'),now),lastCheckTime=current.get('time',''),
        currentActivity=phases.get(current.get('reason'),'Service running'),
        actionHint='Runs immediately, overriding automatic battery and metered pauses.',
        retention='All archives retained. Automatic pruning and compaction are disabled.',
        destinations='\n'.join(dest_lines))


def main():
    candidate=Path.home()/'.config/omarchy-backup/config.json'
    if not candidate.exists():return legacy_main()
    try:
        from backend.common import config, read, STATE as borg_state
        c=config(candidate)
        units = units_properties(['omarchy-backup.service', 'omarchy-backup-now.service', 'omarchy-backup-trigger.service', 'omarchy-backup.timer'])
        service = units.get('omarchy-backup.service')
        now_service = units.get('omarchy-backup-now.service')
        trigger = units.get('omarchy-backup-trigger.service')
        try:
            with (borg_state/'runner.lock').open('r') as lock:
                try:fcntl.flock(lock,fcntl.LOCK_EX|fcntl.LOCK_NB)
                except BlockingIOError:service=dict(service or {},ActiveState='active')
        except FileNotFoundError:pass
        extra=[(t,read(borg_state/t['receipt'],{}),read(borg_state/t['check'],{})) for t in c['targets'][1:]]
        data=borg_view(read(borg_state/'status.json',{}),read(borg_state/'last-success.json',{}),read(borg_state/'last-check.json',{}),c,
            service,units.get('omarchy-backup.timer'),datetime.now().astimezone(),extra,
            dest_status=read(borg_state/'destinations.json',{}),now_service=now_service,trigger=trigger)
    except Exception:
        data=dict(backend='borg',state='unavailable',headline='Backup setup needs attention',reason='Could not read the Borg configuration or local status.',canStart=False,managerAvailable=False)
    print(json.dumps(data,ensure_ascii=False))

if __name__ == '__main__':
    main()

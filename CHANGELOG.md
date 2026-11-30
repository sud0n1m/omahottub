# Changelog

## Unreleased

- Improve walk speed, parallel throughput, D-Bus accuracy, and lock resiliency:
  - Speed up `common.selected()` with `os.scandir()`, directory-only `lstat`, and
    `CACHEDIR.TAG` directory skipping; compress archives with `auto,zstd,3`.
  - Run multiple reachable destinations in parallel (`parallel_destinations`,
    default `true`) with thread-safe receipts and concurrent Borg sleep abort.
  - Add per-destination `verify_data` boolean option (default `true`; setting
    `false` keeps full server-side repository/archive consistency checks + the
    25-file SHA-256 restore drill in `verify` without downloading the whole repo,
    while explicit `omahottub check` still forces `--verify-data`).
  - Fix D-Bus `PropertiesChanged` rules in `trigger.py` to match
    `org.freedesktop.DBus.Properties` (`Connectivity`, `Metered`, `OnBattery`),
    and adjust fallback `omarchy-backup.timer` cadence to `*:00/30`.
  - Skip scheduled `run` calmly when `runner.lock` is held (avoiding false
    `OnFailure` alerts during monthly `verify`), pause `verify` on metered
    networks, preserve active `failed` status across `covered` ticks, flag
    overdue secondary destination checks in `status.py` (with batched
    `systemctl show`), and close SQLite connections cleanly.

- Optimize travel, sleep, scheduling, restore fallback, and multi-destination
  execution:
  - Catch `PrepareForSleep(true)` via a `systemd-inhibit --what=sleep --mode=delay`
    monitor (`sleep_guard`), switch backup/verify units to `KillMode=mixed`,
    signal the Borg PID before escalating to `killpg` so SSH stays open to
    release remote locks cleanly, enable `--checkpoint-interval 300`, and record
    sleep interruptions calmly without triggering failure alerts.
  - Skip automatic runs on metered networks/hotspots (`skip_metered`, default
    `true`), fast-exit `wait_reachable` when NetworkManager reports offline or a
    captive portal, retry transient SSH/network drops once in-process before
    alerting after consecutive failures, and add an event-driven trigger daemon
    (`omahottub trigger` / `omarchy-backup-trigger.service`).
  - Walk the home snapshot file tree once via `--paths-from-stdin` whenever
    backing up to multiple destinations, track per-destination status in
    `destinations.json`, and surface honest verification status in `status.py`.
  - Support automatic reachable-destination fallback and `--target NAME` across
    `archives`, `ls`, `restore`, and the QML restore browser (`RestoreView`).
  - Add `omahottub run --now` / `omarchy-backup-now.service` so panel **Back up
    now** clicks work on battery, metered networks, or ad-hoc runs.

- Improve reliability while travelling and across dock/Wi-Fi switches:
  - Allow daily backups on battery down to `min_battery_percent` when
    `require_ac` is `false` (ignoring peripheral device batteries), while keeping
    `verify` AC-gated via `verify_require_ac` (default `true`).
  - Support `local_subnets` CIDR gating per destination (not inherited by extra
    `destinations`), require an `SSH-` banner in `reachable()`, and wait/settle
    up to `network_wait_seconds` (default 30) on wake before skipping.
  - Check eligibility every 15 minutes (`*:00/15`, 2 min after boot) and defer
    the `borg --version` check until a run actually proceeds past preflight.
  - Pin `BORG_HOST_ID` from `/etc/machine-id` so Borg's stale-lock recovery
    matches across Ethernet dock and Wi-Fi MAC changes.
  - Hold an idle-only sleep inhibitor (`systemd-inhibit --what=idle`) during
    active backup and verification runs without blocking lid-close sleep.
  - Log concise non-sensitive run summaries to stdout/journal, preserve
    `last-failure-<label>.stderr` on Borg errors, align `watch`/`status.py`
    power messages, and keep **Back up now** enabled when a partial failure
    leaves a destination due.
- Recover from a snapshot left behind by a reboot or power loss during a run.
  The next run removes it through the helper's checked `delete` instead of
  failing every hour until someone cleans up. A snapshot from the current boot
  still stops the run.
- Back up to several destinations from one snapshot. Unreachable destinations
  are skipped, not failed. A failing destination doesn't stop the others. Each
  has its own receipts and check schedule, and alerts and the panel reflect the
  newest save anywhere.
- Fix `verify_due` to read each destination's own check record.
- Add `watch`: critical desktop notifications for failed backups or checks,
  backups stopped for 36 hours, pending snapshot cleanup and an overdue monthly
  check, with per-problem repeat limits. Runs hourly and on unit failure.
- Add `verify`: a monthly, AC-gated repository data check followed by a restore
  drill that compares 25 random files with unchanged live copies.
- The panel counts a passing monthly check for the backups after it, instead of
  only for the archive made before it.
- Add `archives`, `ls` and `restore --path` for browsing a backup and restoring
  a single file or folder into `~/Restored/ARCHIVE/`, never over live files.
- Add a keyboard-first **Restore files** view to the panel: day picker, folder
  browsing, type-to-filter, file and folder restore, and a Show in Files
  notification. All repository access goes through the CLI.
- Show each folder's total size and file count, and refuse a restore that would
  leave less than 1 GB free.
- Return `{"error": …}` from `--json` commands instead of a traceback.
- Cache a per-archive SQLite index of names, types, sizes and times so folder
  browsing is local after the first listing.
- Pass restore paths to Borg as literal path prefixes and refuse existing targets
  or non-folder parents in the restore location.

## 0.1.0-alpha.2

- Rename the project and panel to Omahottub.
- Add the `omahottub` CLI while retaining `omarchy-backup` compatibility.
- Preserve configuration, service names, plugin ID and existing backup behavior.

## 0.1.0-alpha.1

- Package the Paper-designed backup panel with stable action geometry and separate
  saved/attempt/verification evidence.
- Preserve legacy XPS backend compatibility and the existing plugin identifier.
- Add opt-in Borg 1.4-over-SSH runner and a fixed-purpose Btrfs snapshot helper.
- Add explicit setup, private key handling, recovery, cleanup and removal guides.
- Add regression tests, a real encrypted restore test and CI.
- No automatic prune/compact, backend migration or timer activation.

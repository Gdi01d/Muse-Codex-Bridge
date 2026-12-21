# Issue #14 doorbell resident install

Status 2026-12-21: sandbox accounts `muse-sbx-r1`, `muse-sbx-u1` and group
`MuseSandboxUsers` deleted by owner in elevated terminal (three
"The command completed successfully."). Codex quota then ran out, so the
resident install could not be executed by codex-worker; this package was
prepared by Chief Cat instead. **Not yet installed on the PC.**

## Install (one command, after this PR is merged and pulled)

```powershell
powershell -ExecutionPolicy Bypass -File D:\Orca\orca-codex-sample\scripts\install_doorbell.ps1
```

What it does: creates one dedicated Codex dispatch session (never the
owner's manual session), baselines existing `chief-cat` issues (no replay),
registers Scheduled Task `ChiefCatDoorbell` at logon running
`doorbell_resident.py` (poll every 60s, zero model tokens while idle),
starts it. Idempotent: existing state/session is kept.

## Dispatch after install

Chief Cat creates an issue with label `chief-cat` plus an owner dispatch
comment matching `@<name> codex-worker ...` (label alone is not authority;
see `chief_cat_doorbell.py` authorize()). Doorbell wakes the dedicated
session; completion is reported as a static issue comment with local report
hash for Chief Cat review. No auto-merge.

## Stop / rollback

- Pause: create `%LOCALAPPDATA%\ChiefCatDoorbell\STOP`
- Uninstall task: `install_doorbell.ps1 -Uninstall` (state/logs kept)
- Log: `%LOCALAPPDATA%\ChiefCatDoorbell\resident.log`
- Reconciliation errors stop the loop instead of replaying unknown work.

## Remaining verification (needs Codex quota)

1. Run installer on PC; confirm task running + log line.
2. One real task end to end: issue -> wake -> work -> comment -> PR.
3. Reboot/logon autostart check.

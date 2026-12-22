# Verification and rollback

- RC.3 uses a per-user Windows Python installer. `Install.cmd` makes no PowerShell execution-policy, firewall, account or machine-level changes. `Stop.cmd` requires explicit confirmation before deleting installed state.
- The package excludes operator-specific scripts, runtime diagnostics and state. Secret-pattern results are recorded in the release scan report; this is not a Git-history scan or antivirus certification.
- Owner-reported production bridge acceptance covers native existing chats, independent-project parallelism, human-readable progress, result recovery, queue visibility/cancellation, correction and editable new chats. It is not a clean-install acceptance of all those capabilities.
- The per-user Startup entry is inspectable. Actual sign-out/sign-in, a separate Windows account, signed distribution and antivirus false-positive testing remain separate release gates. Desktop tool connections may not be available from an ordinary Startup launch.
- Rollback: while idle, export needed results, run `Stop.cmd`, confirm the installation and Startup entry are gone, then use the prior package as a separate installation. Do not restore an old queue or blindly replay work. RC.3 does not migrate the legacy resident.

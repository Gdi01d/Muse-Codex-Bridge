# Muse Codex Bridge

Open source · MIT · Windows (macOS/Linux experimental)

English · [中文](README.zh-TW.md)

## Still relaying messages between two AIs?

Your cloud assistant knows your projects. Codex can work on your code.
When you copy tasks and results between them, **you become the human API**.
Muse Codex Bridge lets Muse send work into your existing Codex conversation,
follow progress and retrieve the result. You set direction and make decisions.

Unlike a separate coding cockpit, the bridge works with the Codex conversation
and workspace you already use. Open that conversation to see messages or type
in its input box to intervene.

## Quick start

1. Download the matching [release](https://github.com/Gdi01d/muse-codex-bridge/releases/tag/v0.1.0-rc.6)
   and check its SHA256. On Windows, use Python 3.12+ and Codex CLI on PATH,
   then run `Install.cmd`. On macOS/Linux, run `sh Install.sh` from a supported
   user session with Python 3.10+; this setup is experimental.
2. Open the local console at `http://127.0.0.1:18766/`. The API defaults to
   `127.0.0.1:8766`. If Muse runs elsewhere, configure a private HTTPS proxy
   restricted to authorized devices or identities (for example, private
   Tailscale Serve). Give Muse that reachable URL, not its own loopback.
   Do not expose the bridge publicly.
3. Click **Start pairing**. Share the one-time, ten-minute code with your
   authorized Muse over a protected channel; keep the exchanged key in its
   secret store. Link a test workspace and existing Codex conversation, then
   submit a harmless marker task. Check the conversation and retrieve its
   terminal report by task ID. A green API check alone is not a dispatch test.

## What it does

- Dispatches to linked conversations and shows queue position and blockers.
  Independent projects can run in parallel; the same workspace is serialized.
- Shows plain-language progress and stores reports for retrieval by task ID.
  Proactive notifications require a configured Muse-side receiver and routing.
- Supports corrections and opening desktop conversations when the running
  process has current-session Codex Desktop authorization. A correction may
  reach the current or next turn; check its ACK and result before claiming success.
- Offers compaction reminders and follows the current Codex model and reasoning
  settings by default. Quota waiting is supported, but reboot continuation and
  a configurable ten-retry policy are not verified. Never blindly replay work.

## Verification and security

RC.6 Windows was tested from the ZIP through isolated installation, console
startup, pairing, authenticated API access and uninstall. Clean-install
dispatch, actual sign-out/sign-in, and macOS/Linux service and Desktop behavior
are not verified. The packages are unsigned.

The console binds to loopback; basic status needs no key, but dispatch and
service controls require authentication. Tasks and reports travel between
participants, so keep secrets and private content out of them. See
[verification and rollback](docs/VERIFICATION.md) and the [MIT license](LICENSE).
On Windows, `Stop.cmd` removes the installed bridge and its state after confirmation;
Codex itself is untouched.

## Support

If this helped, you can support the author. USDT (BSC / Arbitrum / Plasma):
`0x9aCdCAF301D23c5204Fb6B53e8e9e4e2c02dac1f`.

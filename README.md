<div align="center">

<img src="cover.png" alt="Muse Codex Bridge — hand your Codex project to Muse and walk away, right in your native Codex conversation" width="100%">

[![Latest release](https://img.shields.io/github/v/release/Gdi01d/Muse-Codex-Bridge)](https://github.com/Gdi01d/Muse-Codex-Bridge/releases/latest)
[![MIT](https://img.shields.io/badge/license-MIT-blue)](LICENSE)
![Windows](https://img.shields.io/badge/Windows-supported-brightgreen)
![macOS/Linux](https://img.shields.io/badge/macOS%2FLinux-experimental-orange)

English · [中文](README.zh-TW.md)

### [Download the latest release](https://github.com/Gdi01d/Muse-Codex-Bridge/releases/latest)

Windows fully supported · first connection is manual, once · macOS/Linux experimental

</div>

## Still relaying messages between two AIs?

Your cloud assistant knows your projects but can't touch your code.
Codex can change code but only listens to you, sitting at the computer.
So you copy, paste, watch progress, relay results — **you became the human API between two AIs.**

If this sounds familiar:

- Codex is running and you don't dare leave the computer, in case it drifts with nobody to catch it
- You want to stop halfway, but dread coming back to lost context and re-explaining everything
- Your cloud assistant knows your project cold, yet can only advise — it can't act
- Every day it's copy-paste between two AIs, relaying messages until you question your life choices

Then this bridge was made for you.

### This bridge deletes that human API.

Honestly, we've used most of what's out there.
However nice the interface, however remote-controllable from your phone,
at the end of the day *you* are still the one watching.
Watch long enough and one thought remains: I hired two AIs — why am I the most tired one here?

So we removed ourselves from the middle — Muse commands Codex directly, and watches until it's done.

Align on the goal with Muse, then let go. Muse commands Codex directly:
dispatch, watch progress, steer when it drifts, retry when stuck, verify before reporting.
**You give orders and make decisions. Muse watches.**

> Others pull Codex out into their interface.
> We do the opposite — **the bridge plugs into your native Codex.**
> No new interface to learn, no workspace to move.
> Tasks land in the conversation you're already using.

GPT-6.3 Astra's continuous mode is the envy: give a goal, it watches itself to the end.
**We open-sourced that.** One difference: Astra is GPT watching itself.
Ours is Muse watching Codex — and Muse remembers your projects, your rules,
and why you rejected that approach last time.
It isn't watching a stranger's task. It's watching your work.

What you hand to Muse survives your shutdown. Reboot the computer,
the bridge comes back on its own, and the task carries on —
you assigned a result, not a vigil over a powered-on machine.

Halfway through a project and done watching? Same thing:
tell Muse "you keep an eye on this" and walk away.
Original interface, original conversation, original workspace — no handover doc,
no re-explaining. It keeps going; you come back to the conclusion.

**An external brain for Codex. One less job — supervisor — for you.**

## Three minutes to start

You need: a computer with Codex desktop, your Muse, and a free Tailscale account.
Claude lives in the cloud and reaches this computer through your private network — the setup wizard walks you through it, step by step, filling in whatever is missing.
No Codex settings to change.

**Connect Muse to the same private network.** Sign in to Tailscale on the bridge computer. On the device or cloud runtime that runs Muse, join the same tailnet using its supported Tailscale setup. Have the tailnet admin allow Muse to reach the bridge address and port, then use that private address when pairing. If Muse cannot join the tailnet or reach the bridge through an approved private connection, do not expose the bridge publicly.

1. [Download your platform package](https://github.com/Gdi01d/Muse-Codex-Bridge/releases/latest):
   Windows runs `Install.cmd`, macOS/Linux runs `Install.sh`.
   No admin, no execution-policy changes. The key is generated for you,
   and the bridge starts at login.
2. Open the console at `http://127.0.0.1:18766/` — real data, immediately.
3. Click "Start pairing" to generate a 6-digit pairing code.
   Tell your Muse the address and code; it exchanges the key, connects,
   verifies with a small task, and reports back. Codes expire in 10 minutes.

That's the only manual step, and only the first time.
After that, just state the need: "Homepage redesign tonight." "You keep an eye on this."

## How it works day to day

**Conversations are found for you.** Each project binds one Codex conversation,
confirmed the first time, never switched after. No match, or two lookalikes —
Muse stops and asks, never guesses, never dispatches into a stale conversation.
None existing — it opens a new one, and you can type in it as usual.
Same project, same conversation: no pile of new chats, no cold start, context intact.

**You can always take over.** Everything is visible in the Codex conversation.
Type in the input box at the bottom to intervene, or tell Muse to pause or cancel.
When a conversation has been compacted as many times as you set (5/10/15/20),
the bridge reminds you to rotate, and the new conversation continues with a handover.

**A day with it:**

> **You** (heading out): "The homepage redesign — hero looks bad, fix it tonight."
>
> **Muse**: dispatches into your existing Codex conversation. Visible in the sidebar, all prior discussion intact.
>
> **Codex** (mid-task, human update): "Hero re-laid out, now fixing mobile."
>
> **Muse** (sees buttons crowding in a screenshot): steers mid-turn, same turn changes direction.
>
> **Codex**: done, full report returns to Muse automatically.
>
> **Muse** (opens the page and verifies): "Done. Checked desktop and mobile, screenshots attached. Only copy needs your call."
>
> **You** (on the way home): never touched the computer.

## Why not Orca / T3 Code

Other solutions are excellent cockpits: parallel agents, worktrees, diff review,
one-click PRs, phone remote — broader features than ours.

**But you're still sitting in the cockpit.** You start tasks, watch progress, review diffs.
Phone remote just moves the cockpit to your pocket; you're still the operator.

| | Orca / T3 Code cockpits | Muse Codex Bridge |
|---|---|---|
| Who commands the coding AI | You | Your Muse |
| While you sleep | Waiting for you | Dispatching, watching, finishing |
| Where work happens | Their workspace / new sessions | Your existing Codex conversation |
| When it drifts | You notice, you fix | Muse steers mid-turn |
| Who verifies first | You read the diff | Muse verifies, reports in plain words |
| Your role | Operator | Decision-maker |

Want five agents in parallel? Orca. Phone PR review? T3 Code.
**Want work to move forward while you're gone — that's this.**

## Capabilities

- **Dispatch, steer, pause, cancel** — into your existing conversation, mid-turn steering with a receipt every time
- **Automatic result return** — terminal reports return to Muse, verified, reported in plain words, not log code lines
- **Transparent queue** — parallel projects, position and blockers visible in the console
- **Self-healing** — quota exhausted waits and auto-resumes, errors auto-retry (default 10, configurable), reboot brings the bridge back
- **Your settings stay yours** — model and reasoning follow your Codex by default; the bridge never silently switches
- **Console that just opens** — full status on one local page, no password, no manual

## When there's an update, Muse tells you

The bridge checks GitHub once a day for the latest release. When an update
is out, your Muse tells you and walks you through updating. Nothing installs
itself behind your back — it moves only when you say so.

## Under the hood

```mermaid
flowchart LR
    You --> Muse["Muse (cloud)"]
    Muse --> Bridge["Bridge (your computer)"]
    Bridge --> Codex["Codex desktop (your computer)"]
    Codex -. "progress + results" .-> Muse
```

The bridge runs on your computer with two ports: **18766** is your local console
(the only one you touch), **8766** is Muse's dispatch interface.
Pairing codes are generated in the console; Muse exchanges them for a key
over your private network (e.g. Tailscale). Keys are generated at install
and handed over after pairing, never through chat.
Every operation has a receipt: **"sent" never impersonates "done."**

Security: keys generated locally; the remote interface always authenticates;
the local console is no-key, read-only, loopback-only.
Secrets never enter chat, logs, command lines, or the repo.
Every package passes a secret scan with zero hits.

## Honest limitations

- **First connection is manual.** Codex desktop only grants connections to
  processes it launches; autostart processes have no official entry yet.
  Start the bridge once inside the desktop; after that, continuing existing
  conversations across logins works. Steering and new conversations need
  current-session authorization. The console shows the real state — **no fake green lights**.
- **Windows fully supported.** macOS/Linux have install and autostart scripts,
  but we have no devices on those platforms to test desktop takeover —
  if you do, collaborate with us and tell us what happens.
- **Unsigned.** SmartScreen/antivirus may warn. The autostart entry is an
  inspectable `.cmd` in your Startup folder; uninstall cleans everything including the key.

## You might ask

**Will Muse change my code recklessly?** Everything it dispatches is visible;
type to stop it anytime. Spending, deleting, publishing — it already asks you first;
the bridge doesn't change that rule.

**Is my code uploaded?** No. The bridge only carries tasks and reports between
your computer and your Muse. Code stays in your workspace.

**What if I stop using Muse?** Run uninstall: bridge, key, and autostart
are cleaned out. Codex itself is untouched.

## Roadmap

Claude Code and other coding agents: architecturally feasible, but we have no
test environment at hand. Have the device? Collaborate and let's run it through.

## License

MIT. Use it, modify it freely — just keep the copyright notice.
If it helps you, a credit to Gdi01d with a link back means a lot. Thanks.

---

<div align="center">

## Support

If this project helped you, buy the author a coffee ☕
USDT (EVM address, BSC / Arbitrum / Plasma):
`0x9aCdCAF301D23c5204Fb6B53e8e9e4e2c02dac1f`

<img src="donate-qr.png" width="180" alt="USDT QR code">

### Orca and T3 Code help you drive faster.
### We make sure you don't have to drive.

</div>

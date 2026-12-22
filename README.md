<div align="center">

# Muse Codex Bridge

Open source · MIT · Windows (macOS/Linux experimental)

English · [中文](README.zh-TW.md)
![MIT](https://img.shields.io/badge/license-MIT-blue) ![Windows](https://img.shields.io/badge/Windows-supported-brightgreen) ![macOS/Linux](https://img.shields.io/badge/macOS%2FLinux-experimental-orange)


## Still relaying messages between two AIs?

Your cloud assistant knows your projects but can't touch your code.
Codex can change code but only listens to you, sitting at the computer.
So you copy, paste, watch progress, relay results — **you became the human API between two AIs.**

### This bridge deletes that human API.

We've tried the existing solutions. Nice interfaces, phone remote control —
but you're still the one watching. After a while it hits you:
I hired two AIs, why am I the most tired one?

So we took ourselves out of the middle —
**let Muse command Codex directly, and watch it to the end.**

**You give orders and make decisions. Muse watches.**

> Others pull Codex out into their interface.
> We do the opposite — **the bridge plugs into your native Codex.**
> No new interface to learn, no workspace to move.
> Tasks land in the conversation you're already using.

</div>

---

## If this sounds like you

- Codex is running and you don't dare leave, in case it goes off track
- Halfway through a project you want a break, but context would be lost
- Your cloud assistant knows the project but can only advise, not act
- You copy-paste between two AIs all day

This bridge was built for you.

## A day with it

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

Not a demo script. This is the real daily flow.

## Continuous mode, open-sourced

GPT-6.3 Astra's continuous mode is the envy: give a goal, it watches itself to the end.

**We open-sourced that.**

Align on the goal with Muse, then let go. Muse takes over your Codex:
dispatch, watch progress, steer when it drifts, retry when stuck, verify before reporting.
Until it's done, you don't need to show up.

One difference: Astra is GPT watching itself. Ours is Muse watching Codex.
And Muse remembers your projects, your rules, why you rejected that approach last time —
it's not watching a stranger's task, it's watching your work.

What you hand to Muse survives your shutdown. Reboot, the bridge comes back,
tasks resume — you handed over a result, not babysitting a powered-on computer.

Mid-project and done watching? Tell Muse "you keep an eye on this."
Same interface, same conversation, same workspace. No handover doc, no re-explaining.

**An external brain for Codex. You, off supervisor duty.**

## Why not Orca / T3 Code

Other solutions are excellent cockpits: parallel agents, worktrees, diff review,
one-click PRs, phone remote — broader features than ours.

**But you're still sitting in the cockpit.** You start tasks, watch progress, review diffs.
Phone remote just moves the cockpit to your pocket; you're still the operator.
Orca Bots take tickets from Slack, but that's a team ticket bot —
it doesn't know your projects, your rules, or why you rejected that approach.

We do one thing they don't: **your cloud assistant drives.**

| | Orca / T3 Code cockpits | Muse Codex Bridge |
|---|---|---|
| Who commands the coding AI | You | Your Muse |
| While you sleep | Waiting for you | Dispatching, watching, finishing |
| Where work happens | Their workspace / new sessions | Your existing Codex conversation |
| When it drifts | You notice, you fix | Muse steers mid-turn |
| Who verifies first | You read the diff | Muse verifies, reports in plain words |
| Your role | Operator | Decision-maker |

Want five agents in parallel? Orca. Phone PR review? T3 Code.
**Want work to move forward while you're gone — only us.**

## Capabilities

- **Dispatch into your existing conversation** — no pile of new chats, no cold start, context intact
- **Mid-turn steering** — change direction halfway, same turn, every time with a receipt
- **Take over anytime** — fully visible, type in the input box, pause, cancel
- **Automatic result return** — terminal reports return to Muse, verified, reported in plain words
- **Human progress updates** — like a person wrote them, not log code lines
- **Transparent queue** — parallel projects, position and blockers visible
- **New conversations don't lock the desktop** — type in bridge-opened conversations as usual; same project, same conversation
- **Context rotation reminders** — at your set compaction count, one-click new conversation with handover
- **Console that just opens** — full status on one local page, no password, no manual
- **Self-healing** — quota exhausted waits and auto-resumes, errors auto-retry (default 10, configurable), reboot brings the bridge back, tasks survive
- **Your settings stay yours** — model and reasoning follow your Codex by default; the bridge never silently switches

## How it works

```
You ──► Muse (cloud) ──► Bridge (your computer) ──► Codex desktop (your computer)
              ▲                                            │
              └────────── progress + results ──────────────┘
```

Context is handled too: same project, same conversation, all prior discussion present.
No cold start, no re-explaining. At your set compaction count, the bridge reminds you
to rotate, and the new conversation continues with a handover. Other multi-agent
workbenches open a pile of new sessions, each needing background re-fed; we use one
conversation that knows you better over time — and saves tokens: no re-fed background,
no cold cache, one sentence per dispatch.

The bridge runs on your computer with two ports: 18766 is your local console,
8766 is Muse's dispatch interface. Pairing codes are generated in the console;
Muse exchanges them for a key. Muse connects over your private network (e.g. Tailscale).
Keys are generated at install and handed over after pairing, never through chat.
Dispatch, steer, pause, cancel, new conversation — every operation has a receipt:
**"sent" never impersonates "done."**

## Three minutes to start

You need: a computer with Codex desktop, and your Muse. That's it.
No Codex settings to change.

1. Download your platform package: Windows runs `Install.cmd`,
   macOS/Linux runs `Install.sh`. No admin, no execution-policy changes.
   Key auto-generated, bridge starts at login.
2. Open the console at `http://127.0.0.1:18766/` — real data, immediately.
3. Click "Start pairing" to generate a 6-digit pairing code.
   Tell your Muse the address and code; it exchanges the key, connects,
   verifies with a small task, and reports back. Codes expire in 10 minutes.

## What using it feels like

**First time, one step.** Open `http://127.0.0.1:18766/`, click
"Start pairing", give Muse the address and pairing code.
It connects, verifies, and tells you it's through.

**After that, just state the need.** "Homepage redesign tonight."
"You keep an eye on this." Muse dispatches into the right Codex
conversation, watches to the end, reports the conclusion.

**How conversations are found.** Each project binds one conversation,
confirmed the first time, never switched after. No match, or two lookalikes —
Muse stops and asks, never guesses. None existing — it opens a new one,
and you can type in it as usual.

**Watching and intervening.** Everything is visible in the Codex conversation.
Type in the input box at the bottom, or tell Muse.

**Two addresses.** 18766 is your local console — the only one you touch.
8766 is Muse's dispatch interface. That's its business.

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

## Security

Keys generated locally; the remote interface always authenticates.
The local console is no-key, read-only, loopback-only.
Secrets never enter chat, logs, command lines, or the repo.
Every package passes a secret scan with zero hits.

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

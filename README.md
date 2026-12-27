# PanVoice

**Call your coding agent from your phone. Panos answers.**

PanVoice puts a coding-agent session on your phone, over your tailnet. When an
agent needs a decision, your phone can alert you. Tap **Call** to talk it
through, **Reply** to text from a meeting, or **Approve** to unblock it in one
tap.

Everything runs at home. Speech is recognized and spoken on your own hardware.
PanVoice is ears and mouth only: it runs no language model, so every answer
you hear comes from the agent itself.

PanVoice is a companion to [PanCode](https://github.com/panmorphic/pancode) and
also drives Claude Code and Codex sessions over ACP, with early support for
GitHub Copilot and Antigravity.

- **Check in** on a long run without opening a laptop.
- **Give direction** hands-free: "run the tests", "stop", "yes".
- **Think it through** out loud with the agent.
- **Handle an escalation** when the agent pages you or asks for a decision.

## Install

PanVoice targets Linux with systemd user services,
[uv](https://docs.astral.sh/uv/), and Tailscale on both the machine and the
phone. On WSL, systemd user services must be enabled; if `tailscale` is not on
`PATH`, PanVoice falls back to `tailscale.exe` (including
`/mnt/c/Program Files/Tailscale/tailscale.exe`). Native Windows and macOS are
not verified targets. Speech runs on the CPU and the daemon holds about 1.3 GB
of memory with its voices loaded.

```bash
uv tool install --python 3.12 git+https://github.com/panmorphic/panvoice
panvoice install
# open the printed https://<machine>.<tailnet>.ts.net on your phone
```

`panvoice install` allows only your Tailscale login, starts a systemd user service, publishes it on your tailnet with
Tailscale Serve and prints the address and anything that is missing. It uses port 443, or 8443 when another app such as
the PanCode GUI has 443. The first start downloads the speech models.

- `--dry-run` shows every step without taking it.
- `--force` replaces an existing service file and restarts the service, for an upgrade or a new port.
- `--allow`, `--port`, `--no-start` and `--no-serve` adjust the install.
- `loginctl enable-linger $USER` keeps the service up after you log out.

On the phone, add the page to the home screen and tap **Alerts** to get notifications. iOS delivers them only to an
installed app.

## Call a PanCode session

PanVoice needs PanCode 0.9.11 or newer, and is tested with 0.9.18. In the session's terminal:

1. Type `/attach pair`. The session appears in the app's Inbox. Tap **Watch** to get its alerts.
2. Type the `/attach handover <link-id>` line that the app shows. PanCode lets one side at a time give a session work,
   stop it or answer its cards, and the terminal starts with that control. Until you hand it over, the phone can only ask.

Do both before you leave the desk, and before a card is open: a command typed under a card becomes its note. PanVoice keeps control between calls, lends it to each call, and gives it back when you
stop watching. After PanVoice itself restarts, nobody has control: type `/attach reclaim`, then the new handover line.
`/attach off` closes every line.

On a call you talk with Panos, who can answer about the session while it works. Say what you want done, "stop", "yes",
"no", or the name of an option. **Reply** does the same in writing, as does `panvoice text <session-id>` in a terminal.

- **One question at a time.** While a card waits for your answer, nothing else is spoken. What Panos was already telling
  you comes first, the card after it, and the next card after your answer.
- **A dropped connection comes back.** The phone calls again by itself for two minutes, says "I'm back.", repeats what
  you missed and still speaks the answer of work that is running. The call goes on when you lock the
  phone or switch apps; the microphone stays open until you hang up. An iPhone may silence it.
- **One call per session.** A new call takes over from the old one.
- **Start one from the phone.** Pick PanCode and a project in the Inbox and call at once, with nothing to hand over.
  PanVoice runs that session, so to go on at your desk tap **End**, then `pancode --resume <id>` there.
- For sessions on other machines, list their SSH hosts in `PANVOICE_HOSTS`.

## Call Claude Code, Codex, Copilot or Antigravity

PanVoice cannot join one of these in a terminal. It starts its own session from the Inbox: pick the agent and a git
repository up to two levels under `$HOME` or `PANVOICE_PROJECTS`, then start a new session or resume an earlier one.

Install what each agent you use needs, and sign in to the agent itself:

```bash
npm install -g @agentclientprotocol/claude-agent-acp   # Claude Code
npm install -g @agentclientprotocol/codex-acp          # Codex
npm install -g @github/copilot                         # GitHub Copilot
```

Antigravity needs only its own `agy` command. The npm packages run on the `node` that npm installed them with, including
one from a version manager such as nvm; `panvoice status` lists `node` as missing when there is none.

- PanVoice starts each agent in a mode that asks: `default` for Claude Code and Antigravity, `read-only` for Codex,
  `agent` for Copilot. A session that refuses the mode does not start.
  What your own settings for the agent already allow, such as `Bash(curl:*)` in Claude Code or a `prefix_rule`
  in Codex, still runs without asking.
- Codex edits files in the project and runs commands there in its own sandbox without asking, even in its strictest mode.
  It asks before it touches anything outside the project or the internet.
- What you say during a turn is sent when the turn ends, and "stop" drops it. These agents cannot be asked something on
  the side, and their questions arrive as ordinary speech.
- A session that was live when PanVoice stopped is resumed when it starts again. A request that was still running is lost.
- Copilot and Antigravity support is early. Antigravity does not always ask before it edits a project file, so watch what
  you ask it to change, and it sometimes leaves its answer unspoken; the call then reads the start of it.

## Approvals

A spoken yes answers only routine approvals. Destructive, system-changing, and
unclassified actions always wait for a tap on the screen, and so does anything
PanVoice cannot check. It looks at the action, never the words.

A yes or no counts only when a card is the last thing the call said and you
heard it to the end. If you speak over the card, PanVoice reads it out again and
takes your next answer. It then says what it approved or denied.

The screen shows the exact command or file and which agent asked. A notification
offers **Approve** only when all of that fits in it; otherwise open the card.

**Claude Code, Codex, Copilot and Antigravity.** A yes can approve:

- shell commands PanVoice recognises in full: running tests, linters, type
  checks and builds, looking at git, and reading or searching project files. The
  list is `src/panvoice/commands.py`. Pipes, chained commands, substitution,
  redirection, unlisted flags and everything else need a tap.
- reading or editing a named file in the project.

Files outside the project, web requests, the agent's own search tool, `.git`,
and files likely to hold secrets, such as `.env` or a private key, need a tap.
PanVoice judges those files by name, so a secret in an ordinary file is not
noticed. Every Antigravity command needs a tap, because PanVoice does not read
the form it sends them in.

Speaking on the call needs no approval: PanVoice lets an agent use its own
`speak` tool, once per request.

**PanCode.** A yes can approve an edit to a project file or a dispatch. Shell
commands need a tap, because PanCode sends only a shortened preview of them. A
card that PanCode keeps for its own terminal is shown but cannot be answered here.

## Settings on the phone

For this phone only: **Silent mode** shows notifications without sound or vibration, **Battery-friendly mode** stops the
session list from refreshing every 15 seconds, and each kind of notification can be turned off. For every phone: which
sessions are watched, and the voice of each agent.

## The service

`panvoice status`, `install`, `restart` and `logs` print text, or with `--json` one object with `v`, `ok`, `version` and
`error`. PanCode's `/voice phone` runs them. `status` answers `ok` even when nothing is installed; `ready` is true once the
service runs, listens, and is published at `url`. `logs` prints lifecycle lines only and never what was said.

## Voice configuration

Speech runs in the daemon on the CPU: Moonshine listens and Phonon speaks.
Variables below live in `~/.config/panvoice/env`; run `panvoice restart` after
changing them.

| Variable | Values | Default |
| --- | --- | --- |
| `PANVOICE_TTS_ENGINE` | `phonon`, `kokoro` | `phonon` |
| `PANVOICE_TTS_VOICE` | PanCode's default Phonon voice | `Russell` |
| `PANVOICE_STT_ENGINE` | `moonshine-local`, `moonshine`, `whisper` | `moonshine-local` |
| `PANVOICE_MOONSHINE_SIZE` | `tiny`, `small`, `medium` | `medium` |
| `PANVOICE_STT_KEYTERMS` | comma-separated words to listen for | none |

`kokoro`, `moonshine`, and `whisper` run on a Lemonade server at
`PANVOICE_LEMONADE_URL` (default `http://127.0.0.1:13305/api/v1`). PanVoice
also falls back to it when an in-process engine cannot start.

## Developing

- `src/panvoice/agents.py` is the catalog of agents. Everything that names an agent reads it.
- `src/panvoice/line.py` is the `Line` protocol: what a session can do, what it reports, and `LineError`.
- `src/panvoice/pancode.py` and `acp.py` are its two implementations, over PanCode's attach and over ACP.
- `src/panvoice/commands.py` lists the shell commands a spoken yes may approve.
- `src/panvoice/server.py` and `push.py` are the daemon: watched sessions, calls, access and notifications.
- `src/panvoice/voice/` is the call. `bridge.py` decides what is said when, and what an answer is for.
- `web/` is the phone app, with no build step.

To add an ACP agent, add an `AgentSpec` with the mode in which it asks before acting. For any other agent, implement
`Line`, leave out of its `Manifest` what it cannot do, and open it in `server.py`.

```bash
uv run python -m pytest tests                      # fake agents, no models, no network
uv run python scripts/latency.py --agent claude    # times a spoken turn; uses the agent's own quota, "fake" needs none
```

The tests cannot hear a phone. Check by hand what they leave out: a call over mobile data, a notification on the lock
screen with Silent mode on and off, and talking on with the phone locked.

## Limits

- One operator. `PANVOICE_ALLOW` lists the Tailscale logins that may use the
  daemon, and each of them can approve anything you can. Everyone else gets a 403,
  as does any other web page, and nothing is served outside the tailnet. A program
  that already runs as you on this machine is not kept out.
- English speech only.
- A call reads prose aloud and keeps code, paths, and diffs on the screen.

## License

PanVoice is source-available under the [Panmorphic License 1.0](LICENSE), the Apache License 2.0 with additional conditions.
It is free for individuals, for organizations with fewer than 100 people and less than 1,000,000 US dollars in yearly revenue,
and for noncommercial research and teaching. Other use needs a separate license, and nobody may sell it.

See also the [NOTICE](NOTICE).

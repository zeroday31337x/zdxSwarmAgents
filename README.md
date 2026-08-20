# Termux Swarm Agent

A dynamic, local multi-agent runtime for Android: Termux + [Ollama](https://ollama.com) +
`qwen2.5:1.5b`, no cloud, no API keys, no pip dependencies (Python standard library only).

One agent works out of the box as a chat assistant with tools. Spawn more (in other
Termux sessions, or backgrounded) and they discover each other automatically and can
hand work to one another.

## What's in this folder

| File | Purpose |
|---|---|
| `install.sh` | Bootstraps Termux: installs Ollama, pulls the model, installs the `agent` CLI |
| `agent.py` | The runtime itself — one file, stdlib only |
| `README.md` | This file |

## 1. Install

Copy this folder onto your phone (e.g. `git clone`, or transfer via a file manager into
Termux's storage), then from inside Termux:

```bash
cd termux-swarm-agent
bash install.sh
```

This will:

1. Update Termux packages and install `curl`, `git`, `python`, `proot`.
2. Install Ollama — via `pkg install ollama` if your device/architecture supports it,
   otherwise it automatically falls back to a `proot-distro` Ubuntu container and installs
   Ollama there instead. Either way, the server ends up reachable at `127.0.0.1:11434`.
3. Start the Ollama server and pull `qwen2.5:1.5b` (~1 GB, one-time download).
4. Install an `agent` command onto your `$PATH`.

Takes a few minutes, mostly the model download. If your connection or storage is tight,
you can substitute a smaller tag first (see **Choosing a model** below) and switch later.

## 2. Use it — single agent

```bash
agent status      # sanity check: is Ollama reachable, is the model pulled
agent chat         # interactive chat, Ctrl+C or /quit to stop
```

`agent chat` isn't just a chat wrapper — it's a small tool-using loop. Ask it to read or
write a file under `~/swarm-workspace`, or (if you started it with `--allow-shell`) run a
shell command, and it will decide when to reach for those tools versus just answering.

```bash
agent run "summarize what's in notes.txt" --allow-shell
```

`agent run "<objective>"` does one task to completion and exits — useful for scripting or
calling from other tools.

## 3. Use it — multiple agents working together

This is the "spawn more agents" part. Every `agent chat` / `agent run` / `agent serve`
registers itself under `~/.swarm/registry/` with a name and a role, and heartbeats every
15 seconds. Any agent (or you, from the CLI) can see who else is currently active and hand
off a task to them. Coordination happens entirely through `~/.swarm/` on the shared
filesystem — no ports, no extra server to run.

**Open a second Termux session** (swipe from the left edge → New session, or the **+**
button), and start a standing worker there:

```bash
agent serve --role coder
```

`serve` is the daemon mode: it sits idle, polling its own inbox, and runs any task handed
to it through the tool loop, the same way `chat`/`run` do. Back in your first session:

```bash
agent peers
#   worker1          role=coder     model=qwen2.5:1.5b   alive  last_seen=2s

agent delegate "write a bash one-liner that lists files over 10MB" --role coder --wait
#   Delegated to worker1 (task a1b2c3d4e5f6)
#   --- result from worker1 ---
#   find . -type f -size +10M
```

You can spawn as many as your phone's RAM allows — give each a different `--role`
(`researcher`, `coder`, `reviewer`, whatever fits your workflow) and `--name` if you want
more than one of the same role:

```bash
agent serve --role researcher --name r1
agent serve --role researcher --name r2 --poll 2
```

`delegate --role researcher` will route to whichever matching agent responded most
recently, so tasks aren't duplicated across peers with the same role.

### Agents delegating to each other, not just you

The chat/run/serve loop has a built-in `delegate_task` tool, so **the model itself**
can decide to hand a sub-task to another active agent instead of doing everything alone —
this is the orchestrator/worker pattern: run one agent as a generalist "lead" and one or
more specialists as workers, and let the lead break down and route work on its own:

```bash
# session 1
agent serve --role coder

# session 2
agent chat --role lead
you> we need a python function that dedupes a list while preserving order, and a one-line
     changelog entry for it. Get the code from the coder agent, then write the changelog line.
```

Under the hood the lead agent's loop calls `delegate_task({"objective": "...", "role":
"coder"})`, waits for the coder's `FINAL:` answer, and folds it into its own response —
mirroring the orchestrator-worker / context-protection patterns (each agent gets a clean,
scoped context instead of one agent juggling everything).

### Other coordination commands

```bash
agent peers --all               # include stale/stopped agents too
agent delegate "..." --to r2 --no-wait   # fire-and-forget to a specific agent by name
agent result <task_id>          # fetch a result later if you didn't --wait
agent send r1 "heads up, restarting soon"  # free-text notice, logged not executed
```

## How discovery & delegation actually work

Everything lives under `~/.swarm/`:

```
~/.swarm/
  config.json          default model/host/name/role/workspace
  registry/<name>.json presence + last heartbeat for each agent
  inbox/<name>/*.json  pending tasks/notices waiting for <name>
  results/<id>.json    a completed task's result, written by whoever handled it
  logs/<name>.log       per-agent log (useful for `serve` since it runs headless)
```

- **Discovery**: `agent peers` / the `list_peers` tool read every file in `registry/` and
  mark an agent "alive" if it heartbeated in the last 90 seconds.
- **Delegation**: dropping a task always resolves to exactly *one* live agent (by exact
  `--name`, or the most-recently-seen match for `--role`) — never a broadcast — specifically
  to avoid the classic multi-agent failure mode of several agents duplicating the same work.
- **Results**: the handling agent writes `results/<task_id>.json`; the delegator (a human
  via `--wait`, or another agent's `delegate_task` call) polls for it up to a timeout, or
  you can fetch it later with `agent result <id>`.
- All shared-directory writes are atomic (write-temp-then-rename), so two agents polling
  the same folder at once never see a half-written file.

## Choosing a model

`qwen2.5:1.5b` (~1 GB) is the default because it's small enough to run reasonably on most
phones while still being instruction-tuned enough to follow the agent's strict
`ACTION:`/`FINAL:` reply format most of the time. To use a different one:

```bash
ollama pull qwen2.5:0.5b        # smaller/faster, weaker at following the tool format
agent init --model qwen2.5:0.5b
```

(`agent init` rewrites `~/.swarm/config.json`; `--model` on `chat`/`run`/`serve` isn't
exposed separately since the model is a config-level choice shared by all agents talking
to the same Ollama instance — pull whichever tag you want and re-run `init`.)

## Why a hand-parsed loop instead of Ollama's native tool-calling API

Ollama supports a `tools` field on `/api/chat` for function calling, but reliability at
1.5B parameters is inconsistent — small models frequently drop or malform the structured
call. Instead, the system prompt asks for exactly one line of `ACTION: {json}` or
`FINAL: text` per turn, which `agent.py` parses defensively (it tolerates stray text
around the keyword, and gives the model one corrective nudge before giving up and
returning its raw reply rather than hanging). This trades a little elegance for
reliability on weak hardware — worth revisiting if you swap in a larger/newer model.

## Safety notes

- The `run_shell` tool is **off by default**. Pass `--allow-shell` to `chat` / `run` /
  `serve` to enable it. It runs in your normal Termux user context (not root, not
  sandboxed) with a short denylist for the most obviously destructive commands
  (`rm -rf /`, `mkfs`, fork bombs, `dd` to block devices, `reboot`/`shutdown`) — treat that
  as a seatbelt, not a sandbox. Only enable it for agents you trust with your shell.
- `read_file` / `write_file` are sandboxed under `~/swarm-workspace` by default (configurable
  via `agent init`'s config) and refuse to resolve paths that escape it.
- Everything runs on-device against your local Ollama server; no data leaves the phone
  unless a tool you've enabled does so explicitly.

## Troubleshooting

| Symptom | Fix |
|---|---|
| `agent status` shows Ollama unreachable | `swarm-ollama-start` (also handles the proot-distro case automatically) |
| Ollama gets killed in the background | Termux → long-press → App info → Battery → remove restrictions; keep `termux-wake-lock` active (installed automatically if you have the Termux:API app) |
| `pkg install ollama` fails during install | `install.sh` already falls back to proot-distro + Ubuntu automatically; if that also fails, your device architecture may not have an Ollama build available |
| A `serve` agent isn't picking up tasks | Check `~/.swarm/logs/<name>.log`; confirm `agent peers` shows it `alive` (heartbeat within 90s) |
| Replies often fall back to "`[stopped after N steps...]`" | The model is struggling with the ACTION/FINAL format under load — try `--max-steps 8`, simplify the objective, or try a slightly larger tag like `qwen2.5:3b` if your phone has the RAM |

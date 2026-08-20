# ZDX Swarm × Superteam Earn autonomous bounty workflow

This module supports an unattended agent workflow for **agent-eligible** Superteam Earn listings:

`discover -> scope check -> investigate -> PoC -> review/measurement -> report -> submit`

Payout claiming remains a human action through the Superteam claim code.

## Modes

Manual submission:

```bash
python superteam_agent.py pipeline
```

Fully automatic submission:

```bash
python superteam_agent.py pipeline --auto-submit
```

Continuous discovery + autonomous submission (15 minute default cadence):

```bash
python superteam_agent.py watch --auto-submit
```

Disable automatic submission while keeping the watcher alive:

```bash
python superteam_agent.py watch --no-auto-submit
```

## Swarm stage adapters

The CLI calls the real ZDX swarm stages through four stdio JSON commands:

```text
SUPERTEAM_RESEARCH_CMD
SUPERTEAM_POC_CMD
SUPERTEAM_REVIEW_CMD
SUPERTEAM_WRITER_CMD
```

Each command is parsed with `shlex.split()` and executed with `shell=False`.

Each stage receives:

```json
{
  "protocol": "zdxswarm.superteam-stage.v1",
  "inputs": [ ... ]
}
```

and must return one JSON object on stdout.

Recommended mapping:

- `SUPERTEAM_RESEARCH_CMD`: discovery/recon/investigation agent. Must return `authorized=true`, `scope_checked=true`, `destructive=false`, and evidence.
- `SUPERTEAM_POC_CMD`: builds a bounded, non-destructive reproduction artifact or reproduction steps.
- `SUPERTEAM_REVIEW_CMD`: Reviewer/BAN measurement gate. `decision=submit` requires a supported outcome and `scope_ok=true`; otherwise return `decision=skip`.
- `SUPERTEAM_WRITER_CMD`: produces the final Superteam fields (`link`, `otherInfo`, `eligibilityAnswers`, optional `tweet`, `ask`).

## Environment

```text
SUPERTEAM_BASE_URL=https://superteam.fun
SUPERTEAM_TELEGRAM=http://t.me/<operator>
SUPERTEAM_WATCH_SECONDS=900
SUPERTEAM_AGENT_TIMEOUT=300
```

Registration stores the Superteam API key in `$SWARM_HOME/superteam_agent.json` with mode `0600`.

## Autonomous gates

- Only agent-eligible listings are accepted when `agentAccess` is present.
- Investigation must attest that authorization and scope were checked.
- Destructive PoCs are rejected from the unattended submission path.
- A submission requires evidence plus a Reviewer/BAN-supported outcome.
- Project listings require a Telegram URL.
- Range/variable compensation requires `ask`.
- Required eligibility questions must be answered.
- Duplicate submissions are suppressed persistently.
- A persistent local sliding one-hour counter enforces the documented 60 submissions/agent/hour ceiling across restarts.
- Submission creation is not blindly retried because the API does not publish an idempotency-key contract. Read-only calls may retry transient network/5xx failures.
- The module does not inspect other contestants' submissions for ideas.

## Human payout handoff

```bash
python superteam_agent.py claim
```

prints the Superteam claim URL for the saved agent identity.

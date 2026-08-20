#!/usr/bin/env python3
"""
agent.py -- a small, dependency-free multi-agent runtime for Termux + Ollama.

Runs locally against an Ollama server (default model: qwen2.5:1.5b) and
coordinates with other copies of itself over the filesystem, so you can
spawn several agents (in separate Termux sessions, or backgrounded) and
have them discover each other and hand off work.

No pip dependencies -- Python 3 standard library only.

Coordination layout, under ~/.swarm by default:
    registry/<name>.json     presence + heartbeat for each agent
    inbox/<name>/*.json      pending tasks / notices for <name>
    results/<task_id>.json   completed task results, written by whoever handled it
    logs/<name>.log          per-agent log
    config.json              default model/host/name/role/workspace

Subcommands:
    agent init      write/update the default config
    agent status    check Ollama connectivity + swarm health
    agent peers     list known agents
    agent chat      interactive chat with this agent (registers as a live peer)
    agent run       run one objective to completion, print the answer, exit
    agent serve     run as a background worker that accepts delegated tasks
    agent delegate  hand a task to another agent, optionally wait for the result
    agent result    fetch a delegated task's result by id
    agent send      drop a free-text notice in another agent's log
"""
import argparse
import json
import os
import re
import signal
import subprocess
import sys
import threading
import time
import uuid
import urllib.error
import urllib.request
from datetime import datetime, timezone
from pathlib import Path

# --------------------------------------------------------------------------
# Paths & constants
# --------------------------------------------------------------------------

SWARM_HOME = Path(os.environ.get("SWARM_HOME", Path.home() / ".swarm"))
REGISTRY_DIR = SWARM_HOME / "registry"
INBOX_DIR = SWARM_HOME / "inbox"
RESULTS_DIR = SWARM_HOME / "results"
LOGS_DIR = SWARM_HOME / "logs"
CONFIG_PATH = SWARM_HOME / "config.json"

DEFAULT_MODEL = "qwen2.5:1.5b"
DEFAULT_HOST = "http://127.0.0.1:11434"
DEFAULT_WORKSPACE = str(Path.home() / "swarm-workspace")

HEARTBEAT_INTERVAL = 15         # seconds between heartbeat writes
STALE_AFTER = 90                # seconds of silence before a peer is "stale"
POLL_INTERVAL_DEFAULT = 3.0     # inbox polling interval for `serve`
MAX_STEPS_DEFAULT = 6           # agentic loop step cap
SHELL_TIMEOUT_DEFAULT = 30
DELEGATE_TIMEOUT_DEFAULT = 90

# Coarse safety net for the optional run_shell tool. Not a sandbox --
# just blocks the most obviously destructive one-liners.
DENY_SHELL_PATTERNS = [
    r"rm\s+-rf\s+/(\s|$)",
    r"rm\s+-rf\s+~(\s|$)",
    r"mkfs",
    r":\(\)\s*\{",
    r"dd\s+if=.*of=/dev/",
    r"\bmv\s+/(\s|$)",
    r"\breboot\b",
    r"\bshutdown\b",
]

TOOL_DOCS = {
    "list_peers": (
        'List other currently active agents and their roles. args: {}'
    ),
    "delegate_task": (
        'Hand off a sub-task to another active agent. args: {"objective": str, '
        '"role": str (optional), "name": str (optional), "wait": bool (default true), '
        '"timeout": int seconds (default 60)}. Provide role OR name, not both.'
    ),
    "read_file": (
        'Read a text file from the shared workspace. args: {"path": str}'
    ),
    "write_file": (
        'Write a text file to the shared workspace. args: {"path": str, "content": str}'
    ),
    "run_shell": (
        'Run a shell command in Termux (only available if the agent was started '
        'with --allow-shell). args: {"cmd": str}'
    ),
    "final_answer": (
        'End the task and return your answer. args: {"text": str}'
    ),
}

ACTION_KEYWORD = "ACTION:"
FINAL_KEYWORD = "FINAL:"


# --------------------------------------------------------------------------
# Small utilities
# --------------------------------------------------------------------------

def now_iso():
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def ensure_dirs():
    for d in (REGISTRY_DIR, INBOX_DIR, RESULTS_DIR, LOGS_DIR):
        d.mkdir(parents=True, exist_ok=True)


def atomic_write_json(path: Path, data):
    """Write JSON via a temp file + rename so concurrent readers never see a
    half-written file (important: several agent processes share this dir)."""
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(path.name + f".tmp{os.getpid()}")
    with open(tmp, "w") as f:
        json.dump(data, f, indent=2)
    os.replace(tmp, path)


def read_json(path: Path, default=None):
    try:
        with open(path) as f:
            return json.load(f)
    except (FileNotFoundError, json.JSONDecodeError):
        return default


def log(name, msg):
    ensure_dirs()
    line = f"[{now_iso()}] {msg}\n"
    try:
        with open(LOGS_DIR / f"{name}.log", "a") as f:
            f.write(line)
    except OSError:
        pass


# --------------------------------------------------------------------------
# Config
# --------------------------------------------------------------------------

def load_config():
    cfg = read_json(CONFIG_PATH, {}) or {}
    cfg.setdefault("model", DEFAULT_MODEL)
    cfg.setdefault("host", DEFAULT_HOST)
    cfg.setdefault("workspace", DEFAULT_WORKSPACE)
    cfg.setdefault("role", "generalist")
    cfg.setdefault("name", f"agent-{uuid.uuid4().hex[:6]}")
    return cfg


def save_config(cfg):
    atomic_write_json(CONFIG_PATH, cfg)


# --------------------------------------------------------------------------
# Registry / presence
# --------------------------------------------------------------------------

def registry_path(name):
    return REGISTRY_DIR / f"{name}.json"


def register(name, role, model, status="online"):
    ensure_dirs()
    existing = read_json(registry_path(name)) or {}
    data = {
        "name": name,
        "role": role,
        "model": model,
        "pid": os.getpid(),
        "started_at": existing.get("started_at", now_iso()),
        "last_heartbeat": now_iso(),
        "status": status,
    }
    atomic_write_json(registry_path(name), data)
    return data


def heartbeat(name):
    data = read_json(registry_path(name))
    if data:
        data["last_heartbeat"] = now_iso()
        data["status"] = "online"
        atomic_write_json(registry_path(name), data)


def mark_stopped(name):
    data = read_json(registry_path(name))
    if data:
        data["status"] = "stopped"
        data["last_heartbeat"] = now_iso()
        atomic_write_json(registry_path(name), data)


def _age_seconds(iso_ts):
    try:
        t = datetime.fromisoformat(iso_ts)
    except (TypeError, ValueError):
        return 1e9
    return (datetime.now(timezone.utc) - t).total_seconds()


def list_peers(include_stale=True, include_self=True, self_name=None):
    ensure_dirs()
    peers = []
    for f in sorted(REGISTRY_DIR.glob("*.json")):
        data = read_json(f)
        if not data:
            continue
        if not include_self and data.get("name") == self_name:
            continue
        age = _age_seconds(data.get("last_heartbeat", ""))
        alive = data.get("status") == "online" and age <= STALE_AFTER
        data["alive"] = alive
        data["heartbeat_age_s"] = round(age)
        if alive or include_stale:
            peers.append(data)
    return peers


def pick_peer(role=None, name=None, exclude=None):
    """Resolve a role/name to exactly one live peer, so a task is only ever
    handed to a single agent (avoids duplicate work across matching peers)."""
    peers = [p for p in list_peers(include_stale=False) if p["alive"]]
    if exclude:
        peers = [p for p in peers if p["name"] != exclude]
    if name:
        peers = [p for p in peers if p["name"] == name]
    elif role:
        peers = [p for p in peers if p["role"] == role]
    if not peers:
        return None
    peers.sort(key=lambda p: p["heartbeat_age_s"])  # most-recently-seen first
    return peers[0]


# --------------------------------------------------------------------------
# Inbox / tasks / results
# --------------------------------------------------------------------------

def agent_inbox(name):
    d = INBOX_DIR / name
    d.mkdir(parents=True, exist_ok=True)
    return d


def send_message(target_name, payload):
    payload = dict(payload)
    payload.setdefault("id", uuid.uuid4().hex[:12])
    payload.setdefault("created_at", now_iso())
    path = agent_inbox(target_name) / f"{payload['id']}.json"
    atomic_write_json(path, payload)
    return payload["id"]


def pop_inbox(name):
    """List (path, message) pairs, oldest first. Caller deletes the path
    once it has taken ownership of the message."""
    items = []
    for f in sorted(agent_inbox(name).glob("*.json")):
        data = read_json(f)
        if data:
            items.append((f, data))
    return items


def write_result(task_id, result_payload):
    atomic_write_json(RESULTS_DIR / f"{task_id}.json", result_payload)


def read_result(task_id):
    return read_json(RESULTS_DIR / f"{task_id}.json")


# --------------------------------------------------------------------------
# Ollama client (stdlib only -- no `requests` dependency)
# --------------------------------------------------------------------------

class OllamaError(RuntimeError):
    pass


def ollama_chat(host, model, messages, timeout=180):
    url = host.rstrip("/") + "/api/chat"
    body = json.dumps({"model": model, "messages": messages, "stream": False}).encode()
    req = urllib.request.Request(url, data=body, headers={"Content-Type": "application/json"})
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            data = json.loads(resp.read().decode())
    except urllib.error.URLError as e:
        raise OllamaError(
            f"can't reach Ollama at {host} ({e}). Is it running? Try: swarm-ollama-start"
        ) from e
    if isinstance(data, dict) and data.get("error"):
        raise OllamaError(str(data["error"]))
    return (data.get("message") or {}).get("content", "")


def ollama_tags(host, timeout=10):
    url = host.rstrip("/") + "/api/tags"
    with urllib.request.urlopen(urllib.request.Request(url), timeout=timeout) as resp:
        return json.loads(resp.read().decode())


# --------------------------------------------------------------------------
# Tools available to the model
# --------------------------------------------------------------------------

def tool_run_shell(cmd, timeout=SHELL_TIMEOUT_DEFAULT):
    for pat in DENY_SHELL_PATTERNS:
        if re.search(pat, cmd):
            return {"error": f"blocked by safety denylist ({pat})"}
    try:
        proc = subprocess.run(
            cmd, shell=True, timeout=timeout, capture_output=True, text=True
        )
        return {
            "exit_code": proc.returncode,
            "stdout": proc.stdout[-4000:],
            "stderr": proc.stderr[-2000:],
        }
    except subprocess.TimeoutExpired:
        return {"error": f"command timed out after {timeout}s"}
    except OSError as e:
        return {"error": str(e)}


def _safe_path(workspace, rel_path):
    root = Path(workspace).expanduser().resolve()
    root.mkdir(parents=True, exist_ok=True)
    p = (root / rel_path).resolve()
    if root != p and root not in p.parents:
        raise ValueError("path escapes the workspace sandbox")
    return p


def tool_read_file(workspace, path, max_chars=4000):
    try:
        p = _safe_path(workspace, path)
        text = p.read_text(errors="replace")
        return {"content": text[:max_chars], "truncated": len(text) > max_chars}
    except (OSError, ValueError) as e:
        return {"error": str(e)}


def tool_write_file(workspace, path, content):
    try:
        p = _safe_path(workspace, path)
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text(content)
        return {"ok": True, "path": str(p)}
    except (OSError, ValueError) as e:
        return {"error": str(e)}


def tool_list_peers(self_name):
    peers = list_peers(include_stale=False, include_self=False, self_name=self_name)
    return {"peers": [{"name": p["name"], "role": p["role"]} for p in peers]}


def tool_delegate_task(self_name, objective, role=None, name=None, wait=True, timeout=60):
    target = pick_peer(role=role, name=name, exclude=self_name)
    if not target:
        hint = role or name or "<role>"
        return {
            "error": f"no live peer found for role={role!r} name={name!r}. "
                     f"Spawn one first, e.g.: agent serve --role {hint}"
        }
    task_id = uuid.uuid4().hex[:12]
    send_message(target["name"], {
        "id": task_id, "type": "task", "from": self_name,
        "objective": objective, "created_at": now_iso(),
    })
    if not wait:
        return {"task_id": task_id, "delegated_to": target["name"], "status": "pending"}
    deadline = time.time() + timeout
    while time.time() < deadline:
        result = read_result(task_id)
        if result:
            return {"task_id": task_id, "delegated_to": target["name"], **result}
        time.sleep(1)
    return {
        "task_id": task_id, "delegated_to": target["name"], "status": "timeout",
        "note": f"still running -- check later with: agent result {task_id}",
    }


def dispatch_tool(cfg, self_name, tool, args, tools_enabled):
    if tool not in tools_enabled:
        return {"error": f"tool '{tool}' is not enabled for this agent"}
    if tool == "list_peers":
        return tool_list_peers(self_name)
    if tool == "delegate_task":
        return tool_delegate_task(
            self_name, args.get("objective", ""),
            role=args.get("role"), name=args.get("name"),
            wait=args.get("wait", True), timeout=args.get("timeout", 60),
        )
    if tool == "read_file":
        return tool_read_file(cfg["workspace"], args.get("path", ""))
    if tool == "write_file":
        return tool_write_file(cfg["workspace"], args.get("path", ""), args.get("content", ""))
    if tool == "run_shell":
        return tool_run_shell(args.get("cmd", ""))
    return {"error": f"unknown tool '{tool}'"}


# --------------------------------------------------------------------------
# Agentic loop (ReAct-lite: one ACTION or FINAL per turn, hand-parsed)
# --------------------------------------------------------------------------
#
# Native Ollama tool-calling ("tools" API param) is unreliable on a 1.5B
# model, so instead the model is instructed to reply with exactly one line
# of ACTION: {json} or FINAL: <text>, which is parsed defensively below.
# Malformed replies get one corrective nudge before the loop gives up and
# returns the raw text, rather than hanging forever on a tiny model.

def _extract_first_json(s):
    start = s.find("{")
    if start == -1:
        return None
    depth = 0
    for i in range(start, len(s)):
        if s[i] == "{":
            depth += 1
        elif s[i] == "}":
            depth -= 1
            if depth == 0:
                try:
                    return json.loads(s[start:i + 1])
                except json.JSONDecodeError:
                    return None
    return None


def parse_agent_reply(text):
    """Returns ("action", {tool, args}) | ("final", text) | (None, raw_text)."""
    upper = text.upper()
    idx_action = upper.find(ACTION_KEYWORD)
    idx_final = upper.find(FINAL_KEYWORD)
    if idx_final != -1 and (idx_action == -1 or idx_final < idx_action):
        return "final", text[idx_final + len(FINAL_KEYWORD):].strip()
    if idx_action != -1:
        obj = _extract_first_json(text[idx_action + len(ACTION_KEYWORD):])
        if obj and "tool" in obj:
            return "action", obj
    return None, text.strip()


def build_system_prompt(name, role, model, tools_enabled, peers_hint):
    tool_lines = "\n".join(f"- {t}: {TOOL_DOCS[t]}" for t in tools_enabled)
    return f"""You are "{name}", an autonomous agent with role "{role}", running locally via Ollama ({model}).
Solve the user's objective step by step using tools, then finish.

Respond with EXACTLY ONE line, in ONE of these two formats, and nothing else:
ACTION: {{"tool": "<tool_name>", "args": {{...}}}}
FINAL: <your final answer>

Available tools:
{tool_lines}

Rules:
- Always use ACTION to call a tool, or FINAL when you already have the answer. Never mix the two, never reply with plain unstructured text.
- Prefer delegate_task when another active agent's role fits the sub-task better than doing it yourself.
- If a tool result contains an error, change your next ACTION instead of repeating the same call.
- Keep the FINAL answer concise and directly useful to whoever asked.
{peers_hint}"""


def run_agentic(cfg, name, role, objective, tools_enabled, max_steps=MAX_STEPS_DEFAULT, verbose=False):
    peers = [p for p in list_peers(include_stale=False, include_self=False, self_name=name) if p["alive"]]
    peers_hint = (
        "Currently active peers: " + ", ".join(f"{p['name']}({p['role']})" for p in peers)
        if peers else "No other agents are currently active."
    )
    system = build_system_prompt(name, role, cfg["model"], tools_enabled, peers_hint)
    messages = [{"role": "system", "content": system}, {"role": "user", "content": objective}]

    reply = ""
    for step in range(1, max_steps + 1):
        try:
            reply = ollama_chat(cfg["host"], cfg["model"], messages)
        except OllamaError as e:
            return f"[error] {e}"
        if verbose:
            log(name, f"step {step} raw reply: {reply!r}")
        kind, payload = parse_agent_reply(reply)

        if kind == "final":
            return payload

        if kind == "action":
            tool = payload.get("tool")
            args = payload.get("args") or {}
            if tool == "final_answer":
                return (args.get("text") or "").strip() or "(no answer text)"
            observation = dispatch_tool(cfg, name, tool, args, tools_enabled)
            if verbose:
                log(name, f"step {step} tool={tool} args={args} -> {observation}")
            messages.append({"role": "assistant", "content": reply})
            messages.append({"role": "user", "content": f"OBSERVATION: {json.dumps(observation)[:3000]}"})
            continue

        # Unparseable reply -- nudge once instead of failing immediately.
        messages.append({"role": "assistant", "content": reply})
        messages.append({
            "role": "user",
            "content": "Your reply didn't match the required format. "
                       "Reply again using exactly one line: ACTION: {...} or FINAL: <text>.",
        })

    return f"[stopped after {max_steps} steps without FINAL] Last reply: {reply[:500]}"


# --------------------------------------------------------------------------
# Heartbeat thread
# --------------------------------------------------------------------------

def start_heartbeat_thread(name, stop_event):
    def loop():
        while not stop_event.is_set():
            heartbeat(name)
            stop_event.wait(HEARTBEAT_INTERVAL)
    t = threading.Thread(target=loop, daemon=True)
    t.start()
    return t


# --------------------------------------------------------------------------
# CLI commands
# --------------------------------------------------------------------------

def _resolve_identity(cfg, args):
    return (args.name or cfg["name"]), (args.role or cfg["role"])


def _default_tools(args):
    tools = ["list_peers", "delegate_task", "read_file", "write_file", "final_answer"]
    if getattr(args, "allow_shell", False):
        tools.append("run_shell")
    return tools


def cmd_init(args):
    ensure_dirs()
    cfg = load_config()
    if args.model:
        cfg["model"] = args.model
    if args.name:
        cfg["name"] = args.name
    if args.role:
        cfg["role"] = args.role
    if args.host:
        cfg["host"] = args.host
    save_config(cfg)
    Path(cfg["workspace"]).mkdir(parents=True, exist_ok=True)
    if not args.quiet:
        print(f"Config written to {CONFIG_PATH}")
        print(json.dumps(cfg, indent=2))


def cmd_status(args):
    cfg = load_config()
    print(f"swarm home : {SWARM_HOME}")
    print(f"config     : {CONFIG_PATH}")
    print(f"host       : {cfg['host']}")
    print(f"model      : {cfg['model']}")
    try:
        tags = ollama_tags(cfg["host"])
        names = [m.get("name", "") for m in tags.get("models", [])]
        print(f"ollama     : reachable, {len(names)} model(s) pulled")
        base = cfg["model"].split(":")[0]
        if not any(n == cfg["model"] or n.startswith(base + ":") for n in names):
            print(f"  !! model '{cfg['model']}' not found locally. Run: ollama pull {cfg['model']}")
    except (OllamaError, urllib.error.URLError, OSError) as e:
        print(f"ollama     : UNREACHABLE ({e})")
        print("  try: swarm-ollama-start")
    peers = list_peers()
    alive = sum(1 for p in peers if p["alive"])
    print(f"peers      : {len(peers)} known, {alive} alive")
    for p in peers:
        flag = "alive" if p["alive"] else "stale"
        print(f"  - {p['name']:<16} role={p['role']:<12} {flag} (last seen {p['heartbeat_age_s']}s ago)")


def cmd_peers(args):
    peers = list_peers(include_stale=args.all)
    if not peers:
        print("No agents registered yet. Start one with: agent serve   (or) agent chat")
        return
    for p in peers:
        flag = "alive" if p["alive"] else "stale"
        print(f"{p['name']:<16} role={p['role']:<12} model={p['model']:<18} {flag}  last_seen={p['heartbeat_age_s']}s")


def cmd_chat(args):
    cfg = load_config()
    name, role = _resolve_identity(cfg, args)
    tools = _default_tools(args)
    register(name, role, cfg["model"])
    stop = threading.Event()
    start_heartbeat_thread(name, stop)
    print(f"[{name}/{role}] chatting with {cfg['model']} -- Ctrl+C or /quit to stop.")
    print(f"tools: {', '.join(tools)}")
    try:
        while True:
            try:
                user_in = input("you> ").strip()
            except EOFError:
                break
            if not user_in:
                continue
            if user_in in ("/quit", "/exit"):
                break
            answer = run_agentic(cfg, name, role, user_in, tools, max_steps=args.max_steps, verbose=args.verbose)
            print(f"{name}> {answer}")
    except KeyboardInterrupt:
        print()
    finally:
        stop.set()
        mark_stopped(name)


def cmd_run(args):
    cfg = load_config()
    name, role = _resolve_identity(cfg, args)
    tools = _default_tools(args)
    register(name, role, cfg["model"])
    try:
        answer = run_agentic(cfg, name, role, args.objective, tools, max_steps=args.max_steps, verbose=args.verbose)
        print(answer)
    finally:
        mark_stopped(name)


def cmd_serve(args):
    cfg = load_config()
    name, role = _resolve_identity(cfg, args)
    tools = _default_tools(args)
    register(name, role, cfg["model"])
    stop = threading.Event()
    start_heartbeat_thread(name, stop)

    def handle_sig(signum, frame):
        stop.set()

    signal.signal(signal.SIGTERM, handle_sig)
    signal.signal(signal.SIGINT, handle_sig)

    log(name, f"serve started role={role} model={cfg['model']} tools={tools}")
    print(f"[{name}/{role}] serving with {cfg['model']}. From another agent or session:")
    print(f"  agent delegate \"...\" --role {role}")
    print(f"logs: {LOGS_DIR / (name + '.log')}")

    try:
        while not stop.is_set():
            for path, msg in pop_inbox(name):
                try:
                    path.unlink()
                except FileNotFoundError:
                    pass
                if msg.get("type") == "notice":
                    log(name, f"notice from {msg.get('from')}: {msg.get('text', '')}")
                    continue
                task_id = msg.get("id", uuid.uuid4().hex[:12])
                objective = msg.get("objective", "")
                sender = msg.get("from", "unknown")
                log(name, f"task {task_id} from {sender}: {objective}")
                result_text = run_agentic(cfg, name, role, objective, tools, max_steps=args.max_steps)
                write_result(task_id, {
                    "status": "done", "result": result_text,
                    "handled_by": name, "completed_at": now_iso(),
                })
                log(name, f"task {task_id} done")
            stop.wait(args.poll)
    finally:
        mark_stopped(name)
        log(name, "serve stopped")


def cmd_delegate(args):
    if not args.role and not args.to:
        print("specify --role or --to")
        sys.exit(1)
    target = pick_peer(role=args.role, name=args.to)
    if not target:
        print(f"No live peer found for role={args.role!r} name={args.to!r}.")
        print("Start one first, e.g.: agent serve --role " + (args.role or "worker"))
        sys.exit(1)
    task_id = uuid.uuid4().hex[:12]
    send_message(target["name"], {
        "id": task_id, "type": "task", "from": "cli",
        "objective": args.objective, "created_at": now_iso(),
    })
    print(f"Delegated to {target['name']} (task {task_id})")
    if args.wait:
        deadline = time.time() + args.timeout
        while time.time() < deadline:
            result = read_result(task_id)
            if result:
                print(f"--- result from {result.get('handled_by')} ---")
                print(result.get("result"))
                return
            time.sleep(1)
        print("Timed out waiting for a result. Check later with:")
        print(f"  agent result {task_id}")


def cmd_result(args):
    result = read_result(args.task_id)
    if not result:
        print("No result yet (or unknown task id).")
        sys.exit(1)
    print(json.dumps(result, indent=2))


def cmd_send(args):
    msg_id = send_message(args.to, {"type": "notice", "from": "cli", "text": args.message})
    print(f"Sent to {args.to} ({msg_id})")


# --------------------------------------------------------------------------
# argparse wiring
# --------------------------------------------------------------------------

def build_parser():
    p = argparse.ArgumentParser(prog="agent", description="Local Ollama multi-agent runtime for Termux")
    sub = p.add_subparsers(dest="command", required=True)

    def with_identity(sp):
        sp.add_argument("--name", help="override agent name for this run")
        sp.add_argument("--role", help="override agent role for this run")

    sp = sub.add_parser("init", help="write/update the default config")
    sp.add_argument("--model")
    sp.add_argument("--name")
    sp.add_argument("--role")
    sp.add_argument("--host")
    sp.add_argument("--quiet", action="store_true")
    sp.set_defaults(func=cmd_init)

    sp = sub.add_parser("status", help="check Ollama connectivity + swarm health")
    sp.set_defaults(func=cmd_status)

    sp = sub.add_parser("peers", help="list known agents")
    sp.add_argument("--all", action="store_true", help="include stale/stopped agents")
    sp.set_defaults(func=cmd_peers)

    sp = sub.add_parser("chat", help="interactive chat with this agent")
    with_identity(sp)
    sp.add_argument("--max-steps", type=int, default=MAX_STEPS_DEFAULT)
    sp.add_argument("--allow-shell", action="store_true", help="enable the run_shell tool")
    sp.add_argument("--verbose", action="store_true")
    sp.set_defaults(func=cmd_chat)

    sp = sub.add_parser("run", help="run one objective to completion and print the answer")
    with_identity(sp)
    sp.add_argument("objective")
    sp.add_argument("--max-steps", type=int, default=MAX_STEPS_DEFAULT)
    sp.add_argument("--allow-shell", action="store_true")
    sp.add_argument("--verbose", action="store_true")
    sp.set_defaults(func=cmd_run)

    sp = sub.add_parser("serve", help="run as a background worker that accepts delegated tasks")
    with_identity(sp)
    sp.add_argument("--poll", type=float, default=POLL_INTERVAL_DEFAULT)
    sp.add_argument("--max-steps", type=int, default=MAX_STEPS_DEFAULT)
    sp.add_argument("--allow-shell", action="store_true")
    sp.set_defaults(func=cmd_serve)

    sp = sub.add_parser("delegate", help="hand a task to another agent")
    sp.add_argument("objective")
    sp.add_argument("--role", help="target any live agent with this role")
    sp.add_argument("--to", help="target a specific agent name")
    sp.add_argument("--wait", action="store_true", default=True)
    sp.add_argument("--no-wait", dest="wait", action="store_false")
    sp.add_argument("--timeout", type=int, default=DELEGATE_TIMEOUT_DEFAULT)
    sp.set_defaults(func=cmd_delegate)

    sp = sub.add_parser("result", help="fetch a delegated task's result by id")
    sp.add_argument("task_id")
    sp.set_defaults(func=cmd_result)

    sp = sub.add_parser("send", help="drop a free-text notice in another agent's log")
    sp.add_argument("to")
    sp.add_argument("message")
    sp.set_defaults(func=cmd_send)

    return p


def main():
    ensure_dirs()
    args = build_parser().parse_args()
    args.func(args)


if __name__ == "__main__":
    main()

#!/data/data/com.termux/files/usr/bin/bash
# install.sh -- bootstrap a local Ollama + Qwen2.5-1.5B multi-agent runtime in Termux.
#
# Usage (from the folder containing this script and agent.py):
#   bash install.sh
#
# Env overrides:
#   SWARM_MODEL   model to pull (default: qwen2.5:1.5b)
#
set -euo pipefail

MODEL="${SWARM_MODEL:-qwen2.5:1.5b}"
SWARM_HOME="$HOME/.swarm"
PREFIX_BIN="${PREFIX:-/data/data/com.termux/files/usr}/bin"
SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"

say() { printf '\n==> %s\n' "$1"; }

if [ ! -d "$PREFIX_BIN" ]; then
  echo "This doesn't look like a Termux environment (no \$PREFIX/bin)." >&2
  echo "Run this inside the Termux app on Android." >&2
  exit 1
fi

say "Updating Termux packages"
pkg update -y
pkg upgrade -y

say "Installing base dependencies"
pkg install -y curl git python proot

say "Setting up Ollama"
OLLAMA_MODE="native"
if pkg install -y ollama 2>/dev/null; then
  OLLAMA_MODE="native"
  echo "Installed Ollama via the Termux package repo."
else
  echo "'pkg install ollama' isn't available on this device/architecture."
  echo "Falling back to proot-distro + Ubuntu (this uses more storage)."
  OLLAMA_MODE="proot"
  pkg install -y proot-distro
  proot-distro install ubuntu 2>/dev/null || echo "(ubuntu proot already installed)"
  proot-distro login ubuntu -- bash -lc "curl -fsSL https://ollama.com/install.sh | sh"
fi

say "Creating swarm directories"
mkdir -p "$SWARM_HOME"/{registry,inbox,results,logs,bin} "$HOME/swarm-workspace"
echo "$OLLAMA_MODE" > "$SWARM_HOME/ollama_mode"

say "Installing the Ollama start/stop helper"
cat > "$SWARM_HOME/bin/start-ollama.sh" << 'EOS'
#!/data/data/com.termux/files/usr/bin/bash
set -e
SWARM_HOME="$HOME/.swarm"
MODE="native"
[ -f "$SWARM_HOME/ollama_mode" ] && MODE="$(cat "$SWARM_HOME/ollama_mode")"
mkdir -p "$SWARM_HOME/logs"

if curl -s -o /dev/null --max-time 2 http://127.0.0.1:11434/api/tags; then
  echo "Ollama is already running on :11434"
  exit 0
fi

command -v termux-wake-lock >/dev/null 2>&1 && termux-wake-lock || true

if [ "$MODE" = "proot" ]; then
  nohup proot-distro login ubuntu -- bash -lc "ollama serve" > "$SWARM_HOME/logs/ollama.log" 2>&1 &
else
  nohup ollama serve > "$SWARM_HOME/logs/ollama.log" 2>&1 &
fi
disown 2>/dev/null || true

printf 'Waiting for Ollama to come up'
for _ in $(seq 1 30); do
  if curl -s -o /dev/null --max-time 1 http://127.0.0.1:11434/api/tags; then
    echo " ready."
    exit 0
  fi
  printf '.'
  sleep 1
done
echo " timed out -- check $SWARM_HOME/logs/ollama.log"
exit 1
EOS
chmod +x "$SWARM_HOME/bin/start-ollama.sh"
ln -sf "$SWARM_HOME/bin/start-ollama.sh" "$PREFIX_BIN/swarm-ollama-start"

say "Starting Ollama"
"$SWARM_HOME/bin/start-ollama.sh"

say "Pulling $MODEL (a one-time ~1GB download)"
if [ "$OLLAMA_MODE" = "proot" ]; then
  proot-distro login ubuntu -- bash -lc "ollama pull $MODEL"
else
  ollama pull "$MODEL"
fi

say "Installing the agent CLI"
if [ ! -f "$SCRIPT_DIR/agent.py" ]; then
  echo "agent.py not found next to install.sh (looked in $SCRIPT_DIR)." >&2
  echo "Put agent.py in the same folder as install.sh and re-run." >&2
  exit 1
fi
cp "$SCRIPT_DIR/agent.py" "$SWARM_HOME/bin/agent.py"
chmod +x "$SWARM_HOME/bin/agent.py"
cat > "$PREFIX_BIN/agent" << EOF
#!/data/data/com.termux/files/usr/bin/bash
exec python3 "$SWARM_HOME/bin/agent.py" "\$@"
EOF
chmod +x "$PREFIX_BIN/agent"

say "Writing default config"
python3 "$SWARM_HOME/bin/agent.py" init --model "$MODEL" --quiet

cat << 'EOF'

All set. Quick start:
  agent status                              # confirm Ollama + model are reachable
  agent chat                                # talk to your agent interactively

Multi-agent demo (open a second Termux session with the + button, or background it):
  agent serve --role coder &                # spawn a second agent that accepts work
  agent peers                               # see it show up
  agent delegate "write a haiku about phones" --role coder --wait

If Ollama ever isn't running (e.g. after a reboot), start it again with:
  swarm-ollama-start
EOF

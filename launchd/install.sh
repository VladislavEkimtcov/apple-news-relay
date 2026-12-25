#!/bin/bash
# Runs Apple News Relay as a launchd agent (a daemon for the current user): starts now and at
# login, restarts if it stops. It runs this checkout, so after a code change --restart picks it up.
# Arguments after --persistent are passed to `apple-news-relay serve`.
#   ./launchd/install.sh --persistent                     localhost only
#   ./launchd/install.sh --persistent --host 0.0.0.0 --allow 127.0.0.1,192.168.1.0/24
#   ./launchd/install.sh --restart                        relaunch it (same arguments)
#   ./launchd/install.sh --status                         is it running, since when
#   ./launchd/install.sh --undo                           remove
# The first run asks macOS for Full Disk Access / Accessibility for python3: approve them.
set -euo pipefail
cd "$(dirname "${BASH_SOURCE[0]}")/.."

LABEL=io.github.vladislavekimtcov.apple-news-relay
PLIST=$HOME/Library/LaunchAgents/$LABEL.plist
DOMAIN=gui/$(id -u)
PYTHON=${PYTHON:-/usr/bin/python3}
# /usr/bin/python3 is an xcode-select hardlink shim shared with git and other tools, and its
# bin/python3.9 trampoline re-execs Python.app/Contents/MacOS/Python; macOS TCC attributes the
# launched agent to the initial binary (even another hardlink like /usr/bin/git) and denies
# Accessibility (-1719). Resolve to the real Python.app binary unless a custom binary is set.
if [[ $PYTHON == /usr/bin/python3 ]]; then
  PYTHON=$("$PYTHON" -c 'import os, subprocess; print(os.path.realpath(subprocess.check_output(["ps", "-o", "comm=", "-p", str(os.getpid())], text=True).strip()))')
fi
LOG=$HOME/Library/Logs/apple-news-relay.log
CLI_BIN_DIR=${CLI_BIN_DIR:-$HOME/.local/bin}
CLI_BIN=$CLI_BIN_DIR/broadrelay

install_cli() {
  mkdir -p "$CLI_BIN_DIR"
  cat >"$CLI_BIN" <<CLI
#!/bin/sh
# managed by apple-news-relay/launchd/install.sh
PYTHONPATH="$PWD" exec "$PYTHON" -m apple_news_relay.broadrelay "\$@"
CLI
  chmod 755 "$CLI_BIN"
}

remove_cli() {
  if [[ -f $CLI_BIN ]] && grep -q "managed by apple-news-relay/launchd/install.sh" "$CLI_BIN" 2>/dev/null; then
    rm -f "$CLI_BIN"
  fi
}

status() {
  launchctl print "$DOMAIN/$LABEL" | grep -E '^\s*(state|pid|last exit code|runs) =' || true
}

case ${1:-} in
  --persistent) shift ;;
  --restart)
    [[ -f $PLIST ]] || { echo "not installed: run $0 --persistent first" >&2; exit 1; }
    install_cli
    launchctl kickstart -k "$DOMAIN/$LABEL"
    sleep 2
    status
    exit 0 ;;
  --status)
    status
    exit 0 ;;
  --cli)
    install_cli
    echo "installed $CLI_BIN"
    exit 0 ;;
  --undo)
    launchctl bootout "$DOMAIN/$LABEL" 2>/dev/null || true
    for _ in {1..15}; do
      launchctl print "$DOMAIN/$LABEL" >/dev/null 2>&1 || break
      sleep 0.2
    done
    rm -f "$PLIST"
    remove_cli
    echo "removed $LABEL"
    exit 0 ;;
  *)
    sed -n '2,10p' "$0" | sed 's/^# \{0,1\}//' >&2
    exit 2 ;;
esac

launchctl bootout "$DOMAIN/$LABEL" 2>/dev/null || true
for _ in {1..15}; do
  launchctl print "$DOMAIN/$LABEL" >/dev/null 2>&1 || break
  sleep 0.2
done

ARGS=""
for a in "$@"; do ARGS+="    <string>${a//&/&amp;}</string>"$'\n'; done
mkdir -p "$HOME/Library/LaunchAgents" "$HOME/Library/Logs"
cat >"$PLIST" <<PLIST
<?xml version="1.0" encoding="UTF-8"?>
<!DOCTYPE plist PUBLIC "-//Apple//DTD PLIST 1.0//EN" "http://www.apple.com/DTDs/PropertyList-1.0.dtd">
<plist version="1.0">
<dict>
  <key>Label</key><string>$LABEL</string>
  <key>ProgramArguments</key>
  <array>
    <string>$PYTHON</string>
    <string>-m</string>
    <string>apple_news_relay</string>
    <string>serve</string>
$ARGS  </array>
  <key>WorkingDirectory</key><string>$PWD</string>
  <key>EnvironmentVariables</key>
  <dict><key>PYTHONPATH</key><string>$PWD</string></dict>
  <key>RunAtLoad</key><true/>
  <key>KeepAlive</key><true/>
  <key>ThrottleInterval</key><integer>15</integer>
  <key>ProcessType</key><string>Standard</string>
  <key>StandardOutPath</key><string>$LOG</string>
  <key>StandardErrorPath</key><string>$LOG</string>
</dict>
</plist>
PLIST
plutil -lint "$PLIST" >/dev/null
install_cli
launchctl bootstrap "$DOMAIN" "$PLIST"
sleep 2
status
echo "installed $LABEL (log: $LOG; cli: $CLI_BIN; relaunch: $0 --restart)"

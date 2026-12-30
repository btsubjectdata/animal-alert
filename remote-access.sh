#!/bin/bash
# Remote access for the Animal Alert mini PC, so it can be reached from anywhere once it sits on someone
# else's network. Uses Tailscale: the box dials out, so the home router needs no port forwarding and no
# changes, and nothing is exposed to the internet.
#
# Usage:  sudo bash remote-access.sh [hostname]        (default hostname: birdbox)
#
# There are NO secrets in this file. Signing in happens in your browser (the script prints a link), or
# pass a one-time auth key in the environment for that single run:  sudo TS_AUTHKEY=tskey-... bash remote-access.sh
# Never save an auth key in this repo.
set -euo pipefail
NAME="${1:-birdbox}"
say() { echo; echo "== $*"; }
[ "$(id -u)" = 0 ] || { echo "Run with sudo."; exit 1; }
export DEBIAN_FRONTEND=noninteractive

say "SSH server (for access from your own network while setting up)"
apt-get install -y -qq openssh-server curl unattended-upgrades >/dev/null
systemctl enable -q --now ssh

say "Tailscale"
command -v tailscale >/dev/null || curl -fsSL https://tailscale.com/install.sh | sh
systemctl enable -q --now tailscaled
# --ssh lets you log in with "ssh <user>@$NAME" from your own devices on the tailnet, with no passwords or keys on this box
tailscale up --ssh --hostname "$NAME" ${TS_AUTHKEY:+--auth-key "$TS_AUTHKEY"}
tailscale set --auto-update 2>/dev/null || true

say "Stay awake, come back after a power cut, patch itself"
systemctl mask -q sleep.target suspend.target hibernate.target hybrid-sleep.target
systemctl enable -q --now unattended-upgrades 2>/dev/null || true

say "Done"
tailscale status --peers=false || true
cat <<EOT

This box is "$NAME" on your tailnet ($(tailscale ip -4 2>/dev/null | head -1)).

Two things only you can do, both important:
  1. Tailscale admin console -> Machines -> $NAME -> "..." -> Disable key expiry.
     Otherwise the box drops off the tailnet after about 180 days and someone has to visit it.
  2. BIOS/UEFI of the mini PC: set "Restore on AC power loss" (or "AC Back") to Power On,
     so it starts by itself after a power cut.

From home (with Tailscale on your computer):   ssh $(logname 2>/dev/null || echo youruser)@$NAME
To edit code remotely: VS Code -> "Remote - SSH" -> the same address.
EOT

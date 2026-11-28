#!/usr/bin/env bash
# servidor-casa · todo lo que hace falta en un Ubuntu Server 24.04 limpio
# (install.sh lo llama solo; se puede ejecutar aparte: sudo bash prerequisites.sh)
set -euo pipefail
[[ $EUID -eq 0 ]] || { echo "Ejecuta como root: sudo bash prerequisites.sh"; exit 1; }
export DEBIAN_FRONTEND=noninteractive

echo "── Paquetes del sistema"
apt-get update -qq
apt-get install -y -qq ca-certificates curl gnupg git rsync jq openssl sqlite3 rclone \
  python3 python3-yaml python3-argon2 unattended-upgrades debian-keyring debian-archive-keyring apt-transport-https >/dev/null
echo "✓ Básicos"

# Caddy (repositorio oficial)
if ! command -v caddy >/dev/null; then
  curl -1sLf 'https://dl.cloudsmith.io/public/caddy/stable/gpg.key' | gpg --dearmor --yes -o /usr/share/keyrings/caddy-stable-archive-keyring.gpg
  curl -1sLf 'https://dl.cloudsmith.io/public/caddy/stable/debian.deb.txt' -o /etc/apt/sources.list.d/caddy-stable.list
  chmod o+r /usr/share/keyrings/caddy-stable-archive-keyring.gpg /etc/apt/sources.list.d/caddy-stable.list
  apt-get update -qq
  apt-get install -y -qq caddy >/dev/null
fi
echo "✓ Caddy $(caddy version | awk '{print $1}')"

# Docker (para Authelia y Vaultwarden). Si ya hay uno (docker-ce), se respeta.
if ! command -v docker >/dev/null; then
  apt-get install -y -qq docker.io docker-compose-v2 >/dev/null
elif ! docker compose version >/dev/null 2>&1; then
  apt-get install -y -qq docker-compose-v2 >/dev/null || apt-get install -y -qq docker-compose-plugin >/dev/null
fi
systemctl enable --now docker >/dev/null 2>&1
echo "✓ Docker $(docker --version | awk '{print $3}' | tr -d ,) · $(docker compose version --short)"

# Cockpit sin recomendados (evita que entre NetworkManager en un servidor con netplan/networkd)
apt-get install -y -qq --no-install-recommends cockpit cockpit-ws cockpit-system cockpit-storaged >/dev/null
echo "✓ Cockpit"

# Tailscale
if ! command -v tailscale >/dev/null; then
  curl -fsSL https://tailscale.com/install.sh | sh >/dev/null
fi
echo "✓ Tailscale $(tailscale version | head -1)"

# Actualizaciones de seguridad automáticas
cat > /etc/apt/apt.conf.d/20auto-upgrades <<'EOF'
APT::Periodic::Update-Package-Lists "1";
APT::Periodic::Unattended-Upgrade "1";
EOF
echo "✓ Actualizaciones de seguridad automáticas"

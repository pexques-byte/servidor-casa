#!/usr/bin/env bash
# servidor-casa · todo lo que hace falta en un Ubuntu Server 24.04 limpio
# (install.sh lo llama solo; se puede ejecutar aparte: sudo bash prerequisites.sh)
#
# Solo toca apt si falta algo: al actualizar el kit (con todo instalado) no hace nada con apt.
# Si apt está ocupado (actualizaciones automáticas), espera hasta 10 minutos en vez de fallar.
set -euo pipefail
[[ $EUID -eq 0 ]] || { echo "Ejecuta como root: sudo bash prerequisites.sh"; exit 1; }
export DEBIAN_FRONTEND=noninteractive

APT=(apt-get -o DPkg::Lock::Timeout=600 -y -qq)

falta() {  # paquetes de la lista que no están instalados
  local p
  for p in "$@"; do
    dpkg-query -W -f='${Status}' "$p" 2>/dev/null | grep -q "install ok installed" || echo "$p"
  done
}

ACTUALIZADO=0
actualizar_listas() {
  [[ $ACTUALIZADO -eq 1 ]] && return 0
  local i
  for i in 1 2 3; do
    if apt-get -o DPkg::Lock::Timeout=600 update -qq; then ACTUALIZADO=1; return 0; fi
    echo "! apt update falló (intento $i de 3); reintento en 20 s…"
    sleep 20
  done
  # un espejo caído no debe impedir instalar desde la caché si ya está ahí
  echo "! No se pudieron refrescar las listas de paquetes; sigo con las que hay."
  ACTUALIZADO=1
}

instalar() {  # instalar <opciones-y-paquetes…>: solo si falta alguno
  local pkgs=() opts=() a
  for a in "$@"; do [[ "$a" == -* ]] && opts+=("$a") || pkgs+=("$a"); done
  mapfile -t faltan < <(falta "${pkgs[@]}")
  [[ ${#faltan[@]} -eq 0 ]] && return 0
  echo "  instalando: ${faltan[*]}"
  actualizar_listas
  "${APT[@]}" "${opts[@]}" install "${faltan[@]}" >/dev/null
}

echo "── Paquetes del sistema"
instalar ca-certificates curl gnupg git rsync jq openssl sqlite3 rclone gpg \
  python3 python3-yaml python3-argon2 unattended-upgrades debian-keyring debian-archive-keyring apt-transport-https
echo "✓ Básicos"

# Caddy (repositorio oficial)
if ! command -v caddy >/dev/null; then
  curl -1sLf 'https://dl.cloudsmith.io/public/caddy/stable/gpg.key' | gpg --dearmor --yes -o /usr/share/keyrings/caddy-stable-archive-keyring.gpg
  curl -1sLf 'https://dl.cloudsmith.io/public/caddy/stable/debian.deb.txt' -o /etc/apt/sources.list.d/caddy-stable.list
  chmod o+r /usr/share/keyrings/caddy-stable-archive-keyring.gpg /etc/apt/sources.list.d/caddy-stable.list
  ACTUALIZADO=0
  instalar caddy
fi
echo "✓ Caddy $(caddy version | awk '{print $1}')"

# Docker (para Authelia y Vaultwarden). Si ya hay uno (docker-ce), se respeta.
if ! command -v docker >/dev/null; then
  instalar docker.io docker-compose-v2
elif ! docker compose version >/dev/null 2>&1; then
  instalar docker-compose-v2 || instalar docker-compose-plugin
fi
systemctl enable --now docker >/dev/null 2>&1
echo "✓ Docker $(docker --version | awk '{print $3}' | tr -d ,) · $(docker compose version --short)"

# Cockpit sin recomendados (evita que entre NetworkManager en un servidor con netplan/networkd)
instalar --no-install-recommends cockpit cockpit-ws cockpit-system cockpit-storaged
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

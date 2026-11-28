#!/usr/bin/env bash
# servidor-casa · desinstalar el kit (Caddy, Authelia, portal, srv, Funnel).
# NO toca las apps (Querubino, FlowGraph, Vaultwarden…), sus datos ni las copias.
#   sudo bash uninstall.sh            pregunta antes
#   sudo bash uninstall.sh --todo     además borra /etc/srv y los usuarios del portal
set -euo pipefail
[[ $EUID -eq 0 ]] || { echo "Ejecuta como root"; exit 1; }
TODO=0; [[ "${1:-}" == "--todo" ]] && TODO=1
read -r -p "Se dejará de publicar todo por Funnel y se quitarán Caddy, Authelia y el portal. ¿Seguir? [s/N] " R </dev/tty || R=""
[[ "$R" =~ ^[sS]$ ]] || exit 0
for p in 443 8443 10000; do tailscale funnel --https=$p off >/dev/null 2>&1 || true; done
systemctl disable --now srv-copias.timer >/dev/null 2>&1 || true
rm -f /etc/systemd/system/srv-copias.service /etc/systemd/system/srv-copias.timer
( cd /opt/srv/authelia 2>/dev/null && docker compose down ) >/dev/null 2>&1 || true
systemctl disable --now caddy >/dev/null 2>&1 || true
rm -f /etc/systemd/system/cockpit.socket.d/listen.conf /etc/cockpit/cockpit.conf
systemctl daemon-reload; systemctl restart cockpit.socket >/dev/null 2>&1 || true
rm -rf /opt/servidor-casa /var/lib/srv/portal /usr/local/sbin/srv
if [[ $TODO -eq 1 ]]; then rm -rf /etc/srv /opt/srv; echo "✓ Configuración y usuarios del portal borrados"; fi
echo "✓ Kit desinstalado. Las apps y sus datos siguen en su sitio; las copias en /var/backups/srv."

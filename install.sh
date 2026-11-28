#!/usr/bin/env bash
# servidor-casa · instalación (y actualización) del servidor de casa
#
#   sudo bash install.sh               instalación nueva, o actualizar el kit conservándolo todo
#   sudo bash install.sh --actualizar  igual, sin preguntas (lo usa «srv update kit»)
#
# Monta: Caddy (proxy) + Authelia (login del portal) + portal + Cockpit en /cockpit + Tailscale Funnel
# (443 y 8443) + comando «srv» + copias cifradas. Las apps se instalan después con «sudo srv install …».
set -euo pipefail
[[ $EUID -eq 0 ]] || { echo "Ejecuta como root: sudo bash install.sh"; exit 1; }

AQUI="$(cd "$(dirname "$0")" && pwd)"
KIT=/opt/servidor-casa
ETC=/etc/srv
AUTH=/opt/srv/authelia
ACTUALIZAR=0
for a in "$@"; do
  case "$a" in
    --actualizar) ACTUALIZAR=1 ;;
    -h|--help) sed -n 2,9p "$0"; exit 0 ;;
    *) echo "Opción desconocida: $a"; exit 1 ;;
  esac
done

paso() { echo; echo "── $*"; }
ok() { echo "✓ $*"; }
si() { [[ $ACTUALIZAR -eq 1 ]] && return 1; local r; read -r -p "$1 [s/N] " r </dev/tty || r=""; [[ "$r" =~ ^[sSyY]$ ]]; }

# ── 1 · sistema
paso "Sistema"
. /etc/os-release
if [[ "${ID:-}" != "ubuntu" ]]; then echo "Pensado para Ubuntu (aquí: ${PRETTY_NAME:-desconocido})"; exit 1; fi
[[ "${VERSION_ID:-}" == "24.04" ]] || echo "! Probado en Ubuntu 24.04 (aquí: $VERSION_ID). Sigo."
bash "$AQUI/prerequisites.sh"

# ── 2 · Tailscale
paso "Tailscale"
ESTADO="$(tailscale status --json 2>/dev/null | python3 -c 'import json,sys; print(json.load(sys.stdin).get("BackendState",""))' 2>/dev/null || true)"
if [[ "$ESTADO" != "Running" ]]; then
  cat <<'FIN'
Tailscale no está conectado. Haz esto y vuelve a ejecutar install.sh:
  1. sudo tailscale up --ssh          (abre el enlace que te da y entra con tu cuenta)
  2. En https://login.tailscale.com/admin/dns: MagicDNS y «HTTPS Certificates» activados.
  3. En https://login.tailscale.com/admin/acls: permite Funnel a este equipo, por ejemplo:
       "nodeAttrs": [{ "target": ["autogroup:member"], "attr": ["funnel"] }]
FIN
  exit 1
fi
HOST="$(tailscale status --json | python3 -c 'import json,sys; print(json.load(sys.stdin)["Self"]["DNSName"].rstrip("."))')"
[[ "$HOST" == *.ts.net ]] || { echo "No consigo el nombre MagicDNS (sale «$HOST»). ¿MagicDNS activado?"; exit 1; }
ok "Nombre público: $HOST"

# ── 3 · kit y comando srv
paso "Kit y comando srv"
install -d -m 755 "$KIT" /var/lib/srv /var/lib/srv/portal /srv/apps
install -d -m 700 "$ETC" "$ETC/servicios.d" "$ETC/claves" /var/lib/srv/versiones /var/backups/srv
rsync -a --delete --exclude '.git' --exclude 'pruebas' "$AQUI/" "$KIT/"
cat > /usr/local/sbin/srv <<'EOF'
#!/bin/sh
exec /usr/bin/python3 /opt/servidor-casa/srv.py "$@"
EOF
chmod 755 /usr/local/sbin/srv
if [[ ! -f "$ETC/srv.conf" ]]; then
  cat > "$ETC/srv.conf" <<EOF
# servidor-casa · configuración (la lee «srv»)
HOST=$HOST
KIT_ORIGEN=$AQUI
COPIAS_REMOTO=
COPIAS_LOCAL=7
COPIAS_REMOTAS=30
EOF
  chmod 600 "$ETC/srv.conf"
else
  # el nombre de la máquina en Tailscale puede haber cambiado
  sed -i -E "s|^HOST=.*|HOST=$HOST|; s|^KIT_ORIGEN=.*|KIT_ORIGEN=$AQUI|" "$ETC/srv.conf"
fi
ok "srv $(srv --version | awk '{print $2}') en /usr/local/sbin/srv"

# ── 4 · Authelia (login del portal)
paso "Authelia"
install -d -m 700 "$AUTH" "$AUTH/config" "$AUTH/secrets"
for s in session storage jwt; do
  [[ -s "$AUTH/secrets/$s" ]] || { openssl rand -hex 64 > "$AUTH/secrets/$s"; chmod 600 "$AUTH/secrets/$s"; }
done
install -m 644 "$KIT/plantillas/authelia/docker-compose.yml" "$AUTH/docker-compose.yml"
sed "s|@@HOST@@|$HOST|g" "$KIT/plantillas/authelia/configuration.yml" > "$AUTH/config/configuration.yml.nuevo"
[[ -f "$AUTH/config/users.yml" ]] || { printf 'users: {}\n' > "$AUTH/config/users.yml"; chmod 600 "$AUTH/config/users.yml"; }
( cd "$AUTH" && docker compose pull -q )
if ! ( cd "$AUTH" && docker compose run --rm -T -v "$AUTH/config/configuration.yml.nuevo:/config/nuevo.yml:ro" \
        authelia authelia validate-config --config /config/nuevo.yml ); then
  echo "✗ La configuración de Authelia no es válida (arriba el motivo). No se ha tocado la que había."
  exit 1
fi
mv "$AUTH/config/configuration.yml.nuevo" "$AUTH/config/configuration.yml"
chmod 600 "$AUTH/config/configuration.yml"
if [[ "$(python3 -c "import yaml; print(len((yaml.safe_load(open('$AUTH/config/users.yml')) or {}).get('users') or {}))")" == 0 ]]; then
  [[ $ACTUALIZAR -eq 1 ]] && { echo "✗ No hay usuarios en el portal: sudo srv user add <usuario>"; exit 1; }
  echo "Primer usuario del portal:"
  DEF="${SUDO_USER:-admin}"
  read -r -p "Usuario [$DEF]: " U </dev/tty || U=""
  srv user add "${U:-$DEF}"
fi
( cd "$AUTH" && docker compose up -d --force-recreate --remove-orphans ) >/dev/null
for _ in $(seq 1 30); do curl -fsS -o /dev/null http://127.0.0.1:9091/auth/api/health && break; sleep 2; done
curl -fsS -o /dev/null http://127.0.0.1:9091/auth/api/health || { echo "✗ Authelia no arranca: docker logs authelia"; exit 1; }
ok "Authelia respondiendo en 127.0.0.1:9091/auth"

# ── 5 · Cockpit en /cockpit, solo en local
paso "Cockpit"
install -d /etc/cockpit /etc/systemd/system/cockpit.socket.d
cat > /etc/cockpit/cockpit.conf <<EOF
# servidor-casa: Cockpit detrás de Caddy en https://$HOST/cockpit
[WebService]
UrlRoot=/cockpit
Origins=https://$HOST
ProtocolHeader=X-Forwarded-Proto
ForwardedForHeader=X-Forwarded-For
AllowUnencrypted=true
LoginTo=false
EOF
cat > /etc/systemd/system/cockpit.socket.d/listen.conf <<'EOF'
# servidor-casa: solo en local; desde fuera se entra por https://<servidor>/cockpit
[Socket]
ListenStream=
ListenStream=127.0.0.1:9090
FreeBind=yes
EOF
systemctl daemon-reload
systemctl enable cockpit.socket >/dev/null 2>&1
systemctl restart cockpit.socket
systemctl stop cockpit.service >/dev/null 2>&1 || true
[[ -f "$ETC/servicios.d/cockpit.yml" ]] || { install -m 600 "$KIT/recetas/cockpit.yml" "$ETC/servicios.d/cockpit.yml"; }
ok "Cockpit en 127.0.0.1:9090/cockpit"

# ── 6 · Caddy y portal
paso "Caddy y portal"
install -d -o caddy -g caddy /var/log/caddy
srv render --sin-funnel
systemctl enable caddy >/dev/null 2>&1
ok "Caddy en 127.0.0.1:8080 (443), :8081 (8443) y :8082 (10000)"

# ── 7 · Funnel
paso "Tailscale Funnel"
ACTUAL="$(tailscale serve status --json 2>/dev/null || echo '{}')"
if python3 -c '
import json,sys
d=json.loads(sys.argv[1] or "{}")
web=d.get("Web") or {}
nuestros={"127.0.0.1:8080","127.0.0.1:8081","127.0.0.1:8082"}
for hp,cfg in web.items():
    if hp.rsplit(":",1)[-1] not in ("443","8443","10000"): continue
    for ruta,h in (cfg.get("Handlers") or {}).items():
        dest=(h.get("Proxy") or "").replace("http://","").rstrip("/")
        if not (ruta=="/" and dest in nuestros): sys.exit(0)
sys.exit(1)' "$ACTUAL"; then
  echo "Ya hay cosas publicadas con Tailscale en esta máquina:"
  tailscale serve status || true
  if si "¿Las quito para que todo pase por Caddy? (recomendado)"; then
    tailscale serve reset
    ok "Publicaciones anteriores quitadas"
  else
    echo "! Se mantienen. Lo que esté en una ruta propia de :443 no pasará por el portal."
  fi
fi
srv funnel
ok "Publicado en https://$HOST y https://$HOST:8443"

# ── 8 · copias
paso "Copias"
install -m 644 "$KIT/systemd/srv-copias.service" "$KIT/systemd/srv-copias.timer" /etc/systemd/system/
systemctl daemon-reload
systemctl enable --now srv-copias.timer >/dev/null 2>&1
if [[ ! -s "$ETC/copias.clave" ]]; then
  if [[ $ACTUALIZAR -eq 1 ]]; then
    echo "! Falta la contraseña de cifrado de las copias: vuelve a ejecutar install.sh sin --actualizar"
  else
    echo "Contraseña de cifrado de las copias. Apúntala en papel: sin ella las copias no se pueden abrir."
    while true; do
      read -r -s -p "Contraseña (mínimo 12): " P1 </dev/tty; echo
      read -r -s -p "Repítela: " P2 </dev/tty; echo
      [[ ${#P1} -ge 12 && "$P1" == "$P2" ]] && break
      echo "Corta o no coinciden; otra vez."
    done
    printf '%s' "$P1" > "$ETC/copias.clave"; chmod 600 "$ETC/copias.clave"; unset P1 P2
    ok "Contraseña de las copias guardada en $ETC/copias.clave"
  fi
fi
if ! grep -qE '^COPIAS_REMOTO=.+' "$ETC/srv.conf" && si "¿Configurar ahora la copia en Google Drive?"; then
  srv copias configurar || echo "! Sin Drive por ahora: sudo srv copias configurar"
fi
ok "Copia diaria a las 04:15 (sudo srv copias estado)"

# ── 9 · resumen
cat <<FIN

================ LISTO ================
Portal:   https://$HOST/            (usuario del portal + segundo factor)
Cockpit:  https://$HOST/cockpit/    (después, tu usuario del sistema)
Código para dar de alta el segundo factor:  sudo srv auth codigo

Siguientes pasos:
  sudo srv install querubino
  sudo srv install flowgraph
  sudo srv install vaultwarden
  srv list
FIN

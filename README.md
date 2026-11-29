# servidor-casa

Servidor de pruebas en casa (Ubuntu Server 24.04) publicado en Internet con **Tailscale Funnel**, sin dominio propio y sin abrir puertos en el router.

```
Internet ─ Funnel :443  ─► Caddy 127.0.0.1:8080 ─┬─ /auth       Authelia (login del portal + 2FA)
                                                 ├─ /            portal (acceso a cada servicio)
                                                 ├─ /cockpit     Cockpit + terminal         [portal]
                                                 ├─ /querubino   Querubino                  [portal]  (/s/ y /c/ sin portal)
                                                 ├─ /vault       Vaultwarden                [login propio]  (/vault/admin con portal)
                                                 └─ /copias      panel de copias del vault  [portal]
Internet ─ Funnel :8443 ─► Caddy 127.0.0.1:8081 ─── FlowGraph (en la raíz)                  [portal]
Internet ─ Funnel :10000 ► Caddy 127.0.0.1:8082 ─── salida de FlowGraph con enlace secreto   [sin login, solo lectura]
```

- **Un login de portal para todo** (usuario + contraseña + TOTP o passkey). Vale en :443 y :8443.
- **Doble login a propósito:** Querubino, FlowGraph y Cockpit piden además el suyo, igual que en el despliegue definitivo.
- **Vaultwarden sin portal**, porque las apps y extensiones de Bitwarden no pueden pasar por un login web. Tiene su propio login con 2FA. Su `/admin` sí pasa por el portal.
- Todo lo del kit escucha solo en `127.0.0.1`. Las apps escuchan como las deja su propio instalador (para la red local).
- **Salida de FlowGraph por Internet** sin login, con un enlace secreto de solo lectura (`sudo srv enlace flowgraph`). El resto de FlowGraph sigue detrás del portal.
- **Fuera de Funnel** (solo TCP en 443, 8443 y 10000): SRT de Querubino (UDP), NDI y las salidas de FlowGraph para OBS/vMix → red local o tailnet.

## 1 · Antes de empezar (una vez)

En la consola de Tailscale:

1. **DNS** → MagicDNS y **HTTPS Certificates** activados.
2. **Access controls** → permitir Funnel, por ejemplo:
   ```json
   "nodeAttrs": [{ "target": ["autogroup:member"], "attr": ["funnel"] }]
   ```

En el servidor (Ubuntu Server 24.04 limpio):

```bash
curl -fsSL https://tailscale.com/install.sh | sh
sudo tailscale up --ssh          # entra con tu cuenta; --ssh activa Tailscale SSH
```

## 2 · Instalar el kit

El repo es privado: el servidor entra con una clave de despliegue de solo lectura.

```bash
sudo install -d -m 700 /etc/srv/claves
sudo ssh-keygen -q -t ed25519 -N '' -C srv-servidor-casa -f /etc/srv/claves/servidor-casa
sudo cat /etc/srv/claves/servidor-casa.pub
```

Añade esa clave en GitHub → `pexques-byte/servidor-casa` → Settings → Deploy keys → *Add deploy key* (sin *Allow write access*). Después:

```bash
sudo GIT_SSH_COMMAND="ssh -i /etc/srv/claves/servidor-casa -o IdentitiesOnly=yes -o StrictHostKeyChecking=accept-new" \
  git clone git@github.com:pexques-byte/servidor-casa.git /srv/apps/servidor-casa
sudo bash /srv/apps/servidor-casa/install.sh
```

El instalador:
- instala Caddy, Docker, Cockpit, rclone y las actualizaciones automáticas (`prerequisites.sh`);
- monta Authelia y te pide el **primer usuario del portal**;
- pone Cockpit en `/cockpit` (solo en local);
- genera el Caddyfile y el portal, y publica 443 y 8443 en Funnel;
- te pide la **contraseña de cifrado de las copias**. Apúntala en papel: sin ella no se pueden abrir. Opcionalmente configura la copia a Google Drive.

**Primer acceso:** abre `https://<servidor>.<tailnet>.ts.net/` y entra con tu usuario. Te pedirá dar de alta el segundo factor y, para eso, un código de verificación. Como no hay correo, ese código se lee en el servidor:

```bash
sudo srv auth codigo
```

## 3 · Instalar las apps

```bash
sudo srv install querubino      # /querubino        (pregunta el puerto: deja 8110)
sudo srv install flowgraph      # :8443             (pregunta usuario y clave de admin)
sudo srv install vaultwarden    # /vault + /copias  (su kit pregunta la clave de las copias y Drive)
srv list
```

La primera vez, cada app muestra una **clave de despliegue** para su repo. Añádela en GitHub igual que antes, solo lectura, y pulsa Intro.

**Vaultwarden:** crea tu cuenta en `https://<servidor>/vault/`. Después cierra el registro como dice el final de su instalador (`vaultwarden-funnel.sh --close`) y activa el 2FA. En las apps de Bitwarden: servidor *Self-hosted* → `https://<servidor>/vault`.

## 4 · Día a día

| Orden | Qué hace |
|---|---|
| `srv list` | Servicios, dónde están publicados, versión y si responden |
| `sudo srv estado` | Lo anterior más Caddy, Authelia, Docker, copias y Funnel |
| `sudo srv update querubino` | Actualiza desde GitHub. Si el instalador falla o la app no responde, **vuelve sola** a la versión anterior |
| `sudo srv update todo` | Actualiza todas |
| `sudo srv rollback querubino` | Vuelve a la versión anterior (`--commit X` para una concreta) |
| `sudo srv update kit` | Actualiza este kit |
| `sudo srv user add\|passwd\|del\|list\|reset-2fa <usuario>` | Usuarios del portal |
| `sudo srv enlace flowgraph [--nuevo]` | URL secreta de la salida de FlowGraph; `--nuevo` cambia la clave |
| `sudo srv auth codigo` | Último código de verificación de Authelia |
| `sudo srv copias ahora\|estado\|configurar` | Copias (diaria a las 04:15) |
| `sudo srv render` | Rehace el Caddyfile y el portal después de editar un servicio a mano |

Las actualizaciones de FlowGraph y Querubino usan su propio `install.sh`, que conserva datos, usuarios y puerto. Vaultwarden solo actualiza su imagen de Docker. Cockpit y el sistema se actualizan con `apt` (las de seguridad, solas).

## 5 · Añadir una aplicación

**Requisito:** que use rutas relativas (`api/…`, no `/api/…`) para poder ir en una subruta del 443. Si no puede, va en la raíz del 8443 o del 10000 (`--raiz`).

```bash
# con instalación desde GitHub
sudo srv install biblioteca --repo pexques-byte/biblioteca --puerto 8130 --ruta /biblioteca \
  --salud /api/salud --instalar "bash install.sh" --actualizar "bash install.sh" --datos /var/lib/biblioteca

# o algo ya instalado
sudo srv add biblioteca --puerto 8130 --ruta /biblioteca --salud /api/salud
```

Opciones: `--publico` (sin portal), `--libre /s/,/output` (subrutas sin portal), `--privado /admin` (con `--publico`, subrutas con portal), `--sin-quitar-prefijo` (si la app ya espera su `/ruta`), `--raiz 8443|10000`, `--sin-portal` (no mostrarla en el portal).

`srv` guarda cada servicio en `/etc/srv/servicios.d/<id>.yml`, genera su bloque de Caddy (y lo valida antes de aplicarlo), lo añade al portal y a las copias, y comprueba que responde. Para una app que se repita, se puede añadir su receta en `recetas/`.

`sudo srv remove <id>` la deja de publicar. No borra ni el código ni los datos.

## 6 · Salida de FlowGraph por Internet

```bash
sudo srv enlace flowgraph
# https://<servidor>:10000/output/?k=<clave>
```

Añade los parámetros de la salida que uses (`&project=<id>&region=main`): cópialos de la URL de salida que da FlowGraph. Ese enlace se puede poner en OBS, vMix o un navegador desde cualquier sitio.

**Ejemplo** (servidor, clave y proyecto inventados):

```
https://servidor.tail1a2b3c.ts.net:10000/output/?k=Xq7mR2pL9vNc4TzWb8HsY1dE6fGjK0aU&project=a1b2c3&region=main
```

| Parte | Qué es |
|---|---|
| `servidor.tail1a2b3c.ts.net` | Nombre del servidor en Tailscale |
| `:10000/output/` | Salida pública de FlowGraph |
| `k=…` | Clave secreta (`sudo srv enlace flowgraph`) |
| `project=a1b2c3` | Proyecto de FlowGraph |
| `region=main` | Región de salida; cambia solo esto para otra región del mismo proyecto (otra fuente en OBS o vMix) |

**Cómo construirla:** copia la URL de salida que da FlowGraph en la red local, cambia `http://<ip>:8090` por `https://<servidor>:10000` y añade `k=<clave>&` justo después del `?`.

```
http://192.168.1.50:8090/output/?project=a1b2c3&region=main                        (red local)
https://servidor.tail1a2b3c.ts.net:10000/output/?k=<clave>&project=a1b2c3&region=main   (Internet)
```

- La clave de la URL se guarda en una cookie del navegador. Así también valen las peticiones que la salida hace después (scripts, datos, socket).
- **Solo lectura:** pasan las rutas que usa la salida (`/output`, `/shared`, `/assets`, imágenes, medios, socket y las lecturas de proyecto, gráficos, capas, temporizadores y datos de las fuentes). Solo se permite GET, salvo el POST que necesita el socket. No se puede hacer TAKE ni cambiar nada, ni leer usuarios, sistema o historial.
- Sin la clave, todo devuelve 404.
- **Quien tenga el enlace ve la salida y los datos que la alimentan** (también los de OPTA). Trátalo como una contraseña. `sudo srv enlace flowgraph --nuevo` cambia la clave y el enlace anterior deja de valer.
- En la red local, OBS y vMix pueden seguir usando `http://<ip-del-servidor>:8090/output` como siempre.

Cualquier app puede tener su enlace secreto con el bloque `enlace_secreto` en su servicio (ver `recetas/flowgraph.yml`).

## 7 · Copias

- **Diaria, cifrada (GPG AES256):** `/etc/srv` (servicios, claves de despliegue, contraseña de copias), `/etc/caddy`, Authelia (usuarios, 2FA, secretos) y las carpetas de datos de cada app (`datos:` en su servicio).
- Se guardan 7 en `/var/backups/srv` y 30 en Drive si está configurado (`sudo srv copias configurar`).
- Vaultwarden tiene su propio sistema de copias (su kit) y no entra aquí.
- Para abrir una copia: `gpg -d srv-FECHA.tar.gz.gpg | tar -xzf -`

## 8 · Comprobar tras instalar

- [ ] `https://<servidor>/` pide login y, tras el 2FA, muestra el portal.
- [ ] `https://<servidor>:8443/` (FlowGraph) no vuelve a pedir el login del portal.
- [ ] **IP real:** con `sudo tail -f /var/log/caddy/srv.log`, entra desde el móvil con datos (sin wifi). En `client_ip` debe salir la IP del móvil, no `127.0.0.1`. Si sale `127.0.0.1`, el límite de intentos de Vaultwarden trataría a todo el mundo como uno solo; avísame y se ajusta.
- [ ] La salida de FlowGraph abre con `srv enlace flowgraph` desde fuera de casa y, sin `?k=`, da 404.
- [ ] Bitwarden (móvil y extensión) entra y sincroniza con `https://<servidor>/vault`.

## Archivos

| Archivo | Para qué |
|---|---|
| `install.sh` / `prerequisites.sh` / `uninstall.sh` | Instalar, dependencias, desinstalar (no toca las apps ni sus datos) |
| `srv.py` | El comando `srv` |
| `plantillas/` | Caddyfile, configuración de Authelia y portal |
| `recetas/` | Querubino, FlowGraph, Vaultwarden (+ panel de copias) y Cockpit |
| `systemd/` | Copia diaria |
| `pruebas/prueba_srv.py` | Pruebas de `srv` sin tocar el sistema: `python3 pruebas/prueba_srv.py` |

En el servidor: kit en `/opt/servidor-casa`, configuración en `/etc/srv`, apps en `/srv/apps`, Authelia en `/opt/srv/authelia`, portal en `/var/lib/srv/portal`.

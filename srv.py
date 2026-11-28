#!/usr/bin/env python3
# srv · gestor del servidor de casa
# Publica aplicaciones por Tailscale Funnel detrás de Caddy, con el login del portal (Authelia),
# y se encarga de instalarlas, actualizarlas (con vuelta atrás), copiarlas y listarlas.
#
#   srv list                         servicios, versión y si responden
#   srv install <receta> | <id> --repo ... --puerto ... (--ruta /x | --raiz 8443|10000)
#   srv add <id> --puerto N (--ruta /x | --raiz 8443|10000) [opciones]   registrar algo ya instalado
#   srv remove <id>                  quitarlo de Caddy y del portal (no borra datos)
#   srv update <id>|todo|kit         actualizar; si no responde, vuelve a la versión anterior
#   srv rollback <id>                volver a la versión anterior
#   srv render                       regenerar Caddyfile y portal, validar y recargar
#   srv funnel                       aplicar la publicación en Tailscale Funnel
#   srv user add|passwd|del|list|reset-2fa [usuario]
#   srv enlace <id> [--nuevo]        enlace secreto de solo lectura (p. ej. la salida de FlowGraph)
#   srv auth codigo                  último código de verificación de Authelia (para dar de alta el 2FA)
#   srv copias ahora|estado|configurar
#   srv estado                       resumen de todo
import argparse
import datetime
import getpass
import html
import os
import re
import shlex
import shutil
import socket
import subprocess
import sys
import tempfile
import time
import urllib.error
import urllib.request

import yaml

VERSION = '1.1.0'

# Todas las rutas cuelgan de SRV_RAIZ (vacío en el servidor; las pruebas lo apuntan a una carpeta temporal)
RAIZ = os.environ.get('SRV_RAIZ', '')


def R(p):
    return RAIZ + p


KIT = os.environ.get('SRV_KIT', R('/opt/servidor-casa'))
ETC = R('/etc/srv')
SERVICIOS = ETC + '/servicios.d'
CLAVES = ETC + '/claves'
SECRETOS = ETC + '/secretos'
CONF = ETC + '/srv.conf'
CLAVE_COPIAS = ETC + '/copias.clave'
RCLONE_CONF = ETC + '/rclone.conf'
CADDYFILE = R('/etc/caddy/Caddyfile')
PORTAL = R('/var/lib/srv/portal')
VERSIONES = R('/var/lib/srv/versiones')
AUTHELIA = R('/opt/srv/authelia')
USUARIOS = AUTHELIA + '/config/users.yml'
COPIAS_DIR = R('/var/backups/srv')
APPS = R('/srv/apps')
AUTHELIA_PUERTO = 9091
# Puerto público de Funnel -> sitio de Caddy en 127.0.0.1
SITIOS = {443: 8080, 8443: 8081, 10000: 8082}
RAICES = (8443, 10000)

ID_RE = re.compile(r'^[a-z][a-z0-9-]{1,30}$')
RUTA_RE = re.compile(r'^/[a-z0-9][a-z0-9_-]{0,40}$')
SUBRUTA_RE = re.compile(r'^/[A-Za-z0-9._-]+(/[A-Za-z0-9._-]+)*/?$')
RESERVADAS = {'/auth', '/portal'}


# ───────────────────────── utilidades ─────────────────────────
class Fallo(Exception):
    pass


def ok(m):
    print(f'✓ {m}')


def aviso(m):
    print(f'! {m}')


def paso(m):
    print(f'\n── {m}')


def ejecutar(cmd, comprobar=True, capturar=False, cwd=None, entorno=None, entrada=None, sin_tty=False):
    """Ejecuta una orden. cmd puede ser lista o texto (se pasa a bash)."""
    if isinstance(cmd, str):
        cmd = ['bash', '-c', cmd]
    if sin_tty:
        # setsid: sin terminal de control, los instaladores que leen /dev/tty toman sus valores por defecto
        cmd = ['setsid', '-w'] + cmd
    env = dict(os.environ)
    if entorno:
        env.update(entorno)
    r = subprocess.run(cmd, cwd=cwd, env=env, input=entrada, text=True,
                       stdout=subprocess.PIPE if capturar else None,
                       stderr=subprocess.PIPE if capturar else None,
                       stdin=subprocess.DEVNULL if (sin_tty and entrada is None) else None)
    if comprobar and r.returncode != 0:
        detalle = (r.stderr or r.stdout or '').strip() if capturar else ''
        raise Fallo(f'Falló: {" ".join(cmd)}' + (f'\n{detalle}' if detalle else ''))
    return r


def leer_conf():
    c = {}
    if os.path.exists(CONF):
        for linea in open(CONF, encoding='utf-8'):
            linea = linea.strip()
            if linea and not linea.startswith('#') and '=' in linea:
                k, v = linea.split('=', 1)
                c[k.strip()] = v.strip().strip('"').strip("'")
    return c


def escribir_seguro(ruta, contenido, modo=0o644):
    os.makedirs(os.path.dirname(ruta), exist_ok=True)
    fd, tmp = tempfile.mkstemp(dir=os.path.dirname(ruta), prefix='.srv-')
    with os.fdopen(fd, 'w', encoding='utf-8') as f:
        f.write(contenido)
    os.chmod(tmp, modo)
    os.replace(tmp, ruta)


def host():
    h = leer_conf().get('HOST', '')
    if not h:
        raise Fallo('No sé el nombre público del servidor (HOST en /etc/srv/srv.conf). Ejecuta install.sh.')
    return h


def comprobar_root():
    if not RAIZ and os.geteuid() != 0:
        raise Fallo('Hace falta root: sudo srv …')


def preguntar(texto, defecto=''):
    try:
        r = input(f'{texto}{f" [{defecto}]" if defecto else ""}: ').strip()
    except EOFError:
        r = ''
    return r or defecto


def confirmar(texto):
    try:
        return input(f'{texto} [s/N] ').strip().lower() in ('s', 'si', 'sí', 'y')
    except EOFError:
        return False


# ───────────────────────── servicios ─────────────────────────
CAMPOS = {
    'nombre': str, 'descripcion': str, 'puerto': int, 'ruta': str, 'raiz': int,
    'quitar_prefijo': bool, 'publico': bool, 'libre': list, 'privado': list, 'salud': str,
    'portal': bool, 'repo': str, 'rama': str, 'dir': str, 'prerequisitos': str, 'instalar': str,
    'actualizar': str, 'actualizar_con_git': bool, 'desatendido': bool, 'datos': list,
    'funnel_quitar': list, 'incluye': list, 'receta': str, 'nota': str, 'enlace_secreto': dict,
}


def validar(sid, s, todos=None):
    if not ID_RE.match(sid):
        raise Fallo(f'Nombre de servicio no válido: «{sid}» (minúsculas, números y guiones; empieza por letra)')
    for k, v in s.items():
        if k not in CAMPOS:
            raise Fallo(f'{sid}: campo desconocido «{k}»')
        tipo = CAMPOS[k]
        mal = (v is not None and not isinstance(v, tipo)) or (tipo is int and isinstance(v, bool))
        if mal:
            raise Fallo(f'{sid}: «{k}» debería ser {"número" if tipo is int else "sí/no" if tipo is bool else "lista" if tipo is list else "texto"}')
    if not isinstance(s.get('puerto'), int) or not 1 <= s['puerto'] <= 65535:
        raise Fallo(f'{sid}: falta «puerto» (1-65535)')
    ruta, raiz = s.get('ruta'), s.get('raiz')
    if bool(ruta) == bool(raiz):
        raise Fallo(f'{sid}: pon «ruta» (/algo, en el puerto 443) o «raiz» (8443 o 10000), una de las dos')
    if ruta and (not RUTA_RE.match(ruta) or ruta in RESERVADAS):
        raise Fallo(f'{sid}: ruta no válida «{ruta}» (una sola palabra: /querubino; /auth y /portal están reservadas)')
    if raiz and raiz not in RAICES:
        raise Fallo(f'{sid}: «raiz» solo puede ser 8443 o 10000')
    for campo in ('libre', 'privado', 'funnel_quitar'):
        for x in s.get(campo) or []:
            if not isinstance(x, str) or not SUBRUTA_RE.match(x):
                raise Fallo(f'{sid}: «{campo}» tiene una ruta no válida: {x!r}')
    if s.get('privado') and not s.get('publico'):
        raise Fallo(f'{sid}: «privado» solo tiene sentido con «publico: true»')
    if s.get('salud') and not s['salud'].startswith('/'):
        raise Fallo(f'{sid}: «salud» debe empezar por /')
    en = s.get('enlace_secreto')
    if en is not None:
        for k in en:
            if k not in ('raiz', 'inicio', 'rutas', 'post'):
                raise Fallo(f'{sid}: «enlace_secreto» tiene un campo desconocido «{k}»')
        if en.get('raiz') not in RAICES or en.get('raiz') == raiz:
            raise Fallo(f'{sid}: «enlace_secreto.raiz» debe ser 8443 o 10000 (y distinto de la raíz de la app)')
        if not isinstance(en.get('inicio'), str) or not en['inicio'].startswith('/'):
            raise Fallo(f'{sid}: «enlace_secreto.inicio» debe ser una ruta, p. ej. /output/')
        if not isinstance(en.get('rutas'), list) or not en['rutas']:
            raise Fallo(f'{sid}: «enlace_secreto.rutas» necesita al menos una expresión')
        for x in en['rutas'] + ([en['post']] if en.get('post') else []):
            if not isinstance(x, str) or not x.startswith('^/') or re.search(r'[\s`"{}]', x):
                raise Fallo(f'{sid}: expresión no válida en «enlace_secreto»: {x!r} (empieza por ^/, sin espacios, comillas ni llaves)')
            try:
                re.compile(x)
            except re.error as e:
                raise Fallo(f'{sid}: expresión no válida en «enlace_secreto»: {x!r} ({e})')
    if todos:
        for otro, o in todos.items():
            if otro == sid:
                continue
            if ruta and o.get('ruta') == ruta:
                raise Fallo(f'{sid}: la ruta {ruta} ya la usa «{otro}»')
            ocupados = puertos_publicos(o)
            for propio in puertos_publicos(s):
                if propio in ocupados:
                    raise Fallo(f'{sid}: la raíz del puerto {propio} ya la usa «{otro}»')
            if o.get('puerto') == s['puerto']:
                raise Fallo(f'{sid}: el puerto interno {s["puerto"]} ya lo usa «{otro}»')
    return s


def puertos_publicos(s):
    """Puertos de Funnel (8443/10000) que ocupa un servicio entero: su raíz y su enlace secreto."""
    p = set()
    if s.get('raiz'):
        p.add(s['raiz'])
    if isinstance(s.get('enlace_secreto'), dict) and s['enlace_secreto'].get('raiz'):
        p.add(s['enlace_secreto']['raiz'])
    return p


def cargar_servicios():
    todos = {}
    if not os.path.isdir(SERVICIOS):
        return todos
    for f in sorted(os.listdir(SERVICIOS)):
        if not f.endswith('.yml'):
            continue
        sid = f[:-4]
        with open(os.path.join(SERVICIOS, f), encoding='utf-8') as fh:
            s = yaml.safe_load(fh) or {}
        todos[sid] = validar(sid, s)
    for sid, s in todos.items():
        validar(sid, s, todos)
    return todos


def guardar_servicio(sid, s):
    todos = cargar_servicios()
    todos[sid] = s
    validar(sid, s, todos)
    escribir_seguro(os.path.join(SERVICIOS, sid + '.yml'),
                    f'# {sid} · generado por srv, se puede editar a mano (después: sudo srv render)\n'
                    + yaml.safe_dump(s, allow_unicode=True, sort_keys=False), 0o600)


def url_publica(s, h):
    if s.get('raiz'):
        return f'https://{h}:{s["raiz"]}/'
    return f'https://{h}{s["ruta"]}/'


# las comprobaciones locales nunca pasan por un proxy del sistema
SIN_PROXY = urllib.request.build_opener(urllib.request.ProxyHandler({}))


def responde(s, espera=0):
    """¿Responde el servicio en local? Con salud: HTTP 2xx/3xx/401/403; sin ella: abre el puerto TCP."""
    fin = time.time() + espera
    while True:
        if s.get('salud'):
            try:
                req = urllib.request.Request(f'http://127.0.0.1:{s["puerto"]}{s["salud"]}', method='GET')
                with SIN_PROXY.open(req, timeout=4) as r:
                    if r.status < 400:
                        return True
            except urllib.error.HTTPError as e:
                if e.code in (401, 403):
                    return True
            except Exception:
                pass
        else:
            try:
                with socket.create_connection(('127.0.0.1', s['puerto']), timeout=3):
                    return True
            except OSError:
                pass
        if time.time() >= fin:
            return False
        time.sleep(2)


# ───────────────────────── Caddyfile ─────────────────────────
def _arriba(s, fwd_host):
    return f'import arriba 127.0.0.1:{s["puerto"]} {fwd_host}'


def _bloque(ruta_m, s, fwd_host, con_portal, quitar):
    lineas = [f'\thandle {ruta_m} {{', '\t\troute {']
    if con_portal:
        lineas.append(f'\t\t\timport portal {fwd_host}')
    if quitar:
        lineas.append(f'\t\t\turi strip_prefix {s["ruta"]}')
    lineas.append(f'\t\t\t{_arriba(s, fwd_host)}')
    lineas += ['\t\t}', '\t}']
    return lineas


def _matchers(base, sub):
    """Rutas de Caddy para una subruta: «/s/» -> /base/s/*; «/admin» -> /base/admin y /base/admin/*"""
    if sub.endswith('/'):
        return [f'{base}{sub}*']
    return [f'{base}{sub}', f'{base}{sub}/*']


def bloques_ruta(sid, s, h):
    ruta = s['ruta']
    quitar = s.get('quitar_prefijo', True)
    publico = bool(s.get('publico'))
    out = [f'\t# ── {sid} · {s.get("nombre", sid)}', f'\tredir {ruta} {ruta}/ 308']
    for sub in s.get('libre') or []:
        for m in _matchers(ruta, sub):
            out += _bloque(m, s, h, False, quitar)
    for sub in s.get('privado') or []:
        for m in _matchers(ruta, sub):
            out += _bloque(m, s, h, True, quitar)
    out += _bloque(f'{ruta}/*', s, h, not publico, quitar)
    return out


def bloques_raiz(sid, s, h):
    fwd = f'{h}:{s["raiz"]}'
    publico = bool(s.get('publico'))
    out = [f'\t# ── {sid} · {s.get("nombre", sid)}']
    for sub in s.get('libre') or []:
        for m in _matchers('', sub):
            out += _bloque(m, s, fwd, False, False)
    for sub in s.get('privado') or []:
        for m in _matchers('', sub):
            out += _bloque(m, s, fwd, True, False)
    out += ['\thandle {', '\t\troute {']
    if not publico:
        out.append(f'\t\t\timport portal {fwd}')
    out += [f'\t\t\t{_arriba(s, fwd)}', '\t\t}', '\t}']
    return out


def secreto(sid, nuevo=False):
    """Clave del enlace secreto de un servicio (se crea la primera vez)."""
    import secrets
    f = os.path.join(SECRETOS, sid)
    if nuevo or not os.path.exists(f):
        os.makedirs(SECRETOS, mode=0o700, exist_ok=True)
        escribir_seguro(f, secrets.token_urlsafe(24) + '\n', 0o600)
    return open(f, encoding='utf-8').read().strip()


def bloques_enlace(sid, s, h):
    """Acceso de solo lectura con enlace secreto (?k=clave, que luego queda en una cookie) en la raíz de un puerto."""
    en = s['enlace_secreto']
    k = secreto(sid)
    galleta = f'srv_k_{sid.replace("-", "_")}'
    fwd = f'{h}:{en["raiz"]}'
    llave = f'expression `{{query.k}} == "{k}" || {{cookie.{galleta}}} == "{k}"`'
    rutas = '|'.join(f'(?:{x})' for x in en['rutas'])
    out = [f'\t# ── {sid} · enlace secreto de solo lectura (sudo srv enlace {sid})',
           '\t@lectura {', f'\t\t{llave}', '\t\tmethod GET HEAD', f'\t\tpath_regexp {rutas}', '\t}',
           f'\t@con_llave query k={k}']
    if en.get('post'):
        out += ['\t@envio {', f'\t\t{llave}', '\t\tmethod POST', f'\t\tpath_regexp {en["post"]}', '\t}']
    out += ['\thandle @lectura {', '\t\troute {',
            f'\t\t\theader @con_llave Set-Cookie "{galleta}={k}; Path=/; Max-Age=31536000; Secure; HttpOnly; SameSite=Lax"',
            f'\t\t\t{_arriba(s, fwd)}', '\t\t}', '\t}']
    if en.get('post'):
        out += ['\thandle @envio {', f'\t\t{_arriba(s, fwd)}', '\t}']
    out += ['\thandle {', '\t\trespond 404', '\t}']
    return out


def url_enlace(sid, s, h):
    en = s['enlace_secreto']
    return f'https://{h}:{en["raiz"]}{en["inicio"]}?k={secreto(sid)}'


def generar_caddyfile(servicios, h):
    plantilla = open(os.path.join(KIT, 'plantillas', 'Caddyfile'), encoding='utf-8').read()
    s443 = []
    for sid, s in sorted(servicios.items(), key=lambda x: x[0]):
        if s.get('ruta'):
            s443 += bloques_ruta(sid, s, h)
    raices = {}
    for sid, s in servicios.items():
        if s.get('raiz'):
            raices[s['raiz']] = bloques_raiz(sid, s, h)
        if s.get('enlace_secreto'):
            raices[s['enlace_secreto']['raiz']] = bloques_enlace(sid, s, h)
    vacio = ['\thandle {', '\t\trespond "No hay nada publicado en este puerto" 404', '\t}']
    sustituciones = {
        '@@HOST@@': h,
        '@@AUTHELIA@@': str(AUTHELIA_PUERTO),
        '@@PORTAL@@': PORTAL if not RAIZ else '/var/lib/srv/portal',
        '@@SERVICIOS_443@@': '\n'.join(s443) if s443 else '\t# (ningún servicio en subruta)',
        '@@SERVICIOS_8443@@': '\n'.join(raices.get(8443, vacio)),
        '@@SERVICIOS_10000@@': '\n'.join(raices.get(10000, vacio)),
        '@@GENERADO@@': datetime.datetime.now().strftime('%Y-%m-%d %H:%M'),
    }
    for k, v in sustituciones.items():
        plantilla = plantilla.replace(k, v)
    if '@@' in plantilla:
        raise Fallo('La plantilla del Caddyfile tiene marcas sin sustituir')
    return plantilla


# ───────────────────────── portal ─────────────────────────
def generar_portal(servicios, h):
    plantilla = open(os.path.join(KIT, 'plantillas', 'portal.html'), encoding='utf-8').read()
    fichas = []
    for sid, s in sorted(servicios.items(), key=lambda x: x[1].get('nombre', x[0]).lower()):
        if s.get('portal') is False:
            continue
        nombre = html.escape(s.get('nombre') or sid)
        desc = html.escape(s.get('descripcion') or '')
        url = html.escape(url_publica(s, h))
        etiqueta = 'Login propio' if s.get('publico') else ''
        fichas.append(
            f'<a class="ficha" href="{url}"><span class="nombre">{nombre}</span>'
            f'<span class="desc">{desc}</span><span class="url">{url}</span>'
            + (f'<span class="etq">{etiqueta}</span>' if etiqueta else '') + '</a>')
    if not fichas:
        fichas.append('<p class="vacio">Todavía no hay servicios. Añade uno con <code>sudo srv install …</code></p>')
    return (plantilla.replace('@@HOST@@', html.escape(h))
            .replace('@@FICHAS@@', '\n    '.join(fichas))
            .replace('@@FECHA@@', datetime.datetime.now().strftime('%d/%m/%Y %H:%M')))


# ───────────────────────── render / funnel ─────────────────────────
def arreglar_logs_caddy(carpeta='/var/log/caddy'):
    import pwd
    try:
        u = pwd.getpwnam('caddy')
    except KeyError:
        return
    if not os.path.isdir(carpeta):
        return
    for raiz, dirs, archivos in os.walk(carpeta):
        for n in [raiz] + [os.path.join(raiz, a) for a in archivos]:
            os.chown(n, u.pw_uid, u.pw_gid)


def render(recargar=True, con_funnel=True):
    h = host()
    servicios = cargar_servicios()
    nuevo = generar_caddyfile(servicios, h)
    escribir_seguro(os.path.join(PORTAL, 'index.html'), generar_portal(servicios, h), 0o644)
    if RAIZ:  # pruebas: solo escribe
        escribir_seguro(CADDYFILE, nuevo)
        return
    tmp = CADDYFILE + '.nuevo'
    escribir_seguro(tmp, nuevo)
    r = ejecutar(['caddy', 'validate', '--adapter', 'caddyfile', '--config', tmp], comprobar=False, capturar=True)
    if r.returncode != 0:
        os.unlink(tmp)
        raise Fallo('El Caddyfile generado no es válido; no se ha tocado el que funciona.\n' + (r.stderr or r.stdout)[-2000:])
    # «caddy validate» se ejecuta como root y crea los logs como root; Caddy corre como «caddy»
    arreglar_logs_caddy()
    if os.path.exists(CADDYFILE):
        shutil.copy2(CADDYFILE, CADDYFILE + '.anterior')
    os.replace(tmp, CADDYFILE)
    if recargar:
        activo = ejecutar(['systemctl', 'is-active', '--quiet', 'caddy'], comprobar=False).returncode == 0
        ejecutar(['systemctl', 'reload' if activo else 'restart', 'caddy'])
    ok('Caddy y el portal actualizados')
    if con_funnel:
        funnel(silencioso=True)


def funnel(silencioso=False):
    """Funnel: 443 y 8443 siempre; 10000 solo si alguna app lo usa."""
    if RAIZ:
        return
    usados = set()
    for s in cargar_servicios().values():
        usados |= puertos_publicos(s)
    for publico, local in SITIOS.items():
        if publico == 10000 and 10000 not in usados:
            ejecutar(['tailscale', 'funnel', '--https=10000', 'off'], comprobar=False, capturar=True)
            continue
        r = ejecutar(['tailscale', 'funnel', '--bg', f'--https={publico}', f'http://127.0.0.1:{local}'],
                     comprobar=False, capturar=True)
        if r.returncode != 0:
            raise Fallo(f'No se pudo publicar el puerto {publico} en Funnel. ¿Está permitido Funnel para esta '
                        f'máquina en la consola de Tailscale (atributo «funnel» y certificados HTTPS)?\n'
                        + (r.stderr or r.stdout).strip())
    if not silencioso:
        ejecutar(['tailscale', 'funnel', 'status'], comprobar=False)


# ───────────────────────── git ─────────────────────────
def entorno_git(sid):
    clave = os.path.join(CLAVES, sid)
    if os.path.exists(clave):
        return {'GIT_SSH_COMMAND': f'ssh -i {shlex.quote(clave)} -o IdentitiesOnly=yes -o StrictHostKeyChecking=accept-new'}
    return {}


def normalizar_repo(repo):
    """pexques-byte/app -> git@github.com:pexques-byte/app.git (se clona con clave de despliegue)"""
    if re.match(r'^[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+$', repo):
        return f'git@github.com:{repo}.git'
    return repo


def preparar_clave(sid, repo):
    if not repo.startswith('git@'):
        return
    clave = os.path.join(CLAVES, sid)
    os.makedirs(CLAVES, mode=0o700, exist_ok=True)
    if not os.path.exists(clave):
        ejecutar(['ssh-keygen', '-q', '-t', 'ed25519', '-N', '', '-C', f'srv-{sid}@{socket.gethostname()}', '-f', clave])
    m = re.match(r'^git@github\.com:(.+?)(\.git)?$', repo)
    for intento in range(3):
        r = ejecutar(['git', 'ls-remote', repo, 'HEAD'], comprobar=False, capturar=True, entorno=entorno_git(sid))
        if r.returncode == 0:
            ok(f'Acceso al repositorio {repo}')
            return
        print(f'\nEl servidor necesita permiso de lectura en {repo}.')
        print('Añade esta clave como «Deploy key» (solo lectura, sin «Allow write access»):')
        if m:
            print(f'  https://github.com/{m.group(1)}/settings/keys/new')
        print('\n' + open(clave + '.pub').read())
        input('Pulsa Intro cuando la hayas añadido… ')
    raise Fallo(f'Sin acceso a {repo}')


def commit(dir_):
    r = ejecutar(['git', '-C', dir_, 'rev-parse', '--short=12', 'HEAD'], comprobar=False, capturar=True)
    return r.stdout.strip() if r.returncode == 0 else ''


# ───────────────────────── install / add / remove ─────────────────────────
def cargar_receta(nombre):
    ruta = os.path.join(KIT, 'recetas', nombre + '.yml')
    if not os.path.exists(ruta):
        return None
    with open(ruta, encoding='utf-8') as f:
        return yaml.safe_load(f) or {}


def servicio_desde_args(a, base=None):
    s = dict(base or {})
    for k in ('nombre', 'descripcion', 'puerto', 'ruta', 'raiz', 'salud', 'repo', 'rama', 'instalar', 'actualizar', 'prerequisitos', 'nota'):
        v = getattr(a, k, None)
        if v is not None:
            s[k] = v
    if getattr(a, 'ruta', None):
        s.pop('raiz', None)
    if getattr(a, 'raiz', None):
        s.pop('ruta', None)
    if getattr(a, 'publico', False):
        s['publico'] = True
    if getattr(a, 'sin_quitar_prefijo', False):
        s['quitar_prefijo'] = False
    if getattr(a, 'libre', None):
        s['libre'] = [x.strip() for x in a.libre.split(',') if x.strip()]
    if getattr(a, 'privado', None):
        s['privado'] = [x.strip() for x in a.privado.split(',') if x.strip()]
    if getattr(a, 'datos', None):
        s['datos'] = [x.strip() for x in a.datos.split(',') if x.strip()]
    if getattr(a, 'sin_portal', False):
        s['portal'] = False
    if s.get('repo'):
        s['repo'] = normalizar_repo(s['repo'])
    return s


def cmd_add(a):
    comprobar_root()
    todos = cargar_servicios()
    base = todos.get(a.id)
    s = servicio_desde_args(a, base)
    s.setdefault('nombre', a.id.capitalize())
    guardar_servicio(a.id, s)
    ok(f'«{a.id}» registrado en {url_publica(s, host())}')
    render()
    if not responde(s, espera=5):
        aviso(f'«{a.id}» no responde en 127.0.0.1:{s["puerto"]}{s.get("salud", "")}. Revisa que esté arrancado.')


def instalar_servicio(sid, s, interactivo=True):
    """Clona (si tiene repo), ejecuta prerrequisitos e instalador y registra."""
    if s.get('repo'):
        s['repo'] = normalizar_repo(s['repo'])
        s.setdefault('rama', 'main')
        s.setdefault('dir', os.path.join(APPS, sid))
        preparar_clave(sid, s['repo'])
        if not os.path.isdir(os.path.join(s['dir'], '.git')):
            os.makedirs(os.path.dirname(s['dir']), exist_ok=True)
            ejecutar(['git', 'clone', '-q', '-b', s['rama'], s['repo'], s['dir']], entorno=entorno_git(sid))
            ok(f'Clonado en {s["dir"]} ({commit(s["dir"])})')
        else:
            ok(f'Ya estaba clonado en {s["dir"]} ({commit(s["dir"])})')
    # se registra antes de instalar: si el instalador falla, «srv install» se puede repetir
    guardar_servicio(sid, s)
    for fase in ('prerequisitos', 'instalar'):
        if s.get(fase):
            paso(f'{sid}: {fase} · {s[fase]}')
            ejecutar(s[fase], cwd=s.get('dir'), sin_tty=not interactivo)
    for ruta in s.get('funnel_quitar') or []:
        # el instalador de la app publicó por su cuenta: eso pasa ahora por Caddy
        ejecutar(['tailscale', 'funnel', '--https=443', f'--set-path={ruta}', 'off'], comprobar=False, capturar=True)
    if s.get('dir') and os.path.isdir(os.path.join(s['dir'], '.git')):
        os.makedirs(VERSIONES, exist_ok=True)
        escribir_seguro(os.path.join(VERSIONES, sid), commit(s['dir']) + '\n')


def cmd_install(a):
    comprobar_root()
    receta = cargar_receta(a.id)
    if receta is None and not (a.puerto and (a.ruta or a.raiz)):
        disponibles = sorted(f[:-4] for f in os.listdir(os.path.join(KIT, 'recetas')) if f.endswith('.yml'))
        raise Fallo(f'No hay receta «{a.id}». Recetas: {", ".join(disponibles)}.\n'
                    f'Para otra app: srv install {a.id} --repo dueño/repo --puerto N --ruta /{a.id} --instalar "bash install.sh"')
    incluye = (receta or {}).pop('incluye', []) if receta else []
    if receta:
        receta['receta'] = a.id
    s = servicio_desde_args(a, receta)
    s.setdefault('nombre', a.id.capitalize())
    validar(a.id, s, {**cargar_servicios(), a.id: s})
    instalar_servicio(a.id, s)
    for extra in incluye:
        r = cargar_receta(extra)
        if r is None:
            raise Fallo(f'La receta incluye «{extra}», que no existe')
        r['receta'] = extra
        guardar_servicio(extra, r)
        ok(f'«{extra}» registrado')
    render()
    for sid in [a.id] + list(incluye):
        s = cargar_servicios()[sid]
        if responde(s, espera=40):
            ok(f'{s.get("nombre", sid)} responde → {url_publica(s, host())}')
        else:
            aviso(f'{s.get("nombre", sid)} no responde todavía en 127.0.0.1:{s["puerto"]}{s.get("salud", "")}')
        if s.get('nota'):
            print(f'  ℹ {s["nota"]}')


def cmd_remove(a):
    comprobar_root()
    ruta = os.path.join(SERVICIOS, a.id + '.yml')
    if not os.path.exists(ruta):
        raise Fallo(f'No existe el servicio «{a.id}»')
    if a.id == 'cockpit' and not confirmar('Sin Cockpit pierdes la terminal por el navegador. ¿Seguro?'):
        return
    os.makedirs(ETC + '/retirados', exist_ok=True)
    shutil.move(ruta, os.path.join(ETC, 'retirados', f'{a.id}-{datetime.datetime.now():%Y%m%d-%H%M%S}.yml'))
    render()
    ok(f'«{a.id}» ya no está publicado. La app, su código y sus datos siguen donde estaban.')


# ───────────────────────── update / rollback ─────────────────────────
def actualizar_uno(sid, s, forzar=False):
    nombre = s.get('nombre', sid)
    if not s.get('actualizar'):
        print(f'· {nombre}: se actualiza con el sistema (apt) o a mano')
        return True
    con_git = s.get('actualizar_con_git', bool(s.get('repo')))
    previo = ''
    if con_git:
        d = s['dir']
        env = entorno_git(sid)
        ejecutar(['git', '-C', d, 'fetch', '-q', 'origin', s.get('rama', 'main')], entorno=env)
        previo = commit(d)
        nuevo = ejecutar(['git', '-C', d, 'rev-parse', '--short=12', 'FETCH_HEAD'], capturar=True).stdout.strip()
        if previo == nuevo and not forzar:
            ok(f'{nombre}: al día ({previo})')
            return True
        if ejecutar(['git', '-C', d, 'status', '--porcelain', '--untracked-files=no'], capturar=True).stdout.strip():
            raise Fallo(f'{nombre}: hay cambios locales en {d}; no actualizo para no pisarlos (git -C {d} status)')
        escribir_seguro(os.path.join(VERSIONES, sid + '.anterior'), previo + '\n')
        ejecutar(['git', '-C', d, 'checkout', '-q', s.get('rama', 'main')])
        ejecutar(['git', '-C', d, 'merge', '-q', '--ff-only', 'FETCH_HEAD'])
        paso(f'{nombre}: {previo} → {nuevo}')
    else:
        paso(f'{nombre}: actualizando')
    r = ejecutar(s['actualizar'], cwd=s.get('dir'), comprobar=False, sin_tty=s.get('desatendido', True))
    if r.returncode == 0 and responde(s, espera=60):
        if con_git:
            escribir_seguro(os.path.join(VERSIONES, sid), commit(s['dir']) + '\n')
        ok(f'{nombre} actualizado y respondiendo')
        return True
    aviso(f'{nombre}: {"el instalador falló" if r.returncode else "no responde tras actualizar"}')
    if con_git and previo:
        aviso(f'{nombre}: vuelvo a {previo}')
        volver(sid, s, previo)
    return False


def volver(sid, s, a_commit):
    d = s['dir']
    ejecutar(['git', '-C', d, 'reset', '-q', '--hard', a_commit])
    r = ejecutar(s['actualizar'], cwd=d, comprobar=False, sin_tty=s.get('desatendido', True))
    if r.returncode == 0 and responde(s, espera=60):
        escribir_seguro(os.path.join(VERSIONES, sid), a_commit + '\n')
        ok(f'{s.get("nombre", sid)} de vuelta en {a_commit} y respondiendo')
    else:
        raise Fallo(f'{s.get("nombre", sid)} tampoco responde en {a_commit}. Revisa: journalctl -u {sid} -n 50')


def cmd_update(a):
    comprobar_root()
    if a.id == 'kit':
        return actualizar_kit()
    todos = cargar_servicios()
    ids = list(todos) if a.id == 'todo' else [a.id]
    fallos = []
    for sid in ids:
        if sid not in todos:
            raise Fallo(f'No existe el servicio «{sid}»')
        try:
            if not actualizar_uno(sid, todos[sid], forzar=a.forzar):
                fallos.append(sid)
        except Fallo as e:
            aviso(str(e))
            fallos.append(sid)
    if fallos:
        raise Fallo('Con problemas: ' + ', '.join(fallos))


def cmd_rollback(a):
    comprobar_root()
    todos = cargar_servicios()
    if a.id not in todos:
        raise Fallo(f'No existe el servicio «{a.id}»')
    s = todos[a.id]
    destino = a.commit
    if not destino:
        f = os.path.join(VERSIONES, a.id + '.anterior')
        if not os.path.exists(f):
            raise Fallo(f'No hay versión anterior guardada de «{a.id}». Usa: srv rollback {a.id} --commit <commit>')
        destino = open(f).read().strip()
    if not s.get('dir') or not s.get('actualizar'):
        raise Fallo(f'«{a.id}» no se gestiona con git; no hay vuelta atrás automática')
    actual = commit(s['dir'])
    escribir_seguro(os.path.join(VERSIONES, a.id + '.anterior'), actual + '\n')
    paso(f'{s.get("nombre", a.id)}: {actual} → {destino}')
    volver(a.id, s, destino)
    aviso(f'Ahora va en una versión anterior. «srv update {a.id}» la devuelve a la última.')


def actualizar_kit():
    origen = leer_conf().get('KIT_ORIGEN', '')
    if not origen or not os.path.isdir(os.path.join(origen, '.git')):
        raise Fallo('No sé de dónde se instaló el kit (KIT_ORIGEN en /etc/srv/srv.conf)')
    ejecutar(['git', '-C', origen, 'pull', '-q', '--ff-only'], entorno=entorno_git('servidor-casa'))
    ejecutar(['bash', os.path.join(origen, 'install.sh'), '--actualizar'])


# ───────────────────────── list / estado ─────────────────────────
def cmd_list(a):
    todos = cargar_servicios()
    h = leer_conf().get('HOST', '?')
    if not todos:
        print('No hay servicios. Empieza con: sudo srv install querubino')
        return
    filas = [('SERVICIO', 'PÚBLICO EN', 'INTERNO', 'VERSIÓN', 'ESTADO')]
    for sid, s in todos.items():
        version = commit(s['dir']) if s.get('dir') and os.path.isdir(os.path.join(s['dir'], '.git')) else '-'
        estado = 'responde' if responde(s) else 'NO RESPONDE'
        acceso = url_publica(s, h) + (' (sin portal)' if s.get('publico') else '')
        filas.append((sid, acceso, f'127.0.0.1:{s["puerto"]}', version, estado))
        if s.get('enlace_secreto'):
            filas.append(('', f'https://{h}:{s["enlace_secreto"]["raiz"]}{s["enlace_secreto"]["inicio"]} (enlace secreto: srv enlace {sid})', '', '', ''))
    anchos = [max(len(f[i]) for f in filas) for i in range(5)]
    for f in filas:
        print('  '.join(c.ljust(anchos[i]) for i, c in enumerate(f)).rstrip())


def cmd_enlace(a):
    comprobar_root()
    todos = cargar_servicios()
    if a.id not in todos or not todos[a.id].get('enlace_secreto'):
        con = [x for x, s in todos.items() if s.get('enlace_secreto')]
        raise Fallo(f'«{a.id}» no tiene enlace secreto.' + (f' Lo tienen: {", ".join(con)}' if con else ''))
    s = todos[a.id]
    if a.nuevo:
        secreto(a.id, nuevo=True)
        render()
        ok('Clave nueva: quien tuviera el enlace anterior ya no entra')
    print(url_enlace(a.id, s, host()))
    if s['enlace_secreto'].get('inicio', '').startswith('/output'):
        print('  Añade los parámetros de la salida, p. ej. &project=<id>&region=main (cópialos de la URL de salida de FlowGraph).')
    print('  Solo lectura. Quien tenga el enlace ve la salida y los datos que la alimentan: trátalo como una contraseña.')


def cmd_estado(a):
    c = leer_conf()
    print(f'srv {VERSION} · {c.get("HOST", "sin HOST")}')
    for unidad in ('caddy', 'docker', 'cockpit.socket', 'tailscaled', 'srv-copias.timer'):
        r = ejecutar(['systemctl', 'is-active', unidad], comprobar=False, capturar=True)
        print(f'  {unidad:18} {r.stdout.strip() or "?"}')
    try:
        with SIN_PROXY.open(f'http://127.0.0.1:{AUTHELIA_PUERTO}/auth/api/health', timeout=4) as r:
            print(f'  {"authelia":18} {"active" if r.status == 200 else r.status}')
    except Exception:
        print(f'  {"authelia":18} NO RESPONDE')
    print()
    cmd_list(a)
    print()
    ejecutar(['tailscale', 'funnel', 'status'], comprobar=False)


# ───────────────────────── usuarios (Authelia) ─────────────────────────
def leer_usuarios():
    if not os.path.exists(USUARIOS):
        return {'users': {}}
    with open(USUARIOS, encoding='utf-8') as f:
        d = yaml.safe_load(f) or {}
    d.setdefault('users', {})
    d['users'] = d['users'] or {}
    return d


def guardar_usuarios(d):
    escribir_seguro(USUARIOS, '# Usuarios del portal (Authelia). Gestiónalos con: sudo srv user …\n'
                    + yaml.safe_dump(d, allow_unicode=True, sort_keys=False), 0o600)


def hash_clave(clave):
    from argon2 import PasswordHasher
    # mismos parámetros que usa Authelia por defecto (argon2id, m=64 MiB, t=3, p=4)
    return PasswordHasher(time_cost=3, memory_cost=65536, parallelism=4, hash_len=32, salt_len=16).hash(clave)


def pedir_clave():
    for _ in range(3):
        c1 = os.environ.get('SRV_CLAVE') or getpass.getpass('Contraseña (mínimo 12 caracteres): ')
        if len(c1) < 12:
            print('Demasiado corta.')
            if os.environ.get('SRV_CLAVE'):
                raise Fallo('SRV_CLAVE demasiado corta')
            continue
        c2 = os.environ.get('SRV_CLAVE') or getpass.getpass('Repítela: ')
        if c1 != c2:
            print('No coinciden.')
            continue
        return c1
    raise Fallo('Contraseña no establecida')


def authelia(*args):
    return ejecutar(['docker', 'exec', 'authelia', 'authelia', *args, '--config', '/config/configuration.yml'],
                    comprobar=False, capturar=True)


def cmd_user(a):
    comprobar_root()
    d = leer_usuarios()
    u = d['users']
    if a.accion == 'list':
        if not u:
            print('No hay usuarios.')
        for nombre, datos in u.items():
            print(f'  {nombre:16} {datos.get("displayname", "")}  {datos.get("email", "")}'
                  f'{"  (desactivado)" if datos.get("disabled") else ""}')
        return
    nombre = (a.usuario or '').strip().lower()
    if not re.match(r'^[a-z][a-z0-9._-]{1,31}$', nombre):
        raise Fallo('Usuario no válido (minúsculas, números, punto, guion; empieza por letra)')
    if a.accion == 'add':
        if nombre in u:
            raise Fallo(f'«{nombre}» ya existe (para cambiar la contraseña: srv user passwd {nombre})')
        visible = a.nombre or preguntar('Nombre visible', nombre.capitalize())
        email = a.email or preguntar('Correo (solo para identificarte; no se envían correos)', f'{nombre}@servidor.local')
        u[nombre] = {'disabled': False, 'displayname': visible, 'password': hash_clave(pedir_clave()),
                     'email': email, 'groups': ['admins']}
        guardar_usuarios(d)
        ok(f'Usuario «{nombre}» creado. Al entrar por primera vez te pedirá dar de alta el segundo factor; '
           f'el código de verificación lo ves con: sudo srv auth codigo')
    elif a.accion == 'passwd':
        if nombre not in u:
            raise Fallo(f'No existe «{nombre}»')
        u[nombre]['password'] = hash_clave(pedir_clave())
        guardar_usuarios(d)
        ok(f'Contraseña de «{nombre}» cambiada')
    elif a.accion == 'del':
        if nombre not in u:
            raise Fallo(f'No existe «{nombre}»')
        if len([x for x in u.values() if not x.get('disabled')]) <= 1 and not u[nombre].get('disabled'):
            raise Fallo('Es el último usuario activo; crea otro antes de borrarlo')
        del u[nombre]
        guardar_usuarios(d)
        ok(f'«{nombre}» borrado')
    elif a.accion == 'reset-2fa':
        if nombre not in u:
            raise Fallo(f'No existe «{nombre}»')
        r1 = authelia('storage', 'user', 'totp', 'delete', nombre)
        r2 = authelia('storage', 'user', 'webauthn', 'delete', nombre, '--all')
        if r1.returncode and r2.returncode:
            aviso((r1.stderr or r1.stdout).strip())
        ok(f'Segundo factor de «{nombre}» borrado: al entrar lo volverá a dar de alta')


def cmd_auth(a):
    comprobar_root()
    f = AUTHELIA + '/config/notification.txt'
    if not os.path.exists(f):
        print('Aún no hay ningún aviso de Authelia. Aparece al dar de alta el segundo factor desde el portal.')
        return
    texto = open(f, encoding='utf-8').read()
    print(texto[-3000:])


# ───────────────────────── copias ─────────────────────────
def cmd_copias(a):
    comprobar_root()
    c = leer_conf()
    remoto = c.get('COPIAS_REMOTO', '')
    local_n = int(c.get('COPIAS_LOCAL', '7'))
    remoto_n = int(c.get('COPIAS_REMOTAS', '30'))
    rc = ['rclone', '--config', RCLONE_CONF]
    if a.accion == 'configurar':
        print('Se configura un remoto de rclone llamado «gdrive» (Google Drive, solo los archivos que cree rclone).')
        print('En un servidor sin navegador, rclone te dirá que ejecutes «rclone authorize "drive"» en tu PC y pegues el resultado.')
        ejecutar(rc + ['config', 'create', 'gdrive', 'drive', 'scope=drive.file', 'config_is_local=false'],
                 comprobar=False)
        ejecutar(rc + ['lsd', 'gdrive:'], capturar=True)
        destino = preguntar('Carpeta de Drive para las copias', 'gdrive:servidor-casa-copias')
        fijar_conf('COPIAS_REMOTO', destino)
        ok(f'Copias a {destino}')
        return
    if a.accion == 'estado':
        print(f'Locales ({COPIAS_DIR}, se guardan {local_n}):')
        for f in sorted(os.listdir(COPIAS_DIR)) if os.path.isdir(COPIAS_DIR) else []:
            print(f'  {f}  {os.path.getsize(os.path.join(COPIAS_DIR, f)) // 1024} KB')
        if remoto:
            print(f'\nEn {remoto} (se guardan {remoto_n}):')
            ejecutar(rc + ['lsl', remoto], comprobar=False)
        else:
            aviso('Sin copia fuera del servidor: sudo srv copias configurar')
        ejecutar(['systemctl', 'list-timers', 'srv-copias.timer', '--no-pager'], comprobar=False)
        return
    # ahora
    if not os.path.exists(CLAVE_COPIAS):
        raise Fallo(f'Falta la contraseña de cifrado de las copias ({CLAVE_COPIAS}). Ejecuta install.sh.')
    rutas = [ETC, R('/etc/caddy')]
    for s in cargar_servicios().values():
        rutas += s.get('datos') or []
    rutas = [p for p in dict.fromkeys(rutas) if os.path.exists(p)]
    os.makedirs(COPIAS_DIR, mode=0o700, exist_ok=True)
    marca = datetime.datetime.now().strftime('%Y%m%d-%H%M%S')
    with tempfile.TemporaryDirectory(prefix='srv-copia-') as tmp:
        # Authelia: la base de datos se copia en caliente de forma consistente
        db = AUTHELIA + '/config/db.sqlite3'
        if os.path.exists(db):
            os.makedirs(tmp + '/authelia', exist_ok=True)
            ejecutar(['sqlite3', db, f".backup '{tmp}/authelia/db.sqlite3'"])
            for f in ('configuration.yml', 'users.yml'):
                if os.path.exists(f'{AUTHELIA}/config/{f}'):
                    shutil.copy2(f'{AUTHELIA}/config/{f}', f'{tmp}/authelia/{f}')
            shutil.copytree(AUTHELIA + '/secrets', tmp + '/authelia/secrets')
        destino = os.path.join(COPIAS_DIR, f'srv-{marca}.tar.gz.gpg')
        paquete = os.path.join(COPIAS_DIR, f'.srv-{marca}.tar.gz')
        tar = ['tar', '--warning=no-file-changed', '-czf', paquete, '-C', tmp, '.'] + [
            x for p in rutas for x in ('-C', '/', p.lstrip('/'))]
        r = ejecutar(tar, comprobar=False)
        # tar devuelve 1 si algún archivo cambió mientras se copiaba: la copia vale igual
        if r.returncode not in (0, 1):
            if os.path.exists(paquete):
                os.unlink(paquete)
            raise Fallo('No se pudo hacer la copia (tar)')
        try:
            ejecutar(['gpg', '--batch', '--yes', '--symmetric', '--cipher-algo', 'AES256',
                      '--pinentry-mode', 'loopback', '--passphrase-file', CLAVE_COPIAS, '-o', destino + '.tmp', paquete])
        finally:
            os.unlink(paquete)
        os.replace(destino + '.tmp', destino)
    # comprobar que se descifra
    ejecutar(['bash', '-o', 'pipefail', '-c',
              f'gpg --batch -q --pinentry-mode loopback --passphrase-file {shlex.quote(CLAVE_COPIAS)} -d {shlex.quote(destino)} | tar -tzf - >/dev/null'])
    ok(f'Copia {os.path.basename(destino)} ({os.path.getsize(destino) // 1024} KB) · {", ".join(rutas)}')
    copias = sorted(f for f in os.listdir(COPIAS_DIR) if f.startswith('srv-') and f.endswith('.gpg'))
    for viejo in copias[:-local_n]:
        os.unlink(os.path.join(COPIAS_DIR, viejo))
    if remoto:
        ejecutar(rc + ['copy', destino, remoto])
        lista = ejecutar(rc + ['lsf', remoto], capturar=True).stdout.split()
        lista = sorted(f for f in lista if f.startswith('srv-') and f.endswith('.gpg'))
        for viejo in lista[:-remoto_n]:
            ejecutar(rc + ['deletefile', f'{remoto.rstrip("/")}/{viejo}'], comprobar=False)
        ok(f'Subida a {remoto}')
    else:
        aviso('Copia solo en este servidor. Para Drive: sudo srv copias configurar')


def fijar_conf(clave, valor):
    lineas = open(CONF, encoding='utf-8').read().splitlines() if os.path.exists(CONF) else []
    nuevas, hecho = [], False
    for linea in lineas:
        if linea.split('=', 1)[0].strip() == clave:
            nuevas.append(f'{clave}={valor}')
            hecho = True
        else:
            nuevas.append(linea)
    if not hecho:
        nuevas.append(f'{clave}={valor}')
    escribir_seguro(CONF, '\n'.join(nuevas) + '\n', 0o600)


# ───────────────────────── línea de órdenes ─────────────────────────
def opciones_servicio(p, obligatorio=False):
    p.add_argument('--nombre')
    p.add_argument('--descripcion')
    p.add_argument('--puerto', type=int, required=obligatorio)
    g = p.add_mutually_exclusive_group(required=False)
    g.add_argument('--ruta', help='/algo en el puerto 443')
    g.add_argument('--raiz', type=int, choices=RAICES, help='la app entera en la raíz de 8443 o 10000')
    p.add_argument('--salud', help='ruta local que responde 200, p. ej. /api/health')
    p.add_argument('--publico', action='store_true', help='sin el login del portal (la app tiene el suyo)')
    p.add_argument('--libre', help='subrutas sin portal, separadas por comas: /s/,/output')
    p.add_argument('--privado', help='con --publico: subrutas que sí pasan por el portal: /admin')
    p.add_argument('--sin-quitar-prefijo', action='store_true', help='la app ya espera su /ruta (no se le quita)')
    p.add_argument('--datos', help='carpetas de datos para la copia, separadas por comas')
    p.add_argument('--sin-portal', action='store_true', help='no mostrarla en el portal')
    p.add_argument('--repo', help='dueño/repo de GitHub (se clona con clave de despliegue)')
    p.add_argument('--rama')
    p.add_argument('--prerequisitos')
    p.add_argument('--instalar')
    p.add_argument('--actualizar')
    p.add_argument('--nota')


def main(argv=None):
    p = argparse.ArgumentParser(prog='srv', description='Gestor del servidor de casa')
    p.add_argument('--version', action='version', version=f'srv {VERSION}')
    sp = p.add_subparsers(dest='orden', required=True)
    sp.add_parser('list', help='servicios y su estado').set_defaults(f=cmd_list)
    sp.add_parser('estado', help='resumen de todo').set_defaults(f=cmd_estado)
    x = sp.add_parser('install', help='instalar una app (receta o repo)')
    x.add_argument('id')
    opciones_servicio(x)
    x.set_defaults(f=cmd_install)
    x = sp.add_parser('add', help='registrar una app ya instalada')
    x.add_argument('id')
    opciones_servicio(x)
    x.set_defaults(f=cmd_add)
    x = sp.add_parser('enlace', help='enlace secreto de solo lectura de una app')
    x.add_argument('id')
    x.add_argument('--nuevo', action='store_true', help='cambiar la clave (el enlace anterior deja de valer)')
    x.set_defaults(f=cmd_enlace)
    x = sp.add_parser('remove', help='dejar de publicar (no borra datos)')
    x.add_argument('id')
    x.set_defaults(f=cmd_remove)
    x = sp.add_parser('update', help='actualizar: <id>, todo o kit')
    x.add_argument('id')
    x.add_argument('--forzar', action='store_true', help='reinstalar aunque no haya cambios')
    x.set_defaults(f=cmd_update)
    x = sp.add_parser('rollback', help='volver a la versión anterior')
    x.add_argument('id')
    x.add_argument('--commit')
    x.set_defaults(f=cmd_rollback)
    x = sp.add_parser('render', help='regenerar Caddyfile y portal')
    x.add_argument('--sin-funnel', action='store_true', help=argparse.SUPPRESS)
    x.set_defaults(f=lambda a: (comprobar_root(), render(con_funnel=not a.sin_funnel)))
    sp.add_parser('funnel', help='aplicar la publicación en Funnel').set_defaults(f=lambda a: (comprobar_root(), funnel()))
    x = sp.add_parser('user', help='usuarios del portal')
    x.add_argument('accion', choices=['add', 'passwd', 'del', 'list', 'reset-2fa'])
    x.add_argument('usuario', nargs='?')
    x.add_argument('--nombre')
    x.add_argument('--email')
    x.set_defaults(f=cmd_user)
    x = sp.add_parser('auth', help='avisos de Authelia')
    x.add_argument('accion', choices=['codigo'])
    x.set_defaults(f=cmd_auth)
    x = sp.add_parser('copias', help='copias de seguridad')
    x.add_argument('accion', choices=['ahora', 'estado', 'configurar'])
    x.set_defaults(f=cmd_copias)
    a = p.parse_args(argv)
    if a.orden == 'user' and a.accion != 'list' and not a.usuario:
        p.error('falta el usuario')
    try:
        a.f(a)
    except Fallo as e:
        print(f'✗ {e}', file=sys.stderr)
        return 1
    except KeyboardInterrupt:
        print('\nCancelado.', file=sys.stderr)
        return 130
    return 0


if __name__ == '__main__':
    sys.exit(main())

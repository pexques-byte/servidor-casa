#!/usr/bin/env python3
# Pruebas de srv sin tocar el sistema: todo vive en una carpeta temporal (SRV_RAIZ).
#   python3 pruebas/prueba_srv.py
import os
import shutil
import socket
import subprocess
import sys
import tempfile
import threading

KIT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
TMP = tempfile.mkdtemp(prefix='srv-prueba-')
os.environ['SRV_RAIZ'] = TMP
os.environ['SRV_KIT'] = KIT
sys.path.insert(0, KIT)
import srv  # noqa: E402

HOST = 'casa.tail1234.ts.net'
fallos = 0


def comprueba(cond, texto):
    global fallos
    print(('  ✓ ' if cond else '  ✗ ') + texto)
    if not cond:
        fallos += 1


def srv_(*args):
    return srv.main(list(args))


def preparar():
    os.makedirs(srv.SERVICIOS)
    with open(srv.CONF, 'w') as f:
        f.write(f'HOST={HOST}\nCOPIAS_REMOTO=\n')
    for r in ('cockpit', 'querubino', 'flowgraph', 'vaultwarden-copias'):
        shutil.copy(os.path.join(KIT, 'recetas', r + '.yml'), os.path.join(srv.SERVICIOS, r + '.yml'))
    v = srv.cargar_receta('vaultwarden')
    v.pop('incluye')
    srv.guardar_servicio('vaultwarden', v)


def prueba_recetas():
    print('Recetas')
    for f in sorted(os.listdir(os.path.join(KIT, 'recetas'))):
        r = srv.cargar_receta(f[:-4])
        r.pop('incluye', None)
        try:
            srv.validar(f[:-4], r)
            comprueba(True, f)
        except srv.Fallo as e:
            comprueba(False, f'{f}: {e}')


def prueba_render():
    print('Caddyfile y portal')
    comprueba(srv_('render') == 0, 'render sin errores')
    c = open(srv.CADDYFILE).read()
    comprueba('@@' not in c, 'sin marcas sin sustituir')
    comprueba(c.count('http://:8080 {') == 1 and 'http://:8081 {' in c and 'http://:8082 {' in c, 'tres sitios')
    # Querubino: libre /s/ y /c/ sin portal, resto con portal, prefijo quitado
    bloque_s = c.split('handle /querubino/s/* {')[1].split('\n\t}')[0]
    comprueba('import portal' not in bloque_s and 'uri strip_prefix /querubino' in bloque_s, 'Querubino /s/ sin portal y sin prefijo')
    comprueba('handle /querubino/c/* {' in c, 'Querubino /c/ libre')
    bloque_q = c.split('handle /querubino/* {')[1].split('\n\t}')[0]
    comprueba(bloque_q.index('import portal') < bloque_q.index('uri strip_prefix') < bloque_q.index('import arriba 127.0.0.1:8110'),
              'Querubino: portal → quitar prefijo → app, en ese orden')
    comprueba('redir /querubino /querubino/ 308' in c, 'Querubino: /querubino → /querubino/')
    # Vaultwarden: público salvo /admin, sin quitar prefijo
    bloque_v = c.split('handle /vault/* {')[1].split('\n\t}')[0]
    comprueba('import portal' not in bloque_v and 'strip_prefix' not in bloque_v, 'Vaultwarden sin portal y con su /vault')
    for m in ('handle /vault/admin {', 'handle /vault/admin/* {'):
        b = c.split(m)[1].split('\n\t}')[0]
        comprueba('import portal' in b, f'{m.split()[1]} con portal')
    # Cockpit: con portal y sin quitar /cockpit
    bloque_c = c.split('handle /cockpit/* {')[1].split('\n\t}')[0]
    comprueba('import portal' in bloque_c and 'strip_prefix' not in bloque_c, 'Cockpit con portal y su /cockpit')
    # FlowGraph en la raíz de 8443 con portal y host con puerto
    s8081 = c.split('http://:8081 {')[1].split('\n}\n')[0]
    comprueba(f'import portal {HOST}:8443' in s8081 and 'import arriba 127.0.0.1:8090 casa.tail1234.ts.net:8443' in s8081,
              'FlowGraph en :8443 con portal y X-Forwarded-Host con puerto')
    s8082 = c.split('http://:8082 {')[1]
    k = srv.secreto('flowgraph')
    comprueba(len(k) >= 30 and oct(os.stat(os.path.join(srv.SECRETOS, 'flowgraph')).st_mode & 0o777) == '0o600', 'clave del enlace creada (600)')
    comprueba(f'{{query.k}} == "{k}" || {{cookie.srv_k_flowgraph}} == "{k}"' in s8082, ':10000 exige la clave (URL o cookie)')
    comprueba('method GET HEAD' in s8082 and 'method POST' in s8082 and 'path_regexp ^/socket' in s8082.split('@envio {')[1].split('\n\t}')[0],
              ':10000 solo lectura (POST solo para el socket)')
    comprueba('import portal' not in s8082 and 'import arriba 127.0.0.1:8090 casa.tail1234.ts.net:10000' in s8082, ':10000 sin portal, a FlowGraph')
    comprueba(s8082.rstrip().rstrip('}').rstrip().endswith('respond 404\n\t}') or 'handle {\n\t\trespond 404' in s8082, ':10000 sin clave → 404')
    comprueba('Set-Cookie "srv_k_flowgraph=' in s8082 and 'Secure; HttpOnly' in s8082, 'la clave queda en una cookie segura')
    comprueba(k not in p_portal(), 'la clave no aparece en el portal')
    abre = sum(l.rstrip().endswith('{') for l in c.splitlines())
    cierra = sum(l.strip() == '}' for l in c.splitlines())
    comprueba(abre == cierra, f'bloques equilibrados ({abre}/{cierra})')
    p = open(os.path.join(srv.PORTAL, 'index.html')).read()
    comprueba(f'https://{HOST}/querubino/' in p and f'https://{HOST}:8443/' in p and f'https://{HOST}/vault/' in p, 'portal con las URLs')
    comprueba('Login propio' in p, 'Vaultwarden marcado como login propio')


def p_portal():
    return open(os.path.join(srv.PORTAL, 'index.html')).read()


def prueba_enlace():
    print('Enlace secreto')
    import io
    import contextlib
    salida = io.StringIO()
    with contextlib.redirect_stdout(salida):
        r = srv_('enlace', 'flowgraph')
    k = srv.secreto('flowgraph')
    comprueba(r == 0 and f'https://{HOST}:10000/output/?k={k}' in salida.getvalue(), 'srv enlace flowgraph da la URL')
    comprueba(srv_('enlace', 'querubino') == 1, 'srv enlace en una app sin enlace avisa')
    with contextlib.redirect_stdout(io.StringIO()):
        srv_('enlace', 'flowgraph', '--nuevo')
    k2 = srv.secreto('flowgraph')
    c = open(srv.CADDYFILE).read()
    comprueba(k2 != k and k2 in c and k not in c, '--nuevo cambia la clave y el Caddyfile')
    otro = {'puerto': 9998, 'raiz': 10000}
    try:
        srv.validar('otra', otro, {**srv.cargar_servicios(), 'otra': otro})
        comprueba(False, 'rechaza otra app en :10000 (ocupado por el enlace)')
    except srv.Fallo:
        comprueba(True, 'rechaza otra app en :10000 (ocupado por el enlace)')
    for mal in ({'raiz': 8443, 'inicio': '/o/', 'rutas': ['^/o']}, {'raiz': 10000, 'inicio': '/o/', 'rutas': ['/o']},
                {'raiz': 10000, 'inicio': '/o/', 'rutas': ['^/o"x']}, {'raiz': 10000, 'inicio': '/o/', 'rutas': []}):
        s = {'puerto': 9998, 'raiz': 8443, 'enlace_secreto': mal}
        try:
            srv.validar('x', s)
            comprueba(False, f'rechaza enlace mal formado {mal}')
        except srv.Fallo:
            comprueba(True, f'rechaza enlace mal formado ({list(mal.values())[2] if len(mal) > 2 else mal})')


def prueba_validacion():
    print('Validación')
    casos = [
        ({'puerto': 1, 'ruta': '/querubino'}, 'ruta repetida'),
        ({'puerto': 9999, 'ruta': '/auth'}, 'ruta reservada'),
        ({'puerto': 9999, 'ruta': '/a/b'}, 'ruta con dos niveles'),
        ({'puerto': 9999, 'raiz': 8443}, 'raíz ocupada'),
        ({'puerto': 9999, 'raiz': 10000}, 'raíz ocupada por un enlace secreto'),
        ({'puerto': 9999, 'raiz': 9000}, 'raíz no permitida'),
        ({'puerto': 8110, 'ruta': '/otra'}, 'puerto interno repetido'),
        ({'puerto': 9999}, 'sin ruta ni raíz'),
        ({'puerto': 9999, 'ruta': '/x', 'raiz': 10000}, 'ruta y raíz a la vez'),
        ({'puerto': 9999, 'ruta': '/x', 'libre': ['s/']}, 'libre sin /'),
        ({'puerto': 9999, 'ruta': '/x', 'privado': ['/a']}, 'privado sin público'),
        ({'puerto': True, 'ruta': '/x'}, 'puerto booleano'),
        ({'puerto': 9999, 'ruta': '/x', 'raro': 1}, 'campo desconocido'),
    ]
    for s, texto in casos:
        try:
            srv.validar('nueva', s, {**srv.cargar_servicios(), 'nueva': s})
            comprueba(False, f'rechaza {texto}')
        except srv.Fallo:
            comprueba(True, f'rechaza {texto}')
    comprueba(srv_('add', 'biblioteca', '--puerto', '8130', '--ruta', '/biblioteca', '--salud', '/api/salud') == 0, 'srv add biblioteca')
    c = open(srv.CADDYFILE).read()
    comprueba('handle /biblioteca/* {' in c, 'biblioteca en el Caddyfile')
    comprueba(srv_('remove', 'biblioteca') == 0 and 'biblioteca' not in open(srv.CADDYFILE).read(), 'srv remove biblioteca')


class Escucha:
    """Un puerto TCP que acepta conexiones (hace de app «arrancada»)."""
    def __init__(self):
        self.s = socket.socket()
        self.s.bind(('127.0.0.1', 0))
        self.s.listen(8)
        self.puerto = self.s.getsockname()[1]
        threading.Thread(target=self._bucle, daemon=True).start()

    def _bucle(self):
        while True:
            try:
                c, _ = self.s.accept()
                c.close()
            except OSError:
                return


def git(*a, cwd):
    subprocess.run(['git', '-c', 'user.name=p', '-c', 'user.email=p@p', *a], cwd=cwd, check=True, capture_output=True)


def prueba_update():
    print('Actualizar y volver atrás')
    origen = os.path.join(TMP, 'origen')
    os.makedirs(origen)
    git('init', '-q', '-b', 'main', cwd=origen)

    def version(n, rota=False):
        with open(os.path.join(origen, 'actualizar.sh'), 'w') as f:
            f.write(f'echo v{n} > version.txt\n' + ('exit 1\n' if rota else ''))
        git('add', '-A', cwd=origen)
        git('commit', '-q', '-m', f'v{n}', cwd=origen)
        return subprocess.run(['git', 'rev-parse', '--short=12', 'HEAD'], cwd=origen, capture_output=True, text=True).stdout.strip()

    v1 = version(1)
    e = Escucha()
    comprueba(srv_('install', 'demo', '--repo', origen, '--puerto', str(e.puerto), '--ruta', '/demo',
                   '--instalar', 'bash actualizar.sh', '--actualizar', 'bash actualizar.sh') == 0, 'srv install demo (repo local)')
    d = srv.cargar_servicios()['demo']['dir']
    comprueba(srv.commit(d) == v1 and open(os.path.join(d, 'version.txt')).read().strip() == 'v1', 'instalada la v1')
    comprueba(srv_('update', 'demo') == 0, 'sin cambios: «al día»')
    version(2, rota=True)
    comprueba(srv_('update', 'demo') == 1, 'v2 rota: srv update avisa del fallo')
    comprueba(srv.commit(d) == v1, 'v2 rota: ha vuelto sola a la v1')
    v3 = version(3)
    comprueba(srv_('update', 'demo') == 0 and srv.commit(d) == v3, 'v3: actualizada')
    comprueba(srv_('rollback', 'demo') == 0 and srv.commit(d) == v1, 'rollback: a la anterior (v1)')
    comprueba(srv_('update', 'demo') == 0 and srv.commit(d) == v3, 'update tras rollback: otra vez en la v3')
    with open(os.path.join(d, 'actualizar.sh'), 'a') as f:
        f.write('# cambio local\n')
    comprueba(srv_('update', 'demo', '--forzar') == 1, 'cambios locales: no actualiza')
    srv_('remove', 'demo')


def prueba_usuarios():
    print('Usuarios del portal')
    os.environ['SRV_CLAVE'] = 'una-clave-muy-larga'
    comprueba(srv_('user', 'add', 'aitor', '--nombre', 'Aitor', '--email', 'a@b.c') == 0, 'alta')
    u = srv.leer_usuarios()['users']['aitor']
    from argon2 import PasswordHasher
    comprueba(u['password'].startswith('$argon2id$v=19$m=65536,t=3,p=4$'), 'hash argon2id con los parámetros de Authelia')
    comprueba(PasswordHasher().verify(u['password'], 'una-clave-muy-larga'), 'el hash verifica')
    comprueba(oct(os.stat(srv.USUARIOS).st_mode & 0o777) == '0o600', 'users.yml con permisos 600')
    comprueba(srv_('user', 'add', 'aitor') == 1, 'no duplica')
    comprueba(srv_('user', 'del', 'aitor') == 1, 'no borra el último usuario activo')
    os.environ['SRV_CLAVE'] = 'corta'
    comprueba(srv_('user', 'add', 'otro', '--nombre', 'Otro', '--email', 'o@b.c') == 1, 'rechaza clave corta')
    del os.environ['SRV_CLAVE']


def prueba_copias():
    print('Copias')
    if not shutil.which('gpg'):
        print('  (sin gpg: se salta)')
        return
    datos = srv.R('/var/lib/querubino')
    os.makedirs(datos)
    open(os.path.join(datos, 'db.json'), 'w').write('{"ok":1}')
    q = srv.cargar_servicios()['querubino']
    q['datos'] = [datos]
    srv.guardar_servicio('querubino', q)
    open(srv.CLAVE_COPIAS, 'w').write('clave-de-copias-larga')
    comprueba(srv_('copias', 'ahora') == 0, 'copia hecha y verificada')
    f = [x for x in os.listdir(srv.COPIAS_DIR) if x.endswith('.gpg')]
    comprueba(len(f) == 1, 'un archivo cifrado')
    r = subprocess.run(f'gpg --batch -q --passphrase-file {srv.CLAVE_COPIAS} -d {srv.COPIAS_DIR}/{f[0]} | tar -tzf -',
                       shell=True, capture_output=True, text=True)
    comprueba(datos.lstrip('/') + '/db.json' in r.stdout and 'etc/srv/srv.conf' in r.stdout, 'contiene datos de las apps y /etc/srv')


if __name__ == '__main__':
    try:
        preparar()
        prueba_recetas()
        prueba_render()
        prueba_enlace()
        prueba_validacion()
        prueba_update()
        prueba_usuarios()
        prueba_copias()
    finally:
        shutil.rmtree(TMP, ignore_errors=True)
    print(f'\n{"TODO BIEN" if not fallos else f"{fallos} FALLOS"}')
    sys.exit(1 if fallos else 0)

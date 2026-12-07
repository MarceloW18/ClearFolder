# -*- coding: utf-8 -*-
"""FolderCop: recomendaciones de organización para Windows 10/11.
Ejecutar con pythonw.exe. Dependencias: watchdog, pystray, Pillow, winotify.
"""
from __future__ import annotations

import ctypes
import hashlib
import json
import logging
import os
import random
import re
import secrets
import sqlite3
import stat
import subprocess
import sys
import threading
import time
import uuid
from collections import Counter
from logging.handlers import RotatingFileHandler
from pathlib import Path

APP = 'FolderCop'
PROTOCOL = 'foldercop-action'
DATA = Path(os.environ.get('LOCALAPPDATA', str(Path.home()))) / APP
CONFIG = DATA / 'config.json'
PIPE = r'\\.\pipe\FolderCop-' + hashlib.sha256(str(DATA).casefold().encode()).hexdigest()[:24]
TEMP_EXT = {'.crdownload', '.tmp', '.part', '.download', '.partial', '.opdownload'}
IGNORE_NAMES = {'desktop.ini', 'thumbs.db', '.ds_store'}
CATEGORIES = {
    'Imágenes': {'.png', '.jpg', '.jpeg', '.gif', '.webp', '.svg', '.bmp', '.ico', '.heic', '.heif', '.tif', '.tiff', '.avif', '.raw', '.dng', '.psd'},
    'Documentos': {'.pdf', '.doc', '.docx', '.xls', '.xlsx', '.ppt', '.pptx', '.txt', '.csv', '.md', '.odt', '.ods', '.odp', '.rtf', '.epub', '.tsv', '.docm', '.xlsm', '.pptm', '.log'},
    'Comprimidos': {'.zip', '.rar', '.7z', '.tar', '.gz', '.bz2', '.xz', '.tgz', '.tbz2', '.zst', '.cab'},
    'Videos': {'.mp4', '.mkv', '.avi', '.mov', '.wmv', '.webm', '.m4v', '.mpg', '.mpeg', '.flv', '.3gp', '.m2ts'},
    'Audio': {'.mp3', '.wav', '.ogg', '.flac', '.m4a', '.aac', '.wma', '.opus', '.aiff', '.mid', '.midi'},
    'Instaladores': {'.exe', '.msi', '.bat', '.iso', '.apk', '.msix', '.appx', '.msixbundle', '.appxbundle', '.msp', '.cmd'},
    'Código': {'.py', '.pyw', '.js', '.jsx', '.html', '.htm', '.css', '.json', '.java', '.cpp', '.c', '.h', '.hpp', '.ts', '.tsx', '.rs', '.go', '.cs', '.php', '.rb', '.sql', '.sh', '.ps1', '.vb', '.bas', '.frm', '.xml', '.yaml', '.yml', '.toml', '.ini', '.ipynb', '.kt', '.swift', '.lua', '.vue', '.svelte'},
}
EXTENSIONS = {ext: cat for cat, exts in CATEGORIES.items() for ext in exts}
MIN_FILES = 3
# Se usa aritmética entera: 60% exacto, sin errores de redondeo.
QUIET_SECONDS = 0.6
MAX_WAIT = 120.0
ACTION_TTL = 24 * 60 * 60
TOKEN_RE = re.compile(r'foldercop-action:([0-9a-f]{32}):(category|downloads)\Z')
SARCASTIC = (
    'Esta carpeta se especializa en {dominant}. Su nuevo archivo de {category} parece no haber recibido el memorando.',
    'El orden de esta carpeta es bastante claro: {dominant}. El nuevo archivo de {category} propone una excepción innecesaria.',
    'Aquí predominan los archivos de {dominant}. Conviene evitar que {category} inaugure una crisis administrativa.',
    'La carpeta tiene una organización respetable de {dominant}. Un archivo de {category} acaba de cuestionarla.',
)
LOG = logging.getLogger(APP)


def configure_logging():
    DATA.mkdir(parents=True, exist_ok=True)
    LOG.setLevel(logging.INFO)
    if not LOG.handlers:
        handler = RotatingFileHandler(DATA / 'foldercop.log', maxBytes=256_000, backupCount=1, encoding='utf-8')
        handler.setFormatter(logging.Formatter('%(asctime)s %(levelname)s %(message)s'))
        LOG.addHandler(handler)


def key(path):
    return os.path.normcase(os.path.abspath(os.fspath(path)))


def ignored(path):
    return (path.name.casefold() in IGNORE_NAMES or path.name.startswith('~$')
            or path.suffix.casefold() in TEMP_EXT)


def category_of(path):
    return EXTENSIONS.get(Path(path).suffix.casefold())


def regular_stat(path):
    try:
        s = path.lstat()
        if not stat.S_ISREG(s.st_mode) or getattr(s, 'st_file_attributes', 0) & 0x400:
            return None  # no seguir enlaces ni puntos de reanálisis
        return s
    except OSError:
        return None


def identity(path, s):
    # Windows: st_birthtime_ns (Python reciente); st_ctime_ns en versiones antiguas.
    birth = getattr(s, 'st_birthtime_ns', s.st_ctime_ns)
    return (key(path) if not s.st_ino else '', str(s.st_dev), str(s.st_ino), str(birth))


def folder_pattern(new_path):
    """Devuelve (categoría dominante o None, número de archivos previos).
    Los formatos no reconocidos cuentan en el total, no en una familia.
    """
    counts = Counter()
    total = 0
    with os.scandir(new_path.parent) as entries:
        for entry in entries:
            path = Path(entry.path)
            if key(path) == key(new_path) or ignored(path):
                continue
            try:
                if not entry.is_file(follow_symlinks=False):
                    continue
            except OSError:
                continue
            total += 1
            category = category_of(path)
            if category:
                counts[category] += 1
    if total >= MIN_FILES and counts:
        category, count = counts.most_common(1)[0]
        if count * 100 >= total * 60:
            return category, total
    return None, total


def recommendation(path, downloads):
    """A: categoría distinta. B: sin patrón y fuera de Descargas."""
    category = category_of(path)
    if category is None or ignored(path):
        return None
    dominant, _ = folder_pattern(path)
    in_downloads = key(path.parent) == key(downloads)
    if dominant:
        if dominant == category:
            return None
        targets = {'category': downloads / category}
        if not in_downloads:
            targets['downloads'] = downloads
        # Si ya está en su destino, no ofrecer un movimiento inútil.
        targets = {action: dest for action, dest in targets.items() if key(dest) != key(path.parent)}
        if not targets:
            return None
        return ('A', category, random.choice(SARCASTIC).format(dominant=dominant, category=category), targets)
    if not in_downloads:
        return ('B', category, 'Esta carpeta no tiene un patrón claro. ¿Prefiere enviar el archivo a Descargas antes de que se convierta en un misterio de archivo?', {'downloads': downloads})
    return None


def known_folder(guid, fallback):
    from ctypes import wintypes
    raw = (ctypes.c_ubyte * 16).from_buffer_copy(uuid.UUID(guid).bytes_le)
    out = ctypes.c_void_p()
    sh = ctypes.windll.shell32.SHGetKnownFolderPath
    sh.argtypes = [ctypes.c_void_p, wintypes.DWORD, wintypes.HANDLE, ctypes.POINTER(ctypes.c_void_p)]
    sh.restype = ctypes.c_long
    free = ctypes.windll.ole32.CoTaskMemFree
    free.argtypes = [ctypes.c_void_p]
    try:
        if sh(ctypes.byref(raw), 0, None, ctypes.byref(out)) == 0 and out.value:
            return Path(ctypes.wstring_at(out.value))
    finally:
        if out.value:
            free(out)
    return fallback


def load_config():
    downloads = known_folder('374DE290-123F-4565-9164-39C4925E467B', Path.home() / 'Downloads')
    desktop = known_folder('B4BFCC3A-DB2C-424C-B029-7FE99A87C641', Path.home() / 'Desktop')
    defaults = {'watch_folders': [str(downloads), str(desktop)], 'main_folder': str(downloads)}
    if not CONFIG.exists():
        CONFIG.write_text(json.dumps(defaults, ensure_ascii=False, indent=2), encoding='utf-8')
    try:
        settings = json.loads(CONFIG.read_text(encoding='utf-8'))
        items = settings.get('watch_folders', defaults['watch_folders'])
        if not isinstance(items, list) or not all(isinstance(x, str) for x in items):
            raise ValueError('watch_folders debe ser una lista de rutas')
        main = settings.get('main_folder', str(downloads))
        if not isinstance(main, str):
            raise ValueError('main_folder debe ser una ruta')
    except (OSError, ValueError, AttributeError):
        LOG.exception('Configuración inválida; se usarán los valores predeterminados.')
        items, main = defaults['watch_folders'], str(downloads)
    def expand(s):
        return Path(os.path.abspath(os.path.expandvars(os.path.expanduser(s))))
    folders = {key(expand(s)): expand(s) for s in items}
    return downloads, list(folders.values()), expand(main)


def register_protocol():
    import winreg
    exe = Path(sys.executable)
    if exe.name.lower() == 'python.exe' and exe.with_name('pythonw.exe').is_file():
        exe = exe.with_name('pythonw.exe')
    script = Path(__file__).resolve()
    base = r'Software\Classes' + '\\' + PROTOCOL
    with winreg.CreateKey(winreg.HKEY_CURRENT_USER, base) as reg:
        winreg.SetValueEx(reg, '', 0, winreg.REG_SZ, 'URL:FolderCop action')
        winreg.SetValueEx(reg, 'URL Protocol', 0, winreg.REG_SZ, '')
    with winreg.CreateKey(winreg.HKEY_CURRENT_USER, base + r'\shell\open\command') as reg:
        command = (
            f'"{exe}" --action "%1"'
            if getattr(sys, 'frozen', False)
            else f'"{exe}" "{script}" --action "%1"'
        )
        winreg.SetValueEx(reg, '', 0, winreg.REG_SZ, command)


def forward_action(uri):
    """El proceso lanzado por Windows solo entrega el token; no crea otra bandeja."""
    if not TOKEN_RE.fullmatch(uri):
        return
    from multiprocessing.connection import Client
    try:
        with Client(PIPE, family='AF_PIPE') as conn:
            conn.send_bytes(uri.encode('ascii'))
    except (OSError, EOFError):
        LOG.info('Acción ignorada: FolderCop no está disponible.')


def one_instance():
    from ctypes import wintypes
    kernel = ctypes.WinDLL('kernel32', use_last_error=True)
    create = kernel.CreateMutexW
    create.argtypes = [ctypes.c_void_p, wintypes.BOOL, wintypes.LPCWSTR]
    create.restype = wintypes.HANDLE
    handle = create(None, False, 'Local\\' + PIPE.split('\\')[-1])
    error = ctypes.get_last_error()
    if not handle:
        raise ctypes.WinError(error)
    if error == 183:  # ERROR_ALREADY_EXISTS
        kernel.CloseHandle.argtypes = [wintypes.HANDLE]
        kernel.CloseHandle(handle)
        return None
    return handle  # Windows lo libera al finalizar el proceso.


def setup_notifications():
    import winotify
    # winotify 1.1.0 utiliza PowerShell. Forzamos CREATE_NO_WINDOW y evitamos
    # iniciar perfiles. El texto de usuario se escapa antes de llegar a la plantilla.
    def hidden_ps(*, file='', command=''):
        args = ['powershell.exe', '-NoProfile', '-NonInteractive']
        if file:
            args.extend(['-File', file])
        elif command:
            import base64
            encoded = base64.b64encode(command.encode('utf-16-le')).decode('ascii')
            args.extend(['-EncodedCommand', encoded])
        else:
            raise ValueError('No se recibió un comando')
        subprocess.Popen(args, stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                         stderr=subprocess.DEVNULL, creationflags=subprocess.CREATE_NO_WINDOW)
    winotify._run_ps = hidden_ps
    return winotify.Notification


def toast_text(text):
    # La plantilla de winotify contiene CDATA dentro de un here-string expandible.
    text = ''.join(c if ord(c) >= 32 else ' ' for c in str(text))
    return text.replace(']]>', ']] >').replace('`', '``').replace('$', '`$')


def movable(path):
    """Comprueba mediante Windows si otro proceso mantiene el archivo abierto."""
    from ctypes import wintypes
    k = ctypes.WinDLL('kernel32', use_last_error=True)
    create = k.CreateFileW
    create.argtypes = [wintypes.LPCWSTR, wintypes.DWORD, wintypes.DWORD, ctypes.c_void_p,
                       wintypes.DWORD, wintypes.DWORD, wintypes.HANDLE]
    create.restype = wintypes.HANDLE
    h = create(str(path), 0x80000000, 0, None, 3, 0x80, None)
    if h == ctypes.c_void_p(-1).value:
        return False
    k.CloseHandle.argtypes = [wintypes.HANDLE]
    k.CloseHandle(h)
    return True


def move_no_overwrite(source, folder):
    """MoveFileExW sin REPLACE_EXISTING; permite otras unidades sin sobrescribir."""
    from ctypes import wintypes
    folder.mkdir(parents=True, exist_ok=True)
    move = ctypes.WinDLL('kernel32', use_last_error=True).MoveFileExW
    move.argtypes = [wintypes.LPCWSTR, wintypes.LPCWSTR, wintypes.DWORD]
    move.restype = wintypes.BOOL
    for i in range(10_000):
        dest = folder / (source.name if not i else f'{source.stem} ({i}){source.suffix}')
        if os.path.lexists(dest):
            continue
        if move(str(source), str(dest), 0x2):  # MOVEFILE_COPY_ALLOWED
            if source.exists():
                raise OSError('Se copió el archivo, pero Windows no pudo retirar el original.')
            return dest
        error = ctypes.get_last_error()
        if error in (80, 183):
            continue
        raise ctypes.WinError(error)
    raise OSError('No se encontró un nombre de destino libre.')


class FolderCop:
    def __init__(self, downloads, folders, main_folder, notification):
        self.downloads, self.folders, self.main_folder = downloads, folders, main_folder
        self.notification = notification
        self.folder_keys = {key(folder) for folder in folders}
        self.cv = threading.Condition()
        self.active = True
        self.stopping = False
        self.pending = {}  # ruta -> (Path, siguiente comprobación, límite, firma previa)
        self.actions = {}  # token -> (ruta, identidad, destinos, caducidad)
        self.requests = []
        self.processed = set()
        self.observer = None
        self.watches = {}
        self.icon = None
        self.listener = None
        self.ready = threading.Event()
        self.worker = threading.Thread(target=self.work, daemon=True, name='FolderCop-worker')
        self.receiver = threading.Thread(target=self.receive, daemon=True, name='FolderCop-actions')

    def is_watched(self, path):
        parent = Path(key(path.parent))
        if parent.is_relative_to(Path(key(DATA))):
            return False
        return any(parent.is_relative_to(Path(root)) for root in self.folder_keys)

    def add(self, raw_path, modified=False):
        path = Path(raw_path)
        if not self.is_watched(path) or ignored(path) or category_of(path) is None:
            return
        k = key(path)
        now = time.monotonic()
        with self.cv:
            if self.stopping or not self.active or not self.is_watched(path):
                return
            old = self.pending.get(k)
            if modified and old is None:
                return  # nunca alertar por editar un archivo ya existente
            deadline = old[2] if old else now + MAX_WAIT
            self.pending[k] = (path, min(now + QUIET_SECONDS, deadline), deadline, None)
            self.cv.notify()

    def discard(self, raw_path):
        with self.cv:
            self.pending.pop(key(raw_path), None)
            self.cv.notify()

    def receive(self):
        from multiprocessing.connection import Listener
        try:
            with Listener(PIPE, family='AF_PIPE') as listener:
                self.listener = listener
                self.ready.set()
                while not self.stopping:
                    try:
                        with listener.accept() as conn:
                            if not conn.poll(2):
                                continue
                            msg = conn.recv_bytes(128).decode('ascii')
                        match = TOKEN_RE.fullmatch(msg)
                        if match:
                            with self.cv:
                                self.requests.append(match.groups())
                                self.cv.notify()
                    except (OSError, EOFError, UnicodeError):
                        if self.stopping:
                            break
                        LOG.warning('Solicitud de acción inválida o interrumpida.')
        except OSError:
            LOG.exception('No se pudo abrir el canal de acciones.')
        finally:
            self.ready.set()

    def work(self):
        try:
            with sqlite3.connect(DATA / 'processed.sqlite3') as db:
                db.execute('CREATE TABLE IF NOT EXISTS seen (path TEXT, dev TEXT, ino TEXT, birth TEXT, PRIMARY KEY(path,dev,ino,birth))')
                while True:
                    with self.cv:
                        while not self.stopping:
                            if self.requests:
                                task = ('action', self.requests.pop(0))
                                break
                            now = time.monotonic()
                            if self.pending:
                                k, record = min(self.pending.items(), key=lambda item: item[1][1])
                                if record[1] <= now:
                                    task = ('file', self.pending.pop(k))
                                    break
                                self.cv.wait(record[1] - now)
                            else:
                                self.cv.wait()  # sin sondeo ni bucle activo en reposo
                        if self.stopping:
                            return
                    try:
                        if task[0] == 'action':
                            self.perform_action(*task[1], db)
                        else:
                            self.inspect_file(task[1], db)
                    except Exception:
                        LOG.exception('Error procesando un evento; el servicio continúa.')
        except Exception:
            LOG.exception('No se pudo iniciar el procesador de eventos.')

    def mark(self, db, ident):
        self.processed.add(ident)
        db.execute('INSERT OR IGNORE INTO seen VALUES (?,?,?,?)', ident)
        db.commit()

    def seen(self, db, ident):
        return ident in self.processed or db.execute('SELECT 1 FROM seen WHERE path=? AND dev=? AND ino=? AND birth=?', ident).fetchone() is not None

    def inspect_file(self, record, db):
        path, _, deadline, previous = record
        s = regular_stat(path)
        if s is None or not self.active or not self.is_watched(path):
            return
        ident = identity(path, s)
        if self.seen(db, ident):
            return
        now = time.monotonic()
        signature = (s.st_size, s.st_mtime_ns, ident)
        if previous != signature or not movable(path):
            if now < deadline:
                with self.cv:
                    if self.active and not self.stopping and self.is_watched(path):
                        self.pending.setdefault(key(path), (path, min(now + QUIET_SECONDS, deadline), deadline, signature))
                        self.cv.notify()
            return  # no molestar con descargas incompletas o archivos bloqueados
        result = recommendation(path, self.downloads)
        with self.cv:
            if not self.active or self.stopping or not self.is_watched(path):
                return
            self.mark(db, ident)
        if result is None:
            return
        case, category, message, targets = result
        # Las acciones solo aceptan tokens emitidos por esta instancia, nunca rutas externas.
        now = time.monotonic()
        self.actions = {t: a for t, a in self.actions.items() if a[3] > now}
        token = secrets.token_hex(16)
        self.actions[token] = (path, ident, targets, now + ACTION_TTL)
        toast = self.notification(app_id=APP, title='FolderCop - Sugerencia',
                                  msg=toast_text(f'{path.name[:160]}\n{message}'), duration='long')
        toast.tag = token[:16]  # evita que una notificación sustituya a otra
        for action in targets:
            label = f'Mover a {category}' if action == 'category' else ('Mandar a Descargas' if case == 'A' else 'Mover a Descargas')
            toast.add_actions(label=label, launch=f'{PROTOCOL}:{token}:{action}')
        try:
            toast.show()
        except Exception:
            self.actions.pop(token, None)
            LOG.exception('No se pudo mostrar la sugerencia.')

    def perform_action(self, token, action, db):
        record = self.actions.get(token)
        if record is None:
            return
        path, ident, targets, expires = record
        if expires <= time.monotonic():
            self.actions.pop(token, None)
            return
        folder = targets.get(action)
        if folder is None:
            return
        s = regular_stat(path)
        if s is None or identity(path, s) != ident:
            self.actions.pop(token, None)
            LOG.info('El archivo original ya no está disponible: %s', path)
            self.feedback('El archivo original ya no está disponible. No se realizó ningún movimiento.')
            return
        try:
            if not movable(path):
                raise PermissionError('El archivo está abierto o no hay permiso de lectura.')
            # La comprobación de identidad se repite justo antes de mover.
            current = regular_stat(path)
            if current is None or identity(path, current) != ident:
                raise FileNotFoundError('El archivo original cambió.')
            dest = move_no_overwrite(path, folder)
            s = regular_stat(dest)
            if s is not None:
                self.mark(db, identity(dest, s))  # evita alertas por nuestros propios movimientos
            self.actions.pop(token, None)
            LOG.info('Movido: %s -> %s', path, dest)
        except OSError as exc:
            LOG.warning('No se pudo mover %s: %s', path, exc)
            self.feedback('No se pudo mover el archivo. Compruebe si está abierto o si tiene permisos en el destino.')

    def feedback(self, message):
        try:
            n = self.notification(app_id=APP, title='FolderCop - Aviso', msg=toast_text(message))
            n.tag = secrets.token_hex(8)
            n.show()
        except Exception:
            LOG.exception('No se pudo mostrar el aviso de error.')

    def toggle(self, icon, item):
        with self.cv:
            self.active = not self.active
            if not self.active:
                self.pending.clear()
            self.cv.notify_all()
        icon.icon = tray_image(self.active)
        icon.title = 'FolderCop - Activo' if self.active else 'FolderCop - Pausado'
        icon.update_menu()

    def choose_watch_folder(self):
        import base64
        script = """
Add-Type -AssemblyName System.Windows.Forms
$d = New-Object System.Windows.Forms.FolderBrowserDialog
$d.Description = 'Seleccione una carpeta para FolderCop'
$d.ShowNewFolderButton = $false
try {
    if ($d.ShowDialog() -eq [System.Windows.Forms.DialogResult]::OK) {
        [Console]::WriteLine([Convert]::ToBase64String([Text.Encoding]::UTF8.GetBytes($d.SelectedPath)))
    }
} finally { $d.Dispose() }
"""
        encoded = base64.b64encode(script.encode('utf-16-le')).decode('ascii')
        result = subprocess.run(
            ['powershell.exe', '-NoProfile', '-STA', '-EncodedCommand', encoded],
            capture_output=True,
            creationflags=subprocess.CREATE_NO_WINDOW,
            check=True
        )
        data = result.stdout.strip()
        return Path(base64.b64decode(data, validate=True).decode('utf-8')) if data else None

    def save_watch_folders(self, folders):
        settings = {
            'watch_folders': [str(f) for f in folders],
            'main_folder': str(self.main_folder)
        }
        temp = CONFIG.with_suffix('.tmp')
        temp.write_text(
            json.dumps(settings, ensure_ascii=False, indent=2),
            encoding='utf-8'
        )
        temp.replace(CONFIG)

    def add_watch_folder(self, icon, item):
        try:
            folder = self.choose_watch_folder()
            if folder is None:
                return

            k = key(folder)

            if k == key(DATA) or not folder.is_dir():
                self.feedback('La carpeta seleccionada no es valida.')
                return

            if k in self.watches:
                self.feedback('Esta carpeta ya esta vigilada.')
                return

            updated = [f for f in self.folders if key(f) != k] + [folder]
            watch = self.observer.schedule(
                self.handler, str(folder), recursive=True
            )

            try:
                self.save_watch_folders(updated)
            except Exception:
                self.observer.unschedule(watch)
                raise

            with self.cv:
                self.watches[k] = watch
                self.folders = updated
                self.folder_keys.add(k)

            self.feedback('Carpeta agregada: ' + str(folder))

        except Exception:
            LOG.exception('No se pudo agregar la carpeta.')
            self.feedback('No se pudo agregar la carpeta.')

    def remove_watch_folder(self, icon, item):
        try:
            folder = self.choose_watch_folder()
            if folder is None:
                return

            k = key(folder)

            if k not in self.watches:
                self.feedback('Esta carpeta no esta vigilada.')
                return

            updated = [f for f in self.folders if key(f) != k]
            self.observer.unschedule(self.watches[k])

            try:
                self.save_watch_folders(updated)
            except Exception:
                self.watches[k] = self.observer.schedule(
                    self.handler, str(folder), recursive=True
                )
                raise

            with self.cv:
                self.watches.pop(k, None)
                self.folders = updated
                self.folder_keys.discard(k)

                for name, record in list(self.pending.items()):
                    if not self.is_watched(record[0]):
                        self.pending.pop(name, None)

                self.cv.notify_all()

            self.feedback('Carpeta retirada: ' + str(folder))

        except Exception:
            LOG.exception('No se pudo retirar la carpeta.')
            self.feedback('No se pudo retirar la carpeta.')

    def open_main(self, icon, item):
        try:
            os.startfile(str(self.main_folder))
        except OSError:
            LOG.exception('No se pudo abrir la carpeta principal.')
            self.feedback('No se pudo abrir la carpeta principal. Revise la configuración.')

    def stop(self, icon, item):
        with self.cv:
            self.stopping = True
            self.cv.notify_all()
        icon.stop()

    def run(self):
        import pystray
        from watchdog.events import FileSystemEventHandler
        from watchdog.observers import Observer
        app = self
        class Handler(FileSystemEventHandler):
            def on_created(self, event):
                if not event.is_directory:
                    app.add(event.src_path)
            def on_modified(self, event):
                if not event.is_directory:
                    app.add(event.src_path, modified=True)
            def on_moved(self, event):
                if not event.is_directory:
                    app.discard(event.src_path)
                    if event.dest_path:
                        app.add(event.dest_path)
            def on_deleted(self, event):
                if not event.is_directory:
                    app.discard(event.src_path)
        self.observer = Observer()
        handler = Handler()
        self.handler = handler
        for folder in self.folders:
            if folder.is_dir() and key(folder) != key(DATA):
                self.watches[key(folder)] = self.observer.schedule(handler, str(folder), recursive=True)
            else:
                LOG.warning('Carpeta omitida: %s', folder)
        self.receiver.start()
        if not self.ready.wait(5) or self.listener is None:
            raise RuntimeError('El canal de acciones no está disponible.')
        self.worker.start()
        try:
            self.observer.start()
            menu = pystray.Menu(
                pystray.MenuItem(lambda _: 'Pausar' if self.active else 'Activar', self.toggle),
                pystray.MenuItem('Abrir carpeta principal', self.open_main),
                pystray.MenuItem('Agregar carpeta', self.add_watch_folder),
                pystray.MenuItem('Retirar carpeta', self.remove_watch_folder),
                pystray.MenuItem('Salir', self.stop),
            )
            self.icon = pystray.Icon(APP, tray_image(True), 'FolderCop - Activo', menu)
            self.icon.run()
        finally:
            with self.cv:
                self.stopping = True
                self.cv.notify_all()
            self.observer.stop()
            if self.observer.is_alive():
                self.observer.join(timeout=3)
            if self.listener:
                self.listener.close()
            self.worker.join(timeout=3)


def tray_image(active):
    from PIL import Image, ImageDraw
    image = Image.new('RGBA', (64, 64), (0, 0, 0, 0))
    d = ImageDraw.Draw(image)
    color = '#23864c' if active else '#777777'
    d.rounded_rectangle((5, 15, 59, 56), radius=8, fill=color)
    d.rounded_rectangle((7, 8, 32, 25), radius=5, fill=color)
    if active:
        d.line([(19, 35), (28, 44), (46, 26)], fill='white', width=5, joint='curve')
    else:
        d.rectangle((24, 27, 29, 44), fill='white')
        d.rectangle((35, 27, 40, 44), fill='white')
    return image


def main():
    if sys.platform != 'win32':
        raise SystemExit('FolderCop está diseñado para Windows 10/11.')
    configure_logging()
    try:
        if len(sys.argv) > 1:
            if len(sys.argv) == 3 and sys.argv[1] == '--action':
                forward_action(sys.argv[2])
            return
        mutex = one_instance()
        if mutex is None:
            return
        register_protocol()
        downloads, folders, main_folder = load_config()
        FolderCop(downloads, folders, main_folder, setup_notifications()).run()
    except Exception:
        LOG.exception('Error de inicio o cierre de FolderCop.')
        # No se abre ninguna ventana de error; consultar el registro local.


if __name__ == '__main__':
    main()

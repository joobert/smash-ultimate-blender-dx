"""How this add-on and Ultimate Studio find and talk to each other.

Pure Python (no bpy) so it can be tested outside Blender. Ultimate Studio's side is
``src/core/blender_link.rs``; keep the two in step.

Each running app listens on a random localhost port and writes a small record
to a folder both can find::

    <per-user data folder>/Smash Ultimate Link/blender.json
    {"exe": ..., "pid": ..., "port": ..., "token": ..., "read_only": [...]}

A request is one JSON object on one line, holding the receiver's token, and gets
one JSON line back. The token keeps web pages and other users of the computer,
who can also reach localhost, from opening files here. When an app closes, its
record stays with port 0, so the other one still knows how to start it.

If Blender is closed, Ultimate Studio leaves the request in ``blender-inbox.json``
and starts Blender, which reads it once this add-on loads.
"""
import json
import os
import queue
import secrets
import socket
import sys
import tempfile
import threading
import time
from contextlib import suppress
from pathlib import Path

STUDIO = 'studio'
BLENDER = 'blender'

MAX_MESSAGE = 1024 * 1024
TIMEOUT = 3.0
INBOX_MAX_AGE = 10 * 60
CLAIM_SECONDS = 2.0


class NotRunning(Exception):
    """The other app is closed (or was killed without cleaning up its record)."""


class Refused(Exception):
    """The other app answered, but would not take the request."""


def link_folder() -> Path:
    override = os.environ.get('SMASH_LINK_DIR')
    if override:
        return Path(override)
    if sys.platform == 'win32':
        base = os.environ.get('LOCALAPPDATA') or Path.home() / 'AppData' / 'Local'
    elif sys.platform == 'darwin':
        base = Path.home() / 'Library' / 'Application Support'
    else:
        base = os.environ.get('XDG_DATA_HOME') or Path.home() / '.local' / 'share'
    return Path(base) / 'Smash Ultimate Link'


def _read_json(path):
    try:
        value = json.loads(Path(path).read_text(encoding='utf-8'))
    except (OSError, ValueError):
        return {}
    return value if isinstance(value, dict) else {}


def _write_json(path, value):
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    # mkstemp makes the file private to this user, which protects the token.
    handle, temporary = tempfile.mkstemp(dir=path.parent, prefix=path.name, suffix='.tmp')
    try:
        with os.fdopen(handle, 'w', encoding='utf-8') as file:
            json.dump(value, file)
        os.replace(temporary, path)
    except BaseException:
        Path(temporary).unlink(missing_ok=True)
        raise


def read_record(app) -> dict:
    return _read_json(link_folder() / f'{app}.json')


def _is_listening(port) -> bool:
    if type(port) is not int or not 0 < port < 65536:
        return False
    try:
        # Windows takes seconds to refuse a closed port, while an open one answers at once.
        socket.create_connection(('127.0.0.1', port), timeout=0.2).close()
    except OSError:
        return False
    return True


def send(app, message) -> dict:
    """Deliver ``message`` to a running app and return its record."""
    record = read_record(app)
    port = record.get('port')
    if type(port) is not int or not 0 < port < 65536:
        raise NotRunning(app)
    line = json.dumps({**message, 'token': record.get('token', '')}).encode('utf-8') + b'\n'
    try:
        connection = socket.create_connection(('127.0.0.1', port), timeout=TIMEOUT)
    except OSError as error:
        raise NotRunning(app) from error
    with connection:
        try:
            connection.settimeout(TIMEOUT)
            connection.sendall(line)
            reply = json.loads(_read_line(connection))
        except TimeoutError as error:
            raise Refused('It is busy. Try again when it has finished.') from error
        except (OSError, ValueError) as error:
            # Another program may have taken over a crashed app's port.
            raise NotRunning(app) from error
    if not isinstance(reply, dict) or not reply.get('ok'):
        raise Refused(reply.get('error') if isinstance(reply, dict) else 'Unexpected reply')
    return record


def _read_line(connection) -> bytes:
    data = b''
    deadline = time.monotonic() + TIMEOUT
    while b'\n' not in data:
        if len(data) > MAX_MESSAGE or time.monotonic() > deadline:
            raise ValueError('message too long')
        chunk = connection.recv(65536)
        if not chunk:
            break
        data += chunk
    return data.split(b'\n', 1)[0]


def take_inbox():
    """The request Ultimate Studio left while Blender was closed, or None."""
    path = link_folder() / 'blender-inbox.json'
    inbox = _read_json(path)
    if not inbox:
        return None
    path.unlink(missing_ok=True)
    created = inbox.get('created')
    request = inbox.get('request')
    if not isinstance(created, (int, float)) or abs(time.time() - created) > INBOX_MAX_AGE:
        return None
    return request if isinstance(request, dict) else None


class Listener:
    """Accepts requests on a thread; the main thread takes them from ``requests``.

    A second thread takes over the record when the copy of the app that held it is gone.
    """

    def __init__(self, app, exe):
        self.app = app
        self.exe = str(exe)
        self.requests = queue.Queue()
        self.token = secrets.token_hex(16)
        self._socket = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        self._socket.bind(('127.0.0.1', 0))
        self._socket.listen(4)
        self.port = self._socket.getsockname()[1]
        self._closed = threading.Event()
        self._record_lock = threading.Lock()
        self.claim()
        for target in (self._serve, self._watch_record):
            threading.Thread(target=target, name='Ultimate Studio link', daemon=True).start()

    def claim(self):
        _write_json(link_folder() / f'{self.app}.json', {
            'exe': self.exe, 'pid': os.getpid(), 'port': self.port, 'token': self.token})

    def reclaim(self):
        """Take over when the copy of the app that held the record has closed or crashed."""
        record = read_record(self.app)
        if record.get('token') == self.token or _is_listening(record.get('port')):
            return
        # Under the lock, so that it can't undo what closing wrote.
        with self._record_lock:
            if not self._closed.is_set() and read_record(self.app) == record:
                self.claim()

    def _watch_record(self):
        while not self._closed.wait(CLAIM_SECONDS):
            try:
                self.reclaim()
            except OSError:
                pass  # The folder can't be written to right now.

    def close(self):
        self._closed.set()
        # Closing alone doesn't wake a waiting accept() on Linux and macOS. On Windows it does, and this fails.
        with suppress(OSError):
            self._socket.shutdown(socket.SHUT_RDWR)
        with suppress(OSError):
            self._socket.close()
        with self._record_lock:
            record = read_record(self.app)
            if record.get('token') == self.token:
                record.update(port=0, pid=0, token='')
                try:
                    _write_json(link_folder() / f'{self.app}.json', record)
                except OSError:
                    pass

    def _serve(self):
        while True:
            try:
                connection, _address = self._socket.accept()
            except OSError:
                return  # closed
            with connection:
                try:
                    connection.settimeout(TIMEOUT)
                    reply = self._answer(_read_line(connection))
                    if reply is not None:
                        connection.sendall(json.dumps(reply).encode('utf-8') + b'\n')
                except Exception:
                    pass  # Anything on this computer can write to the port, so nothing it sends may end this.

    def _answer(self, line):
        message = json.loads(line)
        if not isinstance(message, dict):
            return None
        if not secrets.compare_digest(str(message.pop('token', '')).encode(), self.token.encode()):
            return None
        if message.get('action') != 'open':
            return {'ok': False, 'error': 'This version does not know that request. Update both apps.'}
        self.requests.put(message)
        return {'ok': True}


def _same_path_key(path) -> str:
    return os.path.normcase(os.path.realpath(path))


def is_inside(path, folder) -> bool:
    if not path or not folder:
        return False
    child, parent = _same_path_key(path), _same_path_key(folder)
    return child == parent or child.startswith(parent.rstrip('\\/') + os.sep)


def same_path(first, second) -> bool:
    return bool(first and second) and _same_path_key(first) == _same_path_key(second)

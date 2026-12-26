"""C ABI for the platform-neutral live swing physics solver."""
import ctypes
from functools import lru_cache
import json
from pathlib import Path
import sys

import numpy as np


REFRESH, STEP, SEEK, REBIND, SINGLE_STEP = range(5)
_FLOATS = ctypes.POINTER(ctypes.c_float)
_BYTES = ctypes.c_char_p
_SIZE = ctypes.c_size_t
_SESSION = ctypes.c_void_p


class SwingPhysicsError(RuntimeError):
    pass


def library_path():
    filename = {
        'win32': 'sub_swing_physics.dll',
        'linux': 'libsub_swing_physics.so',
        'darwin': 'libsub_swing_physics.dylib',
    }.get(sys.platform)
    return Path(__file__).resolve().parents[2] / 'native' / 'bin' / filename if filename else None


@lru_cache(maxsize=1)
def _library():
    path = library_path()
    if path is None or not path.is_file():
        raise SwingPhysicsError('The live swing library is missing for this platform')
    try:
        lib = ctypes.CDLL(str(path))
        lib.sub_swing_abi_version.argtypes = []
        lib.sub_swing_abi_version.restype = ctypes.c_uint32
        if lib.sub_swing_abi_version() != 1:
            raise SwingPhysicsError('The live swing library has an incompatible ABI')
        for name, result, args in (
            ('create', _SESSION, [_BYTES, _SIZE, _BYTES, _SIZE, _BYTES, _SIZE, _BYTES, _SIZE]),
            ('free', None, [_SESSION]),
            ('sample', ctypes.c_int32, [_SESSION, _FLOATS, _SIZE, ctypes.c_float, ctypes.c_float,
                                       ctypes.c_uint64, ctypes.c_uint32, *[ctypes.c_float] * 3]),
            ('pose', ctypes.c_int32, [_SESSION, _FLOATS, _SIZE, ctypes.c_float,
                                     ctypes.c_uint32, _FLOATS, _SIZE]),
            ('status', _SIZE, [_SESSION, _BYTES, _SIZE]),
            ('colliders', _SIZE, [_SESSION, _FLOATS, _SIZE, _BYTES, _SIZE]),
        ):
            fn = getattr(lib, 'sub_swing_' + name)
            fn.restype, fn.argtypes = result, args
    except (OSError, AttributeError) as exc:
        raise SwingPhysicsError(f'Could not load the live swing library: {exc}') from exc
    return lib


@lru_cache(maxsize=1)
def _auto_library():
    lib = _library()
    try:
        for name, result, args in (
            ('start', ctypes.c_void_p, [*[_BYTES, _SIZE] * 3, _BYTES, _SIZE]),
            ('poll', ctypes.c_int32, [ctypes.c_void_p, _FLOATS, _BYTES, _SIZE]),
            ('cancel', None, [ctypes.c_void_p]),
            ('result', _SIZE, [ctypes.c_void_p, _BYTES, _SIZE]),
            ('free', None, [ctypes.c_void_p]),
        ):
            fn = getattr(lib, 'sub_swing_auto_' + name)
            fn.restype, fn.argtypes = result, args
    except AttributeError as exc:
        raise SwingPhysicsError('This swing library is too old for Auto Swing. Update the plugin') from exc
    return lib


class AutoRun:
    """An Auto Swing run on the library's own threads."""

    def __init__(self, request, data, swing_bytes):
        self._handle = None
        self._lib = _auto_library()
        text = json.dumps(request, allow_nan=False, separators=(',', ':')).encode('utf-8')
        error = ctypes.create_string_buffer(2048)
        self._handle = self._lib.sub_swing_auto_start(
            text, len(text), data, len(data), swing_bytes, len(swing_bytes), error, len(error))
        if not self._handle:
            message = error.value.decode('utf-8', errors='replace')
            raise SwingPhysicsError(message or 'Could not start Auto Swing')
        self._text = ctypes.create_string_buffer(1024)

    def __del__(self):
        self.close()

    def close(self):
        """Forget the run. One that is still working stops by itself."""
        if self._handle:
            self._lib.sub_swing_auto_free(self._handle)
            self._handle = None

    def poll(self):
        """(progress from 0 to 1, what it is doing), or None in place of the text when it is done."""
        progress = ctypes.c_float()
        state = self._lib.sub_swing_auto_poll(self._handle, ctypes.byref(progress), self._text, len(self._text))
        text = self._text.value.decode('utf-8', errors='replace')
        if state < 0:
            raise SwingPhysicsError(text or 'Auto Swing failed')
        return progress.value, text if state else None

    def result(self):
        size = self._lib.sub_swing_auto_result(self._handle, None, 0)
        buf = ctypes.create_string_buffer(size + 1)
        self._lib.sub_swing_auto_result(self._handle, buf, len(buf))
        return json.loads(buf.value)


class Session:
    """Own one native solver instance and its ordered set of bones."""

    def __init__(self, bones, swing_bytes, blend_bytes=None):
        self._handle = None
        self._count = len(bones)
        self._lib = _library()
        self._status_buf = ctypes.create_string_buffer(4096)
        self._colliders_buf = ctypes.create_string_buffer(16384)
        metadata = json.dumps({'bones': bones}, allow_nan=False, separators=(',', ':')).encode('utf-8')
        error = ctypes.create_string_buffer(2048)
        self._handle = self._lib.sub_swing_create(
            metadata, len(metadata), swing_bytes, len(swing_bytes),
            blend_bytes or None, len(blend_bytes or b''), error, len(error),
        )
        if not self._handle:
            message = error.value.decode('utf-8', errors='replace')
            raise SwingPhysicsError(message or 'Could not initialize live swing physics')

    def __del__(self):
        self.close()

    def close(self):
        if self._handle:
            self._lib.sub_swing_free(self._handle)
            self._handle = None

    def _matrices(self, animated):
        if not self._handle:
            raise SwingPhysicsError('The live swing session is closed')
        if (isinstance(animated, np.ndarray) and animated.dtype == np.float32
                and animated.flags.c_contiguous and animated.flags.aligned
                and animated.shape == (self._count, 16)):
            return animated
        matrices = np.require(animated, dtype=np.float32, requirements=('C', 'A'))
        if matrices.shape != (self._count, 16):
            raise SwingPhysicsError(f'Expected {self._count} animated bone matrices')
        return matrices

    def sample(self, animated, frame=0., duration=0., motion=0, mode=REFRESH, wind=(0., 0., 0.)):
        matrices = self._matrices(animated)
        code = self._lib.sub_swing_sample(
            self._handle, matrices.ctypes.data_as(_FLOATS), matrices.size, frame, duration,
            motion, mode, *wind,
        )
        if code != 0:
            raise SwingPhysicsError(self.status().get('error') or 'Live swing sampling failed')

    def pose(self, animated, alpha=1., paused=False):
        matrices = self._matrices(animated)
        output = np.empty_like(matrices)
        code = self._lib.sub_swing_pose(
            self._handle, matrices.ctypes.data_as(_FLOATS), matrices.size, alpha, int(paused),
            output.ctypes.data_as(_FLOATS), output.size,
        )
        if code != 0:
            raise SwingPhysicsError(self.status().get('error') or 'Could not read the live swing pose')
        return output

    def status(self):
        if not self._handle:
            raise SwingPhysicsError('The live swing session is closed')
        buf = self._status_buf
        size = self._lib.sub_swing_status(self._handle, buf, len(buf))
        if size >= len(buf):
            buf = ctypes.create_string_buffer(size + 1)
            self._status_buf = buf
            self._lib.sub_swing_status(self._handle, buf, len(buf))
        return json.loads(buf.value)

    def colliders(self, pose):
        matrices = self._matrices(pose)
        args = (self._handle, matrices.ctypes.data_as(_FLOATS), matrices.size)
        buf = self._colliders_buf
        size = self._lib.sub_swing_colliders(*args, buf, len(buf))
        if size == 0:
            return []
        if size >= len(buf):
            buf = ctypes.create_string_buffer(size + 1)
            self._colliders_buf = buf
            self._lib.sub_swing_colliders(*args, buf, len(buf))
        return json.loads(buf.value)

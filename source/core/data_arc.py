"""Read-only access to Smash Ultimate's ``data.arc``: which files it holds, and their contents.

The arc names its files only by hash, so ``GameArc`` also takes the community's list of folder
and file names (ArcExplorer's ``Hashes.txt``). Paths come out the way ArcExplorer extracts them:
lowercase, ``/`` separated, and with ``stream:/`` as ``stream/``.

The table layout follows smash-arc (https://github.com/jam1garner/smash-arc, MIT) by way of
Ultimate Studio's reader. This module doesn't use Blender; ``game_files`` connects it to the add-on.
"""
from __future__ import annotations

import hashlib
import os
import re
import struct
import tempfile
from pathlib import Path
from zlib import crc32

MAGIC = 0xABCD_EF98_7654_3210
HEADER = struct.Struct('<6Q')
HASH_MASK = 0xFF_FFFF_FFFF
# The most a single game file may claim to unpack to (the largest is a movie of under 1 GB).
MAX_FILE = 2 << 30
# The files that differ by language or area are the US English ones, ArcExplorer's default.
LANGUAGE = 2
AREA = 2

# Fetched rather than bundled because the repository has no license.
NAMES_URL = ('https://raw.githubusercontent.com/ultimate-research/archive-hashes/'
             '4c2f6336f20284f0d9834ca158c381619ee83b4a/Hashes')
NAMES_SIZE = 5_020_842
NAMES_SHA256 = 'ee7c5756ff7ef5453906bf7e79b172623eb12b5f8b730ee2d23153e3121302e8'
# What ArcExplorer calls the same list, which it keeps beside itself.
NAMES_FILE = 'Hashes.txt'

MODEL_SUFFIXES = ('.numdlb', '.numshb', '.nusktb', '.numatb')
_COSTUME = re.compile(r'c\d+')


class ArcError(Exception):
    """The arc, or something in it, can't be read. The message is for the user."""


def hash40(name: bytes) -> int:
    """The game's hash of a path: its length and CRC-32."""
    return len(name) << 32 | crc32(name)


def _decompress(data: bytes, size: int) -> bytes:
    try:
        # Bundled with Blender.
        import zstandard
    except ImportError:
        try:
            from compression import zstd
        except ImportError:
            raise ArcError('this Blender build has no zstd support, which data.arc needs') from None
        try:
            return zstd.decompress(data)
        except zstd.ZstdError as error:
            raise ArcError(f'damaged data: {error}') from error
    try:
        return zstandard.ZstdDecompressor().decompress(data, max_output_size=size)
    except zstandard.ZstdError as error:
        raise ArcError(f'damaged data: {error}') from error


def unpack(data: bytes, size: int) -> bytes:
    if size > MAX_FILE:
        raise ArcError('larger than any file the game has')
    unpacked = _decompress(data, size)
    if len(unpacked) != size:
        raise ArcError(f'unpacked to {len(unpacked)} bytes instead of {size}')
    return unpacked


def read_header(path) -> bytes | None:
    """The arc's header, or None when ``path`` isn't an arc."""
    try:
        with open(path, 'rb') as file:
            header = file.read(HEADER.size)
    except OSError:
        return None
    if len(header) < HEADER.size or HEADER.unpack(header)[0] != MAGIC:
        return None
    return header


def _is_plain(path: str) -> bool:
    """Whether a name from the list can only name something below the arc's own root."""
    return not any(char in path for char in '\\:\0') and all(
        part not in ('', '.', '..') for part in path.split('/'))


class _Tables:
    """The arc's file table: fixed-size little-endian records, one array after another."""

    def __init__(self, data: bytes):
        self.data = data
        self.at = 0x100
        count = struct.unpack_from('<22I', data)
        quick_dirs, stream_hashes, stream_indices, stream_datas = self._u32s(4)
        self._skip(12, quick_dirs)
        self._skip(8, stream_hashes)
        self.stream_entries = self._skip(12, stream_hashes), stream_hashes
        self.stream_indices = self._skip(4, stream_indices), stream_indices
        self.stream_datas = self._skip(16, stream_datas), stream_datas
        path_hashes, buckets = self._u32s(2)
        self._skip(8, buckets)
        self._skip(8, path_hashes)
        self.file_paths = self._skip(32, count[1]), count[1]
        self.info_indices = self._skip(8, count[2]), count[2]
        self._skip(8 + 52, count[3])
        # The later counts are what the game's updates added to each array.
        total = count[4] + count[9] + count[16]
        self.folder_offsets = self._skip(28, total), total
        self._skip(8, count[5])
        total = count[6] + count[10] + count[17]
        self.infos = self._skip(16, total), total
        total = count[7] + count[10] + count[20]
        self.info_to_datas = self._skip(12, total), total
        total = count[8] + count[10] + count[21]
        self.datas = self._skip(16, total), total

    def _u32s(self, number):
        values = struct.unpack_from(f'<{number}I', self.data, self.at)
        self.at += number * 4
        return values

    def _skip(self, size, number):
        """Go past an array, returning where it starts."""
        start = self.at
        self.at += size * number
        if self.at > len(self.data):
            raise ArcError('the file table is cut short')
        return start

    def record(self, array, layout, index):
        start, number = array
        if index >= number:
            raise ArcError('the file table points past its end')
        size = struct.calcsize(layout)
        return struct.unpack_from(layout, self.data, start + index * size)

    def file(self, index, file_section):
        """Where a file is in the arc: offset, stored size, unpacked size, whether compressed."""
        info_index = self.record(self.file_paths, '<Q24x', index)[0] >> 40
        info = self.record(self.info_indices, '<2I', info_index)[1]
        *_ignored, to_data, flags = self.record(self.infos, '<4I', info)
        if flags & 1 << 15:
            to_data += LANGUAGE
        elif flags & 1 << 16:
            to_data += AREA
        folder, data, _ = self.record(self.info_to_datas, '<3I', to_data)
        folder_at = self.record(self.folder_offsets, '<Q20x', folder)[0]
        offset, stored, size, flags = self.record(self.datas, '<4I', data)
        if flags & 3 == 1:
            raise ArcError("it isn't compressed with zstd")
        return file_section + folder_at + offset * 4, stored, size, bool(flags & 1)

    def stream(self, index):
        """The same for a music or movie file, which are never compressed."""
        path, flags = self.record(self.stream_entries, '<QI', index)
        at = path >> 40
        if flags & 1:
            at += LANGUAGE - 1
        if flags & 2:
            at += AREA - 1
        data = self.record(self.stream_indices, '<I', at)[0]
        size, offset = self.record(self.stream_datas, '<2Q', data)
        return offset, size, size, False


class Folder:
    __slots__ = ('folders', 'files')

    def __init__(self):
        self.folders: list[str] = []
        # Name to index in the file table. Streams count down from -1.
        self.files: dict[str, int] = {}


class GameArc:
    """An opened ``data.arc``. ``names`` has one folder or file name a line."""

    def __init__(self, path, names: str):
        self.path = Path(path)
        header = read_header(self.path)
        if header is None:
            raise ArcError(f'{self.path} is not a Smash Ultimate data.arc')
        _magic, _streams, self._file_section, _shared, table_at, _patch = HEADER.unpack(header)
        try:
            self._tables = _Tables(self._read_table(table_at))
        except (OSError, struct.error) as error:
            raise ArcError(f'could not read the file table of {self.path}: {error}') from error
        self.folders: dict[str, Folder] = {'': Folder()}
        # How many files the name list has no name for, which are left out.
        self.unnamed = 0
        self._index(names)
        if len(self.folders) < 2:
            raise ArcError(f"none of the files in {self.path} are in the list of file names")
        self._models = None
        self._animations = None

    def _read_table(self, offset):
        with open(self.path, 'rb') as file:
            length = os.fstat(file.fileno()).st_size
            file.seek(offset)
            kind, size, stored, _next = struct.unpack('<4I', file.read(16))
            if kind != 0x10 or stored > length:
                raise ArcError('unknown file table format')
            return unpack(file.read(stored), size)

    def _index(self, names):
        by_hash = {}
        for name in names.splitlines():
            encoded = name.encode()
            by_hash[len(encoded) << 32 | crc32(encoded)] = name
        start, number = self._tables.file_paths
        by_parent = {}
        plain = {}
        rows = struct.iter_unpack('<16xQQ', memoryview(self._tables.data)[start:start + number * 32])
        for index, (parent, name) in enumerate(rows):
            parent &= HASH_MASK
            name &= HASH_MASK
            if parent not in by_parent:
                by_parent[parent] = self._folder_files(by_hash.get(parent))
            files = by_parent[parent]
            if name not in plain:
                text = by_hash.get(name)
                plain[name] = text if text and '/' not in text and _is_plain(text) else None
            name = plain[name]
            if files is None or name is None:
                self.unnamed += 1
            else:
                files.setdefault(name, index)
        for index in range(self._tables.stream_entries[1]):
            path = by_hash.get(self._tables.record(self._tables.stream_entries, '<QI', index)[0] & HASH_MASK)
            parent, _, name = (path or '').rpartition('/')
            files = self._folder_files(parent)
            if files is None or not name or not _is_plain(name):
                self.unnamed += 1
            else:
                files.setdefault(name, -1 - index)

    def _folder_files(self, name):
        path = (name or '').strip('/').replace(':', '')
        return self._add_folder(path).files if path and _is_plain(path) else None

    def _add_folder(self, path):
        folder = self.folders.get(path)
        if folder is None:
            folder = self.folders[path] = Folder()
            parent, _, name = path.rpartition('/')
            self._add_folder(parent).folders.append(name)
        return folder

    def read(self, path: str) -> bytes:
        """The contents of a file, such as ``fighter/common/param/fighter_param.prc``."""
        parent, _, name = path.rpartition('/')
        folder = self.folders.get(parent)
        if folder is None or name not in folder.files:
            raise ArcError(f'{path} is not in data.arc')
        index = folder.files[name]
        try:
            offset, stored, size, compressed = (
                self._tables.file(index, self._file_section) if index >= 0
                else self._tables.stream(-1 - index))
            if stored > MAX_FILE:
                raise ArcError('larger than any file the game has')
            with open(self.path, 'rb') as file:
                file.seek(offset)
                data = file.read(stored)
            if len(data) != stored:
                raise ArcError('data.arc ends before the file does')
            return unpack(data, size) if compressed else data
        except (OSError, ArcError) as error:
            raise ArcError(f'Could not read {path} from data.arc: {error}') from error

    def _fighters(self, kind, wanted) -> dict[str, dict[str, list[str]]]:
        fighters = {}
        for path, folder in self.folders.items():
            parts = path.split('/')
            if (len(parts) == 5 and parts[0] == 'fighter' and parts[2] == kind
                    and _COSTUME.fullmatch(parts[4]) and wanted(folder.files)):
                fighters.setdefault(parts[1], {}).setdefault(parts[3], []).append(parts[4])
        # The body comes before the weapons and other parts.
        return {fighter: {part: sorted(fighters[fighter][part])
                          for part in sorted(fighters[fighter], key=lambda part: (part != 'body', part))}
                for fighter in sorted(fighters)}

    def fighter_models(self) -> dict[str, dict[str, list[str]]]:
        """The costumes of every part of every fighter that has a complete model:
        ``{'mario': {'body': ['c00', ...], 'cappy': [...]}}``."""
        if self._models is None:
            self._models = self._fighters('model', lambda files: all(
                any(name.endswith(suffix) for name in files) for suffix in MODEL_SUFFIXES))
        return self._models

    def fighter_animations(self) -> dict[str, dict[str, list[str]]]:
        """The same for the parts that have animations."""
        if self._animations is None:
            self._animations = self._fighters('motion', lambda files: any(
                name.endswith('.nuanmb') for name in files))
        return self._animations


def has_files(folder: Path) -> bool:
    try:
        with os.scandir(folder) as entries:
            return any(entry.is_file() for entry in entries)
    except OSError:
        return False


def extract_folder(arc: GameArc, folder: str, target: Path) -> int:
    """Extract the files directly in ``folder`` to ``target``, returning how many.

    They appear there together, so a folder on the disk that has files has all of them.
    """
    files = arc.folders[folder].files if folder in arc.folders else {}
    if not files or has_files(target):
        return 0
    target.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(prefix='extracting_', dir=target.parent) as temporary:
        staged = Path(temporary) / 'files'
        staged.mkdir()
        for name in files:
            (staged / name).write_bytes(arc.read(f'{folder}/{name}'))
        if target.is_dir():
            # Made earlier for a folder inside it.
            for name in files:
                os.replace(staged / name, target / name)
        else:
            os.replace(staged, target)
    return len(files)


def _verified(data: bytes) -> str | None:
    return data.decode() if hashlib.sha256(data).hexdigest() == NAMES_SHA256 else None


def _download_names() -> bytes:
    import urllib.request
    request = urllib.request.Request(NAMES_URL, headers={'User-Agent': 'SmashUltimateBlenderDeluxe'})
    with urllib.request.urlopen(request, timeout=30) as response:
        return response.read(NAMES_SIZE + 1)


def load_names(arc_path, cache_folder, online: bool = True) -> str:
    """The list of file names: the copy kept from last time, ArcExplorer's own beside the arc, or
    a download."""
    kept = Path(cache_folder) / NAMES_FILE
    beside = Path(arc_path).with_name(NAMES_FILE)
    for path in (kept, beside):
        try:
            names = _verified(path.read_bytes())
        except OSError:
            continue
        if names is not None:
            return names
    problem = 'Allow Online Access is off in Preferences > System'
    if online:
        try:
            data = _download_names()
            names = _verified(data)
            if names is None:
                raise OSError('the downloaded list is not the expected one')
        except OSError as error:
            problem = str(error)
        else:
            try:
                kept.parent.mkdir(parents=True, exist_ok=True)
                kept.write_bytes(data)
            except OSError as error:
                print(f'Smash_ultimate_blender: Could not keep the list of file names: {error}')
            return names
    try:
        # Another version of the list still names most files.
        return beside.read_text(encoding='utf-8')
    except (OSError, UnicodeDecodeError):
        raise ArcError(f"Could not download the list of file names data.arc needs ({problem}). "
                       f"Go online, or put ArcExplorer's {NAMES_FILE} beside data.arc") from None

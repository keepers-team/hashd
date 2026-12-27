"""Торрентные воркеры и piece-проверка."""
from __future__ import annotations

import hashlib
import logging
import os
from pathlib import Path
import queue
import re
import stat
import threading
import time
import unicodedata
from dataclasses import dataclass
from typing import TYPE_CHECKING

from display import format_count

if TYPE_CHECKING:
    from state import State


log = logging.getLogger('hashd')

_INVISIBLE = re.compile(r'[\u200b-\u200f\u202a-\u202e\u2060\ufeff\u00ad]')
_TYPO_DASH = re.compile(r'[\u2012\u2013\u2014\u2015\u2212]')
_WIN_INVALID = re.compile(r'[<>:"|?*\x00-\x1f]')


def _normalize_for_match(s: str) -> str:
    s = unicodedata.normalize('NFC', s)
    s = _INVISIBLE.sub('', s)
    s = _TYPO_DASH.sub('_', s)
    s = _WIN_INVALID.sub('_', s)
    return s


def long_path(p: Path) -> Path:
    if os.name != 'nt':
        return p
    s = str(p)
    if s.startswith('\\\\?\\'):
        return p
    if s.startswith('\\\\'):
        return Path('\\\\?\\UNC\\' + s[2:])
    return Path('\\\\?\\' + s)


def _needs_verbatim(p: Path) -> bool:
    for part in p.parts:
        if part and (part.endswith('.') or part.endswith(' ')):
            return True
    return False


def _verbatim_path(p: Path) -> Path:
    if os.name != 'nt':
        return p
    s = str(p)
    if s.startswith('\\\\?\\'):
        return p
    if s.startswith('\\\\'):
        return Path('\\\\?\\UNC\\' + s[2:])
    return Path('\\\\?\\' + s)


def device_of(p: Path) -> str:
    if os.name == 'nt':
        return p.drive.upper() or 'default'
    try:
        return f'dev:{p.stat().st_dev}'
    except OSError:
        return 'default'


def disk_location_device(location: str) -> str:
    """Ключ из [disks] → имя устройства, как его даёт device_of()."""
    loc = location.strip()
    if re.fullmatch(r'[A-Za-z]:?', loc):
        return loc[0].upper() + ':'
    return device_of(Path(loc))


def resolve_disk_readers(config) -> dict[str, int]:
    """[disks] → {устройство: потоков чтения}."""
    result: dict[str, int] = {}
    for location, readers in getattr(config, 'disk_readers', {}).items():
        dev = disk_location_device(location)
        if dev == 'default' and os.name != 'nt':
            log.warning('[disks] %s: Папка недоступна, строка не учтена.',
                        location)
            continue
        result[dev] = readers
    return result


# --- Stale metadata helpers --------------------------------------------

def _stat_or_none(p: Path) -> os.stat_result | None:
    try:
        return os.stat(long_path(p))
    except OSError:
        return None


def _resolve_file_state(
    open_path: Path,
    src,
    expected_size: int,
    info_hash: str,
) -> tuple[os.stat_result | None, str, bool]:
    """Определить актуальное состояние файла с учётом stale fstat NTFS.

    Возвращает (stat_to_use, error_msg, size_over):
      - stat_to_use — os.stat_result (>= expected) или None при fatal.
      - error_msg — пустая строка или текст fatal-ошибки.
      - size_over — True если файл больше ожидаемого (stale NTFS или
        реально лишние байты). SHA1 pieces при этом СОЙДЁТСЯ (мы читаем
        ровно expected байт), но SHA256 может не совпасть с эталоном
        сервера — помечаем торрент как подозрительный для recheck.
    """
    fstat = os.fstat(src.fileno())
    if not stat.S_ISREG(fstat.st_mode):
        return None, (
            f'На месте файла папка или особый файл (Ожидался обычный файл '
            f'{format_count(expected_size)} байт): {open_path}'), False

    stat_now = _stat_or_none(open_path)
    stat_now_repr = (f'osstat={stat_now.st_size}'
                     if stat_now is not None else 'osstat=missing')

    if stat_now is not None and stat_now.st_size == expected_size:
        return stat_now, '', False

    if stat_now is None:
        stat_now = fstat
    if stat_now.st_size == expected_size:
        return stat_now, '', False

    if stat_now.st_size > expected_size:
        # DEBUG, не WARNING: торрент всё равно уйдёт в recheck, там
        # решение примет qBittorrent. Не засоряем консоль на каждой
        # такой раздаче.
        log.debug(
            '[%s] Файл больше, чем в торренте (%s байт вместо %s), '
            'читаются первые %s байт: %s',
            info_hash[:12], format_count(stat_now.st_size), format_count(expected_size),
            format_count(expected_size), open_path)
        return stat_now, '', True

    # < expected: retry (файл может дописываться).
    delays = (0.3, 0.5, 1.0, 2.0)
    for delay in delays:
        time.sleep(delay)
        st = _stat_or_none(open_path)
        if st is None:
            continue
        stat_now = st
        if st.st_size == expected_size:
            return st, '', False
        if st.st_size > expected_size:
            log.debug(
                '[%s] Файл больше, чем в торренте (%s байт вместо %s), '
                'читаются первые %s байт: %s',
                info_hash[:12], format_count(st.st_size), format_count(expected_size),
                format_count(expected_size), open_path)
            return st, '', True

    log.debug('[%s] Файл меньше, чем в торренте (expected=%s, fstat=%s, '
              '%s, mtime_ns=%d, ctime_ns=%d): %s',
              info_hash[:12], format_count(expected_size), format_count(fstat.st_size), stat_now_repr,
              stat_now.st_mtime_ns, stat_now.st_ctime_ns, open_path)
    return None, (
        f'Файл меньше, чем в торренте ({format_count(stat_now.st_size)} байт '
        f'вместо {format_count(expected_size)}): {open_path}'), False


# --- Модели -------------------------------------------------------------

@dataclass
class FileTask:
    info_hash: str
    api_path: str
    size: int
    absolute_path: Path
    ord: int = 0
    is_pad: bool = False


@dataclass
class TorrentTask:
    info_hash: str
    files: list[FileTask]
    piece_length: int
    piece_checked_at: float
    device: str


@dataclass
class FileResult:
    info_hash: str
    api_path: str
    size: int
    sha256: str = ''
    error: str = ''
    fatal: bool = False
    absolute_path: str = ''
    size_over: bool = False


@dataclass
class TorrentResult:
    info_hash: str
    pieces_ok: bool
    corrupted: int
    n_pieces: int
    error: str = ''


# --- Воркер -------------------------------------------------------------

class TorrentWorker(threading.Thread):
    def __init__(self, device: str,
                 tasks: 'queue.Queue[TorrentTask | None]',
                 hasher, results: 'queue.Queue[FileResult | TorrentResult]',
                 stop: threading.Event, progress, idx: int):
        super().__init__(daemon=True, name=f'hash-{device}#{idx}')
        self.device = device
        self.tasks = tasks
        self.hasher = hasher
        self.results = results
        self.stop = stop
        self.progress = progress
        self.idx = idx

    def run(self) -> None:
        # Ловим Exception, а не BaseException: KeyboardInterrupt и
        # SystemExit должны пробрасываться наружу, иначе Ctrl+C в
        # главном потоке будет ложно трактоваться как «воркер упал»
        # и торрент уйдёт в broken.
        try:
            self._loop()
        except Exception as exc:
            log.exception('[%s] Сбой потока чтения диска: %s', self.device, exc)
            try:
                self.results.put(FileResult('', '', 0,
                                            error=f'Сбой потока чтения диска {self.device}: {exc}'),
                                 timeout=5)
            except queue.Full:
                pass

    def _loop(self) -> None:
        while not self.stop.is_set():
            try:
                task = self.tasks.get(timeout=1.0)
            except queue.Empty:
                continue
            if task is None:
                return
            try:
                self._hash_torrent(task)
            except KeyboardInterrupt:
                return
            except Exception as exc:
                log.exception('[%s] %s: Сбой при проверке раздачи: %s',
                              self.device, task.info_hash[:12], exc)
                try:
                    self.results.put(TorrentResult(
                        task.info_hash, pieces_ok=False, corrupted=-1, n_pieces=0,
                        error=f'Сбой потока чтения: {exc}'), timeout=5)
                except queue.Full:
                    pass

    def _hash_torrent(self, task: TorrentTask) -> None:
        h = task.info_hash
        pieces_bytes = b''
        if task.piece_checked_at == 0 and task.piece_length > 0:
            meta = self.hasher.state.load_torrent_piece_meta(h)
            if meta:
                _, pieces_bytes, _ = meta
        n_pieces = len(pieces_bytes) // 20
        piece_length = task.piece_length if n_pieces > 0 else 0
        piece_idx = 0
        piece_buf = bytearray()
        pieces_ok = True
        corrupted = 0
        file_fatal_err = ''
        retryable_err_count = 0

        buf_size = self.hasher.hash_buffer
        limit = self.hasher.mib_per_second

        def drain_pieces():
            nonlocal pieces_ok, corrupted, piece_idx
            while len(piece_buf) >= piece_length and piece_idx < n_pieces:
                actual = hashlib.sha1(bytes(piece_buf[:piece_length])).digest()
                expected = pieces_bytes[piece_idx * 20:(piece_idx + 1) * 20]
                if actual != expected:
                    pieces_ok = False
                    corrupted += 1
                piece_idx += 1
                del piece_buf[:piece_length]

        try:
            for ft in task.files:
                if self.stop.is_set():
                    return
                if file_fatal_err:
                    break
                if ft.is_pad:
                    if piece_length > 0:
                        zeros_left = ft.size
                        while zeros_left > 0:
                            chunk_size = min(65536, zeros_left)
                            piece_buf.extend(b'\0' * chunk_size)
                            zeros_left -= chunk_size
                            drain_pieces()
                    continue

                self.progress.current_file = ft.api_path.rsplit('/', 1)[-1]
                result_sha = ''
                file_error = ''
                file_fatal = False
                size_over = False

                open_path = long_path(ft.absolute_path)
                src = None
                try:
                    src = open_path.open('rb')
                except FileNotFoundError:
                    if os.name == 'nt' and _needs_verbatim(ft.absolute_path):
                        try:
                            src = _verbatim_path(ft.absolute_path).open('rb')
                        except FileNotFoundError:
                            file_error = f'Файл не найден: {ft.absolute_path}'
                            file_fatal = True
                        except OSError as exc:
                            file_error = f'Не удалось открыть файл ({type(exc).__name__}): {exc}'
                    else:
                        file_error = f'Файл не найден: {ft.absolute_path}'
                        file_fatal = True
                except OSError as exc:
                    file_error = f'Не удалось открыть файл ({type(exc).__name__}): {exc}'

                if not file_error:
                    try:
                        with src:
                            before, resolve_err, size_over = _resolve_file_state(
                                open_path, src, ft.size, h)
                            if resolve_err:
                                file_error = resolve_err
                                file_fatal = True
                            if not file_error:
                                sha = hashlib.sha256()
                                read = 0
                                started = time.monotonic()
                                while read < ft.size:
                                    if self.stop.is_set():
                                        return
                                    chunk = src.read(min(buf_size,
                                                         ft.size - read))
                                    if not chunk:
                                        raise OSError(
                                            'Файл стал короче во время '
                                            'чтения.')
                                    sha.update(chunk)
                                    read += len(chunk)
                                    if piece_length > 0:
                                        piece_buf.extend(chunk)
                                        drain_pieces()
                                    self._on_chunk(read)
                                    if limit:
                                        target = read / (limit * 1024**2)
                                        delay = target - (time.monotonic() - started)
                                        if delay > 0 and self.stop.wait(delay):
                                            return
                                after = (_stat_or_none(open_path)
                                         or os.fstat(src.fileno()))

                                def norm_sig(st):
                                    return (st.st_dev, st.st_ino,
                                            min(st.st_size, ft.size),
                                            st.st_mtime_ns, st.st_ctime_ns)
                                if norm_sig(before) != norm_sig(after):
                                    file_error = (
                                        'Файл изменился во время чтения, хэш '
                                        'не сохранён (Повтор в следующей '
                                        'попытке).')
                                else:
                                    result_sha = sha.hexdigest()
                    except (OSError, ValueError) as exc:
                        file_error = str(exc)

                if file_error:
                    if file_fatal:
                        file_fatal_err = file_error
                    else:
                        retryable_err_count += 1
                    self.progress.files_error += 1
                    self._put_file(FileResult(
                        h, ft.api_path, ft.size, error=file_error,
                        fatal=file_fatal, absolute_path=str(ft.absolute_path),
                        size_over=size_over))
                    continue

                self._put_file(FileResult(
                    h, ft.api_path, ft.size, sha256=result_sha,
                    absolute_path=str(ft.absolute_path),
                    size_over=size_over))
                self.progress.files_done += 1
                self.progress.bytes_done += ft.size

            # Финальный (неполный) piece. Если piece_buf аномально
            # длиннее piece_length (не должно случаться), сначала
            # прогоняем drain_pieces, чтобы не портить SHA1.
            if piece_length > 0 and piece_idx < n_pieces:
                if len(piece_buf) >= piece_length:
                    drain_pieces()
                if piece_buf and piece_idx < n_pieces:
                    actual = hashlib.sha1(bytes(piece_buf)).digest()
                    expected = pieces_bytes[piece_idx * 20:(piece_idx + 1) * 20]
                    if actual != expected:
                        pieces_ok = False
                        corrupted += 1
                    piece_idx += 1
                if piece_idx < n_pieces:
                    pieces_ok = False
                    corrupted += n_pieces - piece_idx
        finally:
            self.progress.current_file = ''

        if file_fatal_err:
            self._put_torrent(TorrentResult(
                info_hash=h, pieces_ok=False, corrupted=-1,
                n_pieces=n_pieces, error=file_fatal_err))
            return
        if retryable_err_count > 0:
            log.debug('[%s] Ошибок чтения с повтором: %s — Итог проверки '
                      'раздачи отложен до повтора.',
                      h[:12], format_count(retryable_err_count))
            return
        self._put_torrent(TorrentResult(
            info_hash=h, pieces_ok=pieces_ok,
            corrupted=corrupted, n_pieces=n_pieces))

    def _put_file(self, fr: FileResult) -> None:
        while not self.stop.is_set():
            try:
                self.results.put(fr, timeout=1)
                return
            except queue.Full:
                continue

    def _put_torrent(self, tr: TorrentResult) -> None:
        while not self.stop.is_set():
            try:
                self.results.put(tr, timeout=1)
                return
            except queue.Full:
                continue

    def _on_chunk(self, read_bytes: int) -> None:
        now = time.monotonic()
        if now - self.progress.last_speed_time < 0.5:
            return
        total = self.progress.bytes_done + read_bytes
        dt = now - self.progress.last_speed_time
        delta = total - self.progress.last_speed_bytes
        instant = (delta / dt / 1024**2) if dt > 0 else 0.0
        if self.progress.speed_mb_s:
            self.progress.speed_mb_s = 0.3 * instant + 0.7 * self.progress.speed_mb_s
        else:
            self.progress.speed_mb_s = instant
        self.progress.last_speed_time = now
        self.progress.last_speed_bytes = total


# --- Feeder -------------------------------------------------------------

class TorrentFeeder(threading.Thread):
    def __init__(self, device: str, state: 'State',
                 tasks: 'queue.Queue[TorrentTask | None]',
                 batch_size: int, stop: threading.Event, num_workers: int):
        super().__init__(daemon=True, name=f'feed-{device}')
        self.device = device
        self.state = state
        self.tasks = tasks
        self.batch_size = batch_size
        self.stop = stop
        self.num_workers = num_workers

    def run(self) -> None:
        try:
            after: str | None = None
            while not self.stop.is_set():
                batch, after = self.state.queue_stream_torrents(
                    self.device, self.batch_size, after)
                if not batch:
                    return
                for info_hash, piece_length, piece_checked_at, rows in batch:
                    if self.stop.is_set():
                        return
                    files = [
                        FileTask(
                            info_hash=info_hash,
                            api_path=row['api_path'],
                            size=row['size'],
                            absolute_path=Path(row['absolute_path']),
                            ord=row['ord'],
                            is_pad=bool(row['is_pad']),
                        )
                        for row in rows
                    ]
                    task = TorrentTask(
                        info_hash=info_hash,
                        files=files,
                        piece_length=piece_length,
                        piece_checked_at=piece_checked_at,
                        device=self.device,
                    )
                    while not self.stop.is_set():
                        try:
                            self.tasks.put(task, timeout=1)
                            break
                        except queue.Full:
                            continue
                if after is None:
                    return
        except Exception as exc:
            log.exception('[%s] Сбой подачи раздач на чтение: %s', self.device, exc)
        finally:
            # «Раздач больше нет» — каждому потоку чтения. Очередь может быть
            # полной, пока потоки дочитывают большие раздачи: ждём место
            # сколько нужно. Поток без этого сигнала ждал бы новую раздачу
            # вечно, и проход не закончился бы.
            for _ in range(self.num_workers):
                while not self.stop.is_set():
                    try:
                        self.tasks.put(None, timeout=1)
                        break
                    except queue.Full:
                        continue


# --- Pool ---------------------------------------------------------------

class TorrentPool:
    def __init__(self, hasher, live, stop: threading.Event,
                 results_buffer: int = 1000):
        self.hasher = hasher
        self.live = live
        self.stop = stop
        self.workers: dict[str, list[TorrentWorker]] = {}
        self.queues: dict[str, queue.Queue] = {}
        self.feeders: dict[str, TorrentFeeder] = {}
        self.results: 'queue.Queue[FileResult | TorrentResult]' = \
            queue.Queue(maxsize=results_buffer)
        self.lock = threading.Lock()

    def start_device(self, device: str, progress, readers: int,
                     batch_size: int, buffer_size: int) -> None:
        with self.lock:
            if device in self.workers:
                return
            q: 'queue.Queue[TorrentTask | None]' = queue.Queue(maxsize=buffer_size)
            workers_list: list[TorrentWorker] = []
            for i in range(readers):
                w = TorrentWorker(device, q, self.hasher, self.results,
                                  self.stop, progress, i)
                workers_list.append(w)
                w.start()
            feeder = TorrentFeeder(device, self.hasher.state, q,
                                   batch_size, self.stop, readers)
            feeder.start()
            self.workers[device] = workers_list
            self.queues[device] = q
            self.feeders[device] = feeder

    def abort(self) -> None:
        self.stop.set()
        with self.lock:
            for q in self.queues.values():
                try:
                    q.put_nowait(None)
                except queue.Full:
                    pass

    def join(self, timeout: float = 10.0) -> list[str]:
        deadline = time.monotonic() + timeout
        stuck: list[str] = []
        for dev, feeder in self.feeders.items():
            remaining = max(0.0, deadline - time.monotonic())
            feeder.join(timeout=remaining)
            if feeder.is_alive():
                stuck.append(f'feed-{dev}')
        for dev, workers_list in self.workers.items():
            for w in workers_list:
                remaining = max(0.0, deadline - time.monotonic())
                w.join(timeout=remaining)
                if w.is_alive():
                    stuck.append(dev)
        return stuck

    def any_alive(self) -> bool:
        with self.lock:
            return (any(f.is_alive() for f in self.feeders.values())
                    or any(w.is_alive()
                           for lst in self.workers.values() for w in lst))

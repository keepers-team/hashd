"""Движок: discover → parse → plan → hash → redownload → recheck → upload."""
from __future__ import annotations

import configparser
import hashlib
import json
import logging
import os
import queue
import re
import shutil
import subprocess
import threading
import time
from collections import deque
from concurrent.futures import (
    ThreadPoolExecutor, as_completed, wait, FIRST_COMPLETED,
)

try:
    from rich.live import Live
except ImportError:
    Live = None  # type: ignore[assignment]

from config import (
    ClientChanges, compare_clients, Config, DEFAULTS, fmt_ts, to_log_tz,
    OLD_REDOWNLOADED_TAG, OLD_REDOWNLOADING_PART, OLD_VERIFIED_TAG,
    read_webtlo_clients, write_settings_clients,
)
from core import (
    RequestError, Http, Torrent, TorrentClient,
    BencodeError, bdecode_metainfo, torrent_meta,
    ERROR_STATES, is_workable, RUNNING_DL_STATES, STOPPED_PREFIXES,
    torrent_from_row, WAIT_STATES,
)
from display import format_bytes, format_count, format_span, HashLive
from engine_threads import BackupThread, UploadThread, TagReconcileThread
from matcher import (
    analyze_piece_check_feasibility,
    count_non_pad, detect_pad, local_root, match_torrent,
    write_waiting_report,
    check_disk_file, mapped_save_path, place_exists,
)
from state import State
from update import UPDATE_CHECK_SECONDS, update_hashd, UpdateRestart
from workers import (
    FileResult, TorrentResult, TorrentPool,
    device_of,
    long_path, resolve_disk_readers,
)


log = logging.getLogger('hashd')
DISPLAY_REFRESH_HZ = 4
PARSE_AUTO_WORKERS = 32
MIN_BATCH_TORRENTS = 5
MIN_BATCH_FILES = 100
REFRESH_TTL_SECONDS = 2.0
RECHECK_PAUSE_DELAY = 1.0
# Вердикт по перепроверке выносится только после того, как qBittorrent
# был замечен в состоянии checking*/queuedForChecking, либо (для маленьких
# раздач, которые успевают проверяться между опросами) через
# RECHECK_GRACE_SECONDS после отправки recheck. До начала проверки qB
# показывает прежние progress и state (обычно 1.0).
RECHECK_GRACE_SECONDS = 30.0
# Столько раздач одного клиента или диска, ушедших в ошибку между двумя
# обнаружениями (после перезапуска hashd — с последней проверки) —
# проблема места (диск, права, клиент), а не раздач.
MASS_ERRORED_MIN = 10
# Перекачка без движения: redownload_stall_days дней, пока раздача качает
# (остановленная не считается). За одно наблюдение засчитывается не
# больше STALL_STEP_MAX_SECONDS, чтобы время, когда hashd не работал, не
# считалось.
STALL_STEP_MAX_SECONDS = 2 * 3600

# Раздача ждёт своё место (диск, папку, файлы): без перепроверки, пока
# файлы не вернутся.
PLACE_PROBLEMS = ('no_place', 'place', 'no_files')
# Раздача, которой нет ни в одном клиенте: запись и хэши хранятся столько
# дней (вернётся — файлы читать заново не нужно), потом удаляются.
GONE_KEEP_DAYS = 14

# Причины проблем — для waiting.log.
PROBLEM_TEXT = {
    'errored': 'Ошибка в qBittorrent',
    'still_errored': 'Ошибка в qBittorrent осталась после перепроверки',
    'no_place': 'Нет диска или папки раздачи — Ждём, когда обнаружатся',
    'place': 'Много раздач этого диска или клиента разом ушли в ошибку — Ждём',
    'no_files': 'Файлов раздачи нет на диске — Ждём, когда вернутся',
    'below_100': 'Была скачана полностью, теперь неполная',
    'tag': 'Стоит метка проблемы, а в базе проблемы нет',
    'plan_error': 'qBittorrent не отдал список файлов',
    'broken_all': 'Ни один файл не совпал с торрентом',
    'size_mismatch': 'Размер файлов не совпадает',
    'waiting': 'Файлы не найдены',
    'waiting_after_recheck': 'Файлы не найдены после перепроверки',
    'file_fatal': 'Файл не найден, изменился или размер не совпадает',
    'piece_mismatch': 'Битые куски',
    'no_root': 'Нет папки раздачи',
    'recheck_fail': 'Перепроверка нашла битые куски',
    'redownload': 'Перекачивается',
    # {limit} — redownload_stall_days («5 д»).
    'redownload_stalled': 'Перекачка стоит {limit}, пока раздача запущена',
    'redownloaded': 'Перекачана — Ждёт полной проверки hashd',
    'broken': 'Битая раздача',
    'recheck': 'Ждёт перепроверки',
}

# Почему полная проверка hashd невозможна (причина из
# analyze_piece_check_feasibility) — для hashd.log.
SKIP_REASON_TEXT = {
    'no_info': 'В .torrent нет раздела info',
    'real_duplicate_paths': 'В .torrent повторяются пути файлов',
    'no_pieces': 'В .torrent нет хэшей кусков',
}

RUTRACKER_PATTERN = re.compile(r'rutracker|t-ru', re.IGNORECASE)
_HTTP_CODE_RE = re.compile(r'HTTP (\d+)')


def _short_error_msg(msg: str) -> str:
    m = _HTTP_CODE_RE.search(msg)
    if m:
        return f'HTTP {m.group(1)}'
    return msg if len(msg) <= 80 else msg[:77] + '...'


class AlienTorrent(Exception):
    def __init__(self, evidence: str):
        self.evidence = evidence
        super().__init__(evidence)


def lower_priority() -> None:
    try:
        if os.name == 'nt':
            import ctypes
            kernel = ctypes.WinDLL('kernel32', use_last_error=True)
            kernel.GetCurrentProcess.restype = ctypes.c_void_p
            kernel.SetPriorityClass.argtypes = [ctypes.c_void_p, ctypes.c_ulong]
            if not kernel.SetPriorityClass(kernel.GetCurrentProcess(), 0x40):
                raise OSError('SetPriorityClass failed')
        else:
            os.nice(19)
            if ionice := shutil.which('ionice'):
                subprocess.run([ionice, '-c', '3', '-p', str(os.getpid())],
                               stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, timeout=3)
    except (OSError, subprocess.SubprocessError):
        log.warning('Не удалось понизить приоритет hashd в системе. '
                    'Ограничение скорости чтения дисков при этом работает.')


class Step:
    """Шаг с известным числом элементов: на экране полоса + ETA; в hashd.log
    строка в начале (сколько впереди) и в конце (сколько и за сколько).
    Пустой шаг не виден."""

    def __init__(self, live: HashLive, title: str, total: int,
                 unit: str = '') -> None:
        self.live, self.title, self.total, self.unit = live, title, total, unit
        self.done = 0
        self.start = time.monotonic()
        self._shown = 0.0

    def _counted(self, n: int) -> str:
        unit = f'{self.unit[:1].upper()}{self.unit[1:]} ' if self.unit else ''
        return f'{unit}{format_count(n)}'

    def __enter__(self) -> 'Step':
        if self.total > 0:
            self.start = time.monotonic()
            self.live.set_step(self.title, 0, self.total, self.start,
                               self.unit)
            log.info('%s: %s…', self.title, self._counted(self.total),
                     extra={'file_only': True})
        return self

    def advance(self, n: int = 1) -> None:
        self.done += n
        now = time.monotonic()
        if self.total > 0 and (now - self._shown >= 0.25
                               or self.done >= self.total):
            self._shown = now
            self.live.set_step(self.title, min(self.done, self.total),
                               self.total, self.start, self.unit)

    def __exit__(self, exc_type, *_exc) -> bool:
        if self.total > 0:
            self.live.clear_step()
            if exc_type is None:
                log.info('%s: %s за %s.', self.title,
                         self._counted(self.done),
                         format_span(time.monotonic() - self.start),
                         extra={'file_only': True})
        return False


class Timed:
    """Шаг одним запросом (полосы нет): строка в начале, на экране — время
    работы шага, строка в конце — что получилось и за сколько."""

    def __init__(self, live: HashLive, title: str) -> None:
        self.live, self.title = live, title
        self.result = ''
        self.start = time.monotonic()

    def __enter__(self) -> 'Timed':
        self.start = time.monotonic()
        self.live.set_header(f'{self.title}…', since=self.start)
        log.info('%s…', self.title)
        return self

    def __exit__(self, exc_type, *_exc) -> bool:
        self.live.stop_header_clock()
        if exc_type is None:
            took = format_span(time.monotonic() - self.start)
            log.info('%s: %s.', self.title,
                     f'{self.result} — {took}' if self.result else took)
        return False


# --- Hasher ------------------------------------------------------------

class Hasher:
    def __init__(self, config: Config, state: State, console,
                 broken_log: logging.Logger, errors_log: logging.Logger,
                 alien_log: logging.Logger,
                 stop: threading.Event | None = None):
        self.config, self.state, self.console = config, state, console
        self.broken_log = broken_log
        self.errors_log = errors_log
        self.alien_log = alien_log
        self.stop = stop or threading.Event()
        self._pass_wakeup = threading.Event()
        self.api = Http(config.api_url, config.api_timeout, str(config.user_id),
                        config.api_key, config.proxy.as_dict())
        self.clients = {c.id: self._make_client(c) for c in config.clients}
        self._webtlo_error = ''
        self.live = HashLive(console)
        self._live_obj = Live(self.live, console=console,
                              refresh_per_second=DISPLAY_REFRESH_HZ, transient=False)
        self.hash_buffer = max(1, int(config.hash_buffer_mib)) * 1024 * 1024
        self.mib_per_second = config.mib_per_second_per_disk
        # _present — все раздачи доступных клиентов в любом состоянии;
        # _found — те, с которыми можно работать (is_workable). Запись в
        # базе удаляется, только если раздачи нет в _present.
        self._present: dict[str, list[Torrent]] = {}
        # Раздачи, ждущие своё место: что не так (для waiting.log).
        self._place_detail: dict[str, str] = {}
        # Раздачи, чьи файлы вернулись: перед перепроверкой — ещё раз смотрим.
        self._files_back: set[str] = set()
        # Раздачи, вернувшиеся в клиент после «нет ни в одном клиенте»:
        # быстрая проверка файлов (все на месте и нужного размера).
        self._gone_back: set[str] = set()
        # Торрентов во всех клиентах в прошлый раз — цель полосы обнаружения.
        self._discover_goal = 0
        self._found: dict[str, list[Torrent]] = {}
        self._found_lock = threading.RLock()
        self._client_errors: dict[int, str] = {}
        # Клиент не отвечает: с какого времени и когда предупредили.
        self._down_since: dict[int, float] = {}
        self._down_warned: dict[int, float] = {}
        # Последняя строка клиента в hashd.log (пишется, когда изменилась).
        self._client_lines: dict[int, str] = {}
        # Состояние qBittorrent прошлого обнаружения (для «много раздач
        # одного диска/клиента ушли в ошибку разом»).
        self._last_states: dict[str, str] = {}
        self._healthy_lock = threading.Lock()
        self._redownload_lock = threading.Lock()
        self._backoff_index = 0
        self._fatal_hashes: dict[str, set[str]] = {}
        self._attempts: dict[tuple[str, str], int] = {}
        self._size_over_hashes: set[str] = set()
        self._upload_busy = False
        self._upload_force = False
        self._upload_waiting_network = False
        # Keepers API не отвечает: с какого момента и когда повтор
        # (time.monotonic(); 0 — отвечает).
        self._api_down_since = 0.0
        self._api_retry_at = 0.0
        self._upload_fatal = False
        self._batch_torrents_limit = config.upload_batch_torrents
        self._batch_files_limit = config.upload_batch_files
        self._max_payload_bytes = config.upload_max_payload_kb * 1024
        self._piece_ok = 0
        self._piece_broken = 0
        self._piece_no_check = 0
        self._alien_skipped = 0
        self._c_hashed = 0
        self._c_uploaded = 0
        self._c_pending = 0
        # Этот проход: раздач прочитано, хэшей посчитано, принято Keepers
        # API (для строки «Проход завершён»).
        self._pass_read = 0
        self._pass_hashes = 0
        self._pass_sent = 0
        self._last_refresh_ts = 0.0
        # Между проходами числа на экране меняет только фоновая проверка
        # (TagReconcileThread): считаются снова сразу после неё, а не каждые
        # REFRESH_TTL_SECONDS.
        self._between_passes = False
        self._counts_changed = threading.Event()
        # Обновления только что проверены при запуске (hashd.main).
        self._update_checked = time.monotonic()
        self._cached_queue_files = 0
        self._cached_broken = 0
        self._cached_redl = 0
        self._cached_stall = 0.0
        self._cached_recheck = 0
        self._recheck_prefs_value: dict[int, int] = {}
        self._recheck_prefs_failed: set[int] = set()
        self._recheck_lock = threading.Lock()
        # Учёт перепроверок. Статус 'recheck' в БД означает только
        # «нужна перепроверка»; вердикт OK/FAIL выносится лишь по раздачам,
        # чей recheck действительно отправлен в qBittorrent (_recheck_sent_at),
        # и только когда qB его выполнил (_recheck_ready). Раздачи, которые
        # сейчас ведёт _phase_recheck, фоновый поток не трогает.
        self._recheck_sent_at: dict[str, float] = {}
        self._recheck_seen_checking: set[str] = set()
        self._recheck_in_phase: set[str] = set()
        self._recheck_was_running: dict[str, bool | None] = {}
        self._recheck_track_lock = threading.Lock()
        # Потоков чтения по устройствам из [disks].
        self._disk_readers: dict[str, int] = resolve_disk_readers(config)
        # Буфер FileResult на торрент: sha256 вставляются в results только
        # после успешного piece-check (pieces_ok=True / n_pieces=0).
        # Иначе — коррумпированные хэши могли бы улететь на API до purge.
        self._file_buffer: dict[str, list[FileResult]] = {}
        # Недостающие файлы раздач в статусе waiting (для waiting.log).
        self._waiting_details: dict[
            str, tuple[int, list[tuple[str, str, int, int | None]]]] = {}

    # --- учёт отправленных перепроверок ---------------------------------

    def _note_recheck_sent(self, h: str,
                           was_running: bool | None = None) -> None:
        with self._recheck_track_lock:
            self._recheck_sent_at[h] = time.monotonic()
            self._recheck_seen_checking.discard(h)
            self._recheck_was_running[h] = was_running

    def _forget_recheck(self, h: str) -> bool | None:
        """Забыть отправленную перепроверку. Возвращает was_running:
        True — была запущена, False — остановлена, None — в ошибке или
        неизвестно."""
        with self._recheck_track_lock:
            self._recheck_sent_at.pop(h, None)
            self._recheck_seen_checking.discard(h)
            self._recheck_in_phase.discard(h)
            return self._recheck_was_running.pop(h, None)

    def _recheck_was_sent(self, h: str) -> bool:
        with self._recheck_track_lock:
            return h in self._recheck_sent_at

    def _immediate_pending(self) -> bool:
        """Есть отправленные перепроверки без итога (раздача ещё в
        клиенте)."""
        for h in self.state.torrents_by_status('recheck'):
            if self._recheck_was_sent(h) and self._copy(h) is not None:
                return True
        return False

    def _recheck_ready(self, h: str, state: str) -> bool:
        """True — qBittorrent выполнил отправленный recheck, можно
        выносить вердикт. Заодно отмечает, что проверка была замечена."""
        with self._recheck_track_lock:
            sent = self._recheck_sent_at.get(h)
            if sent is None:
                return False
            if state.startswith('checking') or state == 'queuedForChecking':
                self._recheck_seen_checking.add(h)
                return False
            if state in ('allocating', 'moving'):
                return False
            if h in self._recheck_seen_checking:
                return True
            return time.monotonic() - sent >= RECHECK_GRACE_SECONDS

    def check_stop(self) -> None:
        if self.stop.is_set():
            raise KeyboardInterrupt

    def _working_copy(self, info_hash: str) -> Torrent | None:
        """Копия, с которой можно работать: полная, не в ошибке, не
        проверяется и не переносится."""
        with self._found_lock:
            for c in self._found.get(info_hash, []):
                if c.client_id not in self._client_errors:
                    return c
        return None

    def _copy(self, info_hash: str) -> Torrent | None:
        """Копия раздачи в доступном клиенте в любом состоянии (рабочая —
        первой)."""
        t = self._working_copy(info_hash)
        if t is not None:
            return t
        with self._found_lock:
            for c in self._present.get(info_hash, []):
                if c.client_id not in self._client_errors:
                    return c
        return None

    def _client_label(self, client_id: int) -> str:
        client = self.clients.get(client_id)
        if client is not None:
            return client.config.label
        return f'Клиент WebTLO №{client_id} (Нет в settings.ini)'

    def _story(self, h: str, event: str, t: Torrent | None = None,
               **fields) -> None:
        """broken.log: одна строка на каждую смену состояния раздачи, чтобы
        по ним читалась её история."""
        t = t or self._copy(h)
        if t is not None:
            name, client = t.name, self._client_label(t.client_id)
        else:
            rec = self.state.record(h)
            name = self.state.name_of(h) or '?'
            client = self._client_label(rec['client_id']) if rec else '?'
        extra = ''.join(f' {k}={v!r}' if isinstance(v, str) else f' {k}={v}'
                        for k, v in fields.items())
        self.broken_log.info('torrent=%s event=%s name=%r client=%r%s',
                             h, event, name, client, extra)

    def _named(self, h: str) -> str:
        """Раздача, которой нет в клиентах: «Имя» (хэш) или один хэш, если
        имя неизвестно."""
        name = self.state.name_of(h)
        return f'«{name}» ({h})' if name else h

    def _report_problem(self, msg: str) -> None:
        """Найденная и обработанная проблема раздачи: экран и hashd.log
        (история — в broken.log). errors.log — только для настоящих
        ошибок (Keepers API, база, сбои)."""
        log.warning(msg)

    @staticmethod
    def _snapshot(t: Torrent | None) -> str:
        """Состояние раздачи в qBittorrent: когда hashd попробовал всё,
        следующая попытка — когда оно изменится."""
        if t is None:
            return ''
        if t.state in ERROR_STATES:
            kind = 'error'
        elif t.state.startswith(STOPPED_PREFIXES):
            kind = 'stopped'
        else:
            kind = 'running'
        return f'{kind}|{t.pieces_have}|{t.progress:.6f}|{t.save_path}'

    # --- Метки ----------------------------------------------------------

    @staticmethod
    def _tag_set(tags_str: str) -> set[str]:
        return {s.strip() for s in (tags_str or '').split(',') if s.strip()}

    def _problem_tags(self) -> set[str]:
        """Метки, по которым hashd узнаёт проблему (свои и v1.7.1)."""
        cfg = self.config
        names = {cfg.broken_tag, cfg.recheck_tag, cfg.redownloading_tag,
                 f'{cfg.broken_tag} + {OLD_REDOWNLOADING_PART}',
                 f'{DEFAULTS["broken_tag"]} + {OLD_REDOWNLOADING_PART}'}
        names.discard('')
        return names

    def _history_tags(self) -> set[str]:
        """Метки, по которым видно, что раздача уже была полной: Verified,
        Redownloaded и их имена v1.7.1."""
        cfg = self.config
        names = {cfg.verified_tag, cfg.redownloaded_tag,
                 OLD_VERIFIED_TAG, OLD_REDOWNLOADED_TAG}
        names.discard('')
        return names

    @staticmethod
    def _stage(rec) -> str:
        """Этап раздачи по записи в базе:
          ''           — не проблема;
          'verify'     — перепроверка qBittorrent как способ проверки
                         (piece-check невозможен), не проблема;
          'recheck'    — проблема: ждёт перепроверки / перепроверяется
                         (qBittorrent или полной проверкой hashd);
          'redownload' — проблема: перекачивается;
          'redownloaded' — проблема: перекачана (100%), ждёт полной
                         проверки hashd и приёма хэшей Keepers API;
          'broken'     — проблема, hashd попробовал всё (или ждёт диск);
          'ok'         — полностью проверена, все хэши приняты Keepers
                         API: Verified (держится всегда, снятая вручную
                         или пропавшая при переносе — возвращается)."""
        if rec is None:
            return ''
        status, problem = rec['status'], rec['problem']
        if status == 'alien':
            return ''
        if status == 'recheck':
            return 'recheck' if problem else 'verify'
        if rec['redl_active']:
            return 'broken' if rec['gave_up'] else 'redownload'
        if status == 'broken':
            return 'broken'
        if problem:
            if rec['gave_up']:
                return 'broken'
            return 'redownloaded' if problem == 'redownloaded' else 'recheck'
        if status == 'done' and rec['checked_ok'] and rec['verified_at'] > 0:
            return 'ok'
        return ''

    def _stage_tags(self, stage: str) -> tuple[set[str], set[str]]:
        """(нужные метки, метки, которых быть не должно) для этапа."""
        cfg = self.config
        b, r = cfg.broken_tag, cfg.recheck_tag
        rr = cfg.redownloading_tag if cfg.redownloading_tag_enabled else ''
        rd = cfg.redownloaded_tag if cfg.redownloaded_tag_enabled else ''
        v = cfg.verified_tag if cfg.verified_tag_enabled else ''
        if stage == 'verify':
            want = {r}
        elif stage == 'recheck':
            want = {b, r}
        elif stage == 'redownload':
            want = {b, rr or r}
        elif stage == 'redownloaded':
            want = {b, rd}
        elif stage == 'broken':
            want = {b}
        elif stage == 'ok':
            want = {v}
        else:
            want = set()
        want.discard('')
        drop = {x for x in (b, r, rr, cfg.redownloaded_tag) if x} - want
        if stage != 'redownloaded':
            # Redownloaded v1.7.1 (история) снимается со всех раздач.
            drop.add(OLD_REDOWNLOADED_TAG)
        if stage in ('recheck', 'redownload', 'redownloaded', 'broken') and v:
            drop.add(v)
        return want, drop

    def _reconcile_tags(self, hashes: set[str] | None = None,
                        step: str = '') -> None:
        """Метки — по этапу раздачи в базе (свежие метки берутся из
        qBittorrent, по 100 раздач): !broken! / Recheck / Recheck +
        Redownload / Redownloaded при проблеме, Verified у проверенных.
        step — заголовок полосы на экране (для больших наборов)."""
        with self._found_lock:
            if hashes is None:
                present = list(self._present.items())
            else:
                present = [(h, list(self._present.get(h, [])))
                           for h in hashes]
            client_errors = set(self._client_errors)
        by_client: dict[int, dict[str, Torrent]] = {}
        for h, copies in present:
            for t in copies:
                if t.client_id not in client_errors:
                    by_client.setdefault(t.client_id, {})[h] = t
        added = removed = errors = 0
        total = sum(len(items) for items in by_client.values())
        progress = Step(self.live, step, total if step else 0, 'раздач')
        with progress:
            for cid, items in by_client.items():
                a, r, e = self._reconcile_client(cid, items, progress)
                added, removed, errors = added + a, removed + r, errors + e
        if added or removed or errors:
            log.info('Метки: Поставлено %s · Снято %s · Ошибок %s.',
                     format_count(added), format_count(removed), format_count(errors))

    def _reconcile_client(self, cid: int, items: dict[str, Torrent],
                          progress: Step) -> tuple[int, int, int]:
        added = removed = errors = 0
        client = self.clients.get(cid)
        if client is not None:
            hs = list(items)
            for i in range(0, len(hs), 100):
                chunk = hs[i:i + 100]
                progress.advance(len(chunk))
                try:
                    rows = client.torrents_raw(
                        [items[h].client_hash for h in chunk])
                except RequestError as exc:
                    log.debug('Метки · %s: Не удалось прочитать раздачи из '
                              'клиента (%s) — Повторим в следующий проход.',
                              client.config.label, exc)
                    continue
                fresh: dict[str, Torrent] = {}
                for row in rows:
                    t = torrent_from_row(row, cid)
                    if t is not None:
                        fresh[t.info_hash] = t
                recs = self.state.records(chunk)
                adds: dict[tuple[str, ...], list[str]] = {}
                drops: dict[tuple[str, ...], list[str]] = {}
                for h in chunk:
                    cur = fresh.get(h)
                    if cur is None:
                        continue
                    actual = self._tag_set(cur.tags)
                    want, drop = self._stage_tags(self._stage(recs.get(h)))
                    to_add = tuple(sorted(want - actual))
                    to_drop = tuple(sorted(drop & actual))
                    if to_add:
                        adds.setdefault(to_add, []).append(cur.client_hash)
                    if to_drop:
                        drops.setdefault(to_drop, []).append(cur.client_hash)
                for groups, add in ((drops, False), (adds, True)):
                    for tags, chs in groups.items():
                        try:
                            client.tag_hashes(chs, list(tags), add)
                            n = len(chs) * len(tags)
                            if add:
                                added += n
                            else:
                                removed += n
                        except RequestError as exc:
                            errors += 1
                            log.warning('Метки · %s: Не удалось %s %s: %s',
                                        client.config.label,
                                        'поставить' if add else 'снять',
                                        ', '.join(f'«{x}»' for x in tags),
                                        exc)
        return added, removed, errors

    def _reconcile_all(self) -> None:
        """Раз за проход: метки всех раздач, у которых по данным
        обнаружения они расходятся с базой."""
        with self._found_lock:
            present = list(self._present.items())
            client_errors = set(self._client_errors)
        with Timed(self.live, 'Чтение базы для меток') as timed:
            recs = {r['info_hash']: r for r in self.state.all_records()}
            timed.result = f'Раздач {format_count(len(recs))}'
        need: set[str] = set()
        for h, copies in present:
            want, drop = self._stage_tags(self._stage(recs.get(h)))
            for t in copies:
                if t.client_id in client_errors:
                    continue
                actual = self._tag_set(t.tags)
                if (want - actual) or (drop & actual):
                    need.add(h)
        if need:
            self._reconcile_tags(need, step='Исправление меток')

    TAGS_CLIENT_KEY = 'tags_v173_client_{}'

    def _old_tag_names(self) -> tuple[dict[str, str], dict[str, str]]:
        """(старое имя → новое для переименования на раздачах,
        старое имя → новое имя той же метки для списка меток клиента)."""
        cfg = self.config
        renames: dict[str, str] = {}
        if cfg.verified_tag != OLD_VERIFIED_TAG:
            renames[OLD_VERIFIED_TAG] = cfg.verified_tag
        olds = [f'{cfg.broken_tag} + {OLD_REDOWNLOADING_PART}',
                f'{DEFAULTS["broken_tag"]} + {OLD_REDOWNLOADING_PART}']
        if cfg.redownloading_tag != DEFAULTS['redownloading_tag']:
            # Своё имя из v1.7.1 (там метка была «!broken! + имя»).
            olds.append(f'{cfg.broken_tag} + {cfg.redownloading_tag}')
        for old in olds:
            if old != cfg.redownloading_tag:
                renames[old] = cfg.redownloading_tag
        names = dict(renames)
        if OLD_REDOWNLOADED_TAG != cfg.redownloaded_tag:
            names[OLD_REDOWNLOADED_TAG] = cfg.redownloaded_tag
        return renames, names

    def _upgrade_client_tags(self) -> None:
        """Метки v1.7.1 — по каждому клиенту отдельно, как только он
        ответил (один раз на клиент, отметка в базе):
          • verified → Verified, «!broken! + redownloading» →
            «Recheck + Redownload» на раздачах;
          • redownloaded (история v1.7.1) снимается с раздач — нужную
            Redownloaded ставит сверка меток по этапу;
          • старые имена удаляются из списка меток клиента. Переименованная
            метка, отличающаяся от новой только регистром (verified →
            Verified), удаляется, лишь если клиент показывает оба имени
            отдельно (иначе это одна метка, и раздачи с ней остаются)."""
        renames, names = self._old_tag_names()
        with self._found_lock:
            present = list(self._present.items())
            client_errors = set(self._client_errors)
        todo = [cid for cid in sorted(self.clients)
                if cid not in client_errors
                and not self.state.flag(self.TAGS_CLIENT_KEY.format(cid))]
        if not todo:
            return
        wanted = set(todo)
        by_client: dict[int, list[Torrent]] = {}
        for _h, copies in present:
            for t in copies:
                if t.client_id in wanted:
                    by_client.setdefault(t.client_id, []).append(t)
        with Step(self.live, 'Переименование меток v1.7.1', len(todo),
                  'клиентов') as step:
            for cid in todo:
                self._upgrade_one_client(cid, by_client.get(cid, []),
                                         renames, names)
                step.advance()

    def _upgrade_one_client(self, cid: int, torrents: list[Torrent],
                            renames: dict[str, str],
                            names: dict[str, str]) -> None:
        client = self.clients[cid]
        label = client.config.label
        jobs: dict[str, list[str]] = {}
        for t in torrents:
            for old in self._tag_set(t.tags) & names.keys():
                jobs.setdefault(old, []).append(t.client_hash)
        ok = True
        renamed = dropped = 0
        for old, chs in jobs.items():
            new = renames.get(old, '')
            try:
                for i in range(0, len(chs), 100):
                    part = chs[i:i + 100]
                    # Сначала снять старую, потом поставить новую: клиент,
                    # где метки без учёта регистра, иначе снял бы и новую.
                    client.tag_hashes(part, [old], False)
                    if new:
                        client.tag_hashes(part, [new], True)
                if new:
                    renamed += len(chs)
                else:
                    dropped += len(chs)
            except RequestError as exc:
                ok = False
                if new:
                    log.warning('[%s] Не удалось переименовать метку «%s» в '
                                '«%s»: %s — Повторим в следующий проход.',
                                label, old, new, exc)
                else:
                    log.warning('[%s] Не удалось снять метку «%s»: %s — '
                                'Повторим в следующий проход.',
                                label, old, exc)
        deleted: list[str] = []
        if ok:
            try:
                listed = set(client.tag_list())
                for old, new in names.items():
                    if old not in listed:
                        continue
                    if (old in renames and old.casefold() == new.casefold()
                            and new not in listed):
                        # Клиент без учёта регистра: verified и Verified —
                        # одна метка, раздачи с ней остаются.
                        continue
                    deleted.append(old)
                if deleted:
                    client.delete_tags(deleted)
            except RequestError as exc:
                ok = False
                log.warning('[%s] Не удалось убрать старые метки из списка '
                            'меток клиента: %s — Повторим в следующий проход.',
                            label, exc)
        if not ok:
            return  # снова в следующий проход
        self.state.set_flag(self.TAGS_CLIENT_KEY.format(cid))
        if renamed or dropped or deleted:
            parts = []
            if renamed:
                parts.append(f'Переименованы у раздач {renamed}')
            if dropped:
                parts.append('Старая метка redownloaded снята у раздач '
                             f'{dropped}')
            if deleted:
                parts.append('Удалены из списка меток: '
                             + ', '.join(f'«{x}»' for x in sorted(deleted)))
            log.info('[%s] Метки v1.7.1: %s.', label, ' · '.join(parts))

    # Фоновый поток не ставит Verified большими партиями: их ставит
    # основной проход, с полосой на экране.
    BACKGROUND_PROMOTE_MAX = 1000

    def _promote_healthy(self, background: bool = False) -> int:
        """Раздача прошла полную проверку, и все её хэши приняты Keepers
        API → этап «ok» (Verified), проблема снята (снимаются и её метки,
        в том числе Redownloaded). Метки ставятся пачками по 100."""
        if not self._healthy_lock.acquire(blocking=False):
            return 0
        try:
            rows = self.state.healthy_candidates()
            if not rows or (background
                            and len(rows) > self.BACKGROUND_PROMOTE_MAX):
                return 0
            items: list[tuple[str, bool]] = []
            info: dict[str, tuple[Torrent, str]] = {}
            for r in rows:
                h = r['info_hash']
                if r['problem'] in PLACE_PROBLEMS:
                    continue  # ждёт свои файлы: решает _scan_problems
                t = self._copy(h)
                if t is None or not t.complete or t.state in ERROR_STATES:
                    continue
                items.append((h, r['verified_at'] == 0))
                info[h] = (t, r['problem'])
            promoted: list[str] = []
            with Step(self.live, 'Отметка Verified в базе',
                      0 if background else len(items), 'раздач') as step:
                for i in range(0, len(items), 1000):
                    part = items[i:i + 1000]
                    promoted += self.state.promote_many(part)
                    step.advance(len(part))
            if not promoted:
                return 0
            self._reconcile_tags(hashes=set(promoted),
                                 step='' if background
                                 else 'Установка меток Verified')
            for h in promoted:
                t, problem = info[h]
                if problem:
                    redownloaded = problem == 'redownloaded'
                    log.info('Раздача «%s» (%s, %s) проверена полностью — '
                             'Снова Verified%s.',
                             t.name, self._client_label(t.client_id), h,
                             ' (После перекачки)' if redownloaded else '')
                    self._story(h, 'ok', t, redownloaded=redownloaded)
            return len(promoted)
        finally:
            self._healthy_lock.release()

    def _start_redownload(self, h: str, stop_after: bool = False) -> bool:
        t = self._copy(h)
        if not t:
            return False
        client = self.clients.get(t.client_id)
        if not client:
            return False
        try:
            client.resume([t.client_hash])
        except RequestError as exc:
            log.warning('Перекачка: «%s» (%s) — Не удалось запустить раздачу '
                        'в qBittorrent: %s',
                        t.name, client.config.label, exc)
            return False
        self.state.set_redownload_at(h, time.time())
        self.state.mark_redownload_started(h, stop_after)
        self.state.add_try(h)
        self._reconcile_tags(hashes={h})
        log.info('Перекачка: «%s» (%s, %s) — Запущена.',
                 t.name, client.config.label, h)
        self._story(h, 'redownload_started', t, stop_after=stop_after)
        return True

    def _start_immediate_recheck(self, h: str) -> None:
        t = self._copy(h)
        if not t:
            return
        client = self.clients.get(t.client_id)
        if not client:
            return
        try:
            rows = client.torrents_raw([t.client_hash])
            if not rows:
                return
            state = str(rows[0].get('state', ''))
            # Раздачу в ошибке не останавливаем: qBittorrent сам вернёт
            # её в прежнее (запущена / остановлена) после проверки.
            was_running: bool | None = (
                None if state in ERROR_STATES
                else not state.startswith(STOPPED_PREFIXES))
            if was_running:
                client.pause([t.client_hash])
                self.stop.wait(1.0)
            client.recheck([t.client_hash])
            # Вердикт — только после того, как qB реально выполнил
            # проверку (см. _recheck_ready).
            self._note_recheck_sent(h, was_running)
            self.state.add_try(h)
            log.info('Перепроверка: «%s» (%s, %s) — Запущена в qBittorrent.',
                     t.name, client.config.label, h)
        except RequestError as exc:
            log.warning('Перепроверка: «%s» (%s) — Не удалось запустить '
                        'в qBittorrent: %s',
                        t.name, client.config.label, exc)

    def _api_wait_text(self) -> str:
        """«Keepers API не отвечает · ждём 1 ч 12 мин · повтор через 45 с»."""
        if not (self._upload_waiting_network and self._api_down_since):
            return ''
        now = time.monotonic()
        return (f'Keepers API не отвечает '
                f'{format_span(now - self._api_down_since)} · Следующая '
                f'попытка через '
                f'{format_span(max(0.0, self._api_retry_at - now))}')

    def _refresh_overall(self, force: bool = False) -> None:
        now = time.monotonic()
        fresh = (not self._counts_changed.is_set() if self._between_passes
                 else now - self._last_refresh_ts < REFRESH_TTL_SECONDS)
        if fresh and not force:
            self.live.set_overall(
                hashed=self._c_hashed,
                uploaded=self._c_uploaded,
                queue_files=self._cached_queue_files,
                pending_upload=self._c_pending,
                upload_threshold=self.config.upload_threshold,
                broken_torrents=self._cached_broken,
                redl_active=self._cached_redl,
                redl_stall=self._cached_stall,
                redl_limit=self.config.stall_limit_text,
                recheck_pending=self._cached_recheck,
                upload_busy=self._upload_busy,
                upload_waiting_network=self._upload_waiting_network,
                api_wait=self._api_wait_text(),
            )
            return
        self._last_refresh_ts = now
        self._counts_changed.clear()      # До чтения: изменится во время него — прочитаем ещё раз.
        self._cached_queue_files = self.state.queue_count()
        (self._cached_broken, self._cached_redl,
         self._cached_stall) = self.state.broken_split()
        self._cached_recheck = self.state.recheck_count()
        self.live.set_overall(
            hashed=self._c_hashed,
            uploaded=self._c_uploaded,
            queue_files=self._cached_queue_files,
            pending_upload=self._c_pending,
            upload_threshold=self.config.upload_threshold,
            broken_torrents=self._cached_broken,
            redl_active=self._cached_redl,
            redl_stall=self._cached_stall,
            redl_limit=self.config.stall_limit_text,
            recheck_pending=self._cached_recheck,
            upload_busy=self._upload_busy,
            upload_waiting_network=self._upload_waiting_network,
            api_wait=self._api_wait_text(),
        )

    def _should_recheck(self, info_hash: str) -> bool:
        if not self.config.recheck_suspicious:
            return False
        t = self._working_copy(info_hash)
        if t is None:
            return False
        if t.progress < 0.99:
            return False
        meta = self.state.load_torrent_piece_meta(info_hash)
        if meta and meta[2] in (-1, -4):
            return False
        return True

    # --- Стартовая загрузка БД с прогрессом -----------------------------

    def _load_database(self) -> None:
        """Старт: счётчики хэшей из базы (один запрос по всем хэшам — на
        большой базе минуты: на экране идёт время), сброс незаконченного
        чтения прошлого запуска."""
        with Timed(self.live, 'Загрузка базы данных') as timed:
            hashed, uploaded, pending = self.state.counts()
            self._c_hashed = hashed
            self._c_uploaded = uploaded
            self._c_pending = pending
            with self.state._lock:
                with self.state.db:
                    qrows = self.state.db.execute('DELETE FROM queue').rowcount
                    planned = self.state.db.execute(
                        "UPDATE torrents SET status='parsed' "
                        "WHERE status='planned'").rowcount
            repaired = self.state.repair_unverified_recheck_ok()
            timed.result = (f'Хэшей {format_count(hashed)} · Принято Keepers '
                            f'API {format_count(uploaded)} · Ждут отправки '
                            f'{format_count(pending)}')
        if pending > 0:
            log.info('Хэшей, не отправленных с прошлого запуска: %s — Будут '
                     'отправлены в Keepers API.', format_count(pending))
        if qrows or planned:
            log.info('Чтение, не законченное в прошлый раз, сброшено: Файлов '
                     'в очереди %s · Раздач %s — Их файлы будут найдены и '
                     'прочитаны заново.', format_count(qrows), format_count(planned))
        if repaired:
            log.info('Исправление базы: Раздач, принятых только по '
                     'перепроверке qBittorrent — %s. Они один раз пройдут '
                     'полную проверку hashd.', format_count(repaired))
        self._refresh_overall(force=True)

    # --- Фаза 1: обнаружение --------------------------------------------

    def _discover(self) -> None:
        """Все раздачи всех клиентов в любом состоянии (_present) и те,
        с которыми можно работать (_found)."""
        self.live.set_header('Чтение списка раздач из клиентов…')
        if not self.clients:
            with self._found_lock:
                self._present, self._found, self._client_errors = {}, {}, {}
            return
        include_incomplete = self.config.hash_partial_torrents

        def fetch(client: TorrentClient):
            try:
                client.detect_webapi_version()
                return client.config.id, client.all_torrents(), None
            except (RequestError, KeyError, TypeError, ValueError) as exc:
                return client.config.id, [], str(exc)

        present: dict[str, list[Torrent]] = {}
        found: dict[str, list[Torrent]] = {}
        client_errors: dict[int, str] = {}
        totals = {'work': 0, 'incomplete': 0, 'err': 0, 'wait': 0}
        n_clients = len(self.clients)
        if not self._discover_goal:
            self._discover_goal = self.state.get_int('discover_total')
        seen = done = 0
        self.live.set_discover(0, n_clients, 0, self._discover_goal)
        try:
            with ThreadPoolExecutor(max_workers=n_clients,
                                    thread_name_prefix='discover') as ex:
                futures = [ex.submit(fetch, c) for c in self.clients.values()]
                for fut in as_completed(futures):
                    cid, items, err = fut.result()
                    done += 1
                    seen += len(items)
                    self.live.set_discover(done, n_clients, seen,
                                           self._discover_goal)
                    label = self.clients[cid].config.label
                    if err:
                        client_errors[cid] = err
                        self._client_down(cid, label, err)
                        continue
                    if (self._down_since.pop(cid, None)
                            or self.state.get_int(f'client_down_{cid}')):
                        self.state.set_value(f'client_down_{cid}', '0')
                        log.info('[%s] Клиент снова отвечает.', label)
                    n_work = n_err = n_wait = n_incomplete = 0
                    for t in items:
                        present.setdefault(t.info_hash, []).append(t)
                        if is_workable(t, include_incomplete):
                            found.setdefault(t.info_hash, []).append(t)
                            n_work += 1
                        elif t.state in ERROR_STATES:
                            n_err += 1
                        elif t.state in WAIT_STATES:
                            n_wait += 1
                        else:
                            n_incomplete += 1
                    parts = [f'В работе {format_count(n_work)}']
                    if n_incomplete:
                        parts.append(f'Неполных {format_count(n_incomplete)}')
                    if n_err:
                        parts.append(f'С ошибкой {format_count(n_err)}')
                    if n_wait:
                        parts.append('Проверяются или переносятся '
                                     f'{format_count(n_wait)}')
                    totals['work'] += n_work
                    totals['incomplete'] += n_incomplete
                    totals['err'] += n_err
                    totals['wait'] += n_wait
                    # Строка клиента — при первом проходе и когда числа
                    # изменились; на экране — только если есть раздачи с
                    # ошибкой, полный список — в hashd.log.
                    line = (f'Раздач {format_count(len(items))}: '
                            f'{" · ".join(parts)}')
                    if self._client_lines.get(cid) != line:
                        self._client_lines[cid] = line
                        log.info('[%s] %s.', label, line,
                                 extra={} if n_err else {'file_only': True})
        finally:
            self.live.clear_discover()
        if client_errors and len(client_errors) == len(self.clients):
            with self._found_lock:
                self._client_errors = client_errors
            raise RequestError('Ни один клиент qBittorrent не отвечает.')

        with self._found_lock:
            self._present = present
            self._found = found
            self._client_errors = client_errors
        parts = [f'В работе {format_count(totals["work"])}']
        if totals['incomplete']:
            parts.append(f'Неполных {format_count(totals["incomplete"])}')
        if totals['err']:
            parts.append(f'С ошибкой {format_count(totals["err"])}')
        if totals['wait']:
            parts.append('Проверяются или переносятся '
                         f'{format_count(totals["wait"])}')
        log.info('Клиентов отвечает %s из %s · Раздач %s (Без повторов %s) '
                 '· %s.',
                 format_count(n_clients - len(client_errors)),
                 format_count(n_clients), format_count(seen),
                 format_count(len(present)), ' · '.join(parts))
        if seen and seen != self._discover_goal and not client_errors:
            self._discover_goal = seen
            self.state.set_value('discover_total', str(seen))

    def _make_client(self, c) -> TorrentClient:
        return TorrentClient(c, self.config.client_requests_per_second,
                             max_pool_size=max(
                                 16, self.config.plan_concurrency or 32))

    # --- Клиенты из config.ini WebTLO ------------------------------------

    CLIENT_IDS_KEY = 'v173_client_ids'

    def _follow_webtlo(self) -> None:
        """Каждый проход: клиенты qBittorrent из config.ini WebTLO (если он
        рядом со скриптом) → клиенты hashd и settings.ini. Новый — добавлен,
        изменённый (адрес, логин, пароль, имя) — обновлён, убранный —
        убран; его раздачи, найденные в других клиентах, переходят туда,
        остальные хранятся GONE_KEEP_DAYS дней. Первый раз номера клиентов
        hashd переходят на id WebTLO (сопоставление по адресу)."""
        cfg = self.config
        path = cfg.webtlo_path
        if path is None or cfg.settings_path is None or not path.exists():
            return
        try:
            fresh = read_webtlo_clients(path)
        except (OSError, ValueError, configparser.Error) as exc:
            if self._webtlo_error != str(exc):
                self._webtlo_error = str(exc)
                log.warning('Не удалось прочитать config.ini WebTLO (%s): '
                            'Список клиентов hashd оставлен как был.', exc)
            return
        self._webtlo_error = ''
        if not fresh:
            return
        first = not self.state.flag(self.CLIENT_IDS_KEY)
        changes = compare_clients(cfg.clients, fresh, address_first=first)
        if changes.any:
            self._apply_client_changes(changes, first)
        if first:
            self.state.set_flag(self.CLIENT_IDS_KEY)

    def _apply_client_changes(self, ch: ClientChanges, first: bool) -> None:
        cfg = self.config
        write_settings_clients(cfg.settings_path, ch.clients, ch.remap)
        moved = 0
        if ch.remap:
            moved = self.state.remap_clients(ch.remap)
            for pm in cfg.path_maps:
                pm.client_id = ch.remap.get(pm.client_id, pm.client_id)
            cfg.roots = {ch.remap.get(k, k): v for k, v in cfg.roots.items()}
        old = self.clients
        fresh: dict[int, TorrentClient] = {}
        for c in ch.clients:
            prev = old.get(c.id)
            fresh[c.id] = (prev if prev is not None and prev.config == c
                           else self._make_client(c))
        cfg.clients = list(ch.clients)
        self.clients = fresh
        with self._found_lock:
            # Копии раздач со старыми номерами клиентов — до обнаружения.
            self._present, self._found = {}, {}
            self._client_errors = {}
        for d in (self._down_since, self._down_warned, self._client_lines):
            for cid in list(d):
                if cid not in fresh:
                    d.pop(cid, None)
        if first and ch.remap:
            log.info('Номера клиентов hashd теперь как в WebTLO: Изменено '
                     'номеров %s (Раздач в базе %s · path-map и root '
                     'обновлены тоже).', format_count(len(ch.remap)), format_count(moved))
        for c in ch.added:
            log.info('[%s] Новый клиент в WebTLO — Добавлен в hashd.',
                     c.label)
        for c, what in ch.changed:
            what_text = ', '.join(what)
            log.info('[%s] Клиент изменён в WebTLO (%s) — Настройки hashd '
                     'обновлены.', c.label,
                     what_text[:1].upper() + what_text[1:])
        for c in ch.removed:
            log.warning('[%s] Клиент убран из WebTLO — Убран и из hashd. Его '
                        'раздачи, которые есть в других клиентах, теперь '
                        'числятся там. Остальные хранятся в базе %d дней.',
                        c.label, GONE_KEEP_DAYS)
        log.info('Клиенты обновлены из config.ini')

    # Клиент в списке, но не отвечает: его раздачи не трогаем, пробуем
    # каждый проход; на экране — когда перестал отвечать и раз в сутки.
    CLIENT_DOWN_WARN_SECONDS = 24 * 3600

    def _client_down(self, cid: int, label: str, err: str) -> None:
        now = time.time()
        since = self._down_since.get(cid)
        if since is None:
            # Не отвечал и до перезапуска hashd: время — из базы.
            since = float(self.state.get_int(f'client_down_{cid}'))
            if since:
                self._down_since[cid] = since
                self._down_warned.setdefault(cid, since)
        if since is None or not since:
            self._down_since[cid] = now
            self._down_warned[cid] = now
            self.state.set_value(f'client_down_{cid}', str(int(now)))
            log.warning('[%s] Клиент не отвечает (%s). Его раздачи hashd не '
                        'трогает и пробует подключиться каждый проход.',
                        label, err)
            return
        if now - self._down_warned.get(cid, since) >= \
                self.CLIENT_DOWN_WARN_SECONDS:
            self._down_warned[cid] = now
            log.warning('[%s] Клиент не отвечает уже %s (%s). Проверьте его '
                        'или уберите из WebTLO — Тогда hashd уберёт его и '
                        'из своих настроек.', label,
                        format_span(now - since), err)
        else:
            log.debug('[%s] Клиент не отвечает: %s', label, err)

    def _refresh_copy(self, t: Torrent) -> None:
        """Свежее состояние раздачи (после перепроверки или перекачки) —
        чтобы полная проверка hashd прошла в этом же проходе."""
        include_incomplete = self.config.hash_partial_torrents
        with self._found_lock:
            def put(d: dict[str, list[Torrent]]) -> None:
                copies = [c for c in d.get(t.info_hash, [])
                          if c.client_id != t.client_id]
                d[t.info_hash] = copies + [t]
            put(self._present)
            if is_workable(t, include_incomplete):
                put(self._found)
            else:
                rest = [c for c in self._found.get(t.info_hash, [])
                        if c.client_id != t.client_id]
                if rest:
                    self._found[t.info_hash] = rest
                else:
                    self._found.pop(t.info_hash, None)

    def _reset_completed_partial(self) -> list[str]:
        reset: list[str] = []
        done = self.state.torrents_by_status('done')
        step = Step(self.live, 'Поиск докачанных раздач', len(done), 'раздач')
        with step:
            for h in done:
                step.advance()
                if self._partial_done(h):
                    self.state.reset_partial_to_parsed(h)
                    reset.append(h)
        if reset:
            log.info('Докачались раздачи, прочитанные неполными: %s — Будут '
                     'прочитаны заново с полной проверкой hashd.', format_count(len(reset)))
        return reset

    def _partial_done(self, h: str) -> bool:
        """Раздача хэширована неполной (-1) и теперь докачана."""
        t = self._working_copy(h)
        if t is None or not t.complete:
            return False
        meta = self.state.load_torrent_piece_meta(h)
        if not meta or meta[2] != -1:
            return False
        rec = self.state.record(h)
        # -1 после успешной перепроверки — не частичный.
        return not (rec is not None and rec['checked_ok'])

    # --- Фаза 2: синхронизация БД ---------------------------------------

    def _sync_db(self) -> None:
        """Новые раздачи — в базу. Раздачи, которой нет ни в одном
        клиенте, запись с хэшами хранится GONE_KEEP_DAYS дней (вернётся —
        быстрая проверка файлов, хэши на месте); потом удаляется. Раздачи
        недоступного клиента не трогаются."""
        if self._client_errors:
            log.info('Обновление списка раздач: Не отвечают %s — Их раздачи '
                     'не трогаем.',
                     ', '.join(self._client_label(c)
                               for c in sorted(self._client_errors)))
        with Timed(self.live, 'Обновление списка раздач') as timed:
            timed.result = self._sync_db_inner()

    def _sync_db_inner(self) -> str:
        existing = self.state.all_torrents_client_map()
        gone_since = self.state.gone_map()
        with self._found_lock:
            present = dict(self._present)
        problem_tags = self._problem_tags()
        known_tags = problem_tags | self._history_tags()

        newly_gone: list[tuple[str, int]] = []
        expired: list[str] = []
        back: list[str] = []
        new_hashes: list[tuple[str, int]] = []
        forgotten: list[tuple[str, int, bool]] = []
        to_update: list[tuple[str, int]] = []
        protected_by_client: dict[int, int] = {}
        protected_unknown = 0

        for h in present:
            t = self._copy(h)
            if t is None:
                continue
            prev = existing.get(h)
            if prev is not None:
                if h in gone_since:
                    back.append(h)
                if prev != t.client_id and prev not in {
                        c.client_id for c in present.get(h, [])}:
                    to_update.append((h, t.client_id))
                continue
            if t.state in WAIT_STATES:
                continue  # решим, когда вернётся в обычное состояние
            if (is_workable(t, self.config.hash_partial_torrents)
                    or t.state in ERROR_STATES):
                new_hashes.append((h, t.client_id))
                continue
            tags = self._tag_set(t.tags)
            if tags & known_tags:
                redownloading = bool(tags & (problem_tags - {
                    self.config.broken_tag, self.config.recheck_tag}))
                forgotten.append((h, t.client_id, redownloading))

        keep_until = time.time() - GONE_KEEP_DAYS * 86400
        for h, cid in existing.items():
            if h in present:
                continue
            if h in gone_since:
                if gone_since[h] < keep_until:
                    expired.append(h)
                continue
            if cid == 0:
                protected_unknown += 1
                continue
            if cid in self.clients and cid in self._client_errors:
                # Клиент в списке, но не ответил: ждём его.
                protected_by_client[cid] = protected_by_client.get(cid, 0) + 1
                continue
            newly_gone.append((h, cid))

        for h, cid in newly_gone:
            self._file_buffer.pop(h, None)
            self.state.mark_gone(h)
            log.info('Раздачи %s нет ни в одном клиенте (Была в %s): Запись и '
                     'хэши хранятся %d дней.', self._named(h),
                     self._client_label(cid),
                     GONE_KEEP_DAYS, extra={'file_only': True})
            self._story(h, 'gone_from_client', None,
                        keep_days=GONE_KEEP_DAYS)
        for h in expired:
            log.info('Раздача %s: %d дней нет ни в одном клиенте — Удалена '
                     'из базы вместе с хэшами.', self._named(h), GONE_KEEP_DAYS,
                     extra={'file_only': True})
            self._story(h, 'deleted_after_gone', None)
            results_n, accepted_n, _q_n, _wb = self.state.delete_torrent(h)
            self._c_hashed -= results_n
            self._c_uploaded -= accepted_n
            self._c_pending -= (results_n - accepted_n)
        if back:
            self.state.unmark_gone(back)
            self._gone_back.update(back)
            for h in back:
                self._story(h, 'back_in_client', None)

        if new_hashes:
            self.state.add_torrents_bulk(new_hashes)
        for h, cid, redownloading in forgotten:
            self.state.add_forgotten(h, cid, redownloading)
            t = self._copy(h)
            log.info('Раздача «%s» (%s, %s): Метка hashd есть, а записи в '
                     'базе нет — Запись восстановлена%s.',
                     t.name if t else '?', self._client_label(cid), h,
                     ' · Перекачка продолжается' if redownloading else '')
            self._story(h, 'record_restored', t,
                        redownloading=redownloading)
        if to_update:
            self.state.update_torrents_client_bulk(to_update)
        self._save_names({*existing, *(h for h, _ in new_hashes),
                          *(h for h, _, _ in forgotten)})

        if protected_by_client or protected_unknown:
            parts = [f'{self._client_label(c)}: {format_count(n)}'
                     for c, n in sorted(protected_by_client.items())]
            if protected_unknown:
                parts.append('Клиент неизвестен: '
                             f'{format_count(protected_unknown)}')
            total = sum(protected_by_client.values()) + protected_unknown
            log.info('Обновление списка раздач: Не трогаем раздачи клиентов, '
                     'которые не отвечают — %s: %s.', format_count(total),
                     ', '.join(parts))

        # Всегда три числа: новые, пропавшие (хранятся GONE_KEEP_DAYS
        # дней), вернувшиеся; остальное — когда было.
        parts = [f'Новых {format_count(len(new_hashes))}',
                 f'Пропало {format_count(len(newly_gone))}',
                 f'Вернулось {format_count(len(back))}']
        if forgotten:
            parts.append('Восстановлено по меткам '
                         f'{format_count(len(forgotten))}')
        if to_update:
            parts.append('Перешли в другой клиент '
                         f'{format_count(len(to_update))}')
        if expired:
            parts.append(f'Удалено {format_count(len(expired))} (Пропали больше '
                         f'{GONE_KEEP_DAYS} дней назад)')
        return ' · '.join(parts)

    def _save_names(self, known: set[str]) -> None:
        """Имена раздач базы — как сейчас в клиентах: broken.log и hashd.log
        покажут имя и тогда, когда раздачи уже нет ни в одном клиенте."""
        saved = self.state.names()
        with self._found_lock:
            present = list(self._present)
        changed = []
        for h in present:
            t = self._copy(h) if h in known else None
            if t is not None and t.name and saved.get(h) != t.name:
                changed.append((h, t.name))
        self.state.set_names(changed)

    # --- Проблемы, которые видны по состоянию в qBittorrent --------------

    def _recheck_problem(self, h: str, t: Torrent, problem: str,
                         event: str, immediate: bool = True,
                         **fields) -> None:
        """Проблема → перепроверка qBittorrent (или только !broken!, если
        перепроверки выключены)."""
        if not self.config.recheck_suspicious:
            self._found_problem_broken(h, t, problem,
                                       note='recheck_suspicious=false',
                                       **fields)
            return
        self.state.mark_piece_check_needs_recheck(h, problem)
        self._reconcile_tags(hashes={h})
        self._story(h, event, t, reason=problem, next='recheck',
                    state=t.state, progress=round(t.progress, 4), **fields)
        if (immediate and self.config.redownload_immediately
                and self.config.redownload_broken):
            self._start_immediate_recheck(h)

    def _scan_problems(self) -> None:
        """Раздачи в ошибке («Errored», «Missing files»), полные раздачи,
        ставшие неполными, раздачи с меткой проблемы и проверенные
        раздачи, чья папка сменилась (или что вернулись в клиент): все ли
        файлы на месте и нужного размера."""
        with self._found_lock:
            hashes = list(self._present)
        if not hashes:
            self._last_states = {}
            return
        with Step(self.live, 'Поиск проблемных раздач', len(hashes),
                  'раздач') as step:
            self._scan_problems_inner(hashes, step)

    def _scan_problems_inner(self, hashes: list[str], step: Step) -> None:
        recs = self.state.records(hashes)
        problem_tags = self._problem_tags()
        history_tags = self._history_tags()
        last_states = self._last_states
        new_states: dict[str, str] = {}
        # Раздачи в ошибке, чей диск/папка на месте: (h, t, device, newly).
        errored: list[tuple[str, Torrent, str, bool]] = []
        # Полные раздачи с меткой проблемы и без проблемы в базе.
        tag_cands: list[Torrent] = []
        # Раздачи, ждущие своего места, по клиентам: файлы снова на месте
        # (back) и всё ещё нет (waiting).
        back: dict[int, list[tuple[str, Torrent]]] = {}
        waiting: dict[int, list[tuple[Torrent, bool, int, int]]] = {}
        self._place_detail = {}
        # Проверенные раздачи, чья папка сменилась или что вернулись в
        # клиент; папки раздач для записи в базу.
        moved: list[tuple[str, Torrent, object]] = []
        paths: dict[str, str] = {}
        gone_back, self._gone_back = self._gone_back, set()

        for h in hashes:
            step.advance()
            t = self._copy(h)
            if t is None:
                continue
            new_states[h] = t.state
            rec = recs.get(h)
            if rec is None or rec['status'] in ('new', 'alien'):
                continue
            if t.state in WAIT_STATES:
                continue  # проверка / перенос: ждём, ничего не делаем
            status, problem = rec['status'], rec['problem']
            if status == 'recheck' or rec['redl_active']:
                continue  # ведут _phase_recheck / _check_redownloads
            tags = self._tag_set(t.tags)

            if t.state in ERROR_STATES:
                if (status == 'broken' and rec['gave_up']
                        and problem not in PLACE_PROBLEMS):
                    continue  # ждёт broken_recheck_hours (_retry_broken)
                if problem in PLACE_PROBLEMS or not place_exists(self.config, t):
                    self._place_wait(h, t, rec, back, waiting)
                    continue
                try:
                    dev = device_of(mapped_save_path(self.config, t))
                except (OSError, ValueError):
                    dev = 'default'
                # Ушла в ошибку только что: в прошлом обнаружении была в
                # обычном состоянии, а после перезапуска hashd — в базе
                # была в порядке (проверена, без проблемы).
                prev = last_states.get(h)
                if prev is not None:
                    newly = prev not in ERROR_STATES
                else:
                    newly = status == 'done' and not problem
                errored.append((h, t, dev, newly))
                continue

            if problem in PLACE_PROBLEMS and t.complete:
                # Раздача в обычном состоянии. Файлы все на месте и нужного
                # размера — прежнее состояние, Verified снова по правилу;
                # нет — ждём дальше.
                if not self._files_in_place(t):
                    self._place_wait(h, t, rec, back, waiting)
                    continue
                self.state.clear_problem(h)
                self._reconcile_tags(hashes={h})
                log.info('Раздача «%s» (%s, %s): Файлы на месте, ошибки нет '
                         '— Проблема снята.',
                         t.name, self._client_label(t.client_id), h)
                self._story(h, 'back_to_normal', t, state=t.state)
                continue

            if (problem == 'still_errored' and status == 'broken'
                    and t.complete):
                # Ошибка ушла (её исправили в клиенте): полная проверка
                # hashd сейчас, не через broken_recheck_hours.
                self.state.retry_to_parsed(h)
                self._reconcile_tags(hashes={h})
                log.info('Раздача «%s» (%s, %s): Ошибки в qBittorrent больше '
                         'нет — Будет полная проверка hashd.', t.name,
                         self._client_label(t.client_id), h)
                self._story(h, 'back_to_normal', t, state=t.state,
                            next='hashd_check')
                continue

            if (not t.complete and problem == 'redownload'
                    and rec['redownload_at'] > 0
                    and status in ('parsed', 'waiting')):
                # Восстановленная запись перекачки: та же перекачка, те же
                # правила (100% → проверка, 5 дней без движения).
                self.state.mark_redownload_started(
                    h, stop_after=False)
                self._reconcile_tags(hashes={h})
                self._story(h, 'redownload_tracked', t,
                            progress=round(t.progress, 4))
                continue

            if t.complete:
                if status == 'done' and not problem:
                    old = rec['save_path']
                    if (old and old != t.save_path) or h in gone_back:
                        moved.append((h, t, rec))
                    elif old != t.save_path:
                        paths[h] = t.save_path
                if (not problem and status != 'broken'
                        and tags & problem_tags):
                    tag_cands.append(t)  # решение — по свежим меткам ниже
                continue

            # Неполная раздача (не перекачка).
            if status == 'broken':
                continue  # ждёт перекачки в конце прохода или _retry_broken
            known_complete = bool(rec['checked_ok']
                                  or rec['piece_checked_at'] > 0
                                  or tags & history_tags)
            if known_complete or (problem and not rec['gave_up']):
                self._recheck_problem(h, t, problem or 'below_100',
                                      'incomplete')

        # Много раздач одного клиента или диска ушли в ошибку разом —
        # это проблема места, а не раздач: одно предупреждение, ждём.
        groups: dict[tuple[str, object], list[str]] = {}
        for h, t, dev, newly in errored:
            if newly:
                groups.setdefault(('клиент', t.client_id), []).append(h)
                groups.setdefault(('диск', dev), []).append(h)
        mass: set[str] = set()
        for (kind, key), members in groups.items():
            if len(members) < MASS_ERRORED_MIN:
                continue
            fresh = [h for h in members if h not in mass]
            if not fresh:
                continue  # те же раздачи уже в другой группе
            mass.update(members)
            where = (self._client_label(key) if kind == 'клиент' else key)
            next_pass = self._next_pass_text()
            log.warning('Разом ушли в ошибку раздач %s (%s %s) — Похоже, дело '
                        'в диске или клиенте, а не в раздачах. Перепроверку '
                        'не запускаем. %s hashd посмотрит их файлы: Все на '
                        'месте — Перепроверка в qBittorrent, по одной раздаче '
                        'на диск · Нет — Ждём дальше.', format_count(len(members)),
                        kind[:1].upper() + kind[1:], where,
                        next_pass[:1].upper() + next_pass[1:])
            for h in fresh:
                t = self._copy(h)
                self.state.set_problem(h, 'place', gave_up=True,
                                       snapshot=self._snapshot(t))
                self._story(h, 'mass_error', t, group=f'{kind} {where}',
                            count=len(members))
        if mass:
            self._reconcile_tags(hashes=mass)

        for h, t, _dev, _newly in errored:
            if h in mass:
                continue
            self._recheck_problem(h, t, 'errored', 'errored')
        self._check_moved(moved, paths, back, waiting)
        self.state.set_save_paths(list(paths.items()))
        self._place_report(back, waiting)
        self._last_states = new_states
        if tag_cands:
            self._problem_tag_found(tag_cands, problem_tags)

    def _files_in_place(self, t: Torrent) -> bool:
        """Папка есть, и все файлы раздачи на месте и нужного размера."""
        if not place_exists(self.config, t):
            return False
        files = self._place_files(t)
        return files is not None and not files[0]

    def _check_moved(self, moved: list, paths: dict[str, str],
                     back: dict, waiting: dict) -> None:
        """Проверенная раздача сменила папку (или вернулась в клиент):
        все файлы на месте и нужного размера — всё как было (Verified
        остаётся); нет — ждём файлы, как раздача в ошибке."""
        if not moved:
            return
        bad = 0
        with Step(self.live, 'Файлы после переноса', len(moved),
                  'раздач') as step:
            for h, t, rec in moved:
                step.advance()
                folder = place_exists(self.config, t)
                files = self._place_files(t) if folder else None
                if folder and files is None:
                    continue  # список файлов — в следующий проход
                paths[h] = t.save_path
                if folder and not files[0]:
                    self._story(h, 'moved_ok', t, save_path=t.save_path)
                    continue
                bad += 1
                self._place_wait(h, t, rec, back, waiting)
        log.info('Раздачи, сменившие папку или вернувшиеся в клиент: %s · '
                 'Файлы на месте у %s%s.', format_count(len(moved)),
                 format_count(len(moved) - bad),
                 f' · Ждут файлы {format_count(bad)} (Список — waiting.log)'
                 if bad else '')

    def _next_pass_text(self) -> str:
        if self.config.once:
            return 'при следующем запуске'
        return f'в следующий проход (Через {self.config.rescan_minutes:g} мин)'

    def _place_files(self, t: Torrent) -> tuple[int, int, str] | None:
        """Файлы раздачи на диске: (нет или не того размера, всего, первый
        такой). None — qBittorrent не отдал список файлов (снова в
        следующий проход). Pad-файлы и пропущенные (priority 0) не
        считаются. Скачанный файл — нужного размера; начатый — есть (или
        с .!qB), любого размера; не начатый не нужен. Если qBittorrent
        не знает ни одного скачанного куска — нужны все файлы целиком."""
        client = self.clients.get(t.client_id)
        if client is None:
            return None
        try:
            files = client.wanted_files(t)
            root = mapped_save_path(self.config, t)
        except (RequestError, ValueError, OSError):
            return None
        known = any(p > 0 for _s, p in files.values())
        missing, total, first = 0, 0, ''
        for name, (size, progress) in files.items():
            if detect_pad({'parts': name.replace('\\', '/').split('/')}):
                continue
            if known and progress <= 0:
                continue  # не начат — на диске его и не было
            total += 1
            if not known or progress >= 1:
                ok = check_disk_file(root / name, size)
            else:
                ok = any(os.path.isfile(long_path(root / (name + ext)))
                         for ext in ('', '.!qB'))
            if not ok:
                missing += 1
                first = first or name
        return missing, total, first

    def _files_still_back(self, h: str, t: Torrent) -> bool:
        """Перед самой перепроверкой (она может идти через часы после
        проверки файлов): место и файлы всё ещё на месте? Нет — снова
        ждём, без перепроверки (иначе перекачка всего)."""
        folder = place_exists(self.config, t)
        files = self._place_files(t) if folder else None
        if folder and files is not None and not files[0]:
            return True
        reason = 'no_files' if folder else 'no_place'
        self.state.set_torrent_status(h, 'broken')
        self.state.set_problem(h, reason, gave_up=True,
                               snapshot=self._snapshot(t))
        self._reconcile_tags(hashes={h})
        log.warning('Перепроверка: «%s» (%s) — Файлы снова пропали, '
                    'перепроверка отменена. Ждём, когда вернутся.', t.name,
                    self._client_label(t.client_id))
        self._story(h, 'waiting_for_place', t, state=t.state,
                    save_path=t.save_path, again=True)
        return False

    def _place_wait(self, h: str, t: Torrent, rec,
                    back: dict, waiting: dict) -> None:
        """Раздача в ошибке ждёт своё место (диск, папку, файлы). Каждый
        проход hashd смотрит её файлы сам: все на месте и нужного размера —
        перепроверка; нет — ждём, без перепроверки (иначе перекачка всего)."""
        folder = place_exists(self.config, t)
        missing = total = 0
        first = ''
        if folder:
            files = self._place_files(t)
            if files is None:
                return  # список файлов — в следующий проход
            missing, total, first = files
            if not missing:
                back.setdefault(t.client_id, []).append((h, t))
                return
        reason = 'no_files' if folder else 'no_place'
        if rec['problem'] != reason or not rec['gave_up']:
            self.state.set_problem(h, reason, gave_up=True,
                                   snapshot=self._snapshot(t))
            self._reconcile_tags(hashes={h})
            self._story(h, 'waiting_for_place', t, state=t.state,
                        save_path=t.save_path, missing=missing, files=total)
        self._place_detail[h] = (
            f'Нет файлов: {format_count(missing)} из {format_count(total)} · '
            f'Например: {first}' if folder and total else f'Нет папки: {t.save_path}')
        waiting.setdefault(t.client_id, []).append((t, folder, missing, total))

    def _place_report(self, back: dict, waiting: dict) -> None:
        """Одно предупреждение на клиент: файлы вернулись (перепроверка)
        или всё ещё нет (ждём, что дальше)."""
        for cid, items in sorted(back.items()):
            log.warning('[%s] Все файлы снова на месте у раздач: %s — '
                        'Перепроверка в qBittorrent, по одной раздаче на '
                        'диск.', self._client_label(cid), format_count(len(items)))
            for h, t in items:
                # Всегда через _phase_recheck (по одной на диск), и там
                # файлы смотрятся ещё раз перед самой перепроверкой.
                self._files_back.add(h)
                self._recheck_problem(h, t, 'errored', 'files_back',
                                      immediate=False)
        for cid, items in sorted(waiting.items()):
            no_folder = sorted({str(t.save_path) for t, folder, _m, _n in items
                                if not folder})
            with_folder = [(m, n) for _t, folder, m, n in items if folder]
            parts = []
            if no_folder:
                shown = ', '.join(no_folder[:3])
                more = (f' и ещё {format_count(len(no_folder) - 3)}'
                        if len(no_folder) > 3 else '')
                parts.append(f'Нет папки: {shown}{more}')
            if with_folder:
                parts.append(f'Нет файлов: '
                             f'{format_count(sum(m for m, _n in with_folder))} '
                             'из '
                             f'{format_count(sum(n for _m, n in with_folder))} '
                             'в раздачах: '
                             f'{format_count(len(with_folder))}')
            log.warning('[%s] Ждут свои файлы раздач: %s (%s). Перепроверку '
                        'не запускаем, иначе qBittorrent перекачает всё. '
                        'Файлы посмотрим снова %s. Список — waiting.log.',
                        self._client_label(cid), format_count(len(items)),
                        ' · '.join(parts), self._next_pass_text())

    def _problem_tag_found(self, cands: list[Torrent],
                           problem_tags: set[str]) -> None:
        """Метка проблемы = проблема: полная проверка hashd. Метки и запись
        читаются заново: фоновый поток мог только что снять метку (раздача
        стала Verified) после обнаружения."""
        by_client: dict[int, list[Torrent]] = {}
        for t in cands:
            by_client.setdefault(t.client_id, []).append(t)
        for cid, items in by_client.items():
            client = self.clients.get(cid)
            if client is None:
                continue
            try:
                rows = client.torrents_raw([t.client_hash for t in items])
            except RequestError as exc:
                log.debug('Метки · %s: Не удалось прочитать раздачи из '
                          'клиента (%s) — Повторим в следующий проход.',
                          client.config.label, exc)
                continue
            fresh: dict[str, Torrent] = {}
            for row in rows:
                x = torrent_from_row(row, cid)
                if x is not None:
                    fresh[x.info_hash] = x
            recs = self.state.records([t.info_hash for t in items])
            for t0 in items:
                h = t0.info_hash
                t, rec = fresh.get(h), recs.get(h)
                if t is None or rec is None or not t.complete:
                    continue
                found = self._tag_set(t.tags) & problem_tags
                if (not found or rec['problem'] or rec['redl_active']
                        or rec['status'] in ('broken', 'recheck', 'new',
                                             'alien')):
                    continue
                self.state.set_problem(h, 'tag')
                if rec['status'] == 'done':
                    self.state.retry_to_parsed(h)
                self._reconcile_tags(hashes={h})
                log.info('Раздача «%s» (%s, %s): Стоит метка проблемы, а в '
                         'базе проблемы нет — Будет полная проверка hashd.',
                         t.name, self._client_label(t.client_id), h)
                self._story(h, 'problem_tag', t,
                            tags=','.join(sorted(found)))

    GAVE_UP_RETRY_SECONDS = 7 * 24 * 3600

    def _retry_broken(self) -> list[str]:
        """Проблемные раздачи снова пробуются через broken_recheck_hours.
        Та, что уже перепроверена и перекачана (или перекачка выключена) и
        с тех пор не изменилась, — только раз в 7 дней."""
        retried: list[str] = []
        now = time.time()
        for r in self.state.broken_due(self.config.broken_recheck_hours):
            h = r['info_hash']
            t = self._copy(h)
            if t is None or t.state in WAIT_STATES:
                continue
            exhausted = bool(r['gave_up']) and r['problem'] not in (
                ('still_errored',) + PLACE_PROBLEMS)
            if exhausted and r['snapshot'] == self._snapshot(t) and (
                    now - r['processed_at'] < self.GAVE_UP_RETRY_SECONDS):
                continue
            self.state.retry_to_parsed(h)
            retried.append(h)
            self._story(h, 'retry', t, tries=r['tries'],
                        changed=r['snapshot'] != self._snapshot(t))
        if retried:
            log.info('Новая попытка для проблемных раздач (Прошло '
                     'broken_recheck_hours): %s.', format_count(len(retried)))
            self._reconcile_tags(hashes=set(retried))
        return retried

    # --- Фаза 3: разбор .torrent ----------------------------------------

    @staticmethod
    def _is_rutracker_torrent(metainfo: dict) -> tuple[bool, str]:
        def _decode(raw: object) -> str:
            if not isinstance(raw, bytes) or not raw:
                return ''
            for enc in ('utf-8', 'cp1251', 'latin-1'):
                try:
                    return raw.decode(enc)
                except UnicodeDecodeError:
                    continue
            return raw.decode('latin-1', 'replace')

        comment_raw = (metainfo.get(b'comment.utf-8')
                       or metainfo.get(b'comment', b''))
        comment_text = _decode(comment_raw)
        if comment_text and RUTRACKER_PATTERN.search(comment_text):
            return True, f'comment={comment_text[:80]!r}'

        announce_raw = metainfo.get(b'announce')
        announce_text = _decode(announce_raw)
        if announce_text and RUTRACKER_PATTERN.search(announce_text):
            return True, f'announce={announce_text[:80]!r}'

        announce_list = metainfo.get(b'announce-list')
        if isinstance(announce_list, list):
            for tier in announce_list:
                if not isinstance(tier, list):
                    continue
                for url in tier:
                    url_text = _decode(url)
                    if url_text and RUTRACKER_PATTERN.search(url_text):
                        return True, f'announce-list={url_text[:80]!r}'

        evidence = (f"Нет признаков rutracker: comment={comment_text[:40]!r}, "
                    f"announce={announce_text[:40]!r}")
        return False, evidence

    def _decode_torrent(self, raw_bytes: bytes, info_hash: str
                        ) -> tuple[dict[str, dict], int, bytes, str]:
        metainfo, info_bytes = bdecode_metainfo(raw_bytes)
        computed = hashlib.sha1(info_bytes).hexdigest().upper()
        if computed != info_hash:
            raise ValueError(f'info_hash не совпадает: В .torrent {computed}, '
                             f'в qBittorrent {info_hash}')

        is_rutracker, evidence = self._is_rutracker_torrent(metainfo)
        if not is_rutracker:
            raise AlienTorrent(evidence)

        declared_raw = metainfo.get(b'encoding', b'')
        declared = ''
        if declared_raw:
            try:
                declared = declared_raw.decode('ascii').strip()
            except UnicodeDecodeError:
                declared = ''

        candidates: list[str] = []
        if declared and declared != 'utf-8':
            candidates.append(declared)
        for enc in self.config.decoding_encodings:
            if enc not in candidates:
                candidates.append(enc)
        if 'utf-8' not in candidates:
            candidates.insert(0, 'utf-8')

        errors: list[str] = []
        for enc in candidates:
            try:
                files_map, piece_length, pieces = torrent_meta(
                    metainfo, encoding=enc, skip_invalid_paths=True)
                return files_map, piece_length, pieces, enc
            except UnicodeDecodeError as exc:
                byte = exc.object[exc.start] if exc.object and exc.start < len(exc.object) else 0
                errors.append(f'{enc}: UnicodeDecodeError: {exc.reason} '
                              f'(Байт 0x{byte:02x} на позиции {exc.start})')
                continue
            except (ValueError, LookupError, TypeError) as exc:
                errors.append(f'{enc}: {type(exc).__name__}: {exc}')
                continue

        raise ValueError(
            'Ни одна кодировка не подошла. Попытки: ' + '; '.join(errors))

    def _parse_torrents(self) -> None:
        todo = self.state.torrents_by_status('new')
        if not todo:
            return

        hash_to_client: dict[str, int] = {}
        by_client: dict[int, list[str]] = {}
        for h in todo:
            t = self._copy(h)
            if t is not None and t.state not in WAIT_STATES:
                hash_to_client[h] = t.client_id
                by_client.setdefault(t.client_id, []).append(h)

        total = len(hash_to_client)
        if total == 0:
            return

        self._alien_skipped = 0

        self.live.clear_clients()
        self.live.set_header('Разбор .torrent')
        for cid, hashes in by_client.items():
            self.live.register_client(cid, self.clients[cid].config.comment,
                                      phase='Разбор .torrent', total=len(hashes))

        if self.config.parse_concurrency == 0:
            max_workers = min(PARSE_AUTO_WORKERS, total)
        else:
            max_workers = min(self.config.parse_concurrency, total)
        log.info('Разбор .torrent: Раздач %s · Клиентов %s · Потоков %d.',
                 format_count(total), format_count(len(by_client)), max_workers)

        def worker_one(info_hash: str
                       ) -> tuple[str, dict | None, int, bytes,
                                  str | None, str | None, str, str, str]:
            t = self._copy(info_hash)
            if t is None:
                return (info_hash, None, 0, b'', None,
                        'Раздачи больше нет в клиенте', 'error', 'v1', '')
            try:
                client = self.clients[t.client_id]
                raw = client.torrent_bytes(t)
                metainfo, _ = bdecode_metainfo(raw)
                mode, skip_reason = analyze_piece_check_feasibility(metainfo)
                files_map, piece_length, pieces, encoding = \
                    self._decode_torrent(raw, info_hash)
                return (info_hash, files_map, piece_length, pieces,
                        encoding, None, 'ok', mode, skip_reason)
            except AlienTorrent as exc:
                return (info_hash, None, 0, b'', None, exc.evidence, 'alien',
                        'v1', '')
            except (RequestError, ValueError, BencodeError, TypeError) as exc:
                return (info_hash, None, 0, b'', None, str(exc), 'error',
                        'v1', '')

        def process_result(fut, in_flight: dict) -> None:
            info_hash = in_flight.pop(fut)
            try:
                (_, files_map, piece_length, pieces, encoding, err, kind,
                 mode, skip_reason) = fut.result()
            except Exception as exc:
                (files_map, piece_length, pieces, encoding, err, kind,
                 mode, skip_reason) = \
                    (None, 0, b'', None, str(exc), 'error', 'v1', '')
            cid = hash_to_client.get(info_hash)
            t = self._copy(info_hash)
            name = t.name if t else '?'

            if kind == 'alien':
                self._alien_skipped += 1
                self.alien_log.info('torrent=%s name=%r client=%r '
                                    'evidence=%s',
                                    info_hash, name,
                                    self._client_label(cid or 0), err or '')
                self.state.set_torrent_status(info_hash, 'alien')
                self._reconcile_tags(hashes={info_hash})
            elif err:
                self._story(info_hash, 'parse_failed', t, reason=err)
                log.debug('Раздача «%s» (%s): Не удалось разобрать .torrent '
                          '(%s) — Запись удалена из базы, в следующий проход '
                          'раздача будет добавлена заново.',
                          name, info_hash, err)
                results_n, accepted_n, _q_n, _wb = \
                    self.state.delete_torrent(info_hash)
                self._c_hashed -= results_n
                self._c_uploaded -= accepted_n
                self._c_pending -= (results_n - accepted_n)
            else:
                self.state.save_torrent_parsed(
                    info_hash, files_map, piece_length, pieces, encoding)
                if mode == 'skip':
                    if self._should_recheck(info_hash):
                        self.state.mark_piece_check_needs_recheck(info_hash)
                        self._reconcile_tags(hashes={info_hash})
                        log.info('Раздача «%s» (%s): Полная проверка hashd '
                                 'невозможна (%s) — Будет перепроверка в '
                                 'qBittorrent.', name, info_hash,
                                 SKIP_REASON_TEXT.get(skip_reason,
                                                      skip_reason))
                    else:
                        self.state.mark_piece_checked_partial(info_hash)
                        self._reconcile_tags(hashes={info_hash})
                        log.info('Раздача «%s» (%s): Полная проверка hashd '
                                 'невозможна (%s) — Считаются только хэши '
                                 'файлов, без проверки кусков.', name,
                                 info_hash,
                                 SKIP_REASON_TEXT.get(skip_reason,
                                                      skip_reason))
                log.debug('Раздача «%s» (%s): Разобран .torrent · Файлов %s · '
                          'Кодировка %s · Кусок %s байт · Кусков %s',
                          name, info_hash, format_count(len(files_map)), encoding,
                          format_count(piece_length), format_count(len(pieces) // 20))
            if cid is not None:
                self.live.client_done(cid)

        MAX_IN_FLIGHT = max(max_workers * 4, 100)

        pending_iter = iter(list(hash_to_client))
        in_flight: dict = {}

        try:
            with ThreadPoolExecutor(max_workers=max_workers,
                                    thread_name_prefix='parse') as ex:
                for _ in range(MAX_IN_FLIGHT):
                    try:
                        h = next(pending_iter)
                    except StopIteration:
                        break
                    in_flight[ex.submit(worker_one, h)] = h

                while in_flight:
                    self.check_stop()
                    done, _ = wait(set(in_flight),
                                   return_when=FIRST_COMPLETED,
                                   timeout=1.0)
                    for fut in done:
                        process_result(fut, in_flight)
                    while len(in_flight) < MAX_IN_FLIGHT:
                        try:
                            nh = next(pending_iter)
                        except StopIteration:
                            break
                        in_flight[ex.submit(worker_one, nh)] = nh
        except KeyboardInterrupt:
            self.stop.set()
            raise

        if self._alien_skipped > 0:
            log.info('Пропущено раздач не с rutracker.org: %s '
                     '(Список — alien.log).', format_count(self._alien_skipped))
        parsed = self.state.torrents_by_status('parsed')
        log.info('Разбор .torrent завершён: Раздач готово к поиску файлов %s.',
                 format_count(len(parsed)))

    # --- Фаза 4: план ---------------------------------------------------

    def _plan_one(self, info_hash: str
                  ) -> tuple[str | None,
                             list[tuple[str, str, int, int | None]],
                             int]:
        t = self._working_copy(info_hash)
        if t is None:
            return None, [], 0

        files_map = self.state.load_torrent_files(info_hash)
        if files_map is None:
            log.warning('Раздача «%s» (%s): В базе нет списка файлов — '
                        '.torrent будет разобран заново.', t.name, info_hash)
            self.state.set_torrent_status(info_hash, 'new')
            self._reconcile_tags(hashes={info_hash})
            return None, [], 0

        meta = self.state.load_torrent_piece_meta(info_hash)
        piece_checked_at = meta[2] if meta else 0.0
        if piece_checked_at == -4:
            return None, [], 0
        already_rechecked = (piece_checked_at == -1)
        need_piece_check = (piece_checked_at == 0)

        is_partial = t.progress < 1.0
        use_partial_mode = is_partial and self.config.hash_partial_torrents

        if use_partial_mode:
            if need_piece_check or piece_checked_at > 0:
                self.state.mark_piece_checked_partial(info_hash)
                self._reconcile_tags(hashes={info_hash})
            need_piece_check = False

        encoding_used = self.state.load_torrent_encoding(info_hash)
        label = self._client_label(t.client_id)
        try:
            root = local_root(self.config, t)
            client = self.clients[t.client_id]
            native = client.files(t)
        except (RequestError, ValueError, OSError) as exc:
            rec = self.state.record(info_hash)
            first = rec is None or rec['problem'] != 'plan_error'
            (log.warning if first else log.debug)(
                'Раздача «%s» (%s, %s): Не удалось получить список файлов из '
                'qBittorrent (%s) — Метка !broken!, повторим в следующий '
                'проход. Папка: %s',
                t.name, label, info_hash, exc, t.save_path)
            self.state.set_torrent_status(info_hash, 'waiting')
            if first:
                self.state.set_problem(info_hash, 'plan_error', gave_up=True,
                                       snapshot=self._snapshot(t))
                self._story(info_hash, 'problem', t, reason='plan_error',
                            next='broken_only', error=str(exc))
            self._reconcile_tags(hashes={info_hash})
            return ('waiting',
                    [(f'<qBittorrent не отдал список файлов: {exc}>',
                      'plan_error', 0, None)],
                    count_non_pad(files_map))

        root_str = str(root) if root else '?'
        device = device_of(root)
        known = self.state.known_paths(info_hash)
        skip_paths = self._fatal_hashes.get(info_hash, set())

        result = match_torrent(
            files_map, native, t.name or '', root,
            device=device, info_hash=info_hash,
            known_paths=known, skip_paths=skip_paths,
            use_partial_mode=use_partial_mode,
            need_piece_check=need_piece_check,
            trace=False,
        )

        if result.verdict in ('waiting', 'broken_all') and result.mangled_info.get('mangled'):
            mi = result.mangled_info
            log.warning(
                'Раздача «%s» (%s, %s): qBittorrent испортил имена файлов '
                '(%s из %s путей с «___» или U+FFFD) — Может помочь '
                'перепроверка в qBittorrent. Папка: %s', t.name, label,
                info_hash, format_count(mi['mangled_paths']),
                format_count(mi['total']), root_str)
            self._story(info_hash, 'qbittorrent_mangled', t,
                        mangled=f'{format_count(mi["mangled_paths"])}/'
                                f'{format_count(mi["total"])}',
                        root=root_str, encoding=encoding_used or '?')
            result.missing = [
                (p, 'qbittorrent_mangled' if r == 'not_in_native' else r,
                 e, d)
                for p, r, e, d in result.missing
            ]

        if result.verdict == 'broken_all':
            if not already_rechecked and self._should_recheck(info_hash):
                log.info('Раздача «%s» (%s): Ни один из %s файлов не совпал '
                         '— Перепроверка в qBittorrent.',
                         t.name, info_hash, format_count(result.total_files))
                self._recheck_problem(info_hash, t, 'broken_all', 'problem',
                                      root=root_str,
                                      encoding=encoding_used or '?')
                return 'recheck', [], result.total_files

            non_pad = [p for p, m in files_map.items() if not detect_pad(m)]
            sample_api = non_pad[:5]
            sample_native = list(native.keys())[:5]
            first_parts = (files_map[non_pad[0]]['parts'] if non_pad else [])
            api_root_name = first_parts[0] if first_parts else '?'
            self._report_problem(
                f'Раздача «{t.name}» ({label}, {info_hash}): Ни один из '
                f'{format_count(result.total_files)} файлов не совпал с '
                f'файлами в клиенте '
                f'(Папка в .torrent: «{api_root_name}») — Метка !broken!.')
            self._found_problem_broken(
                info_hash, t, 'broken_all', root=root_str,
                encoding=encoding_used or '?', total=result.total_files,
                sample_api=repr(sample_api), sample_client=repr(sample_native))
            return 'broken', [], result.total_files

        if result.verdict == 'broken_mismatch':
            if not already_rechecked and self._should_recheck(info_hash):
                log.info('Раздача «%s» (%s): Размер не совпадает у файлов: %s '
                         '— Перепроверка в qBittorrent.',
                         t.name, info_hash, format_count(len(result.client_mismatched)))
                self._recheck_problem(info_hash, t, 'size_mismatch', 'problem',
                                      files=len(result.client_mismatched))
                return 'recheck', [], result.total_files

            reasons = {m['reason'] for m in result.client_mismatched}
            if 'size_mismatch_on_disk' in reasons:
                hint = ('Файлы на диске изменились после скачивания, а '
                        'перепроверки в qBittorrent не было')
            else:
                hint = 'qBittorrent показывает размер не такой, как в .torrent'
            sample = [
                f'{m["api_path"]} ({format_count(m["size"])} → '
                + format_count(m['disk_size'] if m.get('disk_size') is not None
                               else m['native_size']) + ')'
                for m in result.client_mismatched[:5]]
            self._report_problem(
                f'Раздача «{t.name}» ({label}, {info_hash}): Размер не '
                f'совпадает у файлов: {format_count(len(result.client_mismatched))} '
                f'({hint}) — Метка !broken!.')
            self._found_problem_broken(
                info_hash, t, 'size_mismatch',
                files=len(result.client_mismatched), sample=repr(sample))
            return 'broken', [], result.total_files

        if result.verdict == 'waiting':
            if already_rechecked:
                sample = [m[0] for m in result.missing[:5]]
                self._report_problem(
                    f'Раздача «{t.name}» ({label}, {info_hash}): После '
                    f'перепроверки qBittorrent показывает 100%, а на диске '
                    f'нет {format_count(len(result.missing))} из '
                    f'{format_count(result.total_files)} '
                    f'файлов — Метка !broken!.')
                self._found_problem_broken(
                    info_hash, t, 'waiting_after_recheck', root=root_str,
                    missing=(f'{format_count(len(result.missing))}/'
                             f'{format_count(result.total_files)}'),
                    sample=repr(sample), encoding=encoding_used or '?')
                return 'broken', [], result.total_files

            if self._should_recheck(info_hash):
                log.info('Раздача «%s» (%s): На диске нет %s из %s файлов — '
                         'Перепроверка в qBittorrent.', t.name, info_hash,
                         format_count(len(result.missing)), format_count(result.total_files))
                self._recheck_problem(
                    info_hash, t, 'waiting', 'problem', root=root_str,
                    missing=(f'{format_count(len(result.missing))}/'
                             f'{format_count(result.total_files)}'))
                return 'recheck', [], result.total_files

            self.state.set_torrent_status(info_hash, 'waiting')
            self._reconcile_tags(hashes={info_hash})
            return 'waiting', result.missing, result.total_files

        if result.verdict == 'planned':
            self.state.queue_replace(info_hash, result.tasks)
            self.state.set_torrent_status(info_hash, 'planned')
            return 'planned', [], result.total_files

        self.state.set_torrent_status(info_hash, 'done')
        return 'done', [], result.total_files

    def _found_problem_broken(self, h: str, t: Torrent, problem: str,
                              **fields) -> None:
        """Проблема, а перепроверка невозможна или уже была: только
        !broken!; непринятые хэши раздачи удаляются."""
        self.state.set_torrent_status(h, 'broken')
        self.state.give_up(h, self._snapshot(t), problem)
        deleted = self.state.purge_unaccepted_results(h)
        self._c_hashed -= deleted
        self._c_pending -= deleted
        self._reconcile_tags(hashes={h})
        self._story(h, 'problem', t, reason=problem, next='broken_only',
                    **fields)

    def _plan(self) -> None:
        todo = self.state.torrents_by_status('parsed', 'waiting')
        if not todo:
            return
        self.live.clear_clients()
        self.live.set_header('Поиск файлов на диске')
        by_client: dict[int, list[str]] = {}
        for h in todo:
            t = self._working_copy(h)
            if t is not None:
                by_client.setdefault(t.client_id, []).append(h)
        for cid, hashes in by_client.items():
            self.live.register_client(cid, self.clients[cid].config.comment,
                                      phase='Поиск файлов на диске',
                                      total=len(hashes))
        hash_to_client = {h: cid for cid, lst in by_client.items() for h in lst}
        self.live.set_plan_total(len(hash_to_client))

        counts = {'done': 0, 'waiting': 0, 'planned': 0,
                  'broken': 0, 'recheck': 0}
        counts_lock = threading.Lock()
        waiting_details: dict[
            str, tuple[int, list[tuple[str, str, int, int | None]]]
        ] = {}
        waiting_lock = threading.Lock()

        def runner(info_hash: str) -> None:
            try:
                status, missing, total_files = self._plan_one(info_hash)
                if status:
                    with counts_lock:
                        counts[status] += 1
                    if status == 'waiting' and missing:
                        with waiting_lock:
                            waiting_details[info_hash] = (total_files, missing)
            except Exception as exc:
                log.exception('Раздача %s: Сбой при поиске файлов на диске '
                              '— %s', info_hash, exc)
            finally:
                cid = hash_to_client.get(info_hash)
                if cid is not None:
                    self.live.client_done(cid)
                    self.live.plan_done()

        workers = self.config.plan_concurrency
        if workers <= 0:
            workers = min(16, len(todo))
        workers = min(workers, len(todo))
        log.info('Поиск файлов на диске: Раздач %s · Потоков %d.',
                 format_count(len(todo)), workers)

        try:
            if workers <= 1:
                for h in todo:
                    self.check_stop()
                    runner(h)
            else:
                with ThreadPoolExecutor(max_workers=workers,
                                        thread_name_prefix='plan') as ex:
                    futures = [ex.submit(runner, h) for h in todo]
                    for fut in as_completed(futures):
                        self.check_stop()
                        try:
                            fut.result()
                        except Exception as exc:
                            log.exception('Сбой поиска файлов на диске: %s',
                                          exc)
        finally:
            self.live.clear_plan()

        for h in hash_to_client:
            self._waiting_details.pop(h, None)
        self._waiting_details.update(waiting_details)

        if counts['waiting']:
            total_missing = sum(len(m) for _, m in waiting_details.values())
            reasons: dict[str, int] = {}
            for _, missing in waiting_details.values():
                for _p, reason, _e, _d in missing:
                    key = reason.split(':', 1)[0]
                    reasons[key] = reasons.get(key, 0) + 1
            reasons_str = ', '.join(f'{r} {format_count(n)}'
                                    for r, n in sorted(reasons.items()))
            log.info('Поиск файлов завершён: К чтению %s · Уже прочитаны %s '
                     '· Ждут файлы %s (Не найдено файлов %s: %s · Список — '
                     'waiting.log) · !broken! %s · На перепроверку %s.',
                     format_count(counts['planned']), format_count(counts['done']),
                     format_count(counts['waiting']), format_count(total_missing), reasons_str,
                     format_count(counts['broken']), format_count(counts['recheck']))
        else:
            log.info('Поиск файлов завершён: К чтению %s · Уже прочитаны %s '
                     '· Ждут файлы %s · !broken! %s · На перепроверку %s.',
                     format_count(counts['planned']), format_count(counts['done']),
                     format_count(counts['waiting']),
                     format_count(counts['broken']),
                     format_count(counts['recheck']))
        self._refresh_overall(force=True)

    # --- Фаза 5: хэширование --------------------------------------------

    def _on_file_result(self, result: FileResult) -> None:
        if result.size_over:
            self._size_over_hashes.add(result.info_hash)

        key = (result.info_hash, result.api_path)
        count = self._attempts.get(key, 0) + 1
        self._attempts[key] = count
        is_fatal = result.fatal
        if is_fatal or count >= self.config.max_attempts:
            self._fatal_hashes.setdefault(result.info_hash, set()).add(
                result.api_path)
            reason = 'local_mismatch' if is_fatal else 'hash_failed'
            self._story(result.info_hash, 'file_skipped', None,
                        path=result.api_path, reason=reason, attempts=count,
                        file=result.absolute_path or '?', error=result.error)
            if is_fatal:
                self._report_problem(
                    f'Раздача {result.info_hash}: Файл {result.api_path} не '
                    f'прочитан — {result.error}. Повторять не будем.')
            else:
                self._report_problem(
                    f'Раздача {result.info_hash}: Файл {result.api_path} не '
                    f'прочитан за попыток: {count} — {result.error}.')
            self.state.queue_delete(result.info_hash, result.api_path)
        else:
            log.warning('Раздача %s: Файл %s не прочитан (Попытка %d из %d): '
                        '%s — Повторим.',
                        result.info_hash, result.api_path,
                        count, self.config.max_attempts, result.error)

    def _on_torrent_result(self, tr: TorrentResult) -> None:
        h = tr.info_hash
        t = self._copy(h)
        name = t.name if t else '?'
        label = self._client_label(t.client_id) if t else '?'
        size_over = (h in self._size_over_hashes)

        if tr.error:
            if (self._should_recheck(h) or size_over) and t is not None:
                log.info('Раздача «%s» (%s): Файл не найден, изменился или '
                         'размер не совпадает — Перепроверка в qBittorrent.',
                         name, h)
                self._recheck_problem(h, t, 'file_fatal', 'problem',
                                      size_over=size_over, error=tr.error)
                return
            log.info('Раздача «%s» (%s, %s): Полная проверка hashd не '
                     'закончена (%s) — Метка !broken!.',
                     name, label, h, tr.error)
            self.state.queue_delete_torrent(h)
            if t is not None:
                self._found_problem_broken(h, t, 'file_fatal', error=tr.error)
            else:
                self.state.mark_piece_checked(h, False, 'file_fatal')
                deleted = self.state.purge_unaccepted_results(h)
                self._c_hashed -= deleted
                self._c_pending -= deleted
            self._piece_broken += 1
            return

        if tr.n_pieces == 0:
            self.state.set_torrent_status(h, 'done')
            self.state.queue_delete_torrent(h)
            self._reconcile_tags(hashes={h})
            self._piece_no_check += 1
            return

        if tr.pieces_ok:
            self.state.mark_piece_checked(h, True)
            self.state.queue_delete_torrent(h)
            self._reconcile_tags(hashes={h})
            log.debug('Раздача «%s» (%s): Полная проверка hashd пройдена · '
                      'Кусков %s', name, h, format_count(tr.n_pieces))
            self._piece_ok += 1
            return

        if self._should_recheck(h) and t is not None:
            log.info('Раздача «%s» (%s): Битых кусков %s из %s — Перепроверка '
                     'в qBittorrent.', name, h, format_count(tr.corrupted),
                     format_count(tr.n_pieces))
            self._recheck_problem(h, t, 'piece_mismatch', 'problem',
                                  corrupted=f'{tr.corrupted}/{tr.n_pieces}')
            return

        # Перепроверка невозможна: broken с отметкой проверки (pca > 0) —
        # в конце прохода может быть запущена перекачка.
        self.state.mark_piece_checked(h, False, 'piece_mismatch')
        will_redownload = (self.config.redownload_broken
                           and self.state.redownload_at(h) == 0)
        if not will_redownload:
            self.state.give_up(h, self._snapshot(t))
        self.state.queue_delete_torrent(h)
        deleted = self.state.purge_unaccepted_results(h)
        self._c_hashed -= deleted
        self._c_pending -= deleted
        self._reconcile_tags(hashes={h})
        self._report_problem(
            f'Раздача «{name}» ({label}, {h}): Битых кусков {tr.corrupted} '
            f'из {tr.n_pieces} — Метка !broken!.'
            + (' В конце прохода будет запущена перекачка.'
               if will_redownload else ''))
        self._story(h, 'problem', t, reason='piece_mismatch',
                    corrupted=f'{tr.corrupted}/{tr.n_pieces}')
        self._piece_broken += 1

    def _drain_results(self, pool: TorrentPool) -> None:
        inserts: list[tuple[str, str, int, str]] = []
        deletes: list[tuple[str, str]] = []
        torrent_results: list[TorrentResult] = []
        file_errors: list[FileResult] = []
        size_over_any = False

        while True:
            try:
                item = pool.results.get_nowait()
            except queue.Empty:
                break
            if isinstance(item, FileResult):
                if item.size_over:
                    self._size_over_hashes.add(item.info_hash)
                    size_over_any = True
                if not item.error:
                    # ВАЖНО: не вставляем в results сразу. Копим в буфере
                    # до завершения piece-check торрента. Иначе SHA256
                    # коррумпированного файла может уйти в API до purge.
                    self._file_buffer.setdefault(item.info_hash, []).append(item)
                    deletes.append((item.info_hash, item.api_path))
                else:
                    file_errors.append(item)
            elif isinstance(item, TorrentResult):
                torrent_results.append(item)
            else:
                log.warning('Неизвестный результат: %r', item)

        # Сбрасываем буферы только для тех торрентов, чей piece-check
        # завершился УСПЕШНО (или был пропущен, n_pieces=0). Остальные
        # буферы отбрасываем — соответствующие торренты уйдут в
        # broken/recheck без отправки SHA256 в API.
        for tr in torrent_results:
            buffered = self._file_buffer.pop(tr.info_hash, None)
            if buffered is None:
                continue
            if tr.error:
                continue  # worker упал на этом торренте — данные отбрасываем
            self._pass_read += 1
            if tr.pieces_ok or tr.n_pieces == 0:
                for fr in buffered:
                    inserts.append((fr.info_hash, fr.api_path,
                                    fr.size, fr.sha256))
            # иначе — piece-check FAIL, буфер просто теряется (в results
            # ничего не попало, purge не нужен, на сервер ничего не ушло).

        if inserts or deletes:
            new_n, delta_pending, unaccepted = \
                self.state.batch_insert_and_delete(inserts, deletes)
            self._pass_hashes += len(inserts)
            self._c_hashed += new_n
            self._c_pending += delta_pending
            self._c_uploaded = max(0, self._c_uploaded - unaccepted)

        for fe in file_errors:
            self._on_file_result(fe)
        for tr in torrent_results:
            self._on_torrent_result(tr)

        if inserts or file_errors or torrent_results or size_over_any:
            self._refresh_overall()

    def _phase_hash(self) -> None:
        # Сброс стейл-буферов от прерванного прошлого прохода (воркер
        # упал, TorrentResult не пришёл). Эти данные уже неактуальны —
        # торрент будет перехэширован заново.
        self._file_buffer.clear()

        self._piece_ok = 0
        self._piece_broken = 0
        self._piece_no_check = 0
        self._size_over_hashes.clear()

        all_stats = self.state.queue_stats_by_device()
        if not all_stats:
            log.info('Хэширование: Новых файлов для чтения нет.')
            return

        pending_devices = deque(sorted(all_stats.keys()))
        total_devices = len(pending_devices)
        total_files = sum(s['count'] for s in all_stats.values())
        total_bytes = sum(s['bytes'] for s in all_stats.values())

        concurrent = self.config.concurrent_disks
        if concurrent <= 0 or concurrent >= total_devices:
            concurrent = total_devices

        self.live.clear_devices()
        self.live.clear_clients()
        self.live.set_header('Хэширование')
        self.live.set_hash_total(total_files, total_bytes)
        readers_desc = ', '.join(
            f'{d} {self._disk_readers.get(d, self.config.readers_per_disk)}'
            for d in sorted(all_stats))
        log.info('Хэширование: Файлов %s (%s) · Дисков %s, одновременно %d '
                 '· Потоков чтения: %s.',
                 format_count(total_files), format_bytes(total_bytes), format_count(total_devices),
                 concurrent, readers_desc)

        results_buffer = max(1000, self.config.disk_queue_buffer * 10)
        pool = TorrentPool(self, self.live, self.stop,
                           results_buffer=results_buffer)
        active_devices: list[str] = []

        def _start_device(device: str) -> None:
            s = all_stats[device]
            prog = self.live.register_device(device)
            prog.files_total = s['count']
            prog.bytes_total = s['bytes']
            prog.files_done = 0
            prog.files_error = 0
            prog.bytes_done = 0
            prog.speed_mb_s = 0.0
            pool.start_device(device, prog,
                              readers=self._disk_readers.get(
                                  device, self.config.readers_per_disk),
                              batch_size=self.config.disk_feed_batch,
                              buffer_size=self.config.disk_queue_buffer)

        def _device_done(device: str) -> bool:
            feeder = pool.feeders.get(device)
            if feeder is None:
                return True
            workers = pool.workers.get(device, [])
            return (not feeder.is_alive()
                    and all(not w.is_alive() for w in workers))

        completed = False
        try:
            while len(active_devices) < concurrent and pending_devices:
                device = pending_devices.popleft()
                active_devices.append(device)
                _start_device(device)

            while pool.any_alive():
                self.check_stop()
                self._drain_results(pool)

                for device in list(active_devices):
                    if not _device_done(device):
                        continue
                    active_devices.remove(device)
                    self.live.mark_device_done(device)
                    if pending_devices:
                        next_device = pending_devices.popleft()
                        active_devices.append(next_device)
                        log.debug('Диск %s завершён, запускаем %s.',
                                  device, next_device)
                        _start_device(next_device)

                self.stop.wait(0.5)
            self._drain_results(pool)
            completed = True
        finally:
            if not completed:
                pool.abort()
            stuck = pool.join(timeout=10.0)
            if stuck:
                log.warning('Потоки чтения не остановились за 10 с: %s',
                            ', '.join(stuck))
            self._drain_results(pool)

        for h in self.state.torrents_by_status('planned'):
            if self.state.queue_count(h) != 0:
                continue
            self.state.set_torrent_status(h, 'waiting')
            self._reconcile_tags(hashes={h})
            log.info('Раздача %s: Чтение не закончено — Продолжим в '
                     'следующий проход.', h)

        self.live.set_hash_total(0, 0)
        log.info('Хэширование завершено: Прошли полную проверку hashd %s · '
                 'Битых %s · Без проверки кусков %s.',
                 format_count(self._piece_ok), format_count(self._piece_broken),
                 format_count(self._piece_no_check))
        self._refresh_overall(force=True)

    # --- Фаза: перекачка ------------------------------------------------

    def _wait_again_stalled(self, rows) -> set[str]:
        """Перекачки, которые hashd перестал ждать (стояли без движения
        дольше redownload_stall_days), а срок с тех пор увеличен или снят
        (-1): время без движения меньше нового срока → снова ждём
        (!broken! + Recheck + Redownload). Срок и время — из settings.ini и
        базы, поэтому это работает и после перезапуска."""
        limit = self.config.stall_limit_seconds
        back: set[str] = set()
        for r in rows:
            if not (r['gave_up'] and r['problem'] == 'redownload_stalled'):
                continue
            if limit is not None and r['stall_run'] >= limit:
                continue
            h = r['info_hash']
            self.state.set_problem(h, 'redownload', gave_up=False)
            back.add(h)
            t = self._copy(h)
            log.info('Перекачка: «%s» (%s, %s) — %s, а без движения она %s. '
                     'Снова ждём её.',
                     t.name if t else '?',
                     self._client_label(t.client_id if t else r['client_id']),
                     h, 'Срок ожидания снят' if limit is None
                     else f'Срок ожидания теперь {self.config.stall_limit_text}',
                     format_span(r['stall_run']))
            self._story(h, 'redownload_waiting_again', t,
                        run_hours=round(r['stall_run'] / 3600, 1),
                        limit_days=self.config.redownload_stall_days)
        if back:
            self._reconcile_tags(hashes=back)
        return back

    def _check_redownloads(self) -> int:
        """Перекачки. 100% → полная проверка hashd. redownload_stall_days
        дней работы без движения (остановленная не считается; любое
        движение — снова с 0) → только !broken!. Сдвинулась после этого
        или срок увеличен — снова ждём. Начатые перекачки ведутся и после
        redownload_broken = false."""
        if not self._redownload_lock.acquire(blocking=False):
            return 0
        try:
            rows = self.state.torrents_with_redownload()
            if not rows:
                return 0
            waiting_again = self._wait_again_stalled(rows)
            limit = self.config.stall_limit_seconds
            now = time.time()
            completed = 0
            by_client: dict[int, list] = {}
            for r in rows:
                t = self._copy(r['info_hash'])
                if t is not None:
                    by_client.setdefault(t.client_id, []).append((r, t))
            for cid, items in by_client.items():
                client = self.clients.get(cid)
                if client is None:
                    continue
                try:
                    raw = client.torrents_raw([t.client_hash for _r, t in items])
                except RequestError as exc:
                    log.debug('Перекачка · %s: Не удалось прочитать '
                              'состояние раздач: %s', client.config.label, exc)
                    continue
                fresh: dict[str, Torrent] = {}
                for row in raw:
                    x = torrent_from_row(row, cid)
                    if x is not None:
                        fresh[x.info_hash] = x
                for r, _t0 in items:
                    h = r['info_hash']
                    t = fresh.get(h)
                    if t is None:
                        continue
                    gave_up = bool(r['gave_up']) and h not in waiting_again
                    if t.state in WAIT_STATES:
                        self.state.set_stall(h, r['stall_mark'],
                                             r['stall_run'], now)
                        continue
                    if t.state in ERROR_STATES:
                        # Ошибка во время перекачки (диск полон, нет
                        # доступа): перекачка закончена, !broken!, снова —
                        # через broken_recheck_hours (путь раздач в ошибке).
                        self.state.end_redownload(h)
                        self._found_problem_broken(h, t, 'still_errored',
                                                   state=t.state,
                                                   during='redownload')
                        log.warning('Перекачка: «%s» (%s, %s) — Раздача ушла '
                                    'в ошибку (%s). Перекачка остановлена, '
                                    'метка !broken!, новая попытка через '
                                    '%g ч.', t.name, client.config.label, h,
                                    t.state,
                                    self.config.broken_recheck_hours)
                        continue
                    if t.complete:
                        self.state.reset_redownload_to_parsed(h)
                        if r['redl_stop']:
                            try:
                                client.pause([t.client_hash])
                            except RequestError as exc:
                                log.warning('Перекачка: «%s» (%s) — Не '
                                            'удалось снова остановить '
                                            'раздачу после докачки: %s',
                                            t.name, client.config.label, exc)
                        self._refresh_copy(t)
                        self._reconcile_tags(hashes={h})
                        completed += 1
                        log.info('Перекачка: «%s» (%s, %s) — Докачана до '
                                 '100%%. Дальше полная проверка hashd.',
                                 t.name, client.config.label, h)
                        self._story(h, 'redownload_complete', t,
                                    stopped_again=bool(r['redl_stop']))
                        continue
                    mark = (float(t.pieces_have) if t.pieces_have is not None
                            else t.progress)
                    if mark > r['stall_mark']:
                        self.state.set_stall(h, mark, 0.0, now)
                        if gave_up:
                            self.state.set_problem(h, 'redownload',
                                                   gave_up=False)
                            self._reconcile_tags(hashes={h})
                            log.info('Перекачка: «%s» (%s) — Снова качается '
                                     '(%.1f%%).', t.name,
                                     client.config.label, t.progress * 100)
                            self._story(h, 'redownload_moving', t,
                                        progress=round(t.progress, 4))
                        continue
                    run = r['stall_run']
                    if t.state in RUNNING_DL_STATES and r['stall_seen'] > 0:
                        run += min(max(0.0, now - r['stall_seen']),
                                   STALL_STEP_MAX_SECONDS)
                    self.state.set_stall(h, r['stall_mark'], run, now)
                    if limit is not None and run >= limit and not gave_up:
                        self.state.give_up(h, self._snapshot(t),
                                           'redownload_stalled')
                        self._reconcile_tags(hashes={h})
                        log.warning('Перекачка: «%s» (%s, %s) — Стоит на '
                                    '%.1f%% уже %s, пока раздача запущена '
                                    '(Срок — %s). Метка %s снята, остаётся '
                                    '!broken!.',
                                    t.name, client.config.label, h,
                                    t.progress * 100, format_span(run),
                                    self.config.stall_limit_text,
                                    self.config.redownloading_tag
                                    if self.config.redownloading_tag_enabled
                                    else self.config.recheck_tag)
                        self._story(h, 'redownload_stalled', t,
                                    progress=round(t.progress, 4),
                                    run_hours=round(run / 3600, 1))
            if completed:
                log.info('Докачаны перекачкой и ждут полной проверки hashd: '
                         '%s.', format_count(completed))
            return completed
        finally:
            self._redownload_lock.release()

    # --- Фаза: recheck -------------------------------------------------

    def _recheck_verdict(self, h: str, t: Torrent, client: TorrentClient,
                         was_running: bool | None) -> bool:
        """Итог выполненной перепроверки qBittorrent. True — 100%.
        was_running: True — была запущена (hashd её остановил),
        False — была остановлена, None — была в ошибке."""
        label = client.config.label
        have, num = t.pieces_have, t.pieces_num
        if t.state in ERROR_STATES:
            # Ошибка осталась (диск полон, нет доступа, битые сектора):
            # только !broken!, снова — через broken_recheck_hours.
            self._found_problem_broken(h, t, 'still_errored', state=t.state)
            log.warning('Перепроверка: «%s» (%s, %s) — Ошибка осталась (%s). '
                        'Метка !broken!, новая попытка через %g ч.', t.name,
                        label, h, t.state, self.config.broken_recheck_hours)
            return False
        if t.complete:
            self.state.mark_piece_check_recheck_ok(h)
            self._refresh_copy(t)
            self._reconcile_tags(hashes={h})
            if was_running:
                try:
                    client.resume([t.client_hash])
                except RequestError as exc:
                    log.warning('Перепроверка: «%s» (%s) — Не удалось снова '
                                'запустить раздачу после перепроверки: %s',
                                t.name, label, exc)
            log.info('Перепроверка: «%s» (%s, %s) — 100%% (Кусков %s из %s). '
                     'Дальше полная проверка hashd.', t.name, label, h, have,
                     num)
            self._story(h, 'recheck_ok', t, pieces=f'{format_count(have)}/{format_count(num)}',
                        next='hashd_check')
            return True
        self.state.mark_piece_checked(h, False, 'recheck_fail')
        deleted = self.state.purge_unaccepted_results(h)
        self._c_hashed -= deleted
        self._c_pending -= deleted
        did_redownload = False
        if self.config.redownload_broken and self.state.redownload_at(h) == 0:
            did_redownload = self._start_redownload(
                h, stop_after=was_running is False)
        if not did_redownload:
            self.state.give_up(h, self._snapshot(t))
            self._reconcile_tags(hashes={h})
        log.info('Перепроверка: «%s» (%s, %s) — Есть битые куски, %.1f%%. %s',
                 t.name, label, h, t.progress * 100,
                 'Запущена перекачка.' if did_redownload
                 else 'Метка !broken!.')
        self._story(h, 'recheck_fail', t, progress=round(t.progress, 4),
                    pieces=f'{format_count(have)}/{format_count(num)}',
                    next='redownload' if did_redownload else 'broken_only')
        return False

    def _poll_rechecks(self) -> int:
        with self._recheck_lock:
            # Только раздачи, чей recheck реально отправлен и не
            # ведётся сейчас _phase_recheck. Остальные со статусом 'recheck'
            # ждут _phase_recheck в конце прохода.
            with self._recheck_track_lock:
                sent = set(self._recheck_sent_at)
                in_phase = set(self._recheck_in_phase)
            todo = [h for h in self.state.torrents_by_status('recheck')
                    if h in sent and h not in in_phase]
            if not todo:
                return 0

            ok_count = 0
            by_client: dict[int, list[tuple[str, str]]] = {}
            for h in todo:
                t = self._copy(h)
                if t is not None:
                    by_client.setdefault(t.client_id, []).append(
                        (h, t.client_hash))

            for cid, items in by_client.items():
                client = self.clients.get(cid)
                if client is None:
                    continue
                try:
                    rows = client.torrents_raw([ch for _h, ch in items])
                except RequestError as exc:
                    log.debug('Перепроверка · %s: Не удалось прочитать '
                              'состояние раздач: %s', client.config.label, exc)
                    continue
                fresh: dict[str, Torrent] = {}
                for row in rows:
                    x = torrent_from_row(row, cid)
                    if x is not None:
                        fresh[x.info_hash] = x
                for h, _ch in items:
                    t = fresh.get(h)
                    if t is None or not self._recheck_ready(h, t.state):
                        continue
                    was_running = self._forget_recheck(h)
                    if self._recheck_verdict(h, t, client, was_running):
                        ok_count += 1
            return ok_count

    def _maybe_bump_checking_limit(self,
                                   devices_per_client: dict[int, int]) -> None:
        for cid, need in devices_per_client.items():
            if cid in self._recheck_prefs_failed:
                continue
            if need <= 0:
                continue
            client = self.clients.get(cid)
            if client is None:
                continue
            cur = self._recheck_prefs_value.get(cid)
            if cur is None:
                try:
                    prefs = client.preferences()
                except RequestError as exc:
                    log.warning('[%s] Не удалось прочитать настройки '
                                'qBittorrent: %s', client.config.label, exc)
                    self._recheck_prefs_failed.add(cid)
                    continue
                try:
                    cur = int(prefs.get('max_active_checking_torrents', 0))
                except (TypeError, ValueError):
                    cur = 0
                if cur < 0:
                    cur = 0
                self._recheck_prefs_value[cid] = cur
            if cur == 0:
                continue
            if cur >= need:
                continue
            try:
                client.set_preferences(max_active_checking_torrents=need)
                log.info('[%s] Одновременных перепроверок в qBittorrent '
                         'теперь %s вместо %s (Столько дисков с '
                         'перепроверками в этом проходе) · Настройка '
                         'max_active_checking_torrents.',
                         client.config.label, format_count(need), format_count(cur))
                self._recheck_prefs_value[cid] = need
            except RequestError as exc:
                log.warning('[%s] Не удалось поднять число одновременных '
                            'перепроверок в qBittorrent до %s '
                            '(max_active_checking_torrents): %s',
                            client.config.label, format_count(need), exc)
                self._recheck_prefs_failed.add(cid)

    def _phase_recheck(self) -> int:
        if not self.config.recheck_suspicious:
            stuck = self.state.torrents_by_status('recheck')
            if stuck:
                log.warning('Перепроверки выключены (recheck_suspicious = '
                            'false), а ждут перепроверки раздач: %s — Им '
                            'ставится только !broken!.', format_count(len(stuck)))
                for h in stuck:
                    t = self._copy(h)
                    rec = self.state.record(h)
                    problem = (rec['problem'] if rec else '') or 'recheck'
                    if t is not None:
                        self._found_problem_broken(
                            h, t, problem, note='recheck_suspicious=false')
                    else:
                        self.state.mark_piece_checked(h, False, problem)
                self._refresh_overall(force=True)
            # Битые куски без перепроверки — сразу перекачка (если включена).
            self._redownload_checked_broken()
            return 0

        if self.config.redownload_immediately and self.config.redownload_broken:
            # Перепроверка уже отправлена из _start_immediate_recheck при
            # обнаружении проблемы; итог ловит _poll_rechecks (сейчас или
            # фоновый поток). После перезапуска учёт отправок пуст:
            # раздачам со статусом 'recheck' без отправленной перепроверки
            # отправляем её сейчас.
            # Раздачи, чьи файлы вернулись, — и здесь по одной на диск.
            back: list[str] = []
            for h in self.state.torrents_by_status('recheck'):
                self.check_stop()
                if h in self._files_back:
                    back.append(h)
                elif not self._recheck_was_sent(h):
                    self._start_immediate_recheck(h)
            ok = self._poll_rechecks()
            if self.config.once:
                # Один проход: фонового потока дальше не будет — ждём
                # итог отправленных перепроверок здесь.
                while self._immediate_pending() and not self.stop.wait(5.0):
                    ok += self._poll_rechecks()
            return ok + self._recheck_by_device(back)

        return self._recheck_by_device(self.state.torrents_by_status('recheck'))

    def _recheck_by_device(self, todo: list[str]) -> int:
        """Перепроверки по одной на диск (и на диске — по очереди); в конце —
        перекачка раздач, где полная проверка hashd нашла битые куски."""
        if not todo:
            self._redownload_checked_broken()
            return 0

        by_device: dict[str, deque[str]] = {}
        for h in todo:
            t = self._copy(h)
            if t is None or t.state in WAIT_STATES:
                continue
            try:
                dev = device_of(mapped_save_path(self.config, t))
            except (OSError, ValueError) as exc:
                self._found_problem_broken(h, t, 'no_root', error=str(exc))
                continue
            by_device.setdefault(dev, deque()).append(h)

        if not by_device:
            self._redownload_checked_broken()
            return 0

        _devices_per_client: dict[int, set[str]] = {}
        for dev, q_ in by_device.items():
            for h in q_:
                t = self._copy(h)
                if t is not None:
                    _devices_per_client.setdefault(t.client_id, set()).add(dev)
        if _devices_per_client:
            self._maybe_bump_checking_limit(
                {cid: len(d) for cid, d in _devices_per_client.items()})

        total_devices = len(by_device)
        active: dict[str, dict] = {}
        ok_count = fail_count = 0

        def _queued_count() -> int:
            return sum(len(q) for q in by_device.values())

        def _start_next(dev: str) -> None:
            q = by_device.get(dev)
            if not q:
                by_device.pop(dev, None)
                return
            while q:
                h = q.popleft()
                t = self._copy(h)
                if t is None:
                    continue
                client = self.clients[t.client_id]
                try:
                    rows = client.torrents_raw([t.client_hash])
                except RequestError as exc:
                    log.debug('Перепроверка · %s «%s»: Не удалось узнать '
                              'состояние раздачи: %s', client.config.label,
                              t.name, exc)
                    q.appendleft(h)
                    return
                cur = torrent_from_row(rows[0], t.client_id) if rows else None
                if cur is None:
                    log.debug('Перепроверка · %s «%s»: Раздачи больше нет в '
                              'клиенте — Пропускаем', client.config.label,
                              t.name)
                    continue
                if h in self._files_back:
                    self._files_back.discard(h)
                    if not self._files_still_back(h, cur):
                        continue
                state = cur.state
                if state in ERROR_STATES:
                    was_running: bool | None = None
                else:
                    was_running = not state.startswith(STOPPED_PREFIXES)
                if was_running:
                    try:
                        client.pause([t.client_hash])
                        log.info('Перепроверка: «%s» (%s) — Раздача '
                                 'остановлена на время перепроверки (Была: '
                                 '%s).', t.name, client.config.label, state)
                    except RequestError as exc:
                        log.warning('Перепроверка: «%s» (%s) — Не удалось '
                                    'остановить раздачу (%s). Перепроверку '
                                    'всё равно запускаем.',
                                    t.name, client.config.label, exc)
                    if RECHECK_PAUSE_DELAY > 0:
                        if self.stop.wait(RECHECK_PAUSE_DELAY):
                            q.appendleft(h)
                            return
                with self._recheck_track_lock:
                    self._recheck_in_phase.add(h)
                try:
                    client.recheck([t.client_hash])
                except RequestError as exc:
                    log.debug('Перепроверка · %s «%s»: Не удалось запустить: '
                              '%s', client.config.label, t.name, exc)
                    with self._recheck_track_lock:
                        self._recheck_in_phase.discard(h)
                    q.appendleft(h)
                    if was_running:
                        try:
                            client.resume([t.client_hash])
                        except RequestError:
                            pass
                    return
                self._note_recheck_sent(h, was_running)
                self.state.add_try(h)
                active[h] = {
                    'device': dev,
                    'client_id': t.client_id,
                    'client_hash': t.client_hash,
                    'last_progress': -1.0,
                    'last_change': time.monotonic(),
                }
                log.info('Перепроверка: «%s» (%s, диск %s, %s) — Запущена в '
                         'qBittorrent (Раздача %s).', t.name,
                         client.config.label, dev, h,
                         'была в ошибке' if was_running is None
                         else 'была запущена' if was_running
                         else 'была остановлена')
                return
            by_device.pop(dev, None)

        for dev in list(by_device):
            _start_next(dev)
        self.live.set_recheck(active=len(active), total=total_devices,
                              queued=_queued_count(), ok=0, fail=0)
        self._refresh_overall(force=True)

        try:
            while active:
                self.check_stop()
                if self.stop.wait(5.0):
                    return ok_count

                by_client: dict[int, list[str]] = {}
                for h, meta in active.items():
                    by_client.setdefault(meta['client_id'], []).append(h)

                to_finish: list[tuple[str, Torrent | None]] = []
                for cid, hashes in by_client.items():
                    client = self.clients.get(cid)
                    if client is None:
                        continue
                    try:
                        rows = client.torrents_raw(
                            [active[h]['client_hash'] for h in hashes])
                    except RequestError as exc:
                        log.debug('Перепроверка · %s: Не удалось прочитать '
                                  'состояние раздач: %s',
                                  client.config.label, exc)
                        continue
                    fresh: dict[str, Torrent] = {}
                    for row in rows:
                        x = torrent_from_row(row, cid)
                        if x is not None:
                            fresh[x.info_hash] = x
                    for h in hashes:
                        cur = fresh.get(h)
                        if cur is None:
                            to_finish.append((h, None))
                            continue
                        # Отмечаем, что qB взял раздачу в проверку;
                        # пока проверка не выполнена — ждём.
                        ready = self._recheck_ready(h, cur.state)
                        if (cur.state.startswith('checking')
                                or cur.state in ('queuedForChecking',
                                                 'allocating', 'moving')):
                            meta = active[h]
                            if cur.progress != meta['last_progress']:
                                meta['last_progress'] = cur.progress
                                meta['last_change'] = time.monotonic()
                            elif time.monotonic() - meta['last_change'] >= 300:
                                log.debug(
                                    'Перепроверка: «%s» (Диск %s) — %.1f%%, '
                                    '5 мин без изменений',
                                    cur.name, meta['device'], cur.progress * 100)
                                meta['last_change'] = time.monotonic()
                            continue
                        if not ready:
                            continue
                        to_finish.append((h, cur))

                for h, cur in to_finish:
                    meta = active.pop(h, None)
                    was_running = self._forget_recheck(h)
                    if meta is None:
                        continue
                    dev = meta['device']
                    if cur is not None:
                        client = self.clients[meta['client_id']]
                        if self._recheck_verdict(h, cur, client, was_running):
                            ok_count += 1
                        else:
                            fail_count += 1
                    _start_next(dev)
                    self.live.set_recheck(
                        active=len(active), total=total_devices,
                        queued=_queued_count(), ok=ok_count, fail=fail_count)
                    self._refresh_overall()
        finally:
            # Раздачи, которые фаза не довела до вердикта (остановка),
            # больше не «принадлежат» ей: фоновый поток доведёт их сам.
            with self._recheck_track_lock:
                self._recheck_in_phase.difference_update(active.keys())
            self.live.set_recheck(
                active=len(active), total=total_devices,
                queued=_queued_count(), ok=ok_count, fail=fail_count)
            self._refresh_overall(force=True)

        self._redownload_checked_broken()
        return ok_count

    def _redownload_checked_broken(self) -> None:
        """Раздачи, где полная проверка hashd нашла битые куски, а
        перепроверка qBittorrent невозможна, — перекачка (один раз)."""
        if not self.config.redownload_broken:
            return
        for h in self.state.torrents_by_status('broken'):
            rec = self.state.record(h)
            if (rec is None or rec['redownload_at'] != 0 or rec['gave_up']
                    or rec['redl_active'] or rec['piece_checked_at'] <= 0):
                continue
            t = self._copy(h)
            if t is None or t.state in WAIT_STATES:
                continue
            self._start_redownload(
                h, stop_after=t.state.startswith(STOPPED_PREFIXES))

    # --- Фаза 6: отправка -----------------------------------------------

    def _should_upload_now(self) -> bool:
        if self._upload_fatal:
            return False
        if self._upload_busy:
            return False
        if self._c_pending == 0:
            return False
        if self._upload_force:
            return True
        return self._c_pending >= self.config.upload_threshold

    def _build_batch(self) -> tuple[dict, list[tuple[str, str, str]], int] | None:
        limit_t = self._batch_torrents_limit
        limit_f = self._batch_files_limit
        min_t = MIN_BATCH_TORRENTS
        min_f = MIN_BATCH_FILES

        while True:
            rows = self.state.results_pending_batch(limit_t, limit_f)
            if not rows:
                return None
            batch: dict[str, list[dict]] = {}
            selected: list[tuple[str, str, str]] = []
            for row in rows:
                batch.setdefault(row['info_hash'], []).append(
                    {'path': row['path'], 'sha256': row['sha256']})
                selected.append((row['info_hash'], row['path'], row['sha256']))
            payload = {'torrents': [{'info_hash': h, 'files': files}
                                    for h, files in batch.items()]}
            body = json.dumps(payload, ensure_ascii=False).encode('utf-8')
            if len(body) <= self._max_payload_bytes:
                return payload, selected, len(body)
            if limit_f > min_f:
                limit_f = max(min_f, limit_f // 2)
            elif limit_t > min_t:
                limit_t = max(min_t, limit_t // 2)
            else:
                return payload, selected, len(body)

    def _upload_batch(self) -> tuple[bool, str]:
        built = self._build_batch()
        if built is None:
            if self._c_pending > 0:
                log.warning('Счётчик неотправленных хэшей (%s) расходится с '
                            'базой: Отправлять нечего — Счётчик обнулён.',
                            format_count(self._c_pending))
                self._c_pending = 0
            return True, 'ok'
        payload, selected, body_size = built
        try:
            response = self.api.json('POST', 'torrent-info/hashes',
                                     expected=202, data=payload)
            if (not isinstance(response, dict)
                    or response.get('status') != 'pending'
                    or not response.get('submission_id')):
                raise RequestError('Keepers API не подтвердил, что принял '
                                   'хэши.')
        except RequestError as exc:
            msg = str(exc)
            if 'HTTP 413' in msg:
                return self._handle_413(exc, body_size)
            self.errors_log.error('Отправка хэшей в Keepers API: %s', exc)
            log.warning('Keepers API: %s — Повторим позже.',
                        _short_error_msg(msg))
            return False, 'retry'
        accepted_n = self.state.mark_results_accepted(selected)
        self._pass_sent += accepted_n
        self._c_uploaded += accepted_n
        self._c_pending -= accepted_n
        return True, 'ok'

    def _handle_413(self, exc: RequestError, body_size: int) -> tuple[bool, str]:
        if (self._batch_torrents_limit <= MIN_BATCH_TORRENTS
                and self._batch_files_limit <= MIN_BATCH_FILES):
            msg = (f'Keepers API отклоняет даже самую маленькую пачку хэшей '
                   f'(HTTP 413 · Раздач {self._batch_torrents_limit} · '
                   f'Файлов {format_count(self._batch_files_limit)} · '
                   f'{format_count(body_size // 1024)} КБ). Отправка хэшей остановлена до '
                   f'перезапуска hashd.')
            self.errors_log.error(msg)
            log.warning(msg)
            self.live.add_error(msg)
            return False, 'fatal'

        old_t = self._batch_torrents_limit
        old_f = self._batch_files_limit
        old_kb = self._max_payload_bytes // 1024
        self._batch_torrents_limit = max(MIN_BATCH_TORRENTS, old_t // 2)
        self._batch_files_limit = max(MIN_BATCH_FILES, old_f // 2)
        self._max_payload_bytes = max(100_000, self._max_payload_bytes // 2)
        new_kb = self._max_payload_bytes // 1024
        log.debug('Keepers API: HTTP 413 — Пачка уменьшена с %s×%s (До %d '
                  'КБ) до %s×%s (До %d КБ), повтор.',
                  format_count(old_t), format_count(old_f), old_kb,
                  format_count(self._batch_torrents_limit),
                  format_count(self._batch_files_limit), new_kb)
        log.warning('Keepers API: Слишком большая пачка (HTTP 413) — '
                    'Отправляем снова пачками поменьше (Раздач до %s · '
                    'Файлов до %s).',
                    format_count(self._batch_torrents_limit),
                    format_count(self._batch_files_limit))
        return False, 'too_large'

    def _upload_session(self) -> None:
        if self.config.dry_run:
            return
        if self._upload_fatal:
            return
        if self._c_pending == 0:
            return
        self._upload_busy = True
        try:
            self._backoff_index = 0
            while not self.stop.is_set():
                if self._c_pending == 0:
                    break
                if not self._upload_force and self._c_pending < self.config.upload_threshold:
                    break
                self.check_stop()
                self._refresh_overall()
                success, kind = self._upload_batch()
                if success:
                    self._backoff_index = 0
                    self._upload_waiting_network = False
                    self._api_down_since = 0.0
                elif kind == 'too_large':
                    continue
                elif kind == 'fatal':
                    self._upload_fatal = True
                    return
                else:
                    self._upload_waiting_network = True
                    idx = min(self._backoff_index,
                              len(self.config.upload_backoff_seconds) - 1)
                    delay = self.config.upload_backoff_seconds[idx]
                    self._backoff_index = min(
                        self._backoff_index + 1,
                        len(self.config.upload_backoff_seconds) - 1)
                    now = time.monotonic()
                    self._api_down_since = self._api_down_since or now
                    self._api_retry_at = now + delay
                    self._refresh_overall()
                    if self.stop.wait(delay):
                        return
        finally:
            self._upload_busy = False
            self._upload_waiting_network = False
            self._refresh_overall(force=True)

    # --- Основной цикл --------------------------------------------------

    @staticmethod
    def _ago(seconds: float) -> str:
        seconds = max(0, int(seconds))
        days, rest = divmod(seconds, 86400)
        hours, rest = divmod(rest, 3600)
        if days:
            return f'{days} д {hours} ч'
        if hours:
            return f'{hours} ч {rest // 60} мин'
        return f'{rest // 60} мин'

    def _write_report(self) -> None:
        """waiting.log: проблемные раздачи (этап, причина, с какого
        времени, попытки, что дальше) и раздачи, ждущие файлов."""
        with Timed(self.live, 'Запись waiting.log') as timed:
            timed.result = (
                f'Раздач {format_count(self._write_report_inner())}')

    def _write_report_inner(self) -> int:
        cfg = self.config
        now = time.time()
        problems: list[dict[str, str]] = []
        order = (cfg.broken_tag, cfg.recheck_tag, cfg.redownloading_tag,
                 cfg.redownloaded_tag)
        for rec in self.state.problem_records():
            stage = self._stage(rec)
            if stage in ('', 'verify'):
                continue
            h = rec['info_hash']
            t = self._copy(h)
            want, _drop = self._stage_tags(stage)
            problem = rec['problem']
            if stage == 'recheck':
                note = ('Перепроверка в qBittorrent'
                        if rec['status'] == 'recheck'
                        else 'Полная проверка hashd')
            elif stage == 'redownloaded':
                note = ('Полная проверка hashd, потом Keepers API принимает '
                        'хэши — Verified')
            elif stage == 'redownload':
                limit = (', без срока' if cfg.stall_limit_seconds is None
                         else f' из {cfg.stall_limit_text}')
                note = (f'Перекачка: '
                        f'{t.progress * 100:.1f}%, стоит {self._ago(rec["stall_run"])}{limit} '
                        f'(Пока раздача запущена)'
                        if t is not None else 'Перекачка')
            elif problem in PLACE_PROBLEMS:
                detail = self._place_detail.get(h)
                note = (f'{detail}. ' if detail else '') + (
                    'hashd смотрит файлы каждый проход: Все на месте — '
                    'Перепроверка в qBittorrent')
            elif problem == 'still_errored':
                note = f'Новая попытка через {cfg.broken_recheck_hours:g} ч'
            elif rec['status'] == 'broken' and rec['gave_up']:
                note = ('Новая попытка, когда раздача изменится в '
                        'qBittorrent (Или раз в 7 дней)')
            elif rec['status'] == 'broken':
                note = f'Новая попытка через {cfg.broken_recheck_hours:g} ч'
            else:
                note = 'Новая попытка в следующий проход'
            since = rec['problem_since'] or rec['processed_at']
            problems.append({
                'hash': h,
                'name': t.name if t is not None else '?',
                'client': self._client_label(
                    t.client_id if t is not None else rec['client_id']),
                'stage': ' + '.join(x for x in order if x and x in want),
                'reason': (PROBLEM_TEXT['redownload_stalled'].format(
                               limit=cfg.stall_limit_text)
                           if problem == 'redownload_stalled'
                           else PROBLEM_TEXT.get(problem,
                                                 problem or rec['status'])),
                'since': (f'{fmt_ts(since)} ({self._ago(now - since)})'
                          if since else '?'),
                'tries': str(rec['tries']),
                'note': note,
            })
        details = {h: d for h, d in self._waiting_details.items()
                   if self.state.torrent_status(h) == 'waiting'}
        write_waiting_report(self.state.directory, problems, details)
        return len(problems) + len(details)

    def _wait_uploads(self) -> None:
        """Конец прохода: хэши отправляются в Keepers API — полоса по
        отправленным; если Keepers API не отвечает — сколько ждём и когда
        повтор (в строке итога)."""
        self._upload_force = True
        start = self._c_pending
        try:
            with Step(self.live, 'Отправка хэшей в Keepers API', start,
                      'хэшей') as step:
                while (self._c_pending > 0 and not self.stop.is_set()
                       and not self._upload_fatal):
                    self._refresh_overall()
                    step.done = max(0, start - self._c_pending)
                    step.advance(0)
                    if self.stop.wait(1):
                        break
                step.done = max(0, start - self._c_pending)
        finally:
            self._upload_force = False

    def _wait_next_pass(self, title: str, span: float) -> None:
        """Обратный отсчёт до следующего прохода (фоновый поток может
        разбудить раньше: перепроверка или перекачка закончилась)."""
        until = time.monotonic() + span
        at = to_log_tz(time.time() + span).strftime('%H:%M')
        log.info('%s %s, в %s.', title, format_span(span), at)
        self.live.set_header('Ожидание следующего прохода')
        self.live.set_wait(title, until, span, at)
        self._counts_changed.set()        # Прерванный проход: числа — уже после него.
        self._between_passes = True
        try:
            while time.monotonic() < until and not self.stop.is_set():
                self.check_stop()
                self._refresh_overall()
                if self._pass_wakeup.wait(
                        min(1, max(0, until - time.monotonic()))):
                    break
        finally:
            self._between_passes = False
            self.live.clear_wait()

    def _check_update(self, backup_thread: BackupThread) -> None:
        """После прохода, раз в сутки: есть ли новая версия hashd. Пока
        отправленная перепроверка не закончилась — не сейчас: перезапуск
        забыл бы её и отправил снова. Во время резервной копии — тоже."""
        if time.monotonic() - self._update_checked < UPDATE_CHECK_SECONDS:
            return
        if self._immediate_pending() or backup_thread.busy:
            return
        self._update_checked = time.monotonic()
        self.live.set_header('Проверка обновлений hashd…',
                             since=time.monotonic())
        try:
            update_hashd(self.config, self.state.directory)
        finally:
            self.live.stop_header_clock()

    def run(self) -> int:
        upload_thread = UploadThread(self, self.stop)
        upload_thread.start()
        backup_thread = BackupThread(
            self.config, self.state.directory, self.errors_log, self.stop)
        backup_thread.start()
        tag_thread = TagReconcileThread(self, self.stop)
        tag_thread.start()
        try:
            with self._live_obj:
                self._load_database()

                if self.config.dry_run:
                    log.info('Пробный запуск (dry-run): Хэши считаются, но в '
                             'Keepers API не отправляются.')
                if 0 < self.config.client_requests_per_second < 200:
                    log.info('Совет: client_requests_per_second = %g может '
                             'замедлять обмен с qB WebAPI. qBittorrent на этом '
                             'же компьютере выдерживает 1000 запросов в '
                             'секунду и больше.',
                             self.config.client_requests_per_second)
                if self.config.parse_concurrency == 0:
                    log.info('parse_concurrency = 0: Потоков разбора .torrent '
                             '%d (Число выбрано автоматически).',
                             PARSE_AUTO_WORKERS)
                self._refresh_overall(force=True)

                while True:
                    try:
                        self.check_stop()
                        # Сигнал фонового потока во время прохода не
                        # теряется: сбрасывается только в начале прохода.
                        self._pass_wakeup.clear()
                        self._pass_read = self._pass_hashes = 0
                        self._pass_sent = 0

                        if self.config.alien_recheck_hours > 0:
                            alien_reset = self.state.reset_alien_to_new(
                                self.config.alien_recheck_hours)
                            if alien_reset:
                                log.info('Раздачи не с rutracker.org будут '
                                         'проверены снова (Прошло больше %g '
                                         'ч): %s.',
                                         self.config.alien_recheck_hours,
                                         format_count(len(alien_reset)))
                                self._reconcile_tags(hashes=set(alien_reset))

                        self._follow_webtlo()
                        self._discover()
                        self._upgrade_client_tags()
                        self._sync_db()
                        self._retry_broken()

                        self._parse_torrents()
                        self._scan_problems()
                        reset_list = self._reset_completed_partial()
                        if reset_list:
                            self._reconcile_tags(hashes=set(reset_list))
                        self._reconcile_all()

                        self._plan()
                        self._phase_hash()

                        redownloaded_done = self._check_redownloads()
                        rechecked_ok = self._phase_recheck()
                        if redownloaded_done or rechecked_ok:
                            log.debug('Ещё раз поиск и чтение файлов: После '
                                      'перекачки %s · После перепроверки %s',
                                      format_count(redownloaded_done),
                                      format_count(rechecked_ok))
                            self._plan()
                            self._phase_hash()

                        self._refresh_overall(force=True)
                        if (not self.config.dry_run and self._c_pending > 0
                                and not self._upload_fatal):
                            self._wait_uploads()

                        self._promote_healthy()
                        self._write_report()
                        self._refresh_overall(force=True)
                        log.info('Проход завершён. За проход: Прочитано '
                                 'раздач %s · Посчитано хэшей %s · Принято '
                                 'Keepers API %s. Всего в базе: Хэшей %s · '
                                 'Принято Keepers API %s · Ждут отправки %s.',
                                 format_count(self._pass_read), format_count(self._pass_hashes),
                                 format_count(self._pass_sent), format_count(self._c_hashed),
                                 format_count(self._c_uploaded), format_count(self._c_pending))

                        if self.config.once:
                            if self.config.dry_run:
                                return 0
                            return int(self._c_pending > 0)
                        self._check_update(backup_thread)
                        span = self.config.rescan_minutes * 60
                        title = 'Следующий проход через'
                    except RequestError as exc:
                        log.warning('Проход прерван: %s — %s', exc,
                                    'hashd завершает работу (Режим --once).'
                                    if self.config.once
                                    else 'Повтор через 1 мин.')
                        if self.config.once:
                            return 1
                        span, title = 60.0, 'Повтор прохода через'
                    self._wait_next_pass(title, span)
        except KeyboardInterrupt:
            self.stop.set()
            raise
        except UpdateRestart:
            # Этот процесс не заканчивается, а запускает новый: фоновые
            # потоки должны остановиться полностью.
            self.stop.set()
            for thread in (upload_thread, backup_thread, tag_thread):
                while thread.is_alive():
                    thread.join(timeout=1)
            raise
        finally:
            self.stop.set()
            upload_thread.join(timeout=5)
            if upload_thread.is_alive():
                log.warning('Отправка хэшей не остановилась за 5 с.')
            backup_thread.join(timeout=60)
            if backup_thread.is_alive():
                log.warning('Резервное копирование базы не закончилось за '
                            '60 с.')
            tag_thread.join(timeout=5)
            if tag_thread.is_alive():
                log.warning('Проверка меток не остановилась за 5 с.')
            for client in self.clients.values():
                try:
                    client.close()
                except Exception:
                    pass

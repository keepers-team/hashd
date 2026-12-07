"""Движок: discover → parse → plan → hash → redownload → recheck → upload."""
from __future__ import annotations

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
from pathlib import Path

try:
    from rich.live import Live
except ImportError:
    Live = None  # type: ignore[assignment]

from config import Config
from core import (
    RequestError, Http, Torrent, TorrentClient,
    BencodeError, bdecode_metainfo, torrent_meta,
)
from display import format_bytes, HashLive
from engine_threads import BackupThread, UploadThread, TagReconcileThread
from matcher import (
    analyze_piece_check_feasibility,
    count_non_pad, detect_pad, local_root, match_torrent,
    write_waiting_report,
)
from state import State
from workers import (
    FileResult, TorrentResult, TorrentPool,
    device_of,
    resolve_disk_readers,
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
        log.warning('Не удалось понизить приоритет ОС; ограничение скорости чтения действует.')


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
                        config.api_key, config.proxy.as_dict(), retries=0)
        pool_size = max(16, config.plan_concurrency or 32)
        self.clients = {c.id: TorrentClient(c, config.client_requests_per_second,
                                            config.client_retry_backoff,
                                            max_pool_size=pool_size)
                        for c in config.clients}
        self.live = HashLive(console)
        self._live_obj = Live(self.live, console=console,
                              refresh_per_second=DISPLAY_REFRESH_HZ, transient=False)
        self.hash_buffer = max(1, int(config.hash_buffer_mib)) * 1024 * 1024
        self.mib_per_second = config.mib_per_second_per_disk
        self._found: dict[str, list[Torrent]] = {}
        self._found_lock = threading.RLock()
        self._client_errors: dict[int, str] = {}
        self._backoff_index = 0
        self._fatal_hashes: dict[str, set[str]] = {}
        self._attempts: dict[tuple[str, str], int] = {}
        self._size_over_hashes: set[str] = set()
        self._upload_busy = False
        self._upload_force = False
        self._upload_waiting_network = False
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
        self._last_refresh_ts = 0.0
        self._cached_queue_files = 0
        self._cached_broken = 0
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
        self._recheck_track_lock = threading.Lock()
        # Потоков чтения по устройствам из [disks].
        self._disk_readers: dict[str, int] = resolve_disk_readers(config)
        # Буфер FileResult на торрент: sha256 вставляются в results только
        # после успешного piece-check (pieces_ok=True / n_pieces=0).
        # Иначе — коррумпированные хэши могли бы улететь на API до purge.
        self._file_buffer: dict[str, list[FileResult]] = {}

    # --- учёт отправленных перепроверок ---------------------------------

    def _note_recheck_sent(self, h: str) -> None:
        with self._recheck_track_lock:
            self._recheck_sent_at[h] = time.monotonic()
            self._recheck_seen_checking.discard(h)

    def _forget_recheck(self, h: str) -> None:
        with self._recheck_track_lock:
            self._recheck_sent_at.pop(h, None)
            self._recheck_seen_checking.discard(h)
            self._recheck_in_phase.discard(h)

    def _recheck_was_sent(self, h: str) -> bool:
        with self._recheck_track_lock:
            return h in self._recheck_sent_at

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
        with self._found_lock:
            copies = self._found.get(info_hash, [])
            for c in copies:
                if c.client_id not in self._client_errors:
                    return c
        return None

    def _report_error(self, msg: str) -> None:
        self.errors_log.error(msg)
        log.warning(msg)

    # --- Управление метками ---------------------------------------------

    @staticmethod
    def _tag_set(tags_str: str) -> set[str]:
        return {s.strip() for s in (tags_str or '').split(',') if s.strip()}

    def _combined_tag_name(self) -> str:
        return f"{self.config.broken_tag} + {self.config.redownloading_tag}"

    def _set_tag_for(self, t: Torrent, tag: str, add: bool) -> bool:
        if not tag:
            return True
        client = self.clients.get(t.client_id)
        if client is None:
            log.warning('[%s] set_tag %s: client_id=%d отсутствует в конфиге',
                        t.info_hash[:12], tag, t.client_id)
            return False
        op = 'addTags' if add else 'removeTags'
        delays = (0.0, 1.0, 3.0)
        last_exc: Exception | None = None
        for attempt, delay in enumerate(delays, start=1):
            if delay > 0 and self.stop.wait(delay):
                return False
            try:
                if add:
                    client.add_tags(t, [tag])
                else:
                    client.remove_tags(t, [tag])
                log.debug('[%s] %s %s (client=%d): OK (попытка %d)',
                          t.info_hash[:12], op, tag, t.client_id, attempt)
                return True
            except RequestError as exc:
                last_exc = exc
                log.debug('[%s] %s %s (client=%d): попытка %d/%d: %s',
                          t.info_hash[:12], op, tag, t.client_id,
                          attempt, len(delays), exc)
                continue
        log.warning('[%s] %s %s (client=%d) НЕ УДАЛОСЬ за %d попыток: %s',
                    t.info_hash[:12], op, tag, t.client_id,
                    len(delays), last_exc)
        return False

    def _set_verified_tag(self, h: str, add: bool) -> bool:
        if not (self.config.verified_tag_enabled and self.config.verified_tag):
            return True
        t = self._working_copy(h)
        if t is None:
            return False
        return self._set_tag_for(t, self.config.verified_tag, add)

    def _set_redownloaded_tag(self, h: str, add: bool) -> bool:
        if not (self.config.redownloaded_tag_enabled
                and self.config.redownloaded_tag):
            return True
        t = self._working_copy(h)
        if t is None:
            return False
        return self._set_tag_for(t, self.config.redownloaded_tag, add)

    def _reconcile_tags(self, hashes: set[str] | None = None) -> None:
        """Управляет только broken_tag, combined и снятием positive-tags
        при ухудшении статуса (broken/recheck).

        verified/redownloaded ставятся явно (по событию). Для done/parsed
        здесь не восстанавливаются (пользователь мог снять — его право).
        """
        if not (self.config.broken_tag
                or self.config.redownloading_tag_enabled
                or self.config.verified_tag_enabled
                or self.config.redownloaded_tag_enabled):
            return

        with self._found_lock:
            found_items = list(self._found.items())
            client_errors = set(self._client_errors.keys())

        if not found_items:
            return

        combined_tag = self._combined_tag_name()

        by_client: dict[int, list[tuple[Torrent, str]]] = {}
        for h, copies in found_items:
            if hashes is not None and h not in hashes:
                continue
            for t in copies:
                if t.client_id in client_errors:
                    continue
                by_client.setdefault(t.client_id, []).append((t, h))
        if not by_client:
            return

        total_added = total_removed = total_errors = 0

        for cid, items in by_client.items():
            client = self.clients.get(cid)
            if client is None:
                continue

            items_by_hash: dict[str, Torrent] = {}
            for t, h in items:
                items_by_hash[h] = t

            all_hashes = list(items_by_hash.keys())
            chunk_size = 100

            for i in range(0, len(all_hashes), chunk_size):
                chunk_hashes = all_hashes[i:i + chunk_size]
                try:
                    rows = client.torrents_raw(chunk_hashes)
                except RequestError as exc:
                    log.debug('[reconcile] %s: %s', client.config.comment, exc)
                    continue
                by_hash = {(r.get('infohash_v1') or '').upper(): r for r in rows}

                for h in chunk_hashes:
                    t = items_by_hash[h]
                    row = by_hash.get(h)
                    if row is None:
                        continue
                    actual = self._tag_set(row.get('tags') or '')

                    status = self.state.torrent_status(h)
                    redl = self.state.redownload_at(h)
                    pmeta = self.state.load_torrent_piece_meta(h)
                    pca = pmeta[2] if pmeta else 0.0

                    want_broken = False
                    want_combined = False
                    drop_verified = False
                    drop_redownloaded = False

                    if status == 'broken':
                        if redl > 0 and pca == 0:
                            if (self.config.redownloading_tag_enabled
                                    and self.config.redownloading_tag
                                    and self.config.broken_tag):
                                want_combined = True
                            else:
                                want_broken = True
                        else:
                            want_broken = True
                        drop_verified = True
                        drop_redownloaded = True
                    elif status == 'recheck':
                        if (self.config.redownload_broken
                                and self.config.redownloading_tag_enabled
                                and self.config.redownloading_tag
                                and self.config.broken_tag):
                            want_combined = True
                        else:
                            want_broken = True
                        drop_verified = True
                        drop_redownloaded = True

                    to_add: list[str] = []
                    to_remove: list[str] = []

                    if self.config.broken_tag:
                        if want_broken and self.config.broken_tag not in actual:
                            to_add.append(self.config.broken_tag)
                        elif not want_broken and self.config.broken_tag in actual:
                            to_remove.append(self.config.broken_tag)

                    if (self.config.redownloading_tag_enabled
                            and self.config.redownloading_tag
                            and self.config.broken_tag):
                        if want_combined and combined_tag not in actual:
                            to_add.append(combined_tag)
                        elif not want_combined and combined_tag in actual:
                            to_remove.append(combined_tag)

                    if (drop_verified
                            and self.config.verified_tag_enabled
                            and self.config.verified_tag
                            and self.config.verified_tag in actual):
                        to_remove.append(self.config.verified_tag)

                    if (drop_redownloaded
                            and self.config.redownloaded_tag_enabled
                            and self.config.redownloaded_tag
                            and self.config.redownloaded_tag in actual):
                        to_remove.append(self.config.redownloaded_tag)

                    if (self.config.redownloading_tag
                            and self.config.redownloading_tag != combined_tag
                            and self.config.redownloading_tag in actual):
                        to_remove.append(self.config.redownloading_tag)

                    if to_add:
                        try:
                            client.add_tags(t, to_add)
                            total_added += len(to_add)
                            log.debug('[reconcile] %s [%d]: +%s',
                                      h[:12], cid, to_add)
                        except RequestError as exc:
                            total_errors += 1
                            log.warning('[reconcile] %s [%d]: add_tags %s: %s',
                                        h[:12], cid, to_add, exc)
                    if to_remove:
                        try:
                            client.remove_tags(t, to_remove)
                            total_removed += len(to_remove)
                            log.debug('[reconcile] %s [%d]: -%s',
                                      h[:12], cid, to_remove)
                        except RequestError as exc:
                            total_errors += 1
                            log.warning('[reconcile] %s [%d]: remove_tags %s: %s',
                                        h[:12], cid, to_remove, exc)

        if total_added or total_removed or total_errors:
            scope = (f'для {len(hashes)} хэшей' if hashes is not None
                     else 'полная')
            log.info('Синхронизация меток (%s): +%d, -%d, ошибок %d.',
                     scope, total_added, total_removed, total_errors)

    def _start_redownload(self, h: str) -> bool:
        t = self._working_copy(h)
        if not t:
            return False
        client = self.clients.get(t.client_id)
        if not client:
            return False
        try:
            client.resume([h])
        except RequestError as exc:
            log.warning('Redownload: «%s» (клиент=%s) — resume не удался: %s',
                        t.name, client.config.comment, exc)
            return False
        self.state.set_redownload_at(h, time.time())
        self.state.mark_redownload_started(h)  # status='broken', pca=0
        # Метки broken/combined выставит _reconcile_tags (для broken + redl>0 + pca=0
        # она снимет !broken! и поставит !broken! + redownloading).
        self._reconcile_tags(hashes={h})
        log.info('Redownload: «%s» (клиент=%s, %s) — запущена перекачка',
                 t.name, client.config.comment, h)
        self.broken_log.info(
            'torrent=%s action=redownload_started name=%r client=%r',
            h, t.name, client.config.comment)
        return True

    def _start_immediate_recheck(self, h: str) -> None:
        t = self._working_copy(h)
        if not t:
            return
        client = self.clients.get(t.client_id)
        if not client:
            return
        try:
            rows = client.torrents_raw([h])
            if not rows:
                return
            state = str(rows[0].get('state', ''))
            was_running = not state.startswith(('paused', 'stopped'))
            if was_running:
                client.pause([h])
                self.stop.wait(1.0)
            client.recheck([h])
            # Запоминаем отправку: вердикт — только после того,
            # как qB реально выполнил проверку (см. _recheck_ready).
            self._note_recheck_sent(h)
            log.info('Immediate recheck: «%s» (клиент=%s, %s) — отправлен',
                     t.name, client.config.comment, h)
        except RequestError as exc:
            log.warning('Immediate recheck: «%s» — не удался: %s', t.name, exc)

    def _refresh_overall(self, force: bool = False) -> None:
        now = time.monotonic()
        if not force and now - self._last_refresh_ts < REFRESH_TTL_SECONDS:
            self.live.set_overall(
                hashed=self._c_hashed,
                uploaded=self._c_uploaded,
                queue_files=self._cached_queue_files,
                pending_upload=self._c_pending,
                upload_threshold=self.config.upload_threshold,
                broken_torrents=self._cached_broken,
                recheck_pending=self._cached_recheck,
                upload_busy=self._upload_busy,
                upload_waiting_network=self._upload_waiting_network,
            )
            return
        self._last_refresh_ts = now
        self._cached_queue_files = self.state.queue_count()
        self._cached_broken = self.state.broken_count()
        self._cached_recheck = self.state.recheck_count()
        self.live.set_overall(
            hashed=self._c_hashed,
            uploaded=self._c_uploaded,
            queue_files=self._cached_queue_files,
            pending_upload=self._c_pending,
            upload_threshold=self.config.upload_threshold,
            broken_torrents=self._cached_broken,
            recheck_pending=self._cached_recheck,
            upload_busy=self._upload_busy,
            upload_waiting_network=self._upload_waiting_network,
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
        log.info('Загрузка базы данных…')
        self.live.set_header('Загрузка базы данных…')

        self.live.set_loading('Чтение счётчиков', 0, 4)
        hashed, uploaded, pending = self.state.counts()
        self._c_hashed = hashed
        self._c_uploaded = uploaded
        self._c_pending = pending
        self.live.set_loading('Чтение счётчиков', 1, 4)

        with self.state._lock:
            with self.state.db:
                qrows = self.state.db.execute('DELETE FROM queue').rowcount
        self.live.set_loading('Очистка queue', 2, 4)

        with self.state._lock:
            with self.state.db:
                planned = self.state.db.execute(
                    "UPDATE torrents SET status='parsed' "
                    "WHERE status='planned'").rowcount
        self.live.set_loading('Возврат planned', 3, 4)

        broken = self.state.reset_broken_to_parsed(0)
        self.live.set_loading('Перепроверка broken', 4, 4)
        repaired = self.state.repair_unverified_recheck_ok()

        log.info('Старт: %d хэшей в локальной базе (%d отправлено ранее).',
                 hashed, uploaded)
        if pending > 0:
            log.info('Неотправленных с прошлого запуска: %d — будут отправлены.',
                     pending)
        if qrows or planned:
            log.info('Сброс queue: %d записей, %d торрентов возвращены в parsed.',
                     qrows, planned)
        if broken:
            log.info('Broken → parsed для перепроверки: %d торрентов.', len(broken))
        if repaired:
            log.info('Ремонт базы: %d раздач, засчитанных по recheck, '
                     'будут один раз проверены по кускам заново.',
                     repaired)

        self.live.clear_loading()
        self._refresh_overall(force=True)

    # --- Фаза 1: обнаружение --------------------------------------------

    def _discover(self) -> None:
        self.live.set_header('Обнаружение торрентов в клиентах…')
        with self._found_lock:
            self._found = {}
            self._client_errors = {}
        if not self.clients:
            return
        results: dict[int, list[Torrent]] = {}
        include_incomplete = self.config.hash_partial_torrents

        def fetch(client: TorrentClient):
            try:
                client.detect_webapi_version()
                return (client.config.id,
                        list(client.torrents(include_incomplete=include_incomplete)),
                        None)
            except (RequestError, KeyError, TypeError, ValueError) as exc:
                return client.config.id, [], str(exc)

        with ThreadPoolExecutor(max_workers=len(self.clients),
                                thread_name_prefix='discover') as ex:
            futures = [ex.submit(fetch, c) for c in self.clients.values()]
            for fut in futures:
                cid, items, err = fut.result()
                if err:
                    with self._found_lock:
                        self._client_errors[cid] = err
                    log.warning('[%s] клиент недоступен: %s',
                                self.clients[cid].config.comment, err)
                    continue
                results[cid] = items
                log.info('[%s] %d торрентов (полных%s).',
                         self.clients[cid].config.comment, len(items),
                         ' + недокачанных' if include_incomplete else '')
        if self._client_errors and len(self._client_errors) == len(self.clients):
            raise RequestError('Все настроенные клиенты недоступны.')

        with self._found_lock:
            for items in results.values():
                for t in items:
                    self._found.setdefault(t.info_hash, []).append(t)
        log.info('Обнаружено %d уникальных info_hash.', len(self._found))

    def _reset_completed_partial(self) -> list[str]:
        reset: list[str] = []
        for h in self.state.torrents_by_status('done'):
            copies = self._found.get(h, [])
            working = [c for c in copies if c.client_id not in self._client_errors]
            if not working:
                continue
            if not any(c.progress >= 1.0 for c in working):
                continue
            meta = self.state.load_torrent_piece_meta(h)
            if not meta or meta[2] != -1:
                continue
            self.state.reset_partial_to_parsed(h)
            reset.append(h)
        if reset:
            log.info('Докачано (partial → full): %d торрентов на piece-check.',
                     len(reset))
        return reset

    # --- Фаза 2: синхронизация БД ---------------------------------------

    def _sync_db(self) -> None:
        if self._client_errors:
            log.info('Синхронизация: %d клиент(ов) недоступны (id: %s); '
                     'их торренты не удаляем.',
                     len(self._client_errors),
                     ', '.join(str(c) for c in sorted(self._client_errors)))

        active_clients = {cid for cid in self.clients
                          if cid not in self._client_errors}
        existing = self.state.all_torrents_client_map()
        live = set(self._found)

        gone: list[tuple[str, int]] = []
        new_hashes: list[tuple[str, int]] = []
        to_update: list[tuple[str, int]] = []
        protected_by_client: dict[int, int] = {}
        protected_unknown = 0

        for h in live:
            t = self._working_copy(h)
            if t is None:
                continue
            cid = t.client_id
            prev = existing.get(h)
            if prev is None:
                new_hashes.append((h, cid))
            elif prev != cid:
                to_update.append((h, cid))

        for h, cid in existing.items():
            if h in live:
                continue
            if cid == 0:
                protected_unknown += 1
                continue
            if cid not in active_clients:
                protected_by_client[cid] = protected_by_client.get(cid, 0) + 1
                continue
            gone.append((h, cid))

        for h, cid in gone:
            self._file_buffer.pop(h, None)
            comment = (self.clients[cid].config.comment
                       if cid in self.clients else f'id={cid}')
            log.info('Торрент %s исчез из клиента «%s»; удаляем из БД.',
                     h[:12], comment)
            results_n, accepted_n, _q_n, _wb = self.state.delete_torrent(h)
            self._c_hashed -= results_n
            self._c_uploaded -= accepted_n
            self._c_pending -= (results_n - accepted_n)

        if new_hashes:
            self.state.add_torrents_bulk(new_hashes)
        if to_update:
            self.state.update_torrents_client_bulk(to_update)

        if gone or new_hashes:
            log.info('Синхронизация БД: +%d новых, -%d удалено.',
                     len(new_hashes), len(gone))

        if protected_by_client or protected_unknown:
            parts = [f'id={c}:{n}' for c, n in sorted(protected_by_client.items())]
            if protected_unknown:
                parts.append(f'без client_id:{protected_unknown}')
            total = sum(protected_by_client.values()) + protected_unknown
            log.info('Синхронизация: %d торрентов защищены от удаления '
                     '(клиент не в конфиге или недоступен): %s.',
                     total, ', '.join(parts))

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

        evidence = (f"нет совпадений; comment={comment_text[:40]!r}, "
                    f"announce={announce_text[:40]!r}")
        return False, evidence

    def _decode_torrent(self, raw_bytes: bytes, info_hash: str
                        ) -> tuple[dict[str, dict], int, bytes, str]:
        metainfo, info_bytes = bdecode_metainfo(raw_bytes)
        computed = hashlib.sha1(info_bytes).hexdigest().upper()
        if computed != info_hash:
            raise ValueError(f'info_hash: вычислено {computed}, '
                             f'клиент сообщил {info_hash}')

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
                              f'(byte 0x{byte:02x} in position {exc.start})')
                continue
            except (ValueError, LookupError, TypeError) as exc:
                errors.append(f'{enc}: {type(exc).__name__}: {exc}')
                continue

        raise ValueError(
            'ни одна кодировка не подошла. Попытки: ' + '; '.join(errors))

    def _parse_torrents(self) -> None:
        todo = self.state.torrents_by_status('new')
        if not todo:
            return

        hash_to_client: dict[str, int] = {}
        by_client: dict[int, list[str]] = {}
        for h in todo:
            t = self._working_copy(h)
            if t is not None:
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
        log.info('Разбор .torrent: %d торрентов, %d клиент(ов), %d поток(ов).',
                 total, len(by_client), max_workers)

        def worker_one(info_hash: str
                       ) -> tuple[str, dict | None, int, bytes,
                                  str | None, str | None, str, str, str]:
            t = self._working_copy(info_hash)
            if t is None:
                return (info_hash, None, 0, b'', None, 'копия не найдена',
                        'error', 'v1', '')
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
            t = self._working_copy(info_hash)
            name = t.name if t else '?'
            client_comment = (self.clients[cid].config.comment
                              if cid in self.clients else f'id={cid}')

            if kind == 'alien':
                self._alien_skipped += 1
                self.alien_log.info('torrent=%s name=%r client=[%d] '
                                    'evidence=%s',
                                    info_hash, name, cid or 0, err or '')
                self.state.set_torrent_status(info_hash, 'alien')
                self._reconcile_tags(hashes={info_hash})
            elif err:
                self.broken_log.info(
                    'torrent=%s name=%r client=[%d] action=remove reason=%s',
                    info_hash, name, cid or 0, err)
                log.debug('Торрент %s «%s»: разбор .torrent не удался, '
                          'удаляем: %s', info_hash, name, err)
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
                        log.info('Торрент %s «%s»: piece-check невозможен (%s) '
                                 '→ recheck в qBittorrent',
                                 info_hash, name, skip_reason)
                    else:
                        self.state.mark_piece_checked_partial(info_hash)
                        self._reconcile_tags(hashes={info_hash})
                        log.info('Торрент %s «%s»: piece-check пропущен (%s), '
                                 'только SHA256',
                                 info_hash, name, skip_reason)
                log.debug('Торрент %s «%s»: разобрано %d файлов, кодировка %s, '
                          'piece_length=%d, pieces=%d',
                          info_hash, name, len(files_map), encoding,
                          piece_length, len(pieces) // 20)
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
            log.info('Пропущено торрентов не с rutracker.org: %d '
                     '(детали: alien.log)', self._alien_skipped)
        parsed = self.state.torrents_by_status('parsed')
        log.info('Разбор .torrent завершён: %d готовы к планированию.', len(parsed))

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
            log.warning('Торрент %s «%s»: нет карты файлов; возвращаем в разбор.',
                        info_hash, t.name)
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
        client_comment = self.clients[t.client_id].config.comment
        try:
            root = local_root(self.config, t)
            client = self.clients[t.client_id]
            native = client.files(t)
        except (RequestError, ValueError, OSError) as exc:
            log.warning('Торрент %s «%s» (клиент=[%d] %s, save_path=%r): '
                        'план отложен: %s',
                        info_hash, t.name, t.client_id, client_comment,
                        t.save_path, exc)
            self.state.set_torrent_status(info_hash, 'waiting')
            self._reconcile_tags(hashes={info_hash})
            return ('waiting',
                    [(f'<plan_error: {exc}>', 'plan_error', 0, None)],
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

        def _ctx(short_msg: str) -> str:
            return (
                f'Торрент {info_hash} «{t.name}»: {short_msg}\n'
                f'  клиент:    [{t.client_id}] {client_comment}\n'
                f'  save_path: {t.save_path}\n'
                f'  root:      {root_str}\n'
                f'  кодировка: {encoding_used or "?"}'
            )

        if result.verdict in ('waiting', 'broken_all') and result.mangled_info.get('mangled'):
            mi = result.mangled_info
            body = (
                f'native-имена испорчены qBittorrent '
                f'({mi["mangled_paths"]}/{mi["total"]} путей содержат '
                f'"___" или U+FFFD, {mi["ratio"]*100:.0f}%). '
                f'Это не проблема hashd — qBittorrent неверно сохранил '
                f'cp1251-имена. Force recheck может помочь (qBittorrent '
                f'пересканирует диск и синхронизирует имена), либо '
                f'проверьте соответствие папки на диске названию торрента.'
            )
            self.errors_log.warning(_ctx(body))
            log.warning(
                'Торрент %s «%s»: qbittorrent_mangled_native (%d/%d), '
                'клиент=[%d] %s, save_path=%r, root=%r',
                info_hash, t.name, mi['mangled_paths'], mi['total'],
                t.client_id, client_comment, t.save_path, root_str)
            result.missing = [
                (p, 'qbittorrent_mangled' if r == 'not_in_native' else r,
                 e, d)
                for p, r, e, d in result.missing
            ]

        if result.verdict == 'broken_all':
            if not already_rechecked and self._should_recheck(info_hash):
                self.state.mark_piece_check_needs_recheck(info_hash)
                if self.config.redownload_immediately and self.config.redownload_broken:
                    self._start_immediate_recheck(info_hash)
                self._reconcile_tags(hashes={info_hash})
                self.broken_log.info(
                    'torrent=%s action=recheck reason=broken_all name=%r '
                    'client=[%d] save_path=%r root=%r encoding=%s',
                    info_hash, t.name, t.client_id, t.save_path, root_str,
                    encoding_used)
                log.info('Торрент %s «%s»: все %d файлов не совпали → '
                         'recheck в qBittorrent',
                         info_hash, t.name, result.total_files)
                return 'recheck', [], result.total_files

            non_pad = [p for p, m in files_map.items() if not detect_pad(m)]
            sample_api = non_pad[:5]
            sample_native = list(native.keys())[:5]
            first_parts = (files_map[non_pad[0]]['parts'] if non_pad else [])
            api_root_name = first_parts[0] if first_parts else '?'
            body = (
                f'все {result.total_files} файлов не совпали с client.files() '
                f'(name_cli={t.name!r}, name_api={api_root_name!r}). '
                f'Пример API: {sample_api!r}; клиент: {sample_native!r}'
            )
            self.broken_log.info(
                'torrent=%s name=%r client=[%d] save_path=%r root=%r '
                'action=broken reason=all_paths_unmatched encoding=%s '
                'total=%d name_api=%r sample_api=%r sample_client=%r',
                info_hash, t.name, t.client_id, t.save_path, root_str,
                encoding_used, result.total_files, api_root_name,
                sample_api, sample_native)
            self._report_error(_ctx(body))
            log.warning('Торрент %s «%s» помечен broken.', info_hash, t.name)
            self.state.set_torrent_status(info_hash, 'broken')
            deleted = self.state.purge_unaccepted_results(info_hash)
            self._c_hashed -= deleted
            self._c_pending -= deleted
            self._reconcile_tags(hashes={info_hash})
            return 'broken', [], result.total_files

        if result.verdict == 'broken_mismatch':
            if not already_rechecked and self._should_recheck(info_hash):
                self.state.mark_piece_check_needs_recheck(info_hash)
                if self.config.redownload_immediately and self.config.redownload_broken:
                    self._start_immediate_recheck(info_hash)
                self._reconcile_tags(hashes={info_hash})
                self.broken_log.info(
                    'torrent=%s action=recheck reason=broken_mismatch name=%r '
                    'client=[%d] save_path=%r files=%d',
                    info_hash, t.name, t.client_id, t.save_path,
                    len(result.client_mismatched))
                log.info('Торрент %s «%s»: %d файлов с size mismatch → '
                         'recheck в qBittorrent',
                         info_hash, t.name, len(result.client_mismatched))
                return 'recheck', [], result.total_files

            for i, m in enumerate(result.client_mismatched):
                if i < 10:
                    disk = m.get('disk_size')
                    self.broken_log.info(
                        'torrent=%s name=%r client=[%d] path=%s '
                        'action=broken reason=%s expected=%d got=%s',
                        info_hash, t.name, t.client_id, m['api_path'],
                        m['reason'], m['size'],
                        disk if disk is not None else m['native_size'])
            if len(result.client_mismatched) > 10:
                self.broken_log.info(
                    'torrent=%s name=%r client=[%d] ...и ещё %d файлов с %s',
                    info_hash, t.name, t.client_id,
                    len(result.client_mismatched) - 10,
                    result.client_mismatched[0]['reason'])
            reasons = {m['reason'] for m in result.client_mismatched}
            if 'size_mismatch_on_disk' in reasons:
                hint = ('файлы на диске изменены (пересозданы/обновлены). '
                        'qBittorrent не сделал recheck.')
            else:
                hint = ('qBittorrent сообщает размер, отличный от торрента.')
            body = (f'{len(result.client_mismatched)} файлов с '
                    f'несовпадением размера. {hint}')
            self._report_error(_ctx(body))
            log.warning('Торрент %s «%s»: рассинхрон размеров; broken.',
                        info_hash, t.name)
            self.state.set_torrent_status(info_hash, 'broken')
            deleted = self.state.purge_unaccepted_results(info_hash)
            self._c_hashed -= deleted
            self._c_pending -= deleted
            self._reconcile_tags(hashes={info_hash})
            return 'broken', [], result.total_files

        if result.verdict == 'waiting':
            if already_rechecked:
                sample = [m[0] for m in result.missing[:5]]
                body = (f'waiting после recheck (qBittorrent OK, но '
                        f'{len(result.missing)}/{result.total_files} '
                        f'файлов не найдены матчингом). Пример: {sample!r}')
                self.broken_log.info(
                    'torrent=%s action=broken reason=waiting_after_recheck '
                    'name=%r client=[%d] save_path=%r root=%r '
                    'missing=%d/%d sample=%r encoding=%s',
                    info_hash, t.name, t.client_id, t.save_path, root_str,
                    len(result.missing), result.total_files, sample,
                    encoding_used)
                self._report_error(_ctx(body))
                log.warning('Торрент %s «%s»: waiting после recheck → broken.',
                            info_hash, t.name)
                self.state.set_torrent_status(info_hash, 'broken')
                deleted = self.state.purge_unaccepted_results(info_hash)
                self._c_hashed -= deleted
                self._c_pending -= deleted
                self._reconcile_tags(hashes={info_hash})
                return 'broken', [], result.total_files

            if self._should_recheck(info_hash):
                self.state.mark_piece_check_needs_recheck(info_hash)
                if self.config.redownload_immediately and self.config.redownload_broken:
                    self._start_immediate_recheck(info_hash)
                self._reconcile_tags(hashes={info_hash})
                self.broken_log.info(
                    'torrent=%s action=recheck reason=waiting name=%r '
                    'client=[%d] save_path=%r root=%r missing=%d/%d',
                    info_hash, t.name, t.client_id, t.save_path, root_str,
                    len(result.missing), result.total_files)
                log.info('Торрент %s «%s»: waiting %d/%d → recheck',
                         info_hash, t.name, len(result.missing),
                         result.total_files)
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

    def _plan(self) -> None:
        todo = self.state.torrents_by_status('parsed', 'waiting')
        if not todo:
            return
        self.live.clear_clients()
        self.live.set_header('Планирование')
        by_client: dict[int, list[str]] = {}
        for h in todo:
            t = self._working_copy(h)
            if t is not None:
                by_client.setdefault(t.client_id, []).append(h)
        for cid, hashes in by_client.items():
            self.live.register_client(cid, self.clients[cid].config.comment,
                                      phase='Планирование', total=len(hashes))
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
                log.exception('Торрент %s: ошибка планирования: %s',
                              info_hash, exc)
            finally:
                cid = hash_to_client.get(info_hash)
                if cid is not None:
                    self.live.client_done(cid)
                    self.live.plan_done()

        workers = self.config.plan_concurrency
        if workers <= 0:
            workers = min(16, len(todo))
        workers = min(workers, len(todo))
        log.info('Планирование: %d торрентов, %d поток(ов).', len(todo), workers)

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
                            log.exception('Планировщик упал: %s', exc)
        finally:
            self.live.clear_plan()

        write_waiting_report(self.state.directory, waiting_details)

        if counts['waiting']:
            total_missing = sum(len(m) for _, m in waiting_details.values())
            reasons: dict[str, int] = {}
            for _, missing in waiting_details.values():
                for _p, reason, _e, _d in missing:
                    key = reason.split(':', 1)[0]
                    reasons[key] = reasons.get(key, 0) + 1
            reasons_str = ', '.join(f'{r}:{n}'
                                    for r, n in sorted(reasons.items()))
            log.info('Планирование завершено: planned %d, done %d, '
                     'waiting %d (файлов %d: %s; детали: waiting.log), '
                     'broken %d, recheck %d.',
                     counts['planned'], counts['done'],
                     counts['waiting'], total_missing, reasons_str,
                     counts['broken'], counts['recheck'])
        else:
            log.info('Планирование завершено: planned %d, done %d, '
                     'waiting %d, broken %d, recheck %d.',
                     counts['planned'], counts['done'],
                     counts['waiting'], counts['broken'], counts['recheck'])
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
            self.broken_log.info(
                'torrent=%s path=%s action=skip reason=%s attempts=%d '
                'file=%s error=%s',
                result.info_hash, result.api_path, reason, count,
                result.absolute_path or '?', result.error)
            if is_fatal:
                self._report_error(
                    f'Файл {result.api_path} ({result.info_hash}) '
                    f'пропущен сразу (детерминированная ошибка): '
                    f'{result.error}')
            else:
                self._report_error(
                    f'Файл {result.api_path} ({result.info_hash}) '
                    f'пропущен после {count} попыток: {result.error}')
            self.state.queue_delete(result.info_hash, result.api_path)
        else:
            log.warning('Торрент %s: %s (попытка %d/%d): %s',
                        result.info_hash, result.api_path,
                        count, self.config.max_attempts, result.error)

    def _on_torrent_result(self, tr: TorrentResult) -> None:
        h = tr.info_hash
        t = self._working_copy(h)
        name = t.name if t else '?'
        client_comment = (self.clients[t.client_id].config.comment
                          if t and t.client_id in self.clients else '?')
        size_over = (h in self._size_over_hashes)

        if tr.error:
            if self._should_recheck(h) or size_over:
                self.state.mark_piece_check_needs_recheck(h)
                if self.config.redownload_immediately and self.config.redownload_broken:
                    self._start_immediate_recheck(h)
                self._reconcile_tags(hashes={h})
                self.broken_log.info(
                    'torrent=%s action=recheck reason=file_fatal '
                    'name=%r client=%r size_over=%s error=%s',
                    h, name, client_comment, size_over, tr.error)
                log.info('Торрент %s «%s»: piece-check fatal → recheck',
                         h, name)
                return
            log.info('Торрент %s «%s» (клиент=%s): piece-check не завершён '
                     '(fatal): %s', h, name, client_comment, tr.error)
            self.state.mark_piece_checked(h, False)
            self.state.queue_delete_torrent(h)
            deleted = self.state.purge_unaccepted_results(h)
            self._c_hashed -= deleted
            self._c_pending -= deleted
            self._reconcile_tags(hashes={h})
            self.broken_log.info(
                'torrent=%s name=%r client=%r action=broken '
                'reason=file_fatal error=%s',
                h, name, client_comment, tr.error)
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
            if self.state.redownload_at(h) > 0:
                self._set_redownloaded_tag(h, True)
            else:
                self._set_verified_tag(h, True)
            self._reconcile_tags(hashes={h})
            log.debug('Торрент %s «%s»: piece-check OK: %d pieces',
                      h, name, tr.n_pieces)
            self._piece_ok += 1
            return

        if self._should_recheck(h):
            self.state.mark_piece_check_needs_recheck(h)
            if self.config.redownload_immediately and self.config.redownload_broken:
                self._start_immediate_recheck(h)
            self._reconcile_tags(hashes={h})
            self.broken_log.info(
                'torrent=%s action=recheck reason=piece_mismatch '
                'name=%r client=%r corrupted=%d/%d',
                h, name, client_comment, tr.corrupted, tr.n_pieces)
            log.info('Торрент %s «%s»: v1 piece-check FAIL (%d/%d) → recheck',
                     h, name, tr.corrupted, tr.n_pieces)
            return

        self.state.mark_piece_checked(h, False)
        self.state.queue_delete_torrent(h)
        deleted = self.state.purge_unaccepted_results(h)
        self._c_hashed -= deleted
        self._c_pending -= deleted
        self._reconcile_tags(hashes={h})
        self._report_error(
            f'Торрент {h} «{name}» (клиент={client_comment}): повреждён, '
            f'{tr.corrupted} из {tr.n_pieces} pieces не совпадают. '
            f'Помечен broken.')
        self.broken_log.info(
            'torrent=%s name=%r client=%r action=broken '
            'reason=piece_mismatch corrupted=%d total=%d',
            h, name, client_comment, tr.corrupted, tr.n_pieces)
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
            if tr.pieces_ok or tr.n_pieces == 0:
                for fr in buffered:
                    inserts.append((fr.info_hash, fr.api_path,
                                    fr.size, fr.sha256))
            # иначе — piece-check FAIL, буфер просто теряется (в results
            # ничего не попало, purge не нужен, на сервер ничего не ушло).

        if inserts or deletes:
            new_n, delta_pending, unaccepted = \
                self.state.batch_insert_and_delete(inserts, deletes)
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
            log.info('Хэширование: очередь пуста.')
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
            f'{d}={self._disk_readers.get(d, self.config.readers_per_disk)}'
            for d in sorted(all_stats))
        log.info('Хэширование: %d файлов (%s) на %d диске(ах), '
                 'потоков чтения: %s, по %d дисков одновременно.',
                 total_files, format_bytes(total_bytes), total_devices,
                 readers_desc, concurrent)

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
                log.warning('Воркеры не завершились за 10с: %s',
                            ', '.join(stuck))
            self._drain_results(pool)

        for h in self.state.torrents_by_status('planned'):
            if self.state.queue_count(h) != 0:
                continue
            self.state.set_torrent_status(h, 'waiting')
            self._reconcile_tags(hashes={h})
            log.info('Торрент %s: не финализирован, повторим в следующем '
                     'проходе.', h)

        self.live.set_hash_total(0, 0)
        log.info('Хэширование завершено: piece-check OK=%d, broken=%d, '
                 'без проверки=%d.',
                 self._piece_ok, self._piece_broken, self._piece_no_check)
        self._refresh_overall(force=True)

    # --- Фаза: перекачка ------------------------------------------------

    def _check_redownloads(self) -> int:
        if not self.config.redownload_broken:
            return 0
        todo = self.state.torrents_with_redownload()
        if not todo:
            return 0

        completed = 0
        by_client: dict[int, list[str]] = {}
        for h in todo:
            t = self._working_copy(h)
            if t is None:
                continue
            by_client.setdefault(t.client_id, []).append(h)

        for cid, hashes in by_client.items():
            client = self.clients.get(cid)
            if client is None:
                continue
            try:
                rows = client.torrents_raw(hashes)
            except RequestError as exc:
                log.debug('[redownload] %s: %s', client.config.comment, exc)
                continue
            by_hash = {(r.get('infohash_v1') or '').upper(): r for r in rows}
            for h in hashes:
                row = by_hash.get(h)
                if row is None:
                    continue
                try:
                    progress = float(row.get('progress', 0.0))
                except (TypeError, ValueError):
                    progress = 0.0
                have, num = row.get('pieces_have'), row.get('pieces_num')
                if progress >= 1.0 and (have is None or have == num):
                    self.state.reset_redownload_to_parsed(h)
                    # Перекачка завершена — ставим redownloaded явно.
                    self._set_redownloaded_tag(h, True)
                    # broken/combined снимет _reconcile_tags для status='parsed'.
                    self._reconcile_tags(hashes={h})
                    completed += 1
                    name = row.get('name') or '?'
                    log.info('Перекачка: «%s» (%s, %s) — 100%%, '
                             'метка redownloaded',
                             name, h, client.config.comment)
                    self.broken_log.info(
                        'torrent=%s action=redownload_completed '
                        'name=%r client=%r',
                        h, name, client.config.comment)

        if completed:
            log.info('Перекачано и готово к повторной проверке: %d торрентов.',
                     completed)
        return completed

    # --- Фаза: recheck -------------------------------------------------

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
            by_client: dict[int, list[str]] = {}
            for h in todo:
                t = self._working_copy(h)
                if t is not None:
                    by_client.setdefault(t.client_id, []).append(h)

            for cid, hashes in by_client.items():
                client = self.clients.get(cid)
                if client is None:
                    continue
                try:
                    rows = client.torrents_raw(hashes)
                except RequestError as exc:
                    log.debug('Recheck poll [%s]: %s', client.config.comment, exc)
                    continue
                by_hash = {(r.get('infohash_v1') or '').upper(): r for r in rows}
                for h in hashes:
                    row = by_hash.get(h)
                    if not row:
                        continue
                    state = row.get('state', '')
                    # Вердикт только по выполненной перепроверке.
                    if not self._recheck_ready(h, state):
                        continue

                    progress = float(row.get('progress', 0.0))
                    have, num = row.get('pieces_have'), row.get('pieces_num')
                    t = self._working_copy(h)
                    name = row.get('name') or (t.name if t else '?')

                    if progress >= 1.0 and (have is None or have == num):
                        self.state.mark_piece_check_recheck_ok(h)  # parsed, pca=-1
                        if self.state.redownload_at(h) > 0:
                            self._set_redownloaded_tag(h, True)
                        else:
                            self._set_verified_tag(h, True)
                        self._reconcile_tags(hashes={h})
                        ok_count += 1
                        log.info('Recheck OK: «%s» (клиент=%s, %s) — '
                                 'qBittorrent: 100%%',
                                 name, client.config.comment, h)
                        self.broken_log.info(
                            'torrent=%s action=recheck_ok name=%r', h, name)
                        self._forget_recheck(h)
                    else:
                        self.state.mark_piece_checked(h, False)  # broken
                        deleted = self.state.purge_unaccepted_results(h)
                        self._c_hashed -= deleted
                        self._c_pending -= deleted

                        if self.config.redownload_broken:
                            self._start_redownload(h)
                        else:
                            self._reconcile_tags(hashes={h})

                        log.info('Recheck FAIL: «%s» (клиент=%s, %s) — '
                                 'qBittorrent: %.1f%% → broken',
                                 name, client.config.comment, h, progress * 100)
                        self.broken_log.info(
                            'torrent=%s action=recheck_fail progress=%.4f',
                            h, progress)
                        self._forget_recheck(h)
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
                    log.warning('Recheck [%s]: не удалось прочитать '
                                'preferences: %s', client.config.comment, exc)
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
                log.info('Recheck [%s]: max_active_checking_torrents %d → %d '
                         '(дисков в этом проходе: %d)',
                         client.config.comment, cur, need, need)
                self._recheck_prefs_value[cid] = need
            except RequestError as exc:
                log.warning('Recheck [%s]: не удалось поднять '
                            'max_active_checking_torrents до %d: %s',
                            client.config.comment, need, exc)
                self._recheck_prefs_failed.add(cid)

    def _phase_recheck(self) -> int:
        if not self.config.recheck_suspicious:
            stuck = self.state.torrents_by_status('recheck')
            if stuck:
                log.warning('recheck_suspicious=false, но в очереди '
                            'recheck %d торрентов — помечаю broken.',
                            len(stuck))
                for h in stuck:
                    self.state.mark_piece_checked(h, False)
                    deleted = self.state.purge_unaccepted_results(h)
                    self._c_hashed -= deleted
                    self._c_pending -= deleted
                    self._reconcile_tags(hashes={h})
                    t = self._working_copy(h)
                    self.broken_log.info(
                        'torrent=%s action=broken reason=recheck_disabled '
                        'name=%r', h, t.name if t else '?')
                self._refresh_overall(force=True)
            return 0

        if self.config.redownload_immediately and self.config.redownload_broken:
            # Recheck уже отправлен из _start_immediate_recheck при обнаружении
            # проблемы. Сразу обрабатывать результат нельзя: qB ещё не начал
            # реальную проверку (stale-paused false positive). Grace period
            # в _poll_rechecks защищает от этого; если recheck ещё идёт —
            # вернёт 0, periodic thread подхватит через tags_reconcile_minutes.
            # После перезапуска учёт отправок пуст: раздачи со
            # статусом 'recheck' без отправленного recheck иначе ждали бы
            # вечно. Отправляем им recheck сейчас.
            for h in self.state.torrents_by_status('recheck'):
                self.check_stop()
                if not self._recheck_was_sent(h):
                    self._start_immediate_recheck(h)
            return self._poll_rechecks()

        todo = self.state.torrents_by_status('recheck')
        if not todo:
            return 0

        by_device: dict[str, deque[str]] = {}
        for h in todo:
            t = self._working_copy(h)
            if t is None:
                continue
            try:
                dev = device_of(local_root(self.config, t))
            except (OSError, ValueError):
                self.state.mark_piece_checked(h, False)
                deleted = self.state.purge_unaccepted_results(h)
                self._c_hashed -= deleted
                self._c_pending -= deleted
                self._reconcile_tags(hashes={h})
                self.broken_log.info(
                    'torrent=%s action=broken reason=recheck_no_root name=%r',
                    h, t.name)
                continue
            by_device.setdefault(dev, deque()).append(h)

        if not by_device:
            return 0

        _devices_per_client: dict[int, set[str]] = {}
        for dev, q_ in by_device.items():
            for h in q_:
                t = self._working_copy(h)
                if t is not None:
                    _devices_per_client.setdefault(t.client_id, set()).add(dev)
        if _devices_per_client:
            self._maybe_bump_checking_limit(
                {cid: len(d) for cid, d in _devices_per_client.items()})

        total_devices = len(by_device)
        active: dict[str, dict] = {}
        active_by_device: dict[str, str] = {}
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
                t = self._working_copy(h)
                if t is None:
                    continue
                client = self.clients[t.client_id]
                try:
                    rows = client.torrents_raw([h])
                except RequestError as exc:
                    log.debug('Recheck [%s] «%s»: не удалось узнать '
                              'состояние: %s',
                              client.config.comment, t.name, exc)
                    q.appendleft(h)
                    return
                if not rows:
                    log.debug('Recheck [%s] «%s»: торрент исчез из клиента, '
                              'пропускаем', client.config.comment, t.name)
                    continue
                state = str(rows[0].get('state', ''))
                was_running = not state.startswith(('paused', 'stopped'))
                if was_running:
                    try:
                        client.pause([h])
                        log.info('Recheck: «%s» (клиент=%s) — остановлен '
                                 '(%s) для перепроверки',
                                 t.name, client.config.comment, state)
                    except RequestError as exc:
                        log.warning('Recheck: «%s» (клиент=%s) — pause '
                                    'не удался: %s; продолжаем recheck',
                                    t.name, client.config.comment, exc)
                    if RECHECK_PAUSE_DELAY > 0:
                        if self.stop.wait(RECHECK_PAUSE_DELAY):
                            q.appendleft(h)
                            return
                with self._recheck_track_lock:
                    self._recheck_in_phase.add(h)
                try:
                    client.recheck([h])
                except RequestError as exc:
                    log.debug('Recheck [%s] «%s»: %s',
                              client.config.comment, t.name, exc)
                    with self._recheck_track_lock:
                        self._recheck_in_phase.discard(h)
                    q.appendleft(h)
                    if was_running:
                        try:
                            client.resume([h])
                        except RequestError:
                            pass
                    return
                self._note_recheck_sent(h)
                active[h] = {
                    'device': dev,
                    'client_id': t.client_id,
                    'was_running': was_running,
                    'last_progress': -1.0,
                    'last_change': time.monotonic(),
                }
                active_by_device[dev] = h
                log.info('Recheck: «%s» (клиент=%s, диск=%s, %s) — '
                         'отправлен (был %s)',
                         t.name, client.config.comment, dev, h,
                         'running' if was_running else 'stopped')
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

                to_finish: list[tuple[str, dict | None]] = []
                for cid, hashes in by_client.items():
                    client = self.clients.get(cid)
                    if client is None:
                        continue
                    try:
                        rows = client.torrents_raw(hashes)
                    except RequestError as exc:
                        log.debug('Recheck poll [%s]: %s',
                                  client.config.comment, exc)
                        continue
                    by_hash = {(r.get('infohash_v1') or '').upper(): r
                               for r in rows}
                    for h in hashes:
                        row = by_hash.get(h)
                        if row is None:
                            to_finish.append((h, None))
                            continue
                        state = row.get('state', '')
                        # Отмечаем, что qB взял раздачу в проверку;
                        # пока проверка не выполнена — ждём.
                        ready = self._recheck_ready(h, state)
                        if (state.startswith('checking')
                                or state in ('queuedForChecking',
                                             'allocating', 'moving')):
                            meta = active[h]
                            cur = float(row.get('progress', 0.0))
                            if cur != meta['last_progress']:
                                meta['last_progress'] = cur
                                meta['last_change'] = time.monotonic()
                            elif time.monotonic() - meta['last_change'] >= 300:
                                log.debug(
                                    'Recheck «%s» (диск %s): %.1f%% без '
                                    'изменений за 5 мин',
                                    row.get('name'), meta['device'], cur * 100)
                                meta['last_change'] = time.monotonic()
                            continue
                        if not ready:
                            # qB ещё не начал проверку: в его БД pre-recheck
                            # progress — вердикт выносить рано.
                            continue
                        to_finish.append((h, row))

                for h, row in to_finish:
                    meta = active.pop(h, None)
                    self._forget_recheck(h)
                    if meta is None:
                        continue
                    dev = meta['device']
                    active_by_device.pop(dev, None)
                    was_running = meta.get('was_running', False)
                    t = self._working_copy(h)
                    comment = (self.clients[meta['client_id']].config.comment
                               if meta['client_id'] in self.clients else '?')
                    if row is None:
                        _start_next(dev)
                        continue
                    name = row.get('name') or (t.name if t else '?')
                    try:
                        progress = float(row.get('progress', 0.0))
                    except (TypeError, ValueError):
                        progress = 0.0
                    have, num = row.get('pieces_have'), row.get('pieces_num')
                    if progress >= 1.0 and (have is None or have == num):
                        self.state.mark_piece_check_recheck_ok(h)
                        if self.state.redownload_at(h) > 0:
                            self._set_redownloaded_tag(h, True)
                        else:
                            self._set_verified_tag(h, True)
                        self._reconcile_tags(hashes={h})
                        ok_count += 1
                        log.info('Recheck OK: «%s» (клиент=%s, диск=%s, %s) — '
                                 'qBittorrent: 100%%, pieces %s/%s',
                                 name, comment, dev, h, have, num)
                        if was_running:
                            try:
                                self.clients[meta['client_id']].resume([h])
                                log.debug('Recheck OK: «%s»: resume (был '
                                          'running)', name)
                            except RequestError as exc:
                                log.warning('Recheck OK: «%s»: resume '
                                            'failed: %s', name, exc)
                    else:
                        self.state.mark_piece_checked(h, False)
                        deleted = self.state.purge_unaccepted_results(h)
                        self._c_hashed -= deleted
                        self._c_pending -= deleted
                        fail_count += 1

                        did_redownload = False
                        if self.config.redownload_broken:
                            redl_at = self.state.redownload_at(h)
                            if redl_at == 0:
                                did_redownload = self._start_redownload(h)
                            else:
                                log.info('Recheck FAIL: «%s» (клиент=%s) — '
                                         'broken (перекачка уже '
                                         'запускалась, повторно не стартуем)',
                                         name, comment)
                                self._reconcile_tags(hashes={h})
                        else:
                            log.info('Recheck FAIL: «%s» (клиент=%s) — '
                                     'broken (остаётся остановленным)',
                                     name, comment)
                            self._reconcile_tags(hashes={h})

                        self.broken_log.info(
                            'torrent=%s action=broken reason=recheck_fail '
                            'progress=%.4f pieces=%s/%s name=%r '
                            'client=%r was_running=%s redownload=%s',
                            h, progress, have, num, name, comment,
                            was_running, did_redownload)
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

        if self.config.redownload_broken and not self.config.redownload_immediately:
            for h in self.state.torrents_by_status('broken'):
                redl = self.state.redownload_at(h)
                meta = self.state.load_torrent_piece_meta(h)
                pca = meta[2] if meta else 0.0
                if redl == 0 and pca > 0:
                    self._start_redownload(h)

        return ok_count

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
                log.warning('_c_pending=%d, но в results нет accepted=0; '
                            'сбрасываем счётчик.', self._c_pending)
                self._c_pending = 0
            return True, 'ok'
        payload, selected, body_size = built
        try:
            response = self.api.json('POST', 'torrent-info/hashes',
                                     expected=202, data=payload)
            if (not isinstance(response, dict)
                    or response.get('status') != 'pending'
                    or not response.get('submission_id')):
                raise RequestError('API не подтвердил постановку в очередь.')
        except RequestError as exc:
            msg = str(exc)
            if 'HTTP 413' in msg:
                return self._handle_413(exc, body_size)
            self.errors_log.error('Отправка в API: %s', exc)
            log.warning('API: %s', _short_error_msg(msg))
            return False, 'retry'
        accepted_n = self.state.mark_results_accepted(selected)
        self._c_uploaded += accepted_n
        self._c_pending -= accepted_n
        return True, 'ok'

    def _handle_413(self, exc: RequestError, body_size: int) -> tuple[bool, str]:
        if (self._batch_torrents_limit <= MIN_BATCH_TORRENTS
                and self._batch_files_limit <= MIN_BATCH_FILES):
            msg = (f'HTTP 413 даже при минимальном батче '
                   f'({self._batch_torrents_limit} торрентов / '
                   f'{self._batch_files_limit} файлов, {body_size // 1024} КБ). '
                   f'Проверьте nginx client_max_body_size на сервере. '
                   f'Отправка остановлена до перезапуска.')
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
        log.debug('HTTP 413: батч %d×%d (max %d КБ) → %d×%d (max %d КБ), '
                  'повтор.',
                  old_t, old_f, old_kb,
                  self._batch_torrents_limit, self._batch_files_limit, new_kb)
        log.warning('API: HTTP 413, батч уменьшен до %d×%d',
                    self._batch_torrents_limit, self._batch_files_limit)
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
                    self._refresh_overall()
                    if self.stop.wait(delay):
                        return
        finally:
            self._upload_busy = False
            self._upload_waiting_network = False
            self._refresh_overall(force=True)

    # --- Основной цикл --------------------------------------------------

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
                    log.info('[dry-run] Только хэшировать, не отправлять.')
                if 0 < self.config.client_requests_per_second < 200:
                    log.info('Совет: client_requests_per_second=%g может ограничивать '
                             'скорость. Локальный qBittorrent выдерживает 1000+.',
                             self.config.client_requests_per_second)
                if self.config.parse_concurrency == 0:
                    log.info('parse_concurrency=0: auto = %d потоков на торренты.',
                             PARSE_AUTO_WORKERS)
                self._refresh_overall(force=True)

                while True:
                    try:
                        self.check_stop()

                        older = self.state.reset_broken_to_parsed(
                            self.config.broken_recheck_hours)
                        if older:
                            log.info('Broken (старше %.1fч) → parsed: %d торрентов.',
                                     self.config.broken_recheck_hours, len(older))
                            self._reconcile_tags(hashes=set(older))

                        if self.config.alien_recheck_hours > 0:
                            alien_reset = self.state.reset_alien_to_new(
                                self.config.alien_recheck_hours)
                            if alien_reset:
                                log.info('Alien (старше %.1fч) → new: %d торрентов.',
                                         self.config.alien_recheck_hours,
                                         len(alien_reset))
                                self._reconcile_tags(hashes=set(alien_reset))

                        self._discover()
                        self._sync_db()

                        # У planned-торрентов нет "залипших" меток: при
                        # переходе в planned _reconcile_tags (в _plan_one)
                        # их уже снял. Поэтому в inactive их не включаем —
                        # иначе лишний GET torrents/info по десяткам тысяч.
                        inactive = set(self.state.torrents_by_status(
                            'parsed', 'new', 'waiting', 'alien'))
                        if inactive:
                            self._reconcile_tags(hashes=inactive)
                        reset_list = self._reset_completed_partial()
                        if reset_list:
                            self._reconcile_tags(hashes=set(reset_list))

                        self._parse_torrents()
                        self._plan()
                        self._phase_hash()

                        redownloaded_done = self._check_redownloads()
                        rechecked_ok = self._phase_recheck()
                        if redownloaded_done or rechecked_ok:
                            log.debug('Повторный plan+hash: redownloaded=%d, '
                                      'recheck OK=%d',
                                      redownloaded_done, rechecked_ok)
                            self._plan()
                            self._phase_hash()

                        self._refresh_overall(force=True)
                        log.info('Проход завершён: %d хэшировано, %d отправлено, '
                                 '%d ждут отправки.',
                                 self._c_hashed, self._c_uploaded, self._c_pending)

                        if (not self.config.dry_run and self._c_pending > 0
                                and not self._upload_fatal):
                            self._upload_force = True
                            try:
                                while (self._c_pending > 0
                                       and not self.stop.is_set()
                                       and not self._upload_fatal):
                                    self._refresh_overall()
                                    if self.stop.wait(1):
                                        break
                            finally:
                                self._upload_force = False

                        if self.config.once:
                            if self.config.dry_run:
                                return 0
                            return int(self._c_pending > 0)
                        log.info('Следующий проход через %.0f мин.',
                                 self.config.rescan_minutes)
                        until = time.monotonic() + self.config.rescan_minutes * 60
                    except RequestError as exc:
                        log.warning('Проход отложен: %s', exc)
                        if self.config.once:
                            return 1
                        until = time.monotonic() + 60
                    self._pass_wakeup.clear()
                    while time.monotonic() < until and not self.stop.is_set():
                        self.check_stop()
                        self._refresh_overall()
                        if self._pass_wakeup.wait(min(1, max(0, until - time.monotonic()))):
                            break
        except KeyboardInterrupt:
            self.stop.set()
            raise
        finally:
            self.stop.set()
            upload_thread.join(timeout=5)
            if upload_thread.is_alive():
                log.warning('Поток отправки не завершился за 5с.')
            backup_thread.join(timeout=60)
            if backup_thread.is_alive():
                log.warning('Поток бэкапа не завершился за 60с.')
            tag_thread.join(timeout=5)
            if tag_thread.is_alive():
                log.warning('Поток синхронизации меток не завершился за 5с.')
            for client in self.clients.values():
                try:
                    client.close()
                except Exception:
                    pass

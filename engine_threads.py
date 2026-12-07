"""engine_threads — фоновые потоки Hasher.

BackupThread  — периодический VACUUM INTO в state-backup.sqlite.
UploadThread  — циклическая проверка _should_upload_now / _upload_session.
TagReconcileThread — периодическая синхронизация меток с БД и проверка
                     завершения recheck/перекачки.
"""
from __future__ import annotations

import logging
import os
import shutil
import sqlite3
import threading
import time
from pathlib import Path
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from engine import Hasher


log = logging.getLogger('hashd')


class BackupThread(threading.Thread):
    """Периодический бэкап state.sqlite через VACUUM INTO."""
    def __init__(self, config, state_dir: Path,
                 errors_log: logging.Logger, stop: threading.Event):
        super().__init__(daemon=True, name='backup')
        self.config = config
        self.state_dir = state_dir
        self.errors_log = errors_log
        self.stop = stop

    def run(self) -> None:
        if self.config.backup_interval_minutes <= 0:
            return

        backup_dir = (self.config.backup_dir
                      if self.config.backup_dir
                      else self.state_dir / 'backups')
        backup_file = backup_dir / 'state-backup.sqlite'

        log.info('Бэкап state.sqlite: каждые %g мин → %s',
                 self.config.backup_interval_minutes, backup_file)

        interval = self.config.backup_interval_minutes * 60
        next_at = time.monotonic() + interval

        while not self.stop.is_set():
            wait_for = max(0.0, next_at - time.monotonic())
            if self.stop.wait(wait_for):
                return
            next_at = time.monotonic() + interval
            try:
                self._do_backup(backup_file)
            except Exception as exc:
                self.errors_log.error('Бэкап: %s', exc)

    def _do_backup(self, backup_file: Path) -> None:
        try:
            backup_file.parent.mkdir(parents=True, exist_ok=True)
        except OSError as exc:
            self.errors_log.error('Бэкап: не могу создать каталог %s: %s',
                                  backup_file.parent, exc)
            return

        src_path = self.state_dir / 'state.sqlite'
        try:
            free = shutil.disk_usage(backup_file.parent).free
            db_size = src_path.stat().st_size
            needed = int(db_size * 1.3) + 50 * 1024 * 1024
            if free < needed:
                self.errors_log.warning(
                    'Бэкап пропущен: мало места на %s '
                    '(свободно %.1f ГБ, нужно ~%.1f ГБ)',
                    backup_file.parent, free / 1024**3, needed / 1024**3)
                log.debug('Бэкап: пропущен (нехватка места)')
                return
        except OSError as exc:
            self.errors_log.warning('Бэкап: не могу проверить место: %s', exc)
            return

        tmp_file = backup_file.with_name(backup_file.name + '.tmp')
        started = time.monotonic()
        log.debug('Бэкап: начат, %.1f МБ → %s',
                  db_size / 1024**2, backup_file)

        try:
            if tmp_file.exists():
                tmp_file.unlink()
            source = sqlite3.connect(str(src_path), timeout=60)
            try:
                source.execute(f"VACUUM INTO '{tmp_file}'")
            finally:
                source.close()
            os.replace(tmp_file, backup_file)
            elapsed = time.monotonic() - started
            try:
                final_size = backup_file.stat().st_size
            except OSError:
                final_size = db_size
            log.debug('Бэкап: завершён за %.1fс, %.1f МБ',
                      elapsed, final_size / 1024**2)
        except Exception:
            try:
                if tmp_file.exists():
                    tmp_file.unlink()
            except OSError:
                pass
            log.debug('Бэкап: ошибка (см. errors.log)')
            raise


class UploadThread(threading.Thread):
    """Циклическая проверка hasher._should_upload_now() → _upload_session()."""
    def __init__(self, hasher: 'Hasher', stop: threading.Event):
        super().__init__(daemon=True, name='upload')
        self.hasher = hasher
        self.stop = stop

    def run(self) -> None:
        log.debug('Поток отправки запущен.')
        try:
            while not self.stop.is_set():
                try:
                    if self.hasher._should_upload_now():
                        self.hasher._upload_session()
                except KeyboardInterrupt:
                    return
                except Exception as exc:
                    log.exception('Ошибка в потоке отправки: %s', exc)
                    if self.stop.wait(5):
                        return
                if self.stop.wait(1.0):
                    return
        finally:
            log.debug('Поток отправки завершён.')


class TagReconcileThread(threading.Thread):
    """Периодическая синхронизация меток с qBittorrent и проверка
    завершения recheck/перекачки.

    Что делает каждые `tags_reconcile_minutes`:
      1. `_poll_rechecks` — проверяет завершившиеся recheck в qB.
         Если хотя бы один OK → будит основной цикл (`_pass_wakeup`),
         чтобы SHA256 посчитался сразу, не дожидаясь rescan_minutes.
      2. `_check_redownloads` — проверяет завершившиеся перекачки.
         Если хотя бы одна завершилась → будит основной цикл.
      3. `_reconcile_tags` для активных статусов:
           - `recheck` (pending recheck — метка !broken! + redownloading
             должна «жить» до завершения)
           - `broken` с активной перекачкой (redl>0 и pca=0 — метка
             !broken! + redownloading должна «жить» до 100%)
         `done`/`parsed` в active НЕ попадают: verified/redownloaded
         ставятся явно по событию перехода, снятое пользователем не
         восстанавливается.
    """
    def __init__(self, hasher: 'Hasher', stop: threading.Event):
        super().__init__(daemon=True, name='tags')
        self.hasher = hasher
        self.stop = stop

    def run(self) -> None:
        if not (self.hasher.config.broken_tag
                or self.hasher.config.redownloading_tag_enabled
                or self.hasher.config.verified_tag_enabled
                or self.hasher.config.redownloaded_tag_enabled):
            return

        interval = self.hasher.config.tags_reconcile_minutes * 60
        if interval <= 0:
            return

        log.info('Синхронизация меток (фон): каждые %g мин',
                 self.hasher.config.tags_reconcile_minutes)

        next_at = time.monotonic() + interval
        while not self.stop.is_set():
            wait_for = max(0.0, next_at - time.monotonic())
            if self.stop.wait(wait_for):
                return
            next_at = time.monotonic() + interval
            try:
                # 1. Проверяем завершившиеся recheck (OK/FAIL).
                #    Если есть OK — будим основной цикл, чтобы SHA256
                #    посчитался без ожидания rescan_minutes.
                if self.hasher._poll_rechecks() > 0:
                    self.hasher._pass_wakeup.set()

                # 2. Проверяем завершившиеся перекачки.
                #    Если есть завершённые — тоже будим основной цикл.
                if self.hasher._check_redownloads() > 0:
                    self.hasher._pass_wakeup.set()

                # 3. Обновляем broken/combined у активных статусов:
                #    - recheck (pending recheck)
                #    - broken с активной перекачкой (redl>0, pca=0)
                # Для parsed/done ничего не делаем: verified/redownloaded
                # управляются явно, снятое пользователем не восстанавливаем.
                active = set(self.hasher.state.torrents_by_status('recheck'))
                for h in self.hasher.state.torrents_by_status('broken'):
                    redl = self.hasher.state.redownload_at(h)
                    meta = self.hasher.state.load_torrent_piece_meta(h)
                    if redl > 0 and meta and meta[2] == 0:
                        active.add(h)
                if active:
                    self.hasher._reconcile_tags(hashes=active)
            except Exception as exc:
                log.exception('Ошибка в потоке синхронизации меток: %s', exc)

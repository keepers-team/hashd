"""engine_threads — фоновые потоки Hasher.

BackupThread  — периодический VACUUM INTO в state-backup.sqlite.
UploadThread  — циклическая проверка _should_upload_now / _upload_session.
TagReconcileThread — периодическая синхронизация меток с БД и проверка
                     завершения recheck/перекачки.
"""
from __future__ import annotations

import hashlib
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


def db_fingerprint(db_path: Path) -> str:
    """Отпечаток содержимого базы: хэши и их приём Keepers API, статусы,
    проверки, проблемы, перекачки. Не зависит от служебных полей, которые
    меняются каждый проход (processed_at, очередь)."""
    conn = sqlite3.connect(db_path.resolve().as_uri() + '?mode=ro',
                           uri=True, timeout=60)
    try:
        parts: list = [tuple(conn.execute(
            'SELECT count(*), total(accepted), max(updated) '
            'FROM results').fetchone())]
        cols = {r[1] for r in conn.execute('PRAGMA table_info(torrents)')}
        sums = ['total(piece_checked_at)', 'total(redownload_at)',
                'total(client_id)']
        sums += [f'total({c})' for c in ('verified_at', 'problem_since',
                                          'gave_up', 'tries', 'checked_ok')
                 if c in cols]
        parts.extend(tuple(r) for r in conn.execute(
            f'SELECT status, count(*), {", ".join(sums)} FROM torrents '
            f'GROUP BY status ORDER BY status'))
        parts.extend(tuple(r) for r in conn.execute(
            'SELECT key, value FROM settings ORDER BY key'))
    finally:
        conn.close()
    return hashlib.sha256(repr(parts).encode('utf-8')).hexdigest()


class BackupThread(threading.Thread):
    """Бэкап state.sqlite через VACUUM INTO — раз в interval_minutes и
    только если база изменилась с прошлого бэкапа."""
    START_DELAY = 600.0   # первый бэкап — не раньше 10 мин после старта

    def __init__(self, config, state_dir: Path,
                 errors_log: logging.Logger, stop: threading.Event):
        super().__init__(daemon=True, name='backup')
        self.config = config
        self.state_dir = state_dir
        self.errors_log = errors_log
        self.stop = stop
        self.busy = False     # копия делается прямо сейчас

    def run(self) -> None:
        if self.config.backup_interval_minutes <= 0:
            return

        backup_dir = (self.config.backup_dir
                      if self.config.backup_dir
                      else self.state_dir / 'backups')
        backup_file = backup_dir / 'state-backup.sqlite'

        log.info('Резервная копия базы: Каждые %g мин, если база '
                 'изменилась. Файл: %s',
                 self.config.backup_interval_minutes, backup_file)

        interval = self.config.backup_interval_minutes * 60
        # Интервал считается от прошлого бэкапа (время файла), а не от
        # старта: перезапуски hashd не откладывают бэкап.
        try:
            last = backup_file.stat().st_mtime
        except OSError:
            last = 0.0
        delay = max(self.START_DELAY, last + interval - time.time())
        next_at = time.monotonic() + delay

        while not self.stop.is_set():
            wait_for = max(0.0, next_at - time.monotonic())
            if self.stop.wait(wait_for):
                return
            next_at = time.monotonic() + interval
            self.busy = True
            try:
                self._maybe_backup(backup_file)
            except Exception as exc:
                self.errors_log.error('Резервная копия базы не сделана: %s', exc)
            finally:
                self.busy = False

    def _maybe_backup(self, backup_file: Path) -> None:
        sig_file = backup_file.with_name(backup_file.name + '.fingerprint')
        current = db_fingerprint(self.state_dir / 'state.sqlite')
        try:
            previous = sig_file.read_text(encoding='ascii').strip()
        except OSError:
            previous = ''
        if previous == current and backup_file.exists():
            log.debug('Резервная копия не нужна: База не менялась с прошлой '
                      'копии.')
            return
        if self._do_backup(backup_file):
            try:
                sig_file.write_text(current, encoding='ascii')
            except OSError as exc:
                log.debug('Резервная копия сделана, но отпечаток базы не '
                          'записан: %s', exc)

    def _do_backup(self, backup_file: Path) -> bool:
        """True — бэкап записан."""
        try:
            backup_file.parent.mkdir(parents=True, exist_ok=True)
        except OSError as exc:
            self.errors_log.error('Резервная копия не сделана: Не удалось '
                                  'создать папку %s: %s',
                                  backup_file.parent, exc)
            return False

        src_path = self.state_dir / 'state.sqlite'
        try:
            free = shutil.disk_usage(backup_file.parent).free
            db_size = src_path.stat().st_size
            needed = int(db_size * 1.3) + 50 * 1024 * 1024
            if free < needed:
                self.errors_log.warning(
                    'Резервная копия пропущена: Мало места на %s '
                    '(Свободно %.1f ГБ, нужно около %.1f ГБ).',
                    backup_file.parent, free / 1024**3, needed / 1024**3)
                log.debug('Резервная копия пропущена: Мало места (См. errors.log).')
                return False
        except OSError as exc:
            self.errors_log.warning('Резервная копия не сделана: Не удалось '
                                    'узнать свободное место: %s', exc)
            return False

        tmp_file = backup_file.with_name(backup_file.name + '.tmp')
        started = time.monotonic()
        log.debug('Резервная копия: Начата, база %.1f МБ, файл %s',
                  db_size / 1024**2, backup_file)

        try:
            if tmp_file.exists():
                tmp_file.unlink()
            source = sqlite3.connect(str(src_path), timeout=60)
            try:
                source.execute('VACUUM INTO ?', (str(tmp_file),))
            finally:
                source.close()
            os.replace(tmp_file, backup_file)
            elapsed = time.monotonic() - started
            try:
                final_size = backup_file.stat().st_size
            except OSError:
                final_size = db_size
            log.debug('Резервная копия готова за %.1f с: %.1f МБ',
                      elapsed, final_size / 1024**2)
            return True
        except Exception:
            try:
                if tmp_file.exists():
                    tmp_file.unlink()
            except OSError:
                pass
            log.debug('Резервная копия не сделана (См. errors.log).')
            raise


class UploadThread(threading.Thread):
    """Циклическая проверка hasher._should_upload_now() → _upload_session()."""
    def __init__(self, hasher: 'Hasher', stop: threading.Event):
        super().__init__(daemon=True, name='upload')
        self.hasher = hasher
        self.stop = stop

    def run(self) -> None:
        log.debug('Отправка хэшей в Keepers API: Фоновый поток запущен.')
        try:
            while not self.stop.is_set():
                try:
                    if self.hasher._should_upload_now():
                        self.hasher._upload_session()
                except KeyboardInterrupt:
                    return
                except Exception as exc:
                    log.exception('Сбой при отправке хэшей в Keepers API: %s '
                                  '(Повтор через 5 с)', exc)
                    if self.stop.wait(5):
                        return
                if self.stop.wait(1.0):
                    return
        finally:
            log.debug('Отправка хэшей в Keepers API: Фоновый поток '
                      'остановлен.')


class TagReconcileThread(threading.Thread):
    """Периодическая синхронизация меток с qBittorrent и проверка
    завершения recheck/перекачки.

    Что делает каждые `tags_reconcile_minutes`:
      1. `_poll_rechecks` — проверяет завершившиеся recheck в qB.
         Если хотя бы один OK → будит основной цикл (`_pass_wakeup`),
         чтобы SHA256 посчитался сразу, не дожидаясь rescan_minutes.
      2. `_check_redownloads` — проверяет завершившиеся перекачки.
         Если хотя бы одна завершилась → будит основной цикл.
      3. `_promote_healthy` — Verified раздачам, все хэши которых
         приняты Keepers API после полной проверки (до 1000 за раз;
         больше — ставит основной проход, с полосой на экране).
      4. `_reconcile_tags` для раздач в перепроверке и в перекачке.
      5. Числа на экране — посчитать снова (`_counts_changed`).
    Все они читают только короткий список (State._ATTENTION).
    """
    def __init__(self, hasher: 'Hasher', stop: threading.Event):
        super().__init__(daemon=True, name='tags')
        self.hasher = hasher
        self.stop = stop

    def run(self) -> None:
        interval = self.hasher.config.tags_reconcile_minutes * 60
        if interval <= 0:
            return

        log.info('Перепроверки, перекачки и метки проверяются в фоне '
                 'каждые %g мин.',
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

                # 3. Раздачи, все хэши которых приняты Keepers API после
                #    полной проверки, получают Verified.
                self.hasher._promote_healthy(background=True)

                # 4. Метки раздач в перепроверке и в перекачке.
                active = set(self.hasher.state.torrents_by_status('recheck'))
                active.update(r['info_hash'] for r in
                              self.hasher.state.torrents_with_redownload())
                if active:
                    self.hasher._reconcile_tags(hashes=active)
            except Exception as exc:
                log.exception('Сбой фоновой проверки перепроверок, перекачек и '
                              'меток: %s', exc)
            # 5. И после сбоя: часть уже могла измениться.
            self.hasher._counts_changed.set()

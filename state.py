"""SQLite-состояние и ProcessLock."""
from __future__ import annotations

import json
import logging
import os
from pathlib import Path
import sqlite3
import threading
import time
from typing import Any, Callable
import zlib


log = logging.getLogger('hashd')


class ProcessLock:
    def __init__(self, path: Path):
        self.path, self.file = path, None

    def __enter__(self):
        self.path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
        self.file = self.path.open('a+b')
        try:
            if os.name == 'nt':
                import msvcrt
                if self.path.stat().st_size == 0:
                    self.file.write(b'\0')
                    self.file.flush()
                self.file.seek(0)
                msvcrt.locking(self.file.fileno(), msvcrt.LK_NBLCK, 1)
            else:
                import fcntl
                fcntl.flock(self.file, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError:
            self.file.close()
            raise ValueError('Папку базы (state_dir) уже использует другой запущенный hashd.') from None
        return self

    def __exit__(self, *args):
        self.file.close()


class State:
    def __init__(self, directory: Path, identity: str,
                 on_upgrade: Callable[[list[str]], None] | None = None):
        """on_upgrade(версии) вызывается до разового обновления базы (на
        большой базе — минуты), чтобы экран и hashd.log не молчали."""
        directory.mkdir(parents=True, exist_ok=True, mode=0o700)
        self.directory = directory
        self._local = threading.local()
        self.db = sqlite3.connect(directory / 'state.sqlite',
                                  check_same_thread=False)
        self.db.row_factory = sqlite3.Row
        self._lock = threading.RLock()
        upgrades = self._pending_upgrades()
        if upgrades and on_upgrade is not None:
            on_upgrade(upgrades)

        try:
            self.db.execute('SELECT piece_checked_at, piece_length, pieces_blob, '
                            'client_id, redownload_at FROM torrents LIMIT 1')
            self.db.execute('SELECT ord, is_pad FROM queue LIMIT 1')
        except sqlite3.OperationalError as exc:
            has_tables = self.db.execute(
                "SELECT name FROM sqlite_master WHERE type='table' "
                "AND name IN ('torrents','queue')").fetchall()
            if has_tables:
                try:
                    with self.db:
                        for col, ddl in (
                            ('piece_length',
                             'ALTER TABLE torrents ADD COLUMN piece_length INTEGER NOT NULL DEFAULT 0'),
                            ('pieces_blob',
                             'ALTER TABLE torrents ADD COLUMN pieces_blob BLOB'),
                            ('piece_checked_at',
                             'ALTER TABLE torrents ADD COLUMN piece_checked_at REAL NOT NULL DEFAULT 0'),
                            ('client_id',
                             'ALTER TABLE torrents ADD COLUMN client_id INTEGER NOT NULL DEFAULT 0'),
                            ('redownload_at',
                             'ALTER TABLE torrents ADD COLUMN redownload_at REAL NOT NULL DEFAULT 0'),
                            ('ord',
                             'ALTER TABLE queue ADD COLUMN ord INTEGER NOT NULL DEFAULT 0'),
                            ('is_pad',
                             'ALTER TABLE queue ADD COLUMN is_pad INTEGER NOT NULL DEFAULT 0'),
                        ):
                            try:
                                self.db.execute(ddl)
                            except sqlite3.OperationalError:
                                pass
                except sqlite3.OperationalError:
                    self.db.close()
                    raise ValueError(
                        'База state.sqlite слишком старая: Удалите её из '
                        'state_dir и запустите hashd снова (Хэши будут '
                        'посчитаны и отправлены заново).') from exc

        self.db.executescript('''
            PRAGMA journal_mode=WAL;
            PRAGMA synchronous=NORMAL;
            PRAGMA busy_timeout=5000;
            PRAGMA temp_store=MEMORY;

            CREATE TABLE IF NOT EXISTS settings (
                key TEXT PRIMARY KEY,
                value TEXT NOT NULL);

            CREATE TABLE IF NOT EXISTS results (
                info_hash TEXT NOT NULL,
                path TEXT NOT NULL,
                size INTEGER NOT NULL,
                sha256 TEXT NOT NULL,
                accepted INTEGER NOT NULL DEFAULT 0,
                updated REAL NOT NULL DEFAULT 0,
                PRIMARY KEY(info_hash, path));
            CREATE INDEX IF NOT EXISTS results_pending
                ON results(accepted, info_hash, path);

            CREATE TABLE IF NOT EXISTS torrents (
                info_hash TEXT PRIMARY KEY,
                status TEXT NOT NULL,
                client_id INTEGER NOT NULL DEFAULT 0,
                total_files INTEGER NOT NULL DEFAULT 0,
                files_json BLOB,
                encoding_used TEXT,
                piece_length INTEGER NOT NULL DEFAULT 0,
                pieces_blob BLOB,
                piece_checked_at REAL NOT NULL DEFAULT 0,
                redownload_at REAL NOT NULL DEFAULT 0,
                processed_at REAL NOT NULL DEFAULT 0);
            CREATE INDEX IF NOT EXISTS torrents_status ON torrents(status);
            CREATE INDEX IF NOT EXISTS torrents_client ON torrents(client_id);
            CREATE INDEX IF NOT EXISTS torrents_redownload
                ON torrents(status, redownload_at);

            CREATE TABLE IF NOT EXISTS names (
                info_hash TEXT PRIMARY KEY,
                name TEXT NOT NULL) WITHOUT ROWID;

            CREATE TABLE IF NOT EXISTS queue (
                info_hash TEXT NOT NULL,
                api_path TEXT NOT NULL,
                size INTEGER NOT NULL,
                absolute_path TEXT NOT NULL,
                device TEXT NOT NULL,
                ord INTEGER NOT NULL DEFAULT 0,
                is_pad INTEGER NOT NULL DEFAULT 0,
                status TEXT NOT NULL DEFAULT 'pending',
                error TEXT,
                updated REAL NOT NULL,
                PRIMARY KEY(info_hash, api_path));
            CREATE INDEX IF NOT EXISTS queue_status ON queue(status);
            CREATE INDEX IF NOT EXISTS queue_device ON queue(device, status, info_hash);
            CREATE INDEX IF NOT EXISTS queue_stats
                ON queue(status, is_pad, device, size);
        ''')

        existing = self.db.execute(
            "SELECT value FROM settings WHERE key='identity'").fetchone()
        if existing and existing[0] != identity:
            self.db.close()
            raise ValueError('База в state_dir от другого пользователя или '
                             'другого адреса Keepers API: Укажите другой '
                             'state_dir.')
        with self.db:
            self.db.execute("INSERT OR IGNORE INTO settings VALUES ('identity',?)", (identity,))
        self.migrated_v172 = self._migrate_v172()
        self.upgraded_v173 = self._migrate_v173()
        self._create_attention()

    @staticmethod
    def has_any_flag(directory: Path, keys: tuple[str, ...]) -> bool | None:
        """Есть ли в базе (без блокировки, только чтение) хоть одна из
        отметок keys. False — базы нет или отметок нет; None — базу не
        удалось прочитать."""
        path = directory / 'state.sqlite'
        if not path.exists():
            return False
        try:
            conn = sqlite3.connect(path.resolve().as_uri() + '?mode=ro',
                                   uri=True, timeout=30)
        except sqlite3.Error:
            return None
        try:
            ph = ','.join('?' * len(keys))
            return conn.execute(f'SELECT 1 FROM settings WHERE key IN ({ph})',
                                keys).fetchone() is not None
        except sqlite3.Error as exc:
            # Нет таблицы settings — база из самых старых версий.
            return False if 'no such table' in str(exc) else None
        finally:
            conn.close()

    def _pending_upgrades(self) -> list[str]:
        """Какие разовые обновления базы сделает этот запуск: версии hashd,
        для которых они нужны (['v1.7.2', 'v1.7.3']). Пусто — база новая или
        уже обновлена. Только чтение."""
        db = self.db
        if not db.execute("SELECT 1 FROM sqlite_master WHERE type='table' "
                          "AND name='torrents'").fetchone():
            return []
        cols = {r[1] for r in db.execute('PRAGMA table_info(torrents)')}
        versions: list[str] = []
        if not {'piece_checked_at', 'piece_length', 'pieces_blob',
                'client_id', 'redownload_at'} <= cols:
            versions.append('v1.7.1')
        if any(c not in cols for c, _ddl in self._V172_COLUMNS):
            versions.append('v1.7.2')
        try:
            flagged = db.execute('SELECT 1 FROM settings WHERE key=?',
                                 (self.V173_CHECKED_OK_KEY,)).fetchone()
        except sqlite3.OperationalError:
            flagged = None
        index = db.execute("SELECT 1 FROM sqlite_master WHERE type='index' "
                           "AND name='torrents_gone'").fetchone()
        if (any(c not in cols for c, _ddl in self._V173_COLUMNS)
                or not flagged or not index):
            versions.append('v1.7.3')
        if not db.execute("SELECT 1 FROM sqlite_master WHERE type='index' "
                          "AND name='torrents_attention'").fetchone():
            versions.append('v1.7.7')
        return versions

    # Колонки v1.7.2: учёт проблем, попыток, Verified и перекачки.
    #   problem        — причина проблемы ('' — нет), см. PROBLEM_TEXT
    #   problem_since  — с какого времени проблема
    #   tries          — сколько раз перепроверяли / перекачивали
    #   gave_up        — 1: hashd попробовал всё, остаётся только !broken!
    #   snapshot       — состояние раздачи в qBittorrent при gave_up
    #                    (пробовать снова, когда оно изменится)
    #   checked_ok     — 1: полная проверка hashd или перепроверка
    #                    qBittorrent прошла для этих данных
    #   verified_at    — когда поставлена метка Verified (0 — не ставилась
    #                    в этот «здоровый» период)
    #   stall_mark / stall_run / stall_seen — перекачка: последний
    #                    прогресс, секунды работы без движения, когда видели
    #   redl_stop      — 1: раздача была остановлена до перекачки,
    #                    остановить её снова после 100%
    _V172_COLUMNS = (
        ('problem', "TEXT NOT NULL DEFAULT ''"),
        ('problem_since', 'REAL NOT NULL DEFAULT 0'),
        ('tries', 'INTEGER NOT NULL DEFAULT 0'),
        ('gave_up', 'INTEGER NOT NULL DEFAULT 0'),
        ('snapshot', "TEXT NOT NULL DEFAULT ''"),
        ('checked_ok', 'INTEGER NOT NULL DEFAULT 0'),
        ('verified_at', 'REAL NOT NULL DEFAULT 0'),
        ('stall_mark', 'REAL NOT NULL DEFAULT -1'),
        ('stall_run', 'REAL NOT NULL DEFAULT 0'),
        ('stall_seen', 'REAL NOT NULL DEFAULT 0'),
        ('redl_stop', 'INTEGER NOT NULL DEFAULT 0'),
        # Перекачка идёт (redownload_at — только когда была, история).
        ('redl_active', 'INTEGER NOT NULL DEFAULT 0'),
    )

    def _migrate_v172(self) -> bool:
        """Добавить колонки v1.7.2. True — база перешла на v1.7.2 сейчас
        (первый запуск новой версии на этой базе)."""
        cols = {r[1] for r in self.db.execute('PRAGMA table_info(torrents)')}
        missing = [(c, ddl) for c, ddl in self._V172_COLUMNS if c not in cols]
        if not missing:
            return False
        fresh = not self.db.execute('SELECT 1 FROM torrents LIMIT 1').fetchone()
        with self._lock:
            with self.db:
                for col, ddl in missing:
                    self.db.execute(
                        f'ALTER TABLE torrents ADD COLUMN {col} {ddl}')
                # Данные v1.7.1: проверенные куски → checked_ok; битые и
                # ждущие перепроверки — проблемы с прежней даты.
                self.db.execute(
                    "UPDATE torrents SET checked_ok=1 "
                    "WHERE status='done' AND piece_checked_at>0")
                self.db.execute(
                    "UPDATE torrents SET problem='redownload', "
                    "problem_since=processed_at, redl_active=1 "
                    "WHERE status='broken' AND redownload_at>0 "
                    "AND piece_checked_at=0")
                # Перекачка v1.7.1 дошла до 100%, полной проверки ещё
                # не было: этап Redownloaded.
                self.db.execute(
                    "UPDATE torrents SET problem='redownloaded', "
                    "problem_since=processed_at "
                    "WHERE status='parsed' AND redownload_at>0 "
                    "AND piece_checked_at=0")
                self.db.execute(
                    "UPDATE torrents SET problem='broken', "
                    "problem_since=processed_at "
                    "WHERE status='broken' AND problem=''")
                self.db.execute(
                    "UPDATE torrents SET problem='recheck', "
                    "problem_since=processed_at WHERE status='recheck'")
        return not fresh

    # Колонки v1.7.3:
    #   gone_at   — когда раздачи не стало ни в одном клиенте (0 — она есть).
    #               Запись с хэшами хранится GONE_KEEP_DAYS дней: вернётся
    #               раздача — хэши на месте, файлы читать заново не нужно.
    #   save_path — папка раздачи в qBittorrent при последней проверке
    #               (сменилась — файлы проверяются на месте).
    _V173_COLUMNS = (
        ('gone_at', 'REAL NOT NULL DEFAULT 0'),
        ('save_path', "TEXT NOT NULL DEFAULT ''"),
    )
    # Шаги перехода на v1.7.3. Каждый делается один раз и отмечается
    # своей меткой в settings: база, переведённая на v1.7.2 частично
    # (например, промежуточной сборкой), тоже доводится до конца.
    V173_CHECKED_OK_KEY = 'v173_checked_ok'

    def _migrate_v173(self) -> dict[str, int]:
        """Колонки v1.7.3 и разовые шаги. Возвращает, что сделано."""
        done: dict[str, int] = {}
        cols = {r[1] for r in self.db.execute('PRAGMA table_info(torrents)')}
        with self._lock:
            with self.db:
                for col, ddl in self._V173_COLUMNS:
                    if col not in cols:
                        self.db.execute(
                            f'ALTER TABLE torrents ADD COLUMN {col} {ddl}')
                self.db.execute('CREATE INDEX IF NOT EXISTS torrents_gone '
                                'ON torrents(gone_at)')
                if not self.flag(self.V173_CHECKED_OK_KEY):
                    # Проверенные по кускам раздачи — «проверка прошла»:
                    # без этого Verified им не ставится.
                    done['checked_ok'] = self.db.execute(
                        "UPDATE torrents SET checked_ok=1 "
                        "WHERE status='done' AND piece_checked_at>0 "
                        "AND checked_ok=0").rowcount
                    self.db.execute(
                        'INSERT OR REPLACE INTO settings VALUES (?, ?)',
                        (self.V173_CHECKED_OK_KEY, str(int(time.time()))))
        return done

    # Короткий список: раздачи, за которыми hashd следит между проходами, —
    # с проблемой, в перепроверке, в перекачке или проверенные, но ещё без
    # Verified. Его ведёт сама база (индекс только по этим записям): раздача
    # попадает в список и уходит из него вместе со сменой своего состояния.
    # Без него каждый такой запрос читал записи всех раздач.
    #
    # SQLite берёт индекс, только если его условие стоит в запросе слово в
    # слово, поэтому запросы пишутся через FROM_ATTENTION. INDEXED BY: не
    # подошёл — ошибка сразу, а не чтение всей базы. Колонки индекса — всё, по
    # чему раздачи отбираются и считаются.
    _ATTENTION = ("gone_at=0 AND (status IN ('recheck','broken') "
                  "OR redl_active=1 OR problem!='' "
                  "OR (status='done' AND checked_ok=1 AND verified_at=0))")
    _FROM_ATTENTION = (f'FROM torrents INDEXED BY torrents_attention '
                       f'WHERE {_ATTENTION} ')

    def _create_attention(self) -> None:
        """Короткий список (v1.7.7). На большой базе — один раз прочитать
        записи всех раздач."""
        with self._lock:
            with self.db:
                self.db.execute(
                    'CREATE INDEX IF NOT EXISTS torrents_attention '
                    'ON torrents(status, redl_active, problem, gave_up, '
                    'checked_ok, verified_at, gone_at, stall_run) '
                    f'WHERE {self._ATTENTION}')

    def remap_clients(self, mapping: dict[int, int]) -> int:
        """Номера клиентов в базе → новые (переход на id WebTLO). Номера
        могут пересекаться (45 → 47, 47 → 49), поэтому через отрицательные."""
        pairs = [(old, new) for old, new in mapping.items() if old != new]
        if not pairs:
            return 0
        n = 0
        with self._lock:
            with self.db:
                for old, new in pairs:
                    n += self.db.execute(
                        'UPDATE torrents SET client_id=? WHERE client_id=?',
                        (-new, old)).rowcount
                self.db.execute(
                    'UPDATE torrents SET client_id=-client_id '
                    'WHERE client_id<0')
        return n

    def _read_conn(self) -> sqlite3.Connection:
        conn = getattr(self._local, 'conn', None)
        if conn is None:
            conn = sqlite3.connect(
                self.directory / 'state.sqlite',
                check_same_thread=False,
                timeout=30,
            )
            conn.row_factory = sqlite3.Row
            try:
                conn.execute('PRAGMA query_only=ON')
            except sqlite3.Error:
                pass
            conn.execute('PRAGMA busy_timeout=5000')
            self._local.conn = conn
        return conn

    def close(self) -> None:
        try:
            self.db.close()
        except Exception:
            pass
        conn = getattr(self._local, 'conn', None)
        if conn is not None:
            try:
                conn.close()
            except Exception:
                pass

    # --- Чтение ---

    def counts(self) -> tuple[int, int, int]:
        row = self._read_conn().execute(
            'SELECT count(*),coalesce(sum(accepted),0) FROM results').fetchone()
        return row[0], row[1], row[0] - row[1]

    def pending(self) -> int:
        return self._read_conn().execute(
            'SELECT count(*) FROM results WHERE accepted=0').fetchone()[0]

    def broken_split(self) -> tuple[int, int, float]:
        """Для экрана: (проблемные без идущей перекачки, идущие
        перекачки, самое долгое «без движения» среди перекачек, секунды)."""
        row = self._read_conn().execute(
            "SELECT count(*), "
            "  coalesce(sum(redl_active=1 AND gave_up=0), 0), "
            "  coalesce(max(CASE WHEN redl_active=1 AND gave_up=0 "
            "                    THEN stall_run END), 0) "
            f"{self._FROM_ATTENTION} AND status='broken'").fetchone()
        return row[0] - row[1], row[1], float(row[2] or 0)

    def recheck_count(self) -> int:
        return self._read_conn().execute(
            f"SELECT count(*) {self._FROM_ATTENTION} "
            "AND status='recheck'").fetchone()[0]

    def torrent_status(self, info_hash: str) -> str:
        row = self._read_conn().execute(
            'SELECT status FROM torrents WHERE info_hash=?',
            (info_hash,)).fetchone()
        return (row[0] if row and row[0] else '') or ''

    def redownload_at(self, info_hash: str) -> float:
        row = self._read_conn().execute(
            'SELECT redownload_at FROM torrents WHERE info_hash=?',
            (info_hash,)).fetchone()
        if not row:
            return 0.0
        try:
            return float(row[0]) if row[0] else 0.0
        except (TypeError, ValueError):
            return 0.0

    def torrents_by_status(self, *statuses: str) -> list[str]:
        if not statuses:
            return []
        ph = ','.join('?' * len(statuses))
        return [r[0] for r in self._read_conn().execute(
            f'SELECT info_hash FROM torrents WHERE status IN ({ph})',
            statuses).fetchall()]

    def torrents_with_redownload(self) -> list[sqlite3.Row]:
        """Идущие перекачки (и брошенные из-за redownload_stall_days без
        движения: за ними тоже следим — сдвинулись, докачались или срок
        увеличен)."""
        return self._read_conn().execute(
            "SELECT info_hash, client_id, problem, stall_mark, stall_run, "
            f"stall_seen, gave_up, redl_stop {self._FROM_ATTENTION} "
            "AND redl_active=1").fetchall()

    def load_torrent_files(self, info_hash: str) -> dict[str, dict[str, Any]] | None:
        row = self._read_conn().execute(
            'SELECT files_json FROM torrents WHERE info_hash=?',
            (info_hash,)).fetchone()
        if not row or not row[0]:
            return None
        try:
            return json.loads(zlib.decompress(row[0]))
        except (ValueError, zlib.error):
            return None

    def load_torrent_encoding(self, info_hash: str) -> str:
        row = self._read_conn().execute(
            'SELECT encoding_used FROM torrents WHERE info_hash=?',
            (info_hash,)).fetchone()
        return (row[0] if row and row[0] else '') or ''

    def load_torrent_piece_meta(self, info_hash: str
                                ) -> tuple[int, bytes, float] | None:
        row = self._read_conn().execute(
            'SELECT piece_length, pieces_blob, piece_checked_at '
            'FROM torrents WHERE info_hash=?', (info_hash,)).fetchone()
        if not row:
            return None
        return row['piece_length'], row['pieces_blob'], row['piece_checked_at']

    def all_torrents_client_map(self) -> dict[str, int]:
        rows = self._read_conn().execute(
            'SELECT info_hash, COALESCE(client_id, 0) FROM torrents').fetchall()
        return {r[0]: r[1] for r in rows}

    def gone_map(self) -> dict[str, float]:
        """Раздачи, которых нет ни в одном клиенте: хэш → когда ушла."""
        return {r[0]: r[1] for r in self._read_conn().execute(
            'SELECT info_hash, gone_at FROM torrents WHERE gone_at>0')}

    def mark_gone(self, info_hash: str) -> None:
        """Раздачи нет ни в одном клиенте: запись и хэши остаются,
        очередь хэширования раздачи снимается."""
        with self._lock:
            with self.db:
                self.db.execute('DELETE FROM queue WHERE info_hash=?',
                                (info_hash,))
                self.db.execute(
                    "UPDATE torrents SET gone_at=?, "
                    "status=CASE WHEN status='planned' THEN 'parsed' "
                    "            ELSE status END "
                    "WHERE info_hash=? AND gone_at=0",
                    (time.time(), info_hash))

    def unmark_gone(self, hashes: list[str]) -> None:
        if not hashes:
            return
        with self._lock:
            with self.db:
                self.db.executemany(
                    'UPDATE torrents SET gone_at=0 WHERE info_hash=?',
                    [(h,) for h in hashes])

    def names(self) -> dict[str, str]:
        """Имена раздач, как в qBittorrent: хэш → имя."""
        return dict(self._read_conn().execute(
            'SELECT info_hash, name FROM names').fetchall())

    def name_of(self, info_hash: str) -> str:
        """Имя раздачи; '' — неизвестно (она пропала из клиентов раньше,
        чем hashd начал хранить имена)."""
        row = self._read_conn().execute(
            'SELECT name FROM names WHERE info_hash=?',
            (info_hash,)).fetchone()
        return row[0] if row else ''

    def set_names(self, items: list[tuple[str, str]]) -> None:
        if not items:
            return
        with self._lock:
            with self.db:
                self.db.executemany(
                    'INSERT OR REPLACE INTO names VALUES (?, ?)', items)

    def set_save_paths(self, items: list[tuple[str, str]]) -> None:
        if not items:
            return
        with self._lock:
            with self.db:
                self.db.executemany(
                    'UPDATE torrents SET save_path=? WHERE info_hash=?',
                    [(p, h) for h, p in items])

    def queue_stats_by_device(self) -> dict[str, dict[str, int]]:
        rows = self._read_conn().execute(
            "SELECT device, count(*), coalesce(sum(size),0) FROM queue "
            "WHERE status='pending' AND is_pad=0 GROUP BY device").fetchall()
        return {r[0]: {'count': r[1], 'bytes': r[2]} for r in rows}

    def queue_count(self, info_hash: str | None = None) -> int:
        conn = self._read_conn()
        if info_hash is None:
            return conn.execute(
                "SELECT count(*) FROM queue WHERE status='pending'").fetchone()[0]
        return conn.execute(
            "SELECT count(*) FROM queue WHERE status='pending' AND info_hash=?",
            (info_hash,)).fetchone()[0]

    def results_count(self, info_hash: str) -> int:
        return self._read_conn().execute(
            'SELECT count(*) FROM results WHERE info_hash=?',
            (info_hash,)).fetchone()[0]

    def known_paths(self, info_hash: str) -> set[str]:
        return {r[0] for r in self._read_conn().execute(
            'SELECT path FROM results WHERE info_hash=?',
            (info_hash,)).fetchall()}

    def queue_stream_torrents(
        self, device: str, batch_size: int,
        after: str | None = None,
    ) -> tuple[list[tuple[str, int, float, list[sqlite3.Row]]], str | None]:
        conn = self._read_conn()
        try:
            conn.execute('BEGIN')
            try:
                if after is None:
                    hashes = [r[0] for r in conn.execute(
                        "SELECT DISTINCT info_hash FROM queue "
                        "WHERE device=? AND status='pending' "
                        "ORDER BY info_hash LIMIT ?",
                        (device, batch_size)).fetchall()]
                else:
                    hashes = [r[0] for r in conn.execute(
                        "SELECT DISTINCT info_hash FROM queue "
                        "WHERE device=? AND status='pending' AND info_hash > ? "
                        "ORDER BY info_hash LIMIT ?",
                        (device, after, batch_size)).fetchall()]
                if not hashes:
                    return [], None
                ph = ','.join('?' * len(hashes))
                files = conn.execute(
                    f"SELECT info_hash, api_path, size, absolute_path, ord, is_pad "
                    f"FROM queue WHERE info_hash IN ({ph}) AND status='pending' "
                    f"ORDER BY info_hash, ord",
                    hashes).fetchall()
                metas = {}
                for row in conn.execute(
                    f"SELECT info_hash, piece_length, piece_checked_at "
                    f"FROM torrents WHERE info_hash IN ({ph})", hashes):
                    metas[row['info_hash']] = (row['piece_length'],
                                               row['piece_checked_at'])
            finally:
                try:
                    conn.execute('COMMIT')
                except sqlite3.Error:
                    pass
        finally:
            pass
        by_hash: dict[str, list[sqlite3.Row]] = {}
        for row in files:
            by_hash.setdefault(row['info_hash'], []).append(row)
        result: list[tuple[str, int, float, list[sqlite3.Row]]] = []
        for h in hashes:
            pl, pca = metas.get(h, (0, 0.0))
            rows = by_hash.get(h, [])
            if rows:
                result.append((h, pl, pca, rows))
        return result, hashes[-1] if hashes else None

    def results_pending_batch(self, torrent_limit: int,
                              file_limit: int) -> list[sqlite3.Row]:
        conn = self._read_conn()
        try:
            conn.execute('BEGIN')
            try:
                hashes = [r[0] for r in conn.execute(
                    'SELECT DISTINCT info_hash FROM results WHERE accepted=0 '
                    'ORDER BY info_hash LIMIT ?', (torrent_limit,)).fetchall()]
                if not hashes:
                    return []
                ph = ','.join('?' * len(hashes))
                return conn.execute(
                    f'SELECT info_hash, path, sha256 FROM results '
                    f'WHERE accepted=0 AND info_hash IN ({ph}) '
                    'ORDER BY info_hash, path LIMIT ?',
                    hashes + [file_limit]).fetchall()
            finally:
                try:
                    conn.execute('COMMIT')
                except sqlite3.Error:
                    pass
        finally:
            pass

    # --- Запись ---

    def set_torrent_status(self, info_hash: str, status: str) -> None:
        with self._lock:
            with self.db:
                self.db.execute(
                    'UPDATE torrents SET status=?, processed_at=? WHERE info_hash=?',
                    (status, time.time(), info_hash))

    def save_torrent_parsed(self, info_hash: str,
                            files_map: dict[str, dict[str, Any]],
                            piece_length: int,
                            pieces: bytes,
                            encoding_used: str) -> None:
        files_data = zlib.compress(
            json.dumps(files_map, ensure_ascii=False).encode('utf-8'))
        with self._lock:
            with self.db:
                self.db.execute(
                    'UPDATE torrents SET status=?, total_files=?, files_json=?, '
                    'encoding_used=?, piece_length=?, pieces_blob=?, '
                    'piece_checked_at=0, checked_ok=0, processed_at=? '
                    'WHERE info_hash=?',
                    ('parsed', len(files_map), files_data, encoding_used,
                     piece_length, pieces, time.time(), info_hash))

    def mark_piece_checked(self, info_hash: str, ok: bool,
                           problem: str = '') -> None:
        """ok — полная проверка hashd прошла (done, checked_ok=1);
        иначе — broken с причиной problem."""
        now = time.time()
        with self._lock:
            with self.db:
                if ok:
                    self.db.execute(
                        "UPDATE torrents SET piece_checked_at=?, "
                        "status='done', checked_ok=1, redl_active=0, "
                        "processed_at=? "
                        "WHERE info_hash=?", (now, now, info_hash))
                else:
                    self.db.execute(
                        "UPDATE torrents SET piece_checked_at=?, "
                        "status='broken', checked_ok=0, redl_active=0, "
                        "processed_at=? "
                        "WHERE info_hash=?", (now, now, info_hash))
                    self._set_problem_locked(info_hash, problem or 'broken')

    def _set_problem_locked(self, info_hash: str, problem: str) -> None:
        """Проблема: причина, начало (если раньше её не было), Verified
        больше не стоит. Вызывать внутри транзакции под self._lock."""
        self.db.execute(
            "UPDATE torrents SET problem=?, verified_at=0, "
            "problem_since=CASE WHEN problem='' OR problem_since=0 "
            "  THEN ? ELSE problem_since END "
            "WHERE info_hash=?", (problem, time.time(), info_hash))

    def set_problem(self, info_hash: str, problem: str, *,
                    gave_up: bool | None = None,
                    snapshot: str | None = None) -> None:
        with self._lock:
            with self.db:
                self._set_problem_locked(info_hash, problem)
                if gave_up is not None:
                    self.db.execute(
                        'UPDATE torrents SET gave_up=? WHERE info_hash=?',
                        (int(gave_up), info_hash))
                if snapshot is not None:
                    self.db.execute(
                        'UPDATE torrents SET snapshot=? WHERE info_hash=?',
                        (snapshot, info_hash))

    def give_up(self, info_hash: str, snapshot: str,
                problem: str | None = None) -> None:
        """hashd попробовал всё: остаётся только !broken!."""
        with self._lock:
            with self.db:
                if problem:
                    self._set_problem_locked(info_hash, problem)
                self.db.execute(
                    'UPDATE torrents SET gave_up=1, snapshot=? '
                    'WHERE info_hash=?', (snapshot, info_hash))

    def clear_problem(self, info_hash: str) -> None:
        with self._lock:
            with self.db:
                self.db.execute(
                    "UPDATE torrents SET problem='', problem_since=0, tries=0, "
                    "gave_up=0, snapshot='' WHERE info_hash=?", (info_hash,))

    def add_try(self, info_hash: str) -> None:
        with self._lock:
            with self.db:
                self.db.execute(
                    'UPDATE torrents SET tries=tries+1 WHERE info_hash=?',
                    (info_hash,))

    def promote_many(self, items: list[tuple[str, bool]]) -> list[str]:
        """Раздачи здоровы: Verified (verified=True) и проблема снята —
        только у тех, что всё ещё проверены и без нового шага (основной
        проход мог за это время найти новую проблему). Одна транзакция;
        возвращает прошедшие."""
        done: list[str] = []
        now = time.time()
        with self._lock:
            with self.db:
                for h, verified in items:
                    cur = self.db.execute(
                        "UPDATE torrents SET "
                        "verified_at=CASE WHEN ? THEN ? ELSE verified_at END, "
                        "problem='', problem_since=0, tries=0, gave_up=0, "
                        "snapshot='' WHERE info_hash=? AND status='done' "
                        "AND checked_ok=1 AND redl_active=0",
                        (int(verified), now, h))
                    if cur.rowcount > 0:
                        done.append(h)
        return done

    def end_redownload(self, info_hash: str) -> None:
        """Перекачка закончилась без 100% (раздача ушла в ошибку)."""
        with self._lock:
            with self.db:
                self.db.execute(
                    'UPDATE torrents SET redl_active=0 WHERE info_hash=?',
                    (info_hash,))

    def record(self, info_hash: str) -> sqlite3.Row | None:
        """Запись торрента без больших полей (files_json, pieces_blob)."""
        return self._read_conn().execute(
            'SELECT info_hash, status, client_id, piece_checked_at, '
            'redownload_at, processed_at, problem, problem_since, tries, '
            'gave_up, snapshot, checked_ok, verified_at, stall_mark, '
            'stall_run, stall_seen, redl_stop, redl_active, gone_at, save_path FROM torrents '
            'WHERE info_hash=?', (info_hash,)).fetchone()

    def records(self, hashes: list[str] | set[str]
                ) -> dict[str, sqlite3.Row]:
        result: dict[str, sqlite3.Row] = {}
        items = list(hashes)
        conn = self._read_conn()
        for i in range(0, len(items), 500):
            chunk = items[i:i + 500]
            ph = ','.join('?' * len(chunk))
            for r in conn.execute(
                    'SELECT info_hash, status, client_id, piece_checked_at, '
                    'redownload_at, processed_at, problem, problem_since, '
                    'tries, gave_up, snapshot, checked_ok, verified_at, '
                    'stall_mark, stall_run, stall_seen, redl_stop, redl_active, '
                    'gone_at, save_path '
                    f'FROM torrents WHERE info_hash IN ({ph})', chunk):
                result[r['info_hash']] = r
        return result

    def all_records(self) -> list[sqlite3.Row]:
        return self._read_conn().execute(
            'SELECT info_hash, status, client_id, piece_checked_at, '
            'redownload_at, processed_at, problem, problem_since, tries, '
            'gave_up, snapshot, checked_ok, verified_at, stall_mark, '
            'stall_run, stall_seen, redl_stop, redl_active, gone_at, save_path FROM torrents').fetchall()

    def problem_records(self) -> list[sqlite3.Row]:
        return self._read_conn().execute(
            "SELECT info_hash, status, client_id, piece_checked_at, "
            "redownload_at, processed_at, problem, problem_since, tries, "
            "gave_up, snapshot, checked_ok, verified_at, stall_mark, "
            f"stall_run, stall_seen, redl_stop, redl_active, gone_at, save_path {self._FROM_ATTENTION} "
            "  AND (problem!='' OR status IN ('recheck','broken')) "
            "ORDER BY problem_since, info_hash").fetchall()

    def healthy_candidates(self) -> list[sqlite3.Row]:
        """Полностью проверенные раздачи, все хэши которых приняты Keepers
        API, но ещё без Verified (или с ещё не снятой проблемой)."""
        return self._read_conn().execute(
            "SELECT info_hash, redownload_at, problem, verified_at "
            f"{self._FROM_ATTENTION} "
            "  AND status='done' AND checked_ok=1 "
            "  AND (verified_at=0 OR problem!='') "
            "  AND EXISTS (SELECT 1 FROM results r "
            "              WHERE r.info_hash=torrents.info_hash) "
            "  AND NOT EXISTS (SELECT 1 FROM results r "
            "                  WHERE r.info_hash=torrents.info_hash "
            "                    AND r.accepted=0)").fetchall()

    def set_stall(self, info_hash: str, mark: float, run: float,
                  seen: float) -> None:
        with self._lock:
            with self.db:
                self.db.execute(
                    'UPDATE torrents SET stall_mark=?, stall_run=?, '
                    'stall_seen=? WHERE info_hash=?',
                    (mark, run, seen, info_hash))

    def retry_to_parsed(self, info_hash: str) -> None:
        """Снова попробовать проблемную раздачу: полная проверка hashd."""
        with self._lock:
            with self.db:
                self.db.execute(
                    "UPDATE torrents SET status='parsed', piece_checked_at=0, "
                    "checked_ok=0, gave_up=0, redl_active=0, processed_at=0 "
                    "WHERE info_hash=?", (info_hash,))

    def add_forgotten(self, info_hash: str, client_id: int,
                      redownloading: bool) -> None:
        """Раздача с меткой hashd, но без записи в базе (v1.7.1 удалял
        записи раздач в ошибке и недокачанных): запись возвращается."""
        now = time.time()
        with self._lock:
            with self.db:
                self.db.execute(
                    "INSERT OR IGNORE INTO torrents"
                    "(info_hash,status,client_id,processed_at,problem,"
                    " problem_since,redownload_at) "
                    "VALUES (?, 'new', ?, ?, ?, ?, ?)",
                    (info_hash, client_id, now,
                     'redownload' if redownloading else 'tag', now,
                     now if redownloading else 0))

    def mark_piece_checked_partial(self, info_hash: str) -> None:
        with self._lock:
            with self.db:
                self.db.execute(
                    "UPDATE torrents SET piece_checked_at=-1, processed_at=? "
                    "WHERE info_hash=?", (time.time(), info_hash))

    def mark_piece_check_needs_recheck(self, info_hash: str,
                                       problem: str = '') -> None:
        """Нужна перепроверка qBittorrent. problem — причина (проблема);
        пусто — перепроверка как способ проверки (piece-check невозможен)."""
        with self._lock:
            with self.db:
                self.db.execute(
                    "UPDATE torrents SET piece_checked_at=-4, status='recheck', "
                    "checked_ok=0, gave_up=0, processed_at=? WHERE info_hash=?",
                    (time.time(), info_hash))
                if problem:
                    self._set_problem_locked(info_hash, problem)

    def mark_piece_check_recheck_ok(self, info_hash: str) -> None:
        with self._lock:
            with self.db:
                self.db.execute(
                    "UPDATE torrents SET piece_checked_at=-1, status='parsed', "
                    "checked_ok=1, gave_up=0, processed_at=? WHERE info_hash=?",
                    (time.time(), info_hash))

    # Разовый ремонт состояния, записанного до версии 1.7.1: поток меток
    # мог засчитать recheck, который ещё не был отправлен, и раздача
    # получала piece_checked_at=-1 («проверено qBittorrent») без проверки.
    # Ложный OK по базе не отличить от настоящего, поэтому все раздачи
    # с -1 один раз проверяются по кускам заново, как при первом запуске.
    # Неполные раздачи при планировании снова получают -1 (частичный
    # режим). Совпавшие хэши остаются отправленными.
    REPAIR_RECHECK_KEY = 'repair_recheck_ok'

    def repair_unverified_recheck_ok(self) -> int | None:
        """None — ремонт уже выполнялся; иначе число раздач, отправленных
        на повторную проверку."""
        with self._lock:
            with self.db:
                if self.db.execute('SELECT 1 FROM settings WHERE key=?',
                                   (self.REPAIR_RECHECK_KEY,)).fetchone():
                    return None
                n = self.db.execute(
                    "UPDATE torrents SET status='parsed', piece_checked_at=0, "
                    "processed_at=0 WHERE piece_checked_at=-1 "
                    "AND redownload_at=0 "
                    "AND status IN ('parsed','planned','waiting','done')"
                ).rowcount
                self.db.execute('INSERT INTO settings VALUES (?,?)',
                                (self.REPAIR_RECHECK_KEY, str(int(time.time()))))
                return n

    def flag(self, key: str) -> bool:
        return self._read_conn().execute(
            'SELECT 1 FROM settings WHERE key=?', (key,)).fetchone() is not None

    def get_int(self, key: str) -> int:
        row = self._read_conn().execute(
            'SELECT value FROM settings WHERE key=?', (key,)).fetchone()
        try:
            return int(row[0]) if row else 0
        except (TypeError, ValueError):
            return 0

    def set_value(self, key: str, value: str) -> None:
        with self._lock:
            with self.db:
                self.db.execute(
                    'INSERT OR REPLACE INTO settings VALUES (?,?)', (key, value))

    def set_flag(self, key: str) -> None:
        with self._lock:
            with self.db:
                self.db.execute(
                    'INSERT OR REPLACE INTO settings VALUES (?,?)',
                    (key, str(int(time.time()))))

    def set_redownload_at(self, info_hash: str, ts: float) -> None:
        with self._lock:
            with self.db:
                self.db.execute(
                    'UPDATE torrents SET redownload_at=? WHERE info_hash=?',
                    (ts, info_hash))

    def mark_redownload_started(self, info_hash: str,
                                stop_after: bool = False) -> None:
        now = time.time()
        with self._lock:
            with self.db:
                self.db.execute(
                    "UPDATE torrents SET piece_checked_at=0, status='broken', "
                    "checked_ok=0, gave_up=0, snapshot='', stall_mark=-1, "
                    "stall_run=0, stall_seen=?, redl_stop=?, redl_active=1, "
                    "processed_at=? "
                    "WHERE info_hash=?",
                    (now, int(stop_after), now, info_hash))
                self.db.execute(
                    "UPDATE torrents SET problem='recheck_fail', "
                    "problem_since=? WHERE info_hash=? AND problem=''",
                    (now, info_hash))

    def reset_redownload_to_parsed(self, info_hash: str) -> None:
        """Перекачка дошла до 100%: проблема 'redownloaded' (метка
        Redownloaded) до полной проверки hashd и приёма хэшей."""
        with self._lock:
            with self.db:
                self.db.execute(
                    "UPDATE torrents SET status='parsed', piece_checked_at=0, "
                    "checked_ok=0, gave_up=0, snapshot='', stall_mark=-1, "
                    "stall_run=0, stall_seen=0, redl_active=0, processed_at=? "
                    "WHERE info_hash=?",
                    (time.time(), info_hash))
                self._set_problem_locked(info_hash, 'redownloaded')

    def purge_unaccepted_results(self, info_hash: str) -> int:
        with self._lock:
            with self.db:
                return self.db.execute(
                    "DELETE FROM results WHERE info_hash=? AND accepted=0",
                    (info_hash,)).rowcount

    def reset_partial_to_parsed(self, info_hash: str) -> None:
        with self._lock:
            with self.db:
                self.db.execute(
                    "UPDATE torrents SET status='parsed', piece_checked_at=0, "
                    "processed_at=0 WHERE info_hash=?", (info_hash,))

    def add_torrents_bulk(self, items: list[tuple[str, int]]) -> None:
        if not items:
            return
        now = time.time()
        with self._lock:
            with self.db:
                self.db.executemany(
                    "INSERT OR IGNORE INTO torrents"
                    "(info_hash,status,client_id,processed_at) "
                    "VALUES (?, 'new', ?, ?)",
                    [(h, cid, now) for h, cid in items])

    def update_torrents_client_bulk(self, items: list[tuple[str, int]]) -> None:
        if not items:
            return
        with self._lock:
            with self.db:
                self.db.executemany(
                    'UPDATE torrents SET client_id=? WHERE info_hash=?',
                    [(cid, h) for h, cid in items])

    def delete_torrent(self, info_hash: str) -> tuple[int, int, int, bool]:
        with self._lock:
            row = self.db.execute(
                'SELECT count(*), coalesce(sum(accepted), 0) FROM results '
                'WHERE info_hash=?', (info_hash,)).fetchone()
            results_count, accepted_sum = row[0], row[1]
            qrow = self.db.execute(
                'SELECT count(*) FROM queue WHERE info_hash=?',
                (info_hash,)).fetchone()
            queue_count = qrow[0]
            srow = self.db.execute(
                "SELECT status FROM torrents WHERE info_hash=?",
                (info_hash,)).fetchone()
            was_broken = bool(srow and srow[0] == 'broken')
            with self.db:
                self.db.execute('DELETE FROM queue WHERE info_hash=?', (info_hash,))
                self.db.execute('DELETE FROM results WHERE info_hash=?', (info_hash,))
                self.db.execute('DELETE FROM torrents WHERE info_hash=?', (info_hash,))
                self.db.execute('DELETE FROM names WHERE info_hash=?', (info_hash,))
        return results_count, accepted_sum, queue_count, was_broken

    def broken_due(self, older_than_hours: float) -> list[sqlite3.Row]:
        """Проблемные раздачи (broken, не идущая перекачка), с последнего
        шага которых прошло older_than_hours."""
        cutoff = time.time() - older_than_hours * 3600
        return self._read_conn().execute(
            "SELECT info_hash, problem, redownload_at, tries, gave_up, "
            f"snapshot, processed_at {self._FROM_ATTENTION} "
            "  AND status='broken' AND redl_active=0 "
            "  AND processed_at < ?", (cutoff,)).fetchall()

    def reset_alien_to_new(self, older_than_hours: float = 72.0) -> list[str]:
        if older_than_hours <= 0:
            return []
        with self._lock:
            with self.db:
                cutoff = time.time() - older_than_hours * 3600
                hashes = [r[0] for r in self.db.execute(
                    "SELECT info_hash FROM torrents WHERE status='alien' AND processed_at < ?",
                    (cutoff,)).fetchall()]
                if hashes:
                    self.db.execute(
                        "UPDATE torrents SET status='new', processed_at=0 "
                        "WHERE status='alien' AND processed_at < ?",
                        (cutoff,))
                return hashes

    def queue_replace(self, info_hash: str,
                      tasks: list[tuple[str, int, str, str, int, int]]) -> None:
        with self._lock:
            with self.db:
                self.db.execute('DELETE FROM queue WHERE info_hash=?', (info_hash,))
                if tasks:
                    now = time.time()
                    self.db.executemany(
                        'INSERT INTO queue(info_hash, api_path, size, '
                        'absolute_path, device, ord, is_pad, status, updated) '
                        "VALUES (?,?,?,?,?,?,?,'pending',?)",
                        [(info_hash, ap, sz, ab, dv, od, ip, now)
                         for ap, sz, ab, dv, od, ip in tasks])

    def queue_delete(self, info_hash: str, api_path: str) -> None:
        with self._lock:
            with self.db:
                self.db.execute(
                    'DELETE FROM queue WHERE info_hash=? AND api_path=?',
                    (info_hash, api_path))

    def queue_delete_torrent(self, info_hash: str) -> int:
        with self._lock:
            with self.db:
                return self.db.execute(
                    'DELETE FROM queue WHERE info_hash=?', (info_hash,)).rowcount

    def batch_insert_and_delete(
        self,
        inserts: list[tuple[str, str, int, str]],
        deletes: list[tuple[str, str]],
    ) -> tuple[int, int, int]:
        if not inserts and not deletes:
            return 0, 0, 0
        now = time.time()
        new_records = 0
        delta_pending = 0
        unaccepted = 0
        with self._lock:
            with self.db:
                if inserts:
                    self.db.execute(
                        'CREATE TEMP TABLE IF NOT EXISTS _batch ('
                        '  info_hash TEXT NOT NULL, path TEXT NOT NULL, '
                        '  size INTEGER NOT NULL, sha256 TEXT NOT NULL, '
                        '  PRIMARY KEY(info_hash, path))')
                    self.db.execute('DELETE FROM _batch')
                    self.db.executemany(
                        'INSERT INTO _batch(info_hash,path,size,sha256) '
                        'VALUES (?,?,?,?)',
                        inserts)
                    new_records = self.db.execute(
                        'SELECT count(*) FROM _batch b '
                        'WHERE NOT EXISTS ('
                        '  SELECT 1 FROM results r '
                        '  WHERE r.info_hash=b.info_hash AND r.path=b.path)'
                    ).fetchone()[0]
                    unaccepted = self.db.execute(
                        'SELECT count(*) FROM _batch b '
                        'JOIN results r ON r.info_hash=b.info_hash AND r.path=b.path '
                        'WHERE r.accepted=1 AND r.sha256 != b.sha256'
                    ).fetchone()[0]
                    delta_pending = new_records + unaccepted
                    self.db.execute(
                        'UPDATE results SET '
                        '  size = (SELECT b.size FROM _batch b '
                        '          WHERE b.info_hash=results.info_hash '
                        '            AND b.path=results.path), '
                        '  accepted = CASE '
                        '    WHEN results.sha256 = (SELECT b.sha256 FROM _batch b '
                        '                           WHERE b.info_hash=results.info_hash '
                        '                             AND b.path=results.path) '
                        '    THEN results.accepted ELSE 0 END, '
                        '  sha256 = (SELECT b.sha256 FROM _batch b '
                        '            WHERE b.info_hash=results.info_hash '
                        '              AND b.path=results.path), '
                        '  updated = ? '
                        'WHERE EXISTS (SELECT 1 FROM _batch b '
                        '              WHERE b.info_hash=results.info_hash '
                        '                AND b.path=results.path)',
                        (now,))
                    self.db.execute(
                        'INSERT OR IGNORE INTO results'
                        '(info_hash,path,size,sha256,accepted,updated) '
                        'SELECT info_hash, path, size, sha256, 0, ? FROM _batch',
                        (now,))
                    self.db.execute('DELETE FROM _batch')
                if deletes:
                    self.db.executemany(
                        'DELETE FROM queue WHERE info_hash=? AND api_path=?',
                        deletes)
        return new_records, delta_pending, unaccepted

    def mark_results_accepted(self, items: list[tuple[str, str, str]]) -> int:
        if not items:
            return 0
        with self._lock:
            with self.db:
                cur = self.db.executemany(
                    'UPDATE results SET accepted=1 '
                    'WHERE info_hash=? AND path=? AND sha256=?',
                    items)
                return cur.rowcount if cur.rowcount >= 0 else len(items)

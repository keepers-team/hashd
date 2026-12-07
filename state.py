"""SQLite-состояние и ProcessLock."""
from __future__ import annotations

import json
import logging
import os
from pathlib import Path
import sqlite3
import threading
import time
from typing import Any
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
            raise ValueError('Каталог состояния уже используется другим процессом.') from None
        return self

    def __exit__(self, *args):
        self.file.close()


class State:
    def __init__(self, directory: Path, identity: str):
        directory.mkdir(parents=True, exist_ok=True, mode=0o700)
        self.directory = directory
        self._local = threading.local()
        self.db = sqlite3.connect(directory / 'state.sqlite',
                                  check_same_thread=False)
        self.db.row_factory = sqlite3.Row
        self._lock = threading.RLock()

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
                        'Схема state.sqlite устарела. Удалите state.sqlite '
                        'в state_dir и перезапустите.') from exc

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
            raise ValueError('Состояние принадлежит другому API/пользователю; '
                             'укажите другой state_dir.')
        with self.db:
            self.db.execute("INSERT OR IGNORE INTO settings VALUES ('identity',?)", (identity,))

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

    def broken_count(self) -> int:
        return self._read_conn().execute(
            "SELECT count(*) FROM torrents WHERE status='broken'").fetchone()[0]

    def recheck_count(self) -> int:
        return self._read_conn().execute(
            "SELECT count(*) FROM torrents WHERE status='recheck'").fetchone()[0]

    def is_broken(self, info_hash: str) -> bool:
        row = self._read_conn().execute(
            "SELECT 1 FROM torrents WHERE info_hash=? AND status='broken'",
            (info_hash,)).fetchone()
        return row is not None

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

    def fully_accepted(self, info_hash: str) -> bool:
        row = self._read_conn().execute(
            'SELECT count(*), coalesce(sum(accepted), 0) '
            'FROM results WHERE info_hash=?', (info_hash,)).fetchone()
        total, accepted = row[0], row[1]
        return total > 0 and total == accepted

    def torrents_by_status(self, *statuses: str) -> list[str]:
        if not statuses:
            return []
        ph = ','.join('?' * len(statuses))
        return [r[0] for r in self._read_conn().execute(
            f'SELECT info_hash FROM torrents WHERE status IN ({ph})',
            statuses).fetchall()]

    def torrents_with_redownload(self) -> list[str]:
        return [r[0] for r in self._read_conn().execute(
            "SELECT info_hash FROM torrents "
            "WHERE status='broken' AND redownload_at>0 "
            "AND piece_checked_at=0").fetchall()]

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
                    'piece_checked_at=0, processed_at=? WHERE info_hash=?',
                    ('parsed', len(files_map), files_data, encoding_used,
                     piece_length, pieces, time.time(), info_hash))

    def mark_piece_checked(self, info_hash: str, ok: bool) -> None:
        now = time.time()
        with self._lock:
            with self.db:
                self.db.execute(
                    'UPDATE torrents SET piece_checked_at=?, status=?, '
                    'processed_at=? WHERE info_hash=?',
                    (now, 'done' if ok else 'broken', now, info_hash))

    def mark_piece_checked_partial(self, info_hash: str) -> None:
        with self._lock:
            with self.db:
                self.db.execute(
                    "UPDATE torrents SET piece_checked_at=-1, processed_at=? "
                    "WHERE info_hash=?", (time.time(), info_hash))

    def mark_piece_check_needs_recheck(self, info_hash: str) -> None:
        with self._lock:
            with self.db:
                self.db.execute(
                    "UPDATE torrents SET piece_checked_at=-4, status='recheck', "
                    "processed_at=? WHERE info_hash=?",
                    (time.time(), info_hash))

    def mark_piece_check_recheck_ok(self, info_hash: str) -> None:
        with self._lock:
            with self.db:
                self.db.execute(
                    "UPDATE torrents SET piece_checked_at=-1, status='parsed', "
                    "processed_at=? WHERE info_hash=?",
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

    def set_redownload_at(self, info_hash: str, ts: float) -> None:
        with self._lock:
            with self.db:
                self.db.execute(
                    'UPDATE torrents SET redownload_at=? WHERE info_hash=?',
                    (ts, info_hash))

    def mark_redownload_started(self, info_hash: str) -> None:
        with self._lock:
            with self.db:
                self.db.execute(
                    "UPDATE torrents SET piece_checked_at=0, status='broken', "
                    "processed_at=? WHERE info_hash=?",
                    (time.time(), info_hash))

    def reset_redownload_to_parsed(self, info_hash: str) -> None:
        with self._lock:
            with self.db:
                self.db.execute(
                    "UPDATE torrents SET status='parsed', piece_checked_at=0, "
                    "processed_at=? WHERE info_hash=?",
                    (time.time(), info_hash))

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
        return results_count, accepted_sum, queue_count, was_broken

    def reset_broken_to_parsed(self, older_than_hours: float = 0.0) -> list[str]:
        with self._lock:
            with self.db:
                cond = ("status='broken' AND NOT "
                        "(redownload_at>0 AND piece_checked_at=0)")
                if older_than_hours <= 0:
                    hashes = [r[0] for r in self.db.execute(
                        f"SELECT info_hash FROM torrents WHERE {cond}").fetchall()]
                    if hashes:
                        self.db.execute(
                            f"UPDATE torrents SET status='parsed', "
                            f"piece_checked_at=0, processed_at=0 "
                            f"WHERE {cond}")
                else:
                    cutoff = time.time() - older_than_hours * 3600
                    hashes = [r[0] for r in self.db.execute(
                        f"SELECT info_hash FROM torrents WHERE {cond} AND processed_at < ?",
                        (cutoff,)).fetchall()]
                    if hashes:
                        self.db.execute(
                            f"UPDATE torrents SET status='parsed', "
                            f"piece_checked_at=0, processed_at=0 "
                            f"WHERE {cond} AND processed_at < ?",
                            (cutoff,))
                return hashes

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

    def insert_result(self, info_hash: str, path: str, size: int, sha256: str) -> None:
        with self._lock:
            with self.db:
                self.db.execute(
                    'INSERT INTO results(info_hash,path,size,sha256,accepted,updated) '
                    'VALUES (?,?,?,?,0,?) '
                    'ON CONFLICT(info_hash,path) DO UPDATE SET '
                    '  size=excluded.size, '
                    '  sha256=excluded.sha256, '
                    '  accepted=CASE WHEN results.sha256 = excluded.sha256 '
                    '                THEN results.accepted ELSE 0 END, '
                    '  updated=excluded.updated',
                    (info_hash, path, size, sha256, time.time()))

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

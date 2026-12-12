"""Конфигурация hashd: чтение settings.ini / config.ini, запись settings.ini."""
from __future__ import annotations

import configparser
from dataclasses import dataclass, field
import logging
import os
from pathlib import Path
import re
import time
from typing import Any
import urllib.parse


log = logging.getLogger('hashd')


DEFAULTS = dict(
    mib_per_second_per_disk=0.0,
    hash_buffer_mib=8.0,
    readers_per_disk=1,
    disk_feed_batch=20,
    disk_queue_buffer=40,
    concurrent_disks=0,
    hash_partial_torrents=False,
    recheck_suspicious=True,
    rescan_minutes=60.0,
    tags_reconcile_minutes=2.0,
    log_level='info',
    log_max_mb=50.0,
    parse_concurrency=0,
    plan_concurrency=32,
    decoding_encodings='utf-8,cp1251,koi8-r',
    client_requests_per_second=500.0,
    client_retry_backoff='1,3,10',
    upload_batch_torrents=30,
    upload_batch_files=2000,
    upload_max_payload_kb=900,
    upload_threshold=1000,
    upload_backoff_seconds='15,30,45,60',
    max_attempts=5,
    api_concurrency=1,
    broken_tag='!broken!',
    recheck_tag='Recheck',
    broken_recheck_hours=24.0,
    alien_recheck_hours=72.0,
    backup_interval_minutes=1440.0,
    redownload_broken=False,
    redownload_immediately=False,
    verified_tag_enabled=True,
    verified_tag='Verified',
    redownloaded_tag_enabled=True,
    redownloaded_tag='Redownloaded',
    redownloading_tag_enabled=True,
    redownloading_tag='Recheck + Redownload',
    timezone='local',
)

# Метки v1.7.1 и раньше (имена по умолчанию). Раздачи с этими метками
# получают новые имена, старые имена удаляются из списка меток клиента
# (см. Hasher._upgrade_client_tags).
OLD_VERIFIED_TAG = 'verified'
OLD_REDOWNLOADED_TAG = 'redownloaded'
OLD_REDOWNLOADING_PART = 'redownloading'


_UPGRADEABLE: dict[str, list[tuple[str, str, list[str]]]] = {
    'proxy': [
        ('remote_dns', 'true', [
            '; Отправлять DNS-запросы через прокси (только для SOCKS).',
            '; true  — remote DNS: хост резолвится на прокси-сервере.',
            '; false — локальный DNS: используется системный резолвер.',
            '; Для HTTP-прокси игнорируется (DNS всегда локальный).',
            '; Для SOCKS4A/SOCKS5H всегда true.',
            '; Для SOCKS4 всегда false (тип не поддерживает hostname).',
        ]),
    ],
    'hash': [
        ('mib_per_second_per_disk', '0', [
            '; Лимит скорости чтения на каждый поток чтения, МБ/с.',
            '; Диск с N потоками (readers_per_disk, [disks]) читает до N×.',
            '; 0 — без лимита.',
        ]),
        ('hash_buffer_mib', '8', [
            '; Размер буфера чтения, МБ. 8 — оптимум для HDD и NVMe.',
        ]),
        ('readers_per_disk', '1', [
            '; Сколько торрентов хэшировать параллельно на один диск.',
        ]),
        ('disk_feed_batch', '20', [
            '; Размер батча торрентов при потоковой выборке из queue.',
        ]),
        ('disk_queue_buffer', '40', [
            '; Размер очереди TorrentTask на диск.',
        ]),
        ('concurrent_disks', '0', [
            '; Сколько дисков задействовать одновременно.',
        ]),
        ('hash_partial_torrents', 'false', [
            '; Хэшировать недокачанные торренты (только полные файлы).',
        ]),
        ('recheck_suspicious', 'true', [
            '; Проблемную раздачу отправлять на перепроверку в qBittorrent.',
            '; true  — qBittorrent пересчитывает куски; 100% — hashd',
            ';         проверяет раздачу и шлёт SHA256 в Keepers API;',
            ';         меньше 100% — перекачка (redownload_broken) или',
            ';         только метка broken_tag.',
            '; false — проблемная раздача сразу получает только broken_tag.',
        ]),
        ('decoding_encodings', 'utf-8,cp1251,koi8-r', [
            '; Порядок кодировок при разборе .torrent.',
        ]),
    ],
    'upload': [
        ('batch_torrents', '30', [
            '; Лимиты API: 100 торрентов и 10000 файлов на запрос.',
        ]),
        ('batch_files', '2000', []),
        ('max_payload_kb', '900', [
            '; Максимальный размер JSON payload, КБ.',
        ]),
        ('threshold', '1000', [
            '; Порог запуска отправки.',
        ]),
        ('backoff_seconds', '15,30,45,60', [
            '; Задержки между повторами при сбое, секунды.',
        ]),
        ('max_attempts', '5', [
            '; Попыток хэширования на файл до пропуска.',
        ]),
        ('api_concurrency', '1', []),
    ],
    'runtime': [
        ('rescan_minutes', '60', [
            '; Интервал между полными проходами, минуты.',
        ]),
        ('tags_reconcile_minutes', '2', [
            '; Как часто в фоне проверять и обновлять метки в qBittorrent',
            '; и проверять статус перекачки, минуты. 0 — отключить.',
        ]),
        ('parse_concurrency', '0', [
            '; Сколько торрентов парсить одновременно. 0 — auto (=32).',
        ]),
        ('plan_concurrency', '32', [
            '; Сколько торрентов планировать одновременно.',
        ]),
        ('client_requests_per_second', '500', [
            '; Максимальное число запросов к API клиента в секунду.',
            '; ВНИМАНИЕ: для старых qBittorrent (< 5.0) принудительно',
            '; ставится 1, иначе клиент падает.',
        ]),
        ('client_retry_backoff', '1,3,10', [
            '; Задержки между повторами при сетевых сбоях клиента.',
        ]),
        ('broken_tag', '!broken!', [
            '; Метка проблемной раздачи: файлы не найдены или короче, битые',
            '; куски, ошибка в qBittorrent. Стоит, пока раздача не станет',
            '; Verified.',
        ]),
        ('recheck_tag', 'Recheck', [
            '; Раздача ждёт перепроверки или перепроверяется (qBittorrent',
            '; или самим hashd). Пусто — не ставить.',
        ]),
        ('broken_recheck_hours', '24', [
            '; Через сколько часов снова пробовать проблемную раздачу.',
            '; Раздача, которую уже перепроверяли и перекачивали, пробуется',
            '; снова, когда в ней что-то изменилось (или раз в 7 дней).',
        ]),
        ('alien_recheck_hours', '72', [
            '; Через сколько часов перепроверять alien торренты.',
        ]),
        ('redownload_broken', 'false', [
            '; Перекачивать раздачу, если перепроверка нашла битые куски.',
            '; false — раздача остаётся с меткой broken_tag.',
            '; true  — qBittorrent докачивает битые куски (один раз на',
            ';         раздачу). После 100% hashd проверяет раздачу заново.',
            '; Перекачка, которая 5 дней работы стоит на месте, считается',
            '; неудачной: остаётся только broken_tag.',
        ]),
        ('redownload_immediately', 'false', [
            '; Запускать force recheck + redownload сразу',
            '; (не дожидаясь конца хэш-прохода). Не блокирует хэширование.',
            '; Результат ловится через tags_reconcile_minutes.',
            '; Если false — recheck делается в конце прохода.',
        ]),
        ('verified_tag_enabled', 'true', [
            '; Ставить метку verified_tag раздачам, которые прошли полную',
            '; проверку hashd, и все их хэши приняты Keepers API.',
            '; Метка держится всегда: снятая вручную или пропавшая при',
            '; переносе раздачи возвращается при сверке меток.',
        ]),
        ('verified_tag', 'Verified', [
            '; Имя метки для проверенных раздач.',
        ]),
        ('redownloaded_tag_enabled', 'true', [
            '; Ставить метку redownloaded_tag (вместе с broken_tag), когда',
            '; перекачка дошла до 100%: раздача ждёт полной проверки hashd',
            '; и приёма хэшей Keepers API. Потом метки снимаются, ставится',
            '; verified_tag. Нужно redownload_broken = true.',
        ]),
        ('redownloaded_tag', 'Redownloaded', [
            '; Имя метки для перекачанных раздач, ждущих проверки.',
        ]),
        ('redownloading_tag_enabled', 'true', [
            '; Ставить метку redownloading_tag (вместо recheck_tag), пока',
            '; раздача перекачивается. Нужно redownload_broken = true.',
        ]),
        ('redownloading_tag', 'Recheck + Redownload', [
            '; Имя метки для перекачиваемых раздач.',
        ]),
        ('log_level', 'info', [
            '; debug | info | warning | error',
        ]),
        ('log_max_mb', '50', [
            '; Размер hashd.log, МБ. Больше — файл переименовывается в',
            '; hashd.log.1 (прежняя копия удаляется) и пишется заново.',
            '; 0 — без ограничения.',
        ]),
        ('timezone', 'local', [
            '; Часовой пояс времени в логах и на экране.',
            '; local — как в системе (с летним/зимним временем);',
            '; смещение: +03:00, -05:30, UTC;',
            '; имя зоны: Europe/Moscow (на Windows нужен пакет tzdata:',
            '; python -m pip install tzdata).',
        ]),
        ('once', 'false', [
            '; true — один проход и выход.',
        ]),
        ('dry_run', 'false', [
            '; true — хэшировать локально, но не отправлять на API.',
        ]),
        ('state_dir', '', [
            '; Каталог state.sqlite. Пусто — <папка settings.ini>/hashd-state',
        ]),
    ],
    'backup': [
        ('interval_minutes', '1440', [
            '; Интервал бэкапа state.sqlite, минуты. 0 — отключить.',
            '; Бэкап делается, только если база изменилась с прошлого.',
        ]),
        ('dir', '', [
            '; Каталог для файла бэкапа (state-backup.sqlite).',
        ]),
    ],
}

_REMOVED_KEYS: dict[str, list[str]] = {
    'runtime': ['pending_threshold'],
}

# Переход на v1.7.2 делается один раз: в тот запуск, когда в settings.ini
# ещё нет [runtime] timezone (её добавляет v1.7.2). Значения, равные
# прежним умолчаниям, получают новые; выбранные пользователем остаются.
_V172_MARKER = ('runtime', 'timezone')
_VALUE_UPGRADES: dict[tuple[str, str], dict[str, str]] = {
    ('runtime', 'verified_tag'): {'verified': 'Verified'},
    ('runtime', 'redownloaded_tag'): {'redownloaded': 'Redownloaded'},
    ('runtime', 'redownloading_tag'): {'redownloading': 'Recheck + Redownload'},
    ('runtime', 'client_requests_per_second'): {'100': '500'},
    ('backup', 'interval_minutes'): {'30': '1440'},
}
# verified_tag_enabled: в v1.7.2 метка Verified включена у всех.
_FORCE_TRUE_V172 = {('runtime', 'verified_tag_enabled')}

def _upgrade_values_v172(lines: list[str], section_re, key_re) -> int:
    """Переход на v1.7.2: новые имена меток и значения по умолчанию.
    Возвращает число изменённых опций."""
    changed = 0
    cur: str | None = None
    value_re = re.compile(r'^(\s*[A-Za-z_][A-Za-z0-9_]*\s*=\s*)(.*?)\s*$')
    for i, line in enumerate(lines):
        m = section_re.match(line)
        if m:
            cur = m.group(1)
            continue
        km = key_re.match(line)
        if not km or cur is None:
            continue
        key = (cur, km.group(1).lower())
        vm = value_re.match(line)
        if vm:
            old = ini_value(vm.group(2))
            new = None
            if key in _FORCE_TRUE_V172 and not enabled(old):
                new = 'true'
            elif old in _VALUE_UPGRADES.get(key, {}):
                new = _VALUE_UPGRADES[key][old]
            if new is not None and new != old:
                lines[i] = vm.group(1) + quote_ini_value(new)
                changed += 1
    return changed


# Шапка settings.ini: прежние тексты второй строки → текущий.
SETTINGS_HEADER = ('; Настройки hashd. Клиенты ([client-N]) следуют за '
                   'config.ini WebTLO,')
SETTINGS_HEADER_2 = ('; если он лежит рядом; остальное — ваши значения, '
                     'hashd их не меняет.')
_OLD_HEADERS = ('; Настройки hashd. Редактируйте только этот файл; '
                'config.ini не перечитывается.',)


def _refresh_comments(lines: list[str], section_re, key_re) -> int:
    """Комментарии над опциями hashd — всегда текущие: блок комментариев
    над известной опцией заменяется, если отличается. Значения не
    трогаются. Возвращает число обновлённых блоков."""
    current = {(sec, k.lower()): c for sec, entries in _UPGRADEABLE.items()
               for k, _d, c in entries}
    blocks: list[tuple[int, int, list[str]]] = []
    cur: str | None = None
    for i, line in enumerate(lines):
        m = section_re.match(line)
        if m:
            cur = m.group(1)
            continue
        km = key_re.match(line)
        if not km or cur is None:
            continue
        want = current.get((cur, km.group(1).lower()))
        if want is None:
            continue
        start = _find_comment_block_start(lines, i)
        if [ln.rstrip() for ln in lines[start:i]] != want:
            blocks.append((start, i, list(want)))
    for start, end, block in sorted(blocks, reverse=True):
        lines[start:end] = block
    for i, line in enumerate(lines[:4]):
        if line.rstrip() in _OLD_HEADERS:
            lines[i:i + 1] = [SETTINGS_HEADER, SETTINGS_HEADER_2]
            blocks.append((i, i, []))
            break
    return len(blocks)


def _find_comment_block_start(lines: list[str], key_idx: int) -> int:
    i = key_idx - 1
    while i >= 0:
        stripped = lines[i].strip()
        if not stripped:
            return i + 1
        if stripped.startswith(';') or stripped.startswith('#'):
            i -= 1
            continue
        return i + 1
    return 0


def upgrade_settings_ini(path: Path) -> tuple[int, int, int, int]:
    """Каждый запуск: дополнить settings.ini недостающими опциями, удалить
    устаревшие, обновить комментарии (значения пользователя остаются).
    При переходе на v1.7.2 — новые значения по умолчанию (см.
    _upgrade_values_v172). Возвращает (добавлено, удалено, изменено
    значений, обновлено комментариев)."""
    if not path.exists():
        return 0, 0, 0, 0
    text = path.read_text(encoding='utf-8')
    lines = text.split('\n')
    section_re = re.compile(r'^\s*\[([^\]\s]+)\]\s*(?:[;#].*)?$')
    key_re = re.compile(r'^\s*([a-zA-Z_][a-zA-Z0-9_]*)\s*=')

    def _scan_sections(buf: list[str]) -> tuple[dict[str, set[str]], dict[str, int]]:
        secs: dict[str, set[str]] = {}
        ends: dict[str, int] = {}
        cur: str | None = None
        for i, line in enumerate(buf):
            m = section_re.match(line)
            if m:
                if cur is not None:
                    ends[cur] = i
                cur = m.group(1)
                secs.setdefault(cur, set())
                continue
            if cur is not None:
                km = key_re.match(line)
                if km:
                    secs[cur].add(km.group(1).lower())
        if cur is not None:
            ends[cur] = len(buf)
        return secs, ends

    sections, section_end = _scan_sections(lines)
    changed_count = 0
    marker_sec, marker_key = _V172_MARKER
    if marker_key not in sections.get(marker_sec, set()):
        changed_count = _upgrade_values_v172(lines, section_re, key_re)
        sections, section_end = _scan_sections(lines)
    removed_count = 0
    lines_to_delete: set[int] = set()
    for section, keys in _REMOVED_KEYS.items():
        if section not in sections:
            continue
        cur_sec: str | None = None
        for i, line in enumerate(lines):
            m = section_re.match(line)
            if m:
                cur_sec = m.group(1)
                continue
            if cur_sec != section:
                continue
            km = key_re.match(line)
            if km and km.group(1).lower() in keys:
                start = _find_comment_block_start(lines, i)
                for j in range(start, i + 1):
                    lines_to_delete.add(j)
                removed_count += 1
    if lines_to_delete:
        lines = [ln for i, ln in enumerate(lines) if i not in lines_to_delete]
        sections, section_end = _scan_sections(lines)

    insertions: list[tuple[int, list[str]]] = []
    appended: list[str] = []
    added = 0
    for section, entries in _UPGRADEABLE.items():
        if section not in sections:
            block = ['', f'[{section}]']
            for key, default, comments in entries:
                block.extend(comments)
                block.append(f'{key} = {default}')
            appended.extend(block)
            added += len(entries)
        else:
            existing = sections[section]
            missing = [(k, d, c) for k, d, c in entries
                       if k.lower() not in existing]
            if not missing:
                continue
            block: list[str] = []
            for key, default, comments in missing:
                block.extend(comments)
                block.append(f'{key} = {default}')
            added += len(missing)
            insertions.append((section_end[section], block))
    insertions.sort(key=lambda x: -x[0])
    for idx, block in insertions:
        lines[idx:idx] = block
    if appended:
        lines.extend(appended)
    comments = _refresh_comments(lines, section_re, key_re)
    if not (added or removed_count or changed_count or comments):
        return 0, 0, 0, 0
    _write_settings_text(path, '\n'.join(lines))
    return added, removed_count, changed_count, comments


def _write_settings_text(path: Path, text: str) -> None:
    tmp = path.with_suffix(path.suffix + '.tmp')
    tmp.write_text(text, encoding='utf-8')
    os.replace(tmp, path)
    try:
        if os.name != 'nt':
            os.chmod(path, 0o600)
    except OSError:
        pass


# Тип диска в [disks] → потоков чтения на этом диске.
DISK_KIND_READERS = {'single': 1, 'raid': 3}


def parse_disk_kind(value: str) -> int:
    """single / raid / целое >= 1 → число потоков чтения."""
    raw = value.strip().lower()
    if raw in DISK_KIND_READERS:
        return DISK_KIND_READERS[raw]
    try:
        n = int(raw)
    except ValueError:
        raise ValueError(f'[disks] {value!r}: ожидалось single, raid '
                         f'или число потоков.') from None
    if n < 1:
        raise ValueError(f'[disks] {value!r}: число потоков должно быть >= 1.')
    return n


def read_disks_section(path: Path) -> dict[str, int]:
    """Секция [disks]: «D = raid» (Windows) или «/mnt/raid1 = raid».

    Читается отдельным парсером: ключ может быть путём (регистр важен,
    допустимы «:» и «/»), поэтому разделитель — только «=».
    """
    parser = configparser.ConfigParser(interpolation=None, strict=False,
                                       delimiters=('=',))
    parser.optionxform = str  # type: ignore[assignment]
    with path.open(encoding='utf-8-sig') as source:
        parser.read_file(source)
    if not parser.has_section('disks'):
        return {}
    result: dict[str, int] = {}
    for key, value in parser.items('disks'):
        location = key.strip()
        if not location:
            continue
        result[location] = parse_disk_kind(ini_value(value))
    return result


def ini_value(value: str) -> str:
    value = value.strip()
    if len(value) >= 2 and value[0] == '"' and value[-1] == '"':
        inner = value[1:-1]
        result: list[str] = []
        i = 0
        while i < len(inner):
            ch = inner[i]
            if ch == '\\' and i + 1 < len(inner):
                nxt = inner[i + 1]
                if nxt == 'n':
                    result.append('\n'); i += 2; continue
                if nxt == 'r':
                    result.append('\r'); i += 2; continue
                if nxt == '"':
                    result.append('"'); i += 2; continue
                if nxt == '\\':
                    result.append('\\'); i += 2; continue
            result.append(ch)
            i += 1
        return ''.join(result)
    if len(value) >= 2 and value.startswith("'") and value.endswith("'"):
        return value[1:-1]
    return value


def quote_ini_value(value: str) -> str:
    if not value:
        return ''
    if (value[0] in (';', '#', '[') or '\n' in value or '\r' in value
            or value[0].isspace() or value[-1].isspace()):
        inner = (value.replace('\\', '\\\\').replace('"', '\\"')
                 .replace('\n', '\\n').replace('\r', '\\r'))
        return f'"{inner}"'
    return value


def enabled(value: str) -> bool:
    return value.lower() not in ('', '0', 'false', 'off', 'no', 'null', 'none')


def sanitize_comment(value: str) -> str:
    return re.sub(r'\s+', ' ', re.sub(r'[\[\]\r\n\t]', ' ', value)).strip()


# --- Время в логах ------------------------------------------------------

TIME_FORMAT = '%d/%m/%Y %H:%M:%S'
_log_tz: Any = None   # None — местное время системы


def parse_timezone(value: str):
    """[runtime] timezone → tzinfo или None (local).
    local | UTC | ±ЧЧ:ММ | имя зоны (Europe/Moscow)."""
    import datetime as _dt
    raw = (value or '').strip()
    if not raw or raw.lower() == 'local':
        return None
    if raw.upper() in ('UTC', 'GMT', 'Z'):
        return _dt.timezone.utc
    m = re.fullmatch(r'(?:UTC|GMT)?\s*([+-])(\d{1,2})(?::?(\d{2}))?', raw,
                     re.IGNORECASE)
    if m:
        hours, minutes = int(m.group(2)), int(m.group(3) or 0)
        if hours > 14 or minutes > 59:
            raise ValueError(f'[runtime] timezone = {raw}: смещение вне '
                             f'диапазона −14:00…+14:00.')
        delta = _dt.timedelta(hours=hours, minutes=minutes)
        return _dt.timezone(-delta if m.group(1) == '-' else delta)
    try:
        import zoneinfo
    except ImportError:
        raise ValueError(f'[runtime] timezone = {raw}: имена зон требуют '
                         f'Python 3.9+. Укажите смещение, например +03:00.'
                         ) from None
    try:
        return zoneinfo.ZoneInfo(raw)
    except (zoneinfo.ZoneInfoNotFoundError, ValueError):
        import importlib.util
        if importlib.util.find_spec('tzdata') is None:
            raise ValueError(
                f'[runtime] timezone = {raw}: для имён зон нужен пакет '
                f'tzdata. Установите: python -m pip install tzdata\n'
                f'Или укажите local либо смещение, например +03:00.'
            ) from None
        raise ValueError(f'[runtime] timezone = {raw}: неизвестная зона. '
                         f'Пример: Europe/Moscow, +03:00, local.') from None


def set_log_timezone(value: str) -> None:
    global _log_tz
    _log_tz = parse_timezone(value)


def to_log_tz(ts: float):
    import datetime as _dt
    if _log_tz is None:
        return _dt.datetime.fromtimestamp(ts)
    return _dt.datetime.fromtimestamp(ts, _log_tz)


def fmt_ts(ts: float | None = None) -> str:
    """Время в формате логов hashd: ДД/ММ/ГГГГ чч:мм:сс."""
    return to_log_tz(time.time() if ts is None else ts).strftime(TIME_FORMAT)


class LogFormatter(logging.Formatter):
    """«[ДД/ММ/ГГГГ чч:мм:сс] LEVEL сообщение» в часовом поясе
    [runtime] timezone."""

    def __init__(self, with_level: bool = True):
        super().__init__('[%(asctime)s] %(levelname)s %(message)s'
                         if with_level else '[%(asctime)s] %(message)s')

    def formatTime(self, record, datefmt=None):
        return to_log_tz(record.created).strftime(TIME_FORMAT)


@dataclass
class ClientConfig:
    id: int
    base_url: str
    username: str = field(repr=False, default='')
    password: str = field(repr=False, default='')
    timeout: float = 40.0
    comment: str = ''

    @property
    def address(self) -> str:
        parsed = urllib.parse.urlsplit(self.base_url)
        host = parsed.hostname or '?'
        if ':' in host:
            host = f'[{host}]'
        port = parsed.port or (443 if parsed.scheme == 'https' else 80)
        return f'{host}:{port}'

    @property
    def label(self) -> str:
        """Имя клиента в логах: как в WebTLO и как он есть на самом деле,
        например «Client Name (WebTLO ID, IP:Port)»."""
        return f'{self.comment} (WebTLO {self.id}, {self.address})'


def webtlo_clients(parser: configparser.ConfigParser,
                   warn: bool = False) -> list[ClientConfig]:
    """Клиенты qBittorrent из config.ini WebTLO так, как их видит WebTLO:
    секции torrent-client-1 … torrent-client-<[other] qt> (секции дальше
    qt WebTLO оставляет от удалённых клиентов). Номер клиента — ключ id
    секции (WebTLO нумерует секции заново при удалении клиента, id
    остаётся); нет id — номер секции. Исключённые в WebTLO (exclude) тоже:
    hashd проверяет и их раздачи."""
    def get(section: str, key: str, default: str = '') -> str:
        return ini_value(parser.get(section, key, fallback=default))

    try:
        qt = int(get('other', 'qt', '0') or 0)
    except ValueError:
        raise ValueError('config.ini: [other] qt должен быть целым.') from None
    clients: list[ClientConfig] = []
    for index in range(1, qt + 1):
        section = f'torrent-client-{index}'
        if not parser.has_section(section):
            continue
        kind = get(section, 'client', 'utorrent').lower()
        if kind != 'qbittorrent':
            if warn:
                log.warning('Пропуск клиента %s (секция %s): поддерживается '
                            'только qBittorrent.', kind, section)
            continue
        raw_id = get(section, 'id').strip()
        cid = int(raw_id) if raw_id.isdigit() and int(raw_id) > 0 else index
        hostname = get(section, 'hostname').strip()
        if not hostname or any(ch in hostname for ch in '/@?#'):
            raise ValueError(f'{section}: hostname должен быть именем или IP.')
        if ':' in hostname and not hostname.startswith('['):
            hostname = '[' + hostname + ']'
        secure = enabled(get(section, 'ssl', '0'))
        try:
            port = int(get(section, 'port', '0') or 0) or (443 if secure else 80)
        except ValueError:
            raise ValueError(f'{section}: port должен быть целым.') from None
        if not 1 <= port <= 65535:
            raise ValueError(f'{section}: неверный порт.')
        try:
            timeout = float(get(section, 'request_timeout', '40'))
        except ValueError:
            timeout = 40.0
        if any(c.id == cid for c in clients):
            raise ValueError(f'{section}: id {cid} уже есть у другого клиента.')
        clients.append(ClientConfig(
            id=cid,
            base_url=f'{"https" if secure else "http"}://{hostname}:{port}/',
            username=get(section, 'login'), password=get(section, 'password'),
            timeout=max(1.0, min(60.0, timeout)),
            comment=sanitize_comment(get(section, 'comment') or f'Клиент {cid}'),
        ))
    clients.sort(key=lambda c: c.id)
    return clients


def read_webtlo_clients(path: Path) -> list[ClientConfig]:
    parser = configparser.ConfigParser(interpolation=None, strict=False)
    with path.open(encoding='utf-8-sig') as source:
        parser.read_file(source)
    return webtlo_clients(parser)


# Клиент, которого больше нет в WebTLO, но чей номер теперь у другого
# клиента: его раздачи в базе получают номер вне номеров WebTLO.
GONE_CLIENT_BASE = 1_000_000


@dataclass
class ClientChanges:
    """Что изменилось в клиентах WebTLO по сравнению с hashd."""
    clients: list[ClientConfig]
    remap: dict[int, int] = field(default_factory=dict)
    added: list[ClientConfig] = field(default_factory=list)
    removed: list[ClientConfig] = field(default_factory=list)
    changed: list[tuple[ClientConfig, list[str]]] = field(default_factory=list)

    @property
    def any(self) -> bool:
        return bool(self.remap or self.added or self.removed or self.changed)


def compare_clients(old: list[ClientConfig], fresh: list[ClientConfig],
                    address_first: bool = False) -> ClientChanges:
    """Клиент hashd ↔ клиент WebTLO: по id, потом по адресу host:port
    (address_first — наоборот: переход с номеров секций на id). Совпавшие
    с другим номером → remap; изменённые адрес / логин / пароль / имя /
    таймаут → changed; новые → added; ушедшие → removed."""
    matched: dict[int, ClientConfig] = {}
    used: set[int] = set()

    def by_id() -> None:
        ids = {c.id: c for c in fresh}
        for o in old:
            f = ids.get(o.id)
            if o.id not in matched and f is not None and f.id not in used:
                matched[o.id] = f
                used.add(f.id)

    def by_address() -> None:
        for o in old:
            if o.id in matched:
                continue
            same = [f for f in fresh
                    if f.id not in used and f.address == o.address]
            if len(same) == 1:
                matched[o.id] = same[0]
                used.add(same[0].id)

    for step in ((by_address, by_id) if address_first else (by_id, by_address)):
        step()
    result = ClientChanges(clients=list(fresh))
    fresh_ids = {f.id for f in fresh}
    for o in old:
        f = matched.get(o.id)
        if f is None:
            result.removed.append(o)
            if o.id in fresh_ids:
                result.remap[o.id] = GONE_CLIENT_BASE + o.id
            continue
        if f.id != o.id:
            result.remap[o.id] = f.id
        what = [name for name, a, b in (
            ('адрес', o.base_url, f.base_url),
            ('логин', o.username, f.username),
            ('пароль', o.password, f.password),
            ('имя', o.comment, f.comment),
            ('таймаут', o.timeout, f.timeout)) if a != b]
        if what:
            result.changed.append((f, what))
    result.added = [f for f in fresh if f.id not in used]
    return result


def client_section_lines(client: ClientConfig) -> list[str]:
    parsed = urllib.parse.urlsplit(client.base_url)
    ssl = parsed.scheme == 'https'
    port = parsed.port or (443 if ssl else 80)
    return [f'[client-{client.id}]',
            'comment = ' + quote_ini_value(client.comment),
            'host = ' + quote_ini_value(parsed.hostname or ''),
            f'port = {port}',
            f'ssl = {"true" if ssl else "false"}',
            'login = ' + quote_ini_value(client.username),
            'password = ' + quote_ini_value(client.password),
            f'request_timeout = {client.timeout:g}']


def write_settings_clients(path: Path, clients: list[ClientConfig],
                           remap: dict[int, int]) -> None:
    """settings.ini: секции [client-N] — заново по списку clients (на
    месте прежних), client_id в [path-map-N] и [root-N] — по remap.
    Остальное (значения, комментарии) не трогается."""
    lines = path.read_text(encoding='utf-8-sig').split('\n')
    header_re = re.compile(r'^\s*\[([^\]\s]+)\]\s*(?:[;#].*)?$')
    cid_re = re.compile(r'^(\s*client_id\s*=\s*)(\d+)(\s*)$')
    heads = [i for i, ln in enumerate(lines) if header_re.match(ln)]
    out: list[str] = lines[:heads[0]] if heads else list(lines)
    insert_at: int | None = None
    hash_at: int | None = None
    for n, start in enumerate(heads):
        end = heads[n + 1] if n + 1 < len(heads) else len(lines)
        name = header_re.match(lines[start]).group(1)
        block = lines[start:end]
        if re.fullmatch(r'client-\d+', name):
            # Комментарии в конце блока — уже к следующей секции.
            tail = len(block)
            while tail > 1 and (not block[tail - 1].strip()
                                or block[tail - 1].lstrip()[:1] in (';', '#')):
                tail -= 1
            if insert_at is None:
                insert_at = len(out)
            out.extend(block[tail:])
            continue
        if re.fullmatch(r'(?:path-map|root)-\d+', name) and remap:
            for j, ln in enumerate(block):
                m = cid_re.match(ln)
                if m and int(m.group(2)) in remap:
                    block[j] = f'{m.group(1)}{remap[int(m.group(2))]}{m.group(3)}'
        if name == 'hash' and hash_at is None:
            hash_at = len(out)
        out.extend(block)
    new_block: list[str] = []
    for client in sorted(clients, key=lambda c: c.id):
        new_block.extend(client_section_lines(client))
        new_block.append('')
    if insert_at is None:
        insert_at = hash_at if hash_at is not None else len(out)
    out[insert_at:insert_at] = new_block
    _write_settings_text(path, '\n'.join(out))


@dataclass
class ProxyConfig:
    enabled: bool = False
    kind: str = 'SOCKS5'
    host: str = ''
    port: int = 0
    login: str = field(repr=False, default='')
    password: str = field(repr=False, default='')
    remote_dns: bool = True

    def as_dict(self) -> dict[str, Any] | None:
        if not self.enabled:
            return None
        return dict(kind=self.kind, host=self.host, port=self.port,
                    username=self.login, password=self.password,
                    remote_dns=self.remote_dns)

    def describe_dns(self) -> str:
        if self.kind == 'HTTP':
            return 'локальный (HTTP-прокси не умеет remote DNS)'
        if self.kind in ('SOCKS4A', 'SOCKS5H'):
            return 'через прокси (SOCKS4A/SOCKS5H)'
        if self.kind == 'SOCKS4':
            return 'локальный (SOCKS4 не поддерживает hostname)'
        return 'через прокси' if self.remote_dns else 'локальный'


@dataclass
class PathMap:
    client_id: int
    remote: str
    local: str


@dataclass
class Config:
    api_url: str
    user_id: int
    api_key: str = field(repr=False)
    api_timeout: float = 40.0
    clients: list[ClientConfig] = field(default_factory=list)
    proxy: ProxyConfig = field(default_factory=ProxyConfig)
    path_maps: list[PathMap] = field(default_factory=list)
    roots: dict[int, str] = field(default_factory=dict)
    mib_per_second_per_disk: float = DEFAULTS['mib_per_second_per_disk']
    hash_buffer_mib: float = DEFAULTS['hash_buffer_mib']
    readers_per_disk: int = DEFAULTS['readers_per_disk']
    # [disks]: место (буква диска / папка) → потоков чтения.
    disk_readers: dict[str, int] = field(default_factory=dict)
    disk_feed_batch: int = DEFAULTS['disk_feed_batch']
    disk_queue_buffer: int = DEFAULTS['disk_queue_buffer']
    concurrent_disks: int = DEFAULTS['concurrent_disks']
    hash_partial_torrents: bool = DEFAULTS['hash_partial_torrents']
    recheck_suspicious: bool = DEFAULTS['recheck_suspicious']
    rescan_minutes: float = DEFAULTS['rescan_minutes']
    tags_reconcile_minutes: float = DEFAULTS['tags_reconcile_minutes']
    parse_concurrency: int = DEFAULTS['parse_concurrency']
    plan_concurrency: int = DEFAULTS['plan_concurrency']
    decoding_encodings: tuple[str, ...] = ('utf-8', 'cp1251', 'koi8-r')
    client_requests_per_second: float = DEFAULTS['client_requests_per_second']
    client_retry_backoff: tuple[float, ...] = (1.0, 3.0, 10.0)
    log_level: str = DEFAULTS['log_level']
    log_max_mb: float = DEFAULTS['log_max_mb']
    upload_batch_torrents: int = DEFAULTS['upload_batch_torrents']
    upload_batch_files: int = DEFAULTS['upload_batch_files']
    upload_max_payload_kb: int = DEFAULTS['upload_max_payload_kb']
    upload_threshold: int = DEFAULTS['upload_threshold']
    upload_backoff_seconds: tuple[float, ...] = (15.0, 30.0, 45.0, 60.0)
    max_attempts: int = DEFAULTS['max_attempts']
    api_concurrency: int = DEFAULTS['api_concurrency']
    broken_tag: str = DEFAULTS['broken_tag']
    recheck_tag: str = DEFAULTS['recheck_tag']
    timezone: str = DEFAULTS['timezone']
    broken_recheck_hours: float = DEFAULTS['broken_recheck_hours']
    alien_recheck_hours: float = DEFAULTS['alien_recheck_hours']
    backup_interval_minutes: float = DEFAULTS['backup_interval_minutes']
    redownload_broken: bool = DEFAULTS['redownload_broken']
    redownload_immediately: bool = DEFAULTS['redownload_immediately']
    verified_tag_enabled: bool = DEFAULTS['verified_tag_enabled']
    verified_tag: str = DEFAULTS['verified_tag']
    redownloaded_tag_enabled: bool = DEFAULTS['redownloaded_tag_enabled']
    redownloaded_tag: str = DEFAULTS['redownloaded_tag']
    redownloading_tag_enabled: bool = DEFAULTS['redownloading_tag_enabled']
    redownloading_tag: str = DEFAULTS['redownloading_tag']
    backup_dir: Path | None = None
    once: bool = False
    dry_run: bool = False
    state_dir: Path | None = None
    # Не из файла: где лежат settings.ini и config.ini WebTLO (клиенты
    # hashd следуют за WebTLO; None — сравнивать не с чем).
    settings_path: Path | None = None
    webtlo_path: Path | None = None

    @classmethod
    def from_config_ini(cls, path: Path) -> Config:
        parser = configparser.ConfigParser(interpolation=None, strict=False)
        with path.open(encoding='utf-8-sig') as source:
            parser.read_file(source)

        def get(section: str, key: str, default: str = '') -> str:
            return ini_value(parser.get(section, key, fallback=default))

        host = get('torrent-tracker', 'report_url', 'rep.rutracker.cc')
        if host == 'custom':
            host = get('torrent-tracker', 'report_url_custom')
        if not host:
            raise ValueError('В config.ini не указан хост API.')
        host = host if '://' in host else 'https://' + host
        api_url = host.rstrip('/') + '/krs/api/v1/'
        parsed = urllib.parse.urlsplit(api_url)
        if parsed.scheme not in ('http', 'https') or not parsed.hostname or parsed.username:
            raise ValueError('Неверный URL API.')
        try:
            user_id = int(get('torrent-tracker', 'user_id', '0'))
        except ValueError:
            raise ValueError('config.ini: user_id должен быть целым.') from None
        api_key = get('torrent-tracker', 'api_key')
        if user_id <= 0 or not api_key:
            raise ValueError('config.ini: нужны user_id и api_key.')

        clients = webtlo_clients(parser, warn=True)
        if not clients:
            raise ValueError('В config.ini нет клиентов qBittorrent.')

        proxy = ProxyConfig()
        if enabled(get('proxy', 'activate_report', '0')):
            kind = get('proxy', 'type', 'SOCKS5').upper()
            hostname = get('proxy', 'hostname', '')
            try:
                port = int(get('proxy', 'port', '0') or 0)
            except ValueError:
                raise ValueError('[proxy] port должен быть целым.') from None
            proxy = ProxyConfig(
                enabled=True, kind=kind, host=hostname, port=port,
                login=get('proxy', 'login'),
                password=get('proxy', 'password'),
                remote_dns=True,
            )

        try:
            api_timeout = float(get('curl_setopt', 'report_timeout', '40'))
        except ValueError:
            api_timeout = 40.0
        cfg = cls(
            api_url=api_url, user_id=user_id, api_key=api_key,
            api_timeout=max(1.0, min(60.0, api_timeout)),
            clients=clients, proxy=proxy,
        )
        cfg._validate()
        return cfg

    @classmethod
    def from_settings_ini(cls, path: Path) -> Config:
        parser = configparser.ConfigParser(interpolation=None, strict=False)
        with path.open(encoding='utf-8-sig') as source:
            parser.read_file(source)

        def get(section: str, key: str, default: str = '') -> str:
            return ini_value(parser.get(section, key, fallback=default))

        def get_int(section: str, key: str, default: int) -> int:
            raw = get(section, key, str(default))
            if not raw:
                return default
            try:
                return int(raw)
            except ValueError:
                raise ValueError(f'[{section}] {key}: ожидалось целое, получено {raw!r}') from None

        def get_float(section: str, key: str, default: float) -> float:
            raw = get(section, key, str(default))
            if not raw:
                return default
            try:
                return float(raw)
            except ValueError:
                raise ValueError(f'[{section}] {key}: ожидалось число, получено {raw!r}') from None

        def get_bool(section: str, key: str, default: bool) -> bool:
            raw = get(section, key, 'true' if default else 'false')
            return enabled(raw)

        def get_list_float(section: str, key: str,
                           default: tuple[float, ...]) -> tuple[float, ...]:
            raw = get(section, key)
            if not raw:
                return default
            try:
                values = tuple(float(x.strip()) for x in raw.split(',') if x.strip())
            except ValueError:
                raise ValueError(f'[{section}] {key}: список чисел через запятую.') from None
            return values or default

        def get_list_str(section: str, key: str,
                         default: tuple[str, ...]) -> tuple[str, ...]:
            raw = get(section, key)
            if not raw:
                return default
            values = tuple(x.strip() for x in raw.split(',') if x.strip())
            return values or default

        if not parser.has_section('api'):
            raise ValueError('Нет секции [api].')
        api_url = get('api', 'url').rstrip('/') + '/'
        parsed = urllib.parse.urlsplit(api_url)
        if parsed.scheme not in ('http', 'https') or not parsed.hostname:
            raise ValueError('[api] url: неверный URL.')
        user_id = get_int('api', 'user_id', 0)
        api_key = get('api', 'api_key')
        if user_id <= 0 or not api_key:
            raise ValueError('[api] требуются user_id > 0 и api_key.')

        clients: list[ClientConfig] = []
        for section in parser.sections():
            m = re.fullmatch(r'client-(\d+)', section)
            if not m:
                continue
            cid = int(m.group(1))
            host = get(section, 'host').strip()
            if not host or any(c in host for c in '/@?#'):
                raise ValueError(f'[{section}] host: имя или IP-адрес.')
            if ':' in host and not host.startswith('['):
                host = '[' + host + ']'
            ssl = enabled(get(section, 'ssl', 'false'))
            port = get_int(section, 'port', 0) or (443 if ssl else 80)
            if not 1 <= port <= 65535:
                raise ValueError(f'[{section}] port: 1..65535.')
            clients.append(ClientConfig(
                id=cid,
                base_url=f'{"https" if ssl else "http"}://{host}:{port}/',
                username=get(section, 'login'), password=get(section, 'password'),
                timeout=max(1.0, min(60.0, get_float(section, 'request_timeout', 40.0))),
                comment=sanitize_comment(get(section, 'comment') or f'Клиент {cid}'),
            ))
        clients.sort(key=lambda c: c.id)
        if not clients:
            raise ValueError('В settings.ini нет ни одной секции [client-N].')
        if len({c.id for c in clients}) != len(clients):
            raise ValueError('Дублируются ID клиентов [client-N].')

        proxy = ProxyConfig(
            enabled=enabled(get('proxy', 'enabled', 'false')),
            kind=get('proxy', 'type', 'SOCKS5').upper(),
            host=get('proxy', 'host', ''),
            port=get_int('proxy', 'port', 0),
            login=get('proxy', 'login'),
            password=get('proxy', 'password'),
            remote_dns=enabled(get('proxy', 'remote_dns', 'true')),
        )

        path_maps: list[PathMap] = []
        seen_maps: set[tuple[int, str]] = set()
        for section in parser.sections():
            if not re.fullmatch(r'path-map-\d+', section):
                continue
            cid = get_int(section, 'client_id', 0)
            remote = get(section, 'remote')
            local = get(section, 'local')
            if cid < 1 or not remote or not local:
                raise ValueError(f'[{section}] нужны client_id > 0, remote и local.')
            if (cid, remote) in seen_maps:
                raise ValueError(f'[{section}] дублирует path-map для {cid}:{remote}.')
            seen_maps.add((cid, remote))
            path_maps.append(PathMap(client_id=cid, remote=remote, local=local))
        path_maps.sort(key=lambda p: len(p.remote), reverse=True)

        roots: dict[int, str] = {}
        for section in parser.sections():
            if not re.fullmatch(r'root-\d+', section):
                continue
            cid = get_int(section, 'client_id', 0)
            local = get(section, 'local')
            if cid < 1 or not local:
                raise ValueError(f'[{section}] нужны client_id > 0 и local.')
            if cid in roots:
                raise ValueError(f'[{section}] дублирует root для клиента {cid}.')
            roots[cid] = local

        disk_readers = read_disks_section(path)

        state_dir_raw = get('runtime', 'state_dir')
        state_dir = Path(state_dir_raw).expanduser() if state_dir_raw else None
        backup_dir_raw = get('backup', 'dir')
        backup_dir = (Path(backup_dir_raw).expanduser().resolve()
                      if backup_dir_raw else None)

        cfg = cls(
            api_url=api_url, user_id=user_id, api_key=api_key,
            api_timeout=max(1.0, min(60.0, get_float('api', 'timeout', 40.0))),
            clients=clients, proxy=proxy, path_maps=path_maps, roots=roots,
            mib_per_second_per_disk=get_float('hash', 'mib_per_second_per_disk',
                                             DEFAULTS['mib_per_second_per_disk']),
            hash_buffer_mib=get_float('hash', 'hash_buffer_mib',
                                      DEFAULTS['hash_buffer_mib']),
            readers_per_disk=get_int('hash', 'readers_per_disk',
                                     DEFAULTS['readers_per_disk']),
            disk_readers=disk_readers,
            disk_feed_batch=get_int('hash', 'disk_feed_batch',
                                    DEFAULTS['disk_feed_batch']),
            disk_queue_buffer=get_int('hash', 'disk_queue_buffer',
                                      DEFAULTS['disk_queue_buffer']),
            concurrent_disks=get_int('hash', 'concurrent_disks',
                                     DEFAULTS['concurrent_disks']),
            hash_partial_torrents=get_bool('hash', 'hash_partial_torrents',
                                           DEFAULTS['hash_partial_torrents']),
            recheck_suspicious=get_bool('hash', 'recheck_suspicious',
                                        DEFAULTS['recheck_suspicious']),
            rescan_minutes=get_float('runtime', 'rescan_minutes',
                                     DEFAULTS['rescan_minutes']),
            tags_reconcile_minutes=get_float('runtime', 'tags_reconcile_minutes',
                                             DEFAULTS['tags_reconcile_minutes']),
            parse_concurrency=get_int('runtime', 'parse_concurrency',
                                      DEFAULTS['parse_concurrency']),
            plan_concurrency=get_int('runtime', 'plan_concurrency',
                                     DEFAULTS['plan_concurrency']),
            decoding_encodings=get_list_str('hash', 'decoding_encodings',
                                            ('utf-8', 'cp1251', 'koi8-r')),
            client_requests_per_second=get_float('runtime', 'client_requests_per_second',
                                                 DEFAULTS['client_requests_per_second']),
            client_retry_backoff=get_list_float('runtime', 'client_retry_backoff',
                                                (1.0, 3.0, 10.0)),
            log_level=get('runtime', 'log_level', DEFAULTS['log_level']).lower(),
            log_max_mb=max(0.0, get_float('runtime', 'log_max_mb',
                                          DEFAULTS['log_max_mb'])),
            upload_batch_torrents=get_int('upload', 'batch_torrents',
                                          DEFAULTS['upload_batch_torrents']),
            upload_batch_files=get_int('upload', 'batch_files',
                                       DEFAULTS['upload_batch_files']),
            upload_max_payload_kb=get_int('upload', 'max_payload_kb',
                                          DEFAULTS['upload_max_payload_kb']),
            upload_threshold=get_int('upload', 'threshold',
                                     DEFAULTS['upload_threshold']),
            upload_backoff_seconds=get_list_float('upload', 'backoff_seconds',
                                                  (30.0, 60.0, 120.0, 300.0, 600.0)),
            max_attempts=get_int('upload', 'max_attempts',
                                 DEFAULTS['max_attempts']),
            api_concurrency=get_int('upload', 'api_concurrency',
                                    DEFAULTS['api_concurrency']),
            broken_tag=get('runtime', 'broken_tag', DEFAULTS['broken_tag']),
            recheck_tag=get('runtime', 'recheck_tag', DEFAULTS['recheck_tag']),
            timezone=get('runtime', 'timezone', DEFAULTS['timezone']),
            broken_recheck_hours=get_float('runtime', 'broken_recheck_hours',
                                           DEFAULTS['broken_recheck_hours']),
            alien_recheck_hours=get_float('runtime', 'alien_recheck_hours',
                                          DEFAULTS['alien_recheck_hours']),
            backup_interval_minutes=get_float('backup', 'interval_minutes',
                                              DEFAULTS['backup_interval_minutes']),
            redownload_broken=get_bool('runtime', 'redownload_broken',
                                       DEFAULTS['redownload_broken']),
            redownload_immediately=get_bool('runtime', 'redownload_immediately',
                                             DEFAULTS['redownload_immediately']),
            verified_tag_enabled=get_bool('runtime', 'verified_tag_enabled',
                                          DEFAULTS['verified_tag_enabled']),
            verified_tag=get('runtime', 'verified_tag', DEFAULTS['verified_tag']),
            redownloaded_tag_enabled=get_bool('runtime', 'redownloaded_tag_enabled',
                                              DEFAULTS['redownloaded_tag_enabled']),
            redownloaded_tag=get('runtime', 'redownloaded_tag',
                                 DEFAULTS['redownloaded_tag']),
            redownloading_tag_enabled=get_bool('runtime', 'redownloading_tag_enabled',
                                               DEFAULTS['redownloading_tag_enabled']),
            redownloading_tag=get('runtime', 'redownloading_tag',
                                  DEFAULTS['redownloading_tag']),
            backup_dir=backup_dir,
            once=enabled(get('runtime', 'once', 'false')),
            dry_run=enabled(get('runtime', 'dry_run', 'false')),
            state_dir=state_dir,
        )

        # Fallback: если пользователь включил фичу, но не задал имя метки,
        # подставляем значение по умолчанию.
        if not cfg.broken_tag:
            cfg.broken_tag = DEFAULTS['broken_tag']
        if not cfg.verified_tag:
            cfg.verified_tag = DEFAULTS['verified_tag']
        if not cfg.redownloaded_tag:
            cfg.redownloaded_tag = DEFAULTS['redownloaded_tag']
        if not cfg.redownloading_tag:
            cfg.redownloading_tag = DEFAULTS['redownloading_tag']

        cfg._validate()
        return cfg

    def _validate(self) -> None:
        import math
        if self.mib_per_second_per_disk < 0 or not math.isfinite(self.mib_per_second_per_disk):
            raise ValueError('[hash] mib_per_second_per_disk должен быть >= 0.')
        if self.hash_buffer_mib < 1:
            raise ValueError('[hash] hash_buffer_mib должен быть >= 1.')
        if self.readers_per_disk < 1:
            raise ValueError('[hash] readers_per_disk должен быть >= 1.')
        if self.disk_feed_batch < 1:
            raise ValueError('[hash] disk_feed_batch должен быть >= 1.')
        if self.disk_queue_buffer < 1:
            raise ValueError('[hash] disk_queue_buffer должен быть >= 1.')
        if self.concurrent_disks < 0:
            raise ValueError('[hash] concurrent_disks должен быть >= 0.')
        if not self.decoding_encodings:
            raise ValueError('[hash] decoding_encodings: нужен хотя бы один codec.')
        import codecs
        for enc in self.decoding_encodings:
            try:
                codecs.lookup(enc)
            except LookupError:
                raise ValueError(f'[hash] decoding_encodings: неизвестный codec {enc!r}.') from None
        if self.client_requests_per_second < 0:
            raise ValueError('[runtime] client_requests_per_second должен быть >= 0.')
        if self.rescan_minutes <= 0:
            raise ValueError('[runtime] rescan_minutes должен быть > 0.')
        if self.tags_reconcile_minutes < 0:
            raise ValueError('[runtime] tags_reconcile_minutes должен быть >= 0.')
        if self.parse_concurrency < 0:
            raise ValueError('[runtime] parse_concurrency должен быть >= 0.')
        if self.plan_concurrency < 0:
            raise ValueError('[runtime] plan_concurrency должен быть >= 0.')
        if self.log_level not in ('debug', 'info', 'warning', 'error'):
            raise ValueError('[runtime] log_level: debug|info|warning|error.')
        if self.upload_batch_torrents < 1 or self.upload_batch_torrents > 100:
            raise ValueError('[upload] batch_torrents должен быть 1..100.')
        if self.upload_batch_files < 1 or self.upload_batch_files > 10000:
            raise ValueError('[upload] batch_files должен быть 1..10000.')
        if self.upload_max_payload_kb < 100:
            raise ValueError('[upload] max_payload_kb должен быть >= 100.')
        if self.upload_threshold < 1:
            raise ValueError('[upload] threshold должен быть >= 1.')
        if self.max_attempts < 1:
            raise ValueError('[upload] max_attempts должен быть >= 1.')
        if self.api_concurrency < 1:
            raise ValueError('[upload] api_concurrency должен быть >= 1.')
        if self.broken_recheck_hours <= 0:
            raise ValueError('[runtime] broken_recheck_hours должен быть > 0.')
        if self.alien_recheck_hours < 0:
            raise ValueError('[runtime] alien_recheck_hours должен быть >= 0.')
        if self.backup_interval_minutes < 0:
            raise ValueError('[backup] interval_minutes должен быть >= 0.')
        parse_timezone(self.timezone)
        names = [n for n in (self.broken_tag, self.recheck_tag,
                             self.verified_tag, self.redownloaded_tag,
                             self.redownloading_tag) if n]
        if len(set(names)) != len(names):
            raise ValueError('[runtime] имена меток (broken_tag, recheck_tag, '
                             'verified_tag, redownloaded_tag, '
                             'redownloading_tag) должны различаться.')
        if any(',' in n for n in names):
            raise ValueError('[runtime] имя метки не может содержать запятую.')
        if self.proxy.enabled:
            if self.proxy.kind not in ('HTTP', 'SOCKS4', 'SOCKS4A',
                                        'SOCKS5', 'SOCKS5H'):
                raise ValueError('[proxy] type: HTTP, SOCKS4/4A или SOCKS5/5H.')
            if not self.proxy.host:
                raise ValueError('[proxy] host обязателен при enabled = true.')
            if not 1 <= self.proxy.port <= 65535:
                raise ValueError('[proxy] port должен быть 1..65535 при enabled = true.')

    def write_settings_ini(self, path: Path) -> None:
        """Сгенерировать новый settings.ini (первый запуск / миграция
        из config.ini). Комментарии и дефолты для [hash], [upload],
        [runtime], [backup] берутся из _UPGRADEABLE — единого источника
        правды. Значения полей [api], [proxy] (кроме remote_dns),
        [client-N] — реальные, из текущего Config (config.ini).
        """
        lines: list[str] = []
        add = lines.append

        # --- Шапка ---
        add('; ============================================================================')
        add(SETTINGS_HEADER)
        add(SETTINGS_HEADER_2)
        add('; Пароли хранятся в открытом виде — ограничьте права на файл.')
        add('; ============================================================================')
        add('')

        # --- [api] ---
        add('[api]')
        add('url = ' + quote_ini_value(self.api_url))
        add(f'user_id = {self.user_id}')
        add('api_key = ' + quote_ini_value(self.api_key))
        add(f'timeout = {self.api_timeout:g}')
        add('')

        # --- [proxy] ---
        # enabled/type/host/port/login/password — реальные значения.
        # remote_dns — из _UPGRADEABLE (в config.ini его нет).
        add('[proxy]')
        add(f'enabled = {"true" if self.proxy.enabled else "false"}')
        add(f'type = {self.proxy.kind}')
        add('host = ' + quote_ini_value(self.proxy.host))
        add(f'port = {self.proxy.port}')
        add('login = ' + quote_ini_value(self.proxy.login))
        add('password = ' + quote_ini_value(self.proxy.password))
        rd_key, rd_default, rd_comments = _UPGRADEABLE['proxy'][0]
        for c in rd_comments:
            add(c)
        add(f'remote_dns = {rd_default}')
        add('')

        # --- [client-N] ---
        for client in self.clients:
            lines.extend(client_section_lines(client))
            add('')

        # --- [hash], [upload], [runtime], [backup] ---
        # Значения и комментарии — из _UPGRADEABLE. Правьте _UPGRADEABLE,
        # а не dataclass/DEFAULTS. DEFAULTS — fallback для чтения settings.ini.
        for section in ('hash', 'upload', 'runtime', 'backup'):
            add(f'[{section}]')
            for key, default, comments in _UPGRADEABLE[section]:
                for c in comments:
                    add(c)
                add(f'{key} = {default}')
            add('')

        # --- Хвост: примеры path-map / root ---
        add('; ============================================================================')
        add('; Маппинг путей: если клиент сообщает путь, которого нет локально.')
        add('; ============================================================================')
        add('; [path-map-1]')
        add('; client_id = 1')
        add('; remote = C:\\Downloads')
        add('; local = E:\\Downloads')
        add('')
        add('; Тип дисков: single — 1 поток чтения, raid — 3 потока,')
        add('; или число потоков. Windows — буква диска, Linux — любая папка')
        add('; на этом диске. Диски без строки читаются с readers_per_disk.')
        add('; Заполняется мастером настройки (hashd --setup).')
        add('; [disks]')
        add('; D = raid')
        add('')
        add('; Переопределение корня загрузок для клиентов без save_path.')
        add('; [root-1]')
        add('; client_id = 1')
        add('; local = D:\\qBittorrent\\downloads')

        _write_settings_text(path, '\n'.join(lines) + '\n')

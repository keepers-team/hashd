"""Конфигурация hashd: чтение settings.ini / config.ini, запись settings.ini."""
from __future__ import annotations

import configparser
from dataclasses import dataclass, field
import logging
import os
from pathlib import Path
import re
import sys
import time
from typing import Any
import urllib.parse


# Версия hashd — одна на всё: экран, hashd.log, --version и User-Agent
# запросов в Keepers API и qB WebAPI.
__version__ = '1.7.5'

# Самый старый Python, на котором hashd работает (zoneinfo и
# ThreadPoolExecutor.shutdown(cancel_futures=...) появились в 3.9).
PYTHON_MIN = (3, 9)
if sys.version_info < PYTHON_MIN:
    print(f'Ошибка: hashd работает только с Python '
          f'{PYTHON_MIN[0]}.{PYTHON_MIN[1]} и новее, а запущен Python '
          f'{sys.version_info[0]}.{sys.version_info[1]}. Установите '
          f'Python {PYTHON_MIN[0]}.{PYTHON_MIN[1]} или новее.',
          file=sys.stderr)
    raise SystemExit(2)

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
    upload_batch_torrents=30,
    upload_batch_files=2000,
    upload_max_payload_kb=900,
    upload_threshold=1000,
    upload_backoff_seconds='15,30,45,60',
    max_attempts=5,
    broken_tag='!broken!',
    recheck_tag='Recheck',
    broken_recheck_hours=24.0,
    alien_recheck_hours=72.0,
    backup_interval_minutes=1440.0,
    redownload_broken=False,
    redownload_stall_days=5,
    redownload_immediately=False,
    verified_tag_enabled=True,
    verified_tag='Verified',
    redownloaded_tag_enabled=True,
    redownloaded_tag='Redownloaded',
    redownloading_tag_enabled=True,
    redownloading_tag='Recheck + Redownload',
    timezone='local',
    auto_update=True,
)


def _split_str(value: str) -> tuple[str, ...]:
    return tuple(x.strip() for x in value.split(',') if x.strip())


def _split_float(value: str) -> tuple[float, ...]:
    return tuple(float(x) for x in _split_str(value))


# Списки по умолчанию — из DEFAULTS, в одном месте: ими пользуются и
# Config, и чтение settings.ini (пустое значение = по умолчанию).
DEFAULT_ENCODINGS = _split_str(DEFAULTS['decoding_encodings'])
DEFAULT_BACKOFF_SECONDS = _split_float(DEFAULTS['upload_backoff_seconds'])

# Метки v1.7.1 и раньше (имена по умолчанию). Раздачи с этими метками
# получают новые имена, старые имена удаляются из списка меток клиента
# (см. Hasher._upgrade_client_tags).
OLD_VERIFIED_TAG = 'verified'
OLD_REDOWNLOADED_TAG = 'redownloaded'
OLD_REDOWNLOADING_PART = 'redownloading'


_UPGRADEABLE: dict[str, list[tuple[str, str, list[str]]]] = {
    'proxy': [
        ('remote_dns', 'true', [
            '; Где узнавать IP-адрес Keepers API по имени сервера (Для SOCKS5).',
            '; true  — На прокси-сервере.',
            '; false — На этом компьютере.',
            '; HTTP и SOCKS4 — Всегда на этом компьютере, SOCKS4A и SOCKS5H —',
            '; Всегда на прокси-сервере: Для них опция не действует.',
        ]),
    ],
    'hash': [
        ('mib_per_second_per_disk', '0', [
            '; Предел скорости чтения одной раздачи, МиБ/с (Не всего диска): Если',
            '; с диска одновременно читаются 3 раздачи (readers_per_disk, [disks]),',
            '; диск читает до 3× этого значения. 0 — Без предела.',
        ]),
        ('hash_buffer_mib', '8', [
            '; Сколько читать с диска за один раз, МиБ. 8 — Лучше всего и для',
            '; HDD, и для NVMe.',
        ]),
        ('readers_per_disk', '1', [
            '; Сколько раздач одновременно читать с одного диска (Для дисков,',
            '; которых нет в [disks]). 1 — Обычный диск, 3 — RAID.',
        ]),
        ('disk_feed_batch', '20', [
            '; Сколько раздач за раз брать из очереди проверки для одного диска.',
            '; Обычно менять не нужно.',
        ]),
        ('disk_queue_buffer', '40', [
            '; Сколько раздач держать наготове в очереди каждого диска.',
            '; Обычно менять не нужно.',
        ]),
        ('concurrent_disks', '0', [
            '; Сколько дисков читать одновременно. 0 — Все сразу.',
        ]),
        ('hash_partial_torrents', 'false', [
            '; Считать хэши и у недокачанных раздач: Только у файлов, скачанных',
            '; целиком. Полной проверки hashd у таких раздач нет.',
        ]),
        ('recheck_suspicious', 'true', [
            '; Проблемную раздачу сначала отправлять на перепроверку в qBittorrent.',
            '; true  — 100% после перепроверки: hashd считает хэши файлов и',
            ';         отправляет их в Keepers API. Меньше 100%: Перекачка (Если',
            ';         redownload_broken = true) или только метка broken_tag.',
            '; false — Без перепроверки: Раздача сразу получает broken_tag. Битые',
            ';         куски, найденные полной проверкой hashd, при',
            ';         redownload_broken = true сразу идут на перекачку.',
        ]),
        ('decoding_encodings', DEFAULTS['decoding_encodings'], [
            '; В каких кодировках читать имена файлов в .torrent, по порядку: Не',
            '; подошла одна — Пробуется следующая.',
        ]),
    ],
    'upload': [
        ('batch_torrents', '30', [
            '; Сколько раздач (batch_torrents) и файлов (batch_files) отправлять',
            '; в Keepers API одним запросом. Keepers API принимает не больше',
            '; 100 раздач и 10 000 файлов за запрос.',
        ]),
        ('batch_files', '2000', []),
        ('max_payload_kb', '900', [
            '; Наибольший размер одного запроса в Keepers API, КиБ. Если Keepers',
            '; API ответит, что запрос слишком большой, hashd сам уменьшит запросы.',
        ]),
        ('threshold', '1000', [
            '; Сколько хэшей (Один на файл) накопить, прежде чем отправить их',
            '; в Keepers API. В конце прохода отправляются все, сколько бы ни было.',
        ]),
        ('backoff_seconds', DEFAULTS['upload_backoff_seconds'], [
            '; Пауза перед повтором, если Keepers API не ответил, секунды (Каждая',
            '; не меньше 1). Первый повтор ждёт первое число, второй — Второе и',
            '; так далее, все следующие ждут последнее. Пусто — 15,30,45,60.',
        ]),
    ],
    'runtime': [
        ('rescan_minutes', '60', [
            '; Пауза между проходами, минуты: Следующий проход начинается через',
            '; столько минут после конца предыдущего.',
        ]),
        ('tags_reconcile_minutes', '2', [
            '; Как часто сверять метки в qBittorrent и следить за перепроверками',
            '; и перекачками, минуты. 0 — Только во время прохода.',
        ]),
        ('parse_concurrency', '0', [
            '; Сколько .torrent разбирать одновременно. 0 — Автоматически (32).',
        ]),
        ('plan_concurrency', '32', [
            '; Сколько раздач одновременно сопоставлять с файлами на диске перед',
            '; проверкой. 0 — Автоматически (16).',
        ]),
        ('max_attempts', '5', [
            '; Сколько раз пробовать прочитать файл, если чтение не удалось,',
            '; прежде чем пропустить его.',
        ]),
        ('client_requests_per_second', '500', [
            '; Сколько запросов в секунду отправлять в qB WebAPI каждого клиента.',
            '; 0 — Без предела. Для qBittorrent 4.x hashd всегда ставит 1: На',
            '; большей скорости такие клиенты падают.',
        ]),
        ('broken_tag', '!broken!', [
            '; Метка проблемной раздачи: Файлы не найдены или не того размера,',
            '; битые куски, ошибка в qBittorrent. Снимается, когда раздача',
            '; проверена и Keepers API принял все её хэши. Пусто — !broken!.',
        ]),
        ('recheck_tag', 'Recheck', [
            '; Метка раздачи, которая ждёт проверки или проверяется: Перепроверки',
            '; в qBittorrent или полной проверки hashd. Пусто — Не ставить.',
        ]),
        ('broken_recheck_hours', '24', [
            '; Через сколько часов снова проверять проблемную раздачу (Полная',
            '; проверка hashd). Если hashd уже сделал всё, что мог (Перепроверка,',
            '; перекачка), — Только когда раздача в qBittorrent изменится или раз',
            '; в 7 дней.',
        ]),
        ('alien_recheck_hours', '72', [
            '; Раздачи не с rutracker hashd пропускает (Список в alien.log). Через',
            '; сколько часов разбирать их .torrent снова. 0 — Не разбирать снова.',
        ]),
        ('redownload_broken', 'false', [
            '; Перекачивать раздачу, если перепроверка или полная проверка hashd',
            '; нашла битые куски.',
            '; false — Раздача остаётся с меткой broken_tag.',
            '; true  — qBittorrent перекачивает битые куски (Один раз на раздачу).',
            ';         После 100% hashd проверяет раздачу заново.',
            '; Сколько ждать перекачку без движения, задаёт redownload_stall_days.',
        ]),
        ('redownload_stall_days', str(DEFAULTS['redownload_stall_days']), [
            '; Сколько дней перекачка может стоять без движения, прежде чем hashd',
            '; перестанет её ждать: Остаётся только broken_tag. Считается только',
            '; время, пока раздача запущена. Любое движение начинает счёт заново,',
            '; и hashd снова ждёт. Целое число дней от 1 или -1 — Без срока.',
            '; Если срок увеличить, перекачки, которые стоят меньше нового срока,',
            '; снова ждут.',
        ]),
        ('redownload_immediately', 'false', [
            '; Отправлять проблемную раздачу на перепроверку и перекачку сразу, а',
            '; не в конце прохода. Проверка файлов hashd при этом не ждёт. Итог',
            '; перепроверки hashd узнаёт раз в tags_reconcile_minutes. Работает',
            '; только при redownload_broken = true.',
            '; false — Перепроверки идут в конце прохода.',
        ]),
        ('verified_tag_enabled', 'true', [
            '; Ставить метку verified_tag раздачам, которые прошли полную проверку',
            '; hashd или перепроверку в qBittorrent и все хэши которых принял',
            '; Keepers API. Снятая вручную или пропавшая при переносе раздачи',
            '; метка возвращается сама.',
        ]),
        ('verified_tag', 'Verified', [
            '; Имя метки для проверенных раздач.',
        ]),
        ('redownloaded_tag_enabled', 'true', [
            '; Ставить метку redownloaded_tag (Вместе с broken_tag), когда перекачка',
            '; дошла до 100%: Раздача ждёт полной проверки hashd и приёма хэшей',
            '; Keepers API. Потом обе метки снимаются и ставится verified_tag.',
            '; Действует только при redownload_broken = true.',
        ]),
        ('redownloaded_tag', 'Redownloaded', [
            '; Имя метки для перекачанных раздач, ждущих проверки.',
        ]),
        ('redownloading_tag_enabled', 'true', [
            '; Ставить метку redownloading_tag, пока раздача перекачивается',
            '; (Вместе с broken_tag, вместо recheck_tag). Действует только при',
            '; redownload_broken = true.',
        ]),
        ('redownloading_tag', 'Recheck + Redownload', [
            '; Имя метки для перекачиваемых раздач.',
        ]),
        ('log_level', 'info', [
            '; Подробность лога: debug — Всё · info — Обычная · warning — Только',
            '; предупреждения и ошибки · error — Только ошибки.',
        ]),
        ('log_max_mb', '50', [
            '; Наибольший размер hashd.log, МиБ. Когда он больше, файл',
            '; переименовывается в hashd.log.1 (Прежний hashd.log.1 удаляется),',
            '; и лог начинается заново. 0 — Без предела.',
        ]),
        ('timezone', 'local', [
            '; Часовой пояс для времени в логах и на экране.',
            '; local — Как в системе (С переходом на летнее время).',
            '; Смещение — Например +03:00, -05:30 или UTC.',
            '; Имя пояса — Например Europe/Moscow (На Windows нужен пакет tzdata:',
            '; python -m pip install tzdata).',
        ]),
        ('auto_update', 'true', [
            '; Обновлять hashd самому. Проверка — При запуске и раз в сутки после',
            '; прохода. Новая версия скачивается с GitHub, проверяется и',
            '; запускается вместо прежней.',
            '; false — Только сообщать о новой версии.',
        ]),
        ('once', 'false', [
            '; true — Сделать один проход и выйти (Для запуска по расписанию).',
        ]),
        ('dry_run', 'false', [
            '; true — Проверять раздачи и считать хэши, но не отправлять их',
            '; в Keepers API.',
        ]),
        ('state_dir', '', [
            '; Папка базы hashd (state.sqlite).',
            '; Пусто — <папка settings.ini>/hashd-state.',
        ]),
    ],
    'backup': [
        ('interval_minutes', '1440', [
            '; Как часто сохранять копию базы (state.sqlite), минуты. 0 — Не',
            '; сохранять. Копия делается, только если база изменилась после',
            '; прошлой копии.',
        ]),
        ('dir', '', [
            '; Папка для копии базы (state-backup.sqlite). Пусто — Папка backups',
            '; рядом с state.sqlite.',
        ]),
    ],
}

# Опции, которых больше нет: при запуске они уходят из settings.ini.
_REMOVED_KEYS: dict[str, list[str]] = {
    'runtime': ['pending_threshold', 'client_retry_backoff'],
    'upload': ['api_concurrency'],
}

# Опции, сменившие секцию: (откуда, куда, имя). Значение пользователя
# переносится вместе с опцией (один раз — потом в старой секции её нет).
_MOVED_KEYS: tuple[tuple[str, str, str], ...] = (
    ('upload', 'runtime', 'max_attempts'),
)

# Переход на v1.7.2 делается один раз: settings.ini ещё без [runtime]
# timezone (её добавляет v1.7.2), и база hashd не отмечена как прошедшая
# этот шаг (своя отметка в базе, см. hashd.SETTINGS_V172_KEY: удалённая
# вручную строка timezone шаг не повторяет). Значения, равные прежним
# умолчаниям, получают новые; выбранные пользователем остаются.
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


# Шапка settings.ini и пояснения к примерам в конце файла.
SETTINGS_HEADER = (
    '; Настройки hashd. Клиентов ([client-N]) hashd каждый проход берёт',
    '; из config.ini WebTLO, если он лежит рядом с hashd.py. Остальные',
    '; значения ваши: hashd их не меняет, только дописывает новые опции.',
)
SETTINGS_PASSWORDS = ('; Пароли хранятся открытым текстом: Закройте доступ '
                      'к файлу для других.')
SETTINGS_PATH_MAP = (
    '; Замена путей: Если qBittorrent видит папки по другому пути, чем hashd',
    '; (Например, клиент в Docker или на другом компьютере), remote — Путь',
    '; в qBittorrent, local — Тот же путь для hashd.',
)
SETTINGS_DISKS = (
    '; Сколько раздач одновременно читать с диска: single — 1 (Обычный',
    '; диск), raid — 3 (RAID-массив) или число. Слева на Windows — Буква',
    '; диска, на Linux — Любая папка на этом диске. Для дисков, которых',
    '; здесь нет, берётся readers_per_disk. Секцию заполняет мастер',
    '; настройки (python hashd.py --setup).',
)
SETTINGS_ROOT = (
    '; Папка загрузок клиента для hashd: Заменяет save_path всех раздач',
    '; этого клиента. Нужна, если qBittorrent не сообщает save_path.',
)
# Прежние тексты шапки и пояснений (строки подряд, как их писали прежние
# версии) → текущие: при каждом запуске в settings.ini они заменяются.
_OLD_HEADERS: tuple[tuple[tuple[str, ...], tuple[str, ...]], ...] = (
    # v1.7.3
    (('; Настройки hashd. Клиенты ([client-N]) следуют за config.ini WebTLO,',
      '; если он лежит рядом; остальное — ваши значения, hashd их не меняет.'),
     SETTINGS_HEADER),
    # v1.7.2 и раньше
    (('; Настройки hashd. Редактируйте только этот файл; '
      'config.ini не перечитывается.',),
     SETTINGS_HEADER),
    # v1.7.3 и раньше
    (('; Пароли хранятся в открытом виде — ограничьте права на файл.',),
     (SETTINGS_PASSWORDS,)),
    (('; Маппинг путей: если клиент сообщает путь, которого нет локально.',),
     SETTINGS_PATH_MAP),
    (('; Тип дисков: single — 1 поток чтения, raid — 3 потока,',
      '; или число потоков. Windows — буква диска, Linux — любая папка',
      '; на этом диске. Диски без строки читаются с readers_per_disk.',
      '; Заполняется мастером настройки (hashd --setup).'),
     SETTINGS_DISKS),
    (('; Переопределение корня загрузок для клиентов без save_path.',),
     SETTINGS_ROOT),
    # [disks], записанная мастером настройки v1.7.2 / v1.7.3
    (('; Тип дисков: single — 1 поток чтения, raid — 3 потока, или число.',
      '; Windows — буква диска, Linux — любая папка на этом диске.',
      '; Диски без строки читаются с readers_per_disk. Мастер: hashd --setup.'),
     SETTINGS_DISKS),
)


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
    for old, new in _OLD_HEADERS:
        n = len(old)
        for i in range(len(lines) - n + 1):
            if tuple(ln.rstrip() for ln in lines[i:i + n]) == old:
                lines[i:i + n] = list(new)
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


@dataclass
class SettingsUpgrade:
    """Что изменилось в settings.ini при запуске."""
    added: int = 0
    removed: int = 0
    changed: int = 0
    comments: int = 0
    # Перенесённые опции: (откуда, куда, имя, значение).
    moved: list[tuple[str, str, str, str]] = field(default_factory=list)


def upgrade_settings_ini(path: Path, v172_done: bool = False
                         ) -> SettingsUpgrade:
    """Каждый запуск: дополнить settings.ini недостающими опциями, удалить
    устаревшие, перенести опции, сменившие секцию (со значением
    пользователя), обновить комментарии (значения пользователя остаются).
    При переходе на v1.7.2 (нет [runtime] timezone и v172_done = False) —
    новые значения по умолчанию (см. _upgrade_values_v172)."""
    result = SettingsUpgrade()
    if not path.exists():
        return result
    text = path.read_text(encoding='utf-8')
    lines = text.split('\n')
    section_re = re.compile(r'^\s*\[([^\]\s]+)\]\s*(?:[;#].*)?$')
    key_re = re.compile(r'^\s*([a-zA-Z_][a-zA-Z0-9_]*)\s*=')
    value_re = re.compile(r'^\s*[A-Za-z_][A-Za-z0-9_]*\s*=\s*(.*?)\s*$')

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
    marker_sec, marker_key = _V172_MARKER
    if not v172_done and marker_key not in sections.get(marker_sec, set()):
        result.changed = _upgrade_values_v172(lines, section_re, key_re)
        sections, section_end = _scan_sections(lines)

    # Устаревшие опции уходят; перенесённые уходят из прежней секции, их
    # значение остаётся для новой.
    drop: dict[str, set[str]] = {sec: set(keys)
                                 for sec, keys in _REMOVED_KEYS.items()}
    moving: dict[tuple[str, str], str] = {}
    for old_sec, new_sec, key in _MOVED_KEYS:
        drop.setdefault(old_sec, set()).add(key)
        moving[(old_sec, key)] = new_sec
    carried: dict[tuple[str, str], str] = {}
    lines_to_delete: set[int] = set()
    cur_sec: str | None = None
    for i, line in enumerate(lines):
        m = section_re.match(line)
        if m:
            cur_sec = m.group(1)
            continue
        km = key_re.match(line)
        if not km or cur_sec not in drop:
            continue
        key = km.group(1).lower()
        if key not in drop[cur_sec]:
            continue
        start = _find_comment_block_start(lines, i)
        lines_to_delete.update(range(start, i + 1))
        new_sec = moving.get((cur_sec, key))
        if new_sec is None or key in sections.get(new_sec, set()):
            # Устаревшая — или уже есть в новой секции (Её значение главное).
            result.removed += 1
            continue
        vm = value_re.match(line)
        value = vm.group(1) if vm else ''
        carried[(new_sec, key)] = value
        result.moved.append((cur_sec, new_sec, key, ini_value(value)))
    if lines_to_delete:
        lines = [ln for i, ln in enumerate(lines) if i not in lines_to_delete]
        sections, section_end = _scan_sections(lines)

    def entry_lines(section: str, key: str, default: str,
                    comments: list[str]) -> list[str]:
        value = carried.get((section, key), default)
        return [*comments, f'{key} = {value}']

    insertions: list[tuple[int, list[str]]] = []
    appended: list[str] = []
    for section, entries in _UPGRADEABLE.items():
        if section not in sections:
            block = ['', f'[{section}]']
            for key, default, comments in entries:
                block.extend(entry_lines(section, key, default, comments))
            appended.extend(block)
            result.added += sum(1 for k, _d, _c in entries
                                if (section, k) not in carried)
        else:
            existing = sections[section]
            missing = [(k, d, c) for k, d, c in entries
                       if k.lower() not in existing]
            if not missing:
                continue
            block: list[str] = []
            for key, default, comments in missing:
                block.extend(entry_lines(section, key, default, comments))
            result.added += sum(1 for k, _d, _c in missing
                                if (section, k) not in carried)
            insertions.append((section_end[section], block))
    insertions.sort(key=lambda x: -x[0])
    for idx, block in insertions:
        lines[idx:idx] = block
    if appended:
        lines.extend(appended)
    result.comments = _refresh_comments(lines, section_re, key_re)
    if (result.added or result.removed or result.changed or result.comments
            or result.moved):
        _write_settings_text(path, '\n'.join(lines))
    return result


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
        raise ValueError(f'[disks] {value!r}: Нужно single, raid или число '
                         f'раздач (От 1).') from None
    if n < 1:
        raise ValueError(f'[disks] {value!r}: Число должно быть не меньше 1.')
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
            raise ValueError(f'[runtime] timezone = {raw}: Смещение должно '
                             f'быть от −14:00 до +14:00.')
        delta = _dt.timedelta(hours=hours, minutes=minutes)
        return _dt.timezone(-delta if m.group(1) == '-' else delta)
    import zoneinfo
    try:
        return zoneinfo.ZoneInfo(raw)
    except (zoneinfo.ZoneInfoNotFoundError, ValueError):
        import importlib.util
        if importlib.util.find_spec('tzdata') is None:
            raise ValueError(
                f'[runtime] timezone = {raw}: Для имён поясов нужен пакет '
                f'tzdata. Установите: python -m pip install tzdata\n'
                f'Или укажите local либо смещение, например +03:00.'
            ) from None
        raise ValueError(f'[runtime] timezone = {raw}: Неизвестный пояс. '
                         f'Например: Europe/Moscow, +03:00, local.') from None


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


def webtlo_clients(parser: configparser.ConfigParser, warn: bool = False,
                   skipped: list[tuple[str, str]] | None = None
                   ) -> list[ClientConfig]:
    """Клиенты qBittorrent из config.ini WebTLO так, как их видит WebTLO:
    секции torrent-client-1 … torrent-client-<[other] qt> (секции дальше
    qt WebTLO оставляет от удалённых клиентов). Номер клиента — ключ id
    секции (WebTLO нумерует секции заново при удалении клиента, id
    остаётся); нет id — номер секции. Исключённые в WebTLO (exclude) тоже:
    hashd проверяет и их раздачи. skipped — сюда пропущенные клиенты:
    (имя, причина)."""
    def get(section: str, key: str, default: str = '') -> str:
        return ini_value(parser.get(section, key, fallback=default))

    try:
        qt = int(get('other', 'qt', '0') or 0)
    except ValueError:
        raise ValueError('config.ini: В [other] qt должно быть целое число.') from None
    clients: list[ClientConfig] = []
    for index in range(1, qt + 1):
        section = f'torrent-client-{index}'
        if not parser.has_section(section):
            continue
        kind = get(section, 'client', 'utorrent').lower()
        if kind != 'qbittorrent':
            if skipped is not None:
                skipped.append((get(section, 'comment') or f'Клиент {index}',
                                'Не qBittorrent'))
            if warn:
                log.warning('Клиент %s (Секция %s) пропущен: hashd работает '
                            'только с qBittorrent.', kind, section)
            continue
        raw_id = get(section, 'id').strip()
        cid = int(raw_id) if raw_id.isdigit() and int(raw_id) > 0 else index
        hostname = get(section, 'hostname').strip()
        if not hostname or any(ch in hostname for ch in '/@?#'):
            raise ValueError(f'{section}: В hostname нужно имя или IP-адрес.')
        if ':' in hostname and not hostname.startswith('['):
            hostname = '[' + hostname + ']'
        secure = enabled(get(section, 'ssl', '0'))
        try:
            port = int(get(section, 'port', '0') or 0) or (443 if secure else 80)
        except ValueError:
            raise ValueError(f'{section}: В port нужно целое число.') from None
        if not 1 <= port <= 65535:
            raise ValueError(f'{section}: Порт должен быть от 1 до 65535.')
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
    decoding_encodings: tuple[str, ...] = DEFAULT_ENCODINGS
    client_requests_per_second: float = DEFAULTS['client_requests_per_second']
    log_level: str = DEFAULTS['log_level']
    log_max_mb: float = DEFAULTS['log_max_mb']
    upload_batch_torrents: int = DEFAULTS['upload_batch_torrents']
    upload_batch_files: int = DEFAULTS['upload_batch_files']
    upload_max_payload_kb: int = DEFAULTS['upload_max_payload_kb']
    upload_threshold: int = DEFAULTS['upload_threshold']
    upload_backoff_seconds: tuple[float, ...] = DEFAULT_BACKOFF_SECONDS
    max_attempts: int = DEFAULTS['max_attempts']
    broken_tag: str = DEFAULTS['broken_tag']
    recheck_tag: str = DEFAULTS['recheck_tag']
    timezone: str = DEFAULTS['timezone']
    broken_recheck_hours: float = DEFAULTS['broken_recheck_hours']
    alien_recheck_hours: float = DEFAULTS['alien_recheck_hours']
    backup_interval_minutes: float = DEFAULTS['backup_interval_minutes']
    redownload_broken: bool = DEFAULTS['redownload_broken']
    # Дней без движения перекачки до «hashd перестал ждать»; -1 — без срока.
    redownload_stall_days: int = DEFAULTS['redownload_stall_days']
    redownload_immediately: bool = DEFAULTS['redownload_immediately']
    verified_tag_enabled: bool = DEFAULTS['verified_tag_enabled']
    verified_tag: str = DEFAULTS['verified_tag']
    redownloaded_tag_enabled: bool = DEFAULTS['redownloaded_tag_enabled']
    redownloaded_tag: str = DEFAULTS['redownloaded_tag']
    redownloading_tag_enabled: bool = DEFAULTS['redownloading_tag_enabled']
    redownloading_tag: str = DEFAULTS['redownloading_tag']
    backup_dir: Path | None = None
    auto_update: bool = DEFAULTS['auto_update']
    once: bool = False
    dry_run: bool = False
    state_dir: Path | None = None
    # Не из файла: где лежат settings.ini и config.ini WebTLO (клиентов
    # hashd берёт из config.ini WebTLO; None — сравнивать не с чем).
    settings_path: Path | None = None
    webtlo_path: Path | None = None

    @property
    def stall_limit_seconds(self) -> float | None:
        """Сколько секунд работы перекачка может стоять без движения;
        None — без срока (redownload_stall_days = -1)."""
        if self.redownload_stall_days < 0:
            return None
        return self.redownload_stall_days * 86400.0

    @property
    def stall_limit_text(self) -> str:
        """«5 д» или «без срока» — для экрана и waiting.log."""
        if self.redownload_stall_days < 0:
            return 'без срока'
        return f'{self.redownload_stall_days} д'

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
            raise ValueError('В config.ini не указан адрес Keepers API.')
        host = host if '://' in host else 'https://' + host
        api_url = host.rstrip('/') + '/krs/api/v1/'
        parsed = urllib.parse.urlsplit(api_url)
        if parsed.scheme not in ('http', 'https') or not parsed.hostname or parsed.username:
            raise ValueError('Неверный адрес Keepers API в config.ini.')
        try:
            user_id = int(get('torrent-tracker', 'user_id', '0'))
        except ValueError:
            raise ValueError('config.ini: В user_id должно быть целое число.') from None
        api_key = get('torrent-tracker', 'api_key')
        if user_id <= 0 or not api_key:
            raise ValueError('config.ini: Нужны user_id и api_key.')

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
                raise ValueError('[proxy] port: Нужно целое число.') from None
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
                raise ValueError(f'[{section}] {key}: Нужно целое число, а указано {raw!r}.') from None

        def get_float(section: str, key: str, default: float) -> float:
            raw = get(section, key, str(default))
            if not raw:
                return default
            try:
                return float(raw)
            except ValueError:
                raise ValueError(f'[{section}] {key}: Нужно число, а указано {raw!r}.') from None

        def get_bool(section: str, key: str, default: bool) -> bool:
            raw = get(section, key, 'true' if default else 'false')
            return enabled(raw)

        def get_list_float(section: str, key: str,
                           default: tuple[float, ...]) -> tuple[float, ...]:
            try:
                values = _split_float(get(section, key))
            except ValueError:
                raise ValueError(f'[{section}] {key}: Нужен список чисел через запятую.') from None
            return values or default

        def get_list_str(section: str, key: str,
                         default: tuple[str, ...]) -> tuple[str, ...]:
            return _split_str(get(section, key)) or default

        if not parser.has_section('api'):
            raise ValueError('В settings.ini нет секции [api].')
        api_url = get('api', 'url').rstrip('/') + '/'
        parsed = urllib.parse.urlsplit(api_url)
        if parsed.scheme not in ('http', 'https') or not parsed.hostname:
            raise ValueError('[api] url: Неверный адрес Keepers API.')
        user_id = get_int('api', 'user_id', 0)
        api_key = get('api', 'api_key')
        if user_id <= 0 or not api_key:
            raise ValueError('[api]: Нужны user_id (Больше 0) и api_key.')

        clients: list[ClientConfig] = []
        for section in parser.sections():
            m = re.fullmatch(r'client-(\d+)', section)
            if not m:
                continue
            cid = int(m.group(1))
            host = get(section, 'host').strip()
            if not host or any(c in host for c in '/@?#'):
                raise ValueError(f'[{section}] host: Нужно имя или IP-адрес.')
            if ':' in host and not host.startswith('['):
                host = '[' + host + ']'
            ssl = enabled(get(section, 'ssl', 'false'))
            port = get_int(section, 'port', 0) or (443 if ssl else 80)
            if not 1 <= port <= 65535:
                raise ValueError(f'[{section}] port: Нужно число от 1 до 65535.')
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
                raise ValueError(f'[{section}]: Нужны client_id (Больше 0), remote и local.')
            if (cid, remote) in seen_maps:
                raise ValueError(f'[{section}]: Замена пути {remote} для клиента {cid} уже есть.')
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
                raise ValueError(f'[{section}]: Нужны client_id (Больше 0) и local.')
            if cid in roots:
                raise ValueError(f'[{section}]: Для клиента {cid} [root-N] уже задан.')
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
                                            DEFAULT_ENCODINGS),
            client_requests_per_second=get_float('runtime', 'client_requests_per_second',
                                                 DEFAULTS['client_requests_per_second']),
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
                                                  DEFAULT_BACKOFF_SECONDS),
            # До v1.7.4 опция была в [upload]; переносится при запуске.
            max_attempts=get_int('runtime' if parser.has_option(
                                     'runtime', 'max_attempts') else 'upload',
                                 'max_attempts', DEFAULTS['max_attempts']),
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
            redownload_stall_days=get_int('runtime', 'redownload_stall_days',
                                          DEFAULTS['redownload_stall_days']),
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
            auto_update=get_bool('runtime', 'auto_update',
                                 DEFAULTS['auto_update']),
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
            raise ValueError('[hash] mib_per_second_per_disk: Нужно число не меньше 0.')
        if self.hash_buffer_mib < 1:
            raise ValueError('[hash] hash_buffer_mib: Нужно число не меньше 1.')
        if self.readers_per_disk < 1:
            raise ValueError('[hash] readers_per_disk: Нужно число не меньше 1.')
        if self.disk_feed_batch < 1:
            raise ValueError('[hash] disk_feed_batch: Нужно число не меньше 1.')
        if self.disk_queue_buffer < 1:
            raise ValueError('[hash] disk_queue_buffer: Нужно число не меньше 1.')
        if self.concurrent_disks < 0:
            raise ValueError('[hash] concurrent_disks: Нужно число не меньше 0.')
        if not self.decoding_encodings:
            raise ValueError('[hash] decoding_encodings: Нужна хотя бы одна кодировка.')
        import codecs
        for enc in self.decoding_encodings:
            try:
                codecs.lookup(enc)
            except LookupError:
                raise ValueError(f'[hash] decoding_encodings: Неизвестная кодировка {enc!r}.') from None
        if self.client_requests_per_second < 0:
            raise ValueError('[runtime] client_requests_per_second: Нужно число не меньше 0.')
        if self.rescan_minutes <= 0:
            raise ValueError('[runtime] rescan_minutes: Нужно число больше 0.')
        if self.tags_reconcile_minutes < 0:
            raise ValueError('[runtime] tags_reconcile_minutes: Нужно число не меньше 0.')
        if self.parse_concurrency < 0:
            raise ValueError('[runtime] parse_concurrency: Нужно число не меньше 0.')
        if self.plan_concurrency < 0:
            raise ValueError('[runtime] plan_concurrency: Нужно число не меньше 0.')
        if self.log_level not in ('debug', 'info', 'warning', 'error'):
            raise ValueError('[runtime] log_level: Нужно debug, info, warning или error.')
        if self.upload_batch_torrents < 1 or self.upload_batch_torrents > 100:
            raise ValueError('[upload] batch_torrents: Нужно число от 1 до 100.')
        if self.upload_batch_files < 1 or self.upload_batch_files > 10000:
            raise ValueError('[upload] batch_files: Нужно число от 1 до 10 000.')
        if self.upload_max_payload_kb < 100:
            raise ValueError('[upload] max_payload_kb: Нужно число не меньше 100.')
        if self.upload_threshold < 1:
            raise ValueError('[upload] threshold: Нужно число не меньше 1.')
        if not all(math.isfinite(v) and v >= 1
                   for v in self.upload_backoff_seconds):
            raise ValueError('[upload] backoff_seconds: Нужны числа не меньше 1 '
                             'через запятую (Секунды).')
        if self.max_attempts < 1:
            raise ValueError('[runtime] max_attempts: Нужно число не меньше 1.')
        if self.redownload_stall_days < 1 and self.redownload_stall_days != -1:
            raise ValueError('[runtime] redownload_stall_days: Нужно целое число '
                             'дней не меньше 1 или -1 (Без срока).')
        if self.broken_recheck_hours <= 0:
            raise ValueError('[runtime] broken_recheck_hours: Нужно число больше 0.')
        if self.alien_recheck_hours < 0:
            raise ValueError('[runtime] alien_recheck_hours: Нужно число не меньше 0.')
        if self.backup_interval_minutes < 0:
            raise ValueError('[backup] interval_minutes: Нужно число не меньше 0.')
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
                raise ValueError('[proxy] type: Нужно HTTP, SOCKS4, SOCKS4A, SOCKS5 или SOCKS5H.')
            if not self.proxy.host:
                raise ValueError('[proxy] host: Нужен, когда enabled = true.')
            if not 1 <= self.proxy.port <= 65535:
                raise ValueError('[proxy] port: Нужно число от 1 до 65535, когда enabled = true.')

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
        lines.extend(SETTINGS_HEADER)
        add(SETTINGS_PASSWORDS)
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
        _key, rd_default, rd_comments = _UPGRADEABLE['proxy'][0]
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
        lines.extend(SETTINGS_PATH_MAP)
        add('; ============================================================================')
        add('; [path-map-1]')
        add('; client_id = 1')
        add('; remote = C:\\Downloads')
        add('; local = E:\\Downloads')
        add('')
        lines.extend(SETTINGS_DISKS)
        add('; [disks]')
        add('; D = raid')
        add('')
        lines.extend(SETTINGS_ROOT)
        add('; [root-1]')
        add('; client_id = 1')
        add('; local = D:\\qBittorrent\\downloads')

        _write_settings_text(path, '\n'.join(lines) + '\n')

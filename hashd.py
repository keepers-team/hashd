#!/usr/bin/env python3
"""hashd: запуск — аргументы, мастер настройки, settings.ini, логи,
обновление базы, затем Hasher. Справка для пользователя — HELP_TEXT."""
from __future__ import annotations

import configparser
import gc
import hashlib
import logging
import logging.handlers
import os
import re
import shutil
import signal
import sqlite3
import sys
import threading
import time
import urllib.parse
from collections import Counter
from concurrent.futures import ThreadPoolExecutor, as_completed
from pathlib import Path
from typing import Any

try:
    from rich.console import Console
    from rich.logging import RichHandler
    from rich.text import Text
except ImportError:
    print('Ошибка: Не установлен модуль rich, без него hashd не запускается. '
          'Установите его: python -m pip install rich',
          file=sys.stderr)
    raise SystemExit(2)

from config import (
    __version__, Config, upgrade_settings_ini, ClientConfig,
    DISK_KIND_READERS, ini_value, LogFormatter, quote_ini_value,
    set_log_timezone, SETTINGS_DISKS, SettingsUpgrade, TIME_FORMAT,
    to_log_tz, webtlo_clients, _UPGRADEABLE,
)
from core import Http, RequestError, TorrentClient
from display import format_count, format_span
from engine import Hasher, lower_priority, _short_error_msg
from matcher import map_save_path
from state import ProcessLock, State
from update import restart_hashd, update_hashd, UpdateRestart
from workers import device_of


SETTINGS_FILENAME = 'settings.ini'
CONFIG_FILENAME = 'config.ini'
BROKEN_LOG_FILENAME = 'broken.log'
ERRORS_LOG_FILENAME = 'errors.log'
ALIEN_LOG_FILENAME = 'alien.log'
MAIN_LOG_FILENAME = 'hashd.log'

log = logging.getLogger('hashd')

HELP_TEXT = """\
hashd — Проверка раздач, которые хранитель держит в qBittorrent.

hashd читает файлы раздач, проверяет их куски по .torrent и отправляет
хэши SHA-256 файлов в Keepers API. Проблемную раздачу он отправляет на
перепроверку в qBittorrent и, если это включено, на перекачку. Состояние
каждой раздачи видно по меткам hashd в qBittorrent: Verified, Recheck,
Recheck + Redownload, Redownloaded, !broken!.

Запуск:
  python hashd.py

  hashd.py лежит в папке data WebTLO, рядом с config.ini. При первом
  запуске в окне терминала открывается мастер настройки: Он создаёт
  settings.ini. Клиентов hashd каждый проход берёт из config.ini WebTLO,
  остальные настройки — В settings.ini.

Обновления:
  При запуске и раз в сутки после прохода hashd смотрит, есть ли новая
  версия, и сам переходит на неё (settings.ini, auto_update).

Параметры:
  --setup         Открыть мастер настройки и изменить settings.ini
                  (Только в окне терминала).
  --version, -V   Показать версию.
  --help, -h      Показать эту справку."""

# ASCII-art баннер: «#» = символ хэша, тематично для hash daemon.
# Ширина каждой строки — 29 символов. Подзаголовок центрирован.
_BANNER = """\
#   #  ###  ####  #   # #### 
#   # #   # #     #   # #   #
##### #####  ###  ##### #   #
#   # #   #     # #   # #   #
#   # #   # ####  #   # #### """


def print_banner(console: Console) -> None:
    """ASCII-art баннер: имя + версия. Печатается один раз при старте,
    после успешной инициализации состояния, перед началом работы."""
    console.print(f'[bold cyan]{_BANNER}[/]')
    console.print(f'[bold]      Hash Daemon[/] [bold yellow]v{__version__}[/]')
    console.print()


def script_dir() -> Path:
    """Каталог, где лежит скрипт или исполняемый файл (учитывает PyInstaller/
    frozen). Симлинки не разыменовываются: config.ini и settings.ini ищутся
    рядом с точкой входа."""
    base = Path(sys.executable) if getattr(sys, 'frozen', False) else Path(__file__)
    return base.parent.resolve()


def wait_if_tty(console: Console,
                message: str = 'Нажмите Enter, чтобы закрыть окно.') -> None:
    """Не даём окну закрыться до того, как пользователь прочтёт сообщение.
    Пауза — только в интерактивном терминале; при перенаправлении ввода/вывода
    пропускается."""
    if not (sys.stdin.isatty() and sys.stdout.isatty()):
        return
    console.print(f'\n[dim]{message}[/]')
    try:
        input()
    except (EOFError, KeyboardInterrupt):
        pass


def fatal(console: Console, message: str) -> int:
    """Вывести fatal-ошибку и, если TTY, подождать Enter. Всегда возвращает 2."""
    console.print(message, style='bold red')
    wait_if_tty(console)
    return 2


def handle_special_args(argv: list[str]) -> bool:
    """Обработка --version/-V, --help/-h и --setup. Любой другой аргумент —
    ошибка (вся конфигурация в settings.ini). Возвращает True для --setup."""
    setup = False
    for arg in argv[1:]:
        if arg == '--setup':
            setup = True
            continue
        if arg in ('--version', '-V'):
            print(__version__)
            raise SystemExit(0)
        if arg in ('--help', '-h'):
            print(HELP_TEXT)
            print(f'\nВерсия: {__version__}')
            raise SystemExit(0)
        print(f'Неизвестный параметр: {arg}\n'
              'Все настройки задаются в settings.ini рядом со скриптом.\n'
              'Можно указать только --setup, --version или --help.',
              file=sys.stderr)
        raise SystemExit(2)
    return setup


def migrate_config_to_settings(config_path: Path, settings_path: Path,
                               console: Console) -> None:
    """Первый запуск: config.ini → settings.ini. Комментарии в settings.ini
    описывают каждую опцию; при последующих запусках config.ini не читается."""
    config = Config.from_config_ini(config_path)
    config.write_settings_ini(settings_path)
    console.print(f'[green]Создан[/] [bold]{settings_path.name}[/] '
                  f'из [bold]{config_path.name}[/].')
    console.print('[dim]Список клиентов hashd берёт из config.ini WebTLO в '
                  'каждом проходе. Остальные настройки — В settings.ini.[/]\n')


def _file_handler(path: Path, level: int,
                  with_level: bool = True) -> logging.FileHandler:
    """Файл открывается при первой записи: пустой (или отсутствующий)
    файл значит, что писать было нечего."""
    handler = logging.FileHandler(path, encoding='utf-8', delay=True)
    handler.setLevel(level)
    handler.setFormatter(LogFormatter(with_level=with_level))
    return handler


def _setup_file_logger(name: str, filename: str, state_dir: Path,
                       level: int = logging.INFO,
                       handler: logging.Handler | None = None
                       ) -> logging.Logger:
    logger = logging.getLogger(name)
    logger.propagate = False
    logger.setLevel(level)
    state_dir.mkdir(parents=True, exist_ok=True, mode=0o700)
    logger.addHandler(handler or _file_handler(state_dir / filename, level,
                                               with_level=False))
    return logger


def setup_main_log(state_dir: Path, level: int, max_mb: float = 0) -> None:
    """hashd.log: всё, что hashd показывает на экране (проходы, раздачи,
    перепроверки, перекачки, старт с версией и причина каждой остановки).
    max_mb > 0: больше — файл становится hashd.log.1 (прежняя копия
    удаляется), запись идёт в новый hashd.log."""
    state_dir.mkdir(parents=True, exist_ok=True, mode=0o700)
    path = state_dir / MAIN_LOG_FILENAME
    if max_mb > 0:
        handler: logging.FileHandler = logging.handlers.RotatingFileHandler(
            path, maxBytes=int(max_mb * 1024 * 1024), backupCount=1,
            encoding='utf-8', delay=True)
        handler.setLevel(level)
        handler.setFormatter(LogFormatter(with_level=True))
    else:
        handler = _file_handler(path, level)
    logging.getLogger('hashd').addHandler(handler)


def setup_errors_log(state_dir: Path) -> logging.Logger:
    """errors.log: только настоящие ошибки — отправка в Keepers API,
    бэкап базы, сбои (log.exception / log.error в hashd)."""
    # Один обработчик (один открытый файл) на оба источника: логгер
    # hashd.errors и ERROR-записи основного логгера hashd.
    handler = _file_handler(state_dir / ERRORS_LOG_FILENAME, logging.WARNING)
    handler.addFilter(lambda record: record.name == 'hashd.errors'
                      or (record.name == 'hashd'
                          and record.levelno >= logging.ERROR))
    logger = _setup_file_logger('hashd.errors', ERRORS_LOG_FILENAME,
                                state_dir, level=logging.WARNING,
                                handler=handler)
    logging.getLogger('hashd').addHandler(handler)
    return logger


def setup_broken_log(state_dir: Path) -> logging.Logger:
    return _setup_file_logger('hashd.broken', BROKEN_LOG_FILENAME, state_dir)


def setup_alien_log(state_dir: Path) -> logging.Logger:
    return _setup_file_logger('hashd.alien', ALIEN_LOG_FILENAME, state_dir)


LOGS_CLEANED_KEY = 'logs_cleaned_v172'
# Разовый шаг settings.ini для v1.7.2 (config.upgrade_settings_ini)
# сделан: отметка в базе. LOGS_CLEANED_KEY ставит каждый запуск v1.7.2 и
# новее — по нему шаг считается сделанным и у баз v1.7.2 / v1.7.3.
SETTINGS_V172_KEY = 'settings_v172'
_OPENED_AT_RE = re.compile(r'=== hashd\.(?:broken|errors|alien): .* opened at .* ===\s*$')
_OLD_RECORD_RE = re.compile(r'^\d{4}-\d{2}-\d{2} \d{2}:\d{2}:\d{2} [A-Z]+ ')
# Настоящие ошибки в errors.log; всё остальное там — найденные
# и обработанные проблемы раздач, они уже есть в broken.log.
# Старые слова v1.7.1 («Отправка в API», «Бэкап») остаются: по ним
# узнаются строки старых логов.
_REAL_ERROR_PREFIXES = ('Отправка в API', 'HTTP 413', 'Бэкап',
                        'Отправка хэшей в Keepers API',
                        'Keepers API отклоняет', 'Резервная копия')


def cleanup_logs_v172(state_dir: Path) -> tuple[int, int]:
    """Один раз при переходе на v1.7.2: из errors.log уходят обработанные
    проблемы раздач (они есть в broken.log), настоящие ошибки остаются;
    из всех логов уходят строки «=== … opened at … ===».
    Возвращает (оставлено записей errors.log, убрано строк)."""
    removed = kept = 0
    for name in (ERRORS_LOG_FILENAME, BROKEN_LOG_FILENAME,
                 ALIEN_LOG_FILENAME):
        path = state_dir / name
        try:
            lines = path.read_text(encoding='utf-8',
                                   errors='replace').splitlines()
        except OSError:
            continue
        out: list[str] = []
        keep_record = True
        for line in lines:
            if _OPENED_AT_RE.search(line):
                removed += 1
                keep_record = False
                continue
            if name == ERRORS_LOG_FILENAME:
                m = _OLD_RECORD_RE.match(line)
                if m:
                    message = line[m.end():]
                    keep_record = message.startswith(_REAL_ERROR_PREFIXES)
                    if keep_record:
                        kept += 1
                if not keep_record:
                    removed += 1
                    continue
            out.append(line)
        if len(out) == len(lines):
            continue
        tmp = path.with_name(path.name + '.tmp')
        tmp.write_text('\n'.join(out) + ('\n' if out else ''),
                       encoding='utf-8')
        os.replace(tmp, path)
        if not out:
            path.unlink()
    return kept, removed


# --- Мастер настройки --------------------------------------------------
#
# Первый запуск в терминале и hashd --setup. Вопросы и пояснения — на
# русском, ответы — на английском; Enter принимает значение по умолчанию.
# При первом запуске настройки собираются из config.ini в памяти, а
# settings.ini записывается только на шаге 8 (Start / Save).

class SetupQuit(Exception):
    """Пользователь вышел из мастера (Quit, No на шаге 1, Ctrl+C)."""


class SetupPool(ThreadPoolExecutor):
    """Пул мастера: при Ctrl+C не запускает оставшиеся запросы и не ждёт
    их (обычный пул ждал бы ответа каждого клиента)."""

    def __exit__(self, exc_type, exc, tb):
        if exc_type is not None:
            self.shutdown(wait=False, cancel_futures=True)
            return False
        return super().__exit__(exc_type, exc, tb)


def _fmt_num(value: float) -> str:
    return f'{value:g}'


def _plural(n: int, one: str, few: str, many: str) -> str:
    """1 раздача, 2 раздачи, 5 раздач."""
    if n % 10 == 1 and n % 100 != 11:
        return one
    if 2 <= n % 10 <= 4 and not 12 <= n % 100 <= 14:
        return few
    return many


def _yes(flag: bool) -> str:
    return 'Yes' if flag else 'No'


def _ini_bool(flag: bool) -> str:
    return 'true' if flag else 'false'


def _same_value(value: str, default: str) -> bool:
    """Значение из settings.ini совпадает со значением по умолчанию
    (без учёта регистра, пробелов и записи чисел: 60 и 60.0)."""
    a = value.strip().lower().replace(' ', '')
    b = default.strip().lower().replace(' ', '')
    if a == b:
        return True
    try:
        return float(a) == float(b)
    except ValueError:
        return False


def _read_webtlo(config_path: Path) -> configparser.ConfigParser | None:
    parser = configparser.ConfigParser(interpolation=None, strict=False)
    try:
        with config_path.open(encoding='utf-8-sig') as source:
            parser.read_file(source)
    except (OSError, configparser.Error):
        return None
    return parser


def read_webtlo_login(config_path: Path) -> str:
    """Логин форума из config.ini WebTLO (только для показа на шаге 1)."""
    parser = _read_webtlo(config_path)
    if parser is None:
        return ''
    return ini_value(parser.get('torrent-tracker', 'login', fallback=''))


def read_webtlo_skipped(config_path: Path) -> list[tuple[str, str]]:
    """Клиенты WebTLO, которые hashd пропускает: [(имя, причина)] — по тем
    же правилам, что config.webtlo_clients (исключённые в WebTLO hashd
    проверяет)."""
    parser = _read_webtlo(config_path)
    if parser is None:
        return []
    skipped: list[tuple[str, str]] = []
    try:
        webtlo_clients(parser, skipped=skipped)
    except ValueError:
        pass  # ошибки config.ini уже показало чтение настроек
    return skipped


def read_webtlo_folders(config_path: Path) -> dict[int, list[str]]:
    """Папки загрузки по клиентам из config.ini WebTLO.

    У каждого раздела форума [N] есть client (значение ключа id клиента)
    и data-folder. Клиенты в hashd нумеруются так же — по id WebTLO (нет
    id — номер секции torrent-client-N). Возвращает {номер: [папки]}."""
    parser = _read_webtlo(config_path)
    if parser is None:
        return {}
    by_id: dict[str, int] = {}
    for section in parser.sections():
        m = re.fullmatch(r'torrent-client-(\d+)', section)
        if m:
            cid = ini_value(parser.get(section, 'id', fallback='')).strip()
            num = int(cid) if cid.isdigit() and int(cid) > 0 else int(m.group(1))
            by_id[cid or m.group(1)] = num
    folders: dict[int, list[str]] = {}
    for section in parser.sections():
        if not section.isdigit():
            continue
        cid = by_id.get(ini_value(parser.get(section, 'client',
                                             fallback='')))
        folder = ini_value(parser.get(section, 'data-folder',
                                      fallback='')).strip()
        if cid is None or not folder:
            continue
        known = folders.setdefault(cid, [])
        if folder not in known:
            known.append(folder)
    return {k: v for k, v in folders.items() if v}


_DRIVE_RE = re.compile(r'([A-Za-z]):')


def _client_address(client: ClientConfig) -> str:
    parsed = urllib.parse.urlsplit(client.base_url)
    if parsed.port:
        return f'{parsed.hostname}:{parsed.port}'
    return parsed.hostname or ''


def _describe_error(exc: Exception, timeout: float) -> str:
    msg = str(exc)
    low = msg.lower()
    if 'не удалось войти' in low:
        return 'неверный логин или пароль'
    if 'timeout' in low or 'таймаут' in low or 'timed out' in low:
        return f'нет ответа за {timeout:g} с'
    if 'refused' in low or 'отклон' in low or '10061' in low:
        return 'соединение отклонено'
    if 'getaddrinfo' in low or 'name or service' in low or '11001' in low:
        return 'адрес не найден'
    return _short_error_msg(msg)


def _mount_point(p: Path) -> Path:
    cur = p
    while not os.path.ismount(cur) and cur.parent != cur:
        cur = cur.parent
    return cur


def _disk_kind(readers: int) -> str:
    for kind, n in DISK_KIND_READERS.items():
        if n == readers:
            return kind
    return str(readers)


class SetupWizard:
    STEPS = 8

    def __init__(self, console, settings_path: Path, config: Config, *,
                 first_run: bool, webtlo_login: str = '',
                 webtlo_folders: dict[int, list[str]] | None = None,
                 webtlo_skipped: list[tuple[str, str]] | None = None):
        self.console = console
        self.settings_path = settings_path
        self.config = config
        self.first_run = first_run
        self.webtlo_login = webtlo_login
        self.webtlo_folders = webtlo_folders or {}
        self.webtlo_skipped = webtlo_skipped or []
        # Ответы; по умолчанию — текущие значения (при первом запуске —
        # значения по умолчанию из config.ini).
        c = config
        self.a: dict[str, Any] = dict(
            mib_per_second_per_disk=c.mib_per_second_per_disk,
            concurrent_disks=c.concurrent_disks,
            recheck_suspicious=c.recheck_suspicious,
            redownload_broken=c.redownload_broken,
            redownload_immediately=c.redownload_immediately,
            broken_tag=c.broken_tag,
            verified_tag_enabled=c.verified_tag_enabled,
            redownload_tags=(c.redownloaded_tag_enabled
                             and c.redownloading_tag_enabled),
            rescan_minutes=c.rescan_minutes,
            hash_partial_torrents=c.hash_partial_torrents,
        )
        self.disks: dict[str, int] = dict(c.disk_readers)
        # Диски, записанные как single, потому что их клиенты не ответили:
        # {ключ [disks]: [имена клиентов]}.
        self.unchecked_disks: dict[str, list[str]] = {}
        self.ok_clients: list[ClientConfig] = []
        self.failed_clients: list[ClientConfig] = []
        self.disk_count = 0
        # Списки раздач начинают читаться в фоне, как только клиент прошёл
        # проверку на шаге 2 (тем же входом), и к шагу 3 обычно готовы.
        self._prefetch: dict[int, Any] = {}
        self._prefetch_pool: ThreadPoolExecutor | None = None

    # --- ввод ------------------------------------------------------------

    def _input(self, prompt: str) -> str:
        try:
            return input(prompt).strip()
        except (EOFError, KeyboardInterrupt):
            print()
            raise SetupQuit() from None

    def explain(self, text: str) -> None:
        for line in text.split('\n'):
            self.console.print(line, style='dim', markup=False,
                               highlight=False)

    def say(self, text: str = '', style: str | None = None) -> None:
        self.console.print(text, style=style, markup=False, highlight=False)

    def ask_choice(self, question: str, options: list[str],
                   default: str) -> str:
        prompt = f'{question} {"/".join(options)} [default: {default}]: '
        if len(options) == 2:
            hint = f'Введите {options[0]} или {options[1]}.'
        else:
            hint = ('Введите ' + ', '.join(options[:-1])
                    + f' или {options[-1]}.')
        while True:
            raw = self._input(prompt)
            if not raw:
                return default
            low = raw.lower()
            exact = [o for o in options if o.lower() == low]
            if exact:
                return exact[0]
            matches = [o for o in options if o.lower().startswith(low)]
            if len(matches) == 1:
                return matches[0]
            self.say(hint, style='yellow')

    def ask_yes(self, question: str, default: bool) -> bool:
        answer = self.ask_choice(question, ['Yes', 'No'], _yes(default))
        return answer == 'Yes'

    def ask_number(self, question: str, default: float, *, minimum: float,
                   integer: bool, strictly_positive: bool = False) -> float:
        shown = str(int(default)) if integer else _fmt_num(default)
        prompt = f'{question} [default: {shown}]: '
        while True:
            raw = self._input(prompt).replace(',', '.')
            if not raw:
                return int(default) if integer else default
            try:
                value = int(raw) if integer else float(raw)
            except ValueError:
                value = None
            ok = (value is not None and value >= minimum
                  and (not strictly_positive or value > 0))
            if ok:
                return value
            if strictly_positive:
                self.say('Введите число больше 0.', style='yellow')
            elif integer:
                self.say(f'Введите целое число не меньше {int(minimum)}.',
                         style='yellow')
            else:
                self.say(f'Введите число не меньше {_fmt_num(minimum)}.',
                         style='yellow')

    def ask_text(self, question: str, default: str) -> str:
        prompt = f'{question} [default: {default}]: '
        while True:
            raw = self._input(prompt)
            if not raw:
                return default
            if ',' in raw:
                self.say('Имя метки не может содержать запятую.',
                         style='yellow')
                continue
            return raw

    def ask_retry(self, question: str) -> str:
        """Retry / Continue / Quit; Quit завершает мастер."""
        self.explain('Retry — Проверить ещё раз. Continue — Продолжить без '
                     'них. Quit — Выйти без сохранения.')
        answer = self.ask_choice(question, ['Retry', 'Continue', 'Quit'],
                                 'Retry')
        if answer == 'Quit':
            self.explain('settings.ini не сохранён.' if self.first_run
                         else 'settings.ini не изменён.')
            raise SetupQuit()
        return answer

    def header(self, n: int, title: str) -> None:
        self.say()
        self.console.print(f'[bold][{n}/{self.STEPS}] {title}[/]',
                           highlight=False)

    # --- шаги ------------------------------------------------------------

    def run(self) -> str:
        """'start' | 'save' | 'quit'."""
        try:
            while True:
                self.say('=' * 64)
                self.say(' Настройка hashd перед первым запуском' if self.first_run
                         else ' Настройка hashd (--setup)', style='bold')
                self.say(' Нажмите Enter, чтобы принять значение по умолчанию.')
                self.say('=' * 64)
                self.step_found()
                self.step_connections()
                self.step_disks()
                self.step_load()
                self.step_problems()
                self.step_tags()
                self.step_rhythm()
                action = self.step_summary()
                if action == 'Again':
                    continue
                self.save()
                return 'start' if action == 'Start' else 'save'
        except SetupQuit:
            return 'quit'
        except KeyboardInterrupt:
            # Ctrl+C во время проверки подключений или сверки дисков.
            self.say()
            self.say('Настройка прервана (Ctrl+C). Ничего не сохранено.')
            return 'quit'
        finally:
            if self._prefetch_pool is not None:
                self._prefetch_pool.shutdown(wait=False, cancel_futures=True)
                self._prefetch_pool = None

    def step_found(self) -> None:
        c = self.config
        self.header(1, 'Найденные настройки')
        self.explain('Данные взяты из config.ini WebTLO.' if self.first_run
                     else 'Данные взяты из settings.ini.')
        user = str(c.user_id)
        if self.webtlo_login:
            user += f' ({self.webtlo_login})'
        self.say(f'  Пользователь форума: {user}')
        clients = f'  Клиентов qBittorrent: {format_count(len(c.clients))}'
        if self.webtlo_skipped:
            n = len(self.webtlo_skipped)
            clients += (f' (Пропущено {n}: '
                        + ', '.join(f'{name} — {why}'
                                    for name, why in self.webtlo_skipped)
                        + ')')
        self.say(clients)
        if c.proxy.enabled:
            self.say(f'  Прокси для Keepers API: {c.proxy.kind} '
                     f'{c.proxy.host}:{c.proxy.port}')
        else:
            self.say('  Прокси для Keepers API: Нет')
        self.say(f'  Адрес Keepers API: {c.api_url}')
        if not self.ask_yes('Всё верно?', True):
            if self.first_run:
                self.explain('Исправьте настройки в WebTLO и запустите hashd '
                             'снова.\nsettings.ini не сохранён.')
            else:
                self.explain('Клиентов исправьте в WebTLO (Секции [client-N] '
                             'обновляются из config.ini WebTLO в каждом '
                             'проходе).\nКлюч и прокси исправьте в секциях '
                             '[api] и [proxy] settings.ini. Затем снова '
                             'запустите hashd --setup.\nsettings.ini не '
                             'изменён.')
            raise SetupQuit()

    def _new_client(self, cc: ClientConfig) -> TorrentClient:
        return TorrentClient(cc, self.config.client_requests_per_second)

    def _check_client(self, cc: ClientConfig) -> tuple[bool, str, Any]:
        """(ok, версия или текст ошибки, клиент). При успехе клиент
        остаётся открытым: им же читается список раздач в фоне."""
        client = self._new_client(cc)
        try:
            client.login()
            code, raw, _ = client._request_with_login('GET', 'app/version')
            version = (raw.decode('utf-8', 'replace').strip()
                       if code == 200 else '')
            return True, version, client
        except RequestError as exc:
            client.close()
            return False, _describe_error(exc, cc.timeout), None
        except Exception as exc:
            client.close()
            return (False, _short_error_msg(f'{type(exc).__name__}: {exc}'),
                    None)

    @staticmethod
    def _fetch_paths(client, timeout: float
                     ) -> tuple[dict[str, int], int, str]:
        """({папка загрузки: раздач}, всего раздач, текст ошибки).
        Один запрос torrents/info, как в обнаружении hashd."""
        try:
            rows = client._get_json('torrents/info')
            paths: dict[str, int] = {}
            if isinstance(rows, list):
                for row in rows:
                    path = row.get('save_path') or ''
                    paths[path] = paths.get(path, 0) + 1
            return paths, sum(paths.values()), ''
        except RequestError as exc:
            return {}, 0, _describe_error(exc, timeout)
        except (KeyError, TypeError, ValueError, AttributeError) as exc:
            return {}, 0, _short_error_msg(f'{type(exc).__name__}: {exc}')
        finally:
            client.close()

    def _start_prefetch(self, cc: ClientConfig, client=None) -> None:
        if self._prefetch_pool is None:
            self._prefetch_pool = ThreadPoolExecutor(
                max_workers=max(1, len(self.config.clients)),
                thread_name_prefix='wizard-list')
        old = self._prefetch.pop(cc.id, None)
        if old is not None:
            old.cancel()
        self._prefetch[cc.id] = self._prefetch_pool.submit(
            self._fetch_paths, client or self._new_client(cc), cc.timeout)

    def _check_api(self) -> tuple[bool, str]:
        c = self.config
        api = Http(c.api_url, c.api_timeout, str(c.user_id), c.api_key,
                   c.proxy.as_dict())
        try:
            code, _, _ = api.request(
                'GET', f'keeper/{c.user_id}/reports',
                query={'only_subforums_marked_as_kept': 'true',
                       'columns': 'last_seeded_time',
                       'last_update_limit_days': '1'})
        except RequestError as exc:
            return False, _describe_error(exc, c.api_timeout)
        if code in (401, 403):
            return False, f'ключ не принят (HTTP {code})'
        if code >= 500:
            return False, f'ошибка сервера (HTTP {code})'
        return True, 'В порядке (Сервер отвечает, ключ не отклонён)'

    def _client_line(self, cc: ClientConfig, text: str, width: int) -> str:
        return f'  {cc.comment:<{width}}  {_client_address(cc):<21}  {text}'

    def step_connections(self) -> None:
        c = self.config
        self.header(2, 'Проверка подключения')
        self.explain('Проверка входа в каждый клиент qBittorrent и ключа '
                     'Keepers API.')
        width = max((len(cc.comment) for cc in c.clients), default=0)
        results: dict[int, tuple[bool, str]] = {}
        pending = list(c.clients)
        api_ok: tuple[bool, str] | None = None
        while True:
            check_api = api_ok is None or not api_ok[0]
            with SetupPool(max_workers=len(pending) + 1) as ex:
                # Ключ API проверяется одновременно с клиентами.
                api_future = (ex.submit(self._check_api) if check_api
                              else None)
                futures = {ex.submit(self._check_client, cc): cc
                           for cc in pending}
                total = len(pending)
                with self.console.status(f'Проверка: 0/{total}') as status:
                    for done, fut in enumerate(as_completed(futures), 1):
                        cc = futures[fut]
                        ok, detail, client = fut.result()
                        results[cc.id] = (ok, detail)
                        if client is not None:
                            self._start_prefetch(cc, client)
                        status.update(f'Проверка: {done}/{total}')
                if api_future is not None:
                    api_ok = api_future.result()
            good = [cc for cc in c.clients if results[cc.id][0]]
            failed = [cc for cc in c.clients if not results[cc.id][0]]
            versions = Counter(results[cc.id][1] or '?' for cc in good)
            line = f'Клиенты: {len(good)} из {len(c.clients)} в порядке'
            if versions:
                line += (' (Версии qBittorrent: '
                         + ' · '.join(f'{v} — {n}' for v, n in
                                      versions.most_common()) + ')')
            self.say(line + '.')
            for cc in failed:
                self.say(self._client_line(cc, results[cc.id][1], width),
                         style='red')
            self.say(f'  Keepers API (Пользователь {c.user_id})  {api_ok[1]}',
                     style=None if api_ok[0] else 'red')
            if not failed and api_ok[0]:
                break
            question = ('Проверить эти клиенты ещё раз?' if api_ok[0]
                        else 'Проверить эти подключения ещё раз?')
            if self.ask_retry(question) == 'Continue':
                self.explain('Недоступные клиенты остаются в settings.ini: '
                             'hashd пробует подключиться к ним в каждом '
                             'проходе.')
                break
            pending = failed
            self.say()
        self.ok_clients = [cc for cc in c.clients if results[cc.id][0]]
        self.failed_clients = [cc for cc in c.clients
                               if not results[cc.id][0]]

    def _discover_disks(self) -> tuple[list[tuple[str, str, int, int]],
                                       dict[str, list[str]]]:
        """Диски для вопроса Single/Raid и диски без проверки.

        1. Папки разделов из config.ini WebTLO (data-folder) — сразу.
        2. Сверка со всеми ответившими клиентами одновременно, как в
           обнаружении hashd: полный список раздач каждого клиента. Диск
           берётся из текста пути (буква диска), диск не читается.
        Диски клиента = WebTLO + найденные в клиенте. Диски, которые есть
        только у не ответивших клиентов, не проверены.

        Возвращает ([(метка, ключ, клиентов, раздач)],
                    {ключ: [не ответившие клиенты]})."""
        labels: dict[str, tuple[str, str]] = {}
        dev_of_base: dict[tuple[int, str], str | None] = {}
        dev_of_parent: dict[str, str] = {}

        def dev_for(cid: int, folder: str) -> str | None:
            # Windows: буква диска (или сетевой ресурс) из текста пути, как
            # в device_of(). У WebTLO с подпапками у каждой раздачи своя
            # папка, поэтому диск не читается. Linux: одна проверка на
            # родительскую папку.
            k = (cid, folder)
            if k in dev_of_base:
                return dev_of_base[k]
            base = map_save_path(self.config, cid, folder)
            dev: str | None = None
            root = Path(base) if base else None
            if root is not None:
                if os.name == 'nt':
                    m = _DRIVE_RE.match(base)
                    dev = m.group(1).upper() + ':' if m else device_of(root)
                else:
                    parent = str(root.parent)
                    if parent not in dev_of_parent:
                        dev_of_parent[parent] = device_of(root.parent)
                    dev = dev_of_parent[parent]
            if dev == 'default':
                dev = None
            if dev and dev not in labels:
                if os.name == 'nt':
                    key = dev[0] if re.fullmatch(r'[A-Z]:', dev) else dev
                    labels[dev] = (dev, key)
                else:
                    mp = str(_mount_point(root.parent))
                    labels[dev] = (mp, mp)
            dev_of_base[k] = dev
            return dev

        def label(devs) -> str:
            return ', '.join(sorted(labels[d][0] for d in devs)) or '—'

        clients = self.ok_clients + self.failed_clients
        width = max((len(cc.comment) for cc in clients), default=0)

        # 1. WebTLO
        webtlo: dict[int, set[str]] = {}
        for cc in clients:
            for folder in self.webtlo_folders.get(cc.id, []):
                dev = dev_for(cc.id, folder)
                if dev:
                    webtlo.setdefault(cc.id, set()).add(dev)
        if webtlo:
            per: dict[str, int] = {}
            for devs in webtlo.values():
                for d in devs:
                    per[d] = per.get(d, 0) + 1
            n = len(webtlo)
            self.explain(
                'Диски по config.ini WebTLO (Папки разделов у '
                f'{n} {_plural(n, "клиента", "клиентов", "клиентов")}): '
                + ' · '.join(f'{labels[d][0]} — {k} '
                             f'{_plural(k, "клиент", "клиента", "клиентов")}'
                             for d, k in
                             sorted(per.items(),
                                    key=lambda x: labels[x[0]][0]))
                + '.')

        # 2. Сверка с клиентами: списки уже читаются в фоне с шага 2.
        actual: dict[int, dict[str, int]] = {}
        errors: dict[int, str] = {}
        pending = list(self.ok_clients)
        while pending:
            for cc in pending:
                if cc.id not in self._prefetch:
                    self._start_prefetch(cc)
            futures = {self._prefetch[cc.id]: cc for cc in pending}
            total = len(pending)
            ready = sum(1 for f in futures if f.done())
            with self.console.status(
                    f'Чтение списков раздач клиентов: {ready}/{total}') as status:
                for done, fut in enumerate(as_completed(futures), 1):
                    cc = futures[fut]
                    paths, _count, error = fut.result()
                    del self._prefetch[cc.id]
                    status.update(f'Чтение списков раздач клиентов: '
                                  f'{done}/{total}')
                    if error:
                        errors[cc.id] = error
                        continue
                    errors.pop(cc.id, None)
                    devs = actual.setdefault(cc.id, {})
                    for path, count in paths.items():
                        dev = dev_for(cc.id, path)
                        if dev:
                            devs[dev] = devs.get(dev, 0) + count
            failed = [cc for cc in pending if cc.id in errors]
            if not failed:
                break
            self.say('Не отдали список раздач:', style='yellow')
            for cc in failed:
                self.say(self._client_line(cc, errors[cc.id], width),
                         style='red')
            if self.ask_retry('Проверить эти клиенты ещё раз?') == 'Continue':
                break
            pending = failed

        n_torrents = sum(sum(d.values()) for d in actual.values())
        total = len(self.ok_clients)
        self.explain(
            f'Списки раздач получены от {len(actual)} из {total} '
            f'{_plural(total, "клиента", "клиентов", "клиентов")}: '
            f'{format_count(n_torrents)} '
            f'{_plural(n_torrents, "раздача", "раздачи", "раздач")}.')

        diffs = [(cc, webtlo[cc.id], set(actual[cc.id]))
                 for cc in self.ok_clients
                 if cc.id in webtlo and actual.get(cc.id)
                 and set(actual[cc.id]) != webtlo[cc.id]]
        if diffs:
            n = len(diffs)
            self.explain('Диски в клиенте и в WebTLO различаются у '
                         f'{n} {_plural(n, "клиента", "клиентов", "клиентов")} '
                         '(Учитываются диски из обоих источников):')
            for cc, w, a in diffs[:10]:
                self.explain(f'  [{cc.id}] {cc.comment}: WebTLO {label(w)}, '
                             f'в клиенте {label(a)}')
            if n > 10:
                self.explain(f'  … и ещё {n - 10}')
        elif webtlo and actual:
            self.explain('Расхождений с WebTLO нет.')

        # Ответившие клиенты: WebTLO + найденное в клиенте. Не ответившие
        # (Continue на шаге 2 или 3): только WebTLO.
        clients_of: dict[str, set[int]] = {}
        torrents_of: dict[str, int] = {}
        for cc in self.ok_clients:
            if cc.id not in actual:
                continue
            for d in webtlo.get(cc.id, set()) | set(actual[cc.id]):
                clients_of.setdefault(d, set()).add(cc.id)
            for d, count in actual[cc.id].items():
                torrents_of[d] = torrents_of.get(d, 0) + count
        silent = [cc for cc in clients if cc.id not in actual]
        unchecked: dict[str, list[str]] = {}
        for cc in silent:
            for d in sorted(webtlo.get(cc.id, set())):
                if d not in clients_of:
                    unchecked.setdefault(d, []).append(cc.comment)
        for cc in silent:
            mine = sorted(d for d in webtlo.get(cc.id, set())
                          if d not in clients_of)
            if not mine:
                continue
            names = ', '.join(labels[d][0] for d in mine)
            if len(mine) == 1:
                text = (f'его диск {names} из WebTLO будет читаться\n'
                        'как Single (1 поток).')
            else:
                text = (f'его диски {names} из WebTLO будут читаться\n'
                        'как Single (1 поток).')
            self.explain(f'{cc.comment} не ответил, поэтому {text} '
                         'Изменить позже: hashd --setup.')
        found = sorted(((labels[d][0], labels[d][1], len(c),
                         torrents_of.get(d, 0))
                        for d, c in clients_of.items()), key=lambda x: x[0])
        return found, {labels[d][1]: names for d, names in unchecked.items()}

    def step_disks(self) -> None:
        self.header(3, 'Диски')
        found, unchecked = self._discover_disks()
        self.unchecked_disks = unchecked
        for key in unchecked:
            self.disks[key] = DISK_KIND_READERS['single']
        self.disk_count = len(found) + len(unchecked)
        if not found:
            if not unchecked:
                self.explain('Диски не найдены. Типы дисков можно указать '
                             'позже: hashd --setup\nили секция [disks] в '
                             'settings.ini.')
            return
        self.explain(f'Найдено дисков: {len(found)}.')
        self.explain('С RAID-массива hashd читает 3 раздачи одновременно, '
                     'с одиночного\nдиска — 1. На одиночном диске лишние '
                     'потоки только замедляют чтение.')
        for label, key, n_clients, n_torrents in found:
            self.say()
            line = (f'Диск {label} — {format_count(n_clients)} '
                    f'{_plural(n_clients, "клиент", "клиента", "клиентов")}')
            if n_torrents:
                line += (f', {format_count(n_torrents)} '
                         f'{_plural(n_torrents, "раздача", "раздачи", "раздач")}')
            self.say(line + '.')
            current = self.disks.get(key)
            default = ('Raid' if current is not None and current >= 2
                       else 'Single')
            answer = self.ask_choice(
                f'Диск {label}: Одиночный или RAID-массив?',
                ['Single', 'Raid'], default)
            self.disks[key] = DISK_KIND_READERS[answer.lower()]

    def step_load(self) -> None:
        a = self.a
        self.header(4, 'Нагрузка на диски')
        self.explain('Предел скорости чтения одного потока, МБ/с. '
                     'С RAID (3 потока) hashd\nчитает до 3× этого значения. '
                     '0 — Без ограничения.')
        a['mib_per_second_per_disk'] = self.ask_number(
            'Ограничение на поток, МБ/с?', a['mib_per_second_per_disk'],
            minimum=0, integer=False)
        self.say()
        now = (f' (Найдено дисков: {self.disk_count})' if self.disk_count
               else '')
        self.explain(f'Сколько дисков читать одновременно. 0 — Все '
                     f'сразу{now}.')
        a['concurrent_disks'] = self.ask_number(
            'Дисков одновременно?', a['concurrent_disks'],
            minimum=0, integer=True)

    def step_problems(self) -> None:
        a = self.a
        self.header(5, 'Проблемные раздачи')
        self.explain('Если файлы не совпали с торрентом, hashd может '
                     'попросить qBittorrent\nперепроверить раздачу.')
        a['recheck_suspicious'] = self.ask_yes(
            'Перепроверять подозрительные раздачи?', a['recheck_suspicious'])
        if not a['recheck_suspicious']:
            # Перекачка запускается только после перепроверки.
            a['redownload_broken'] = False
            a['redownload_immediately'] = False
            return
        self.say()
        self.explain('Битую раздачу можно автоматически перекачать: '
                     'qBittorrent скачает\nтолько испорченные части.\n'
                     'Без перекачки битая раздача остаётся остановленной '
                     'и не раздаётся.')
        a['redownload_broken'] = self.ask_yes(
            'Перекачивать битые раздачи автоматически?',
            a['redownload_broken'])
        if not a['redownload_broken']:
            a['redownload_immediately'] = False
            return
        self.say()
        self.explain('Now — Перепроверка и перекачка начинаются сразу, как '
                     'только найдена проблема\n(Больше нагрузка на диски). '
                     'End — В конце прохода.')
        answer = self.ask_choice(
            'Когда перепроверять и перекачивать?', ['Now', 'End'],
            'Now' if a['redownload_immediately'] else 'End')
        a['redownload_immediately'] = answer == 'Now'

    def step_tags(self) -> None:
        a = self.a
        self.header(6, 'Метки')
        self.explain('hashd ставит и снимает только свои метки и узнаёт их '
                     'по точному имени.\nВаши метки он не трогает.')
        a['broken_tag'] = self.ask_text('Метка для битых раздач?',
                                        a['broken_tag'])
        self.say()
        self.explain('Метка Verified ставится на раздачу после полной '
                     'проверки hashd или\nперепроверки qBittorrent, когда '
                     'все её хэши приняты Keepers API.')
        a['verified_tag_enabled'] = self.ask_yes(
            'Ставить метку Verified?', a['verified_tag_enabled'])
        if a['redownload_broken']:
            self.say()
            self.explain('Recheck + Redownload — Раздача перекачивается. '
                         'Redownloaded — Раздача\nперекачана и ждёт полной '
                         'проверки hashd.')
            a['redownload_tags'] = self.ask_yes(
                'Ставить метки Recheck + Redownload / Redownloaded?',
                a['redownload_tags'])

    def step_rhythm(self) -> None:
        a = self.a
        self.header(7, 'Ритм работы')
        self.explain('После прохода hashd ждёт и начинает новый. В новом '
                     'проходе он берёт\nновые раздачи, перепроверки и '
                     'повторные попытки.')
        a['rescan_minutes'] = self.ask_number(
            'Минут между проходами?', a['rescan_minutes'],
            minimum=0, integer=False, strictly_positive=True)
        self.say()
        self.explain('Недокачанные раздачи: Если ответить Yes, hashd '
                     'хэширует в них\nтолько полностью скачанные файлы.')
        a['hash_partial_torrents'] = self.ask_yes(
            'Хэшировать недокачанные раздачи?', a['hash_partial_torrents'])

    # --- итог и запись ---------------------------------------------------

    def _values(self) -> dict[tuple[str, str], str]:
        a = self.a
        b = _ini_bool
        values = {
            ('hash', 'mib_per_second_per_disk'):
                _fmt_num(a['mib_per_second_per_disk']),
            ('hash', 'concurrent_disks'): str(int(a['concurrent_disks'])),
            ('hash', 'recheck_suspicious'): b(a['recheck_suspicious']),
            ('hash', 'hash_partial_torrents'): b(a['hash_partial_torrents']),
            ('runtime', 'redownload_broken'): b(a['redownload_broken']),
            ('runtime', 'redownload_immediately'):
                b(a['redownload_immediately']),
            ('runtime', 'broken_tag'): quote_ini_value(a['broken_tag']),
            ('runtime', 'verified_tag_enabled'):
                b(a['verified_tag_enabled']),
            ('runtime', 'rescan_minutes'): _fmt_num(a['rescan_minutes']),
        }
        if a['redownload_broken']:
            for key in ('redownloaded_tag_enabled',
                        'redownloading_tag_enabled'):
                values[('runtime', key)] = b(a['redownload_tags'])
        return values

    @staticmethod
    def _default_of(section: str, key: str) -> str | None:
        for k, default, _ in _UPGRADEABLE.get(section, []):
            if k == key:
                return default
        return None

    def _manual_changes(self) -> list[str]:
        """--setup: настройки, о которых мастер не спрашивает и которые
        отличаются от значений по умолчанию (изменены вручную).
        Данные подключения ([proxy]) значения по умолчанию не имеют и не
        сравниваются."""
        if self.first_run:
            return []
        parser = configparser.ConfigParser(interpolation=None, strict=False)
        try:
            with self.settings_path.open(encoding='utf-8-sig') as source:
                parser.read_file(source)
        except (OSError, configparser.Error):
            return []
        asked = set(self._values()) | {
            ('runtime', 'redownloaded_tag_enabled'),
            ('runtime', 'redownloading_tag_enabled')}
        lines: list[str] = []
        seen: set[tuple[str, str]] = set()
        for section, items in _UPGRADEABLE.items():
            if section == 'proxy':
                continue
            for key, default, _ in items:
                if (section, key) in asked or (section, key) in seen:
                    continue
                seen.add((section, key))
                if not parser.has_option(section, key):
                    continue
                value = ini_value(parser.get(section, key))
                if not _same_value(value, default):
                    lines.append(f'  {"[" + section + "]":<11}'
                                 f'{key} = {value}')
        return lines

    def _disk_line(self, key: str, readers: int) -> str:
        word = _plural(readers, 'поток', 'потока', 'потоков')
        return f'{key} = {_disk_kind(readers):<9}({readers} {word})'

    def step_summary(self) -> str:
        self.header(8, 'Итог')
        diffs: list[str] = []
        for (section, key), value in self._values().items():
            default = self._default_of(section, key)
            if default is not None and ini_value(value) != default:
                diffs.append(f'  {"[" + section + "]":<11}{key} = {value}')
        chosen = {k: v for k, v in self.disks.items()
                  if k not in self.unchecked_disks}
        if diffs or self.disks:
            self.say('Отличия от значений по умолчанию:')
            for line in diffs:
                self.say(line)
            if self.disks:
                self.say('  [disks]')
            if chosen:
                self.say('    Выбрано:')
                for key, readers in sorted(chosen.items()):
                    self.say('      ' + self._disk_line(key, readers))
            if self.unchecked_disks:
                self.say('    Без вопроса, читаются как Single (Клиент не '
                         'ответил, выбрано Continue):')
                for key, names in sorted(self.unchecked_disks.items()):
                    self.say('      ' + self._disk_line(key, self.disks[key])
                             + '   ' + ', '.join(names))
            rest = ('Остальные настройки в settings.ini имеют значения по '
                    'умолчанию')
        else:
            rest = 'Все настройки в settings.ini имеют значения по умолчанию'
        manual = self._manual_changes()
        if manual:
            self.say(rest + ', кроме:')
            for line in manual:
                self.say(line)
        else:
            self.say(rest + '.')
        self.say()
        self.say('Открыть эту настройку снова: hashd --setup.')
        self.say()
        self.explain('Start — Сохранить и запустить hashd. Save — Сохранить '
                     'и выйти.\nAgain — Начать настройку заново.')
        return self.ask_choice('Что делаем?', ['Start', 'Save', 'Again'],
                               'Start')

    def save(self) -> None:
        if self.first_run:
            self.config.write_settings_ini(self.settings_path)
        else:
            stamp = time.strftime('%Y%m%d-%H%M%S')
            backup = self.settings_path.with_name(
                f'{self.settings_path.name}.bak-{stamp}')
            shutil.copy2(self.settings_path, backup)
            self.explain(f'Копия прежних настроек: {backup.name}')
        apply_settings_values(self.settings_path, self._values(), self.disks)
        self.say(f'Сохранено: {self.settings_path.name}', style='green')


def apply_settings_values(path: Path, values: dict[tuple[str, str], str],
                          disks: dict[str, int]) -> None:
    """Записать значения в settings.ini, сохранив остальные строки и
    комментарии. Секция [disks] переписывается целиком."""
    lines = path.read_text(encoding='utf-8-sig').split('\n')
    section_re = re.compile(r'^\s*\[([^\]]+)\]\s*(?:[;#].*)?$')
    key_re = re.compile(r'^(\s*)([A-Za-z_][A-Za-z0-9_]*)(\s*=\s*)(.*)$')

    remaining = dict(values)
    out: list[str] = []
    section: str | None = None
    section_last_key: dict[str, int] = {}
    skip_disks = False
    for line in lines:
        m = section_re.match(line)
        if m:
            section = m.group(1).strip()
            skip_disks = section == 'disks'
            if skip_disks:
                continue
            out.append(line)
            section_last_key[section] = len(out) - 1
            continue
        if skip_disks:
            continue  # старое содержимое [disks] заменяется ниже
        km = key_re.match(line)
        if km and section is not None:
            k = km.group(2)
            if (section, k) in remaining:
                line = (f'{km.group(1)}{k}{km.group(3)}'
                        f'{remaining.pop((section, k))}')
            out.append(line)
            section_last_key[section] = len(out) - 1
            continue
        out.append(line)

    # Ключи, которых не было в файле, — в конец их секции.
    for (sec, k), v in sorted(
            remaining.items(),
            key=lambda x: -section_last_key.get(x[0][0], -1)):
        if sec in section_last_key:
            out.insert(section_last_key[sec] + 1, f'{k} = {v}')
        else:
            out.extend(['', f'[{sec}]', f'{k} = {v}'])

    while out and out[-1] == '':
        out.pop()
    if disks:
        out.extend(['', '[disks]', *SETTINGS_DISKS])
        for key, readers in sorted(disks.items()):
            out.append(f'{key} = {_disk_kind(readers)}')
    text = '\n'.join(out) + '\n'
    tmp = path.with_suffix(path.suffix + '.tmp')
    tmp.write_text(text, encoding='utf-8')
    os.replace(tmp, path)
    try:
        if os.name != 'nt':
            os.chmod(path, 0o600)
    except OSError:
        pass


def run_setup_wizard(console: Console, settings_path: Path,
                     config_path: Path, draft: Config,
                     first_run: bool) -> str:
    """Мастер настройки: 'start' | 'save' | 'quit'."""
    wizard = SetupWizard(
        console, settings_path, draft, first_run=first_run,
        webtlo_login=read_webtlo_login(config_path) if first_run else '',
        webtlo_folders=read_webtlo_folders(config_path),
        webtlo_skipped=(read_webtlo_skipped(config_path) if first_run
                        else []))
    return wizard.run()


def _interactive() -> bool:
    return sys.stdin.isatty() and sys.stdout.isatty()


def _rich_time(dt) -> Text:
    """Время на экране: [ДД/ММ/ГГГГ чч:мм:сс] в [runtime] timezone."""
    return Text(to_log_tz(dt.timestamp()).strftime(f'[{TIME_FORMAT}]'))


def _settings_v172_done(settings_path: Path) -> bool:
    """Разовый шаг settings.ini для v1.7.2 уже сделан: так отмечено в базе
    hashd (папка базы — [runtime] state_dir из того же settings.ini). Базу
    не удалось прочитать — шаг не делается (он меняет значения)."""
    parser = configparser.ConfigParser(interpolation=None, strict=False)
    try:
        with settings_path.open(encoding='utf-8-sig') as source:
            parser.read_file(source)
    except (OSError, configparser.Error):
        return False
    raw = ini_value(parser.get('runtime', 'state_dir', fallback=''))
    state_dir = (Path(raw).expanduser() if raw
                 else settings_path.parent / 'hashd-state')
    done = State.has_any_flag(state_dir, (SETTINGS_V172_KEY, LOGS_CLEANED_KEY))
    return True if done is None else done


def _settings_notes(up: SettingsUpgrade) -> list[str]:
    """Строки для hashd.log: что изменилось в settings.ini."""
    notes: list[str] = []
    parts: list[str] = []
    if up.added:
        parts.append(f'Добавлено настроек {up.added}')
    if up.removed:
        parts.append(f'Удалено устаревших {up.removed}')
    if up.changed:
        parts.append(f'Заменено на новые значения по умолчанию {up.changed}')
    if up.comments:
        parts.append(f'Обновлено пояснений {up.comments}')
    if parts:
        notes.append(f'settings.ini обновлён: {" · ".join(parts)}.')
    for old, new, key, value in up.moved:
        kept = (f'значение {value} сохранено' if value
                else 'значение пустое — По умолчанию')
        notes.append(f'settings.ini: Опция {key} перенесена из [{old}] в '
                     f'[{new}], {kept}.')
    return notes


def open_state(directory: Path, identity: str, console: Console) -> State:
    """Открыть базу. Перед разовым обновлением базы (на большой базе —
    минуты) — строка на экране и в hashd.log, пока идёт — время работы
    (в окне терминала), в конце — сколько заняло."""
    started: list[float] = []
    done = threading.Event()
    status = None

    def on_upgrade(versions: list[str]) -> None:
        nonlocal status
        started.append(time.monotonic())
        steps = (versions[0] if len(versions) == 1 else
                 f'{", ".join(versions[:-1])} и {versions[-1]}')
        log.info('Обновление базы до v%s (Шаги %s) — Один раз, может занять '
                 'несколько минут.', __version__, steps)
        if console.is_terminal:
            status = console.status('Обновление базы…')
            status.start()

            def tick() -> None:
                while not done.wait(1.0):
                    status.update('Обновление базы… '
                                  + format_span(time.monotonic()
                                                - started[0]))
            threading.Thread(target=tick, name='db-upgrade-clock',
                             daemon=True).start()

    try:
        state = State(directory, identity, on_upgrade=on_upgrade)
    finally:
        done.set()
        if status is not None:
            status.stop()
    if started:
        log.info('Обновление базы: Готово за %s.',
                 format_span(time.monotonic() - started[0]))
    return state


def main(argv: list[str] | None = None) -> int:
    setup_requested = handle_special_args(argv if argv is not None else sys.argv)
    console = Console()
    logging.basicConfig(
        level=logging.INFO,
        format='%(message)s',
        handlers=[RichHandler(console=console, rich_tracebacks=True,
                              show_time=True, show_path=False, markup=False,
                              log_time_format=_rich_time)],
    )
    # Строки только для hashd.log (extra={'file_only': True}) — не на экран.
    for handler in logging.getLogger().handlers:
        handler.addFilter(lambda record: not getattr(record, 'file_only', False))
    # Имя и версия — первыми: дальше каждый шаг пишет строку или полосу.
    print_banner(console)

    script = script_dir()
    settings_path = script / SETTINGS_FILENAME
    config_path = script / CONFIG_FILENAME

    if setup_requested and not _interactive():
        return fatal(console, '--setup задаёт вопросы, поэтому работает '
                              'только в окне терминала (Не в службе и не '
                              'по расписанию).')

    first_run = False
    if not settings_path.exists():
        if not config_path.exists():
            return fatal(
                console,
                f'Нет ни {SETTINGS_FILENAME}, ни {CONFIG_FILENAME}.\n\n'
                f'Где искал hashd:\n  {settings_path}\n  {config_path}\n\n'
                f'Положите config.ini из WebTLO рядом со скриптом: hashd '
                f'возьмёт настройки из него.\n'
                f'Или создайте settings.ini вручную.',
            )
        if _interactive():
            # Первый запуск в терминале: настройки собирает мастер, а
            # settings.ini записывается только на шаге 8 (Start / Save).
            first_run = True
        else:
            try:
                migrate_config_to_settings(config_path, settings_path,
                                           console)
            except (ValueError, OSError, configparser.Error) as exc:
                return fatal(console, 'Не удалось создать settings.ini из '
                                      f'config.ini WebTLO: {exc}')

    if first_run:
        try:
            draft = Config.from_config_ini(config_path)
        except (ValueError, OSError, configparser.Error) as exc:
            return fatal(console, 'Не удалось прочитать config.ini WebTLO: '
                                  f'{exc}')
        action = run_setup_wizard(console, settings_path, config_path, draft,
                                  first_run=True)
        if action != 'start':
            return 0

    # Автообновление settings.ini: добавить недостающие опции из новых
    # версий, удалить устаревшие, перенести сменившие секцию; при переходе
    # на v1.7.2 — новые имена меток и значения по умолчанию. Остальные
    # значения пользователя сохраняются.
    settings_notes: list[str] = []
    try:
        settings_notes = _settings_notes(upgrade_settings_ini(
            settings_path, v172_done=_settings_v172_done(settings_path)))
    except (OSError, ValueError) as exc:
        log.warning('Не удалось обновить settings.ini (Новые настройки не '
                    'добавлены): %s', exc)

    # Мастер настройки по --setup: правит существующий settings.ini.
    if setup_requested and not first_run:
        try:
            draft = Config.from_settings_ini(settings_path)
        except (ValueError, OSError, configparser.Error) as exc:
            return fatal(console, f'Ошибка в {SETTINGS_FILENAME}:\n{exc}')
        action = run_setup_wizard(console, settings_path, config_path, draft,
                                  first_run=False)
        if action != 'start':
            return 0

    try:
        config = Config.from_settings_ini(settings_path)
    except (ValueError, OSError, configparser.Error) as exc:
        for note in settings_notes:
            log.info(note)
        return fatal(console, f'Ошибка в {SETTINGS_FILENAME}:\n{exc}')

    set_log_timezone(config.timezone)
    level = getattr(logging, config.log_level.upper(), logging.INFO)
    logging.getLogger().setLevel(level)

    if config.state_dir is None:
        config.state_dir = settings_path.parent / 'hashd-state'
    config.settings_path = settings_path
    config.webtlo_path = config_path

    state = None
    try:
        identity = hashlib.sha256(
            f'{config.user_id}\0{config.api_url}'.encode()
        ).hexdigest()
        with ProcessLock(config.state_dir / 'worker.lock'):
            # hashd.log — до базы: строка об обновлении базы попадает и в
            # него (errors.log и другие логи v1.7.1 сначала разбираются).
            setup_main_log(config.state_dir, level, config.log_max_mb)
            log.info('hashd %s запущен. Настройки: %s · База и логи: %s '
                     '(hashd.log, errors.log, broken.log, alien.log, '
                     'waiting.log).', __version__, settings_path,
                     config.state_dir)
            for note in settings_notes:
                log.info(note)
            # До базы: разовое обновление базы сделает уже новая версия.
            update_hashd(config, config.state_dir)
            state = open_state(config.state_dir, identity, console)
            if not state.flag(SETTINGS_V172_KEY):
                state.set_flag(SETTINGS_V172_KEY)
            cleaned = None
            if not state.flag(LOGS_CLEANED_KEY):
                if state.migrated_v172:
                    cleaned = cleanup_logs_v172(config.state_dir)
                state.set_flag(LOGS_CLEANED_KEY)
            errors_log = setup_errors_log(config.state_dir)
            broken_log = setup_broken_log(config.state_dir)
            alien_log = setup_alien_log(config.state_dir)

            if state.migrated_v172:
                log.info('База обновлена для v1.7.2: Теперь в ней хранятся '
                         'проблемы раздач, число попыток, метки Verified и '
                         'перекачки.')
            fixed = state.upgraded_v173.get('checked_ok', 0)
            if fixed:
                log.info('База обновлена для v1.7.3: Раздач с пройденной '
                         'полной проверкой hashd — %s. Они получат Verified, '
                         'когда все их хэши будут приняты Keepers API.', format_count(fixed))
            if cleaned is not None:
                kept, dropped = cleaned
                log.info('Логи v1.7.1 разобраны: Из errors.log убраны '
                         'проблемы раздач (Они уже есть в broken.log) · '
                         'Ошибок оставлено %s · Строк убрано %s.',
                         format_count(kept), format_count(dropped))

            lower_priority()
            hasher = Hasher(config, state, console,
                            broken_log, errors_log, alien_log)

            def interrupt(signum, frame):
                raise KeyboardInterrupt

            signal.signal(signal.SIGTERM, interrupt)
            code = hasher.run()

        if config.once:
            log.info('Остановка: Один проход сделан (once = true)%s.',
                     '' if code == 0 else f', код выхода {code}')
        if config.once and code == 0:
            wait_if_tty(console, 'Готово. Нажмите Enter, чтобы закрыть окно.')
        elif code not in (0, 130):
            wait_if_tty(console)
        return code
    except UpdateRestart:
        pass  # перезапуск — ниже, когда база закрыта
    except KeyboardInterrupt:
        log.info('Остановка: Ctrl+C или сигнал остановки. Хэши прочитанных '
                 'раздач сохранены в базе, неотправленные будут отправлены '
                 'в Keepers API при следующем запуске. Очередь чтения '
                 'начнётся заново: Раздача, прерванная на середине, будет '
                 'прочитана с начала.')
        return 130
    except (ValueError, OSError, configparser.Error, sqlite3.Error) as exc:
        log.error('Остановка из-за ошибки: %s', exc)
        return fatal(console, f'Ошибка: {exc}')
    except Exception as exc:
        log.exception('Остановка из-за сбоя hashd (Подробности в errors.log): '
                      '%s', exc)
        wait_if_tty(console)
        return 2
    finally:
        if state:
            # State.close() закрывает и writer-соединение (self.db), и
            # thread-local read-соединение текущего потока. Раньше здесь
            # был state.db.close(): per-thread read-соединения, добавленные
            # для оптимизации БД, при этом оставались висеть — на Windows
            # они держали state.sqlite открытым, ломая переименование/
            # удаление state_dir и следующий запуск.
            state.close()
    # Этот процесс ещё долго может ждать обновлённый: память не держим.
    state = hasher = None
    gc.collect()
    return restart_hashd()


if __name__ == '__main__':
    sys.exit(main())

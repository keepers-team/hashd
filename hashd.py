#!/usr/bin/env python3
"""hashd — хэширование локальных торрент-файлов и отправка SHA256 в API.

    python hashd.py

Читает settings.ini рядом со скриптом. При первом запуске, если найден
только config.ini (формат WebTLO), создаётся settings.ini; дальше читается
только settings.ini. Вся конфигурация — в settings.ini.

При запуске новой версии скрипта settings.ini автоматически дополняется
недостающими опциями и очищается от устаревших (см. config.upgrade_settings_ini).
Существующие значения и комментарии не трогаются.
"""
from __future__ import annotations

import configparser
import hashlib
import logging
import signal
import sqlite3
import sys
import time
from pathlib import Path

__version__ = '1.7'

try:
    from rich.console import Console
    from rich.logging import RichHandler
except ImportError:
    print('Ошибка: требуется rich. Установите: python -m pip install rich',
          file=sys.stderr)
    raise SystemExit(2)

from config import Config, upgrade_settings_ini
from engine import Hasher, lower_priority
from state import ProcessLock, State


SETTINGS_FILENAME = 'settings.ini'
CONFIG_FILENAME = 'config.ini'
BROKEN_LOG_FILENAME = 'broken.log'
ERRORS_LOG_FILENAME = 'errors.log'
ALIEN_LOG_FILENAME = 'alien.log'

log = logging.getLogger('hashd')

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
                message: str = 'Нажмите Enter для выхода...') -> None:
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


def handle_special_args(argv: list[str]) -> None:
    """Обработка --version/-V и --help/-h. Любой другой аргумент — ошибка
    (вся конфигурация в settings.ini, CLI-опций нет)."""
    for arg in argv[1:]:
        if arg in ('--version', '-V'):
            print(__version__)
            raise SystemExit(0)
        if arg in ('--help', '-h'):
            print(__doc__)
            print(f'\nВерсия: {__version__}')
            raise SystemExit(0)
        print(f'Неизвестный аргумент: {arg}\n'
              'Все настройки задаются в settings.ini рядом со скриптом.\n'
              'Поддерживаются только --version и --help.',
              file=sys.stderr)
        raise SystemExit(2)


def migrate_config_to_settings(config_path: Path, settings_path: Path,
                               console: Console) -> None:
    """Первый запуск: config.ini → settings.ini. Комментарии в settings.ini
    описывают каждую опцию; при последующих запусках config.ini не читается."""
    config = Config.from_config_ini(config_path)
    config.write_settings_ini(settings_path)
    console.print(f'[green]Создан[/] [bold]{settings_path.name}[/] '
                  f'из [bold]{config_path.name}[/].')
    console.print('[dim]Дальше правьте settings.ini; '
                  'config.ini больше не читается.[/]\n')


def _setup_file_logger(name: str, filename: str, state_dir: Path,
                       level: int = logging.INFO) -> logging.Logger:
    """File logger со startup-строкой (доказательство, что файл создан и
    путь правильный). FileHandler флашит на каждом emit по умолчанию."""
    logger = logging.getLogger(name)
    logger.propagate = False
    logger.setLevel(level)
    state_dir.mkdir(parents=True, exist_ok=True, mode=0o700)
    path = state_dir / filename
    handler = logging.FileHandler(path, encoding='utf-8', delay=False)
    handler.setFormatter(logging.Formatter(
        '%(asctime)s %(levelname)s %(message)s', datefmt='%Y-%m-%d %H:%M:%S'))
    logger.addHandler(handler)
    logger.info('=== %s: %s opened at %s ===',
                name, path, time.strftime('%Y-%m-%d %H:%M:%S'))
    handler.flush()
    return logger


def setup_broken_log(state_dir: Path) -> logging.Logger:
    return _setup_file_logger('hashd.broken', BROKEN_LOG_FILENAME, state_dir)


def setup_errors_log(state_dir: Path) -> logging.Logger:
    return _setup_file_logger('hashd.errors', ERRORS_LOG_FILENAME, state_dir,
                              level=logging.WARNING)


def setup_alien_log(state_dir: Path) -> logging.Logger:
    return _setup_file_logger('hashd.alien', ALIEN_LOG_FILENAME, state_dir)


def main(argv: list[str] | None = None) -> int:
    handle_special_args(argv if argv is not None else sys.argv)
    console = Console()
    logging.basicConfig(
        level=logging.INFO,
        format='%(message)s',
        handlers=[RichHandler(console=console, rich_tracebacks=True,
                              show_time=True, show_path=False, markup=False)],
    )

    script = script_dir()
    settings_path = script / SETTINGS_FILENAME
    config_path = script / CONFIG_FILENAME

    if not settings_path.exists():
        if not config_path.exists():
            return fatal(
                console,
                f'Не найден ни {SETTINGS_FILENAME}, ни {CONFIG_FILENAME}.\n\n'
                f'Искали:\n  {settings_path}\n  {config_path}\n\n'
                f'Положите config.ini WebTLO рядом со скриптом для миграции,\n'
                f'или создайте settings.ini вручную.',
            )
        try:
            migrate_config_to_settings(config_path, settings_path, console)
        except (ValueError, OSError, configparser.Error) as exc:
            return fatal(console, f'Не удалось перенести config.ini: {exc}')

    # Автообновление settings.ini: добавить недостающие опции из новых версий
    # и удалить устаревшие. Существующие значения и комментарии сохраняются.
    # Если изменений нет — обе цифры 0, ничего не пишем в лог.
    try:
        added, removed = upgrade_settings_ini(settings_path)
        if added or removed:
            parts: list[str] = []
            if added:
                parts.append(f'добавлено {added} новых')
            if removed:
                parts.append(f'удалено {removed} устаревших')
            log.info('settings.ini: %s опций.', ', '.join(parts))
    except (OSError, ValueError) as exc:
        log.warning('settings.ini: не удалось автообновить: %s', exc)

    try:
        config = Config.from_settings_ini(settings_path)
    except (ValueError, OSError, configparser.Error) as exc:
        return fatal(console, f'Ошибка в {SETTINGS_FILENAME}:\n{exc}')

    logging.getLogger().setLevel(
        getattr(logging, config.log_level.upper(), logging.INFO)
    )

    if config.state_dir is None:
        config.state_dir = settings_path.parent / 'hashd-state'

    state = None
    try:
        identity = hashlib.sha256(
            f'{config.user_id}\0{config.api_url}'.encode()
        ).hexdigest()
        with ProcessLock(config.state_dir / 'worker.lock'):
            state = State(config.state_dir, identity)
            broken_log = setup_broken_log(config.state_dir)
            errors_log = setup_errors_log(config.state_dir)
            alien_log = setup_alien_log(config.state_dir)

            log.debug('state: %s (state.sqlite, errors.log, broken.log, '
                      'alien.log, waiting.log)', config.state_dir)

            print_banner(console)
            lower_priority()
            hasher = Hasher(config, state, console,
                            broken_log, errors_log, alien_log)

            def interrupt(signum, frame):
                raise KeyboardInterrupt

            signal.signal(signal.SIGTERM, interrupt)
            code = hasher.run()

        if config.once and code == 0:
            wait_if_tty(console, 'Готово. Нажмите Enter для выхода...')
        elif code not in (0, 130):
            wait_if_tty(console)
        return code
    except KeyboardInterrupt:
        log.info('Остановлено. Принятые API хэши остаются в кэше; '
                 'непринятые результаты и очередь будут удалены при следующем '
                 'запуске.')
        return 130
    except (ValueError, OSError, configparser.Error, sqlite3.Error) as exc:
        return fatal(console, f'Ошибка: {exc}')
    finally:
        if state:
            # State.close() закрывает и writer-соединение (self.db), и
            # thread-local read-соединение текущего потока. Раньше здесь
            # был state.db.close(): per-thread read-соединения, добавленные
            # для оптимизации БД, при этом оставались висеть — на Windows
            # они держали state.sqlite открытым, ломая переименование/
            # удаление state_dir и следующий запуск.
            state.close()


if __name__ == '__main__':
    sys.exit(main())

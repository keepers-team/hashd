"""update — автообновление: последний релиз hashd на GitHub, проверка нового
файла, замена hashd.py и перезапуск.

GitHub получает только запрос файла: ни настроек, ни данных о раздачах и
клиентах в нём нет.
"""
from __future__ import annotations

import hashlib
import http.client
import json
import logging
import os
import re
import shutil
import signal
import subprocess
import sys
import time
import urllib.error
import urllib.request
from pathlib import Path
from typing import Any

from config import __version__
from core import proxy_handlers, USER_AGENT


log = logging.getLogger('hashd')

UPDATE_API_URL = 'https://api.github.com/repos/keepers-team/hashd/releases/latest'
UPDATE_PAGE_URL = 'https://github.com/keepers-team/hashd/releases/latest'
# Файл берётся только из релизов этого репозитория.
UPDATE_FILES_URL = 'https://github.com/keepers-team/hashd/releases/download/'
UPDATE_ASSET = 'hashd.py'
# Как часто проверять обновления между проходами; при запуске — всегда.
UPDATE_CHECK_SECONDS = 86400.0
UPDATE_TIMEOUT = 15.0            # ожидание ответа GitHub
UPDATE_DOWNLOAD_SECONDS = 180.0  # весь файл
UPDATE_MAX_BYTES = 20 * 1024 * 1024
UPDATE_TRY_SECONDS = 60.0        # пробный запуск нового файла

# Windows: первый процесс hashd ждёт обновлённый (окно остаётся за ним).
# Обновлённый узнаёт об этом по переменной среды и при следующем обновлении
# не запускает новый процесс сам, а выходит с этим кодом — запускает первый.
RESTART_ENV = 'HASHD_RESTARTED'
RESTART_CODE = 75


class UpdateError(Exception):
    """Проверить или установить обновление не удалось (текст — для лога)."""


class UpdateRestart(Exception):
    """Новый hashd.py установлен: Остановиться и запустить его."""


def parse_version(text: str) -> tuple[int, ...] | None:
    """«1.7.5» или «v1.7.5» → (1, 7, 5); 1.8 и 1.8.0 — одна версия.
    Не номер версии — None."""
    m = re.fullmatch(r'v?(\d{1,9}(?:\.\d{1,9})*)', text.strip(), re.ASCII)
    if m is None:
        return None
    parts = [int(x) for x in m.group(1).split('.')]
    while len(parts) > 1 and parts[-1] == 0:
        parts.pop()
    return tuple(parts)


def _single_file() -> bool:
    """hashd запущен одним файлом из релиза. Отдельные модули из репозитория
    и собранный .exe файлом релиза не заменить."""
    return __name__ != 'update' and not getattr(sys, 'frozen', False)


def _fetch(opener: urllib.request.OpenerDirector, url: str) -> bytes:
    request = urllib.request.Request(url, headers={'User-Agent': USER_AGENT})
    until = time.monotonic() + UPDATE_DOWNLOAD_SECONDS
    data = bytearray()
    try:
        with opener.open(request, timeout=UPDATE_TIMEOUT) as response:
            while True:
                chunk = response.read(65536)
                if not chunk:
                    return bytes(data)
                data += chunk
                if len(data) > UPDATE_MAX_BYTES:
                    raise UpdateError('Ответ GitHub слишком большой')
                if time.monotonic() > until:
                    raise UpdateError('GitHub отвечает слишком медленно')
    except urllib.error.HTTPError:
        raise  # код ответа разбирает вызывающий
    except (OSError, http.client.HTTPException) as exc:
        reason = getattr(exc, 'reason', None) or exc
        raise UpdateError(f'GitHub не отвечает ({reason})') from None


def _latest_release(opener: urllib.request.OpenerDirector
                    ) -> dict[str, Any] | None:
    """Последний релиз; None — релизов нет."""
    try:
        release = json.loads(_fetch(opener, UPDATE_API_URL))
    except urllib.error.HTTPError as exc:
        if exc.code == 404:
            return None
        raise UpdateError(f'GitHub ответил HTTP {exc.code}') from None
    except ValueError:
        raise UpdateError('Непонятный ответ GitHub') from None
    if not isinstance(release, dict):
        raise UpdateError('Непонятный ответ GitHub')
    return release


def _download_release(opener: urllib.request.OpenerDirector,
                      release: dict[str, Any]) -> bytes:
    """hashd.py релиза; SHA256 совпал с тем, что показывает GitHub."""
    assets = release.get('assets')
    asset = next((a for a in (assets if isinstance(assets, list) else [])
                  if isinstance(a, dict) and a.get('name') == UPDATE_ASSET),
                 None)
    if asset is None:
        raise UpdateError(f'В релизе нет файла {UPDATE_ASSET}')
    url = str(asset.get('browser_download_url') or '')
    if not url.startswith(UPDATE_FILES_URL):
        raise UpdateError('Адрес файла не из релизов hashd')
    digest = str(asset.get('digest') or '').lower()
    if not digest.startswith('sha256:'):
        raise UpdateError('GitHub не показал контрольную сумму файла')
    try:
        code = _fetch(opener, url)
    except urllib.error.HTTPError as exc:
        raise UpdateError(f'Файл не скачан, GitHub ответил HTTP {exc.code}') from None
    if 'sha256:' + hashlib.sha256(code).hexdigest() != digest:
        raise UpdateError('Контрольная сумма файла не совпала')
    return code


def _try_new_file(path: Path, version: tuple[int, ...]) -> None:
    """Пробный запуск нового файла с --version: Он запускается на этом
    Python и с этими модулями, а его версия — та, что у релиза. Другая
    версия обновлялась бы снова после каждого перезапуска."""
    env = dict(os.environ, PYTHONUTF8='1', PYTHONIOENCODING='utf-8')
    try:
        done = subprocess.run([sys.executable, str(path), '--version'],
                              stdin=subprocess.DEVNULL, capture_output=True,
                              encoding='utf-8', errors='replace', env=env,
                              cwd=path.parent, timeout=UPDATE_TRY_SECONDS)
    except subprocess.TimeoutExpired:
        raise UpdateError('Новая версия не запускается (Нет ответа)') from None
    if done.returncode != 0:
        lines = done.stderr.strip().splitlines()
        raise UpdateError('Новая версия не запускается '
                          f'({lines[-1] if lines else f"Код {done.returncode}"})')
    if parse_version(done.stdout) != version:
        raise UpdateError('Версия в файле не та, что у релиза')


def _install(code: bytes, version: tuple[int, ...], versions_dir: Path) -> Path:
    """Новый файл — рядом со старым, пробный запуск, копия старого, замена
    одним действием. Возвращает путь копии старого файла."""
    target = Path(__file__).resolve()
    fresh = target.with_name(target.name + '.new')
    try:
        with fresh.open('wb') as f:
            f.write(code)
            f.flush()
            os.fsync(f.fileno())
        _try_new_file(fresh, version)
        versions_dir.mkdir(parents=True, exist_ok=True)
        kept = versions_dir / f'hashd-{__version__}.py'
        shutil.copy2(target, kept)
        shutil.copymode(target, fresh)
        os.replace(fresh, target)
        return kept
    except OSError as exc:
        raise UpdateError(f'Не удалось заменить файл: {exc}') from None
    finally:
        try:
            fresh.unlink(missing_ok=True)
        except OSError:
            pass


def update_hashd(config, state_dir: Path) -> None:
    """Есть ли версия новее. auto_update = true — установить её и поднять
    UpdateRestart, иначе только сказать о ней. Любая неудача — строка в
    логе, hashd работает дальше на своей версии."""
    log.info('Проверка обновлений hashd на GitHub.')
    try:
        opener = urllib.request.build_opener(
            *proxy_handlers(config.proxy.as_dict()))
        release = _latest_release(opener)
    except (UpdateError, ValueError) as exc:
        log.warning('Проверить обновления не удалось: %s. hashd работает '
                    'дальше на версии %s и проверит их снова через сутки или '
                    'при запуске.', exc, __version__)
        return
    latest = str(release.get('tag_name') or '') if release else ''
    version = parse_version(latest)
    if version is None or version <= parse_version(__version__):
        log.info('Новых версий hashd нет (Установлена %s).', __version__)
        return
    found = f'Есть новая версия hashd: {latest} (Установлена {__version__}).'
    if not config.auto_update:
        log.info('%s Автообновление выключено (auto_update = false) — '
                 'Скачайте её вручную: %s', found, UPDATE_PAGE_URL)
        return
    if not _single_file():
        log.info('%s hashd запущен не файлом из релиза и сам не обновится — '
                 'Скачайте её вручную: %s', found, UPDATE_PAGE_URL)
        return
    log.info('%s Скачиваем и проверяем её.', found)
    try:
        kept = _install(_download_release(opener, release), version,
                        state_dir / 'versions')
    except UpdateError as exc:
        log.warning('Обновление до %s не установлено: %s. hashd работает '
                    'дальше на версии %s.', latest, exc, __version__)
        return
    log.info('hashd обновлён: %s → %s. Прежний файл сохранён: %s. '
             'Перезапуск.', __version__, latest, kept)
    raise UpdateRestart


def restart_hashd() -> int:
    """Запустить обновлённый hashd.py (без --setup: мастер уже прошёл) и
    вернуть его код выхода. База, блокировка и фоновые потоки к этому
    времени закрыты."""
    # hashd.log должен быть закрыт: Windows не переименует открытый файл.
    for name in ('hashd', 'hashd.errors', 'hashd.broken', 'hashd.alien'):
        logger = logging.getLogger(name)
        for handler in list(logger.handlers):
            if isinstance(handler, logging.FileHandler):
                logger.removeHandler(handler)
                handler.close()
    print(flush=True)
    sys.stderr.flush()
    command = [sys.executable, str(Path(__file__))]
    if os.name != 'nt':
        os.execv(sys.executable, command)
    if os.environ.get(RESTART_ENV):
        return RESTART_CODE
    # Ctrl+C получают оба процесса; остановиться должен обновлённый, этот
    # только ждёт его.
    for sig in (signal.SIGINT, signal.SIGBREAK):
        signal.signal(sig, lambda signum, frame: None)
    env = dict(os.environ, **{RESTART_ENV: '1'})
    while True:
        code = subprocess.call(command, env=env)
        if code != RESTART_CODE:
            return code

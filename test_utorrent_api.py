#!/usr/bin/env python3
"""test_utorrent_api.py — проверить недокументированные .torrent-эндпоинты
uTorrent Web UI.

Проверяет:
  [1] Доступность /gui/
  [2] Получение token из /gui/token.html
  [3] ?list=1 — список торрентов (нужен для получения hash)
  [4] Три варианта .torrent-URL:
      a) /gui/<hash>.torrent
      b) /gui/?action=getfile&hash=<hash>   (недокументированный)
      c) /gui/?action=getprops&hash=<hash>  (документированный, для сверки)

Использование:
    python test_utorrent_api.py --host 127.0.0.1 --port 8080 --user admin --password pass
    python test_utorrent_api.py --config settings.ini --client 1
    python test_utorrent_api.py --config settings.ini --client 1 --hash 3FC305BC...
    python test_utorrent_api.py --host ... --verbose

Выход:
  0 — хотя бы один .torrent-эндпоинт работает
  1 — ни один не работает (uT Web UI не отдаёт .torrent)
  2 — ошибка конфигурации / сети
"""
from __future__ import annotations

import argparse
import json
import re
import sys
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path


TOKEN_RE = re.compile(rb"<div[^>]*id=['\"]token['\"][^>]*>([^<]+)</div>")


# --- HTTP с Basic/Digest -------------------------------------------------

def build_opener(user: str, password: str,
                 base_url: str | None = None
                 ) -> urllib.request.OpenerDirector:
    mgr = urllib.request.HTTPPasswordMgrWithDefaultRealm()
    if user or password:
        # stdlib add_password(None, None, ...) падает с TypeError
        # (for u in uri по None). Передаём базовый URL — reduce_uri()
        # схлопнет его до (host, port), что матчит любой путь под ним.
        uri = (base_url.rstrip('/') + '/') if base_url else 'http://localhost/'
        mgr.add_password(None, uri, user, password)
    handlers: list[urllib.request.BaseHandler] = []
    if user or password:
        handlers.append(urllib.request.HTTPBasicAuthHandler(mgr))
        handlers.append(urllib.request.HTTPDigestAuthHandler(mgr))
    return urllib.request.build_opener(*handlers)


def http_get(opener, url: str, timeout: float = 10.0
             ) -> tuple[int | None, dict, bytes | None, str | None]:
    try:
        req = urllib.request.Request(url)
        with opener.open(req, timeout=timeout) as r:
            return (r.status, dict(r.headers), r.read(), None)
    except urllib.error.HTTPError as e:
        try:
            body = e.read()
        except Exception:
            body = b''
        return (e.code, dict(e.headers or {}), body, None)
    except urllib.error.URLError as e:
        return (None, {}, None, str(e.reason))
    except (OSError, TimeoutError) as e:
        return (None, {}, None, f'{type(e).__name__}: {e}')


# --- Проверка bencode ----------------------------------------------------

try:
    from core import bdecode_metainfo, BencodeError  # type: ignore
    _HAS_CORE = True
except ImportError:
    _HAS_CORE = False


def looks_like_torrent(data: bytes | None) -> tuple[bool, str]:
    if not data:
        return False, 'пустой ответ'
    if data[:1] != b'd':
        return False, f'первый байт {data[:1]!r}, ожидался b"d" (bencode dict)'
    if _HAS_CORE:
        try:
            metainfo, _info_bytes = bdecode_metainfo(data)
        except BencodeError as exc:
            return False, f'bencode error: {exc}'
        if b'info' not in metainfo:
            return False, 'нет ключа info в bencode'
        return True, 'OK (bencode dict с info)'
    head = data[:4000]
    if b'4:info' not in head:
        return False, 'нет 4:info в первых 4 КБ'
    return True, 'OK (heuristic: d...4:info)'


# --- Токен ---------------------------------------------------------------

def get_token(opener, base_url: str, verbose: bool = False) -> str | None:
    url = base_url.rstrip('/') + '/gui/token.html'
    if verbose:
        print(f'  GET {url}')
    code, hdrs, body, err = http_get(opener, url, timeout=10)
    if verbose:
        print(f'    → HTTP {code}' + (f', ошибка: {err}' if err else ''))
        if body:
            print(f'    body[:200] = {body[:200]!r}')
    if code != 200 or not body:
        return None
    m = TOKEN_RE.search(body)
    if not m:
        if verbose:
            print(f'    ⚠ не нашли <div id="token">...</div> в HTML')
        return None
    token = m.group(1).decode('ascii', errors='replace')
    if verbose:
        print(f'    ✓ token = {token!r}')
    return token


# --- Список торрентов ----------------------------------------------------

def fetch_list(opener, base_url: str, token: str | None
               ) -> tuple[int | None, dict | None]:
    last_code: int | None = None
    for t in (token, None):  # сначала с token, потом без (Basic)
        if t is None and token is None:
            continue
        url = base_url.rstrip('/') + '/gui/?list=1'
        if t:
            url += '&token=' + urllib.parse.quote(t)
        code, hdrs, body, err = http_get(opener, url, timeout=15)
        last_code = code
        if code is None:
            return None, {'error': f'сетевая ошибка: {err}'}
        if code != 200 or not body:
            continue
        try:
            data = json.loads(body.decode('utf-8', errors='replace'))
            return code, data
        except (ValueError, UnicodeError) as exc:
            return code, {'error': f'JSON parse: {exc}', 'body': body[:300]}
    return last_code, {'error': f'HTTP {last_code}'}


def extract_first_hash(list_data: dict | None) -> tuple[str | None, str | None]:
    if not isinstance(list_data, dict):
        return None, 'list не dict'
    torrents = list_data.get('torrents')
    if not isinstance(torrents, list) or not torrents:
        return None, 'torrents пуст'
    row = torrents[0]
    if not isinstance(row, list) or len(row) < 3:
        return None, f'странная строка: {row!r}'
    info_hash = row[0]
    name = row[2] if len(row) > 2 else '?'
    if not isinstance(info_hash, str) or len(info_hash) != 40:
        return None, f'неверный hash: {info_hash!r}'
    return info_hash.upper(), name


# --- Тест одного endpoint -----------------------------------------------

def test_endpoint(opener, url: str, verbose: bool = False
                  ) -> tuple[bool, int | None, bytes | None, str]:
    if verbose:
        print(f'  GET {url}')
    code, hdrs, body, err = http_get(opener, url, timeout=15)
    ct = (hdrs or {}).get('Content-Type', '?')
    size = len(body) if body else 0
    if code is None:
        return False, None, None, f'сетевая ошибка: {err}'
    print(f'  HTTP {code}, Content-Type={ct!r}, size={size}')
    if code != 200:
        return False, code, body, f'HTTP {code}'
    ok, reason = looks_like_torrent(body)
    if ok:
        return True, code, body, reason
    if body:
        try:
            obj = json.loads(body.decode('utf-8', errors='replace'))
            if isinstance(obj, dict):
                keys = list(obj.keys())[:5]
                return False, code, body, f'JSON (не .torrent): keys={keys}'
            return False, code, body, f'JSON (не .torrent): {type(obj).__name__}'
        except Exception:
            pass
        return False, code, body, f'{reason}; начало: {body[:120]!r}'
    return False, code, body, reason


# --- main ----------------------------------------------------------------

def _resolve_config(args) -> tuple[str, int, str, str] | None:
    if args.host:
        return args.host, args.port, args.user or '', args.password or ''
    if not args.config.exists():
        print(f'Не найден {args.config} и не указан --host', file=sys.stderr)
        return None
    try:
        from config import Config  # type: ignore
    except ImportError as exc:
        print(f'Не удалось импортировать config.py: {exc}', file=sys.stderr)
        return None
    try:
        cfg = Config.from_settings_ini(args.config)
    except Exception as exc:
        print(f'Ошибка чтения {args.config}: {exc}', file=sys.stderr)
        return None
    target = None
    for c in cfg.clients:
        if args.client is not None and c.id != args.client:
            continue
        target = c
        break
    if target is None:
        print(f'Клиент {args.client} не найден', file=sys.stderr)
        return None
    parsed = urllib.parse.urlsplit(target.base_url)
    default_port = 443 if parsed.scheme == 'https' else 8080
    return (parsed.hostname or '127.0.0.1',
            parsed.port or default_port,
            target.username, target.password)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description='Проверка недокументированных .torrent-эндпоинтов '
                    'uTorrent Web UI.')
    parser.add_argument('--host', help='хост uTorrent Web UI')
    parser.add_argument('--port', type=int, default=8080)
    parser.add_argument('--user', default='')
    parser.add_argument('--password', default='')
    parser.add_argument('--config', type=Path, default=Path('settings.ini'),
                        help='settings.ini (для [client-N])')
    parser.add_argument('--client', type=int,
                        help='ID клиента client-N из settings.ini')
    parser.add_argument('--hash', help='info_hash для теста (иначе первый '
                                      'из ?list=1)')
    parser.add_argument('--scheme', default='http', choices=('http', 'https'))
    parser.add_argument('--verbose', '-v', action='store_true')
    args = parser.parse_args(argv)

    resolved = _resolve_config(args)
    if resolved is None:
        return 2
    host, port, user, password = resolved
    base_url = f'{args.scheme}://{host}:{port}'

    print('=' * 78)
    print(f'test_utorrent_api.py — {base_url}')
    print('=' * 78)

    opener = build_opener(user, password, base_url)

    # [1] Проверить, что Web UI вообще отвечает.
    print('\n[1] Проверка доступности /gui/')
    code, hdrs, body, err = http_get(opener, base_url + '/gui/', timeout=10)
    if code is None:
        print(f'  ✗ сетевая ошибка: {err}')
        print(f'  Проверьте хост/порт/сеть. Для HTTPS укажите --scheme https.')
        return 2
    print(f'  HTTP {code}'
          + (f', размер {len(body)} байт' if body else ''))
    if code == 401:
        print(f'  ⚠ 401 Unauthorized — проверьте --user/--password')
    elif code == 200:
        print(f'  ✓ Web UI отвечает')
    else:
        print(f'  ⚠ неожиданный код, продолжаем тесты')

    # [2] Токен.
    print('\n[2] Получение токена (/gui/token.html)')
    token = get_token(opener, base_url, verbose=args.verbose)
    if token:
        print(f'  ✓ токен получен: {token[:8]}...')
    else:
        print(f'  ⚠ токен не получен — попробуем только Basic auth')

    # [3] Список торрентов — нужен hash.
    print('\n[3] Запрос ?list=1')
    code, list_data = fetch_list(opener, base_url, token)
    if code is None or not isinstance(list_data, dict):
        print(f'  ✗ не удалось: {list_data}')
        if not args.hash:
            print(f'  Без ?list=1 невозможно получить hash для теста.')
            return 2
        info_hash = args.hash.strip().upper()
        print(f'  → используем --hash={info_hash}')
    elif 'error' in list_data:
        print(f'  ✗ {list_data["error"]}')
        if not args.hash:
            return 2
        info_hash = args.hash.strip().upper()
        print(f'  → используем --hash={info_hash}')
    else:
        build = list_data.get('build', '?')
        torrents = list_data.get('torrents', [])
        print(f'  ✓ build={build}, торрентов: {len(torrents)}')
        if args.hash:
            info_hash = args.hash.strip().upper()
        else:
            h, name = extract_first_hash(list_data)
            if h is None:
                print(f'  ✗ не удалось извлечь hash: {name}')
                return 2
            info_hash = h
            print(f'  → тестируем на hash={info_hash}  name={name!r}')

    # [4] Тесты недокументированных URL.
    print(f'\n[4] Тестирование .torrent-эндпоинтов (hash={info_hash})')

    results: list[tuple[str, bool, str]] = []

    # Вариант 1: /gui/<hash>.torrent (upper и lower).
    for label, h in (('upper', info_hash), ('lower', info_hash.lower())):
        url = f'{base_url.rstrip("/")}/gui/{h}.torrent'
        if token:
            url += f'?token={urllib.parse.quote(token)}'
        print(f'\n  ── /gui/<hash>.torrent [{label}]')
        ok, _code, _body, reason = test_endpoint(
            opener, url, verbose=args.verbose)
        results.append((f'/gui/<hash>.torrent [{label}]', ok, reason))
        if ok:
            break

    # Вариант 2: ?action=getfile&hash=<hash> (недокументированный).
    url = f'{base_url.rstrip("/")}/gui/?action=getfile&hash={info_hash}'
    if token:
        url += f'&token={urllib.parse.quote(token)}'
    print(f'\n  ── ?action=getfile&hash=<hash>')
    ok, _code, _body, reason = test_endpoint(
        opener, url, verbose=args.verbose)
    results.append(('?action=getfile&hash=<hash>', ok, reason))

    # Вариант 3: ?action=getprops (документированный, для сверки).
    url = f'{base_url.rstrip("/")}/gui/?action=getprops&hash={info_hash}'
    if token:
        url += f'&token={urllib.parse.quote(token)}'
    print(f'\n  ── ?action=getprops&hash=<hash>  (документированный)')
    ok, _code, _body, reason = test_endpoint(
        opener, url, verbose=args.verbose)
    results.append(('?action=getprops (для сверки, ожидается JSON)',
                    ok, reason))

    # [5] Сводка.
    print('\n' + '=' * 78)
    print('СВОДКА')
    print('=' * 78)
    any_ok = False
    for name, ok, reason in results:
        mark = '✓' if ok else '✗'
        print(f'  {mark} {name}')
        print(f'      {reason}')
        if ok:
            any_ok = True
    print()

    if any_ok:
        print('РЕЗУЛЬТАТ: хотя бы один .torrent-эндпоинт работает.')
        print('  → UTorrentClient.torrent_bytes() можно реализовать через него.')
        print('  → Всё равно оставьте fallback на чтение с диска (torrent_dir).')
        return 0
    print('РЕЗУЛЬТАТ: .torrent через API недоступен.')
    print('  → Вариант A (недокументированный URL) не работает на этой сборке.')
    print('  → Используйте вариант B: [client-N] torrent_dir + чтение')
    print('    .torrent с диска (%APPDATA%\\uTorrent\\*.torrent).')
    print('  → Поддержка uTorrent без .torrent-файла невозможна.')
    return 1


if __name__ == '__main__':
    sys.exit(main())
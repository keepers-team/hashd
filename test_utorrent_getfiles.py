#!/usr/bin/env python3
"""test_utorrent_getfiles.py — проверить ?action=getfiles на uTorrent Web UI.

Документированный метод. В отличие от ?action=getfile (без "s", которого
нет), getfiles отдаёт список файлов торрента. Используется для проверки,
можно ли получить список файлов через API без .torrent-файла.

Проверяет:
  [1] /gui/  — доступность
  [2] token
  [3] ?list=1 — список торрентов + структура первой записи с индексами
  [4] ?action=getfiles&hash=X (несколько вариантов auth)
  [5] ?action=getsettings (для сравнения — работает ли ?action=* вообще)

Использование:
    python test_utorrent_getfiles.py --host 192.168.4.150 --port 8080 --user admin --password pass
    python test_utorrent_getfiles.py --host ... --limit 5 --verbose
    python test_utorrent_getfiles.py --host ... --hash E179703E...

Выход:
  0 — getfiles работает, JSON с files получен
  1 — getfiles не работает
  2 — сеть/конфигурация
"""
from __future__ import annotations

import argparse
import json
import re
import sys
import urllib.error
import urllib.parse
import urllib.request


TOKEN_RE = re.compile(rb"<div[^>]*id=['\"]token['\"][^>]*>([^<]+)</div>")


# --- HTTP с Basic/Digest -------------------------------------------------

def build_opener(user: str, password: str,
                 base_url: str | None = None
                 ) -> urllib.request.OpenerDirector:
    mgr = urllib.request.HTTPPasswordMgrWithDefaultRealm()
    if user or password:
        uri = (base_url.rstrip('/') + '/') if base_url else 'http://localhost/'
        mgr.add_password(None, uri, user, password)
    handlers: list[urllib.request.BaseHandler] = []
    if user or password:
        handlers.append(urllib.request.HTTPBasicAuthHandler(mgr))
        handlers.append(urllib.request.HTTPDigestAuthHandler(mgr))
    return urllib.request.build_opener(*handlers)


def http_get(opener, url: str, timeout: float = 15.0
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


# --- token / list --------------------------------------------------------

def get_token(opener, base_url: str) -> str | None:
    url = base_url.rstrip('/') + '/gui/token.html'
    code, hdrs, body, err = http_get(opener, url, timeout=10)
    if code != 200 or not body:
        return None
    m = TOKEN_RE.search(body)
    if not m:
        return None
    return m.group(1).decode('ascii', errors='replace')


def fetch_list(opener, base_url: str, token: str | None
               ) -> dict | None:
    url = base_url.rstrip('/') + '/gui/?list=1'
    if token:
        url += '&token=' + urllib.parse.quote(token)
    code, hdrs, body, err = http_get(opener, url, timeout=15)
    if code != 200 or not body:
        return None
    try:
        return json.loads(body.decode('utf-8', errors='replace'))
    except (ValueError, UnicodeError):
        return None


# --- утилиты ------------------------------------------------------------

def looks_like_path(s) -> bool:
    if not isinstance(s, str) or len(s) < 3:
        return False
    if s[0].isalpha() and s[1] == ':' and s[2] in '\\/':
        return True
    if s.startswith('/') or s.startswith('\\\\'):
        return True
    return False


def short_repr(v, limit: int = 80) -> str:
    r = repr(v)
    if len(r) > limit:
        return r[:limit - 3] + '...'
    return r


# --- getfiles ------------------------------------------------------------

def try_getfiles(opener, base_url: str, info_hash: str,
                 token: str | None, verbose: bool
                 ) -> tuple[bool, dict | None, str | None]:
    """Пробует несколько вариантов auth/form для ?action=getfiles.

    Возвращает (ok, parsed_json, used_label).
    """
    variants: list[tuple[str, str]] = []
    base = base_url.rstrip('/') + '/gui/?action=getfiles'

    if token:
        variants.append((
            'getfiles (hash upper) + token',
            f'{base}&hash={info_hash}&token={urllib.parse.quote(token)}',
        ))
        variants.append((
            'getfiles (hash lower) + token',
            f'{base}&hash={info_hash.lower()}&token={urllib.parse.quote(token)}',
        ))
    variants.append((
        'getfiles (hash upper, только Basic)',
        f'{base}&hash={info_hash}',
    ))
    variants.append((
        'getfiles (hash upper, token в конце — другой порядок)',
        f'{base}&token={urllib.parse.quote(token or "")}&hash={info_hash}',
    ))

    for label, url in variants:
        if verbose:
            print(f'      [{label}] GET {url}')
        code, hdrs, body, err = http_get(opener, url, timeout=15)
        if code is None:
            if verbose:
                print(f'        → сетевая ошибка: {err}')
            continue
        ct = (hdrs or {}).get('Content-Type', '?')
        size = len(body) if body else 0
        if verbose or code != 200:
            print(f'      [{label}] HTTP {code}, CT={ct!r}, size={size}')
        if code == 200 and body:
            try:
                data = json.loads(body.decode('utf-8', errors='replace'))
                return True, data, label
            except (ValueError, UnicodeError):
                if verbose:
                    print(f'        → JSON parse error, body[:200]={body[:200]!r}')
        elif code != 200 and body and verbose:
            print(f'        body[:200] = {body[:200]!r}')
    return False, None, None


# --- main ----------------------------------------------------------------

def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description='Проверка ?action=getfiles на uTorrent Web UI.')
    parser.add_argument('--host', required=True)
    parser.add_argument('--port', type=int, default=8080)
    parser.add_argument('--user', default='')
    parser.add_argument('--password', default='')
    parser.add_argument('--scheme', default='http', choices=('http', 'https'))
    parser.add_argument('--limit', type=int, default=3,
                        help='сколько торрентов проверить (default 3)')
    parser.add_argument('--hash', help='конкретный info_hash')
    parser.add_argument('--verbose', '-v', action='store_true')
    args = parser.parse_args(argv)

    base_url = f'{args.scheme}://{args.host}:{args.port}'
    print('=' * 78)
    print(f'test_utorrent_getfiles.py — {base_url}')
    print('=' * 78)

    opener = build_opener(args.user, args.password, base_url)

    # [1] доступность
    print('\n[1] Проверка /gui/')
    code, hdrs, body, err = http_get(opener, base_url + '/gui/', timeout=10)
    if code is None:
        print(f'  ✗ сетевая ошибка: {err}')
        return 2
    print(f'  HTTP {code}')
    if code != 200:
        print(f'  ⚠ продолжаем, но результат может быть недостоверным')

    # [2] токен
    print('\n[2] Токен')
    token = get_token(opener, base_url)
    if token:
        print(f'  ✓ token = {token[:8]}...')
    else:
        print(f'  ⚠ не получен — работаем только с Basic auth')

    # [3] list
    print('\n[3] ?list=1')
    list_data = fetch_list(opener, base_url, token)
    if not list_data or not isinstance(list_data.get('torrents'), list):
        print(f'  ✗ не удалось получить список торрентов')
        return 2
    build = list_data.get('build', '?')
    torrents = list_data['torrents']
    print(f'  ✓ build={build}, торрентов: {len(torrents)}')
    if not torrents:
        print('  ✗ нет торрентов — нечего тестировать')
        return 1

    print('\n[4] Структура первой записи ?list=1 (raw, с индексами)')
    sample = torrents[0]
    for i, v in enumerate(sample):
        marker = '  ← похоже на путь' if looks_like_path(v) else ''
        print(f'    [{i:2}] {short_repr(v)}{marker}')

    # [5] getfiles
    print(f'\n[5] ?action=getfiles (до {min(args.limit, len(torrents))} торрентов)')
    any_ok = False
    for idx, row in enumerate(torrents[:args.limit]):
        if not isinstance(row, list) or not row:
            continue
        info_hash = row[0] if isinstance(row[0], str) else None
        name = row[2] if len(row) > 2 else '?'
        if not info_hash or len(info_hash) != 40:
            continue
        if args.hash and info_hash.upper() != args.hash.upper():
            continue

        print(f'\n  ── [{idx}] hash={info_hash}  name={short_repr(name)}')

        ok, data, used = try_getfiles(
            opener, base_url, info_hash, token, verbose=args.verbose)

        if not ok:
            print(f'    ✗ getfiles не вернул JSON ни в одном варианте')
            continue

        any_ok = True
        files = data.get('files') if isinstance(data, dict) else None
        if not isinstance(files, list):
            keys = list(data.keys()) if isinstance(data, dict) else type(data).__name__
            print(f'    ⚠ JSON получен ({used}), но без "files": {keys}')
            if args.verbose:
                print(f'    полный ответ: {json.dumps(data, ensure_ascii=False)[:500]!r}')
            continue

        print(f'    ✓ getfiles OK ({used}), файлов: {len(files)}')
        for i, f in enumerate(files[:5]):
            print(f'      [{i}] {short_repr(f)}')
        if len(files) > 5:
            print(f'      ... и ещё {len(files) - 5}')

        # Пытаемся реконструировать полный путь.
        # file entry: [index, name, size, downloaded, priority]
        # (по документации uT; порядок может отличаться в старых сборках)
        if files and isinstance(files[0], list) and len(files[0]) >= 2:
            rel_name = files[0][1]
            path_candidates = [(j, row[j]) for j in range(len(row))
                               if looks_like_path(row[j])]
            if path_candidates:
                sp_idx, sp_val = path_candidates[0]
                norm_rel = rel_name.replace('\\', '/')
                full = sp_val.rstrip('\\/') + '/' + norm_rel
                print(f'    → save_path кандидат: index {sp_idx} = {sp_val!r}')
                print(f'      + filename: {rel_name!r}')
                print(f'      = полный:   {full!r}')
            else:
                print(f'    ⚠ save_path не найден в row (поля: {len(row)})')

    # [6] заодно проверим getsettings — работает ли ?action=* вообще.
    print('\n[6] ?action=getsettings (диагностика: работают ли ?action=*)')
    url = base_url.rstrip('/') + '/gui/?action=getsettings'
    if token:
        url += '&token=' + urllib.parse.quote(token)
    code, hdrs, body, err = http_get(opener, url, timeout=10)
    if code == 200 and body:
        try:
            data = json.loads(body.decode('utf-8', errors='replace'))
            print(f'  ✓ getsettings работает, ключей: {len(data) if isinstance(data, dict) else "?"}')
        except (ValueError, UnicodeError):
            print(f'  ⚠ HTTP 200, но не JSON (body[:120]={body[:120]!r})')
    else:
        print(f'  ✗ HTTP {code}, body[:120]={(body or b"")[:120]!r}')

    print('\n' + '=' * 78)
    print('СВОДКА')
    print('=' * 78)
    if any_ok:
        print('РЕЗУЛЬТАТ: ?action=getfiles работает.')
        print('  → hashd может получить список файлов (name, size) через API.')
        print('  → Полный путь = save_path (из ?list=1) + "/" + filename.')
        print('  → Этого достаточно для SHA256 и отправки, но без piece-check.')
        return 0
    print('РЕЗУЛЬТАТ: ?action=getfiles НЕ работает на этой сборке.')
    print('  → Список файлов через API получить нельзя.')
    print('  → Единственный путь для uT — чтение .torrent с диска (torrent_dir).')
    return 1


if __name__ == '__main__':
    sys.exit(main())
#!/usr/bin/env python3
"""test_utorrent_full.py — полное исследование uTorrent Web API.

Проверяет всё, что можно проверить безопасно:
  [1] /gui/ — доступность
  [2] Токен (/gui/token.html)
  [3] ?list=1 — все 19 полей записи с расшифровкой
  [4] ?list=1&cid=N — инкрементальный polling (если поддерживается)
  [5] ?action=getfiles — список файлов (несколько вариантов порядка параметров)
  [6] ?action=getprops — свойства торрента
  [7] ?action=getsettings — настройки клиента
  [8] ?action=getstats — статистика
  [9] ?action=getxferhistory — история transfer'ов
  [10] Форматы hash (upper/lower, множественные, с пробелом)

С --allow-mutating дополнительно:
  [11] ?action=pause / ?action=start — управление торрентом (round-trip
       с восстановлением исходного состояния)
  [12] ?action=setprops&s=label&v=... — установка метки (round-trip
       с восстановлением исходной)

С --allow-recheck (требует --allow-mutating):
  [13] ?action=recheck — force recheck (тяжёлая операция на диске!)

Никогда не вызывает: add-url, add-file, remove, removedata.

Использование:
    python test_utorrent_full.py --host 192.168.4.150 --user admin --password pass
    python test_utorrent_full.py --host ... --allow-mutating
    python test_utorrent_full.py --host ... --allow-mutating --allow-recheck --verbose

Выход:
  0 — базовые (read-only) эндпоинты работают
  1 — критичные эндпоинты недоступны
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


# --- HTTP ----------------------------------------------------------------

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
    """Возвращает (code, headers, body, error)."""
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


def try_json(opener, url: str, timeout: float = 15.0
             ) -> tuple[int | None, object | None, str | None, int]:
    code, _hdrs, body, err = http_get(opener, url, timeout=timeout)
    if code is None:
        return None, None, f'сетевая ошибка: {err}', 0
    if body is None:
        return code, None, None, 0
    size = len(body)
    try:
        return code, json.loads(body.decode('utf-8', errors='replace')), None, size
    except (ValueError, UnicodeError) as exc:
        return code, None, f'JSON parse: {exc} body[:200]={body[:200]!r}', size


def build_url(base_url: str, params: dict[str, str] | list[tuple[str, str]],
              token: str | None) -> str:
    base = base_url.rstrip('/') + '/gui/'
    pairs: list[tuple[str, str]] = []
    if token:
        pairs.append(('token', token))
    if isinstance(params, dict):
        pairs.extend(params.items())
    else:
        pairs.extend(params)
    return base + '?' + urllib.parse.urlencode(pairs)


# --- Утилиты ------------------------------------------------------------

def get_token(opener, base_url: str) -> str | None:
    code, _hdrs, body, _err = http_get(
        opener, base_url.rstrip('/') + '/gui/token.html', timeout=10)
    if code != 200 or not body:
        return None
    m = TOKEN_RE.search(body)
    return m.group(1).decode('ascii', errors='replace') if m else None


def short(v, n: int = 90) -> str:
    r = repr(v)
    return r if len(r) <= n else r[:n - 3] + '...'


def looks_like_path(s) -> bool:
    if not isinstance(s, str) or len(s) < 3:
        return False
    if s[0].isalpha() and s[1] == ':' and s[2] in '\\/':
        return True
    if s.startswith('/') or s.startswith('\\\\'):
        return True
    return False


STATUS_BITS = [
    (1, 'started'),
    (2, 'checking'),
    (4, 'start_after_check'),
    (8, 'checked'),
    (16, 'error'),
    (32, 'paused'),
    (64, 'queued'),
    (128, 'loaded'),
]


def decode_status(status) -> str:
    if not isinstance(status, int):
        return f'{status!r} (не int)'
    flags = [name for bit, name in STATUS_BITS if status & bit]
    return f'{status} = ' + ' | '.join(flags) if flags else f'{status} = 0'


LIST_FIELDS = {
    0: 'hash',
    1: 'status',
    2: 'name',
    3: 'size',
    4: 'percent_progress_ppm',
    5: 'downloaded',
    6: 'uploaded',
    7: 'ratio_ppm',
    8: 'upload_speed',
    9: 'download_speed',
    10: 'eta_seconds',
    11: 'label',
    12: 'peers_connected',
    13: 'peers_swarm',
    14: 'seeds_connected',
    15: 'seeds_swarm',
    16: 'availability_ppm',
    17: 'queue_order',
    18: 'remaining',
}


def render_list_row(row: list, idx: int) -> None:
    if not isinstance(row, list):
        print(f'    [{idx:2}] не list: {type(row).__name__}')
        return
    for i, v in enumerate(row):
        fname = LIST_FIELDS.get(i, '?')
        extra = ''
        if i == 1:
            extra = '  (' + decode_status(v) + ')'
        elif i == 4 and isinstance(v, int):
            extra = f'  ({v / 10:.1f}%)'
        elif i == 7 and isinstance(v, int):
            extra = f'  (ratio={v / 1000:.3f})'
        elif i == 16 and isinstance(v, int):
            extra = f'  (avail={v / 65536:.2f})'
        elif looks_like_path(v):
            extra = '  ← похоже на save_path'
        print(f'    [{i:2}] {fname:<22} {short(v)}{extra}')


# --- [3] list=1 ----------------------------------------------------------

def section_list(opener, base_url: str, token: str | None
                 ) -> dict | None:
    print('\n[3] ?list=1')
    code, data, err, size = try_json(
        opener, build_url(base_url, {'list': '1'}, token))
    if code != 200 or not isinstance(data, dict):
        print(f'  ✗ HTTP {code}, err={err}')
        return None
    torrents = data.get('torrents')
    if not isinstance(torrents, list):
        print(f'  ✗ нет массива "torrents": keys={list(data.keys())}')
        return None
    print(f'  ✓ build={data.get("build", "?")}  '
          f'ключи: {sorted(data.keys())}')
    print(f'  торрентов: {len(torrents)}')
    if torrents:
        print(f'\n  Структура первой записи ({len(torrents[0])} полей):')
        render_list_row(torrents[0], 0)
    return data


# --- [4] list=1&cid=N ---------------------------------------------------

def section_list_cid(opener, base_url: str, token: str | None,
                     list_data: dict | None) -> None:
    print('\n[4] ?list=1&cid=N (инкрементальный polling)')
    if not isinstance(list_data, dict):
        print('  ✗ нет list=1 (шаг 3) — пропуск')
        return
    cid = list_data.get('torrentc')
    if cid is None:
        print(f'  ✗ torrentc не найден в ответе. '
              f'Ключи: {sorted(list_data.keys())}')
        print(f'  → инкрементальный polling не поддерживается')
        return
    print(f'  torrentc (cache id) = {cid}')
    code, data, err, size = try_json(
        opener, build_url(base_url, {'list': '1', 'cid': str(cid)}, token))
    if code != 200 or not isinstance(data, dict):
        print(f'  ✗ HTTP {code}, err={err}')
        return
    torrents = data.get('torrents', [])
    if isinstance(torrents, list):
        print(f'  ✓ torrents: {len(torrents)} (обычно 0 — нет изменений)')
        print(f'  новые поля: {sorted(data.keys())}')
    else:
        print(f'  ⚠ torrents не list')


# --- [5] getfiles --------------------------------------------------------

def parse_getfiles_response(data) -> tuple[bool, list | None, str | None]:
    if isinstance(data, dict):
        raw = data.get('files')
    elif isinstance(data, list):
        raw = data
    else:
        return False, None, f'неожиданный тип: {type(data).__name__}'
    if raw is None:
        return False, None, (
            f'нет поля "files" '
            f'(keys={list(data.keys()) if isinstance(data, dict) else "list"})')
    if isinstance(raw, list) and len(raw) == 2 and isinstance(raw[0], str):
        if not isinstance(raw[1], list):
            return False, None, f'raw[1] не list: {type(raw[1]).__name__}'
        return True, raw[1], None
    if isinstance(raw, list) and (not raw or isinstance(raw[0], list)):
        return True, raw, None
    return False, None, f'неизвестная форма: {short(raw)}'


def section_getfiles(opener, base_url: str, token: str | None,
                     torrents: list, limit: int, verbose: bool
                     ) -> None:
    print(f'\n[5] ?action=getfiles (до {limit} торрентов)')
    if not torrents:
        print('  ⚠ нет торрентов — пропуск')
        return
    any_ok = False
    for idx, row in enumerate(torrents[:limit]):
        if not isinstance(row, list) or not row or len(row[0]) != 40:
            continue
        h = row[0]
        name = row[2] if len(row) > 2 else '?'
        print(f'\n  ── [{idx}] {short(name, 60)}  hash={h[:12]}...')

        # Вариант 1: token первым, hash после (работает на build=25302)
        url = build_url(
            base_url, [('action', 'getfiles'), ('hash', h)], token)
        if verbose:
            print(f'    [token→action→hash] {url}')
        code, data, err, size = try_json(opener, url)
        if verbose or code != 200:
            print(f'    [token→action→hash] HTTP {code}, size={size}'
                  + (f', err={err}' if err else ''))
        got = False
        if code == 200:
            ok, files, perr = parse_getfiles_response(data)
            if ok:
                got = True
                any_ok = True
                print(f'    ✓ файлов: {len(files)}')
                for i, f in enumerate(files[:3]):
                    print(f'        [{i}] {short(f)}')
                if len(files) > 3:
                    print(f'        ... и ещё {len(files) - 3}')
                if files and isinstance(files[0], list):
                    fields = ['name', 'size', 'downloaded', 'priority',
                              '?', '?', '?']
                    print(f'        поля файла: {len(files[0])}')
                    for fi, fv in enumerate(files[0][:7]):
                        lbl = fields[fi] if fi < len(fields) else '?'
                        print(f'          [{fi}] {lbl:<10} {short(fv, 60)}')
            else:
                print(f'    ⚠ HTTP 200, но {perr}')

        # Вариант 2: hash→token (заведомо плохой порядок для 25302)
        if not got and token:
            url = base_url.rstrip('/') + '/gui/?' + urllib.parse.urlencode(
                [('action', 'getfiles'), ('hash', h), ('token', token)])
            if verbose:
                print(f'    [action→hash→token] {url}')
            code2, data2, err2, size2 = try_json(opener, url)
            if verbose or code2 != 200:
                print(f'    [action→hash→token] HTTP {code2}, size={size2}'
                      + (f', err={err2}' if err2 else ''))
            if code2 == 200:
                ok, files, perr = parse_getfiles_response(data2)
                if ok:
                    any_ok = True
                    print(f'    ✓ файлов: {len(files)}')

        if not got:
            print(f'    ✗ getfiles не вернул файлов')
    if not any_ok:
        print(f'\n  ✗ getfiles не вернул файлов ни для одного торрента')


# --- [6] getprops --------------------------------------------------------

def section_getprops(opener, base_url: str, token: str | None,
                     torrents: list, limit: int, verbose: bool
                     ) -> None:
    print(f'\n[6] ?action=getprops (до {limit} торрентов)')
    if not torrents:
        return
    for idx, row in enumerate(torrents[:limit]):
        if not isinstance(row, list) or not row or len(row[0]) != 40:
            continue
        h = row[0]
        print(f'\n  ── [{idx}] hash={h[:12]}...')
        url = build_url(base_url, {'action': 'getprops', 'hash': h}, token)
        code, data, err, size = try_json(opener, url)
        if code != 200:
            print(f'    ✗ HTTP {code}, size={size}, err={err}')
            continue
        if not isinstance(data, dict):
            print(f'    ⚠ HTTP 200, но не dict: {type(data).__name__}')
            continue
        print(f'    ✓ ключи верхнего уровня: {sorted(data.keys())}')
        props = data.get(h) or data.get(h.lower()) or data.get(h.upper())
        if isinstance(props, list):
            print(f'    свойств: {len(props)}')
            for prop in props[:15]:
                print(f'      {short(prop)}')
            if len(props) > 15:
                print(f'      ... и ещё {len(props) - 15}')
        else:
            if verbose:
                print(f'    тело: {short(data, 200)}')


# --- [7] getsettings -----------------------------------------------------

def section_getsettings(opener, base_url: str, token: str | None,
                        verbose: bool) -> None:
    print('\n[7] ?action=getsettings')
    url = build_url(base_url, {'action': 'getsettings'}, token)
    code, data, err, size = try_json(opener, url)
    if code != 200:
        print(f'  ✗ HTTP {code}, size={size}, err={err}')
        return
    if not isinstance(data, (dict, list)):
        print(f'  ⚠ HTTP 200, но не dict/list')
        return
    print(f'  ✓ получен, size={size}')
    if isinstance(data, dict):
        print(f'  ключи: {sorted(data.keys())[:10]}')
        settings = data.get('settings')
        if isinstance(settings, list):
            print(f'  настроек: {len(settings)}')
            for s in settings[:20]:
                print(f'    {short(s)}')
            if len(settings) > 20:
                print(f'    ... и ещё {len(settings) - 20}')
    elif isinstance(data, list):
        print(f'  элементов: {len(data)}')
        for s in data[:20]:
            print(f'    {short(s)}')


# --- [8] getstats --------------------------------------------------------

def section_getstats(opener, base_url: str, token: str | None) -> None:
    print('\n[8] ?action=getstats')
    url = build_url(base_url, {'action': 'getstats'}, token)
    code, data, err, size = try_json(opener, url)
    if code != 200:
        print(f'  ✗ HTTP {code}, size={size}, err={err}')
        return
    if not isinstance(data, (dict, list)):
        print(f'  ⚠ HTTP 200, но не dict/list: {type(data).__name__}')
        return
    print(f'  ✓ получен, size={size}')
    if isinstance(data, dict):
        print(f'  ключи: {sorted(data.keys())}')
        for k in sorted(data.keys())[:15]:
            print(f'    {k} = {short(data[k])}')
    else:
        print(f'  элементы:')
        for s in data[:15]:
            print(f'    {short(s)}')


# --- [9] getxferhistory --------------------------------------------------

def section_getxferhistory(opener, base_url: str, token: str | None) -> None:
    print('\n[9] ?action=getxferhistory')
    url = build_url(base_url, {'action': 'getxferhistory'}, token)
    code, data, err, size = try_json(opener, url)
    if code != 200:
        print(f'  ✗ HTTP {code}, size={size}, err={err}')
        return
    if not isinstance(data, (dict, list)):
        print(f'  ⚠ HTTP 200, но не dict/list')
        return
    print(f'  ✓ получен, size={size}')
    if isinstance(data, dict):
        print(f'  ключи: {sorted(data.keys())[:10]}')


# --- [10] Форматы hash --------------------------------------------------

def section_hash_forms(opener, base_url: str, token: str | None,
                       torrents: list, verbose: bool) -> None:
    print('\n[10] Форматы hash в getfiles')
    if not torrents:
        return
    row = torrents[0]
    if not isinstance(row, list) or not row or len(row[0]) != 40:
        return
    h_upper = row[0]
    h_lower = h_upper.lower()
    variants = [
        ('upper (стандарт)', h_upper),
        ('lower', h_lower),
        ('upper + пробел в конце', h_upper + ' '),
        ('мусорный hash', 'A' * 40),
    ]
    for label, h in variants:
        url = build_url(base_url, {'action': 'getfiles', 'hash': h}, token)
        code, data, err, size = try_json(opener, url)
        mark = '✓' if code == 200 else '✗'
        if verbose:
            print(f'  {mark} [{label}] HTTP {code}, size={size}')
        else:
            print(f'  {mark} [{label}] HTTP {code}')


# --- [11] pause/start ---------------------------------------------------

def section_pause_start(opener, base_url: str, token: str | None,
                        torrents: list, allow: bool) -> None:
    print('\n[11] ?action=pause / ?action=start (round-trip)')
    if not allow:
        print('  ⚠ пропущено (нужен --allow-mutating)')
        return
    if not torrents:
        return
    target = None
    for row in torrents:
        if (isinstance(row, list) and len(row) > 2
                and len(row[0]) == 40 and isinstance(row[1], int)):
            status = row[1]
            if status & 1:
                target = row
                break
    if target is None:
        print('  ⚠ нет started торрентов для теста')
        return
    h = target[0]
    name = target[2] if len(target) > 2 else '?'
    print(f'  ── target: {short(name, 60)}  hash={h[:12]}...')

    def get_status() -> int | None:
        url = build_url(base_url, {'list': '1'}, token)
        code, _hdrs, body, _err = http_get(opener, url)
        if code != 200 or not body:
            return None
        try:
            data = json.loads(body.decode('utf-8', errors='replace'))
        except (ValueError, UnicodeError):
            return None
        if not isinstance(data, dict):
            return None
        for r in data.get('torrents', []):
            if isinstance(r, list) and r and r[0] == h:
                return r[1] if isinstance(r[1], int) else None
        return None

    print(f'  исходный status: {decode_status(target[1])}')
    was_started = bool(target[1] & 1)
    was_paused = bool(target[1] & 32)

    # pause
    url = build_url(base_url, {'action': 'pause', 'hash': h}, token)
    code, _hdrs, _body, _err = http_get(opener, url)
    print(f'  pause → HTTP {code}')
    if code != 200:
        print(f'  ✗ pause не работает')
        return

    st = get_status()
    print(f'  status после pause: '
          f'{decode_status(st) if st is not None else "?"}')
    ok_pause = bool(st is not None and st & 32)

    # start
    url = build_url(base_url, {'action': 'start', 'hash': h}, token)
    code, _hdrs, _body, _err = http_get(opener, url)
    print(f'  start → HTTP {code}')
    st2 = get_status()
    print(f'  status после start: '
          f'{decode_status(st2) if st2 is not None else "?"}')
    ok_start = bool(st2 is not None and st2 & 1)

    # восстановить исходное состояние
    if was_paused:
        url = build_url(base_url, {'action': 'pause', 'hash': h}, token)
        http_get(opener, url)
        print(f'  восстановлено: paused (было paused)')
    elif was_started:
        url = build_url(base_url, {'action': 'start', 'hash': h}, token)
        http_get(opener, url)
        print(f'  восстановлено: started (было started)')

    print(f'  итог: pause={"OK" if ok_pause else "FAIL"}, '
          f'start={"OK" if ok_start else "FAIL"}')


# --- [12] setprops label -----------------------------------------------

def section_setprops_label(opener, base_url: str, token: str | None,
                           torrents: list, allow: bool) -> None:
    print('\n[12] ?action=setprops&s=label (round-trip метки)')
    if not allow:
        print('  ⚠ пропущено (нужен --allow-mutating)')
        return
    if not torrents:
        return
    row = torrents[0]
    if not isinstance(row, list) or len(row) < 12:
        print('  ⚠ нет полей для теста')
        return
    h = row[0]
    name = row[2] if len(row) > 2 else '?'
    original_label = row[11] if isinstance(row[11], str) else ''
    print(f'  ── target: {short(name, 60)}')
    print(f'  исходная метка: {original_label!r}')

    def read_label() -> str | None:
        url = build_url(base_url, {'list': '1'}, token)
        code, _hdrs, body, _err = http_get(opener, url)
        if code != 200 or not body:
            return None
        try:
            data = json.loads(body.decode('utf-8', errors='replace'))
        except (ValueError, UnicodeError):
            return None
        if not isinstance(data, dict):
            return None
        for r in data.get('torrents', []):
            if isinstance(r, list) and r and r[0] == h:
                return r[11] if len(r) > 11 and isinstance(r[11], str) else ''
        return None

    test_label = '__hashd_test__'
    url = build_url(
        base_url,
        [('action', 'setprops'), ('hash', h), ('s', 'label'),
         ('v', test_label)],
        token,
    )
    code, _hdrs, _body, _err = http_get(opener, url)
    print(f'  setprops label={test_label!r} → HTTP {code}')
    if code != 200:
        print(f'  ✗ setprops не работает (или требует другой формат)')
        return

    read_back = read_label()
    print(f'  прочитано обратно: {read_back!r}')
    ok_set = (read_back == test_label)

    url = build_url(
        base_url,
        [('action', 'setprops'), ('hash', h), ('s', 'label'),
         ('v', original_label)],
        token,
    )
    code, _hdrs, _body, _err = http_get(opener, url)
    print(f'  restore label={original_label!r} → HTTP {code}')
    restored = read_label()
    print(f'  восстановлено: {restored!r}')
    ok_restore = (restored == original_label)

    print(f'  итог: set={"OK" if ok_set else "FAIL"}, '
          f'restore={"OK" if ok_restore else "FAIL"}')


# --- [13] recheck -------------------------------------------------------

def section_recheck(opener, base_url: str, token: str | None,
                    torrents: list, allow_mutating: bool,
                    allow_recheck: bool) -> None:
    print('\n[13] ?action=recheck (⚠ тяжёлая операция на диске!)')
    if not allow_mutating:
        print('  ⚠ пропущено (нужен --allow-mutating)')
        return
    if not allow_recheck:
        print('  ⚠ пропущено (нужен --allow-recheck, тяжёлая операция)')
        return
    if not torrents:
        return
    target = None
    min_size = None
    for row in torrents:
        if (isinstance(row, list) and len(row) > 3
                and len(row[0]) == 40 and isinstance(row[3], int)):
            if min_size is None or row[3] < min_size:
                target = row
                min_size = row[3]
    if target is None:
        print('  ⚠ нет подходящего торрента')
        return
    h = target[0]
    name = target[2] if len(target) > 2 else '?'
    print(f'  ── target: {short(name, 60)}  size={min_size}')
    url = build_url(base_url, {'action': 'recheck', 'hash': h}, token)
    code, _hdrs, _body, _err = http_get(opener, url, timeout=30)
    print(f'  recheck → HTTP {code}')
    if code == 200:
        print(f'  ✓ recheck поставлен в очередь (или принят)')
        print(f'  ⚠ проверьте статус (checking) через несколько секунд')


# --- main --------------------------------------------------------------

def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description='Полное исследование uTorrent Web API.')
    parser.add_argument('--host', required=True)
    parser.add_argument('--port', type=int, default=8080)
    parser.add_argument('--user', default='')
    parser.add_argument('--password', default='')
    parser.add_argument('--scheme', default='http', choices=('http', 'https'))
    parser.add_argument('--limit', type=int, default=3,
                        help='сколько торрентов тестировать (default 3)')
    parser.add_argument('--allow-mutating', action='store_true',
                        help='разрешить pause/start/setprops (обратимые)')
    parser.add_argument('--allow-recheck', action='store_true',
                        help='разрешить recheck (тяжёлая операция)')
    parser.add_argument('--verbose', '-v', action='store_true')
    args = parser.parse_args(argv)

    base_url = f'{args.scheme}://{args.host}:{args.port}'
    print('=' * 78)
    print(f'test_utorrent_full.py — {base_url}')
    print(f'  --allow-mutating={args.allow_mutating}, '
          f'--allow-recheck={args.allow_recheck}')
    print('=' * 78)

    opener = build_opener(args.user, args.password, base_url)

    # [1] доступность
    print('\n[1] /gui/')
    code, _hdrs, body, err = http_get(
        opener, base_url + '/gui/', timeout=10)
    if code is None:
        print(f'  ✗ {err}')
        return 2
    print(f'  HTTP {code}' + (f' ({len(body)} байт)' if body else ''))

    # [2] токен
    print('\n[2] Токен')
    token = get_token(opener, base_url)
    if token:
        print(f'  ✓ {token[:8]}...')
    else:
        print(f'  ⚠ не получен, работаем на Basic')

    # [3] list=1
    list_data = section_list(opener, base_url, token)
    torrents = list_data.get('torrents', []) if list_data else []

    # [4] list=1&cid=N
    section_list_cid(opener, base_url, token, list_data)

    # [5] getfiles
    section_getfiles(opener, base_url, token, torrents, args.limit,
                     args.verbose)

    # [6] getprops
    section_getprops(opener, base_url, token, torrents, args.limit,
                     args.verbose)

    # [7] getsettings
    section_getsettings(opener, base_url, token, args.verbose)

    # [8] getstats
    section_getstats(opener, base_url, token)

    # [9] getxferhistory
    section_getxferhistory(opener, base_url, token)

    # [10] форматы hash
    section_hash_forms(opener, base_url, token, torrents, args.verbose)

    # [11] pause/start
    section_pause_start(opener, base_url, token, torrents,
                        args.allow_mutating)

    # [12] setprops label
    section_setprops_label(opener, base_url, token, torrents,
                           args.allow_mutating)

    # [13] recheck
    section_recheck(opener, base_url, token, torrents,
                    args.allow_mutating, args.allow_recheck)

    print('\n' + '=' * 78)
    print('ГОТОВО')
    print('=' * 78)
    return 0


if __name__ == '__main__':
    sys.exit(main())
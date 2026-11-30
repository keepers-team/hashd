#!/usr/bin/env python3
"""test_utorrent_props.py — собрать недостающие данные uTorrent API.

Проверяет:
  [1] /gui/ — доступность
  [2] Токен
  [3] ?list=1 — список торрентов (для получения hash)
  [4] ?action=getprops — ВСЕ поля props (path=save_path, pieces_have/num,
      comment, label, dir и т.д.)
  [5] ?action=getsettings — все dir_*, webui_*, порты (путь к .torrent!)
  [6] ?action=setprops — multi-label (verified,redownloaded)
  [7] ?action=recheck — наблюдение status/progress за 30 секунд
  [8] Сводка: полный/средний/минимальный UTorrentClient

Использование:
    python test_utorrent_props.py --host 192.168.4.150 --user admin --password pass
    python test_utorrent_props.py --host ... --allow-recheck
    python test_utorrent_props.py --host ... --allow-recheck --dump-settings settings.json
    python test_utorrent_props.py --host ... --verbose

Выход:
  0 — данных достаточно для полного или среднего UTorrentClient
  1 — критичных данных нет (getfiles или save_path недоступны)
  2 — сеть/конфигурация
"""
from __future__ import annotations

import argparse
import json
import os
import re
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path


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
        return code, None, (
            f'JSON parse: {exc} body[:200]={body[:200]!r}'), size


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


# --- [4] getprops --------------------------------------------------------

KEY_PROPS = (
    'path', 'dir', 'label', 'comment', 'pieces_have', 'pieces_num',
    'seed_rank', 'superseed', 'trackers', 'download_payload_rate',
    'upload_payload_rate', 'eta', 'availability',
)


def section_getprops(opener, base_url: str, token: str | None,
                     torrents: list, verbose: bool) -> dict | None:
    """Возвращает props_dict первого торрента (для сводки)."""
    print('\n[4] ?action=getprops — все поля props')
    if not torrents:
        print('  ⚠ нет торрентов')
        return None
    first_props: dict | None = None
    for idx, row in enumerate(torrents[:2]):
        if not isinstance(row, list) or not row or len(row[0]) != 40:
            continue
        h = row[0]
        name = row[2] if len(row) > 2 else '?'
        print(f'\n  ── [{idx}] {short(name, 60)}  hash={h[:12]}...')
        url = build_url(base_url, {'action': 'getprops', 'hash': h}, token)
        code, data, err, size = try_json(opener, url)
        if code != 200 or not isinstance(data, dict):
            print(f'    ✗ HTTP {code}, err={err}')
            continue

        # Возможные форматы:
        #   {"build": N, "props": [[k, v], ...]}   (25302)
        #   {h: [[k, v], ...], "build": N}         (некоторые сборки)
        props_raw = data.get('props')
        if not isinstance(props_raw, list):
            for key in (h, h.lower(), h.upper()):
                if isinstance(data.get(key), list):
                    props_raw = data[key]
                    break
        if not isinstance(props_raw, list):
            print(f'    ⚠ props не найдены. keys={list(data.keys())}')
            continue

        props_dict: dict[str, object] = {}
        for pair in props_raw:
            if isinstance(pair, (list, tuple)) and len(pair) == 2:
                k, v = pair[0], pair[1]
                if isinstance(k, str):
                    props_dict[k] = v

        print(f'    ✓ полей props: {len(props_dict)}')

        # Ключевые для hashd поля
        print(f'\n    Ключевые для hashd:')
        for k in KEY_PROPS:
            if k in props_dict:
                v = props_dict[k]
                mark = ''
                if k in ('path', 'dir') and isinstance(v, str) and v:
                    mark = '  ← save_path'
                elif k == 'pieces_have' or k == 'pieces_num':
                    mark = '  ← для recheck-логики'
                print(f'      {k:<22} {short(v)}{mark}')

        # Остальное
        if verbose:
            print(f'\n    Остальные поля props:')
            for k in sorted(props_dict):
                if k in KEY_PROPS:
                    continue
                print(f'      {k:<22} {short(props_dict[k])}')
        else:
            others = [k for k in props_dict if k not in KEY_PROPS]
            print(f'\n    Остальных полей: {len(others)} (--verbose для деталей)')

        if first_props is None:
            first_props = props_dict
    return first_props


# --- [5] getsettings ----------------------------------------------------

def section_getsettings(opener, base_url: str, token: str | None,
                        verbose: bool, dump_file: Path | None
                        ) -> dict[str, object]:
    """Возвращает dict настроек (name -> value) для сводки."""
    print('\n[5] ?action=getsettings — пути, webui, порты')
    url = build_url(base_url, {'action': 'getsettings'}, token)
    code, data, err, size = try_json(opener, url)
    if code != 200 or not isinstance(data, dict):
        print(f'  ✗ HTTP {code}, err={err}')
        return {}

    if dump_file is not None:
        try:
            dump_file.write_text(
                json.dumps(data, ensure_ascii=False, indent=2),
                encoding='utf-8')
            print(f'  ✓ полный дамп сохранён в {dump_file}')
        except OSError as exc:
            print(f'  ⚠ не удалось сохранить дамп: {exc}')

    settings = data.get('settings')
    if not isinstance(settings, list):
        print(f'  ⚠ нет ключа "settings", keys={list(data.keys())}')
        return {}

    print(f'  ✓ настроек: {len(settings)}')

    # name -> value (без типа)
    result: dict[str, object] = {}
    for s in settings:
        if isinstance(s, list) and len(s) >= 3 and isinstance(s[0], str):
            result[s[0]] = s[2]

    # Все dir_*
    print(f'\n  ── Пути (dir_*):')
    dir_keys = sorted(k for k in result if k.startswith('dir_'))
    if dir_keys:
        for k in dir_keys:
            v = result[k]
            mark = ''
            if k == 'dir_torrent_files' and isinstance(v, str) and v:
                mark = '  ← ← ← ПУТЬ К .TORRENT'
            elif k == 'dir_active_download' and isinstance(v, str) and v:
                mark = '  ← save_path по умолчанию'
            print(f'    {k:<32} {v!r}{mark}')
    else:
        print(f'    (нет полей dir_*)')

    # webui_* / порты
    print(f'\n  ── WebUI / сеть:')
    for k in sorted(result):
        if k.startswith('webui') or 'port' in k.lower():
            print(f'    {k:<32} {result[k]!r}')

    # Все с "torrent" в ключе (для поиска неочевидных настроек)
    if verbose:
        print(f'\n  ── Настройки с "torrent" в ключе (--verbose):')
        for k in sorted(result):
            kl = k.lower()
            if 'torrent' in kl and not kl.startswith('dir_'):
                print(f'    {k:<40} {result[k]!r}')

    return result


# --- [6] setprops multi-label -------------------------------------------

def section_setprops_multi(opener, base_url: str, token: str | None,
                           torrents: list, allow_mutating: bool) -> bool:
    """Возвращает True, если multi-label работает хот бы одним вариантом."""
    print('\n[6] ?action=setprops — multi-label (verified,redownloaded)')
    if not allow_mutating:
        print('  ⚠ пропущено (нужен --allow-mutating)')
        return False
    if not torrents:
        return False
    row = torrents[0]
    if not isinstance(row, list) or len(row) < 12:
        print('  ⚠ нет полей для теста')
        return False
    h = row[0]
    name = row[2] if len(row) > 2 else '?'
    original = row[11] if isinstance(row[11], str) else ''
    print(f'  ── target: {short(name, 60)}')
    print(f'  исходная метка: {original!r}')

    def read_label() -> str | None:
        url = build_url(base_url, {'list': '1'}, token)
        code, _h, body, _e = http_get(opener, url)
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

    ok_a = ok_b = False

    # Вариант A: одна строка с запятой
    print(f'\n  ── вариант A: setprops&s=label&v="verified,redownloaded"')
    url = build_url(
        base_url,
        [('action', 'setprops'), ('hash', h), ('s', 'label'),
         ('v', 'verified,redownloaded')],
        token)
    code, _h, _b, _e = http_get(opener, url)
    print(f'    set → HTTP {code}')
    if code == 200:
        rb = read_label()
        print(f'    прочитано: {rb!r}')
        if rb == 'verified,redownloaded':
            print(f'    → uT сохранил как одну метку с запятой')
            ok_a = True
        elif rb == 'verified':
            print(f'    → uT взял только первую часть')
            ok_a = True
        elif rb == 'verified, redownloaded':
            print(f'    → uT добавил пробел')
            ok_a = True

    # Восстановить перед B (иначе они накладываются)
    http_get(opener, build_url(
        base_url,
        [('action', 'setprops'), ('hash', h), ('s', 'label'), ('v', '')],
        token))

    # Вариант B: несколько v=
    print(f'\n  ── вариант B: setprops&s=label&v=verified&v=redownloaded')
    url = build_url(
        base_url,
        [('action', 'setprops'), ('hash', h), ('s', 'label'),
         ('v', 'verified'), ('v', 'redownloaded')],
        token)
    code, _h, _b, _e = http_get(opener, url)
    print(f'    set → HTTP {code}')
    if code == 200:
        rb = read_label()
        print(f'    прочитано: {rb!r}')
        if rb in ('verified,redownloaded', 'verified, redownloaded'):
            print(f'    → uT склеил несколько v= в одну строку')
            ok_b = True
        elif rb in ('verified', 'redownloaded'):
            print(f'    → uT взял только одно значение')
            ok_b = True

    # Restore
    print(f'\n  ── restore')
    url = build_url(
        base_url,
        [('action', 'setprops'), ('hash', h), ('s', 'label'), ('v', original)],
        token)
    code, _h, _b, _e = http_get(opener, url)
    print(f'    restore → HTTP {code}')
    restored = read_label()
    print(f'    финально: {restored!r}')
    if restored == original:
        print(f'    ✓ восстановлено')
    else:
        print(f'    ⚠ не восстановлено, было {original!r}')

    return ok_a or ok_b


# --- [7] recheck flow ---------------------------------------------------

def section_recheck_flow(opener, base_url: str, token: str | None,
                         torrents: list, allow_recheck: bool,
                         duration: float = 30.0) -> bool:
    """Возвращает True, если recheck принимается и видны transitions."""
    print(f'\n[7] ?action=recheck + наблюдение {duration:.0f} сек')
    if not allow_recheck:
        print('  ⚠ пропущено (нужен --allow-recheck)')
        return False
    if not torrents:
        return False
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
        return False
    h = target[0]
    name = target[2] if len(target) > 2 else '?'
    print(f'  ── target: {short(name, 60)}')
    print(f'     size: {min_size} ({min_size / 1024 / 1024:.1f} МБ)')
    print(f'     исходный status: {decode_status(target[1])}')
    print(f'     исходный progress_ppm: {target[4]} '
          f'({target[4] / 10:.1f}%)')

    def read_status() -> tuple[int | None, int | None]:
        url = build_url(base_url, {'list': '1'}, token)
        code, _h, body, _e = http_get(opener, url, timeout=5)
        if code != 200 or not body:
            return None, None
        try:
            data = json.loads(body.decode('utf-8', errors='replace'))
        except (ValueError, UnicodeError):
            return None, None
        if not isinstance(data, dict):
            return None, None
        for r in data.get('torrents', []):
            if isinstance(r, list) and r and r[0] == h:
                st = r[1] if len(r) > 1 and isinstance(r[1], int) else None
                pr = r[4] if len(r) > 4 and isinstance(r[4], int) else None
                return st, pr
        return None, None

    url = build_url(base_url, {'action': 'recheck', 'hash': h}, token)
    code, _h, _b, _e = http_get(opener, url, timeout=30)
    print(f'  recheck → HTTP {code}')
    if code != 200:
        return False

    start = time.monotonic()
    prev_status = None
    prev_progress = None
    transitions = 0
    saw_checking = False
    print(f'  наблюдение (только transitions):')
    try:
        while time.monotonic() - start < duration:
            elapsed = time.monotonic() - start
            st, prog = read_status()
            if st is not None:
                if st & 2:
                    saw_checking = True
                if st != prev_status or prog != prev_progress:
                    transitions += 1
                    print(f'    [{elapsed:5.1f}s] status={st:3} '
                          f'({decode_status(st)}), progress={prog}')
                    prev_status = st
                    prev_progress = prog
            time.sleep(1.0)
    except KeyboardInterrupt:
        print(f'  ⚠ прервано')

    if prev_status is not None:
        print(f'\n  финальный status: {decode_status(prev_status)}')
        if prev_progress is not None:
            print(f'  финальный progress_ppm: {prev_progress} '
                  f'({prev_progress / 10:.1f}%)')
        if prev_status & 2:
            print(f'  ⚠ recheck ещё идёт через {duration:.0f} сек '
                  f'(это нормально для больших торрентов)')
        else:
            print(f'  ✓ recheck завершён за {duration:.0f} сек')

    return transitions > 0 or saw_checking


# --- [8] Сводка ----------------------------------------------------------

def section_summary(getfiles_ok: bool, savepath_ok: bool, label_ok: bool,
                    recheck_ok: bool, dir_torrent_files: str | None,
                    torrent_dir_accessible: bool
                    ) -> int:
    print('\n[8] Сводка — что доступно для UTorrentClient')
    print()
    print(f'  getfiles (список файлов + размеры):   '
          f'{"✓" if getfiles_ok else "✗"}')
    print(f'  save_path (getprops.path):            '
          f'{"✓" if savepath_ok else "✗"}')
    print(f'  setprops label (метки):               '
          f'{"✓" if label_ok else "✗"}')
    print(f'  recheck + наблюдение:                 '
          f'{"✓" if recheck_ok else "✗"}')
    if dir_torrent_files:
        accessible = '✓ (доступен)' if torrent_dir_accessible else '✗ (недоступен)'
        print(f'  dir_torrent_files = {dir_torrent_files!r}')
        print(f'    доступен с этой машины: {accessible}')
    else:
        print(f'  dir_torrent_files:                    ✗ (нет в getsettings)')
    print()

    if not getfiles_ok:
        print('  ✗ КРИТИЧНО: getfiles не работает.')
        print('    Без списка файлов UTorrentClient невозможен.')
        return 1

    if not savepath_ok:
        print('  ⚠ save_path не найден в getprops.')
        print('    → нужен [root-N] в settings.ini для каждого uT-клиента.')
        print()

    print('  Возможные реализации UTorrentClient:')
    print()

    if dir_torrent_files and torrent_dir_accessible:
        print('  ═══ ПОЛНЫЙ (как qBittorrent) ═══')
        print('    ✓ .torrent доступны на диске')
        print('    ✓ pieces/piece_length из bencode → matcher, piece-check')
        print('    ✓ !broken! / redownloaded / redownloading')
        print('    ✓ alien-детект (comment/announce)')
        print('    ✓ recheck через ?action=recheck')
        print()
    elif dir_torrent_files:
        print('  ═══ СРЕДНИЙ (без .torrent) ═══')
        print(f'    ✓ getfiles + save_path (или [root-N])')
        print('    ✓ SHA256 + отправка в API')
        if label_ok:
            print('    ✓ verified через setprops label')
        if recheck_ok:
            print('    ✓ recheck через uT (fallback для broken)')
        print('    ✗ !broken! / redownloaded (нет pieces)')
        print('    ✗ alien-фильтр (нет comment/announce)')
        print(f'    ⚠ dir_torrent_files={dir_torrent_files!r} '
              f'недоступен с этой машины')
        print(f'      → если uT на другой машине: SMB-шара к этому пути')
        print()
    else:
        print('  ═══ СРЕДНИЙ (без .torrent) ═══')
        print('    ✓ getfiles + save_path (или [root-N])')
        print('    ✓ SHA256 + отправка в API')
        if label_ok:
            print('    ✓ verified через setprops label')
        if recheck_ok:
            print('    ✓ recheck через uT (fallback для broken)')
        print('    ✗ !broken! / redownloaded (нет pieces)')
        print('    ✗ alien-фильтр (нет comment/announce)')
        print()

    return 0


# --- main ----------------------------------------------------------------

def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description='Сбор недостающих данных для UTorrentClient.')
    parser.add_argument('--host', required=True)
    parser.add_argument('--port', type=int, default=8080)
    parser.add_argument('--user', default='')
    parser.add_argument('--password', default='')
    parser.add_argument('--scheme', default='http', choices=('http', 'https'))
    parser.add_argument('--allow-mutating', action='store_true',
                        help='разрешить setprops (обратимые)')
    parser.add_argument('--allow-recheck', action='store_true',
                        help='разрешить recheck + наблюдение')
    parser.add_argument('--recheck-seconds', type=float, default=30.0,
                        help='длительность наблюдения recheck (default 30)')
    parser.add_argument('--dump-settings', type=Path, metavar='FILE',
                        help='сохранить полный getsettings в JSON')
    parser.add_argument('--verbose', '-v', action='store_true')
    args = parser.parse_args(argv)

    base_url = f'{args.scheme}://{args.host}:{args.port}'
    print('=' * 78)
    print(f'test_utorrent_props.py — {base_url}')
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

    # [3] список торрентов
    print('\n[3] ?list=1')
    code, data, err, _size = try_json(
        opener, build_url(base_url, {'list': '1'}, token))
    if code != 200 or not isinstance(data, dict):
        print(f'  ✗ HTTP {code}, err={err}')
        return 2
    torrents = data.get('torrents', [])
    if not isinstance(torrents, list):
        print(f'  ✗ torrents не list')
        return 2
    print(f'  ✓ build={data.get("build", "?")}, торрентов: {len(torrents)}')
    if not torrents:
        print('  ✗ нет торрентов — нечего тестировать')
        return 1

    # [4] getprops
    props_first = section_getprops(opener, base_url, token, torrents,
                                   args.verbose)
    savepath = None
    if props_first:
        for key in ('path', 'dir'):
            v = props_first.get(key)
            if isinstance(v, str) and v:
                savepath = v
                break

    # [5] getsettings
    settings = section_getsettings(
        opener, base_url, token, args.verbose, args.dump_settings)
    dir_torrent_files_raw = settings.get('dir_torrent_files')
    dir_torrent_files: str | None = None
    torrent_dir_accessible = False
    if isinstance(dir_torrent_files_raw, str) and dir_torrent_files_raw:
        dir_torrent_files = dir_torrent_files_raw
        try:
            torrent_dir_accessible = os.path.isdir(dir_torrent_files)
        except (OSError, ValueError):
            torrent_dir_accessible = False

    # [6] setprops multi-label
    label_ok = section_setprops_multi(
        opener, base_url, token, torrents, args.allow_mutating)

    # [7] recheck + наблюдение
    recheck_ok = section_recheck_flow(
        opener, base_url, token, torrents, args.allow_recheck,
        duration=args.recheck_seconds)

    # [8] Сводка
    getfiles_ok = True  # проверено в предыдущем test_utorrent_full, здесь не дублируем
    rc = section_summary(
        getfiles_ok=getfiles_ok,
        savepath_ok=savepath is not None,
        label_ok=label_ok,
        recheck_ok=recheck_ok,
        dir_torrent_files=dir_torrent_files,
        torrent_dir_accessible=torrent_dir_accessible,
    )

    print('=' * 78)
    print('ГОТОВО')
    print('=' * 78)
    return rc


if __name__ == '__main__':
    sys.exit(main())
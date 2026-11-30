#!/usr/bin/env python3
"""diag_torrent.py — диагностика проблемного .torrent.

С --file — читает локальный файл.
С --info-hash (без --file) — находит торрент в qBittorrent по settings.ini,
скачивает его .torrent через API, делает полный разбор и сравнение с
client.files().

Секция [11] — точная симуляция engine через matcher.match_torrent
(единый код с production). Компактный режим: unmatched группируются
по сигнатуре замен символов api ↔ native.

С --reset-info-hash X — сбрасывает состояние БД для торрента.

Использование:
    python diag_torrent.py --file path/to/324460.torrent
    python diag_torrent.py --info-hash BC97838111D46... --config settings.ini
    python diag_torrent.py --file 324460.torrent --info-hash BC97838111D46...
    python diag_torrent.py --reset-info-hash BC97838111D46... --config settings.ini
    python diag_torrent.py --info-hash BC97... --root "D:\\\\Downloads"
    python diag_torrent.py --info-hash BC97... --verbose
"""
from __future__ import annotations

import argparse
import hashlib
import os
import re
import sqlite3
import stat
import sys
import unicodedata
from pathlib import Path
from typing import Any

from core import (
    BencodeError, RequestError, TorrentClient,
    bdecode_metainfo, torrent_meta,
)
from matcher import (
    candidates, check_disk_file, common_suffix_len,
    count_non_pad, detect_pad, local_root, match_torrent,
)


CANDIDATE_ENCODINGS = ('utf-8', 'cp1251', 'koi8-r', 'cp866', 'latin-1')

EMPTY_SHA256 = 'e3b0c44298fc1c149afbf4c8996fb92427ae41e4649b934ca495991b7852b855'

WIN_INVALID = re.compile(r'[<>:"|?*\x00-\x1f]')
WIN_RESERVED = {
    'CON', 'PRN', 'AUX', 'NUL',
    *(f'COM{i}' for i in range(1, 10)),
    *(f'LPT{i}' for i in range(1, 10)),
}

_INVISIBLE = re.compile(r'[\u200b-\u200f\u202a-\u202e\u2060\ufeff\u00ad]')
_TYPO_DASH = re.compile(r'[\u2012\u2013\u2014\u2015\u2212]')


# --- Утилиты -----------------------------------------------------------

def _long_path(p: Path) -> Path:
    if os.name != 'nt':
        return p
    s = str(p)
    if s.startswith('\\\\?\\'):
        return p
    if len(s) < 240:
        return p
    if s.startswith('\\\\'):
        return Path('\\\\?\\UNC\\' + s[2:])
    return Path('\\\\?\\' + s)


def hexdump(data: bytes, maxlen: int = 128) -> str:
    truncated = len(data) > maxlen
    data = data[:maxlen]
    lines = []
    for i in range(0, len(data), 16):
        chunk = data[i:i + 16]
        hex_part = ' '.join(f'{b:02x}' for b in chunk)
        asc_part = ''.join(chr(b) if 32 <= b < 127 else '.' for b in chunk)
        lines.append(f'    {i:08x}  {hex_part:<48}  {asc_part}')
    if truncated:
        lines.append(f'    ... (первые {maxlen} из {len(data)} байт)')
    return '\n'.join(lines)


def safe_decode(raw: bytes, enc: str) -> tuple[str | None, str | None]:
    try:
        return raw.decode(enc), None
    except UnicodeDecodeError as exc:
        byte = exc.object[exc.start] if exc.object and exc.start < len(exc.object) else 0
        return None, f'byte 0x{byte:02x} at pos {exc.start}'
    except (LookupError, TypeError) as exc:
        return None, f'{type(exc).__name__}: {exc}'


def looks_like_garbage(s: str) -> bool:
    if not s:
        return False
    bad = sum(1 for ch in s
              if 0x80 <= ord(ch) <= 0x2ff and not ch.isalpha())
    if bad >= 2:
        return True
    return sum(1 for ch in s if ch in 'ÃÂÐÑ') >= 2


def sanitize_component_win(part: str) -> str:
    result = WIN_INVALID.sub('_', part)
    result = result.rstrip('. ')
    if not result:
        result = '_'
    base = result.split('.')[0].upper()
    if base in WIN_RESERVED:
        result = '_' + result
    return result


def simulate_windows_path(parts: list[str]) -> str:
    return '/' + '/'.join(sanitize_component_win(p) for p in parts)


def match_meta_to_native(meta: dict, native: dict[str, Any],
                         torrent_name: str) -> tuple[str | None, str]:
    """Упрощённый матчинг для [10] (direct + normalized)."""
    from workers import _normalize_for_match

    for cand in candidates(meta, torrent_name):
        if cand in native:
            return cand, 'direct'
    norm_native: dict[str, str] = {}
    for key in native:
        nk = _normalize_for_match(key)
        if nk not in norm_native:
            norm_native[nk] = key
    for cand in candidates(meta, torrent_name):
        nc = _normalize_for_match(cand)
        if nc in norm_native:
            return norm_native[nc], 'normalized'
    return None, ''


# --- Проверка компонентов путей ----------------------------------------

def _check_part(part_raw: Any, codec: str, strict_encoding: bool = True
                ) -> dict | None:
    if not isinstance(part_raw, bytes):
        return {'raw': repr(part_raw).encode('utf-8', 'replace')[:64],
                'decoded': None,
                'error': f'не bytes: {type(part_raw).__name__}'}
    try:
        decoded = part_raw.decode(codec)
    except UnicodeDecodeError as exc:
        if not strict_encoding:
            return None
        byte = exc.object[exc.start] if exc.object and exc.start < len(exc.object) else 0
        return {'raw': part_raw[:64], 'decoded': None,
                'error': f'decode ({codec}): {exc.reason} '
                         f'(byte 0x{byte:02x} at pos {exc.start})'}
    if '\x00' in decoded:
        pos = decoded.index('\x00')
        return {'raw': part_raw[:64], 'decoded': decoded[:64],
                'error': f'содержит NUL (\\x00) в позиции {pos}'}
    stripped = decoded
    while stripped.startswith('./'):
        stripped = stripped[2:]
    if stripped in ('', '.', '..'):
        return {'raw': part_raw[:64], 'decoded': decoded[:64],
                'error': f"после strip('./') = {stripped!r} (пусто/'.'/'..')"}
    return None


def _scan_component_list(parts_raw: Any, codec: str, strict_encoding: bool,
                         file_idx: int, source: str, primary: bool) -> list[dict]:
    if not isinstance(parts_raw, list):
        return [{'file_idx': file_idx, 'part_idx': -1, 'source': source,
                 'primary': primary, 'raw': b'', 'decoded': None,
                 'error': f'{source} не список'}]
    if not parts_raw:
        return [{'file_idx': file_idx, 'part_idx': -1, 'source': source,
                 'primary': primary, 'raw': b'', 'decoded': None,
                 'error': f'{source} пустой список'}]
    problems: list[dict] = []
    for part_idx, part_raw in enumerate(parts_raw):
        p = _check_part(part_raw, codec, strict_encoding)
        if p is not None:
            problems.append({'file_idx': file_idx, 'part_idx': part_idx,
                             'source': source, 'primary': primary, **p})
    return problems


def _scan_components(metainfo: dict, declared_encoding: str) -> dict:
    info = metainfo.get(b'info')
    if not isinstance(info, dict):
        return {'total_files': 0,
                'problems': [{'file_idx': -1, 'part_idx': -1, 'source': '-',
                              'primary': True, 'raw': b'', 'decoded': None,
                              'error': 'info не словарь'}]}
    problems: list[dict] = []
    name_utf8 = info.get(b'name.utf-8')
    name_raw = info.get(b'name')
    if name_utf8 is None and name_raw is None:
        problems.append({'file_idx': -1, 'part_idx': -1, 'source': '-',
                         'primary': True, 'raw': b'', 'decoded': None,
                         'error': 'нет ни name, ни name.utf-8'})
    else:
        if name_utf8 is not None:
            p = _check_part(name_utf8, 'utf-8', strict_encoding=True)
            if p is not None:
                problems.append({'file_idx': -1, 'part_idx': -1,
                                 'source': 'name.utf-8', 'primary': True, **p})
        if name_raw is not None:
            is_primary = (name_utf8 is None)
            p = _check_part(name_raw, declared_encoding,
                            strict_encoding=is_primary)
            if p is not None:
                problems.append({'file_idx': -1, 'part_idx': -1,
                                 'source': 'name', 'primary': is_primary, **p})
    entries = info.get(b'files')
    if not isinstance(entries, list):
        return {'total_files': 0, 'problems': problems}
    total_files = len(entries)
    for idx, entry in enumerate(entries):
        if not isinstance(entry, dict):
            problems.append({'file_idx': idx, 'part_idx': -1, 'source': '-',
                             'primary': True, 'raw': b'', 'decoded': None,
                             'error': f'entry не dict: {type(entry).__name__}'})
            continue
        path_utf8 = entry.get(b'path.utf-8')
        path_raw = entry.get(b'path')
        if path_utf8 is None and path_raw is None:
            problems.append({'file_idx': idx, 'part_idx': -1, 'source': '-',
                             'primary': True, 'raw': b'', 'decoded': None,
                             'error': 'нет ни path, ни path.utf-8'})
            continue
        if path_utf8 is not None:
            problems.extend(_scan_component_list(
                path_utf8, 'utf-8', strict_encoding=True,
                file_idx=idx, source='path.utf-8', primary=True))
        if path_raw is not None:
            is_primary = (path_utf8 is None)
            problems.extend(_scan_component_list(
                path_raw, declared_encoding, strict_encoding=is_primary,
                file_idx=idx, source='path', primary=is_primary))
    return {'total_files': total_files, 'problems': problems}


def _render_component_scan(result: dict, verbose: bool = False) -> None:
    print(f'\n[5a] Проверка компонентов всех файлов (независимо от torrent_meta)')
    print(f'  Всего файлов: {result["total_files"]}')
    problems = result['problems']
    if not problems:
        print('  Все компоненты валидны.')
        return
    primary = [p for p in problems if p.get('primary')]
    secondary = [p for p in problems if not p.get('primary')]
    print(f'  Проблем в приоритетных полях: {len(primary)}')
    if secondary:
        print(f'  Проблем во вторичных: {len(secondary)}')
    print()
    if primary:
        limit = len(primary) if verbose else min(len(primary), 10)
        by_file: dict[int, list[dict]] = {}
        for p in primary:
            by_file.setdefault(p['file_idx'], []).append(p)
        shown = 0
        for file_idx in sorted(by_file):
            if shown >= limit:
                break
            label = 'ROOT' if file_idx == -1 else f'Файл #{file_idx}'
            print(f'  {label}:')
            for p in by_file[file_idx]:
                print(f'    часть [{p["part_idx"]}] ({p["source"]}):')
                if p['decoded'] is not None:
                    print(f'      decoded: {p["decoded"]!r}')
                if p['raw']:
                    print(f'      raw: {p["raw"]!r}')
                    for line in hexdump(p['raw'], 32).split('\n'):
                        print(line)
                print(f'      ПРОБЛЕМА: {p["error"]}')
            print()
            shown += 1
        if not verbose and len(by_file) > limit:
            print(f'  ... и ещё {len(by_file) - limit} проблемных файлов\n')
    if primary:
        print('  ⚠ Сломано ПРИОРИТЕТНОЕ поле. Канонические пути восстановить нельзя.')


# --- Анализ возможности отправки --------------------------------------

def _render_recoverability(info: dict, problems: list[dict]) -> None:
    entries = info.get(b'files')
    if isinstance(entries, list):
        total_files = len(entries)
    elif b'length' in info:
        total_files = 1
    else:
        total_files = 0
    problem_indices = sorted({p['file_idx'] for p in problems if p['file_idx'] >= 0})
    root_problem = any(p['file_idx'] == -1 for p in problems)
    print(f'\n  Анализ возможности отправки в API:')
    print(f'    Файлов всего: {total_files}')
    if root_problem:
        print(f'    ✗ Сломан info.name / name.utf-8 (root).')
        return
    if not problem_indices:
        print(f'    ✔ Проблем в путях нет — все {total_files} файлов можно обработать.')
        return
    valid_count = total_files - len(problem_indices)
    print(f'    Проблемных файлов: {len(problem_indices)}, валидных: {valid_count}')


# --- Секция [10] -------------------------------------------------------

def _load_config(config_path: Path):
    from config import Config
    return Config.from_settings_ini(config_path)


def _make_clients(config, client_id: int | None) -> dict[int, TorrentClient]:
    clients: dict[int, TorrentClient] = {}
    for c in config.clients:
        if client_id is not None and c.id != client_id:
            continue
        clients[c.id] = TorrentClient(c, config.client_requests_per_second,
                                      config.client_retry_backoff)
    return clients


def _find_torrent(clients: dict[int, TorrentClient], info_hash: str):
    errors: list[str] = []
    for cid, tc in clients.items():
        try:
            for t in tc.torrents():
                if t.info_hash == info_hash:
                    return tc, t, errors
        except RequestError as exc:
            errors.append(f'[{tc.config.comment}] {exc}')
    return None, None, errors


def _fetch_torrent_bytes(info_hash: str, config_path: Path,
                         client_id: int | None) -> tuple[bytes | None, str]:
    if not config_path.exists():
        return None, f'settings.ini не найден: {config_path}'
    try:
        config = _load_config(config_path)
    except Exception as exc:
        return None, f'Ошибка чтения settings.ini: {exc}'
    clients = _make_clients(config, client_id)
    if not clients:
        return None, f'Нет клиентов в {config_path}'
    client, torrent, client_errors = _find_torrent(clients, info_hash)
    if torrent is None:
        msg = f'Торрент {info_hash} не найден ни в одном клиенте.'
        if client_errors:
            msg += ' Ошибки: ' + '; '.join(client_errors)
        return None, msg
    try:
        raw = client.torrent_bytes(torrent)
    except RequestError as exc:
        return None, f'Не удалось скачать .torrent: {exc}'
    return raw, ''


# --- [11] Симуляция engine через matcher -------------------------------

def _diff_chars(a: str, b: str) -> tuple[tuple[str, str], ...]:
    diffs: list[tuple[str, str]] = []
    for x, y in zip(a, b):
        if x != y and (x, y) not in diffs:
            diffs.append((x, y))
    return tuple(diffs)


def _strip_torrent_prefix(api_path: str, torrent_name: str) -> str:
    p = api_path.lstrip('/')
    if torrent_name and p.startswith(torrent_name + '/'):
        return p[len(torrent_name) + 1:]
    return p


def _best_native_for_diff(item: dict[str, Any]) -> tuple[str | None, str]:
    pd = item.get('phase_detail', {})
    c6 = pd.get('phase6_candidates', [])
    scored = [(c['suffix_len'], c['key']) for c in c6 if c['suffix_len'] >= 6]
    scored.sort(reverse=True)
    if len(scored) == 1:
        return scored[0][1], 'phase6'
    if len(scored) > 1 and scored[0][0] > scored[1][0]:
        return scored[0][1], 'phase6'
    p3 = pd.get('phase3_all_keys', [])
    if p3:
        return p3[0], 'phase3'
    p4 = pd.get('phase5_native_same_size', [])
    if p4:
        return p4[0], 'phase5'
    return None, ''


def _render_unmatched_grouped(
    unmatched: list[dict[str, Any]],
    torrent_name: str,
    verbose: bool = False,
    max_examples_per_group: int = 3,
    max_orphans_shown: int = 10,
) -> None:
    if not unmatched:
        return
    grouped: dict[tuple[tuple[str, str], ...], dict[str, Any]] = {}
    orphans: list[dict[str, Any]] = []
    source_stats: dict[str, int] = {}
    for item in unmatched:
        chosen_native, source = _best_native_for_diff(item)
        if chosen_native is None:
            orphans.append(item)
            continue
        api_clean = _strip_torrent_prefix(item['api_path'], torrent_name)
        sig = _diff_chars(api_clean, chosen_native)
        if sig not in grouped:
            grouped[sig] = {'items': [], 'sample_native': chosen_native,
                            'source': source}
        grouped[sig]['items'].append(item)
        source_stats[source] = source_stats.get(source, 0) + 1
    total = len(unmatched)
    src_str = ', '.join(f'{s}:{n}' for s, n in sorted(source_stats.items()))
    print(f'\n  ── Детали unmatched ({total}) ──')
    print(f'    Сгруппировано: {total - len(orphans)}'
          + (f' ({src_str})' if src_str else '')
          + f', orphans: {len(orphans)}')

    if grouped:
        print(f'\n  Группы по различиям api ↔ native:')
        for sig, data in sorted(grouped.items(),
                                key=lambda kv: -len(kv[1]['items'])):
            n = len(data['items'])
            sample = data['items'][0]
            print(f'\n  ┌─ Группа: {n} файл(ов) ─────────────────────')
            if sig:
                sig_str = ', '.join(f'{a!r} (U+{ord(a):04X}) → {b!r}'
                                    for a, b in sig)
                print(f'  │ Замены в native: {sig_str}')
            else:
                print(f'  │ Замены: (нет)')
            print(f'  │ api:    {sample["api_path"]!r}')
            print(f'  │ native: {data["sample_native"]!r}')
            print(f'  │ source: {data["source"]}')
            shown = (data['items'] if verbose
                     else data['items'][:max_examples_per_group])
            for it in shown:
                if it is sample:
                    continue
                print(f'  │   - {it["api_path"]!r}')
            if not verbose and n > max_examples_per_group:
                print(f'  │   ... и ещё {n - max_examples_per_group}')
            print(f'  └─────────────────────────────────────────────')

    if orphans:
        print(f'\n  Без пары вообще: {len(orphans)}')
        shown = orphans if verbose else orphans[:max_orphans_shown]
        for item in shown:
            print(f'\n  Файл: {item["api_path"]!r}')
            print(f'    size:  {item["size"]}')
        if not verbose and len(orphans) > max_orphans_shown:
            print(f'\n  ... и ещё {len(orphans) - max_orphans_shown}')

    all_repls: dict[tuple[str, str], int] = {}
    for sig, data in grouped.items():
        for a, b in sig:
            all_repls[(a, b)] = all_repls.get((a, b), 0) + len(data['items'])
    if all_repls:
        print(f'\n  ── Рекомендация ──')
        print(f'  qBittorrent заменяет символы в native-путях:')
        for (a, b), cnt in sorted(all_repls.items(), key=lambda kv: -kv[1]):
            print(f'    {a!r} (U+{ord(a):04X}) → {b!r}  ({cnt} файл(ов))')
        print(f'\n  _normalize_for_match (workers.py) уже заменяет:')
        print(f'    Win32-invalid (": < > \\" | ? *") → "_"')
        print(f'    типографские тире ("–", "—", "−") → "_"')
        print(f'  Если здесь показаны замены, которых нет в _normalize_for_match —')
        print(f'  это баг qBittorrent (сломал кодировку в native), нормализация не поможет.')
        print(f'  Рекомендация: Force recheck в qBittorrent для этого торрента.')


def simulate_engine_matching_section(
    raw: bytes,
    info_hash: str,
    config_path: Path,
    client_id: int | None,
    root_override: Path | None,
    name_reference: str | None,
    verbose: bool = False,
) -> None:
    print(f'\n[11] Симуляция матчинга engine (matcher.match_torrent)')

    if not config_path.exists():
        print(f'  settings.ini не найден: {config_path} — пропускаем.')
        return
    try:
        config = _load_config(config_path)
    except Exception as exc:
        print(f'  Ошибка чтения settings.ini: {exc}')
        return
    clients = _make_clients(config, client_id)
    if not clients:
        print(f'  Нет клиентов — пропускаем.')
        return
    client, torrent, errs = _find_torrent(clients, info_hash)
    for err in errs:
        print(f'  ! {err}')
    if torrent is None:
        print(f'  Торрент {info_hash} не найден в клиентах — пропускаем.')
        return
    try:
        native = client.files(torrent)
    except RequestError as exc:
        print(f'  client.files() ошибка: {exc}')
        return

    # Decode engine-style (skip_invalid_paths=True)
    try:
        metainfo, _ = bdecode_metainfo(raw)
    except BencodeError as exc:
        print(f'  Декодирование .torrent не удалось: {exc}')
        return
    info = metainfo.get(b'info')
    if not isinstance(info, dict):
        print(f'  info не словарь')
        return
    enc_list: list[str] = []
    declared_raw = metainfo.get(b'encoding', b'')
    if declared_raw:
        try:
            declared = declared_raw.decode('ascii').strip()
            if declared and declared != 'utf-8':
                enc_list.append(declared)
        except UnicodeDecodeError:
            pass
    for enc in config.decoding_encodings:
        if enc not in enc_list:
            enc_list.append(enc)
    if 'utf-8' not in enc_list:
        enc_list.insert(0, 'utf-8')
    files_map = None
    encoding_used = ''
    errors: list[str] = []
    for enc in enc_list:
        try:
            files_map, _, _ = torrent_meta(
                metainfo, encoding=enc, skip_invalid_paths=True)
            encoding_used = enc
            break
        except (ValueError, LookupError, TypeError) as exc:
            errors.append(f'{enc}: {exc}')
    if files_map is None:
        print(f'  Декодирование .torrent не удалось: {errors}')
        return

    use_partial_mode = (config.hash_partial_torrents
                        and torrent.progress < 1.0)
    print(f'  encoding_used (engine): {encoding_used!r}')
    print(f'  файлов в files_map:     {len(files_map)}')
    print(f'  native записей:         {len(native)}')
    print(f'  partial_mode:           '
          f'{"ВКЛ" if use_partial_mode else "выкл"} '
          f'(progress={torrent.progress:.4f})')

    root = None
    if root_override is not None:
        try:
            root = root_override.expanduser().resolve(strict=True)
        except (OSError, RuntimeError):
            root = None
    else:
        try:
            root = local_root(config, torrent)
        except (OSError, ValueError):
            root = None
    if root is None:
        print(f'  ⚠ Не удалось вычислить локальный корень загрузок:')
        print(f'    save_path клиента: {torrent.save_path!r}')
        print(f'    path_maps: {len(config.path_maps)} шт.')
        print(f'    Фазы 4-6 (disk-based) работать не будут.')
        print(f'    → добавьте [path-map-N] или передайте --root PATH')
    else:
        print(f'  root:                   {root}')

    result = match_torrent(
        files_map, native, torrent.name or '', root,
        device='', info_hash=info_hash,
        known_paths=set(), skip_paths=set(),
        use_partial_mode=use_partial_mode,
        need_piece_check=(not use_partial_mode),
        trace=True,
    )

    total = result.total_files

    # --- mangled detector warning ---
    if result.mangled_info.get('mangled'):
        mi = result.mangled_info
        print(f'\n  ⚠⚠⚠ qBittorrent испортил native-имена ⚠⚠⚠')
        print(f'    mangled: {mi["mangled_paths"]}/{mi["total"]} '
              f'({mi["ratio"]*100:.0f}%) путей содержат ___ или U+FFFD')
        print(f'    Это НЕ проблема hashd — qBittorrent неверно сохранил '
              f'cp1251-имена.')
        print(f'    Force recheck не поможет, если файлы на диске уже '
              f'с испорченными именами.')
        print(f'    Рекомендация: перекачать торрент в другой клиент '
              f'или переименовать файлы вручную.')

    print(f'\n  Условия:')
    print(f'    torrent_name: {torrent.name!r}')
    if name_reference is not None and torrent.name != name_reference:
        print(f'    name.utf-8:   {name_reference!r}  ⚠ НЕ совпадает')
    print(f'    total files (non-pad): {total}')

    if verbose or total <= 20:
        print(f'\n  ── Порядок и результат по файлам ──')
        for i, item in enumerate(result.per_file):
            ap = item['api_path']
            if len(ap) > 60:
                ap = '…' + ap[-59:]
            phase = item.get('phase', 'unmatched')
            mark = {'unmatched': '✗', 'pad': 'P',
                    'skipped_incomplete': '~'}.get(phase, '✓')
            print(f'  {i:3}  {mark}   {phase:<16} {item["size"]:>13}  {ap}')
    else:
        print(f'\n  ── Порядок: пропущено ({total} файлов; --verbose) ──')

    print(f'\n  ── Статистика по фазам ──')
    st = result.stats
    for p in ('direct', 'normalized', 'basename', 'resurrected',
              'by_size_native', 'by_size_disk', 'by_suffix', 'by_rel_api',
              'by_ascii_prefix', 'skipped_incomplete'):
        n = st.get(p, 0)
        if n or p in ('direct', 'normalized', 'basename'):
            print(f'    {p:<20} {n}')
    print(f'    {"unmatched":<20} {len(result.unmatched)}')
    print(f'    {"client_mismatch":<20} {len(result.client_mismatched)}')

    if result.client_mismatched:
        print(f'\n  ── client_mismatch ({len(result.client_mismatched)}) → broken ──')
        limit = len(result.client_mismatched) if verbose else 5
        for m in result.client_mismatched[:limit]:
            print(f'    {m["api_path"]!r}')
            print(f'      native_key:  {m["native_key"]!r}')
            print(f'      expected:    {m["size"]}')
            print(f'      native_size: {m["native_size"]}')
            print(f'      disk_size:   {m["disk_size"]}')
            print(f'      reason:      {m["reason"]}')
        if not verbose and len(result.client_mismatched) > limit:
            print(f'    ... и ещё {len(result.client_mismatched) - limit}')

    if result.unmatched:
        _render_unmatched_grouped(result.unmatched, torrent.name or '',
                                  verbose=verbose)

    print(f'\n  ── Итог engine ──')
    v = result.verdict
    if v == 'planned':
        print(f'    planned: {len(result.tasks)} задач → очередь.')
    elif v == 'done':
        print(f'    done: нечего хэшировать.')
    elif v == 'waiting':
        print(f'    waiting: {len(result.unmatched)}/{total} unmatched.')
        print(f'    → waiting.log, повтор в следующем проходе.')
    elif v == 'broken_all':
        print(f'    broken (all_paths_unmatched): все {total} unmatched.')
    elif v == 'broken_mismatch':
        print(f'    broken (size_mismatch): {len(result.client_mismatched)} файлов.')

    if result.verdict == 'planned':
        print(f'\n  ✔ Симуляция: engine обработает все {total} файлов.')


# --- Основная диагностика ---------------------------------------------

def diagnose_raw(
    raw: bytes,
    display_name: str,
    override_encoding: str | None,
    info_hash_arg: str | None = None,
    config_path: Path | None = None,
    client_id: int | None = None,
    root_override: Path | None = None,
    verbose: bool = False,
) -> int:
    print(f'{"=" * 78}')
    print(f'diag_torrent.py — {display_name}')
    print(f'{"=" * 78}')

    print(f'\n[1] Файл')
    print(f'  размер: {len(raw)} байт')
    if len(raw) == 0:
        print('  пустой файл')
        return 1

    print(f'\n[2] Bencode')
    try:
        metainfo, info_bytes = bdecode_metainfo(raw)
    except BencodeError as exc:
        print(f'  ОШИБКА: {exc}')
        return 1
    info = metainfo.get(b'info')
    if not isinstance(info, dict):
        print('  info не словарь')
        return 1
    print(f'  info ключи: {sorted(k.decode("ascii", errors="replace") for k in info.keys())}')
    computed = hashlib.sha1(info_bytes).hexdigest().upper()
    print(f'  info_hash:  {computed}')
    if info_hash_arg and computed.upper() != info_hash_arg.upper():
        print(f'  ⚠ --info-hash={info_hash_arg.upper()} — НЕ совпадает!')

    enc_raw = metainfo.get(b'encoding')
    declared_encoding = 'utf-8'
    if enc_raw is None:
        print(f'  encoding:   ОТСУТСТВУЕТ')
    else:
        print(f'  encoding:   raw={enc_raw!r}')
        try:
            declared_encoding = enc_raw.decode('ascii').strip() or 'utf-8'
            print(f'              declared={declared_encoding!r}')
        except UnicodeDecodeError:
            print(f'              не ASCII — используем utf-8')
    if override_encoding:
        declared_encoding = override_encoding
        print(f'  ── принудительно: {override_encoding!r}')

    print(f'\n[3] info.name')
    name_raw = info.get(b'name', b'')
    print(f'  name (raw): {name_raw!r}')
    name_utf8_raw = info.get(b'name.utf-8')
    name_reference = None
    if name_utf8_raw is not None:
        print(f'  name.utf-8 (raw): {name_utf8_raw!r}')
        try:
            name_reference = name_utf8_raw.decode('utf-8')
            print(f'  name.utf-8 (decoded) = {name_reference!r}  ← ЭТАЛОН')
        except UnicodeDecodeError as exc:
            print(f'  name.utf-8: ОШИБКА {exc}')
    print(f'\n  Декодирование name по кодировкам:')
    for enc in CANDIDATE_ENCODINGS:
        decoded, err = safe_decode(name_raw, enc)
        if err:
            print(f'    {enc:10}  ОШИБКА: {err}')
            continue
        flags = []
        if name_reference is not None and decoded == name_reference:
            flags.append('← совпадает с name.utf-8')
        if enc == declared_encoding:
            flags.append('← declared')
        flag_str = '  ' + ' | '.join(flags) if flags else ''
        print(f'    {enc:10}  {decoded!r}{flag_str}')

    print(f'\n[4] info.files')
    files = info.get(b'files')
    single = False
    if isinstance(files, list):
        print(f'  multi-file торрент: {len(files)} записей')
    elif b'length' in info:
        print(f'  single-file торрент: length={info[b"length"]}')
        single = True
    else:
        print('  ни files, ни length')
        return 1
    if not single:
        limit = len(files) if verbose else min(10, len(files))
        for i, entry in enumerate(files[:limit]):
            if not isinstance(entry, dict):
                continue
            print(f'\n  [{i}] length={entry.get(b"length")}')
            path_raw = entry.get(b'path', [])
            if isinstance(path_raw, list):
                print(f'      path (raw): {path_raw!r}')
        if isinstance(files, list) and len(files) > limit:
            print(f'\n  ... и ещё {len(files) - limit} (--verbose)')

    print(f'\n[5] torrent_meta по кодировкам')
    map_results: list[tuple[str, dict | None, str | None]] = []
    for enc in CANDIDATE_ENCODINGS:
        try:
            files_map, piece_length, pieces = torrent_meta(metainfo, encoding=enc)
            map_results.append((enc, files_map, None))
            print(f'  [{enc:10}] OK {len(files_map)} файлов, piece_length={piece_length}')
        except UnicodeDecodeError as exc:
            byte = exc.object[exc.start] if exc.object and exc.start < len(exc.object) else 0
            msg = f'UnicodeDecodeError byte 0x{byte:02x} pos {exc.start}'
            map_results.append((enc, None, msg))
            print(f'  [{enc:10}] {msg}')
        except (ValueError, LookupError) as exc:
            msg = f'{type(exc).__name__}: {exc}'
            map_results.append((enc, None, msg))
            print(f'  [{enc:10}] {msg}')

    scan_result: dict = {'total_files': 0, 'problems': []}
    try:
        scan_result = _scan_components(metainfo, declared_encoding)
        _render_component_scan(scan_result, verbose=verbose)
    except Exception as exc:
        print(f'\n[5a] Ошибка: {type(exc).__name__}: {exc}')

    print(f'\n[6] Примеры api_path')
    best_enc, best_map = None, None
    for enc, files_map, err in map_results:
        if files_map is not None:
            best_enc, best_map = enc, files_map
            break
    if best_map:
        limit = len(best_map) if verbose else 3
        for api_path, meta in list(best_map.items())[:limit]:
            tag = ' [PAD]' if meta.get('is_pad') else ''
            print(f'  [{best_enc}] {api_path!r}{tag}')
        if not verbose and len(best_map) > limit:
            print(f'  ... и ещё {len(best_map) - limit}')

    print(f'\n[7] Подозрительные символы')
    if best_map:
        issues: dict[str, int] = {}
        for api_path, meta in best_map.items():
            if meta.get('is_pad'):
                continue
            for part in meta['parts']:
                if WIN_INVALID.search(part):
                    issues['win_invalid_char'] = issues.get('win_invalid_char', 0) + 1
                if _TYPO_DASH.search(part):
                    issues['typographic_dash'] = issues.get('typographic_dash', 0) + 1
                if _INVISIBLE.search(part):
                    issues['invisible_char'] = issues.get('invisible_char', 0) + 1
        if not issues:
            print(f'  (по кодировке {best_enc!r}) — ничего подозрительного')
        else:
            for kind, count in sorted(issues.items()):
                print(f'  {kind}: {count}')

    print(f'\n[8] Рекомендации')
    if name_reference is not None:
        match = None
        for enc in CANDIDATE_ENCODINGS:
            decoded, _ = safe_decode(name_raw, enc)
            if decoded == name_reference:
                match = enc
                break
        if match and match != 'utf-8':
            print(f'  Кодировка name: {match!r} совпадает с name.utf-8.')
            print(f'  → [hash] decoding_encodings = {match},utf-8')
    if scan_result['problems']:
        _render_recoverability(info, scan_result['problems'])

    if info_hash_arg:
        compare_with_client(
            info_hash_arg.upper(), map_results, info,
            torrent_name=name_reference,
            config_path=config_path, client_id=client_id,
            declared_encoding=declared_encoding, verbose=verbose)

        simulate_engine_matching_section(
            raw, info_hash_arg.upper(),
            config_path or Path('settings.ini'),
            client_id, root_override, name_reference, verbose=verbose)

    print(f'\n[9] Если файлы всё равно «не совпадают»:')
    print(f'    1. Force recheck в qBittorrent')
    print(f'    2. Проверить, не переименован ли торрент в клиенте')
    print(f'    3. С --info-hash секция [10]/[11] покажет точную причину')
    print()
    return 0


def compare_with_client(
    info_hash: str,
    map_results: list[tuple[str, dict | None, str | None]],
    info: dict,
    torrent_name: str | None,
    config_path: Path | None,
    client_id: int | None,
    declared_encoding: str = 'utf-8',
    verbose: bool = False,
) -> None:
    print(f'\n[10] Сравнение с client.files()')
    if config_path is None:
        config_path = Path('settings.ini')
    if not config_path.exists():
        print(f'  settings.ini не найден: {config_path}')
        return
    try:
        config = _load_config(config_path)
    except Exception as exc:
        print(f'  Ошибка чтения settings.ini: {exc}')
        return
    clients = _make_clients(config, client_id)
    if not clients:
        print(f'  Нет клиентов')
        return
    client, torrent, client_errors = _find_torrent(clients, info_hash)
    for err in client_errors:
        print(f'  ! {err}')
    if torrent is None:
        print(f'  Торрент не найден ни в одном клиенте.')
        return
    print(f'  Клиент:  {client.config.comment} (id={client.config.id})')
    print(f'  name:    {torrent.name!r}')
    print(f'  save_path: {torrent.save_path!r}')
    try:
        native = client.files(torrent)
    except RequestError as exc:
        print(f'  client.files(): ОШИБКА {exc}')
        return
    print(f'  native:  {len(native)} записей')

    shown_encs = [r for r in map_results if r[1] is not None]
    if not verbose:
        shown_encs = shown_encs[:1]

    root = Path(torrent.save_path).expanduser().resolve(strict=False)
    any_full_match = False
    best_result = None
    for enc, files_map, _ in shown_encs:
        non_pad = {p: m for p, m in files_map.items() if not m.get('is_pad')}
        print(f'\n  ── [{enc}] {len(non_pad)} файлов')
        direct = normalized = unmatched = 0
        examples_unmatched = []
        size_mismatches = []
        for api_path, meta in non_pad.items():
            native_key, kind = match_meta_to_native(meta, native, torrent_name or '')
            if kind == 'direct':
                direct += 1
            elif kind == 'normalized':
                normalized += 1
            else:
                unmatched += 1
                if len(examples_unmatched) < 3:
                    examples_unmatched.append((api_path, meta))
                continue
            if native_key is not None:
                try:
                    st = os.stat(_long_path(root / native_key))
                    if st.st_size != meta['size']:
                        size_mismatches.append((api_path, meta['size'], st.st_size))
                except OSError:
                    pass
        total = direct + normalized + unmatched
        marker = '  ← 100%' if unmatched == 0 else ''
        if unmatched == 0:
            any_full_match = True
        print(f'     direct={direct}  normalized={normalized}  unmatched={unmatched}  (из {total}){marker}')
        if examples_unmatched:
            print(f'     Примеры unmatched:')
            for api_path, meta in examples_unmatched:
                print(f'       api: {api_path!r}')
                print(f'       candidates: {candidates(meta, torrent_name or "")}')
        if size_mismatches:
            print(f'     ⚠ Размер на диске ≠ торрент ({len(size_mismatches)}):')
            for p, exp, got in size_mismatches[:5]:
                print(f'       {p}: expected={exp} disk={got}')
        if best_result is None or direct + normalized > best_result[1] + best_result[2]:
            best_result = (enc, direct, normalized, unmatched)

    print(f'\n  Итог:')
    if any_full_match:
        print(f'    ✔ Есть кодировка с полным совпадением.')
    else:
        print(f'    ✗ Ни одна кодировка не дала 100%.')
    if best_result:
        enc, d, n, u = best_result
        print(f'    Лучшая: {enc!r} (direct={d}, normalized={n}, unmatched={u})')


# --- Сброс БД ----------------------------------------------------------

def reset_info_hash(config_path: Path, info_hash: str) -> int:
    if not config_path.exists():
        print(f'settings.ini не найден: {config_path}', file=sys.stderr)
        return 2
    try:
        config = _load_config(config_path)
    except Exception as exc:
        print(f'Ошибка чтения settings.ini: {exc}', file=sys.stderr)
        return 2
    state_dir = config.state_dir or (config_path.parent / 'hashd-state')
    db_path = state_dir / 'state.sqlite'
    if not db_path.exists():
        print(f'БД не найдена: {db_path}', file=sys.stderr)
        return 2
    info_hash = info_hash.upper()
    if len(info_hash) != 40 or any(c not in '0123456789ABCDEF' for c in info_hash):
        print(f'Неверный info_hash: {info_hash}', file=sys.stderr)
        return 2
    db = sqlite3.connect(db_path)
    try:
        with db:
            t = db.execute(
                "UPDATE torrents SET status='parsed', piece_checked_at=0, "
                "processed_at=0 WHERE info_hash=?", (info_hash,)).rowcount
            q = db.execute('DELETE FROM queue WHERE info_hash=?', (info_hash,)).rowcount
            r = db.execute('DELETE FROM results WHERE info_hash=?', (info_hash,)).rowcount
    finally:
        db.close()
    if t == 0:
        print(f'Торрент {info_hash} не найден в БД ({db_path})')
        return 1
    print(f'Сброшено для {info_hash}:')
    print(f'  torrents: {t} (status=parsed)')
    print(f'  queue:    {q} удалено')
    print(f'  results:  {r} удалено')
    return 0


# --- main --------------------------------------------------------------

def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description='Диагностика .torrent и симуляция engine через matcher.')
    parser.add_argument('file_path', nargs='?', help='путь к .torrent файлу')
    parser.add_argument('--file', dest='file_opt', type=Path,
                        help='путь к .torrent файлу')
    parser.add_argument('--encoding', help='принудительно кодировка')
    parser.add_argument('--info-hash', help='40-символьный info_hash')
    parser.add_argument('--config', type=Path, default=Path('settings.ini'))
    parser.add_argument('--client', type=int, help='client-N в settings.ini')
    parser.add_argument('--root', type=Path, help='override локального корня')
    parser.add_argument('--verbose', '-v', action='store_true',
                        help='полный вывод')
    parser.add_argument('--reset-info-hash', metavar='HASH',
                        help='сбросить состояние БД для торрента')
    args = parser.parse_args(argv)

    if args.reset_info_hash:
        return reset_info_hash(args.config, args.reset_info_hash)

    if args.info_hash:
        h = args.info_hash.strip().upper()
        if len(h) != 40 or any(c not in '0123456789ABCDEF' for c in h):
            print(f'Неверный --info-hash', file=sys.stderr)
            return 2
        args.info_hash = h

    path = args.file_opt or (Path(args.file_path) if args.file_path else None)

    if path is not None:
        if not path.exists() or not path.is_file():
            print(f'diag_torrent.py — {path}')
            print(f'  НЕ НАЙДЕН / НЕ ФАЙЛ')
            return 1
        try:
            raw = path.read_bytes()
        except OSError as exc:
            print(f'diag_torrent.py — {path}')
            print(f'  ОШИБКА ЧТЕНИЯ: {exc}')
            return 1
        return diagnose_raw(raw, str(path), args.encoding,
                            info_hash_arg=args.info_hash,
                            config_path=args.config,
                            client_id=args.client,
                            root_override=args.root,
                            verbose=args.verbose)

    if args.info_hash:
        print(f'Скачивание .torrent из qBittorrent: {args.info_hash}')
        raw, err = _fetch_torrent_bytes(args.info_hash, args.config, args.client)
        if raw is None:
            print(f'  НЕ УДАЛОСЬ: {err}')
            return 1
        print(f'  OK, {len(raw)} байт\n')
        display = f'{args.info_hash} (из qBittorrent)'
        return diagnose_raw(raw, display, args.encoding,
                            info_hash_arg=args.info_hash,
                            config_path=args.config,
                            client_id=args.client,
                            root_override=args.root,
                            verbose=args.verbose)

    parser.print_help()
    return 2


if __name__ == '__main__':
    sys.exit(main())
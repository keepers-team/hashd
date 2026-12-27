"""Матчинг файлов торрента с native-путями qBittorrent.

8 фаз: direct / normalized / basename+size / by_rel_api /
by_size_native / by_size_disk / by_suffix / by_ascii_prefix.
Плюс анализатор `analyze_piece_check_feasibility()` — можно ли делать
v1 piece-check для этого торрента.
"""
from __future__ import annotations

from dataclasses import dataclass, field
import logging
import os
from pathlib import Path
import re
import stat
from typing import Any

from config import fmt_ts
from display import format_count
from workers import _normalize_for_match, long_path


log = logging.getLogger('hashd')


# --- Утилиты ------------------------------------------------------------

def detect_pad(meta: dict) -> bool:
    """Pad file — не существует на диске (BEP 47 / BitComet)."""
    if meta.get('is_pad'):
        return True
    parts = meta.get('parts') or []
    if not parts:
        return False
    if any(p == '.pad' for p in parts):
        return True
    last = parts[-1]
    if last.startswith('_____padding_file_') and 'BitComet' in last:
        return True
    return False


def candidates(meta: dict, torrent_name: str) -> list[str]:
    parts = meta['parts']
    result: list[str] = []

    def _add(ps: list[str]) -> None:
        if not ps:
            return
        if len(ps) == 1:
            s = ps[0]
            if s not in result:
                result.append(s)
            if (torrent_name and torrent_name != s
                    and torrent_name not in result):
                result.append(torrent_name)
            return
        full = '/'.join(ps)
        rel = '/'.join(ps[1:])
        if full not in result:
            result.append(full)
        if rel != full and rel not in result:
            result.append(rel)
        tname_rel = f'{torrent_name}/{rel}' if torrent_name else ''
        if (tname_rel and torrent_name != ps[0]
                and tname_rel not in result):
            result.append(tname_rel)

    _add(parts)
    stripped = [p.rstrip('. ') if p else p for p in parts]
    if stripped != parts:
        _add(stripped)
    return result


def check_disk_file(path: Path, expected_size: int) -> bool:
    try:
        st = os.stat(long_path(path))
    except OSError:
        return False
    return stat.S_ISREG(st.st_mode) and st.st_size == expected_size


def common_suffix_len(a: str, b: str) -> int:
    n = min(len(a), len(b))
    i = 0
    while i < n and a[-(i + 1)] == b[-(i + 1)]:
        i += 1
    return i


def common_prefix_len(a: str, b: str) -> int:
    n = min(len(a), len(b))
    i = 0
    while i < n and a[i] == b[i]:
        i += 1
    return i


def ascii_prefix(s: str) -> str:
    """Meaningful prefix до первой «порчи»: non-ASCII или `_`.

    qBittorrent при сохранении на диск заменяет `___` на месте
    не-декодируемых cp1251-имён и `_` на месте Win-invalid (`: <> " | ? *`).
    Наш api_path содержит правильные символы. Обе стороны имеют общий
    значимый префикс (например '2002 -', '61.', 'raw untracked material/')
    до первой «порчи».
    """
    for i, ch in enumerate(s):
        if ord(ch) > 127 or ch == '_':
            return s[:i].rstrip()
    return s.rstrip()


def _prefix_variants(path: str) -> list[str]:
    """Все «усечения» пути слева, для сравнения ascii-префиксов.

    Для 'a/b/c/d.mp3' → ['a/b/c/d.mp3', 'b/c/d.mp3', 'c/d.mp3', 'd.mp3'].
    Ведущий '/' отбрасывается. Используется в phase 6 и 8, чтобы матчить
    api (правильный Unicode, но с полным корнем) с native (манглированный
    корень + правильный rel, или наоборот).
    """
    p = path.lstrip('/')
    parts = p.split('/')
    if not parts:
        return []
    variants: list[str] = []
    for i in range(len(parts)):
        v = '/'.join(parts[i:])
        if v and v not in variants:
            variants.append(v)
    return variants


def _prefixes(path: str) -> set[str]:
    """Множество значимых ascii-префиксов для всех усечений пути."""
    result: set[str] = set()
    for v in _prefix_variants(path):
        pfx = ascii_prefix(v)
        if pfx and len(pfx) >= 2:
            result.add(pfx)
    return result


def map_save_path(config, client_id: int, save_path: str) -> str:
    """Папка клиента на этой машине: save_path ([root-N] вместо него, если
    задан) после [path-map-N]. Без обращения к диску; '' — папка
    неизвестна."""
    base = config.roots.get(client_id, save_path) or ''
    normalized = base.replace('\\', '/')
    windows = bool(re.match(r'^(?:[A-Za-z]:/|//)', normalized))
    for pm in config.path_maps:
        prefix = pm.remote.replace('\\', '/').rstrip('/')
        left, right = ((normalized.casefold(), prefix.casefold()) if windows
                       else (normalized, prefix))
        if pm.client_id == client_id and prefix and (
                left == right or left.startswith(right + '/')):
            return pm.local + normalized[len(prefix):]
    return base


def mapped_save_path(config, torrent) -> Path:
    """Папка раздачи на этой машине (см. map_save_path). Не проверяет,
    что папка есть."""
    base = map_save_path(config, torrent.client_id, torrent.save_path)
    if not base:
        raise ValueError(
            f'Клиент {torrent.client_id} не сообщил папку раздачи '
            f'(save_path): Задайте [root-N] в settings.ini.')
    return Path(base).expanduser()


def place_exists(config, torrent) -> bool:
    """Диск и папка раздачи на месте (до любых действий с раздачей
    в ошибке: перепроверка на пропавшем диске нашла бы 0%)."""
    try:
        return mapped_save_path(config, torrent).is_dir()
    except (OSError, ValueError):
        return False


def local_root(config, torrent) -> Path:
    root = mapped_save_path(config, torrent).resolve(strict=True)
    if not root.is_dir() or root == Path(root.anchor):
        raise ValueError('Папка раздачи недоступна или это корень диска.')
    return root


def count_non_pad(files_map: dict[str, dict]) -> int:
    return sum(1 for m in files_map.values() if not detect_pad(m))


# --- Детекторы ----------------------------------------------------------

def detect_mangled_native(
    native: dict[str, tuple[int, bool]],
    files_map: dict[str, dict[str, Any]],
    threshold: float = 0.3,
) -> dict[str, Any]:
    total = len(native)
    if total == 0:
        return {'mangled': False, 'mangled_paths': 0, 'total': 0,
                'ratio': 0.0, 'has_cyrillic': False, 'reason': 'ok'}

    mangled_paths = 0
    for k in native:
        if '___' in k or '\ufffd' in k:
            mangled_paths += 1

    has_cyrillic = False
    for meta in files_map.values():
        for part in (meta.get('parts') or []):
            if any(ord(c) > 127 for c in part):
                has_cyrillic = True
                break
        if has_cyrillic:
            break

    ratio = mangled_paths / total
    mangled = (ratio >= threshold) and has_cyrillic

    return {
        'mangled': mangled,
        'mangled_paths': mangled_paths,
        'total': total,
        'ratio': ratio,
        'has_cyrillic': has_cyrillic,
        'reason': 'qbittorrent_mangled' if mangled else 'ok',
    }


def analyze_piece_check_feasibility(metainfo: dict) -> tuple[str, str]:
    """Можно ли делать v1 piece-check для этого торрента.

    Возвращает (mode, reason):
      'v1'   — обычный v1, проверяем SHA1 pieces
      'skip' — piece-check невозможен: real_duplicate_paths (не .pad) или
               нет pieces (чистый v2 / сломанный торрент). SHA256 будет
               посчитан, торрент уйдёт в done.
    """
    info = metainfo.get(b'info')
    if not isinstance(info, dict):
        return 'skip', 'no_info'

    files = info.get(b'files')
    if isinstance(files, list):
        seen: set[tuple[bytes, ...]] = set()
        for entry in files:
            if not isinstance(entry, dict):
                continue
            p = entry.get(b'path')
            if not isinstance(p, list):
                continue
            key = tuple(p)
            if key in seen and not any(part == b'.pad' for part in p):
                return 'skip', 'real_duplicate_paths'
            seen.add(key)

    pieces = info.get(b'pieces')
    if not isinstance(pieces, bytes) or len(pieces) == 0:
        return 'skip', 'no_pieces'

    return 'v1', ''


# --- Индексы ------------------------------------------------------------

def _build_norm_index(native: dict[str, tuple[int, bool]]
                      ) -> tuple[dict[str, str], set[str],
                                 dict[tuple[str, int], list[str]]]:
    norm_native: dict[str, str] = {}
    ambiguous: set[str] = set()
    basename_size: dict[tuple[str, int], list[str]] = {}
    for key, (sz, _c) in native.items():
        nk = _normalize_for_match(key)
        if nk in norm_native:
            if norm_native[nk] != key:
                ambiguous.add(nk)
        else:
            norm_native[nk] = key
        base = key.rsplit('/', 1)[-1]
        basename_size.setdefault((base, sz), []).append(key)
        nbase = _normalize_for_match(base)
        if nbase != base:
            basename_size.setdefault((nbase, sz), []).append(key)
    for nk in ambiguous:
        del norm_native[nk]
    return norm_native, ambiguous, basename_size


def _rel_api_variants(meta: dict, torrent_name: str) -> list[str]:
    parts = meta['parts']
    variants: list[str] = []
    if not parts:
        return variants

    def add(s: str) -> None:
        if s and s not in variants:
            variants.append(s)

    add('/'.join(parts))
    if len(parts) > 1:
        rel = '/'.join(parts[1:])
        add(rel)
        if torrent_name and torrent_name != parts[0]:
            add(f'{torrent_name}/{rel}')
    return variants


# --- MatchResult --------------------------------------------------------

@dataclass
class MatchResult:
    verdict: str = 'done'
    tasks: list[tuple[str, int, str, str, int, int]] = field(default_factory=list)
    missing: list[tuple[str, str, int, int | None]] = field(default_factory=list)
    client_mismatched: list[dict] = field(default_factory=list)
    not_regular: list[dict] = field(default_factory=list)
    unmatched: list[dict] = field(default_factory=list)
    total_files: int = 0
    stats: dict[str, int] = field(default_factory=dict)
    used_native_keys: set[str] = field(default_factory=set)
    mismatch_reason: str = ''
    per_file: list[dict] = field(default_factory=list)
    mangled_info: dict[str, Any] = field(default_factory=dict)


def match_torrent(
    files_map: dict[str, dict[str, Any]],
    native: dict[str, tuple[int, bool]],
    torrent_name: str,
    root: Path | None,
    *,
    device: str = '',
    info_hash: str = '',
    known_paths: set[str] | None = None,
    skip_paths: set[str] | None = None,
    use_partial_mode: bool = False,
    need_piece_check: bool = True,
    trace: bool = False,
) -> MatchResult:
    known_paths = known_paths or set()
    skip_paths = skip_paths or set()

    pad_flags = {p: detect_pad(m) for p, m in files_map.items()}
    total_files = sum(1 for p in files_map if not pad_flags[p])

    norm_native, _ambiguous_norm, basename_size_index = _build_norm_index(native)

    used_native_keys: set[str] = set()
    per_file: list[dict[str, Any]] | None = [] if trace else None
    unmatched: list[dict[str, Any]] = []
    client_mismatched: list[dict[str, Any]] = []
    not_regular: list[dict[str, Any]] = []
    stats = {'direct': 0, 'normalized': 0, 'basename': 0, 'resurrected': 0,
             'by_size_native': 0, 'by_size_disk': 0, 'by_suffix': 0,
             'by_ascii_prefix': 0, 'by_rel_api': 0, 'skipped_incomplete': 0}
    tasks: list[tuple[str, int, str, str, int, int]] = []
    first_non_pad_parts: list[str] = []

    ord_counter = 0
    for api_path, meta_file in files_map.items():
        current_ord = ord_counter
        ord_counter += 1
        is_pad = pad_flags[api_path]
        expected_size = meta_file['size']

        if is_pad:
            if need_piece_check:
                tasks.append((api_path, expected_size, '', device,
                              current_ord, 1))
            if trace:
                per_file.append({'api_path': api_path, 'size': expected_size,
                                 'phase': 'pad', 'native_key': None})
            continue

        if not first_non_pad_parts:
            first_non_pad_parts = list(meta_file['parts'])

        if not need_piece_check and api_path in known_paths:
            continue
        if api_path in skip_paths:
            continue

        parts = meta_file['parts']
        matched_key: str | None = None
        match_kind = ''
        phase_detail: dict[str, Any] = {}

        cands = candidates(meta_file, torrent_name)
        phase_detail['phase1_candidates'] = cands
        phase_detail['phase1_in_native'] = [c for c in cands if c in native]
        for key in cands:
            if key in native and key not in used_native_keys:
                matched_key = key
                match_kind = 'direct'
                break

        if matched_key is None:
            p2_info = []
            for key in cands:
                nk = _normalize_for_match(key)
                real_key = norm_native.get(nk)
                used = (real_key is not None
                        and real_key in used_native_keys)
                p2_info.append({'candidate': key, 'normalized': nk,
                                'in_norm_native': real_key is not None,
                                'real_key': real_key, 'used': used})
                if real_key is not None and not used:
                    matched_key = real_key
                    match_kind = 'normalized'
                    break
            phase_detail['phase2_normalized'] = p2_info

        if matched_key is None and len(parts) >= 2 and not use_partial_mode:
            base = parts[-1]
            keys_full = basename_size_index.get((base, expected_size), [])
            keys_norm = basename_size_index.get(
                (_normalize_for_match(base), expected_size), [])
            all_keys = list(dict.fromkeys(keys_full + keys_norm))
            unique = [k for k in all_keys if k not in used_native_keys]
            phase_detail['phase3_basename'] = base
            phase_detail['phase3_size'] = expected_size
            phase_detail['phase3_all_keys'] = all_keys
            phase_detail['phase3_unique_unused'] = unique
            if len(unique) == 1:
                matched_key = unique[0]
                match_kind = 'basename'

        if matched_key is None:
            unmatched.append({
                'api_path': api_path, 'size': expected_size,
                'parts': parts, 'meta_file': meta_file,
                'phase_detail': phase_detail,
                'current_ord': current_ord,
            })
            continue

        native_size, complete = native[matched_key]

        if not complete:
            if use_partial_mode:
                stats['skipped_incomplete'] += 1
                if trace:
                    per_file.append({'api_path': api_path,
                                     'size': expected_size,
                                     'phase': 'skipped_incomplete',
                                     'native_key': matched_key,
                                     'native_size': native_size})
                continue
            if root is None:
                unmatched.append({
                    'api_path': api_path, 'size': expected_size,
                    'parts': parts, 'meta_file': meta_file,
                    'phase_detail': phase_detail,
                    'reason': 'no_root_for_disk_check',
                    'current_ord': current_ord,
                })
                continue
            absolute = root / matched_key
            try:
                st = os.stat(long_path(absolute))
            except OSError:
                unmatched.append({
                    'api_path': api_path, 'size': expected_size,
                    'parts': parts, 'meta_file': meta_file,
                    'phase_detail': phase_detail,
                    'reason': 'incomplete_and_missing_on_disk',
                    'native_key': matched_key,
                    'current_ord': current_ord,
                })
                continue
            if not stat.S_ISREG(st.st_mode):
                not_regular.append({'api_path': api_path,
                                    'size': expected_size,
                                    'native_key': matched_key,
                                    'disk_size': st.st_size})
                continue
            if st.st_size != expected_size:
                client_mismatched.append({
                    'api_path': api_path, 'size': expected_size,
                    'native_size': native_size,
                    'disk_size': st.st_size,
                    'native_key': matched_key,
                    'reason': 'size_mismatch_on_disk',
                })
                continue
            used_native_keys.add(matched_key)
            tasks.append((api_path, expected_size, str(absolute),
                          device, current_ord, 0))
            stats['resurrected'] += 1
            if trace:
                per_file.append({'api_path': api_path, 'size': expected_size,
                                 'phase': 'resurrected',
                                 'native_key': matched_key,
                                 'native_size': native_size})
            continue

        if native_size != expected_size:
            disk_size = None
            if root is not None:
                try:
                    st = os.stat(long_path(root / matched_key))
                    disk_size = st.st_size
                except OSError:
                    pass
            client_mismatched.append({
                'api_path': api_path, 'size': expected_size,
                'native_size': native_size,
                'disk_size': disk_size,
                'native_key': matched_key,
                'reason': 'client_size_mismatch',
            })
            continue

        used_native_keys.add(matched_key)
        tasks.append((api_path, expected_size,
                      str(root / matched_key) if root else '',
                      device, current_ord, 0))
        if match_kind in stats:
            stats[match_kind] += 1
        if trace:
            per_file.append({'api_path': api_path, 'size': expected_size,
                             'phase': match_kind,
                             'native_key': matched_key,
                             'native_size': native_size})

    walk_root: Path | None = None
    if root is not None:
        # Если save_path указывает прямо на папку торрента
        # (root.name == torrent_name), то обходить нужно сам root.
        # Иначе root / torrent_name даст двойную вложенность,
        # walk_root останется None, и фаза 6 (обход диска) не запустится —
        # например, когда qBittorrent отдаёт save_path с уже вложенной
        # папкой торрента.
        _root_name = root.name or ''
        if _root_name and (
                _root_name == torrent_name
                or _normalize_for_match(_root_name)
                   == _normalize_for_match(torrent_name)):
            walk_root = root
        else:
            for candidate_name in (torrent_name,
                                   first_non_pad_parts[0] if first_non_pad_parts else '',
                                   (list(files_map.values())[0]['parts'][0]
                                    if files_map else '')):
                if not candidate_name:
                    continue
                wr = root / candidate_name
                if wr.is_dir():
                    walk_root = wr
                    break
        # ВАЖНО: fallback `if walk_root is None: walk_root = root`
        # здесь по-прежнему ОТСУТСТВУЕТ — чтобы случайно не обойти
        # весь корень загрузок и не заматчить файлы чужих торрентов
        # по одному размеру.

    if unmatched and not use_partial_mode and root is not None:
        still: list[dict[str, Any]] = []
        for item in unmatched:
            found = False
            for rel in _rel_api_variants(item['meta_file'], torrent_name):
                absolute = root / rel
                try:
                    st = os.stat(long_path(absolute))
                except OSError:
                    continue
                if not stat.S_ISREG(st.st_mode):
                    continue
                if st.st_size != item['size']:
                    continue
                used_native_keys.add(rel)
                tasks.append((item['api_path'], item['size'],
                              str(absolute), device, item['current_ord'], 0))
                stats['by_rel_api'] += 1
                item['phase'] = 'by_rel_api'
                item['native_key'] = rel
                if trace:
                    per_file.append(item)
                found = True
                break
            if not found:
                still.append(item)
        unmatched = still

    if unmatched and not use_partial_mode and root is not None:
        size_to_keys: dict[int, list[str]] = {}
        for key, (sz, _c) in native.items():
            if key in used_native_keys:
                continue
            size_to_keys.setdefault(sz, []).append(key)
        unique_size_native = {sz: keys[0]
                              for sz, keys in size_to_keys.items()
                              if len(keys) == 1}
        still = []
        for item in unmatched:
            expected_size = item['size']
            item['phase_detail']['phase5_native_same_size'] = \
                size_to_keys.get(expected_size, [])
            key = unique_size_native.get(expected_size)
            if key is None:
                still.append(item)
                continue
            if not check_disk_file(root / key, expected_size):
                item['phase_detail']['phase5_disk_mismatch'] = str(root / key)
                still.append(item)
                continue
            used_native_keys.add(key)
            tasks.append((item['api_path'], expected_size, str(root / key),
                          device, item['current_ord'], 0))
            stats['by_size_native'] += 1
            item['phase'] = 'by_size_native'
            item['native_key'] = key
            if trace:
                per_file.append(item)
        unmatched = still

    # --- Фаза 6: by_size_disk (с prefix-tiebreak) ---
    # Диск-walk по размеру. Если найдено несколько файлов одного размера,
    # сначала пробуем normalize-матч (api vs disk path), затем — prefix
    # (ascii-префикс). Это ключевое место для манглированных qBittorrent
    # торрентов: native-ключи из qB API могут не совпадать с фактическими
    # путями на диске (qB сохранил с U+FFFD/___), поэтому check_disk_file
    # по native_key проваливается. Работа с диском напрямую решает это.
    if unmatched and not use_partial_mode and walk_root is not None and root is not None:
        size_to_files: dict[int, list[str]] = {}
        for dirpath, _dirs, filenames in os.walk(walk_root):
            for fname in filenames:
                fpath = Path(dirpath) / fname
                try:
                    st = fpath.stat()
                except OSError:
                    continue
                if not stat.S_ISREG(st.st_mode):
                    continue
                try:
                    rel = str(fpath.relative_to(root))
                except ValueError:
                    continue
                if rel in used_native_keys:
                    continue
                size_to_files.setdefault(st.st_size, []).append(rel)

        still = []
        PREFIX_TIEBREAK = 10
        for item in unmatched:
            expected_size = item['size']
            rels_all = size_to_files.get(expected_size, [])
            item['phase_detail']['phase6_walk_root'] = str(walk_root)
            item['phase_detail']['phase6_disk_same_size'] = rels_all

            # Фильтруем уже использованные (могли быть съедены другим item'ом
            # в этой же фазе).
            rels = [r for r in rels_all if r not in used_native_keys]
            if not rels:
                still.append(item)
                continue

            chosen: str | None = None
            if len(rels) == 1:
                chosen = rels[0]
            else:
                # 1) normalize-матч (api variant vs disk path)
                rel_api_variants = _rel_api_variants(item['meta_file'],
                                                    torrent_name)
                normalized_api = {_normalize_for_match(r)
                                  for r in rel_api_variants}
                matched_rels = [r for r in rels
                                if _normalize_for_match(r) in normalized_api]
                if len(matched_rels) == 1:
                    chosen = matched_rels[0]
                elif not matched_rels:
                    # 2) prefix-матч (api vs disk path)
                    ap_full = item['api_path']
                    api_prefixes = _prefixes(ap_full)
                    if api_prefixes:
                        scored_p: list[tuple[int, str]] = []
                        for r in rels:
                            disk_prefixes = _prefixes(r)
                            if not (api_prefixes & disk_prefixes):
                                continue
                            common = common_prefix_len(ap_full, '/' + r)
                            scored_p.append((common, r))
                        item['phase_detail']['phase6_disk_prefix_candidates'] = \
                            scored_p
                        if len(scored_p) == 1:
                            chosen = scored_p[0][1]
                        elif len(scored_p) > 1:
                            scored_p.sort(reverse=True)
                            if scored_p[0][0] >= scored_p[1][0] + PREFIX_TIEBREAK:
                                chosen = scored_p[0][1]

            if chosen is None:
                still.append(item)
                continue
            used_native_keys.add(chosen)
            tasks.append((item['api_path'], expected_size, str(root / chosen),
                          device, item['current_ord'], 0))
            stats['by_size_disk'] += 1
            item['phase'] = 'by_size_disk'
            item['native_key'] = chosen
            if trace:
                per_file.append(item)
        unmatched = still

    if unmatched and not use_partial_mode:
        MIN_SUFFIX_LEN = 6
        still = []
        for item in unmatched:
            parts = item['parts']
            expected_size = item['size']
            api_basename = parts[-1] if parts else ''
            cands_s = [k for k, (sz, _c) in native.items()
                       if sz == expected_size and k not in used_native_keys]
            scored: list[tuple[int, str]] = []
            detail_s = []
            for k in cands_s:
                nb = k.rsplit('/', 1)[-1]
                slen = common_suffix_len(api_basename, nb)
                detail_s.append({'key': k, 'suffix_len': slen})
                if slen >= MIN_SUFFIX_LEN:
                    scored.append((slen, k))
            scored.sort(reverse=True)
            item['phase_detail']['phase7_candidates'] = detail_s
            chosen: str | None = None
            if len(scored) == 1:
                chosen = scored[0][1]
            elif len(scored) > 1 and scored[0][0] > scored[1][0]:
                chosen = scored[0][1]
            if chosen is None:
                still.append(item)
                continue
            if root is None or not check_disk_file(root / chosen, expected_size):
                if root is not None:
                    item['phase_detail']['phase7_disk_mismatch'] = str(root / chosen)
                still.append(item)
                continue
            used_native_keys.add(chosen)
            tasks.append((item['api_path'], expected_size, str(root / chosen),
                          device, item['current_ord'], 0))
            stats['by_suffix'] += 1
            item['phase'] = 'by_suffix'
            item['native_key'] = chosen
            if trace:
                per_file.append(item)
        unmatched = still

    # --- Phase 8: by_ascii_prefix (native) ---
    # Fallback для случаев, когда диск-walk (фаза 6) не запускался
    # (walk_root=None) или не нашёл файл. Использует native-ключи qB.
    # Tiebreak по полному пути: если у api и native совпадает длинный
    # common prefix (>= 10 символов разрыва со вторым кандидатом) —
    # берём лучшего. Это решает амбигуитет, когда два native-файла
    # одного размера и с одинаковым basename сидят в разных папках
    # (api правильный Unicode, native манглирован, но папки совпадают).
    if unmatched and not use_partial_mode and root is not None:
        PREFIX_TIEBREAK = 10
        still = []
        for item in unmatched:
            expected_size = item['size']
            api_prefixes = _prefixes(item['api_path'])
            if not api_prefixes:
                still.append(item)
                continue
            ap_full = item['api_path']
            cands_p: list[tuple[int, str]] = []
            for k, (sz, _c) in native.items():
                if k in used_native_keys:
                    continue
                if sz != expected_size:
                    continue
                if not (api_prefixes & _prefixes(k)):
                    continue
                common = common_prefix_len(ap_full, '/' + k)
                cands_p.append((common, k))
            item['phase_detail']['phase8_api_prefixes'] = sorted(api_prefixes)
            item['phase_detail']['phase8_candidates'] = cands_p

            chosen: str | None = None
            if len(cands_p) == 1:
                chosen = cands_p[0][1]
            elif len(cands_p) > 1:
                cands_p.sort(reverse=True)
                if cands_p[0][0] >= cands_p[1][0] + PREFIX_TIEBREAK:
                    chosen = cands_p[0][1]
            if chosen is None:
                still.append(item)
                continue
            if not check_disk_file(root / chosen, expected_size):
                item['phase_detail']['phase8_disk_mismatch'] = str(root / chosen)
                still.append(item)
                continue
            used_native_keys.add(chosen)
            tasks.append((item['api_path'], expected_size, str(root / chosen),
                          device, item['current_ord'], 0))
            stats['by_ascii_prefix'] += 1
            item['phase'] = 'by_ascii_prefix'
            item['native_key'] = chosen
            if trace:
                per_file.append(item)
        unmatched = still

    if use_partial_mode and unmatched:
        stats['skipped_incomplete'] += len(unmatched)
        if trace:
            for item in unmatched:
                per_file.append({'api_path': item['api_path'],
                                 'size': item['size'],
                                 'phase': 'skipped_incomplete',
                                 'native_key': None})
        unmatched = []

    if trace:
        for item in unmatched:
            per_file.append({'api_path': item['api_path'],
                             'size': item['size'],
                             'phase': 'unmatched',
                             'native_key': None,
                             'reason': item.get('reason', '')})

    missing: list[tuple[str, str, int, int | None]] = []
    for i in unmatched:
        reason = i.get('reason') or 'not_in_native'
        missing.append((i['api_path'], reason, i['size'], None))
    for i in not_regular:
        missing.append((i['api_path'], 'not_regular', i['size'],
                        i['disk_size']))

    verdict = 'done'
    mismatch_reason = ''
    if tasks:
        verdict = 'planned'
    if client_mismatched:
        verdict = 'broken_mismatch'
        mismatch_reason = 'size_mismatch'
    elif (unmatched and total_files > 0
          and len(unmatched) == total_files):
        verdict = 'broken_all'
        mismatch_reason = 'all_paths_unmatched'
    elif unmatched or not_regular:
        verdict = 'waiting'

    mangled_info = detect_mangled_native(native, files_map)

    return MatchResult(
        verdict=verdict,
        tasks=tasks,
        missing=missing,
        client_mismatched=client_mismatched,
        not_regular=not_regular,
        unmatched=unmatched,
        total_files=total_files,
        stats=stats,
        used_native_keys=used_native_keys,
        mismatch_reason=mismatch_reason,
        per_file=per_file if per_file is not None else [],
        mangled_info=mangled_info,
    )


def write_waiting_report(
    state_dir: Path,
    problems: list[dict[str, str]],
    details: dict[str, tuple[int, list[tuple[str, str, int, int | None]]]],
) -> None:
    """waiting.log — отчёт о проблемах, переписывается каждый проход.
    problems: раздачи, которые hashd считает проблемными (!broken!), с
    этапом, причиной, началом и числом попыток; решённая выпадает из
    отчёта (её история — в broken.log). details: раздачи в ожидании
    файлов (не проблема) и недостающие файлы."""
    path = state_dir / 'waiting.log'
    tmp = path.with_name(path.name + '.tmp')
    out: list[str] = []
    w = out.append
    total_missing = sum(len(m) for _, m in details.values())
    w(f'=== hashd: Проблемы и ожидание — {fmt_ts()} ===\n')
    w(f'Проблемных раздач: {format_count(len(problems))} · Ждут файлов: '
      f'{format_count(len(details))} (Не хватает файлов: {format_count(total_missing)}).\n\n')

    w('Проблемы:\n')
    if not problems:
        w('  (Нет)\n')
    for p in problems:
        w(f'\n{p["hash"]}  «{p["name"]}»\n')
        for key, title in (('client', 'Клиент'), ('stage', 'Этап'),
                           ('reason', 'Причина'), ('since', 'Началась'),
                           ('tries', 'Попыток'), ('note', 'Что дальше')):
            if p.get(key):
                w(f'  {title + ":":<11} {p[key]}\n')

    w('\nЖдут файлов (Раздача недокачана или файлы не найдены):\n')
    if not details:
        w('  (Нет)\n')
    else:
        w('  Причины:\n')
        w('    not_in_native                  — Файла нет ни в списке файлов '
          'раздачи в qBittorrent, ни на диске\n')
        w('    not_regular                    — На диске по этому пути не '
          'файл (Папка или ссылка)\n')
        w('    incomplete_and_missing_on_disk — Файл недокачан, и на диске '
          'его нет\n')
        w('    no_root_for_disk_check         — Файл недокачан, а папка '
          'раздачи не найдена:\n'
          '                                     Есть ли он на диске, не '
          'проверить\n')
        w('    plan_error                     — qBittorrent не отдал список '
          'файлов раздачи\n')
        w('    qbittorrent_mangled            — qBittorrent сохранил имена '
          'файлов с испорченными\n')
        w('                                     буквами (Перепроверка или '
          'перекачка)\n')
    for h in sorted(details):
        total_files, missing = details[h]
        by_reason: dict[str, int] = {}
        for _p, reason, _e, _d in missing:
            key = reason.split(':', 1)[0]
            by_reason[key] = by_reason.get(key, 0) + 1
        summary = ', '.join(f'{r}:{format_count(n)}' for r, n in sorted(by_reason.items()))
        w(f'\nРаздача {h} · Нет файлов: {format_count(len(missing))} из '
          f'{format_count(total_files)} ({summary})\n')
        for p, reason, expected, disk in missing:
            if disk is not None:
                w(f'  {p} · Причина: {reason} · Размер: {format_count(expected)} '
                  f'· На диске: {format_count(disk)}\n')
            else:
                w(f'  {p} · Причина: {reason} · Размер: {format_count(expected)}\n')
    try:
        with tmp.open('w', encoding='utf-8') as f:
            f.write(''.join(out))
        os.replace(tmp, path)
    except OSError as exc:
        log.warning('Не удалось записать waiting.log: %s', exc)

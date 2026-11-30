#!/usr/bin/env python3
"""bundle.py — собрать все локальные .py файлы (начиная с entry) в один.

Использование:
    python bundle.py
    python bundle.py --entry hashd.py --output hashd_bundled.py
    python bundle.py --keep-main --verbose
"""
from __future__ import annotations

import argparse
import ast
import sys
from pathlib import Path


# --- Разбор импортов ----------------------------------------------------

def find_imports(source: str) -> set[str]:
    """Все top-level module names, импортированные в source."""
    try:
        tree = ast.parse(source)
    except SyntaxError:
        return set()
    modules: set[str] = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for alias in node.names:
                modules.add(alias.name.split('.')[0])
        elif isinstance(node, ast.ImportFrom):
            if node.level == 0 and node.module:
                modules.add(node.module.split('.')[0])
    return modules


def collect_modules(entry: Path, search_dir: Path) -> list[Path]:
    """Топологически отсортированный список модулей: сначала зависимости."""
    order: list[Path] = []
    visited: set[Path] = set()

    def visit(path: Path) -> None:
        if path in visited:
            return
        visited.add(path)
        try:
            source = path.read_text(encoding='utf-8')
        except OSError:
            return
        for mod_name in sorted(find_imports(source)):
            candidate = search_dir / f'{mod_name}.py'
            if candidate.is_file() and candidate.parent == search_dir:
                visit(candidate)
        order.append(path)

    visit(entry)
    return order


# --- Хелперы ------------------------------------------------------------

def _indent_of(line: str) -> str:
    stripped = line.lstrip()
    return line[:len(line) - len(stripped)]


def _future_import_names(source: str) -> list[str]:
    """Список `X` из `from __future__ import X, Y, ...`."""
    try:
        tree = ast.parse(source)
    except SyntaxError:
        return []
    result: list[str] = []
    for node in tree.body:
        if isinstance(node, ast.ImportFrom) and node.module == '__future__':
            for alias in node.names:
                result.append(alias.name)
    return result


def _replace_range(lines: list[str], start: int, end: int,
                   comment: str) -> dict[int, str]:
    """Сформировать замену для диапазона [start, end) в lines.

    Первая строка диапазона → `pass` с её отступом + комментарий.
    Остальные строки диапазона → '' (полное удаление).

    Возвращает dict {index: replacement} для merge.
    """
    if start >= end:
        return {}
    replacements: dict[int, str] = {}
    indent = _indent_of(lines[start])
    replacements[start] = f'{indent}pass  # {comment}\n'
    for i in range(start + 1, end):
        replacements[i] = ''
    return replacements


def _strip_future_imports(source: str) -> str:
    """Удалить `from __future__ import ...` (заменяя на pass)."""
    try:
        tree = ast.parse(source)
    except SyntaxError:
        return source
    lines = source.splitlines(keepends=True)
    replacements: dict[int, str] = {}
    for node in tree.body:
        if isinstance(node, ast.ImportFrom) and node.module == '__future__':
            end = getattr(node, 'end_lineno', node.lineno)
            replacements.update(_replace_range(
                lines, node.lineno - 1, end, '[bundle] __future__'))
    if not replacements:
        return source
    return ''.join(replacements.get(i, line) for i, line in enumerate(lines))


def _strip_local_imports(source: str, local_modules: set[str]) -> str:
    """Удалить импорты локальных модулей.

    Многострочные импорты схлопываются в одну строку `pass` (с сохранением
    отступа первой строки), остальные строки удаляются. Если у импорта был
    alias (`as Z`), добавляем `Z = Y` после `pass` — чтобы алиас был определён.
    """
    try:
        tree = ast.parse(source)
    except SyntaxError:
        return source

    lines = source.splitlines(keepends=True)
    replacements: dict[int, str] = {}
    aliases_after: dict[int, list[str]] = {}

    for node in ast.walk(tree):
        if not hasattr(node, 'lineno'):
            continue
        end = getattr(node, 'end_lineno', node.lineno)

        if isinstance(node, ast.ImportFrom):
            if node.level == 0 and node.module:
                mod = node.module.split('.')[0]
                if mod in local_modules:
                    replacements.update(_replace_range(
                        lines, node.lineno - 1, end,
                        '[bundle] local import removed'))
                    for alias in node.names:
                        if alias.asname:
                            aliases_after.setdefault(end - 1, []).append(
                                f'{alias.asname} = {alias.name}'
                                f'  # [bundle] alias\n')
        elif isinstance(node, ast.Import):
            matched = False
            for alias in node.names:
                if alias.name.split('.')[0] in local_modules:
                    matched = True
                    if alias.asname:
                        aliases_after.setdefault(end - 1, []).append(
                            f'{alias.asname} = {alias.name}'
                            f'  # [bundle] alias\n')
            if matched:
                replacements.update(_replace_range(
                    lines, node.lineno - 1, end,
                    '[bundle] local import removed'))

    if not replacements and not aliases_after:
        return source

    result: list[str] = []
    for i, line in enumerate(lines):
        result.append(replacements.get(i, line))
        for alias_line in aliases_after.get(i, ()):
            result.append(alias_line)
    return ''.join(result)


def _strip_main_block(source: str) -> str:
    """Удалить top-level `if __name__ == '__main__':` со всем телом."""
    try:
        tree = ast.parse(source)
    except SyntaxError:
        return source

    for node in tree.body:
        if not isinstance(node, ast.If):
            continue
        test = node.test
        if not (isinstance(test, ast.Compare)
                and len(test.ops) == 1
                and isinstance(test.ops[0], ast.Eq)):
            continue
        left, right = test.left, test.comparators[0]

        def is_name(n: ast.AST) -> bool:
            return isinstance(n, ast.Name) and n.id == '__name__'

        def is_main(n: ast.AST) -> bool:
            return isinstance(n, ast.Constant) and n.value == '__main__'

        if not ((is_name(left) and is_main(right))
                or (is_main(left) and is_name(right))):
            continue

        lines = source.splitlines(keepends=True)
        start = node.lineno - 1
        end = getattr(node, 'end_lineno', start + 1)
        return (''.join(lines[:start])
                + '# [bundle] __main__ block removed\n'
                + ''.join(lines[end:]))
    return source


# --- Сборка -------------------------------------------------------------

def bundle(entry: Path, search_dir: Path, output: Path,
           keep_main: bool = False) -> None:
    modules = collect_modules(entry, search_dir)
    print(f'Найдено {len(modules)} модулей (в порядке топологической '
          f'сортировки):', file=sys.stderr)
    for m in modules:
        print(f'  {m.name}', file=sys.stderr)

    local_names = {m.stem for m in modules}
    entry_stem = entry.stem

    all_futures: set[str] = set()
    parts: list[tuple[Path, str]] = []
    for m in modules:
        source = m.read_text(encoding='utf-8')
        for name in _future_import_names(source):
            all_futures.add(name)
        parts.append((m, source))

    out: list[str] = []
    out.append('#!/usr/bin/env python3\n')
    out.append('"""Auto-bundled hashd. DO NOT EDIT.\n')
    out.append('\n')
    out.append('Generated by bundle.py from:\n')
    for m in modules:
        out.append(f'  - {m.name}\n')
    out.append('"""\n')
    out.append('\n')
    if all_futures:
        for name in sorted(all_futures):
            out.append(f'from __future__ import {name}\n')
        out.append('\n')

    for m, source in parts:
        is_entry = (m.stem == entry_stem)
        body = _strip_future_imports(source)
        body = _strip_local_imports(body, local_names)
        if not is_entry and not keep_main:
            body = _strip_main_block(body)

        out.append('\n')
        out.append('#' + '=' * 78 + '\n')
        out.append(f'# Module: {m.name}\n')
        out.append('#' + '=' * 78 + '\n')
        out.append('\n')
        out.append(body.rstrip('\n') + '\n')

    output.write_text(''.join(out), encoding='utf-8')
    print(f'\nЗаписано: {output} ({output.stat().st_size:,} байт)',
          file=sys.stderr)


def main() -> int:
    parser = argparse.ArgumentParser(
        description='Собрать все локальные .py (начиная с entry) в один.')
    parser.add_argument('--entry', type=Path, default=Path('hashd.py'))
    parser.add_argument('--output', type=Path,
                        default=Path('hashd_bundled.py'))
    parser.add_argument('--search-dir', type=Path, default=None,
                        help='каталог поиска модулей (default: каталог entry)')
    parser.add_argument('--keep-main', action='store_true',
                        help='не удалять __main__ блоки из не-entry модулей')
    args = parser.parse_args()

    entry = args.entry.resolve()
    if not entry.is_file():
        print(f'ОШИБКА: entry не найден: {entry}', file=sys.stderr)
        return 2
    search_dir = (args.search_dir or entry.parent).resolve()
    output = args.output.resolve()

    try:
        bundle(entry, search_dir, output, keep_main=args.keep_main)
    except Exception as exc:
        import traceback
        print(f'ОШИБКА: {type(exc).__name__}: {exc}', file=sys.stderr)
        traceback.print_exc()
        return 1
    return 0


if __name__ == '__main__':
    sys.exit(main())
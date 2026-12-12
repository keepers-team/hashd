"""Ядро: bencode, torrent_file_map, HTTP-клиенты, TorrentClient."""
from __future__ import annotations

import base64
from collections.abc import Iterator
from dataclasses import dataclass
import http.client
import http.cookiejar
import json
import logging
import os
import re
import socket
import threading
import time
from typing import Any, TYPE_CHECKING
import urllib.error
import urllib.parse
import urllib.request

if TYPE_CHECKING:
    from config import ClientConfig


log = logging.getLogger('hashd')
INFO_HASH = re.compile(r'[0-9a-fA-F]{40}\Z')
MAX_RESPONSE = 128 * 1024 * 1024
PROGRESS_COMPLETE = 1.0 - 1e-9

MAX_BENCODE_DEPTH = 32
MAX_BENCODE_SIZE = 64 * 1024 * 1024


class RequestError(RuntimeError):
    """Санитизированная сетевая/протокольная ошибка; учётные данные не раскрываются."""


class BencodeError(ValueError):
    """Невалидный bencode."""


class NoRedirect(urllib.request.HTTPRedirectHandler):
    """Редиректы для API бесполезны; любой 3xx считаем ошибкой по коду."""
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


# --- bencode ------------------------------------------------------------

def _bdecode_at(data: bytes, pos: int, depth: int) -> tuple[Any, int]:
    if depth > MAX_BENCODE_DEPTH:
        raise BencodeError('Bencode: слишком глубокая вложенность.')
    if pos >= len(data):
        raise BencodeError(f'Bencode: неожиданный конец данных в позиции {pos}.')
    ch = data[pos:pos + 1]
    if ch == b'i':
        end = data.find(b'e', pos)
        if end < 0:
            raise BencodeError(f'Bencode: незавершённое целое в позиции {pos}.')
        raw = data[pos + 1:end]
        if not re.fullmatch(rb'-?[0-9]+', raw):
            raise BencodeError(f'Bencode: неверное целое {raw!r} в позиции {pos}.')
        return int(raw), end + 1
    if ch == b'l':
        items: list[Any] = []
        p = pos + 1
        while True:
            if p >= len(data):
                raise BencodeError(f'Bencode: незавершённый список в позиции {pos}.')
            if data[p:p + 1] == b'e':
                return items, p + 1
            item, p = _bdecode_at(data, p, depth + 1)
            items.append(item)
    if ch == b'd':
        result: dict[bytes, Any] = {}
        p = pos + 1
        while True:
            if p >= len(data):
                raise BencodeError(f'Bencode: незавершённый словарь в позиции {pos}.')
            if data[p:p + 1] == b'e':
                return result, p + 1
            key, p = _bdecode_at(data, p, depth + 1)
            if not isinstance(key, bytes):
                raise BencodeError(f'Bencode: ключ словаря должен быть bytes, '
                                   f'получено {type(key).__name__} в позиции {p}.')
            if key in result:
                raise BencodeError(f'Bencode: дублирующийся ключ {key!r}.')
            value, p = _bdecode_at(data, p, depth + 1)
            result[key] = value
    if ch.isdigit():
        colon = data.find(b':', pos)
        if colon < 0:
            raise BencodeError(f'Bencode: незавершённая длина строки в позиции {pos}.')
        raw = data[pos:colon]
        if not re.fullmatch(rb'0|[1-9][0-9]*', raw):
            raise BencodeError(f'Bencode: неверная длина строки {raw!r}.')
        length = int(raw)
        end = colon + 1 + length
        if end > len(data):
            raise BencodeError(
                f'Bencode: длина {length} превышает данные '
                f'({len(data) - colon - 1} байт доступно).')
        return data[colon + 1:end], end
    raise BencodeError(f'Bencode: неожиданный байт {ch!r} в позиции {pos} '
                       f'(контекст: {data[max(0, pos-8):pos+8]!r}).')


def bdecode_metainfo(data: bytes) -> tuple[dict[bytes, Any], bytes]:
    """Разобрать .torrent; вернуть (metainfo, сырые байты info для SHA1)."""
    if len(data) > MAX_BENCODE_SIZE:
        raise BencodeError(f'Bencode: размер {len(data)} превышает 64 МиБ.')
    if data[:1] != b'd':
        raise BencodeError(f'Bencode: метаинфо должно быть словарём, '
                           f'получен первый байт {data[:1]!r}.')
    metainfo: dict[bytes, Any] = {}
    pos = 1
    info_start = info_end = None
    while True:
        if pos >= len(data):
            raise BencodeError('Bencode: незавершённый словарь метаинфо.')
        if data[pos:pos + 1] == b'e':
            pos += 1
            break
        key, pos = _bdecode_at(data, pos, 1)
        if not isinstance(key, bytes):
            raise BencodeError('Bencode: ключ словаря должен быть bytes.')
        if key in metainfo:
            raise BencodeError(f'Bencode: дублирующийся ключ {key!r} в метаинфо.')
        value_start = pos
        value, pos = _bdecode_at(data, pos, 1)
        metainfo[key] = value
        if key == b'info':
            info_start, info_end = value_start, pos
    if pos != len(data):
        raise BencodeError(f'Bencode: лишние байты после метаинфо '
                           f'(позиция {pos}, всего {len(data)}).')
    if info_start is None or info_end is None:
        raise BencodeError('Bencode: отсутствует info.')
    return metainfo, data[info_start:info_end]


def _is_pad_name(name: str) -> bool:
    """Эвристика по имени файла: pad file (BEP 47 / BitComet)."""
    if name == '.pad':
        return True
    if name.startswith('_____padding_file_') and 'BitComet' in name:
        return True
    return False


def torrent_meta(metainfo: dict[bytes, Any],
                 encoding: str | None = None,
                 skip_invalid_paths: bool = False,
                 ) -> tuple[dict[str, dict[str, Any]], int, bytes]:
    """Разобрать метаинфо: (files_map, piece_length, pieces_bytes)."""
    info = metainfo.get(b'info')
    if not isinstance(info, dict):
        raise ValueError('Info торрента должно быть словарём.')

    if encoding is None:
        declared = metainfo.get(b'encoding', b'utf-8')
        try:
            encoding = declared.decode('ascii').strip()
        except UnicodeDecodeError:
            encoding = 'utf-8'
        if not encoding:
            encoding = 'utf-8'

    piece_length = info.get(b'piece length')
    pieces = info.get(b'pieces')
    if type(piece_length) is not int or piece_length < 1:
        raise ValueError('Некорректный info.piece length.')
    if not isinstance(pieces, bytes) or len(pieces) % 20 != 0:
        raise ValueError('Некорректный info.pieces (не кратен 20).')

    def component(value: str) -> str:
        if not isinstance(value, str):
            return '_'
        if '\x00' in value:
            value = value.replace('\x00', '_')
        while value.startswith('./'):
            value = value[2:]
        parts = value.replace('\\', '/').split('/')
        safe_parts: list[str] = []
        for p in parts:
            if p == '..' or p in ('', '.'):
                safe_parts.append('_')
            else:
                safe_parts.append(p)
        if not safe_parts:
            return '_'
        return '_'.join(safe_parts)

    def decode_name(mapping: dict, key_bytes: bytes) -> str:
        utf8 = mapping.get(key_bytes + b'.utf-8')
        if utf8 is not None:
            return utf8.decode('utf-8')
        return mapping[key_bytes].decode(encoding)

    files: dict[str, dict[str, Any]] = {}
    directories: dict[str, tuple[str, ...]] = {}
    seen_lower_paths: set[str] = set()
    case_insensitive = (os.name == 'nt')

    def add(parts: list[str], size: int, multi_file: bool,
            is_pad: bool = False) -> bool:
        try:
            if not parts or type(size) is not int or not 0 <= size <= 2**63 - 1:
                raise ValueError(f'Невалидный размер {size} или пустые части.')
            normalized = [component(part) for part in parts]
        except ValueError:
            if skip_invalid_paths and size == 0:
                return False
            raise
        path = '/' + '/'.join(normalized)
        metadata = {'size': size, 'parts': normalized, 'is_pad': is_pad}
        if multi_file:
            for end in range(1, len(parts)):
                directory = '/' + '/'.join(normalized[:end])
                original = tuple(parts[:end])
                if directories.setdefault(directory, original) != original:
                    raise ValueError(
                        f'Коллизия нормализации директории {directory!r}.')

        lower_path = path.lower()
        need_dedup = path in files or (case_insensitive and lower_path in seen_lower_paths)
        if need_dedup:
            suffix = 1
            base, ext = (path.rsplit('.', 1) + [''])[:2] if '.' in path else (path, '')
            while True:
                new_path = f'{base}_dup{suffix}.{ext}' if ext else f'{base}_dup{suffix}'
                new_lower = new_path.lower()
                if new_path in files:
                    suffix += 1
                    continue
                if case_insensitive and new_lower in seen_lower_paths:
                    suffix += 1
                    continue
                path = new_path
                lower_path = new_lower
                break

        files[path] = metadata
        if case_insensitive:
            seen_lower_paths.add(lower_path)
        return True

    root = decode_name(info, b'name')
    if b'files' in info:
        entries = info[b'files']
        if not isinstance(entries, list):
            raise ValueError('Список файлов торрента должен быть массивом.')
        for idx, entry in enumerate(entries):
            if not isinstance(entry, dict):
                raise ValueError(f'Файл #{idx} должен быть словарём.')
            size = entry.get(b'length')
            utf8 = entry.get(b'path.utf-8')
            try:
                if utf8 is not None:
                    file_parts = [part.decode('utf-8') for part in utf8]
                else:
                    raw_parts = entry[b'path']
                    file_parts = [part.decode(encoding) for part in raw_parts]
            except UnicodeDecodeError:
                if skip_invalid_paths and size == 0:
                    continue
                raise
            attr = entry.get(b'attr', b'')
            is_pad_attr = isinstance(attr, bytes) and b'p' in attr
            is_pad_path = any(p == '.pad' for p in file_parts)
            is_pad_bitcomet = bool(file_parts) and _is_pad_name(file_parts[-1])
            is_pad = is_pad_attr or is_pad_path or is_pad_bitcomet
            add([root] + file_parts, size, True, is_pad)
    elif b'length' in info:
        add([root], info[b'length'], False, False)
    else:
        raise ValueError('Поддерживаются только v1/hybrid раскладки.')
    if not files:
        raise ValueError('В метаинфо нет файлов.')
    if directories.keys() & files.keys():
        raise ValueError('Конфликт файла и директории.')
    return files, piece_length, pieces


def extract_file_tree(metainfo: dict) -> dict[tuple[bytes, ...], bytes]:
    """Извлечь v2 Merkle roots из file tree (BEP 52)."""
    info = metainfo.get(b'info')
    if not isinstance(info, dict):
        return {}
    tree = info.get(b'file tree')
    if not isinstance(tree, dict):
        return {}

    result: dict[tuple[bytes, ...], bytes] = {}

    def walk(node: Any, path: list[bytes]) -> None:
        if not isinstance(node, dict):
            return
        for key, value in node.items():
            if not isinstance(key, bytes) or not isinstance(value, dict):
                continue
            if key == b'':
                root = value.get(b'pieces root')
                if isinstance(root, bytes) and len(root) == 32:
                    result[tuple(path)] = root
            else:
                walk(value, path + [key])

    walk(tree, [])
    return result


# --- HTTP через urllib (для API, редко и с прокси) ----------------------

def socks_handlers(proxy: dict[str, Any]) -> list[urllib.request.BaseHandler]:
    """Handler'ы для SOCKS-прокси (PySocks) с управлением DNS.

    SOCKS4A/SOCKS5H — remote DNS (по определению).
    SOCKS4 — local DNS (тип не умеет hostname).
    SOCKS5 — по опции proxy['remote_dns'] (default true).
    """
    kind = proxy['kind']
    if kind not in ('SOCKS4', 'SOCKS4A', 'SOCKS5', 'SOCKS5H'):
        raise ValueError('Прокси должен быть HTTP, SOCKS4/4A или SOCKS5/5H.')
    try:
        import socks
    except ImportError as exc:
        raise ValueError('Для SOCKS-прокси нужен PySocks: python -m pip install PySocks') from exc

    remote_dns_opt = bool(proxy.get('remote_dns', True))
    if kind in ('SOCKS4A', 'SOCKS5H'):
        use_remote_dns = True
    elif kind == 'SOCKS4':
        use_remote_dns = False
    else:
        use_remote_dns = remote_dns_opt

    def connect(host: str, port: int, timeout: float):
        return socks.create_connection(
            (host, port), timeout=timeout,
            proxy_addr=proxy['host'], proxy_port=proxy['port'],
            proxy_type=(socks.SOCKS4 if kind.startswith('SOCKS4')
                        else socks.SOCKS5),
            proxy_rdns=use_remote_dns,
            proxy_username=proxy['username'] or None,
            proxy_password=proxy['password'] or None,
        )

    class HTTPConnection(http.client.HTTPConnection):
        def connect(self):
            self.sock = connect(self.host, self.port, self.timeout)

    class HTTPSConnection(http.client.HTTPSConnection):
        def connect(self):
            self.sock = self._context.wrap_socket(
                connect(self.host, self.port, self.timeout),
                server_hostname=self.host,
            )

    class HTTPHandler(urllib.request.HTTPHandler):
        def http_open(self, req):
            return self.do_open(HTTPConnection, req)

    class HTTPSHandler(urllib.request.HTTPSHandler):
        def https_open(self, req):
            return self.do_open(HTTPSConnection, req)

    return [urllib.request.ProxyHandler({}), HTTPHandler(), HTTPSHandler()]


class Http:
    """HTTP-клиент для API отчётов (urllib, с прокси и ретраями)."""

    def __init__(self, base_url: str, timeout: float = 30, username: str = '',
                 password: str = '', proxy: dict[str, Any] | None = None,
                 retries: int = 0, retry_backoff: tuple[float, ...] = (1.0, 3.0, 10.0)):
        self.base_url, self.timeout = base_url, timeout
        self.retries = retries
        self.retry_backoff = retry_backoff
        self.headers = {'User-Agent': 'hashd/1.7.2'}
        if username or password:
            token = base64.b64encode(f'{username}:{password}'.encode()).decode('ascii')
            self.headers['Authorization'] = 'Basic ' + token
        self.cookies = http.cookiejar.CookieJar()
        handlers: list[Any] = [urllib.request.ProxyHandler({})]
        if proxy:
            kind = proxy['kind']
            if kind == 'HTTP':
                auth = ''
                if proxy['username']:
                    auth = (urllib.parse.quote(proxy['username'], safe='') + ':'
                            + urllib.parse.quote(proxy['password'], safe='') + '@')
                hostname = proxy['host']
                if ':' in hostname and not hostname.startswith('['):
                    hostname = '[' + hostname + ']'
                url = f'http://{auth}{hostname}:{proxy["port"]}'
                handlers = [urllib.request.ProxyHandler({'http': url, 'https': url})]
                log.info('HTTP-прокси %s:%d; DNS: локальный '
                         '(HTTP-прокси не умеет remote DNS).',
                         proxy['host'], proxy['port'])
            else:
                handlers = socks_handlers(proxy)
                remote_opt = bool(proxy.get('remote_dns', True))
                if kind in ('SOCKS4A', 'SOCKS5H'):
                    dns_desc = 'через прокси (SOCKS4A/SOCKS5H)'
                    if not remote_opt:
                        log.warning('[proxy] remote_dns=false игнорируется для '
                                    'type=%s (по определению типа).', kind)
                elif kind == 'SOCKS4':
                    dns_desc = 'локальный (SOCKS4 не поддерживает hostname)'
                else:
                    dns_desc = 'через прокси' if remote_opt else 'локальный'
                log.info('%s-прокси %s:%d; DNS: %s.',
                         kind, proxy['host'], proxy['port'], dns_desc)
        self.opener = urllib.request.build_opener(
            *handlers, NoRedirect(), urllib.request.HTTPCookieProcessor(self.cookies),
        )

    def request(self, method: str, path: str = '', *, data: Any = None,
                form: dict[str, Any] | None = None, query: dict[str, Any] | None = None,
                headers: dict[str, str] | None = None) -> tuple[int, bytes, Any]:
        url = urllib.parse.urljoin(self.base_url, path) if path else self.base_url
        if query:
            url += ('&' if '?' in url else '?') + urllib.parse.urlencode(query)
        request_headers = {**self.headers, **(headers or {})}
        body = None
        if form is not None:
            body = urllib.parse.urlencode(form).encode()
            request_headers['Content-Type'] = 'application/x-www-form-urlencoded'
        elif data is not None:
            body = json.dumps(data, ensure_ascii=False).encode('utf-8')
            request_headers['Content-Type'] = 'application/json'
        request = urllib.request.Request(url, body, request_headers, method=method)

        last_error = ''
        for attempt in range(self.retries + 1):
            try:
                try:
                    response = self.opener.open(request, timeout=self.timeout)
                except urllib.error.HTTPError as exc:
                    code = exc.code
                    if code in (429, 500, 502, 503, 504) and attempt < self.retries:
                        retry_after = ''
                        try:
                            retry_after = exc.headers.get('Retry-After', '') or ''
                        except AttributeError:
                            pass
                        try:
                            delay = (float(retry_after) if retry_after
                                     else self.retry_backoff[min(attempt, len(self.retry_backoff) - 1)])
                        except (ValueError, TypeError):
                            delay = self.retry_backoff[min(attempt, len(self.retry_backoff) - 1)]
                        log.debug('%s %s: HTTP %d, повтор через %.1fс',
                                  method, url, code, delay)
                        time.sleep(delay)
                        last_error = f'HTTP {code}'
                        continue
                    response = exc
                with response:
                    raw = response.read(MAX_RESPONSE + 1)
                    if len(raw) > MAX_RESPONSE:
                        raise RequestError(f'Ответ {url} превышает 128 МиБ.')
                    return response.code, raw, response.headers
            except urllib.error.URLError as exc:
                reason = getattr(exc, 'reason', exc)
                last_error = f'URLError: {reason}'
                if attempt < self.retries:
                    delay = self.retry_backoff[min(attempt, len(self.retry_backoff) - 1)]
                    log.debug('%s %s: %s, повтор через %.1fс', method, url, reason, delay)
                    time.sleep(delay)
                    continue
                raise RequestError(f'Сетевая ошибка ({method} {url}): {reason}') from None
            except TimeoutError:
                last_error = f'таймаут {self.timeout:.0f}с'
                if attempt < self.retries:
                    delay = self.retry_backoff[min(attempt, len(self.retry_backoff) - 1)]
                    log.debug('%s %s: таймаут, повтор через %.1fс', method, url, delay)
                    time.sleep(delay)
                    continue
                raise RequestError(f'Таймаут соединения ({method} {url}, '
                                   f'{self.timeout:.0f}с)') from None
            except (OSError, http.client.HTTPException) as exc:
                last_error = f'{type(exc).__name__}: {exc}'
                if attempt < self.retries:
                    delay = self.retry_backoff[min(attempt, len(self.retry_backoff) - 1)]
                    log.debug('%s %s: %s, повтор через %.1fс',
                              method, url, type(exc).__name__, delay)
                    time.sleep(delay)
                    continue
                raise RequestError(f'Сетевая ошибка ({method} {url}): '
                                   f'{type(exc).__name__}: {exc}') from None
        raise RequestError(f'Исчерпаны попытки ({method} {url}): {last_error}')

    def json(self, method: str, path: str = '', *, expected: int = 200, **options) -> Any:
        code, raw, _ = self.request(method, path, **options)
        if code != expected:
            snippet = ''
            try:
                snippet = raw[:200].decode('utf-8', errors='replace')
            except Exception:
                snippet = repr(raw[:200])
            raise RequestError(f'HTTP {code} от {path or "клиента"}: {snippet}')
        try:
            return json.loads(raw)
        except (ValueError, UnicodeError):
            raise RequestError(f'Неверный JSON от {path or "клиента"}: '
                               f'{raw[:200]!r}') from None


# --- HTTP через http.client с keep-alive (для qBittorrent) --------------

_STALE_EXC = (
    http.client.RemoteDisconnected,
    ConnectionResetError,
    ConnectionAbortedError,
    ConnectionRefusedError,
    BrokenPipeError,
)


class KeepAliveHttp:
    """HTTP-клиент с пулом keep-alive соединений (http.client).

    urllib.request не переиспользует TCP → TIME_WAIT 120с на Windows →
    WinError 10048 при высокой нагрузке. http.client + пул это решают.

    Cookie (SID qBittorrent) храним и передаём вручную.
    """

    def __init__(self, base_url: str, timeout: float = 30,
                 username: str = '', password: str = '',
                 max_pool_size: int = 16, max_idle_seconds: float = 20.0):
        parsed = urllib.parse.urlsplit(base_url)
        if parsed.scheme not in ('http', 'https') or not parsed.hostname:
            raise ValueError(f'Неверный URL: {base_url}')
        self.scheme = parsed.scheme
        self.host = parsed.hostname
        self.port = parsed.port or (443 if parsed.scheme == 'https' else 80)
        self.base_path = parsed.path or '/'
        self.timeout = timeout
        self.max_pool_size = max_pool_size
        self.max_idle_seconds = max_idle_seconds
        self.headers = {'User-Agent': 'hashd/1.7.2', 'Connection': 'keep-alive'}
        if username or password:
            token = base64.b64encode(f'{username}:{password}'.encode()).decode('ascii')
            self.headers['Authorization'] = 'Basic ' + token
        self.cookies: dict[str, str] = {}
        self._pool: list[tuple[Any, float]] = []
        self._lock = threading.Lock()

    def _new_connection(self):
        if self.scheme == 'https':
            conn = http.client.HTTPSConnection(self.host, self.port,
                                               timeout=self.timeout)
        else:
            conn = http.client.HTTPConnection(self.host, self.port,
                                              timeout=self.timeout)
        conn.connect()
        try:
            sock = getattr(conn, 'sock', None)
            if sock is not None:
                sock.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
                sock.setsockopt(socket.SOL_SOCKET, socket.SO_KEEPALIVE, 1)
        except OSError:
            pass
        return conn

    def _acquire(self, force_new: bool = False):
        if not force_new:
            with self._lock:
                now = time.monotonic()
                while self._pool:
                    conn, last_used = self._pool.pop()
                    if now - last_used < self.max_idle_seconds:
                        return conn
                    try:
                        conn.close()
                    except OSError:
                        pass
        return self._new_connection()

    def _release(self, conn, reusable: bool) -> None:
        if reusable:
            with self._lock:
                if len(self._pool) < self.max_pool_size:
                    self._pool.append((conn, time.monotonic()))
                    return
        try:
            conn.close()
        except OSError:
            pass

    def close(self) -> None:
        with self._lock:
            pool = self._pool
            self._pool = []
        for conn, _ in pool:
            try:
                conn.close()
            except OSError:
                pass

    def request(self, method: str, path: str = '', *, data: Any = None,
                form: dict[str, Any] | None = None, query: dict[str, Any] | None = None,
                headers: dict[str, str] | None = None) -> tuple[int, bytes, dict]:
        full_path = self.base_path.rstrip('/') + '/' + path.lstrip('/')
        if query:
            full_path += '?' + urllib.parse.urlencode(query)

        hdrs = {**self.headers, **(headers or {})}
        if self.cookies:
            hdrs['Cookie'] = '; '.join(f'{k}={v}' for k, v in self.cookies.items())

        body = None
        if form is not None:
            body = urllib.parse.urlencode(form).encode()
            hdrs['Content-Type'] = 'application/x-www-form-urlencoded'
        elif data is not None:
            body = json.dumps(data, ensure_ascii=False).encode('utf-8')
            hdrs['Content-Type'] = 'application/json'

        last_exc: Exception | None = None
        for attempt in range(2):
            conn = None
            reusable = False
            try:
                conn = self._acquire(force_new=(attempt > 0))
                conn.request(method, full_path, body, hdrs)
                response = conn.getresponse()
                raw = response.read(MAX_RESPONSE + 1)
                if len(raw) > MAX_RESPONSE:
                    raise RequestError(f'Ответ {full_path} превышает 128 МиБ.')

                for name, value in response.getheaders():
                    if name.lower() == 'set-cookie':
                        first = value.split(';', 1)[0].strip()
                        if '=' in first:
                            cname, cval = first.split('=', 1)
                            self.cookies[cname.strip()] = cval.strip()

                connection_header = (response.getheader('Connection') or '').lower()
                reusable = connection_header != 'close' and response.status < 500
                return response.status, raw, dict(response.getheaders())
            except _STALE_EXC as exc:
                last_exc = exc
                if attempt == 0:
                    log.debug('KeepAliveHttp: %s %s — stale (%s), retry',
                              method, full_path, type(exc).__name__)
                    continue
                raise RequestError(
                    f'Сетевая ошибка ({method} {full_path}): '
                    f'{type(exc).__name__}: {exc}') from None
            except RequestError:
                raise
            except (OSError, http.client.HTTPException) as exc:
                raise RequestError(
                    f'Сетевая ошибка ({method} {full_path}): '
                    f'{type(exc).__name__}: {exc}') from None
            finally:
                if conn is not None:
                    self._release(conn, reusable)
        raise RequestError(f'Сетевая ошибка ({method} {full_path}): {last_exc}')

    def json(self, method: str, path: str = '', *, expected: int = 200, **options) -> Any:
        code, raw, _ = self.request(method, path, **options)
        if code != expected:
            snippet = ''
            try:
                snippet = raw[:200].decode('utf-8', errors='replace')
            except Exception:
                snippet = repr(raw[:200])
            raise RequestError(f'HTTP {code} от {path or "клиента"}: {snippet}')
        try:
            return json.loads(raw)
        except (ValueError, UnicodeError):
            raise RequestError(f'Неверный JSON от {path or "клиента"}: '
                               f'{raw[:200]!r}') from None


# --- RateLimiter --------------------------------------------------------

class RateLimiter:
    """Ограничитель запросов: не более N запросов в секунду."""

    def __init__(self, requests_per_second: float):
        self.interval = 1.0 / requests_per_second if requests_per_second > 0 else 0.0
        self.next_slot = 0.0
        self.lock = threading.Lock()

    def wait(self) -> None:
        if self.interval <= 0:
            return
        with self.lock:
            now = time.monotonic()
            slot = max(self.next_slot, now)
            self.next_slot = slot + self.interval
        delay = slot - time.monotonic()
        if delay > 0:
            time.sleep(delay)


# --- Клиент qBittorrent -------------------------------------------------

@dataclass
class Torrent:
    info_hash: str
    client_hash: str
    client_id: int
    name: str
    save_path: str
    progress: float = 1.0
    tags: str = ''
    state: str = ''
    pieces_have: int | None = None
    pieces_num: int | None = None

    @property
    def complete(self) -> bool:
        if self.progress < PROGRESS_COMPLETE:
            return False
        have, total = self.pieces_have, self.pieces_num
        return not (isinstance(have, int) and isinstance(total, int)
                    and total > 0 and have < total)


# Состояния qBittorrent.
# Проверка, перенос, загрузка с диска при старте клиента: ждём, ничего
# не делаем и ничего не удаляем, пока раздача не вернётся в обычное.
WAIT_STATES = frozenset({
    'checkingUP', 'checkingDL', 'checkingResumeData', 'queuedForChecking',
    'moving', 'allocating', 'unknown', 'metaDL', 'forcedMetaDL'})
# Ошибка / файлы не найдены.
ERROR_STATES = frozenset({'error', 'missingFiles'})
# Раздача качает (для счёта 5 дней перекачки без движения).
RUNNING_DL_STATES = frozenset({'downloading', 'stalledDL', 'forcedDL'})
# Остановлена (qBittorrent 4.x — paused*, 5.x — stopped*).
STOPPED_PREFIXES = ('paused', 'stopped')


def torrent_from_row(row: dict, client_id: int) -> Torrent | None:
    """Строка torrents/info → Torrent (любое состояние). None — нет
    корректного v1 info_hash."""
    value = row.get('infohash_v1') or row.get('hash') or ''
    if not isinstance(value, str) or not INFO_HASH.fullmatch(value):
        return None
    try:
        progress = float(row.get('progress', 0.0))
    except (TypeError, ValueError):
        progress = 0.0
    have, total = row.get('pieces_have'), row.get('pieces_num')
    return Torrent(
        info_hash=value.upper(),
        client_hash=row.get('hash') or value,
        client_id=client_id,
        name=row.get('name') or '',
        save_path=row.get('save_path') or '',
        progress=progress,
        tags=row.get('tags') or '',
        state=str(row.get('state') or ''),
        pieces_have=have if isinstance(have, int) else None,
        pieces_num=total if isinstance(total, int) else None,
    )


def is_workable(t: Torrent, include_incomplete: bool = False) -> bool:
    """Раздачу можно разбирать, планировать и хэшировать: не в ошибке,
    не проверяется и не переносится; полная (или include_incomplete)."""
    if t.state in ERROR_STATES or t.state in WAIT_STATES:
        return False
    return include_incomplete or t.complete


class TorrentClient:
    """Адаптер qBittorrent 5+: чтение, метки, recheck."""

    def __init__(self, config: 'ClientConfig',
                 requests_per_second: float = 1000.0,
                 retry_backoff: tuple[float, ...] = (1.0, 3.0, 10.0),
                 max_pool_size: int = 16):
        self.config = config
        self.http = KeepAliveHttp(config.base_url + 'api/v2/',
                                  config.timeout,
                                  config.username, config.password,
                                  max_pool_size=max_pool_size)
        self._login_lock = threading.RLock()
        self._rate = RateLimiter(requests_per_second)
        self._logged_in = False
        # WebAPI версия и выбранные эндпоинты pause/resume:
        #   None → ещё не определяли (или детекция упала)
        #   True → stop/start (qBittorrent 5.x, WebAPI >= 2.11.0)
        #   False → pause/resume (qBittorrent 4.x, WebAPI < 2.11.0)
        self._webapi_version: tuple[int, int, int] | None = None
        self._use_new_endpoints: bool | None = None
        del retry_backoff

    def login(self) -> None:
        with self._login_lock:
            code, raw, _ = self.http.request('POST', 'auth/login', form={
                'username': self.config.username, 'password': self.config.password,
            })
            if code not in (200, 204) or raw.strip().lower() == b'fails.':
                raise RequestError(f'qBittorrent [{self.config.label}]: '
                                   f'не удалось войти (HTTP {code}).')
            self._logged_in = True

    def close(self) -> None:
        self.http.close()

    def detect_webapi_version(self) -> None:
        """Определить версию WebAPI qBittorrent (один раз при первом вызове).

        Публичный метод — вызывается из _discover при старте, чтобы
        в логе сразу было видно, какие эндпоинты будут использованы
        (pause/resume или stop/start). Не бросает исключений: при
        ошибке просто пишет warning, работа продолжается на дефолте
        (pause/resume + fallback на 404).
        """
        self._detect_webapi_version()

    def _detect_webapi_version(self) -> None:
        if self._use_new_endpoints is not None or self._webapi_version is not None:
            return
        try:
            self._rate.wait()
            code, raw, _ = self._request_with_login('GET', 'app/webapiVersion')
        except RequestError as exc:
            log.warning('[%s] не удалось определить WebAPI версию: %s; '
                        'использую pause/resume (fallback на 404)',
                        self.config.label, exc)
            return
        if code != 200:
            log.warning('[%s] GET app/webapiVersion → HTTP %d; '
                        'использую pause/resume (fallback на 404)',
                        self.config.label, code)
            return
        text = raw.decode('ascii', errors='replace').strip()
        m = re.match(r'v?(\d+)\.(\d+)\.(\d+)', text)
        if not m:
            log.warning('[%s] WebAPI версия: неверный формат %r; '
                        'использую pause/resume (fallback на 404)',
                        self.config.label, text[:50])
            return
        version = (int(m.group(1)), int(m.group(2)), int(m.group(3)))
        self._webapi_version = version
        # qBittorrent 5.0+ = WebAPI 2.11.0+: stop/start (pause/resume removed)
        # qBittorrent 4.x  = WebAPI 2.0-2.10: pause/resume
        self._use_new_endpoints = version >= (2, 11, 0)
        if not self._use_new_endpoints:
            # Для старых версий принудительно ставим rate = 1 запрос/сек,
            # иначе клиент падает. Опция client_requests_per_second
            # игнорируется.
            if self._rate.interval != 1.0:
                log.warning('[%s] qBittorrent WebAPI %d.%d.%d < 2.11.0: '
                            'принудительно client_requests_per_second=1 '
                            '(старые версии падают при более высоком rate)',
                            self.config.label, *version)
            self._rate = RateLimiter(1.0)
        log.info('[%s] qBittorrent WebAPI %d.%d.%d → эндпоинты %s',
                 self.config.label, *version,
                 'stop/start (5.x+)' if self._use_new_endpoints
                 else 'pause/resume (4.x)')

    def _choose_endpoints(self) -> bool:
        """True = stop/start, False = pause/resume."""
        if self._use_new_endpoints is None:
            self._detect_webapi_version()
        return bool(self._use_new_endpoints)

    def _request_with_login(self, method: str, path: str, **options) -> tuple[int, bytes, Any]:
        if not self._logged_in:
            self.login()
        for attempt in range(2):
            code, raw, headers = self.http.request(method, path, **options)
            if code in (401, 403) and attempt == 0:
                with self._login_lock:
                    self.login()
                continue
            return code, raw, headers
        return code, raw, headers

    def _raise_http(self, op: str, path: str, code: int, raw: bytes) -> None:
        snippet = ''
        try:
            snippet = raw[:200].decode('utf-8', errors='replace')
        except Exception:
            snippet = repr(raw[:200])
        raise RequestError(f'qBittorrent [{self.config.label}]: '
                           f'{op} HTTP {code} от {path}: {snippet}')

    def _get_json(self, path: str, **options) -> Any:
        self._rate.wait()
        log.debug('[%s] GET %s %s', self.config.id, path, options.get('query', {}))
        code, raw, _ = self._request_with_login('GET', path, **options)
        if code != 200:
            self._raise_http('GET', path, code, raw)
        try:
            return json.loads(raw)
        except (ValueError, UnicodeError):
            raise RequestError(f'qBittorrent [{self.config.label}]: '
                               f'неверный JSON от {path}: {raw[:200]!r}') from None

    def all_torrents(self) -> list[Torrent]:
        """Все торренты клиента в любом состоянии (только чтение)."""
        rows = self._get_json('torrents/info')
        if not isinstance(rows, list):
            raise RequestError(f'qBittorrent [{self.config.label}]: '
                               f'torrents/info вернул не список.')
        result: list[Torrent] = []
        for row in rows:
            if not isinstance(row, dict):
                continue
            t = torrent_from_row(row, self.config.id)
            if t is not None:
                result.append(t)
        return result

    def torrents(self, include_incomplete: bool = False) -> Iterator[Torrent]:
        """Торренты, с которыми можно работать (см. is_workable)."""
        for t in self.all_torrents():
            if is_workable(t, include_incomplete):
                yield t

    def torrents_raw(self, hashes: list[str] | None = None) -> list[dict]:
        """Сырые записи torrents/info без фильтрации."""
        query: dict[str, str] | None = None
        if hashes:
            query = {'hashes': '|'.join(hashes)}
        self._rate.wait()
        log.debug('[%s] GET torrents/info (raw) hashes=%s',
                  self.config.id,
                  ','.join(h[:8] for h in hashes) if hashes else '<all>')
        rows = self._get_json('torrents/info', query=query)
        return rows if isinstance(rows, list) else []

    def recheck(self, hashes: list[str]) -> None:
        """POST /api/v2/torrents/recheck. Idempotent."""
        if not hashes:
            return
        self._rate.wait()
        log.debug('[%s] POST torrents/recheck hashes=%s',
                  self.config.id, ','.join(h[:8] for h in hashes))
        code, raw, _ = self._request_with_login(
            'POST', 'torrents/recheck',
            form={'hashes': '|'.join(hashes)},
        )
        if code not in (200, 204):
            self._raise_http('recheck', 'torrents/recheck', code, raw)

    def resume(self, hashes: list[str]) -> None:
        """Возобновить торренты. Idempotent.

        qBittorrent 4.x: POST /torrents/resume
        qBittorrent 5.x: POST /torrents/start  (resume удалён в 5.0)
        """
        self._control_torrents(hashes, action='resume')

    def pause(self, hashes: list[str]) -> None:
        """Остановить торренты. Idempotent.

        qBittorrent 4.x: POST /torrents/pause
        qBittorrent 5.x: POST /torrents/stop   (pause удалён в 5.0)
        """
        self._control_torrents(hashes, action='pause')

    def _control_torrents(self, hashes: list[str], action: str) -> None:
        """Общий путь для pause/resume с выбором эндпоинта по версии WebAPI.

        На 404 — fallback на противоположный эндпоинт (на случай, если
        version detection упал/соврал: форк qB, обратный прокси и т.п.)
        и кешируем результат, чтобы больше не пробовать несуществующий.
        """
        if not hashes:
            return

        def _path(use_new: bool) -> str:
            if action == 'pause':
                return 'torrents/stop' if use_new else 'torrents/pause'
            return 'torrents/start' if use_new else 'torrents/resume'

        use_new = self._choose_endpoints()
        form = {'hashes': '|'.join(hashes)}
        tried_alt = False

        while True:
            path = _path(use_new)
            self._rate.wait()
            log.debug('[%s] POST %s hashes=%s',
                      self.config.id, path, ','.join(h[:8] for h in hashes))
            code, raw, _ = self._request_with_login(
                'POST', path, form=form)
            if code in (200, 204):
                if self._use_new_endpoints != use_new:
                    version = ('.'.join(map(str, self._webapi_version))
                               if self._webapi_version else '?')
                    log.warning('[%s] qBittorrent: работает %s, не %s '
                                '(WebAPI %s) — кеширую выбор',
                                self.config.label,
                                'stop/start' if use_new else 'pause/resume',
                                'pause/resume' if use_new else 'stop/start',
                                version)
                    self._use_new_endpoints = use_new
                return
            if code == 404 and not tried_alt:
                log.debug('[%s] %s → 404, пробую %s',
                          self.config.label, path, _path(not use_new))
                use_new = not use_new
                tried_alt = True
                continue
            self._raise_http(action, path, code, raw)

    def preferences(self) -> dict:
        """GET /api/v2/app/preferences. Возвращает полный словарь настроек."""
        self._rate.wait()
        log.debug('[%s] GET app/preferences', self.config.id)
        return self._get_json('app/preferences')

    def set_preferences(self, **fields) -> None:
        """POST /api/v2/app/setPreferences. Partial update: qBittorrent
        обновляет только переданные ключи. Нужны права (bypass auth)."""
        if not fields:
            return
        self._rate.wait()
        payload = json.dumps(fields, ensure_ascii=False)
        log.debug('[%s] POST app/setPreferences %s', self.config.id, payload)
        code, raw, _ = self._request_with_login(
            'POST', 'app/setPreferences',
            form={'json': payload},
        )
        if code not in (200, 204):
            self._raise_http('setPreferences', 'app/setPreferences', code, raw)

    def files(self, torrent: Torrent) -> dict[str, tuple[int, bool]]:
        rows = self._get_json('torrents/files', query={'hash': torrent.client_hash})
        result: dict[str, tuple[int, bool]] = {}
        for row in rows:
            name = row.get('name')
            if not isinstance(name, str) or not name:
                raise RequestError('qBittorrent вернул пустое имя файла.')
            try:
                size = int(row['size'])
            except (KeyError, TypeError, ValueError):
                raise RequestError('qBittorrent вернул неверный размер файла.') from None
            if name in result and result[name][0] != size:
                raise RequestError('qBittorrent вернул дублирующиеся имена '
                                   'файлов с разными размерами.')
            progress_raw = row.get('progress')
            is_seed = row.get('is_seed')
            if progress_raw is not None:
                try:
                    complete = float(progress_raw) >= 1.0
                except (TypeError, ValueError):
                    raise RequestError('qBittorrent вернул неверный progress.') from None
            elif is_seed is not None:
                complete = bool(is_seed)
            else:
                raise RequestError('qBittorrent не сообщил о завершённости файла.')
            if name in result:
                # Одно имя и один размер дважды (бывает в старых торрентах):
                # это один и тот же файл на диске.
                complete = complete and result[name][1]
            result[name] = (size, complete)
        return result

    def wanted_files(self, torrent: Torrent) -> dict[str, tuple[int, float]]:
        """Файлы раздачи: имя (от save_path) → (размер, скачано 0..1).
        Пропущенные (priority 0) не входят."""
        rows = self._get_json('torrents/files', query={'hash': torrent.client_hash})
        result: dict[str, int] = {}
        for row in rows:
            name = row.get('name')
            try:
                size = int(row['size'])
                priority = int(row.get('priority', 1))
                progress = float(row.get('progress', 0.0))
            except (KeyError, TypeError, ValueError):
                raise RequestError('qBittorrent вернул неверный размер файла.') from None
            if not isinstance(name, str) or not name:
                raise RequestError('qBittorrent вернул пустое имя файла.')
            if priority != 0:
                result[name] = (size, progress)
        return result

    def torrent_bytes(self, torrent: Torrent) -> bytes:
        self._rate.wait()
        log.debug('[%s] GET torrents/export hash=%s',
                  self.config.id, torrent.client_hash[:12])
        code, raw, _ = self._request_with_login(
            'GET', 'torrents/export', query={'hash': torrent.client_hash})
        if code != 200:
            self._raise_http('export', 'torrents/export', code, raw)
        if not raw:
            raise RequestError('qBittorrent export: пустой ответ.')
        return raw

    def add_tags(self, torrent: Torrent, tags: list[str]) -> None:
        if not tags:
            return
        self._rate.wait()
        code, raw, _ = self._request_with_login(
            'POST', 'torrents/addTags',
            form={'hashes': torrent.client_hash, 'tags': ','.join(tags)},
        )
        if code not in (200, 204):
            self._raise_http('addTags', 'torrents/addTags', code, raw)

    def remove_tags(self, torrent: Torrent, tags: list[str]) -> None:
        if not tags:
            return
        self._rate.wait()
        code, raw, _ = self._request_with_login(
            'POST', 'torrents/removeTags',
            form={'hashes': torrent.client_hash, 'tags': ','.join(tags)},
        )
        if code not in (200, 204):
            self._raise_http('removeTags', 'torrents/removeTags', code, raw)

    def tag_hashes(self, hashes: list[str], tags: list[str],
                   add: bool) -> None:
        """addTags / removeTags сразу для многих торрентов."""
        if not hashes or not tags:
            return
        self._rate.wait()
        path = 'torrents/addTags' if add else 'torrents/removeTags'
        code, raw, _ = self._request_with_login(
            'POST', path,
            form={'hashes': '|'.join(hashes), 'tags': ','.join(tags)})
        if code not in (200, 204):
            self._raise_http('addTags' if add else 'removeTags', path,
                             code, raw)

    def tag_list(self) -> list[str]:
        """Список меток клиента (torrents/tags), с метками без раздач."""
        self._rate.wait()
        rows = self._get_json('torrents/tags')
        if not isinstance(rows, list):
            raise RequestError(f'qBittorrent [{self.config.label}]: '
                               f'torrents/tags вернул не список.')
        return [str(x) for x in rows if isinstance(x, str)]

    def delete_tags(self, tags: list[str]) -> None:
        """Удалить имена меток из списка меток клиента (только пустые —
        вызывающий проверяет, что ни у одного торрента их нет)."""
        if not tags:
            return
        self._rate.wait()
        code, raw, _ = self._request_with_login(
            'POST', 'torrents/deleteTags', form={'tags': ','.join(tags)})
        if code not in (200, 204):
            self._raise_http('deleteTags', 'torrents/deleteTags', code, raw)

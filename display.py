"""Live-дисплей и вспомогательные форматтеры."""
from __future__ import annotations

from collections import deque
from dataclasses import dataclass
import threading
import time

try:
    from rich.live import Live
    from rich.text import Text
except ImportError:
    Live = Text = None  # type: ignore[assignment]


def format_bytes(value: float) -> str:
    for unit in ('Б', 'КБ', 'МБ', 'ГБ', 'ТБ'):
        if value < 1024 or unit == 'ТБ':
            return f'{value:.1f} {unit}'
        value /= 1024
    return f'{value:.1f} ТБ'


def format_duration(seconds: float) -> str:
    if seconds < 0 or seconds != seconds:
        return '—'
    if seconds < 60:
        return f'{int(seconds)}с'
    if seconds < 3600:
        return f'{int(seconds / 60)}м {int(seconds % 60)}с'
    return f'{int(seconds / 3600)}ч {int((seconds % 3600) / 60)}м'


def format_eta(seconds: float) -> str:
    if seconds < 0 or seconds != seconds:
        return '—'
    s = int(seconds + 0.5)
    if s < 120:
        return f'{s}с'
    if s < 3600:
        return f'{s // 60}м {s % 60}с'
    return f'{s // 3600}ч {(s % 3600) // 60}м'


def format_clock(seconds: float) -> str:
    """Обратный отсчёт: 42:15 или 1:02:15."""
    s = max(0, int(seconds + 0.999))
    h, rest = divmod(s, 3600)
    m, sec = divmod(rest, 60)
    return f'{h}:{m:02d}:{sec:02d}' if h else f'{m}:{sec:02d}'


def format_span(seconds: float) -> str:
    """Длительность словами: 45 с, 3 мин 10 с, 1 ч 12 мин, 2 д 16 ч."""
    s = max(0, int(seconds))
    if s < 60:
        return f'{s} с'
    if s < 3600:
        return f'{s // 60} мин {s % 60} с' if s % 60 else f'{s // 60} мин'
    if s < 86400:
        return f'{s // 3600} ч {(s % 3600) // 60} мин'
    return f'{s // 86400} д {(s % 86400) // 3600} ч'


def format_count(n: int) -> str:
    return f'{n:,}'.replace(',', ' ')


def truncate(text: str, n: int) -> str:
    if n <= 0 or not text:
        return ''
    return text if len(text) <= n else text[:n - 1] + '…'


def _bar(pct: float, width: int) -> 'Text':
    """Готовая шкала с клампингом: pct вне [0,1] не ломает ширину."""
    if pct < 0:
        pct = 0.0
    elif pct > 1:
        pct = 1.0
    filled = max(0, min(int(pct * width), width))
    return (Text('█' * filled, style='green')
            + Text('░' * (width - filled), style='dim green'))


@dataclass
class DeviceProgress:
    device: str
    files_done: int = 0
    files_total: int = 0
    files_error: int = 0
    bytes_done: int = 0
    bytes_total: int = 0
    current_file: str = ''
    speed_mb_s: float = 0.0
    last_speed_time: float = 0.0
    last_speed_bytes: int = 0


@dataclass
class ClientProgress:
    client_id: int
    comment: str
    phase: str = ''
    done: int = 0
    total: int = 0


class HashLive:
    """Live-дисплей: клиенты, диски, сводка, recheck, ошибки."""

    def __init__(self, console):
        self.console = console
        self._lock = threading.Lock()
        self._devices: dict[str, DeviceProgress] = {}
        self._clients: dict[int, ClientProgress] = {}
        self._header = 'Подготовка…'
        self._queue_files = 0
        self._hashed = 0
        self._uploaded = 0
        self._pending_upload = 0
        self._upload_threshold = 0
        self._broken_torrents = 0
        self._redl_active = 0
        self._redl_stall = 0.0
        self._recheck_pending = 0
        self._upload_busy = False
        self._upload_waiting_network = False
        self._api_wait = ''
        self._errors: deque[str] = deque(maxlen=4)
        self._loading_active = False
        self._loading_step = ''
        self._loading_done = 0
        self._loading_total = 0
        # Recheck
        self._recheck_shown = False
        self._recheck_active = 0
        self._recheck_total = 0
        self._recheck_queued = 0
        self._recheck_ok = 0
        self._recheck_fail = 0
        # Общий прогресс хэширования (для блока «Итог»)
        self._hash_total_files = 0
        self._hash_total_bytes = 0
        # Обнаружение: клиенты прочитаны / все, торренты / в прошлый раз
        self._disc_active = False
        self._disc_done = 0
        self._disc_total = 0
        self._disc_seen = 0
        self._disc_goal = 0
        # Общий прогресс планирования (для блока «План»)
        self._plan_total = 0
        self._plan_done = 0
        self._plan_start_ts = 0.0
        # Шаг с известным числом элементов: полоса + ETA.
        self._step: tuple[str, int, int, float, str] | None = None
        # Ожидание: обратный отсчёт до момента (time.monotonic()).
        self._wait: tuple[str, float, float, str] | None = None
        self._wait_note = ''

    def register_device(self, device: str) -> DeviceProgress:
        with self._lock:
            prog = self._devices.get(device)
            if prog is None:
                prog = DeviceProgress(device=device)
                self._devices[device] = prog
            return prog

    def clear_devices(self) -> None:
        with self._lock:
            self._devices.clear()

    def register_client(self, client_id: int, comment: str,
                        phase: str, total: int) -> None:
        with self._lock:
            self._clients[client_id] = ClientProgress(
                client_id=client_id, comment=comment, phase=phase,
                done=0, total=total,
            )

    def clear_clients(self) -> None:
        with self._lock:
            self._clients.clear()

    def client_done(self, client_id: int) -> None:
        with self._lock:
            cp = self._clients.get(client_id)
            if cp is not None:
                cp.done += 1

    def set_header(self, text: str) -> None:
        with self._lock:
            self._header = text

    def add_error(self, text: str) -> None:
        with self._lock:
            self._errors.append(text)

    def set_loading(self, step: str, done: int, total: int) -> None:
        with self._lock:
            self._loading_active = True
            self._loading_step = step
            self._loading_done = done
            self._loading_total = total

    def clear_loading(self) -> None:
        with self._lock:
            self._loading_active = False

    def set_recheck(self, *, active: int, total: int, queued: int,
                    ok: int, fail: int) -> None:
        with self._lock:
            self._recheck_shown = True
            self._recheck_active = active
            self._recheck_total = total
            self._recheck_queued = queued
            self._recheck_ok = ok
            self._recheck_fail = fail

    def set_discover(self, done: int, total: int, seen: int,
                     goal: int) -> None:
        with self._lock:
            self._disc_active = True
            self._disc_done = done
            self._disc_total = total
            self._disc_seen = seen
            self._disc_goal = goal

    def clear_discover(self) -> None:
        with self._lock:
            self._disc_active = False

    def set_step(self, title: str, done: int, total: int, start_ts: float,
                 unit: str = '') -> None:
        with self._lock:
            self._step = (title, done, total, start_ts, unit)

    def clear_step(self) -> None:
        with self._lock:
            self._step = None

    def set_wait(self, title: str, until: float, span: float,
                 at_clock: str = '', note: str = '') -> None:
        """Обратный отсчёт до until (time.monotonic()); span — полная
        длина ожидания (для полосы); at_clock — «в 23:19»."""
        with self._lock:
            self._wait = (title, until, span, at_clock)
            self._wait_note = note

    def set_wait_note(self, note: str) -> None:
        with self._lock:
            self._wait_note = note

    def clear_wait(self) -> None:
        with self._lock:
            self._wait = None
            self._wait_note = ''

    def set_hash_total(self, files: int, bytes_: int) -> None:
        """Размер всей очереди хэширования (все диски).

        Используется для отрисовки общего прогресс-бара и ETA
        над per-device строками. 0 — скрыть полосу (фаза ещё не начата
        или уже завершена).
        """
        with self._lock:
            self._hash_total_files = files
            self._hash_total_bytes = bytes_

    def mark_device_done(self, device: str) -> None:
        """Устройство завершило работу — обнуляем скорость.

        Иначе sum(speed_mb_s) по всем устройствам завышает aggregate-
        скорость (у завершённых устройств EMA остаётся на последнем
        значении), и ETA занижается.
        """
        with self._lock:
            prog = self._devices.get(device)
            if prog is not None:
                prog.speed_mb_s = 0.0

    def set_plan_total(self, total: int) -> None:
        """Размер очереди планирования (все клиенты).

        Используется для отрисовки общего прогресс-бара и ETA
        над per-client строками. 0 — скрыть полосу.
        """
        with self._lock:
            self._plan_total = total
            self._plan_done = 0
            self._plan_start_ts = time.monotonic()

    def plan_done(self) -> None:
        """Один торрент спланирован. Инкрементирует общий счётчик
        планирования (агрегированный по всем клиентам)."""
        with self._lock:
            self._plan_done += 1

    def clear_plan(self) -> None:
        """Завершить фазу планирования — скрыть общий прогресс-бар."""
        with self._lock:
            self._plan_total = 0
            self._plan_done = 0
            self._plan_start_ts = 0.0

    def set_overall(self, *, hashed: int, uploaded: int, queue_files: int,
                    pending_upload: int, upload_threshold: int,
                    broken_torrents: int,
                    redl_active: int = 0,
                    redl_stall: float = 0.0,
                    recheck_pending: int = 0,
                    upload_busy: bool = False,
                    upload_waiting_network: bool = False,
                    api_wait: str = '') -> None:
        with self._lock:
            self._hashed = hashed
            self._uploaded = uploaded
            self._queue_files = queue_files
            self._pending_upload = pending_upload
            self._upload_threshold = upload_threshold
            self._broken_torrents = broken_torrents
            self._redl_active = redl_active
            self._redl_stall = redl_stall
            self._recheck_pending = recheck_pending
            self._upload_busy = upload_busy
            self._upload_waiting_network = upload_waiting_network
            self._api_wait = api_wait

    def __rich_console__(self, console, options):
        with self._lock:
            header = self._header
            loading_active = self._loading_active
            loading_step = self._loading_step
            loading_done = self._loading_done
            loading_total = self._loading_total
            devices = [(d, self._devices[d]) for d in sorted(self._devices)]
            clients = [self._clients[cid] for cid in sorted(self._clients)]
            q_files = self._queue_files
            hashed = self._hashed
            uploaded = self._uploaded
            pending = self._pending_upload
            threshold = self._upload_threshold
            broken = self._broken_torrents
            redl_active = self._redl_active
            redl_stall = self._redl_stall
            recheck_pending = self._recheck_pending
            upload_busy = self._upload_busy
            waiting_network = self._upload_waiting_network
            api_wait = self._api_wait
            errors = list(self._errors)
            recheck_shown = self._recheck_shown
            recheck_active = self._recheck_active
            recheck_total = self._recheck_total
            recheck_queued = self._recheck_queued
            recheck_ok = self._recheck_ok
            recheck_fail = self._recheck_fail
            hash_total_files = self._hash_total_files
            hash_total_bytes = self._hash_total_bytes
            plan_total = self._plan_total
            plan_done = self._plan_done
            plan_start_ts = self._plan_start_ts
            disc = ((self._disc_done, self._disc_total, self._disc_seen,
                     self._disc_goal) if self._disc_active else None)
            step = self._step
            wait = self._wait
            wait_note = self._wait_note

        yield Text(header, style='bold')

        if step is not None:
            yield Text()
            yield self._render_step(*step)
        if wait is not None:
            yield Text()
            yield self._render_wait(*wait)
            if wait_note:
                yield Text(f'  {wait_note}', style='dim')

        if disc is not None:
            yield Text()
            yield from self._render_discover(*disc)

        if loading_active:
            yield Text()
            yield self._render_loading(loading_done, loading_total, loading_step)
            return

        # Общая полоса прогресса: хэширование или планирование.
        # Фазы взаимоисключающие (_phase_hash не стартует, пока _plan
        # не очистил свои поля через clear_plan).
        if hash_total_bytes > 0 and devices:
            yield Text()
            yield self._render_overall(devices, hash_total_files,
                                       hash_total_bytes)
        elif plan_total > 0 and clients:
            yield Text()
            yield self._render_plan_overall(plan_done, plan_total,
                                            plan_start_ts)

        if clients:
            yield Text()
            for cp in clients:
                yield self._render_client(cp)
        if devices:
            yield Text()
            for _, prog in devices:
                yield self._render_device(prog)
        yield Text()
        parts = [f'В очереди: {q_files} файлов',
                 f'Хэшировано {hashed}, отправлено в Keepers API {uploaded}']
        if pending == 0:
            parts.append('Ждут отправки: 0')
        elif upload_busy:
            if waiting_network:
                parts.append(f'{api_wait or "Keepers API не отвечает"} '
                             f'({pending})')
            else:
                parts.append(f'Отправка идёт ({pending})')
        else:
            parts.append(f'Ждут отправки: {pending} / {threshold}')
        if broken:
            parts.append(f'Broken: {broken}')
        if redl_active:
            parts.append(f'Перекачка: {redl_active}, без движения '
                         f'{format_span(redl_stall)} из 5 д')
        # Клиент-чек: постоянный счётчик (status='recheck') + детали
        # активной фазы, если она идёт в этом проходе.
        if recheck_pending:
            if recheck_shown and (recheck_active or recheck_queued
                                  or recheck_ok or recheck_fail):
                parts.append(
                    f'Клиент-чек: {recheck_pending} '
                    f'({recheck_active}/{recheck_total} дисков, '
                    f'{recheck_queued} в очереди, '
                    f'OK={recheck_ok}, FAIL={recheck_fail})')
            else:
                parts.append(f'Клиент-чек: {recheck_pending}')
        yield Text.from_markup('  |  '.join(parts))
        if errors:
            for err in errors:
                yield Text(f'  ⚠ {err}', style='red')

    @staticmethod
    def _render_step(title: str, done: int, total: int, start_ts: float,
                     unit: str) -> Text:
        """Шаг с известным числом элементов: полоса, сколько, ETA."""
        pct = done / max(1, total)
        elapsed = max(0.0, time.monotonic() - start_ts)
        if elapsed > 1.0 and 0 < done < total:
            eta = f'ETA {format_eta((total - done) * elapsed / done)}'
        elif done >= total:
            eta = ''
        else:
            eta = 'ETA —'
        count = f'{format_count(done)}/{format_count(total)}'
        if unit:
            count += f' {unit}'
        return Text.assemble(
            Text(f'{title}  ', style='bold cyan'),
            _bar(pct, 22),
            Text(f' {pct*100:5.1f}% ', style='bold'),
            Text(f'{count}  ', style='dim'),
            Text(eta, style='yellow'),
        )

    @staticmethod
    def _render_wait(title: str, until: float, span: float,
                     at_clock: str) -> Text:
        """Ожидание: «Следующий проход через 42:15 [████░░] в 23:19»."""
        left = max(0.0, until - time.monotonic())
        pct = 1.0 - left / span if span > 0 else 1.0
        parts = [Text(f'{title} {format_clock(left)} ', style='bold'),
                 _bar(pct, 22)]
        if at_clock:
            parts.append(Text(f' в {at_clock}', style='dim'))
        return Text.assemble(*parts)

    @staticmethod
    def _render_loading(done: int, total: int, step: str) -> Text:
        pct = done / max(1, total)
        width = 22
        steps_info = f'{done}/{total} шагов'
        return Text.assemble(
            Text('База  ', style='bold cyan'),
            _bar(pct, width),
            Text(f' {steps_info:<18}'),
            Text(f'{pct*100:5.1f}% ', style='bold'),
            Text(step, style='italic'),
        )

    @staticmethod
    def _render_discover(done: int, total: int, seen: int, goal: int):
        """Обнаружение: клиенты прочитаны из всех; торренты — из числа
        в прошлый раз (в первый запуск неизвестно — только клиенты)."""
        width = 22
        pct = done / max(1, total)
        yield Text.assemble(
            Text(f'{"Клиенты":<9}', style='bold cyan'),
            _bar(pct, width),
            Text(f' {f"{done}/{total}":<22}'),
            Text(f'{pct*100:5.1f}%', style='bold'),
        )
        if goal > 0:
            goal = max(goal, seen)
            pct = seen / goal
            yield Text.assemble(
                Text(f'{"Торренты":<9}', style='bold cyan'),
                _bar(pct, width),
                Text(f' {f"{seen:,}/{goal:,}".replace(",", " "):<22}'),
                Text(f'{pct*100:5.1f}%', style='bold'),
            )

    @staticmethod
    def _render_overall(devices: list, total_files: int,
                        total_bytes: int) -> Text:
        """Общий прогресс-бар хэширования + aggregate-скорость + ETA.

        ``devices`` — список (device_name, DeviceProgress), включая
        завершённые (их speed_mb_s = 0 после mark_device_done, поэтому
        в aggregate-скорости они не учитываются, но done_bytes считаются).
        """
        done_bytes = sum(p.bytes_done for _, p in devices)
        agg_speed = sum(p.speed_mb_s for _, p in devices)
        pct = (done_bytes / total_bytes) if total_bytes > 0 else 0.0
        if pct > 1.0:
            pct = 1.0

        if agg_speed > 0 and done_bytes < total_bytes:
            remaining_mb = (total_bytes - done_bytes) / (1024 * 1024)
            eta_str = format_eta(remaining_mb / agg_speed)
        else:
            eta_str = '—'

        width = 22
        speed_str = f'{agg_speed:6.1f} МБ/с'
        bytes_str = f'{format_bytes(done_bytes)}/{format_bytes(total_bytes)}'
        return Text.assemble(
            Text(f'{"Всего:":>4} ', style='bold yellow'),
            _bar(pct, width),
            Text(f' {pct*100:5.1f}% ', style='bold'),
            Text(f'{bytes_str:<20} ', style='dim'),
            Text(f'{speed_str} ', style='cyan'),
            Text(f'ETA {eta_str}', style='yellow'),
        )

    @staticmethod
    def _render_plan_overall(done: int, total: int,
                             start_ts: float) -> Text:
        """Общий прогресс-бар планирования + rate + ETA.

        ``start_ts`` — time.monotonic() в момент set_plan_total. Прошло
        время считается в момент рендера (а не в момент set_plan_total),
        поэтому ETA плавно уменьшается даже когда новых plan_done нет.
        """
        pct = done / max(1, total)
        width = 22
        torrents_str = f'{done}/{total} торрентов'
        elapsed = (max(0.0, time.monotonic() - start_ts)
                   if start_ts > 0 else 0.0)
        if elapsed > 0.5 and 0 < done < total:
            rate = done / elapsed  # торрентов в секунду
            eta_str = format_eta((total - done) / rate)
            rate_str = f'{rate:6.1f} тор/с'
        else:
            eta_str = '—'
            rate_str = f'{"—":>6} тор/с'
        return Text.assemble(
            Text(f'{"Всего:":>4} ', style='bold yellow'),
            _bar(pct, width),
            Text(f' {pct*100:5.1f}% ', style='bold'),
            Text(f'{torrents_str:<20} ', style='dim'),
            Text(f'{rate_str} ', style='cyan'),
            Text(f'ETA {eta_str}', style='yellow'),
        )

    @staticmethod
    def _render_client(cp: ClientProgress) -> Text:
        pct = cp.done / max(1, cp.total)
        width = 20
        return Text.assemble(
            Text(f'{truncate(cp.comment, 22):<22} ', style='bold cyan'),
            Text(f'{(cp.phase or ""):<18} '),
            _bar(pct, width),
            Text(f' {cp.done:>5}/{cp.total:<5} {pct*100:5.1f}%'),
        )

    @staticmethod
    def _render_device(prog: DeviceProgress) -> Text:
        pct = prog.files_done / max(1, prog.files_total)
        width = 22
        # Обе ветки — одинаковой ширины (11 символов), чтобы колонки
        # в выводе не разъезжались.
        speed = (f'{prog.speed_mb_s:6.1f} МБ/с' if prog.speed_mb_s > 0
                 else f'{"—":>6} МБ/с')
        files_info = f'{prog.files_done}/{prog.files_total} файлов'
        err_info = f' [red]{prog.files_error} ош.[/]' if prog.files_error else ''
        bytes_info = (f'{format_bytes(prog.bytes_done)}/{format_bytes(prog.bytes_total)}'
                      if prog.bytes_total else format_bytes(prog.bytes_done))
        current = (prog.current_file or '')[-55:]
        return Text.assemble(
            Text(f'{prog.device:>4} ', style='bold cyan'),
            _bar(pct, width),
            Text(f' {files_info:<18}'),
            Text(f'{pct*100:5.1f}% ', style='bold'),
            Text.from_markup(err_info),
            Text(f'{speed} ', style='cyan'),
            Text(f'{bytes_info:<18} ', style='dim'),
            Text(current, style='italic'),
        )

# hashd

Демон для хранителей. Берёт раздачи из клиентов qBittorrent, которые указаны в WebTLO, проверяет файлы по
кускам торрента, считает SHA256 каждого файла и отправляет их в Keepers API. Битые и пропавшие файлы находит сам:
отправляет раздачу на перепроверку и, если нужно, на перекачку, и отмечает её меткой в qBittorrent.

## Что умеет

- Клиенты, прокси и ключ Keepers API — из config.ini WebTLO
- Проверка по кускам и SHA256 каждого файла · Отправка в Keepers API
- Перепроверка и перекачка битых раздач (По настройке)
- Метки в qBittorrent: `!broken!` · `Recheck` · `Recheck + Redownload` · `Redownloaded` · `Verified`
- Мастер настройки при первом запуске · `--setup` — заново
- Потоки чтения по дискам: `[disks]` — `single`, `raid` или число
- Работает постоянно: новый проход раз в час (`rescan_minutes`)

## Требования

Windows или Linux · Python 3.10 или новее · `rich` · WebTLO 4.x · qBittorrent 4.x / 5.x ·
`PySocks` (Только для SOCKS-прокси в WebTLO) · `tzdata` (Только для часового пояса по имени)

## Установка

1. Положить `hashd.py` в папку data WebTLO, рядом с `config.ini`.
2. Установить `rich`:
   ```powershell
   python -m pip install rich
   ```
3. Запустить в терминале — откроется мастер настройки; `settings.ini` записывается на последнем шаге:
   ```powershell
   python hashd.py
   ```
4. Изменить настройки потом: `python hashd.py --setup` или вручную в `settings.ini`.

## Логи (Папка `hashd-state`)

| Файл | Что в нём |
|---|---|
| `hashd.log` | Всё, что происходит: запуск и версия, проходы, перепроверки, перекачки, причина остановки |
| `errors.log` | Только настоящие ошибки: Keepers API, база, сбои |
| `broken.log` | История каждой проблемной раздачи — строка на каждое изменение |
| `waiting.log` | Отчёт после каждого прохода: все проблемные раздачи сейчас — стадия, с какого времени, попытки, причина |
| `alien.log` | Раздачи не с rutracker |

Пустой лог — значит, ничего не случилось.

## Если экран консоли мигает (Windows)

Консоль не в режиме VT: библиотека rich тогда стирает живой блок и пишет его заново. В Windows Terminal этого нет.

1. Проверить (`True` — режим VT выключен):
   ```powershell
   python -c "import rich.console as c; print(c.Console().legacy_windows)"
   ```
2. Включить VT (Вернуть — значение 0):
   ```powershell
   Set-ItemProperty -Path HKCU:\Console -Name VirtualTerminalLevel -Type DWord -Value 1
   ```
3. Открыть новое окно PowerShell.

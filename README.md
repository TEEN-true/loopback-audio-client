# Loopback audio client

Клиент для **Windows**: захват звука с системного вывода (loopback / Stereo Mix / Voicemeeter и т.п.), остановка по **VAD** (тишина после речи) или по **горячей клавише**, отправка **WAV** на HTTP-сервер и воспроизведение ответа (WAV).

## Возможности

- Запись **моно**, **16 kHz** (или 8/32/48 kHz — совместимо с `webrtcvad`), **16-bit PCM** в WAV перед отправкой.
- Глобальные горячие клавиши: **старт** / **стоп** сегмента и опционально **следующий сегмент** после диалоговой реплики (секция `RECORDING`).
- Очередь заданий: одна активная цепочка «запись → POST → воспроизведение».
- Иконка в **системном трее** (опционально отключить `--no-tray`).
- Лог в файл и опционально в консоль; ретраи HTTP при сетевых ошибках.

## Требования

| Компонент | Описание |
|-----------|----------|
| **ОС** | Windows 10 / 11 (x64) |
| **Python** | Рекомендуется **3.10+** (3.9 часто работает при наличии готовых колёс) |
| **Сеть** | Доступ к серверу по URL из конфига |
| **Звук** | Виртуальный вход захвата вывода: **Stereo Mix**, **WASAPI loopback** (если виден в системе), **Voicemeeter** и др. — см. раздел «Захват звука» |
| **Сборка C++** | Только если `pip` **не находит wheel** для `webrtcvad`: [Build Tools for Visual Studio](https://visualstudio.microsoft.com/visual-cpp-build-tools/) с рабочей нагрузкой «Разработка классических приложений на C++» |

## Установка

1. Клонируйте или скопируйте каталог `loopback_client`.

2. Создайте виртуальное окружение и установите зависимости:

   ```powershell
   cd loopback_client
   python -m venv .venv
   .\.venv\Scripts\Activate.ps1
   python -m pip install --upgrade pip
   pip install -r requirements.txt
   ```

3. Если установка **`webrtcvad`** падает с ошибкой компиляции:

   - Установите **Visual Studio Build Tools** (см. таблицу выше) и повторите `pip install webrtcvad`, **или**
   - Используйте Python версии, для которой на [PyPI](https://pypi.org/project/webrtcvad/#files) есть готовый **wheel** под вашу платформу.

4. Конфигурация по умолчанию (шаблон):

   ```powershell
   copy config.default.yaml config.yaml
   ```

   Отредактируйте `config.yaml` под свой ПК (сервер, устройство захвата, горячие клавиши).

## Настройка (`config.yaml` и `.env`)

Переменные окружения (файл `.env` в каталоге клиента, опционально) **перекрывают** значения из YAML с теми же именами (в верхнем регистре).

### Сервер

| Параметр | Описание |
|----------|----------|
| `SERVER_URL` | URL эндпоинта, например `http://IP:8000/process_audio` |
| `SERVER_PROCESSING_TIMEOUT_SEC` | Таймаут одного HTTP POST (сек), ожидание ответа сервера |
| `SERVER_UPLOAD_MAX_ATTEMPTS` | Число попыток при **сетевых** сбоях (HTTP ≠ 200 не ретраится) |

### Режим диалога (`RECORDING`)

Если в YAML есть ключ **`RECORDING`** (объект), используются поля ниже. Иначе — устаревшие **`HOTKEY`** и **`STOP_RECORDING_HOTKEY`**.

| Параметр | Описание |
|----------|----------|
| `start_combo` | Начало **первого** сегмента (редкая комбинация, чтобы не срабатывать в чате), напр. `shift+capslock+e` |
| `stop_key` | Принудительный конец записи сегмента (в игре не занят выходом из диалога), напр. `r` |
| `continue_key` | После завершения захвата сегмента — начало **следующего** сегмента одной клавишей, напр. `e`. `null` — отключить (без сессии) |
| `end_session_combo` | Завершение **сессии** диалога: сбрасывает ожидание `continue_key` (одиночные E в игре не ставят запись), пока снова не нажать `start_combo`. При активной записи — ещё и стоп сегмента. Если `continue_key` задан, а поле пропущено, в коде подставляется `shift+r` |

Переменные окружения: `RECORDING_START_COMBO`, `RECORDING_STOP_KEY`, `RECORDING_CONTINUE_KEY`, `RECORDING_END_SESSION_COMBO` (пустая строка сбрасывает значение из YAML; при активном `continue_key` без конца сессии подставится `shift+r`).

### Запись и VAD

| Параметр | Описание |
|----------|----------|
| `HOTKEY` | Только если **нет** секции `RECORDING`: старт записи |
| `STOP_RECORDING_HOTKEY` | Только если **нет** `RECORDING`: стоп записи до VAD |
| `SILENCE_DURATION_SEC` | Длительность тишины после речи для автоостанова |
| `SAMPLE_RATE` | Целевая частота WAV (8 / 16 / 32 / 48 kHz для VAD) |
| `VAD_AGGRESSIVENESS` | 0–3, чем выше — строже детектор речи |
| `MAX_RECORD_SECONDS` | Жёсткий лимит длительности записи |

### Захват звука (`AUDIO` и совместимость)

| Параметр | Описание |
|----------|----------|
| `LOOPBACK_DEVICE` | Индекс устройства **ввода** PortAudio (альтернатива полю ниже; приоритет см. в комментариях `config.default.yaml`) |
| `AUDIO.capture_device` | То же: индекс устройства записи; `null` — авто |
| `AUDIO.block_read_ms` | Размер блока чтения потока (мс) |
| `AUDIO.input_channels` | Каналов с устройства; `null` — авто |
| `AUDIO.prefer_wasapi_only` | При авто-выборе предпочитать хост **Windows WASAPI** |

Список устройств с индексами:

```powershell
python scripts\list_audio_devices.py
```

Если звук игры не попадает в **Stereo Mix** на Realtek, типичное решение — **Voicemeeter** (маршрутизация A1/B1 и виртуальные входы).

### Логирование

| Параметр | Описание |
|----------|----------|
| `LOG_FILE` | Имя файла лога в каталоге клиента |
| `LOG_CONSOLE` | `true` / `false` — дублировать лог в stderr |

Дополнительные переменные окружения для аудио: `AUDIO_CAPTURE_DEVICE`, `AUDIO_BLOCK_READ_MS`, `AUDIO_INPUT_CHANNELS`, `AUDIO_PREFER_WASAPI_ONLY` (см. код `load_config` в `main.py`).

## Запуск

### Обычный режим (консоль + трей)

```powershell
cd loopback_client
.\.venv\Scripts\Activate.ps1
python main.py
```

- **Ctrl+C** — завершение приложения (в т.ч. закрытие трея и остановка `pynput`).
- **Выход** из меню иконки в трее — то же.

### Без иконки в трее

```powershell
python main.py --no-tray
```

### Сохранение каждой записи на диск (`--test-save`, отладка)

В этом режиме каждый захваченный WAV **только сохраняется в каталог**; **HTTP POST на сервер не выполняется**, ответ сервера **не воспроизводится**. Удобно проверять качество захоченного loopback/VAD без сети и без сервера.

```powershell
python main.py --test-save
```

По умолчанию каталог `audio_files`. Другой каталог (`--test-save-dir`):

```powershell
python main.py --test-save --test-save-dir D:\captures
```

После сохранения WAV в консоль (**stdout**) выводится строка с именем файла, длительностью и размером.

**Примечание:** `--save-audio` (следующий раздел) сохраняет копию только после HTTP POST; при `--test-save` отправки нет, поэтому «sent_*.wav» не создаётся.

### Сохранение отправленного на сервер WAV (`--save-audio`)

После завершения HTTP POST (включая все ретраи) копия **того же файла**, что ушёл в `multipart`, сохраняется в каталог **`audio_files`** в фоновом потоке (не блокирует воспроизведение ответа).

```powershell
python main.py --save-audio
```

Другой каталог:

```powershell
python main.py --save-audio --save-audio-dir D:\sent_wavs
```

Имя файла: `sent_YYYYMMDD_HHMMSS_microseconds.wav`. В stdout выводится краткая строка с `http_ok=true/false`.

### Фон без окна консоли

```powershell
.\.venv\Scripts\pythonw.exe main.py
```

Рабочая папка — каталог `loopback_client`. Лог смотрите в `LOG_FILE`.

### Планировщик заданий Windows

- **Программа:** полный путь к `pythonw.exe` из venv.
- **Аргументы:** полный путь к `main.py`.
- **Рабочая папка:** `...\loopback_client`.

## Сервер

Клиент отправляет **multipart/form-data**, поле файла **`file`** (WAV). Ожидается ответ **200** и тело в формате **WAV** для воспроизведения.

Описание API сервера см. в каталоге `../server` и в `server/README.md`.

## Структура каталога

```
loopback_client/
├── main.py
├── config.yaml          # локальная конфигурация (не коммитьте секреты)
├── config.default.yaml  # шаблон
├── audio_capture.py
├── vad_detector.py
├── server_client.py
├── audio_player.py
├── requirements.txt
├── scripts/
│   └── list_audio_devices.py
└── README.md
```

## Устранение неполадок

| Симптом | Что проверить |
|---------|----------------|
| Пустой или тихий WAV | Игра и система выводят на одно устройство; Stereo Mix не заглушён; нет эксклюзивного режима; Voicemeeter-маршрут |
| Нет устройства loopback | `AUDIO.capture_device` или `LOOPBACK_DEVICE` из списка скрипта; `prefer_wasapi_only` |
| Не срабатывает горячая клавиша | Запуск от имени администратора иногда мешает; конфликт с другим ПО |
| Долгий ответ сервера | Увеличить `SERVER_PROCESSING_TIMEOUT_SEC` |

"""
Фоновый клиент Windows: захват loopback → WAV → POST → воспроизведение ответа.

Запуск с консолью (лог в stderr):
  .\\.venv\\Scripts\\python.exe main.py

Тихий фоновый запуск без окна консоли (через pythonw):
  .\\.venv\\Scripts\\pythonw.exe main.py

Планировщик заданий Windows: действие «Программа» — путь к pythonw.exe,
«Аргументы» — полный путь к main.py, «Рабочая папка» — папка loopback_client.
Для отладки смотрите LOG_FILE (по умолчанию loopback_client.log).

Опция --no-tray отключает иконку в трее (приложение всё равно ждёт в фоне).
В режиме с треем выход через Ctrl+C: SIGINT должен закрыть трей и pynput
(обычное KeyboardInterrupt может не доходить, пока поток блокирован в Icon.run на Windows).

Тестовое сохранение захваченного WAV: --test-save — только запись в файл, без HTTP POST и без воспроизведения ответа (папка по умолчанию audio_files).
Режим диалога (RECORDING): start / stop сегмента / continue / end_session (снять сессию, снова только start).
Сохранение отправленного на сервер WAV: --save-audio (папка по умолчанию audio_files, запись в фоне после POST; с --test-save не используется).
При сохранении WAV на диск после записи (--test-save) в stdout выводится имя/длина/размер файла.
"""

from __future__ import annotations

import argparse
import io
import logging
import os
import queue
import signal
import sys
import threading
import wave
from dataclasses import dataclass, replace
from datetime import datetime
from pathlib import Path
from typing import Any, Mapping, Optional

import yaml
from dotenv import load_dotenv

from audio_capture import record_utterance_to_wav_bytes
from audio_player import play_wav_bytes_and_delete
from pynput import keyboard

from server_client import post_wav_with_retries
from vad_detector import RecordingController, UtteranceEndDetector


class DialogRecordingCoordinator:
    """
    Режим с continue_key: «сессия» открывается первым start_combo, затем continue_key + armed.
    end_session_combo сбрасывает сессию — одиночные E/R в игре не ставят запись в очередь.
    """

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._capturing = False
        self._armed = False
        self._session_active = False

    def begin_capture(self) -> None:
        with self._lock:
            self._capturing = True
            self._armed = False

    def end_capture(self) -> None:
        with self._lock:
            self._capturing = False

    def arm_after_segment_if_session(self) -> None:
        with self._lock:
            if self._session_active:
                self._armed = True

    def activate_session(self) -> None:
        with self._lock:
            self._session_active = True

    def end_dialog_session(self, log: logging.Logger) -> None:
        with self._lock:
            had = self._session_active
            self._session_active = False
            self._armed = False
        if had:
            log.info("Сессия записи диалога снята: continue/stop не расширяют очередь до следующего start_combo")

    def is_capturing(self) -> bool:
        with self._lock:
            return self._capturing

    def is_armed(self) -> bool:
        with self._lock:
            return self._armed

    def is_session_active(self) -> bool:
        with self._lock:
            return self._session_active


class RecordingManualStop:
    """Связывает глобальную клавишу остановки с активным RecordingController."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._controller: Optional[RecordingController] = None

    def set_active(self, controller: RecordingController) -> None:
        with self._lock:
            self._controller = controller

    def clear(self) -> None:
        with self._lock:
            self._controller = None

    def stop_if_active(self, log: logging.Logger) -> None:
        with self._lock:
            c = self._controller
        if c is None or c.stop_event.is_set():
            return
        c.stop_event.set()
        log.info("Остановка записи по горячей клавише (ручной стоп)")


def _wav_duration_sec(wav_bytes: bytes) -> float:
    with io.BytesIO(wav_bytes) as bio:
        with wave.open(bio, "rb") as wf:
            fr = wf.getframerate()
            if fr <= 0:
                return 0.0
            return wf.getnframes() / float(fr)


def _format_byte_size(n: int) -> str:
    if n < 1024:
        return f"{n} B"
    if n < 1024 * 1024:
        return f"{n / 1024:.1f} KiB"
    return f"{n / (1024 * 1024):.2f} MiB"


def setup_logging(log_file: str, *, console: bool) -> None:
    root = logging.getLogger()
    root.setLevel(logging.DEBUG if os.environ.get("LOOPBACK_CLIENT_DEBUG") else logging.INFO)
    fmt = logging.Formatter("%(asctime)s [%(levelname)s] %(name)s: %(message)s")
    fh = logging.FileHandler(log_file, encoding="utf-8")
    fh.setFormatter(fmt)
    root.addHandler(fh)
    if console:
        sh = logging.StreamHandler(sys.stderr)
        sh.setFormatter(fmt)
        root.addHandler(sh)


def _normalize_hotkey_for_pynput(spec: str) -> str:
    """Проверить разбор HotKey после маппинга (понятнее, чем падение без лога)."""

    canon = _parse_hotkey(spec)
    try:
        keyboard.HotKey.parse(canon)
    except (ValueError, AttributeError, Exception) as e:
        raise ValueError(f"Некорректная HOTKEY {spec!r} → {canon!r}: {e}") from e
    return canon


def _parse_hotkey(spec: str) -> str:
    parts = spec.lower().strip().replace(" ", "").split("+")
    mapped: list[str] = []
    for p in parts:
        if p in ("ctrl", "control"):
            mapped.append("<ctrl>")
        elif p == "shift":
            mapped.append("<shift>")
        elif p == "alt":
            mapped.append("<alt>")
        elif p == "win" or p == "cmd":
            mapped.append("<cmd>")
        elif p in ("escape", "esc"):
            mapped.append("<esc>")
        elif p in ("capslock", "caps_lock"):
            mapped.append("<caps_lock>")
        elif len(p) == 1:
            mapped.append(p)
        elif p.startswith("f") and p[1:].isdigit():
            mapped.append(f"<{p}>")
        else:
            mapped.append(f"<{p}>")
    return "+".join(mapped)


def _truthy_optional(raw: Any, default: bool = False) -> bool:
    if raw is None:
        return default
    if isinstance(raw, bool):
        return raw
    s = str(raw).strip().lower()
    if s in ("", "none", "null"):
        return default
    if s in ("1", "true", "yes", "on"):
        return True
    if s in ("0", "false", "no", "off"):
        return False
    return default


def load_config(project_dir: Path) -> "AppConfig":
    yaml_path = project_dir / "config.yaml"
    data: Mapping[str, Any] = {}
    if yaml_path.is_file():
        with open(yaml_path, encoding="utf-8") as f:
            raw = yaml.safe_load(f)
            data = raw or {}

    load_dotenv(project_dir / ".env")

    def gv(key: str, default: Any) -> Any:
        env = os.environ.get(key.upper()) or os.environ.get(key)
        if env is not None and env != "":
            return env
        return data.get(key, default)

    audio_yaml = data.get("AUDIO")
    audio_nested = audio_yaml if isinstance(audio_yaml, dict) else {}

    def _capture_device_raw() -> Any:
        for name in ("LOOPBACK_DEVICE", "AUDIO_CAPTURE_DEVICE", "CAPTURE_DEVICE"):
            v = os.environ.get(name)
            if v not in (None, "", "null", "none"):
                return v
        top = data.get("LOOPBACK_DEVICE")
        if top not in (None, "", "null"):
            return top
        return audio_nested.get("capture_device")

    def _parse_optional_int(raw: Any) -> Optional[int]:
        if raw is None:
            return None
        if isinstance(raw, (int, float)) and raw == raw:  # not NaN
            return int(raw)
        s = str(raw).strip().lower()
        if s in ("", "none", "null"):
            return None
        return int(float(s))

    capture_dev_raw = _capture_device_raw()
    loop_dev = _parse_optional_int(capture_dev_raw)

    def _nested_or_env(section_key: str, env_keys: tuple[str, ...], default: Any) -> Any:
        for nk in env_keys:
            env_v = os.environ.get(nk)
            if env_v not in (None, ""):
                return env_v
        if section_key in audio_nested:
            return audio_nested[section_key]
        return default

    block_raw = _nested_or_env("block_read_ms", ("AUDIO_BLOCK_READ_MS",), 20.0)
    if block_raw is None:
        block_raw = 20.0
    capture_block_ms = float(block_raw)

    ch_raw = _nested_or_env("input_channels", ("AUDIO_INPUT_CHANNELS",), None)
    capture_input_channels = _parse_optional_int(ch_raw)

    pref_raw = _nested_or_env("prefer_wasapi_only", ("AUDIO_PREFER_WASAPI_ONLY",), True)
    capture_prefer_wasapi_only = _truthy_optional(pref_raw, default=True)

    server_url = str(gv("SERVER_URL", "http://localhost:8000/process_audio"))

    rec_raw = data.get("RECORDING")
    continue_key_raw: Optional[str] = None
    if isinstance(rec_raw, dict):
        start_combo = str(rec_raw.get("start_combo", "shift+capslock+e"))
        stop_key = str(rec_raw.get("stop_key", "r"))
        ck = rec_raw.get("continue_key", "e")
        continue_key_raw = None if ck is None or str(ck).strip().lower() in ("", "none", "null") else str(ck)
        ev_end = rec_raw.get("end_session_combo", "shift+r")
        end_session_raw = (
            None
            if ev_end is None or str(ev_end).strip().lower() in ("", "none", "null")
            else str(ev_end)
        )
    else:
        start_combo = str(gv("HOTKEY", "shift+e"))
        stop_key = str(gv("STOP_RECORDING_HOTKEY", "escape"))
        continue_key_raw = None
        end_session_raw = None

    if os.environ.get("RECORDING_START_COMBO"):
        start_combo = str(os.environ["RECORDING_START_COMBO"])
    if os.environ.get("RECORDING_STOP_KEY"):
        stop_key = str(os.environ["RECORDING_STOP_KEY"])
    if os.environ.get("RECORDING_CONTINUE_KEY") is not None:
        cev = os.environ.get("RECORDING_CONTINUE_KEY", "")
        continue_key_raw = None if cev.strip() == "" else str(cev)
    if os.environ.get("RECORDING_END_SESSION_COMBO") is not None:
        esv = os.environ.get("RECORDING_END_SESSION_COMBO", "")
        end_session_raw = None if esv.strip() == "" else str(esv)

    start_canon = _normalize_hotkey_for_pynput(start_combo)
    stop_canon = _normalize_hotkey_for_pynput(stop_key)
    continue_canon: Optional[str] = None
    if continue_key_raw:
        continue_canon = _normalize_hotkey_for_pynput(continue_key_raw)

    end_canon: Optional[str] = None
    if end_session_raw:
        end_canon = _normalize_hotkey_for_pynput(end_session_raw)

    if continue_canon is not None and end_canon is None:
        end_canon = _normalize_hotkey_for_pynput("shift+r")

    if start_canon == stop_canon:
        raise SystemExit("Клавиши старта и стопа записи не должны совпадать.")
    if continue_canon is not None:
        if continue_canon == stop_canon or continue_canon == start_canon:
            raise SystemExit("continue_key не должен совпадать со start_combo или stop_key.")
    if end_canon is not None:
        if end_canon in (start_canon, stop_canon):
            raise SystemExit("end_session_combo не должен совпадать со start_combo или stop_key.")
        if continue_canon is not None and end_canon == continue_canon:
            raise SystemExit("end_session_combo не должен совпадать с continue_key.")

    end_session_binding: Optional[str] = end_canon if continue_canon is not None else None

    silence = float(str(gv("SILENCE_DURATION_SEC", "2.0")))
    sample_rate = int(str(gv("SAMPLE_RATE", "16000")))
    vad_mode = int(str(gv("VAD_AGGRESSIVENESS", "2")))
    max_rec = float(str(gv("MAX_RECORD_SECONDS", "120")))

    log_file = str(gv("LOG_FILE", "loopback_client.log"))
    log_console_raw = gv("LOG_CONSOLE", True)
    log_console = str(log_console_raw).lower() in ("1", "true", "yes", "on")

    server_processing_timeout_sec = float(str(gv("SERVER_PROCESSING_TIMEOUT_SEC", "600")))
    server_upload_max_attempts = int(str(gv("SERVER_UPLOAD_MAX_ATTEMPTS", "3")))

    cfg = AppConfig(
        server_url=server_url,
        hotkey_pynput=start_canon,
        stop_recording_hotkey_pynput=stop_canon,
        continue_hotkey_pynput=continue_canon,
        end_session_hotkey_pynput=end_session_binding,
        silence_duration_sec=silence,
        sample_rate=sample_rate,
        vad_aggressiveness=vad_mode,
        max_record_sec=max_rec,
        loopback_device=loop_dev,
        capture_block_ms=capture_block_ms,
        capture_input_channels=capture_input_channels,
        capture_prefer_wasapi_only=capture_prefer_wasapi_only,
        server_processing_timeout_sec=server_processing_timeout_sec,
        server_upload_max_attempts=server_upload_max_attempts,
        log_file=log_file,
        log_console=log_console,
        recordings_save_dir=None,
        sent_audio_save_dir=None,
        skip_server_upload=False,
    )

    sr_ok = cfg.sample_rate in (8000, 16000, 32000, 48000)
    if not sr_ok:
        raise SystemExit(
            f"SAMPLE_RATE={cfg.sample_rate}: webrtcvad совместим с 8000/16000/32000/48000. "
            "Измените SAMPLE_RATE."
        )

    if cfg.capture_block_ms <= 0 or cfg.capture_block_ms > 2000:
        raise SystemExit("AUDIO.block_read_ms / AUDIO_BLOCK_READ_MS должен быть в (0, 2000] мс.")

    if cfg.capture_input_channels is not None and not (1 <= cfg.capture_input_channels <= 32):
        raise SystemExit(
            "AUDIO.input_channels / AUDIO_INPUT_CHANNELS должен быть null или целым в диапазоне 1..32."
        )

    if cfg.server_processing_timeout_sec <= 0:
        raise SystemExit("SERVER_PROCESSING_TIMEOUT_SEC должен быть > 0.")
    if cfg.server_upload_max_attempts < 1:
        raise SystemExit("SERVER_UPLOAD_MAX_ATTEMPTS должен быть >= 1.")

    return cfg


@dataclass(frozen=True)
class AppConfig:
    server_url: str
    hotkey_pynput: str
    stop_recording_hotkey_pynput: str
    continue_hotkey_pynput: Optional[str]
    end_session_hotkey_pynput: Optional[str]
    silence_duration_sec: float
    sample_rate: int
    vad_aggressiveness: int
    max_record_sec: float
    loopback_device: Optional[int]
    capture_block_ms: float
    capture_input_channels: Optional[int]
    capture_prefer_wasapi_only: bool
    server_processing_timeout_sec: float
    server_upload_max_attempts: int
    log_file: str
    log_console: bool
    recordings_save_dir: Optional[Path]
    sent_audio_save_dir: Optional[Path]
    skip_server_upload: bool


def _run_jobs(
    job_q: "queue.Queue[str]",
    *,
    cfg: AppConfig,
    stop_app: threading.Event,
    log: logging.Logger,
    manual_stop: RecordingManualStop,
    dialog_coordinator: DialogRecordingCoordinator,
) -> None:
    while not stop_app.is_set():
        try:
            _ = job_q.get(timeout=0.5)
        except queue.Empty:
            continue

        vad = UtteranceEndDetector(
            cfg.sample_rate,
            silence_sec=cfg.silence_duration_sec,
            vad_aggressiveness=cfg.vad_aggressiveness,
        )
        controller = RecordingController(vad, max_record_sec=cfg.max_record_sec)

        log.info("Старт записи (очередное задание)")
        wav_bytes: Optional[bytes] = None
        dialog_coordinator.begin_capture()
        manual_stop.set_active(controller)
        try:
            wav_bytes = record_utterance_to_wav_bytes(
                sample_rate_target=cfg.sample_rate,
                loopback_device=cfg.loopback_device,
                controller=controller,
                block_read_ms=float(cfg.capture_block_ms),
                capture_input_channels=cfg.capture_input_channels,
                prefer_wasapi_only=cfg.capture_prefer_wasapi_only,
            )
        except Exception:
            log.exception("Ошибка записи loopback/VAD")
        finally:
            manual_stop.clear()
            dialog_coordinator.end_capture()

        if cfg.continue_hotkey_pynput:
            dialog_coordinator.arm_after_segment_if_session()

        if wav_bytes is None:
            continue

        if not wav_bytes or len(wav_bytes) <= 44:
            log.warning("Пустая или слишком короткая запись, отправка отменена")
            continue

        if cfg.recordings_save_dir is not None:
            try:
                cfg.recordings_save_dir.mkdir(parents=True, exist_ok=True)
                name = f"capture_{datetime.now().strftime('%Y%m%d_%H%M%S_%f')}.wav"
                out_path = (cfg.recordings_save_dir / name).resolve()
                out_path.write_bytes(wav_bytes)
                nbytes = len(wav_bytes)
                try:
                    dur = _wav_duration_sec(wav_bytes)
                except (wave.Error, EOFError, OSError, ValueError):
                    dur = 0.0
                    log.warning("Не удалось прочитать длительность WAV для отчёта в консоль")
                human = _format_byte_size(nbytes)
                line = (
                    f"Saved recording: name={out_path.name} | path={out_path} | "
                    f"duration={dur:.2f}s | size={nbytes} bytes ({human})"
                )
                print(line, file=sys.stdout, flush=True)
                log.info(
                    "Сохранена запись: %s | длительность %.2f с | размер %s байт (%s)",
                    out_path,
                    dur,
                    nbytes,
                    human,
                )
            except OSError:
                log.exception("Тест: не удалось сохранить запись в %s", cfg.recordings_save_dir)

        if cfg.skip_server_upload:
            continue

        ok, resp_body, _status, err = post_wav_with_retries(
            cfg.server_url,
            wav_bytes,
            max_attempts=cfg.server_upload_max_attempts,
            timeout_sec=float(cfg.server_processing_timeout_sec),
        )

        if cfg.sent_audio_save_dir is not None:
            save_dir = cfg.sent_audio_save_dir
            payload = wav_bytes

            def _save_sent_in_background() -> None:
                try:
                    save_dir.mkdir(parents=True, exist_ok=True)
                    name = f"sent_{datetime.now().strftime('%Y%m%d_%H%M%S_%f')}.wav"
                    out_path = (save_dir / name).resolve()
                    out_path.write_bytes(payload)
                    nbytes = len(payload)
                    try:
                        dur = _wav_duration_sec(payload)
                    except (wave.Error, EOFError, OSError, ValueError):
                        dur = 0.0
                    human = _format_byte_size(nbytes)
                    log.info(
                        "Сохранён отправленный WAV: %s | %.2f с | %s байт (%s) | HTTP ok=%s",
                        out_path,
                        dur,
                        nbytes,
                        human,
                        ok,
                    )
                    print(
                        f"Saved sent WAV: name={out_path.name} | path={out_path} | "
                        f"duration={dur:.2f}s | size={nbytes} bytes ({human}) | http_ok={ok}",
                        file=sys.stdout,
                        flush=True,
                    )
                except OSError:
                    log.exception("Не удалось сохранить отправленный WAV в %s", save_dir)

            threading.Thread(target=_save_sent_in_background, name="save-sent-wav", daemon=True).start()

        if not ok:
            log.error("Не удалось получить ответ сервера: %s", err)
            continue

        assert resp_body is not None

        log.info("Сохранение ответа и воспроизведение (%s байт)", len(resp_body))
        try:
            play_wav_bytes_and_delete(resp_body)
            log.info("Воспроизведение завершено")
        except Exception:
            log.exception("Ошибка воспроизведения")


def main() -> int:
    project_dir = Path(__file__).resolve().parent

    parser = argparse.ArgumentParser(description="Loopback клиент сервера TTS/STT и т.п.")
    parser.add_argument("--no-tray", action="store_true", help="Не показывать иконку в трее (только фон)")
    parser.add_argument(
        "--test-save",
        action="store_true",
        help="Только сохранять захваченный WAV в каталог (см. --test-save-dir); без POST на сервер и без воспроизведения",
    )
    parser.add_argument(
        "--test-save-dir",
        type=Path,
        default=None,
        metavar="PATH",
        help=r"Каталог для сохранения записей при --test-save (по умолчанию: .\audio_files)",
    )
    parser.add_argument(
        "--save-audio",
        action="store_true",
        help="После HTTP POST сохранять отправленный WAV в каталог (по умолчанию .\\audio_files, в фоне)",
    )
    parser.add_argument(
        "--save-audio-dir",
        type=Path,
        default=None,
        metavar="PATH",
        help=r"Каталог для --save-audio (по умолчанию: .\audio_files)",
    )
    args = parser.parse_args()

    try:
        cfg = load_config(project_dir)
    except SystemExit:
        raise
    except Exception as e:
        print(f"Конфиг: {e}", file=sys.stderr)
        return 1

    if args.test_save:
        save_dir = args.test_save_dir if args.test_save_dir is not None else (project_dir / "audio_files")
        cfg = replace(cfg, recordings_save_dir=save_dir.resolve(), skip_server_upload=True)

    if args.save_audio:
        sent_dir = args.save_audio_dir if args.save_audio_dir is not None else (project_dir / "audio_files")
        cfg = replace(cfg, sent_audio_save_dir=sent_dir.resolve())

    setup_logging(str(project_dir / cfg.log_file), console=cfg.log_console)
    log = logging.getLogger("loopback_client")
    log.info(
        "Конфиг: сервер=%s запись_start=%s запись_stop=%s запись_continue=%s end_session=%s sr=%s тишина=%ss; "
        "сервер HTTP: таймаут=%ss попыток=%s; AUDIO: захват dev=%s block_ms=%s ch=%s только_WASAPI=%s",
        cfg.server_url,
        cfg.hotkey_pynput,
        cfg.stop_recording_hotkey_pynput,
        cfg.continue_hotkey_pynput or "(нет)",
        cfg.end_session_hotkey_pynput or "(нет)",
        cfg.sample_rate,
        cfg.silence_duration_sec,
        cfg.server_processing_timeout_sec,
        cfg.server_upload_max_attempts,
        cfg.loopback_device,
        cfg.capture_block_ms,
        cfg.capture_input_channels,
        cfg.capture_prefer_wasapi_only,
    )
    if cfg.recordings_save_dir is not None:
        log.info(
            "Режим --test-save: WAV в %s; отправка на сервер и воспроизведение ответа отключены",
            cfg.recordings_save_dir,
        )
    if cfg.sent_audio_save_dir is not None:
        log.info("Отправленный WAV будет сохраняться после POST в %s (фон)", cfg.sent_audio_save_dir)

    stop_app = threading.Event()
    job_q: queue.Queue[str] = queue.Queue()
    manual_stop_bridge = RecordingManualStop()
    dialog_coordinator = DialogRecordingCoordinator()

    worker = threading.Thread(
        target=_run_jobs,
        kwargs=dict(
            job_q=job_q,
            cfg=cfg,
            stop_app=stop_app,
            log=log,
            manual_stop=manual_stop_bridge,
            dialog_coordinator=dialog_coordinator,
        ),
        name="pipeline-worker",
        daemon=True,
    )
    worker.start()

    def _try_enqueue_record(reason: str) -> None:
        if dialog_coordinator.is_capturing():
            log.debug("Запись уже идёт — горячая клавиша проигнорирована (%s)", reason)
            return
        if job_q.qsize() > 0:
            log.info("В очереди уже есть задание записи — дождитесь обработки (%s)", reason)
            return
        log.info("Постановка записи в очередь (%s)", reason)
        job_q.put("RECORD")

    def on_start_combo_press() -> None:
        try:
            if cfg.continue_hotkey_pynput and dialog_coordinator.is_session_active():
                log.debug(
                    "Сессия диалога уже активна — повторный start_combo игнорируйте или завершите сессию (%s)",
                    cfg.end_session_hotkey_pynput or "end_session",
                )
                return
            _try_enqueue_record("start_combo")
            if cfg.continue_hotkey_pynput:
                dialog_coordinator.activate_session()
        except Exception:
            log.exception("Ошибка в обработчике start_combo")

    def on_continue_press() -> None:
        try:
            if not cfg.continue_hotkey_pynput:
                return
            if not dialog_coordinator.is_session_active():
                log.debug("continue_key: сессия не активна (завершите диалог или нажмите start_combo)")
                return
            if not dialog_coordinator.is_armed():
                log.debug("Клавиша «следующий сегмент» проигнорирована (сегмент ещё не завершён)")
                return
            _try_enqueue_record("continue_key")
        except Exception:
            log.exception("Ошибка в обработчике continue_key")

    def on_end_session_press() -> None:
        try:
            dialog_coordinator.end_dialog_session(log)
            manual_stop_bridge.stop_if_active(log)
        except Exception:
            log.exception("Ошибка в обработчике end_session_combo")

    def on_stop_hotkey_press() -> None:
        try:
            manual_stop_bridge.stop_if_active(log)
        except Exception:
            log.exception("Ошибка обработки клавиши остановки записи")

    hk_map: dict[str, Any] = {
        cfg.hotkey_pynput: on_start_combo_press,
        cfg.stop_recording_hotkey_pynput: on_stop_hotkey_press,
    }
    if cfg.continue_hotkey_pynput:
        hk_map[cfg.continue_hotkey_pynput] = on_continue_press
    if cfg.end_session_hotkey_pynput:
        hk_map[cfg.end_session_hotkey_pynput] = on_end_session_press

    listener = keyboard.GlobalHotKeys(hk_map)
    listener.start()
    log.info(
        "Готов к работе: старт=%s стоп=%s продолжить=%s конец_сессии=%s (глобально, без фокуса окна)",
        cfg.hotkey_pynput,
        cfg.stop_recording_hotkey_pynput,
        cfg.continue_hotkey_pynput or "(отключено)",
        cfg.end_session_hotkey_pynput or "(нет)",
    )

    # pystray.run() блокирует главный поток: держим ссылку на иконку, чтобы shutdown мог вызвать icon.stop()
    tray_holder: dict[str, Any] = {"icon": None}

    def shutdown() -> None:
        if stop_app.is_set():
            return
        stop_app.set()
        try:
            listener.stop()
        except Exception:
            pass
        ti = tray_holder.get("icon")
        if ti is not None:
            try:
                ti.stop()
            except Exception:
                pass
        log.info("Завершение работы приложения")

    def _on_sigint(_signum: int, _frame: Any) -> None:
        try:
            log.info("Получен SIGINT (Ctrl+C) — останавливаем приложение")
        except Exception:
            print("\nCtrl+C — остановка...", file=sys.stderr, flush=True)
        shutdown()

    try:
        signal.signal(signal.SIGINT, _on_sigint)
        if hasattr(signal, "SIGBREAK"):
            signal.signal(signal.SIGBREAK, _on_sigint)
    except ValueError:
        # Не главный поток или не поддерживается (например, отдельные среды)
        log.warning("Не удалось зарегистрировать обработчик Ctrl+C — используйте «Выход» в трее или --no-tray")

    tray_icon = None
    if not args.no_tray:
        try:
            tray_icon = _try_create_tray(log, shutdown)
        except Exception:
            log.warning("Не удалось создать иконку в трее; работаем без неё.", exc_info=True)
            tray_icon = None

    tray_holder["icon"] = tray_icon

    if tray_icon is not None:
        tray_icon.run()
    else:
        try:
            import time

            while not stop_app.is_set():
                time.sleep(0.3)
        except KeyboardInterrupt:
            shutdown()
    return 0


def _try_create_tray(log: logging.Logger, shutdown_fn: Any) -> object:
    """Создание простой иконки в трее (pystray + Pillow)."""
    import PIL.Image
    import PIL.ImageDraw

    image = PIL.Image.new("RGB", (64, 64), color=(30, 30, 50))
    d = PIL.ImageDraw.Draw(image)
    d.rectangle([8, 8, 55, 55], outline=(170, 200, 255), width=2)
    d.ellipse([14, 14, 50, 50], fill=(60, 120, 230))

    import pystray

    def on_quit(icon, _item=None) -> None:
        log.info("Выход из меню трея")
        shutdown_fn()

    menu = pystray.Menu(pystray.MenuItem("Выход", on_quit))
    icon = pystray.Icon("loopback_audio_client", image, "Loopback audio client", menu)
    log.info("Иконка в системном лотке создана.")
    return icon


if __name__ == "__main__":
    sys.exit(main())

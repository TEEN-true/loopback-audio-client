"""
Захват воспроизводимого звука: WASAPI Loopback, Stereo Mix / «Стерео микшер»
или LOOPBACK_DEVICE. Итог: WAV mono / SAMPLE_RATE / int16.
"""

from __future__ import annotations

import io
import logging
import wave
from typing import TYPE_CHECKING, Optional

import numpy as np
import sounddevice as sd

if TYPE_CHECKING:
    from vad_detector import RecordingController

logger = logging.getLogger(__name__)

WASAPI_NAME = "Windows WASAPI"


def _is_virtual_playback_capture_name(device_name: str) -> bool:
    """
    True для типичных «зеркальных» источников: Loopback в имени WASAPI,
    Stereo Mix (EN), Стерео микшер (RU), What U Hear.
    """
    n = device_name.lower()
    if "loopback" in n:
        return True
    if "stereo mix" in n:
        return True
    if "what u hear" in n:
        return True
    # Русские системы часто только так называют виртуальный микшер
    nl = device_name.casefold()
    if "стерео" in nl and "микшер" in nl:
        return True
    return False


def _hostapis() -> tuple[dict[int, str], Optional[int]]:
    ha = sd.query_hostapis()
    apis: dict[int, str] = {i: h["name"] for i, h in enumerate(ha)}
    wasapi_idx = None
    for idx, name in apis.items():
        if name == WASAPI_NAME:
            wasapi_idx = idx
            break
    return apis, wasapi_idx


def detect_loopback_device_index(explicit: Optional[int], *, prefer_wasapi_only: bool = False) -> int:
    if explicit is not None:
        dev = sd.query_devices(explicit)
        if dev["max_input_channels"] < 1:
            raise RuntimeError(f"Устройство #{explicit} не поддерживает ввод")
        logger.info("Используется заданное устройство loopback #%s: %s", explicit, dev["name"])
        return int(explicit)

    devices = sd.query_devices()
    _, wasapi_idx = _hostapis()

    ranked: list[tuple[tuple[int, str], int, str, str]] = []
    for i, dev in enumerate(devices):
        if dev["max_input_channels"] <= 0:
            continue
        if not _is_virtual_playback_capture_name(dev["name"]):
            continue
        ha_name = sd.query_hostapis(dev["hostapi"])["name"]
        if prefer_wasapi_only and ha_name != WASAPI_NAME:
            continue
        host_rank = 0 if ha_name == WASAPI_NAME else 1
        ranked.append(((host_rank, dev["name"].lower()), i, dev["name"], ha_name))

    if ranked:
        ranked.sort(key=lambda x: x[0])
        _key, idx, nm, chosen_ha = ranked[0]
        logger.info(
            "Автовыбор захвата вывода: #%s (%s), %s",
            idx,
            nm,
            chosen_ha,
        )
        return idx

    if wasapi_idx is not None:
        try:
            out_def = sd.query_devices(kind="output")
            out_idx = int(out_def["index"])
            out_dev = devices[out_idx]
            if (
                out_dev["hostapi"] == wasapi_idx
                and int(out_dev.get("max_input_channels", 0)) > 0
            ):
                logger.info(
                    "Используется устройство вывода по умолчанию как loopback #%s (%s)",
                    out_idx,
                    out_dev["name"],
                )
                return out_idx
        except Exception:
            logger.debug("Не удалось сопоставить default output как loopback", exc_info=True)

    lines = []
    for i, dev in enumerate(devices):
        if dev["max_input_channels"] <= 0:
            continue
        ha_name = sd.query_hostapis(dev["hostapi"])["name"]
        lines.append(f"  [{i}] {dev['name']!r} ({ha_name}) in={dev['max_input_channels']}")

    hint = (
        "Включите «Stereo Mix» / «Стерео микшер» в настройках звука или укажите "
        "индекс входа в AUDIO.capture_device или корневой LOOPBACK_DEVICE (список см. выше).\n"
        "Если при AUDIO.prefer_wasapi_only=true ничего не выбрано, попробуйте false "
        "(когда есть только Stereo Mix через MME/DirectSound)."
    )
    raise RuntimeError(
        "Не найден виртуальный вход захвата вывода (Loopback / Stereo Mix / стерео микшер). "
        "Доступные входы:\n"
        + "\n".join(lines[:40])
        + ("\n…\n" if len(lines) > 40 else "\n")
        + hint
    )


def downmix_mono_int16(samples: np.ndarray) -> np.ndarray:
    if samples.ndim == 1:
        mono = samples
    elif samples.ndim == 2:
        mono = samples.mean(axis=1)
    else:
        raise ValueError("Ожидалась форма (frames,) или (frames, ch)")
    return np.clip(mono, -32768, 32767).astype(np.int16)


class LinearResamplerI16Mono:
    """Непрерывная линейная передискретизация mono int16 sr_in → sr_out."""

    def __init__(self, sr_in: int, sr_out: int) -> None:
        if sr_in <= 0 or sr_out <= 0:
            raise ValueError("Частоты должны быть > 0")
        self.sr_in = int(sr_in)
        self.sr_out = int(sr_out)
        self._buf = np.empty(0, dtype=np.float64)
        self._next_out_t = 0.0

    def reset(self) -> None:
        self._buf = np.empty(0, dtype=np.float64)
        self._next_out_t = 0.0

    def push(self, chunk_i16: np.ndarray) -> np.ndarray:
        if self.sr_in == self.sr_out:
            return chunk_i16.copy() if chunk_i16.size else np.empty(0, dtype=np.int16)
        if chunk_i16.size == 0:
            return np.empty(0, dtype=np.int16)
        self._buf = np.concatenate([self._buf, chunk_i16.astype(np.float64)])
        return self._produce()

    def flush(self) -> np.ndarray:
        return self._produce(force=True)

    def _produce(self, *, force: bool = False) -> np.ndarray:
        if self._buf.size < 2 and not force:
            return np.empty(0, dtype=np.int16)
        produced: list[float] = []
        dt_out = 1.0 / self.sr_out
        while True:
            t = self._next_out_t
            pos = t * self.sr_in
            if pos >= self._buf.size - 1:
                break
            i = int(np.floor(pos))
            frac = pos - i
            y = self._buf[i] * (1.0 - frac) + self._buf[i + 1] * frac
            produced.append(y)
            self._next_out_t += dt_out

        need_idx = int(np.floor(self._next_out_t * self.sr_in))
        if need_idx > 0 and need_idx < self._buf.size:
            self._buf = self._buf[need_idx:]
            self._next_out_t -= need_idx / self.sr_in
        elif need_idx >= self._buf.size and self._buf.size > 0:
            self._buf = self._buf[-1:]
            self._next_out_t = 0.0

        if not produced:
            return np.empty(0, dtype=np.int16)
        arr = np.array(produced, dtype=np.float64)
        return np.clip(np.round(arr), -32768, 32767).astype(np.int16)


def _pcm_to_wav_bytes(mono_int16: np.ndarray, sample_rate: int) -> bytes:
    buf = io.BytesIO()
    with wave.open(buf, "wb") as wf:
        wf.setnchannels(1)
        wf.setsampwidth(2)
        wf.setframerate(int(sample_rate))
        wf.writeframes(mono_int16.tobytes())
    return buf.getvalue()


def record_utterance_to_wav_bytes(
    *,
    sample_rate_target: int,
    loopback_device: Optional[int],
    controller: "RecordingController",
    block_read_ms: float = 20.0,
    capture_input_channels: Optional[int] = None,
    prefer_wasapi_only: bool = False,
) -> bytes:
    """
    Пишет с loopback до срабатывания controller.stop_event (VAD/таймаут).
    Использует настройки из config: block_read_ms → AUDIO.block_read_ms;
    capture_input_channels → AUDIO.input_channels; prefer_wasapi_only → AUDIO.prefer_wasapi_only.
    """
    dev_idx = detect_loopback_device_index(loopback_device, prefer_wasapi_only=prefer_wasapi_only)
    info = sd.query_devices(dev_idx)
    sr_native = int(float(info.get("default_samplerate") or sample_rate_target))
    dev_max_in = max(1, int(info["max_input_channels"]))
    if capture_input_channels is not None:
        channels_in = max(1, min(int(capture_input_channels), dev_max_in, 8))
    else:
        channels_in = max(1, min(dev_max_in, 8))
    block_frames = max(1, int(round(sr_native * (block_read_ms / 1000.0))))

    chunks_out: list[np.ndarray] = []

    logger.debug(
        "Запись: device=%s sr_native=%s out_sr=%s ch=%s block_frames=%s",
        dev_idx,
        sr_native,
        sample_rate_target,
        channels_in,
        block_frames,
    )

    with sd.InputStream(
        device=dev_idx,
        channels=channels_in,
        samplerate=sr_native,
        dtype=np.int16,
        blocksize=block_frames,
    ) as stream:
        if sr_native == sample_rate_target:
            while not controller.stop_event.is_set():
                data = stream.read(block_frames)[0]
                mono = downmix_mono_int16(data)
                chunks_out.append(mono)
                controller.analyze_chunk(mono)
        else:
            resampler = LinearResamplerI16Mono(sr_native, sample_rate_target)
            while not controller.stop_event.is_set():
                data = stream.read(block_frames)[0]
                mono = downmix_mono_int16(data)
                out_i16 = resampler.push(mono)
                if out_i16.size:
                    chunks_out.append(out_i16)
                    controller.analyze_chunk(out_i16)

            tail = resampler.flush()
            if tail.size:
                chunks_out.append(tail)
                controller.analyze_chunk(tail)

    if not chunks_out:
        return _pcm_to_wav_bytes(np.zeros(0, dtype=np.int16), sample_rate_target)

    pcm = np.concatenate(chunks_out)
    return _pcm_to_wav_bytes(pcm, sample_rate_target)

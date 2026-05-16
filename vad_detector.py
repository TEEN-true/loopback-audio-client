"""Детектор паузы по webrtcvad (тишина N сек после речи)."""

from __future__ import annotations

import logging
import threading
import time

import numpy as np
import webrtcvad

FRAME_MS = 20


class UtteranceEndDetector:
    def __init__(
        self,
        sample_rate: int,
        *,
        silence_sec: float,
        vad_aggressiveness: int,
        frame_ms: int = FRAME_MS,
    ) -> None:
        if sample_rate not in (8000, 16000, 32000, 48000):
            raise ValueError(f"webrtcvad поддерживает 8/16/32/48 kHz, указано {sample_rate}")
        if frame_ms not in (10, 20, 30):
            raise ValueError("frame_ms должен быть 10, 20 или 30")
        self.sample_rate = int(sample_rate)
        self.frame_ms = int(frame_ms)
        self.silence_sec = float(silence_sec)
        self.vad = webrtcvad.Vad(int(vad_aggressiveness))
        self.frame_samples = int(self.sample_rate * self.frame_ms / 1000)
        self.bytes_per_frame = self.frame_samples * 2

    def process_pcm_mono_int16(self, pcm: np.ndarray) -> bool:
        """True — пора остановить запись."""
        if pcm.dtype != np.int16:
            raise TypeError("Ожидался int16")
        speech_detected_flag = getattr(self, "_speech_detected", False)
        last_voice = getattr(self, "_last_voice_time", None)

        flat = pcm.tobytes()
        remainder = getattr(self, "_partial", b"")
        buf = remainder + flat

        should_stop = False
        offset = 0
        lim = len(buf) // self.bytes_per_frame * self.bytes_per_frame

        while offset < lim:
            frame = buf[offset : offset + self.bytes_per_frame]
            offset += self.bytes_per_frame
            is_voice = bool(self.vad.is_speech(frame, self.sample_rate))
            if is_voice:
                speech_detected_flag = True
                last_voice = time.monotonic()
            elif speech_detected_flag and last_voice is not None:
                if time.monotonic() - last_voice >= self.silence_sec:
                    should_stop = True
                    break

        setattr(self, "_partial", buf[offset:])
        setattr(self, "_speech_detected", speech_detected_flag)
        setattr(self, "_last_voice_time", last_voice)

        return should_stop

    def reset(self) -> None:
        for attr in ("_partial", "_speech_detected", "_last_voice_time"):
            try:
                delattr(self, attr)
            except AttributeError:
                pass


class RecordingController:
    def __init__(
        self,
        vad: UtteranceEndDetector,
        *,
        max_record_sec: float,
    ) -> None:
        self._vad = vad
        self.max_record_sec = float(max_record_sec)
        self.stop_event = threading.Event()
        self._start_mono: float | None = None

    def reset_after_job(self) -> None:
        self.stop_event.clear()
        self._start_mono = None
        self._vad.reset()

    def analyze_chunk(self, mono_int16_chunk: np.ndarray) -> None:
        if self.stop_event.is_set():
            return
        if mono_int16_chunk.size == 0:
            return
        if self._start_mono is None:
            self._start_mono = time.monotonic()
        elif time.monotonic() - self._start_mono >= self.max_record_sec:
            logging.getLogger(__name__).info(
                "Останов записи: достигнута MAX_RECORD_SECONDS=%s с",
                self.max_record_sec,
            )
            self.stop_event.set()
            return
        try:
            if self._vad.process_pcm_mono_int16(mono_int16_chunk):
                logging.getLogger(__name__).info("Останов записи: пауза речи после VAD (тишина)")
                self.stop_event.set()
        except Exception:
            pass

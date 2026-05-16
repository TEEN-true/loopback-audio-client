"""HTTP-клиент: multipart field `file`, повтор при сбоях."""

from __future__ import annotations

import logging
import time
from typing import Optional, Tuple

import requests

logger = logging.getLogger(__name__)


def post_wav_with_retries(
    url: str,
    wav_bytes: bytes,
    *,
    filename: str = "capture.wav",
    max_attempts: int = 3,
    delay_sec: float = 0.8,
    timeout_sec: float = 120.0,
) -> Tuple[bool, Optional[bytes], Optional[int], Optional[str]]:
    """
    Возвращает (ok, response_body_bytes_or_none, status_code, error_text).
    При ok и status 200 body — байты ответа (ожидается WAV).
    """
    last_err: Optional[str] = None
    for attempt in range(1, max_attempts + 1):
        try:
            files = {"file": (filename, wav_bytes, "audio/wav")}
            logger.info("Отправка аудио на сервер (попытка %s/%s): %s", attempt, max_attempts, url)
            r = requests.post(url, files=files, timeout=timeout_sec)
            if r.status_code == 200:
                logger.info("Ответ сервера: %s, размер тела %s байт", r.status_code, len(r.content))
                return True, r.content, r.status_code, None
            msg = f"HTTP {r.status_code}: {r.text[:500]}"
            logger.error(msg)
            last_err = msg
        except requests.RequestException as e:
            last_err = str(e)
            logger.warning("Ошибка сети (попытка %s/%s): %s", attempt, max_attempts, e)
        if attempt < max_attempts:
            time.sleep(delay_sec)
    return False, None, None, last_err

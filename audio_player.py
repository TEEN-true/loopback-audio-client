"""Воспроизведение WAV (pygame.mixer на Windows надёжен с колёсами pip) и удаление временного файла."""

from __future__ import annotations

import logging
import os
import tempfile

os.environ.setdefault("PYGAME_HIDE_SUPPORT_PROMPT", "1")

import pygame

logger = logging.getLogger(__name__)


def play_wav_bytes_and_delete(data: bytes) -> None:
    fd, path = tempfile.mkstemp(suffix=".wav", prefix="resp_")
    os.close(fd)
    try:
        with open(path, "wb") as f:
            f.write(data)
        logger.info("Воспроизведение: %s", path)

        pygame.mixer.init()
        pygame.mixer.music.load(os.path.abspath(path))
        pygame.mixer.music.play()
        clock = pygame.time.Clock()
        while pygame.mixer.music.get_busy():
            clock.tick(20)
        pygame.mixer.music.stop()
    finally:
        pygame.mixer.quit()
        try:
            os.remove(path)
            logger.info("Временный файл удалён: %s", path)
        except OSError as e:
            logger.warning("Не удалось удалить %s: %s", path, e)

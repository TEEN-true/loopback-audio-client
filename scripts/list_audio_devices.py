"""Список устройств PortAudio через sounddevice (индекс = capture_device в config)."""

from __future__ import annotations

import sounddevice as sd


def main() -> None:
    print(sd.query_devices())
    print("\nВходные устройства (max_input_channels > 0):")
    for i, dev in enumerate(sd.query_devices()):
        if dev["max_input_channels"] <= 0:
            continue
        ha = sd.query_hostapis(dev["hostapi"])["name"]
        print(f"  [{i}] {dev['name']!r} ({ha}) in={dev['max_input_channels']}")


if __name__ == "__main__":
    main()

"""Controle opcional dos LEDs de status expostos pelo Linux em /sys/class/leds.

Os nomes dos LEDs variam entre modelos de Orange Pi. Por isso os caminhos são
configurados no ambiente e o coletor continua funcionando normalmente quando
o hardware não disponibiliza LEDs controláveis.
"""

from __future__ import annotations

import logging
import os
import sys
import threading
from pathlib import Path


LOG = logging.getLogger("coletor-rotalog.led")


def list_system_leds(root: Path = Path("/sys/class/leds")) -> list[dict[str, str]]:
    """Retorna LEDs detectados e seus gatilhos atuais, sem alterar o sistema."""
    if not root.is_dir():
        return []
    leds: list[dict[str, str]] = []
    for led_dir in sorted(path for path in root.iterdir() if path.is_dir()):
        brightness = led_dir / "brightness"
        trigger = led_dir / "trigger"
        if not brightness.is_file():
            continue
        try:
            current = brightness.read_text(encoding="utf-8").strip()
        except OSError:
            current = "?"
        try:
            trigger_value = trigger.read_text(encoding="utf-8").strip()
        except OSError:
            trigger_value = ""
        leds.append({
            "name": led_dir.name,
            "path": str(led_dir),
            "brightness": current,
            "trigger": trigger_value,
        })
    return leds


class ProcessingLed:
    """Controla os LEDs verde e vermelho conforme o papel e estado do nó.

    Estados:
    - idle: primário aguardando (verde aceso, vermelho apagado)
    - processing: primário coletando (verde aceso, vermelho piscando)
    - standby: nó secundário/não primário (alternância verde <-> vermelho)
    - off: ambos apagados
    """

    def __init__(
        self,
        red_path: str | None = None,
        green_path: str | None = None,
        *,
        platform: str | None = None,
    ):
        using_env_paths = red_path is None and green_path is None
        active_platform = platform if platform is not None else sys.platform
        self.red_path = self._brightness_path(red_path or os.getenv("ROTALOG_LED_RED_PATH"))
        self.green_path = self._brightness_path(green_path or os.getenv("ROTALOG_LED_GREEN_PATH"))
        self.enabled = self._as_bool(os.getenv("ROTALOG_LED_ENABLED", "false"))
        self._warned = False
        self._mode: str | None = None
        self._worker_stop: threading.Event | None = None
        self._worker_thread: threading.Thread | None = None
        self._worker_lock = threading.Lock()

        if self.enabled and not active_platform.startswith("linux") and (
            platform is not None or using_env_paths
        ):
            self.enabled = False
            return

        if self.enabled and (self.red_path is None or self.green_path is None):
            LOG.warning(
                "Controle de LED desativado: defina ROTALOG_LED_RED_PATH e "
                "ROTALOG_LED_GREEN_PATH com diretórios válidos em /sys/class/leds."
            )
            self.enabled = False

    @staticmethod
    def _as_bool(value: str) -> bool:
        return value.strip().lower() in {"1", "true", "yes", "sim", "on"}

    @staticmethod
    def _brightness_path(value: str | None) -> Path | None:
        if not value:
            return None
        path = Path(value)
        return path / "brightness" if path.name != "brightness" else path

    @staticmethod
    def _trigger_path(brightness_path: Path) -> Path:
        return brightness_path.with_name("trigger")

    def _write(self, path: Path | None, value: str) -> None:
        if path is None:
            return
        try:
            trigger = self._trigger_path(path)
            if trigger.is_file():
                trigger.write_text("none", encoding="utf-8")
            path.write_text(value, encoding="utf-8")
        except OSError as exc:
            if not self._warned:
                LOG.warning("Não foi possível atualizar LED em %s: %s", path, exc)
                self._warned = True

    def _stop_worker_locked(self) -> None:
        stop_event = self._worker_stop
        worker = self._worker_thread
        self._worker_stop = None
        self._worker_thread = None
        if stop_event is not None:
            stop_event.set()
        if worker is not None and worker.is_alive():
            worker.join(timeout=1.0)

    def _blink_red(self, stop_event: threading.Event, interval: float) -> None:
        red_on = True
        while not stop_event.wait(interval):
            red_on = not red_on
            self._write(self.red_path, "1" if red_on else "0")

    def _alternate_standby(self, stop_event: threading.Event, interval: float) -> None:
        green_on = True
        while not stop_event.wait(interval):
            green_on = not green_on
            if green_on:
                self._write(self.red_path, "0")
                self._write(self.green_path, "1")
            else:
                self._write(self.green_path, "0")
                self._write(self.red_path, "1")

    def processing(self, interval: float = 0.5) -> None:
        """Mantém verde e pisca vermelho durante coleta, persistência e sincronização."""
        if not self.enabled:
            return
        with self._worker_lock:
            if (
                self._mode == "processing"
                and self._worker_thread is not None
                and self._worker_thread.is_alive()
            ):
                return
            self._stop_worker_locked()
            self._mode = "processing"
            self._write(self.green_path, "1")
            self._write(self.red_path, "1")
            stop_event = threading.Event()
            self._worker_stop = stop_event
            self._worker_thread = threading.Thread(
                target=self._blink_red,
                args=(stop_event, interval),
                name="rotalog-led-blink",
                daemon=True,
            )
            self._worker_thread.start()

    def standby(self, interval: float = 0.5) -> None:
        """Alterna continuamente entre verde e vermelho para indicar nó não primário."""
        if not self.enabled:
            return
        with self._worker_lock:
            if (
                self._mode == "standby"
                and self._worker_thread is not None
                and self._worker_thread.is_alive()
            ):
                return
            self._stop_worker_locked()
            self._mode = "standby"
            self._write(self.red_path, "0")
            self._write(self.green_path, "1")
            stop_event = threading.Event()
            self._worker_stop = stop_event
            self._worker_thread = threading.Thread(
                target=self._alternate_standby,
                args=(stop_event, interval),
                name="rotalog-led-standby",
                daemon=True,
            )
            self._worker_thread.start()

    def idle(self) -> None:
        """Apaga o vermelho e preserva verde após a última gravação local."""
        if not self.enabled:
            return
        with self._worker_lock:
            self._stop_worker_locked()
            self._mode = "idle"
            self._write(self.red_path, "0")
            self._write(self.green_path, "1")

    def stop_animation(self) -> None:
        """Interrompe a thread de animação sem alterar o estado atual dos LEDs."""
        if not self.enabled:
            return
        with self._worker_lock:
            self._stop_worker_locked()
            self._mode = None

    def off(self) -> None:
        """Interrompe qualquer animação e apaga ambos os LEDs."""
        if not self.enabled:
            return
        with self._worker_lock:
            self._stop_worker_locked()
            self._mode = "off"
            self._write(self.red_path, "0")
            self._write(self.green_path, "0")

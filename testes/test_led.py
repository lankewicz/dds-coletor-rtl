from __future__ import annotations

import tempfile
import time
import unittest
from pathlib import Path
from unittest.mock import patch

from coletor.infraestrutura.led import ProcessingLed, list_system_leds


class ProcessingLedTest(unittest.TestCase):
    def _led(self, root: Path, name: str) -> Path:
        path = root / name
        path.mkdir()
        (path / "brightness").write_text("0", encoding="utf-8")
        (path / "trigger").write_text("default-on", encoding="utf-8")
        return path

    def test_processing_blinks_red_and_keeps_green_on(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            red = self._led(root, "red")
            green = self._led(root, "green")
            with patch.dict("os.environ", {"ROTALOG_LED_ENABLED": "true"}, clear=False):
                led = ProcessingLed(str(red), str(green))
                led.processing()
                self.assertEqual((red / "brightness").read_text(), "1")
                self.assertEqual((green / "brightness").read_text(), "1")
                time.sleep(0.55)
                self.assertEqual((red / "brightness").read_text(), "0")
                led.idle()
                self.assertEqual((red / "brightness").read_text(), "0")
                self.assertEqual((green / "brightness").read_text(), "1")

    def _wait_state(
        self,
        green: Path,
        red: Path,
        expected: tuple[str, str],
        timeout: float = 0.6,
    ) -> None:
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            current = ((green / "brightness").read_text(), (red / "brightness").read_text())
            if current == expected:
                return
            time.sleep(0.02)
        self.assertEqual(
            ((green / "brightness").read_text(), (red / "brightness").read_text()),
            expected,
        )

    def test_standby_alternates_green_and_red(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            red = self._led(root, "red")
            green = self._led(root, "green")
            with patch.dict("os.environ", {"ROTALOG_LED_ENABLED": "true"}, clear=False):
                led = ProcessingLed(str(red), str(green))
                try:
                    led.standby(interval=0.1)
                    self.assertEqual((green / "brightness").read_text(), "1")
                    self.assertEqual((red / "brightness").read_text(), "0")
                    self._wait_state(green, red, ("0", "1"))
                    self._wait_state(green, red, ("1", "0"))
                finally:
                    led.off()
                self.assertEqual((green / "brightness").read_text(), "0")
                self.assertEqual((red / "brightness").read_text(), "0")

    def test_transitions_between_standby_processing_and_idle(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            red = self._led(root, "red")
            green = self._led(root, "green")
            with patch.dict("os.environ", {"ROTALOG_LED_ENABLED": "true"}, clear=False):
                led = ProcessingLed(str(red), str(green))
                try:
                    led.standby(interval=0.1)
                    self.assertEqual((green / "brightness").read_text(), "1")
                    self.assertEqual((red / "brightness").read_text(), "0")
                    led.processing(interval=0.1)
                    self.assertEqual((green / "brightness").read_text(), "1")
                    self.assertEqual((red / "brightness").read_text(), "1")
                    self._wait_state(green, red, ("1", "0"))
                finally:
                    led.idle()
                self.assertEqual((green / "brightness").read_text(), "1")
                self.assertEqual((red / "brightness").read_text(), "0")

    def test_disables_automatically_outside_linux_for_env_paths(self) -> None:
        env = {
            "ROTALOG_LED_ENABLED": "true",
            "ROTALOG_LED_RED_PATH": "/sys/class/leds/red:status",
            "ROTALOG_LED_GREEN_PATH": "/sys/class/leds/green:status",
        }
        with patch.dict("os.environ", env, clear=False), patch("sys.platform", "win32"):
            with self.assertNoLogs("coletor-rotalog.led", level="WARNING"):
                led = ProcessingLed()
                self.assertFalse(led.enabled)
                led.processing()
                led.standby()
                led.idle()
                led.off()

    def test_lists_leds(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            self._led(root, "green")
            self.assertEqual(list_system_leds(root)[0]["name"], "green")

from __future__ import annotations

import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import Mock
from urllib.error import HTTPError
from urllib.request import Request, urlopen

from interface.workers import _load_cluster_nodes
from redundancia.ha_monitor import HaMonitor, HaMonitorConfig, PeerTarget, parse_peers


class HaMonitorTests(unittest.TestCase):
    def test_parse_peers_accepts_named_default_port_and_http_prefix(self) -> None:
        peers = parse_peers("dds-02=100.119.220.56:8765, dds-03=http://100.100.10.3/heartbeat , 100.106.248.106")
        self.assertEqual(
            peers,
            [
                PeerTarget("dds-02", "100.119.220.56", 8765),
                PeerTarget("dds-03", "100.100.10.3", 8765),
                PeerTarget("100.106.248.106", "100.106.248.106", 8765),
            ],
        )

    def test_two_monitors_exchange_heartbeats_and_feed_tui_cluster_loader(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            dir_a = Path(tmp) / "a"
            dir_b = Path(tmp) / "b"
            dir_a.mkdir()
            dir_b.mkdir()

            led_a = Mock()
            led_b = Mock()

            cfg_b = HaMonitorConfig(
                node_id="dds-02",
                role="standby",
                bind="127.0.0.1",
                port=0,
                token="segredo-ha",
                interval_seconds=10,
                stale_after_seconds=35,
                http_timeout_seconds=2,
                peers=(),
            )
            mon_b = HaMonitor(
                cfg_b,
                dir_b,
                version="1.3.0",
                commit="abc1234",
                led=led_b,
                collector_probe=lambda: False,
                clock_probe=lambda: True,
            )
            port_b = mon_b.start_http_server()
            try:
                # Sem token -> 401
                with self.assertRaises(HTTPError) as unauthorized:
                    urlopen(f"http://127.0.0.1:{port_b}/heartbeat", timeout=2)
                self.assertEqual(unauthorized.exception.code, 401)
                unauthorized.exception.close()

                # Com token -> 200
                req = Request(
                    f"http://127.0.0.1:{port_b}/heartbeat",
                    headers={"X-DDS-HA-Token": "segredo-ha"},
                )
                with urlopen(req, timeout=2) as resp:
                    self.assertEqual(resp.status, 200)
                    body = json.loads(resp.read().decode("utf-8"))
                self.assertEqual(body["nodeId"], "dds-02")
                self.assertEqual(body["role"], "standby")
                self.assertEqual(body["overall"], "healthy")

                cfg_a = HaMonitorConfig(
                    node_id="dds-pto",
                    role="primary",
                    bind="127.0.0.1",
                    port=0,
                    token="segredo-ha",
                    interval_seconds=10,
                    stale_after_seconds=35,
                    http_timeout_seconds=2,
                    peers=(PeerTarget("dds-02", "127.0.0.1", port_b),),
                )
                mon_a = HaMonitor(
                    cfg_a,
                    dir_a,
                    version="1.3.0",
                    commit="abc1234",
                    led=led_a,
                    collector_probe=lambda: True,
                    clock_probe=lambda: True,
                )

                mon_b.poll_once()
                cluster = mon_a.poll_once()

                self.assertEqual([n["nodeId"] for n in cluster["nodes"]], ["dds-pto", "dds-02"])
                self.assertEqual(cluster["nodes"][0]["role"], "primary")
                self.assertEqual(cluster["nodes"][0]["overall"], "healthy")
                self.assertEqual(cluster["nodes"][1]["role"], "standby")
                self.assertEqual(cluster["nodes"][1]["status"], "online")
                self.assertEqual(cluster["nodes"][1]["overall"], "healthy")

                # Standby acionou LED alternado; primario nunca toca nos LEDs.
                led_b.standby.assert_called_once()
                led_a.standby.assert_not_called()

                # TUI lê exatamente o cluster-status.json gerado.
                tui_nodes = _load_cluster_nodes(dir_a)
                self.assertEqual([n["nodeId"] for n in tui_nodes], ["dds-pto", "dds-02"])
                self.assertFalse(tui_nodes[0]["stale"])
                self.assertFalse(tui_nodes[1]["stale"])
            finally:
                mon_b.stop()

            # Apos parar mon_b, led_b.off foi chamado e mon_a detecta dds-02 offline.
            led_b.off.assert_called_once()
            after_stop = mon_a.poll_once()
            peer = next(n for n in after_stop["nodes"] if n["nodeId"] == "dds-02")
            self.assertEqual(peer["status"], "offline")
            self.assertEqual(peer["role"], "standby")

    def test_detects_version_mismatch_and_unsynchronized_clock(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            dir_a = Path(tmp) / "a"
            dir_b = Path(tmp) / "b"
            dir_a.mkdir()
            dir_b.mkdir()

            mon_b = HaMonitor(
                HaMonitorConfig("dds-02", "standby", "127.0.0.1", 0, "", 10, 35, 2, ()),
                dir_b,
                version="1.2.1",
                commit="old",
                led=Mock(),
                collector_probe=lambda: False,
                clock_probe=lambda: True,
            )
            port_b = mon_b.start_http_server()
            try:
                mon_a = HaMonitor(
                    HaMonitorConfig(
                        "dds-pto",
                        "primary",
                        "127.0.0.1",
                        0,
                        "",
                        10,
                        35,
                        2,
                        (PeerTarget("dds-02", "127.0.0.1", port_b),),
                    ),
                    dir_a,
                    version="1.3.0",
                    commit="new",
                    led=Mock(),
                    collector_probe=lambda: True,
                    clock_probe=lambda: False,
                )
                cluster = mon_a.poll_once()
            finally:
                mon_b.stop()

            primary = next(n for n in cluster["nodes"] if n["nodeId"] == "dds-pto")
            standby = next(n for n in cluster["nodes"] if n["nodeId"] == "dds-02")
            self.assertIn("CLOCK_NOT_SYNCHRONIZED", primary["issues"])
            self.assertEqual(primary["overall"], "warning")
            self.assertIn("VERSION_MISMATCH", standby["issues"])
            self.assertEqual(standby["overall"], "warning")

    def test_standby_releases_led_and_flags_critical_if_collector_starts(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            active = [False]
            led = Mock()
            mon = HaMonitor(
                HaMonitorConfig("dds-02", "standby", "127.0.0.1", 0, "", 10, 35, 2, ()),
                Path(tmp),
                version="1.3.0",
                commit="abc",
                led=led,
                collector_probe=lambda: active[0],
                clock_probe=lambda: True,
            )
            first = mon.poll_once()
            self.assertEqual(first["nodes"][0]["overall"], "healthy")
            led.standby.assert_called_once()

            active[0] = True
            second = mon.poll_once()
            self.assertEqual(second["nodes"][0]["overall"], "critical")
            self.assertIn("STANDBY_COLLECTOR_ACTIVE", second["nodes"][0]["issues"])
            led.stop_animation.assert_called_once()
            led.off.assert_not_called()


if __name__ == "__main__":
    unittest.main()

from __future__ import annotations

import gzip
import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import Mock
from urllib.error import HTTPError
from urllib.request import Request, urlopen

from redundancia.ha_monitor import HaMonitor, HaMonitorConfig, PeerTarget
from redundancia.replication import (
    ReplicationCatalog,
    is_replicable_rel_path,
    safe_resolve_under,
)


class ReplicationTests(unittest.TestCase):
    def test_path_filters_block_fleet_markers_temp_and_traversal(self) -> None:
        self.assertTrue(is_replicable_rel_path("rotalog/equipes/current/index.json.gz"))
        self.assertTrue(is_replicable_rel_path("rotalog/equipes/daily/2026-12-31/E3733.json"))
        self.assertTrue(is_replicable_rel_path("torre/current.json"))

        for blocked in (
            ".dds-storage.json",
            "rotalog/fleet/cluster-status.json",
            "rotalog/fleet/dds-pto-heartbeat.json",
            "rotalog/fleet/replication-catalog.sqlite3",
            "rotalog/logs/runtime-status.json",
            "rotalog/equipes/current/index.json.gz.tmp",
            "rotalog/equipes/team-registry.json.lock",
            "../segredo.txt",
            "/etc/passwd",
            "rotalog\\equipes\\a.json",
        ):
            self.assertFalse(is_replicable_rel_path(blocked), msg=f"Deveria bloquear: {blocked}")
            with self.assertRaises(ValueError):
                safe_resolve_under(Path("/tmp/dados"), blocked)

    def test_catalog_incremental_scan_hashes_only_changes_and_records_tombstones(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            target = root / "rotalog" / "equipes" / "daily" / "2026-12-31" / "E3733.json"
            target.parent.mkdir(parents=True)
            target.write_text('{"v": 1}', encoding="utf-8")
            (root / "rotalog" / "fleet").mkdir(parents=True)
            (root / "rotalog" / "fleet" / "dds-pto-heartbeat.json").write_text("{}", encoding="utf-8")

            catalog = ReplicationCatalog(root)
            first = catalog.scan(yield_every=0)
            self.assertEqual(first["trackedFiles"], 1)
            self.assertEqual(first["latestRevision"], 1)
            self.assertEqual(first["hashedFiles"], 1)

            # Segunda varredura sem alterações: não recalcula hash nem avança revisão.
            second = catalog.scan(yield_every=0)
            self.assertEqual(second["latestRevision"], 1)
            self.assertEqual(second["hashedFiles"], 0)
            self.assertEqual(second["updatedFiles"], 0)

            # Alteração real gera revisão 2.
            target.write_text('{"v": 2, "extra": true}', encoding="utf-8")
            third = catalog.scan(yield_every=0)
            self.assertEqual(third["latestRevision"], 2)
            self.assertEqual(third["updatedFiles"], 1)

            # Exclusão gera tombstone na revisão 3.
            target.unlink()
            fourth = catalog.scan(yield_every=0)
            self.assertEqual(fourth["latestRevision"], 3)
            self.assertEqual(fourth["trackedFiles"], 0)
            self.assertEqual(fourth["deletedFiles"], 1)

            delta = catalog.changes_since(2)
            self.assertEqual(len(delta["changes"]), 1)
            self.assertTrue(delta["changes"][0]["deleted"])
            self.assertEqual(delta["changes"][0]["revision"], 3)

    def test_end_to_end_http_replication_bootstrap_delta_and_tombstone(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            dir_p = Path(tmp) / "primary"
            dir_s = Path(tmp) / "standby"
            dir_p.mkdir()
            dir_s.mkdir()

            # Arquivo já idêntico nos dois lados (bootstrap não deve baixar pela rede).
            rel_same = Path("rotalog/equipes/daily/2026-12-31/E2000.json")
            for base in (dir_p, dir_s):
                (base / rel_same).parent.mkdir(parents=True, exist_ok=True)
                (base / rel_same).write_text('{"equipe": "E2000", "ok": true}', encoding="utf-8")

            # Índice compactado apenas no primário.
            rel_idx = Path("rotalog/equipes/current/index.json.gz")
            (dir_p / rel_idx).parent.mkdir(parents=True, exist_ok=True)
            (dir_p / rel_idx).write_bytes(
                gzip.compress(json.dumps({"lastCollectedAt": "2026-12-31T13:35:00-03:00"}).encode("utf-8"))
            )

            # Arquivo extra que depois será removido no primário.
            rel_old = Path("rotalog/logs/execucoes-2026-11-01.jsonl.gz")
            (dir_p / rel_old).parent.mkdir(parents=True, exist_ok=True)
            (dir_p / rel_old).write_bytes(gzip.compress(b'{"status": "success"}\n'))

            mon_p = HaMonitor(
                HaMonitorConfig("dds-pto", "primary", "127.0.0.1", 0, "tok-repl", 10, 35, 3, ()),
                dir_p,
                version="1.4.0",
                commit="aaa111",
                led=Mock(),
                collector_probe=lambda: True,
                clock_probe=lambda: True,
            )
            port_p = mon_p.start_http_server()
            try:
                mon_s = HaMonitor(
                    HaMonitorConfig(
                        "dds-02",
                        "standby",
                        "127.0.0.1",
                        0,
                        "tok-repl",
                        10,
                        35,
                        3,
                        (PeerTarget("dds-pto", "127.0.0.1", port_p),),
                    ),
                    dir_s,
                    version="1.4.0",
                    commit="aaa111",
                    led=Mock(),
                    collector_probe=lambda: False,
                    clock_probe=lambda: True,
                )

                mon_p.replicate_once()
                first_sync = mon_s.replicate_once()
                self.assertIsNotNone(first_sync)
                self.assertIsNone(first_sync["lastError"])
                self.assertEqual(first_sync["batchMatched"], 1)  # E2000.json já igual
                self.assertEqual(first_sync["batchApplied"], 2)  # index.json.gz + log antigo
                self.assertEqual(first_sync["pendingChanges"], 0)
                self.assertTrue((dir_s / rel_idx).is_file())
                self.assertTrue((dir_s / rel_old).is_file())

                # Heartbeat do standby já enxerga a última coleta replicada.
                standby_status = mon_s.build_local_status()
                self.assertEqual(standby_status["lastCollectedAt"], "2026-12-31T13:35:00-03:00")
                self.assertEqual(standby_status["overall"], "healthy")

                # Atualiza E2000.json e purga o log antigo no primário.
                (dir_p / rel_same).write_text('{"equipe": "E2000", "ok": true, "rev": 2}', encoding="utf-8")
                (dir_p / rel_old).unlink()
                mon_p.replicate_once()

                second_sync = mon_s.replicate_once()
                self.assertIsNone(second_sync["lastError"])
                self.assertEqual(second_sync["batchApplied"], 1)
                self.assertEqual(second_sync["batchDeleted"], 1)
                self.assertIn('"rev": 2', (dir_s / rel_same).read_text(encoding="utf-8"))
                self.assertFalse((dir_s / rel_old).exists())
            finally:
                mon_p.stop()

    def test_hash_mismatch_mid_download_preserves_target_and_recovers_on_next_scan(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            dir_p = Path(tmp) / "primary"
            dir_s = Path(tmp) / "standby"
            dir_p.mkdir()
            dir_s.mkdir()

            rel = Path("rotalog/equipes/daily/2026-12-31/E3733.json")
            (dir_p / rel).parent.mkdir(parents=True)
            (dir_p / rel).write_text('{"versao": 1}', encoding="utf-8")
            (dir_s / rel).parent.mkdir(parents=True)
            (dir_s / rel).write_text('{"versao": 0}', encoding="utf-8")

            mon_p = HaMonitor(
                HaMonitorConfig("dds-pto", "primary", "127.0.0.1", 0, "", 10, 35, 3, ()),
                dir_p,
                version="1.4.0",
                commit="aaa",
                led=Mock(),
                collector_probe=lambda: True,
                clock_probe=lambda: True,
            )
            port_p = mon_p.start_http_server()
            try:
                mon_s = HaMonitor(
                    HaMonitorConfig(
                        "dds-02",
                        "standby",
                        "127.0.0.1",
                        0,
                        "",
                        10,
                        35,
                        3,
                        (PeerTarget("dds-pto", "127.0.0.1", port_p),),
                    ),
                    dir_s,
                    version="1.4.0",
                    commit="aaa",
                    led=Mock(),
                    collector_probe=lambda: False,
                    clock_probe=lambda: True,
                )

                # Primário indexa versão 1, mas o arquivo muda antes do download do standby.
                mon_p.replicate_once()
                (dir_p / rel).write_text('{"versao": 2, "maior": true}', encoding="utf-8")

                failed = mon_s.replicate_once()
                self.assertIsNotNone(failed["lastError"])
                self.assertIn("Integridade divergente", failed["lastError"])
                # Destino anterior permanece intacto e sem .tmp residual.
                self.assertEqual((dir_s / rel).read_text(encoding="utf-8"), '{"versao": 0}')
                self.assertFalse((dir_s / rel).with_name("E3733.json.ha-repl.tmp").exists())
                self.assertEqual(failed["appliedRevision"], 0)

                # Próximo scan do primário atualiza o hash; standby converge na tentativa seguinte.
                mon_p.replicate_once()
                recovered = mon_s.replicate_once()
                self.assertIsNone(recovered["lastError"])
                self.assertEqual((dir_s / rel).read_text(encoding="utf-8"), '{"versao": 2, "maior": true}')
                self.assertEqual(recovered["appliedRevision"], 2)
            finally:
                mon_p.stop()

    def test_security_blocks_traversal_unauth_standby_source_and_active_collector(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            dir_p = Path(tmp) / "primary"
            dir_s = Path(tmp) / "standby"
            dir_p.mkdir()
            dir_s.mkdir()

            mon_p = HaMonitor(
                HaMonitorConfig("dds-pto", "primary", "127.0.0.1", 0, "secreto", 10, 35, 3, ()),
                dir_p,
                version="1.4.0",
                commit="aaa",
                led=Mock(),
                collector_probe=lambda: True,
                clock_probe=lambda: True,
            )
            mon_s = HaMonitor(
                HaMonitorConfig(
                    "dds-02",
                    "standby",
                    "127.0.0.1",
                    0,
                    "secreto",
                    10,
                    35,
                    3,
                    (PeerTarget("dds-pto", "127.0.0.1", 8765),),
                ),
                dir_s,
                version="1.4.0",
                commit="aaa",
                led=Mock(),
                collector_probe=lambda: True,  # Coletor ativo em standby!
                clock_probe=lambda: True,
            )
            port_p = mon_p.start_http_server()
            port_s = mon_s.start_http_server()
            try:
                # Sem token -> 401
                with self.assertRaises(HTTPError) as unauth:
                    urlopen(f"http://127.0.0.1:{port_p}/replication/changes?since=0", timeout=2)
                self.assertEqual(unauth.exception.code, 401)
                unauth.exception.close()

                # Path traversal -> 403
                req_trav = Request(
                    f"http://127.0.0.1:{port_p}/replication/file?path=../segredo.txt",
                    headers={"X-DDS-HA-Token": "secreto"},
                )
                with self.assertRaises(HTTPError) as forbidden:
                    urlopen(req_trav, timeout=2)
                self.assertEqual(forbidden.exception.code, 403)
                forbidden.exception.close()

                # Standby não serve /replication/changes -> 409
                req_standby = Request(
                    f"http://127.0.0.1:{port_s}/replication/changes?since=0",
                    headers={"X-DDS-HA-Token": "secreto"},
                )
                with self.assertRaises(HTTPError) as conflict:
                    urlopen(req_standby, timeout=2)
                self.assertEqual(conflict.exception.code, 409)
                conflict.exception.close()

                # Standby com coletor ativo pausa replicação automaticamente.
                paused = mon_s.replicate_once()
                self.assertTrue(paused["paused"])
                self.assertEqual(paused["reason"], "collector_active")
            finally:
                mon_p.stop()
                mon_s.stop()


if __name__ == "__main__":
    unittest.main()

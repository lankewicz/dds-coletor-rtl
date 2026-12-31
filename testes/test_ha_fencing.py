from __future__ import annotations

from datetime import datetime, timedelta, timezone
from pathlib import Path
import tempfile
import unittest
from unittest.mock import Mock

from redundancia.ha_fencing import (
    FailoverConfig,
    FailoverController,
    LeaderLeaseStore,
    load_role_override,
    versions_compatible,
)
from redundancia.ha_monitor import HaMonitor, HaMonitorConfig, PeerTarget


class FakeAtomicGcsStore:
    """Simula um bucket GCS com geração monotônica e `if_generation_match`."""

    def __init__(self) -> None:
        self.blobs: dict[str, tuple[dict, int]] = {}
        self.fail_reads = False
        self.fail_next_cas = False

    def load_blob_with_generation(self, blob_name: str):
        if self.fail_reads:
            return {}, None, "error"
        if blob_name not in self.blobs:
            return {}, 0, "missing"
        payload, gen = self.blobs[blob_name]
        return dict(payload), gen, "ok"

    def save_blob_if_generation_match(self, blob_name: str, payload: dict, generation: int):
        if self.fail_next_cas:
            self.fail_next_cas = False
            return False, None
        current_gen = self.blobs[blob_name][1] if blob_name in self.blobs else 0
        if int(generation) != current_gen:
            return False, None
        new_gen = current_gen + 1
        self.blobs[blob_name] = (dict(payload), new_gen)
        return True, new_gen


class HaFencingTests(unittest.TestCase):
    def test_versions_compatible_rules(self) -> None:
        self.assertTrue(versions_compatible("1.5.0", "1.5.0"))
        self.assertTrue(versions_compatible("1.5.2", "1.5.0"))
        self.assertTrue(versions_compatible("1.6.0", "1.5.0"))
        self.assertFalse(versions_compatible("1.4.1", "1.5.0"))
        self.assertFalse(versions_compatible("2.0.0", "1.5.0"))
        self.assertTrue(versions_compatible("1.5.0", None))

    def test_lease_acquire_renew_fencing_expiration_and_cas_race(self) -> None:
        gcs = FakeAtomicGcsStore()
        store = LeaderLeaseStore(gcs, "dados/chicoeletro/rotalog/control/leader.json.gz")
        t0 = datetime(2026, 12, 31, 17, 0, 0, tzinfo=timezone.utc)  # 14h BRT (pico: 600s)

        # 1. Aquisição inicial pelo dds-pto
        r1 = store.renew_or_acquire("dds-pto", "1.5.0", now=t0)
        self.assertTrue(r1.acquired)
        self.assertEqual(r1.epoch, 1)
        self.assertEqual(r1.reason, "acquired_initial")

        # 2. Renovação mantém epoch=1
        r2 = store.renew_or_acquire("dds-pto", "1.5.0", now=t0 + timedelta(minutes=3))
        self.assertTrue(r2.acquired)
        self.assertEqual(r2.epoch, 1)
        self.assertEqual(r2.reason, "renewed")

        # 3. Outro nó sem takeover é barrado (fenced)
        r3 = store.renew_or_acquire("dds-02", "1.5.0", allow_takeover=False, now=t0 + timedelta(minutes=4))
        self.assertFalse(r3.acquired)
        self.assertTrue(r3.fenced)
        self.assertEqual(r3.reason, "fenced_by_other_leader")

        # 4. Takeover enquanto o mandato ainda está ativo é recusado
        r4 = store.renew_or_acquire("dds-02", "1.5.0", allow_takeover=True, now=t0 + timedelta(minutes=5))
        self.assertFalse(r4.acquired)
        self.assertEqual(r4.reason, "lease_still_active")

        # 5. Após expirar (>10 min desde renovação em t0+3m), simula corrida 412 primeiro
        t_exp = t0 + timedelta(minutes=14)
        gcs.fail_next_cas = True
        r_race = store.renew_or_acquire("dds-02", "1.5.0", allow_takeover=True, now=t_exp)
        self.assertFalse(r_race.acquired)
        self.assertEqual(r_race.reason, "race_lost")

        # 6. Promoção atômica do dds-02 incrementa epoch para 2
        r5 = store.renew_or_acquire("dds-02", "1.5.0", allow_takeover=True, now=t_exp)
        self.assertTrue(r5.acquired)
        self.assertEqual(r5.epoch, 2)
        self.assertEqual(r5.reason, "promoted")

        # 7. Primário antigo ("zumbi") tentando renovar é bloqueado pelo fencing!
        r_zombie = store.renew_or_acquire("dds-pto", "1.5.0", allow_takeover=False, now=t_exp + timedelta(seconds=10))
        self.assertFalse(r_zombie.acquired)
        self.assertTrue(r_zombie.fenced)
        self.assertEqual(r_zombie.current_leader, "dds-02")
        self.assertEqual(r_zombie.epoch, 2)

    def test_gcs_error_and_tailscale_only_outage_never_promote(self) -> None:
        gcs = FakeAtomicGcsStore()
        store = LeaderLeaseStore(gcs, "dados/chicoeletro/rotalog/control/leader.json.gz")
        t0 = datetime(2026, 12, 31, 17, 0, 0, tzinfo=timezone.utc)
        store.renew_or_acquire("dds-pto", "1.5.0", now=t0)

        cfg = FailoverConfig(enabled=True, auto_failover=True, verify_after_seconds=300, promote_peak_seconds=600)
        ctrl = FailoverController("dds-02", "standby", "1.5.0", cfg, lease_store=store)
        local = {"storageMode": "ssd", "clockSynchronized": True}
        peer_down = [{"nodeId": "dds-pto", "role": "primary", "status": "offline"}]

        # Inicia contagem de queda
        r0 = ctrl.evaluate(local, peer_down, smart_status="passed", now=t0)
        self.assertEqual(r0["state"], "STANDBY_WAITING")

        # 1) Erro de rede no GCS após 12 min -> nunca promove!
        gcs.fail_reads = True
        r_err = ctrl.evaluate(local, peer_down, smart_status="passed", now=t0 + timedelta(minutes=12))
        self.assertEqual(r_err["state"], "STANDBY_GCS_UNREACHABLE")
        self.assertEqual(ctrl.effective_role, "standby")

        # 2) GCS acessível e líder renovou (só caiu Tailscale) -> bloqueia promoção!
        gcs.fail_reads = False
        store.renew_or_acquire("dds-pto", "1.5.0", now=t0 + timedelta(minutes=11))
        r_ts = ctrl.evaluate(local, peer_down, smart_status="passed", now=t0 + timedelta(minutes=14))
        self.assertEqual(r_ts["state"], "STANDBY_TAILSCALE_PEER_LOST")
        self.assertIn("PRIMARY_ACTIVE_IN_GCS", r_ts["blockers"])
        self.assertEqual(ctrl.effective_role, "standby")

    def test_day_vs_night_windows_shadow_collect_and_dry_run_mode(self) -> None:
        gcs = FakeAtomicGcsStore()
        store = LeaderLeaseStore(gcs, "dados/chicoeletro/rotalog/control/leader.json.gz")
        t_day = datetime(2026, 12, 31, 17, 0, 0, tzinfo=timezone.utc)  # 14h BRT (pico)
        store.renew_or_acquire("dds-pto", "1.5.0", now=t_day - timedelta(minutes=20))  # já expirado

        shadow = Mock(return_value={"ok": True})
        cfg = FailoverConfig(
            enabled=True,
            auto_failover=False,  # modo ensaio!
            shadow_collect_enabled=True,
            verify_after_seconds=300,
            promote_peak_seconds=600,
            promote_offpeak_seconds=2100,
        )
        ctrl = FailoverController("dds-02", "standby", "1.5.0", cfg, lease_store=store, on_shadow_collect=shadow)
        local = {"storageMode": "ssd", "clockSynchronized": True}
        peer_down = [{"nodeId": "dds-pto", "role": "primary", "status": "offline"}]

        # t+0m: aguardando
        self.assertEqual(ctrl.evaluate(local, peer_down, smart_status="passed", now=t_day)["state"], "STANDBY_WAITING")
        # t+6m: pré-coleta local (shadow) acionada
        r_shadow = ctrl.evaluate(local, peer_down, smart_status="passed", now=t_day + timedelta(minutes=6))
        self.assertEqual(r_shadow["state"], "STANDBY_SHADOW_COLLECTING")
        shadow.assert_called_once()
        # t+11m: em modo ensaio sinaliza dryRunWouldPromote=True sem promover
        r_dry = ctrl.evaluate(local, peer_down, smart_status="passed", now=t_day + timedelta(minutes=11))
        self.assertEqual(r_dry["state"], "STANDBY_DRY_RUN_WOULD_PROMOTE")
        self.assertTrue(r_dry["dryRunWouldPromote"])
        self.assertEqual(ctrl.effective_role, "standby")

        # Janela noturna (02h BRT = 05h UTC do dia seguinte): aos 15 min continua em shadow (exige 35 min)
        t_night = datetime(2027, 1, 1, 5, 0, 0, tzinfo=timezone.utc)
        gcs_n = FakeAtomicGcsStore()
        store_n = LeaderLeaseStore(gcs_n, "dados/chicoeletro/rotalog/control/leader.json.gz")
        store_n.renew_or_acquire("dds-pto", "1.5.0", now=t_night - timedelta(minutes=40))  # expirado (>35m)
        ctrl_n = FailoverController("dds-02", "standby", "1.5.0", cfg, lease_store=store_n)
        ctrl_n.evaluate(local, peer_down, smart_status="passed", now=t_night)
        r_n15 = ctrl_n.evaluate(local, peer_down, smart_status="passed", now=t_night + timedelta(minutes=15))
        self.assertEqual(r_n15["state"], "STANDBY_SHADOW_COLLECTING")
        r_n36 = ctrl_n.evaluate(local, peer_down, smart_status="passed", now=t_night + timedelta(minutes=36))
        self.assertEqual(r_n36["state"], "STANDBY_DRY_RUN_WOULD_PROMOTE")

    def test_preconditions_block_unsynced_clock_card_smart_failing_and_old_version(self) -> None:
        gcs = FakeAtomicGcsStore()
        store = LeaderLeaseStore(gcs, "dados/chicoeletro/rotalog/control/leader.json.gz")
        t0 = datetime(2026, 12, 31, 17, 0, 0, tzinfo=timezone.utc)
        store.renew_or_acquire("dds-pto", "1.5.0", now=t0 - timedelta(minutes=20))

        cfg = FailoverConfig(enabled=True, auto_failover=True, verify_after_seconds=300, promote_peak_seconds=600)
        ctrl = FailoverController("dds-02", "standby", "1.4.1", cfg, lease_store=store)
        peer_down = [{"nodeId": "dds-pto", "role": "primary", "status": "offline"}]

        ctrl.evaluate({"storageMode": "card", "clockSynchronized": False}, peer_down, smart_status="failing", now=t0)
        rep = ctrl.evaluate(
            {"storageMode": "card", "clockSynchronized": False},
            peer_down,
            smart_status="failing",
            now=t0 + timedelta(minutes=12),
        )
        self.assertEqual(rep["state"], "STANDBY_PROMOTION_BLOCKED")
        self.assertEqual(
            set(rep["blockers"]),
            {"CLOCK_NOT_SYNCHRONIZED", "STORAGE_NOT_SSD", "SSD_SMART_FAILING", "VERSION_INCOMPATIBLE"},
        )
        self.assertEqual(ctrl.effective_role, "standby")

    def test_end_to_end_promotion_and_old_primary_auto_demotion(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            dir_p = Path(tmp) / "primary"
            dir_s = Path(tmp) / "standby"
            dir_p.mkdir()
            dir_s.mkdir()

            gcs = FakeAtomicGcsStore()
            store = LeaderLeaseStore(gcs, "dados/chicoeletro/rotalog/control/leader.json.gz")
            t0 = datetime(2026, 12, 31, 17, 0, 0, tzinfo=timezone.utc)
            store.renew_or_acquire("dds-pto", "1.5.0", now=t0 - timedelta(minutes=20))

            svc_s = Mock()
            led_s = Mock()
            mon_s = HaMonitor(
                HaMonitorConfig(
                    "dds-02", "standby", "127.0.0.1", 0, "", 10, 35, 1,
                    (PeerTarget("dds-pto", "127.0.0.1", 1),),  # porta fechada -> offline
                ),
                dir_s,
                storage_payload={"mode": "ssd", "uuid": "uuid-2"},
                version="1.5.0",
                commit="aaa",
                led=led_s,
                collector_probe=lambda: False,
                clock_probe=lambda: True,
                failover_config=FailoverConfig(
                    enabled=True,
                    auto_failover=True,
                    fencing_enabled=True,
                    verify_after_seconds=300,
                    promote_peak_seconds=600,
                ),
                lease_store=store,
                service_controller=svc_s,
                shadow_collector=Mock(return_value={"ok": True}),
            )

            mon_s.poll_once(now=t0)
            led_s.standby.assert_called_once()

            # Após 11 minutos sem primário e mandato expirado -> promove!
            promoted_cluster = mon_s.poll_once(now=t0 + timedelta(minutes=11))
            self.assertEqual(mon_s.effective_role, "primary")
            self.assertEqual(promoted_cluster["failover"]["state"], "PROMOTED_PRIMARY")
            self.assertEqual(promoted_cluster["failover"]["leaseEpoch"], 2)
            svc_s.assert_called_once_with("start")
            led_s.stop_animation.assert_called_once()
            self.assertEqual(load_role_override(dir_s), "primary")

            # Antigo primário acorda com fencing habilitado -> detecta dds-02 (epoch 2) e se rebaixa!
            svc_p = Mock()
            led_p = Mock()
            p_active = [True]

            def stop_p(action: str) -> None:
                svc_p(action)
                if action == "stop":
                    p_active[0] = False

            mon_p = HaMonitor(
                HaMonitorConfig("dds-pto", "primary", "127.0.0.1", 0, "", 10, 35, 1, ()),
                dir_p,
                storage_payload={"mode": "ssd", "uuid": "uuid-1"},
                version="1.5.0",
                commit="aaa",
                led=led_p,
                collector_probe=lambda: p_active[0],
                clock_probe=lambda: True,
                failover_config=FailoverConfig(enabled=True, auto_failover=False, fencing_enabled=True),
                lease_store=store,
                service_controller=stop_p,
            )
            demoted_cluster = mon_p.poll_once(now=t0 + timedelta(minutes=12))
            self.assertEqual(mon_p.effective_role, "standby")
            self.assertEqual(demoted_cluster["failover"]["state"], "DEMOTED_TO_STANDBY")
            svc_p.assert_called_once_with("stop")
            led_p.standby.assert_called_once()
            self.assertEqual(load_role_override(dir_p), "standby")


if __name__ == "__main__":
    unittest.main()

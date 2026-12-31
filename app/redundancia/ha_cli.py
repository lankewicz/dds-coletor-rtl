"""CLI administrativa do HA (Fase 3): status, claim, demote e simulação de pré-condições."""

from __future__ import annotations

import argparse
import json
import os
from pathlib import Path
import sys

from dotenv import load_dotenv

from caminhos import ENV_FILE, ROOT
from coletor import __version__ as DDS_VERSION
from coletor.armazenamento.data_storage import activate_storage, resolve_storage
from coletor.armazenamento.storage import load_json
from redundancia.fleet_agent import systemctl
from redundancia.fleet_control import default_node_id
from redundancia.ha_fencing import (
    FailoverConfig,
    FailoverController,
    LeaderLeaseStore,
    load_role_override,
    save_role_override,
)
from redundancia.ha_monitor import check_clock_synchronized


def _resolve_data_dir():
    selection = resolve_storage(
        os.getenv("FLEET_DATA_DIR"),
        os.getenv("DDS_EMPRESA_PADRAO", "ChicoEletro"),
        project_root=ROOT,
    )
    activate_storage(selection)
    return selection


def cmd_status() -> int:
    selection = _resolve_data_dir()
    data_dir = Path(selection.data_dir)
    cluster = load_json(data_dir / "rotalog" / "fleet" / "cluster-status.json", {})
    override = load_role_override(data_dir)
    lease_info: dict = {}
    try:
        snap = LeaderLeaseStore.from_environment(ROOT).read_lease()
        lease_info = {"status": snap.status, "generation": snap.generation, "lease": snap.lease, "error": snap.error}
    except Exception as exc:
        lease_info = {"status": "error", "error": str(exc)}
    output = {
        "nodeId": default_node_id(),
        "version": DDS_VERSION,
        "envRole": os.getenv("DDS_HA_ROLE", "primary"),
        "roleOverride": override,
        "storageMode": selection.mode,
        "storageUuid": selection.uuid,
        "clockSynchronized": check_clock_synchronized(),
        "gcsLease": lease_info,
        "cluster": cluster,
    }
    print(json.dumps(output, ensure_ascii=False, indent=2))
    return 0


def cmd_claim(force: bool) -> int:
    selection = _resolve_data_dir()
    node_id = default_node_id()
    store = LeaderLeaseStore.from_environment(ROOT)
    result = store.renew_or_acquire(node_id, DDS_VERSION, allow_takeover=force, force=force)
    if not result.acquired:
        print(json.dumps({"ok": False, "reason": result.reason, "currentLeader": result.current_leader, "epoch": result.epoch}, ensure_ascii=False, indent=2))
        return 1
    save_role_override(Path(selection.data_dir), "primary", reason=f"cli_claim:{result.reason}", epoch=result.epoch)
    print(json.dumps({"ok": True, "reason": result.reason, "epoch": result.epoch, "lease": result.lease}, ensure_ascii=False, indent=2))
    return 0


def cmd_demote(stop_service: bool) -> int:
    selection = _resolve_data_dir()
    if stop_service:
        systemctl("stop", check=False)
    save_role_override(Path(selection.data_dir), "standby", reason="cli_demote")
    print(json.dumps({"ok": True, "nodeId": default_node_id(), "effectiveRole": "standby", "stoppedService": stop_service}, ensure_ascii=False, indent=2))
    return 0


def cmd_simulate() -> int:
    selection = _resolve_data_dir()
    data_dir = Path(selection.data_dir)
    node_id = default_node_id()
    heartbeat = load_json(data_dir / "rotalog" / "fleet" / f"{node_id}-heartbeat.json", {})
    smart_status = ((heartbeat.get("health") or {}).get("disk") or {}).get("smart", {}).get("status")
    local_status = {
        "nodeId": node_id,
        "storageMode": selection.mode,
        "clockSynchronized": check_clock_synchronized(),
    }
    lease_store = LeaderLeaseStore.from_environment(ROOT)
    snap = lease_store.read_lease()
    controller = FailoverController(node_id, "standby", DDS_VERSION, FailoverConfig.from_env(), lease_store=lease_store)
    blockers = controller._precondition_blockers(local_status, snap, smart_status=smart_status)
    print(json.dumps({
        "nodeId": node_id,
        "version": DDS_VERSION,
        "storageMode": selection.mode,
        "smartStatus": smart_status,
        "clockSynchronized": local_status["clockSynchronized"],
        "gcsLeaseStatus": snap.status,
        "gcsLeader": snap.lease.get("leaderNodeId"),
        "gcsEpoch": snap.lease.get("epoch"),
        "gcsExpired": lease_store.is_expired(snap.lease) if snap.status == "ok" else True,
        "readyForPromotion": not blockers,
        "blockers": blockers,
    }, ensure_ascii=False, indent=2))
    return 0 if not blockers else 2


def main(argv: list[str] | None = None) -> int:
    load_dotenv(ENV_FILE)
    parser = argparse.ArgumentParser(description="CLI administrativa de Alta Disponibilidade do DDS (Fase 3).")
    sub = parser.add_subparsers(dest="command", required=True)
    sub.add_parser("status", help="Exibe estado local, replicação, cluster e lease no GCS.")
    claim = sub.add_parser("claim", help="Assume/inicializa o mandato de liderança no GCS para este nó.")
    claim.add_argument("--force", action="store_true", help="Força transferência de liderança (failback controlado).")
    demote = sub.add_parser("demote", help="Rebaixa este nó para standby.")
    demote.add_argument("--no-stop", action="store_true", help="Não interrompe rotalog.service automaticamente.")
    sub.add_parser("simulate", help="Verifica todas as pré-condições de promoção sem alterar nada.")

    args = parser.parse_args(argv)
    if args.command == "status":
        return cmd_status()
    if args.command == "claim":
        return cmd_claim(force=args.force)
    if args.command == "demote":
        return cmd_demote(stop_service=not args.no_stop)
    if args.command == "simulate":
        return cmd_simulate()
    return 1


if __name__ == "__main__":
    raise SystemExit(main())

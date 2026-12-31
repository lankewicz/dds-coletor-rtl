"""Coordenação, fencing via GCS (if_generation_match) e máquina de estados de failover (Fase 3).

Objetivos:
- Evitar split-brain com um registro único `control/leader.json.gz` no GCS contendo
  `leaderNodeId`, `epoch` monotônico, `leaseId`, `version` e `expiresAt`.
- Diferenciar explicitamente 'ok', 'missing' (404) e 'error' (falha de rede no GCS).
- Implementar janelas configuráveis (5 min verificação/pré-coleta local; 10 min pico / 35 min noturno).
- Iniciar em modo ensaio (`DDS_HA_AUTO_FAILOVER=false`) e nunca fazer failback automático cego.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
import os
from pathlib import Path
import re
from typing import Any, Callable
import uuid
from zoneinfo import ZoneInfo

from coletor.armazenamento.storage import load_json, write_json
from redundancia.fleet_control import FleetStore, parse_iso


TZ = ZoneInfo(os.getenv("DDS_TIMEZONE", "America/Sao_Paulo"))
SEMVER_RE = re.compile(r"^(\d+)\.(\d+)\.(\d+)")


def _utc_now(now: datetime | None = None) -> datetime:
    current = now or datetime.now(timezone.utc)
    if current.tzinfo is None:
        return current.replace(tzinfo=timezone.utc)
    return current.astimezone(timezone.utc)


def _iso_utc(dt: datetime) -> str:
    return dt.astimezone(timezone.utc).isoformat().replace("+00:00", "Z")


def parse_semver(value: str | None) -> tuple[int, int, int] | None:
    match = SEMVER_RE.match(str(value or "").strip())
    if not match:
        return None
    return int(match.group(1)), int(match.group(2)), int(match.group(3))


def versions_compatible(local_version: str | None, leader_version: str | None) -> bool:
    """Exige mesma MAJOR e impede que um standby mais antigo assuma de um líder mais novo."""
    if not leader_version:
        return True
    local = parse_semver(local_version)
    leader = parse_semver(leader_version)
    if local is None or leader is None:
        return False
    if local[0] != leader[0]:
        return False
    return (local[0], local[1]) >= (leader[0], leader[1])


def is_peak_window(now: datetime | None = None) -> bool:
    local = _utc_now(now).astimezone(TZ)
    return 7 <= local.hour < 20


def lease_ttl_seconds(
    now: datetime | None = None,
    *,
    peak_seconds: int = 600,
    offpeak_seconds: int = 2100,
) -> int:
    return peak_seconds if is_peak_window(now) else offpeak_seconds


@dataclass(frozen=True)
class LeaseSnapshot:
    status: str  # "ok" | "missing" | "error"
    lease: dict[str, Any] = field(default_factory=dict)
    generation: int | None = None
    error: str | None = None


@dataclass(frozen=True)
class LeaseResult:
    acquired: bool
    fenced: bool = False
    reason: str = ""
    lease: dict[str, Any] = field(default_factory=dict)
    current_leader: str | None = None
    epoch: int = 0


class LeaderLeaseStore:
    """Gerencia o registro atômico `control/leader.json.gz` no GCS via `if_generation_match`."""

    def __init__(
        self,
        gcs_store,
        blob_path: str,
        *,
        peak_ttl_seconds: int = 600,
        offpeak_ttl_seconds: int = 2100,
    ):
        self.gcs_store = gcs_store
        self.blob_path = blob_path.strip().lstrip("/")
        self.peak_ttl_seconds = max(60, int(peak_ttl_seconds))
        self.offpeak_ttl_seconds = max(120, int(offpeak_ttl_seconds))

    @classmethod
    def from_fleet_store(cls, fleet_store: FleetStore, **kwargs) -> "LeaderLeaseStore":
        return cls(fleet_store.store, f"{fleet_store.paths.control}/leader.json.gz", **kwargs)

    @classmethod
    def from_environment(cls, repo_root: Path | None = None, **kwargs) -> "LeaderLeaseStore":
        return cls.from_fleet_store(FleetStore.from_environment(repo_root), **kwargs)

    def read_lease(self) -> LeaseSnapshot:
        try:
            payload, generation, status = self.gcs_store.load_blob_with_generation(self.blob_path)
            if status == "ok" and isinstance(payload, dict) and payload.get("leaderNodeId"):
                return LeaseSnapshot(status="ok", lease=payload, generation=generation)
            if status == "missing" or (status == "ok" and not payload):
                return LeaseSnapshot(status="missing", lease={}, generation=0 if generation is None else generation)
            return LeaseSnapshot(status="error", lease={}, generation=None, error="gcs_read_failed")
        except Exception as exc:
            return LeaseSnapshot(status="error", lease={}, generation=None, error=str(exc))

    def is_expired(self, lease: dict[str, Any], now: datetime | None = None) -> bool:
        if not lease or not lease.get("leaderNodeId"):
            return True
        current = _utc_now(now)
        expires = parse_iso(lease.get("expiresAt"))
        if expires is not None:
            return current >= expires
        renewed = parse_iso(lease.get("renewedAt") or lease.get("acquiredAt"))
        if renewed is None:
            return True
        ttl = lease_ttl_seconds(
            current,
            peak_seconds=self.peak_ttl_seconds,
            offpeak_seconds=self.offpeak_ttl_seconds,
        )
        return (current - renewed).total_seconds() >= ttl

    def renew_or_acquire(
        self,
        node_id: str,
        version: str,
        *,
        allow_takeover: bool = False,
        force: bool = False,
        last_collection_at: str | None = None,
        now: datetime | None = None,
    ) -> LeaseResult:
        current = _utc_now(now)
        snap = self.read_lease()
        if snap.status == "error" or snap.generation is None:
            return LeaseResult(acquired=False, fenced=False, reason=snap.error or "gcs_error")

        ttl = lease_ttl_seconds(
            current,
            peak_seconds=self.peak_ttl_seconds,
            offpeak_seconds=self.offpeak_ttl_seconds,
        )
        expires_at = _iso_utc(current + timedelta(seconds=ttl))
        now_iso = _iso_utc(current)
        existing = snap.lease

        if snap.status == "missing":
            candidate = {
                "schemaVersion": 1,
                "leaderNodeId": node_id,
                "epoch": 1,
                "leaseId": uuid.uuid4().hex,
                "version": version,
                "acquiredAt": now_iso,
                "renewedAt": now_iso,
                "expiresAt": expires_at,
                "lastCollectionAt": last_collection_at,
            }
            reason_ok = "acquired_initial"
        elif str(existing.get("leaderNodeId") or "").strip().lower() == node_id.strip().lower():
            candidate = {
                **existing,
                "schemaVersion": 1,
                "leaderNodeId": node_id,
                "epoch": max(1, int(existing.get("epoch") or 1)),
                "leaseId": existing.get("leaseId") or uuid.uuid4().hex,
                "version": version,
                "renewedAt": now_iso,
                "expiresAt": expires_at,
                "lastCollectionAt": last_collection_at or existing.get("lastCollectionAt"),
            }
            reason_ok = "renewed"
        else:
            other_leader = str(existing.get("leaderNodeId") or "")
            other_epoch = int(existing.get("epoch") or 1)
            if not allow_takeover and not force:
                return LeaseResult(
                    acquired=False,
                    fenced=True,
                    reason="fenced_by_other_leader",
                    lease=existing,
                    current_leader=other_leader,
                    epoch=other_epoch,
                )
            if not force and not self.is_expired(existing, current):
                return LeaseResult(
                    acquired=False,
                    fenced=True,
                    reason="lease_still_active",
                    lease=existing,
                    current_leader=other_leader,
                    epoch=other_epoch,
                )
            if not force and not versions_compatible(version, existing.get("version")):
                return LeaseResult(
                    acquired=False,
                    fenced=False,
                    reason="incompatible_version",
                    lease=existing,
                    current_leader=other_leader,
                    epoch=other_epoch,
                )
            candidate = {
                "schemaVersion": 1,
                "leaderNodeId": node_id,
                "epoch": other_epoch + 1,
                "leaseId": uuid.uuid4().hex,
                "version": version,
                "acquiredAt": now_iso,
                "renewedAt": now_iso,
                "expiresAt": expires_at,
                "previousLeaderNodeId": other_leader,
                "lastCollectionAt": last_collection_at,
            }
            reason_ok = "force_transferred" if force else "promoted"

        try:
            ok, _ = self.gcs_store.save_blob_if_generation_match(self.blob_path, candidate, snap.generation)
        except Exception as exc:
            return LeaseResult(acquired=False, fenced=False, reason=f"gcs_write_error:{exc}")

        if not ok:
            return LeaseResult(acquired=False, fenced=False, reason="race_lost")
        return LeaseResult(
            acquired=True,
            fenced=False,
            reason=reason_ok,
            lease=candidate,
            current_leader=node_id,
            epoch=int(candidate["epoch"]),
        )


@dataclass(frozen=True)
class FailoverConfig:
    enabled: bool = True
    auto_failover: bool = False
    fencing_enabled: bool = False
    shadow_collect_enabled: bool = True
    verify_after_seconds: int = 300
    promote_peak_seconds: int = 600
    promote_offpeak_seconds: int = 2100
    gcs_check_interval_seconds: int = 60
    shadow_interval_seconds: int = 180

    @classmethod
    def from_env(cls) -> "FailoverConfig":
        def _flag(name: str, default: str) -> bool:
            return os.getenv(name, default).strip().lower() in {"1", "true", "yes", "sim", "on"}

        return cls(
            enabled=_flag("DDS_HA_FAILOVER_ENABLED", "true"),
            auto_failover=_flag("DDS_HA_AUTO_FAILOVER", "false"),
            fencing_enabled=_flag("DDS_HA_FENCING_ENABLED", "false"),
            shadow_collect_enabled=_flag("DDS_HA_SHADOW_COLLECT", "true"),
            verify_after_seconds=max(30, int(os.getenv("DDS_HA_VERIFY_AFTER_SECONDS", "300"))),
            promote_peak_seconds=max(60, int(os.getenv("DDS_HA_PROMOTE_PEAK_SECONDS", "600"))),
            promote_offpeak_seconds=max(120, int(os.getenv("DDS_HA_PROMOTE_OFFPEAK_SECONDS", "2100"))),
            gcs_check_interval_seconds=max(15, int(os.getenv("DDS_HA_GCS_CHECK_INTERVAL_SECONDS", "60"))),
            shadow_interval_seconds=max(60, int(os.getenv("DDS_HA_SHADOW_INTERVAL_SECONDS", "180"))),
        )


def load_role_override(data_dir: Path) -> str | None:
    payload = load_json(Path(data_dir) / "rotalog" / "fleet" / "ha-role-state.json", {})
    role = str(payload.get("effectiveRole") or "").strip().lower()
    return role if role in {"primary", "standby"} else None


def save_role_override(data_dir: Path, role: str, *, reason: str, epoch: int = 0) -> None:
    write_json(
        Path(data_dir) / "rotalog" / "fleet" / "ha-role-state.json",
        {
            "schemaVersion": 1,
            "effectiveRole": role,
            "reason": reason,
            "epoch": epoch,
            "updatedAt": _iso_utc(_utc_now()),
        },
    )


class FailoverController:
    """Máquina de estados do failover (sem promoção cega e sem failback automático)."""

    def __init__(
        self,
        node_id: str,
        initial_role: str,
        version: str,
        config: FailoverConfig,
        *,
        lease_store: LeaderLeaseStore | None = None,
        on_promote: Callable[[LeaseResult], None] | None = None,
        on_demote: Callable[[LeaseSnapshot], None] | None = None,
        on_shadow_collect: Callable[[], dict | None] | None = None,
    ):
        self.node_id = node_id
        self.effective_role = initial_role if initial_role in {"primary", "standby"} else "primary"
        self.version = version
        self.config = config
        self.lease_store = lease_store
        self._on_promote = on_promote
        self._on_demote = on_demote
        self._on_shadow_collect = on_shadow_collect

        self._primary_missing_since: datetime | None = None
        self._last_gcs_check: datetime | None = None
        self._last_lease_snap: LeaseSnapshot | None = None
        self._last_shadow_at: datetime | None = None
        self._last_shadow_result: dict | None = None
        self._state: str = "PRIMARY_ACTIVE" if self.effective_role == "primary" else "STANDBY_OK"
        self._last_event: str | None = None

    def _check_gcs_if_due(self, now: datetime, *, force: bool = False) -> LeaseSnapshot | None:
        if self.lease_store is None:
            return None
        if (
            not force
            and self._last_gcs_check is not None
            and (now - self._last_gcs_check).total_seconds() < self.config.gcs_check_interval_seconds
        ):
            return self._last_lease_snap
        snap = self.lease_store.read_lease()
        self._last_gcs_check = now
        self._last_lease_snap = snap
        return snap

    def _precondition_blockers(
        self,
        local_status: dict,
        lease_snap: LeaseSnapshot | None,
        *,
        smart_status: str | None = None,
    ) -> list[str]:
        blockers: list[str] = []
        if local_status.get("clockSynchronized") is False:
            blockers.append("CLOCK_NOT_SYNCHRONIZED")
        elif local_status.get("clockSynchronized") is None:
            blockers.append("CLOCK_SYNC_UNKNOWN")
        if local_status.get("storageMode") != "ssd":
            blockers.append("STORAGE_NOT_SSD")
        if str(smart_status or "").lower() == "failing":
            blockers.append("SSD_SMART_FAILING")
        if lease_snap is None or lease_snap.status == "error":
            blockers.append("GCS_UNREACHABLE")
        elif lease_snap.status == "ok":
            if not versions_compatible(self.version, lease_snap.lease.get("version")):
                blockers.append("VERSION_INCOMPATIBLE")
        return blockers

    def _build_report(
        self,
        now: datetime,
        *,
        primary_missing_seconds: float = 0.0,
        blockers: list[str] | None = None,
        dry_run_would_promote: bool = False,
    ) -> dict:
        lease = (self._last_lease_snap.lease if self._last_lease_snap else {}) or {}
        return {
            "state": self._state,
            "effectiveRole": self.effective_role,
            "autoFailover": self.config.auto_failover,
            "fencingEnabled": self.config.fencing_enabled,
            "primaryMissingSeconds": round(max(0.0, primary_missing_seconds), 1),
            "verifyAfterSeconds": self.config.verify_after_seconds,
            "promoteAfterSeconds": lease_ttl_seconds(
                now,
                peak_seconds=self.config.promote_peak_seconds,
                offpeak_seconds=self.config.promote_offpeak_seconds,
            ),
            "leaseStatus": self._last_lease_snap.status if self._last_lease_snap else None,
            "leaseLeader": lease.get("leaderNodeId"),
            "leaseEpoch": lease.get("epoch"),
            "leaseExpiresAt": lease.get("expiresAt"),
            "blockers": list(blockers or []),
            "dryRunWouldPromote": dry_run_would_promote,
            "lastShadowAt": _iso_utc(self._last_shadow_at) if self._last_shadow_at else None,
            "lastEvent": self._last_event,
        }

    def evaluate(
        self,
        local_status: dict,
        peer_entries: list[dict],
        *,
        smart_status: str | None = None,
        now: datetime | None = None,
    ) -> dict:
        current = _utc_now(now)
        if not self.config.enabled:
            return self._build_report(current)

        # ---- Papel atual: PRIMARY ----
        if self.effective_role == "primary":
            self._primary_missing_since = None
            snap = self._check_gcs_if_due(current) if self.config.fencing_enabled else None
            if snap is not None and snap.status == "ok":
                leader = str(snap.lease.get("leaderNodeId") or "")
                if leader and leader.lower() != self.node_id.lower():
                    # Outro nó assumiu a liderança no GCS: rebaixamento imediato anti-split-brain!
                    self._state = "DEMOTED_TO_STANDBY"
                    self.effective_role = "standby"
                    self._last_event = f"Rebaixado automaticamente: lider atual no GCS e {leader} (epoch {snap.lease.get('epoch')})"
                    if self._on_demote is not None:
                        self._on_demote(snap)
                    return self._build_report(current)
            self._state = "PRIMARY_ACTIVE"
            return self._build_report(current)

        # ---- Papel atual: STANDBY ----
        primary_online = any(
            str(entry.get("role") or "").lower() == "primary"
            and str(entry.get("status") or "").lower() == "online"
            for entry in peer_entries
        )
        if primary_online:
            self._primary_missing_since = None
            self._state = "STANDBY_OK"
            return self._build_report(current)

        # Nenhum primário online no heartbeat direto.
        if self._primary_missing_since is None:
            self._primary_missing_since = current
        missing_seconds = (current - self._primary_missing_since).total_seconds()

        if missing_seconds < self.config.verify_after_seconds:
            self._state = "STANDBY_WAITING"
            return self._build_report(current, primary_missing_seconds=missing_seconds)

        # >= 5 minutos sem heartbeat direto: verifica o registro de liderança no GCS.
        snap = self._check_gcs_if_due(current, force=(self._last_lease_snap is None))
        if snap is None or snap.status == "error":
            self._state = "STANDBY_GCS_UNREACHABLE"
            return self._build_report(
                current,
                primary_missing_seconds=missing_seconds,
                blockers=["GCS_UNREACHABLE"],
            )

        if snap.status == "ok" and not self.lease_store.is_expired(snap.lease, current):
            self._state = "STANDBY_TAILSCALE_PEER_LOST"
            self._last_event = (
                f"Primario {snap.lease.get('leaderNodeId')} segue ativo no GCS "
                f"(expira em {snap.lease.get('expiresAt')}); failover bloqueado"
            )
            return self._build_report(
                current,
                primary_missing_seconds=missing_seconds,
                blockers=["PRIMARY_ACTIVE_IN_GCS"],
            )

        # GCS confirma que o mandato expirou (ou não existe).
        promote_threshold = lease_ttl_seconds(
            current,
            peak_seconds=self.config.promote_peak_seconds,
            offpeak_seconds=self.config.promote_offpeak_seconds,
        )

        # Entre 5 min e 10/35 min: executa pré-coleta local isolada (sem Firebase).
        if missing_seconds < promote_threshold:
            self._state = "STANDBY_SHADOW_COLLECTING"
            if (
                self.config.shadow_collect_enabled
                and self._on_shadow_collect is not None
                and (
                    self._last_shadow_at is None
                    or (current - self._last_shadow_at).total_seconds() >= self.config.shadow_interval_seconds
                )
            ):
                self._last_shadow_at = current
                self._last_shadow_result = self._on_shadow_collect()
            return self._build_report(current, primary_missing_seconds=missing_seconds)

        # >= 10 min (pico) ou >= 35 min (noturno) + mandato expirado no GCS: avalia promoção.
        blockers = self._precondition_blockers(local_status, snap, smart_status=smart_status)
        if blockers:
            self._state = "STANDBY_PROMOTION_BLOCKED"
            self._last_event = f"Promocao bloqueada por pre-condicoes: {', '.join(blockers)}"
            return self._build_report(
                current,
                primary_missing_seconds=missing_seconds,
                blockers=blockers,
            )

        if not self.config.auto_failover:
            self._state = "STANDBY_DRY_RUN_WOULD_PROMOTE"
            self._last_event = (
                "Modo ensaio (DDS_HA_AUTO_FAILOVER=false): todas as pre-condicoes OK; "
                "promoveria este no se automatico estivesse ativo"
            )
            return self._build_report(
                current,
                primary_missing_seconds=missing_seconds,
                dry_run_would_promote=True,
            )

        # Promoção real: exige aquisição atômica do epoch + 1 no GCS via if_generation_match!
        result = self.lease_store.renew_or_acquire(
            self.node_id,
            self.version,
            allow_takeover=True,
            last_collection_at=local_status.get("lastCollectedAt"),
            now=current,
        )
        if not result.acquired:
            self._state = "STANDBY_PROMOTION_FAILED"
            self._last_event = f"Aquisicao do mandato recusada pelo GCS: {result.reason}"
            return self._build_report(
                current,
                primary_missing_seconds=missing_seconds,
                blockers=[result.reason],
            )

        self.effective_role = "primary"
        self._primary_missing_since = None
        self._last_lease_snap = LeaseSnapshot(status="ok", lease=result.lease, generation=None)
        self._state = "PROMOTED_PRIMARY"
        self._last_event = f"Promovido a primario com epoch {result.epoch}"
        if self._on_promote is not None:
            self._on_promote(result)
        return self._build_report(current)

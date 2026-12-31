"""Monitor de alta disponibilidade (Fase 1): heartbeat direto via Tailscale e LED standby.

Não executa promoção ou failover automático; apenas troca status a cada 10 s entre os
Orange Pis, grava `rotalog/fleet/cluster-status.json` para a TUI e controla o LED
alternado verde/vermelho quando o nó está em papel `standby` com o coletor parado.
"""

from __future__ import annotations

import argparse
from dataclasses import dataclass
from datetime import datetime, timezone
import hmac
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
import logging
import os
from pathlib import Path
import signal
import subprocess
import sys
import threading
import time
from typing import Callable
from urllib.error import HTTPError, URLError
from urllib.parse import parse_qs, urlsplit
from urllib.request import Request, urlopen

from dotenv import load_dotenv

from caminhos import ENV_FILE, ROOT
from coletor import __version__ as DDS_VERSION
from coletor.armazenamento.data_storage import activate_storage, assert_available, resolve_storage
from coletor.armazenamento.storage import load_json, write_json
from coletor.infraestrutura.led import ProcessingLed
from redundancia.fleet_agent import current_commit, service_is_active, systemctl
from redundancia.fleet_control import default_node_id, parse_iso, utc_now_iso
from redundancia.ha_fencing import (
    FailoverConfig,
    FailoverController,
    LeaderLeaseStore,
    LeaseResult,
    LeaseSnapshot,
    load_role_override,
    save_role_override,
)
from redundancia.replication import (
    CHUNK_SIZE,
    ReplicationApplier,
    ReplicationCatalog,
    safe_resolve_under,
)


LOG = logging.getLogger("dds-ha-monitor")
DEFAULT_PORT = 8765


@dataclass(frozen=True)
class PeerTarget:
    node_id: str
    host: str
    port: int = DEFAULT_PORT

    @property
    def url(self) -> str:
        return f"http://{self.host}:{self.port}/heartbeat"


@dataclass(frozen=True)
class HaMonitorConfig:
    node_id: str
    role: str
    bind: str
    port: int
    token: str
    interval_seconds: float
    stale_after_seconds: int
    http_timeout_seconds: float
    peers: tuple[PeerTarget, ...]
    replication_enabled: bool = True
    replication_interval_seconds: float = 30.0
    replication_batch_limit: int = 200

    @classmethod
    def from_env(cls) -> "HaMonitorConfig":
        role = os.getenv("DDS_HA_ROLE", "primary").strip().lower()
        if role not in {"primary", "standby"}:
            role = "primary"
        interval = max(2.0, float(os.getenv("DDS_HA_INTERVAL_SECONDS", "10")))
        stale_default = max(35, int(interval * 3.5))
        stale_after = max(15, int(os.getenv("DDS_HA_STALE_AFTER_SECONDS", str(stale_default))))
        port = int(os.getenv("DDS_HA_PORT", str(DEFAULT_PORT)))
        timeout = max(0.5, float(os.getenv("DDS_HA_HTTP_TIMEOUT_SECONDS", "3")))
        repl_enabled = os.getenv("DDS_HA_REPLICATION_ENABLED", "true").strip().lower() in {
            "1", "true", "yes", "sim", "on",
        }
        repl_interval = max(5.0, float(os.getenv("DDS_HA_REPLICATION_INTERVAL_SECONDS", "30")))
        repl_batch = max(10, min(1000, int(os.getenv("DDS_HA_REPLICATION_BATCH_LIMIT", "200"))))
        return cls(
            node_id=default_node_id(),
            role=role,
            bind=os.getenv("DDS_HA_BIND", "0.0.0.0").strip() or "0.0.0.0",
            port=port,
            token=os.getenv("DDS_HA_TOKEN", "").strip(),
            interval_seconds=interval,
            stale_after_seconds=stale_after,
            http_timeout_seconds=timeout,
            peers=tuple(parse_peers(os.getenv("DDS_HA_PEERS", ""))),
            replication_enabled=repl_enabled,
            replication_interval_seconds=repl_interval,
            replication_batch_limit=repl_batch,
        )


def parse_peers(raw: str) -> list[PeerTarget]:
    """Lê `DDS_HA_PEERS` no formato `dds-02=100.119.220.56:8765,dds-03=100.x.y.z`."""
    peers: list[PeerTarget] = []
    seen: set[str] = set()
    for chunk in str(raw or "").split(","):
        item = chunk.strip()
        if not item:
            continue
        if "=" in item:
            name, endpoint = item.split("=", 1)
            node_id = name.strip()
            endpoint = endpoint.strip()
        else:
            endpoint = item
            node_id = ""
        endpoint = endpoint.removeprefix("http://").removeprefix("https://").split("/", 1)[0]
        if not endpoint:
            continue
        if ":" in endpoint:
            host, raw_port = endpoint.rsplit(":", 1)
            try:
                port = int(raw_port)
            except ValueError:
                continue
        else:
            host, port = endpoint, DEFAULT_PORT
        host = host.strip()
        if not host:
            continue
        node_id = node_id or host
        if node_id.lower() in seen:
            continue
        seen.add(node_id.lower())
        peers.append(PeerTarget(node_id=node_id, host=host, port=port))
    return peers


def check_clock_synchronized() -> bool | None:
    """Consulta se o relógio do Linux está sincronizado via NTP (proteção contra RTC 1970)."""
    if not sys.platform.startswith("linux"):
        return None
    try:
        result = subprocess.run(
            ["timedatectl", "show", "-p", "NTPSynchronized", "--value"],
            capture_output=True,
            text=True,
            timeout=3,
            check=False,
        )
    except (OSError, subprocess.SubprocessError):
        return None
    if result.returncode != 0:
        return None
    value = result.stdout.strip().lower()
    if value in {"yes", "true", "1"}:
        return True
    if value in {"no", "false", "0"}:
        return False
    return None


def _combine_overall(base_overall: str, issues: list[dict]) -> str:
    severities = {str(item.get("severity") or "").lower() for item in issues if isinstance(item, dict)}
    if "critical" in severities or base_overall == "critical":
        return "critical"
    if "warning" in severities or base_overall == "warning":
        return "warning"
    return "healthy"


class HaMonitor:
    """Coordena o servidor HTTP de heartbeat, consultas aos pares, arquivo de cluster e LED standby."""

    def __init__(
        self,
        config: HaMonitorConfig,
        data_dir: Path,
        *,
        storage_payload: dict | None = None,
        storage_selection=None,
        version: str = DDS_VERSION,
        commit: str | None = None,
        led: ProcessingLed | None = None,
        collector_probe: Callable[[], bool | None] | None = None,
        clock_probe: Callable[[], bool | None] | None = None,
        failover_config: FailoverConfig | None = None,
        lease_store: LeaderLeaseStore | None = None,
        service_controller: Callable[[str], None] | None = None,
        shadow_collector: Callable[[], dict | None] | None = None,
    ):
        self.config = config
        self.data_dir = Path(data_dir)
        self.storage_payload = dict(storage_payload or {})
        self.storage_selection = storage_selection
        self.version = version
        self.commit = commit if commit is not None else (current_commit() or "")[:12]
        self.led = led if led is not None else ProcessingLed()
        self._collector_probe = collector_probe or self._default_collector_probe
        self._clock_probe = clock_probe or check_clock_synchronized
        self._service_controller = service_controller or self._default_service_controller
        self._shadow_collector = shadow_collector or self._default_shadow_collect
        self.failover_config = failover_config if failover_config is not None else FailoverConfig.from_env()

        override = (
            load_role_override(self.data_dir)
            if (self.failover_config.auto_failover or self.failover_config.fencing_enabled)
            else None
        )
        self._effective_role = override or self.config.role

        self._lock = threading.Lock()
        self._stop = threading.Event()
        self._led_active = False
        self._clock_cache: tuple[float, bool | None] = (0.0, None)
        self._index_cache: tuple[int | None, str | None] = (None, None)
        self._peer_memory: dict[str, dict] = {}
        self._last_local_status: dict = {}
        self._last_cluster_payload: dict = {}
        self._last_replication_summary: dict = {}
        self._last_failover_report: dict = {}
        self._last_smart_status: str | None = None
        self._catalog: ReplicationCatalog | None = (
            ReplicationCatalog(self.data_dir)
            if self.config.replication_enabled and self._effective_role == "primary"
            else None
        )
        self._applier: ReplicationApplier | None = (
            ReplicationApplier(self.data_dir)
            if self.config.replication_enabled and self._effective_role == "standby"
            else None
        )
        self._failover = FailoverController(
            self.config.node_id,
            self._effective_role,
            self.version,
            self.failover_config,
            lease_store=lease_store,
            on_promote=self._handle_promote,
            on_demote=self._handle_demote,
            on_shadow_collect=self._shadow_collector,
        )
        self._server: ThreadingHTTPServer | None = None
        self._server_thread: threading.Thread | None = None
        self._replication_thread: threading.Thread | None = None

    @property
    def effective_role(self) -> str:
        return self._effective_role

    @staticmethod
    def _default_service_controller(action: str) -> None:
        if action in {"start", "stop", "restart"}:
            systemctl(action, check=(action == "start"))

    def _default_shadow_collect(self) -> dict | None:
        """Executa pré-coleta isolada sem Firebase em diretório próprio (não altera a base oficial)."""
        shadow_dir = self.data_dir / "rotalog" / "fleet" / "shadow"
        try:
            shadow_dir.mkdir(parents=True, exist_ok=True)
            result = subprocess.run(
                [sys.executable, "-B", str(ROOT / "main.py"), "--once", "--no-firebase", "--output-dir", str(shadow_dir)],
                cwd=ROOT,
                capture_output=True,
                text=True,
                timeout=120,
                check=False,
            )
            ok = result.returncode == 0
            LOG.info("Pre-coleta isolada (shadow) finalizada: ok=%s code=%d", ok, result.returncode)
            return {"ok": ok, "returncode": result.returncode}
        except (OSError, subprocess.SubprocessError) as exc:
            LOG.warning("Pre-coleta isolada (shadow) falhou: %s", exc)
            return {"ok": False, "error": str(exc)}

    def _handle_promote(self, result: LeaseResult) -> None:
        LOG.warning("PROMOCAO HA: assumindo papel PRIMARY (epoch=%d, motivo=%s)", result.epoch, result.reason)
        self._effective_role = "primary"
        save_role_override(self.data_dir, "primary", reason=f"promoted:{result.reason}", epoch=result.epoch)
        if self._led_active:
            self.led.stop_animation()
            self._led_active = False
        if self.config.replication_enabled:
            self._applier = None
            if self._catalog is None:
                self._catalog = ReplicationCatalog(self.data_dir)
        self._service_controller("start")

    def _handle_demote(self, snap: LeaseSnapshot) -> None:
        leader = snap.lease.get("leaderNodeId")
        epoch = int(snap.lease.get("epoch") or 0)
        LOG.error("REBAIXAMENTO HA (anti-split-brain): lider no GCS e %s (epoch=%d); parando coletor local.", leader, epoch)
        self._effective_role = "standby"
        self._service_controller("stop")
        save_role_override(self.data_dir, "standby", reason=f"demoted_by:{leader}", epoch=epoch)
        if self.config.replication_enabled:
            self._catalog = None
            if self._applier is None:
                self._applier = ReplicationApplier(self.data_dir)

    @staticmethod
    def _default_collector_probe() -> bool | None:
        try:
            return service_is_active()
        except (OSError, RuntimeError, subprocess.SubprocessError):
            return None

    def _get_clock_sync(self) -> bool | None:
        now_mono = time.monotonic()
        cached_at, cached_value = self._clock_cache
        if cached_at > 0 and now_mono - cached_at < 60:
            return cached_value
        value = self._clock_probe()
        self._clock_cache = (now_mono, value)
        return value

    def _get_last_collected_at(self) -> str | None:
        index_path = self.data_dir / "rotalog" / "equipes" / "current" / "index.json.gz"
        try:
            mtime = index_path.stat().st_mtime_ns
        except OSError:
            return None
        cached_mtime, cached_value = self._index_cache
        if cached_mtime == mtime:
            return cached_value
        payload = load_json(index_path, {})
        value = payload.get("lastCollectedAt") if isinstance(payload, dict) else None
        self._index_cache = (mtime, str(value) if value else None)
        return self._index_cache[1]

    def build_local_status(self) -> dict:
        heartbeat_path = self.data_dir / "rotalog" / "fleet" / f"{self.config.node_id}-heartbeat.json"
        heartbeat = load_json(heartbeat_path, {})
        health = dict(heartbeat.get("health") or {}) if isinstance(heartbeat, dict) else {}
        self._last_smart_status = ((health.get("disk") or {}).get("smart") or {}).get("status")
        runtime = load_json(self.data_dir / "rotalog" / "logs" / "runtime-status.json", {})
        collector_active = self._collector_probe()
        clock_sync = self._get_clock_sync()
        last_collected_at = self._get_last_collected_at()

        raw_issues = [
            dict(item) if isinstance(item, dict) else {"code": str(item), "severity": "warning"}
            for item in (health.get("issues") or [])
        ]
        # Reavalia issues ligados ao papel real do nó (standby parado é saudável).
        issues = [
            item for item in raw_issues
            if item.get("code") not in {"COLLECTOR_INACTIVE", "STANDBY_COLLECTOR_ACTIVE", "COLLECTOR_STATUS_UNKNOWN"}
        ]
        if self._effective_role == "standby":
            if collector_active is True:
                issues.append({"code": "STANDBY_COLLECTOR_ACTIVE", "severity": "critical"})
        else:
            if collector_active is False:
                issues.append({"code": "COLLECTOR_INACTIVE", "severity": "critical"})
        if clock_sync is False:
            issues.append({"code": "CLOCK_NOT_SYNCHRONIZED", "severity": "warning"})

        hb_stamp = parse_iso(heartbeat.get("heartbeatAt")) if isinstance(heartbeat, dict) else None
        if hb_stamp is not None and (datetime.now(timezone.utc) - hb_stamp).total_seconds() > 300:
            if not any(item.get("code") == "HEARTBEAT_DESATUALIZADO" for item in issues):
                issues.append({"code": "HEARTBEAT_DESATUALIZADO", "severity": "warning"})

        replication = self.replication_summary()
        if replication and replication.get("lastError"):
            issues.append({"code": "REPLICATION_ERROR", "severity": "warning"})

        base_overall = "healthy"
        if health.get("disk", {}).get("error"):
            base_overall = "critical"
        overall = _combine_overall(base_overall, issues)

        storage_info = self.storage_payload or (health.get("storage") or {})
        payload = {
            "schemaVersion": 1,
            "nodeId": self.config.node_id,
            "role": self._effective_role,
            "status": "online",
            "version": self.version,
            "commit": self.commit,
            "heartbeatAt": utc_now_iso(),
            "overall": overall,
            "collectorActive": collector_active,
            "collectorPhase": runtime.get("phase") if isinstance(runtime, dict) else None,
            "lastCollectedAt": last_collected_at,
            "storageMode": storage_info.get("mode"),
            "storageUuid": storage_info.get("uuid"),
            "clockSynchronized": clock_sync,
            "issues": [item.get("code") for item in issues if item.get("code")],
        }
        if replication:
            payload["replication"] = replication
        with self._lock:
            self._last_local_status = payload
        return payload

    def replication_summary(self) -> dict:
        if not self.config.replication_enabled:
            return {}
        with self._lock:
            if self._last_replication_summary:
                return dict(self._last_replication_summary)
        if self._catalog is not None:
            return self._catalog.summary()
        if self._applier is not None:
            return self._applier.summary()
        return {}

    def _select_replication_source(self) -> PeerTarget | None:
        if not self.config.peers:
            return None
        for peer in self.config.peers:
            mem = self._peer_memory.get(peer.node_id) or {}
            if mem.get("role") == "primary":
                return peer
        return self.config.peers[0] if len(self.config.peers) == 1 else None

    def replicate_once(self) -> dict | None:
        """Executa um ciclo de scan (primary) ou sincronização incremental (standby)."""
        if not self.config.replication_enabled:
            return None
        if self.storage_selection is not None:
            assert_available(self.storage_selection)

        if self._effective_role == "primary" and self._catalog is not None:
            result = self._catalog.scan(stop_event=self._stop)
            with self._lock:
                self._last_replication_summary = {
                    "mode": "source",
                    "catalogId": result["catalogId"],
                    "latestRevision": result["latestRevision"],
                    "trackedFiles": result["trackedFiles"],
                    "lastScanAt": result["lastScanAt"],
                }
            if result["updatedFiles"] or result["deletedFiles"]:
                LOG.info(
                    "Catalogo HA atualizado: rev=%d rastreados=%d atualizados=%d removidos=%d",
                    result["latestRevision"],
                    result["trackedFiles"],
                    result["updatedFiles"],
                    result["deletedFiles"],
                )
            return result

        if self._effective_role == "standby" and self._applier is not None:
            collector_active = self._collector_probe()
            if collector_active is True:
                paused = {
                    **self._applier.summary(),
                    "paused": True,
                    "reason": "collector_active",
                }
                with self._lock:
                    self._last_replication_summary = paused
                LOG.warning("Replicacao pausada: coletor ativo em no standby.")
                return paused

            source = self._select_replication_source()
            if source is None:
                return None

            base_url = f"http://{source.host}:{source.port}"
            result = self._applier.sync_from_source(
                base_url,
                source_node_id=source.node_id,
                token=self.config.token,
                timeout=max(10.0, self.config.http_timeout_seconds * 5),
                batch_limit=self.config.replication_batch_limit,
                storage_selection=self.storage_selection,
            )
            with self._lock:
                self._last_replication_summary = {
                    key: value
                    for key, value in result.items()
                    if key not in {"batchApplied", "batchMatched", "batchDeleted", "batchBytes", "hasMore"}
                }
            if result.get("lastError"):
                LOG.warning("Replicacao de %s com erro: %s", source.node_id, result["lastError"])
            elif result.get("batchApplied") or result.get("batchDeleted"):
                LOG.info(
                    "Replicacao de %s: rev=%d/%d aplicados=%d ja_iguais=%d removidos=%d bytes=%d",
                    source.node_id,
                    result["appliedRevision"],
                    result["sourceRevision"],
                    result["batchApplied"],
                    result["batchMatched"],
                    result["batchDeleted"],
                    result["batchBytes"],
                )
            return result

        return None

    def _sync_led(self, collector_active: bool | None) -> None:
        """Mantém alternância verde/vermelho somente em standby com coletor parado."""
        if self._effective_role == "standby" and collector_active is False:
            if not self._led_active:
                self.led.standby()
                self._led_active = True
            return
        if self._led_active:
            # Não apaga os LEDs se o coletor assumiu; apenas libera a thread de standby.
            if collector_active is True:
                self.led.stop_animation()
            else:
                self.led.off()
            self._led_active = False

    def _probe_peer(self, peer: PeerTarget, local_version: str) -> dict:
        headers = {"Accept": "application/json"}
        if self.config.token:
            headers["X-DDS-HA-Token"] = self.config.token
        request = Request(peer.url, headers=headers, method="GET")
        started = time.perf_counter()
        try:
            with urlopen(request, timeout=self.config.http_timeout_seconds) as response:
                body = response.read().decode("utf-8")
            latency_ms = round((time.perf_counter() - started) * 1000, 1)
            payload = json.loads(body)
            if not isinstance(payload, dict):
                raise ValueError("Resposta invalida")
            node_id = str(payload.get("nodeId") or peer.node_id).strip() or peer.node_id
            role = str(payload.get("role") or "standby").strip().lower()
            overall = str(payload.get("overall") or "healthy").strip().lower()
            peer_version = str(payload.get("version") or "").strip()
            issues = list(payload.get("issues") or [])
            if peer_version and local_version and peer_version != local_version:
                if "VERSION_MISMATCH" not in issues:
                    issues.append("VERSION_MISMATCH")
                if overall == "healthy":
                    overall = "warning"
            entry = {
                "nodeId": node_id,
                "role": role,
                "status": "online",
                "overall": overall,
                "version": peer_version or None,
                "commit": payload.get("commit"),
                "collectorActive": payload.get("collectorActive"),
                "lastCollectedAt": payload.get("lastCollectedAt"),
                "clockSynchronized": payload.get("clockSynchronized"),
                "heartbeatAt": payload.get("heartbeatAt") or utc_now_iso(),
                "latencyMs": latency_ms,
                "issues": issues,
                "endpoint": f"{peer.host}:{peer.port}",
            }
            if isinstance(payload.get("replication"), dict):
                entry["replication"] = payload["replication"]
            self._peer_memory[peer.node_id] = dict(entry)
            return entry
        except (HTTPError, URLError, OSError, TimeoutError, ValueError, json.JSONDecodeError) as exc:
            previous = self._peer_memory.get(peer.node_id) or {}
            return {
                "nodeId": previous.get("nodeId") or peer.node_id,
                "role": previous.get("role") or ("primary" if self._effective_role == "standby" else "standby"),
                "status": "offline",
                "overall": "unknown",
                "version": previous.get("version"),
                "heartbeatAt": previous.get("heartbeatAt"),
                "lastSeenAt": previous.get("heartbeatAt"),
                "error": str(exc),
                "issues": ["PEER_UNREACHABLE"],
                "endpoint": f"{peer.host}:{peer.port}",
            }

    def poll_once(self, *, now: datetime | None = None) -> dict:
        if self.storage_selection is not None:
            assert_available(self.storage_selection)
        local = self.build_local_status()

        peer_entries: list[dict] = []
        for peer in self.config.peers:
            if peer.node_id.lower() == self.config.node_id.lower():
                continue
            peer_entries.append(self._probe_peer(peer, self.version))

        failover_report = self._failover.evaluate(
            local,
            peer_entries,
            smart_status=self._last_smart_status,
            now=now,
        )
        with self._lock:
            self._last_failover_report = failover_report

        if local.get("role") != self._effective_role:
            local = self.build_local_status()

        self._sync_led(local.get("collectorActive"))

        local_entry = {
            **local,
            "latencyMs": 0.0,
        }
        nodes = [local_entry, *peer_entries]

        role_order = {"primary": 0, "standby": 1}
        nodes.sort(key=lambda item: (role_order.get(str(item.get("role")), 5), str(item.get("nodeId")).lower()))

        cluster_payload = {
            "schemaVersion": 1,
            "updatedAt": utc_now_iso(),
            "staleAfterSeconds": self.config.stale_after_seconds,
            "localNodeId": self.config.node_id,
            "localRole": self._effective_role,
            "localVersion": self.version,
            "failover": failover_report,
            "nodes": nodes,
        }
        cluster_path = self.data_dir / "rotalog" / "fleet" / "cluster-status.json"
        write_json(cluster_path, cluster_payload)
        with self._lock:
            self._last_cluster_payload = cluster_payload
        return cluster_payload

    def _authorized(self, headers) -> bool:
        expected = self.config.token
        if not expected:
            return True
        provided = (headers.get("X-DDS-HA-Token") or "").strip()
        if not provided:
            auth = (headers.get("Authorization") or "").strip()
            if auth.lower().startswith("bearer "):
                provided = auth[7:].strip()
        return bool(provided) and hmac.compare_digest(provided, expected)

    def start_http_server(self) -> int:
        monitor = self

        class Handler(BaseHTTPRequestHandler):
            def do_GET(self) -> None:
                if not monitor._authorized(self.headers):
                    self._send_json(401, {"error": "unauthorized"})
                    return
                parsed = urlsplit(self.path)
                path = parsed.path
                query = parse_qs(parsed.query)
                if path in {"/heartbeat", "/health"}:
                    with monitor._lock:
                        cached = dict(monitor._last_local_status)
                    payload = cached if cached else monitor.build_local_status()
                    self._send_json(200, payload)
                    return
                if path == "/cluster":
                    with monitor._lock:
                        payload = dict(monitor._last_cluster_payload)
                    self._send_json(200, payload)
                    return
                if path == "/replication/changes":
                    if not monitor.config.replication_enabled or monitor._catalog is None:
                        self._send_json(409, {"error": "not_replication_source"})
                        return
                    try:
                        since = int((query.get("since") or ["0"])[0])
                        limit = int((query.get("limit") or [str(monitor.config.replication_batch_limit)])[0])
                    except ValueError:
                        self._send_json(400, {"error": "invalid_query"})
                        return
                    self._send_json(200, monitor._catalog.changes_since(since, limit=limit))
                    return
                if path == "/replication/file":
                    if not monitor.config.replication_enabled or monitor._catalog is None:
                        self._send_json(409, {"error": "not_replication_source"})
                        return
                    rel_path = (query.get("path") or [""])[0]
                    try:
                        target = safe_resolve_under(monitor.data_dir, rel_path)
                    except ValueError:
                        self._send_json(403, {"error": "forbidden_path"})
                        return
                    if not target.is_file() or target.is_symlink():
                        self._send_json(404, {"error": "file_not_found"})
                        return
                    try:
                        size = target.stat().st_size
                        self.send_response(200)
                        self.send_header("Content-Type", "application/octet-stream")
                        self.send_header("Content-Length", str(size))
                        self.end_headers()
                        with target.open("rb") as stream:
                            while True:
                                chunk = stream.read(CHUNK_SIZE)
                                if not chunk:
                                    break
                                self.wfile.write(chunk)
                    except OSError:
                        return
                    return
                self._send_json(404, {"error": "not_found"})

            def _send_json(self, code: int, payload: dict) -> None:
                raw = json.dumps(payload, ensure_ascii=False).encode("utf-8")
                self.send_response(code)
                self.send_header("Content-Type", "application/json; charset=utf-8")
                self.send_header("Content-Length", str(len(raw)))
                self.end_headers()
                self.wfile.write(raw)

            def log_message(self, format: str, *args) -> None:
                return

        class ReusableThreadingHTTPServer(ThreadingHTTPServer):
            allow_reuse_address = True

        self._server = ReusableThreadingHTTPServer((self.config.bind, self.config.port), Handler)
        actual_port = int(self._server.server_address[1])
        self._server_thread = threading.Thread(
            target=self._server.serve_forever,
            kwargs={"poll_interval": 0.5},
            name="dds-ha-http",
            daemon=True,
        )
        self._server_thread.start()
        return actual_port

    def stop(self) -> None:
        self._stop.set()
        if self._server is not None:
            self._server.shutdown()
            self._server.server_close()
            self._server = None
        if self._server_thread is not None:
            self._server_thread.join(timeout=2.0)
            self._server_thread = None
        if self._replication_thread is not None:
            self._replication_thread.join(timeout=2.0)
            self._replication_thread = None
        if self._led_active:
            self.led.off()
            self._led_active = False

    def _replication_loop(self) -> None:
        if self._effective_role == "standby":
            # Aguarda o primeiro heartbeat para identificar o primário.
            if self._stop.wait(2.0):
                return
        while not self._stop.is_set():
            try:
                self.replicate_once()
            except Exception as exc:
                LOG.warning("Falha no ciclo de replicacao HA: %s", exc)
            self._stop.wait(self.config.replication_interval_seconds)

    def serve_forever(self) -> int:
        port = self.start_http_server()
        if self.config.replication_enabled:
            self._replication_thread = threading.Thread(
                target=self._replication_loop,
                name="dds-ha-replication",
                daemon=True,
            )
            self._replication_thread.start()
        LOG.info(
            "Monitor HA iniciado: node=%s role=%s bind=%s:%d peers=%d interval=%.0fs replication=%s(%.0fs) failover=%s(auto=%s,fencing=%s)",
            self.config.node_id,
            self._effective_role,
            self.config.bind,
            port,
            len(self.config.peers),
            self.config.interval_seconds,
            "on" if self.config.replication_enabled else "off",
            self.config.replication_interval_seconds,
            "on" if self.failover_config.enabled else "off",
            "on" if self.failover_config.auto_failover else "off",
            "on" if self.failover_config.fencing_enabled else "off",
        )
        try:
            while not self._stop.is_set():
                try:
                    self.poll_once()
                except Exception as exc:
                    LOG.warning("Falha ao atualizar status do cluster: %s", exc)
                self._stop.wait(self.config.interval_seconds)
        finally:
            self.stop()
        return 0


def _resolve_monitor_storage():
    data_dir = os.getenv("FLEET_DATA_DIR")
    empresa = os.getenv("DDS_EMPRESA_PADRAO", "ChicoEletro")
    selection = resolve_storage(data_dir, empresa, project_root=ROOT)
    activate_storage(selection)
    return selection


def main(argv: list[str] | None = None) -> int:
    load_dotenv(ENV_FILE)
    if not logging.root.handlers:
        logging.basicConfig(
            level=logging.INFO,
            format="%(asctime)s [%(levelname)s] %(name)s: %(message)s",
            handlers=[logging.StreamHandler(sys.stdout)],
        )
    parser = argparse.ArgumentParser(description="Monitor HA direto entre Orange Pis (Fase 1).")
    parser.add_argument("--once", action="store_true", help="Executa uma sondagem, grava cluster-status.json e encerra.")
    args = parser.parse_args(argv)

    selection = _resolve_monitor_storage()
    config = HaMonitorConfig.from_env()
    failover_cfg = FailoverConfig.from_env()
    lease_store = None
    if failover_cfg.enabled and (failover_cfg.fencing_enabled or failover_cfg.auto_failover):
        try:
            lease_store = LeaderLeaseStore.from_environment(
                ROOT,
                peak_ttl_seconds=failover_cfg.promote_peak_seconds,
                offpeak_ttl_seconds=failover_cfg.promote_offpeak_seconds,
            )
        except Exception as exc:
            LOG.warning("Nao foi possivel inicializar LeaderLeaseStore no GCS: %s", exc)
    monitor = HaMonitor(
        config,
        Path(selection.data_dir),
        storage_payload=selection.payload(),
        storage_selection=selection,
        failover_config=failover_cfg,
        lease_store=lease_store,
    )

    if args.once:
        payload = monitor.poll_once()
        if monitor._led_active:
            monitor.led.stop_animation()
            monitor._led_active = False
        print(json.dumps(payload, ensure_ascii=False, indent=2))
        return 0

    def _handle_signal(_signum, _frame) -> None:
        monitor._stop.set()

    signal.signal(signal.SIGTERM, _handle_signal)
    signal.signal(signal.SIGINT, _handle_signal)
    return monitor.serve_forever()


if __name__ == "__main__":
    raise SystemExit(main())

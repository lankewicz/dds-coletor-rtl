"""Executa a raspagem ROTALOG localmente com suporte a sincronização no Firebase Storage.

Snapshots e históricos usam o SSD cadastrado ou a contingência local.
Com a flag --firebase, os arquivos e o snapshot consolidado (index.json.gz) são
enviados diretamente para o Firebase Storage, alimentando o Monitor de Turnos do DDS.
Use --once para um teste único; sem essa opção o processo permanece em ciclo contínuo.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import logging
import os
from pathlib import Path
import sys
import time
from datetime import datetime, timedelta
from zoneinfo import ZoneInfo

from dotenv import load_dotenv

from caminhos import ROOT, ENV_FILE, CREDENTIALS, credential_path
load_dotenv(ENV_FILE)

from coletor.infraestrutura.logs import record_execution_log
from coletor.infraestrutura.led import ProcessingLed, list_system_leds
from coletor.equipes.identidade import build_identifier_map, canonicalize_team_snapshots, normalize_team_key
from coletor.historico.coleta import (
    atualizar_status_terminal,
    executar_coleta_historico_dia,
    formatar_numero_br,
    formatar_resumo_diario_terminal,
    formatar_resumo_mensal_terminal,
    parse_target_date,
    varrer_mes,
    varrer_mes_anterior,
)
from coletor.processamento.parser import EmptyTimelineError, extrair_dados_tempo_real, normalizar_categoria
from coletor.processamento.shift_policy import apply_shift_limit, preserve_closed_shift, reopen_returning_team
from coletor.equipes.team_registry import TeamRegistry
from coletor.armazenamento.storage import (
    RotalogExecutionLog,
    RotalogGcsSnapshotStore,
    RotalogTeamFileRepository,
    build_rotalog_document,
    changed_fields,
    company_key,
    compactar_equipe_para_index,
    load_json,
    load_json_with_status,
    merge_daily_document,
    queue_counts,
    rotalog_gcs_paths,
    summarize_team_transition,
    write_json,
)

TZ = ZoneInfo(os.getenv("DDS_TIMEZONE", "America/Sao_Paulo"))
if not logging.root.handlers:
    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s [%(levelname)s] %(name)s: %(message)s",
        handlers=[logging.StreamHandler(sys.stdout)],
    )
LOG = logging.getLogger("coletor-rotalog")


def _init_firebase_storage(empresa: str):
    """Inicializa os repositórios GCS caso as credenciais estejam disponíveis."""
    try:
        from google.cloud import storage

        cred_candidates = [
            os.getenv("GOOGLE_APPLICATION_CREDENTIALS"),
            os.getenv("FIREBASE_CREDENTIALS"),
            *(str(path) for path in CREDENTIALS),
        ]
        paths = (credential_path(p) for p in cred_candidates if p)
        cred_path = next((str(p) for p in paths if p.is_file()), None)

        client_factory = None
        if cred_path:
            os.environ["GOOGLE_APPLICATION_CREDENTIALS"] = cred_path
            client_factory = lambda: storage.Client.from_service_account_json(cred_path)
            LOG.info("Storage inicializado via credencial de arquivo: %s", cred_path)
        else:
            LOG.info("Storage inicializado com credenciais padrão do ambiente (ADC)")

        paths = rotalog_gcs_paths(
            empresa,
            root_prefix=os.getenv("ROTALOG_GCS_ROOT_PREFIX"),
            index_blob=os.getenv("ROTALOG_GCS_CACHE_BLOB"),
        )
        bucket_name = os.getenv("DDS_BUCKET_NAME", "dds-treinamentos.firebasestorage.app")
        store = RotalogGcsSnapshotStore(
            bucket_name,
            paths["index"],
            root_prefix=paths["root"],
            client_factory=client_factory,
        )
        team_repo = RotalogTeamFileRepository(store, paths["teams"])
        exec_log = RotalogExecutionLog(store, paths["logs"])
        LOG.info("Destinos ROTALOG isolados para %s em %s", paths["companyKey"], paths["root"])
        return store, team_repo, exec_log
    except Exception as exc:
        LOG.warning("Não foi possível inicializar conexão com Firebase Storage: %s", exc)
        return None, None, None


class LocalRotalogRunner:
    def __init__(self, output_dir: Path, empresa: str, enable_firebase: bool = False):
        self.output_dir = output_dir
        self.empresa = empresa
        self.index_path = output_dir / "rotalog" / "equipes" / "current" / "index.json.gz"
        self.log_path = output_dir / "rotalog" / "logs" / "execucoes.jsonl"
        self.runtime_status_path = output_dir / "rotalog" / "logs" / "runtime-status.json"
        self.index_sync_path = self.index_path.with_name("firebase-sync.json")
        self.company_key = company_key(empresa)
        self.daily_sync_queue_path = (
            output_dir / "rotalog" / "sync" / self.company_key / "pending-daily.json.gz"
        )
        self.daily_sync_receipts_path = (
            output_dir / "rotalog" / "sync" / self.company_key / "daily-receipts.json.gz"
        )
        self.team_registry = TeamRegistry(
            output_dir / "rotalog" / "equipes" / "team-registry.json"
        )
        self.team_registry_sync_path = output_dir / "rotalog" / "sync" / self.company_key / "team-registry-receipt.json"
        self.enable_firebase = enable_firebase
        self.firebase_store = None
        self.team_repo = None
        self.exec_log = None

        self.processing_led = ProcessingLed()
        self._empty_retry_count = 0

        if self.enable_firebase:
            self.firebase_store, self.team_repo, self.exec_log = _init_firebase_storage(self.empresa)
            if self.firebase_enabled and not self.team_registry.data.get("teams"):
                remote_registry = self.firebase_store.load_blob(self._team_registry_blob())
                if isinstance(remote_registry.get("teams"), dict):
                    self.team_registry.data = remote_registry
                    self.team_registry.dirty = True
                    self.team_registry.save()

        self.torre_inputs = None
        if os.getenv("TORRE_INPUTS_ENABLED", "false").strip().lower() in ("true", "1", "yes"):
            from coletor.torre.inputs import GcsInputs, TorreInputsSync
            input_store = self.firebase_store or _init_firebase_storage(self.empresa)[0]
            if input_store is None:
                raise RuntimeError("Storage indisponível para sincronizar entradas da torre")
            if input_store._client_factory:
                input_client = input_store._client_factory()
            else:
                from google.cloud import storage
                input_client = storage.Client()
            self.torre_inputs = TorreInputsSync(
                self.output_dir, self.empresa, GcsInputs(input_client, input_store.bucket_name),
                prefix=os.getenv("TORRE_DDS_CONTROL_PREFIX"),
                interval=int(os.getenv("TORRE_INPUTS_INTERVAL_SECONDS", "300")),
                days=int(os.getenv("TORRE_DDS_HISTORY_DAYS", "25")),
                catalog_max_age=int(os.getenv("TORRE_CATALOG_MAX_AGE_SECONDS", "86400")),
            )
        self.torre_composer = None
        if os.getenv("TORRE_COMPOSE_ENABLED", "false").strip().lower() in ("true", "1", "yes"):
            if self.torre_inputs is None:
                raise ValueError("TORRE_COMPOSE_ENABLED exige TORRE_INPUTS_ENABLED")
            from coletor.torre.composer import TorreComposer
            self.torre_composer = TorreComposer(
                self.output_dir, self.empresa,
                rotalog_max_age=int(os.getenv("TORRE_ROTALOG_MAX_AGE_SECONDS", "1200")),
            )
        self._set_runtime_status("AGUARDANDO", "Aguardando próximo ciclo")

    @property
    def firebase_enabled(self) -> bool:
        return bool(self.firebase_store and self.firebase_store.enabled)

    def _daily_path(self, day: str, team_key: str) -> Path:
        return self.output_dir / "rotalog" / "equipes" / "daily" / day / f"{team_key}.json"

    def _save_consolidated_daily(self, day: str, timestamp: str, documents: dict) -> Path:
        """Preserva o diário completo de todas as equipes exclusivamente no disco local."""
        path = self.index_path.parent.parent / "consolidated" / f"{day}.json"
        saved, status = load_json_with_status(path, {})
        if status == "corrupt":
            raise RuntimeError(f"Diário consolidado local corrompido: {path}")
        if saved.get("company") and company_key(saved["company"]) != self.company_key:
            raise RuntimeError(f"Diário consolidado pertence a outra empresa: {path}")
        equipes = saved.get("equipes", {})
        if not isinstance(equipes, dict):
            raise RuntimeError(f"Estrutura inválida do diário consolidado: {path}")
        equipes.update(documents)
        write_json(path, {
            "schemaVersion": 1,
            "company": self.empresa,
            "date": day,
            "timezone": str(TZ),
            "lastCollectedAt": timestamp,
            "totalEquipes": len(equipes),
            "equipes": equipes,
        })
        return path

    def _legacy_daily_path(self, day: str, team_key: str) -> Path:
        return self._daily_path(day, team_key).with_suffix(".json.gz")

    def _team_registry_blob(self) -> str:
        root = self.team_repo.root_prefix if self.team_repo else "rotalog/equipes"
        return f"{root}/team-registry.json.gz"

    def _sync_team_registry(self) -> str:
        """Sincroniza o cadastro somente quando seu conteúdo permanente mudou."""
        if not self.firebase_enabled:
            return "disabled"
        payload = self.team_registry.data
        digest = hashlib.sha256(json.dumps(
            payload, sort_keys=True, ensure_ascii=False, separators=(",", ":"), default=str,
        ).encode("utf-8")).hexdigest()
        confirmation = {
            "bucket": self.firebase_store.bucket_name,
            "blob": self._team_registry_blob(),
            "sha256": digest,
        }
        previous = load_json(self.team_registry_sync_path, {})
        if all(previous.get(key) == value for key, value in confirmation.items()):
            return "unchanged"
        self.firebase_store.save_blob(confirmation["blob"], payload)
        write_json(self.team_registry_sync_path, {
            **confirmation,
            "uploadedAt": datetime.now(TZ).isoformat(),
        })
        return "uploaded"

    @staticmethod
    def _operational_date(document: dict, fallback_day: str) -> str:
        turno = document.get("turno") or {}
        inicio = turno.get("inicio_iso") or turno.get("inicioIso") or turno.get("inicio")
        if inicio and len(str(inicio)) >= 10:
            return str(inicio)[:10]
        return fallback_day

    def _apply_shift_limits(self, previous: dict, prepared: list, now: datetime) -> list:
        result = []
        observed = {item[0] for item in prepared}
        for key, day, path, old, document in prepared:
            closed = apply_shift_limit(document, now)
            if closed is not document:
                event_key = self._shift_event_key(closed, "turno_fechado")
                if event_key:
                    closed.setdefault("observedShiftEvents", {})[event_key] = True
            result.append((key, day, path, old, closed))
        for key, snapshot in previous.items():
            if key in observed:
                continue
            if apply_shift_limit(snapshot, now, absent=True) is snapshot:
                continue
            shift = (snapshot.get("jornada") or {}).get("turno") or {}
            day = str(shift.get("inicio") or snapshot.get("operationalDate") or snapshot.get("date"))[:10]
            path = self._daily_path(day, key)
            # O índice não contém o histórico completo de OS.
            old = self._load_daily_with_recovery(path, day, key)
            if not old and self.firebase_enabled and self.team_repo:
                old = self.firebase_store.load_blob(self.team_repo.daily_path(day, key))
                if not self._valid_daily_recovery(old, day, key):
                    old = {}
            if not old:
                LOG.error("Turno de %s excedeu 18h, mas o diário de %s não foi recuperado; fechando somente o índice", key, day)
                previous[key] = apply_shift_limit(snapshot, now, absent=True)
                continue
            document = apply_shift_limit(old, now, absent=True)
            event_key = self._shift_event_key(document, "turno_fechado")
            if event_key and document is not old:
                document.setdefault("observedShiftEvents", {})[event_key] = True
            result.append((key, day, path, old, document))
        return result

    @staticmethod
    def _tower_summary(equipes: dict) -> dict:
        summary = {
            "executados": {"comercial": 0, "emergencia": 0},
            "fila": {"comercial": 0, "emergencia": 0},
            "equipes": {
                "online": 0, "turnoAberto": 0, "emIntervalo": 0,
                "emDeslocamento": 0, "emExecucao": 0,
            },
        }
        for team in equipes.values():
            for section in ("executadosHoje", "fila"):
                for category in ("comercial", "emergencia"):
                    summary["executados" if section == "executadosHoje" else "fila"][category] += int(
                        (team.get(section) or {}).get(category) or 0
                    )
            if (team.get("conexao") or {}).get("isOnline"):
                summary["equipes"]["online"] += 1
            jornada = team.get("jornada") or {}
            if ((jornada.get("turno") or {}).get("status") == "ABERTO"):
                summary["equipes"]["turnoAberto"] += 1
            if jornada.get("emIntervalo"):
                summary["equipes"]["emIntervalo"] += 1
            status = str(((team.get("ordensServico") or {}).get("atual") or {}).get("statusAtual") or "")
            if status == "DESLOCAMENTO":
                summary["equipes"]["emDeslocamento"] += 1
            elif status == "EXECUCAO":
                summary["equipes"]["emExecucao"] += 1
        return summary

    def _update_timeline_index(self, document: dict, calendar_day: str) -> None:
        path = self.output_dir / "rotalog" / "timeline" / f"{calendar_day}.json"
        timeline = load_json(path, {"schemaVersion": 1, "date": calendar_day, "teams": {}})
        team_key = normalize_team_key(document.get("teamKey"))
        references = []
        for service in document.get("services") or (document.get("ordensServico") or {}).get("historico") or []:
            times = [service.get(field) for field in ("inicioDeslocamento", "inicioExecucao", "fimExecucao", "retorno")]
            transitions = service.get("transitions") or []
            if not any(str(value or "")[:10] == calendar_day for value in times) and not any(
                str(item.get("observadoEm") or item.get("at") or "")[:10] == calendar_day
                for item in transitions if isinstance(item, dict)
            ):
                continue
            references.append({
                "type": "PREVIOUS_SHIFT_SERVICE" if document.get("operationalDate") != calendar_day else "SERVICE",
                "operationalDate": document.get("operationalDate") or document.get("date"),
                "turnoId": service.get("turnoId"),
                "serviceId": service.get("serviceId"),
                "inicio": service.get("inicioDeslocamento") or service.get("inicioExecucao"),
                "fim": service.get("retorno") or service.get("fimExecucao"),
            })
        timeline.setdefault("teams", {})[team_key] = {
            "hasPreviousShiftActivity": any(item["type"] == "PREVIOUS_SHIFT_SERVICE" for item in references),
            "relatedOperationalDates": sorted({item["operationalDate"] for item in references if item.get("operationalDate")}),
            "references": references,
        }
        write_json(path, timeline)

    def _executed_today_by_team(self, team_keys: list[str], calendar_day: str) -> dict[str, dict[str, int]]:
        team_keys = {normalize_team_key(team_key) for team_key in team_keys}
        counts = {
            team_key: {"comercial": 0, "emergencia": 0}
            for team_key in team_keys
        }
        seen = {team_key: set() for team_key in team_keys}
        daily_root = self.output_dir / "rotalog" / "equipes" / "daily"
        for path in daily_root.glob("*/*"):
            if path.name.endswith(".json.gz"):
                file_team_key = path.name[:-8]
            elif path.suffix == ".json":
                file_team_key = path.stem
            else:
                continue
            team_key = normalize_team_key(file_team_key)
            if team_key not in counts:
                continue
            document = load_json(path, {})
            services = document.get("services") or (document.get("ordensServico") or {}).get("historico") or []
            for service in services:
                completed = service.get("retorno") or service.get("fimExecucao") or service.get("concluidoEm")
                if service.get("statusAtual") != "CONCLUSAO" or str(completed or "")[:10] != calendar_day:
                    continue
                identity = service.get("serviceId") or (service.get("protocolo"), service.get("inicioDeslocamento"))
                if identity in seen[team_key]:
                    continue
                seen[team_key].add(identity)
                category = "emergencia" if normalizar_categoria(service.get("categoria")) == "EMERGENCIA" else "comercial"
                counts[team_key][category] += 1
        return counts

    def _set_runtime_status(self, phase: str, message: str, started_at: datetime | None = None) -> None:
        """Publica o estado operacional local consumido pelo TUI em modo visualizador."""
        payload = {
            "phase": phase,
            "message": message,
            "updatedAt": datetime.now(TZ).isoformat(),
        }
        if started_at is not None:
            payload["startedAt"] = started_at.isoformat()
        try:
            write_json(self.runtime_status_path, payload)
        except Exception as exc:
            LOG.debug("Não foi possível atualizar estado do TUI: %s", exc)

    @staticmethod
    def _empty_storage_metrics() -> dict[str, int]:
        return {
            "bytesUploaded": 0,
            "bytesDownloaded": 0,
            "readOperations": 0,
            "writeOperations": 0,
        }

    def _take_storage_metrics(self) -> dict[str, int]:
        """Retorna e zera as métricas do ciclo, inclusive com stores legados."""
        metrics = self._empty_storage_metrics()
        reset_metrics = getattr(self.firebase_store, "reset_cycle_metrics", None)
        if not callable(reset_metrics):
            return metrics
        try:
            reported = reset_metrics()
        except Exception as exc:
            LOG.debug("Não foi possível obter métricas do Storage: %s", exc)
            return metrics
        if not isinstance(reported, dict):
            return metrics
        for key in metrics:
            try:
                metrics[key] = int(reported.get(key, 0) or 0)
            except (TypeError, ValueError):
                pass
        return metrics

    def _sync_index(self, equipes: dict, timestamp: str, summary: dict | None = None) -> str:
        """Confirma em disco somente o conteúdo enviado com sucesso ao destino atual."""
        if not self.firebase_enabled:
            return "disabled"

        def operational(value):
            if isinstance(value, dict):
                return {key: operational(item) for key, item in value.items()
                        if key not in {"observadoEm", "eventIdx"}}
            if isinstance(value, list):
                return [operational(item) for item in value]
            return value

        comparable = {
            key: operational({field: value for field, value in doc.items()
                              if field not in {"updatedAt", "updatedAtIso", "version"}})
            for key, doc in equipes.items()
        }
        content = {"schemaVersion": 3, "company": self.empresa, "summary": summary or {}, "equipes": comparable}
        digest = hashlib.sha256(json.dumps(
            content, sort_keys=True, ensure_ascii=False, separators=(",", ":"), default=str,
        ).encode("utf-8")).hexdigest()
        confirmation = {
            "bucket": self.firebase_store.bucket_name,
            "blob": self.firebase_store.blob_name,
            "sha256": digest,
        }
        previous_confirmation = load_json(self.index_sync_path, {})
        if all(previous_confirmation.get(key) == value for key, value in confirmation.items()):
            return "unchanged"
        from redundancia.fleet_control import default_node_id, utc_now_iso
        published_at = utc_now_iso()
        self.firebase_store.save({
            "publisherNodeId": default_node_id(),
            "publishedAt": published_at,
            "schemaVersion": 3,
            "company": self.empresa,
            "updatedAtIso": timestamp,
            "summary": summary or {},
            "equipes": equipes,
            "snapshots": equipes,
        })
        write_json(self.index_sync_path, {
            **confirmation,
            "nodeId": default_node_id(),
            "uploadedAt": utc_now_iso(),
        })
        return "uploaded"

    @staticmethod
    def _quarantine_corrupt_file(path: Path) -> Path:
        target = path
        if not target.exists():
            if target.name.endswith(".gz"):
                fallback = target.with_name(target.name[:-3])
                if fallback.exists():
                    target = fallback
            else:
                fallback = target.with_name(target.name + ".gz")
                if fallback.exists():
                    target = fallback
        if not target.exists():
            return path
        quarantine = target.with_name(f"{target.name}.corrupt-{time.time_ns()}")
        target.replace(quarantine)
        return quarantine

    def _valid_daily_recovery(self, document: dict, day: str, team_key: str) -> bool:
        recovered_company = str(document.get("companyKey") or "").strip().lower()
        if not recovered_company and document.get("company"):
            recovered_company = company_key(document["company"])
        return bool(
            document
            and normalize_team_key(document.get("teamKey") or document.get("equipe")) == team_key
            and document.get("date") == day
            and (not recovered_company or recovered_company == self.company_key)
            and isinstance(document.get("jornada"), dict)
            and isinstance(document.get("ordensServico"), dict)
        )

    def _load_daily_with_recovery(self, path: Path, day: str, team_key: str) -> dict:
        local, status = load_json_with_status(path, {})
        if status == "missing" and path.suffix == ".json":
            legacy, legacy_status = load_json_with_status(path.with_suffix(".json.gz"), {})
            if legacy_status == "ok":
                local, status = legacy, legacy_status
        if status == "missing":
            for archive_day in dict.fromkeys((datetime.now(TZ).date().isoformat(), day)):
                archive = self.index_path.parent.parent / "consolidated" / f"{archive_day}.json"
                consolidated, archive_status = load_json_with_status(archive, {})
                if archive_status == "corrupt":
                    raise RuntimeError("Consolidado corrompido; não reinicializar histórico ausente")
                recovered = (consolidated.get("equipes") or {}).get(team_key, {})
                if recovered and self._valid_daily_recovery(recovered, day, team_key):
                    write_json(path, recovered)
                    local, status = recovered, "ok"
                    break
        if status != "corrupt":
            local_company = str(local.get("companyKey") or "").strip().lower() if local else ""
            if not local_company and local and local.get("company"):
                local_company = company_key(local["company"])
            if local_company and local_company != self.company_key:
                raise RuntimeError(
                    f"Arquivo diário pertence à empresa '{local_company}', mas o coletor está configurado para "
                    f"'{self.company_key}'; use outro --output-dir"
                )
            return local
        if not self.firebase_enabled or not self.team_repo:
            raise RuntimeError(
                f"Histórico local corrompido para {team_key} em {day}; Firebase indisponível para recuperação"
            )

        remote_path = self.team_repo.daily_path(day, team_key)
        remote = self.firebase_store.load_blob(remote_path)
        if not self._valid_daily_recovery(remote, day, team_key):
            raise RuntimeError(
                f"Histórico local corrompido para {team_key} em {day}; cópia válida não encontrada no Firebase"
            )

        quarantine = self._quarantine_corrupt_file(path)
        write_json(path, remote)
        LOG.warning(
            "Histórico de %s recuperado do Firebase; arquivo corrompido preservado em %s",
            team_key,
            quarantine,
        )
        return remote

    @staticmethod
    def _shift_event_key(document: dict, kind: str):
        turno = (document.get("jornada") or {}).get("turno") or {}
        value = turno.get("inicio") or (turno.get("fim") if kind == "turno_fechado" else None)
        if not value:
            return None
        text = str(value)
        try:
            dt = datetime.fromisoformat(text.replace("Z", "+00:00"))
            if dt.tzinfo is not None:
                text = str(dt.timestamp())
        except ValueError:
            pass
        return hashlib.sha256((kind + "|" + text).encode()).hexdigest()

    @staticmethod
    def _daily_sync_reasons(previous: dict, current: dict) -> list[str]:
        reasons = []
        prev_turno = ((previous.get("jornada") or {}).get("turno") or {})
        curr_turno = ((current.get("jornada") or {}).get("turno") or {})
        prev_status = str(prev_turno.get("status") or "").upper()
        curr_status = str(curr_turno.get("status") or "").upper()
        if not previous and (curr_status == "ABERTO" or (current.get("ordensServico") or {}).get("historico")):
            return ["estado_inicial"]  # Publicar a referência, sem inventar transição recente.
        same_opening = bool(prev_turno.get("inicio") and prev_turno.get("inicio") == curr_turno.get("inicio"))
        same_closure = bool(prev_turno.get("fim") and prev_turno.get("fim") == curr_turno.get("fim"))
        if curr_status == "ABERTO" and prev_status != "ABERTO" and not same_opening:
            reasons.append("turno_aberto")
        if curr_status == "FECHADO" and prev_status == "ABERTO" and not same_closure:
            reasons.append("turno_fechado")

        def completed(document):
            return [{**service, "_syncPosition": position}
                    for position, service in enumerate((document.get("ordensServico") or {}).get("historico") or [])
                    if isinstance(service, dict) and service.get("statusAtual") == "CONCLUSAO"]

        def normalized_time(value):
            text = str(value or "").strip()
            if not text:
                return ""
            try:
                dt = datetime.fromisoformat(text.replace("Z", "+00:00"))
                return dt.timestamp() if dt.tzinfo is not None else text
            except ValueError:
                return text

        def same_completion(old, new):
            old_id, new_id = (str(item.get("serviceId") or "").strip() for item in (old, new))
            if old_id and old_id == new_id:
                return True
            old_protocol, new_protocol = (str(item.get("protocolo") or "").strip() for item in (old, new))
            old_start, new_start = (normalized_time(item.get("inicioDeslocamento") or item.get("inicioExecucao"))
                                    for item in (old, new))
            if old_protocol and old_protocol == new_protocol:
                if old_start and new_start:
                    return old_start == new_start
                old_end, new_end = (normalized_time(item.get("fimExecucao") or item.get("retorno"))
                                   for item in (old, new))
                return bool(old_end and old_end == new_end)
            # Compatibilidade com diários antigos sem protocolo/identidade.
            if not old_protocol and not new_protocol and old_start and old_start == new_start:
                return True
            if not any((old_id, new_id, old_protocol, new_protocol, old_start, new_start)):
                return old["_syncPosition"] == new["_syncPosition"]
            return False

        previous_concluded = completed(previous)
        if any(not any(same_completion(old, new) for old in previous_concluded)
               for new in completed(current)):
            reasons.append("servico_concluido")

        def interruptions(document):
            return {
                str(service.get("serviceId") or (
                    service.get("protocolo"),
                    service.get("inicioDeslocamento") or service.get("inicioExecucao"),
                )): service
                for service in (document.get("ordensServico") or {}).get("historico") or []
                if isinstance(service, dict)
                and service.get("statusAtual") in ("DESLOCAMENTO_ISOLADO", "RETIRADO_PELO_COD")
            }

        previous_interruptions = LocalRotalogRunner._daily_document_digest(interruptions(previous))
        current_interruptions = LocalRotalogRunner._daily_document_digest(interruptions(current))
        if previous_interruptions != current_interruptions:
            reasons.append("alteracao_interrupcao")
        known = previous.get("observedShiftEvents") or {}
        return [reason for reason in reasons if reason not in ("turno_aberto", "turno_fechado")
                or LocalRotalogRunner._shift_event_key(current, reason) not in known]

    @staticmethod
    def _daily_history_is_finalized(document: dict) -> bool:
        """Um diario fechado e imutavel: nao deve ser mesclado ou reenviado."""
        turno = ((document.get("jornada") or {}).get("turno") or {})
        return str(turno.get("status") or "").upper() == "FECHADO"

    @staticmethod
    def _daily_document_digest(document: dict) -> str:
        def stable(value):
            if isinstance(value, dict):
                return {
                    key: stable(item)
                    for key, item in value.items()
                    if key not in {"updatedAt", "updatedAtIso", "version", "observadoEm", "eventIdx"}
                }
            if isinstance(value, list):
                return [stable(item) for item in value]
            return value

        raw = json.dumps(stable(document), sort_keys=True, ensure_ascii=False, separators=(",", ":"), default=str)
        return hashlib.sha256(raw.encode("utf-8")).hexdigest()

    def _load_daily_sync_receipts(self) -> dict:
        payload = load_json(self.daily_sync_receipts_path, {})
        items = payload.get("items", {}) if isinstance(payload, dict) else {}
        return items if isinstance(items, dict) else {}

    def _save_daily_sync_receipts(self, items: dict) -> None:
        write_json(self.daily_sync_receipts_path, {
            "schemaVersion": 1,
            "updatedAt": datetime.now(TZ).isoformat(),
            "items": items,
        })

    def _rebuild_daily_sync_queue(self) -> dict:
        items = {}
        receipts = self._load_daily_sync_receipts()
        daily_root = self.output_dir / "rotalog" / "equipes" / "daily"
        paths = (list(daily_root.glob("*/*.json")) + list(daily_root.glob("*/*.json.gz"))) if daily_root.exists() else []
        for path in paths:
            document, status = load_json_with_status(path, {})
            day = str(document.get("date") or path.parent.name)
            filename_team = path.name.removesuffix(".json.gz").removesuffix(".json")
            team_key = normalize_team_key(document.get("teamKey") or filename_team)
            if status != "ok" or not day or not team_key or not self._valid_daily_recovery(document, day, team_key):
                continue
            has_history = bool((document.get("ordensServico") or {}).get("historico"))
            has_shift = bool(((document.get("jornada") or {}).get("turno") or {}).get("inicio"))
            if not (has_history or has_shift):
                continue
            item_key = f"{day}/{team_key}"
            digest = self._daily_document_digest(document)
            if receipts.get(item_key, {}).get("sha256") == digest:
                continue
            items[item_key] = {
                "day": day,
                "teamKey": team_key,
                "reasons": ["fila_reconstruida"],
                "queuedAt": datetime.now(TZ).isoformat(),
                "attempts": 0,
                "lastAttemptAt": None,
                "lastError": None,
            }
        queue = {"schemaVersion": 1, "items": items}
        self._save_daily_sync_queue(queue)
        LOG.warning("Fila diária reconstruída com %d histórico(s) local(is) não confirmado(s)", len(items))
        return queue

    def _load_daily_sync_queue(self) -> dict:
        payload, status = load_json_with_status(self.daily_sync_queue_path, {})
        if status == "corrupt":
            quarantine = self._quarantine_corrupt_file(self.daily_sync_queue_path)
            LOG.warning(
                "Fila de sincronização corrompida em %s; arquivo movido para quarentena %s e fila reinicializada",
                self.daily_sync_queue_path,
                quarantine,
            )
            return self._rebuild_daily_sync_queue()
        items = payload.get("items", {}) if isinstance(payload, dict) else {}
        if not isinstance(items, dict):
            quarantine = self._quarantine_corrupt_file(self.daily_sync_queue_path)
            LOG.warning(
                "Fila de sincronização inválida em %s; arquivo movido para quarentena %s e fila reinicializada",
                self.daily_sync_queue_path,
                quarantine,
            )
            return self._rebuild_daily_sync_queue()
        return {"schemaVersion": 1, "items": items}

    def _save_daily_sync_queue(self, queue: dict) -> None:
        queue["schemaVersion"] = 1
        queue["updatedAt"] = datetime.now(TZ).isoformat()
        write_json(self.daily_sync_queue_path, queue)

    def _enqueue_daily_sync(self, day: str, team_key: str, reasons: list[str]) -> None:
        if not self.enable_firebase or not reasons:
            return
        daily_path = self._daily_path(day, team_key)
        document = load_json(daily_path, {})
        digest = self._daily_document_digest(document) if document else None
        receipt = self._load_daily_sync_receipts().get(f"{day}/{team_key}", {})
        if digest and receipt.get("sha256") == digest:
            return
        queue = self._load_daily_sync_queue()
        item_key = f"{day}/{team_key}"
        existing = queue["items"].get(item_key, {})
        queue["items"][item_key] = {
            "day": day,
            "teamKey": team_key,
            "reasons": sorted(set((existing.get("reasons") or []) + reasons)),
            "queuedAt": existing.get("queuedAt") or datetime.now(TZ).isoformat(),
            "attempts": int(existing.get("attempts") or 0),
            "lastAttemptAt": existing.get("lastAttemptAt"),
            "lastError": existing.get("lastError"),
        }
        # A pendência deve existir em disco antes de qualquer tentativa de upload.
        self._save_daily_sync_queue(queue)

    def _flush_daily_sync_queue(self) -> dict[str, int]:
        queue = self._load_daily_sync_queue()
        stats = {"uploaded": 0, "failed": 0, "pending": len(queue["items"])}
        if not queue["items"] or not self.firebase_enabled or not self.team_repo:
            return stats

        for item_key, item in list(queue["items"].items()):
            day = str(item.get("day") or "")
            team_key = normalize_team_key(item.get("teamKey") or "")
            attempted_at = datetime.now(TZ).isoformat()
            try:
                if not day or not team_key:
                    raise ValueError("Pendência sem data ou equipe válida")
                daily_path = self._daily_path(day, team_key)
                document = self._load_daily_with_recovery(daily_path, day, team_key)
                if not self._valid_daily_recovery(document, day, team_key):
                    raise RuntimeError("Arquivo diário local ausente ou inválido")
                self.team_repo.save_daily(document, day)
            except Exception as exc:
                item["attempts"] = int(item.get("attempts") or 0) + 1
                item["lastAttemptAt"] = attempted_at
                item["lastError"] = str(exc)
                queue["items"][item_key] = item
                stats["failed"] += 1
                self._save_daily_sync_queue(queue)
                LOG.error("Pendência diária %s mantida após falha de sincronização: %s", item_key, exc)
            else:
                receipts = self._load_daily_sync_receipts()
                receipts[item_key] = {
                    "sha256": self._daily_document_digest(document),
                    "uploadedAt": datetime.now(TZ).isoformat(),
                }
                self._save_daily_sync_receipts(receipts)
                del queue["items"][item_key]
                stats["uploaded"] += 1
                self._save_daily_sync_queue(queue)
                LOG.info("Histórico diário sincronizado e removido da fila: %s", item_key)

        stats["pending"] = len(queue["items"])
        return stats

    def _local_failure_result(self, started_at: datetime, started_clock: float, message: str) -> dict:
        daily_sync = {"uploaded": 0, "failed": 0, "pending": 0}
        try:
            daily_sync = self._flush_daily_sync_queue()
        except Exception as sync_exc:
            LOG.error("Não foi possível processar a fila diária: %s", sync_exc)
        storage_metrics = self._take_storage_metrics()
        result = {
            "status": "error",
            "startedAt": started_at.isoformat(),
            "finishedAt": datetime.now(TZ).isoformat(),
            "durationSeconds": round(time.perf_counter() - started_clock, 3),
            "error": message,
            "firebaseUploaded": False,
            "firebaseSyncStatus": "pending" if self.firebase_enabled else "disabled",
            "dailySyncPending": daily_sync["pending"],
            "dailySyncUploaded": daily_sync["uploaded"],
            "dailySyncFailed": daily_sync["failed"],
            **storage_metrics,
        }
        self._record_cycle(result)
        return result

    def _record_cycle(self, result: dict) -> None:
        if result.get("errorCode") == "EMPTY_TIMELINE":
            self._empty_retry_count = self._empty_retry_count % 7 + 1
            result["retryDelaySeconds"] = 30 if self._empty_retry_count <= 6 else 180
            result["nextQuickRetry"] = self._empty_retry_count if self._empty_retry_count <= 6 else 0
        else:
            self._empty_retry_count = 0
        record_execution_log(self.log_path, result)

    def _probe_empty_timeline(self) -> tuple[tuple[list, list] | None, dict | None]:
        """Tentativa rápida: somente portal e arquivos locais até obter dados válidos."""
        started_at = datetime.now(TZ)
        started_clock = time.perf_counter()
        try:
            index, status = load_json_with_status(self.index_path, {})
            if status not in ("ok", "missing") or (index.get("company") and company_key(index["company"]) != self.company_key):
                raise ValueError("Índice local indisponível ou de outra empresa; aguardar ciclo normal")
            previous = canonicalize_team_snapshots(index.get("equipes") or {})
            unresolved_groups = []
            teams = extrair_dados_tempo_real(
                identificador_para_equipe=build_identifier_map(previous),
                snapshots_anteriores=previous,
                unresolved_groups=unresolved_groups,
            )
            return (teams, unresolved_groups), None
        except Exception as exc:
            result = {
                "status": "error", "startedAt": started_at.isoformat(),
                "finishedAt": datetime.now(TZ).isoformat(),
                "durationSeconds": round(time.perf_counter() - started_clock, 3),
                "error": str(exc),
                "errorCode": "EMPTY_TIMELINE" if isinstance(exc, EmptyTimelineError) else "QUICK_RETRY_FAILED",
                "quickRetry": True, "firebaseUploaded": False,
                "firebaseSyncStatus": "skipped", "events": {"local": [], "cloud": []},
            }
            self._record_cycle(result)
            return None, result

    def run_once(self) -> dict:
        """Executa um ciclo mantendo o LED vermelho até a última gravação local."""
        prefetched_teams = None
        if 1 <= self._empty_retry_count <= 6:
            self._set_runtime_status("COLETANDO", f"Timeline sem eventos: tentativa rápida {self._empty_retry_count}/6")
            self.processing_led.processing()
            try:
                prefetched_teams, failed = self._probe_empty_timeline()
                if failed is not None:
                    return failed
            finally:
                self._set_runtime_status("AGUARDANDO", "Aguardando próximo ciclo")
                self.processing_led.idle()
        input_status = None
        if self.torre_inputs is not None:
            try:
                input_status = self.torre_inputs.sync(now=datetime.now(TZ))
            except Exception as exc:
                input_status = {"available": False, "stale": True, "errorType": type(exc).__name__}
        started_at = datetime.now(TZ)
        self._set_runtime_status("COLETANDO", "Coletando dados do ROTALOG", started_at)
        self.processing_led.processing()
        try:
            with self.team_registry.exclusive_update():
                result = self._run_once(prefetched_teams) if prefetched_teams is not None else self._run_once()
                if input_status is not None:
                    result["torreInputs"] = input_status
                if self.torre_composer is not None:
                    try:
                        now = datetime.now(TZ)
                        index, index_status = load_json_with_status(self.index_path, {})
                        if index_status != "ok":
                            raise ValueError("Índice local indisponível")
                        index["collectionFailed"] = result.get("status") != "success"
                        documents = {}
                        for offset in (1, 0):
                            day = (now - timedelta(days=offset)).date().isoformat()
                            consolidated_path = self.index_path.parent.parent / "consolidated" / f"{day}.json"
                            consolidated, history_status = load_json_with_status(consolidated_path, {})
                            if history_status == "corrupt":
                                raise ValueError("Histórico local corrompido")
                            if consolidated and consolidated.get("company") != self.empresa:
                                raise ValueError("Histórico local de outra empresa")
                            for team, document in consolidated.get("equipes", {}).items():
                                previous_orders = (documents.get(team, {}).get("ordensServico") or {})
                                current_orders = document.get("ordensServico") or {}
                                history = list(previous_orders.get("historico") or []) + list(current_orders.get("historico") or [])
                                documents[team] = {**document, "ordensServico": {**current_orders, "historico": history}}
                        projection = self.torre_composer.publish(
                            index, self.torre_inputs.snapshot(now), documents or index["equipes"], now,
                        )
                        result["torreProjection"] = {"available": True, "stale": projection["stale"],
                                                     "items": len(projection["items"]), "events": len(projection["events"])}
                    except Exception as exc:
                        result["torreProjection"] = {"published": False, "errorType": type(exc).__name__}
                return result
        finally:
            self._set_runtime_status("AGUARDANDO", "Aguardando próximo ciclo")
            self.processing_led.idle()

    def _run_once(self, prefetched_teams: tuple[list, list] | None = None) -> dict:
        started_clock = time.perf_counter()
        started_at = datetime.now(TZ)
        daily_sync = {"uploaded": 0, "failed": 0, "pending": 0}
        self._take_storage_metrics()

        local_index, index_status = load_json_with_status(self.index_path, {})
        local_company = str(local_index.get("company") or "").strip() if local_index else ""
        if index_status == "ok" and local_company and company_key(local_company) != self.company_key:
            message = (
                f"O --output-dir contém o índice da empresa '{company_key(local_company)}', mas o coletor "
                f"está configurado para '{self.company_key}'; use um diretório local separado"
            )
            LOG.error(message)
            return self._local_failure_result(started_at, started_clock, message)
        if index_status == "corrupt":
            if not self.firebase_enabled:
                message = "Índice local corrompido; Firebase indisponível para recuperação"
                LOG.error(message)
                return self._local_failure_result(started_at, started_clock, message)
            remote_payload = self.firebase_store.load()
            remote_equipes = remote_payload.get("equipes") if isinstance(remote_payload, dict) else None
            if not isinstance(remote_equipes, dict) or not remote_equipes:
                message = "Índice local corrompido; cópia válida não encontrada no Firebase"
                LOG.error(message)
                return self._local_failure_result(started_at, started_clock, message)
            quarantine = self._quarantine_corrupt_file(self.index_path)
            local_index = {
                "schemaVersion": 2,
                "company": self.empresa,
                "lastCollectedAt": remote_payload.get("updatedAtIso"),
                "totalEquipes": len(remote_equipes),
                "equipes": remote_equipes,
            }
            write_json(self.index_path, local_index)
            LOG.warning("Índice local recuperado do Firebase; arquivo corrompido preservado em %s", quarantine)

        previous = local_index.get("equipes", {})
        if not isinstance(previous, dict):
            previous = {}

        # Hidrata cache inicial da nuvem caso local esteja vazio
        if not previous and self.firebase_enabled:
            try:
                remote_payload = self.firebase_store.load()
                remote_snapshots = (
                    remote_payload.get("equipes")
                    or remote_payload.get("snapshots")
                    if isinstance(remote_payload, dict)
                    else {}
                )
                if isinstance(remote_snapshots, dict) and remote_snapshots:
                    previous = remote_snapshots
                    write_json(self.index_path, {
                        "schemaVersion": 2,
                        "company": self.empresa,
                        "lastCollectedAt": remote_payload.get("updatedAtIso") or datetime.now(TZ).isoformat(),
                        "totalEquipes": len(previous),
                        "equipes": previous,
                    })
                    LOG.info("Cache local inicial hidratado com %d equipes do Storage", len(previous))
            except Exception as exc:
                LOG.warning("Não foi possível pré-carregar cache inicial do Storage: %s", exc)

        previous = canonicalize_team_snapshots(previous)

        # Migração progressiva: a primeira execução cria identidades permanentes a
        # partir da torre já existente antes de observar possíveis veículos novos.
        for previous_key, previous_document in previous.items():
            if previous_document.get("identitySource") == "UNRESOLVED":
                continue
            if previous_document.get("teamId") in self.team_registry.data.get("teams", {}):
                # Uma observação antiga não deve reatribuir um veículo já atualizado.
                continue
            conexao = previous_document.get("conexao") or {}
            previous_members = previous_document.get("colaborador") or conexao.get("colaborador")
            previous_at = (
                previous_document.get("updatedAt")
                or previous_document.get("updatedAtIso")
                or datetime.now(TZ).isoformat()
            )
            previous_identity = self.team_registry.observe(
                previous_key, previous_members, str(previous_at)
            )
            previous_document["teamId"] = previous_identity["teamId"]
            previous_document["membersKey"] = previous_identity["membersKey"]
            previous_document["identitySource"] = previous_identity["identitySource"]

        try:
            unresolved_groups: list[dict] = prefetched_teams[1] if prefetched_teams is not None else []
            teams = prefetched_teams[0] if prefetched_teams is not None else extrair_dados_tempo_real(
                identificador_para_equipe=build_identifier_map(previous),
                snapshots_anteriores=previous,
                unresolved_groups=unresolved_groups,
            )
            scraped_at = datetime.now(TZ)
            self._set_runtime_status("PROCESSANDO", "Processando equipes e gravando arquivos", started_at)
            timestamp = scraped_at.isoformat()
            day = scraped_at.date().isoformat()
            write_json(
                self.output_dir / "rotalog" / "diagnostics" / "unresolved-teams.json",
                {
                    "schemaVersion": 1,
                    "collectedAt": timestamp,
                    "count": len(unresolved_groups),
                    "teams": unresolved_groups,
                },
            )
            updates = {}
            ignored = 0
            local_events = []
            cloud_events = []

            prepared_daily = []

            for team in teams:
                team_key = normalize_team_key(team.get("equipe_codigo"))
                if not team_key:
                    continue
                allow_reopening = reopen_returning_team(team, previous.get(team_key, {}), scraped_at)
                identity = self.team_registry.observe(
                    team_key,
                    team.get("colaborador"),
                    timestamp,
                )
                team["team_id"] = identity["teamId"]
                team["members_key"] = identity["membersKey"]
                team["identity_source"] = identity["identitySource"]
                document = build_rotalog_document(
                    team, self.empresa, team_key, timestamp, queue_counts(team)
                )

                operational_day = self._operational_date(document, day)
                daily_path = self._daily_path(operational_day, team_key)
                previous_daily = self._load_daily_with_recovery(daily_path, operational_day, team_key)
                if (previous_daily.get("teamId") and document.get("teamId")
                        and previous_daily["teamId"] != document["teamId"]):
                    import hashlib
                    identity_key = hashlib.sha256(previous_daily["teamId"].encode()).hexdigest()[:24]
                    archive = self.index_path.parent.parent / "identity-history" / operational_day / team_key / f"{identity_key}.json"
                    archived, archive_status = load_json_with_status(archive, {})
                    if archive_status == "missing":
                        write_json(archive, previous_daily)
                    elif archive_status != "ok" or archived.get("teamId") != previous_daily["teamId"]:
                        raise RuntimeError(f"Cópia histórica de identidade inválida: {archive}")
                    self.team_registry.record_history(
                        previous_daily["teamId"], operational_day, team_key,
                        path=archive.relative_to(self.index_path.parent.parent).as_posix(),
                    )
                    LOG.warning("Identificação pendente para %s: diário=%s, observado=%s; original preservado em %s",
                                team_key, previous_daily["teamId"], document["teamId"], archive)
                merged_daily = merge_daily_document(previous_daily, document, operational_day,
                                                    allow_identity_uncertainty=True)
                if not allow_reopening:
                    merged_daily = preserve_closed_shift(merged_daily, previous[team_key])
                merged_daily["fila"] = queue_counts(team)
                known = dict(previous_daily.get("observedShiftEvents") or {})
                recognized = self._daily_sync_reasons(previous_daily, merged_daily)
                turno_status = ((merged_daily.get("jornada") or {}).get("turno") or {}).get("status")
                if turno_status in ("ABERTO", "FECHADO"):
                    # Seed observations as well as transitions: absence is not proof of a new event.
                    recognized.append("turno_aberto" if turno_status == "ABERTO" else "turno_fechado")
                for reason in recognized:
                    if reason in ("turno_aberto", "turno_fechado"):
                        key = self._shift_event_key(merged_daily, reason)
                        if key:
                            known[key] = True
                merged_daily["observedShiftEvents"] = known
                if merged_daily.get("teamId"):
                    self.team_registry.record_history(
                        merged_daily["teamId"], operational_day, team_key
                    )

                prepared_daily.append((team_key, operational_day, daily_path, previous_daily, merged_daily))

            prepared_daily = self._apply_shift_limits(previous, prepared_daily, scraped_at)

            # Salva todos os documentos completos antes de distribuí-los por equipe.
            # Este caminho não participa das filas nem dos destinos de upload.
            consolidated_path = self.index_path.parent.parent / "consolidated" / f"{day}.json"
            existing_consolidated, consolidated_status = load_json_with_status(consolidated_path, {})
            if consolidated_status == "corrupt":
                raise RuntimeError("Diário consolidado local corrompido")
            if existing_consolidated.get("company") and company_key(existing_consolidated["company"]) != self.company_key:
                raise RuntimeError("Consolidado de outra empresa")
            if not isinstance(existing_consolidated.get("equipes", {}), dict):
                raise RuntimeError("Consolidado inválido")
            consolidated_updated = consolidated_status == "missing" or any(
                self._daily_document_digest(existing_consolidated.get("equipes", {}).get(item[0], {}))
                != self._daily_document_digest(item[4])
                for item in prepared_daily
            )
            if consolidated_updated:
                self._save_consolidated_daily(
                    day, timestamp, {item[0]: item[4] for item in prepared_daily}
                )

            for team_key, operational_day, daily_path, previous_daily, merged_daily in prepared_daily:

                changes = changed_fields(previous_daily, merged_daily) if previous_daily else {"novo": {}}
                if previous_daily and not changes and previous_daily.get("date") == operational_day:
                    ignored += 1
                    merged_daily["updatedAt"] = timestamp
                else:
                    updates[team_key] = merged_daily

                    # 1. Grava SEMPRE no disco local (fidelidade máxima da linha do tempo)
                    write_json(daily_path, merged_daily)
                    self._update_timeline_index(merged_daily, day)

                    # 2. Persiste o evento antes do upload. Intervalos permanecem na torre.
                    sync_reasons = self._daily_sync_reasons(previous_daily, merged_daily)
                    self._enqueue_daily_sync(
                        operational_day,
                        team_key,
                        sync_reasons,
                    )

                    transition = "Estado inicial" if "estado_inicial" in sync_reasons else summarize_team_transition(
                        previous_daily,
                        merged_daily,
                        sync_reasons=sync_reasons,
                    )
                    event_item = {"team": team_key, "action": transition}
                    if sync_reasons:
                        cloud_events.append(event_item)
                    else:
                        local_events.append(event_item)

                previous[team_key] = merged_daily

            self.team_registry.save()

            # Fencing HA (Fase 3): quando habilitado, renova o mandato no GCS antes de
            # publicar qualquer arquivo na nuvem. Se outro nó detiver um epoch superior,
            # bloqueia as escritas na nuvem preservando a gravação local.
            ha_fenced = False
            ha_fencing_reason = None
            if (
                self.firebase_enabled
                and self.firebase_store
                and os.getenv("DDS_HA_FENCING_ENABLED", "false").strip().lower() in {"1", "true", "yes", "sim", "on"}
            ):
                try:
                    from coletor import __version__ as dds_version
                    from redundancia.fleet_control import default_node_id
                    from redundancia.ha_fencing import FailoverConfig, LeaderLeaseStore

                    ha_cfg = FailoverConfig.from_env()
                    control_blob = f"{self.firebase_store.root_prefix}/control/leader.json.gz"
                    lease_store = LeaderLeaseStore(
                        self.firebase_store,
                        control_blob,
                        peak_ttl_seconds=ha_cfg.promote_peak_seconds,
                        offpeak_ttl_seconds=ha_cfg.promote_offpeak_seconds,
                    )
                    lease_res = lease_store.renew_or_acquire(
                        default_node_id(),
                        dds_version,
                        allow_takeover=False,
                        last_collection_at=timestamp,
                    )
                    if not lease_res.acquired:
                        ha_fenced = True
                        ha_fencing_reason = lease_res.reason
                        if lease_res.fenced:
                            LOG.error(
                                "FENCING HA: lideranca atual pertence a %s (epoch %s); publicacao no Firebase bloqueada.",
                                lease_res.current_leader,
                                lease_res.epoch,
                            )
                        else:
                            LOG.warning(
                                "FENCING HA: nao foi possivel renovar mandato no GCS (%s); publicacao no Firebase adiada.",
                                lease_res.reason,
                            )
                except Exception as exc:
                    ha_fenced = True
                    ha_fencing_reason = str(exc)
                    LOG.warning("FENCING HA: erro ao validar mandato no GCS (%s); publicacao adiada.", exc)

            from coletor.torre.activity_feed import update_activity_feed, sync_activity_feed
            feed_path = self.output_dir / "rotalog" / "events" / "current" / "index.json.gz"
            feed_status, feed_error = "disabled", None
            try:
                feed = update_activity_feed(feed_path, self.empresa,
                                            {item[0]: item[4] for item in prepared_daily}, scraped_at)
                if self.firebase_enabled and not ha_fenced:
                    feed_status = sync_activity_feed(feed_path, feed["payload"], self.firebase_store)
                elif ha_fenced:
                    feed_status = "fenced"
            except Exception as exc:
                feed_status, feed_error = "pending", str(exc)
                LOG.error("Arquivo de eventos pendente: %s", exc)

            index_equipes = {
                team_k: compactar_equipe_para_index(
                    doc,
                    next((raw for raw in teams if normalize_team_key(raw.get("equipe_codigo")) == team_k), {}),
                    day,
                )
                for team_k, doc in previous.items()
            }
            executed_today = self._executed_today_by_team(list(index_equipes), day)
            for team_k, tower_team in index_equipes.items():
                tower_team["executadosHoje"] = executed_today.get(
                    team_k, {"comercial": 0, "emergencia": 0}
                )
            tower_summary = self._tower_summary(index_equipes)

            # Grava o índice consolidado local (formato tempo real / torre de controle)
            write_json(self.index_path, {
                "schemaVersion": 3,
                "company": self.empresa,
                "date": day,
                "lastCollectedAt": timestamp,
                "summary": tower_summary,
                "equipes": index_equipes,
            })

            # Envia pendências antigas e novas usando sempre a versão local mais recente.
            if ha_fenced:
                daily_sync = {"pending": 0, "uploaded": 0, "failed": 0}
            else:
                daily_sync = self._flush_daily_sync_queue()

            # Grava o índice consolidado (index.json.gz) no Firebase Storage
            firebase_uploaded = False
            firebase_sync_status = "fenced" if ha_fenced else "disabled"
            if self.firebase_enabled and self.firebase_store and not ha_fenced:
                try:
                    firebase_sync_status = self._sync_index(index_equipes, timestamp, tower_summary)
                    firebase_uploaded = firebase_sync_status == "uploaded"
                except Exception as exc:
                    firebase_sync_status = "pending"
                    LOG.error("Erro ao salvar snapshot consolidado no Firebase Storage: %s", exc)
                try:
                    self._sync_team_registry()
                except Exception as exc:
                    LOG.error("Cadastro permanente de equipes pendente de sincronização: %s", exc)

            finished_at = datetime.now(TZ)
            duration_total = round(time.perf_counter() - started_clock, 3)

            storage_metrics = self._take_storage_metrics()

            result = {
                "status": "success",
                "startedAt": started_at.isoformat(),
                "finishedAt": finished_at.isoformat(),
                "durationSeconds": duration_total,
                "scrapeDurationSeconds": round((scraped_at - started_at).total_seconds(), 3),
                "totalTeams": len(teams),
                "updatedTeams": len(updates),
                "ignoredTeams": ignored,
                "activityFeedPath": str(feed_path),
                "activityFeedSyncStatus": feed_status,
                "activityFeedError": feed_error,
                "localConsolidatedDaily": str(consolidated_path),
                "localConsolidatedDailyUpdated": consolidated_updated,
                "firebaseUploaded": firebase_uploaded,
                "firebaseSyncStatus": firebase_sync_status,
                "dailySyncPending": daily_sync["pending"],
                "dailySyncUploaded": daily_sync["uploaded"],
                "dailySyncFailed": daily_sync["failed"],
                "cloudEventWrites": daily_sync["uploaded"],
                "cloudIndexWrites": 1 if firebase_uploaded else 0,
                "cloudAuditWrites": 0,
                **storage_metrics,
                "events": {
                    "local": local_events,
                    "cloud": cloud_events,
                },
            }
        except Exception as exc:
            try:
                daily_sync = self._flush_daily_sync_queue()
            except Exception as sync_exc:
                LOG.error("Não foi possível processar a fila diária: %s", sync_exc)
            storage_metrics = self._take_storage_metrics()
            result = {
                "status": "error",
                "startedAt": started_at.isoformat(),
                "finishedAt": datetime.now(TZ).isoformat(),
                "durationSeconds": round(time.perf_counter() - started_clock, 3),
                "error": str(exc),
                "errorCode": "EMPTY_TIMELINE" if isinstance(exc, EmptyTimelineError) else "COLLECTION_FAILED",
                "firebaseUploaded": False,
                "firebaseSyncStatus": "pending" if self.firebase_enabled else "disabled",
                "dailySyncPending": daily_sync["pending"],
                "dailySyncUploaded": daily_sync["uploaded"],
                "dailySyncFailed": daily_sync["failed"],
                **storage_metrics,
                "events": {
                    "local": [],
                    "cloud": [],
                },
            }
            LOG.exception("Falha no ciclo de coleta")

        self._record_cycle(result)
        return result


def executar_historico(
    target_date_str: str | None = None,
    data_fim_str: str | None = None,
    output_dir: Path | str | None = None,
    empresa: str = "ChicoEletro",
    enable_firebase: bool = False,
) -> int:
    """Função separada para raspagem e arquivamento do histórico do ROTALOG.

    Pode ser executada sob demanda via chave CLI (--historico) ou importada por outros módulos.
    """
    if output_dir is None:
        from coletor.armazenamento.data_storage import resolve_storage, activate_storage
        selection = resolve_storage(None, empresa, project_root=ROOT)
        activate_storage(selection)
        output_dir = selection.data_dir
    out_path = Path(output_dir).resolve()
    firebase_store = None
    if enable_firebase:
        firebase_store, _, _ = _init_firebase_storage(empresa)

    try:
        dt_inicio = parse_target_date(target_date_str)
        dt_fim = parse_target_date(data_fim_str) if data_fim_str else dt_inicio
    except Exception as exc:
        LOG.error("Erro ao interpretar data para coleta do histórico: %s", exc)
        return 1

    if dt_inicio > dt_fim:
        LOG.error("Data inicial (%s) posterior à data final (%s)", dt_inicio, dt_fim)
        return 1

    # Silencia mensagens rotineiras de logging na tela para não quebrar a linha de progresso
    logging.getLogger("coletor-historico").setLevel(logging.WARNING)
    logging.getLogger("coletor-rotalog").setLevel(logging.WARNING)

    current = dt_inicio
    total_sucesso = 0
    total_dias = (dt_fim - dt_inicio).days + 1
    total_servicos_acum = 0
    total_km_inf_acum = 0.0
    total_km_aut_acum = 0.0
    ultimo_res: dict[str, typing.Any] = {}

    while current <= dt_fim:
        dia_br = current.strftime("%d/%m/%Y")
        try:
            res = executar_coleta_historico_dia(
                target_date=current,
                output_dir=out_path,
                empresa=empresa,
                enable_firebase=enable_firebase,
                firebase_store=firebase_store,
                atualizar_terminal=(total_dias == 1),
            )
            ultimo_res = res
            if res.get("status") == "success":
                total_sucesso += 1
                total_servicos_acum += res.get("totalServicos", 0)
                total_km_inf_acum += res.get("totalKmInformado", 0.0)
                total_km_aut_acum += res.get("totalKmAutorizadoFinal", 0.0)

            if total_dias > 1:
                atualizar_status_terminal(
                    f"[{dia_br}] Dia {total_sucesso}/{total_dias} | "
                    f"Serviços: {formatar_numero_br(total_servicos_acum, 0)} | "
                    f"KM Inf: {formatar_numero_br(total_km_inf_acum, 2)} | "
                    f"KM Aut: {formatar_numero_br(total_km_aut_acum, 2)}"
                )
        except Exception as exc:
            LOG.error("Falha ao coletar histórico da data %s: %s", current.isoformat(), exc)
            ultimo_res = {
                "status": "error",
                "date": current.isoformat(),
                "error": str(exc),
                "firebaseSynced": False,
            }
        current += timedelta(days=1)

    if total_dias > 1:
        atualizar_status_terminal("Coleta de histórico concluída.", final=True)
        res_consolidado = {
            "status": "success" if total_sucesso == total_dias else "error",
            "error": (
                None if total_sucesso == total_dias
                else f"{total_dias - total_sucesso} de {total_dias} dia(s) falharam"
            ),
            "date": f"{dt_inicio.isoformat()} a {dt_fim.isoformat()}",
            "durationSeconds": "-",
            "totalEquipes": ultimo_res.get("totalEquipes", 0),
            "totalServicos": total_servicos_acum,
            "totalKmInformado": round(total_km_inf_acum, 2),
            "totalKmAutorizadoFinal": round(total_km_aut_acum, 2),
            "totalKmRecuperadoParecer": 0.0,
            "localArquivoKm": f"{out_path}/rotalog/quilometragem/diario/ ({total_sucesso} arquivos)",
            "firebaseSynced": enable_firebase,
        }
        print(formatar_resumo_diario_terminal(res_consolidado), flush=True)
    else:
        atualizar_status_terminal("", final=True)
        print(formatar_resumo_diario_terminal(ultimo_res), flush=True)

    return 0 if total_sucesso == total_dias else 1


def executar_fechamento_mes(
    mes_str: str | None = None,
    output_dir: Path | str | None = None,
    empresa: str = "ChicoEletro",
    enable_firebase: bool = False,
    progresso=None,
    scheduled: bool = False,
) -> int:
    """Função separada para varredura completa de um mês (fechamento/notas de cobrança).

    Coleta dados diários e mensais, gerando arquivos JSON compactados.
    """
    if output_dir is None:
        from coletor.armazenamento.data_storage import resolve_storage, activate_storage
        selection = resolve_storage(None, empresa, project_root=ROOT)
        activate_storage(selection)
        output_dir = selection.data_dir
    out_path = Path(output_dir).resolve()
    firebase_store = None
    if enable_firebase:
        firebase_store, _, _ = _init_firebase_storage(empresa)

    # Silencia mensagens rotineiras de logging na tela para não quebrar a linha de progresso
    logging.getLogger("coletor-historico").setLevel(logging.WARNING)
    logging.getLogger("coletor-rotalog").setLevel(logging.WARNING)

    try:
        if mes_str and mes_str.lower() not in ("anterior", "last", "true"):
            if "/" in mes_str:
                parts = mes_str.strip().split("/")
                mes_num, ano_num = int(parts[0]), int(parts[1])
            elif "-" in mes_str:
                parts = mes_str.strip().split("-")
                ano_num, mes_num = int(parts[0]), int(parts[1])
            else:
                raise ValueError(f"Formato de mês inválido: '{mes_str}'. Use AAAA-MM ou MM/AAAA.")
            res = varrer_mes(
                ano=ano_num,
                mes=mes_num,
                progresso=progresso,
                output_dir=out_path,
                empresa=empresa,
                enable_firebase=enable_firebase,
                firebase_store=firebase_store,
                coletar_diarios=True,
                skip_if_complete=scheduled,
            )
        else:
            res = varrer_mes_anterior(
                progresso=progresso,
                output_dir=out_path,
                empresa=empresa,
                enable_firebase=enable_firebase,
                firebase_store=firebase_store,
                coletar_diarios=True,
                skip_if_complete=scheduled,
            )

        print(formatar_resumo_mensal_terminal(res), flush=True)
        return 0 if res.get("status") == "success" else 1
    except Exception as exc:
        LOG.exception("Erro durante a varredura mensal: %s", exc)
        return 1


def get_adaptive_interval_seconds(
    now: datetime | None = None,
    peak_interval: int = 180,
    offpeak_interval: int = 600,
    peak_start_hour: int = 7,
    peak_end_hour: int = 20,
) -> int:
    """Calcula o intervalo de coleta adaptativo baseado na janela horária operacional:
    - 07:00 às 20:00: 3 minutos (180s) [pico operacional de equipes em campo]
    - 20:00 às 07:00: 10 minutos (600s) [fora de pico / plantão noturno]
    """
    target = now or datetime.now(TZ)
    if peak_start_hour <= target.hour < peak_end_hour:
        return peak_interval
    return offpeak_interval


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--output-dir", default=None, help="Diretório local para JSONs")
    parser.add_argument("--interval-seconds", type=int, default=None, help="Intervalo fixo em segundos (desativa adaptação horária)")
    parser.add_argument("--peak-interval", type=int, default=180, help="Intervalo de pico em segundos (07:00 às 20:00, padrão: 180s)")
    parser.add_argument("--offpeak-interval", type=int, default=600, help="Intervalo noturno em segundos (20:00 às 07:00, padrão: 600s)")
    parser.add_argument("--empresa", default=os.getenv("DDS_EMPRESA_PADRAO", "ChicoEletro"))
    parser.add_argument("--firebase", action="store_true", help="Ativa sincronização automática com Firebase Storage")
    parser.add_argument("--no-firebase", action="store_true", help="Força desativação do Firebase Storage (apenas local)")
    parser.add_argument("--once", action="store_true", help="Executa somente uma vez e finaliza")
    parser.add_argument(
        "--reconciliar-agendado", action="store_true",
        help="Atualiza 7 dias, 30 aos domingos ou 60 no dia 10 e retoma pendências",
    )
    parser.add_argument(
        "--list-leds",
        action="store_true",
        help="Lista LEDs disponíveis em /sys/class/leds e finaliza",
    )
    parser.add_argument(
        "--historico",
        nargs="?",
        const="ontem",
        default=None,
        help="Chave para rodar a coleta do histórico separadamente (ontem/D-1 por padrão, ou informe AAAA-MM-DD / DD/MM/AAAA)",
    )
    parser.add_argument(
        "--historico-fim",
        default=None,
        help="Data final caso queira raspar um intervalo de dias no histórico",
    )
    parser.add_argument(
        "--mes-anterior",
        action="store_true",
        help="Chave para rodar a varredura retroativa completa do mês anterior e consolidar faturamento/quilometragens",
    )
    parser.add_argument(
        "--mes-anterior-agendado",
        action="store_true",
        help="Retoma às 03:00 o fechamento anterior e não repete um mês já concluído",
    )
    parser.add_argument(
        "--mes",
        default=None,
        help="Chave para rodar a varredura de um mês específico (formato AAAA-MM ou MM/AAAA)",
    )
    args = parser.parse_args()

    if args.list_leds:
        print(json.dumps(list_system_leds(), ensure_ascii=False, indent=2))
        return 0

    from coletor.armazenamento.data_storage import resolve_storage, activate_storage, assert_available
    selected_storage = resolve_storage(args.output_dir, args.empresa, project_root=ROOT)
    activate_storage(selected_storage)
    args.output_dir = selected_storage.data_dir
    LOG.info("Armazenamento: %s", json.dumps(selected_storage.payload(), ensure_ascii=False))

    if args.no_firebase:
        enable_firebase = False
    else:
        enable_firebase = args.firebase or os.getenv("ROTALOG_UPLOAD_FIREBASE", "false").strip().lower() in ("true", "1", "yes")

    if args.reconciliar_agendado:
        from coletor.historico.agenda import reconciliar_historico

        store = _init_firebase_storage(args.empresa)[0] if enable_firebase else None
        result = reconciliar_historico(
            Path(args.output_dir).resolve(), args.empresa,
            enable_firebase=enable_firebase, firebase_store=store,
        )
        print(json.dumps(result, ensure_ascii=False), flush=True)
        return 0 if result["status"] == "success" else 1

    # Chave para rodar a varredura do mês (fechamento de faturamento)
    if args.mes_anterior or args.mes_anterior_agendado or args.mes:
        return executar_fechamento_mes(
            mes_str=args.mes or "anterior",
            output_dir=args.output_dir,
            empresa=args.empresa,
            enable_firebase=enable_firebase,
            scheduled=args.mes_anterior_agendado,
        )

    # Chave para rodar a coleta de histórico diário separadamente
    if args.historico is not None:
        return executar_historico(
            target_date_str=args.historico,
            data_fim_str=args.historico_fim,
            output_dir=args.output_dir,
            empresa=args.empresa,
            enable_firebase=enable_firebase,
        )

    if args.interval_seconds is not None and args.interval_seconds < 30:
        parser.error("--interval-seconds deve ser no mínimo 30")
    if args.peak_interval < 30 or args.offpeak_interval < 30:
        parser.error("--peak-interval e --offpeak-interval devem ser no mínimo 30")

    runner = LocalRotalogRunner(Path(args.output_dir).resolve(), args.empresa, enable_firebase=enable_firebase)
    while True:
        assert_available(selected_storage)
        result = runner.run_once()
        print(json.dumps(result, ensure_ascii=False), flush=True)
        if args.once:
            return 0 if result["status"] == "success" else 1
        elapsed = float(result.get("durationSeconds", 0))

        if args.interval_seconds is not None:
            cycle_interval = args.interval_seconds
        else:
            cycle_interval = get_adaptive_interval_seconds(
                peak_interval=args.peak_interval,
                offpeak_interval=args.offpeak_interval,
            )

        time.sleep(result.get("retryDelaySeconds", max(1, cycle_interval - elapsed)))


if __name__ == "__main__":
    raise SystemExit(main())

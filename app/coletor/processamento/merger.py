"""Lógica de negócio para consolidação, deduplicação e mesclagem diária de equipes e serviços."""

from __future__ import annotations

import datetime
import hashlib
import os
import re
import typing
from zoneinfo import ZoneInfo

from coletor.equipes.identidade import normalize_team_key
from coletor.processamento.parser import _eh_protocolo_valido, normalizar_categoria
from coletor.armazenamento.storage_io import LOCAL_TZ, company_key, _safe_team_key


def _iso_local(value: typing.Any, day: str | None = None) -> str | None:
    if value in (None, "", "-"):
        return None
    if isinstance(value, (int, float)) and value > 1000000000000:
        return datetime.datetime.fromtimestamp(value / 1000, LOCAL_TZ).isoformat()
    raw = str(value).strip()
    if len(raw) == 5 and raw[2] == ":" and day:
        try:
            return datetime.datetime.fromisoformat(f"{day}T{raw}:00").replace(tzinfo=LOCAL_TZ).isoformat()
        except ValueError:
            return None
    if len(raw) == 8 and raw[2] == ":" and raw[5] == ":" and day:
        try:
            return datetime.datetime.fromisoformat(f"{day}T{raw}").replace(tzinfo=LOCAL_TZ).isoformat()
        except ValueError:
            return None
    try:
        parsed = datetime.datetime.fromisoformat(raw.replace("Z", "+00:00"))
        if parsed.tzinfo is None:
            parsed = parsed.replace(tzinfo=LOCAL_TZ)
        return parsed.astimezone(LOCAL_TZ).isoformat()
    except ValueError:
        return None


def _extrair_data_base(service: dict[str, typing.Any], day: str) -> str:
    for field in ("inicioIso", "inicio_iso", "fimIso", "fim_iso"):
        val = str(service.get(field) or "").strip()
        if len(val) >= 10 and val[4] == "-" and val[7] == "-":
            try:
                datetime.date.fromisoformat(val[:10])
                return val[:10]
            except ValueError:
                pass

    for field in ("inicio_ms", "timestampMs", "start"):
        val = service.get(field)
        if isinstance(val, (int, float)) and val > 1000000000000:
            dt = datetime.datetime.fromtimestamp(val / 1000, LOCAL_TZ)
            return dt.date().isoformat()

    hora_str = str(service.get("inicioDeslocamento") or service.get("inicioExecucao") or "").strip()
    if len(hora_str) == 5 and hora_str[2] == ":":
        try:
            ref_dt = datetime.datetime.fromisoformat(f"{day}T{hora_str}:00").replace(tzinfo=LOCAL_TZ)
            agora = datetime.datetime.now(LOCAL_TZ)
            if day == agora.date().isoformat() and ref_dt > agora + datetime.timedelta(minutes=15):
                ontem = (datetime.date.fromisoformat(day) - datetime.timedelta(days=1)).isoformat()
                return ontem
        except Exception:
            pass

    return day


def _formatar_horarios_servico(service: dict[str, typing.Any], base_day: str, observed_at: str | None = None) -> dict[str, typing.Any]:
    raw_desloc = service.get("inicioDeslocamento") or service.get("inicioIso")
    raw_exec = service.get("inicioExecucao")
    raw_fim = service.get("termino") or service.get("fimIso") or service.get("fimExecucao")
    raw_retorno = service.get("retorno")

    cur_day = datetime.date.fromisoformat(base_day)
    prev_dt: datetime.datetime | None = None

    result: dict[str, typing.Any] = {
        "inicioDeslocamento": None,
        "inicioExecucao": None,
        "fimExecucao": None,
        "retorno": None,
    }

    for key, raw_val in [
        ("inicioDeslocamento", raw_desloc),
        ("inicioExecucao", raw_exec),
        ("fimExecucao", raw_fim),
        ("retorno", raw_retorno),
    ]:
        if not raw_val or str(raw_val).strip() in ("", "-"):
            continue

        if isinstance(raw_val, (int, float)) and raw_val > 1000000000000:
            dt_val = datetime.datetime.fromtimestamp(raw_val / 1000, LOCAL_TZ)
            prev_dt = dt_val
            result[key] = dt_val.isoformat()
            continue

        raw_str = str(raw_val).strip()
        dt_val: datetime.datetime | None = None

        if len(raw_str) == 5 and raw_str[2] == ":":
            try:
                candidate = datetime.datetime.fromisoformat(f"{cur_day.isoformat()}T{raw_str}:00").replace(tzinfo=LOCAL_TZ)
                if prev_dt and prev_dt.hour >= 21 and int(raw_str[:2]) < 6:
                    cur_day = cur_day + datetime.timedelta(days=1)
                    candidate = datetime.datetime.fromisoformat(f"{cur_day.isoformat()}T{raw_str}:00").replace(tzinfo=LOCAL_TZ)
                dt_val = candidate
            except ValueError:
                dt_val = None
        elif len(raw_str) == 8 and raw_str[2] == ":" and raw_str[5] == ":":
            try:
                candidate = datetime.datetime.fromisoformat(f"{cur_day.isoformat()}T{raw_str}").replace(tzinfo=LOCAL_TZ)
                if prev_dt and prev_dt.hour >= 21 and int(raw_str[:2]) < 6:
                    cur_day = cur_day + datetime.timedelta(days=1)
                    candidate = datetime.datetime.fromisoformat(f"{cur_day.isoformat()}T{raw_str}").replace(tzinfo=LOCAL_TZ)
                dt_val = candidate
            except ValueError:
                dt_val = None
        else:
            try:
                parsed = datetime.datetime.fromisoformat(raw_str.replace("Z", "+00:00"))
                if parsed.tzinfo is None:
                    parsed = parsed.replace(tzinfo=LOCAL_TZ)
                dt_val = parsed.astimezone(LOCAL_TZ)
            except ValueError:
                dt_val = None

        if dt_val:
            prev_dt = dt_val
            result[key] = dt_val.isoformat()

    _validar_execucao(result, observed_at)
    for discarded in result.get("horariosDescartados") or []:
        discarded["valor"] = raw_exec

    if result["inicioExecucao"] and result["fimExecucao"]:
        if result["fimExecucao"] < result["inicioExecucao"]:
            result["fimExecucao"] = result["inicioExecucao"]

    if result["fimExecucao"] and result["retorno"]:
        if result["retorno"] < result["fimExecucao"]:
            result["retorno"] = result["fimExecucao"]

    return result


def _service_id(team_key: str, service: dict[str, typing.Any]) -> str:
    existing = str(service.get("serviceId") or "").strip()
    if existing:
        if not existing.startswith(team_key + "_"):
            raise ValueError("serviceId pertence a outra equipe")
        return existing
    identity = "|".join(
        str(value or "")
        for value in (
            team_key,
            service.get("inicioIso") or service.get("inicioDeslocamento") or service.get("inicioExecucao"),
        )
    )
    return f"{team_key}_{hashlib.sha256(identity.encode('utf-8')).hexdigest()[:24]}"


def _validar_execucao(service: dict, observed_at: str | None = None) -> None:
    """Valida execução sem inventar horários e alinha as transições derivadas."""
    execution = _iso_local(service.get("inicioExecucao"))
    departure = _iso_local(service.get("inicioDeslocamento"))
    observed = _iso_local(observed_at) if observed_at else datetime.datetime.now(LOCAL_TZ).isoformat()
    reason = None
    if execution and departure and datetime.datetime.fromisoformat(execution) < datetime.datetime.fromisoformat(departure):
        reason = "ANTERIOR_AO_DESLOCAMENTO"
    elif execution and datetime.datetime.fromisoformat(execution) > datetime.datetime.fromisoformat(observed):
        reason = "POSTERIOR_A_COLETA"
    if reason:
        service.setdefault("horariosDescartados", []).append({
            "campo": "inicioExecucao", "valor": service["inicioExecucao"],
            "motivo": reason, "observadoEm": observed,
        })
        service["inicioExecucao"] = None
        execution = None
    transitions = []
    for transition in service.get("transitions") or []:
        if not isinstance(transition, dict):
            continue
        if str(transition.get("status") or transition.get("statusAtual") or "").upper() == "EXECUCAO":
            if not execution:
                continue
            dt = datetime.datetime.fromisoformat(execution)
            transition = {**transition, "timestampMs": int(dt.timestamp() * 1000), "hora": dt.strftime("%H:%M")}
        transitions.append(transition)
    service["transitions"] = transitions


def compact_service(team_key: str, day: str, service: dict[str, typing.Any], observed_at: str | None = None) -> dict[str, typing.Any]:
    lat = service.get("latitude")
    lon = service.get("longitude")
    if lat is None and isinstance(service.get("geolocalizacao"), dict):
        lat = service["geolocalizacao"].get("latitude")
        lon = service["geolocalizacao"].get("longitude")

    fila_conclusao = service.get("filaNaConclusao")
    if isinstance(fila_conclusao, dict):
        fila_conclusao = {
            "emergencia": int(fila_conclusao.get("emergencia") or 0),
            "comercial": int(fila_conclusao.get("comercial") or 0),
        }

    status_atual = service.get("status") or service.get("statusAtual")
    base_day = _extrair_data_base(service, day)
    observed_at = observed_at or service.get("observadoEm") or service.get("updatedAtIso")
    horarios = _formatar_horarios_servico(service, base_day, observed_at)

    result = {
        "categoria": normalizar_categoria(service.get("categoria")),
        "tipo": service.get("tipo"),
        "protocolo": service.get("protocolo") or service.get("ssId") or None,
        "inicioDeslocamento": horarios["inicioDeslocamento"],
        "inicioExecucao": horarios["inicioExecucao"],
        "fimExecucao": horarios["fimExecucao"],
        "retorno": horarios["retorno"],
        "latitude": lat,
        "longitude": lon,
        "serviceId": _service_id(team_key, service),
        "statusAtual": status_atual,
        "sequencia": service.get("sequencia") or None,
        "baseDay": base_day,
        "camposEstimados": list(service.get("camposEstimados") or []),
        "transitions": list(service.get("transitions") or []),
        "horariosDescartados": list(service.get("horariosDescartados") or []) + list(horarios.get("horariosDescartados") or []),
    }
    _validar_execucao(result, observed_at)
    dates = sorted({
        str(value)[:10]
        for field, value in horarios.items()
        if field in ("inicioDeslocamento", "inicioExecucao", "fimExecucao", "retorno")
        if value and len(str(value)) >= 10
    })
    result["calendarDates"] = dates
    observed = {
        str(item.get("status") or item.get("statusAtual") or "").upper()
        for item in result["transitions"] if isinstance(item, dict)
    }
    if status_atual:
        observed.add(str(status_atual).upper())
    result["lifecycle"] = {
        "deslocamentoObservado": "DESLOCAMENTO" in observed,
        "execucaoObservada": "EXECUCAO" in observed,
        "conclusaoObservada": "CONCLUSAO" in observed,
    }
    if fila_conclusao is not None and status_atual == "CONCLUSAO":
        result["filaNaConclusao"] = fila_conclusao
    return result


def _compact_interval(day: str, interval: dict[str, typing.Any]) -> dict[str, typing.Any] | None:
    start = _iso_local(interval.get("inicioIso") or interval.get("inicio"), day)
    if not start and interval.get("inicio_ms"):
        start = _iso_local(int(interval["inicio_ms"]), day)
    if not start:
        return None
    end = _iso_local(interval.get("fimIso") or interval.get("fim"), day)
    if not end and interval.get("fim_ms"):
        end = _iso_local(int(interval["fim_ms"]), day)
    duracao = None
    if start and end:
        try:
            d_start = datetime.datetime.fromisoformat(start)
            d_end = datetime.datetime.fromisoformat(end)
            duracao = int((d_end - d_start).total_seconds() // 60)
        except Exception:
            duracao = None
    return {"inicio": start, "fim": end, "duracaoMinutos": duracao}


def _merge_service_records(team_key: str, records: list[dict[str, typing.Any]]) -> dict[str, dict[str, typing.Any]]:
    result = {}
    keys = {}
    starts = {}
    for incoming in records:
        item = dict(incoming)
        sid = _service_id(team_key, item)
        start = item.get("inicioDeslocamento") or item.get("inicioExecucao")
        prot = str(item.get("protocolo") or "").strip()
        prot_valid = _eh_protocolo_valido(prot)
        key = (team_key, start, prot) if start and prot_valid else None

        target = None
        if key and key in keys:
            target = keys[key]
        elif sid in result:
            target = sid
        elif start and (team_key, start) in starts:
            target = starts[(team_key, start)]
        else:
            target = sid

        old = result.get(target, {})
        old_prot = str(old.get("protocolo") or "").strip()
        old_start = old.get("inicioDeslocamento") or old.get("inicioExecucao")
        if old and old_prot and prot_valid and old_prot != prot:
            suffix = hashlib.sha256(repr((sid, start, prot)).encode()).hexdigest()[:24]
            target = f"{team_key}_{suffix}"
            old = result.get(target, {})

        merged = dict(old)
        old_time = old.get("observadoEm")
        new_time = item.get("observadoEm")
        stale = bool(old_time and new_time and
                     datetime.datetime.fromisoformat(new_time) < datetime.datetime.fromisoformat(old_time))
        for field, value in item.items():
            if field == "filaNaConclusao" and merged.get("filaNaConclusao") is not None:
                continue
            if value is not None and value != "" and (not stale or merged.get(field) in (None, "")):
                merged[field] = value
        if not stale and item.get("horariosDescartados") and not item.get("inicioExecucao"):
            merged["inicioExecucao"] = None
        merged["horariosDescartados"] = list(old.get("horariosDescartados") or [])
        for discarded in item.get("horariosDescartados") or []:
            if discarded not in merged["horariosDescartados"]:
                merged["horariosDescartados"].append(discarded)
        _validar_execucao(merged, merged.get("observadoEm"))
        if old.get("statusAtual") == "CONCLUSAO" and item.get("statusAtual") in ("EXECUCAO", "DESLOCAMENTO"):
            merged["statusAtual"] = "CONCLUSAO"
        if merged.get("statusAtual") == "CONCLUSAO" and merged.get("interrupcao"):
            merged.pop("interrupcao", None)
            merged.pop("semExecucaoType", None)
        tipos = list(old.get("historicoTipos") or [])
        for tipo in (old.get("tipo"), item.get("tipo")):
            if tipo and tipo not in tipos:
                tipos.append(tipo)
        if tipos:
            merged["historicoTipos"] = tipos
        merged["serviceId"] = target
        result[target] = merged
        if key:
            keys[key] = target
        if start:
            starts[(team_key, start)] = target
    return result


def merge_daily_document(
    previous: dict[str, typing.Any] | None,
    current: dict[str, typing.Any],
    day: str,
    *,
    allow_identity_uncertainty: bool = False,
) -> dict[str, typing.Any]:
    team_key = _safe_team_key(current.get("teamKey") or current.get("equipe"))
    previous = previous or {}
    if previous.get("teamKey") and previous["teamKey"] != team_key:
        raise ValueError("Historico pertence a outra equipe")
    identity_conflict = bool(previous.get("teamId") and current.get("teamId") and previous["teamId"] != current["teamId"])
    unresolved = previous.get("identityResolution") if previous.get("identitySource") == "UNRESOLVED" else None
    if identity_conflict and not allow_identity_uncertainty:
        raise ValueError("Historico pertence a outra identidade permanente")
    if previous.get("date") and previous["date"] != day:
        raise ValueError("Historico pertence a outra data")

    raw_turno = current.get("turno") or {}
    current_shift_start = _iso_local(
        raw_turno.get("inicio_iso") or raw_turno.get("inicioIso") or raw_turno.get("inicio"),
        day,
    )

    # Recupera serviços anteriores (compatível com v2 ordensServico.historico ou v1 services)
    records = []
    if isinstance(previous.get("ordensServico"), dict):
        records = [dict(s) for s in previous["ordensServico"].get("historico", [])]
        if previous["ordensServico"].get("atual"):
            records.append(dict(previous["ordensServico"]["atual"]))
    elif "services" in previous:
        records = [dict(s) for s in previous.get("services", [])]

    existing_concluded_ids = {
        _service_id(team_key, s)
        for s in records
        if isinstance(s, dict) and s.get("statusAtual") == "CONCLUSAO" and s.get("filaNaConclusao") is not None
    }

    for field in ("ssExecutadas", "ssEmAndamento", "services", "bdoList"):
        for raw in current.get(field) or []:
            item = compact_service(team_key, day, raw, current.get("updatedAtIso") or current.get("updatedAt"))
            service_start = item.get("inicioDeslocamento") or item.get("inicioExecucao")
            if current_shift_start and service_start and str(service_start) < str(current_shift_start):
                # A timeline pode continuar exibindo o plantão anterior. Ele permanece
                # no arquivo da data operacional de origem e não é copiado para o novo turno.
                continue
            if current_shift_start and str(current_shift_start)[:10] == day:
                item["baseDay"] = day
            item["observadoEm"] = current.get("updatedAtIso") or current.get("updatedAt")
            for meta in ("fonteProtocolo", "validacaoProtocolo", "protocoloBruto"):
                if raw.get(meta) is not None:
                    item[meta] = raw[meta]
            if item.get("statusAtual") == "CONCLUSAO" and "filaNaConclusao" not in item:
                sid_check = _service_id(team_key, item)
                if sid_check not in existing_concluded_ids:
                    item["filaNaConclusao"] = {
                        "emergencia": int(current.get("ssPendentesEmergenciaCount") or 0),
                        "comercial": int(current.get("ssPendentesComercialCount") or 0),
                    }
            records.append(item)
    service_map = _merge_service_records(team_key, records)

    # Intervalos anteriores e novos
    prev_intervals = []
    if isinstance(previous.get("jornada"), dict):
        prev_intervals = previous["jornada"].get("intervalos") or []
    elif isinstance(previous.get("turno"), dict):
        prev_intervals = previous["turno"].get("intervalos") or []

    interval_map = {
        str(item.get("inicio")): dict(item)
        for item in prev_intervals
        if isinstance(item, dict) and item.get("inicio")
    }
    raw_intervals = current.get("intervalos") or []
    if not raw_intervals and current.get("intervalo"):
        raw_intervals = [current["intervalo"]]
    for raw_interval in raw_intervals:
        compact_interval = _compact_interval(day, raw_interval)
        if compact_interval:
            previous_interval = interval_map.get(compact_interval["inicio"], {})
            interval_map[compact_interval["inicio"]] = {
                **previous_interval,
                **{key: value for key, value in compact_interval.items() if value is not None},
            }

    turno = current.get("turno") or {}
    services = [
        srv for srv in sorted(service_map.values(), key=lambda item: str(item.get("inicioDeslocamento") or item.get("inicioExecucao") or ""))
        if (srv.get("baseDay") == day or str(srv.get("inicioDeslocamento") or srv.get("inicioExecucao") or "")[:10] == day)
    ]
    activity_raw = current.get("atividadeAtual") or {}
    current_service = compact_service(team_key, day, activity_raw, current.get("updatedAtIso") or current.get("updatedAt")) if activity_raw else None

    def is_current_service(service):
        if current_service is None:
            return False
        protocol = service.get("protocolo")
        current_protocol = current_service.get("protocolo")
        if protocol and current_protocol and protocol != current_protocol:
            return False
        return service.get("serviceId") == current_service.get("serviceId")

    # Uma nova SS evidencia a interrupção da anterior; a ausência, sozinha,
    # não comprova retirada. Não criar conclusão ou retorno para a SS interrompida.
    active_in_list = [srv for srv in services if srv.get("statusAtual") in ("EXECUCAO", "DESLOCAMENTO")]
    if current_service and current_service.get("statusAtual") in ("DESLOCAMENTO", "EXECUCAO"):
        next_start = current_service.get("inicioDeslocamento") or current_service.get("inicioExecucao")
        for srv in active_in_list:
            start = srv.get("inicioDeslocamento") or srv.get("inicioExecucao")
            if is_current_service(srv) or not start or not next_start or start >= next_start:
                continue
            status = "RETIRADO_PELO_COD" if srv["statusAtual"] == "EXECUCAO" else "DESLOCAMENTO_ISOLADO"
            srv["statusAtual"] = status
            srv["semExecucaoType"] = status
            srv["interrupcao"] = {
                "inferida": True,
                "observadoEm": current.get("updatedAtIso") or current.get("updatedAt"),
                "servicoSeguinteId": current_service.get("serviceId"),
                "protocoloSeguinte": current_service.get("protocolo"),
            }

    # Fila de pendências (usada para registrar filaNaAbertura se o turno estiver abrindo)
    fila_total = int(current.get("ssPendentesCount") or 0)
    fila_emergencia = int(current.get("ssPendentesEmergenciaCount") or 0)
    fila_comercial = int(current.get("ssPendentesComercialCount") or 0)

    # Status e horários do turno
    status_turno = "ABERTO" if (turno.get("aberto") or current.get("estadoConsolidado") == "ABERTO" or current_service) else ("FECHADO" if turno.get("classificacao") == "FECHADO" else "FECHADO")
    ini_turno = _iso_local(turno.get("inicio_iso") or turno.get("inicioIso") or turno.get("inicio"), day)
    if not ini_turno and isinstance(previous.get("jornada"), dict):
        ini_turno = _iso_local((previous["jornada"].get("turno") or {}).get("inicio"))
    elif not ini_turno and isinstance(previous.get("turno"), dict):
        ini_turno = _iso_local(previous["turno"].get("inicio"))

    fim_turno = _iso_local(turno.get("fim_iso") or turno.get("fimIso") or turno.get("fim"), day)
    duracao_minutos = None
    if ini_turno and fim_turno:
        try:
            d_ini = datetime.datetime.fromisoformat(ini_turno)
            d_fim = datetime.datetime.fromisoformat(fim_turno)
            duracao_minutos = int((d_fim - d_ini).total_seconds() // 60)
        except Exception:
            duracao_minutos = None

    # Fila na abertura de turno
    prev_fila_abertura = None
    if isinstance(previous.get("jornada"), dict):
        prev_fila_abertura = (previous["jornada"].get("turno") or {}).get("filaNaAbertura")
    elif isinstance(previous.get("turno"), dict):
        prev_fila_abertura = previous["turno"].get("filaNaAbertura")

    if prev_fila_abertura is not None:
        fila_na_abertura = prev_fila_abertura
    elif status_turno == "ABERTO":
        fila_na_abertura = {
            "emergencia": fila_emergencia,
            "comercial": fila_comercial,
        }
    else:
        fila_na_abertura = None

    # Preservar também SS ausentes da coleta, sem classificá-las como retiradas.
    historico = [srv for srv in services if not is_current_service(srv)]

    prev_version = int(previous.get("version") or (previous.get("current") or {}).get("version") or 0)
    prev_date = str(previous.get("date") or "")
    daily_version = 1 if prev_date != day else (prev_version + 1 if previous else 1)

    # Consolidação dos turnos ocorridos no dia
    turnos_map: dict[str, dict[str, typing.Any]] = {}
    prev_turnos = (previous.get("jornada") or {}).get("turnos") or []
    for t in prev_turnos:
        if isinstance(t, dict):
            k = str(t.get("inicio") or t.get("fim") or "")
            if k:
                turnos_map[k] = dict(t)
    curr_turnos = turno.get("turnos") or []
    for t in curr_turnos:
        if isinstance(t, dict):
            k = str(t.get("inicio") or t.get("fim") or "")
            if k:
                turnos_map[k] = {**turnos_map.get(k, {}), **t}

    if not turnos_map and (ini_turno or fim_turno):
        k = str(ini_turno or fim_turno)
        turnos_map[k] = {
            "tipo": "REGULAR",
            "status": status_turno,
            "inicio": ini_turno,
            "fim": fim_turno,
            "duracaoMinutos": duracao_minutos,
        }
    turnos_consolidados = sorted(turnos_map.values(), key=lambda t: str(t.get("inicio") or t.get("fim") or ""))
    artigo66_info = turno.get("artigo66") or (previous.get("jornada") or {}).get("artigo66")

    result = {
        "schemaVersion": 3,
        "company": current.get("empresa") or previous.get("company") or previous.get("empresa"),
        "companyKey": company_key(
            current.get("empresa") or previous.get("company") or previous.get("empresa")
        ),
        "teamKey": team_key,
        "teamId": current.get("teamId") or previous.get("teamId"),
        "membersKey": current.get("membersKey") or previous.get("membersKey"),
        "identitySource": current.get("identitySource") or previous.get("identitySource"),
        "date": day,
        "operationalDate": day,
        "updatedAt": current.get("updatedAtIso") or current.get("updatedAt"),
        "timezone": str(LOCAL_TZ),
        "version": daily_version,
        "conexao": {
            "isOnline": bool(current.get("isOnline")),
            "status": current.get("statusConexao") or "offline",
            "veiculo": current.get("veiculo") or "",
            "identificadorEquipamento": current.get("identificadorEquipamento") or "",
            "colaborador": current.get("colaborador") or "",
            "origemResolucao": current.get("origemResolucaoEquipe") or "",
        },
        "jornada": {
            "turno": {
                "status": status_turno,
                "inicio": ini_turno,
                "fim": fim_turno,
                "duracaoMinutos": duracao_minutos,
                "filaNaAbertura": fila_na_abertura,
                "vehicleCodeAtShiftOpen": (
                    ((previous.get("jornada") or {}).get("turno") or {}).get("vehicleCodeAtShiftOpen")
                    or team_key
                ),
            },
            "turnos": turnos_consolidados,
            "artigo66": artigo66_info,
            "emIntervalo": bool(
                ((current.get("intervalo") or {}).get("em_intervalo") and not (current.get("intervalo") or {}).get("fim_ms") and not (current.get("intervalo") or {}).get("fimIso"))
                or current.get("estadoConsolidado") == "INTERVALO"
            ) and current_service is None,
            "intervalos": sorted(interval_map.values(), key=lambda item: str(item.get("inicio") or "")),
        },
        "ordensServico": {
            "atual": current_service,
            "historico": historico,
        },
    }
    if identity_conflict or unresolved:
        resolution = dict(unresolved or {})
        candidates = set(resolution.get("candidateTeamIds") or [])
        candidates.update(value for value in (previous.get("teamId"), current.get("teamId")) if value)
        reported = set(resolution.get("reportedMembers") or [])
        reported.update(value for value in (previous.get("membersKey"), current.get("membersKey")) if value)
        # Só os nomes presentes em todas as composições são identificáveis.
        common = set.intersection(*(set(value.split("|")) for value in reported)) if reported else set()
        result.update(teamId=None, membersKey=None, identitySource="UNRESOLVED")
        result["identityResolution"] = {
            **resolution, "status": "PENDENTE", "reason": "CONFLICTING_TEAM_IDENTITIES",
            "candidateTeamIds": sorted(candidates), "reportedMembers": sorted(reported),
            "identifiedMembers": sorted(common),
        }
        result["conexao"]["colaborador"] = " ".join(sorted(common) + ["NÃO IDENTIFICADO"])
    for turno_item in result["jornada"]["turnos"]:
        inicio = turno_item.get("inicio")
        if inicio:
            turno_item["vehicleCodeAtShiftOpen"] = turno_item.get("vehicleCodeAtShiftOpen") or team_key
            turno_item["turnoId"] = turno_item.get("turnoId") or (
                f"{team_key}_{str(inicio)[:19].replace('-', '').replace(':', '').replace('T', '_')}"
            )
            turno_item["operationalDate"] = str(inicio)[:10]
            dates = {str(inicio)[:10]}
            if turno_item.get("fim"):
                dates.add(str(turno_item["fim"])[:10])
            turno_item["calendarDates"] = sorted(dates)
            turno_item["atravessouMeiaNoite"] = len(dates) > 1
    for service in result["ordensServico"]["historico"]:
        start = str(service.get("inicioDeslocamento") or service.get("inicioExecucao") or "")
        matching = next((
            item for item in reversed(result["jornada"]["turnos"])
            if item.get("inicio") and start >= str(item["inicio"])
            and (not item.get("fim") or start <= str(item["fim"]))
        ), None)
        if matching:
            service["turnoId"] = matching.get("turnoId")
            service["operationalDate"] = matching.get("operationalDate")
    result["shifts"] = result["jornada"]["turnos"]
    result["breaks"] = result["jornada"]["intervalos"]
    result["services"] = result["ordensServico"]["historico"]
    return result

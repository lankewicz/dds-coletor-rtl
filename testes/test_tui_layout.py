"""Verifica o layout pelo mesmo renderizador usado no terminal."""
from types import SimpleNamespace
import unittest
from unittest.mock import patch

import tui


class ScreenError(Exception):
    pass


TERMINAL = SimpleNamespace(
    error=ScreenError, has_colors=lambda: True, color_pair=lambda value: value << 8,
    A_BOLD=1 << 16, ACS_ULCORNER="┌", ACS_URCORNER="┐", ACS_LLCORNER="└",
    ACS_LRCORNER="┘", ACS_HLINE="─", ACS_VLINE="│",
)


class Screen:
    def __init__(self, height=42, width=180):
        self.height, self.width = height, width
        self.erase()

    def erase(self):
        self.cells = [[(" ", 0) for _ in range(self.width)] for _ in range(self.height)]

    def getmaxyx(self):
        return self.height, self.width

    def addstr(self, row, column, text, attr=0):
        if row < 0 or row >= self.height or column < 0 or column + len(text) > self.width:
            raise AssertionError(f"Texto fora da tela: {row}, {column}, {text}")
        for offset, char in enumerate(text):
            self.cells[row][column + offset] = char, attr

    def addch(self, row, column, char, attr=0):
        self.addstr(row, column, char if isinstance(char, str) else chr(char), attr)

    def hline(self, row, column, char, length, attr=0):
        self.addstr(row, column, char * length, attr)

    def refresh(self):
        pass

    def text(self):
        return ["".join(char for char, _ in row).rstrip() for row in self.cells]


def sample_state():
    state = tui.TuiState(viewer_mode=True)
    state.last_result = {
        "status": "success", "startedAt": "2026-10-14T16:09:43-03:00",
        "finishedAt": "2026-10-14T16:10:18-03:00", "durationSeconds": 34.864,
        "scrapeDurationSeconds": 14.447, "totalTeams": 99, "updatedTeams": 17,
        "ignoredTeams": 82, "firebaseSyncStatus": "uploaded", "firebaseUploaded": True,
        "bytesUploaded": 256717, "dailySyncPending": 0, "dailySyncFailed": 0,
        "events": {"local": [{"team": f"E{3100 + i}", "action": "Correção de OS"} for i in range(36)],
                   "cloud": [{"team": "E4A20", "action": "51049390: Concluído"}]},
    }
    state.history = [state.last_result]
    state.storage = {"mode": "ssd", "data_dir": "/mnt/ssd/dds-coletor-rtl/chicoeletro/dados-local",
                     "uuid": "185b3d33-422b-493c-8d1a-ccd3b914f038", "device": "/dev/sda1"}
    state.device_health = {
        "overall": "healthy", "temperatureC": 65.8, "storage": state.storage,
        "memory": {"availablePercent": 46.3}, "issues": [],
        "disk": {"freeBytes": 207.7 * 1024**3, "totalBytes": 219 * 1024**3,
                 "usedPercent": 0.04, "model": "KINGSTON SA400S37240G", "device": "/dev/sda",
                 "smart": {"status": "passed", "temperatureC": 42, "powerOnHours": 11554,
                           "crcErrors": 0, "powerCycles": 1539}},
    }
    return state


class TuiLayoutTests(unittest.TestCase):
    def test_daily_fallback_shows_metrics_and_dates_instead_of_current_status(self):
        state = self.team_state()
        state.last_result = {"status": "error", "error": "Timeline vazia"}
        state.history = [state.last_result]
        state.daily_snapshot = {"data": "2026-10-21", "collectedAt": "2026-10-22T05:00:00-03:00",
                                "outdated": True, "rows": [("E9000", 12, 145.3, 130.0)]}
        for width in (80, 180):
            state.active_panel = "teams"
            text = "\n".join(self.render(state, width=width))
            self.assertIn("ULTIMA COLETA DIARIA", text)
            self.assertIn("21/10/2026", text)
            self.assertIn("Coletado 22/10 05:00", text)
            self.assertIn("E9000", text)
            self.assertIn("145,3", text)
            self.assertNotIn("SITUACAO ATUAL", text)
            self.assertNotIn("C/E: fila", text)
            self.assertNotIn("E2000", text)
        state.teams_expanded = True
        expanded = "\n".join(self.render(state))
        self.assertIn("ULTIMA COLETA DIARIA", expanded)
        self.assertNotIn("DESLOCAMENTO", expanded)

    def test_last_valid_collection_remains_visible_after_days_of_errors(self):
        state = self.team_state()
        state.last_result = {"status": "error", "error": "Timeline vazia " * 30,
                             "finishedAt": "2026-10-22T10:00:00-03:00"}
        state.history = [state.last_result]
        text = "\n".join(self.render(state, height=24, width=80))
        self.assertIn("Ultima coleta valida: 20/10/2026 09:30:00", text)
        wide = "\n".join(self.render(state))
        self.assertIn("Desatualizado | 20/10 09:30:00", wide)

    def test_last_valid_collection_unknown_is_explicit(self):
        state = sample_state()
        state.last_result = {"status": "error"}
        state.history = [state.last_result]
        self.assertIn("Ultima coleta valida: sem registro", "\n".join(self.render(state)))

    def test_last_valid_collection_falls_back_to_success_log(self):
        text = "\n".join(self.render(sample_state()))
        self.assertIn("Ultima coleta valida: 14/10/2026 16:10:18", text)

    def team_state(self):
        state = sample_state()
        state.teams_error = None
        state.teams_collected_at = "2026-10-20T09:30:00-03:00"
        state.team_snapshots = {
            f"E{2000+i}": {"jornada": {"turno": {"status": "ABERTO"}},
                          "ordensServico": {"atual": {"statusAtual": "EXECUCAO", "inicioExecucao": "2026-10-20T09:00:00-03:00"}},
                          "fila": {"comercial": i, "emergencia": 1}} for i in range(60)}
        return state

    def test_current_panel_uses_quarter_width_and_independent_scroll(self):
        state = self.team_state()
        rows = self.render(state)
        self.assertIn("SITUACAO ATUAL", "\n".join(rows))
        self.assertTrue(any("EVENTOS DE EQUIPES" in row and "SITUACAO ATUAL" in row for row in rows))
        team_header = next(row for row in rows if "Situacao" in row and "Hora" in row)
        self.assertGreaterEqual(team_header.index("Equipe"), 130)
        self.assertIn("09:00:00", "\n".join(rows))
        state.active_panel = "teams"
        state.teams_scroll = 40
        scrolled = "\n".join(self.render(state))
        self.assertIn("E2040", scrolled)
        self.assertNotIn("E2000", scrolled)
        self.assertEqual(state.events_scroll, 0)

    def test_narrow_terminal_can_switch_to_current_teams(self):
        state = self.team_state()
        state.active_panel = "teams"
        rows = self.render(state, height=24, width=80)
        self.assertIn("SITUACAO ATUAL", "\n".join(rows))
        self.assertIn("09:00:00", "\n".join(rows))
        self.assertNotIn("EVENTOS DE EQUIPES", "\n".join(rows))

    def test_e_expanded_mode_shows_only_team_panel_on_wide_screen(self):
        state = self.team_state()
        state.active_panel = "teams"
        state.teams_expanded = True
        text = "\n".join(self.render(state, height=42, width=180))
        self.assertIn("SITUACAO DAS EQUIPES", text)
        for name in ("DESLOCAMENTO", "EXECUCAO", "INTERVALO", "SEM EXECUCAO", "FECHADO", "CONCLUSOES RECENTES"):
            self.assertIn(name, text)
        self.assertNotIn("EVENTOS DE EQUIPES", text)
        self.assertIn("Voltar", text)

    def test_current_hour_does_not_use_collection_or_estimated_time(self):
        from datetime import datetime
        now = datetime.fromisoformat("2026-10-20T10:00:00-03:00")
        rows = tui._team_current_rows({
            "E2269": {"jornada": {"emIntervalo": True, "intervaloAtual": {"inicio": "2026-10-20T09:10:00-03:00"}}},
            "E3552": {"ordensServico": {"atual": {"statusAtual": "EXECUCAO", "inicioExecucao": "2026-10-20T09:00:00-03:00", "camposEstimados": ["inicioExecucao"]}}},
        }, now)
        self.assertEqual(rows[0][2], "09:10:00")
        self.assertEqual(rows[1][2], "—")

    def test_current_teams_sort_by_full_timestamp_with_unknown_times_last(self):
        from datetime import datetime
        now = datetime.fromisoformat("2026-10-20T01:00:00-03:00")
        def opened(value):
            return {"jornada": {"turno": {"status": "ABERTO", "inicio": value}}}
        rows = tui._team_current_rows({
            "E2001": opened("2026-10-19T23:55:00-03:00"),
            "E2002": opened("2026-10-20T00:10:00-03:00"),
            "E2003": opened(None),
            "E2004": opened("2026-10-20T02:00:00-03:00"),
            "E2005": opened("2026-10-20T00:10:00-03:00"),
        }, now)
        self.assertEqual([row[0] for row in rows], ["E2002", "E2005", "E2001", "E2003", "E2004"])

    def render(self, state, height=42, width=180):
        screen = Screen(height, width)
        with patch("interface.terminal.curses", TERMINAL):
            tui._render(screen, None, state)
        return screen.text()

    def test_compact_default_keeps_events_above_quarter_screen(self):
        rows = self.render(sample_state())
        event_row = next(i for i, row in enumerate(rows) if "EVENTOS DE EQUIPES" in row)
        self.assertLess(event_row, len(rows) / 4)
        self.assertIn("SMART OK", "\n".join(rows[:event_row]))
        self.assertNotIn("185b3d33", "\n".join(rows))
        self.assertIn("E4A20", "\n".join(rows))

    def test_failure_and_critical_health_remain_visible(self):
        state = sample_state()
        state.last_result.update(status="error", error="rede indisponivel", dailySyncFailed=2)
        state.device_health.update(overall="critical", issues=[{"code": "SSD_SMART_FAILING", "severity": "critical"}])
        state.device_health["disk"]["smart"]["status"] = "failing"
        top = "\n".join(self.render(state, height=24, width=75)[:9])
        self.assertIn("FALHA", top)
        self.assertIn("SMART FALHA", top)
        self.assertIn("rede indisponivel", top)

    def test_details_preserve_identity_and_counters(self):
        state = sample_state()
        state.show_details = True
        text = "\n".join(self.render(state))
        self.assertIn("185b3d33-422b-493c-8d1a-ccd3b914f038", text)
        self.assertIn("11554", text)
        self.assertRegex(text, r"Erros CRC:\s+0")
        self.assertIn("raspagem", text.lower())
        self.assertNotIn("EVENTOS DE EQUIPES", text)

    def test_wide_details_use_two_columns_and_readable_times(self):
        state = sample_state()
        state.show_details = True
        rows = self.render(state)
        self.assertTrue(any("ULTIMA EXECUCAO" in row and "SINCRONIZACAO" in row for row in rows))
        self.assertTrue(any("SAUDE DO DISPOSITIVO" in row and "ARMAZENAMENTO" in row for row in rows))
        self.assertIn("14/10/2026 16:09:43", "\n".join(rows))
        self.assertNotIn("2026-10-14T", "\n".join(rows))

    def test_details_show_complete_error_in_red_before_panels(self):
        last = {"status": "error", "error": "Falha ao processar E2269: " + "identidade divergente " * 8}
        with patch("interface.terminal.curses", TERMINAL):
            rows = tui._detail_rows(last, {}, 72)
        first_blank = next(index for index, row in enumerate(rows) if not row)
        error = [text for row in rows[:first_blank] for _, text, color in row if color == tui.C_ERROR]
        self.assertEqual(" ".join(error), "FALHA NA COLETA: " + last["error"].strip())
        self.assertTrue(rows[0][0][1].startswith("FALHA NA COLETA"))

    def test_narrow_details_wrap_and_clamp_scroll(self):
        state = sample_state()
        state.show_details = True
        state.details_scroll = 10000
        rows = self.render(state, height=18, width=75)
        self.assertLess(state.details_scroll, 100)
        self.assertIn("execucoes.jsonl", "\n".join(rows))

    def test_minimum_screen_retains_events_and_quit_key(self):
        text = "\n".join(self.render(sample_state(), height=18, width=75))
        self.assertIn("EVENTOS DE EQUIPES", text)
        self.assertIn("[q] Sair", text)

    def test_oranges_box_displays_three_stacked_machines_next_to_summary(self):
        state = sample_state()
        state.cluster_nodes = [
            {"nodeId": "dds-01", "role": "primary", "status": "online", "overall": "healthy", "stale": False},
            {"nodeId": "dds-02", "role": "standby", "status": "online", "overall": "healthy", "stale": False},
            {"nodeId": "dds-03", "role": "standby", "status": "offline", "overall": "unknown", "stale": True},
        ]
        with patch.dict("os.environ", {"FLEET_NODE_ID": "dds-02"}, clear=False):
            rows = self.render(state, height=42, width=180)
        self.assertIn("EXECUTANDO EM: dds-02 [STANDBY]", rows[0])
        self.assertIn("RESUMO OPERACIONAL", rows[4])
        self.assertIn("ORANGES", rows[4])
        self.assertIn("● dds-01 - PRIMARIO - OK", rows[5])
        self.assertIn("● dds-02 - STANDBY - OK", rows[6])
        self.assertIn("● dds-03 - OFFLINE", rows[7])
        self.assertNotIn("| [d] Detalhes", rows[7])
        event_row = next(i for i, row in enumerate(rows) if "EVENTOS DE EQUIPES" in row)
        self.assertLess(event_row, len(rows) / 4)

    def test_oranges_box_highlights_warning_and_hides_cleanly_on_narrow_screen(self):
        state = sample_state()
        state.cluster_nodes = [
            {"nodeId": "dds-01", "role": "primary", "status": "online", "overall": "warning", "stale": False},
            {"nodeId": "dds-02", "role": "standby", "status": "offline", "overall": "unknown", "stale": True},
        ]
        wide = self.render(state, height=24, width=120)
        self.assertIn("● dds-01 - PRIMARIO - ATENCAO", wide[5])
        self.assertIn("● dds-02 - OFFLINE", wide[6])

        narrow = self.render(state, height=18, width=75)
        self.assertNotIn("ORANGES", narrow[4])
        self.assertLessEqual(len(narrow[4]), 75)

    def test_load_cluster_nodes_reads_cluster_file_and_local_fallback(self):
        from datetime import datetime, timezone
        from pathlib import Path
        import json
        import tempfile
        from interface.workers import _load_cluster_nodes

        now = datetime(2026, 12, 30, 14, 40, 0, tzinfo=timezone.utc)
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            # Sem arquivos em fleet/: retorna nó local sem heartbeat.
            empty = _load_cluster_nodes(root, now=now)
            self.assertEqual(len(empty), 1)
            self.assertEqual(empty[0]["status"], "no_heartbeat")

            # Fallback para *-heartbeat.json local.
            fleet_dir = root / "rotalog" / "fleet"
            fleet_dir.mkdir(parents=True)
            (fleet_dir / "dds-pto-heartbeat.json").write_text(json.dumps({
                "nodeId": "dds-pto",
                "status": "online",
                "heartbeatAt": "2026-12-30T14:39:30Z",
                "health": {"overall": "healthy", "collector": {"serviceActive": True}},
            }), encoding="utf-8")
            fallback = _load_cluster_nodes(root, now=now)
            self.assertEqual(fallback[0]["nodeId"], "dds-pto")
            self.assertEqual(fallback[0]["role"], "active")
            self.assertFalse(fallback[0]["stale"])

            # Prioridade para cluster-status.json com detecção de atraso.
            (fleet_dir / "cluster-status.json").write_text(json.dumps({
                "schemaVersion": 1,
                "staleAfterSeconds": 60,
                "nodes": [
                    {"nodeId": "dds-02", "role": "standby", "status": "online", "overall": "healthy", "heartbeatAt": "2026-12-30T14:35:00Z"},
                    {"nodeId": "dds-pto", "role": "primary", "status": "online", "overall": "healthy", "heartbeatAt": "2026-12-30T14:39:50Z"},
                ],
            }), encoding="utf-8")
            cluster = _load_cluster_nodes(root, now=now)
            self.assertEqual([n["nodeId"] for n in cluster], ["dds-pto", "dds-02"])
            self.assertFalse(cluster[0]["stale"])
            self.assertTrue(cluster[1]["stale"])


if __name__ == "__main__":
    unittest.main()

"""Interface interativa de terminal (Curses TUI) para monitoramento do coletor ROTALOG.

Pode rodar de duas formas:
1. Modo Visualizador Passivo (recomendado quando o systemd já está rodando):
   python tui.py --view

2. Modo Ativo (executa a raspagem diretamente no terminal):
   python tui.py --firebase --interval-seconds 120

Entrada compatível; implementação em interface.
"""
from pathlib import Path
from dotenv import load_dotenv

from caminhos import ENV_FILE
load_dotenv(ENV_FILE)

from interface.state import TZ, DAILY_HISTORY_MAX
from interface.state import (
    TuiState,
)
from interface.formatting import (
    _format_duration,
    _format_bytes,
    _format_health,
    _format_storage,
    _entry_day,
    _today_entries,
    _format_columns,
)
from interface.workers import (
    _worker,
    _update_viewer_state_timing,
    _load_runtime_status,
    _viewer_worker,
    _team_state_worker,
    _health_worker,
)
from interface.terminal import (
    _init_colors,
    _cp,
    _health_color,
    _line,
    _fill,
    _box,
)
from interface.details import (
    _detail_timestamp,
    _detail_sections,
    _detail_rows,
    _render_details,
)
from interface.panels import (
    _team_current_rows,
    _render_operational_panels,
)
from interface.view import (
    _compact_summary,
    _render,
)
from interface.controller import (
    _curses_main,
)
from interface.cli import (
    _SafeStream,
    _setup_tui_logging,
    main,
)
from interface.terminal import C_DEFAULT, C_TITLE, C_OK, C_WARN, C_ERROR, C_STATUS_OK, C_STATUS_WARN, C_STATUS_ERR, C_STATUS_RUN, C_DIM, C_ACCENT, C_HEADER_BAR


if __name__ == "__main__":
    raise SystemExit(main())

"""Layout do DDS. Resolve caminhos sem depender do diretório de execução."""
import os
from pathlib import Path

from dotenv import dotenv_values

APP = Path(__file__).resolve().parent
ROOT = APP.parent
DATA = ROOT / "dados"


def config_file(root: Path, name: str) -> Path:
    path = root / "dados/configuracoes" / name
    legacy = root / name
    return legacy if not path.exists() and legacy.is_file() else path


def credentials(root: Path):
    for folder in (root / "dados/credenciais", root):
        for name in ("serviceAccountKey.json", "firebase_config.json", "firebase_credentials.json"):
            yield folder / name


def credential_path(value: str, root: Path = ROOT) -> Path:
    """Aceita caminhos absolutos e nomes relativos usados antes da migração."""
    path = Path(value).expanduser()
    if path.is_absolute():
        if path.parent == root and not path.exists():
            return root / "dados/credenciais" / path.name
        return path
    private = root / "dados/credenciais" / path
    return private if private.is_file() else root / path


def storage_settings(root: Path):
    return {**dotenv_values(config_file(root, ".storage.env")), **os.environ}


def card_directory(root: Path, settings: dict) -> Path:
    legacy = root / "dados-local"
    target = root / "dados/contingencia"
    value = settings.get("DDS_CARD_DATA_DIR")
    if value:
        configured = root / Path(value).expanduser()
        if configured.resolve() != legacy.resolve():
            return configured.resolve()
    # Não abandonar uma base antiga com pendências ao atualizar o código.
    if legacy.is_dir() and any(legacy.iterdir()):
        if target.is_dir() and any(target.iterdir()) and legacy.resolve() != target.resolve():
            raise RuntimeError("Dois diretórios de contingência. Confira os dados antes de escolher.")
        return legacy.resolve()
    return target.resolve()


def unique_mount() -> Path:
    settings = storage_settings(ROOT)
    return Path(settings.get("COLETA_UNICA_SSD_MOUNT") or settings.get("DDS_SSD_MOUNT") or "/mnt/ssd").expanduser()


ENV_FILE = config_file(ROOT, ".env")
CREDENTIALS = tuple(credentials(ROOT))

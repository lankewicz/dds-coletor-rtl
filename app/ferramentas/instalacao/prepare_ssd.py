"""Verifica ou prepara um SSD já montado. Não formata, monta ou apaga a origem."""
from __future__ import annotations
import argparse
import json
import os
from pathlib import Path
import subprocess
import sys

sys.path.insert(0, str(Path(__file__).resolve().parents[2]))
from dotenv import load_dotenv
from caminhos import ROOT, ENV_FILE, card_directory, config_file, storage_settings
from coletor.armazenamento.data_storage import resolve_storage
from coletor.armazenamento.data_storage import mounted_disk, prepare_ssd, select_storage


def require_stopped_services():
    units = [name + ".service" for name in ("rotalog", "rotalog-history", "rotalog-monthly", "fleet-agent", "torre-api")]
    units += [name + ".timer" for name in ("rotalog-history", "rotalog-monthly", "fleet-agent")]
    for unit in units:
        result = subprocess.run(["systemctl", "show", unit, "--property=ActiveState", "--value"],
                                text=True, capture_output=True, timeout=5, check=True)
        if result.stdout.strip() in ("active", "activating", "deactivating", "reloading"):
            raise RuntimeError("Parar " + unit + " antes da cópia")


def main():
    load_dotenv(ENV_FILE)
    settings = storage_settings(ROOT)
    default_mount = Path(settings.get("DDS_SSD_MOUNT") or "/mnt/ssd")
    card = card_directory(ROOT, settings)
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--mount", type=Path, default=default_mount)
    parser.add_argument("--source", type=Path, default=card)
    parser.add_argument("--empresa", default=os.getenv("DDS_EMPRESA_PADRAO", "ChicoEletro"))
    parser.add_argument("--apply", action="store_true", help="Copiar/verificar e habilitar a seleção automática")
    args = parser.parse_args()
    if not args.apply:
        disk = mounted_disk(args.mount)
        selection = (resolve_storage(None, args.empresa, project_root=ROOT, writable=False)
                     if args.source == card and args.mount == default_mount else
                     select_storage(args.source, args.empresa, mode="auto", mount=args.mount, writable=False))
        print(json.dumps({"disk": disk.__dict__ if disk else None,
                          "selection": selection.payload()}, indent=2))
        return 0
    if os.name != "posix":
        parser.error("Preparação deve ser executada no Orange Linux")
    if args.source.resolve() != card:
        parser.error("--apply exige a origem de contingência deste checkout para manter os serviços compatíveis")
    if (config_file(ROOT, ".storage.env")).exists():
        parser.error(".storage.env já existe: conferir a configuração antes de alterar")
    require_stopped_services()
    selection = prepare_ssd(args.source, args.mount, args.empresa)
    # Não é segredo; não salvar no Git porque cada instalação tem seus caminhos.
    values = {"DDS_STORAGE_MODE": "auto", "DDS_SSD_MOUNT": str(args.mount.resolve()),
              "DDS_CARD_DATA_DIR": str(args.source.resolve())}
    for value in values.values():
        if any(c in value for c in ('\n', '\r', '"', '\\')):
            raise ValueError("Caminho não suportado pela configuração")
    config = config_file(ROOT, ".storage.env")
    config.parent.mkdir(parents=True, exist_ok=True)
    with config.open("x", encoding="utf-8") as stream:
        for key, value in values.items():
            stream.write(f'{key}="{value}"\n')
        stream.flush()
        os.fsync(stream.fileno())
    print(json.dumps(selection.payload(), indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

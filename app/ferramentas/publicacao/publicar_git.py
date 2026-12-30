"""Publicação versionada do DDS. Entrada para o Windows em subir.bat."""

from __future__ import annotations

import argparse
import os
from pathlib import Path
import re
import subprocess
import sys
import tempfile


ROOT = Path(__file__).resolve().parents[3]
VERSION_FILE = "app/coletor/__init__.py"
NUMBER = r"(?:0|[1-9][0-9]*)"
STABLE = rf"{NUMBER}\.{NUMBER}\.{NUMBER}"
VERSION = re.compile(rf'''(?m)^__version__\s*=\s*["']({STABLE})["'][ \t]*\r?$''')
TAG = re.compile(rf"v({STABLE})")


def git(*args: str, env=None, cwd=ROOT) -> str:
    result = subprocess.run(
        ["git", *args], cwd=cwd, env=env, stdout=subprocess.PIPE,
        encoding="utf-8", errors="replace", check=True,
    )
    return result.stdout.rstrip("\n")


def highest_version(current: str, tags: set[str]) -> tuple[int, int, int]:
    versions = [current] + [tag[1:] for tag in tags if TAG.fullmatch(tag)]
    return max(tuple(map(int, value.split("."))) for value in versions)


def next_version(current: str, tags: set[str], message: str) -> str:
    major, minor, patch = highest_version(current, tags)
    if re.search(r"(?im)^(?:\w+(?:\([^)]+\))?!:|BREAKING[ -]CHANGE:)", message):
        return f"{major + 1}.0.0"
    if re.search(r"(?im)^feat(?:\([^)]+\))?:", message):
        return f"{major}.{minor + 1}.0"
    return f"{major}.{minor}.{patch + 1}"


def remote_refs(branch: str) -> tuple[str | None, dict[str, str]]:
    tip = None
    tags = {}
    remote = git("ls-remote", "--refs", "origin", f"refs/heads/{branch}", "refs/tags/v*")
    for line in remote.splitlines():
        oid, ref = line.split("\t")
        if ref == f"refs/heads/{branch}":
            tip = oid
        elif ref.startswith("refs/tags/"):
            tags[ref.removeprefix("refs/tags/")] = oid
    return tip, tags


def changes(*args: str) -> list[str]:
    paths = git("diff", "--no-renames", "--name-only", "-z", *args)
    return paths.rstrip("\0").split("\0") if paths else []


def check_paths(paths: list[str]) -> None:
    for name in paths:
        path = Path(name.lower())
        if (
            set(path.parts) & {"dados", "scratch", "dados-local", ".venv", "venv", "__pycache__"}
            or path.name in {"firebase_config.json", "serviceaccountkey.json", ".storage.env"}
            or (path.name.startswith(".env") and path.name != ".env.example")
            or path.name.endswith((".pem", ".key", ".json.gz", ".bak"))
        ):
            raise RuntimeError(f"Arquivo local ou sensível selecionado. Revise a seleção do Git ({name}).")


def candidate_tree(index: Path, staged: bool) -> str:
    """O preparo automático de arquivos rastreados não altera a seleção do usuário."""
    if staged:
        return git("write-tree")
    env = dict(os.environ, GIT_INDEX_FILE=str(index))
    git("read-tree", "HEAD", env=env)
    git("add", "-u", env=env)
    return git("write-tree", env=env)


def test_tree(tree: str, version_text: bytes, git_dir: Path) -> str:
    """Testa apenas o que vai para o Git, sem arquivos locais ou segredos ignorados."""
    with tempfile.TemporaryDirectory(prefix="dds-test-") as temp:
        root = Path(temp) / "projeto"
        root.mkdir()
        env = dict(os.environ, GIT_DIR=str(git_dir), GIT_WORK_TREE=str(root),
                   GIT_INDEX_FILE=str(Path(temp) / "index"))
        git("read-tree", tree, cwd=root, env=env)
        git("checkout-index", "--all", cwd=root, env=env)
        (root / VERSION_FILE).write_bytes(version_text)
        git("add", "--", VERSION_FILE, cwd=root, env=env)
        expected = git("write-tree", cwd=root, env=env)
        if not any((root / "testes").glob("test_*.py")):
            raise RuntimeError("Nenhum teste encontrado na seleção para publicação.")
        print("Executando os testes da versão em uma cópia temporária...", flush=True)
        subprocess.run([sys.executable, "-m", "unittest", "discover", "-s", "testes", "-t", "."],
                       cwd=root, check=True)
        return expected


def push_release(branch: str, head: str, tag: str) -> None:
    ref = f"refs/tags/{tag}"
    if git("tag", "--list", tag):
        if git("rev-parse", f"{ref}^{{commit}}") != head:
            raise RuntimeError(f"A tag {tag} já aponta para outro commit.")
    else:
        git("tag", "-a", tag, head, "-m", f"DDS {tag}")
    tag_oid = git("rev-parse", ref)
    print(f"Enviando {head[:12]} e {tag} juntos. Em caso de falha, use subir.bat --retomar.", flush=True)
    try:
        git("push", "--atomic", "--no-follow-tags", "origin",
            f"{head}:refs/heads/{branch}", f"{ref}:{ref}")
    except subprocess.CalledProcessError:
        # Pode haver uma resposta perdida ou a recusa de uma referência oculta.
        print("O envio retornou erro. Conferindo as referências no destino...", flush=True)
    tip, tags = remote_refs(branch)
    if tip != head or tags.get(tag) != tag_oid:
        missing = [name for name, ok in ((branch, tip == head), (tag, tags.get(tag) == tag_oid)) if not ok]
        raise RuntimeError(f"Sem confirmação em origin para {', '.join(missing)}. "
                           "O commit local foi preservado. Confira o destino e use subir.bat --retomar.")
    print(f"Publicação confirmada em origin/{branch} com a tag {tag}.")


def publish(args: argparse.Namespace) -> None:
    branch = git("branch", "--show-current")
    if not branch:
        raise RuntimeError("Selecione uma branch antes de publicar.")
    git_dir = Path(git("rev-parse", "--absolute-git-dir"))
    if any((git_dir / name).exists() for name in (
        "MERGE_HEAD", "CHERRY_PICK_HEAD", "REVERT_HEAD", "rebase-apply", "rebase-merge", "sequencer"
    )) or git("ls-files", "--unmerged"):
        raise RuntimeError("Conclua a operação pendente no Git antes de publicar.")

    head = git("rev-parse", "HEAD")
    staged, unstaged = changes("--cached"), changes()
    selected = staged or unstaged
    # A primeira publicação do novo layout muda o caminho, sem editar o número.
    if "coletor/__init__.py" in unstaged and VERSION_FILE not in staged:
        raise RuntimeError("Migração incompleta na seleção. Prepare as mudanças de layout conforme o README.")
    moving = VERSION_FILE in staged and "coletor/__init__.py" in staged and VERSION_FILE not in unstaged
    if moving and git("rev-parse", ":" + VERSION_FILE) != git("rev-parse", "HEAD:coletor/__init__.py"):
        raise RuntimeError("O arquivo de versão mudou durante a migração.")
    if not moving and VERSION_FILE in staged + unstaged:
        raise RuntimeError(f"Há alterações manuais em {VERSION_FILE}. Confira antes de versionar.")
    source = ROOT / VERSION_FILE
    original = source.read_bytes()
    text = original.decode("utf-8")
    matches = list(VERSION.finditer(text))
    if len(matches) != 1:
        raise RuntimeError(f"Esperava uma única versão X.Y.Z em {VERSION_FILE}.")
    current = matches[0].group(1)
    local_tags = set(git("tag", "--list", "v*").splitlines())
    if args.simular:
        tip = git("for-each-ref", "--format=%(objectname)", f"refs/remotes/origin/{branch}")
        remote_tags = local_tags
    else:
        tip, remote = remote_refs(branch)
        remote_tags = set(remote)
    if tip and tip != head:
        if subprocess.run(["git", "merge-base", "--is-ancestor", tip, head], cwd=ROOT).returncode:
            raise RuntimeError(f"Sincronize a branch local com origin/{branch} antes de publicar.")

    ahead = tip != head
    interval = f"{tip}..HEAD" if tip else "HEAD"
    release = git("log", "-1", "--format=%B").endswith(f"\nDDS-Release: v{current}")
    pending = release and (tip != head or f"v{current}" not in remote_tags)
    if args.retomar and not pending:
        if release and tip == head and git("tag", "--list", f"v{current}"):
            if args.simular or remote.get(f"v{current}") == git("rev-parse", f"refs/tags/v{current}"):
                print(f"Versão v{current} já publicada.")
                return
        raise RuntimeError("O último commit não é uma publicação pendente.")
    if pending and selected and not args.retomar:
        raise RuntimeError("Envio pendente. Use subir.bat --retomar para enviar só a versão já criada.")
    if not pending and not selected and not ahead:
        print("Nenhuma alteração rastreada ou preparada para publicar. Para novos arquivos use git add.")
        return
    if ahead and tip:
        print("Commits locais incluídos:", git("log", "--oneline", interval), sep="\n")
        files = git("log", "-m", "--no-renames", "--name-only", "--diff-filter=ACMT",
                    "--format=", "-z", interval)
        check_paths(files.split("\0"))
    elif not tip:
        print(f"Branch origin/{branch} ainda sem referência conhecida.")

    if pending:
        if ahead and highest_version(current, remote_tags) > highest_version(current, set()):
            raise RuntimeError("Já há uma versão superior no destino. Confira a publicação pendente.")
        target = current
        print(f"Retomando o envio de v{target} para origin/{branch}.")
    else:
        check_paths(changes("--diff-filter=ACMT", *(["--cached"] if staged else [])))
        if selected:
            print("Seleção do Git:" if staged else "Alterações rastreadas:", *selected, sep="\n  ")
        if staged and unstaged:
            print("Alterações fora da seleção serão preservadas.")
        if git("ls-files", "--others", "--directory", "--exclude-standard"):
            print("Há arquivos novos fora da seleção. Use git add para incluí-los.")
        message = args.mensagem
        if message is None:
            message = "Atualização do DDS" if args.simular else input("Descrição da alteração: ")
        message = message.strip()
        if not message:
            raise RuntimeError("Descrição vazia. Operação cancelada.")
        history = git("log", "--format=%B", interval) if ahead and tip else ""
        target = next_version(current, local_tags | remote_tags, message + "\n" + history)
        print(f"Versão {current} -> {target} em origin/{branch}, tag v{target}.")

    if args.simular:
        print("Simulação local. Sem consulta remota, testes ou gravações.")
        return

    tag = f"v{target}"
    start, end = matches[0].span(1)
    updated = (text[:start] + target + text[end:]).encode("utf-8")
    if pending:
        tree = git("rev-parse", "HEAD^{tree}")
        if test_tree(tree, updated, git_dir) != tree:
            raise RuntimeError("O commit pendente diverge da versão local.")
    else:
        with tempfile.TemporaryDirectory(prefix="dds-index-") as temp:
            index = Path(temp) / "index"
            tree = candidate_tree(index, bool(staged))
            expected = test_tree(tree, updated, git_dir)
            if (git("rev-parse", "HEAD") != head or git("branch", "--show-current") != branch
                    or source.read_bytes() != original or changes("--cached") != staged
                    or candidate_tree(index, bool(staged)) != tree):
                raise RuntimeError("Os arquivos ou a branch mudaram durante os testes. Execute novamente.")
        source.write_bytes(updated)
        try:
            scope = ["--include", "--", VERSION_FILE] if staged else ["--all"]
            git("commit", "-m", message, "-m", f"DDS-Release: {tag}", *scope)
        except (subprocess.CalledProcessError, KeyboardInterrupt):
            if git("rev-parse", "HEAD") == head and source.read_bytes() == updated:
                source.write_bytes(original)
            raise
        head = git("rev-parse", "HEAD")
        if git("rev-parse", "HEAD^{tree}") != expected:
            raise RuntimeError("O commit difere da cópia testada. Revise antes de retomar o envio.")

    push_release(branch, head, tag)


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("mensagem", nargs="?", help="Descrição entre aspas. Use feat: ou feat!: se necessário.")
    parser.add_argument("--simular", action="store_true", help="Mostra a previsão local sem publicar.")
    parser.add_argument("--retomar", action="store_true", help="Reenvia só a versão do último commit pendente.")
    try:
        publish(parser.parse_args())
        return 0
    except (OSError, RuntimeError, ValueError, EOFError, subprocess.CalledProcessError) as error:
        print(f"ERRO: {error}", file=sys.stderr)
        return 1
    except KeyboardInterrupt:
        print("Operação interrompida.", file=sys.stderr)
        return 130


if __name__ == "__main__":
    sys.exit(main())

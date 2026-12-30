import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import unittest

from ferramentas.publicacao import publicar_git


class VersionTests(unittest.TestCase):
    def test_numeric_stable_tags_and_conventional_messages(self):
        tags = {"v1.9.9", "v1.10.2", "v2.0.0-rc.1", "v8.0.1+teste", "outro"}
        for message, expected in [
            ("Ajusta relatório", "1.10.3"),
            ("feat(ssd): adiciona alerta", "1.11.0"),
            ("feat!: novo protocolo", "2.0.0"),
            ("fix(api)!: troca formato", "2.0.0"),
            ("feat: parte 1\n\nBREAKING CHANGE: parte 2", "2.0.0"),
        ]:
            with self.subTest(message=message):
                self.assertEqual(publicar_git.next_version("1.0.0", tags, message), expected)
        self.assertEqual(publicar_git.next_version("3.0.0", tags, "Corrige"), "3.0.1")

    def test_local_files_are_blocked(self):
        for name in (".env", "firebase_config.json", "dados-local/teste.csv",
                     "scratch/local.py", "tmp/serviceAccountKey.json", "chave.pem"):
            with self.subTest(name=name), self.assertRaises(RuntimeError):
                publicar_git.check_paths([name])
        publicar_git.check_paths([".env.example", "coletor/storage.py"])


@unittest.skipUnless(shutil.which("git"), "Git indisponível")
class PublishTests(unittest.TestCase):
    """Apenas Git local. Testa a entrada .bat no Windows e o auxiliar em outros sistemas."""

    def setUp(self):
        tmp = tempfile.TemporaryDirectory(prefix="teste dds ")
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name) / "coletor local"
        self.remote = Path(tmp.name) / "destino.git"
        self.root.mkdir()
        self.env = {k: v for k, v in os.environ.items() if not k.startswith("GIT_")}
        self.env.update(GIT_ALLOW_PROTOCOL="file", GIT_CONFIG_NOSYSTEM="1",
                        GIT_CONFIG_GLOBAL=str(Path(tmp.name) / "vazio"), PYTHONUTF8="1")
        self.git("init", "-q", "-b", "main")
        self.git("config", "user.name", "Teste DDS")
        self.git("config", "user.email", "teste@example.invalid")
        self.git("config", "core.autocrlf", "true")
        self.git("init", "--bare", "-q", "-b", "main", str(self.remote))
        self.git("remote", "add", "origin", str(self.remote))
        for path in ("app/coletor", "testes", "app/ferramentas/publicacao"):
            (self.root / path).mkdir(parents=True)
        (self.root / "testes/__init__.py").touch()
        for path in ("subir.bat", "app/ferramentas/publicacao/publicar_git.py"):
            shutil.copyfile(publicar_git.ROOT / path, self.root / path)
        self.version = self.root / publicar_git.VERSION_FILE
        self.version.write_bytes(b'"""DDS"""\r\n__version__ = "1.0.0"\r\n')
        self.file = self.root / "app/coletor" / "app.py"
        self.file.write_text("n = 0\n")
        self.test = self.root / "testes" / "test_local.py"
        self.test.write_text("import unittest\nclass Teste(unittest.TestCase):\n    def test_ok(self): pass\n")
        self.git("add", ".")
        self.git("commit", "-qm", "Inicial")
        self.git("push", "-qu", "origin", "main")
        self.base = self.git("rev-parse", "HEAD")

    def git(self, *args):
        return subprocess.run(["git", *args], cwd=self.root, env=self.env, check=True,
                              capture_output=True, encoding="utf-8").stdout.strip()

    def publish(self, *args, success=True):
        entry = [sys.executable, "app/ferramentas/publicacao/publicar_git.py"]
        if os.name == "nt":
            entry = ["cmd.exe", "/d", "/c", "subir.bat"]
        result = subprocess.run([*entry, *args], cwd=self.root, env=self.env,
                                capture_output=True, input="", encoding="utf-8", errors="replace")
        self.assertEqual(result.returncode == 0, success, result.stdout + result.stderr)
        return result.stdout + result.stderr

    def remote_sha(self, ref="main"):
        return self.git("--git-dir", str(self.remote), "rev-parse", f"{ref}^{{commit}}")

    def test_preview_publish_and_no_empty_release(self):
        self.file.write_text("n = 1\n")
        (self.root / "avulso.py").write_text("nao publicar")
        self.assertIn("v1.0.1", self.publish("--simular", "Corrige"))
        self.assertEqual(self.git("rev-parse", "HEAD"), self.base)
        self.assertEqual(self.git("diff", "--cached"), "")
        self.assertEqual(self.git("tag"), "")
        self.publish("Corrige a coleta")
        self.assertEqual(self.remote_sha(), self.remote_sha("v1.0.1"))
        self.assertEqual(self.remote_sha(), self.git("rev-parse", "HEAD"))
        self.assertEqual(self.version.read_bytes(), b'"""DDS"""\r\n__version__ = "1.0.1"\r\n')
        self.assertEqual(self.git("status", "--porcelain"), "?? avulso.py")
        self.publish("Nada mudou")
        self.assertEqual(self.git("tag"), "v1.0.1")

    def test_staged_only_and_remote_version_wins(self):
        self.git("--git-dir", str(self.remote), "tag", "v1.10.0", self.base)
        self.file.write_text("n = 3\n")
        self.git("add", "app/coletor/app.py")
        self.file.write_text("n = 4\n")
        self.test.write_text("raise RuntimeError('fora da selecao')\n")
        self.publish("feat: adiciona recurso")
        self.assertEqual(self.remote_sha("v1.11.0"), self.remote_sha())
        self.assertEqual(self.git("show", "HEAD:app/coletor/app.py"), "n = 3")
        self.assertEqual(self.file.read_text(), "n = 4\n")
        self.assertIn("fora da selecao", self.test.read_text())

    def test_failure_preserves_worktree_and_index(self):
        before = self.version.read_bytes()
        self.test.write_text("raise RuntimeError('quebrou')\n")
        self.assertIn("quebrou", self.publish("Ajusta testes", success=False))
        self.assertEqual(self.git("rev-parse", "HEAD"), self.base)
        self.assertEqual(self.git("diff", "--cached"), "")
        self.assertEqual(self.version.read_bytes(), before)
        self.assertEqual(self.git("tag"), "")
        self.assertEqual(self.remote_sha(), self.base)

    def test_no_fallback_when_atomic_push_unavailable(self):
        self.git("--git-dir", str(self.remote), "config", "receive.advertiseAtomic", "false")
        self.file.write_text("n = 1\n")
        self.assertIn("--retomar", self.publish("Corrige", success=False))
        self.assertEqual(self.remote_sha(), self.base)
        self.assertEqual(self.git("--git-dir", str(self.remote), "tag"), "")
        self.git("--git-dir", str(self.remote), "config", "--unset", "receive.advertiseAtomic")
        release = self.git("rev-parse", "HEAD")
        self.publish("--retomar")
        self.assertEqual(self.remote_sha("v1.0.1"), release)
        self.assertEqual(self.remote_sha(), release)
        self.publish("--retomar")
        self.assertEqual(self.git("rev-parse", "HEAD"), release)

    def test_missing_tag_is_detected_and_resumed_without_new_version(self):
        self.git("--git-dir", str(self.remote), "config", "receive.hideRefs", "refs/tags")
        self.file.write_text("n = 1\n")
        diagnostic = self.publish("fix!: altera contrato", success=False)
        release = self.git("rev-parse", "HEAD")
        self.assertNotEqual(release, self.base)
        self.assertEqual(self.git("tag"), "v2.0.0")
        self.assertIn("--retomar", diagnostic)
        self.git("--git-dir", str(self.remote), "config", "--unset", "receive.hideRefs")
        # Alguns servidores recusam as duas referências. Simula o caso mais difícil.
        if self.remote_sha() == self.base:
            self.git("push", "origin", "main")
        self.assertEqual(self.remote_sha(), release)
        self.assertEqual(self.git("--git-dir", str(self.remote), "tag"), "")
        self.file.write_text("n = 2\n")
        self.publish("Outra mudança", success=False)
        self.publish("--retomar")
        self.assertEqual(self.remote_sha(), release)
        self.assertEqual(self.remote_sha("v2.0.0"), release)
        self.assertEqual(self.git("tag"), "v2.0.0")
        self.assertEqual(self.file.read_text(), "n = 2\n")

    def test_existing_commits_are_versioned(self):
        self.file.write_text("n = 3\n")
        self.git("commit", "-qam", "feat: nova coleta")
        self.publish("Entrega")
        self.assertEqual(self.remote_sha(), self.remote_sha("v1.1.0"))

    def test_intermediate_commit_with_local_file_is_blocked(self):
        (self.root / ".env").write_text("exemplo")
        self.git("add", ".env")
        self.git("commit", "-qm", "Adiciona arquivo local")
        self.git("rm", "--cached", ".env")
        self.git("commit", "-qm", "Retira arquivo local")
        self.assertIn(".env", self.publish("Entrega", success=False))
        self.assertEqual(self.remote_sha(), self.base)

    def test_failed_commit_keeps_staging_and_version(self):
        self.git("config", "--unset", "user.email")
        self.git("config", "user.useConfigOnly", "true")
        self.file.write_text("n = 4\n")
        self.git("add", "app/coletor/app.py")
        original = self.version.read_bytes()
        tree = self.git("write-tree")
        self.publish("Corrige", success=False)
        self.assertEqual(self.version.read_bytes(), original)
        self.assertEqual(self.git("write-tree"), tree)
        self.assertEqual(self.git("rev-parse", "HEAD"), self.base)

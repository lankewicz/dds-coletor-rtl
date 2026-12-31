"""Replicação incremental local entre Orange Pis com catálogo SQLite e verificação SHA-256.

Fluxo unidirecional (primary -> standby) sobre o endpoint autenticado do monitor HA:
- O primário mantém um catálogo SQLite (WAL) das revisões e hashes SHA-256 dos arquivos
  operacionais dentro de `data_dir`, recalculando hash apenas quando `(size, mtime_ns)` muda.
- O standby busca deltas desde `applied_revision`, evita baixar arquivos já idênticos
  localmente, valida tamanho + SHA-256 em arquivo temporário e aplica troca atômica.
- Exclusões são propagadas por tombstones explícitos; arquivos locais de frota/locks/SQLite
  nunca entram na replicação.
"""

from __future__ import annotations

from contextlib import contextmanager
from datetime import datetime, timezone
import hashlib
import json
import os
from pathlib import Path, PurePosixPath
import sqlite3
import threading
import time
from urllib.error import HTTPError, URLError
from urllib.parse import quote
from urllib.request import Request, urlopen
import uuid

from coletor.armazenamento.data_storage import assert_available, guard_write


CHUNK_SIZE = 65536
EXCLUDED_PREFIXES = (
    "rotalog/fleet/",
)
EXCLUDED_EXACT = {
    "rotalog/logs/runtime-status.json",
}
EXCLUDED_SUFFIXES = (
    ".tmp",
    ".lock",
    ".ha-repl.tmp",
    ".sqlite",
    ".sqlite3",
    ".sqlite3-wal",
    ".sqlite3-shm",
    ".bak",
)


def _utc_now_iso() -> str:
    return datetime.now(timezone.utc).isoformat().replace("+00:00", "Z")


def normalize_rel_path(rel_path: str) -> str | None:
    """Normaliza um caminho relativo POSIX e rejeita qualquer tentativa de escape."""
    raw = str(rel_path or "").strip()
    if not raw or "\\" in raw or raw.startswith("/") or "\x00" in raw:
        return None
    posix = PurePosixPath(raw)
    if posix.is_absolute() or ".." in posix.parts:
        return None
    parts = [part for part in posix.parts if part not in ("", ".")]
    if not parts:
        return None
    return "/".join(parts)


def is_replicable_rel_path(rel_path: str) -> bool:
    """Define quais arquivos operacionais dentro de `data_dir` podem ser replicados."""
    normalized = normalize_rel_path(rel_path)
    if not normalized:
        return False
    parts = normalized.split("/")
    # Não replica arquivos/pastas ocultas no nível raiz (ex.: .dds-storage.json, .dds-migration-*)
    if parts[0].startswith("."):
        return False
    if any(part.startswith(".dds-") for part in parts):
        return False
    lowered = normalized.lower()
    if lowered in EXCLUDED_EXACT:
        return False
    if any(lowered.startswith(prefix) for prefix in EXCLUDED_PREFIXES):
        return False
    if lowered.endswith(EXCLUDED_SUFFIXES):
        return False
    return True


def safe_resolve_under(data_dir: Path, rel_path: str) -> Path:
    """Resolve `rel_path` garantindo que permaneça estritamente dentro de `data_dir`."""
    normalized = normalize_rel_path(rel_path)
    if not normalized or not is_replicable_rel_path(normalized):
        raise ValueError(f"Caminho nao replicavel ou invalido: {rel_path}")
    root = Path(data_dir).resolve()
    target = (root / Path(*normalized.split("/"))).resolve()
    if target == root or not target.is_relative_to(root):
        raise ValueError(f"Caminho fora do diretorio de dados: {rel_path}")
    return target


def sha256_file(path: Path) -> tuple[int, str]:
    """Calcula `(size, sha256_hex)` em streaming sem carregar arquivos grandes em RAM."""
    digest = hashlib.sha256()
    total = 0
    with path.open("rb") as stream:
        while True:
            chunk = stream.read(CHUNK_SIZE)
            if not chunk:
                break
            digest.update(chunk)
            total += len(chunk)
    return total, digest.hexdigest()


@contextmanager
def _connect_sqlite(db_path: Path):
    db_path.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(str(db_path), timeout=10.0)
    try:
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA journal_mode=WAL")
        conn.execute("PRAGMA synchronous=NORMAL")
        conn.execute("PRAGMA busy_timeout=5000")
        with conn:
            yield conn
    finally:
        conn.close()


class ReplicationCatalog:
    """Catálogo SQLite no primário: rastreia arquivos, hashes SHA-256, revisões e tombstones."""

    def __init__(self, data_dir: Path, db_path: Path | None = None):
        self.data_dir = Path(data_dir)
        self.db_path = Path(db_path) if db_path else self.data_dir / "rotalog" / "fleet" / "replication-catalog.sqlite3"
        self._lock = threading.Lock()
        self._init_db()

    def _init_db(self) -> None:
        with self._lock, _connect_sqlite(self.db_path) as conn:
            conn.executescript(
                """
                CREATE TABLE IF NOT EXISTS meta (
                    key TEXT PRIMARY KEY,
                    value TEXT NOT NULL
                );
                CREATE TABLE IF NOT EXISTS files (
                    rel_path TEXT PRIMARY KEY,
                    size INTEGER NOT NULL,
                    mtime_ns INTEGER NOT NULL,
                    sha256 TEXT NOT NULL,
                    revision INTEGER NOT NULL,
                    deleted INTEGER NOT NULL DEFAULT 0,
                    updated_at TEXT NOT NULL
                );
                CREATE INDEX IF NOT EXISTS idx_files_revision ON files(revision);
                """
            )
            row = conn.execute("SELECT value FROM meta WHERE key = 'catalog_id'").fetchone()
            if row is None:
                conn.execute("INSERT INTO meta(key, value) VALUES('catalog_id', ?)", (uuid.uuid4().hex,))
                conn.execute("INSERT OR IGNORE INTO meta(key, value) VALUES('latest_revision', '0')")

    def _meta(self, conn: sqlite3.Connection) -> dict[str, str]:
        return {row["key"]: row["value"] for row in conn.execute("SELECT key, value FROM meta")}

    def _commit_batch(
        self,
        now_iso: str,
        mtime_updates: list[tuple[int, str, str]],
        content_updates: list[tuple[str, int, int, str]],
        deletions: list[str],
    ) -> tuple[str, int, int]:
        """Grava um lote no SQLite mantendo o lock apenas por milissegundos."""
        with self._lock, _connect_sqlite(self.db_path) as conn:
            meta = self._meta(conn)
            latest_rev = int(meta.get("latest_revision") or "0")
            if mtime_updates:
                conn.executemany(
                    "UPDATE files SET mtime_ns = ?, updated_at = ? WHERE rel_path = ?",
                    mtime_updates,
                )
            for rel_path, actual_size, mtime_ns, digest in content_updates:
                latest_rev += 1
                conn.execute(
                    """
                    INSERT INTO files(rel_path, size, mtime_ns, sha256, revision, deleted, updated_at)
                    VALUES(?, ?, ?, ?, ?, 0, ?)
                    ON CONFLICT(rel_path) DO UPDATE SET
                        size = excluded.size,
                        mtime_ns = excluded.mtime_ns,
                        sha256 = excluded.sha256,
                        revision = excluded.revision,
                        deleted = 0,
                        updated_at = excluded.updated_at
                    """,
                    (rel_path, actual_size, mtime_ns, digest, latest_rev, now_iso),
                )
            for rel_path in deletions:
                latest_rev += 1
                conn.execute(
                    """
                    UPDATE files
                    SET size = 0, mtime_ns = 0, sha256 = '', revision = ?, deleted = 1, updated_at = ?
                    WHERE rel_path = ?
                    """,
                    (latest_rev, now_iso, rel_path),
                )
            conn.execute(
                "INSERT INTO meta(key, value) VALUES('latest_revision', ?) "
                "ON CONFLICT(key) DO UPDATE SET value = excluded.value",
                (str(latest_rev),),
            )
            conn.execute(
                "INSERT INTO meta(key, value) VALUES('last_scan_at', ?) "
                "ON CONFLICT(key) DO UPDATE SET value = excluded.value",
                (now_iso,),
            )
            tracked = int(conn.execute("SELECT COUNT(*) FROM files WHERE deleted = 0").fetchone()[0])
            return meta.get("catalog_id") or "", latest_rev, tracked

    def scan(
        self,
        *,
        yield_every: int = 100,
        commit_every: int = 250,
        stop_event: threading.Event | None = None,
    ) -> dict:
        """Varre `data_dir` incrementalmente fora do lock, gravando em lotes pequenos."""
        root = self.data_dir.resolve()
        now_iso = _utc_now_iso()

        with self._lock, _connect_sqlite(self.db_path) as conn:
            existing = {
                row["rel_path"]: (
                    int(row["size"]),
                    int(row["mtime_ns"]),
                    str(row["sha256"]),
                    int(row["deleted"]),
                )
                for row in conn.execute("SELECT rel_path, size, mtime_ns, sha256, deleted FROM files")
            }

        seen: set[str] = set()
        added_or_updated = 0
        deleted_count = 0
        hashed_files = 0
        scanned_files = 0
        aborted = False

        mtime_batch: list[tuple[int, str, str]] = []
        content_batch: list[tuple[str, int, int, str]] = []

        if root.is_dir():
            for dirpath, dirnames, filenames in os.walk(root):
                if stop_event is not None and stop_event.is_set():
                    aborted = True
                    break
                rel_dir = Path(dirpath).relative_to(root).as_posix()
                prefix = "" if rel_dir == "." else rel_dir + "/"
                # Poda diretórios excluídos antes de descer neles (economiza muito I/O).
                pruned = []
                for name in sorted(dirnames):
                    if name.startswith(".") and prefix == "":
                        continue
                    if name.startswith(".dds-"):
                        continue
                    candidate_prefix = (prefix + name + "/").lower()
                    if any(candidate_prefix.startswith(excl) for excl in EXCLUDED_PREFIXES):
                        continue
                    full_dir = Path(dirpath) / name
                    if full_dir.is_symlink():
                        continue
                    pruned.append(name)
                dirnames[:] = pruned

                for filename in sorted(filenames):
                    if stop_event is not None and stop_event.is_set():
                        aborted = True
                        break
                    rel_path = prefix + filename
                    if not is_replicable_rel_path(rel_path):
                        continue
                    full_path = Path(dirpath) / filename
                    if full_path.is_symlink():
                        continue
                    try:
                        stat = full_path.stat()
                    except OSError:
                        continue
                    if not os.path.isfile(full_path):
                        continue

                    seen.add(rel_path)
                    scanned_files += 1
                    prev = existing.get(rel_path)
                    size = int(stat.st_size)
                    mtime_ns = int(stat.st_mtime_ns)

                    if prev is not None and prev[3] == 0 and prev[0] == size and prev[1] == mtime_ns:
                        if yield_every and scanned_files % yield_every == 0:
                            time.sleep(0.001)
                        continue

                    try:
                        actual_size, digest = sha256_file(full_path)
                    except OSError:
                        continue
                    hashed_files += 1

                    # Se o mtime mudou mas o conteúdo SHA-256 permaneceu idêntico,
                    # atualiza apenas o mtime_ns sem gerar nova revisão de replicação.
                    if prev is not None and prev[3] == 0 and prev[0] == actual_size and prev[2] == digest:
                        mtime_batch.append((mtime_ns, now_iso, rel_path))
                    else:
                        added_or_updated += 1
                        content_batch.append((rel_path, actual_size, mtime_ns, digest))

                    if commit_every and (len(content_batch) + len(mtime_batch)) >= commit_every:
                        self._commit_batch(now_iso, mtime_batch, content_batch, [])
                        mtime_batch.clear()
                        content_batch.clear()
                        if yield_every:
                            time.sleep(0.005)
                    elif yield_every and hashed_files % 25 == 0:
                        time.sleep(0.002)
                if aborted:
                    break

        # Só gera tombstones se a varredura completou sem interrupção.
        deletions: list[str] = []
        if not aborted:
            for rel_path, prev in existing.items():
                if prev[3] == 0 and rel_path not in seen:
                    deleted_count += 1
                    deletions.append(rel_path)

        catalog_id, latest_rev, tracked = self._commit_batch(now_iso, mtime_batch, content_batch, deletions)
        return {
            "mode": "source",
            "catalogId": catalog_id,
            "latestRevision": latest_rev,
            "trackedFiles": tracked,
            "lastScanAt": now_iso,
            "scannedFiles": scanned_files,
            "hashedFiles": hashed_files,
            "updatedFiles": added_or_updated,
            "deletedFiles": deleted_count,
            "aborted": aborted,
        }

    def changes_since(self, since_revision: int, *, limit: int = 200) -> dict:
        limit = max(1, min(1000, int(limit)))
        since = max(0, int(since_revision))
        with self._lock, _connect_sqlite(self.db_path) as conn:
            meta = self._meta(conn)
            latest_rev = int(meta.get("latest_revision") or "0")
            rows = conn.execute(
                """
                SELECT rel_path, size, sha256, revision, deleted, updated_at
                FROM files
                WHERE revision > ?
                ORDER BY revision ASC
                LIMIT ?
                """,
                (since, limit + 1),
            ).fetchall()
            has_more = len(rows) > limit
            batch = rows[:limit]
            changes = [
                {
                    "relPath": row["rel_path"],
                    "size": int(row["size"]),
                    "sha256": str(row["sha256"]),
                    "revision": int(row["revision"]),
                    "deleted": bool(row["deleted"]),
                    "updatedAt": row["updated_at"],
                }
                for row in batch
            ]
            return {
                "schemaVersion": 1,
                "catalogId": meta.get("catalog_id") or "",
                "latestRevision": latest_rev,
                "sinceRevision": since,
                "hasMore": has_more,
                "changes": changes,
            }

    def get_file_record(self, rel_path: str) -> dict | None:
        normalized = normalize_rel_path(rel_path)
        if not normalized:
            return None
        with self._lock, _connect_sqlite(self.db_path) as conn:
            row = conn.execute(
                "SELECT rel_path, size, sha256, revision, deleted FROM files WHERE rel_path = ?",
                (normalized,),
            ).fetchone()
            if row is None:
                return None
            return {
                "relPath": row["rel_path"],
                "size": int(row["size"]),
                "sha256": str(row["sha256"]),
                "revision": int(row["revision"]),
                "deleted": bool(row["deleted"]),
            }

    def summary(self) -> dict:
        with self._lock, _connect_sqlite(self.db_path) as conn:
            meta = self._meta(conn)
            tracked = int(conn.execute("SELECT COUNT(*) FROM files WHERE deleted = 0").fetchone()[0])
            return {
                "mode": "source",
                "catalogId": meta.get("catalog_id") or "",
                "latestRevision": int(meta.get("latest_revision") or "0"),
                "trackedFiles": tracked,
                "lastScanAt": meta.get("last_scan_at"),
            }


class ReplicationApplier:
    """Aplicador de replicação no standby: puxa deltas, valida SHA-256 e grava atomicamente."""

    def __init__(self, data_dir: Path, db_path: Path | None = None):
        self.data_dir = Path(data_dir)
        self.db_path = Path(db_path) if db_path else self.data_dir / "rotalog" / "fleet" / "replication-state.sqlite3"
        self._lock = threading.Lock()
        self._init_db()

    def _init_db(self) -> None:
        with self._lock, _connect_sqlite(self.db_path) as conn:
            conn.execute(
                """
                CREATE TABLE IF NOT EXISTS state (
                    key TEXT PRIMARY KEY,
                    value TEXT NOT NULL
                )
                """
            )

    def _read_state(self, conn: sqlite3.Connection) -> dict[str, str]:
        return {row["key"]: row["value"] for row in conn.execute("SELECT key, value FROM state")}

    def _write_state(self, conn: sqlite3.Connection, updates: dict[str, str]) -> None:
        for key, value in updates.items():
            conn.execute(
                "INSERT INTO state(key, value) VALUES(?, ?) "
                "ON CONFLICT(key) DO UPDATE SET value = excluded.value",
                (key, str(value)),
            )

    def _local_matches(self, target: Path, expected_size: int, expected_sha256: str) -> bool:
        try:
            if not target.is_file() or target.stat().st_size != expected_size:
                return False
            actual_size, actual_sha256 = sha256_file(target)
            return actual_size == expected_size and actual_sha256 == expected_sha256
        except OSError:
            return False

    def _download_and_apply(
        self,
        base_url: str,
        rel_path: str,
        expected_size: int,
        expected_sha256: str,
        *,
        token: str,
        timeout: float,
    ) -> tuple[bool, int]:
        """Baixa um arquivo em streaming, valida SHA-256 e aplica via rename atômico."""
        target = safe_resolve_under(self.data_dir, rel_path)
        if self._local_matches(target, expected_size, expected_sha256):
            return False, 0

        guard_write(target)
        target.parent.mkdir(parents=True, exist_ok=True)
        temp_path = target.with_name(target.name + ".ha-repl.tmp")
        url = f"{base_url.rstrip('/')}/replication/file?path={quote(rel_path, safe='/')}"
        headers = {"Accept": "application/octet-stream"}
        if token:
            headers["X-DDS-HA-Token"] = token
        request = Request(url, headers=headers, method="GET")

        digest = hashlib.sha256()
        total = 0
        try:
            with urlopen(request, timeout=timeout) as response, temp_path.open("wb") as out:
                while True:
                    chunk = response.read(CHUNK_SIZE)
                    if not chunk:
                        break
                    out.write(chunk)
                    digest.update(chunk)
                    total += len(chunk)
                out.flush()
                os.fsync(out.fileno())
            if total != expected_size or digest.hexdigest() != expected_sha256:
                raise ValueError(
                    f"Integridade divergente para {rel_path}: "
                    f"esperado {expected_size}/{expected_sha256[:12]}, obtido {total}/{digest.hexdigest()[:12]}"
                )
            guard_write(target)
            os.replace(temp_path, target)
            return True, total
        except Exception:
            try:
                temp_path.unlink(missing_ok=True)
            except OSError:
                pass
            raise

    def sync_from_source(
        self,
        base_url: str,
        *,
        source_node_id: str,
        token: str = "",
        timeout: float = 15.0,
        batch_limit: int = 200,
        max_batches: int = 25,
        storage_selection=None,
    ) -> dict:
        """Puxa deltas incrementais do primário e aplica com validação SHA-256."""
        with self._lock:
            if storage_selection is not None:
                assert_available(storage_selection)

            with _connect_sqlite(self.db_path) as conn:
                current = self._read_state(conn)

            known_catalog = current.get("catalog_id") or ""
            applied_rev = int(current.get("applied_revision") or "0")
            total_applied = int(current.get("total_files_applied") or "0")
            total_matched = int(current.get("total_files_matched") or "0")
            total_bytes = int(current.get("total_bytes_downloaded") or "0")

            batch_applied = 0
            batch_matched = 0
            batch_deleted = 0
            batch_bytes = 0
            source_latest = int(current.get("source_revision") or applied_rev)
            has_more = False
            last_error: str | None = None

            headers = {"Accept": "application/json"}
            if token:
                headers["X-DDS-HA-Token"] = token

            try:
                for _ in range(max(1, int(max_batches))):
                    url = f"{base_url.rstrip('/')}/replication/changes?since={applied_rev}&limit={int(batch_limit)}"
                    req = Request(url, headers=headers, method="GET")
                    with urlopen(req, timeout=timeout) as response:
                        payload = json.loads(response.read().decode("utf-8"))
                    if not isinstance(payload, dict):
                        raise ValueError("Resposta de mudancas invalida")

                    remote_catalog = str(payload.get("catalogId") or "").strip()
                    source_latest = int(payload.get("latestRevision") or 0)
                    has_more = bool(payload.get("hasMore"))

                    # Se o catálogo do primário é novo (bootstrap ou recriação), reinicia de 0
                    # aproveitando o match local por SHA-256 para evitar tráfego desnecessário.
                    if remote_catalog and remote_catalog != known_catalog:
                        known_catalog = remote_catalog
                        applied_rev = 0
                        with _connect_sqlite(self.db_path) as conn:
                            self._write_state(conn, {
                                "source_node_id": source_node_id,
                                "catalog_id": known_catalog,
                                "applied_revision": "0",
                            })
                        # Reconsulta imediatamente desde 0 se não veio desde 0.
                        if int(payload.get("sinceRevision") or 0) != 0:
                            continue

                    changes = payload.get("changes") or []
                    if not changes:
                        has_more = False
                        break

                    for item in changes:
                        rel_path = str(item.get("relPath") or "")
                        rev = int(item.get("revision") or 0)
                        deleted = bool(item.get("deleted"))
                        if deleted:
                            target = safe_resolve_under(self.data_dir, rel_path)
                            guard_write(target)
                            if target.is_file():
                                target.unlink(missing_ok=True)
                                batch_deleted += 1
                        else:
                            expected_size = int(item.get("size") or 0)
                            expected_sha = str(item.get("sha256") or "")
                            downloaded, size_bytes = self._download_and_apply(
                                base_url,
                                rel_path,
                                expected_size,
                                expected_sha,
                                token=token,
                                timeout=timeout,
                            )
                            if downloaded:
                                batch_applied += 1
                                batch_bytes += size_bytes
                                total_applied += 1
                                total_bytes += size_bytes
                            else:
                                batch_matched += 1
                                total_matched += 1
                        applied_rev = rev

                    with _connect_sqlite(self.db_path) as conn:
                        self._write_state(conn, {
                            "source_node_id": source_node_id,
                            "catalog_id": known_catalog,
                            "applied_revision": str(applied_rev),
                            "source_revision": str(source_latest),
                            "pending_changes": str(max(0, source_latest - applied_rev)),
                            "total_files_applied": str(total_applied),
                            "total_files_matched": str(total_matched),
                            "total_bytes_downloaded": str(total_bytes),
                            "last_synced_at": _utc_now_iso(),
                            "last_error": "",
                        })
                    if not has_more:
                        break
            except (HTTPError, URLError, OSError, TimeoutError, ValueError, json.JSONDecodeError) as exc:
                last_error = str(exc)
                with _connect_sqlite(self.db_path) as conn:
                    self._write_state(conn, {
                        "source_node_id": source_node_id,
                        "catalog_id": known_catalog,
                        "applied_revision": str(applied_rev),
                        "source_revision": str(source_latest),
                        "pending_changes": str(max(0, source_latest - applied_rev)),
                        "total_files_applied": str(total_applied),
                        "total_files_matched": str(total_matched),
                        "total_bytes_downloaded": str(total_bytes),
                        "last_error": last_error,
                    })
            else:
                with _connect_sqlite(self.db_path) as conn:
                    self._write_state(conn, {
                        "source_node_id": source_node_id,
                        "catalog_id": known_catalog,
                        "applied_revision": str(applied_rev),
                        "source_revision": str(source_latest),
                        "pending_changes": str(max(0, source_latest - applied_rev)),
                        "total_files_applied": str(total_applied),
                        "total_files_matched": str(total_matched),
                        "total_bytes_downloaded": str(total_bytes),
                        "last_synced_at": _utc_now_iso(),
                        "last_error": "",
                    })

            return {
                **self.summary(),
                "batchApplied": batch_applied,
                "batchMatched": batch_matched,
                "batchDeleted": batch_deleted,
                "batchBytes": batch_bytes,
                "hasMore": has_more,
                "lastError": last_error,
            }

    def summary(self) -> dict:
        with _connect_sqlite(self.db_path) as conn:
            current = self._read_state(conn)
        applied = int(current.get("applied_revision") or "0")
        source_rev = int(current.get("source_revision") or "0")
        last_error = current.get("last_error") or None
        return {
            "mode": "replica",
            "sourceNodeId": current.get("source_node_id") or None,
            "catalogId": current.get("catalog_id") or "",
            "appliedRevision": applied,
            "sourceRevision": source_rev,
            "pendingChanges": max(0, source_rev - applied),
            "lastSyncedAt": current.get("last_synced_at") or None,
            "totalFilesApplied": int(current.get("total_files_applied") or "0"),
            "totalFilesMatched": int(current.get("total_files_matched") or "0"),
            "totalBytesDownloaded": int(current.get("total_bytes_downloaded") or "0"),
            "lastError": last_error,
        }

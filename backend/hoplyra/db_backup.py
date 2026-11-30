import json
import logging
import os
import re
import sqlite3
import uuid
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from hoplyra.db import (
    DATA_DIR,
    DB_PATH,
    db_maintenance_mode,
    db_read_lock,
    init_db_schema_on_conn,
)

log = logging.getLogger("hoplyra.db_backup")
BACKUP_DIR = DATA_DIR / "backups"
BACKUP_NAME_RE = re.compile(r"^hoplyra-[0-9A-Za-z._-]+\.db$")
REQUIRED_TABLES = frozenset({"servers", "configs", "panel_auth"})
ALLOWED_DATA_TABLES = (
    "servers",
    "configs",
    "config_peers",
    "realms_brokers",
    "realms_tunnels",
    "standalone_proxies",
)


def backup_dir_path() -> str:
    return str(BACKUP_DIR.resolve())


def _validate_hoplyra_db(path: Path) -> None:
    conn = sqlite3.connect(f"file:{path}?mode=ro", uri=True)
    try:
        triggers = conn.execute("SELECT name FROM sqlite_master WHERE type='trigger'").fetchall()
        if triggers:
            raise ValueError(f"Backup contains unauthorized trigger: {triggers[0][0]}")
        views = conn.execute("SELECT name FROM sqlite_master WHERE type='view'").fetchall()
        if views:
            raise ValueError(f"Backup contains unauthorized view: {views[0][0]}")

        tables = {
            row[0]
            for row in conn.execute("SELECT name FROM sqlite_master WHERE type='table'")
        }
        missing = REQUIRED_TABLES - tables
        if missing:
            raise ValueError(f"Not a Hoplyra database (missing tables: {', '.join(sorted(missing))})")
    finally:
        conn.close()


def resolve_backup_name(name: str) -> Path:
    clean = name.strip()
    if not BACKUP_NAME_RE.fullmatch(clean):
        raise ValueError("Invalid backup file name")
    path = (BACKUP_DIR / clean).resolve()
    backup_root = BACKUP_DIR.resolve()
    if path.parent != backup_root:
        raise ValueError("Invalid backup path")
    if not path.is_file():
        raise FileNotFoundError(clean)
    return path


def _sanitize_db_backup(dest: Path) -> None:
    """Sanitize backup database:
    1. Strip panel login credentials (panel_auth) so the backup doesn't export admin credentials or 2FA.
    2. Decrypt server auth secrets into portable plaintext, so the backup can be restored
       on another machine with a different HOPLYRA_SECRET_KEY.
    """
    from hoplyra.secrets import decrypt_auth_secret

    conn = sqlite3.connect(dest)
    try:
        has_auth = conn.execute(
            "SELECT 1 FROM sqlite_master WHERE type='table' AND name='panel_auth'"
        ).fetchone()
        if has_auth:
            conn.execute("DELETE FROM panel_auth")

        has_servers = conn.execute(
            "SELECT 1 FROM sqlite_master WHERE type='table' AND name='servers'"
        ).fetchone()
        if has_servers:
            rows = conn.execute(
                "SELECT id, auth_secret FROM servers WHERE auth_secret IS NOT NULL AND auth_secret != ''"
            ).fetchall()
            for server_id, enc_secret in rows:
                try:
                    plain = decrypt_auth_secret(enc_secret)
                except Exception as exc:
                    raise RuntimeError(
                        f"Failed to decrypt credentials for server '{server_id}' during backup export"
                    ) from exc
                if plain is not None:
                    conn.execute(
                        "UPDATE servers SET auth_secret = ? WHERE id = ?",
                        (plain, server_id),
                    )

        has_configs = conn.execute(
            "SELECT 1 FROM sqlite_master WHERE type='table' AND name='configs'"
        ).fetchone()
        if has_configs:
            cfg_rows = conn.execute(
                "SELECT id, meta_json FROM configs WHERE meta_json LIKE '%passwordEnc%'"
            ).fetchall()
            for cfg_id, meta_raw in cfg_rows:
                if not meta_raw:
                    continue
                try:
                    meta = json.loads(meta_raw)
                except Exception:
                    continue
                socks = meta.get("socksProxy")
                if isinstance(socks, dict) and socks.get("passwordEnc"):
                    raw_val = str(socks["passwordEnc"])
                    try:
                        plain = decrypt_auth_secret(raw_val)
                    except Exception as exc:
                        raise RuntimeError(
                            f"Failed to decrypt SOCKS proxy password for config '{cfg_id}' during backup export"
                        ) from exc
                    if plain is not None:
                        socks["passwordEnc"] = plain
                        conn.execute(
                            "UPDATE configs SET meta_json = ? WHERE id = ?",
                            (json.dumps(meta), cfg_id),
                        )

        conn.commit()
    finally:
        conn.close()


def _reencrypt_restored_database(target: Path) -> None:
    """Ensure all restored secrets in target database are encrypted with the local HOPLYRA_SECRET_KEY.
    Requires a working HOPLYRA_SECRET_KEY whenever plaintext credentials exist.
    """
    from hoplyra.secrets import decrypt_auth_secret, encrypt_auth_secret, is_encrypted, _fernet

    fernet = _fernet()

    conn = sqlite3.connect(target)
    try:
        has_servers = conn.execute(
            "SELECT 1 FROM sqlite_master WHERE type='table' AND name='servers'"
        ).fetchone()
        if has_servers:
            rows = conn.execute(
                "SELECT id, auth_secret FROM servers WHERE auth_secret IS NOT NULL AND auth_secret != ''"
            ).fetchall()
            for server_id, secret in rows:
                if is_encrypted(secret):
                    try:
                        decrypt_auth_secret(secret)
                    except Exception as exc:
                        raise RuntimeError(
                            f"Server '{server_id}' credentials are encrypted with an incompatible key"
                        ) from exc
                else:
                    if fernet is None:
                        raise RuntimeError(
                            f"HOPLYRA_SECRET_KEY is required to encrypt credentials for server '{server_id}'"
                        )
                    try:
                        enc = encrypt_auth_secret(secret)
                    except Exception as exc:
                        raise RuntimeError(
                            f"Failed to encrypt credentials for server '{server_id}'"
                        ) from exc
                    if not is_encrypted(enc):
                        raise RuntimeError(
                            f"Encryption failed to produce secure ciphertext for server '{server_id}'"
                        )
                    conn.execute(
                        "UPDATE servers SET auth_secret = ? WHERE id = ?",
                        (enc, server_id),
                    )

        has_configs = conn.execute(
            "SELECT 1 FROM sqlite_master WHERE type='table' AND name='configs'"
        ).fetchone()
        if has_configs:
            rows = conn.execute(
                "SELECT id, meta_json FROM configs WHERE meta_json LIKE '%passwordEnc%'"
            ).fetchall()
            for cfg_id, meta_raw in rows:
                if not meta_raw:
                    continue
                try:
                    meta = json.loads(meta_raw)
                except Exception:
                    continue
                socks = meta.get("socksProxy")
                if isinstance(socks, dict) and socks.get("passwordEnc"):
                    raw_val = str(socks["passwordEnc"])
                    if is_encrypted(raw_val):
                        try:
                            decrypt_auth_secret(raw_val)
                        except Exception as exc:
                            raise RuntimeError(
                                f"Config '{cfg_id}' SOCKS proxy password is encrypted with an incompatible key"
                            ) from exc
                    else:
                        if fernet is None:
                            raise RuntimeError(
                                f"HOPLYRA_SECRET_KEY is required to encrypt SOCKS proxy password for config '{cfg_id}'"
                            )
                        try:
                            enc = encrypt_auth_secret(raw_val)
                        except Exception as exc:
                            raise RuntimeError(
                                f"Failed to encrypt SOCKS proxy password for config '{cfg_id}'"
                            ) from exc
                        if not is_encrypted(enc):
                            raise RuntimeError(
                                f"Encryption failed to produce secure ciphertext for config '{cfg_id}'"
                            )
                        socks["passwordEnc"] = enc
                        conn.execute(
                            "UPDATE configs SET meta_json = ? WHERE id = ?",
                            (json.dumps(meta), cfg_id),
                        )
        conn.commit()
    finally:
        conn.close()


def _publish_backup_file(tmp_path: Path, target_dir: Path, prefix: str, suffix: str) -> Path:
    """Atomically publish tmp_path to a unique destination in target_dir without overwriting.
    Uses unique random tokens and non-overwriting os.link with retry on FileExistsError so
    concurrent exports or uploads never overwrite each other.
    """
    stamp = datetime.now(timezone.utc).strftime("%Y%m%d-%H%M%S")
    counter = 0
    while True:
        token = uuid.uuid4().hex[:6]
        cnt_suffix = f"-{counter}" if counter > 0 else ""
        dest = target_dir / f"{prefix}{suffix}-{stamp}-{token}{cnt_suffix}.db"
        try:
            os.link(tmp_path, dest)
            tmp_path.unlink(missing_ok=True)
            os.chmod(dest, 0o600)
            return dest
        except FileExistsError:
            counter += 1


_test_during_export_read_hook = None


def _create_db_backup_unlocked(*, backup_dir: Path | None = None, label: str = "") -> Path:
    if not DB_PATH.is_file():
        raise FileNotFoundError(f"Database not found: {DB_PATH}")

    target_dir = backup_dir or BACKUP_DIR
    target_dir.mkdir(parents=True, exist_ok=True)

    clean_label = re.sub(r"[^0-9A-Za-z._-]", "-", label.strip()) if label else ""
    suffix = f"-{clean_label}" if clean_label else ""
    stamp = datetime.now(timezone.utc).strftime("%Y%m%d-%H%M%S")

    token = uuid.uuid4().hex[:8]
    tmp_dest = target_dir / f".tmp-export-{stamp}-{token}.db"
    fd = os.open(tmp_dest, os.O_CREAT | os.O_EXCL | os.O_RDWR, 0o600)
    os.close(fd)

    try:
        src = sqlite3.connect(f"file:{DB_PATH}?mode=ro", uri=True)
        dst = sqlite3.connect(tmp_dest)
        try:
            with dst:
                src.backup(dst)
            if _test_during_export_read_hook is not None:
                _test_during_export_read_hook()
        finally:
            src.close()
            dst.close()

        _sanitize_db_backup(tmp_dest)

        return _publish_backup_file(tmp_dest, target_dir, "hoplyra", suffix)
    finally:
        tmp_dest.unlink(missing_ok=True)


def create_db_backup(*, backup_dir: Path | None = None, label: str = "") -> Path:
    with db_read_lock():
        return _create_db_backup_unlocked(backup_dir=backup_dir, label=label)


def list_db_backups() -> list[dict[str, Any]]:
    BACKUP_DIR.mkdir(parents=True, exist_ok=True)
    items: list[dict[str, Any]] = []
    for path in BACKUP_DIR.glob("hoplyra-*.db"):
        if not path.is_file():
            continue
        stat = path.stat()
        items.append(
            {
                "name": path.name,
                "path": str(path.resolve()),
                "sizeBytes": stat.st_size,
                "createdAt": datetime.fromtimestamp(stat.st_mtime, timezone.utc).isoformat(),
            }
        )
    items.sort(key=lambda item: item["createdAt"], reverse=True)
    return items


def _checkpoint_wal() -> None:
    if not DB_PATH.is_file():
        return
    conn = sqlite3.connect(DB_PATH)
    try:
        row = conn.execute("PRAGMA wal_checkpoint(TRUNCATE)").fetchone()
        if row and row[0] != 0:
            raise RuntimeError(
                f"Cannot checkpoint database before restore: WAL is busy (busy={row[0]}, log={row[1]}, checkpointed={row[2]})"
            )
        conn.commit()
    finally:
        conn.close()


def _remove_wal_sidecars() -> None:
    for suffix in ("-wal", "-shm"):
        sidecar = DB_PATH.with_name(DB_PATH.name + suffix)
        sidecar.unlink(missing_ok=True)


_test_after_auth_read_hook = None


def restore_db_backup(source: Path) -> tuple[Path | None, Path]:
    source = source.resolve()
    _validate_hoplyra_db(source)

    with db_maintenance_mode():
        current_auth_rows: list[tuple] = []
        current_auth_cols: list[str] = []
        has_local_auth_rows = False

        if DB_PATH.is_file():
            try:
                curr_conn = sqlite3.connect(f"file:{DB_PATH}?mode=ro", uri=True)
                try:
                    has_auth = curr_conn.execute(
                        "SELECT 1 FROM sqlite_master WHERE type='table' AND name='panel_auth'"
                    ).fetchone()
                    if has_auth:
                        current_auth_cols = [
                            r[1] for r in curr_conn.execute("PRAGMA table_info(panel_auth)").fetchall()
                        ]
                        current_auth_rows = curr_conn.execute("SELECT * FROM panel_auth").fetchall()
                        has_local_auth_rows = bool(current_auth_rows)
                finally:
                    curr_conn.close()
            except Exception as exc:
                raise RuntimeError(
                    f"Failed to read local panel authorization before restore: {exc}"
                ) from exc

        if _test_after_auth_read_hook is not None:
            _test_after_auth_read_hook()

        pre_restore = _create_db_backup_unlocked(label="pre-restore") if DB_PATH.is_file() else None

        token = uuid.uuid4().hex[:8]
        tmp = DB_PATH.with_name(f"{DB_PATH.name}.restore-{token}.tmp")
        fd = os.open(tmp, os.O_CREAT | os.O_EXCL | os.O_RDWR, 0o600)
        os.close(fd)

        try:
            # 1. Initialize clean, trusted schema on tmp with foreign keys enabled
            with sqlite3.connect(f"file:{tmp}?mode=rwc", uri=True) as conn:
                conn.row_factory = sqlite3.Row
                conn.execute("PRAGMA foreign_keys = OFF")
                init_db_schema_on_conn(conn)

                # 2. Attach source backup as read-only mode=ro and copy only allowed application data tables
                source_uri = f"file:{source.resolve()}?mode=ro"
                conn.execute("ATTACH DATABASE ? AS source_db", (source_uri,))
                try:
                    for table in ALLOWED_DATA_TABLES:
                        has_table = conn.execute(
                            "SELECT 1 FROM source_db.sqlite_master WHERE type='table' AND name=?",
                            (table,),
                        ).fetchone()
                        if has_table:
                            dst_cols = [
                                r[1] for r in conn.execute(f"PRAGMA table_info({table})").fetchall()
                            ]
                            src_cols = [
                                r[1]
                                for r in conn.execute(
                                    f"PRAGMA source_db.table_info({table})"
                                ).fetchall()
                            ]
                            common_cols = [c for c in dst_cols if c in src_cols]
                            if common_cols:
                                cols_sql = ", ".join(common_cols)
                                try:
                                    conn.execute(
                                        f"INSERT OR REPLACE INTO {table} ({cols_sql}) SELECT {cols_sql} FROM source_db.{table}"
                                    )
                                except sqlite3.IntegrityError as exc:
                                    raise ValueError(
                                        f"Foreign key constraint violation in backup data: {exc}"
                                    ) from exc
                    conn.commit()
                finally:
                    try:
                        conn.commit()
                    except Exception:
                        pass
                    conn.execute("DETACH DATABASE source_db")

                # 3. Enable foreign keys and verify integrity of the imported data
                conn.execute("PRAGMA foreign_keys = ON")
                fk_violations = conn.execute("PRAGMA foreign_key_check").fetchall()
                if fk_violations:
                    v = fk_violations[0]
                    raise ValueError(
                        f"Foreign key constraint violation in backup data: table '{v[0]}' row {v[1]} references missing '{v[2]}'"
                    )

                # 4. Populate panel_auth in tmp exclusively with local credentials (never from source)
                conn.execute("DELETE FROM panel_auth")
                if has_local_auth_rows and current_auth_cols:
                    tmp_auth_cols = {
                        r[1] for r in conn.execute("PRAGMA table_info(panel_auth)").fetchall()
                    }
                    valid_indices = [
                        i for i, c in enumerate(current_auth_cols) if c in tmp_auth_cols
                    ]
                    insert_cols = [current_auth_cols[i] for i in valid_indices]
                    insert_rows = [tuple(row[i] for i in valid_indices) for row in current_auth_rows]
                    col_names_str = ", ".join(insert_cols)
                    placeholders = ", ".join(["?"] * len(insert_cols))
                    conn.executemany(
                        f"INSERT INTO panel_auth ({col_names_str}) VALUES ({placeholders})",
                        insert_rows,
                    )
                else:
                    from hoplyra.panel_auth import DEFAULT_PASSWORD, DEFAULT_USER, hash_password
                    from hoplyra.db import _now

                    user = os.environ.get("HOPLYRA_ADMIN_USER", DEFAULT_USER).strip() or DEFAULT_USER
                    password = (
                        os.environ.get("HOPLYRA_ADMIN_PASSWORD", DEFAULT_PASSWORD).strip()
                        or DEFAULT_PASSWORD
                    )
                    conn.execute(
                        "INSERT INTO panel_auth (username, password_hash, updated_at) VALUES (?, ?, ?)",
                        (user, hash_password(password), _now()),
                    )
                conn.commit()

            # 5. Re-encrypt all secrets directly in tmp with the local HOPLYRA_SECRET_KEY
            _reencrypt_restored_database(tmp)

            # 6. Checkpoint WAL and replace DB_PATH atomically only after full success
            _checkpoint_wal()
            tmp.replace(DB_PATH)
            os.chmod(DB_PATH, 0o600)
            _remove_wal_sidecars()

            return pre_restore, source
        finally:
            tmp.unlink(missing_ok=True)


def restore_db_backup_by_name(name: str) -> tuple[Path | None, Path]:
    return restore_db_backup(resolve_backup_name(name))


def save_uploaded_backup(content: bytes, *, original_name: str = "upload.db") -> Path:
    if len(content) < 512:
        raise ValueError("Backup file is too small")
    if len(content) > 100 * 1024 * 1024:
        raise ValueError("Backup file is too large (max 100 MB)")

    BACKUP_DIR.mkdir(parents=True, exist_ok=True)
    stamp = datetime.now(timezone.utc).strftime("%Y%m%d-%H%M%S")
    safe_tail = re.sub(r"[^A-Za-z0-9._-]+", "-", Path(original_name).stem)[:40] or "upload"

    token = uuid.uuid4().hex[:8]
    tmp_upload = BACKUP_DIR / f".tmp-upload-{stamp}-{token}.db"
    fd = os.open(tmp_upload, os.O_CREAT | os.O_EXCL | os.O_RDWR, 0o600)
    try:
        with os.fdopen(fd, "wb") as f:
            f.write(content)
        _validate_hoplyra_db(tmp_upload)
        return _publish_backup_file(tmp_upload, BACKUP_DIR, f"hoplyra-upload-{safe_tail}", "")
    finally:
        tmp_upload.unlink(missing_ok=True)

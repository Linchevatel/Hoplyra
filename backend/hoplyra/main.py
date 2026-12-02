from __future__ import annotations

import asyncio
import json
import logging
import os
import shlex
import sys
import threading
import time
import uuid
from pathlib import Path
from typing import Any, Literal

from fastapi import FastAPI, File, HTTPException, Request, UploadFile
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import FileResponse, StreamingResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel, Field
from starlette.middleware.sessions import SessionMiddleware

from hoplyra.health_check import health_loop, refresh_config
from hoplyra.routing_zones import get_bypass_ru_allowed_ips, start_weekly_zone_updater
from hoplyra import db, deploy_log
from hoplyra.auth import (
    SessionAuthMiddleware,
    session_secret_key,
    warn_if_insecure,
)
from hoplyra.panel_auth import (
    admin_username,
    change_admin_password,
    is_default_password,
    verify_admin_credentials,
)
from hoplyra.config_lifecycle import restart_remote_config, stop_remote_config
from hoplyra.deploy_jobs import (
    is_deploy_active,
    reserve_deploy,
    claim_deploy,
    schedule_recover_stuck_deploying,
    start_chain_deploy_job,
    start_single_deploy_job,
    wait_for_deploy_jobs,
)
from hoplyra.db import DATA_DIR, connect, init_db, new_id, row_to_config, row_to_server
from hoplyra.db_backup import (
    backup_dir_path,
    create_db_backup,
    list_db_backups,
    restore_db_backup,
    restore_db_backup_by_name,
    save_uploaded_backup,
)
from hoplyra.hosts import validate_host
from hoplyra.secrets import decrypt_auth_secret, encrypt_auth_secret
from hoplyra.chains.deployer import _chain_tag
from hoplyra.chains.planner import build_plan, validate_chain
from hoplyra.chains.route_test import test_chain_route
from hoplyra.chains.preflight import ChainPreflightError, recheck_runners_online, verify_chain_servers
from hoplyra.protocols import DEPLOYERS, OpenVPNDeployer, get_deployer_for_config
from hoplyra.remote import RemoteRunner, ServerTarget, is_local_host, load_private_key, measure_tcp_latency, probe_server, test_ssh_auth
from hoplyra.host_setup import ensure_host_ready
from hoplyra.server_prepare import (
    get_prepare_generation,
    get_prepare_job,
    get_server_lock,
    start_prepare_job,
)
from hoplyra.server_metrics import CONTROL_SERVER_ID, collect_local_metrics, metrics_for_target
from hoplyra.metrics_cache import metrics_cache
from hoplyra.geo import ensure_location, lookup_location
from hoplyra.awg_runtime import (
    awg_server_ids,
    chain_tag_from_config_id,
    config_uses_awg,
    repair_awg_for_amnezia,
    upgrade_awg_on_host,
)
from hoplyra.awg_params import (
    AwgValidationError,
    check_awg_params_valid,
    generate_auto_awg_params,
    generate_awg_params,
    validate_awg_params,
)

ssl_enabled = bool(
    (os.environ.get("HOPLYRA_SSL_CERTFILE") and os.environ.get("HOPLYRA_SSL_KEYFILE"))
    or (os.environ.get("SSL_CERTFILE") and os.environ.get("SSL_KEYFILE"))
    or os.environ.get("HOPLYRA_HTTPS_ONLY", "").strip().lower() in ("1", "true", "yes")
)

app = FastAPI(title="Hoplyra API", version="1.6.0", docs_url=None, redoc_url=None, openapi_url=None)
log = logging.getLogger("hoplyra")

_cors_origins = [o.strip() for o in os.environ.get("HOPLYRA_CORS_ORIGINS", "").split(",") if o.strip()]
app.add_middleware(
    CORSMiddleware,
    allow_origins=_cors_origins,
    allow_credentials=True,
    allow_methods=["*"],
    allow_headers=["*"],
)


@app.middleware("http")
async def security_headers_middleware(request: Request, call_next):
    response = await call_next(request)
    response.headers.setdefault("X-Content-Type-Options", "nosniff")
    response.headers.setdefault("X-Frame-Options", "DENY")
    response.headers.setdefault("Referrer-Policy", "no-referrer")
    return response
app.add_middleware(SessionAuthMiddleware)
app.add_middleware(
    SessionMiddleware,
    secret_key=session_secret_key(),
    max_age=60 * 60 * 24 * 7,
    same_site="lax",
    https_only=ssl_enabled,
)


SINGLE_PROTOCOLS = frozenset(DEPLOYERS) | {"openvpn"}


class LoginRequest(BaseModel):
    username: str = Field(min_length=1, max_length=64)
    password: str = Field(min_length=1, max_length=256)
    code: str | None = Field(default=None, max_length=16)


class TwoFactorSetupResponse(BaseModel):
    secret: str
    otpauthUri: str


class TwoFactorEnableRequest(BaseModel):
    code: str = Field(min_length=6, max_length=16)


class TwoFactorDisableRequest(BaseModel):
    password: str = Field(min_length=1, max_length=256)
    code: str = Field(min_length=6, max_length=16)


_FAILED_TOTP_ATTEMPTS: dict[str, list[float]] = {}
_TOTP_RATE_LOCK = threading.Lock()
_MAX_TOTP_ATTEMPTS = 5
_TOTP_LOCKOUT_SECONDS = 300.0


def _reserve_totp_attempt(username: str) -> None:
    """Atomically consume an attempt ticket before verifying TOTP code."""
    now = time.time()
    with _TOTP_RATE_LOCK:
        attempts = [t for t in _FAILED_TOTP_ATTEMPTS.get(username, []) if now - t < _TOTP_LOCKOUT_SECONDS]
        _FAILED_TOTP_ATTEMPTS[username] = attempts
        if len(attempts) >= _MAX_TOTP_ATTEMPTS:
            import math
            remaining = math.ceil(_TOTP_LOCKOUT_SECONDS - (now - attempts[0]))
            rem_sec = max(1, int(remaining))
            raise HTTPException(
                status_code=429,
                detail=f"Too many attempts. Try again in {rem_sec} seconds.",
                headers={"Retry-After": str(rem_sec)},
            )
        # Атомарно бронируем слот попытки сразу
        attempts.append(now)
        _FAILED_TOTP_ATTEMPTS[username] = attempts


def _clear_failed_totp(username: str) -> None:
    with _TOTP_RATE_LOCK:
        _FAILED_TOTP_ATTEMPTS.pop(username, None)


class ChangePasswordRequest(BaseModel):
    currentPassword: str = Field(min_length=1, max_length=256)
    newPassword: str = Field(min_length=4, max_length=256)


class RestoreBackupRequest(BaseModel):
    name: str = Field(min_length=1, max_length=200)


class ServerCreate(BaseModel):
    name: str
    host: str
    port: int = Field(default=22, ge=1, le=65535)
    username: str = "root"
    authType: Literal["password", "key", "agent"] = "password"
    authSecret: str | None = None
    location: str | None = None
    tags: list[str] = Field(default_factory=list)
    notes: str | None = None


class ServerUpdate(BaseModel):
    name: str | None = None
    tags: list[str] | None = None
    notes: str | None = None


class AwgParamsRequest(BaseModel):
    jc: int | None = None
    jmin: int | None = None
    jmax: int | None = None
    s1: int | None = None
    s2: int | None = None
    s3: int | None = None
    s4: int | None = None
    h1: str | None = None
    h2: str | None = None
    h3: str | None = None
    h4: str | None = None
    i1: str | None = None
    i2: str | None = None
    i3: str | None = None
    i4: str | None = None
    i5: str | None = None
    headerProtectionKey: str | None = None
    contentPaddingAddition: str | None = None
    randomTrailers: bool | None = None
    disableCookies: bool | None = None
    profile: str | None = None


class DeployRequest(BaseModel):
    serverId: str
    protocol: str
    transport: str | None = None
    xrayBypass: bool = False
    awgVersion: str | None = None
    awgMode: Literal["none", "auto", "custom"] | None = None
    awgParams: AwgParamsRequest | dict[str, Any] | None = None


def _normalize_auth(body: ServerCreate) -> ServerTarget:
    auth_type = body.authType or "password"
    secret = (body.authSecret or "").strip()
    if auth_type == "password":
        if not secret:
            raise HTTPException(400, "Нужен пароль SSH.")
        upper = secret.upper()
        if "BEGIN" in upper and "PRIVATE KEY" in upper:
            raise HTTPException(400, "Выбран вход по паролю, но вставлен приватный ключ. Переключите тип на «SSH-ключ».")
        if secret.startswith("~/.ssh/") or (secret.startswith("/") and "id_" in secret):
            raise HTTPException(400, "Нужен пароль SSH пользователя, не путь к ключу.")
    elif auth_type == "key":
        if not secret:
            raise HTTPException(400, "Нужен приватный SSH-ключ.")
        try:
            load_private_key(secret)
        except ValueError as exc:
            raise HTTPException(400, str(exc)) from exc
    else:
        secret = ""
    try:
        host = validate_host(body.host)
    except ValueError as exc:
        raise HTTPException(400, str(exc)) from exc
    return ServerTarget(
        host=host,
        port=body.port,
        username=body.username.strip(),
        auth_type=auth_type,
        auth_secret=secret or None,
    )


def _get_server_row(server_id: str) -> Any:
    with connect() as conn:
        row = conn.execute("SELECT * FROM servers WHERE id = ?", (server_id,)).fetchone()
    if not row:
        raise HTTPException(404, "Server not found")
    return row


def _server_target(row: Any) -> ServerTarget:
    auth_type = (row["auth_type"] or "password").lower()
    fp = row["host_fingerprint"] if "host_fingerprint" in row.keys() else None
    if auth_type == "agent":
        return ServerTarget(
            host=row["host"],
            port=row["port"],
            username=row["username"],
            auth_type="agent",
            auth_secret=None,
            host_fingerprint=fp,
        )
    secret = decrypt_auth_secret(row["auth_secret"])
    if not secret:
        raise HTTPException(500, "Server credentials missing")
    return ServerTarget(
        host=row["host"],
        port=row["port"],
        username=row["username"],
        auth_type=auth_type,
        auth_secret=secret,
        host_fingerprint=fp,
    )


def _enrich_server(server: dict[str, Any]) -> dict[str, Any]:
    from hoplyra.censor_check import get_cached_censor_status
    with connect() as conn:
        cfg = conn.execute(
            "SELECT protocol FROM configs WHERE server_id = ? AND status = 'active' LIMIT 1",
            (server["id"],),
        ).fetchone()
    if cfg:
        server["activeProtocol"] = cfg["protocol"]
    job = get_prepare_job(server["id"])
    if job:
        server["prepareProgress"] = job.to_dict()
    censor = get_cached_censor_status(server["id"])
    if censor:
        server["censorStatus"] = censor
    return server


def _server_response(row: Any) -> dict[str, Any]:
    return _enrich_server(ensure_location(row_to_server(row)))


def _backfill_locations() -> None:
    with connect() as conn:
        rows = conn.execute(
            "SELECT * FROM servers WHERE location IS NULL OR location = ''",
        ).fetchall()
    for row in rows:
        if is_local_host(row["host"]):
            continue
        ensure_location(row_to_server(row))


def _local_server_ids(conn: Any) -> set[str]:
    rows = conn.execute("SELECT id, host FROM servers").fetchall()
    return {r["id"] for r in rows if is_local_host(r["host"])}


def _config_uses_local(row: Any, local_ids: set[str]) -> bool:
    if row["server_id"] in local_ids:
        return True
    meta = json.loads(row["meta_json"] or "{}")
    for hop in meta.get("hops", []):
        if hop.get("serverId") in local_ids:
            return True
    return False


def _remote_server_rows(conn: Any) -> list[Any]:
    rows = conn.execute("SELECT * FROM servers ORDER BY created_at DESC").fetchall()
    return [r for r in rows if not is_local_host(r["host"])]


def _load_remote_server_rows() -> list[Any]:
    with connect() as conn:
        return _remote_server_rows(conn)


def _configs_referencing_server(conn: Any, server_id: str) -> list[Any]:
    rows = list(conn.execute("SELECT * FROM configs WHERE server_id = ?", (server_id,)).fetchall())
    seen = {r["id"] for r in rows}
    for cfg in conn.execute("SELECT * FROM configs").fetchall():
        if cfg["id"] in seen:
            continue
        meta = json.loads(cfg["meta_json"] or "{}")
        for hop in meta.get("hops") or []:
            if hop.get("serverId") == server_id:
                rows.append(cfg)
                seen.add(cfg["id"])
                break
    return rows


def _config_meta(cfg: Any) -> dict[str, Any]:
    return json.loads(cfg["meta_json"] or "{}")


def _is_active_chain_config(cfg: Any) -> bool:
    return bool(_config_meta(cfg).get("chain")) and cfg["status"] == "active"


def _assert_active_chain_immutable(cfg: Any) -> None:
    if _is_active_chain_config(cfg):
        raise HTTPException(
            409,
            "Активную цепь нельзя изменять — только удалить. Остановка, перезапуск и repair недоступны.",
        )


def _server_has_active_config(conn: Any, server_id: str) -> bool:
    for cfg in _configs_referencing_server(conn, server_id):
        if cfg["status"] == "active":
            return True
        if cfg["status"] == "deploying":
            return True
    return False


def _assert_servers_available_for_deploy(conn: Any, server_ids: list[str]) -> None:
    for sid in server_ids:
        if _server_has_active_config(conn, sid):
            row = conn.execute("SELECT name FROM servers WHERE id = ?", (sid,)).fetchone()
            label = row["name"] if row else sid
            raise HTTPException(409, f"Сервер «{label}» занят активной цепью или VPN — выберите другой VPS")


def _purge_configs_on_server(configs: list[Any]) -> None:
    for cfg in configs:
        try:
            stop_remote_config(
                dict(cfg),
                get_server_row=_get_server_row,
                server_target=_server_target,
                purge=True,
            )
        except Exception as exc:
            log.warning("Cleanup config %s on server delete failed: %s", cfg["id"], exc)


def _apply_server_probe(row: Any, probe: dict[str, Any], *, runtime: str | None = None) -> None:
    status = probe["status"]
    if runtime:
        status = "online"
    with connect() as conn:
        conn.execute(
            "UPDATE servers SET status=?, latency_ms=?, last_seen=?, os=COALESCE(?, os) WHERE id=?",
            (
                status,
                probe.get("latencyMs"),
                probe.get("lastSeen") or db._now(),
                probe.get("os"),
                row["id"],
            ),
        )


def _refresh_server_row(row: Any, initial_gen: int = 0) -> None:
    target = _server_target(row)
    ssh_ok, _ssh_err = test_ssh_auth(target)
    server_id = row["id"]

    if not ssh_ok:
        with get_server_lock(server_id):
            if get_prepare_generation(server_id) != initial_gen:
                return
            job = get_prepare_job(server_id)
            if job and job.status == "running":
                return
            with connect() as conn:
                conn.execute(
                    "UPDATE servers SET status='offline', last_seen=? WHERE id=?",
                    (db._now(), server_id),
                )
        return

    probe = probe_server(target)
    with get_server_lock(server_id):
        if get_prepare_generation(server_id) != initial_gen:
            return
        job = get_prepare_job(server_id)
        if job and job.status == "running":
            return
        _apply_server_probe(row, probe)


def _recheck_offline_servers_loop() -> None:
    time.sleep(8)
    while True:
        try:
            with connect() as conn:
                rows = _remote_server_rows(conn)
            for row in rows:
                server_id = row["id"]
                with get_server_lock(server_id):
                    job = get_prepare_job(server_id)
                    if job and job.status == "running":
                        continue
                    initial_gen = get_prepare_generation(server_id)
                try:
                    target = _server_target(row)
                    latency = measure_tcp_latency(target.host, target.port, timeout=4.0)
                    if latency is None:
                        with get_server_lock(server_id):
                            if get_prepare_generation(server_id) != initial_gen:
                                continue
                            job = get_prepare_job(server_id)
                            if job and job.status == "running":
                                continue
                            with connect() as conn:
                                conn.execute(
                                    "UPDATE servers SET status=?, latency_ms=NULL, last_seen=? WHERE id=?",
                                    ("offline", db._now(), server_id),
                                )
                    else:
                        _refresh_server_row(row, initial_gen=initial_gen)
                except Exception:
                    log.debug("periodic server recheck failed for %s", row["host"], exc_info=True)
                time.sleep(1.0)
        except Exception:
            log.debug("periodic server recheck loop failed", exc_info=True)
        time.sleep(20)


@app.on_event("startup")
async def start_health_checks() -> None:
    app.state.health_task = asyncio.create_task(health_loop(_get_server_row, _server_target))


@app.on_event("shutdown")
async def stop_health_checks() -> None:
    task = getattr(app.state, "health_task", None)
    if task:
        task.cancel()
        try:
            await task
        except asyncio.CancelledError:
            pass


@app.on_event("startup")
def startup() -> None:
    from hoplyra.standalone_proxies import schedule_recover_stuck_standalone_proxies

    init_db()
    schedule_recover_stuck_deploying()
    schedule_recover_stuck_standalone_proxies(get_server_row=_get_server_row, server_target=_server_target)
    warn_if_insecure()
    metrics_cache.start(_load_remote_server_rows)
    threading.Thread(target=metrics_cache.refresh, daemon=True, name="hoplyra-metrics-initial").start()
    threading.Thread(target=_backfill_locations, daemon=True, name="hoplyra-geo-backfill").start()
    start_weekly_zone_updater(DATA_DIR)
    threading.Thread(
        target=_recheck_offline_servers_loop,
        daemon=True,
        name="hoplyra-offline-recheck",
    ).start()


@app.on_event("shutdown")
def shutdown() -> None:
    from hoplyra.standalone_proxies import wait_for_proxy_deploy_jobs

    wait_for_deploy_jobs(timeout=120)
    wait_for_proxy_deploy_jobs(timeout=120)
    metrics_cache.stop()


@app.get("/api/health")
def health() -> dict[str, str]:
    return {"status": "ok"}


@app.get("/api/auth/me")
def auth_me(request: Request) -> dict[str, Any]:
    from hoplyra.auth import is_authenticated

    from hoplyra.panel_auth import is_totp_enabled

    if is_authenticated(request):
        user = request.session.get("user") or admin_username()
        return {
            "authenticated": True,
            "username": user,
            "authRequired": True,
            "defaultPassword": is_default_password(),
            "twoFactorEnabled": is_totp_enabled(user),
        }
    return {
        "authenticated": False,
        "authRequired": True,
        "defaultPassword": is_default_password(),
        "twoFactorEnabled": is_totp_enabled(),
    }


@app.post("/api/auth/login")
def auth_login(body: LoginRequest, request: Request) -> dict[str, Any]:
    from hoplyra.panel_auth import get_auth_snapshot, record_used_totp_step, verify_password
    from hoplyra.totp import verify_totp

    clean_user = body.username.strip()
    snapshot = get_auth_snapshot(clean_user)
    if not snapshot:
        raise HTTPException(401, "invalid_credentials")

    expected_user, password_hash, snap_sv, totp_enabled, totp_secret, last_step = snapshot

    import secrets as pysecrets

    if not (pysecrets.compare_digest(clean_user, expected_user) and verify_password(body.password, password_hash)):
        raise HTTPException(401, "invalid_credentials")

    if totp_enabled:
        if not body.code:
            return {"twoFactorRequired": True}
        _reserve_totp_attempt(clean_user)
        if not totp_secret:
            raise HTTPException(401, "invalid_totp_code")
        valid, matched_step = verify_totp(totp_secret, body.code, min_step=last_step)
        if not valid or matched_step is None:
            raise HTTPException(401, "invalid_totp_code")
        # Атомарно помечаем шаг как использованный, защищая от повтора и параллельных replay-запросов,
        # связывая его строго с session_version снимка
        if not record_used_totp_step(clean_user, matched_step, expected_sv=snap_sv):
            raise HTTPException(401, "invalid_totp_code")
        _clear_failed_totp(clean_user)

    request.session["authenticated"] = True
    request.session["user"] = clean_user
    # Выдаём сессию строго с session_version из атомарного снимка,
    # на котором проверялось состояние totp_enabled.
    request.session["sv"] = snap_sv
    return {
        "ok": True,
        "username": clean_user,
        "defaultPassword": is_default_password(),
        "twoFactorEnabled": totp_enabled,
    }


@app.post("/api/auth/2fa/setup")
def auth_2fa_setup(request: Request) -> TwoFactorSetupResponse:
    from hoplyra.auth import is_authenticated
    from hoplyra.panel_auth import is_totp_enabled, set_totp_secret_if_disabled
    from hoplyra.totp import build_otpauth_uri, generate_totp_secret

    if not is_authenticated(request):
        raise HTTPException(401, "Unauthorized")
    user = str(request.session.get("user") or "admin")
    secret = generate_totp_secret()
    if not set_totp_secret_if_disabled(user, secret):
        raise HTTPException(400, "2FA уже включена. Сначала отключите её для перенастройки.")
    otp_uri = build_otpauth_uri(secret, username=user)
    return TwoFactorSetupResponse(secret=secret, otpauthUri=otp_uri)


@app.post("/api/auth/2fa/enable")
def auth_2fa_enable(body: TwoFactorEnableRequest, request: Request) -> dict[str, bool]:
    from hoplyra.auth import is_authenticated
    from hoplyra.panel_auth import enable_totp_conditional, get_totp_secret, is_totp_enabled
    from hoplyra.totp import verify_totp

    if not is_authenticated(request):
        raise HTTPException(401, "Unauthorized")
    user = str(request.session.get("user") or "admin")
    if is_totp_enabled(user):
        raise HTTPException(400, "2FA уже активирована")
    secret = get_totp_secret(user)
    if not secret:
        raise HTTPException(400, "Сначала запросите настройку 2FA")
    valid, matched_step = verify_totp(secret, body.code)
    if not valid or matched_step is None:
        raise HTTPException(400, "Неверный код подтверждения")
    current_sv = int(request.session.get("sv") or 1)
    ok, new_sv = enable_totp_conditional(
        user,
        expected_secret=secret,
        expected_sv=current_sv,
        confirmed_step=matched_step,
    )
    if not ok or new_sv is None:
        raise HTTPException(400, "Секрет 2FA изменился, сессия устарела или 2FA уже активирована. Повторите настройку.")
    # Присваиваем ровно ту версию, которую создала наша транзакция
    request.session["sv"] = new_sv
    return {"ok": True}


@app.post("/api/auth/2fa/disable")
def auth_2fa_disable(body: TwoFactorDisableRequest, request: Request) -> dict[str, bool]:
    from hoplyra.auth import is_authenticated
    from hoplyra.panel_auth import disable_totp_conditional, get_auth_snapshot, verify_password
    from hoplyra.totp import verify_totp

    if not is_authenticated(request):
        raise HTTPException(401, "Unauthorized")
    user = str(request.session.get("user") or "admin")
    current_sv = int(request.session.get("sv") or 1)

    _reserve_totp_attempt(user)

    # Атомарно вычитываем состояние и последний шаг под блокировкой
    snapshot = get_auth_snapshot(user)
    if not snapshot:
        raise HTTPException(401, "invalid_credentials")
    expected_user, password_hash, snap_sv, totp_enabled, totp_secret, last_step = snapshot

    if not totp_enabled or not totp_secret:
        raise HTTPException(400, "2FA не была включена")
    if snap_sv != current_sv:
        raise HTTPException(401, "Сессия устарела. Войдите заново.")

    import secrets as pysecrets
    if not (pysecrets.compare_digest(user, expected_user) and verify_password(body.password, password_hash)):
        raise HTTPException(400, "Неверный пароль")

    valid, matched_step = verify_totp(totp_secret, body.code, min_step=last_step)
    if not valid or matched_step is None:
        raise HTTPException(400, "Неверный код 2FA")

    _clear_failed_totp(user)
    ok, new_sv = disable_totp_conditional(
        user,
        expected_secret=totp_secret,
        expected_sv=current_sv,
        consumed_step=matched_step,
    )
    if not ok or new_sv is None:
        raise HTTPException(400, "2FA уже отключена, секрет изменился или сессия устарела")
    request.session["sv"] = new_sv
    return {"ok": True}


@app.post("/api/auth/logout")
def auth_logout(request: Request) -> dict[str, bool]:
    request.session.clear()
    return {"ok": True}


@app.post("/api/auth/change-password")
def auth_change_password(body: ChangePasswordRequest, request: Request) -> dict[str, bool]:
    from hoplyra.auth import is_authenticated
    from hoplyra.panel_auth import get_session_version

    if not is_authenticated(request):
        raise HTTPException(401, "Unauthorized")
    try:
        change_admin_password(body.currentPassword, body.newPassword)
    except ValueError as exc:
        raise HTTPException(400, str(exc)) from exc
    request.session["sv"] = get_session_version(str(request.session.get("user") or "admin"))
    return {"ok": True}


@app.get("/api/settings/db-backup-info")
def settings_db_backup_info() -> dict[str, Any]:
    return {"backupDir": backup_dir_path(), "backups": list_db_backups()}


@app.post("/api/settings/db-backup")
def settings_db_backup() -> FileResponse:
    try:
        backup_path = create_db_backup()
    except FileNotFoundError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc
    except (OSError, RuntimeError) as exc:
        raise HTTPException(status_code=500, detail=f"Backup failed: {exc}") from exc
    return FileResponse(
        backup_path,
        media_type="application/x-sqlite3",
        filename=backup_path.name,
        headers={"X-Hoplyra-Backup-Path": str(backup_path.resolve())},
    )


@app.post("/api/settings/db-backup/restore")
def settings_db_restore(body: RestoreBackupRequest) -> dict[str, Any]:
    try:
        pre_restore, restored = restore_db_backup_by_name(body.name)
    except FileNotFoundError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    except (OSError, RuntimeError) as exc:
        raise HTTPException(status_code=500, detail=f"Restore failed: {exc}") from exc
    try:
        metrics_cache.refresh()
    except Exception:
        log.exception("metrics refresh after db restore failed")
    return {
        "ok": True,
        "restoredFrom": str(restored.resolve()),
        "preRestoreBackup": str(pre_restore.resolve()) if pre_restore else "",
    }


@app.post("/api/settings/db-backup/restore-upload")
async def settings_db_restore_upload(file: UploadFile = File(...)) -> dict[str, Any]:
    if not file.filename or not file.filename.lower().endswith(".db"):
        raise HTTPException(status_code=400, detail="Expected a .db SQLite backup file")
    content = await file.read()
    try:
        uploaded = save_uploaded_backup(content, original_name=file.filename)
        pre_restore, restored = restore_db_backup(uploaded)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    except (OSError, RuntimeError) as exc:
        raise HTTPException(status_code=500, detail=f"Restore failed: {exc}") from exc
    try:
        metrics_cache.refresh()
    except Exception:
        log.exception("metrics refresh after db restore failed")
    return {
        "ok": True,
        "restoredFrom": str(restored.resolve()),
        "preRestoreBackup": str(pre_restore.resolve()) if pre_restore else "",
    }


@app.get("/api/system/update/check")
def system_update_check(force: bool = False) -> dict[str, Any]:
    from hoplyra.system_update import check_for_updates
    return check_for_updates(force=force)


class SystemUpdateApplyRequest(BaseModel):
    version: str | None = None


@app.post("/api/system/update/apply")
def system_update_apply(body: SystemUpdateApplyRequest | None = None) -> dict[str, Any]:
    from hoplyra.system_update import apply_update_async
    target = body.version if body else None
    return apply_update_async(target_version=target)


@app.get("/api/system/update/status")
def system_update_status() -> dict[str, Any]:
    from hoplyra.system_update import is_update_in_progress, get_current_version
    return {
        "inProgress": is_update_in_progress(),
        "currentVersion": get_current_version(),
    }


@app.get("/api/servers")
def list_servers() -> list[dict[str, Any]]:
    with connect() as conn:
        rows = conn.execute("SELECT * FROM servers ORDER BY created_at DESC").fetchall()
    return [_server_response(r) for r in rows if not is_local_host(r["host"])]


@app.get("/api/servers/metrics")
def list_servers_metrics() -> list[dict[str, Any]]:
    snap = metrics_cache.get_snapshot()
    if snap["metrics"]:
        return snap["metrics"]
    return [collect_local_metrics()]


@app.get("/api/servers/metrics/stream")
async def stream_servers_metrics() -> StreamingResponse:
    async def event_gen():
        last_ts: str | None = None
        while True:
            snap = metrics_cache.get_snapshot()
            ts = snap.get("ts")
            metrics = snap.get("metrics") or []
            if metrics and ts != last_ts:
                envelope = {"metrics": metrics, "ts": ts}
                yield f"data: {json.dumps(envelope)}\n\n"
                last_ts = ts
            await asyncio.sleep(1)

    return StreamingResponse(
        event_gen(),
        media_type="text/event-stream",
        headers={
            "Cache-Control": "no-cache",
            "Connection": "keep-alive",
            "X-Accel-Buffering": "no",
        },
    )


@app.get("/api/servers/{server_id}/metrics")
def get_server_metrics(server_id: str) -> dict[str, Any]:
    row = _get_server_row(server_id)
    if is_local_host(row["host"]):
        raise HTTPException(404, "Server not found")
    runner = RemoteRunner(_server_target(row))
    return metrics_for_target(
        row["id"],
        row["name"],
        row["host"],
        runner,
        latency_ms=row["latency_ms"],
        status=row["status"],
    )


@app.post("/api/servers")
def create_server(body: ServerCreate) -> dict[str, Any]:
    target = _normalize_auth(body)
    if is_local_host(target.host):
        raise HTTPException(
            status_code=400,
            detail="Local address (127.0.0.1, localhost) cannot be added as a VPS.",
        )

    ssh_ok, ssh_err = test_ssh_auth(target)
    if not ssh_ok:
        raise HTTPException(
            status_code=400,
            detail=ssh_err or "SSH connection failed. Check the password and SSH access.",
        )

    log.info("SSH ok for %s@%s — starting background VPS prepare", target.username, target.host)
    server_id = new_id()
    location = body.location or lookup_location(target.host)

    with connect() as conn:
        conn.execute(
            """
            INSERT INTO servers (id, name, host, port, username, auth_type, auth_secret,
                os, location, tags, notes, status, latency_ms, last_seen, created_at)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                server_id,
                body.name.strip(),
                target.host,
                target.port,
                target.username,
                target.auth_type,
                encrypt_auth_secret(target.auth_secret) if target.auth_secret else None,
                None,
                location,
                json.dumps(body.tags),
                body.notes,
                "connecting",
                None,
                None,
                db._now(),
            ),
        )
        row = conn.execute("SELECT * FROM servers WHERE id = ?", (server_id,)).fetchone()

    start_prepare_job(
        server_id,
        target,
        name=body.name.strip(),
        location=location,
        tags=body.tags,
        notes=body.notes,
    )

    result = _server_response(row)
    result["statusMessage"] = "Подготовка VPS: установка Podman/Docker"
    return result


@app.get("/api/servers/{server_id}/prepare")
def get_server_prepare_status(server_id: str) -> dict[str, Any]:
    row = _get_server_row(server_id)
    job = get_prepare_job(server_id)
    if job:
        return job.to_dict()
    if row["status"] == "connecting":
        return {
            "serverId": server_id,
            "percent": 5,
            "stage": "ssh",
            "message": "Подготовка VPS…",
            "status": "running",
        }
    if row["status"] in ("online", "offline"):
        return {
            "serverId": server_id,
            "percent": 100,
            "stage": "done",
            "message": "Готово",
            "status": "done",
        }
    if row["status"] == "error":
        return {
            "serverId": server_id,
            "percent": 100,
            "stage": "error",
            "message": "Ошибка подготовки VPS",
            "status": "error",
        }
    raise HTTPException(404, "Prepare job not found")


@app.post("/api/servers/{server_id}/prepare")
def prepare_server(server_id: str) -> dict[str, Any]:
    from hoplyra.server_prepare import _clear_job_later, _set_job, bump_prepare_generation

    row = _get_server_row(server_id)
    target = _server_target(row)
    ssh_ok, ssh_err = test_ssh_auth(target)
    if not ssh_ok:
        raise HTTPException(400, ssh_err or "SSH недоступен")

    with get_server_lock(server_id):
        bump_prepare_generation(server_id)
        _set_job(server_id, 10, "install", "Подготовка VPS…", "running")
    try:
        setup = ensure_host_ready(RemoteRunner(target), force=True)
        probe = probe_server(target)
        if setup.get("runtime"):
            probe["status"] = "online"
            probe["podmanVersion"] = setup["runtime"]
        with get_server_lock(server_id):
            with connect() as conn:
                conn.execute(
                    "UPDATE servers SET status=?, last_seen=?, os=COALESCE(?, os) WHERE id=?",
                    (probe["status"], probe.get("lastSeen"), probe.get("os"), server_id),
                )
                updated = conn.execute("SELECT * FROM servers WHERE id = ?", (server_id,)).fetchone()
            _set_job(server_id, 100, "done", "VPS готов к работе", "done")
        _clear_job_later(server_id, delay_sec=15)
    except Exception as exc:
        with get_server_lock(server_id):
            _set_job(server_id, 100, "error", f"Ошибка: {str(exc)[:200]}", "error")
        _clear_job_later(server_id, delay_sec=60)
        raise HTTPException(500, str(exc)) from exc

    result = _server_response(updated)
    result["statusMessage"] = "VPS подготовлен"
    if setup.get("runtime"):
        result["podmanVersion"] = setup["runtime"]
    return result


@app.delete("/api/servers/{server_id}")
def delete_server(server_id: str) -> dict[str, bool]:
    _get_server_row(server_id)
    with connect() as conn:
        configs = _configs_referencing_server(conn, server_id)
        blocking = [c for c in configs if c["status"] in ("active", "deploying")]
        if blocking:
            raise HTTPException(
                409,
                "На сервере есть активные VPN или цепи. Сначала остановите и удалите конфигурации.",
            )
        inactive = [c for c in configs if c["status"] not in ("active", "deploying")]
        config_ids = [c["id"] for c in configs]
    _purge_configs_on_server(inactive)
    with connect() as conn:
        for cid in config_ids:
            conn.execute("DELETE FROM configs WHERE id = ?", (cid,))
        cur = conn.execute("DELETE FROM servers WHERE id = ?", (server_id,))
    if cur.rowcount == 0:
        raise HTTPException(404, "Server not found")
    return {"ok": True}


@app.patch("/api/servers/{server_id}")
def update_server(server_id: str, body: ServerUpdate) -> dict[str, Any]:
    row = _get_server_row(server_id)
    if is_local_host(row["host"]):
        raise HTTPException(404, "Server not found")

    fields: list[str] = []
    values: list[Any] = []

    if body.name is not None:
        name = body.name.strip()
        if not name:
            raise HTTPException(400, "Название сервера не может быть пустым")
        if len(name) > 128:
            raise HTTPException(400, "Название слишком длинное")
        fields.append("name=?")
        values.append(name)

    if body.tags is not None:
        tags = [t.strip().lower() for t in body.tags if t.strip()]
        fields.append("tags=?")
        values.append(json.dumps(tags))

    if body.notes is not None:
        notes = body.notes.strip() if body.notes else ""
        fields.append("notes=?")
        values.append(notes or None)

    if not fields:
        return _server_response(row)

    values.append(server_id)
    with connect() as conn:
        conn.execute(f"UPDATE servers SET {', '.join(fields)} WHERE id=?", values)
        updated = conn.execute("SELECT * FROM servers WHERE id = ?", (server_id,)).fetchone()
    return _server_response(updated)


@app.post("/api/servers/{server_id}/ping")
def ping_server(server_id: str) -> dict[str, Any]:
    row = _get_server_row(server_id)
    target = _server_target(row)
    ssh_ok, ssh_err = test_ssh_auth(target)
    if not ssh_ok:
        with connect() as conn:
            conn.execute(
                "UPDATE servers SET status='offline', last_seen=? WHERE id=?",
                (db._now(), server_id),
            )
            updated = conn.execute("SELECT * FROM servers WHERE id = ?", (server_id,)).fetchone()
        result = _server_response(updated)
        result["statusMessage"] = ssh_err
        return result

    probe = probe_server(target)
    runner = RemoteRunner(target)
    try:
        setup = ensure_host_ready(runner)
        if setup.get("runtime"):
            probe["status"] = "online"
            probe["podmanVersion"] = setup["runtime"]
    except Exception as exc:
        result = _server_response(row)
        result["statusMessage"] = str(exc)[:500]
        return result

    _apply_server_probe(row, probe, runtime=probe.get("podmanVersion"))
    with connect() as conn:
        updated = conn.execute("SELECT * FROM servers WHERE id = ?", (server_id,)).fetchone()
    result = _server_response(updated)
    if probe.get("message"):
        result["statusMessage"] = probe["message"]
    if probe.get("podmanVersion"):
        result["podmanVersion"] = probe["podmanVersion"]
    return result


@app.post("/api/servers/{server_id}/censor-check")
def censor_check_server(server_id: str) -> dict[str, Any]:
    from hoplyra.censor_check import check_server_censor
    row = _get_server_row(server_id)
    result = check_server_censor(server_id, row["host"], row["port"], cache_dir=DATA_DIR)
    return {"serverId": server_id, "host": row["host"], **result}


@app.post("/api/servers/censor-check")
def censor_check_all_servers() -> dict[str, Any]:
    from concurrent.futures import ThreadPoolExecutor
    from hoplyra.censor_check import check_server_censor

    with connect() as conn:
        rows = conn.execute("SELECT * FROM servers WHERE status != 'offline'").fetchall()

    results: dict[str, Any] = {}

    def _check(r: Any):
        sid = r["id"]
        try:
            res = check_server_censor(sid, r["host"], r["port"], cache_dir=DATA_DIR)
            results[sid] = res
        except Exception as exc:
            results[sid] = {"error": str(exc), "rknBlocked": False, "ruReachability": "unknown"}

    with ThreadPoolExecutor(max_workers=min(8, max(1, len(rows)))) as pool:
        list(pool.map(_check, rows))

    return {"results": results}


@app.get("/api/configs")
def list_configs() -> list[dict[str, Any]]:
    with connect() as conn:
        local_ids = _local_server_ids(conn)
        rows = conn.execute("SELECT * FROM configs ORDER BY created_at DESC").fetchall()
    return [row_to_config(r) for r in rows if not _config_uses_local(r, local_ids)]


class ChainHopRequest(BaseModel):
    id: str | None = None
    protocol: str
    serverId: str
    transport: str | None = None
    xrayBypass: bool = False
    awgVersion: str | None = None
    awgMode: Literal["none", "auto", "custom"] | None = None
    awgParams: AwgParamsRequest | dict[str, Any] | None = None


class DeployChainRequest(BaseModel):
    hops: list[ChainHopRequest]


def _hop_payload(hops: list[ChainHopRequest]) -> list[dict[str, Any]]:
    import uuid as _uuid

    out: list[dict[str, Any]] = []
    for i, h in enumerate(hops):
        hop: dict[str, Any] = {
            "id": h.id or str(_uuid.uuid4()),
            "protocol": h.protocol,
            "serverId": h.serverId,
        }
        if h.protocol == "openvpn" and h.transport in ("udp", "tcp"):
            hop["transport"] = h.transport
        if h.protocol == "xray" and h.xrayBypass:
            hop["xrayBypass"] = True
        if h.protocol == "awg":
            hop_ver = h.awgVersion or "awg3.1"
            clean_ver = str(hop_ver).lower().strip()
            is_v31 = clean_ver in ("awg3.1", "3.1", "3")
            hop["awgVersion"] = hop_ver
            hop["awgMode"] = h.awgMode or "auto"
            if h.awgMode == "none":
                hop["awgParams"] = {"obfuscationMode": "none"}
            elif h.awgParams and h.awgMode != "auto":
                awg_dict = (
                    h.awgParams.model_dump(exclude_none=True)
                    if isinstance(h.awgParams, BaseModel)
                    else dict(h.awgParams)
                )
                if h.awgMode == "custom":
                    awg_dict["obfuscationMode"] = "custom"
                v31_keys = ["headerProtectionKey", "contentPaddingAddition", "randomTrailers", "disableCookies"]
                has_v31 = any(
                    awg_dict.get(k) is not None
                    and awg_dict.get(k) is not False
                    and awg_dict.get(k) != ""
                    for k in v31_keys
                )
                if has_v31 and not is_v31:
                    raise HTTPException(
                        400,
                        f"Звено {i + 1}: Параметры v3.1 (HeaderProtectionKey, ContentPaddingAddition, RandomTrailers, DisableCookies) поддерживаются только при awgVersion 3.1 (запрошена: {hop_ver})",
                    )
                try:
                    awg_resolved = generate_auto_awg_params(clean_ver, overrides=awg_dict)
                except AwgValidationError as exc:
                    raise HTTPException(
                        400,
                        f"Звено {i + 1}: Ошибка параметров AmneziaWG: {exc}",
                    ) from exc
                hop["awgParams"] = awg_resolved.as_meta()
            else:
                awg_resolved = generate_auto_awg_params(clean_ver)
                hop["awgParams"] = awg_resolved.as_meta()
        out.append(hop)
    return out


def _delete_stale_config(conn, server_id: str, protocol: str) -> None:
    rows = conn.execute(
        """
        SELECT id, status FROM configs
        WHERE server_id = ? AND protocol = ?
        """,
        (server_id, protocol),
    ).fetchall()
    for row in rows:
        if row["status"] == "active":
            continue
        if row["status"] == "deploying":
            continue
        conn.execute("DELETE FROM configs WHERE id = ?", (row["id"],))


@app.post("/api/chains/test-route")
def test_chain_route_api(body: DeployChainRequest) -> dict[str, Any]:
    hops = _hop_payload(body.hops)
    try:
        return test_chain_route(
            hops,
            get_server_row=_get_server_row,
            server_target=_server_target,
        )
    except ValueError as exc:
        raise HTTPException(400, str(exc)) from exc


@app.post("/api/configs/deploy-chain")
def deploy_chain_config(body: DeployChainRequest) -> dict[str, Any]:
    hops = _hop_payload(body.hops)
    try:
        validate_chain(hops)
    except ValueError as exc:
        raise HTTPException(400, str(exc)) from exc

    server_ids = list(dict.fromkeys(h["serverId"] for h in hops))
    servers: dict[str, Any] = {}
    targets: dict[str, ServerTarget] = {}

    for sid in server_ids:
        row = _get_server_row(sid)
        servers[sid] = row
        targets[sid] = _server_target(row)

    try:
        runners = verify_chain_servers(servers, targets, prepare_hosts=True)
    except ChainPreflightError as exc:
        raise HTTPException(400, str(exc)) from exc

    server_hosts = {sid: servers[sid]["host"] for sid in server_ids}
    plan = build_plan(hops, server_hosts)
    entry_server_id = plan.entry.server_id
    config_id = new_id()

    try:
        recheck_runners_online(runners)
    except ChainPreflightError as exc:
        raise HTTPException(400, str(exc)) from exc

    with reserve_deploy(config_id):
        with connect() as conn:
            conn.execute("BEGIN IMMEDIATE")
            _assert_servers_available_for_deploy(conn, server_ids)
            _delete_stale_config(conn, entry_server_id, plan.entry.protocol)
            conn.execute(
                """
                INSERT INTO configs (id, server_id, protocol, status, meta_json, created_at)
                VALUES (?, ?, ?, 'deploying', ?, ?)
                """,
                (
                    config_id,
                    entry_server_id,
                    plan.entry.protocol,
                    json.dumps({"hops": hops, "hopDeployStatus": ["deploying"] + ["waiting"] * (len(hops) - 1), "chain": True, "touchedServerIds": []}),
                    db._now(),
                ),
            )
            claim_deploy(conn, config_id)
            cfg_row = conn.execute("SELECT * FROM configs WHERE id = ?", (config_id,)).fetchone()

        start_chain_deploy_job(
            config_id,
            hops=hops,
            server_ids=server_ids,
            runners=runners,
            plan=plan,
            get_server_row=_get_server_row,
            server_target=_server_target,
        )
    return row_to_config(cfg_row)


@app.post("/api/configs/deploy")
def deploy_config(body: DeployRequest) -> dict[str, Any]:
    row = _get_server_row(body.serverId)
    protocol = body.protocol.lower()
    if protocol not in SINGLE_PROTOCOLS:
        raise HTTPException(400, f"Unsupported protocol: {protocol}")

    transport: str | None = None
    if protocol == "openvpn":
        transport = (body.transport or "udp").lower()
        if transport not in ("udp", "tcp"):
            raise HTTPException(400, "OpenVPN transport must be udp or tcp")

    target = _server_target(row)
    ssh_ok, ssh_err = test_ssh_auth(target)
    if not ssh_ok:
        raise HTTPException(400, ssh_err or "SSH недоступен")

    runner = RemoteRunner(target)
    if row["status"] != "online":
        try:
            ensure_host_ready(runner)
        except Exception as exc:
            raise HTTPException(400, f"Подготовка VPS: {exc}") from exc

    config_id = new_id()
    log.info("Deploy %s on %s (%s) config=%s", protocol, row["name"], row["host"], config_id)

    awg_ver = body.awgVersion or "awg3.1"
    clean_ver = str(awg_ver).lower().strip()
    is_v31 = clean_ver in ("awg3.1", "3.1", "3")

    awg_params_dict: dict[str, Any] | None = None
    if protocol == "awg":
        if body.awgMode == "none":
            awg_params_dict = {"obfuscationMode": "none"}
        elif body.awgParams and body.awgMode != "auto":
            raw_overrides = (
                body.awgParams.model_dump(exclude_none=True)
                if isinstance(body.awgParams, BaseModel)
                else dict(body.awgParams)
            )
            if body.awgMode == "custom":
                raw_overrides["obfuscationMode"] = "custom"
            v31_keys = ["headerProtectionKey", "contentPaddingAddition", "randomTrailers", "disableCookies"]
            has_v31 = any(
                raw_overrides.get(k) is not None
                and raw_overrides.get(k) is not False
                and raw_overrides.get(k) != ""
                for k in v31_keys
            )
            if has_v31 and not is_v31:
                raise HTTPException(
                    400,
                    f"Параметры v3.1 (HeaderProtectionKey, ContentPaddingAddition, RandomTrailers, DisableCookies) поддерживаются только при awgVersion 3.1 (запрошена: {awg_ver})",
                )
            try:
                awg_resolved = generate_auto_awg_params(clean_ver, overrides=raw_overrides)
            except AwgValidationError as exc:
                raise HTTPException(400, f"Ошибка параметров AmneziaWG: {exc}") from exc
            awg_params_dict = awg_resolved.as_meta()
        else:
            awg_resolved = generate_auto_awg_params(clean_ver)
            awg_params_dict = awg_resolved.as_meta()

    meta_initial: dict[str, Any] = {"awgVersion": awg_ver, "awgMode": body.awgMode or "auto"} if protocol == "awg" else {}
    if protocol == "awg" and awg_params_dict:
        meta_initial["awgParams"] = awg_params_dict

    with reserve_deploy(config_id):
        with connect() as conn:
            conn.execute("BEGIN IMMEDIATE")
            for existing in _configs_referencing_server(conn, body.serverId):
                if json.loads(existing["meta_json"] or "{}").get("chain") and existing["status"] in ("active", "deploying"):
                    raise HTTPException(409, "Ресурсы сервера зарезервированы неизменяемой цепью")
            from hoplyra.resource_allocation import allocate
            meta_initial.update(allocate(conn, body.serverId, protocol, runner))
            conn.execute(
                """
                INSERT INTO configs (id, server_id, protocol, status, meta_json, created_at)
                VALUES (?, ?, ?, 'deploying', ?, ?)
                """,
                (config_id, body.serverId, protocol, json.dumps(meta_initial), db._now()),
            )
            claim_deploy(conn, config_id)
            cfg_row = conn.execute("SELECT * FROM configs WHERE id = ?", (config_id,)).fetchone()

        start_single_deploy_job(
            config_id,
            server_id=body.serverId,
            protocol=protocol,
            transport=transport,
            xray_bypass=body.xrayBypass,
            awg_version=awg_ver,
            awg_params=awg_params_dict,
            host=row["host"],
            target=target,
            get_server_row=_get_server_row,
            server_target=_server_target,
        )
    return row_to_config(cfg_row)


@app.post("/api/configs/{config_id}/stop")
def stop_config(config_id: str) -> dict[str, Any]:
    cfg, _row = _get_config_and_server(config_id)
    _assert_active_chain_immutable(cfg)
    if cfg["instance_path"] or json.loads(cfg["meta_json"] or "{}").get("chain"):
        stop_remote_config(
            dict(cfg),
            get_server_row=_get_server_row,
            server_target=_server_target,
            purge=False,
        )
    with connect() as conn:
        conn.execute("UPDATE configs SET status='inactive' WHERE id=?", (config_id,))
        updated = conn.execute("SELECT * FROM configs WHERE id = ?", (config_id,)).fetchone()
    return row_to_config(updated)


@app.post("/api/configs/{config_id}/restart")
def restart_config(config_id: str) -> dict[str, Any]:
    cfg, _row = _get_config_and_server(config_id)
    _assert_active_chain_immutable(cfg)
    meta = json.loads(cfg["meta_json"] or "{}")
    if not cfg["instance_path"] and not meta.get("chain"):
        raise HTTPException(400, "No instance path")
    try:
        restart_remote_config(
            dict(cfg),
            get_server_row=_get_server_row,
            server_target=_server_target,
        )
    except Exception as exc:
        raise HTTPException(500, str(exc)) from exc
    with connect() as conn:
        conn.execute("UPDATE configs SET status='active' WHERE id=?", (config_id,))
        updated = conn.execute("SELECT * FROM configs WHERE id = ?", (config_id,)).fetchone()
    return row_to_config(updated)


@app.post("/api/configs/{config_id}/repair-xray-bypass")
def repair_xray_bypass_config(config_id: str) -> dict[str, Any]:
    from hoplyra.xray_bypass import (
        extract_server_reality_secrets,
        extract_server_reality_targets,
        find_reality_vless_inbound,
        patch_reality_inbound,
        public_key_from_private,
        rebuild_bypass_bundle_from_secrets,
    )

    cfg, row = _get_config_and_server(config_id)
    _assert_active_chain_immutable(cfg)
    meta = json.loads(cfg["meta_json"] or "{}")

    if cfg["protocol"] != "xray" or not meta.get("xrayBypass"):
        raise HTTPException(400, "Конфигурация не использует Xray REALITY bypass")
    if not cfg["instance_path"]:
        raise HTTPException(400, "Конфиг ещё не развёрнут")

    runner = RemoteRunner(_server_target(row))
    config_name = "entry-config.json" if meta.get("chain") else "config.json"
    config_path = f"{cfg['instance_path']}/{config_name}"
    code, out, err = runner.run(f"cat {config_path}")
    if code != 0 or not out.strip():
        raise HTTPException(500, err or f"Не удалось прочитать {config_name} на сервере")

    try:
        server_cfg = json.loads(out)
        vless_uuid, private_key, short_id = extract_server_reality_secrets(server_cfg)
        existing_dest, existing_server_names = extract_server_reality_targets(server_cfg)
    except (KeyError, IndexError, json.JSONDecodeError) as exc:
        raise HTTPException(500, f"Некорректный server config: {exc}") from exc

    inbound = find_reality_vless_inbound(server_cfg)
    public_key = meta.get("realityPublicKey") or public_key_from_private(private_key)
    port = int(meta.get("listenPort") or inbound.get("port") or 443)
    remark = f"Chain-{_chain_tag(config_id)}" if meta.get("chain") else None
    meta_server_name = meta.get("realityServerName")
    existing_server_name = (
        meta_server_name
        if isinstance(meta_server_name, str) and existing_server_names and meta_server_name in existing_server_names
        else (existing_server_names[0] if existing_server_names else None)
    )
    new_server, client_text, new_meta = rebuild_bypass_bundle_from_secrets(
        row["host"],
        config_id,
        vless_uuid=vless_uuid,
        private_key=private_key,
        public_key=public_key,
        short_id=short_id,
        port=port,
        name=remark,
        dest=existing_dest,
        server_names=existing_server_names,
        server_name=existing_server_name,
    )

    if meta.get("chain"):
        patch_reality_inbound(inbound)
        updated_config_text = json.dumps(server_cfg, indent=2)
    else:
        existing_clients = inbound.get("settings", {}).get("clients")
        if existing_clients:
            new_inbound = find_reality_vless_inbound(new_server)
            new_inbound.setdefault("settings", {})["clients"] = existing_clients
            patch_reality_inbound(new_inbound)
        updated_config_text = json.dumps(new_server, indent=2)

    if cfg["container_name"]:
        container = cfg["container_name"]
    elif meta.get("chain"):
        primary = f"cv-xentry-{_chain_tag(config_id)}"
        legacy = f"cv-xentry-{config_id[:8]}"
        rc_exists, _, exists_err = runner.run(f"podman container exists {shlex.quote(primary)}", timeout=15)
        if rc_exists == 0:
            container = primary
        elif rc_exists == 1:
            if legacy != primary:
                rc_legacy, _, legacy_err = runner.run(f"podman container exists {shlex.quote(legacy)}", timeout=15)
                if rc_legacy == 0:
                    container = legacy
                elif rc_legacy == 1:
                    raise HTTPException(500, f"Контейнер {primary} (и {legacy}) не найден")
                else:
                    detail = (legacy_err or "").strip() or f"exit {rc_legacy}"
                    raise HTTPException(500, f"Не удалось проверить контейнер {legacy}: {detail}")
            else:
                raise HTTPException(500, f"Контейнер {primary} не найден")
        else:
            detail = (exists_err or "").strip() or f"exit {rc_exists}"
            raise HTTPException(500, f"Не удалось проверить контейнер {primary}: {detail}")
    else:
        container = f"cv-xray-{config_id[:8]}"

    inspect_cmd = f"podman inspect -f '{{{{.State.Status}}}} {{{{.State.StartedAt}}}}' {shlex.quote(container)}"
    try:
        rc_pre, pre_out, pre_err = runner.run(inspect_cmd, timeout=15)
    except Exception as exc:
        raise HTTPException(500, f"Не удалось проверить состояние контейнера {container}: {exc}") from exc
    if rc_pre != 0:
        detail = (pre_err or "").strip() or f"exit {rc_pre}"
        raise HTTPException(500, f"Не удалось проверить состояние контейнера {container}: {detail}")
    pre_parts = pre_out.strip().splitlines()[0].split(None, 1) if pre_out.strip() else []
    if len(pre_parts) < 2 or not pre_parts[1].strip():
        raise HTTPException(500, f"Не удалось получить время запуска контейнера {container}")
    pre_status, pre_started_at = pre_parts[0].lower(), pre_parts[1].strip()

    orig_bytes = out.encode("utf-8")
    new_bytes = updated_config_text.encode("utf-8")
    try:
        runner.upload_text(config_path, updated_config_text)
    except Exception as exc:
        try:
            actual_bytes = RemoteRunner(_server_target(row)).read_bytes(config_path)
        except Exception as verify_exc:
            raise HTTPException(
                500,
                f"Состояние {config_name} на сервере не подтверждено после сбоя загрузки: "
                f"{verify_exc} (ошибка загрузки: {exc})",
            ) from exc
        if actual_bytes == new_bytes:
            log.info("Verified %s already contains updated config after ambiguous upload error: %s", config_path, exc)
        elif actual_bytes == orig_bytes:
            raise HTTPException(
                500,
                f"Не удалось записать {config_name} на сервере (исходный файл не изменён): {exc}",
            ) from exc
        else:
            raise HTTPException(
                500,
                f"Состояние {config_name} на сервере не подтверждено после сбоя загрузки: "
                f"содержимое отличается от исходного и нового (ошибка загрузки: {exc})",
            ) from exc

    def _restore_original_config(reason: str) -> str:
        try:
            runner.upload_text(config_path, out)
            return ""
        except Exception as restore_exc:
            log.warning("Failed restoring %s after %s: %s", config_path, reason, restore_exc)
            try:
                actual_after = RemoteRunner(_server_target(row)).read_bytes(config_path)
            except Exception as verify_exc:
                return f"; состояние {config_name} при откате не подтверждено: {verify_exc}"
            if actual_after == orig_bytes:
                return ""
            return f"; откат {config_name} не подтверждён (исходный файл не восстановлен)"

    restart_ambiguous_exc: Exception | None = None
    restart_ambiguous_reason: str | None = None
    rc = 1
    restart_err = ""
    try:
        rc, _, restart_err = runner.run(f"podman restart {shlex.quote(container)}", timeout=45)
        if rc == -1:
            detail = (restart_err or "").strip()
            restart_ambiguous_reason = f"канал SSH закрылся без кода завершения (rc=-1{f': {detail}' if detail else ''})"
    except Exception as exc:
        restart_ambiguous_exc = exc
        restart_ambiguous_reason = str(exc)

    if restart_ambiguous_reason is not None:
        try:
            rc_post, post_out, post_err = RemoteRunner(_server_target(row)).run(inspect_cmd, timeout=15)
        except Exception as verify_exc:
            raise HTTPException(
                500,
                f"Исход перезапуска контейнера {container} не подтверждён после обрыва связи: "
                f"{verify_exc} (ошибка перезапуска: {restart_ambiguous_reason})",
            ) from (restart_ambiguous_exc or verify_exc)
        if rc_post != 0:
            verify_detail = (post_err or "").strip() or f"exit {rc_post}"
            raise HTTPException(
                500,
                f"Исход перезапуска контейнера {container} не подтверждён после обрыва связи: "
                f"{verify_detail} (ошибка перезапуска: {restart_ambiguous_reason})",
            ) from restart_ambiguous_exc
        post_parts = post_out.strip().splitlines()[0].split(None, 1) if post_out.strip() else []
        if len(post_parts) < 2 or not post_parts[1].strip():
            raise HTTPException(
                500,
                f"Исход перезапуска контейнера {container} не подтверждён: некорректный ответ inspect "
                f"(ошибка перезапуска: {restart_ambiguous_reason})",
            ) from restart_ambiguous_exc
        post_status, post_started_at = post_parts[0].lower(), post_parts[1].strip()
        if post_status == "running" and post_started_at != pre_started_at:
            log.info(
                "Verified container %s restarted (%s -> %s) after ambiguous restart outcome: %s",
                container, pre_started_at, post_started_at, restart_ambiguous_reason,
            )
            rc = 0
        else:
            raise HTTPException(
                500,
                f"Исход перезапуска контейнера {container} не подтверждён "
                f"(статус: {post_status}, время запуска: {post_started_at}, ожидалось изменение с {pre_started_at}; "
                f"ошибка перезапуска: {restart_ambiguous_reason})",
            ) from restart_ambiguous_exc

    if rc != 0:
        restore_note = _restore_original_config("restart error")
        detail = (restart_err or "").strip() or f"exit {rc}"
        raise HTTPException(500, f"Не удалось перезапустить контейнер {container}: {detail}{restore_note}")

    merged_meta = {**meta, **new_meta}
    with connect() as conn:
        conn.execute(
            "UPDATE configs SET client_config=?, meta_json=? WHERE id=?",
            (client_text, json.dumps(merged_meta), config_id),
        )
        updated = conn.execute("SELECT * FROM configs WHERE id = ?", (config_id,)).fetchone()

    return row_to_config(updated)


def _assert_socks_proxy_allowed(cfg: Any) -> dict[str, Any]:
    if cfg["status"] != "active":
        raise HTTPException(400, "SOCKS5 прокси доступен только для активных VPN и цепей")
    if not cfg["instance_path"]:
        raise HTTPException(400, "Конфиг ещё не развёрнут")
    meta = _config_meta(cfg)
    if is_deploy_active(cfg["id"]):
        raise HTTPException(409, "Дождитесь завершения деплоя")
    return meta


@app.post("/api/configs/{config_id}/socks/enable")
def enable_config_socks_proxy(config_id: str) -> dict[str, Any]:
    from hoplyra.socks_proxy import SocksProxyError, enable_socks_proxy

    cfg, row = _get_config_and_server(config_id)
    meta = _assert_socks_proxy_allowed(cfg)
    runner = RemoteRunner(_server_target(row))

    try:
        socks_meta = enable_socks_proxy(
            config_id=config_id,
            instance_path=cfg["instance_path"],
            container_name=cfg["container_name"],
            entry_host=row["host"],
            runner=runner,
            meta=meta,
            protocol=cfg["protocol"],
        )
    except SocksProxyError as exc:
        raise HTTPException(400, str(exc)) from exc
    except Exception as exc:
        log.exception("Enable SOCKS proxy failed config=%s", config_id)
        raise HTTPException(500, str(exc)) from exc

    password_once = socks_meta.pop("_password_once", None)
    merged = {**meta, "socksProxy": socks_meta}
    with connect() as conn:
        conn.execute(
            "UPDATE configs SET meta_json=? WHERE id=?",
            (json.dumps(merged), config_id),
        )
        updated = conn.execute("SELECT * FROM configs WHERE id = ?", (config_id,)).fetchone()
    result = row_to_config(updated)
    if password_once and result.get("socksProxy"):
        result["socksProxy"] = {**result["socksProxy"], "password": password_once}
    return result


@app.post("/api/configs/{config_id}/socks/disable")
def disable_config_socks_proxy(config_id: str) -> dict[str, Any]:
    from hoplyra.socks_proxy import SocksProxyError, disable_socks_proxy

    cfg, row = _get_config_and_server(config_id)
    meta = _assert_socks_proxy_allowed(cfg)
    if not (meta.get("socksProxy") or {}).get("enabled"):
        return row_to_config(cfg)

    runner = RemoteRunner(_server_target(row))
    try:
        disable_socks_proxy(
            config_id=config_id,
            instance_path=cfg["instance_path"],
            container_name=cfg["container_name"],
            runner=runner,
            meta=meta,
            protocol=cfg["protocol"],
        )
    except SocksProxyError as exc:
        raise HTTPException(400, str(exc)) from exc
    except Exception as exc:
        log.exception("Disable SOCKS proxy failed config=%s", config_id)
        raise HTTPException(500, str(exc)) from exc

    merged = {**meta}
    merged.pop("socksProxy", None)
    with connect() as conn:
        conn.execute(
            "UPDATE configs SET meta_json=? WHERE id=?",
            (json.dumps(merged), config_id),
        )
        updated = conn.execute("SELECT * FROM configs WHERE id = ?", (config_id,)).fetchone()
    return row_to_config(updated)


@app.post("/api/configs/{config_id}/repair-amnezia-awg")
def repair_amnezia_awg_config(config_id: str) -> dict[str, Any]:
    cfg, row = _get_config_and_server(config_id)
    meta = json.loads(cfg["meta_json"] or "{}")

    if not config_uses_awg(cfg["protocol"], meta):
        raise HTTPException(400, "Конфигурация не использует AmneziaWG")
    _assert_active_chain_immutable(cfg)
    if meta.get("chain"):
        raise HTTPException(400, "Repair AWG недоступен для цепочек")
    if not cfg["instance_path"] or not cfg["client_config"]:
        raise HTTPException(400, "Конфиг ещё не развёрнут")

    if meta.get("awgMode") == "none" or (meta.get("awgParams") or {}).get("obfuscationMode") == "none":
        raise HTTPException(400, "Default AWG has no obfuscation parameters to repair")
    runner = RemoteRunner(_server_target(row))
    port = int(meta.get("listenPort") or 55424)
    try:
        repaired = repair_awg_for_amnezia(
            runner,
            cfg["instance_path"],
            cfg["client_config"],
            host=row["host"],
            port=port,
            description=f"Hoplyra {row['name']}",
        )
    except Exception as exc:
        raise HTTPException(500, str(exc)) from exc

    meta.update(repaired)
    with connect() as conn:
        conn.execute(
            """
            UPDATE configs SET client_config=?, meta_json=? WHERE id=?
            """,
            (repaired["clientConfig"], json.dumps(meta), config_id),
        )
        updated = conn.execute("SELECT * FROM configs WHERE id = ?", (config_id,)).fetchone()

    return row_to_config(updated)


@app.post("/api/configs/{config_id}/upgrade-awg")
def upgrade_awg_config(config_id: str) -> dict[str, Any]:
    cfg, _row = _get_config_and_server(config_id)
    meta = json.loads(cfg["meta_json"] or "{}")

    if not config_uses_awg(cfg["protocol"], meta):
        raise HTTPException(400, "Конфигурация не использует AmneziaWG")

    is_chain = bool(meta.get("chain"))
    if is_chain:
        raise HTTPException(400, "Upgrade AWG недоступен для цепочек — активные цепи не изменяются")

    if cfg["status"] not in ("active", "inactive"):
        raise HTTPException(400, "Обновление доступно только для развёрнутых конфигов")

    server_ids = awg_server_ids(cfg["protocol"], cfg["server_id"], meta)
    if not server_ids:
        raise HTTPException(400, "Нет серверов с AmneziaWG")

    chain_tag = None
    results: list[dict[str, Any]] = []

    for sid in server_ids:
        srow = _get_server_row(sid)
        target = _server_target(srow)
        ssh_ok, ssh_err = test_ssh_auth(target)
        if not ssh_ok:
            raise HTTPException(400, f"SSH недоступен для {srow['host']}: {ssh_err}")
        runner = RemoteRunner(target)
        try:
            info = upgrade_awg_on_host(
                runner,
                config_id=config_id,
                chain_tag=chain_tag,
                instance_only=True,
            )
        except Exception as exc:
            raise HTTPException(500, f"{srow['host']}: {exc}") from exc
        results.append({"serverId": sid, "host": srow["host"], **info})

    with connect() as conn:
        conn.execute("UPDATE configs SET status='active' WHERE id=?", (config_id,))
        updated = conn.execute("SELECT * FROM configs WHERE id = ?", (config_id,)).fetchone()

    return {"config": row_to_config(updated), "upgrade": results}


@app.post("/api/awg/validate")
def validate_awg_endpoint(payload: dict[str, Any]) -> dict[str, Any]:
    ver = payload.get("awgVersion") or payload.get("awg_version")
    params = payload.get("params") or payload.get("awgParams") or payload
    errors = validate_awg_params(params, awg_version=ver)
    return {"valid": len(errors) == 0, "errors": errors}


@app.get("/api/awg/generate")
def generate_awg_endpoint(version: str = "awg3.1", profile: str = "quic") -> dict[str, Any]:
    clean_ver = str(version).lower().strip()
    try:
        params = generate_auto_awg_params(version=clean_ver, overrides={"profile": profile})
    except AwgValidationError as exc:
        raise HTTPException(400, str(exc)) from exc
    return {
        "awgVersion": clean_ver,
        "profile": profile,
        "params": params.as_meta(),
        "confLines": params.conf_lines(),
    }


def _cleanup_remote_config_async(cfg: dict[str, Any], *, strict: bool) -> None:
    config_id = cfg["id"]

    def _worker() -> None:
        try:
            stop_remote_config(
                cfg,
                get_server_row=_get_server_row,
                server_target=_server_target,
                purge=True,
                strict=strict,
            )
            log.info("Remote cleanup done config=%s", config_id)
        except Exception as exc:
            log.warning("Remote cleanup failed config=%s: %s", config_id, exc)

    threading.Thread(
        target=_worker,
        daemon=True,
        name=f"hoplyra-delete-{config_id[:8]}",
    ).start()


@app.delete("/api/configs/{config_id}")
def delete_config(config_id: str) -> dict[str, bool]:
    from hoplyra.deploy_cancel import request_deploy_cancel
    from hoplyra.deploy_jobs import is_deploy_active, wait_deploy_inactive

    log.info("Delete config requested: %s", config_id)

    if is_deploy_active(config_id):
        request_deploy_cancel(config_id)
        if not wait_deploy_inactive(config_id, timeout=15.0):
            log.warning("Delete config %s: deploy did not stop within timeout, forcing cancellation in deploy_log", config_id)
            deploy_log.publish(config_id, "Deployment cancelled and forced stopped by deletion", level="warn", stage="cancelled")
            deploy_log.mark_finished(config_id, False)

    with connect() as conn:
        cfg = conn.execute("SELECT * FROM configs WHERE id = ?", (config_id,)).fetchone()
        if not cfg:
            log.info("Delete config %s: already absent from DB", config_id)
            return {"ok": True}
        cfg_dict = dict(cfg)
        strict_teardown = cfg_dict.get("status") == "active"
        conn.execute("DELETE FROM config_peers WHERE config_id = ?", (config_id,))
        conn.execute("DELETE FROM configs WHERE id = ?", (config_id,))

    _cleanup_remote_config_async(cfg_dict, strict=strict_teardown)
    log.info("Delete config %s removed from DB (async cleanup started)", config_id)
    return {"ok": True}


def _get_config_and_server(config_id: str) -> tuple[Any, Any]:
    with connect() as conn:
        cfg = conn.execute("SELECT * FROM configs WHERE id = ?", (config_id,)).fetchone()
        if not cfg:
            raise HTTPException(404, "Config not found")
        row = conn.execute("SELECT * FROM servers WHERE id = ?", (cfg["server_id"],)).fetchone()
    if not row:
        raise HTTPException(404, "Server not found")
    return cfg, row


class PeerCreateRequest(BaseModel):
    name: str = Field(min_length=1, max_length=64)


def _require_deploy_log_config(config_id: str) -> None:
    if deploy_log.exists(config_id):
        return
    with connect() as conn:
        row = conn.execute(
            "SELECT id FROM configs WHERE id=? UNION SELECT id FROM realms_tunnels WHERE id=? UNION SELECT id FROM realms_brokers WHERE id=? UNION SELECT id FROM standalone_proxies WHERE id=?",
            (config_id, config_id, config_id, config_id),
        ).fetchone()
        if not row:
            raise HTTPException(404, "Config not found")


@app.get("/api/configs/{config_id}/deploy-log")
def get_deploy_log(config_id: str, since: int = 0) -> dict[str, Any]:
    _require_deploy_log_config(config_id)
    return deploy_log.read(config_id, since)


@app.get("/api/configs/{config_id}/deploy-log/stream")
async def stream_deploy_log(config_id: str, request: Request, since: int = 0) -> StreamingResponse:
    await asyncio.to_thread(_require_deploy_log_config, config_id)

    async def generate():
        cursor = max(0, since)
        while not await request.is_disconnected():
            await asyncio.to_thread(deploy_log.wait_for_events, config_id, cursor, 15.0)
            payload = deploy_log.read(config_id, cursor)
            events, state = payload["events"], payload["status"]
            if events:
                cursor = events[-1]["seq"]
                yield "data: " + json.dumps({"events": events, "status": state}) + "\n\n"
            if state["finished"] and cursor >= state["seq"]:
                yield "event: end\ndata: " + json.dumps({"status": state}) + "\n\n"
                return
            if not events:
                yield ": ping\n\n"

    return StreamingResponse(generate(), media_type="text/event-stream",
                             headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"})


@app.get("/api/configs/{config_id}/peers")
def get_config_peers(config_id: str, mode: str | None = None) -> list[dict[str, Any]]:
    from hoplyra.peers import list_peers

    cfg_row, srv_row = _get_config_and_server(config_id)
    cfg = dict(cfg_row)
    runner = None
    if cfg.get("status") == "active":
        try:
            target = _server_target(srv_row)
            runner = RemoteRunner(target)
        except Exception:
            pass

    peers = list_peers(config_id, runner=runner)
    if mode == "bypass-ru" and cfg["protocol"] in ("awg", "wg"):
        import ipaddress
        import re
        from hoplyra.peers import _build_peer_amnezia_uri

        allowed_ips = get_bypass_ru_allowed_ips(DATA_DIR)
        for p in peers:
            if p.get("clientConfig"):
                conf_text = p["clientConfig"]
                m = re.search(r"^AllowedIPs\s*=\s*(.*)$", conf_text, re.MULTILINE)
                v6_entries = []
                if m:
                    for entry in [e.strip() for e in m.group(1).split(",") if e.strip()]:
                        try:
                            if ipaddress.ip_network(entry, strict=False).version == 6:
                                v6_entries.append(entry)
                        except ValueError:
                            if ":" in entry:
                                v6_entries.append(entry)
                combined_allowed = f"AllowedIPs = {allowed_ips}" + (f", {', '.join(v6_entries)}" if v6_entries else "")
                p["clientConfig"] = re.sub(
                    r"^AllowedIPs\s*=.*$",
                    combined_allowed,
                    conf_text,
                    flags=re.MULTILINE,
                )
                if cfg["protocol"] == "awg":
                    p["amneziaVpnUri"] = _build_peer_amnezia_uri(dict(cfg), p["name"], p["clientConfig"])
    return peers


@app.post("/api/configs/{config_id}/peers")
def add_config_peer(config_id: str, body: PeerCreateRequest) -> dict[str, Any]:
    from hoplyra.peers import create_peer

    _, srv_row = _get_config_and_server(config_id)
    target = _server_target(srv_row)
    try:
        runner = RemoteRunner(target)
        return create_peer(config_id, body.name, runner)
    except ValueError as exc:
        raise HTTPException(400, str(exc)) from exc
    except RuntimeError as exc:
        raise HTTPException(409, str(exc)) from exc


@app.delete("/api/configs/{config_id}/peers/{peer_id}")
def delete_config_peer(config_id: str, peer_id: str) -> dict[str, str]:
    from hoplyra.peers import revoke_peer

    _, srv_row = _get_config_and_server(config_id)
    target = _server_target(srv_row)
    try:
        runner = RemoteRunner(target)
        revoke_peer(config_id, peer_id, runner)
        return {"status": "revoked"}
    except ValueError as exc:
        raise HTTPException(404, str(exc)) from exc
    except RuntimeError as exc:
        raise HTTPException(502, str(exc)) from exc


@app.get("/api/configs/{config_id}/live")
def config_live(config_id: str) -> dict[str, str]:
    try:
        return refresh_config(config_id, _get_server_row, _server_target)
    except LookupError:
        raise HTTPException(404, "Config not found")
    except ValueError:
        raise HTTPException(409, "Health checks require an active config")


@app.get("/api/configs/{config_id}/client-config")
def get_client_config(config_id: str, mode: str | None = None) -> dict[str, str]:
    cfg, row = _get_config_and_server(config_id)
    client_config = cfg["client_config"]

    if cfg["protocol"] == "openvpn" and client_config and "PKI ещё" in client_config:
        meta = json.loads(cfg["meta_json"] or "{}")
        deployer = get_deployer_for_config("openvpn", meta)
        if isinstance(deployer, OpenVPNDeployer):
            runner = RemoteRunner(_server_target(row))
            refreshed = deployer._build_client_ovpn(runner, cfg["instance_path"], row["host"])
            if refreshed and "PKI ещё" not in refreshed:
                with connect() as conn:
                    conn.execute("UPDATE configs SET client_config=? WHERE id=?", (refreshed, config_id))
                client_config = refreshed

    if not client_config:
        raise HTTPException(404, "Client config not ready yet")

    amnezia_uri: str | None = None
    if mode == "bypass-ru" and cfg["protocol"] in ("awg", "wg"):
        import ipaddress
        import re
        from hoplyra.peers import _build_peer_amnezia_uri

        allowed_ips = get_bypass_ru_allowed_ips(DATA_DIR)
        m = re.search(r"^AllowedIPs\s*=\s*(.*)$", client_config, re.MULTILINE)
        v6_entries = []
        if m:
            for entry in [e.strip() for e in m.group(1).split(",") if e.strip()]:
                try:
                    if ipaddress.ip_network(entry, strict=False).version == 6:
                        v6_entries.append(entry)
                except ValueError:
                    if ":" in entry:
                        v6_entries.append(entry)
        combined_allowed = f"AllowedIPs = {allowed_ips}" + (f", {', '.join(v6_entries)}" if v6_entries else "")
        client_config = re.sub(
            r"^AllowedIPs\s*=.*$",
            combined_allowed,
            client_config,
            flags=re.MULTILINE,
        )
        if cfg["protocol"] == "awg":
            amnezia_uri = _build_peer_amnezia_uri(dict(cfg), f"Hoplyra-{config_id[:8]}", client_config)

    res: dict[str, Any] = {"protocol": cfg["protocol"], "config": client_config}
    if amnezia_uri:
        res["amneziaVpnUri"] = amnezia_uri
    return res


# ---------------------------------------------------------------------------
# Hysteria Realms (P2P NAT Traversal / Rendezvous & Tunnels)
# ---------------------------------------------------------------------------

class DeployRealmBrokerRequest(BaseModel):
    id: uuid.UUID | None = None
    serverId: str
    listenPort: int = 8443
    token: str | None = None
    domainOrIp: str | None = None
    asyncDeploy: bool = False


class DeployRealmTunnelRequest(BaseModel):
    id: uuid.UUID | None = None
    serverId: str
    name: str
    brokerType: Literal["public", "self_hosted", "custom"] = "public"
    customBrokerUrl: str | None = None
    realmName: str | None = None
    authPassword: str | None = None
    asyncDeploy: bool = False


@app.get("/api/realms/status")
def get_realms_status() -> dict[str, Any]:
    from hoplyra.realms import get_active_broker, list_brokers, list_tunnels
    return {
        "activeBroker": get_active_broker(),
        "brokers": list_brokers(),
        "tunnels": list_tunnels(),
    }


@app.get("/api/realms/brokers")
def get_realm_brokers() -> list[dict[str, Any]]:
    from hoplyra.realms import list_brokers
    return list_brokers()


@app.get("/api/realms/brokers/active")
def get_active_realm_broker() -> dict[str, Any] | None:
    from hoplyra.realms import get_active_broker
    return get_active_broker()


@app.post("/api/realms/brokers")
def create_realm_broker(req: DeployRealmBrokerRequest) -> dict[str, Any]:
    from hoplyra.realms import deploy_realm_broker
    row = _get_server_row(req.serverId)
    runner = RemoteRunner(_server_target(row))
    try:
        return deploy_realm_broker(
            runner=runner,
            server=row_to_server(row),
            listen_port=req.listenPort,
            token=req.token,
            domain_or_ip=req.domainOrIp,
            broker_id=str(req.id) if req.id else None,
            async_deploy=req.asyncDeploy,
        )
    except Exception as exc:
        log.exception("Failed to deploy realm broker: %s", exc)
        raise HTTPException(500, f"Failed to deploy realm broker: {exc}")


@app.post("/api/realms/brokers/{broker_id}/stop")
def stop_broker(broker_id: str) -> dict[str, Any]:
    from hoplyra.realms import get_broker_by_id, stop_realm_broker
    broker = get_broker_by_id(broker_id)
    if not broker:
        raise HTTPException(404, "Broker not found")
    row = _get_server_row(broker["serverId"])
    runner = RemoteRunner(_server_target(row))
    stop_realm_broker(broker_id, runner)
    return {"status": "ok"}


@app.post("/api/realms/brokers/{broker_id}/start")
def start_broker(broker_id: str) -> dict[str, Any]:
    from hoplyra.realms import get_broker_by_id, start_realm_broker
    broker = get_broker_by_id(broker_id)
    if not broker:
        raise HTTPException(404, "Broker not found")
    row = _get_server_row(broker["serverId"])
    runner = RemoteRunner(_server_target(row))
    start_realm_broker(broker_id, runner)
    return {"status": "ok"}


@app.delete("/api/realms/brokers/{broker_id}")
def delete_broker(broker_id: str) -> dict[str, Any]:
    from hoplyra.realms import delete_realm_broker, get_broker_by_id
    broker = get_broker_by_id(broker_id)
    if not broker:
        raise HTTPException(404, "Broker not found")
    row = _get_server_row(broker["serverId"])
    runner = RemoteRunner(_server_target(row))
    try:
        delete_realm_broker(broker_id, runner)
        return {"status": "ok"}
    except Exception as exc:
        log.exception("Failed to delete broker: %s", exc)
        raise HTTPException(500, f"Failed to delete broker: {exc}")


@app.get("/api/realms/tunnels")
def get_realm_tunnels() -> list[dict[str, Any]]:
    from hoplyra.realms import list_tunnels
    return list_tunnels()


@app.get("/api/realms/tunnels/{tunnel_id}")
def get_realm_tunnel(tunnel_id: str) -> dict[str, Any]:
    from hoplyra.realms import get_tunnel_by_id
    tunnel = get_tunnel_by_id(tunnel_id)
    if not tunnel:
        raise HTTPException(404, "Tunnel not found")
    return tunnel


@app.post("/api/realms/tunnels")
def create_realm_tunnel(req: DeployRealmTunnelRequest) -> dict[str, Any]:
    from hoplyra.realms import deploy_realm_tunnel
    row = _get_server_row(req.serverId)
    runner = RemoteRunner(_server_target(row))
    try:
        return deploy_realm_tunnel(
            runner=runner,
            server=row_to_server(row),
            name=req.name,
            broker_type=req.brokerType,
            custom_broker_url=req.customBrokerUrl,
            realm_name=req.realmName,
            auth_password=req.authPassword,
            tunnel_id=str(req.id) if req.id else None,
            async_deploy=req.asyncDeploy,
        )
    except Exception as exc:
        log.exception("Failed to deploy realm tunnel: %s", exc)
        raise HTTPException(500, f"Failed to deploy realm tunnel: {exc}")


@app.post("/api/realms/tunnels/{tunnel_id}/stop")
def stop_tunnel(tunnel_id: str) -> dict[str, Any]:
    from hoplyra.realms import get_tunnel_by_id, stop_realm_tunnel
    tunnel = get_tunnel_by_id(tunnel_id)
    if not tunnel:
        raise HTTPException(404, "Tunnel not found")
    row = _get_server_row(tunnel["serverId"])
    runner = RemoteRunner(_server_target(row))
    stop_realm_tunnel(tunnel_id, runner)
    return {"status": "ok"}


@app.post("/api/realms/tunnels/{tunnel_id}/start")
def start_tunnel(tunnel_id: str) -> dict[str, Any]:
    from hoplyra.realms import get_tunnel_by_id, start_realm_tunnel
    tunnel = get_tunnel_by_id(tunnel_id)
    if not tunnel:
        raise HTTPException(404, "Tunnel not found")
    row = _get_server_row(tunnel["serverId"])
    runner = RemoteRunner(_server_target(row))
    start_realm_tunnel(tunnel_id, runner)
    return {"status": "ok"}


@app.delete("/api/realms/tunnels/{tunnel_id}")
def delete_tunnel(tunnel_id: str) -> dict[str, Any]:
    from hoplyra.realms import delete_realm_tunnel, get_tunnel_by_id
    tunnel = get_tunnel_by_id(tunnel_id)
    if not tunnel:
        raise HTTPException(404, "Tunnel not found")
    row = _get_server_row(tunnel["serverId"])
    runner = RemoteRunner(_server_target(row))
    try:
        delete_realm_tunnel(tunnel_id, runner)
        return {"status": "ok"}
    except Exception as exc:
        log.exception("Failed to delete tunnel: %s", exc)
        raise HTTPException(500, f"Failed to delete tunnel: {exc}")


@app.get("/api/realms/tunnels/{tunnel_id}/config")
def get_tunnel_config(tunnel_id: str) -> dict[str, Any]:
    from hoplyra.realms import build_tunnel_client_material, get_tunnel_by_id
    tunnel = get_tunnel_by_id(tunnel_id)
    if not tunnel:
        raise HTTPException(404, "Tunnel not found")
    materials = build_tunnel_client_material(
        broker_url=tunnel["brokerUrl"],
        realm_name=tunnel["realmName"],
        auth_password=tunnel["authPassword"],
        pin_sha256=tunnel["pinSha256"],
        tunnel_name=tunnel["name"],
    )
    return materials


@app.get("/api/realms/tunnels/{tunnel_id}/logs")
def get_realm_tunnel_logs(tunnel_id: str, tail: int = 150) -> dict[str, str]:
    from hoplyra.realms import get_tunnel_by_id, get_tunnel_logs
    tunnel = get_tunnel_by_id(tunnel_id)
    if not tunnel:
        raise HTTPException(404, "Tunnel not found")
    row = _get_server_row(tunnel["serverId"])
    runner = RemoteRunner(_server_target(row))
    logs = get_tunnel_logs(tunnel_id, runner, tail=tail)
    return {"logs": logs}


@app.get("/api/realms/brokers/{broker_id}/logs")
def get_realm_broker_logs(broker_id: str, tail: int = 150) -> dict[str, str]:
    from hoplyra.realms import get_broker_by_id, get_broker_logs
    broker = get_broker_by_id(broker_id)
    if not broker:
        raise HTTPException(404, "Broker not found")
    row = _get_server_row(broker["serverId"])
    runner = RemoteRunner(_server_target(row))
    logs = get_broker_logs(broker_id, runner, tail=tail)
    return {"logs": logs}


def _frontend_dist() -> Path | None:
    env_ui = os.environ.get("HOPLYRA_UI_DIST", "").strip()
    if env_ui:
        candidate = Path(env_ui)
        if candidate.is_dir():
            return candidate

    if getattr(sys, "frozen", False):
        bundle_root = Path(getattr(sys, "_MEIPASS", Path(sys.executable).resolve().parent))
        for candidate in (
            bundle_root / "hoplyra" / "static",
            bundle_root / "ui" / "dist",
            bundle_root / "frontend" / "dist",
        ):
            if candidate.is_dir():
                return candidate

    base = Path(__file__).resolve().parent
    for candidate in (
        base / "static",
        base.parent / "frontend" / "dist",
        base.parent / "ui" / "dist",
    ):
        if candidate.is_dir():
            return candidate
    return None


def _mount_frontend(app: FastAPI) -> None:
    dist = _frontend_dist()
    if dist is None:
        return

    assets = dist / "assets"
    if assets.is_dir():
        app.mount("/assets", StaticFiles(directory=assets), name="frontend-assets")

    @app.get("/{spa_path:path}", include_in_schema=False)
    @app.head("/{spa_path:path}", include_in_schema=False)
    def spa_fallback(spa_path: str) -> FileResponse:
        if spa_path.startswith("api"):
            raise HTTPException(404)
        dist_root = dist.resolve()
        candidate = (dist_root / spa_path).resolve()
        if not candidate.is_relative_to(dist_root):
            raise HTTPException(404)
        if spa_path and candidate.is_file():
            headers = {}
            if candidate.suffix == ".html":
                headers = {
                    "Cache-Control": "no-store, no-cache, must-revalidate, max-age=0",
                    "Pragma": "no-cache",
                    "Expires": "0",
                }
            return FileResponse(candidate, headers=headers)
        return FileResponse(
            dist / "index.html",
            headers={
                "Cache-Control": "no-store, no-cache, must-revalidate, max-age=0",
                "Pragma": "no-cache",
                "Expires": "0",
            },
        )


# ---------------------------------------------------------------------------
# Standalone Proxies (SOCKS5, HTTPS, MTProto, Shadowsocks)
# ---------------------------------------------------------------------------

@app.get("/api/standalone-proxies")
def get_standalone_proxies() -> list[dict[str, Any]]:
    from hoplyra.standalone_proxies import list_standalone_proxies

    return list_standalone_proxies()


@app.get("/api/standalone-proxies/{proxy_id}")
def get_standalone_proxy(proxy_id: str) -> dict[str, Any]:
    from hoplyra.standalone_proxies import get_standalone_proxy_by_id

    try:
        return get_standalone_proxy_by_id(proxy_id)
    except LookupError as exc:
        raise HTTPException(404, str(exc)) from exc


@app.post("/api/standalone-proxies")
def create_standalone_proxy(payload: dict[str, Any]) -> dict[str, Any]:
    from hoplyra.standalone_proxies import StandaloneProxyError, deploy_standalone_proxy

    server_id = payload.get("serverId")
    proxy_type = payload.get("proxyType")
    if not server_id or not proxy_type:
        raise HTTPException(400, "serverId and proxyType are required")

    try:
        return deploy_standalone_proxy(
            server_id=server_id,
            proxy_type=proxy_type,
            name=payload.get("name"),
            listen_port=payload.get("listenPort"),
            username=payload.get("username"),
            password=payload.get("password"),
            secret=payload.get("secret"),
            sni=payload.get("sni"),
            cipher=payload.get("cipher"),
            async_deploy=bool(payload.get("asyncDeploy", False)),
            get_server_row=_get_server_row,
            server_target=_server_target,
        )
    except HTTPException:
        raise
    except StandaloneProxyError as exc:
        raise HTTPException(400, str(exc)) from exc
    except Exception as exc:
        log.exception("Failed to deploy standalone proxy")
        raise HTTPException(500, str(exc)) from exc


@app.post("/api/standalone-proxies/{proxy_id}/stop")
def stop_proxy_endpoint(proxy_id: str) -> dict[str, Any]:
    from hoplyra.standalone_proxies import StandaloneProxyConflictError, StandaloneProxyError, stop_standalone_proxy

    try:
        return stop_standalone_proxy(proxy_id, get_server_row=_get_server_row, server_target=_server_target)
    except HTTPException:
        raise
    except LookupError as exc:
        raise HTTPException(404, str(exc)) from exc
    except StandaloneProxyConflictError as exc:
        raise HTTPException(409, str(exc)) from exc
    except StandaloneProxyError as exc:
        raise HTTPException(400, str(exc)) from exc
    except Exception as exc:
        log.exception("Failed to stop proxy %s", proxy_id)
        raise HTTPException(500, str(exc)) from exc


@app.post("/api/standalone-proxies/{proxy_id}/start")
def start_proxy_endpoint(proxy_id: str) -> dict[str, Any]:
    from hoplyra.standalone_proxies import StandaloneProxyConflictError, StandaloneProxyError, start_standalone_proxy

    try:
        return start_standalone_proxy(proxy_id, get_server_row=_get_server_row, server_target=_server_target)
    except HTTPException:
        raise
    except LookupError as exc:
        raise HTTPException(404, str(exc)) from exc
    except StandaloneProxyConflictError as exc:
        raise HTTPException(409, str(exc)) from exc
    except StandaloneProxyError as exc:
        raise HTTPException(400, str(exc)) from exc
    except Exception as exc:
        log.exception("Failed to start proxy %s", proxy_id)
        raise HTTPException(500, str(exc)) from exc


@app.delete("/api/standalone-proxies/{proxy_id}")
def delete_proxy_endpoint(proxy_id: str) -> dict[str, Any]:
    from hoplyra.standalone_proxies import StandaloneProxyConflictError, StandaloneProxyError, delete_standalone_proxy

    try:
        return delete_standalone_proxy(proxy_id, get_server_row=_get_server_row, server_target=_server_target)
    except HTTPException:
        raise
    except LookupError as exc:
        raise HTTPException(404, str(exc)) from exc
    except StandaloneProxyConflictError as exc:
        raise HTTPException(409, str(exc)) from exc
    except StandaloneProxyError as exc:
        raise HTTPException(400, str(exc)) from exc
    except Exception as exc:
        log.exception("Failed to delete proxy %s", proxy_id)
        raise HTTPException(500, str(exc)) from exc


_mount_frontend(app)


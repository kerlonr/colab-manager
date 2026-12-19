from __future__ import annotations

from contextlib import asynccontextmanager

from fastapi import FastAPI
from fastapi.staticfiles import StaticFiles

from app import __version__
from app.api.routes import api_router, public_router
from app.api.ws import ws_router
from app.core.auth import LoginRateLimiter
from app.core.config import PresetsStore, Settings
from app.infra.colab_client import CliColabClient, ColabClient
from app.infra.health import HttpOllamaHealthChecker, OllamaHealthChecker
from app.infra.runner import CommandRunner, SubprocessCommandRunner
from app.infra.sqlite_repo import SQLiteRepository
from app.services.session_manager import ColabManagerService


def create_app(
    *,
    settings: Settings | None = None,
    colab_client: ColabClient | None = None,
    runner: CommandRunner | None = None,
    health_checker: OllamaHealthChecker | None = None,
    repo: SQLiteRepository | None = None,
    presets_store: PresetsStore | None = None,
    start_monitor: bool = True,
) -> FastAPI:
    """Application factory wiring configuration, infrastructure, and routes."""
    cfg = settings or Settings.from_env()
    eff_runner = runner or SubprocessCommandRunner()
    eff_client = colab_client or CliColabClient(
        eff_runner,
        colab_bin=cfg.colab_bin,
        control_socket_dir=cfg.control_socket_dir,
        auth_mode=cfg.colab_auth_mode,
    )
    eff_health = health_checker or HttpOllamaHealthChecker()
    eff_repo = repo or SQLiteRepository(cfg.db_path)
    eff_store = presets_store or PresetsStore(cfg.presets_path)

    service = ColabManagerService(
        settings=cfg,
        presets_store=eff_store,
        colab_client=eff_client,
        runner=eff_runner,
        health_checker=eff_health,
        repo=eff_repo,
    )

    @asynccontextmanager
    async def lifespan(_app: FastAPI):
        eff_repo.init_db()
        await service.reconcile_on_startup()
        if start_monitor:
            await service.start_background_monitor()
        yield
        await service.shutdown()

    application = FastAPI(
        title="Colab Manager",
        version=__version__,
        lifespan=lifespan,
    )
    application.state.settings = cfg
    application.state.presets_store = eff_store
    application.state.repo = eff_repo
    application.state.service = service
    application.state.login_rate_limiter = LoginRateLimiter()

    application.include_router(public_router)
    application.include_router(api_router)
    application.include_router(ws_router)
    application.mount(
        "/static",
        StaticFiles(directory=str(cfg.static_dir), check_dir=False),
        name="static",
    )
    return application


app = create_app()

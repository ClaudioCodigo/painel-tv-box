"""Painel TV Box — entrypoint FastAPI."""

from contextlib import asynccontextmanager
from pathlib import Path
import re

from fastapi import FastAPI, WebSocket, WebSocketDisconnect, HTTPException, Depends, Request
from fastapi.staticfiles import StaticFiles
from fastapi.responses import FileResponse

from app.core.config import ConfigurationManager
from app.core.auth import require_auth, require_auth_ws

from app.api.devices import router as devices_router
from app.api.system import router as system_router
from app.api.wizard import router as wizard_router
from app.api.mediamtx import router as mediamtx_router
from app.api.logs import router as logs_router
from app.api.backup import router as backup_router
from app.api.update import router as update_router
from app.api.groups import router as groups_router
from app.api.scrcpy import router as scrcpy_router
from app.api.client_bundle import router as client_bundle_router
from app.api.auth import router as auth_router
from app.api.heartbeat import router as heartbeat_router
from app.api.signage import router as signage_router
from app.api.host_stream import router as host_stream_router


@asynccontextmanager
async def lifespan(app: FastAPI):
    from app.core.lifecycle import startup, shutdown

    await startup(app)
    yield
    await shutdown(app)


app = FastAPI(
    title="Painel TV Box",
    description="Gerenciamento e monitoramento de TV Boxes Android",
    version="0.1.0",
    lifespan=lifespan,
    docs_url=None,
    redoc_url=None,
    openapi_url=None,
)

# Config singleton (carregado no startup)
config: ConfigurationManager = None  # type: ignore[assignment]

PROJECT_ROOT = Path(__file__).resolve().parent.parent
STATIC_DIR = PROJECT_ROOT / "static"
TEMPLATES_DIR = PROJECT_ROOT / "templates"

# Registra routers (todos exigem autenticação, exceto /api/auth, /api/heartbeat,
# /signage e os caminhos públicos tratados dentro de require_auth)
app.include_router(auth_router)
app.include_router(heartbeat_router)  # chave dedicada própria — NÃO usa o token do painel
app.include_router(signage_router)    # página wrapper e websocket de signage acessados pelos TV Boxes
app.include_router(devices_router, dependencies=[Depends(require_auth)])
app.include_router(system_router, dependencies=[Depends(require_auth)])
app.include_router(wizard_router, dependencies=[Depends(require_auth)])
app.include_router(mediamtx_router, dependencies=[Depends(require_auth)])
app.include_router(logs_router, dependencies=[Depends(require_auth)])
app.include_router(backup_router, dependencies=[Depends(require_auth)])
app.include_router(update_router, dependencies=[Depends(require_auth)])
app.include_router(groups_router, dependencies=[Depends(require_auth)])
app.include_router(scrcpy_router, dependencies=[Depends(require_auth)])
app.include_router(client_bundle_router, dependencies=[Depends(require_auth)])
app.include_router(host_stream_router, dependencies=[Depends(require_auth)])


# --- API health check ---


@app.get("/api/system/health")
async def system_health():
    return {
        "status": "ok",
        "version": "0.1.0",
        "wizard_completed": config.wizard_completed if config else False,
    }


@app.get("/api/system/metrics", dependencies=[Depends(require_auth)])
async def system_metrics():
    from app.utils.system import get_metrics

    m = get_metrics()

    # Amostra histórico se disponível
    import app.main as main_module
    hist = getattr(main_module.app.state, "metrics_history", None)
    if hist:
        hist.sample()

    return m


@app.get("/api/system/metrics/history", dependencies=[Depends(require_auth)])
async def system_metrics_history(last_n: int = 30):
    """Retorna histórico de métricas para sparklines."""
    import app.main as main_module
    hist = getattr(main_module.app.state, "metrics_history", None)
    if not hist:
        return {"cpu": [], "ram": [], "disk": [], "count": 0}
    return hist.get_history(last_n=max(2, min(last_n, 60)))


# --- WebSocket ---


@app.websocket("/ws")
async def websocket_endpoint(ws: WebSocket):
    if not await require_auth_ws(ws):
        await ws.close(code=4401, reason="Não autenticado")
        return

    from app.main import app as current_app

    hub = current_app.state.ws_hub
    await hub.connect(ws)
    try:
        while True:
            data = await ws.receive_json()
            # Futuro: processar subscriptions, comandos, etc.
            await ws.send_json({"type": "ack", "echo": data})
    except WebSocketDisconnect:
        await hub.disconnect(ws)
    except Exception:
        await hub.disconnect(ws)


@app.websocket("/ws/shell/{device_id}")
async def websocket_shell(ws: WebSocket, device_id: str):
    """Shell remoto via WebSocket — output em tempo real."""
    from app.managers.adb import ADBManager
    import asyncio

    if not await require_auth_ws(ws):
        await ws.close(code=4401, reason="Não autenticado")
        return

    await ws.accept()
    device = config.get_device(device_id) if config else None
    if not device:
        await ws.send_json({"type": "error", "message": "Dispositivo não encontrado"})
        await ws.close()
        return

    adb = ADBManager()
    await ws.send_json({"type": "connected", "device_id": device_id, "ip": device.ip})

    try:
        while True:
            data = await ws.receive_json()
            command = data.get("command", "").strip()
            if not command:
                continue

            # Echo do comando
            await ws.send_json({"type": "stdin", "data": f"$ {command}"})

            # Executa ADB shell com streaming de output
            target = f"{device.ip}:{device.adb_port}"
            await adb.connect(device.ip, device.adb_port)
            import os
            proc = await asyncio.create_subprocess_exec(
                adb.binary, "-s", target, "shell", command,
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.PIPE,
                env={**os.environ, "ADB_SERVER_PORT": str(adb.server_port)},
            )

            # Stream stdout em tempo real
            output_lines = []
            while True:
                line = await proc.stdout.readline()
                if not line:
                    break
                decoded = line.decode(errors="replace").rstrip("\n\r")
                output_lines.append(decoded)
                await ws.send_json({"type": "stdout", "data": decoded})

            stderr = await proc.stderr.read()
            await proc.wait()

            # Finaliza
            await ws.send_json({
                "type": "exit",
                "code": proc.returncode,
                "stderr": stderr.decode(errors="replace")[:500] if stderr else "",
            })

    except WebSocketDisconnect:
        pass
    except Exception as e:
        try:
            await ws.send_json({"type": "error", "message": str(e)[:300]})
        except Exception:
            pass


# --- Serve static files (com cache 1h) ---

app.mount("/static", StaticFiles(directory=str(STATIC_DIR), html=False), name="static")


@app.middleware("http")
async def deduplicate_api_prefix_middleware(request: Request, call_next):
    # Trata requisições com prefixo /api duplicado (ex.: /api/api/scrcpy/...)
    path = request.scope.get("path", "")
    if path.startswith("/api/api/"):
        request.scope["path"] = re.sub(r"^/api(/api)+/", "/api/", path)
    return await call_next(request)


@app.middleware("http")
async def static_cache_middleware(request, call_next):
    response = await call_next(request)
    if request.url.path.startswith("/static/"):
        # CSS e imagens: cache 1h. JS: sem cache (dev)
        if request.url.path.endswith(".js"):
            response.headers["Cache-Control"] = "no-cache, no-store, must-revalidate"
        else:
            response.headers["Cache-Control"] = "public, max-age=3600"
    return response


SECURITY_HEADERS = {
    # 'unsafe-inline' em script/style é necessário pelos handlers onclick
    # inline existentes; a proteção real contra XSS vem do escape de dados.
    "Content-Security-Policy": (
        "default-src 'self'; "
        "script-src 'self' 'unsafe-inline'; "
        "style-src 'self' 'unsafe-inline'; "
        # blob: — screenshots/miniaturas são baixados com o token (fetch) e
        # exibidos via URL.createObjectURL; sem isso o navegador bloqueia as <img>.
        "img-src 'self' data: blob:; "
        "connect-src 'self' ws: wss:; "
        "font-src 'self'; "
        "object-src 'none'; "
        "base-uri 'self'; "
        "frame-ancestors 'none'"
    ),
    "X-Frame-Options": "DENY",
    "X-Content-Type-Options": "nosniff",
    "Referrer-Policy": "no-referrer",
}


@app.middleware("http")
async def security_headers_middleware(request, call_next):
    response = await call_next(request)
    for header, value in SECURITY_HEADERS.items():
        response.headers.setdefault(header, value)
    return response


# --- Catch-all: serve o SPA (todas as rotas caem no base.html) ---


@app.get("/{full_path:path}")
async def serve_spa(full_path: str):
    # Rotas /api/* inexistentes retornam 404 (não o HTML da SPA)
    if full_path.startswith("api/"):
        raise HTTPException(status_code=404, detail="Not found")

    # Anti path traversal: só serve arquivos que resolvem dentro de templates/
    try:
        path = (TEMPLATES_DIR / full_path).resolve()
        if not path.is_relative_to(TEMPLATES_DIR.resolve()):
            raise HTTPException(status_code=404, detail="Not found")
    except HTTPException:
        raise
    except Exception:
        raise HTTPException(status_code=404, detail="Not found")

    if path.is_file():
        return FileResponse(path)
    return FileResponse(TEMPLATES_DIR / "base.html")

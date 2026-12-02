"""KioskAppsInstaller — pacote OPCIONAL: navegador Cromite + launcher leve.

Substitui o par "launcher de fábrica + Chrome" dos TV Boxes por:
  - Cromite (fork do Chromium, GPL): travou menos com o YouTube do painel de
    chamada que o Chrome nos testes do RO01/Allwinner H313;
  - lightweight_androidtv_launcher (wiiguy, GPL): tela inicial de ~1 MB e
    ~30–40 MB de RAM, no lugar do launcher de fábrica (app de sistema com
    poder de instalar apps em silêncio e que conversa com servidores na China).

Versões FIXADAS com SHA-256 (supply chain): atualizar = trocar as constantes
abaixo depois de testar num box. Nada é baixado sem bater o hash.

Uso: POST /api/devices/{id}/kiosk-apps/install (background, eventos WebSocket
type=kiosk_apps). Ao final, se o device estiver com web_browser="cromite",
regrava o kiosk.conf e religa o vigia (ProvisionService.apply_kiosk).
"""

import asyncio
import hashlib
import logging
import re
from datetime import datetime
from pathlib import Path
from typing import Awaitable, Callable, Optional

from app.utils.system import get_data_dir

logger = logging.getLogger("kiosk_apps")

CROMITE_PACKAGE = "org.cromite.cromite"
CROMITE_ACTIVITY = "com.google.android.apps.chrome.Main"
_CROMITE_TAG = "v153.0.8010.37-11507ac1061b5ea227806f5e84db5a57df6ccf6a"
CROMITE = {
    "version": "153.0.8010.37",
    "min_sdk": 29,  # Cromite exige Android 10+
    "assets": {
        "arm": {
            "url": f"https://github.com/uazo/cromite/releases/download/{_CROMITE_TAG}/arm_ChromePublic.apk",
            "sha256": "01ce15aefe352ed04362f63def26e50964dc756e16971c9d9544ae6a513db231",
            "size": 243688960,
        },
        "arm64": {
            "url": f"https://github.com/uazo/cromite/releases/download/{_CROMITE_TAG}/arm64_ChromePublic.apk",
            "sha256": "9db12af1af021f42b4371e76d0e9fe476a7085bbbbc76bc410a538d028bf6071",
            "size": 323809949,
        },
    },
}

LAUNCHER_PACKAGE = "com.tvlauncher"
LAUNCHER_HOME = "com.tvlauncher/.MainActivity"
LAUNCHER = {
    "version": "1.6.2",
    "url": "https://github.com/wiiguy/lightweight_androidtv_launcher/releases/download/v1.6.2/app-release.apk",
    "sha256": "baf6bb4be96862054b07a90053eca1fa8d9c40eeed4f4d8cc65e2a34ca50eb32",
    "size": 1280387,
}
# Pref do launcher (AppUpdateManager): checagem semanal de update no GitHub.
LAUNCHER_PREFS = (
    '<?xml version="1.0" encoding="utf-8" standalone="yes" ?>\n'
    "<map>\n"
    '    <boolean name="auto_update_enabled" value="false" />\n'
    "</map>\n"
)

REMOTE_TMP = "/data/local/tmp"
# Nunca desativar (aparecem como HOME em alguns firmwares).
_NEVER_DISABLE = {LAUNCHER_PACKAGE, "android", "com.android.settings", "com.android.tv.settings"}


class KioskAppsError(Exception):
    """Falha esperada (mensagem amigável vai para o usuário)."""


def arch_for(abi: str) -> str:
    abi = (abi or "").strip()
    if abi.startswith("arm64"):
        return "arm64"
    if abi.startswith("armeabi"):
        return "arm"
    raise KioskAppsError(f"Arquitetura não suportada: {abi or 'desconhecida'}")


def _sha256(path: Path) -> str:
    h = hashlib.sha256()
    with open(path, "rb") as f:
        for block in iter(lambda: f.read(1024 * 1024), b""):
            h.update(block)
    return h.hexdigest()


class KioskAppsInstaller:
    """Instala Cromite + launcher leve num device via ADB."""

    _locks: dict[str, asyncio.Lock] = {}

    def __init__(self, adb_manager=None, send_event: Optional[Callable[[dict], Awaitable]] = None,
                 http_client_factory=None, cache_dir: Optional[Path] = None, apply_kiosk=None):
        self.adb = adb_manager
        self._send_event = send_event
        self._http = http_client_factory
        self.cache_dir = Path(cache_dir) if cache_dir else get_data_dir() / "kiosk_apps"
        # callable(device) -> awaitable dict; regrava kiosk.conf ao final
        self._apply_kiosk = apply_kiosk

    # ── infraestrutura ────────────────────────────────────────────────

    def _client(self, timeout: float = 30):
        if self._http:
            return self._http(timeout)
        import httpx
        return httpx.AsyncClient(timeout=timeout, follow_redirects=True,
                                 headers={"User-Agent": "PainelTVBox-KioskApps"})

    async def _event(self, device_id: str, step: str, message: str, **extra):
        logger.info("[kiosk_apps][%s] %s: %s", device_id, step, message)
        if self._send_event:
            try:
                await self._send_event({
                    "type": "kiosk_apps", "device_id": device_id, "step": step,
                    "message": message, "timestamp": datetime.now().isoformat(), **extra,
                })
            except Exception:
                pass

    async def _sh(self, device, cmd: str, timeout: int = 30) -> tuple[str, int]:
        out, code = await self.adb.shell(device.ip, cmd, port=device.adb_port, timeout=timeout)
        return (out or "").strip(), code

    async def _su(self, device, cmd: str, timeout: int = 60) -> tuple[str, int]:
        quoted = cmd.replace("'", "'\\''")
        return await self._sh(device, f"su -c '{quoted}'", timeout=timeout)

    # ── etapas ───────────────────────────────────────────────────────

    async def installed_version(self, device, package: str) -> Optional[str]:
        out, _ = await self._sh(device, f"dumpsys package {package} | grep -m1 versionName=")
        return out.split("versionName=", 1)[1].strip() if "versionName=" in out else None

    async def ensure_apk(self, name: str, spec: dict, device_id: str = "-") -> Path:
        """Baixa (ou reusa do cache) o APK e confere o SHA-256 fixado."""
        self.cache_dir.mkdir(parents=True, exist_ok=True)
        dest = self.cache_dir / f"{name}-{spec['sha256'][:12]}.apk"
        if dest.is_file() and _sha256(dest) == spec["sha256"]:
            return dest
        part = dest.with_suffix(".part")
        size_mb = spec.get("size", 0) // (1024 * 1024)
        await self._event(device_id, "download", f"Baixando {name} ({size_mb} MB)…")
        h = hashlib.sha256()
        try:
            async with self._client(timeout=900) as client:
                async with client.stream("GET", spec["url"]) as resp:
                    resp.raise_for_status()
                    with open(part, "wb") as f:
                        async for chunk in resp.aiter_bytes(1024 * 1024):
                            h.update(chunk)
                            f.write(chunk)
        except KioskAppsError:
            raise
        except Exception as e:
            part.unlink(missing_ok=True)
            raise KioskAppsError(f"Falha ao baixar {name}: {e}")
        if h.hexdigest() != spec["sha256"]:
            part.unlink(missing_ok=True)
            raise KioskAppsError(f"SHA-256 de {name} não confere — download descartado")
        part.replace(dest)
        for old in self.cache_dir.glob(f"{name}-*.apk"):  # só a versão atual
            if old != dest:
                old.unlink(missing_ok=True)
        return dest

    async def _install_apk(self, device, apk: Path, label: str) -> None:
        size_mb = apk.stat().st_size // (1024 * 1024)
        remote = f"{REMOTE_TMP}/panel_{label}.apk"
        await self._event(device.id, "push", f"Enviando {label} para o TV Box…")
        if not await self.adb.push(device.ip, str(apk), remote, port=device.adb_port, timeout=60 + size_mb):
            raise KioskAppsError(f"Falha ao enviar {label} para o TV Box")
        await self._event(device.id, "install", f"Instalando {label} (pode levar alguns minutos)…")
        out, _ = await self._sh(device, f"pm install -r {remote}", timeout=120 + 2 * size_mb)
        await self._sh(device, f"rm -f {remote}")
        if "Success" not in out:
            raise KioskAppsError(f"Instalação de {label} falhou: {out[-300:]}")

    async def _setup_launcher(self, device, rooted: bool) -> None:
        """Desliga a auto-atualização e a permissão de instalar apps do launcher."""
        await self._sh(device, f"appops set {LAUNCHER_PACKAGE} REQUEST_INSTALL_PACKAGES deny")
        if rooted:
            d = f"/data/data/{LAUNCHER_PACKAGE}/shared_prefs"
            prefs = LAUNCHER_PREFS.replace('"', '\\"')
            await self._su(device, (
                f"am force-stop {LAUNCHER_PACKAGE}; "
                f"U=$(stat -c %u /data/data/{LAUNCHER_PACKAGE}); mkdir -p {d}; "
                f'printf "%s" "{prefs}" > {d}/app_update.xml; '
                f"chown -R $U:$U {d}; chmod 771 {d}; chmod 660 {d}/app_update.xml; "
                f"restorecon -R {d}"
            ))

    async def current_home(self, device) -> Optional[str]:
        out, _ = await self._sh(device, "cmd package resolve-activity -c android.intent.category.HOME "
                                        "-a android.intent.action.MAIN | grep -m1 packageName=")
        return out.split("packageName=", 1)[1].strip() if "packageName=" in out else None

    async def _is_system_app(self, device, package: str) -> bool:
        out, _ = await self._sh(device, f"pm list packages -s {package}")
        return f"package:{package}" in out.split()

    async def stock_launchers(self, device) -> list[str]:
        """Apps de SISTEMA que se oferecem como tela inicial (exceto o nosso).

        Ignora prioridade negativa (FallbackHome das Configurações, -1000) e as
        Configurações em si — desativá-las deixaria o box sem saída.
        """
        out, _ = await self._sh(device, "cmd package query-activities --brief "
                                        "-a android.intent.action.MAIN -c android.intent.category.HOME")
        found, priority = [], 0
        for line in out.splitlines():
            line = line.strip()
            m = re.match(r"priority=(-?\d+)", line)
            if m:
                priority = int(m.group(1))
            elif "/" in line and " " not in line:
                pkg = line.split("/", 1)[0]
                if priority >= 0 and pkg not in _NEVER_DISABLE and pkg not in found:
                    found.append(pkg)
        return [p for p in found if await self._is_system_app(device, p)]

    # ── fluxo principal ─────────────────────────────────────────────

    async def install(self, device, disable_stock_launcher: bool = True) -> dict:
        lock = self._locks.setdefault(device.id, asyncio.Lock())
        if lock.locked():
            return {"success": False, "error": "Instalação já em andamento neste dispositivo"}
        async with lock:
            try:
                return await self._install(device, disable_stock_launcher)
            except KioskAppsError as e:
                await self._event(device.id, "error", str(e))
                return {"success": False, "error": str(e)}
            except Exception as e:
                logger.exception("kiosk apps %s", device.id)
                await self._event(device.id, "error", f"Erro inesperado: {e}")
                return {"success": False, "error": f"Erro inesperado: {e}"}

    async def _install(self, device, disable_stock_launcher: bool) -> dict:
        did = device.id
        if not await self.adb.connect(device.ip, port=device.adb_port):
            raise KioskAppsError("ADB indisponível no TV Box")
        await self._event(did, "check", "Verificando Android e arquitetura…")
        sdk_s, _ = await self._sh(device, "getprop ro.build.version.sdk")
        sdk = int(sdk_s) if sdk_s.isdigit() else 0
        if sdk < CROMITE["min_sdk"]:
            raise KioskAppsError(f"O Cromite exige Android 10+ (API {CROMITE['min_sdk']}); o box tem API {sdk or '?'}")
        abi, _ = await self._sh(device, "getprop ro.product.cpu.abi")
        arch = arch_for(abi)
        who, _ = await self._su(device, "id -u")
        rooted = who.strip() == "0"

        result = {"success": True, "cromite": None, "launcher": None,
                  "home_before": None, "home": None, "stock_launcher_disabled": None}

        # 1. Cromite
        if await self.installed_version(device, CROMITE_PACKAGE) == CROMITE["version"]:
            result["cromite"] = f"{CROMITE['version']} (já instalado)"
        else:
            apk = await self.ensure_apk(f"cromite-{arch}", CROMITE["assets"][arch], did)
            await self._install_apk(device, apk, "Cromite")
            result["cromite"] = CROMITE["version"]

        # 2. Launcher
        if await self.installed_version(device, LAUNCHER_PACKAGE) == LAUNCHER["version"]:
            result["launcher"] = f"{LAUNCHER['version']} (já instalado)"
        else:
            apk = await self.ensure_apk("tvlauncher", LAUNCHER, did)
            await self._install_apk(device, apk, "Launcher")
            result["launcher"] = LAUNCHER["version"]
        await self._setup_launcher(device, rooted)

        # 3. Tela inicial
        await self._event(did, "home", "Definindo o launcher leve como tela inicial…")
        before = await self.current_home(device)
        result["home_before"] = before
        await self._sh(device, f"cmd package set-home-activity {LAUNCHER_HOME}")
        home = await self.current_home(device)
        result["home"] = home
        if home != LAUNCHER_PACKAGE:
            raise KioskAppsError(f"Não foi possível definir a tela inicial (atual: {home})")

        # 4. Launcher(s) de fábrica: só apps de SISTEMA (launchers instalados
        #    pelo usuário, como FLauncher, ficam como estão).
        if disable_stock_launcher:
            disabled = []
            for pkg in await self.stock_launchers(device):
                out, _ = await self._sh(device, f"pm disable-user --user 0 {pkg}")
                if "disabled" in out:
                    disabled.append(pkg)
            result["stock_launcher_disabled"] = disabled or None
            if disabled:
                await self._event(did, "home", f"Launcher de fábrica desativado ({', '.join(disabled)})")

        # 5. kiosk.conf (se o device já estiver configurado para o Cromite)
        if self._apply_kiosk and getattr(device, "web_browser", "") == "cromite":
            await self._event(did, "kiosk", "Configurando o kiosk (Cromite + vigia)…")
            kiosk = await self._apply_kiosk(device)
            result["kiosk"] = kiosk

        await self._event(did, "done", "Cromite e launcher prontos")
        return result

"""WebViewUpdater — pacote OPCIONAL de provisionamento: atualiza o WebView do TV Box.

Os boxes saem de fábrica com o Android System WebView 74 (2019), velho demais
para páginas modernas/YouTube. Este serviço troca o WebView do sistema pelo
Chromium WebView compilado pelo LineageOS (mesmo pacote `com.android.webview`,
então o firmware aceita sem mexer em `config_webview_packages`).

Como funciona (systemless, reversível):
  1. Pré-requisitos no box: root + Magisk, Android 10+ (API 29), ARM.
  2. Garante o módulo protetor de bootloop (YetAnotherBootloopProtector),
     com as listas de exceção já preenchidas ANTES de instalar — sem elas um
     resgate desativaria os scripts do painel em service.d (rede/ADB/heartbeat)
     e o box voltaria inalcançável.
  3. Baixa o webview.apk do LineageOS (Git LFS) e confere o SHA-256 do ponteiro.
  4. Monta um módulo Magisk mínimo que substitui a pasta do WebView atual
     (`.replace`), instala com `magisk --install-module` e reinicia.
  5. Remover = `touch remove` no módulo + reboot (volta ao WebView original).

Uso pelo painel: POST /api/devices/{id}/webview/update (background, eventos
WebSocket type=webview). Testado em RO01/Allwinner H313, Android 10, armeabi-v7a.
"""

import asyncio
import hashlib
import io
import logging
import re
import zipfile
from datetime import datetime
from pathlib import Path
from typing import Awaitable, Callable, Optional

from app.utils.system import get_data_dir

logger = logging.getLogger("webview")

MODULE_ID = "painel_webview_lineage"
PROTECTOR_ID = "YetAnotherBootloopProtector"
WEBVIEW_PACKAGE = "com.android.webview"
REMOTE_TMP = "/data/local/tmp"

# Repositórios oficiais do LineageOS com o WebView pré-compilado (Git LFS).
LINEAGE_REPOS = {
    "arm": "LineageOS/android_external_chromium-webview_prebuilt_arm",
    "arm64": "LineageOS/android_external_chromium-webview_prebuilt_arm64",
}
POINTER_URL = "https://raw.githubusercontent.com/{repo}/main/webview.apk"
LFS_BATCH_URL = "https://review.lineageos.org/{repo}.git/info/lfs/objects/batch"
PROTECTOR_RELEASE_API = (
    "https://api.github.com/repos/Magisk-Modules-Alt-Repo/YetAnotherBootloopProtector/releases/latest"
)

# Scripts/módulos do painel que o protetor NUNCA pode desativar num resgate.
PROTECTED_SCRIPTS = ["01-eth-fix.sh", "99-adb-insecure.sh", "99panel.sh"]
PROTECTED_MODULES = [PROTECTOR_ID, MODULE_ID]

BOOT_TIMEOUT_S = 240

# Instalador padrão de módulos do Magisk (scripts/module_installer.sh do Magisk).
MODULE_INSTALLER = """#!/sbin/sh
umask 022
ui_print() { echo "$1"; }
require_new_magisk() {
  ui_print "*******************************"
  ui_print " Please install Magisk v20.4+! "
  ui_print "*******************************"
  exit 1
}
OUTFD=$2
ZIPFILE=$3
mount /data 2>/dev/null
[ -f /data/adb/magisk/util_functions.sh ] || require_new_magisk
. /data/adb/magisk/util_functions.sh
[ $MAGISK_VER_CODE -lt 20400 ] && require_new_magisk
install_module
exit 0
"""

CUSTOMIZE_SH = """# Painel TV Box — WebView LineageOS (systemless)
[ "$ARCH" = "arm" ] || [ "$ARCH" = "arm64" ] || abort "! Arquitetura nao suportada: $ARCH"
[ "$API" -ge 29 ] || abort "! Requer Android 10+ (API $API)"
ui_print "- WebView LineageOS ({version})"
set_perm_recursive "$MODPATH/system" 0 0 0755 0644
"""


class WebViewUpdateError(Exception):
    """Falha esperada (pré-requisito, download, verificação) com mensagem amigável."""


def parse_lfs_pointer(text: str) -> tuple[str, int]:
    """Extrai (oid sha256, tamanho) de um ponteiro Git LFS."""
    oid = re.search(r"^oid sha256:([0-9a-f]{64})\s*$", text, re.M)
    size = re.search(r"^size (\d+)\s*$", text, re.M)
    if not oid or not size:
        raise WebViewUpdateError("Ponteiro LFS inválido no repositório do LineageOS")
    return oid.group(1), int(size.group(1))


def arch_from_abi(abi: str) -> str:
    """Mapeia ro.product.cpu.abi → repositório do LineageOS."""
    abi = (abi or "").strip()
    if abi.startswith("arm64"):
        return "arm64"
    if abi.startswith("armeabi"):
        return "arm"
    raise WebViewUpdateError(f"Arquitetura não suportada: {abi or 'desconhecida'}")


def module_dir_for(apk_path: str) -> str:
    """Caminho do WebView no device → pasta equivalente dentro do módulo Magisk.

    /product/app/webview/webview.apk        → system/product/app/webview
    /system/product/app/webview/webview.apk → system/product/app/webview
    /system/app/webview/webview.apk         → system/app/webview
    """
    p = (apk_path or "").strip()
    if p.startswith("package:"):
        p = p[len("package:"):]
    if not p.endswith(".apk") or "/data/app/" in p:
        raise WebViewUpdateError(f"WebView não está numa partição de sistema: {p or 'não encontrado'}")
    folder = p.rsplit("/", 1)[0]
    for prefix in ("/system/product/", "/system/system_ext/", "/system/"):
        if folder.startswith(prefix):
            return "system/" + folder[len("/system/"):]
    for part in ("/product/", "/system_ext/"):
        if folder.startswith(part):
            return "system" + folder
    raise WebViewUpdateError(f"Partição do WebView não suportada: {folder}")


def build_module_zip(apk_path: Path, target_dir: str, version: str) -> bytes:
    """Monta o zip do módulo Magisk (caminhos com '/', APK sem compressão)."""
    version_code = int(datetime.now().strftime("%y%m%d%H%M"))
    prop = (
        f"id={MODULE_ID}\n"
        "name=WebView LineageOS (Painel TV Box)\n"
        f"version={version}\n"
        f"versionCode={version_code}\n"
        "author=Painel TV Box\n"
        "description=Substitui o WebView do sistema pelo Chromium WebView do LineageOS "
        "(com.android.webview), sem alterar a particao. Remover o modulo restaura o original.\n"
    )
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w", zipfile.ZIP_DEFLATED) as z:
        z.writestr("module.prop", prop)
        z.writestr("customize.sh", CUSTOMIZE_SH.format(version=version))
        z.writestr("META-INF/com/google/android/update-binary", MODULE_INSTALLER)
        z.writestr("META-INF/com/google/android/updater-script", "#MAGISK\n")
        z.writestr(f"{target_dir}/.replace", "")
        z.write(apk_path, f"{target_dir}/webview.apk", compress_type=zipfile.ZIP_STORED)
    return buf.getvalue()


def protector_allowlist_cmd() -> str:
    """Comando (root) que pré-semeia as listas de exceção do protetor.

    O customize.sh do protetor usa `cp -n`, então arquivos já existentes são
    preservados — por isso criamos antes de instalar. Idempotente.
    """
    lines = []
    for name, items in (("allowed-scripts.txt", PROTECTED_SCRIPTS), ("allowed-modules.txt", PROTECTED_MODULES)):
        f = f"/data/adb/YABP/{name}"
        for item in items:
            lines.append(f"grep -qxF {item} {f} 2>/dev/null || echo {item} >> {f}")
    return "mkdir -p /data/adb/YABP; touch /data/adb/YABP/allowed-scripts.txt /data/adb/YABP/allowed-modules.txt; " + "; ".join(lines)


class WebViewUpdater:
    """Orquestra a atualização do WebView em um device via ADB + Magisk."""

    _locks: dict[str, asyncio.Lock] = {}

    def __init__(self, adb_manager=None, send_event: Optional[Callable[[dict], Awaitable]] = None,
                 http_client_factory=None, cache_dir: Optional[Path] = None):
        self.adb = adb_manager
        self._send_event = send_event
        self._http = http_client_factory
        self.cache_dir = Path(cache_dir) if cache_dir else get_data_dir() / "webview"

    # ── infraestrutura ────────────────────────────────────────────────

    def _client(self, timeout: float = 30):
        if self._http:
            return self._http(timeout)
        import httpx
        return httpx.AsyncClient(timeout=timeout, follow_redirects=True,
                                 headers={"User-Agent": "PainelTVBox-WebViewUpdater"})

    async def _event(self, device_id: str, step: str, message: str, **extra):
        logger.info("[webview][%s] %s: %s", device_id, step, message)
        if self._send_event:
            try:
                await self._send_event({
                    "type": "webview", "device_id": device_id, "step": step,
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

    # ── leitura de estado ────────────────────────────────────────────

    async def status(self, device) -> dict:
        """Versão atual do WebView e presença dos módulos (somente leitura)."""
        if not await self.adb.connect(device.ip, port=device.adb_port):
            return {"success": False, "error": "ADB indisponível"}
        out, _ = await self._sh(device, "dumpsys webviewupdate")
        m = re.search(r"Current WebView package \(name, version\): \(([^,]+), ([^)]+)\)", out)
        mods, _ = await self._su(device, "ls /data/adb/modules 2>/dev/null")
        mod_list = mods.split()
        pending_remove, _ = await self._su(device, f"test -f /data/adb/modules/{MODULE_ID}/remove && echo yes")
        return {
            "success": True,
            "package": m.group(1).strip() if m else None,
            "version": m.group(2).strip() if m else None,
            "module_installed": MODULE_ID in mod_list,
            "module_pending_removal": pending_remove == "yes",
            "protector_installed": PROTECTOR_ID in mod_list,
        }

    async def check_prerequisites(self, device) -> dict:
        """Valida root/Magisk/API/ABI e localiza o WebView do sistema."""
        if not await self.adb.connect(device.ip, port=device.adb_port):
            raise WebViewUpdateError("ADB indisponível no TV Box")
        out, code = await self._su(device, "magisk -v", timeout=20)
        if code != 0 or "MAGISK" not in out.upper():
            raise WebViewUpdateError("Magisk/root não encontrado (necessário para o módulo)")
        api, _ = await self._sh(device, "getprop ro.build.version.sdk")
        if not api.isdigit() or int(api) < 29:
            raise WebViewUpdateError(f"Requer Android 10+ (API 29); device tem API {api or '?'}")
        abi, _ = await self._sh(device, "getprop ro.product.cpu.abi")
        arch = arch_from_abi(abi)
        path, _ = await self._sh(device, f"pm path {WEBVIEW_PACKAGE}")
        # Com o módulo já ativo o caminho continua o da partição original.
        target_dir = module_dir_for(path.splitlines()[0] if path else "")
        return {"magisk": out, "api": int(api), "abi": abi, "arch": arch, "target_dir": target_dir}

    # ── downloads ────────────────────────────────────────────────────

    async def resolve_latest(self, arch: str) -> tuple[str, int]:
        repo = LINEAGE_REPOS[arch]
        async with self._client() as client:
            r = await client.get(POINTER_URL.format(repo=repo))
            r.raise_for_status()
            return parse_lfs_pointer(r.text)

    async def ensure_apk(self, arch: str, device_id: str = "-") -> tuple[Path, str]:
        """Baixa (ou reusa do cache) o webview.apk mais recente; confere SHA-256."""
        oid, size = await self.resolve_latest(arch)
        self.cache_dir.mkdir(parents=True, exist_ok=True)
        dest = self.cache_dir / f"webview-{arch}-{oid[:16]}.apk"
        if dest.is_file() and dest.stat().st_size == size and _sha256(dest) == oid:
            await self._event(device_id, "download", "WebView já está em cache no servidor")
            return dest, oid

        repo = LINEAGE_REPOS[arch]
        payload = {"operation": "download", "transfers": ["basic"],
                   "objects": [{"oid": oid, "size": size}]}
        headers = {"Accept": "application/vnd.git-lfs+json", "Content-Type": "application/vnd.git-lfs+json"}
        async with self._client(timeout=60) as client:
            r = await client.post(LFS_BATCH_URL.format(repo=repo), json=payload, headers=headers)
            r.raise_for_status()
            obj = (r.json().get("objects") or [{}])[0]
            href = ((obj.get("actions") or {}).get("download") or {}).get("href")
            if not href:
                raise WebViewUpdateError("Servidor LFS do LineageOS não devolveu link de download")

        await self._event(device_id, "download", f"Baixando WebView ({size // (1024 * 1024)} MB)…")
        tmp = dest.with_suffix(".part")
        h = hashlib.sha256()
        async with self._client(timeout=900) as client:
            async with client.stream("GET", href) as resp:
                resp.raise_for_status()
                with open(tmp, "wb") as f:
                    async for chunk in resp.aiter_bytes(1 << 20):
                        f.write(chunk)
                        h.update(chunk)
        if h.hexdigest() != oid:
            tmp.unlink(missing_ok=True)
            raise WebViewUpdateError("SHA-256 do WebView baixado não confere — download descartado")
        tmp.replace(dest)
        # Mantém só a versão atual por arquitetura no cache.
        for old in self.cache_dir.glob(f"webview-{arch}-*.apk"):
            if old != dest:
                old.unlink(missing_ok=True)
        return dest, oid

    async def ensure_protector(self, device) -> str:
        """Instala o protetor de bootloop se ausente (listas de exceção antes)."""
        _, code = await self._su(device, protector_allowlist_cmd())
        if code != 0:
            raise WebViewUpdateError("Não foi possível preparar as exceções do protetor de bootloop")
        mods, _ = await self._su(device, "ls /data/adb/modules 2>/dev/null")
        if PROTECTOR_ID in mods.split():
            return "já instalado"

        async with self._client() as client:
            r = await client.get(PROTECTOR_RELEASE_API)
            r.raise_for_status()
            assets = [a for a in r.json().get("assets", []) if a.get("name", "").endswith(".zip")]
            if not assets:
                raise WebViewUpdateError("Release do protetor de bootloop sem arquivo .zip")
            zr = await client.get(assets[0]["browser_download_url"])
            zr.raise_for_status()
            data = zr.content
        self.cache_dir.mkdir(parents=True, exist_ok=True)
        local = self.cache_dir / "yabp.zip"
        local.write_bytes(data)
        remote = f"{REMOTE_TMP}/panel_yabp.zip"
        if not await self.adb.push(device.ip, str(local), remote, port=device.adb_port, timeout=60):
            raise WebViewUpdateError("Falha ao enviar o protetor de bootloop ao TV Box")
        # Sem tecla de volume na instalação, o protetor deixa o monitor de SystemUI
        # desligado (só o monitor de boot fica ativo) — o que queremos em TV Box.
        out, code = await self._su(device, f"magisk --install-module {remote}; rm -f {remote}", timeout=120)
        if code != 0 or "Done" not in out:
            raise WebViewUpdateError(f"Instalação do protetor falhou: {out[-300:]}")
        return "instalado"

    # ── fluxo principal ──────────────────────────────────────────────

    async def install(self, device, reboot: bool = True) -> dict:
        lock = self._locks.setdefault(device.id, asyncio.Lock())
        if lock.locked():
            return {"success": False, "error": "Atualização do WebView já em andamento neste TV Box"}
        async with lock:
            try:
                return await self._install(device, reboot)
            except WebViewUpdateError as e:
                await self._event(device.id, "error", str(e))
                return {"success": False, "error": str(e)}
            except Exception as e:  # rede, ADB etc.
                logger.exception("webview update %s", device.id)
                await self._event(device.id, "error", f"Erro inesperado: {e}")
                return {"success": False, "error": f"Erro inesperado: {e}"}

    async def _install(self, device, reboot: bool) -> dict:
        did = device.id
        await self._event(did, "check", "Verificando pré-requisitos (root, Magisk, Android, arquitetura)…")
        pre = await self.check_prerequisites(device)
        before = await self.status(device)

        await self._event(did, "protector", "Garantindo protetor de bootloop…")
        protector = await self.ensure_protector(device)

        apk, oid = await self.ensure_apk(pre["arch"], did)
        version = f"lineage-{oid[:12]}"
        zip_bytes = build_module_zip(apk, pre["target_dir"], version)
        local_zip = self.cache_dir / f"{MODULE_ID}.zip"
        local_zip.write_bytes(zip_bytes)

        await self._event(did, "push", "Enviando módulo ao TV Box…")
        remote = f"{REMOTE_TMP}/{MODULE_ID}.zip"
        if not await self.adb.push(device.ip, str(local_zip), remote, port=device.adb_port, timeout=300):
            raise WebViewUpdateError("Falha ao enviar o módulo ao TV Box")

        await self._event(did, "install", "Instalando módulo Magisk…")
        out, code = await self._su(device, f"rm -f /data/adb/modules/{MODULE_ID}/remove; "
                                           f"magisk --install-module {remote}; rm -f {remote}", timeout=180)
        if code != 0 or "Done" not in out:
            raise WebViewUpdateError(f"magisk --install-module falhou: {out[-300:]}")

        result = {"success": True, "device_id": did, "before": before.get("version"),
                  "protector": protector, "module_version": version, "rebooted": False}
        if not reboot:
            await self._event(did, "done", "Módulo instalado — reinicie o TV Box para ativar o novo WebView")
            return result

        await self._event(did, "reboot", "Reiniciando o TV Box…")
        await self._su(device, "reboot", timeout=10)
        if not await self._wait_boot(device):
            raise WebViewUpdateError("O TV Box não voltou após o reboot (verifique na tela; o protetor "
                                     "de bootloop desativa o módulo sozinho se o boot falhar)")
        after = await self.status(device)
        result.update(rebooted=True, after=after.get("version"), module_active=after.get("module_installed"))
        if not after.get("module_installed") or not after.get("version"):
            raise WebViewUpdateError("Boot ok, mas o módulo do WebView não está ativo (o protetor pode tê-lo desativado)")
        if after.get("version") == before.get("version") and not before.get("module_installed"):
            raise WebViewUpdateError(f"Boot ok, mas o WebView continua {after.get('version')} — módulo não ativou")
        if after.get("version") == before.get("version"):
            await self._event(did, "done", f"WebView já estava na versão mais recente ({after.get('version')})")
            return result
        await self._event(did, "done", f"WebView atualizado: {before.get('version')} → {after.get('version')}")
        return result

    async def remove(self, device, reboot: bool = True) -> dict:
        """Marca o módulo para remoção (volta ao WebView original no próximo boot)."""
        if not await self.adb.connect(device.ip, port=device.adb_port):
            return {"success": False, "error": "ADB indisponível"}
        out, code = await self._su(device, f"test -d /data/adb/modules/{MODULE_ID} && "
                                           f"touch /data/adb/modules/{MODULE_ID}/remove && echo ok")
        if out != "ok":
            return {"success": False, "error": "Módulo do WebView não está instalado"}
        if reboot:
            await self._su(device, "reboot", timeout=10)
        return {"success": True, "rebooted": reboot}

    async def _wait_boot(self, device) -> bool:
        await asyncio.sleep(25)
        loop = asyncio.get_running_loop()
        deadline = loop.time() + BOOT_TIMEOUT_S
        while loop.time() < deadline:
            try:
                if await self.adb.connect(device.ip, port=device.adb_port, force=True):
                    out, _ = await self._sh(device, "getprop sys.boot_completed", timeout=10)
                    if out == "1":
                        await asyncio.sleep(20)  # deixa o WebViewUpdateService assentar
                        return True
            except Exception:
                pass
            await asyncio.sleep(6)
        return False


def _sha256(path: Path) -> str:
    h = hashlib.sha256()
    with open(path, "rb") as f:
        for chunk in iter(lambda: f.read(1 << 20), b""):
            h.update(chunk)
    return h.hexdigest()

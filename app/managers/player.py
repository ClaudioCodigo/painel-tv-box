"""PlayerManager — abrir/fechar streams nos TV Boxes via ADB."""

import logging
import shlex
from typing import Optional

from app.models.device import DeviceConfig

logger = logging.getLogger("player")

# Aspas simples/duplas e $() são neutralizados em todo argumento enviado ao
# shell do device (anti injeção de comando — auditoria).
_q = shlex.quote


BROWSERS = {
    "freekiosk": {
        "package": "com.freekiosk",
        "activity": "com.freekiosk.MainActivity",
        "force_stop": "com.freekiosk",
        "label": "Free Kiosk Browser",
    },
    "chrome": {
        "package": "com.android.chrome",
        "activity": "com.google.android.apps.chrome.Main",
        "force_stop": "com.android.chrome",
        "label": "Google Chrome",
    },
    "cromite": {
        "package": "org.cromite.cromite",
        "activity": "com.google.android.apps.chrome.Main",
        "force_stop": "org.cromite.cromite",
        "label": "Cromite",
    },
    "browser": {
        "package": "com.android.browser",
        "activity": "com.android.browser.BrowserActivity",
        "force_stop": "com.android.browser",
        "label": "Browser Padrão",
    },
}


class PlayerManager:
    """Gerencia players de vídeo (VLC, MPV) e Web Signage (Chrome/Browser) nos TV Boxes."""

    def __init__(self, adb_manager=None, players_config=None, host_ip: str = "192.168.254.102", rtsp_port: int = 8554, panel_port: int = 8080):
        self.adb = adb_manager
        self.players_config = players_config
        self.host_ip = host_ip
        self.rtsp_port = rtsp_port
        self.panel_port = panel_port

    def set_config(self, adb_manager, players_config, host_ip: str, rtsp_port: int, panel_port: int = 8080):
        self.adb = adb_manager
        self.players_config = players_config
        self.host_ip = host_ip
        self.rtsp_port = rtsp_port
        self.panel_port = panel_port

    def _get_player_def(self, player_name: str) -> Optional["PlayerDef"]:
        """Retorna a definição do player do config/players.yml."""
        try:
            from app.models.config import PlayerDef
        except ImportError:
            return None

        if self.players_config:
            player = self.players_config.players.get(player_name)
            if player:
                return player

        # Fallback: defaults inline
        FALLBACK = {
            "vlc": PlayerDef(
                package="org.videolan.vlc",
                activity="org.videolan.vlc.gui.video.VideoPlayerActivity",
                force_stop="org.videolan.vlc",
                intent_template="am start -a android.intent.action.VIEW -d \"{URL}\" -n {PACKAGE}/{ACTIVITY} --activity-clear-task",
            ),
            "mpv": PlayerDef(
                package="is.xyz.mpv",
                activity="is.xyz.mpv.MPVActivity",
                force_stop="is.xyz.mpv",
                intent_template="am start -a android.intent.action.VIEW -d \"{URL}\" -n {PACKAGE}/{ACTIVITY} --activity-clear-task",
            ),
        }
        return FALLBACK.get(player_name)

    def _build_rtsp_url(self, device: DeviceConfig) -> str:
        """Monta URL RTSP: rtsp://{host}:{port}/{path}"""
        path = device.rtsp_path or device.id
        if path.startswith("rtsp://"):
            return path
        return f"rtsp://{self.host_ip}:{self.rtsp_port}/{path}"

    def _build_signage_url(self, device: DeviceConfig, panel_url: str = "") -> str:
        """Monta a URL do wrapper de Web Signage servido pelo painel (usado como fallback se não houver target_url)."""
        if panel_url:
            return f"{panel_url.rstrip('/')}/signage/{device.id}"
        return f"http://{self.host_ip}:{self.panel_port}/signage/{device.id}"

    def _resolve_target_url(self, device: DeviceConfig, panel_url: str = "") -> str:
        """Resolve a URL a ser aberta no TV Box.
        Se target_url estiver configurada, usa-a diretamente (adicionando http:// se scheme ausente).
        Apenas se estiver vazia recorre ao wrapper do painel.
        """
        target = (device.target_url or "").strip()
        if target:
            if not target.startswith(("http://", "https://", "about:", "file://")):
                return f"http://{target}"
            return target
        return self._build_signage_url(device, panel_url)

    def _get_browser_def(self, browser_name: str = "freekiosk") -> dict:
        """Retorna os dados do browser selecionado."""
        return BROWSERS.get(browser_name, BROWSERS.get("freekiosk", BROWSERS["chrome"]))

    def build_start_web_cmd(self, device: DeviceConfig, panel_url: str = "") -> str:
        """Retorna comando shell para abrir o browser em Web Kiosk com a URL direta."""
        browser = self._get_browser_def(device.web_browser)
        url = self._resolve_target_url(device, panel_url)
        pkg = browser["package"]
        act = browser["activity"]
        if device.web_browser == "freekiosk" or pkg == "com.freekiosk":
            return (
                f"am start -n {_q(pkg)}/{_q(act)} "
                f"--es url {_q(url)} -a android.intent.action.VIEW -d {_q(url)} --activity-clear-task"
            )
        if device.web_browser in ("chrome", "cromite") or pkg in ("com.android.chrome", "org.cromite.cromite"):
            # Modo imersivo via policy_control (esconde barra de status e navegação).
            # NÃO usar --start-fullscreen: `am start` só aceita opções do próprio
            # ActivityManager e aborta com "Unknown option: --start-fullscreen".
            return (
                f"settings put global policy_control immersive.full={pkg} >/dev/null 2>&1; "
                f"am start -a android.intent.action.VIEW -d {_q(url)} "
                f"-n {_q(pkg)}/{_q(act)} --activity-clear-task"
            )
        return (
            f"am start -a android.intent.action.VIEW -d {_q(url)} "
            f"-n {_q(pkg)}/{_q(act)} --activity-clear-task"
        )

    def _is_web_mode(self, device: DeviceConfig) -> bool:
        """Determina se o dispositivo deve operar em modo Web Kiosk."""
        mode = getattr(device, "mode", "stream")
        if mode == "web":
            return True
        if not getattr(device, "rtsp_path", "") and bool(getattr(device, "target_url", "")):
            return True
        return False

    def build_start_cmd(self, device: DeviceConfig, extra_args: str = "", panel_url: str = "") -> str:
        """Retorna o comando shell para iniciar conteúdo (web padrão ou stream legado) SEM executar ADB."""
        if self._is_web_mode(device):
            return self.build_start_web_cmd(device, panel_url)

        player_name = device.player or "vlc"
        player_def = self._get_player_def(player_name)
        if not player_def:
            return ""
        rtsp_url = self._build_rtsp_url(device)
        title = device.name or device.id or "Stream"
        extra = device.player_extra_args or extra_args
        return (
            f"sh /data/local/tmp/panel/start_stream.sh {_q(rtsp_url)} {_q(player_def.package)} "
            f"{_q(player_def.activity)} {_q(title)} {_q(extra)}"
        )

    async def start_web(self, device: DeviceConfig, panel_url: str = "") -> dict:
        """Abre a página Web Kiosk no TV Box via browser com a URL configurada."""
        if not self.adb:
            return {"success": False, "error": "ADBManager não configurado"}

        browser = self._get_browser_def(device.web_browser)
        url = self._resolve_target_url(device, panel_url)
        cmd = self.build_start_web_cmd(device, panel_url)
        output, code = await self.adb.shell(device.ip, cmd, port=device.adb_port)
        logger.info("Web Kiosk started: %s -> %s (code=%d)", device.id, url, code)
        return {
            "success": code == 0,
            "method": "web_intent",
            "url": url,
            "browser": browser["package"],
            "output": output.strip(),
            "exit_code": code,
        }

    async def stop_web(self, device: DeviceConfig) -> dict:
        """Fecha o browser no TV Box."""
        if not self.adb:
            return {"success": False, "error": "ADBManager não configurado"}

        browser = self._get_browser_def(device.web_browser)
        package = browser["force_stop"]
        output, code = await self.adb.shell(device.ip, f"am force-stop {_q(package)}", port=device.adb_port)
        logger.info("Web Signage stopped: %s -> %s (code=%d)", device.id, package, code)
        return {"success": code == 0, "package": package, "output": output.strip(), "exit_code": code}

    async def start(self, device: DeviceConfig, extra_args: str = "", panel_url: str = "") -> dict:
        """Inicia o conteúdo no TV Box despachando conforme device.mode ('web' padrão ou 'stream')."""
        if self._is_web_mode(device):
            return await self.start_web(device, panel_url=panel_url)
        return await self.start_stream(device, extra_args=extra_args)

    async def stop(self, device: DeviceConfig) -> dict:
        """Para o conteúdo no TV Box despachando conforme device.mode ('web' padrão ou 'stream')."""
        if self._is_web_mode(device):
            return await self.stop_web(device)
        return await self.stop_stream(device)

    async def start_stream(self, device: DeviceConfig, extra_args: str = "") -> dict:
        """Abre stream no TV Box via intent ADB."""
        if not self.adb:
            return {"success": False, "error": "ADBManager não configurado"}

        player_name = device.player or "vlc"
        player_def = self._get_player_def(player_name)
        if not player_def:
            return {"success": False, "error": f"Player '{player_name}' não encontrado em players.yml"}

        rtsp_url = self._build_rtsp_url(device)
        package = player_def.package
        activity = player_def.activity

        title = device.name or device.id or "Stream"
        extra = device.player_extra_args or extra_args

        # Tenta usar script no TV Box primeiro (todos os args quote-ados)
        script_cmd = self.build_start_cmd(device, extra_args)
        output, code = await self.adb.shell(device.ip, script_cmd, port=device.adb_port)

        # Se script não existe, cai no fallback
        if "No such file" not in output and "not found" not in output.lower():
            logger.info("Stream started via script: %s -> %s", device.id, rtsp_url)
            return {"success": True, "method": "script", "rtsp_url": rtsp_url, "output": output.strip()}

        # Fallback: intent direto via ADB (args quote-ados)
        output, code = await self.adb.shell(
            device.ip,
            f"am start -a android.intent.action.VIEW -d {_q(rtsp_url)} -n {_q(package)}/{_q(activity)} --activity-clear-task",
            port=device.adb_port,
        )

        logger.info("Stream started via intent: %s -> %s (code=%d)", device.id, rtsp_url, code)
        return {"success": code == 0, "method": "intent", "rtsp_url": rtsp_url, "output": output.strip(), "exit_code": code}

    async def stop_stream(self, device: DeviceConfig) -> dict:
        """Fecha player no TV Box via force-stop."""
        if not self.adb:
            return {"success": False, "error": "ADBManager não configurado"}

        player_name = device.player or "vlc"
        player_def = self._get_player_def(player_name)
        package = player_def.force_stop if player_def else (device.player or "org.videolan.vlc")

        output, code = await self.adb.shell(device.ip, f"am force-stop {_q(package)}", port=device.adb_port)

        logger.info("Stream stopped: %s -> %s (code=%d)", device.id, package, code)
        return {"success": code == 0, "package": package, "output": output.strip(), "exit_code": code}

    async def get_current_player(self, device: DeviceConfig) -> dict:
        """Verifica qual Activity está em foco no momento."""
        if not self.adb:
            return {"success": False, "error": "ADBManager não configurado"}

        output, code = await self.adb.shell(
            device.ip,
            "dumpsys activity 2>/dev/null | grep -E 'mCurrentFocus|mFocusedApp' | head -1",
            port=device.adb_port,
        )

        if code != 0 or not output:
            return {"success": False, "current_activity": "", "error": output.strip()}

        return {"success": True, "current_activity": output.strip()}

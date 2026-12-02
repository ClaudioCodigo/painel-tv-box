"""Kiosk: kiosk.conf gerado pelo provisionamento e pacote Cromite + launcher."""

import hashlib
from pathlib import Path
from unittest.mock import AsyncMock

import pytest

from app.managers.player import PlayerManager
from app.models.device import DeviceConfig
from app.services import kiosk_apps as ka
from app.services.kiosk_apps import KioskAppsError, KioskAppsInstaller, arch_for
from app.services.provision import MANIFEST, SCRIPTS_DIR, ProvisionService, kiosk_conf

URL = "https://phpier.example.com/painel/tv_display.php?token=abc&x=1"


def _dev(**kw):
    base = dict(id="tv-k", ip="10.0.0.87", mode="web", web_browser="cromite", target_url=URL)
    base.update(kw)
    return DeviceConfig(**base)


def _sh_eval(conf: str) -> dict:
    """Interpreta as atribuições VAR='...' como o `.` do sh faria (aspas simples)."""
    out = {}
    for line in conf.strip().splitlines():
        k, v = line.split("=", 1)
        if v.startswith("'"):
            v = v[1:-1].replace("'\\''", "'")
        out[k] = v
    return out


class TestKioskConf:
    def test_cromite(self):
        c = _sh_eval(kiosk_conf(_dev(kiosk_fs_tap="1226 665")))
        assert c["KIOSK_PKG"] == "org.cromite.cromite"
        assert c["KIOSK_ACTIVITY"] == "com.google.android.apps.chrome.Main"
        assert c["KIOSK_URL"] == URL
        assert c["KIOSK_FS_TAP"] == "1226 665"
        assert c["WATCH_INTERVAL"] == "60"

    def test_url_com_aspas_simples_nao_quebra_o_sh(self):
        conf = kiosk_conf(_dev(target_url="https://x.test/a'b"))
        assert _sh_eval(conf)["KIOSK_URL"] == "https://x.test/a'b"
        assert "KIOSK_URL='https://x.test/a'\\''b'" in conf

    @pytest.mark.parametrize("tap", ["", "1226", "12 34; reboot", "abc def"])
    def test_toque_invalido_ou_vazio_fica_de_fora(self, tap):
        assert "KIOSK_FS_TAP" not in kiosk_conf(_dev(kiosk_fs_tap=tap))

    @pytest.mark.parametrize("kw", [dict(mode="stream"), dict(web_browser="freekiosk"), dict(target_url="")])
    def test_sem_kiosk(self, kw):
        assert kiosk_conf(_dev(**kw)) is None

    def test_sem_url_usa_wrapper_do_painel(self):
        c = _sh_eval(kiosk_conf(_dev(target_url=""), panel_url="http://10.0.0.219:8080"))
        assert c["KIOSK_URL"] == "http://10.0.0.219:8080/signage/tv-k"

    def test_scripts_no_manifest(self):
        for s in ("kiosk_start.sh", "kiosk_watch.sh"):
            assert s in MANIFEST and (SCRIPTS_DIR / s).is_file()


def test_comando_web_do_cromite():
    cmd = PlayerManager().build_start_web_cmd(_dev())
    assert "immersive.full=org.cromite.cromite" in cmd
    assert "org.cromite.cromite/com.google.android.apps.chrome.Main" in cmd


class TestApplyKiosk:
    @pytest.mark.asyncio
    async def test_grava_conf_e_reinicia_vigia(self, monkeypatch):
        adb = AsyncMock()
        pushed = {}

        async def push(ip, local, remote, port=5555, timeout=30):
            pushed[remote] = Path(local).read_bytes()
            return True

        adb.push.side_effect = push
        adb.shell.return_value = ("kiosk_watch: iniciado (PID 1)", 0)
        svc = ProvisionService(adb_manager=adb)
        monkeypatch.setattr(svc, "_panel_url", lambda: "")
        r = await svc.apply_kiosk(_dev())
        assert r["configured"] is True
        data = pushed["/data/local/tmp/panel/kiosk.conf"]
        assert b"\r\n" not in data and b"KIOSK_PKG='org.cromite.cromite'" in data
        assert "kiosk_watch.sh restart" in adb.shell.call_args.args[1]

    @pytest.mark.asyncio
    async def test_fora_do_kiosk_remove_conf(self, monkeypatch):
        adb = AsyncMock()
        adb.shell.return_value = ("", 0)
        svc = ProvisionService(adb_manager=adb)
        monkeypatch.setattr(svc, "_panel_url", lambda: "")
        r = await svc.apply_kiosk(_dev(mode="stream"))
        assert r == {"configured": False}
        cmd = adb.shell.call_args.args[1]
        assert "kiosk_watch.sh stop" in cmd and "rm -f /data/local/tmp/panel/kiosk.conf" in cmd
        adb.push.assert_not_called()


# ── Pacote Cromite + launcher ─────────────────────────────────────

@pytest.mark.parametrize("abi,arch", [("armeabi-v7a", "arm"), ("arm64-v8a", "arm64")])
def test_arch(abi, arch):
    assert arch_for(abi) == arch


def test_arch_x86():
    with pytest.raises(KioskAppsError):
        arch_for("x86_64")


def test_versoes_fixadas_tem_sha256():
    for spec in [ka.LAUNCHER, *ka.CROMITE["assets"].values()]:
        assert len(spec["sha256"]) == 64 and spec["url"].startswith("https://github.com/")


class _Resp:
    def __init__(self, chunks):
        self._chunks = chunks

    def raise_for_status(self):
        pass

    async def aiter_bytes(self, n):
        for c in self._chunks:
            yield c

    async def __aenter__(self):
        return self

    async def __aexit__(self, *a):
        return False


class _Client:
    def __init__(self, payload):
        self.payload = payload

    async def __aenter__(self):
        return self

    async def __aexit__(self, *a):
        return False

    def stream(self, method, url):
        return _Resp([self.payload[:3], self.payload[3:]])


class TestDownload:
    @pytest.mark.asyncio
    async def test_confere_sha_e_usa_cache(self, tmp_path):
        payload = b"apk-de-teste"
        spec = {"url": "https://github.com/x", "sha256": hashlib.sha256(payload).hexdigest(), "size": 12}
        up = KioskAppsInstaller(adb_manager=AsyncMock(), cache_dir=tmp_path,
                                http_client_factory=lambda t: _Client(payload))
        p = await up.ensure_apk("tvlauncher", spec)
        assert p.read_bytes() == payload
        assert await up.ensure_apk("tvlauncher", spec) == p

    @pytest.mark.asyncio
    async def test_sha_divergente(self, tmp_path):
        spec = {"url": "https://github.com/x", "sha256": "0" * 64, "size": 3}
        up = KioskAppsInstaller(adb_manager=AsyncMock(), cache_dir=tmp_path,
                                http_client_factory=lambda t: _Client(b"xyz"))
        with pytest.raises(KioskAppsError, match="SHA-256"):
            await up.ensure_apk("tvlauncher", spec)
        assert not list(tmp_path.iterdir())


def _home_list(*entries):
    """Saída de `cmd package query-activities --brief` para (pacote, prioridade)."""
    lines = [f"{len(entries)} activities found:"]
    for i, (pkg, prio) in enumerate(entries):
        lines += [f"  Activity #{i}:", f"    priority={prio} preferredOrder=0 match=0x108000 isDefault=true",
                  f"    {pkg}/.MainActivity"]
    return "\n".join(lines)


STOCK = "com.uv.droid.launcher.redgeneric"
DEFAULT_HOMES = [(STOCK, 0), ("com.tvlauncher", 0), ("com.android.tv.settings", -1000)]


def _fake_box(sdk="29", home=STOCK, system=(STOCK, "com.android.tv.settings"), set_home_ok=True, homes=None):
    state = {"home": home, "cmds": []}
    homes = homes or DEFAULT_HOMES
    adb = AsyncMock()
    adb.connect.return_value = True
    adb.push.return_value = True

    async def shell(ip, cmd, port=5555, timeout=15, force=False):
        state["cmds"].append(cmd)
        if "ro.build.version.sdk" in cmd:
            return sdk, 0
        if "ro.product.cpu.abi" in cmd:
            return "armeabi-v7a", 0
        if cmd.startswith("su -c 'id -u'"):
            return "0", 0
        if "versionName=" in cmd:
            return "", 0  # nada instalado
        if cmd.startswith("pm install"):
            return "Success", 0
        if "set-home-activity" in cmd:
            if set_home_ok:
                state["home"] = "com.tvlauncher"
            return "Success", 0
        if "query-activities" in cmd:
            return _home_list(*homes), 0
        if "resolve-activity" in cmd:
            return f"  packageName={state['home']}", 0
        if cmd.startswith("pm list packages -s"):
            pkg = cmd.split()[-1]
            return (f"package:{pkg}" if pkg in system else ""), 0
        if cmd.startswith("pm disable-user"):
            return f"Package {cmd.split()[-1]} new state: disabled-user", 0
        return "", 0

    adb.shell.side_effect = shell
    return adb, state


@pytest.mark.asyncio
async def test_ja_era_home_ainda_desativa_o_de_fabrica(tmp_path, monkeypatch):
    """Rodar de novo (launcher já é a tela inicial) também tira o de fábrica."""
    adb, st = _fake_box(home="com.tvlauncher")
    up = KioskAppsInstaller(adb_manager=adb, cache_dir=tmp_path)
    monkeypatch.setattr(up, "ensure_apk", AsyncMock(return_value=tmp_path))
    up._install_apk = AsyncMock()
    r = await up.install(_dev())
    assert r["stock_launcher_disabled"] == [STOCK]


class TestInstall:
    def _up(self, adb, tmp_path, monkeypatch, apply_kiosk=None):
        up = KioskAppsInstaller(adb_manager=adb, cache_dir=tmp_path, apply_kiosk=apply_kiosk)
        apk = tmp_path / "x.apk"
        apk.write_bytes(b"x" * 10)
        monkeypatch.setattr(up, "ensure_apk", AsyncMock(return_value=apk))
        return up

    @pytest.mark.asyncio
    async def test_fluxo_completo(self, tmp_path, monkeypatch):
        adb, st = _fake_box()
        applied = AsyncMock(return_value={"configured": True})
        r = await self._up(adb, tmp_path, monkeypatch, applied).install(_dev())
        assert r["success"] is True
        assert r["home"] == "com.tvlauncher"
        assert r["stock_launcher_disabled"] == [STOCK]  # nunca o FallbackHome das Configurações
        assert not any("disable-user --user 0 com.android.tv.settings" in c for c in st["cmds"])
        assert any("appops set com.tvlauncher REQUEST_INSTALL_PACKAGES deny" in c for c in st["cmds"])
        assert any("auto_update_enabled" in c for c in st["cmds"])
        applied.assert_awaited_once()

    @pytest.mark.asyncio
    async def test_launcher_de_usuario_nao_e_desativado(self, tmp_path, monkeypatch):
        adb, st = _fake_box(home="me.efesser.flauncher", system=("com.android.tv.settings",),
                            homes=[("me.efesser.flauncher", 0), ("com.android.tv.settings", -1000)])
        r = await self._up(adb, tmp_path, monkeypatch).install(_dev(web_browser="chrome"))
        assert r["success"] is True and r["stock_launcher_disabled"] is None
        assert not any(c.startswith("pm disable-user") for c in st["cmds"])

    @pytest.mark.asyncio
    async def test_android_antigo(self, tmp_path, monkeypatch):
        adb, _ = _fake_box(sdk="28")
        r = await self._up(adb, tmp_path, monkeypatch).install(_dev())
        assert r["success"] is False and "Android 10" in r["error"]

    @pytest.mark.asyncio
    async def test_tela_inicial_nao_mudou_nao_desativa_nada(self, tmp_path, monkeypatch):
        adb, st = _fake_box(set_home_ok=False)
        r = await self._up(adb, tmp_path, monkeypatch).install(_dev())
        assert r["success"] is False and "tela inicial" in r["error"]
        assert not any(c.startswith("pm disable-user") for c in st["cmds"])

"""Testes do pacote opcional de atualização do WebView (app/services/webview_update.py)."""

import hashlib
import io
import zipfile
from unittest.mock import AsyncMock

import pytest

from app.models.device import DeviceConfig
from app.services import webview_update as wv
from app.services.webview_update import (
    MODULE_ID,
    PROTECTOR_ID,
    WebViewUpdateError,
    WebViewUpdater,
    arch_from_abi,
    build_module_zip,
    module_dir_for,
    parse_lfs_pointer,
    protector_allowlist_cmd,
)

OID = "e41069f9a959f2a79f2a5bbcf8db3a38b6d4dfd98f9b6df4990715fcc38fffba"


class TestHelpers:
    def test_parse_lfs_pointer(self):
        txt = f"version https://git-lfs.github.com/spec/v1\noid sha256:{OID}\nsize 98976335\n"
        assert parse_lfs_pointer(txt) == (OID, 98976335)

    def test_parse_lfs_pointer_invalido(self):
        with pytest.raises(WebViewUpdateError):
            parse_lfs_pointer("<html>404</html>")

    @pytest.mark.parametrize("abi,arch", [("armeabi-v7a", "arm"), ("arm64-v8a", "arm64")])
    def test_arch_from_abi(self, abi, arch):
        assert arch_from_abi(abi) == arch

    def test_arch_x86_nao_suportado(self):
        with pytest.raises(WebViewUpdateError):
            arch_from_abi("x86_64")

    @pytest.mark.parametrize("path,expected", [
        ("package:/product/app/webview/webview.apk", "system/product/app/webview"),
        ("/system/product/app/webview/webview.apk", "system/product/app/webview"),
        ("/system/app/webview/webview.apk", "system/app/webview"),
        ("/system_ext/app/WebView/WebView.apk", "system/system_ext/app/WebView"),
    ])
    def test_module_dir_for(self, path, expected):
        assert module_dir_for(path) == expected

    @pytest.mark.parametrize("path", ["", "package:/data/app/com.android.webview-1/base.apk", "/vendor/app/w/w.apk"])
    def test_module_dir_for_rejeita(self, path):
        with pytest.raises(WebViewUpdateError):
            module_dir_for(path)

    def test_build_module_zip(self, tmp_path):
        apk = tmp_path / "webview.apk"
        apk.write_bytes(b"APK" * 100)
        data = build_module_zip(apk, "system/product/app/webview", "lineage-abc")
        with zipfile.ZipFile(io.BytesIO(data)) as z:
            names = z.namelist()
            assert all("\\" not in n for n in names)  # Android não entende '\'
            assert "system/product/app/webview/webview.apk" in names
            assert "system/product/app/webview/.replace" in names  # tira o oat/ antigo
            assert "META-INF/com/google/android/update-binary" in names
            assert z.getinfo("system/product/app/webview/webview.apk").compress_type == zipfile.ZIP_STORED
            prop = z.read("module.prop").decode()
            assert f"id={MODULE_ID}" in prop and "version=lineage-abc" in prop
            assert "{version}" not in z.read("customize.sh").decode()

    def test_allowlist_protege_scripts_do_painel(self):
        cmd = protector_allowlist_cmd()
        for item in ("01-eth-fix.sh", "99-adb-insecure.sh", "99panel.sh", PROTECTOR_ID, MODULE_ID):
            assert f"grep -qxF {item}" in cmd
        assert "'" not in cmd  # vai dentro de su -c '...'


def _device():
    return DeviceConfig(id="tv-teste", ip="10.0.0.87")


def _adb(responses):
    """ADB fake: responde ao primeiro padrão contido no comando."""
    adb = AsyncMock()
    adb.connect.return_value = True
    adb.push.return_value = True

    async def shell(ip, cmd, port=5555, timeout=15, force=False):
        for pattern, resp in responses:
            if pattern in cmd:
                return resp
        return ("", 0)

    adb.shell.side_effect = shell
    return adb


class TestPrerequisites:
    @pytest.mark.asyncio
    async def test_sem_magisk(self):
        up = WebViewUpdater(adb_manager=_adb([("magisk -v", ("su: not found", 127))]))
        r = await up.install(_device(), reboot=False)
        assert r["success"] is False and "Magisk" in r["error"]

    @pytest.mark.asyncio
    async def test_android_antigo(self):
        up = WebViewUpdater(adb_manager=_adb([
            ("magisk -v", ("30.7:MAGISK:R", 0)),
            ("ro.build.version.sdk", ("28", 0)),
        ]))
        r = await up.install(_device(), reboot=False)
        assert r["success"] is False and "Android 10" in r["error"]

    @pytest.mark.asyncio
    async def test_prerequisitos_ok(self):
        up = WebViewUpdater(adb_manager=_adb([
            ("magisk -v", ("30.7:MAGISK:R", 0)),
            ("ro.build.version.sdk", ("29", 0)),
            ("ro.product.cpu.abi", ("armeabi-v7a", 0)),
            ("pm path", ("package:/product/app/webview/webview.apk", 0)),
        ]))
        pre = await up.check_prerequisites(_device())
        assert pre["arch"] == "arm" and pre["target_dir"] == "system/product/app/webview"


class _Resp:
    def __init__(self, text="", json_data=None, chunks=()):
        self.text, self._json, self._chunks = text, json_data, chunks

    def raise_for_status(self):
        pass

    def json(self):
        return self._json

    async def aiter_bytes(self, n):
        for c in self._chunks:
            yield c

    async def __aenter__(self):
        return self

    async def __aexit__(self, *a):
        return False


class _Client:
    def __init__(self, pointer, payload):
        self.pointer, self.payload = pointer, payload

    async def __aenter__(self):
        return self

    async def __aexit__(self, *a):
        return False

    async def get(self, url):
        return _Resp(text=self.pointer)

    async def post(self, url, json=None, headers=None):
        return _Resp(json_data={"objects": [{"actions": {"download": {"href": "https://lfs/obj"}}}]})

    def stream(self, method, url):
        return _Resp(chunks=[self.payload[:5], self.payload[5:]])


class TestDownload:
    @pytest.mark.asyncio
    async def test_baixa_e_confere_sha(self, tmp_path):
        payload = b"conteudo-do-apk"
        oid = hashlib.sha256(payload).hexdigest()
        pointer = f"oid sha256:{oid}\nsize {len(payload)}\n"
        up = WebViewUpdater(adb_manager=AsyncMock(), cache_dir=tmp_path,
                            http_client_factory=lambda t: _Client(pointer, payload))
        path, got = await up.ensure_apk("arm")
        assert got == oid and path.read_bytes() == payload
        # segunda chamada reusa o cache (não precisa baixar de novo)
        path2, _ = await up.ensure_apk("arm")
        assert path2 == path

    @pytest.mark.asyncio
    async def test_sha_divergente_descarta(self, tmp_path):
        payload = b"conteudo-adulterado"
        pointer = f"oid sha256:{'0' * 64}\nsize {len(payload)}\n"
        up = WebViewUpdater(adb_manager=AsyncMock(), cache_dir=tmp_path,
                            http_client_factory=lambda t: _Client(pointer, payload))
        with pytest.raises(WebViewUpdateError, match="SHA-256"):
            await up.ensure_apk("arm")
        assert not list(tmp_path.glob("*.apk")) and not list(tmp_path.glob("*.part"))


class TestStatusRemove:
    @pytest.mark.asyncio
    async def test_status(self):
        up = WebViewUpdater(adb_manager=_adb([
            ("dumpsys webviewupdate", ("  Current WebView package (name, version): (com.android.webview, 158.0.8127.92)", 0)),
            ("ls /data/adb/modules", (f"{PROTECTOR_ID}\n{MODULE_ID}", 0)),
        ]))
        st = await up.status(_device())
        assert st["version"] == "158.0.8127.92"
        assert st["module_installed"] and st["protector_installed"]

    @pytest.mark.asyncio
    async def test_remove_sem_modulo(self):
        up = WebViewUpdater(adb_manager=_adb([]))
        r = await up.remove(_device(), reboot=False)
        assert r["success"] is False

    @pytest.mark.asyncio
    async def test_remove_ok(self):
        adb = _adb([(f"/data/adb/modules/{MODULE_ID}/remove && echo ok", ("ok", 0))])
        r = await WebViewUpdater(adb_manager=adb).remove(_device(), reboot=False)
        assert r == {"success": True, "rebooted": False}


class TestInstallFlow:
    @pytest.mark.asyncio
    async def test_instala_sem_reboot(self, tmp_path, monkeypatch):
        adb = _adb([
            ("magisk -v", ("30.7:MAGISK:R", 0)),
            ("ro.build.version.sdk", ("29", 0)),
            ("ro.product.cpu.abi", ("armeabi-v7a", 0)),
            ("pm path", ("package:/product/app/webview/webview.apk", 0)),
            ("dumpsys webviewupdate", ("Current WebView package (name, version): (com.android.webview, 74.0.3729.186)", 0)),
            ("ls /data/adb/modules", (PROTECTOR_ID, 0)),
            ("--install-module", ("- Extracting module files\n- Done", 0)),
        ])
        apk = tmp_path / "w.apk"
        apk.write_bytes(b"x" * 10)
        up = WebViewUpdater(adb_manager=adb, cache_dir=tmp_path)
        monkeypatch.setattr(up, "ensure_apk", AsyncMock(return_value=(apk, OID)))
        r = await up.install(_device(), reboot=False)
        assert r["success"] is True and r["protector"] == "já instalado" and r["rebooted"] is False
        remote = adb.push.call_args.args[2]
        assert remote == f"/data/local/tmp/{MODULE_ID}.zip"

    @pytest.mark.asyncio
    async def test_execucao_dupla_bloqueada(self):
        up = WebViewUpdater(adb_manager=_adb([]))
        lock = wv.WebViewUpdater._locks.setdefault("tv-teste", __import__("asyncio").Lock())
        async with lock:
            r = await up.install(_device(), reboot=False)
        assert r["success"] is False and "andamento" in r["error"]

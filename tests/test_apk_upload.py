"""Upload de APK: cópia em blocos para disco e limite de tamanho."""

import io

from app.api.devices import MAX_APK_BYTES, _save_upload_limited


def test_limite_comporta_navegadores_completos():
    # arm_ChromePublic.apk do Cromite tem ~232 MB
    assert MAX_APK_BYTES >= 400 * 1024 * 1024


def test_salva_em_blocos(tmp_path):
    data = b"x" * (3 * 1024 + 17)
    dest = tmp_path / "a.apk"
    assert _save_upload_limited(io.BytesIO(data), dest, max_bytes=10_000, chunk=1024) == len(data)
    assert dest.read_bytes() == data


def test_acima_do_limite_apaga(tmp_path):
    dest = tmp_path / "b.apk"
    assert _save_upload_limited(io.BytesIO(b"y" * 5000), dest, max_bytes=4096, chunk=1024) is None
    assert not dest.exists()

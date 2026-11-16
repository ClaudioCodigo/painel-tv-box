"""Configuração global do pytest.

Isola o diretório de dados (logs, screenshots, backups, apks) numa pasta
temporária ANTES de qualquer import de `app.*`. Vários módulos resolvem
`get_data_dir()` no import (ex.: `LOG_DIR` em app/managers/log.py e
`SCREENSHOTS_DIR` em app/api/devices.py); sem isso os testes escreviam em
%LOCALAPPDATA%\\PanelTVBox — poluindo os logs reais e falhando com
PermissionError quando o painel instalado está rodando e segura system.log.
"""

import os
import shutil
import tempfile

_TEST_DATA_DIR = tempfile.mkdtemp(prefix="paineltvbox-tests-")
os.environ["PANEL_DATA_DIR"] = _TEST_DATA_DIR


def pytest_sessionfinish(session, exitstatus):
    import logging

    # Fecha os file handlers para o Windows liberar os arquivos antes de apagar.
    for name in list(logging.root.manager.loggerDict) + [""]:
        for h in list(logging.getLogger(name).handlers):
            try:
                h.close()
            except Exception:
                pass
    shutil.rmtree(_TEST_DATA_DIR, ignore_errors=True)

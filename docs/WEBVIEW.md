# Atualizar o WebView (pacote opcional)

Os TV Boxes saem de fábrica com o **Android System WebView 74** (2019). Apps que
usam o WebView do sistema — FreeKiosk, FOSS Browser, o wrapper de Signage —
renderizam com esse motor antigo, que não acompanha páginas modernas nem o YouTube.

Este pacote troca o WebView de fábrica pelo **Chromium WebView compilado pelo
LineageOS** (sempre a versão mais recente), como **módulo Magisk**: nada é gravado
na partição do sistema e remover o módulo volta ao WebView original.

> É **opcional** e não faz parte do "Provisionar Scripts". O Chrome não usa o
> WebView do sistema, então TV Boxes que exibem o kiosk pelo Chrome não ganham nada.

## Pela Interface

1. Acesse a página do dispositivo
2. Clique em **Atualizar WebView**
3. Confira a versão atual no diálogo e confirme
4. Acompanhe o progresso pelos avisos; o TV Box é reiniciado no final

## Pela API

```bash
# versão atual e estado dos módulos
curl http://localhost:8080/api/devices/tv-box-pier/webview

# atualizar (background; progresso via WebSocket, type=webview)
curl -X POST http://localhost:8080/api/devices/tv-box-pier/webview/update

# voltar ao WebView de fábrica (marca o módulo para remoção e reinicia)
curl -X POST http://localhost:8080/api/devices/tv-box-pier/webview/remove
```

Use `?reboot=false` para instalar sem reiniciar (ativa no próximo boot).

## Como funciona

1. Verifica no TV Box: **root + Magisk**, **Android 10+** (API 29), arquitetura ARM,
   e onde está o WebView do sistema (`pm path com.android.webview`).
2. Garante o **protetor de bootloop** (`YetAnotherBootloopProtector`). Antes de
   instalá-lo, preenche as listas de exceção em `/data/adb/YABP/`:
   - scripts `01-eth-fix.sh`, `99-adb-insecure.sh`, `99panel.sh` — sem isso, um
     resgate tiraria a permissão de execução deles e o box voltaria **sem rede e sem ADB**;
   - módulos `YetAnotherBootloopProtector` e `painel_webview_lineage` — o protetor
     continua armado depois de um resgate.
3. Baixa o `webview.apk` do repositório oficial do LineageOS
   (`android_external_chromium-webview_prebuilt_arm`/`_arm64`, via Git LFS) e
   **confere o SHA-256** publicado no ponteiro LFS. Fica em cache em
   `%LOCALAPPDATA%\PanelTVBox\webview\` (só a versão atual).
4. Monta o módulo `painel_webview_lineage` (APK + marcador `.replace`, que também
   descarta o código pré-compilado do WebView antigo) e instala com
   `magisk --install-module`.
5. Reinicia, espera o boot e confirma em `dumpsys webviewupdate` que o novo WebView está ativo.

Rodar de novo atualiza para a versão mais recente do LineageOS (ou informa que já está atualizado).

## Requisitos

- TV Box com ADB, **root + Magisk** (o mesmo dos scripts de boot do painel) e Android 10+
- Servidor com acesso à internet para: `raw.githubusercontent.com`,
  `review.lineageos.org`, `*.r2.cloudflarestorage.com` (arquivos do LineageOS),
  `api.github.com` e `github.com` (protetor de bootloop)
- ~100 MB livres no servidor e no TV Box

## Se algo der errado

- **Box não volta do reboot:** o protetor de bootloop detecta e desativa o módulo
  sozinho (até 3 boots), mantendo os scripts do painel. O box volta com o WebView de fábrica.
- **Log do protetor no box:** `/data/local/tmp/service.log`
- **Reverter manualmente:** `adb shell su -c 'touch /data/adb/modules/painel_webview_lineage/remove' && adb reboot`

## Resultados medidos (RO01 / Allwinner H313, 1 GB, painel de chamada com YouTube)

| | CPU (núcleos, de 4) | RAM do app |
|---|---|---|
| Chrome 154 | ~1,6 | ~270–470 MB |
| FreeKiosk + WebView 158 | ~2,2 | ~190–220 MB |

O WebView novo usa **menos memória** (ajuda contra travamentos após horas no ar
em boxes de 1 GB), mas **não** reduz a CPU: o custo dominante é a composição da
tela a cada quadro de vídeo, comum a qualquer motor Chromium nessa GPU (Mali-G31).

# Kiosk web: Cromite, launcher leve e vigia de tela congelada

Para TV Boxes que exibem uma página web (modo **web**), o painel cuida de três coisas:

1. **Abrir a página sozinho no boot**: o `boot_hook.sh` roda o `kiosk_start.sh`.
2. **Destravar a página se ela congelar**: o `kiosk_watch.sh` vigia a tela.
3. **(Opcional) Trocar o navegador e a tela inicial**: o pacote **Instalar Cromite + Launcher**.

## Por que

Nos RO01 (Allwinner H313, 1 GB), o Chrome e o Cromite **travam o desenho da página** depois de recriar
o decodificador VP9 da Allwinner dezenas de vezes por hora. Isso acontece com um vídeo do YouTube em loop.
A tela congela, mas o box continua respondendo, e **um refresh destrava**.

O launcher de fábrica (`com.uv.droid.launcher.redgeneric`) é um app de sistema, com o código ofuscado
(360 Jiagu), com permissão para instalar apps em silêncio e conexões para servidores na China.

## Configurar um TV Box

Na página do dispositivo, em **Kiosk**:

1. **URL** da página e **Navegador**: Cromite ou Chrome. O vigia só funciona com esses dois.
2. **Toque de tela cheia (x y)**, opcional. É o ponto do botão de tela cheia da própria página. A tela cheia
   por JavaScript exige um gesto do usuário, por isso o painel simula o toque depois que a página carrega.
   No painel de chamada (1280×720): `1226 665`.
3. **Salvar Configuração** e depois **Provisionar Scripts**. Isso grava o
   `/data/local/tmp/panel/kiosk.conf` e liga o vigia.

Para usar o Cromite, antes clique em **Instalar Cromite + Launcher**. Com o navegador já em Cromite, esse
botão também grava o `kiosk.conf`.

## Instalar Cromite + Launcher

`POST /api/devices/{id}/kiosk-apps/install` roda em background. O progresso chega pelo WebSocket com `type=kiosk_apps`.

- **Cromite** (`org.cromite.cromite`): versão fixada, ~230 MB, ARM/ARM64, Android 10+.
- **lightweight_androidtv_launcher** (`com.tvlauncher`, do wiiguy): ~1 MB, ~30–40 MB de RAM.
  - Vira a tela inicial.
  - A atualização automática fica **desligada** (`auto_update_enabled=false`).
  - A permissão de instalar apps fica **negada** (`appops`).
- Os **launchers de fábrica** (apps de sistema que se oferecem como tela inicial) são desativados com
  `pm disable-user`. Launchers instalados pelo usuário, como o FLauncher, e o `FallbackHome` das
  Configurações nunca são desativados.
- Os downloads saem dos releases oficiais no GitHub, com **SHA-256 fixado** em `app/services/kiosk_apps.py`.
  Para atualizar uma versão, troque a URL e o hash ali, depois de testar num box.
- Os APKs ficam em cache em `%LOCALAPPDATA%\PanelTVBox\kiosk_apps\`.

Para reverter, no box:

```sh
pm enable com.uv.droid.launcher.redgeneric
cmd package set-home-activity com.uv.droid.launcher.redgeneric/com.uv.droid.launcher.LauncherActivity
```

## Vigia de tela congelada (`kiosk_watch.sh`)

- A cada `WATCH_INTERVAL` (60 s), compara uma captura **crua** da tela. Não gera PNG e não grava nada.
- Se a tela ficar idêntica por `WATCH_STRIKES` checagens (3, ou seja ~3 min), dá **refresh**
  (`KEYCODE_REFRESH`) e refaz o toque de tela cheia.
- Se continuar congelada, **fecha e reabre** o navegador pelo `kiosk_start.sh`.
- Fica parado com a tela apagada ou quando o navegador não está em primeiro plano.
- Grava o log `/data/local/tmp/panel/kiosk_watch.log`, só com os eventos.

Ele depende de a página ter algo que muda sempre. O painel de chamada tem um relógio com segundos.
Para uma página parada de propósito, aumente `WATCH_STRIKES` no `kiosk.conf` ou use outro navegador.

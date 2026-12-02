#!/system/bin/sh
# kiosk_start.sh — abre a página do kiosk no navegador configurado.
# Chamado pelo boot_hook.sh (após o boot) e pelo kiosk_watch.sh (recuperação).
#
# Config: /data/local/tmp/panel/kiosk.conf (sh, valores entre aspas simples)
#   KIOSK_PKG='org.cromite.cromite'
#   KIOSK_ACTIVITY='com.google.android.apps.chrome.Main'
#   KIOSK_URL='https://...'
#   KIOSK_FS_TAP='1226 665'   # opcional: toque no botão de tela cheia da página
#   KIOSK_FS_DELAY=25         # segundos até a página carregar antes do toque
CONF="/data/local/tmp/panel/kiosk.conf"

[ -f "$CONF" ] || { echo "kiosk_start: sem $CONF"; exit 0; }
. "$CONF"
[ -n "$KIOSK_PKG" ] && [ -n "$KIOSK_ACTIVITY" ] && [ -n "$KIOSK_URL" ] || {
    echo "kiosk_start: kiosk.conf incompleto"
    exit 1
}

# Esconde barras do sistema para o navegador (Android 10 ainda respeita).
settings put global policy_control "immersive.full=$KIOSK_PKG" >/dev/null 2>&1
am start -a android.intent.action.VIEW -d "$KIOSK_URL" \
    -n "$KIOSK_PKG/$KIOSK_ACTIVITY" --activity-clear-task >/dev/null 2>&1
echo "kiosk_start: $KIOSK_PKG -> aberto"

# Tela cheia da página exige gesto do usuário: simula o toque no botão dela.
if [ -n "$KIOSK_FS_TAP" ]; then
    sleep "${KIOSK_FS_DELAY:-25}"
    input tap $KIOSK_FS_TAP
    echo "kiosk_start: toque de tela cheia em $KIOSK_FS_TAP"
fi
exit 0

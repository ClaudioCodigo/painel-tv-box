#!/system/bin/sh
# kiosk_watch.sh — vigia de tela congelada do kiosk.
#
# O Chrome/Cromite destes TV Boxes trava o desenho da página após muitas
# recriações do decodificador VP9 da Allwinner (YouTube em loop): a tela
# congela, mas um refresh destrava. A página do painel tem relógio com
# segundos, então tela idêntica por WATCH_STRIKES checagens = congelada.
#
# Ação: 1º refresh (KEYCODE_REFRESH) + toque de tela cheia; se continuar
# congelada, fecha o navegador e reabre via kiosk_start.sh.
# Usa a mesma config do kiosk_start.sh (kiosk.conf) e opcionalmente:
#   WATCH_INTERVAL=60   WATCH_STRIKES=3
PANEL_DIR="/data/local/tmp/panel"
CONF="$PANEL_DIR/kiosk.conf"
PID_FILE="$PANEL_DIR/kiosk_watch.pid"
LOG="$PANEL_DIR/kiosk_watch.log"

alive() {
    [ -f "$PID_FILE" ] || return 1
    local pid
    pid=$(cat "$PID_FILE" 2>/dev/null)
    [ -n "$pid" ] || return 1
    ps -A 2>/dev/null | grep -w "$pid" >/dev/null 2>&1
}

log() {
    echo "$(date '+%Y-%m-%d %H:%M:%S') $1" >> "$LOG"
    # Mantém o log pequeno (só eventos, mas limita mesmo assim)
    if [ "$(wc -l < "$LOG" 2>/dev/null)" -gt 500 ] 2>/dev/null; then
        tail -n 200 "$LOG" > "$LOG.tmp" && mv "$LOG.tmp" "$LOG"
    fi
}

_loop() {
    local last="" strikes=0 refreshed=0 h top
    while true; do
        . "$CONF" 2>/dev/null
        sleep "${WATCH_INTERVAL:-60}"

        # Tela apagada ou navegador fora de foco: nada a vigiar.
        dumpsys power 2>/dev/null | grep -q "mWakefulness=Awake" || { last=""; strikes=0; continue; }
        top=$(dumpsys activity activities 2>/dev/null | grep -m1 mResumedActivity)
        case "$top" in
            *"$KIOSK_PKG/"*) ;;
            *) last=""; strikes=0; continue ;;
        esac

        # Captura crua (sem PNG): barata e não grava nada no armazenamento.
        h=$(screencap 2>/dev/null | md5sum | cut -d' ' -f1)
        if [ -n "$h" ] && [ "$h" = "$last" ]; then
            strikes=$((strikes + 1))
        else
            strikes=0
            # Só considera "destravou" se mudou em relação a uma captura real
            # (logo após uma ação a referência está vazia de propósito).
            [ -n "$last" ] && refreshed=0
        fi
        last="$h"

        [ "$strikes" -ge "${WATCH_STRIKES:-3}" ] || continue
        if [ "$refreshed" -eq 0 ]; then
            log "tela congelada (~$((strikes * ${WATCH_INTERVAL:-60}))s) -> refresh"
            input keyevent 285   # KEYCODE_REFRESH
            if [ -n "$KIOSK_FS_TAP" ]; then
                sleep "${KIOSK_FS_DELAY:-25}"
                input tap $KIOSK_FS_TAP
            fi
            refreshed=1
        else
            log "continua congelada após refresh -> reabrindo $KIOSK_PKG"
            am force-stop "$KIOSK_PKG"
            sh "$PANEL_DIR/kiosk_start.sh" >> "$LOG" 2>&1
            refreshed=0
        fi
        strikes=0
        last=""
    done
}

start() {
    [ -f "$CONF" ] || { echo "kiosk_watch: sem $CONF"; exit 0; }
    if alive; then
        echo "kiosk_watch: já ativo (PID $(cat "$PID_FILE"))"
        return 0
    fi
    stop
    if command -v setsid >/dev/null 2>&1; then
        setsid sh "$0" _loop >> "$LOG" 2>&1 < /dev/null &
    else
        nohup sh "$0" _loop >> "$LOG" 2>&1 < /dev/null &
    fi
    echo $! > "$PID_FILE"
    echo "kiosk_watch: iniciado (PID $(cat "$PID_FILE"))"
}

stop() {
    if [ -f "$PID_FILE" ]; then
        kill "$(cat "$PID_FILE")" 2>/dev/null
        rm -f "$PID_FILE"
        echo "kiosk_watch: parado"
    fi
}

case "${1:-}" in
    start) start ;;
    stop) stop ;;
    restart) stop; start ;;
    status) if alive; then echo "kiosk_watch: ativo (PID $(cat "$PID_FILE"))"; else echo "kiosk_watch: PARADO"; fi ;;
    _loop) _loop ;;
    *) echo "Uso: $0 {start|stop|restart|status}"; exit 1 ;;
esac

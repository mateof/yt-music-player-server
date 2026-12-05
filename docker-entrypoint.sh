#!/bin/sh
# Arranca como root sólo para ajustar permisos de los volúmenes y después
# ejecuta la app con un usuario sin privilegios (PUID/PGID, por defecto 1000).
set -e

PUID="${PUID:-1000}"
PGID="${PGID:-1000}"

if [ "$(id -u)" = "0" ]; then
    mkdir -p "$DATA_DIR" "$USERDATA_DIR"
    # Sólo cambia el propietario si hace falta (evita recorrer bibliotecas grandes en cada arranque)
    for dir in "$DATA_DIR" "$USERDATA_DIR"; do
        if [ "$(stat -c %u:%g "$dir")" != "$PUID:$PGID" ]; then
            chown -R "$PUID:$PGID" "$dir"
        fi
    done
    # Credenciales (cookies de YouTube, base de datos, copias): solo para el usuario de la app
    # (sin abortar: en carpetas con ACL, como las de Synology, chmod puede no estar permitido)
    chmod 700 "$USERDATA_DIR" 2>/dev/null || echo "Aviso: no se pudo poner 700 a $USERDATA_DIR (¿ACL?)" >&2
    exec setpriv --reuid="$PUID" --regid="$PGID" --clear-groups "$@"
fi

exec "$@"

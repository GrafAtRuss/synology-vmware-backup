#!/bin/sh
DIR=/var/packages/VmwareBackup/target/bin
LOG=/var/packages/VmwareBackup/var/backup.log
ARCH=$(uname -m)
case "$ARCH" in
  x86_64) BIN=govc-linux-amd64 ;;
  aarch64|arm64) BIN=govc-linux-arm64 ;;
  *)
    echo "Архитектура $ARCH не поддерживается" | tee -a "$LOG"
    exit 1
    ;;
esac
chmod 755 "$DIR/$BIN" "$DIR"/*.py "$DIR"/*.sh 2>/dev/null || true
if [ ! -f "$DIR/$BIN" ]; then
  echo "Компонент подключения к vSphere не найден: $DIR/$BIN" | tee -a "$LOG"
  exit 1
fi
export HOME=/var/packages/VmwareBackup/var
export USERPROFILE="$HOME"
mkdir -p "$HOME"
ln -sfn "$BIN" "$DIR/govc"
"$DIR/$BIN" version >>"$LOG" 2>&1 || true
echo "$(date) подключение к vCenter и ESXi готово ($ARCH)" >> "$LOG"
echo "Подключение к vCenter и ESXi готово"
exit 0

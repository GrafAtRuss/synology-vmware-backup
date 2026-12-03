#!/bin/sh
PY=$(cat /var/packages/VmwareBackup/var/python.path 2>/dev/null)
if [ -z "$PY" ] || [ ! -x "$PY" ]; then
  PY=/usr/bin/python3
fi
export HOME=/var/packages/VmwareBackup/var
export USERPROFILE="$HOME"
exec "$PY" /var/packages/VmwareBackup/target/bin/backup.py "$@"

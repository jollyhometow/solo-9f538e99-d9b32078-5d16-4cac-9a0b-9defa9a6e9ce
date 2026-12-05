#!/bin/sh
# 容器入口：确保数据目录存在；导出目录为空时从镜像内 /app/seed 播种 a/b/c/d。
set -e

mkdir -p "${NFS_EXPORT_DIR:-/data/export}" "${NFS_STATE_DIR:-/data/state}"

SEED_DIR="${NFS_SEED_DIR:-/app/seed}"
if [ -d "$SEED_DIR" ] && [ -z "$(ls -A "$NFS_EXPORT_DIR" 2>/dev/null)" ]; then
  echo "[entrypoint] export dir empty, seeding from $SEED_DIR"
  cp -a "$SEED_DIR"/. "$NFS_EXPORT_DIR"/
  echo "[entrypoint] seeded: $(ls -1 "$NFS_EXPORT_DIR" | tr '\n' ' ')"
else
  echo "[entrypoint] export dir not empty or seed dir missing; keeping existing data"
fi

echo "[entrypoint] starting: $*"
exec "$@"

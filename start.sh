#!/bin/sh
# Starts the YouTube proof-of-origin helper (local only) next to the music server.
(
  cd /app || exit 1
  while true; do
    deno run --allow-env --allow-net --allow-ffi=/app/node_modules --allow-read=/app/node_modules \
      /app/src/main.ts --host 127.0.0.1
    echo "helper stopped, starting it again"
    sleep 5
  done
) &
exec python /srv/server.py

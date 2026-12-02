#!/bin/sh
# Local mode, one-shot: create a static token once (ARCH §1.3). Never prints the token;
# `make local-token` shows it. Skips cleanly while the token CLI (WS2) is not in the image.
set -eu
f=/data/secrets/local-token
if [ -s "$f" ]; then echo "local token exists"; exit 0; fi
if ! selfmcp token --help >/dev/null 2>&1; then
  echo "token CLI not available in this build; skipped"; exit 0
fi
umask 077
mkdir -p /data/secrets
selfmcp token create --label local --mode compact --expires 90d > "$f.tmp"
mv "$f.tmp" "$f"
echo "local token written (make local-token)"

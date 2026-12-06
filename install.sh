#!/bin/sh
# SelfMCP one-line installer (macOS, Linux):
#   curl -LsSf https://raw.githubusercontent.com/AlexZai007/selfmcp/main/install.sh | sh
# Installs uv if missing, then runs the SelfMCP installer, which asks step by step where to
# install (a server over SSH, this machine as the server, or only this computer).
set -eu
UVX="$HOME/.local/bin/uvx"
if [ ! -x "$UVX" ]; then
  echo "Installing uv (Python tool runner) into ~/.local/bin ..."
  curl -LsSf https://astral.sh/uv/install.sh | sh >/dev/null
fi
# stdin is the pipe from curl: give the installer the terminal so it can ask its questions.
# --refresh-package: fetch the newest installer on every run, never a cached older one.
PYTHONWARNINGS=ignore exec "$UVX" --refresh-package selfmcp-installer \
  --from "git+https://github.com/AlexZai007/selfmcp#subdirectory=packages/installer" \
  selfmcp-install "$@" </dev/tty

#!/bin/sh
# First-boot setup, then hand over to systemd (PID 1).
set -eu
if [ -n "${FAKEVPS_ROOT_PASSWORD:-}" ]; then
  echo "root:${FAKEVPS_ROOT_PASSWORD}" | chpasswd
fi
[ -f /etc/ssh/ssh_host_ed25519_key ] || ssh-keygen -A >/dev/null
# Do not leak the password into PID 1's environment.
exec env -u FAKEVPS_ROOT_PASSWORD /sbin/init

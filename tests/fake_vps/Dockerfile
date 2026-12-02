# Fake "fresh Ubuntu 24.04 VPS" for provisioning tests (ARCHITECTURE §17.1).
# systemd as PID 1, sshd with password login (like a cloud image), no Docker yet:
# the provisioner must install everything itself. Run privileged, kind-style.
FROM ubuntu:24.04

ENV container=docker DEBIAN_FRONTEND=noninteractive

RUN apt-get update \
 && apt-get install -y --no-install-recommends \
      systemd systemd-sysv dbus openssh-server sudo curl ca-certificates \
      iptables iproute2 kmod gnupg lsb-release python3 less \
 && apt-get clean && rm -rf /var/lib/apt/lists/* \
 # units that cannot work inside a container
 && systemctl mask systemd-udevd.service systemd-udevd-kernel.socket \
      systemd-udevd-control.socket systemd-modules-load.service \
      sys-kernel-config.mount sys-kernel-debug.mount sys-kernel-tracing.mount \
      getty@tty1.service console-getty.service systemd-firstboot.service \
 && systemctl enable ssh.service \
 # host keys are generated on first boot, like a real VPS image
 && rm -f /etc/ssh/ssh_host_*

# Cloud images ship a drop-in that turns password login on; providers allow root.
COPY sshd-cloud.conf /etc/ssh/sshd_config.d/50-cloud-init.conf
COPY entrypoint.sh /usr/local/sbin/fakevps-entrypoint
RUN chmod 0755 /usr/local/sbin/fakevps-entrypoint

STOPSIGNAL SIGRTMIN+3
EXPOSE 22 80 443
ENTRYPOINT ["/usr/local/sbin/fakevps-entrypoint"]

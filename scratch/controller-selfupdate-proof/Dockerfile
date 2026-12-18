# Throwaway Linux SSH host for the SPIKE-1 self-update proof: systemd as PID 1,
# a user manager kept running by linger, sshd, Node 24 with npm.
FROM node:24-bookworm
RUN apt-get update && DEBIAN_FRONTEND=noninteractive apt-get install -y --no-install-recommends \
      systemd systemd-sysv dbus dbus-user-session libpam-systemd openssh-server ca-certificates curl \
    && rm -rf /var/lib/apt/lists/* \
    && useradd -m -s /bin/bash tester \
    && mkdir -p /var/lib/systemd/linger && touch /var/lib/systemd/linger/tester \
    && sed -i 's/^#\?Port .*/Port 2222/' /etc/ssh/sshd_config \
    && systemctl enable ssh
STOPSIGNAL SIGRTMIN+3
CMD ["/sbin/init"]

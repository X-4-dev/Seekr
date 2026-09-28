#!/bin/sh
# Authorise every public key mounted at /keys (the stack's, and PN's for the
# verify-claims run), with the ownership and modes sshd's StrictModes demands --
# a Windows bind mount cannot provide them, so they are copied in here.
set -e
cat /keys/*.pub > /home/box/.ssh/authorized_keys
mkdir -p /home/box/data/overflow
chown box:box /home/box/.ssh/authorized_keys /home/box/data /home/box/data/overflow
chmod 600 /home/box/.ssh/authorized_keys
exec /usr/sbin/sshd -D -e

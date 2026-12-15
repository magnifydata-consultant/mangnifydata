#!/usr/bin/env bash
# start the file/API stand-ins the remote-source tests need (SFTP, Azurite blob, fake-GCS), the same
# ones the sandbox used in Phases 1-3. PostgreSQL and MySQL come from the workflow's `services`.
set -euo pipefail

# SFTP on 2222
sudo apt-get update -qq && sudo apt-get install -y -qq openssh-server >/dev/null
sudo useradd -m sftpu 2>/dev/null || true
echo 'sftpu:Sftp-pass-351' | sudo chpasswd
sudo mkdir -p /run/sshd
printf 'Port 2222\nListenAddress 127.0.0.1\nSubsystem sftp internal-sftp\n' | sudo tee /etc/ssh/sshd_config.d/byod-ci.conf >/dev/null
sudo /usr/sbin/sshd

# Azurite blob on 10000, fake-gcs on 4443
npm install -g azurite >/dev/null 2>&1
nohup azurite-blob --blobHost 127.0.0.1 --blobPort 10000 --location "$(mktemp -d)" --skipApiVersionCheck --loose >/tmp/azurite.log 2>&1 &
docker run -d -p 4443:4443 fsouza/fake-gcs-server -scheme http -host 0.0.0.0 -port 4443 -backend memory >/dev/null

# allow the local stand-ins through the SSRF guard for the test run only
echo "BYOD_ALLOW_INTERNAL_HOSTS=127.0.0.1, localhost, ::1" >> "${GITHUB_ENV:-/dev/null}"

for i in $(seq 20); do (exec 3<>/dev/tcp/127.0.0.1/2222) 2>/dev/null && (exec 3<>/dev/tcp/127.0.0.1/10000) 2>/dev/null && break; sleep 1; done
echo "stand-ins up"

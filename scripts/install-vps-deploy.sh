#!/usr/bin/env bash
# Install the vps-deploy host helper from a reviewed, immutable toolkit checkout.
# Provisioning (users, registries, sudoers, authorized_keys, deployment roots)
# remains an explicit operator step documented in docs/vps-deployment.md.
set -euo pipefail

if [[ ${EUID} -ne 0 ]]; then
  echo "vps-deploy install must run as root" >&2
  exit 1
fi

source_root=${1:-}
if [[ -z ${source_root} || ! -f ${source_root}/scripts/vps_deploy_host.py ]]; then
  echo "usage: install-vps-deploy.sh <verified-toolkit-checkout>" >&2
  exit 2
fi

if ! /usr/bin/python3 -I -c 'import sys; sys.exit(sys.version_info < (3, 11))' 2>/dev/null; then
  echo "Python 3.11 or later is required at /usr/bin/python3" >&2
  exit 10
fi
if ! /usr/bin/python3 -I -c 'import yaml' 2>/dev/null; then
  echo "PyYAML is required for /usr/bin/python3; install the distribution package python3-yaml" >&2
  exit 10
fi
if ! /usr/bin/docker compose version >/dev/null 2>&1; then
  echo "Docker Engine with the Compose v2 plugin is required" >&2
  exit 10
fi
if [[ ! -f /opt/runtime-secrets/scripts/runtime_secrets_cli.py ]]; then
  echo "warning: the DEVOPS-007 runtime-secrets helper is not installed; stacks with runtimeSecrets cannot deploy" >&2
fi

install -d -o root -g root -m 0755 /opt/vps-deploy /opt/vps-deploy/bin /opt/vps-deploy/scripts \
  /opt/vps-deploy/scripts/vps_deploy /opt/vps-deploy/scripts/runtime_secrets
install -o root -g root -m 0644 "${source_root}/scripts/vps_deploy_host.py" "${source_root}/scripts/toolkit_common.py" \
  "${source_root}/scripts/strict_yaml.py" /opt/vps-deploy/scripts/
install -o root -g root -m 0644 "${source_root}"/scripts/vps_deploy/*.py /opt/vps-deploy/scripts/vps_deploy/
install -o root -g root -m 0644 "${source_root}"/scripts/runtime_secrets/*.py /opt/vps-deploy/scripts/runtime_secrets/
install -o root -g root -m 0755 "${source_root}/scripts/vps-deploy-ssh.sh" /opt/vps-deploy/bin/vps-deploy-ssh

install -d -o root -g root -m 0755 /etc/vps-deploy /etc/vps-deploy/stacks
install -o root -g root -m 0644 "${source_root}/systemd/vps-deploy-stack@.service" /etc/systemd/system/
/usr/bin/systemctl daemon-reload

echo "Installed vps-deploy. Register stacks, deploy users, sudoers rules and keys before the first deployment."

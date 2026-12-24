#!/usr/bin/env bash
set -euo pipefail

if [[ ${EUID} -ne 0 ]]; then
  echo "runtime-secrets install must run as root" >&2
  exit 1
fi

source_root=${1:-}
if [[ -z ${source_root} || ! -f ${source_root}/scripts/runtime_secrets_cli.py ]]; then
  echo "usage: install-runtime-secrets.sh <verified-toolkit-checkout>" >&2
  exit 2
fi

if ! /usr/bin/python3 -I -c 'import sys; sys.exit(sys.version_info < (3, 11))' 2>/dev/null; then
  echo "Python 3.11 or later is required at /usr/bin/python3" >&2
  exit 10
fi

doppler_version=$(/usr/local/bin/doppler --version 2>/dev/null | grep -Eo '[0-9]+\.[0-9]+\.[0-9]+' | head -n1 || true)
if [[ ${doppler_version} != 3.77.0 ]]; then
  echo "Doppler CLI 3.77.0 must be installed and signature/checksum verified" >&2
  exit 10
fi

install -d -o root -g root -m 0755 /opt/runtime-secrets/scripts/runtime_secrets
install -o root -g root -m 0755 "${source_root}/scripts/runtime_secrets_cli.py" /opt/runtime-secrets/scripts/
install -o root -g root -m 0644 "${source_root}/scripts/toolkit_common.py" /opt/runtime-secrets/scripts/
install -o root -g root -m 0644 "${source_root}"/scripts/runtime_secrets/*.py /opt/runtime-secrets/scripts/runtime_secrets/

install -d -o root -g root -m 0755 /etc/runtime-secrets/instances /etc/runtime-secrets/manifests
install -o root -g root -m 0644 "${source_root}"/systemd/*.service /etc/systemd/system/
install -o root -g root -m 0644 "${source_root}/systemd/runtime-secrets-tmpfs.mount" \
  '/etc/systemd/system/run-runtime\x2dsecrets.mount'
/usr/bin/systemctl daemon-reload

echo "Installed runtime-secrets helper. Provision service identities and instance files before enabling units."

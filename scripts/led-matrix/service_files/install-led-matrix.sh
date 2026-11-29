#!/usr/bin/env bash
set -euo pipefail

if [[ "${EUID}" -ne 0 ]]; then
    printf 'Run this installer with sudo in an interactive terminal.\n' >&2
    exit 1
fi
stage="${1:?Missing staging directory}"
app="${2:-/opt/led_matrix}"
config_dir="${3:-/etc/led-matrix}"
state_dir="${4:-/var/lib/led-matrix}"
runtime_config="${config_dir}/led_matrix_display_config.yaml"
mkdir -p "${app}" "${config_dir}" "${state_dir}"
backup="${state_dir}/backups/$(date +%Y%m%d-%H%M%S)"
mkdir -p "${backup}"
chmod 700 "${backup}"
cp -a "${app}" "${backup}/app"
if [[ -f "${runtime_config}" ]]; then
    cp -a "${runtime_config}" "${backup}/config.yaml"
fi
if [[ -f /etc/systemd/system/led-matrix-web.service ]]; then
    cp -a /etc/systemd/system/led-matrix-web.service "${backup}/led-matrix-web.service"
fi
mkdir -p "${backup}/spotify-caches"
chmod 700 "${backup}/spotify-caches"
for cache in "${config_dir}"/spotify_token_* "${config_dir}"/.spotify_token_*; do
    if [[ -f "${cache}" ]]; then
        cp -a "${cache}" "${backup}/spotify-caches/"
    fi
done
printf 'Deployment backup: %s\n' "${backup}"
if [[ -f "${runtime_config}" ]]; then
    source_config="${runtime_config}"
elif [[ -f "${state_dir}/led_matrix_display_config.yaml" ]]; then
    source_config="${state_dir}/led_matrix_display_config.yaml"
else
    source_config="${stage}/led_matrix_display_config.yaml"
fi
env PYTHONDONTWRITEBYTECODE=1 python3 - "${stage}" "${source_config}" "${config_dir}" "${state_dir}" <<'PY'
import json
import math
import re
import subprocess
import sys
import time
from pathlib import Path
sys.path.insert(0, sys.argv[1])
from led_matrix_display import load_config, SpotifyBackoff
from flask import Flask
from spotipy.cache_handler import CacheFileHandler, MemoryCacheHandler
import requests
import yaml
for filename in ('led_matrix_display.py', 'led_matrix_web.py'):
    path = Path(sys.argv[1]) / filename
    compile(path.read_text(), str(path), 'exec')
cfg = load_config(sys.argv[2])
source_cfg = yaml.safe_load(Path(sys.argv[2]).read_text()) or {}
if not source_cfg.get('spotify', {}).get('backoff_path'):
    destination = Path(sys.argv[3])
    cfg['spotify']['backoff_path'] = str(
        Path(sys.argv[4]) / 'spotify_backoff.json'
        if destination == Path('/etc/led-matrix') else destination / '.spotify_backoff.json'
    )
print('Staged code, dependencies and configuration validated')
history = subprocess.run(
    ['journalctl', '-u', 'led-matrix-web', '-n', '1000', '-o', 'json', '--no-pager'],
    capture_output=True, text=True, timeout=10, check=True,
)
retry_at = 0.0
for line in history.stdout.splitlines():
    try:
        record = json.loads(line)
        match = re.search(r'backing off for ([0-9.]+)s', record.get('MESSAGE', ''))
        if match:
            deadline = int(record['__REALTIME_TIMESTAMP']) / 1_000_000 + float(match.group(1))
            if math.isfinite(deadline):
                retry_at = max(retry_at, deadline)
    except (ValueError, KeyError, TypeError):
        continue
remaining = retry_at - time.time()
if remaining > 0:
    backoff_path = cfg['spotify']['backoff_path']
    SpotifyBackoff(backoff_path).defer(remaining + 3)
    if json.loads(Path(backoff_path).read_text())['retry_at'] < retry_at:
        raise RuntimeError('Could not preserve the Spotify cooldown; installation aborted')
    print('Preserved existing Spotify cooldown: %.0f seconds remaining' % remaining)
PY
if [[ ! -f "${runtime_config}" ]]; then
    install -o root -g daemon -m 660 "${source_config}" "${runtime_config}"
fi
rm -f "${app}/led_matrix_display_config.yaml"
rsync -a --exclude='led_matrix_display_config.yaml' --exclude='.spotify_token_*' \
    --exclude='spotify_token_*' --exclude='*.token' --exclude='.spotify_backoff.json' \
    "${stage}/" "${app}/"
chown -R root:root "${app}"
find "${app}" -type d -exec chmod 755 {} \;
find "${app}" -type f -exec chmod 644 {} \;
chown root:daemon "${config_dir}" "${state_dir}" "${runtime_config}"
chmod 2770 "${config_dir}" "${state_dir}"
chmod 660 "${runtime_config}"
find "${config_dir}" -maxdepth 1 -type f \( -name 'spotify_token_*' -o -name '.spotify_token_*' \) \
    -exec chown root:daemon {} \; -exec chmod 660 {} \;
find "${state_dir}" -maxdepth 1 -type f -exec chown root:daemon {} \; -exec chmod 660 {} \;
install -o root -g root -m 644 "${app}/service_files/led-matrix-web.service" /etc/systemd/system/led-matrix-web.service
systemctl daemon-reload
systemctl enable led-matrix-web
systemctl restart led-matrix-web
systemctl is-active --quiet led-matrix-web
cache_count=0
for cache in "${config_dir}"/spotify_token_* "${config_dir}"/.spotify_token_*; do
    if [[ -f "${cache}" ]]; then
        cache_count=$((cache_count + 1))
        printf 'Spotify cache available: %s\n' "${cache}"
    fi
done
if (( cache_count == 0 )); then
    printf 'WARNING: no Spotify cache files are present; accounts require reconnection.\n' >&2
fi
systemctl status led-matrix-web --no-pager -l
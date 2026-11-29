# SpotiBird LED Matrix

A Raspberry Pi RGB LED matrix display for Spotify album and podcast artwork, image uploads, and local slideshows. A lightweight Flask web interface and HTTP API control the display without requiring a separate frontend build.

The hardware configuration targets a 64 x 64 RGB panel with an Adafruit RGB Matrix Bonnet. Panel dimensions, mapping, brightness, orientation, and image fitting are configurable.

## Project in Action

Real photographs of the display running on a tabletop, not simulator screenshots.

<img src="images/led-matrix-neon-scene.jpeg" alt="RGB LED matrix displaying a vivid neon-colored scene on a tabletop above stacked books" width="440">

The panel displays a colorful scene with cyan, magenta, and orange detail. Individual LEDs are visible in the photograph.

<img src="images/led-matrix-artwork-wide.jpeg" alt="Full view of the LED panel showing artwork with dark shapes and pale blue highlights" width="440">

Full-panel view with the tabletop setup visible.

Photos show the physical display output; they do not identify whether an image came from Spotify or an upload. Camera exposure can make LED colors and brightness look different from the panel in person.

## Features

- Watch one Spotify profile or all configured profiles, with a separate token cache for each.
- In all-profile mode, the most recently observed playback start/resume takes priority. Changing songs alone does not steal priority; the default profile breaks startup ties.
- Display track or podcast episode artwork, with artwork caching and retries.
- Upload images from the browser or another application, such as [TitPi](https://renanm.com/blog/titpi-ai-bird-feeder/).
- Automatically clear uploads after a configurable timeout: 30 seconds by default, or `0` to disable expiry.
- Respect Spotify rate limits with a shared, persistent cooldown across profiles.
- Display local images and slideshows through the CLI, or preview using Tkinter simulation.

Spotify polling is not instantaneous: active polling has an effective minimum of 15 seconds, and idle polling 30 seconds. Spotify app access rules and quotas still apply.

## Project Files

| File | Purpose |
| --- | --- |
| [led_matrix_display.py](led_matrix_display.py) | Hardware/simulation renderer, Spotify engine, image and slideshow CLI |
| [led_matrix_web.py](led_matrix_web.py) | Flask server, API, OAuth, upload timer, configuration persistence |
| [index.html](index.html) | Browser interface, served directly by Flask |
| [led_matrix_display_config.yaml.example](led_matrix_display_config.yaml.example) | Configuration template |
| [deploy_led_matrix.sh](deploy_led_matrix.sh) | Stage files over SSH; optionally install/restart the service |
| [service_files/install-led-matrix.sh](service_files/install-led-matrix.sh) | Backup, preflight, installation, and service activation |
| [service_files/led-matrix-web.service](service_files/led-matrix-web.service) | systemd service template |
| [test_led_matrix_spotify.py](test_led_matrix_spotify.py) | Mocked playback, OAuth, upload timer, and deployment regression tests |
| [FUTURE_RELEASE.md](FUTURE_RELEASE.md) | Future appliance/provisioning roadmap, not implemented features |

## Local Preview

Use Python 3.9 or newer. Tkinter and a graphical desktop are required for simulation; simulation is not a headless mode.

Run from this directory:

```sh
python3 -m venv .venv
source .venv/bin/activate
python3 -m pip install -r requirements_led_matrix_web.txt
cp -n led_matrix_display_config.yaml.example led_matrix_display_config.yaml
```

Edit the YAML before starting. For an image-only preview, set `spotify.client_id` and `spotify.client_secret` to empty strings so the template placeholders do not trigger Spotify startup.

```sh
python3 led_matrix_web.py --simulate --host 127.0.0.1 --port 5000 \
  --config led_matrix_display_config.yaml
```

Open `http://127.0.0.1:5000/`. If that port is occupied on macOS, use `--port 5001` and open the corresponding URL. macOS Python installations may require a matching Tkinter package from their distributor.

## Raspberry Pi Setup

Install the panel and power supply according to the hardware manufacturer's instructions. The `adafruit-hat-pwm` mapping requires the appropriate Bonnet jumper modification; do not assume it matches an unmodified board.

The hardware renderer uses [hzeller/rpi-rgb-led-matrix](https://github.com/hzeller/rpi-rgb-led-matrix), which is built separately and is not installed by the Python requirements files. Follow its current hardware and Python-binding instructions. The repository's documented build commands are:

```sh
git clone https://github.com/hzeller/rpi-rgb-led-matrix.git
cd rpi-rgb-led-matrix
make build-python PYTHON="$(command -v python3)"
sudo make install-python PYTHON="$(command -v python3)"
```

Install build prerequisites from that project's instructions. Also ensure `rsync`, the web requirements, and the `rgbmatrix` binding are available on the Pi. The supplied systemd service uses **`/usr/bin/python3`**, not the local preview virtual environment:

```sh
/usr/bin/python3 -c 'import flask, PIL, yaml, spotipy, requests, rgbmatrix; print("Dependencies OK")'
```

On externally managed Raspberry Pi OS Python installations, use supported OS packages or an explicitly configured virtual environment and adjust the service interpreter accordingly. Do not bypass package-manager protections just to make `pip` succeed. The deployment script's optional `--web` and `--install` flags use `pip3` and are not a universal bootstrap for current Raspberry Pi OS releases.

### Configuration

Copy the example YAML, set panel options, and configure a Spotify app. For the installed service, use absolute, distinct cache paths:

```yaml
spotify:
  client_id: "YOUR_SPOTIFY_CLIENT_ID"
  client_secret: "YOUR_SPOTIFY_CLIENT_SECRET"
  redirect_uri: "http://127.0.0.1:8888/callback"
  default_account: "renan"
  watch_account: "all"
  poll_interval: 15
  idle_poll_interval: 30
  accounts:
    renan:
      cache_path: "/etc/led-matrix/spotify_token_renan"
    anna:
      cache_path: "/etc/led-matrix/spotify_token_anna"
display:
  image_timeout_seconds: 30
```

This is a partial configuration example; retain the template's `matrix` and other display settings. Profile names are arbitrary but must match API requests. The template uses `renan` and `wife`; rename them if needed.

### Deploy

Review `PI_HOST` and `PI_USER` in [deploy_led_matrix.sh](deploy_led_matrix.sh) for your environment. From this directory:

```sh
./deploy_led_matrix.sh            # Staging only; running service is unchanged
./deploy_led_matrix.sh --service  # Install staged files and restart the service
```

The first installation needs an edited configuration. Review the staged YAML on the Pi before service activation; existing staging files are intentionally not overwritten by a local configuration copy. Enter the sudo password directly in the SSH terminal when prompted.

| Installed path | Contents |
| --- | --- |
| `/opt/led_matrix` | Application |
| `/etc/led-matrix/led_matrix_display_config.yaml` | Runtime configuration and Spotify credentials |
| `/etc/led-matrix/spotify_token_*` | Recommended token cache locations |
| `/var/lib/led-matrix` | State, including the default production Spotify cooldown |
| `/var/lib/led-matrix/backups/<timestamp>` | Deployment backups |

The installer preserves an existing runtime YAML, including its callback URI. It excludes standard token filenames from application synchronization and backs up matching `spotify_token_*` and `.spotify_token_*` files in `/etc/led-matrix`. Custom cache names/locations are **not comprehensively inventoried or backed up** by that token-backup loop.

Installation checks code/configuration/dependencies, preserves detected cooldowns, and checks that systemd reports the service active. It does **not** implement automatic rollback or prove Spotify authentication and physical display health.

## Spotify Authorization

Create an app in the [Spotify Developer Dashboard](https://developer.spotify.com/dashboard), register the exact redirect URI, and satisfy Spotify's current development-mode account access requirements. Requested scopes are `user-read-currently-playing` and `user-read-playback-state`.

Plain LAN HTTP callbacks are not suitable for fresh Spotify authorization. For a Pi callback configured as `http://127.0.0.1:8888/callback`, run this on your Mac or other browser machine:

```sh
PI_HOST="your-pi-hostname-or-ip"
PI_USER="your-pi-ssh-user"
ssh -N -o ExitOnForwardFailure=yes -o ConnectTimeout=10 \
  -L 127.0.0.1:8888:127.0.0.1:5000 "${PI_USER}@${PI_HOST}"
```

1. Keep the tunnel open and visit `http://127.0.0.1:8888/`.
2. Select a profile and start Spotify, or use its Connect/Reconnect control.
3. Follow the authorization link and approve in the **same browser session**.
4. For a second profile, use Spotify's "Not you?" link and sign in as that person.
5. Verify `/api/status`, then play something and confirm artwork on the panel.

Do not initiate OAuth with curl and complete it in an unrelated browser session. The callback requires the session-bound `state`; changing from a LAN hostname to loopback also changes cookie scope. Pending authorization expires after 10 minutes and is lost on server restart. Do not change configuration or restart midway through authorization.

The tunnel is only needed for this loopback authorization flow. Normal LAN control uses `http://<pi-host>:5000/`.

## HTTP API

Set your base URL:

```sh
BASE_URL="http://your-pi-hostname-or-ip:5000"
```

| Method | Endpoint | Request / behavior |
| --- | --- | --- |
| GET | `/api/status` | Mode, artwork/track metadata, uptime, upload time remaining, Spotify profile states and cooldown |
| POST | `/api/mode/off` | Stop current mode and clear the display |
| POST | `/api/mode/spotify` | Optional JSON `account`: configured profile name or literal `all` |
| POST | `/api/upload` | Multipart `file`, optional `display_seconds` |
| GET | `/api/spotify/accounts` | Profile names, default, runtime watch selection, connection states |
| POST | `/api/spotify/connect` | JSON `account`; creates browser-bound authorization, not immediate login |
| GET | `/api/config` | Configuration as JSON, with Spotify client secret masked |
| POST | `/api/config` | Partial JSON update, validated and atomically saved to YAML |
| GET | `/callback` | Spotify browser callback; not a manually invoked control endpoint |

### Status and Playback

```sh
curl --fail-with-body --max-time 10 "$BASE_URL/api/status"
curl --fail-with-body --max-time 10 "$BASE_URL/api/spotify/accounts"

curl --fail-with-body --max-time 15 -X POST "$BASE_URL/api/mode/spotify" \
  -H 'Content-Type: application/json' -d '{"account":"all"}'

curl --fail-with-body --max-time 15 -X POST "$BASE_URL/api/mode/spotify" \
  -H 'Content-Type: application/json' -d '{"account":"anna"}'

curl --fail-with-body --max-time 15 -X POST "$BASE_URL/api/mode/off"
```

An empty body or `{}` on `/api/mode/spotify` restores the last runtime watch selection. A successful start response can include `missing_accounts`; starting a worker is not proof every profile's token is valid. Check the engine states in `/api/status`.

### Uploads and [TitPi](https://renanm.com/blog/titpi-ai-bird-feeder/)

```sh
curl --fail-with-body --max-time 30 -X POST "$BASE_URL/api/upload" \
  -F 'file=@/absolute/path/to/image.png' -F 'display_seconds=60'

curl --fail-with-body --max-time 30 -X POST "$BASE_URL/api/upload" \
  -F 'file=@/absolute/path/to/image.png' -F 'display_seconds=0'
```

Accepted extensions: PNG, JPG/JPEG, BMP, GIF, and WebP. Requests are capped at 16 MiB and image contents are validated. GIF upload does not provide animated playback.

`display_seconds` accepts a finite number from `0` to `86400`. Omit it to use `display.image_timeout_seconds`. Uploads replace the current display mode. Expiry clears the display and sets mode to `off`; **it does not restart Spotify**. A replacement image, Spotify start, or manual stop cancels the previous upload timer.

For [TitPi](https://renanm.com/blog/titpi-ai-bird-feeder/) or another automation client, send the image as multipart field `file`. To resume Spotify after the upload, explicitly POST `/api/mode/spotify` with `{}` or `{"account":"all"}`. This keeps client-owned restore behavior separate from server-owned auto-clear.

### Settings

```sh
curl --fail-with-body --max-time 10 "$BASE_URL/api/config"

curl --fail-with-body --max-time 15 -X POST "$BASE_URL/api/config" \
  -H 'Content-Type: application/json' \
  -d '{"display":{"image_timeout_seconds":45}}'
```

Settings mappings merge, but `spotify.accounts` replaces the account list. Changing accounts, Spotify credentials, or callback URI stops Spotify and resets pending authorization. The cooldown path cannot be changed through the web interface. Matrix hardware changes may require a service restart to take effect.

### Responses and Access Control

- `200`: request accepted; inspect the JSON and subsequent status for runtime results.
- `202`: authorization required; response contains `auth_url`, `account`, and `state`.
- `400`: invalid input/configuration or failed start/connect request.
- `401`: web password required, when configured.
- `403`: a POST supplied an Origin different from the server origin.
- `409`: a display worker could not stop safely.
- `413`: request exceeds the upload limit.
- `500`: server/configuration persistence failure.

The UI/API are unauthenticated by default. Use a trusted LAN; do not expose this Flask server directly to the Internet. Optional HTTP Basic authentication uses `LED_MATRIX_WEB_PASSWORD` (the implementation checks the password, not a fixed username).

For systemd, set that variable in `/etc/led-matrix/web.env`, restrict the file to root, and restart the service. Keep the password out of Git and shell history. With curl, `--user led-matrix` prompts for the password instead of putting it in the command. Basic authentication over plain HTTP is not encrypted; use an SSH tunnel or HTTPS proxy on untrusted networks.

## CLI

From this directory, with dependencies installed:

```sh
python3 led_matrix_display.py --simulate image "/path/with spaces/photo.png"
python3 led_matrix_display.py --simulate slideshow "/path/to/pictures" --interval 8
python3 led_matrix_display.py --simulate spotify --account renan
python3 led_matrix_display.py --help
python3 led_matrix_web.py --help
```

For hardware, omit `--simulate` and use the privileges required by the driver. Stop the systemd service before running a hardware CLI process; two processes must not own the same matrix. Prefer the web flow above for initial Spotify authorization.

## Operations and Troubleshooting

Run on the Pi:

```sh
sudo systemctl status led-matrix-web --no-pager
sudo journalctl -u led-matrix-web -n 100 --no-pager
sudo systemctl restart led-matrix-web
curl --fail-with-body --max-time 10 http://127.0.0.1:5000/api/status
```

Do not post raw OAuth callback logs: they can contain authorization codes and state values.

| Symptom | Check |
| --- | --- |
| `auth_required` | Reconnect the affected profile using the same-browser loopback flow |
| `forbidden` | Spotify app/user access and authorization; do not assume the app disappeared |
| `retry_after` above zero | Wait for the shared cooldown; repeated retries/restarts are not a workaround |
| `paused` | API query succeeded, but that profile is not playing; start playback to test artwork |
| `Couldn't write token to cache` | Check actual process UID/GID and file/directory permissions; renewed tokens may work in memory but fail to persist |
| Upload disappears after 30 seconds | Default auto-clear; change settings or supply `display_seconds` |
| Mode says `off` but panel stays lit | Software status is not physical verification; inspect renderer/hardware behavior |

The matrix driver can drop privileges after startup even though systemd declares `User=root`. A previously observed process ran as UID/GID 1 (`daemon`). Token caches must remain writable by the **actual runtime identity**, not merely readable by root. Inspect metadata without printing token contents:

```sh
pid=$(systemctl show led-matrix-web -p MainPID --value)
awk '/^(Uid|Gid|Groups):/' "/proc/$pid/status"
sudo stat -c '%A %a %U:%G %n' /etc/led-matrix \
  /etc/led-matrix/spotify_token_anna /etc/led-matrix/spotify_token_renan
```

The token-cache write warning remains an operational issue pending permission verification; do not delete caches or blindly reauthorize to fix it.

### Manual Rollback

The installer prints its backup directory. Inspect that backup before restoration. There is no automatic rollback. To restore application code only, run on the Pi and replace the placeholder:

```sh
BACKUP="/var/lib/led-matrix/backups/REPLACE_WITH_TIMESTAMP"
sudo test -d "$BACKUP/app"
sudo systemctl stop led-matrix-web
sudo rsync -a --exclude='led_matrix_display_config.yaml' \
  --exclude='spotify_token_*' --exclude='.spotify_token_*' \
  --exclude='*.token' --exclude='.spotify_backoff.json' \
  "$BACKUP/app/" /opt/led_matrix/
sudo systemctl start led-matrix-web
sudo systemctl status led-matrix-web --no-pager
```

Run each command only if the preceding one succeeds. This intentionally uses no `--delete`. Restore configuration or the saved service unit only after reviewing their differences; unit restoration also requires `systemctl daemon-reload`. Do not overwrite newer valid tokens with older backup tokens. Validate the API and physical display after any rollback.

## Validation and Publishing

```sh
python3 -B -m unittest -q test_led_matrix_spotify
bash -n deploy_led_matrix.sh
bash -n service_files/install-led-matrix.sh
git diff --check
git status --short
```

The tests mock Spotify, token exchange, and hardware. Passing tests do not prove live authentication, writable production caches, panel wiring, or a successful physical clear. Live two-profile playback was verified separately; test it again after operational changes.

Before publishing, exclude real YAML configuration, token caches, environment files, logs, virtual environments, and backups from Git. Check `git diff --cached` before committing. The configuration example contains placeholders; actual credentials belong only in private runtime configuration. If a secret was previously committed, ignoring its file does not remove it from history: revoke/rotate the secret and address the history separately.
#!/usr/bin/env python3
"""
LED Matrix Web Controller
=========================
Single-file Flask web server that controls the LED matrix display through
a browser UI and REST API.

Imports helpers from led_matrix_display.py — that file is NOT modified.

Start:
    sudo python3 led_matrix_web.py
    sudo python3 led_matrix_web.py --simulate    # Tkinter preview, no hardware
    sudo python3 led_matrix_web.py --config path/to/config.yaml
    sudo python3 led_matrix_web.py --port 8080

Web UI:  http://<pi-ip>:5000/

REST API
--------
GET  /api/status               Current mode and state
POST /api/mode/off             Stop / clear screen
POST /api/mode/spotify         Start Spotify  {"account": "name"} (optional)
POST /api/upload               Upload image (multipart: "file", optional "display_seconds")
GET  /api/spotify/accounts     List configured accounts
GET  /api/config               Full config as JSON (client_secret masked)
POST /api/config               Partial-update config and write to YAML
GET  /callback                 Spotify OAuth redirect handler (auto-sets up auth)
"""

import argparse
import copy
import io
import json
import logging
import math
import os
import secrets
import re as _re
import sys
import threading
import time
from pathlib import Path
from typing import Optional
from urllib.parse import urlsplit

import yaml
from PIL import Image

# ── Capture Retry-After from the rate-limit warning message ────────────────
# Spotify logs "Retry will occur after: N s" before raising.  Capture that
# value so we can back off for the amount Spotify actually asked for.
class _SpotifyRateLimitCapture(logging.Filter):
    retry_after: float = 0.0

    def filter(self, record: logging.LogRecord) -> bool:
        msg = record.getMessage()
        m = _re.search(r'Retry will occur after:\s*(\d+)', msg, _re.I)
        if m:
            _SpotifyRateLimitCapture.retry_after = float(m.group(1))
            log.debug('Captured Spotify retry delay from log: %ss', m.group(1))
        return True

_spotipy_rate_filter = _SpotifyRateLimitCapture()
for name in (
    '',
    'spotipy',
    'requests',
    'requests.packages',
    'requests.packages.urllib3',
    'requests.packages.urllib3.util',
    'requests.packages.urllib3.util.retry',
    'urllib3',
    'urllib3.util',
    'urllib3.util.retry',
):
    logging.getLogger(name).addFilter(_spotipy_rate_filter)
# ─────────────────────────────────────────────────────────────────────────────

# ── Import helpers from the original display module ───────────────────────────
sys.path.insert(0, str(Path(__file__).parent))
from led_matrix_display import (
    DEFAULT_CONFIG,
    MatrixDisplay,
    SpotifyPoller,
    SpotifyBackoff,
    SpotifyPlayback,
    _SPOTIFY_OK,
    _deep_merge,
    _fit,
    _transition_cfg,
    apply_transition,
    load_config,
    run_spotify_playback,
    atomic_write,
    validate_config,
)

# ── Optional: Flask ────────────────────────────────────────────────────────────
try:
    from flask import Flask, jsonify, redirect, request, session
    _FLASK_OK = True
except ImportError:
    _FLASK_OK = False

log = logging.getLogger(__name__)

_ALLOWED_EXTENSIONS = frozenset({'.png', '.jpg', '.jpeg', '.bmp', '.gif', '.webp'})


def _is_invalid_grant_error(exc: Exception) -> bool:
    text = str(exc).lower()
    return 'invalid_grant' in text or 'refresh token' in text and 'expired' in text


def _discard_token_cache(cache_path: str):
    if not cache_path:
        return
    try:
        p = Path(cache_path)
        if p.exists():
            p.unlink()
            log.warning("Removed stale Spotify token cache: %s", cache_path)
    except Exception as err:
        log.warning("Could not remove stale token cache %s: %s", cache_path, err)


def _allowed_file(filename: str) -> bool:
    return Path(filename).suffix.lower() in _ALLOWED_EXTENSIONS


# ─────────────────────────────────────────────────────────────────────────────
# DisplayController
# ─────────────────────────────────────────────────────────────────────────────

class DisplayController:
    """Thread-safe controller that drives the LED matrix from the web server."""

    def __init__(self, cfg: dict, simulate: bool = False):
        self.cfg = cfg
        self.simulate = simulate
        self._display = MatrixDisplay(cfg, simulate=simulate)
        self._lock = threading.Lock()
        self._stop_event = threading.Event()
        self._thread: Optional[threading.Thread] = None
        self._pollers: list = []
        self._spotify_engine = None
        self._spotify_backoff = SpotifyBackoff(cfg['spotify'].get('backoff_path', ''))
        self._image_timer: Optional[threading.Timer] = None
        self._image_generation = 0
        self._image_deadline: Optional[float] = None

        # State exposed to the API
        self.mode: str = 'off'
        self.current_track: dict = {}
        self.current_image_name: str = ''
        self.started_at: float = time.time()
        self.mode_changed_at: float = time.time()

        # account_name -> (SpotifyOAuth, account_arg) for in-progress OAuth
        self._pending_auth: dict = {}
        # account_name -> SpotifyOAuth with correct redirect_uri, ready for polling
        self._auth_objects: dict = {}
        self.watch_account = cfg['spotify'].get('watch_account') or 'all'
        self._profile_status = {}

    # ── internal ───────────────────────────────────────────────────────────────

    def _stop_current(self):
        """Signal the running mode thread to stop, then wait for it."""
        self._stop_event.set()
        if self._thread and self._thread.is_alive():
            self._thread.join(timeout=10)
            if self._thread.is_alive():
                raise RuntimeError('Previous display worker is still stopping; try again shortly')
        self._stop_event.clear()
        self._thread = None
        self._pollers = []
        self._spotify_engine = None

    def _set_mode(self, mode: str, image_name: str = '', track: Optional[dict] = None):
        if self._image_timer is not None:
            self._image_timer.cancel()
        self._image_timer = None
        self._image_deadline = None
        self._image_generation += 1
        self.mode = mode
        self.current_image_name = image_name
        self.current_track = track or {}
        self.mode_changed_at = time.time()

    # ── public API ──────────────────────────────────────────────────────────────

    def stop(self):
        """Stop current mode and clear the display."""
        with self._lock:
            self._stop_current()
            self._display.clear()
            self._set_mode('off')

    def show_image(self, img: Image.Image, name: str = 'image', prev_img=None,
                   display_seconds: Optional[float] = None):
        """Display an image immediately, stopping any running mode."""
        with self._lock:
            timeout = self.cfg['display'].get('image_timeout_seconds', 30) if display_seconds is None else display_seconds
            if (isinstance(timeout, bool) or not isinstance(timeout, (int, float)) or
                    not math.isfinite(timeout) or not 0 <= timeout <= 86400):
                raise ValueError('display_seconds must be a finite number between 0 and 86400')
            self._stop_current()
            t = _transition_cfg(self.cfg)
            fitted = _fit(img, self._display, self.cfg)
            apply_transition(self._display, prev_img, fitted,
                             transition=t['transition'],
                             duration=t['transition_duration'],
                             fps=t['transition_fps'])
            self._set_mode('image', image_name=name)
            if timeout > 0:
                self._image_deadline = time.monotonic() + timeout
                self._image_timer = threading.Timer(timeout, self._expire_image,
                                                     args=(self._image_generation,))
                self._image_timer.daemon = True
                self._image_timer.start()
            return timeout

    def _expire_image(self, generation: int):
        with self._lock:
            if self.mode != 'image' or generation != self._image_generation:
                return
            try:
                self._display.clear()
                self._set_mode('off')
                log.info('Uploaded image expired; display cleared')
            except Exception:
                log.exception('Could not clear expired uploaded image')

    def start_spotify(self, account: Optional[str] = None,
                       redirect_uri: Optional[str] = None) -> dict:
        """
        Start Spotify mode.

        redirect_uri: use the web server's own callback URL so the browser
                      redirect lands back here (not localhost:8888).

        Returns:
          {'status': 'started', 'account': name}
          {'status': 'auth_required', 'auth_url': '...', 'account': name}
          {'status': 'error', 'message': '...'}
        """
        if not _SPOTIFY_OK:
            return {'status': 'error', 'message': 'spotipy / requests not installed'}

        sp_cfg = self.cfg['spotify']
        if not sp_cfg.get('client_id') or not sp_cfg.get('client_secret'):
            return {'status': 'error', 'message': 'Spotify credentials not configured — open Settings'}

        accounts = sp_cfg.get('accounts', {})
        watch = account or sp_cfg.get('watch_account') or 'all'
        if not isinstance(watch, str):
            return {'status': 'error', 'message': 'Account must be a profile name or all'}
        names = list(accounts) if watch == 'all' else [watch]
        if not names or any(name not in accounts for name in names):
            return {'status': 'error', 'message': 'Select a configured Spotify profile'}
        self.watch_account = watch
        auths = {}
        missing = []
        for name in names:
            auth = self._make_auth(name, redirect_uri)
            try:
                cached = auth.cache_handler.get_cached_token()
                scope = set((cached or {}).get('scope', '').split())
                if cached and set(SpotifyPoller._SCOPE.split()) <= scope:
                    auths[name] = auth
                    self._profile_status[name] = 'connected'
                else:
                    missing.append(name)
                    self._profile_status[name] = 'auth_required'
            except Exception:
                missing.append(name)
                self._profile_status[name] = 'cache_error'
        if not auths:
            return self.connect_spotify(missing[0], redirect_uri, watch=watch)
        try:
            self._launch_spotify_thread(auths)
        except RuntimeError as exc:
            return {'status': 'error', 'message': str(exc)}
        self._auth_objects = auths
        return {'status': 'started', 'account': ', '.join(auths), 'missing_accounts': missing}

    def _make_auth(self, name, redirect_uri=None, memory=False):
        from spotipy.oauth2 import SpotifyOAuth
        from spotipy.cache_handler import CacheFileHandler, MemoryCacheHandler
        sp_cfg = self.cfg['spotify']
        handler = MemoryCacheHandler() if memory else CacheFileHandler(
            cache_path=sp_cfg['accounts'][name].get('cache_path', f'.spotify_token_{name}'))
        return SpotifyOAuth(client_id=sp_cfg['client_id'], client_secret=sp_cfg['client_secret'],
                            redirect_uri=redirect_uri or sp_cfg['redirect_uri'],
                            scope=SpotifyPoller._SCOPE, cache_handler=handler,
                            open_browser=False, show_dialog=True, requests_timeout=10)

    def connect_spotify(self, name, redirect_uri=None, watch=None):
        if not _SPOTIFY_OK or not isinstance(name, str) or name not in self.cfg['spotify'].get('accounts', {}):
            return {'status': 'error', 'message': 'Select a configured Spotify profile'}
        if not self.cfg['spotify'].get('client_id') or not self.cfg['spotify'].get('client_secret'):
            return {'status': 'error', 'message': 'Spotify credentials are not configured'}
        uri = redirect_uri or self.cfg['spotify']['redirect_uri']
        parsed = urlsplit(uri)
        if (parsed.username or parsed.password or parsed.fragment or not parsed.hostname or
                not (parsed.scheme == 'https' or
                     parsed.scheme == 'http' and parsed.hostname in ('127.0.0.1', '::1'))):
            return {'status': 'error', 'message': 'Spotify callback requires HTTPS or explicit loopback HTTP'}
        auth = self._make_auth(name, uri, memory=True)
        state = secrets.token_urlsafe(32)
        with self._lock:
            self._pending_auth = {key: value for key, value in self._pending_auth.items()
                                  if value['expires'] > time.monotonic()}
            if len(self._pending_auth) >= 10:
                self._pending_auth.pop(next(iter(self._pending_auth)))
            self._pending_auth[state] = {'auth': auth, 'name': name, 'watch': watch or self.watch_account,
                                         'expires': time.monotonic() + 600, 'uri': uri}
        return {'status': 'auth_required', 'auth_url': auth.get_authorize_url(state=state),
                'account': name, 'state': state}

    def complete_oauth(self, code: str, state: str) -> bool:
        with self._lock:
            pending = self._pending_auth.pop(state, None)
        if not pending or pending['expires'] < time.monotonic() or self._spotify_backoff.remaining():
            return False
        name = pending['name']
        try:
            import spotipy
            token = pending['auth'].get_access_token(code, check_cache=False)
            client = spotipy.Spotify(auth=token['access_token'], requests_session=False,
                                     retries=0, status_retries=0, requests_timeout=10)
            identity = client.current_user()
            user_id = identity.get('id')
            accounts = self.cfg['spotify']['accounts']
            if not user_id or name not in accounts:
                return False
            if accounts[name].get('user_id') not in (None, '', user_id):
                return False
            if any(account != name and data.get('user_id') == user_id for account, data in accounts.items()):
                log.warning('Spotify profile %s duplicates another connected identity', name)
                return False
            auth = self._make_auth(name, pending['uri'])
            auth.cache_handler.save_token_to_cache(token)
            accounts[name] = dict(accounts[name], user_id=user_id,
                                  display_name=identity.get('display_name') or name,
                                  authorized_at=time.time())
            self._profile_status[name] = 'connected'
            result = self.start_spotify(account=pending['watch'], redirect_uri=pending['uri'])
            return result.get('status') == 'started'
        except Exception as exc:
            if getattr(exc, 'http_status', None) == 429:
                headers = getattr(exc, 'headers', None) or {}
                try:
                    retry = float(headers.get('Retry-After') or headers.get('retry-after') or 0)
                    if not math.isfinite(retry) or retry < 0:
                        retry = 0
                except (TypeError, ValueError):
                    retry = 0
                fallback = 3600 if getattr(exc, 'reason', '') == 'QUOTA_EXCEEDED' else 60
                self._spotify_backoff.defer(max(fallback, retry))
            log.warning('Spotify authorization failed for %s (%s)', name, type(exc).__name__)
            return False

    def _launch_spotify_thread(self, auths: dict):
        """Start the spotify polling loop for all accounts in *auths*."""
        with self._lock:
            self._stop_current()
            self._set_mode('spotify')
            self._thread = threading.Thread(
                target=self._spotify_loop, args=(auths,), daemon=True
            )
            self._thread.start()

    def _spotify_loop(self, auths: dict):
        """Run the shared playback engine for the selected profiles."""
        try:
            import spotipy as _spotipy
            clients = {
                name: _spotipy.Spotify(
                    auth_manager=a,
                    requests_session=False,
                    retries=0,
                    status_retries=0,
                    requests_timeout=10,
                )
                for name, a in auths.items()
            }
            log.info("Spotify loop started for accounts: %s", ', '.join(clients))
            engine = SpotifyPlayback(clients, self.cfg, backoff=self._spotify_backoff)
            self._spotify_engine = engine
            def update_track(track):
                self.current_track = dict(track or {})
            run_spotify_playback(self._display, self.cfg, engine, self._stop_event,
                                 on_update=update_track, config_provider=lambda: self.cfg)
        except Exception as exc:
            log.error("Spotify loop crashed (%s)", type(exc).__name__)
            self._set_mode('off')

    def status(self) -> dict:
        engine = self._spotify_engine
        image_deadline = self._image_deadline
        spotify_status = engine.status() if engine else {'profiles': {}, 'retry_after': self._spotify_backoff.remaining()}
        for name in self.cfg['spotify'].get('accounts', {}):
            spotify_status['profiles'].setdefault(name, {'status': self._profile_status.get(name, 'unknown'),
                                                        'is_playing': None})
        spotify_status['watch'] = self.watch_account
        return {
            'mode': self.mode,
            'uptime_seconds': int(time.time() - self.started_at),
            'current_track': self.current_track,
            'current_image': self.current_image_name,
            'image_timeout_remaining': (round(max(0, image_deadline - time.monotonic()), 1)
                                        if image_deadline is not None else None),
            'simulate': self.simulate,
            'spotify': spotify_status,
        }

    def update_config(self, updates: dict, config_path: str):
        """Validate and atomically save settings before publishing them."""
        if not isinstance(updates, dict) or any(not isinstance(updates.get(section, {}), dict)
                                                for section in ('spotify', 'matrix', 'display')):
            raise ValueError('Settings must be mappings')
        with self._lock:
            candidate = _deep_merge(self.cfg, copy.deepcopy(updates))
            sp_updates = updates.get('spotify', {})
            if 'accounts' in sp_updates:
                candidate['spotify']['accounts'] = copy.deepcopy(sp_updates['accounts'])
                accounts = candidate['spotify']['accounts']
                if isinstance(accounts, dict):
                    for name, account in accounts.items():
                        if isinstance(account, dict):
                            previous = self.cfg['spotify'].get('accounts', {}).get(name, {})
                            if account.get('cache_path') == previous.get('cache_path'):
                                accounts[name] = dict(previous, **account)
                    if candidate['spotify'].get('default_account') not in accounts:
                        candidate['spotify']['default_account'] = next(iter(accounts), 'default')
                    if candidate['spotify'].get('watch_account') not in accounts:
                        candidate['spotify']['watch_account'] = 'all'
            validate_config(candidate)
            for name, account in candidate['spotify']['accounts'].items():
                cache = Path(account.get('cache_path', f'.spotify_token_{name}'))
                if ((cache.is_absolute() and cache.parent not in (Path('/etc/led-matrix'), Path('/var/lib/led-matrix'))) or
                        not cache.is_absolute() and cache.parent != Path('.')):
                    raise ValueError('Token caches must be local filenames or inside /etc/led-matrix or /var/lib/led-matrix')
            if 'backoff_path' in sp_updates and sp_updates['backoff_path'] != self.cfg['spotify'].get('backoff_path'):
                raise ValueError('The cooldown path cannot be changed through the web interface')
            if 'accounts' in sp_updates or any(key in sp_updates for key in ('client_id', 'client_secret', 'redirect_uri')):
                self._stop_current()
            atomic_write(config_path, yaml.safe_dump(candidate, default_flow_style=False, allow_unicode=True))
            self.cfg = candidate
            if 'accounts' in sp_updates or any(key in sp_updates for key in ('client_id', 'client_secret', 'redirect_uri')):
                self._set_mode('off')
                self._pending_auth.clear()
                self._auth_objects.clear()
                self._profile_status.clear()
            self.watch_account = candidate['spotify'].get('watch_account') or 'all'
        log.info("Config saved to %s", config_path)


# ─────────────────────────────────────────────────────────────────────────────
# Flask application
# ─────────────────────────────────────────────────────────────────────────────

def create_app(controller: DisplayController, config_path: str) -> 'Flask':
    app = Flask(__name__)
    app.config['MAX_CONTENT_LENGTH'] = 16 * 1024 * 1024  # 16 MB upload cap
    app.secret_key = secrets.token_bytes(32)
    app.config.update(SESSION_COOKIE_HTTPONLY=True, SESSION_COOKIE_SAMESITE='Lax')
    password = os.environ.get('LED_MATRIX_WEB_PASSWORD', '')
    logging.getLogger('spotipy').setLevel(logging.INFO)

    @app.before_request
    def protect_interface():
        if password:
            auth = request.authorization
            if not auth or not secrets.compare_digest((auth.password or '').encode(), password.encode()):
                return 'Authentication required', 401, {'WWW-Authenticate': 'Basic realm="LED Matrix"'}
        if request.method == 'POST':
            origin = request.headers.get('Origin')
            if origin and origin != request.host_url.rstrip('/'):
                return jsonify({'error': 'Cross-origin changes are not allowed'}), 403

    def auth_response(result):
        if result.get('status') == 'auth_required':
            states = session.get('spotify_states', [])[-9:]
            session['spotify_states'] = states + [result['state']]
        status_code = 202 if result.get('status') == 'auth_required' else 400 if result.get('status') == 'error' else 200
        return jsonify(result), status_code

    # ── REST API ───────────────────────────────────────────────────────────────

    @app.route('/api/status')
    def api_status():
        return jsonify(controller.status())

    @app.route('/api/mode/off', methods=['POST'])
    def api_mode_off():
        try:
            controller.stop()
        except RuntimeError as exc:
            return jsonify({'error': str(exc)}), 409
        return jsonify({'ok': True, 'mode': controller.mode})

    @app.route('/api/mode/spotify', methods=['POST'])
    def api_mode_spotify():
        data = request.get_json(silent=True) or {}
        if not isinstance(data, dict):
            return jsonify({'error': 'JSON object required'}), 400
        # Use the redirect_uri from config if set; otherwise fall back to this
        # server's own /callback so the browser lands back here after OAuth.
        configured_uri = controller.cfg.get('spotify', {}).get('redirect_uri', '')
        web_redirect_uri = configured_uri or (request.host_url.rstrip('/') + '/callback')
        result = controller.start_spotify(
            account=data.get('account') or controller.watch_account,
            redirect_uri=web_redirect_uri,
        )
        return auth_response(result)

    @app.route('/api/spotify/connect', methods=['POST'])
    def api_spotify_connect():
        data = request.get_json(silent=True) or {}
        if not isinstance(data, dict):
            return jsonify({'error': 'JSON object required'}), 400
        return auth_response(controller.connect_spotify(data.get('account')))

    @app.route('/api/upload', methods=['POST'])
    def api_upload():
        if 'file' not in request.files:
            return jsonify({'error': 'No file field in request'}), 400
        f = request.files['file']
        if not f.filename or not _allowed_file(f.filename):
            return jsonify({'error': 'File type not allowed'}), 400
        # Sanitise: strip any directory components from the filename
        safe_name = Path(f.filename).name
        try:
            duration = request.form.get('display_seconds')
            display_seconds = float(duration) if duration is not None else None
            data = f.read()
            img = Image.open(io.BytesIO(data))
            img.load()  # validate the image data fully
            timeout = controller.show_image(img, name=safe_name, display_seconds=display_seconds)
            return jsonify({'ok': True, 'filename': safe_name, 'display_seconds': timeout})
        except RuntimeError as exc:
            return jsonify({'error': str(exc)}), 409
        except Exception as exc:
            log.warning("Upload failed: %s", exc)
            return jsonify({'error': str(exc)}), 400

    @app.route('/api/spotify/accounts')
    def api_spotify_accounts():
        sp = controller.cfg['spotify']
        return jsonify({
            'accounts': list(sp.get('accounts', {}).keys()),
            'default': sp.get('default_account', 'default'),
            'watch': controller.watch_account,
            'profiles': {name: controller._profile_status.get(name, 'unknown')
                         for name in sp.get('accounts', {})},
        })

    @app.route('/api/config', methods=['GET'])
    def api_config_get():
        # Deep-copy via JSON to avoid mutating the live config
        cfg = json.loads(json.dumps(controller.cfg))
        if cfg.get('spotify', {}).get('client_secret'):
            cfg['spotify']['client_secret'] = '••••••••'
        return jsonify(cfg)

    @app.route('/api/config', methods=['POST'])
    def api_config_post():
        data = request.get_json(silent=True)
        if not isinstance(data, dict) or not data or not isinstance(data.get('spotify', {}), dict):
            return jsonify({'error': 'JSON body required'}), 400
        # Don't overwrite the real secret if the masked placeholder was sent back
        if data.get('spotify', {}).get('client_secret') == '••••••••':
            data['spotify'].pop('client_secret', None)
        try:
            controller.update_config(data, config_path)
        except ValueError as exc:
            return jsonify({'error': str(exc)}), 400
        except RuntimeError as exc:
            return jsonify({'error': str(exc)}), 409
        except Exception as exc:
            log.error("Config save failed: %s", exc)
            return jsonify({'error': str(exc)}), 500
        return jsonify({'ok': True})

    @app.route('/callback')
    def spotify_callback():
        """Spotify OAuth redirect URI — browser lands here after user approves."""
        error = request.args.get('error')
        code = request.args.get('code')
        state = request.args.get('state')
        states = session.get('spotify_states', [])
        if not state or state not in states:
            return redirect('/?toast=spotify_fail')
        session['spotify_states'] = [value for value in states if value != state]
        if error:
            controller._pending_auth.pop(state, None)
            return redirect('/?toast=spotify_error')
        if not code:
            return redirect('/?toast=spotify_nocode')
        ok = controller.complete_oauth(code, state)
        if ok:
            try:
                with controller._lock:
                    atomic_write(config_path, yaml.safe_dump(controller.cfg, default_flow_style=False, allow_unicode=True))
            except OSError:
                log.warning('Spotify connected but identity metadata could not be saved')
        return redirect('/?toast=spotify_ok' if ok else '/?toast=spotify_fail')

    # ── Web UI ─────────────────────────────────────────────────────────────────

    _ui_file = Path(__file__).parent / 'index.html'

    @app.route('/')
    def index():
        return _ui_file.read_text(encoding='utf-8'), 200, {'Content-Type': 'text/html; charset=utf-8'}

    return app


# ─────────────────────────────────────────────────────────────────────────────
# (UI moved to index.html)
# ─────────────────────────────────────────────────────────────────────────────

def main():
    if not _FLASK_OK:
        sys.exit(
            "Flask is not installed.\n"
            "  pip3 install flask\n"
            "  or: pip3 install -r requirements_led_matrix_web.txt"
        )

    parser = argparse.ArgumentParser(
        prog='led_matrix_web.py',
        description='LED Matrix Web Controller — Flask UI + REST API',
    )
    parser.add_argument('-c', '--config', metavar='FILE',
                        help='YAML config file (default: led_matrix_display_config.yaml)')
    parser.add_argument('-s', '--simulate', action='store_true',
                        help='Simulation mode: Tkinter preview instead of hardware')
    parser.add_argument('--host', default='0.0.0.0',
                        help='Bind address (default: 0.0.0.0)')
    parser.add_argument('--port', type=int, default=5000,
                        help='Port (default: 5000)')
    parser.add_argument('-v', '--verbose', action='store_true', help='Debug logging')
    args = parser.parse_args()

    logging.basicConfig(
        level=logging.DEBUG if args.verbose else logging.INFO,
        format='%(asctime)s %(levelname)-7s %(message)s',
        datefmt='%H:%M:%S',
    )

    cfg_path = args.config
    if not cfg_path:
        default = Path('led_matrix_display_config.yaml')
        if default.exists():
            cfg_path = str(default)
    cfg = load_config(cfg_path)

    effective_config_path = cfg_path or 'led_matrix_display_config.yaml'

    controller = DisplayController(cfg, simulate=args.simulate)
    if args.host not in ('127.0.0.1', '::1') and not os.environ.get('LED_MATRIX_WEB_PASSWORD'):
        log.warning('Web interface has no password; use a trusted LAN or set LED_MATRIX_WEB_PASSWORD')

    # Auto-start Spotify with the default account if credentials are configured
    sp_cfg = cfg.get('spotify', {})
    if sp_cfg.get('client_id') and sp_cfg.get('client_secret'):
        # Use redirect_uri from config if set; otherwise build from bind address.
        configured_uri = sp_cfg.get('redirect_uri', '')
        if configured_uri:
            auto_redirect = configured_uri
        else:
            bind_host = args.host if args.host != '0.0.0.0' else 'localhost'
            auto_redirect = f"http://{bind_host}:{args.port}/callback"
        result = controller.start_spotify(
            account=sp_cfg.get('watch_account') or 'all',
            redirect_uri=auto_redirect,
        )
        if result.get('status') == 'auth_required':
            log.info("Spotify auth required — open the web UI to authorise: %s", result.get('auth_url', ''))
        elif result.get('status') == 'started':
            log.info("Spotify auto-started (account: %s)", result.get('account'))
        else:
            log.warning("Spotify auto-start: %s", result.get('message', result))

    app = create_app(controller, config_path=effective_config_path)

    log.info("LED Matrix Web Controller running on http://%s:%d", args.host, args.port)
    log.info("Open in browser: http://localhost:%d", args.port)
    # use_reloader=False is important — the reloader would create a second MatrixDisplay
    # load_dotenv=False avoids dotenv walking the filesystem (fails under systemd)
    app.run(host=args.host, port=args.port, debug=False, use_reloader=False, load_dotenv=False)


if __name__ == '__main__':
    main()

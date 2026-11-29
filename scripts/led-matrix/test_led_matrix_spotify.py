import copy
import io
import json
import os
import subprocess
import sys
import tempfile
import threading
import types
import unittest
from unittest.mock import Mock, patch
from pathlib import Path

from PIL import Image

from led_matrix_display import (DEFAULT_CONFIG, SpotifyBackoff, SpotifyPlayback,
                                SpotifyPoller, load_config, run_spotify_playback)
from led_matrix_web import DisplayController, create_app


class AuthTests(unittest.TestCase):
    def setUp(self):
        self.cfg = copy.deepcopy(DEFAULT_CONFIG)
        self.cfg['spotify'].update(client_id='FAKE', client_secret='FAKE',
                                   redirect_uri='http://127.0.0.1:5000/callback',
                                   accounts={name: {'cache_path': 'FAKE_' + name}
                                             for name in ('renan', 'anna')})
        with patch('led_matrix_web.MatrixDisplay'):
            self.controller = DisplayController(self.cfg)
        self.auths = {name: Mock() for name in ('renan', 'anna')}
        for auth in self.auths.values():
            auth.cache_handler.get_cached_token.return_value = {'scope':
                'user-read-currently-playing user-read-playback-state'}
        self.memory = Mock()
        self.memory.get_access_token.return_value = {'access_token': 'FAKE'}
        self.memory.get_authorize_url.side_effect = lambda state: 'https://example.invalid/?state=' + state
        self.make = patch.object(self.controller, '_make_auth', side_effect=lambda name, uri=None, memory=False:
                                self.memory if memory else self.auths[name])
        self.make.start()
        self.addCleanup(self.make.stop)
        self.available = patch('led_matrix_web._SPOTIFY_OK', True)
        self.available.start()
        self.addCleanup(self.available.stop)
        self.launch = patch.object(self.controller, '_launch_spotify_thread')
        self.launched = self.launch.start()
        self.addCleanup(self.launch.stop)
        self.writer = patch('led_matrix_web.atomic_write')
        self.writer.start()
        self.addCleanup(self.writer.stop)
        self.client = create_app(self.controller, '/NOT_WRITTEN').test_client()

    def test_all_starts_both_cached_profiles_without_token_refresh(self):
        result = self.controller.start_spotify(account='all')
        self.assertEqual(result['status'], 'started')
        self.assertEqual(set(self.launched.call_args.args[0]), {'renan', 'anna'})
        for auth in self.auths.values():
            auth.get_cached_token.assert_not_called()

    def test_single_loads_only_requested_profile(self):
        self.controller.start_spotify(account='anna')
        self.auths['renan'].cache_handler.get_cached_token.assert_not_called()
        self.assertEqual(list(self.launched.call_args.args[0]), ['anna'])

    def test_cli_cached_start_does_not_refresh_before_scheduler(self):
        spotify = types.ModuleType('spotipy')
        spotify.Spotify = Mock()
        oauth = types.ModuleType('spotipy.oauth2')
        oauth.SpotifyOAuth = Mock(return_value=self.auths['anna'])
        with patch('led_matrix_display.spotipy', spotify, create=True), \
            patch('led_matrix_display.SpotifyOAuth', oauth.SpotifyOAuth, create=True), \
                patch('led_matrix_display._SPOTIFY_OK', True), patch('builtins.input') as prompt:
            SpotifyPoller(self.cfg, account='anna')
        self.auths['anna'].cache_handler.get_cached_token.assert_called_once()
        self.auths['anna'].get_cached_token.assert_not_called()
        self.auths['anna'].get_access_token.assert_not_called()
        prompt.assert_not_called()

    def test_all_starts_available_profile_and_reports_missing(self):
        self.auths['anna'].cache_handler.get_cached_token.return_value = None
        result = self.controller.start_spotify(account='all')
        self.assertEqual(result['missing_accounts'], ['anna'])
        self.assertEqual(list(self.launched.call_args.args[0]), ['renan'])

    def test_wrong_state_and_other_browser_cannot_exchange_code(self):
        response = self.client.post('/api/spotify/connect', json={'account': 'anna'})
        state = response.get_json()['state']
        self.client.get('/callback?code=FAKE&state=wrong')
        create_app(self.controller, '/NOT_WRITTEN').test_client().get('/callback?code=FAKE&state=' + state)
        self.memory.get_access_token.assert_not_called()

    def test_matching_callback_keeps_single_profile_selection(self):
        self.controller.watch_account = 'anna'
        response = self.client.post('/api/spotify/connect', json={'account': 'anna'})
        state = response.get_json()['state']
        spotify = types.ModuleType('spotipy')
        spotify.Spotify = Mock()
        spotify.Spotify.return_value.current_user.return_value = {'id': 'ANNA_ID', 'display_name': 'Anna'}
        with patch.dict(sys.modules, {'spotipy': spotify}):
            response = self.client.get('/callback?code=FAKE&state=' + state)
        self.assertIn('spotify_ok', response.location)
        self.assertEqual(list(self.launched.call_args.args[0]), ['anna'])
        self.auths['anna'].cache_handler.save_token_to_cache.assert_called_once()
        self.assertEqual(self.cfg['spotify']['accounts']['anna']['user_id'], 'ANNA_ID')
        self.client.get('/callback?code=FAKE&state=' + state)
        self.assertEqual(self.memory.get_access_token.call_count, 1)

    def test_duplicate_identity_does_not_replace_token(self):
        self.cfg['spotify']['accounts']['renan']['user_id'] = 'RENAN_ID'
        result = self.controller.connect_spotify('anna')
        spotify = types.ModuleType('spotipy')
        spotify.Spotify = Mock()
        spotify.Spotify.return_value.current_user.return_value = {'id': 'RENAN_ID'}
        with patch.dict(sys.modules, {'spotipy': spotify}):
            self.assertFalse(self.controller.complete_oauth('FAKE', result['state']))
        self.auths['anna'].cache_handler.save_token_to_cache.assert_not_called()

    def test_expired_state_does_not_exchange_code(self):
        result = self.controller.connect_spotify('anna')
        self.controller._pending_auth[result['state']]['expires'] = 0
        self.assertFalse(self.controller.complete_oauth('FAKE', result['state']))
        self.memory.get_access_token.assert_not_called()

    def test_plain_http_lan_callback_is_rejected(self):
        result = self.controller.connect_spotify('anna', 'http://10.0.0.81:5000/callback')
        self.assertEqual(result['status'], 'error')
        self.memory.get_access_token.assert_not_called()

    def test_titpi_upload_then_empty_restore_keeps_selected_profiles(self):
        self.controller.start_spotify(account='all')
        image = io.BytesIO()
        Image.new('RGB', (64, 64)).save(image, format='PNG')
        image.seek(0)
        with patch('led_matrix_web._fit', return_value=Image.new('RGB', (64, 64))), \
                patch('led_matrix_web.apply_transition'):
            uploaded = self.client.post('/api/upload', data={'file': (image, 'bird.png')})
        self.assertEqual(uploaded.status_code, 200)
        self.assertEqual(self.controller.mode, 'image')
        restored = self.client.post('/api/mode/spotify')
        self.assertEqual(restored.status_code, 200)
        self.assertEqual(set(self.launched.call_args.args[0]), {'anna', 'renan'})

    def test_empty_restore_keeps_single_profile(self):
        self.controller.start_spotify(account='anna')
        restored = self.client.post('/api/mode/spotify', json={})
        self.assertEqual(restored.status_code, 200)
        self.assertEqual(list(self.launched.call_args.args[0]), ['anna'])

    def test_oauth_rate_limit_is_shared_and_sanitized(self):
        for header, reason, expected in (('inf', '', 60), ('bad', '', 60),
                                         ('-1', '', 60), ('120', '', 120),
                                         ('0', 'QUOTA_EXCEEDED', 3600)):
            with self.subTest(header=header, reason=reason):
                result = self.controller.connect_spotify('anna')
                error = Exception('rate limited')
                error.http_status = 429
                error.headers = {'retry-after': header}
                error.reason = reason
                self.memory.get_access_token.side_effect = error
                with patch.dict(sys.modules, {'spotipy': types.ModuleType('spotipy')}), \
                        patch.object(self.controller._spotify_backoff, 'defer') as defer:
                    self.assertFalse(self.controller.complete_oauth('FAKE', result['state']))
                    defer.assert_called_once_with(expected)
                self.launched.assert_not_called()

    def test_optional_password_rejects_missing_or_wrong_credentials(self):
        with patch.dict(os.environ, {'LED_MATRIX_WEB_PASSWORD': 'FAKE_TEST_PASSWORD'}):
            client = create_app(self.controller, '/NOT_WRITTEN').test_client()
        self.assertEqual(client.get('/api/status').status_code, 401)
        self.assertEqual(client.get('/api/status', auth=('admin', 'wrong')).status_code, 401)
        self.assertEqual(client.get('/api/status', auth=('admin', 'FAKE_TEST_PASSWORD')).status_code, 200)

    def test_cross_origin_changes_rejected_but_titpi_requests_allowed(self):
        rejected = self.client.post('/api/mode/spotify', json={'account': 'all'},
                                    headers={'Origin': 'http://example.invalid'})
        self.assertEqual(rejected.status_code, 403)
        self.launched.assert_not_called()
        accepted = self.client.post('/api/mode/spotify', json={'account': 'all'})
        self.assertEqual(accepted.status_code, 200)


class ImageTimeoutTests(unittest.TestCase):
    def setUp(self):
        AuthTests.setUp(self)
        self.real_timer = threading.Timer
        timer = patch('led_matrix_web.threading.Timer', side_effect=lambda *args, **kwargs: Mock())
        self.timer = timer.start()
        self.addCleanup(timer.stop)
        fitted = patch('led_matrix_web._fit', return_value=Image.new('RGB', (64, 64)))
        fitted.start()
        self.addCleanup(fitted.stop)
        transition = patch('led_matrix_web.apply_transition')
        transition.start()
        self.addCleanup(transition.stop)

    def upload(self, **fields):
        image = io.BytesIO()
        Image.new('RGB', (64, 64)).save(image, format='PNG')
        image.seek(0)
        return self.client.post('/api/upload', data=dict(fields, file=(image, 'bird.png')))

    def test_upload_uses_configured_timer_and_clears_server_side(self):
        self.cfg['display']['image_timeout_seconds'] = 45
        response = self.upload()
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.get_json()['display_seconds'], 45)
        self.assertEqual(self.timer.call_args.args[0], 45)
        self.assertGreater(self.controller.status()['image_timeout_remaining'], 0)
        self.controller._expire_image(self.controller._image_generation)
        self.controller._display.clear.assert_called_once()
        self.assertEqual(self.controller.mode, 'off')
        self.assertIsNone(self.controller.status()['image_timeout_remaining'])

    def test_upload_duration_overrides_configuration(self):
        self.assertEqual(self.upload(display_seconds='12').get_json()['display_seconds'], 12)
        self.assertEqual(self.timer.call_args.args[0], 12)

    def test_real_timer_clears_without_a_client_restore(self):
        cleared = threading.Event()
        self.controller._display.clear.side_effect = cleared.set
        with patch('led_matrix_web.threading.Timer', self.real_timer):
            self.assertEqual(self.upload(display_seconds='0.02').status_code, 200)
            self.assertTrue(cleared.wait(timeout=2))
        with self.controller._lock:
            self.assertEqual(self.controller.mode, 'off')

    def test_json_config_setting_applies_to_next_upload(self):
        response = self.client.post('/api/config', json={'display': {'image_timeout_seconds': 18}})
        self.assertEqual(response.status_code, 200)
        self.assertEqual(self.upload().get_json()['display_seconds'], 18)

    def test_zero_disables_expiry(self):
        self.assertEqual(self.upload(display_seconds='0').status_code, 200)
        self.timer.assert_not_called()
        self.assertIsNone(self.controller.status()['image_timeout_remaining'])

    def test_replacement_cancels_old_timer_and_ignores_stale_callback(self):
        self.upload()
        generation = self.controller._image_generation
        previous = self.controller._image_timer
        self.upload(display_seconds='60')
        previous.cancel.assert_called_once()
        self.controller._expire_image(generation)
        self.controller._display.clear.assert_not_called()
        self.assertEqual(self.controller.mode, 'image')

    def test_mode_change_cancels_timer_and_stale_callback_cannot_clear(self):
        self.upload()
        generation = self.controller._image_generation
        previous = self.controller._image_timer
        self.controller._set_mode('spotify')
        previous.cancel.assert_called_once()
        self.controller._expire_image(generation)
        self.controller._display.clear.assert_not_called()
        self.assertEqual(self.controller.mode, 'spotify')

    def test_invalid_upload_duration_leaves_display_unchanged(self):
        for value in ('-1', 'nan', 'inf', 'bad', '86401'):
            with self.subTest(value=value):
                self.assertEqual(self.upload(display_seconds=value).status_code, 400)
        self.timer.assert_not_called()
        self.assertEqual(self.controller.mode, 'off')

    def test_invalid_config_timeout_rejected(self):
        for value in (-1, float('nan'), float('inf'), True, '30', 86401):
            with self.subTest(value=value):
                response = self.client.post('/api/config', json={'display': {'image_timeout_seconds': value}})
                self.assertEqual(response.status_code, 400)


class ConfigTests(unittest.TestCase):
    setUp = AuthTests.setUp

    def test_removing_account_preserves_identity_of_retained_profile(self):
        self.cfg['spotify']['accounts']['renan']['user_id'] = 'RENAN'
        self.controller.update_config({'spotify': {'accounts': {'renan': {'cache_path': 'FAKE_renan'}}}}, '/NOT_WRITTEN')
        self.assertEqual(list(self.controller.cfg['spotify']['accounts']), ['renan'])
        self.assertEqual(self.controller.cfg['spotify']['accounts']['renan']['user_id'], 'RENAN')

    def test_invalid_poll_interval_never_writes(self):
        for value in (-1, float('nan'), float('inf'), True, '5'):
            with self.subTest(value=value), patch('led_matrix_web.atomic_write') as writer:
                with self.assertRaises(ValueError):
                    self.controller.update_config({'spotify': {'poll_interval': value}}, '/NOT_WRITTEN')
                writer.assert_not_called()

    def test_duplicate_cache_and_path_traversal_rejected(self):
        for caches in ({'anna': {'cache_path': 'same'}, 'renan': {'cache_path': 'same'}},
                       {'anna': {'cache_path': '../private'}, 'renan': {'cache_path': 'renan'}}):
            with self.assertRaises(ValueError):
                self.controller.update_config({'spotify': {'accounts': caches}}, '/NOT_WRITTEN')

    def test_write_failure_does_not_publish_settings(self):
        before = copy.deepcopy(self.controller.cfg)
        with patch('led_matrix_web.atomic_write', side_effect=OSError('disk unavailable')):
            with self.assertRaises(OSError):
                self.controller.update_config({'spotify': {'poll_interval': 45}}, '/NOT_WRITTEN')
        self.assertEqual(self.controller.cfg, before)

    def test_bad_json_gets_400(self):
        for endpoint in ('/api/config', '/api/mode/spotify', '/api/spotify/connect'):
            self.assertEqual(self.client.post(endpoint, json=['not a mapping']).status_code, 400)


class PersistenceTests(unittest.TestCase):
    def test_atomic_settings_write_and_load(self):
        with tempfile.TemporaryDirectory() as directory:
            path = str(Path(directory) / 'config.yaml')
            cfg = copy.deepcopy(DEFAULT_CONFIG)
            with patch('led_matrix_web.MatrixDisplay'):
                controller = DisplayController(cfg)
            controller.update_config({'spotify': {'poll_interval': 30}}, path)
            self.assertEqual(load_config(path)['spotify']['poll_interval'], 30)
            self.assertEqual(os.stat(path).st_mode & 0o777, 0o600)
            self.assertEqual(list(Path(directory).iterdir()), [Path(path)])

    def test_cooldown_survives_restart(self):
        with tempfile.TemporaryDirectory() as directory:
            path = str(Path(directory) / 'cooldown.json')
            first = SpotifyBackoff(path, clock=lambda: 100, wall_clock=lambda: 1000)
            first.defer(120)
            second = SpotifyBackoff(path, clock=lambda: 1, wall_clock=lambda: 1010)
            self.assertEqual(second.remaining(), 110)
            self.assertEqual(json.loads(Path(path).read_text())['retry_at'], 1120)

    def test_art_picker_handles_null_fields_and_unsorted_sizes(self):
        item = {'album': None, 'images': [{'width': 640, 'url': 'large'},
                                        {'width': 64, 'url': 'small'}, {'width': None, 'url': 'unknown'}]}
        self.assertEqual(SpotifyPoller._pick_art_url(item), 'small')
        self.assertIsNone(SpotifyPoller._pick_art_url({'album': None, 'show': None}))


class PlaybackTests(unittest.TestCase):
    def setUp(self):
        self.now = 100.0
        self.cfg = copy.deepcopy(DEFAULT_CONFIG)
        self.cfg['spotify']['default_account'] = 'renan'
        self.clients = {name: Mock() for name in ('anna', 'renan')}
        for client in self.clients.values():
            client.currently_playing.return_value = None
        self.art = Image.new('RGB', (64, 64), 'red')
        self.fetch = Mock(return_value=self.art)
        self.engine = SpotifyPlayback(self.clients, self.cfg, clock=lambda: self.now,
                                      fetch=self.fetch, backoff=SpotifyBackoff(clock=lambda: self.now))
        self.stop = threading.Event()

    def playing(self, name, kind='track'):
        item = {'uri': 'spotify:' + kind + ':' + name, 'name': name, 'type': kind}
        if kind == 'episode':
            item.update(images=[{'width': 64, 'url': name}], show={'name': 'Podcast'})
        else:
            item.update(album={'name': 'Album', 'images': [{'width': 64, 'url': name}]})
        return {'is_playing': True, 'item': item}

    def tick(self, seconds=1):
        self.now += seconds
        return self.engine.step(self.stop)

    def test_handoff_updates_account_and_artwork(self):
        self.clients['anna'].currently_playing.return_value = self.playing('A')
        self.clients['renan'].currently_playing.return_value = self.playing('R')
        self.engine.step(self.stop)
        track, art = self.tick()
        self.assertEqual(track['account'], 'renan')
        self.clients['renan'].currently_playing.return_value = None
        self.tick(15)
        track, art = self.tick()
        self.assertEqual(track['account'], 'anna')
        self.assertIs(art, self.art)

    def test_resume_wins_but_song_changes_do_not_steal(self):
        self.clients['renan'].currently_playing.return_value = self.playing('R')
        self.engine.step(self.stop)
        self.tick()
        self.clients['anna'].currently_playing.return_value = self.playing('A')
        self.tick(30)
        track, art = self.tick()
        self.assertEqual(track['account'], 'anna')
        self.clients['renan'].currently_playing.return_value = self.playing('R2')
        track, art = self.tick(15)
        self.assertEqual(track['account'], 'anna')

    def test_artwork_failure_retries_without_another_playback_request(self):
        self.clients['anna'].currently_playing.return_value = self.playing('A')
        self.fetch.side_effect = [None, self.art]
        track, art = self.engine.step(self.stop)
        self.assertIsNone(art)
        self.engine.states['anna']['next_poll'] = self.now + 100
        track, art = self.tick(15)
        self.assertIs(art, self.art)
        self.assertEqual(self.clients['anna'].currently_playing.call_count, 1)

    def test_podcast_art_and_show_metadata(self):
        self.clients['anna'].currently_playing.return_value = self.playing('Episode', 'episode')
        track, art = self.engine.step(self.stop)
        self.assertEqual(track['type'], 'episode')
        self.assertEqual(track['artists'], 'Podcast')
        self.fetch.assert_called_once_with('Episode')

    def test_429_blocks_other_profile_and_honors_retry_after(self):
        error = Exception('rate limited')
        error.http_status, error.headers = 429, {'Retry-After': '120'}
        self.clients['anna'].currently_playing.side_effect = error
        self.engine.step(self.stop)
        self.tick(119)
        self.clients['renan'].currently_playing.assert_not_called()
        self.assertGreater(self.engine.backoff.remaining(), 0)

    def test_quota_without_header_uses_long_shared_cooldown(self):
        error = Exception('quota')
        error.http_status, error.reason = 429, 'QUOTA_EXCEEDED'
        self.clients['anna'].currently_playing.side_effect = error
        self.engine.step(self.stop)
        self.assertGreaterEqual(self.engine.backoff.remaining(), 3600)
        self.tick(30)
        self.clients['renan'].currently_playing.assert_not_called()

    def test_network_failure_preserves_last_playing_state(self):
        self.clients['anna'].currently_playing.return_value = self.playing('A')
        self.engine.step(self.stop)
        self.clients['anna'].currently_playing.side_effect = TimeoutError()
        self.tick(15)
        track, art = self.tick()
        self.assertEqual(track['account'], 'anna')
        self.assertEqual(self.engine.states['anna']['status'], 'error')

    def test_invalid_grant_disables_profile_without_retries(self):
        self.clients['anna'].currently_playing.side_effect = Exception('invalid_grant')
        self.engine.step(self.stop)
        self.tick(100)
        self.tick()
        self.assertEqual(self.clients['anna'].currently_playing.call_count, 1)
        self.assertEqual(self.engine.states['anna']['status'], 'auth_required')

    def test_stop_prevents_requests(self):
        self.stop.set()
        self.assertEqual(self.engine.step(self.stop), (None, None))
        for client in self.clients.values():
            client.currently_playing.assert_not_called()

    def test_renderer_restores_same_cached_art_after_clear(self):
        display = Mock(running=True)
        engine = Mock()
        engine.clock.side_effect = range(100, 200)
        engine.states = {'renan': {'playing': False}}
        engine.step.side_effect = [({'account': 'renan'}, self.art), (None, None),
                                   ({'account': 'renan'}, self.art)]
        stop = Mock()
        stop.is_set.return_value = False
        def wait(seconds):
            if engine.step.call_count == 3:
                stop.is_set.return_value = True
        stop.wait.side_effect = wait
        self.cfg['spotify']['clear_delay'] = 0
        with patch('led_matrix_display._fit', return_value=self.art), \
                patch('led_matrix_display.apply_transition') as transition:
            run_spotify_playback(display, self.cfg, engine, stop)
        self.assertEqual(transition.call_count, 2)
        display.clear.assert_called_once()


class DeploymentTests(unittest.TestCase):
    def run_preflight(self, root, history='', error=None):
        stage = Path(__file__).parent
        source = (stage / 'service_files' / 'install-led-matrix.sh').read_text()
        preflight = source.split("<<'PY'\n", 1)[1].split('\nPY\n', 1)[0]
        cache = types.ModuleType('spotipy.cache_handler')
        cache.CacheFileHandler = Mock()
        cache.MemoryCacheHandler = Mock()
        config_dir = Path(root) / 'config'
        config_dir.mkdir(exist_ok=True)
        args = ['installer', str(stage), str(stage / 'led_matrix_display_config.yaml.example'),
                str(config_dir), root]
        with patch.dict(sys.modules, {'spotipy': types.ModuleType('spotipy'),
                                     'spotipy.cache_handler': cache}), \
                patch.object(sys, 'argv', args), patch('time.time', return_value=1000), \
                patch('subprocess.run', return_value=types.SimpleNamespace(stdout=history),
                      side_effect=error):
            exec(compile(preflight, 'installer-preflight', 'exec'), {})
        return config_dir / '.spotify_backoff.json'

    def test_deployment_preserves_legacy_cooldown_before_restart(self):
        history = json.dumps({'MESSAGE': 'Spotify rate limit [anna] - backing off for 3600s',
                              '__REALTIME_TIMESTAMP': '900000000'})
        with tempfile.TemporaryDirectory() as root:
            backoff = self.run_preflight(root, history)
            self.assertAlmostEqual(json.loads(backoff.read_text())['retry_at'], 4503, delta=0.1)

    def test_deployment_without_cooldown_does_not_create_one(self):
        with tempfile.TemporaryDirectory() as root:
            self.assertFalse(self.run_preflight(root, 'not JSON\n').exists())

    def test_deployment_does_not_rewrite_production_config(self):
        original_resolve = Path.resolve
        def resolve_config(path, *args, **kwargs):
            if path.name == 'led_matrix_display_config.yaml.example':
                return Path('/etc/led-matrix/led_matrix_display_config.yaml')
            return original_resolve(path, *args, **kwargs)
        with tempfile.TemporaryDirectory() as root, \
                patch.object(Path, 'resolve', resolve_config), \
                patch('led_matrix_display.atomic_write') as write_config:
            self.run_preflight(root)
            write_config.assert_not_called()

    def test_failed_journal_read_aborts_preflight(self):
        with tempfile.TemporaryDirectory() as root:
            with self.assertRaises(subprocess.CalledProcessError):
                self.run_preflight(root, error=subprocess.CalledProcessError(1, 'journalctl'))
            self.assertFalse((Path(root) / 'config' / '.spotify_backoff.json').exists())


class WorkerTests(unittest.TestCase):
    def controller(self):
        controller = DisplayController.__new__(DisplayController)
        controller._stop_event = threading.Event()
        controller._pollers = []
        return controller

    def test_timed_out_worker_retains_stop_signal_and_reference(self):
        controller = self.controller()
        worker = Mock()
        worker.is_alive.return_value = True
        controller._thread = worker
        with self.assertRaises(RuntimeError):
            controller._stop_current()
        self.assertTrue(controller._stop_event.is_set())
        self.assertIs(controller._thread, worker)

    def test_finished_worker_can_be_replaced(self):
        controller = self.controller()
        controller._thread = Mock()
        controller._thread.is_alive.side_effect = [True, False]
        controller._stop_current()
        self.assertFalse(controller._stop_event.is_set())
        self.assertIsNone(controller._thread)


if __name__ == '__main__':
    unittest.main()
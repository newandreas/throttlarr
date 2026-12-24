from flask import Flask, jsonify, request
from datetime import datetime, timezone, timedelta
import json
import hmac
import os
import re
import requests
import threading
import time
from functools import cmp_to_key

app = Flask(__name__)

# Service endpoints are normalized here so container hostnames and variant URL inputs
# are treated consistently before we talk to qBittorrent, SABnzbd, or Tracearr.
def fix_url(url):
    """Ensures URLs have an http(s) scheme and no trailing slash."""
    if not url:
        return ""
    url = url.strip()
    if not url.startswith(('http://', 'https://')):
        url = 'http://' + url
    return url.rstrip('/')

# Runtime configuration pulled from env. The defaults are tuned for the Docker compose
# layout used by this project so the service can boot with minimal setup.
QBT_HOST = fix_url(os.getenv('QB_HOST', 'torrent:8080'))
QBT_USER = os.getenv('QB_USER', 'user')
QBT_PASS = os.getenv('QB_PASS', 'password')

TRACEARR_URL = fix_url(os.getenv('TRACEARR_URL', 'tracearr:3000'))
TRACEARR_TOKEN = os.getenv('TRACEARR_TOKEN', '')

SAB_HOST = fix_url(os.getenv('SAB_HOST', 'sabnzbd:8080'))
SAB_API_KEY = os.getenv('SAB_API_KEY', '')
THROTTLARR_API_TOKEN = os.getenv('THROTTLARR_API_TOKEN', '')

def sanitize_log_text(value, max_length=400):
    text = ' '.join(str(value).split())
    for secret in (QBT_PASS, TRACEARR_TOKEN, SAB_API_KEY, THROTTLARR_API_TOKEN):
        if secret:
            text = text.replace(secret, '[REDACTED]')
    text = re.sub(
        r'(?i)([?&](?:api_?key|token|access_token|password|pass)=)[^&\s]+',
        r'\1[REDACTED]',
        text,
    )
    text = re.sub(r'(?i)(https?://)[^/@\s]+@', r'\1[REDACTED]@', text)
    if len(text) > max_length:
        return text[:max_length] + '...'
    return text


def log_message(level, message):
    timestamp = datetime.now(timezone.utc).isoformat(timespec='seconds').replace('+00:00', 'Z')
    print(f'[{timestamp}] [{level}] {message}', flush=True)


def log_error(context, error):
    log_message('ERROR', f'{context}: {sanitize_log_text(error)}')


def env_int(name, default):
    try:
        return int(os.getenv(name, str(default)))
    except ValueError:
        log_message('WARNING', f'Invalid {name} provided. Defaulting to {default}.')
        return default


# Bandwidth model: the active speed limit is a budget filled in ranked order. Throttlarr
# steers it with per-torrent download limits and never stops a torrent for bandwidth.
# A download that would finish within this time at its recent speed ranks first.
NEARLY_DONE_SECONDS = max(60, env_int('NEARLY_DONE_MINUTES', 5) * 60)
# "Recent speed" is the best smoothed speed in this window.
SPEED_PEAK_WINDOW_SECONDS = 10 * 60
SPEED_EWMA_ALPHA = 0.35
# New torrents start in rank order, RAMP_STEP at a time, while the budget is underused.
RAMP_STEP = max(1, env_int('RAMP_STEP', 3))
RAMP_INTERVAL_SECONDS = max(20, env_int('RAMP_INTERVAL_SECONDS', 120))
RAMP_FILL_RATIO = 0.85
# A lower budget applies at once; a higher one only after it has held this long.
THROTTLE_RELEASE_SECONDS = max(0, env_int('THROTTLE_RELEASE_MINUTES', 5) * 60)
# Per-torrent limits never go below this, so squeezed torrents keep their peers.
TORRENT_LIMIT_FLOOR = 50 * 1024
# Per-torrent limits are resent only when they change by more than this ratio.
TORRENT_LIMIT_CHANGE_RATIO = 0.20
# Equal-bucket downloads swap places only when bytes left differ by more than this.
TIE_MARGIN_RATIO = 0.10
# Tag marking torrents Throttlarr stopped. A stopped torrent without it is a manual pause.
HELD_TAG = 'throttlarr-held'
# Informational status tags (at most one per torrent; stripped on completion or clear).
STATUS_TAG_SAB_PRIORITY = 'throttlarr-sab-priority'
STATUS_TAG_CAPPED = 'throttlarr-capped'
STATUS_TAG_STREAM_SOFT = 'throttlarr-stream-soft'
STATUS_TAG_STREAM_HARD = 'throttlarr-stream-hard'
STATUS_TAGS = (
    STATUS_TAG_SAB_PRIORITY,
    STATUS_TAG_CAPPED,
    STATUS_TAG_STREAM_SOFT,
    STATUS_TAG_STREAM_HARD,
)
STATUS_TAG_SET = frozenset(STATUS_TAGS)
TOGGLE_GRACE_SECONDS = 45
# The ranked order is written to qBittorrent's queue at most this often.
QBT_QUEUE_SYNC_MIN_SECONDS = 5 * 60
QBT_PREFERENCES_CHECK_SECONDS = 60 * 60  # queueing warning interval


# Speed settings are staged so the app can react to media playback without forcing a
# full stop in the queue. 0 means "unlimited" for the relevant mode.
FULL_SPEED = os.getenv('FULL_SPEED', '0')
SOFT_THROTTLE_SPEED = os.getenv('SOFT_THROTTLE_SPEED', '30M')
HARD_THROTTLE_SPEED = os.getenv('HARD_THROTTLE_SPEED', '5M')

# Prefetcharr can be used as a soft signal that a show is likely to be watched soon,
# giving us a way to prioritize or deprioritize matching torrents.
PREFETCHARR_LOGS_DIR = os.getenv('PREFETCHARR_LOGS_DIR', '')
PREFETCHARR_PREFETCH_NUM = max(1, env_int('PREFETCHARR_PREFETCH_NUM', 2))
QUEUE_DIAGNOSTICS = os.getenv('QUEUE_DIAGNOSTICS', '0').strip().lower() in {'1', 'true', 'yes', 'on'}
QUEUE_DIAGNOSTIC_MAX_ITEMS = 12

# Hard throttle escalation triggers are intentionally conservative: a single stream is not
# enough to cause a hard cap, but sustained multi-stream or high-bitrate playback is.
try:
    HARD_THROTTLE_STREAMS = int(os.getenv('HARD_THROTTLE_STREAMS', '2'))
    HARD_THROTTLE_BITRATE = int(os.getenv('HARD_THROTTLE_BITRATE', '20000'))
except ValueError:
    HARD_THROTTLE_STREAMS = 2
    HARD_THROTTLE_BITRATE = 20000

# Keep a sane fallback if env parsing breaks; this loop is better off being a little slow
# than failing completely because of a bad config value.
try:
    TRACEARR_SYNC_INTERVAL = int(os.getenv('TRACEARR_SYNC_INTERVAL', '20'))
except ValueError:
    log_message('WARNING', 'Invalid TRACEARR_SYNC_INTERVAL provided. Defaulting to 300 seconds.')
    TRACEARR_SYNC_INTERVAL = 300

# Shared state that the rebalance loop uses to decide what is active, what is paused, and
# which limits have actually been applied to each client.
throttle_level = 0  # 0 = normal, 1 = soft throttle, 2 = hard throttle
historical_peak_speed = 0
queue_lock = threading.Lock()
last_applied_sab_limit = None
last_applied_qbt_limit = None
last_applied_qbt_mode = None

active_prefetch_shows = {}  # normalized title -> {season: set(episodes and/or 999 for pack)}
last_prefetch_check = 0
# id -> (wanted_running, time) for stops/starts Throttlarr sent recently.
qbt_recent_toggles = {}
# Torrent ids seen before; None until the first poll, so a restart stops nothing.
qbt_known_ids = None
# item key -> {'ewma': float, 'samples': [(time, ewma)]}
speed_history = {}
nearly_done_keys = set()
previous_rank = {}
budget_history = []  # [(time, limit)] within THROTTLE_RELEASE_SECONDS
ramp_state = {'last_ramp_at': 0}
# Cascade accuracy logging: what each torrent reserved and was limited to last cycle,
# and samples accumulated for the periodic [CASCADE-5M] summary.
cascade_previous = {}
cascade_rollup = {'started_at': None, 'cycles': 0, 'fill': 0.0, 'err_num': 0.0, 'err_den': 0.0,
                  'capped': 0, 'cap_bound': 0, 'limit_sends': 0, 'cv': []}
CASCADE_ROLLUP_SECONDS = 5 * 60
qbt_queue_sync_state = {'order': None, 'at': 0}
qbt_preferences_state = {'checked_at': 0}
qbt_stale_status_tags = {}
SAB_PROBE_SAMPLE_COUNT = 4
SAB_PROBE_SAMPLE_INTERVAL_SECONDS = 15
SAB_PROBE_COOLDOWN_SECONDS = 15 * 60
SAB_PROBE_QBT_LIMIT = 1024 * 1024
SAB_PROBE_MIN_GAIN = 2 * 1024 * 1024
SAB_PROBE_MIN_GAIN_RATIO = 0.10
sab_probe_state = {
    'phase': 'cooldown',
    'samples': [],
    'cooldown_until': time.time() + SAB_PROBE_COOLDOWN_SECONDS,
}

# Helper functions live here. Most of the service logic is intentionally small and data-driven
# so the balancing loop can stay deterministic and easier to reason about.
PREFETCH_TIMESTAMP = r'(\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}(?:\.\d+)?Z)'
PREFETCH_TITLE_RE = re.compile(PREFETCH_TIMESTAMP + r'.*?\btitle="([^"]+)"', re.IGNORECASE)
PREFETCH_WATCHED_EPISODE_RE = re.compile(r'\bepisode:\s*(\d+)', re.IGNORECASE)
PREFETCH_WATCHED_SEASON_RE = re.compile(r'\bseason:\s*(\d+)', re.IGNORECASE)
PREFETCH_SEASON_SEARCH_RE = re.compile(PREFETCH_TIMESTAMP + r'.*?\bSearching season num=(\d+)', re.IGNORECASE)
PREFETCH_EPISODE_SEARCH_RE = re.compile(PREFETCH_TIMESTAMP + r'.*?\bSearching episodes\b', re.IGNORECASE)
PREFETCH_WINDOW = timedelta(hours=6)


def normalize_title(value):
    """Lowercase a show or release name and reduce punctuation to single spaces."""
    text = re.sub(r"['\u2019]", '', str(value).lower())
    return ' '.join(re.sub(r'[^0-9a-z]+', ' ', text).split())


def _merge_prefetch_targets(target, title, season, episodes):
    seasons = target.setdefault(title, {})
    seasons.setdefault(season, set()).update(episodes)


def parse_prefetch_log_lines(lines, cutoff, prefetch_num=None):
    """Return {normalized title: {season: set(episodes)}} for recent Prefetcharr searches.

    Prefetcharr logs the watched episode on a `title=` line and, when it prefetches,
    a following `Searching season num=N` or `Searching episodes` line. A watched
    episode without a search gives no priority.
    """
    count = max(1, PREFETCHARR_PREFETCH_NUM if prefetch_num is None else prefetch_num)
    shows = {}
    last_title = None
    last_season = None
    last_episode = None
    for line in lines:
        title_match = PREFETCH_TITLE_RE.search(line)
        if title_match:
            last_title = normalize_title(title_match.group(2))
            rest = line[title_match.end():]
            watched_season = PREFETCH_WATCHED_SEASON_RE.search(rest)
            watched_episode = PREFETCH_WATCHED_EPISODE_RE.search(rest)
            last_season = int(watched_season.group(1)) if watched_season else None
            last_episode = int(watched_episode.group(1)) if watched_episode else None
            continue

        season_search = PREFETCH_SEASON_SEARCH_RE.search(line)
        if season_search and last_title:
            try:
                logged_at = datetime.fromisoformat(season_search.group(1).replace('Z', '+00:00'))
            except ValueError:
                continue
            if logged_at < cutoff:
                continue
            searched_season = int(season_search.group(2))
            if last_season == searched_season and last_episode is not None:
                episodes = set(range(last_episode + 1, min(999, last_episode + count + 1))) | {999}
            else:
                episodes = set(range(1, min(999, count + 1))) | {999}
            _merge_prefetch_targets(shows, last_title, searched_season, episodes)
            continue

        episode_search = PREFETCH_EPISODE_SEARCH_RE.search(line)
        if episode_search and last_title and last_season is not None and last_episode is not None:
            try:
                logged_at = datetime.fromisoformat(episode_search.group(1).replace('Z', '+00:00'))
            except ValueError:
                continue
            if logged_at < cutoff:
                continue
            episodes = set(range(last_episode + 1, min(999, last_episode + count + 1)))
            _merge_prefetch_targets(shows, last_title, last_season, episodes)
    return shows


def update_prefetch_shows():
    """Scans recent Prefetcharr logs and caches prefetched targets for the current window."""
    global active_prefetch_shows, last_prefetch_check

    # We only re-read the log directory once a minute to avoid a hot loop on large log files.
    if time.time() - last_prefetch_check < 60:
        return

    if not PREFETCHARR_LOGS_DIR or not os.path.exists(PREFETCHARR_LOGS_DIR):
        return

    cutoff_time = datetime.now(timezone.utc) - PREFETCH_WINDOW
    cutoff_epoch = cutoff_time.timestamp()
    recent_shows = {}

    for root, _, files in os.walk(PREFETCHARR_LOGS_DIR):
        for file in files:
            if 'log' not in file.lower():
                continue
            filepath = os.path.join(root, file)
            try:
                # Rotated daily logs older than the window cannot hold recent searches.
                if os.path.getmtime(filepath) < cutoff_epoch:
                    continue
                with open(filepath, 'r', encoding='utf-8', errors='ignore') as f:
                    file_shows = parse_prefetch_log_lines(f, cutoff_time)
            except OSError:
                continue
            for title, seasons in file_shows.items():
                for season, episodes in seasons.items():
                    _merge_prefetch_targets(recent_shows, title, season, episodes)

    active_prefetch_shows = recent_shows
    last_prefetch_check = time.time()


def sab_sync_queue_order(managed_items):
    if not SAB_API_KEY:
        return

    sab_items = [item for item in managed_items if item['source'] == 'sab']
    if len(sab_items) <= 1:
        return

    is_sorted = True
    for i in range(len(sab_items) - 1):
        p1 = sab_items[i].get('sab_pos', 99999)
        p2 = sab_items[i+1].get('sab_pos', 99999)
        if p1 > p2:
            is_sorted = False
            break

    if is_sorted:
        return

    try:
        for item in reversed(sab_items):
            requests.get(
                f"{SAB_HOST}/api",
                params={'mode': 'switch', 'value': item['id'], 'value2': 0, 'apikey': SAB_API_KEY},
                timeout=5
            )
    except Exception as exc:
        log_error('[SAB] Failed to sync queue order', exc)


def qbt_sync_queue_order(ordered_items):
    """Write the given order to qBittorrent's queue. Returns True when nothing failed."""
    qbt_items = [item for item in ordered_items if item['source'] == 'qbit']
    if len(qbt_items) <= 1:
        return True

    # qBittorrent reports position 0 for every torrent while its queueing is disabled;
    # topPrio is rejected then and the order has no effect.
    positions = [item.get('qbt_pos', -1) for item in qbt_items]
    if all(position <= 0 for position in positions):
        return True
    known = [position if position > 0 else float('inf') for position in positions]
    if all(known[i] < known[i + 1] for i in range(len(known) - 1)):
        return True

    try:
        session = qbt_login_session()
        for item in reversed(qbt_items):
            session.post(
                f"{QBT_HOST}/api/v2/torrents/topPrio",
                data={'hashes': item['id']},
                timeout=5
            )
    except Exception as exc:
        log_error('[QBT] Failed to sync queue order', exc)
        return False
    log_message('INFO', f'[QBT] Queue order synced for {len(qbt_items)} torrents')
    return True


def qbt_check_queueing(qbt_items, now):
    """Warn (at most hourly) when qBittorrent's own queue holds back started torrents."""
    queued = sum(item.get('state') == 'queueddl' for item in qbt_items)
    if not queued or now - qbt_preferences_state['checked_at'] < QBT_PREFERENCES_CHECK_SECONDS:
        return
    qbt_preferences_state['checked_at'] = now
    log_message(
        'WARNING',
        f'[QBT] {queued} started torrents are queued by qBittorrent. Disable torrent queueing in '
        'qBittorrent or raise its maximum active downloads; Throttlarr manages bandwidth itself.',
    )


def parse_size_to_bytes(value):
    if value is None:
        return 0
    if isinstance(value, (int, float)):
        return int(value)
    text = str(value).strip().upper()
    if text in ('', '0', '0B'):
        return 0

    match = re.match(r'^([\d,.]+)\s*([KMG]?)B?/?S?$', text)
    if not match:
        try:
            return int(float(text))
        except ValueError:
            return 0

    number = float(match.group(1).replace(',', ''))
    unit = match.group(2)
    if unit == 'K': return int(number * 1024)
    if unit == 'M': return int(number * 1024 * 1024)
    if unit == 'G': return int(number * 1024 * 1024 * 1024)
    return int(number)


def format_speed_limit_bytes(bytes_per_sec):
    if bytes_per_sec == float('inf') or bytes_per_sec <= 0:
        return '0'
    megabytes = bytes_per_sec / (1024 * 1024)
    if megabytes >= 1:
        return f"{megabytes:.2f}".rstrip('0').rstrip('.') + "M"
    kilobytes = bytes_per_sec / 1024
    return f"{kilobytes:.2f}".rstrip('0').rstrip('.') + "K"


def reset_sab_probe():
    sab_probe_state.clear()
    sab_probe_state.update({
        'phase': 'idle',
        'samples': [],
        'cooldown_until': 0,
    })


def update_sab_speed_probe(qbt_speed, sab_speed, sab_active, qbt_active, priority_source, now=None):
    now = time.time() if now is None else now
    phase = sab_probe_state['phase']

    if not sab_active:
        if phase != 'idle':
            log_message('INFO', '[SAB-PROBE] SAB queue inactive; restoring normal qBittorrent allocation')
            reset_sab_probe()
        return None

    if phase == 'confirmed':
        if not qbt_active or priority_source != 'sab':
            log_message('INFO', '[SAB-PROBE] Eligibility ended; restoring normal qBittorrent allocation')
            sab_probe_state.update({
                'phase': 'cooldown',
                'samples': [],
                'cooldown_until': now + SAB_PROBE_COOLDOWN_SECONDS,
            })
            return None
        return SAB_PROBE_QBT_LIMIT

    eligible = qbt_active and priority_source == 'sab'
    if phase in {'baseline', 'probe', 'verify'} and not eligible:
        log_message('INFO', '[SAB-PROBE] Trial interrupted; restoring normal qBittorrent allocation')
        sab_probe_state.update({
            'phase': 'cooldown',
            'samples': [],
            'cooldown_until': now + SAB_PROBE_COOLDOWN_SECONDS,
        })
        return None

    if not eligible:
        return None

    if phase == 'cooldown' and now < sab_probe_state['cooldown_until']:
        return None

    if phase in {'idle', 'cooldown'}:
        if qbt_speed <= 0 or sab_speed <= 0:
            return None
        sab_probe_state.update({
            'phase': 'baseline',
            'samples': [],
            'cooldown_until': 0,
            'baseline_speed': None,
            'probe_speed': None,
        })
        log_message('INFO', '[SAB-PROBE] Starting baseline measurement')
        phase = 'baseline'

    last_sample_at = sab_probe_state.get('last_sample_at')
    if last_sample_at is not None and now - last_sample_at < SAB_PROBE_SAMPLE_INTERVAL_SECONDS:
        return SAB_PROBE_QBT_LIMIT if phase == 'probe' else None

    sab_probe_state['last_sample_at'] = now
    sab_probe_state['samples'].append(max(0, sab_speed))
    if len(sab_probe_state['samples']) < SAB_PROBE_SAMPLE_COUNT:
        return SAB_PROBE_QBT_LIMIT if phase == 'probe' else None

    average_speed = sum(sab_probe_state['samples']) / len(sab_probe_state['samples'])
    if phase == 'baseline':
        sab_probe_state.update({
            'phase': 'probe',
            'samples': [],
            'baseline_speed': average_speed,
        })
        log_message(
            'INFO',
            f'[SAB-PROBE] Baseline={format_speed_limit_bytes(average_speed)}/s; '
            f'testing qBittorrent at {format_speed_limit_bytes(SAB_PROBE_QBT_LIMIT)}/s',
        )
        return SAB_PROBE_QBT_LIMIT

    if phase == 'probe':
        sab_probe_state.update({
            'phase': 'verify',
            'samples': [],
            'probe_speed': average_speed,
        })
        log_message(
            'INFO',
            f'[SAB-PROBE] Test={format_speed_limit_bytes(average_speed)}/s; '
            'restoring normal qBittorrent allocation for verification',
        )
        return None

    baseline_speed = sab_probe_state['baseline_speed']
    probe_speed = sab_probe_state['probe_speed']
    required_gain = max(SAB_PROBE_MIN_GAIN, baseline_speed * SAB_PROBE_MIN_GAIN_RATIO)
    improved = probe_speed - max(baseline_speed, average_speed) >= required_gain

    if improved:
        sab_probe_state.update({'phase': 'confirmed', 'samples': []})
        log_message(
            'INFO',
            f'[SAB-PROBE] Benefit confirmed; retaining qBittorrent cap at '
            f'{format_speed_limit_bytes(SAB_PROBE_QBT_LIMIT)}/s while SAB remains active',
        )
        return SAB_PROBE_QBT_LIMIT

    sab_probe_state.update({
        'phase': 'cooldown',
        'samples': [],
        'cooldown_until': now + SAB_PROBE_COOLDOWN_SECONDS,
    })
    log_message(
        'INFO',
        f'[SAB-PROBE] No sustained benefit; baseline={format_speed_limit_bytes(baseline_speed)}/s '
        f'test={format_speed_limit_bytes(probe_speed)}/s '
        f'verify={format_speed_limit_bytes(average_speed)}/s; normal allocation restored',
    )
    return None


def parse_priority(name):
    text = str(name).replace('_', ' ').replace('.', ' ').replace('-', ' ')

    # 1. Standard S01E01 or S1E1 patterns (Returns: Season, Episode, 1)
    match = re.search(r'[sS](\d{1,2})\s*[eE](\d{1,2})', text)
    if match: 
        return int(match.group(1)), int(match.group(2)), 1

    # 2. 1x01 or 01x01 patterns
    match = re.search(r'(\d{1,2})[xX](\d{1,2})', text)
    if match: 
        return int(match.group(1)), int(match.group(2)), 1

     # 3. Full "SEASON 1" or "SESONG 1" text patterns
    # Assign Season Packs episode 999 so they sort AFTER individual episodes!
    match = re.search(r'(?:SEASON|SESONG)\s*(\d{1,2})', text, re.IGNORECASE)
    if match: 
        return int(match.group(1)), 999, 1


    # 4. Standalone season packs (e.g., Silo.S01.2160p or Silo S1)
    match = re.search(r'\b[sS](\d{1,2})\b', text)
    if match: 
        return int(match.group(1)), 999, 1

    # 5. "1 of 12" style patterns
    match = re.search(r'^(\d{1,2})\s*of\s*\d{1,2}', text, re.IGNORECASE)
    if match: 
        return int(match.group(1)), 999, 1

    # Fallback to movie classification (Season 999, Episode 999)
    return 999, 999, 2


def parse_sab_added(slot):
    for key in ('added', 'age', 'age_seconds'):
        value = slot.get(key)
        if value is None: continue
        if isinstance(value, (int, float)):
            if value > 1e9: return int(value)
            return int(time.time() - int(value))
        if isinstance(value, str):
            if value.isdigit(): return int(value)
            parts = value.split(':')
            if len(parts) == 3:
                try:
                    h, m, s = [int(p) for p in parts]
                    return int(time.time() - (h * 3600 + m * 60 + s))
                except ValueError: pass
    return None


def parse_duration_seconds(value):
    if value is None:
        return None
    text = str(value).strip()
    if not text or text.lower() in {'-', 'n/a', 'infinite', '∞'}:
        return None
    parts = text.split(':')
    try:
        if len(parts) == 3:
            hours, minutes, seconds = [int(float(part)) for part in parts]
            return hours * 3600 + minutes * 60 + seconds
        if len(parts) == 2:
            minutes, seconds = [int(float(part)) for part in parts]
            return minutes * 60 + seconds
        return int(float(text))
    except (TypeError, ValueError):
        return None


def qbt_login_session():
    session = requests.Session()
    try:
        response = session.post(
            f"{QBT_HOST}/api/v2/auth/login",
            data={'username': QBT_USER, 'password': QBT_PASS},
            timeout=10,
        )
        if response.status_code not in (200, 204):
            raise RuntimeError(f'qBittorrent login failed: {response.status_code} {response.text}')
        if response.status_code == 200 and 'Ok.' not in response.text:
            raise RuntimeError(f'qBittorrent login failed: {response.status_code} {response.text}')
    except Exception as exc:
        raise RuntimeError(f'Failed to authenticate with qBittorrent: {exc}') from exc
    return session


def qbt_get_downloads(now=None):
    """Return incomplete qBittorrent torrents as queue items.

    A stopped torrent carrying HELD_TAG was stopped by Throttlarr (`is_paused`).
    A stopped torrent without it is a manual pause and is never resumed. A running
    torrent that still carries the tag was started by the user (`user_started`).
    Returns None when qBittorrent cannot be read, which is not an empty queue.
    """
    now = int(time.time()) if now is None else now
    try:
        session = qbt_login_session()
        response = session.get(f"{QBT_HOST}/api/v2/torrents/info?filter=all", timeout=10)
        response.raise_for_status()
        torrents = response.json()
    except Exception as exc:
        log_error('[QBT] Failed to fetch torrents', exc)
        return None

    for hash_id, (_, toggled_at) in list(qbt_recent_toggles.items()):
        if now - toggled_at > TOGGLE_GRACE_SECONDS:
            del qbt_recent_toggles[hash_id]

    qbt_stale_status_tags.clear()
    downloads = []
    for torrent in torrents:
        hash_id = torrent.get('hash', '')
        tags = {tag.strip() for tag in str(torrent.get('tags', '') or '').split(',') if tag.strip()}
        state = torrent.get('state', '').lower()
        if state not in {'downloading', 'stalleddl', 'queueddl', 'pauseddl', 'stoppeddl', 'forceddl', 'metadl', 'forcedmetadl'}:
            stale = tags & STATUS_TAG_SET
            if hash_id and stale:
                qbt_stale_status_tags[hash_id] = stale
            continue

        name = torrent.get('name', '')
        added_on = int(torrent.get('added_on', 0) or 0)
        stopped = state in {'pauseddl', 'stoppeddl'}
        held_tag = HELD_TAG in tags
        recent = qbt_recent_toggles.get(hash_id)
        pending_start = recent is not None and recent[0] is True
        pending_stop = recent is not None and recent[0] is False

        if stopped:
            is_paused = held_tag or pending_stop
            is_manual_pause = not is_paused and not pending_start
            if pending_start:
                is_paused = False
        else:
            is_paused = pending_stop
            is_manual_pause = False
        user_started = not stopped and held_tag and not pending_stop

        has_metadata = torrent.get('has_metadata', True) is not False and state not in {'metadl', 'forcedmetadl'}
        total_size = int(torrent.get('size', 0) or torrent.get('total_size', 0) or 0) if has_metadata else 0
        completed_bytes = int(torrent.get('completed', 0) or 0)
        season, episode, kind = parse_priority(name)
        # qBittorrent's WebAPI reports the queue position as `priority` (0 = not queued).
        try:
            qbt_pos = int(torrent.get('priority', torrent.get('queue_position', -1)))
        except (ValueError, TypeError):
            qbt_pos = -1

        downloads.append({
            'source': 'qbit',
            'id': hash_id,
            'name': name,
            'added_on': added_on,
            'state': state,
            'current_speed': 0 if stopped else int(torrent.get('dlspeed', 0) or 0),
            'completed_bytes': completed_bytes,
            'remaining_bytes': max(0, total_size - completed_bytes) if total_size > 0 else None,
            'eta_seconds': int(torrent.get('eta', 0) or 0) if torrent.get('eta') is not None else None,
            'is_paused': is_paused,
            'is_manual_pause': is_manual_pause,
            'user_started': user_started,
            'total_size': total_size,
            'has_metadata': has_metadata,
            'is_tv': kind in (0, 1),
            'qbt_pos': qbt_pos,
            'dl_limit': int(torrent.get('dl_limit', 0) or 0),
            'tags': tags,
            'priority': (season, episode, kind, added_on),
        })
    return downloads


def sab_get_downloads():
    if not SAB_API_KEY:
        return []

    try:
        response = requests.get(
            f"{SAB_HOST}/api",
            params={'mode': 'queue', 'output': 'json', 'apikey': SAB_API_KEY},
            timeout=10,
        )
        response.raise_for_status()
        data = response.json()
    except Exception as exc:
        log_error('[SAB] Failed to fetch queue', exc)
        return []

    queue = data.get('queue', {})
    try:
        global_kbps = float(queue.get('kbpersec') or 0)
        global_speed_bytes = int(global_kbps * 1024)
    except ValueError:
        global_speed_bytes = 0

    slots = queue.get('slots') or []
    now = int(time.time())
    downloads = []
    applied_global_speed = False

    for index, slot in enumerate(slots):
        status = str(slot.get('status', '')).lower()
        if status not in {'downloading', 'paused', 'queued'}:
            continue

        added_on = parse_sab_added(slot)
        if added_on is None:
            added_on = now
            
        name = slot.get('filename') or slot.get('nzo_name') or slot.get('name') or ''
        paused = status == 'paused'
        
        try:
            total_size = int(float(slot.get('mb') or 0) * 1024 * 1024)
        except ValueError:
            total_size = 0

        try:
            remaining_bytes = int(float(slot.get('mbleft') or 0) * 1024 * 1024)
        except (TypeError, ValueError):
            remaining_bytes = 0
            
        season, episode, kind = parse_priority(name)
        is_tv = kind in (0, 1)

        if status == 'downloading' and not applied_global_speed:
            current_speed = global_speed_bytes
            applied_global_speed = True
        else:
            current_speed = 0

        item = {
            'source': 'sab',
            'id': slot.get('nzo_id') or slot.get('id') or name,
            'name': name,
            'added_on': added_on,
            'state': status,
            'current_speed': current_speed,
            'completed_bytes': max(0, total_size - remaining_bytes),
            'eta_seconds': parse_duration_seconds(slot.get('timeleft') or slot.get('eta')),
            'is_paused': paused,
            'total_size': total_size,
            'is_tv': is_tv,
            'sab_pos': index,
            'priority': (season, episode, kind, added_on),
            'is_manual_pause': paused,
        }
        item['remaining_bytes'] = max(0, total_size - item['completed_bytes']) if total_size > 0 else None
        downloads.append(item)
    return downloads

def serialize_download_item(item):
    return {
        'source': item.get('source'),
        'id': item.get('id'),
        'name': item.get('name'),
        'state': item.get('state'),
        'added_at': item.get('added_on'),
        'queue_position': item.get('qbt_pos', item.get('sab_pos')),
        'size_bytes': item.get('total_size', 0),
        'completed_bytes': item.get('completed_bytes', 0),
        'remaining_bytes': item.get('remaining_bytes'),
        'speed_bytes': item.get('current_speed', 0),
        'eta_seconds': item.get('eta_seconds'),
        'paused': item.get('is_paused', False),
        'is_tv': item.get('is_tv', False),
        'is_prefetch': item.get('is_prefetch', False),
    }


def get_effective_total_speed():
    soft_bytes = parse_size_to_bytes(SOFT_THROTTLE_SPEED)
    hard_bytes = parse_size_to_bytes(HARD_THROTTLE_SPEED)
    full_bytes = parse_size_to_bytes(FULL_SPEED)

    if throttle_level == 2:
        return float('inf') if hard_bytes == 0 else hard_bytes
    elif throttle_level == 1:
        return float('inf') if soft_bytes == 0 else soft_bytes

    if full_bytes > 0:
        return full_bytes

    return historical_peak_speed or float('inf')


def item_key(item):
    return f"{item.get('source')}:{item.get('id')}"


def stable_key(item):
    return (
        item.get('added_on', 0) or 0,
        str(item.get('source', '')),
        str(item.get('id', '')),
    )


def bytes_left(item):
    remaining = item.get('remaining_bytes')
    return float('inf') if remaining is None else remaining


def prefetch_priority_sort_key(item):
    season, episode = item.get('priority', (float('inf'), float('inf'), 2, 0))[:2]
    is_pack = 1 if episode >= 999 else 0
    return (is_pack, season, episode, *stable_key(item))


def is_prefetch_target(item, prefetch_shows):
    """True for a prefetched episode or season pack matching recent Prefetcharr logs."""
    if not item.get('is_tv'):
        return False

    item_season, item_episode = item['priority'][:2]
    clean_name = normalize_title(item['name'])
    for title, seasons in prefetch_shows.items():
        if not title or not isinstance(seasons, dict):
            continue
        if not re.search(r'\b' + re.escape(title) + r'\b', clean_name):
            continue
        if item_episode in seasons.get(item_season, ()):
            return True
    return False


SEASON_PACK_BUCKET = 10_000
MOVIE_BUCKET = 2.5  # after every E02, before every E03


def rank_bucket(item):
    """Normal-order bucket: episode number for TV, MOVIE_BUCKET for movies, packs last."""
    if not item.get('is_tv'):
        return MOVIE_BUCKET
    episode = item.get('priority', (999, 999))[1]
    return SEASON_PACK_BUCKET if episode >= 999 else episode


def bucket_tier(bucket):
    if bucket == MOVIE_BUCKET:
        return 'movie'
    if bucket == SEASON_PACK_BUCKET:
        return 'season-pack'
    return 'episode'


def queue_priority_order(items, nearly_done=frozenset(), previous=None):
    """Return eligible items in the order defined by docs/queue-priority.md.

    `nearly_done` holds item keys in the nearly-done tier; they sort by the
    precomputed `finish_seconds`. `previous` maps item keys to their last rank so
    downloads in the same bucket swap only when bytes left differ by more than
    TIE_MARGIN_RATIO. Each returned item gets a `queue_tier`.
    """
    previous = previous or {}
    eligible = []
    for item in items:
        if item.get('is_manual_pause') or item.get('state') in {'completed', 'seeding', 'uploading'}:
            continue
        total_size = item.get('total_size', 0) or 0
        if total_size > 0 and (item.get('completed_bytes', 0) or 0) >= total_size:
            continue
        eligible.append(item)

    finishing = sorted(
        (item for item in eligible if item_key(item) in nearly_done),
        key=lambda item: (item.get('finish_seconds', float('inf')), *stable_key(item)),
    )
    prefetch = sorted(
        (item for item in eligible if item_key(item) not in nearly_done and item.get('is_prefetch')),
        key=prefetch_priority_sort_key,
    )
    normal = [item for item in eligible if item_key(item) not in nearly_done and not item.get('is_prefetch')]

    def compare(first, second):
        first_bucket, second_bucket = rank_bucket(first), rank_bucket(second)
        if first_bucket != second_bucket:
            return -1 if first_bucket < second_bucket else 1
        first_left, second_left = bytes_left(first), bytes_left(second)
        first_prev, second_prev = previous.get(item_key(first)), previous.get(item_key(second))
        close = (
            first_left != float('inf') and second_left != float('inf')
            and abs(first_left - second_left) <= TIE_MARGIN_RATIO * max(first_left, second_left)
        )
        if first_left != second_left and not (close and first_prev is not None and second_prev is not None):
            return -1 if first_left < second_left else 1
        if first_prev is not None and second_prev is not None and first_prev != second_prev:
            return -1 if first_prev < second_prev else 1
        first_stable, second_stable = stable_key(first), stable_key(second)
        return (first_stable > second_stable) - (first_stable < second_stable)

    normal.sort(key=cmp_to_key(compare))

    for item in finishing:
        item['queue_tier'] = 'nearly-done'
    for item in prefetch:
        item['queue_tier'] = 'prefetch'
    for item in normal:
        item['queue_tier'] = bucket_tier(rank_bucket(item))
    return finishing + prefetch + normal


def update_speed_history(items, now):
    """Set `smoothed_speed` and `recent_speed` (best smoothed speed in the window)."""
    seen = set()
    for item in items:
        key = item_key(item)
        seen.add(key)
        record = speed_history.setdefault(key, {'ewma': float(item.get('current_speed', 0) or 0), 'samples': []})
        speed = float(item.get('current_speed', 0) or 0)
        record['ewma'] = SPEED_EWMA_ALPHA * speed + (1 - SPEED_EWMA_ALPHA) * record['ewma']
        record['samples'] = [(at, value) for at, value in record['samples'] if now - at <= SPEED_PEAK_WINDOW_SECONDS]
        record['samples'].append((now, record['ewma']))
        record['raw'] = [(at, value) for at, value in record.get('raw', []) if now - at <= SPEED_PEAK_WINDOW_SECONDS]
        record['raw'].append((now, speed))
        item['smoothed_speed'] = record['ewma']
        item['recent_speed'] = max(value for _, value in record['samples'])
        item['speed_cv'] = speed_variation([value for _, value in record['raw']])
    for key in list(speed_history):
        if key not in seen:
            del speed_history[key]


def speed_variation(speeds):
    """Coefficient of variation of raw speed samples, or None when not meaningful."""
    if len(speeds) < 6:
        return None
    mean = sum(speeds) / len(speeds)
    if mean <= 0:
        return None
    variance = sum((speed - mean) ** 2 for speed in speeds) / len(speeds)
    return variance ** 0.5 / mean


def reserve_of(item):
    return max(item.get('smoothed_speed', 0) or 0, item.get('recent_speed', 0) or 0)


def cascade_report(managed_items, limits, pool, previous):
    """Measure last cycle's cascade against this cycle's speeds.

    Returns (summary fields, per-item details, state for next cycle). `est_err` is
    the summed |actual speed - last reservation| over the summed last reservations;
    `cap_bound` counts torrents running at 90% or more of last cycle's limit, which
    may have wanted more.
    """
    started = [item for item in managed_items if is_started(item)]
    used = sum(item.get('current_speed', 0) or 0 for item in started)
    reserved = sum(reserve_of(item) for item in started)
    err_num = err_den = 0.0
    capped = cap_bound = 0
    details = {}
    for item in started:
        key = item_key(item)
        actual = item.get('current_speed', 0) or 0
        before = previous.get(key)
        cap_hit = False
        if before is not None:
            err_num += abs(actual - before['reserve'])
            err_den += before['reserve']
            if before['limit'] > 0:
                capped += 1
                cap_hit = actual >= 0.9 * before['limit']
                cap_bound += cap_hit
        details[key] = {'reserve': reserve_of(item), 'cap_hit': cap_hit}
    state = {
        item_key(item): {'reserve': reserve_of(item), 'limit': limits.get(item['id'], 0) if item['source'] == 'qbit' else 0}
        for item in started
    }
    top = started[0] if started else None
    summary = {
        'pool': pool,
        'used': used,
        'reserved': reserved,
        'started': len(started),
        'capped': capped,
        'cap_bound': cap_bound,
        'err_num': err_num,
        'err_den': err_den,
        'top': top,
        'cv': [item['speed_cv'] for item in started if item.get('speed_cv') is not None],
    }
    return summary, details, state


def format_rate(value):
    return 'unlimited' if value == float('inf') else f'{format_speed_limit_bytes(value) if value > 0 else "0"}/s'


def log_cascade(summary, limit_sends, now):
    """Log the per-cycle [CASCADE] line and, every CASCADE_ROLLUP_SECONDS, [CASCADE-5M]."""
    pool = summary['pool']
    if not summary['started'] or pool == float('inf'):
        return
    fill = summary['used'] / pool if pool > 0 else 0
    err = summary['err_num'] / summary['err_den'] if summary['err_den'] > 0 else None
    top = summary['top']
    top_str = (
        f"top={top['source']}:{str(top['id'])[:8]} top_speed={format_rate(top.get('current_speed', 0) or 0)} "
        f"top_recent={format_rate(top.get('recent_speed', 0) or 0)}"
    )
    log_message(
        'INFO',
        f"[CASCADE] budget={format_rate(pool)} used={format_rate(summary['used'])} fill={fill:.0%} "
        f"reserved={format_rate(summary['reserved'])} started={summary['started']} capped={summary['capped']} "
        f"cap_bound={summary['cap_bound']} est_err={'-' if err is None else f'{err:.0%}'} "
        f"limit_sends={limit_sends} {top_str}",
    )

    rollup = cascade_rollup
    if rollup['started_at'] is None:
        rollup['started_at'] = now
    rollup['cycles'] += 1
    rollup['fill'] += fill
    rollup['err_num'] += summary['err_num']
    rollup['err_den'] += summary['err_den']
    rollup['capped'] += summary['capped']
    rollup['cap_bound'] += summary['cap_bound']
    rollup['limit_sends'] += limit_sends
    rollup['cv'].extend(summary['cv'])
    if now - rollup['started_at'] < CASCADE_ROLLUP_SECONDS:
        return
    cycles = rollup['cycles']
    cvs = sorted(rollup['cv'])
    median_cv = cvs[len(cvs) // 2] if cvs else None
    err_avg = rollup['err_num'] / rollup['err_den'] if rollup['err_den'] > 0 else None
    cap_bound_share = rollup['cap_bound'] / rollup['capped'] if rollup['capped'] else None
    log_message(
        'INFO',
        f"[CASCADE-5M] cycles={cycles} avg_fill={rollup['fill'] / cycles:.0%} "
        f"est_err={'-' if err_avg is None else f'{err_avg:.0%}'} "
        f"cap_bound_share={'-' if cap_bound_share is None else f'{cap_bound_share:.0%}'} "
        f"limit_sends={rollup['limit_sends']} median_speed_cv={'-' if median_cv is None else f'{median_cv:.2f}'}",
    )
    rollup.update({'started_at': now, 'cycles': 0, 'fill': 0.0, 'err_num': 0.0, 'err_den': 0.0,
                   'capped': 0, 'cap_bound': 0, 'limit_sends': 0, 'cv': []})


def update_nearly_done(items, current):
    """Return the nearly-done key set, with `finish_seconds` set on each item.

    A download enters when it would finish within NEARLY_DONE_SECONDS at its recent
    speed and stays until that estimate exceeds twice the threshold. A download
    with no recent speed never qualifies.
    """
    result = set()
    for item in items:
        remaining = item.get('remaining_bytes')
        speed = item.get('recent_speed', 0) or 0
        finish = remaining / speed if remaining is not None and speed > 0 else float('inf')
        item['finish_seconds'] = finish
        limit = NEARLY_DONE_SECONDS * (2 if item_key(item) in current else 1)
        if finish <= limit:
            result.add(item_key(item))
    return result


def effective_budget(current_limit, now):
    """Apply a lower limit at once and a higher one only after THROTTLE_RELEASE_SECONDS."""
    budget_history.append((now, current_limit))
    budget_history[:] = [(at, value) for at, value in budget_history if now - at <= THROTTLE_RELEASE_SECONDS]
    return min(value for _, value in budget_history)


def is_started(item):
    if item['source'] == 'sab':
        return item.get('state') == 'downloading' and not item.get('is_paused')
    return not item.get('is_paused') and not item.get('is_manual_pause')


def plan_torrent_limits(ranked, pool):
    """Return {torrent id: bytes/s limit, 0 = unlimited} for started torrents.

    Bandwidth cascades down the ranking: each started download reserves the larger
    of its smoothed and recent speed, and every torrent is capped at what the
    downloads above it leave, never below TORRENT_LIMIT_FLOOR. With an unknown or
    unlimited pool, every torrent is unlimited.
    """
    limits = {}
    left = pool
    for item in ranked:
        if not is_started(item):
            continue
        if item['source'] == 'qbit':
            if pool == float('inf') or left >= pool * 0.99:
                limits[item['id']] = 0
            else:
                limits[item['id']] = max(TORRENT_LIMIT_FLOOR, int(left))
        reserve = max(item.get('smoothed_speed', 0) or 0, item.get('recent_speed', 0) or 0)
        left = max(0, left - reserve)
    return limits


def limit_needs_update(current, wanted):
    if current <= 0 or wanted <= 0:
        return (current <= 0) != (wanted <= 0)
    return abs(wanted - current) > TORRENT_LIMIT_CHANGE_RATIO * current


def plan_ramp(ranked, new_ids, pool, observed, now):
    """Return ({id: action} for qBittorrent torrents to start or stop) under the ramp.

    Held and newly added torrents are candidates. Nearly-done and Prefetcharr
    candidates start at once. Otherwise up to RAMP_STEP candidates start, in rank
    order, when the budget is underused and the last ramp step is RAMP_INTERVAL_SECONDS
    old. New torrents that are not chosen are stopped and held. Started torrents are
    never stopped.
    """
    actions = {}
    candidates = [
        item for item in ranked
        if item['source'] == 'qbit' and (item.get('is_paused') or item['id'] in new_ids)
    ]
    if not candidates:
        return actions

    unlimited = pool == float('inf')
    ramp_due = unlimited or (
        observed < RAMP_FILL_RATIO * pool and now - ramp_state['last_ramp_at'] >= RAMP_INTERVAL_SECONDS
    )
    allowance = len(candidates) if unlimited else RAMP_STEP if ramp_due else 0
    used_step = False
    for item in candidates:
        priority = item.get('queue_tier') in {'nearly-done', 'prefetch'}
        if priority or allowance > 0:
            if not priority:
                allowance -= 1
                used_step = True
            if item.get('is_paused'):
                actions[item['id']] = 'start-priority' if priority else 'start-ramp'
        elif item['id'] in new_ids:
            actions[item['id']] = 'stop-hold-ramp'
    if used_step and not unlimited:
        ramp_state['last_ramp_at'] = now
    return actions


def apply_rate_limits(total_speed_limit, current_qbt_speed, current_sab_speed, active_items, qbt_limit_override=None):
    global historical_peak_speed, throttle_level
    global last_applied_sab_limit, last_applied_qbt_limit, last_applied_qbt_mode

    sab_target = total_speed_limit
    qbt_target = total_speed_limit

    top_source = active_items[0]['source'] if active_items else None
    pool = historical_peak_speed if total_speed_limit == float('inf') else total_speed_limit

    if pool > 0:
        if top_source == 'sab':
            sab_target = total_speed_limit
            qbt_target = max(pool - current_sab_speed, 1024)
        elif top_source == 'qbit':
            qbt_target = total_speed_limit
            sab_target = max(pool - current_qbt_speed, 1024)

    if qbt_limit_override is not None:
        qbt_target = min(qbt_target, qbt_limit_override)

    sab_target_log = 'unlimited' if sab_target == float('inf') else f'{format_speed_limit_bytes(sab_target)}/s'
    qbt_target_log = 'unlimited' if qbt_target == float('inf') else f'{format_speed_limit_bytes(qbt_target)}/s'
    pool_log = 'unlimited' if pool == float('inf') else f'{format_speed_limit_bytes(pool)}/s'
    log_message(
        'INFO',
        f'[LIMITS] priority_source={top_source or "none"} pool={pool_log} '
        f'targets=sab:{sab_target_log},qbit:{qbt_target_log}',
    )

    # --- SABNZBD ---
    if SAB_API_KEY:
        target_speed_string = '0' if sab_target == float('inf') else format_speed_limit_bytes(sab_target)
        if target_speed_string != last_applied_sab_limit:
            try:
                response = requests.get(
                    f"{SAB_HOST}/api",
                    params={
                        'mode': 'config',
                        'name': 'speedlimit',
                        'value': target_speed_string,
                        'apikey': SAB_API_KEY,
                        'output': 'json',
                    },
                    timeout=5,
                )
                if response.status_code == 200:
                    speed_str = "Unlimited" if target_speed_string == "0" else target_speed_string
                    log_message('INFO', f"[SAB] Download limit set to {speed_str}")
                    last_applied_sab_limit = target_speed_string
                else:
                    log_error(f"[SAB] Limit update returned HTTP {response.status_code}", response.text)
            except Exception as exc:
                log_error('[SAB] Limit update failed', exc)

    # --- QBITTORRENT ---
    qbt_limit_bytes = -1 if qbt_target == float('inf') else int(qbt_target)
    mode_val = 1 if throttle_level > 0 else 0
    
    if qbt_limit_bytes != last_applied_qbt_limit or mode_val != last_applied_qbt_mode:
        try:
            session = qbt_login_session()
            prefs_payload = {"dl_limit": qbt_limit_bytes, "alt_dl_limit": qbt_limit_bytes}
            prefs_response = session.post(f"{QBT_HOST}/api/v2/app/setPreferences", data={'json': json.dumps(prefs_payload)}, timeout=5)
            prefs_response.raise_for_status()
            mode_response = session.post(f"{QBT_HOST}/api/v2/transfer/setSpeedLimitsMode", data={'mode': mode_val}, timeout=5)
            mode_response.raise_for_status()
            
            speed_str = "Unlimited" if qbt_limit_bytes == -1 else format_speed_limit_bytes(qbt_limit_bytes)
            mode_str = f"Alt Mode (Stage {throttle_level})" if throttle_level > 0 else "Regular Mode"
            log_message('INFO', f"[QBT] Download limit set to {speed_str} ({mode_str})")
            
            last_applied_qbt_limit = qbt_limit_bytes
            last_applied_qbt_mode = mode_val
        except Exception as exc:
            log_error('[QBT] Limit update failed', exc)


def qbt_apply_actions(items, actions, now):
    """Send stops, starts and tag releases for qBittorrent, logging each with its reason."""
    by_id = {item['id']: item for item in items if item['source'] == 'qbit'}
    stops = [item_id for item_id, action in actions.items() if action.startswith('stop-') and item_id in by_id]
    starts = [item_id for item_id, action in actions.items() if action.startswith('start-') and item_id in by_id]
    releases = [item_id for item_id, item in by_id.items() if item.get('user_started')]
    if not (stops or starts or releases):
        return

    try:
        session = qbt_login_session()
        if stops:
            hashes = '|'.join(stops)
            session.post(f"{QBT_HOST}/api/v2/torrents/addTags", data={'hashes': hashes, 'tags': HELD_TAG}, timeout=10)
            resp = session.post(f"{QBT_HOST}/api/v2/torrents/stop", data={'hashes': hashes}, timeout=10)
            if resp.status_code == 404:
                session.post(f"{QBT_HOST}/api/v2/torrents/pause", data={'hashes': hashes}, timeout=10)
        if starts:
            hashes = '|'.join(starts)
            resp = session.post(f"{QBT_HOST}/api/v2/torrents/start", data={'hashes': hashes}, timeout=10)
            if resp.status_code == 404:
                session.post(f"{QBT_HOST}/api/v2/torrents/resume", data={'hashes': hashes}, timeout=10)
        if starts or releases:
            session.post(
                f"{QBT_HOST}/api/v2/torrents/removeTags",
                data={'hashes': '|'.join(starts + releases), 'tags': HELD_TAG},
                timeout=10,
            )
    except Exception as exc:
        log_error('[QBT] Failed to start/stop torrents', exc)
        return

    for item_id in stops:
        qbt_recent_toggles[item_id] = (False, now)
    for item_id in starts:
        qbt_recent_toggles[item_id] = (True, now)
    for verb, ids in (('stop', stops), ('start', starts), ('release', releases)):
        for item_id in ids:
            reason = actions.get(item_id, 'user-started')
            log_message(
                'INFO',
                f"[QBT] {verb} id={item_id[:8]} tier={by_id[item_id].get('queue_tier', '-')} reason={reason}",
            )


def qbt_apply_torrent_limits(items, limits):
    """Send per-torrent download limits that changed enough; returns the number sent."""
    by_id = {item['id']: item for item in items if item['source'] == 'qbit'}
    groups = {}
    for item_id, wanted in limits.items():
        if limit_needs_update(by_id[item_id].get('dl_limit', 0), wanted):
            groups.setdefault(wanted, []).append(item_id)
    if not groups:
        return 0
    try:
        session = qbt_login_session()
        for wanted, ids in groups.items():
            session.post(
                f"{QBT_HOST}/api/v2/torrents/setDownloadLimit",
                data={'hashes': '|'.join(ids), 'limit': wanted},
                timeout=10,
            )
    except Exception as exc:
        log_error('[QBT] Failed to set per-torrent limits', exc)
        return 0
    changes = ' '.join(
        f"{item_id[:8]}={'unlimited' if wanted == 0 else format_speed_limit_bytes(wanted)}"
        for wanted, ids in groups.items() for item_id in ids
    )
    log_message('INFO', f'[QBT] Per-torrent limits: {changes}')
    return sum(len(ids) for ids in groups.values())


def plan_status_tags(qbt_items, limits, stage, sab_priority):
    """Return {hash_id: status_tag_or_None} for the dominant throttle reason per torrent.

    Precedence: held (uses HELD_TAG, so no extra status tag) > sab-priority >
    capped > stream-hard > stream-soft. Manually paused torrents receive None.
    """
    desired = {}
    for item in qbt_items:
        if item.get('source') != 'qbit':
            continue
        item_id = item['id']
        if item.get('is_manual_pause') or item.get('is_paused'):
            desired[item_id] = None
        elif sab_priority:
            desired[item_id] = STATUS_TAG_SAB_PRIORITY
        elif limits.get(item_id, 0) > 0:
            desired[item_id] = STATUS_TAG_CAPPED
        elif stage == 2:
            desired[item_id] = STATUS_TAG_STREAM_HARD
        elif stage == 1:
            desired[item_id] = STATUS_TAG_STREAM_SOFT
        else:
            desired[item_id] = None
    return desired


def qbt_sync_status_tags(qbt_items, desired_tags, stale_tags=None):
    """Add or remove informational status tags when a torrent's dominant reason changes."""
    to_add = {}
    to_remove = {}
    for item in qbt_items:
        if item.get('source') != 'qbit':
            continue
        item_id = item['id']
        current = set(item.get('tags') or ()) & STATUS_TAG_SET
        wanted = desired_tags.get(item_id)
        for tag in current:
            if tag != wanted:
                to_remove.setdefault(tag, []).append(item_id)
        if wanted and wanted not in current:
            to_add.setdefault(wanted, []).append(item_id)

    stale_ids = []
    for item_id, tags in (stale_tags or {}).items():
        for tag in set(tags) & STATUS_TAG_SET:
            to_remove.setdefault(tag, []).append(item_id)
            stale_ids.append(item_id)

    if not to_add and not to_remove:
        return 0

    try:
        session = qbt_login_session()
        for tag, ids in to_remove.items():
            session.post(
                f"{QBT_HOST}/api/v2/torrents/removeTags",
                data={'hashes': '|'.join(ids), 'tags': tag},
                timeout=10,
            )
        for tag, ids in to_add.items():
            session.post(
                f"{QBT_HOST}/api/v2/torrents/addTags",
                data={'hashes': '|'.join(ids), 'tags': tag},
                timeout=10,
            )
    except Exception as exc:
        log_error('[QBT] Failed to sync status tags', exc)
        return 0

    if stale_tags and stale_ids:
        for item_id in stale_ids:
            stale_tags.pop(item_id, None)

    parts = [f"+{tag}({len(ids)})" for tag, ids in sorted(to_add.items())]
    parts += [f"-{tag}({len(ids)})" for tag, ids in sorted(to_remove.items())]
    log_message('INFO', f"[QBT] Status tags: {' '.join(parts)}")
    return sum(len(ids) for ids in to_add.values()) + sum(len(ids) for ids in to_remove.values())


def log_queue_diagnostics(managed_items, all_items, actions, limits, details=None):
    details = details or {}
    for index, item in enumerate(managed_items[:QUEUE_DIAGNOSTIC_MAX_ITEMS], start=1):
        season, episode = item.get('priority', (999, 999))[:2]
        parsed = f"tv:S{season:02}E{episode:02}" if item.get('is_tv') and episode < 999 else (
            f"tv:S{season:02}pack" if item.get('is_tv') else 'movie'
        )
        title = f" title={json.dumps(str(item.get('name', ''))[:120], ensure_ascii=True)}"
        remaining = item.get('remaining_bytes')
        if item['source'] == 'sab':
            state = 'sab'
        elif item.get('is_paused'):
            state = 'held'
        else:
            limit = limits.get(item['id'], item.get('dl_limit', 0))
            state = 'limit=unlimited' if limit <= 0 else f'limit={format_speed_limit_bytes(limit)}'
        finish = item.get('finish_seconds', float('inf'))
        finish_str = '-' if finish == float('inf') else str(int(finish))
        detail = details.get(item_key(item))
        cascade = ''
        if detail is not None:
            cv = item.get('speed_cv')
            cascade = (
                f" reserve_bytes={int(detail['reserve'])} cap_hit={int(detail['cap_hit'])}"
                f" speed_cv={'-' if cv is None else f'{cv:.2f}'}"
            )
        log_message(
            'DEBUG',
            f"[QUEUE] rank={index} source={item.get('source')} id={str(item.get('id', ''))[:8]} "
            f"tier={item.get('queue_tier', '-')} {state} action={actions.get(item.get('id'), '-')} parsed={parsed} "
            f"remaining_bytes={'unknown' if remaining is None else remaining} "
            f"speed_bytes={item.get('current_speed', 0)} recent_bytes={int(item.get('recent_speed', 0) or 0)} "
            f"finish_s={finish_str}{cascade}{title}",
        )
    rows_written = min(len(managed_items), QUEUE_DIAGNOSTIC_MAX_ITEMS)
    omitted = max(0, len(managed_items) - rows_written)
    for item in all_items:
        if not item.get('is_manual_pause'):
            continue
        if rows_written >= QUEUE_DIAGNOSTIC_MAX_ITEMS:
            omitted += 1
            continue
        title = f" title={json.dumps(str(item.get('name', ''))[:120], ensure_ascii=True)}"
        log_message(
            'DEBUG',
            f"[QUEUE] rank=- source={item.get('source')} id={str(item.get('id', ''))[:8]} "
            f"tier=manual-pause action=excluded{title}",
        )
        rows_written += 1
    if omitted:
        log_message('DEBUG', f'[QUEUE] omitted={omitted}')


def rebalance_downloads():
    global historical_peak_speed, nearly_done_keys, previous_rank, qbt_known_ids, cascade_previous

    # Refresh the Prefetcharr signal before we decide which titles are actually hot.
    update_prefetch_shows()

    with queue_lock:
        now = time.time()
        qbt_items = qbt_get_downloads()
        sab_items = sab_get_downloads()
        if qbt_items is None:
            # Keep known ids, speed history and ranks: forgetting them would make every
            # running torrent look new, and the ramp would stop it, on the next good poll.
            total_limit = effective_budget(get_effective_total_speed(), now)
            sab_current = sum(item['current_speed'] or 0 for item in sab_items)
            apply_rate_limits(total_limit, 0, sab_current, [item for item in sab_items if is_started(item)])
            log_message('INFO', '[REBALANCE] skipped: qBittorrent could not be read')
            return
        qbt_check_queueing(qbt_items, now)
        all_items = qbt_items + sab_items

        qbt_current = sum(item['current_speed'] or 0 for item in qbt_items)
        sab_current = sum(item['current_speed'] or 0 for item in sab_items)
        combined_current = qbt_current + sab_current

        if throttle_level == 0 and parse_size_to_bytes(FULL_SPEED) == 0:
            historical_peak_speed = max(historical_peak_speed, combined_current)
            stage_limit = float('inf')
        else:
            stage_limit = get_effective_total_speed()
        total_limit = effective_budget(stage_limit, now)
        pool = historical_peak_speed if total_limit == float('inf') and historical_peak_speed > 0 else total_limit
        limit_str = 'unlimited' if total_limit == float('inf') else f'{format_speed_limit_bytes(total_limit)}/s'

        qbt_ids = {item['id'] for item in qbt_items}
        new_ids = set() if qbt_known_ids is None else {
            item['id'] for item in qbt_items if item['id'] not in qbt_known_ids and not item.get('is_paused')
        }
        qbt_known_ids = qbt_ids

        if not all_items:
            update_sab_speed_probe(0, 0, False, False, None)
            apply_rate_limits(total_limit, 0, 0, [], qbt_limit_override=None)
            qbt_sync_status_tags([], {}, stale_tags=qbt_stale_status_tags)
            log_message(
                'INFO',
                f'[REBALANCE] stage={throttle_level} limit={limit_str} observed=0/s '
                'items=0 ranked=0 started=0 held=0 manual_paused=0',
            )
            return

        for item in all_items:
            item['is_prefetch'] = is_prefetch_target(item, active_prefetch_shows)
        update_speed_history(all_items, now)
        nearly_done_keys = update_nearly_done(all_items, nearly_done_keys)

        managed_items = queue_priority_order(all_items, nearly_done=nearly_done_keys, previous=previous_rank)
        previous_rank = {item_key(item): index for index, item in enumerate(managed_items)}

        # A new torrent's own speed must not make the budget look full and hold it back.
        observed = sum(item.get('smoothed_speed', 0) or 0 for item in all_items if item['id'] not in new_ids)
        actions = plan_ramp(managed_items, new_ids, pool, observed, now)
        for item in managed_items:
            if item['source'] == 'qbit' and item['id'] in actions:
                item['is_paused'] = actions[item['id']].startswith('stop-')
        limits = plan_torrent_limits(managed_items, pool)
        cascade_summary, cascade_details, cascade_previous = cascade_report(
            managed_items, limits, pool, cascade_previous
        )

        qbt_order = [item['id'] for item in managed_items if item['source'] == 'qbit']
        if (
            qbt_order != qbt_queue_sync_state['order']
            and now - qbt_queue_sync_state['at'] >= QBT_QUEUE_SYNC_MIN_SECONDS
        ):
            qbt_queue_sync_state['at'] = now
            if qbt_sync_queue_order([item for item in managed_items if item['source'] == 'qbit']):
                qbt_queue_sync_state['order'] = qbt_order
        sab_sync_queue_order(managed_items)

        started_items = [item for item in managed_items if is_started(item)]
        qbt_managed = [item for item in managed_items if item['source'] == 'qbit']
        top_item = started_items[0] if started_items else None
        top_label = f"{top_item['source']}:{str(top_item['id'])[:8]}" if top_item else 'none'
        current_str = (
            f"qbit:{format_speed_limit_bytes(qbt_current)}/s "
            f"sab:{format_speed_limit_bytes(sab_current)}/s "
            f"total:{format_speed_limit_bytes(combined_current)}/s"
        )
        pool_str = 'unlimited' if pool == float('inf') else f'{format_speed_limit_bytes(pool)}/s'
        log_message(
            'INFO',
            f"[REBALANCE] stage={throttle_level} limit={limit_str} pool={pool_str} observed={current_str} "
            f"items={len(all_items)} ranked={len(managed_items)} started={len(started_items)} "
            f"held={sum(bool(item.get('is_paused')) for item in qbt_managed)} "
            f"capped={sum(limit > 0 for limit in limits.values())} "
            f"manual_paused={sum(bool(item.get('is_manual_pause')) for item in all_items)} "
            f"nearly_done={len([item for item in managed_items if item['queue_tier'] == 'nearly-done'])} "
            f"prefetch={sum(bool(item.get('is_prefetch')) for item in managed_items)} top={top_label}",
        )

        if QUEUE_DIAGNOSTICS:
            log_queue_diagnostics(managed_items, all_items, actions, limits, cascade_details)

        sab_active = any(
            item['state'] == 'downloading' and not item['is_paused'] for item in sab_items
        )
        qbt_active = any(
            item['state'] in {'downloading', 'forceddl'} and not item['is_paused'] for item in qbt_items
        )
        qbt_limit_override = update_sab_speed_probe(
            qbt_current,
            sab_current,
            sab_active,
            qbt_active,
            top_item['source'] if top_item else None,
        )
        apply_rate_limits(
            total_limit,
            qbt_current,
            sab_current,
            started_items,
            qbt_limit_override=qbt_limit_override,
        )
        qbt_apply_actions(managed_items, actions, now)
        limit_sends = qbt_apply_torrent_limits(managed_items, limits)
        sab_priority = (
            (top_item is not None and top_item['source'] == 'sab' and sab_active)
            or qbt_limit_override is not None
        )
        desired_status_tags = plan_status_tags(qbt_items, limits, throttle_level, sab_priority)
        qbt_sync_status_tags(qbt_items, desired_status_tags, stale_tags=qbt_stale_status_tags)
        log_cascade(cascade_summary, limit_sends, now)


# Publicly exposed throttle state for the rest of the app. The logic intentionally refuses to
# escalate from hard back to soft or from soft back to full unless the trigger changes.
def set_throttles(level: int, reason: str, allow_downgrade: bool = False):
    global throttle_level
    if level == 1 and throttle_level == 2 and not allow_downgrade: return
    if level == throttle_level: return

    throttle_level = level
    if throttle_level == 2:
        log_message('INFO', f"[ACTION] Engaging HARD Throttles (Trigger: {reason})")
    elif throttle_level == 1:
        log_message('INFO', f"[ACTION] Engaging SOFT Throttles (Trigger: {reason})")
    else:
        log_message('INFO', f"[ACTION] Releasing all throttles (Trigger: {reason})")

    rebalance_downloads()


def sync_with_tracearr():
    if not TRACEARR_TOKEN:
        log_message('INFO', '[TRACEARR] No API token provided; background sync will still rebalance downloads.')

    log_message('INFO', f"[TRACEARR] Background sync started; polling every {TRACEARR_SYNC_INTERVAL} seconds.")


    while True:
        if TRACEARR_TOKEN:
            try:
                headers = {'accept': 'application/json', 'Authorization': f'Bearer {TRACEARR_TOKEN}'}
                url = f"{TRACEARR_URL}/api/v1/public/streams"
                response = requests.get(url, headers=headers, timeout=10)

                if response.status_code == 200:
                    data = response.json()
                    raw_streams = data.get('data', [])
                    streams = [s for s in raw_streams if s.get('state') == 'playing']
                    
                    total_streams = len(streams)
                    max_bitrate_kbps = 0
                    
                    for stream in streams:
                        bitrate = stream.get('bitrate', 0)
                        if bitrate > max_bitrate_kbps: max_bitrate_kbps = bitrate

                    if total_streams == 0: set_throttles(0, reason="Tracearr reports 0 streams")
                    elif total_streams >= HARD_THROTTLE_STREAMS: set_throttles(2, reason=f"Stream count reached {total_streams}")
                    elif max_bitrate_kbps >= HARD_THROTTLE_BITRATE: set_throttles(2, reason=f"High bitrate detected ({max_bitrate_kbps} Kbps)")
                    else: set_throttles(1, reason=f"Active stream ({max_bitrate_kbps} Kbps)", allow_downgrade=True)
                        
                else:
                    log_error(f"[TRACEARR] Request returned HTTP {response.status_code}", response.text)
            except Exception as exc:
                log_error('[TRACEARR] Failed to connect', exc)

        rebalance_downloads()
        time.sleep(TRACEARR_SYNC_INTERVAL)


@app.route('/health', methods=['GET'])
def health_check():
    """Lightweight liveness check for container healthchecks."""
    return jsonify({'status': 'ok'}), 200


@app.route('/api/downloads', methods=['GET'])
def downloads_api():
    """Return read-only normalized queue state for internal consumers."""
    if not THROTTLARR_API_TOKEN:
        return jsonify({'error': 'endpoint token is not configured'}), 503

    supplied_token = request.headers.get('X-Throttlarr-Token', '')
    if not hmac.compare_digest(supplied_token, THROTTLARR_API_TOKEN):
        return jsonify({'error': 'unauthorized'}), 401

    with queue_lock:
        downloads = (qbt_get_downloads() or []) + sab_get_downloads()

    return jsonify({
        'updated_at': int(time.time()),
        'downloads': [serialize_download_item(item) for item in downloads]
    })


# Media server webhooks are the fast path for "the user is actively watching" signals.
# They are intentionally lightweight and only push the app into the soft-throttle phase.
@app.route('/plex', methods=['POST'])
def plex_webhook():
    payload = request.form.get('payload')
    if not payload: return "No payload", 400
    try:
        event = json.loads(payload).get('event')
        if event in ['media.play', 'media.resume']: set_throttles(1, reason=f"Plex Webhook ({event})")
    except Exception: pass
    return "OK", 200


@app.route('/jellyfin', methods=['POST'])
def jellyfin_webhook():
    data = request.get_json(force=True, silent=True)
    if not data: return "No payload", 400
    event = data.get('NotificationType')
    if event in ['PlaybackStart', 'PlaybackUnpause']: set_throttles(1, reason=f"Jellyfin Webhook ({event})")
    return "OK", 200


@app.route('/emby', methods=['POST'])
def emby_webhook():
    data = request.get_json(force=True, silent=True)
    if not data: return "No payload", 400
    event = data.get('Event')
    if event in ['playback.start', 'playback.unpause']: set_throttles(1, reason=f"Emby Webhook ({event})")
    return "OK", 200


# Start the background poller once, when the Flask app boots. The process is daemonized so
# the service can keep running without holding the app open.
def start_background_threads():
    log_message('INFO', '[SYSTEM] Initializing background sync thread')
    thread = threading.Thread(target=sync_with_tracearr, daemon=True)
    thread.start()

is_flask_reloader = os.environ.get('FLASK_DEBUG') == '1' or os.environ.get('FLASK_ENV') == 'development'

if is_flask_reloader:
    if os.environ.get('WERKZEUG_RUN_MAIN') == 'true':
        start_background_threads()
else:
    start_background_threads()

if __name__ == '__main__':
    app.run(host='0.0.0.0', port=5000)

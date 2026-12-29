"""Public Twitch reads without a sign-in: the clips and VODs of a channel, and where each clip is in its VOD.

yt-dlp owns the requests, so a Twitch change is fixed by a yt-dlp update. It runs in the helper Python because the
packaged app does not hold it.
"""
from __future__ import annotations

import json
from pathlib import Path
import re
import subprocess
import uuid

from native.core.twitch_inbox import TwitchVod
from native.services.vod_slicer import _CREATION_FLAGS, SliceError, _run_cancellable, ytdlp_command, ytdlp_python

PERIODS = {'day': '24hr', 'week': '7d', 'month': '30d', 'all': 'all'}

_READ = r'''
import json, sys
wheel, action, value, extra = sys.argv[1:5]
if wheel:
    sys.path.insert(0, wheel)
import yt_dlp
from yt_dlp.utils import DownloadError, ExtractorError
ydl = yt_dlp.YoutubeDL({'quiet': True, 'no_warnings': True, 'extract_flat': True, 'cachedir': False})

def start(clip):
    # Twitch gives the end of the clip in the VOD. The real start is up to 4 seconds from this value.
    end = clip.get('videoOffsetSeconds')
    return None if end is None else max(0, end - clip['durationSeconds'])

def clips(slugs):
    if not slugs:
        return []
    reader = ydl.get_info_extractor('TwitchClips')
    reader.initialize()
    found = []
    for first in range(0, len(slugs), 30):
        answers = reader._download_gql('clips', [
            {'operationName': 'ShareClipRenderStatus', 'variables': {'slug': slug}} for slug in slugs[first:first + 30]], None)
        found += [answer['data']['clip'] for answer in answers]
    return [clip and {
        'clip': clip['slug'], 'title': clip['title'], 'channel': clip['broadcaster']['login'], 'created': clip['createdAt'],
        'duration': clip['durationSeconds'], 'views': clip['viewCount'], 'url': clip['url'],
        'vod': (clip.get('video') or {}).get('id'), 'vod_start': start(clip)} for clip in found]

try:
    if action == 'channel-clips':
        page = ydl.extract_info(f'https://www.twitch.tv/{value}/clips?filter=clips&range={extra}', download=False)
        result = [{'clip': item['url'].rsplit('/', 1)[1]} for item in page['entries'] if item]
    elif action == 'channel-vods':
        page = ydl.extract_info(f'https://www.twitch.tv/{value}/videos?filter=archives&sort=time', download=False)
        result = [{'vod': item['id'].lstrip('v'), 'title': item['title'], 'duration': item['duration']} for item in page['entries']]
    elif action == 'clips':
        result = clips(json.loads(value))
    else:
        reader = ydl.get_info_extractor('TwitchVod')
        reader.initialize()
        result = reader._download_info(value)
except (DownloadError, ExtractorError) as error:
    print(json.dumps({'error': str(error)[:300]}))
else:
    print(json.dumps({'result': result}))
'''


class TwitchPublicError(RuntimeError):
    """The message is plain language and safe to show to the creator."""


def _read(python, action, value, extra=''):
    program, wheel = ytdlp_python(python)
    try:
        done = subprocess.run([program, '-X', 'utf8', '-c', _READ, wheel, action, value, extra], capture_output=True,
                              encoding='utf-8', errors='replace', creationflags=_CREATION_FLAGS, timeout=120)
    except subprocess.TimeoutExpired:
        raise TwitchPublicError('Twitch took too long to answer.') from None
    try:
        answer = json.loads(done.stdout)
    except json.JSONDecodeError:
        raise TwitchPublicError('Clipline could not read from Twitch: ' + done.stderr.strip()[-300:]) from None
    if 'error' in answer:
        raise TwitchPublicError('Clipline could not read from Twitch: ' + answer['error'])
    return answer['result']


def clip_slug(reference: str) -> str:
    match = re.fullmatch(r'(?:https://\S+/)?([A-Za-z0-9_-]+)(?:\?\S*)?', reference.strip())
    if match is None:
        raise TwitchPublicError(f'"{reference}" is not a Twitch clip link.')
    return match.group(1)


def channel_clips(python, channel: str, *, period: str, count: int, with_vod: bool) -> list[dict]:
    """Clips by views. ``with_vod`` keeps only clips whose VOD is still on Twitch."""
    slugs = [item['clip'] for item in _read(python, 'channel-clips', channel, PERIODS[period])]
    found = []
    for first in range(0, len(slugs), 30):
        batch = _read(python, 'clips', json.dumps(slugs[first:first + 30]))
        found.extend(clip for clip in batch if clip and (not with_vod or has_vod(clip)))
        if len(found) >= count:
            break
    return sorted(found, key=lambda clip: -clip['views'])[:count]


def has_vod(clip: dict) -> bool:
    return bool(clip['vod']) and clip['vod_start'] is not None


def public_clip(python, reference: str) -> dict:
    clip = _read(python, 'clips', json.dumps([clip_slug(reference)]))[0]
    if clip is None:
        raise TwitchPublicError('This clip is no longer on Twitch.')
    return clip


def channel_vods(python, channel: str) -> list[dict]:
    return _read(python, 'channel-vods', channel)


def public_vod(python, vod_id: str) -> TwitchVod:
    value = _read(python, 'vod', vod_id)
    return TwitchVod(
        id=vod_id, user_id=value['owner']['id'], user_login=value['owner']['login'], title=value['title'] or '',
        created_at=value['createdAt'], duration_us=value['lengthSeconds'] * 1_000_000, view_count=value['viewCount'] or 0,
        source_url=f'https://www.twitch.tv/videos/{vod_id}')


def download_clip(python, clip: dict, folder: Path, *, ffmpeg, cancel=None) -> Path:
    folder.mkdir(parents=True, exist_ok=True)
    target = folder / f'clip-{uuid.uuid4().hex[:10]}.mp4'
    _run_cancellable(
        ytdlp_command(python) + ['--no-playlist', '--no-progress', '--quiet', '--no-part', '--no-cache-dir',
                                 '--ffmpeg-location', str(ffmpeg), '-o', str(target), clip['url']],
        folder=folder, cancel=cancel, timeout_seconds=900, failure='Clipline could not get this clip from Twitch.')
    if not target.is_file():
        raise SliceError('Clipline could not get this clip from Twitch.', code='VOD_UNAVAILABLE')
    return target

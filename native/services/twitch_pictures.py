"""Where the pictures of a channel's streams are: one per stream, and the frames Twitch keeps along one stream.

yt-dlp owns the requests. It runs in the helper Python because the packaged app does not hold it.
"""
import json
import sys

from native.services import packaged_runtime

_READ = r'''
import json, sys, urllib.parse
wheel, action, value = sys.argv[1:4]
if wheel:
    sys.path.insert(0, wheel)
import yt_dlp
ydl = yt_dlp.YoutubeDL({'quiet': True, 'no_warnings': True, 'extract_flat': True, 'cachedir': False})
if action == 'streams':
    page = ydl.extract_info(f'https://www.twitch.tv/{value}/videos?filter=archives&sort=time', download=False)
    result = {item['id'].lstrip('v'): item.get('thumbnail') for item in page['entries']}
else:
    reader = ydl.get_info_extractor('TwitchVod')
    reader.initialize()
    where = reader._download_info(value)['storyboard']
    sheets = max(reader._download_json(where, value), key=lambda sheets: sheets['width'])
    result = {name: sheets[name] for name in ('count', 'width', 'height', 'rows', 'cols', 'interval')}
    result['images'] = [urllib.parse.urljoin(where, name) for name in sheets['images']]
print(json.dumps(result))
'''


def command(action, value):
    """The command that prints them as JSON: ``streams`` of a channel name, or ``frames`` of a VOD id."""
    package, program, wheel = packaged_runtime.package_root(), sys.executable, ''
    if package is not None:
        layout = json.loads((package / packaged_runtime.PACKAGE_MANIFEST).read_text(encoding='utf8'))['layout']
        program, wheel = str(package / layout['python']), str(package / layout['ytdlp_wheel'])
    return [program, '-X', 'utf8', '-c', _READ, wheel, action, value]

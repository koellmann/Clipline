"""Plain words for a failed job: what went wrong and what to do next."""
import json
from pathlib import Path
import shutil


LOW_SPACE = 512 * 1024**2
REPEATS = ' If it happens again, restart Clipline.'


def drive_full(path):
    """The advice when the drive that holds a job is almost full, or an empty string."""
    try:
        free = shutil.disk_usage(path).free
    except OSError:
        return ''
    if free >= LOW_SPACE:
        return ''
    return f'the drive {Path(path).drive} has only {free // 1024**2} MB free. Free some space, then try again.'


_SOURCE_CHANGED = 'the source file changed or was in use. Close other programs that use it, then try again.'
_REINSTALL_CAPTIONS = 'the installed caption files are missing or changed. Choose More caption models or Set up captions, and install this model again.'
_AUDIO = 'Clipline cannot read the sound of this source reliably. Convert the source to MP4 with AAC sound, add it again, then try again.'
_CAPTIONS = {
    'CANCELLED': 'you cancelled it. Reload captions when ready.',
    'TIMEOUT': 'it took longer than the time limit. Use a shorter Moment, or close other programs, then try again.',
    'WORKER_CRASH': 'the caption program stopped unexpectedly. The PC may be low on memory. Close other programs, then try again.',
    'BACKEND_FAILURE': 'the caption model could not finish. The PC or its graphics card may be low on memory. Close other programs, '
                       'then try again. If it happens again, choose a smaller caption model.',
    'INVALID_VOCABULARY': 'the names and words saved in the Creator Kit cannot be used. Check the Vocabulary list of the Creator Kit, then try again.',
    'SOURCE_TOO_LARGE': 'the sound is too long for one caption job. Use a shorter Moment.',
    'MISSING_AUDIO': 'the source has no sound. Choose a source with sound.',
    'INVALID_CHANNEL': 'the chosen audio channels are not in the source. Reload captions and choose the audio again.',
    'INVALID_RANGE': 'captions work with sources of up to 3 minutes, and the Moment must be inside the sound of the source. '
                     'Convert a shorter range with Add recording or VOD, then try again.',
    'PROCESS_CLEANUP_FAILED': 'the caption program did not stop. Restart Clipline, then try again.',
    'LAUNCH_OR_IO_FAILURE': 'the caption program could not start or save its result. Check that antivirus software does not block Clipline, then try again.',
    **dict.fromkeys(('PROFILE_UNAVAILABLE', 'PROFILE_MISMATCH', 'PROFILE_CHANGED', 'INVALID_PROFILE', 'PROFILE_TOOL_MISMATCH'),
                    _REINSTALL_CAPTIONS),
    **dict.fromkeys(('SOURCE_CHANGED', 'SOURCE_MISMATCH', 'SOURCE_BUSY'), _SOURCE_CHANGED),
    **dict.fromkeys(('UNSUPPORTED_CLOCK', 'PCM_CLOCK_MISMATCH', 'PCM_LIMIT', 'INVALID_PROBE', 'AUDIO_MISMATCH', 'TOOL_FAILED'), _AUDIO),
}


def caption_failure(code, folder):
    reason = drive_full(folder) or _CAPTIONS.get(code) or f'an internal step failed ({code or "no code"}). Try again.' + REPEATS
    return 'Captions were not made: ' + reason + ' Your earlier captions did not change.'


_TWITCH = 'Twitch did not give Clipline this clip. Check that the clip still exists and that you are online, then try again.'
_DOWNLOADS = {
    'UNSUPPORTED_SOURCE': 'this clip has a video or sound format that Clipline cannot edit. Convert it to an H.264 MP4 file, then add that file.',
    'DURATION_LIMIT': 'the clip is longer than the 3-minute limit for a Twitch clip download. Use Add recording or VOD instead.',
    'BYTE_LIMIT': 'the clip is larger than the 2 GB limit.',
    'DEADLINE': 'the download took longer than the time limit. Check your internet connection, then try again.',
    'TRANSFER_FAILED': 'the connection to Twitch failed. Check your internet connection, then try again.',
    'PROBE_FAILED': 'the downloaded file cannot be read as a video. Try again.',
    'PUBLICATION_FAILED': 'Clipline could not save the file in its library. Try again.' + REPEATS,
    **dict.fromkeys(('SOURCE_CHANGED', 'SELECTED_IDENTITY_CHANGED', 'REQUEST_BINDING_CHANGED'),
                    'the clip record changed during the download. Refresh the clips, then try again.'),
    **dict.fromkeys(('SOURCE_UNAVAILABLE', 'HTTP_STATUS', 'REDIRECT_LIMIT', 'INVALID_BODY', 'INVALID_LENGTH', 'INVALID_TRANSPORT'), _TWITCH),
}


def download_failure(code, folder):
    reason = drive_full(folder) or _DOWNLOADS.get(code) or f'an internal step failed ({code or "no code"}). Try again.' + REPEATS
    return 'The clip was not downloaded: ' + reason


_CHECK = 'the finished video did not pass the check of its picture, sound and length. Export again.' + REPEATS
_EXPORTS = (
    ('deadline expired', 'it took longer than the time limit. Close other programs, or export one format at a time.'),
    ('ended without its expected reply', 'the video engine stopped unexpectedly. Close other programs, then export again. '
                                         'If it happens again, update the graphics driver.'),
    ('executable changed', 'a program file of Clipline changed. Install Clipline again.'),
    ('bytes changed', _SOURCE_CHANGED),
    ('read guard was not acquired', _SOURCE_CHANGED),
    ('full decode', _CHECK), ('decode child failed', _CHECK), ('timing', _CHECK), ('duration', _CHECK),
    ('metadata', _CHECK), ('streams', _CHECK), ('presentation', _CHECK),
)


def export_failure(directory, fault=''):
    """The cause of a failed export, from its own record. The caller says what happened to the files."""
    directory = Path(directory)
    full = drive_full(directory if directory.exists() else directory.anchor)
    if full:
        return 'The export did not finish: ' + full
    offline, engine = [], ''
    try:
        runtime = json.loads((directory / 'runtime.json').read_text(encoding='utf8'))
        fault = fault or runtime.get('fault') or ''
        for output in (runtime.get('native') or {}).get('outputs') or []:
            terminal = output.get('terminal') or {}
            offline += terminal.get('offlineMedia') or []
            engine = engine or str((terminal.get('result') or {}).get('error') or '')
    except (OSError, ValueError, AttributeError, TypeError):
        pass
    if offline:
        reason = 'a video, image or sound file in this edit is missing. Put the file back in its folder, then export again.'
    else:
        reason = next((text for part, text in _EXPORTS if part in fault), '')
        if not reason:
            detail = (engine or fault.split(': ', 1)[-1]).strip().rstrip('.')[:200]
            reason = ('the video engine reported "' + detail + '".' if detail else 'the video engine gave no reason.') + ' Export again.' + REPEATS
    return 'The export did not finish: ' + reason

"""A timed transcript of a whole recording, made in parts so that a stopped job continues where it was."""
from pathlib import Path
import subprocess
import tempfile

from native.agent.errors import AgentError
from native.agent.store import digest, read_json, write_json
from native.services import whisper_cpp

PART_SECONDS = 300
OVERLAP_SECONDS = 4
PAUSE_SECONDS = 0.8
MAX_LINE_WORDS = 14


def path_for(studio, source, track):
    key = digest([source['identity']['sample_sha256'], track, whisper_cpp.MODEL_NAME, PART_SECONDS])[:16]
    return studio.agent / 'transcripts' / f'{source["id"]}-{key}.json'


def lines(words):
    rows, current = [], []

    def close():
        if current:
            rows.append({'start': current[0]['start'], 'end': current[-1]['end'],
                         'text': ' '.join(word['text'] for word in current),
                         'words': [{name: word[name] for name in ('text', 'start', 'end')} for word in current]})
            current.clear()

    for word in words:
        if current and (word['start'] - current[-1]['end'] > PAUSE_SECONDS or len(current) >= MAX_LINE_WORDS):
            close()
        current.append(word)
        if word['text'][-1:] in '.?!':
            close()
    close()
    return rows


def known(studio, source, track):
    """The lines of a transcript that is complete, or None. Never starts a transcription."""
    if not source['audio_tracks']:
        return None
    record = read_json(path_for(studio, source, source['speech_track'] if track is None else track))
    if record is None or len(record['parts']) < parts_of(source):
        return None
    return lines([word for number in range(parts_of(source)) for word in record['parts'][str(number)]])


def parts_of(source):
    return max(1, -(-int(source['duration'] * 1000) // (PART_SECONDS * 1000)))


def transcribe(studio, source, context, *, track=None):
    """The transcript record: {file, source, track, lines}. Finished parts are never transcribed again."""
    if not source['audio_tracks']:
        raise AgentError('NO_AUDIO', 'This recording has no sound, so it has no transcript.')
    track = source['speech_track'] if track is None else track
    if track not in {row['track'] for row in source['audio_tracks']}:
        raise AgentError('BAD_TRACK', f'This recording has no audio track {track}.',
                         'Run `import` on the recording to see its tracks.')
    path = path_for(studio, source, track)
    record = read_json(path) or {'source': source['id'], 'track': track, 'parts': {}}
    count = parts_of(source)
    if len(record['parts']) < count:
        if not whisper_cpp.is_ready():
            raise AgentError('TRANSCRIPT_ENGINE_MISSING', 'The speech engine for transcripts is not installed.',
                             f'Run `setup transcript` ({whisper_cpp.DOWNLOAD_SIZE_LABEL}), then run this command again.')
        context.heavy()
    for number in range(count):
        if str(number) in record['parts']:
            continue
        context.progress(f'Transcribing part {number + 1} of {count}.', done=number, total=count)
        start = number * PART_SECONDS
        words = context.abrupt(_part, studio, source, track, start)
        record['parts'][str(number)] = [
            {'text': word['text'], 'start': round(word['start'] + start, 3), 'end': round(word['end'] + start, 3)}
            for word in words if word['start'] < PART_SECONDS]
        write_json(path, record)
    words = [word for number in range(count) for word in record['parts'][str(number)]]
    return {'file': str(path), 'source': source['id'], 'track': track, 'language': 'en', 'lines': lines(words)}


def _part(studio, source, track, start):
    with tempfile.TemporaryDirectory(prefix='clipline-agent-') as folder:
        sound = Path(folder) / 'part.wav'
        made = subprocess.run(
            [str(studio.ffmpeg), '-hide_banner', '-loglevel', 'error', '-nostdin', '-y', '-ss', str(start),
             '-t', str(PART_SECONDS + OVERLAP_SECONDS), '-i', source['path'], '-map', f'0:a:{track}', '-vn',
             '-ac', '1', '-ar', '16000', '-c:a', 'pcm_s16le', str(sound)],
            capture_output=True, text=True, encoding='utf8', errors='replace')
        if made.returncode or not sound.is_file():
            raise AgentError('AUDIO_UNREADABLE', 'The sound of this recording cannot be read.',
                             'Try another audio track.', detail=made.stderr[-1000:])
        if sound.stat().st_size < 16000:
            return []
        return whisper_cpp.transcribe(sound, str(studio.ffmpeg))

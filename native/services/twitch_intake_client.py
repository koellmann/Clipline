"""Qualified local transfer/probe client using the shared owned-tool boundary."""
from dataclasses import dataclass, replace
from fractions import Fraction
import json
import math
import os
from pathlib import Path
import time
import sys
from types import MappingProxyType

from native.services.native_export_client import OwnedProcess, QualifiedProgram, finite_json
from native.services.durable_native_exports import ExportOwnershipError
from native.services.caption_worker.evidence import canonical, hash_file, digest
from native.services.twitch_publication import intake_environment

PROFILE = {'id': 'clipline.twitch-own-source/1', 'max_bytes': 2*1024**3, 'max_duration_us': 180_000_000,
           'max_seconds': 300, 'container': 'mp4', 'video': 'h264', 'audio': 'optional-aac',
           'max_width': 3840, 'max_height': 2160, 'max_fps': 120, 'audio_channels': [1, 2],
           'audio_rates': [44100, 48000], 'pixel_formats': ['yuv420p','yuvj420p'],
           'native_compatibility': 'not-established-by-probe'}


class IntakeError(ValueError):
    pass


def classify_probe(value, *, max_duration_us=None):
    """Source-admission facts only; never constructs native editing clocks."""
    max_duration_us = PROFILE['max_duration_us'] if max_duration_us is None else max_duration_us
    if not isinstance(value, dict) or not isinstance(value.get('streams'), list) or not 1 <= len(value['streams']) <= 2:
        raise IntakeError('UNSUPPORTED_SOURCE')
    streams=value['streams']; videos=[s for s in streams if isinstance(s,dict) and s.get('codec_type')=='video']
    audios=[s for s in streams if isinstance(s,dict) and s.get('codec_type')=='audio']
    if len(videos)!=1 or len(audios)>1 or len(videos)+len(audios)!=len(streams):
        raise IntakeError('UNSUPPORTED_SOURCE')
    info=value.get('format'); video=videos[0]
    if not isinstance(info,dict) or 'mp4' not in str(info.get('format_name','')).split(',') or video.get('codec_name')!='h264':
        raise IntakeError('UNSUPPORTED_SOURCE')
    try:
        def rational(value,positive=False):
            if not isinstance(value,str) or not 1 <= len(value) <= 64: raise ValueError()
            parsed=Fraction(value)
            if positive and parsed<=0: raise ValueError()
            return parsed
        indexes=[s.get('index') for s in streams]
        if any(type(index) is not int or not 0 <= index <= 1024 for index in indexes) or len(set(indexes))!=len(indexes):
            raise ValueError()
        duration=rational(info['duration'],True); fps=rational(video['avg_frame_rate'],True)
        start=rational(video['start_time']); rational(video['time_base'],True)
        if type(video.get('duration_ts')) is int and video['duration_ts']>0:
            # Audio can run past the last picture; the native editor has no media there.
            duration=min(duration,video['duration_ts']*Fraction(video['time_base']))
        width=video['width']; height=video['height']
        if (not 0 < duration * 1_000_000 <= max_duration_us or not 0 < fps <= 120 or start != 0
                or type(width) is not int or type(height) is not int
                or not 0 < width <= 3840 or not 0 < height <= 2160
                or video.get('sample_aspect_ratio')!='1:1'
                or video.get('pix_fmt') not in PROFILE['pixel_formats']
                or video.get('disposition',{}).get('attached_pic',0)!=0):
            raise ValueError()
        audio=None
        if audios:
            a=audios[0]
            if (a.get('codec_name')!='aac' or type(a.get('channels')) is not int or a['channels'] not in (1,2)
                    or a.get('sample_rate') not in ('44100','48000') or rational(a['start_time'])!=0
                    or a.get('channel_layout')!=('mono' if a['channels']==1 else 'stereo')):
                raise ValueError()
            rational(a['time_base'],True)
            audio={'codec':'aac','channels':a['channels'],'sample_rate':int(a['sample_rate']),
                   'start_time':a['start_time'],'time_base':a['time_base'],'index':a['index'],'channel_layout':a['channel_layout']}
        return {'container':'mp4','duration':str(duration),'video':{'codec':'h264','width':width,'height':height,
                'avg_frame_rate':str(fps),'start_time':video['start_time'],'sample_aspect_ratio':'1:1',
                'time_base':video['time_base'],'index':video['index'],'pix_fmt':video['pix_fmt']},'audio':audio,'native_compatibility':False}
    except (ValueError,TypeError,KeyError,ZeroDivisionError,OverflowError):
        raise IntakeError('UNSUPPORTED_SOURCE') from None


# A Moment source made on this computer (a converted range of a recording or VOD,
# or a local file that already has the Moment format). The stream format is the
# bounded PROFILE format; only duration and size differ. Both limits are the
# largest values exercised end to end (create, open, export both formats) in
# docs/evaluation evidence for release gate 4. Do not raise them without a new run.
MOMENT_SOURCE_PROFILE = {
    'id': 'clipline.moment-source/1',
    'max_duration_us': 30 * 60 * 1_000_000,
    'max_bytes': 16 * 1024**3,
}

# What can be converted into a Moment source. Every codec and container listed
# here has a fixture in scripts/evaluation/run_intake_matrix.py.
LONG_PROFILE = {
    'id': 'clipline.long-local-recording/2',
    'max_bytes': 40 * 1024**3,
    'max_duration_us': 12 * 3600 * 1_000_000,
    'containers': ('mp4', 'matroska', 'mov', 'webm'),
    'video_codecs': ('h264', 'hevc', 'av1', 'vp9', 'mpeg4', 'prores'),
    'audio_codecs': ('aac', 'pcm_s16le', 'pcm_s24le', 'opus', 'mp3'),
    'max_audio_streams': 8,
    'max_width': 3840, 'max_height': 2160, 'max_fps': 240,
    'hdr_transfers': ('smpte2084', 'arib-std-b67'),
}

REFUSALS = {
    'UNREADABLE': 'Clipline cannot read this file as a video. It may be damaged or still being written.',
    'NO_VIDEO': 'This file has no video. Choose a video recording.',
    'SEVERAL_VIDEOS': 'This file has more than one video track. Export a single video track first.',
    'CONTAINER': 'This file type is not supported. Use MP4, MOV, MKV or WebM.',
    'VIDEO_CODEC': 'This video format is not supported. Use H.264, HEVC, AV1, VP9, MPEG-4 or ProRes.',
    'AUDIO_CODEC': 'An audio track in this file uses a format that is not supported. Use AAC, Opus, MP3 or PCM audio.',
    'AUDIO_TRACKS': 'This file has more than 8 audio tracks. Record with 8 tracks or fewer.',
    'AUDIO_TRACK_CHOICE': 'The chosen audio track is not in this file. Choose the track again.',
    'FRAME_SIZE': 'This video is larger than 3840 x 2160. Record or convert it at 4K or smaller.',
    'FRAME_RATE': 'This video has no usable frame rate, or is faster than 240 frames per second.',
    'DURATION': 'This recording is longer than 12 hours. Split it into shorter files first.',
    'HDR': 'HDR recordings are not supported yet. Record in SDR, or convert the file to SDR first.',
}


class RecordingRefused(IntakeError):
    """IntakeError whose code is a key of REFUSALS."""
    def __init__(self, code):
        super().__init__(code)
        self.code = code
        self.reason = REFUSALS[code]


def classify_long_probe(value, *, speech_audio_ordinal: int = 0):
    """Facts for a recording that can be converted into a Moment source."""
    def refuse(code):
        raise RecordingRefused(code)
    if not isinstance(value, dict) or not isinstance(value.get('streams'), list) or not value['streams'] \
            or not isinstance(value.get('format'), dict):
        refuse('UNREADABLE')
    streams = value['streams']
    videos = [s for s in streams if isinstance(s, dict) and s.get('codec_type') == 'video'
              and s.get('disposition', {}).get('attached_pic', 0) == 0]
    audios = [s for s in streams if isinstance(s, dict) and s.get('codec_type') == 'audio']
    if not videos:
        refuse('NO_VIDEO')
    if len(videos) != 1:
        refuse('SEVERAL_VIDEOS')
    if len(audios) > LONG_PROFILE['max_audio_streams']:
        refuse('AUDIO_TRACKS')
    info = value['format']
    video = videos[0]
    fmt_names = set(str(info.get('format_name', '')).split(','))
    if not fmt_names.intersection(LONG_PROFILE['containers']):
        refuse('CONTAINER')
    if video.get('codec_name') not in LONG_PROFILE['video_codecs']:
        refuse('VIDEO_CODEC')
    if video.get('color_transfer') in LONG_PROFILE['hdr_transfers']:
        refuse('HDR')

    def rational(raw, positive=False):
        try:
            if not isinstance(raw, str) or not 1 <= len(raw) <= 64:
                raise ValueError()
            parsed = Fraction(raw)
        except (ValueError, ZeroDivisionError):
            return None
        return None if positive and parsed <= 0 else parsed
    duration = rational(info.get('duration'), True)
    if duration is None:
        refuse('UNREADABLE')
    if duration * 1_000_000 > LONG_PROFILE['max_duration_us']:
        refuse('DURATION')
    fps = rational(video.get('avg_frame_rate'), True)
    nominal = rational(video.get('r_frame_rate'), True) or fps
    if fps is None or nominal is None or fps > LONG_PROFILE['max_fps']:
        refuse('FRAME_RATE')
    width, height = video.get('width'), video.get('height')
    if type(width) is not int or type(height) is not int or width <= 0 or height <= 0:
        refuse('UNREADABLE')
    if width > LONG_PROFILE['max_width'] or height > LONG_PROFILE['max_height']:
        refuse('FRAME_SIZE')
    audio_list = []
    for ordinal, a in enumerate(audios):
        if a.get('codec_name') not in LONG_PROFILE['audio_codecs']:
            refuse('AUDIO_CODEC')
        try:
            channels, sample_rate = int(a['channels']), int(a['sample_rate'])
        except (KeyError, TypeError, ValueError):
            refuse('UNREADABLE')
        if channels <= 0 or sample_rate <= 0:
            refuse('UNREADABLE')
        audio_list.append({
            'ordinal': ordinal,
            'index': a.get('index'),
            'codec': a['codec_name'],
            'channels': channels,
            'sample_rate': sample_rate,
            'start_time': str(a.get('start_time', '0')),
            'time_base': str(a.get('time_base', '')),
            'channel_layout': a.get('channel_layout') or ('mono' if channels == 1 else 'stereo' if channels == 2 else f'{channels} channels'),
            'title': str((a.get('tags') or {}).get('title', '')),
        })
    selected_audio = None
    if audio_list:
        if type(speech_audio_ordinal) is not int or not 0 <= speech_audio_ordinal < len(audio_list):
            refuse('AUDIO_TRACK_CHOICE')
        selected_audio = audio_list[speech_audio_ordinal]
    return {
        'container': next(c for c in LONG_PROFILE['containers'] if c in fmt_names),
        'duration': str(duration),
        'video': {
            'codec': video['codec_name'], 'width': width, 'height': height,
            'avg_frame_rate': str(fps), 'r_frame_rate': str(nominal),
            'start_time': str(video.get('start_time') or info.get('start_time') or '0'),
            'sample_aspect_ratio': video.get('sample_aspect_ratio', '1:1'),
            'time_base': str(video.get('time_base', '')), 'index': video.get('index'),
            'pix_fmt': video.get('pix_fmt', 'yuv420p'),
        },
        'audio': selected_audio,
        'audio_streams': audio_list,
        'native_compatibility': False,
    }


@dataclass(frozen=True)
class IntakeTools:
    python: QualifiedProgram
    worker: QualifiedProgram
    gate: QualifiedProgram
    ffprobe: QualifiedProgram
    code_root: Path
    code: dict
    client_id: str


class TwitchIntakeClient:
    def __init__(self,tools):
        if type(tools) is not IntakeTools or not isinstance(tools.client_id,str) or not 1 <= len(tools.client_id) <= 512:
            raise IntakeError('INVALID_RUNTIME')
        if not tools.code_root.is_absolute(): raise IntakeError('INVALID_CODE_CLOSURE')
        root=tools.code_root.resolve(strict=True)
        if not root.is_absolute() or not isinstance(tools.code,dict) or not 1 <= len(tools.code) <= 256:
            raise IntakeError('INVALID_CODE_CLOSURE')
        for rel,sha in tools.code.items():
            path=root/rel
            if (not isinstance(rel,str) or Path(rel).is_absolute() or '..' in Path(rel).parts
                    or path.suffix not in ('.py','.sql') or not isinstance(sha,str) or len(sha)!=64):
                raise IntakeError('INVALID_CODE_CLOSURE')
        if tools.worker.path.resolve()!=root/'native/services/twitch_transfer_worker.py':
            raise IntakeError('WORKER_OUTSIDE_CLOSURE')
        self.tools=replace(tools,code=MappingProxyType(dict(tools.code)))
        self._identity={'programs':{name:getattr(tools,name).sha256 for name in ('python','worker','gate','ffprobe')},
                       'code_sha256':digest(tools.code),'client_id':tools.client_id}

    @property
    def identity(self):
        return json.loads(canonical(self._identity))

    def admit(self,execution):
        root=self.tools.code_root.resolve(strict=True)
        actual={str(p.relative_to(root)).replace('\\','/') for p in (root/'native').rglob('*')
                if p.is_file() and p.suffix in ('.py','.sql')}
        if any((root/'native').rglob('*.pyc')):
            raise IntakeError('BYTECODE_CACHE_NOT_ADMITTED')
        if actual!=set(self.tools.code):
            raise IntakeError('CODE_CLOSURE_CHANGED')
        for relative,expected in self.tools.code.items():
            path=root/relative
            if path.is_symlink() or not path.resolve(strict=True).is_relative_to(root):
                raise IntakeError('INVALID_CODE_CLOSURE')
            execution.hold(path,expected)
        # Pin the actual loaded caller dependencies as well as the worker copy.
        # The closure is explicit; this never discovers executables or secrets.
        for name,module in list(sys.modules.items()):
            if name=='native' or name.startswith('native.'):
                filename=getattr(module,'__file__',None)
                if filename and Path(filename).suffix=='.py':
                    relative=name.replace('.','/')+('/__init__.py' if Path(filename).name=='__init__.py' else '.py')
                    expected=self.tools.code.get(relative)
                    if expected is None: raise IntakeError('CALLER_CODE_CLOSURE_INCOMPLETE')
                    execution.hold(Path(filename),expected)
        for name in ('python','worker','gate','ffprobe'):
            program=getattr(self.tools,name)
            if type(program) is not QualifiedProgram:
                raise IntakeError('QUALIFIED_PROGRAM_REQUIRED')
            program.verify(); execution.hold(program.path,program.sha256)

    def _owned(self,argv,wire,directory,execution,cancel,deadline,*,event=False):
        child=OwnedProcess(argv,Path(directory),cancel,deadline,events=event,execution=execution,
                           environment=intake_environment(os.environ))
        try:
            child.send(wire); child.process.stdin.close()
            result=child.event('result') if event else None
            status=child.wait()
        finally:
            try: child.close()
            except BaseException:
                if not child.closed:
                    raise ExportOwnershipError('INTAKE_STOP_UNKNOWN',[execution]) from None
                raise
            if not child.closed:
                raise ExportOwnershipError('INTAKE_STOP_UNKNOWN',[execution])
        return status,result,Path(directory)/'stdout.log',Path(directory)/'stderr.log'

    def transfer(self,selected,target,directory,execution,cancel,deadline):
        seconds=deadline-time.monotonic()
        if not 0 < seconds <= 300:
            raise IntakeError('DEADLINE')
        request={'schema':1,'code_root':str(self.tools.code_root),'clip':selected,'target':str(target),
                 'client_id':self.tools.client_id,'max_bytes':PROFILE['max_bytes'],'seconds':seconds}
        code,value,out,err=self._owned([str(self.tools.python.path),'-I','-B',str(self.tools.worker.path)],
            canonical(request)+b'\n',directory,execution,cancel,deadline,event=True)
        if err.stat().st_size:
            raise IntakeError('WORKER_DIAGNOSTIC_FAILED')
        if (not isinstance(value,dict) or set(value) not in ({'event','state','bytes'},{'event','state','error_code'})
                or value.get('state') not in ('completed','failed')):
            raise IntakeError('INVALID_WORKER_RESULT')
        if code!=0 or value['state']!='completed':
            code=value.get('error_code')
            if code not in {'AUTH_REQUIRED','SOURCE_UNAVAILABLE','INVALID_TRANSPORT','REDIRECT_LIMIT','INVALID_LIMIT',
                            'DEADLINE','HTTP_STATUS','INVALID_LENGTH','ENCODING','BYTE_LIMIT','INVALID_BODY','TRUNCATED',
                            'TRANSFER_FAILED','INVALID_REQUEST','DURATION_LIMIT','WORKER_FAILED'}:
                code='TRANSFER_FAILED'
            raise IntakeError(code)
        if type(value.get('bytes')) is not int or not 0 < value['bytes'] <= PROFILE['max_bytes'] or target.stat().st_size!=value['bytes']:
            raise IntakeError('TRANSFER_SIZE_CHANGED')

    def probe(self,target,directory,execution,cancel,deadline):
        args=[str(self.tools.ffprobe.path),'-v','error','-protocol_whitelist','file,pipe','-format_whitelist','mov',
              '-show_streams','-show_format','-of','json',str(target)]
        status,_,out,err=self._owned([str(self.tools.python.path),'-I','-B',str(self.tools.gate.path)],
            canonical(args)+b'\n',directory,execution,cancel,deadline)
        if status!=0 or err.stat().st_size or out.stat().st_size>1024*1024:
            raise IntakeError('PROBE_FAILED')
        return classify_probe(finite_json(out.read_bytes()))

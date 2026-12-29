"""End-to-end verification of the 4K 59.94fps Signature workflow.

Builds a native Signature 4K Creator Kit template via ``clipline-creator-kit``,
instantiates a fresh Moment with Schema-3 backdrop/gameplay/facecam + Lumetri CC
+ Center Bold White captions, exports 2160x3840 59.94fps H.264 Main 50 Mbps via
``clipline-export-snapshot`` (NVENC + DX12), probes with ffprobe, and extracts
a preview PNG for visual inspection.
"""
from __future__ import annotations

import argparse
import json
from pathlib import Path
import shutil
import subprocess
import sys
import uuid

REPO_ROOT = Path(__file__).resolve().parents[2]
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

from native.services.caption_worker.evidence import digest, hash_file
from native.services.export_recipes import MASTER_4K_RECIPE_ID, export_recipe
from native.services.signature_kit import build_signature_profile, create_signature_template


def make_synthetic_stream(out_mp4: Path, *, ffmpeg_exe: str, duration_s: int = 3) -> Path:
    """Create a 1920x1080 59.94fps stream fixture with a distinct top-left facecam box."""
    out_mp4.parent.mkdir(parents=True, exist_ok=True)
    # Base gameplay gradient/grid + distinct bright facecam box at x=0..460, y=0..324 (0.24w x 0.30h)
    vf = (
        "testsrc2=size=1920x1080:rate=60000/1001:duration=" + str(duration_s) + ","
        "drawbox=x=0:y=0:w=460:h=324:color=0x2a6fb0@1.0:t=fill,"
        "drawbox=x=120:y=60:w=220:h=200:color=0xf0c2a0@1.0:t=fill"
    )
    subprocess.run([
        ffmpeg_exe, '-y', '-v', 'error',
        '-f', 'lavfi', '-i', vf,
        '-f', 'lavfi', '-i', f'sine=frequency=440:sample_rate=48000:duration={duration_s}',
        '-c:v', 'libx264', '-preset', 'veryfast', '-pix_fmt', 'yuv420p',
        '-color_primaries', 'bt709', '-color_trc', 'bt709', '-colorspace', 'bt709',
        '-c:a', 'aac', '-b:a', '320k', '-ac', '2', '-ar', '48000',
        '-movflags', '+faststart',
        str(out_mp4),
    ], check=True)
    return out_mp4


def run_parity_check(
    *,
    bin_dir: Path,
    work_dir: Path,
    layout_style: str = 'square',
    source_mp4: Path | None = None,
) -> dict:
    ffmpeg = shutil.which('ffmpeg')
    ffprobe = shutil.which('ffprobe')
    if not ffmpeg or not ffprobe:
        raise RuntimeError('ffmpeg and ffprobe must be available.')

    kit_exe = bin_dir / 'clipline-creator-kit.exe'
    export_exe = bin_dir / 'clipline-export-snapshot.exe'
    if not kit_exe.is_file() or not export_exe.is_file():
        raise FileNotFoundError(f'Missing compiled native helpers under {bin_dir}')

    work_dir.mkdir(parents=True, exist_ok=True)
    src = source_mp4 if source_mp4 else make_synthetic_stream(work_dir / 'stream_1080p5994.mp4', ffmpeg_exe=ffmpeg)

    probe_raw = json.loads(subprocess.check_output(
        [ffprobe, '-v', 'error', '-show_streams', '-show_format', '-of', 'json', str(src)],
        text=True,
    ))
    vstream = next(s for s in probe_raw['streams'] if s['codec_type'] == 'video')
    sw, sh = int(vstream['width']), int(vstream['height'])

    profile = build_signature_profile(
        source_width=sw,
        source_height=sh,
        facecam_region={'x': 0.0, 'y': 0.0, 'w': 0.24, 'h': 0.30},
        gameplay_region={'x': 0.0, 'y': 0.0, 'w': 1.0, 'h': 1.0},
        scene_key='obs-parity-scene',
        profile_id='signature-parity-v1',
    )
    template_path = work_dir / f'signature_{layout_style}.fcproj'
    template_receipt = create_signature_template(
        kit_exe, src, template_path, profile=profile, layout_style=layout_style
    )

    kit_id = str(uuid.uuid4())
    moment_id = str(uuid.uuid4())
    template_id = str(uuid.uuid4())
    source_id = str(uuid.uuid4())
    descriptor = {
        'name': f'Signature 4K ({layout_style})',
        'asset_refs': {'native_template': template_id},
        'properties': {},
        'layout_profiles': [profile],
        'vocabulary': ['Helldivers', 'Tim Dillon'],
    }
    descriptor_json = json.dumps(descriptor, sort_keys=True, separators=(',', ':'))
    request = {
        'schema': 2,
        'moment': {
            'id': moment_id, 'title': f'Parity Test {layout_style}', 'revision': 1,
            'source_asset_id': source_id, 'source_in_us': 0, 'source_out_us': 2_000_000,
            'kit_id': kit_id, 'kit_version': 1, 'overrides': {},
        },
        'kit': {
            'id': kit_id, 'version': 1,
            'descriptor_json': descriptor_json,
            'descriptor_sha256': hash_file_bytes(descriptor_json.encode('utf8')),
        },
        'profile_id': profile['id'],
        'scene_key': profile['scene_key'],
        'template': {
            'id': template_id, 'path': str(template_path.resolve()),
            'sha256': hash_file(template_path), 'bytes': template_path.stat().st_size,
        },
        'source': {
            'id': source_id, 'path': str(src.resolve()),
            'sha256': hash_file(src), 'bytes': src.stat().st_size,
        },
    }
    req_path = work_dir / f'instantiate_{layout_style}.json'
    req_path.write_text(json.dumps(request), encoding='utf8')
    moment_fcproj = work_dir / f'moment_{layout_style}.fcproj'
    inst_proc = subprocess.run(
        [str(kit_exe), 'instantiate', str(req_path), str(moment_fcproj)],
        capture_output=True, text=True, timeout=120,
    )
    if inst_proc.returncode != 0:
        raise RuntimeError(f'Instantiate failed: {inst_proc.stderr or inst_proc.stdout}')
    inst_receipt = json.loads(inst_proc.stdout)

    # Drive clipline-export-snapshot via its exact gated stdio protocol:
    # start -> ready(observation) -> capture JSON -> captured -> render -> result
    portrait_mp4 = work_dir / f'export_4k_{layout_style}.mp4'
    recipe = export_recipe(MASTER_4K_RECIPE_ID)
    recipe_sha = digest(recipe)

    proc = subprocess.Popen(
        [str(export_exe), str(moment_fcproj.resolve())],
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
    )
    assert proc.stdin is not None and proc.stdout is not None
    try:
        proc.stdin.write(b'start\n')
        proc.stdin.flush()
        ready_msg = json.loads(proc.stdout.readline().decode('utf8'))
        if ready_msg.get('event') != 'ready':
            raise RuntimeError(f'Unexpected ready event: {ready_msg}')
        inspected = ready_msg['observation']
        owner = inspected['validation']['owners'][0]
        portrait_seq = owner['sequences']['portrait']
        export_req = {
            'expectedProjectPath': str(moment_fcproj.resolve()),
            'expectedRevision': inspected['revision'],
            'expectedLinksRevisions': [{'owner': owner['owner'], 'revision': owner['linksRevision']}],
            'expectedSnapshotSHA256': hash_file(moment_fcproj),
            'expectedOwnerMetadataSHA256': inspected['ownerMetadataSHA256'],
            'expectedRecipeSHA256': recipe_sha,
            'outputs': [{'composition': 'portrait', 'sequence': portrait_seq, 'path': str(portrait_mp4.resolve())}],
        }
        proc.stdin.write((json.dumps(export_req) + '\n').encode('utf8'))
        proc.stdin.flush()
        cap_msg = json.loads(proc.stdout.readline().decode('utf8'))
        if cap_msg.get('event') != 'captured':
            raise RuntimeError(f'Unexpected capture event: {cap_msg}')
        proc.stdin.write(b'render\n')
        proc.stdin.flush()
        res_msg = json.loads(proc.stdout.readline().decode('utf8'))
        if res_msg.get('event') != 'result':
            raise RuntimeError(f'Unexpected result event: {res_msg}')
        export_receipt = res_msg['result']
        proc.wait(timeout=30)
    finally:
        if proc.poll() is None:
            proc.kill()
    if export_receipt.get('state') != 'completed':
        raise RuntimeError(f'4K export did not complete: {json.dumps(export_receipt)[:500]}')

    out_probe = json.loads(subprocess.check_output(
        [ffprobe, '-v', 'error', '-show_streams', '-show_format', '-of', 'json', str(portrait_mp4)],
        text=True,
    ))
    preview_png = work_dir / f'preview_4k_{layout_style}.png'
    subprocess.run([
        ffmpeg, '-y', '-v', 'error', '-ss', '0.5', '-i', str(portrait_mp4),
        '-frames:v', '1', '-vf', 'scale=1080:1920', str(preview_png),
    ], check=True)

    return {
        'layout_style': layout_style,
        'template_receipt': template_receipt,
        'instantiate_status': inst_receipt.get('status'),
        'export_state': export_receipt.get('state'),
        'export_performance': export_receipt['outputs'][0].get('performance'),
        'output_mp4': str(portrait_mp4),
        'preview_png': str(preview_png),
        'output_probe': out_probe,
    }


def hash_file_bytes(data: bytes) -> str:
    import hashlib
    return hashlib.sha256(data).hexdigest()


def main(argv=None) -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument('--bin-dir', type=Path, required=True)
    parser.add_argument('--work-dir', type=Path, required=True)
    parser.add_argument('--style', choices=('square', 'tall'), default='square')
    parser.add_argument('--source', type=Path, default=None)
    args = parser.parse_args(argv)
    report = run_parity_check(
        bin_dir=args.bin_dir, work_dir=args.work_dir, layout_style=args.style, source_mp4=args.source
    )
    print(json.dumps({
        'layout_style': report['layout_style'],
        'export_state': report['export_state'],
        'export_performance': report['export_performance'],
        'output_mp4': report['output_mp4'],
        'preview_png': report['preview_png'],
        'streams': [
            {
                'type': s.get('codec_type'), 'codec': s.get('codec_name'), 'profile': s.get('profile'),
                'width': s.get('width'), 'height': s.get('height'),
                'fps': s.get('r_frame_rate'), 'pix_fmt': s.get('pix_fmt'),
                'color_primaries': s.get('color_primaries'), 'bit_rate': s.get('bit_rate'),
                'sample_rate': s.get('sample_rate'), 'channels': s.get('channels'),
            }
            for s in report['output_probe']['streams']
        ],
    }, indent=2))
    return 0


if __name__ == '__main__':
    raise SystemExit(main())

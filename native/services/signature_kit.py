"""Create the Signature 4K Vertical Creator Kit via the native FilmCraft helper.

Never synthesizes .fcproj JSON in Python: delegates template construction to
``clipline-creator-kit init-signature`` so every native effect, rounded crop,
Gaussian blur, Lumetri CC slot, and Center Bold White caption track is verified
by FilmCraft's own schema validator.
"""
from __future__ import annotations

import json
from pathlib import Path
import subprocess
import tempfile
import uuid

from native.services.creator_kit_setup import CreatorKitSetup


SIGNATURE_STYLES = (
    ('square', 'Signature Square 1:1'),
    ('tall', 'Signature Tall 4:5'),
    ('reel', 'Signature Reel'),
)

DEFAULT_FACECAM_REGION = {'x': 0.0, 'y': 0.0, 'w': 0.24, 'h': 0.30}
DEFAULT_GAMEPLAY_REGION = {'x': 0.0, 'y': 0.0, 'w': 1.0, 'h': 1.0}


def build_signature_profile(
    *,
    source_width: int,
    source_height: int,
    facecam_region: dict | None = None,
    gameplay_region: dict | None = None,
    scene_key: str = 'default-obs-scene',
    profile_id: str | None = None,
) -> dict:
    regions = {'gameplay': dict(gameplay_region or DEFAULT_GAMEPLAY_REGION)}
    if facecam_region is not None:
        regions['facecam'] = dict(facecam_region)
    return {
        'id': profile_id or f'signature-{uuid.uuid4().hex[:8]}',
        'scene_key': scene_key,
        'source_width': int(source_width),
        'source_height': int(source_height),
        'regions': regions,
    }


def create_signature_template(
    helper_exe: Path,
    seed_media: Path,
    output_template: Path,
    *,
    profile: dict,
    layout_style: str = 'square',
) -> dict:
    """Invoke ``clipline-creator-kit init-signature`` to create a native .fcproj template."""
    if layout_style not in {style for style, _ in SIGNATURE_STYLES}:
        raise ValueError("layout_style must be 'square', 'tall' or 'reel'.")
    out = Path(output_template)
    out.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory() as tmp:
        profile_path = Path(tmp) / 'profile.json'
        profile_path.write_text(json.dumps(profile), encoding='utf8')
        proc = subprocess.run(
            [
                str(helper_exe),
                'init-signature',
                str(Path(seed_media).resolve(strict=True)),
                str(profile_path),
                layout_style,
                str(out),
            ],
            capture_output=True,
            text=True,
            timeout=120,
        )
        if proc.returncode != 0:
            detail = (proc.stderr or proc.stdout).strip()[:400]
            raise RuntimeError(f'Signature template generation failed: {detail}')
        return json.loads(proc.stdout)


def create_and_register_signature_kit(
    workspace_library,
    *,
    helper_exe: Path,
    seed_media: Path,
    name: str,
    source_width: int,
    source_height: int,
    layout_style: str = 'square',
    facecam_region: dict | None = DEFAULT_FACECAM_REGION,
    gameplay_region: dict | None = None,
    vocabulary: list[str] | None = None,
):
    """Build a native Signature 4K template and save it as a versioned Creator Kit.

    ``facecam_region`` None makes a layout without a facecam.
    """
    profile = build_signature_profile(
        source_width=source_width,
        source_height=source_height,
        facecam_region=facecam_region,
        gameplay_region=gameplay_region,
    )
    templates_dir = Path(workspace_library.directory) / 'templates'
    template_path = templates_dir / f'signature_{layout_style}_{uuid.uuid4().hex[:8]}.fcproj'
    receipt = create_signature_template(
        helper_exe,
        seed_media,
        template_path,
        profile=profile,
        layout_style=layout_style,
    )
    setup = CreatorKitSetup(workspace_library).save(
        name=name,
        vocabulary=vocabulary or [],
        profiles=[profile],
        template_path=str(template_path),
        facecam=facecam_region is not None,
    )
    return setup, receipt

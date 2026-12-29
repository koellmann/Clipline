"""Explicitly supported native H.264 export recipes."""
import os

SOFTWARE_RECIPE_ID = 'clipline.h264.software.v1'
GPU_RECIPE_ID = 'clipline.h264.gpu-auto.v1'
MASTER_4K_RECIPE_ID = 'clipline.h264.4k-master.v1'

SUPPORTED_RECIPE_IDS = (
    SOFTWARE_RECIPE_ID,
    GPU_RECIPE_ID,
    MASTER_4K_RECIPE_ID,
)


# YouTube's playback level, with room for the peaks a platform's own encoder adds.
LOUDNESS = {'target_lufs': -14.0, 'true_peak_db': -1.5}


def software_video():
    """CLIPLINE_SOFTWARE_VIDEO=1 keeps the editor and exports off the graphics card, for a broken driver."""
    return os.environ.get('CLIPLINE_SOFTWARE_VIDEO') == '1'


def export_recipe(recipe_id=SOFTWARE_RECIPE_ID):
    if recipe_id not in SUPPORTED_RECIPE_IDS:
        raise ValueError('Unsupported pinned native export recipe.')
    if recipe_id in (SOFTWARE_RECIPE_ID, GPU_RECIPE_ID):
        acceleration = 'auto' if recipe_id == GPU_RECIPE_ID else 'off'
        return {
            'id': recipe_id, 'format': 'h264', 'range': 'entire',
            'gpuRendering': acceleration, 'hardwareEncoding': acceleration,
            'burnCaptions': True,
            'audio': {'codec': 'aac', 'sample_rate': 48000, 'channels': 2}, 'scale': 1,
        }
    return {
        'id': recipe_id,
        'format': 'h264',
        'h264Profile': 'main',
        'bitrateKbps': 50000,
        'range': 'entire',
        'gpuRendering': 'auto',
        'hardwareEncoding': 'auto',
        'burnCaptions': True,
        'audio': {'codec': 'aac', 'sample_rate': 48000, 'channels': 2, 'bitrate_kbps': 320},
        'scale': 1,
    }

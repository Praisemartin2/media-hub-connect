#!/usr/bin/env python3
"""Check that this PC can run the CAPREIT event tools. Prints what is missing and how to fix it.

usage: python check_setup.py ["EVENT_FOLDER" ...] [--logo PATH]
"""
import argparse, importlib, shutil, subprocess, sys
from pathlib import Path

HERE = Path(__file__).resolve().parent
ok_all = True


def line(ok, what, fix=''):
    global ok_all
    ok_all &= ok or fix.startswith('optional')
    print(f'  [{"ok" if ok else ("--" if fix.startswith("optional") else "XX")}] {what}' + ('' if ok else f'   ->  {fix}'))


def main():
    ap = argparse.ArgumentParser(); ap.add_argument('events', nargs='*'); ap.add_argument('--logo')
    a = ap.parse_args()
    print('Python'); line(sys.version_info >= (3, 9), f'Python {sys.version.split()[0]}', 'install Python 3.12: winget install Python.Python.3.12')
    print('Python packages')
    pkgs = [('numpy', 'numpy'), ('PIL', 'pillow'), ('cv2', '"opencv-python<5"'), ('scipy', 'scipy'), ('librosa', 'librosa'),
            ('soundfile', 'soundfile')]
    opt = [('pillow_heif', 'pillow-heif', 'iPhone HEIC photos'), ('rawpy', 'rawpy', 'camera RAW photos'),
           ('faster_whisper', 'faster-whisper', 'speech transcripts for soundbites'), ('yt_dlp', 'yt-dlp', 'reference video analysis')]
    for mod, pipname in pkgs:
        try:
            m = importlib.import_module(mod); v = getattr(m, '__version__', '')
            if mod == 'cv2':
                has = Path(m.data.haarcascades, 'haarcascade_frontalface_default.xml').exists() if hasattr(m, 'data') else False
                line(has and int(v.split('.')[0]) < 5, f'opencv {v} with face cascades', 'python -m pip install "opencv-python<5"')
                line(hasattr(m, 'DISOpticalFlow_create'), 'opencv optical flow (smooth slow motion)', 'python -m pip install --upgrade "opencv-python<5"'); continue
            if mod == 'scipy':
                try:
                    from scipy.optimize import linprog  # noqa: F401  (the stabiliser's camera-path solver)
                    line(True, f'scipy {v} with the path solver')
                except Exception:
                    line(False, 'scipy.optimize', 'python -m pip install --upgrade scipy')
                continue
            line(True, f'{mod} {v}')
        except Exception:
            line(False, mod, f'python -m pip install {pipname}')
    for mod, pipname, why in opt:
        try:
            importlib.import_module(mod); line(True, f'{mod} ({why})')
        except Exception:
            line(False, f'{mod} ({why})', f'optional: python -m pip install {pipname}')
    print('ffmpeg')
    ff = shutil.which('ffmpeg'); fp = shutil.which('ffprobe')
    line(bool(ff and fp), 'ffmpeg and ffprobe on PATH', 'winget install Gyan.FFmpeg, then close and reopen the terminal')
    if ff:
        filt = subprocess.run([ff, '-hide_banner', '-filters'], capture_output=True, text=True).stdout
        enc = subprocess.run([ff, '-hide_banner', '-encoders'], capture_output=True, text=True).stdout
        for f, why in [('xfade', 'transitions'), ('loudnorm', 'loudness'), ('ebur128', 'loudness QA'), ('freezedetect', 'QA'),
                       ('showwavespic', 'QA waveform'), ('hqdn3d', 'denoise')]:
            line(f' {f} ' in filt, f'filter {f} ({why})', 'install the full build: winget install Gyan.FFmpeg')
        for f, why in [('zscale', 'iPhone HDR clips')]:
            line(f' {f} ' in filt, f'filter {f} ({why})', 'optional: the full build has it (winget install Gyan.FFmpeg); without it that step is skipped')
        for e in ('libx264', 'aac'):
            line(f' {e} ' in enc, f'encoder {e}', 'install the full build: winget install Gyan.FFmpeg')
    print('Toolkit files')
    fonts = HERE.parent.parent / 'bday' / 'assets' / 'fonts'
    line((fonts / 'Montserrat.ttf').exists(), f'fonts in {fonts}', 'clone with the sparse-checkout command in README.md (needs bday/assets/fonts)')
    music = HERE.parent.parent / 'gala' / 'assets' / 'music'
    line(music.exists(), f'bundled music in {music}', 'optional: add gala/assets/music to the sparse checkout')
    if a.logo:
        line(Path(a.logo).exists(), f'logo {a.logo}', 'save the CAPREIT logo PNG at that path')
    if a.events:
        sys.path.insert(0, str(HERE))
        from common import media_files
        print('Event folders')
        for e in a.events:
            p = Path(e)
            if not p.is_dir():
                line(False, f'{e}', 'folder not found: check the path (put it in quotes)'); continue
            fs = media_files(p); v = sum(1 for k, _ in fs if k == 'video'); ph = len(fs) - v
            line(bool(fs), f'{p.name}: {v} videos, {ph} photos', 'no photos or videos found in this folder')
    print('\nREADY' if ok_all else '\nFix the XX lines above, then run this again.')
    sys.exit(0 if ok_all else 1)


if __name__ == '__main__':
    main()

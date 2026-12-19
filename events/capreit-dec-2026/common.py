"""Shared helpers for the CAPREIT event edits (works on Windows, macOS and Linux).

Every tool here reads originals and never modifies them. Outputs go to sibling folders
(_analysis, Edits, Gallery) inside the event folder.
"""
import json, os, re, shutil, subprocess, sys
from datetime import datetime
from pathlib import Path

VIDEO_EXT = {'.mp4', '.mov', '.m4v', '.avi', '.mkv', '.mts', '.m2ts', '.3gp', '.webm'}
PHOTO_EXT = {'.jpg', '.jpeg', '.png', '.heic', '.heif', '.tif', '.tiff', '.webp',
             '.dng', '.cr2', '.cr3', '.nef', '.arw', '.raf', '.orf', '.rw2'}
RAW_EXT = {'.dng', '.cr2', '.cr3', '.nef', '.arw', '.raf', '.orf', '.rw2'}
SKIP_DIRS = {'_analysis', 'edits', 'gallery', '_work', '_style', 'toolkit'}
HERE = Path(__file__).resolve().parent
FONTS = HERE.parent.parent / 'bday' / 'assets' / 'fonts'
# names that messaging apps give to re-compressed copies
MESSAGING = re.compile(r'(whatsapp|-wa\d{3,}|^received_|^signal-|^telegram|^messenger|^fb_img|^image_\d+\.)', re.I)


def need(tool):
    if not shutil.which(tool):
        sys.exit(f'{tool} not found on PATH. Install ffmpeg (Windows: winget install Gyan.FFmpeg) and reopen the terminal.')


def run(cmd, check=True, capture=True):
    r = subprocess.run([str(c) for c in cmd], capture_output=capture, text=True, stdin=subprocess.DEVNULL,
                       encoding='utf-8', errors='replace')
    if check and r.returncode != 0:
        print('COMMAND FAILED:', ' '.join(str(c) for c in cmd)[:2000]); print((r.stderr or '')[-3000:])
        sys.exit(1)
    return r


def media_files(event_dir):
    """All photos and videos under the event folder, skipping our own output folders."""
    out = []
    for root, dirs, files in os.walk(event_dir):
        dirs[:] = sorted(d for d in dirs if d.lower() not in SKIP_DIRS and not d.startswith('.'))
        for f in sorted(files):
            p = Path(root) / f; ext = p.suffix.lower()
            if f.startswith('.') or f.startswith('~'):
                continue
            if ext in VIDEO_EXT:
                out.append(('video', p))
            elif ext in PHOTO_EXT:
                out.append(('photo', p))
    return out


def probe(path):
    """Display-oriented facts about a video: w/h after rotation, fps, duration, codec, bitrate, audio, creation time."""
    r = run(['ffprobe', '-v', 'error', '-show_entries',
             'format=duration,bit_rate,start_time:format_tags=creation_time,com.apple.quicktime.creationdate:'
             'stream=codec_type,codec_name,width,height,r_frame_rate,avg_frame_rate,bit_rate,pix_fmt,color_transfer:'
             'stream_side_data=rotation:stream_tags=rotate,creation_time',
             '-of', 'json', path], check=False)
    j = json.loads(r.stdout or '{}'); fmt = j.get('format', {}); vs = as_ = None
    for s in j.get('streams', []):
        if s.get('codec_type') == 'video' and vs is None and s.get('codec_name') not in ('mjpeg', 'png'):
            vs = s
        elif s.get('codec_type') == 'audio' and as_ is None:
            as_ = s
    if not vs:
        return None
    rot = 0
    for sd in vs.get('side_data_list', []) or []:
        if 'rotation' in sd:
            rot = int(float(sd['rotation']))
    rot = rot or int(float((vs.get('tags') or {}).get('rotate', 0) or 0))
    w, h = int(vs.get('width', 0)), int(vs.get('height', 0))
    if abs(rot) % 180 == 90:
        w, h = h, w

    def rate(x):
        try:
            a, b = (x or '0/1').split('/'); return float(a) / float(b) if float(b) else 0.0
        except Exception:
            return 0.0
    fps = rate(vs.get('avg_frame_rate')) or rate(vs.get('r_frame_rate'))
    tags = fmt.get('tags') or {}
    created = tags.get('com.apple.quicktime.creationdate') or tags.get('creation_time') or (vs.get('tags') or {}).get('creation_time')
    vbr = float(vs.get('bit_rate') or fmt.get('bit_rate') or 0) / 1e6
    return {'w': w, 'h': h, 'fps': round(fps, 3), 'dur': float(fmt.get('duration') or 0), 'codec': vs.get('codec_name'),
            'mbps': round(vbr, 2), 'rotation': rot, 'audio': bool(as_), 'pix_fmt': vs.get('pix_fmt'),
            'hdr': (vs.get('color_transfer') or '') in ('smpte2084', 'arib-std-b67'),
            'created': parse_time(created) or file_time(path)}


def parse_time(s):
    if not s:
        return None
    s = str(s).strip().replace('Z', '+00:00')
    for f in ('%Y-%m-%dT%H:%M:%S.%f%z', '%Y-%m-%dT%H:%M:%S%z', '%Y:%m:%d %H:%M:%S', '%Y-%m-%d %H:%M:%S'):
        try:
            d = datetime.strptime(s, f)
            return d.astimezone().replace(tzinfo=None) if d.tzinfo else d
        except ValueError:
            pass
    return None


def file_time(path):
    return datetime.fromtimestamp(Path(path).stat().st_mtime)


def open_photo(path, max_side=None):
    """Open any photo (JPEG, PNG, HEIC, RAW) upright as RGB. Returns (image, exif_time)."""
    from PIL import Image, ImageOps
    ext = Path(path).suffix.lower()
    if ext in ('.heic', '.heif'):
        try:
            import pillow_heif; pillow_heif.register_heif_opener()
        except ImportError:
            sys.exit('HEIC photos found: run  pip install pillow-heif')
    if ext in RAW_EXT:
        try:
            import rawpy
        except ImportError:
            sys.exit('RAW photos found: run  pip install rawpy')
        with rawpy.imread(str(path)) as raw:
            im = Image.fromarray(raw.postprocess(use_camera_wb=True, no_auto_bright=False, output_bps=8))
        t = file_time(path)
    else:
        im = Image.open(path)
        t = None
        try:
            ex = im.getexif(); sub = ex.get_ifd(0x8769)
            t = parse_time(sub.get(36867) or ex.get(306))
        except Exception:
            pass
        im = ImageOps.exif_transpose(im)
        t = t or file_time(path)
    im = im.convert('RGB')
    if max_side and max(im.size) > max_side:
        im.thumbnail((max_side, max_side), Image.LANCZOS)
    return im, t


def font(name='Montserrat.ttf', size=18):
    from PIL import ImageFont
    p = FONTS / name
    try:
        return ImageFont.truetype(str(p), size)
    except Exception:
        return ImageFont.load_default()


def messaging_copy(name, w, h, mbps, kind):
    """True when a file looks like a re-compressed copy from a messaging app."""
    if MESSAGING.search(name):
        return True
    if kind == 'video':                       # phone originals: 1080p about 8-20 Mbps, 4K about 25-60 Mbps
        return (max(w, h) and max(w, h) < 1280) or (mbps and mbps < 2.0 and max(w, h) >= 1280)
    return max(w, h) < 1600

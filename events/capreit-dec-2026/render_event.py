#!/usr/bin/env python3
"""Render a polished event highlight (16:9 and 9:16 from one timeline) from an edit list.

usage: python render_event.py EDIT.json [--format 16x9|9x16|both] [--res auto|1080|4k] [--draft]

Pipeline per shot: ffmpeg decodes the source window (rotation, HDR tone-map, stabilise, denoise, slow motion)
as 16-bit RGB -> Python does the camera move (sub-pixel warp with eased motion), per-shot exposure and white-balance
correction, the event look, fine grain and titles -> ffmpeg encodes a 10-bit intermediate. Shots are joined with cuts
or transitions, mixed with music and natural sound, and exported as a master plus upload copies. QA files go to
Edits/_qa. Originals are never modified. The edit-list fields are documented in README.md.
"""
import argparse, hashlib, json, math, os, subprocess, sys, tempfile
from pathlib import Path
import numpy as np
import cv2
from PIL import Image, ImageDraw, ImageFilter, ImageFont, ImageOps
from common import need, run, probe, open_photo, VIDEO_EXT, FONTS, HERE

FPS = 30
VERSION = 3                                   # bump when the per-shot look changes, so cached shots re-render
LUMA = np.array([0.2126, 0.7152, 0.0722], np.float32)
SR = 48000
TRANSITIONS = {'dissolve': 'fade', 'dip': 'fadeblack', 'flash': 'fadewhite', 'whip': 'smoothleft'}
# looks: per-channel tone curves (input, output in 0..1) and saturation; all subtle
LOOKS = {
    'neutral': {'curve': [(0, 0.015), (0.18, 0.165), (0.5, 0.5), (0.82, 0.835), (1, 0.985)],
                'shadow': (-0.006, 0.0, 0.010), 'highlight': (0.008, 0.002, -0.008), 'sat': 1.04, 'grain': 0.0035},
    'warm': {'curve': [(0, 0.02), (0.18, 0.16), (0.5, 0.51), (0.82, 0.845), (1, 0.985)],
             'shadow': (-0.004, 0.0, 0.012), 'highlight': (0.016, 0.006, -0.012), 'sat': 1.08, 'grain': 0.004},
}


# ---------------------------------------------------------------- small helpers
def ease(p):
    p = min(1.0, max(0.0, p)); return p * p * (3 - 2 * p)


def frames_of(sec):
    return int(round(sec * FPS))


def font(name, size, weight=None):
    try:
        f = ImageFont.truetype(str(FONTS / name), size)
        if weight:
            try:
                f.set_variation_by_axes([weight])
            except Exception:
                pass
        return f
    except Exception:
        return ImageFont.load_default()


def stream_info(path):
    if Path(path).suffix.lower() in VIDEO_EXT:
        i = probe(path); i['kind'] = 'video'; return i
    w, h = open_photo(path)[0].size
    return {'kind': 'photo', 'w': w, 'h': h, 'fps': FPS, 'dur': 1e9, 'hdr': False, 'audio': False}


def video_end(path, info):
    """Time just after the last decodable frame (the container can run past the picture)."""
    r = run(['ffprobe', '-v', 'error', '-select_streams', 'v:0', '-show_entries', 'packet=pts_time', '-of', 'csv=p=0', path], check=False)
    pts = [float(x) for x in r.stdout.split() if x.replace('.', '', 1).replace('-', '', 1).isdigit()]
    if not pts:
        return info['dur']
    st = run(['ffprobe', '-v', 'error', '-show_entries', 'format=start_time', '-of', 'csv=p=0', path], check=False).stdout.strip()
    return max(pts) + 1 / max(info['fps'], 1) - float(st or 0)


# ---------------------------------------------------------------- music and timeline
def beats_of(music):
    try:
        import librosa
        raw = subprocess.run(['ffmpeg', '-v', 'error', '-i', str(music), '-vn', '-ac', '1', '-ar', '22050', '-f', 'f32le', '-'],
                             capture_output=True, stdin=subprocess.DEVNULL).stdout
        y = np.frombuffer(raw, np.float32).copy()
        tempo, fr = librosa.beat.beat_track(y=y, sr=22050)
        return [float(t) for t in librosa.frames_to_time(fr, sr=22050)], float(np.atleast_1d(tempo)[0])
    except Exception as e:
        print('beat detection unavailable:', e); return [], 0.0


def timeline(E, beats):
    """Slot length of every shot: beat-snapped cuts, music pins, whole frames, end card fills the exact duration."""
    m0 = float(E.get('music_start_s', 0)); target = float(E.get('duration', 90))
    film_beats = [b - m0 for b in beats if b >= m0]
    shots = E['shots']; t = 0.0; durs = []
    for i, s in enumerate(shots):
        d = float(s['dur'])
        if s.get('end_track_s') is not None:
            d = float(s['end_track_s']) - m0 - t
        elif film_beats and not s.get('nosnap'):
            c = [b for b in film_beats if b > t + max(0.5, d * 0.6)]
            if c:
                b = min(c, key=lambda x: abs(x - (t + d)))
                if abs(b - (t + d)) <= 0.25:
                    d = b - t
        d = max(frames_of(0.4), frames_of(d)) / FPS
        durs.append(d); t += d
    end = float(E.get('endcard', {}).get('dur', 4.0))
    end = frames_of(target) / FPS - t if E.get('fit_duration', True) else end
    if end < 2.0:
        print(f'WARNING: shots run {t:.2f}s; the end card would be only {end:.2f}s. Trim shots to fit {target}s.')
        end = max(end, 1.0)
    return durs, frames_of(end) / FPS


# ---------------------------------------------------------------- per-shot correction and look
def look_luts(look, gains, ev):
    """Three 65536-entry LUTs: white balance and exposure gains, the tone curve, and split toning, in 16-bit."""
    L = LOOKS[look] if isinstance(look, str) else look
    xs, ys = zip(*L['curve']); v = np.linspace(0, 1, 65536, dtype=np.float32)
    luts = []
    for c in range(3):
        x = np.clip(v * gains[c] * (2 ** ev), 0, 1)
        # soft shoulder instead of a hard clip for highlights pushed by the exposure gain
        x = np.where(x > 0.9, 0.9 + (1 - np.exp(-(x - 0.9) * 8)) / 8 * 0.8, x)
        y = np.interp(x, xs, ys)
        y = y + L['shadow'][c] * np.clip(1 - y / 0.35, 0, 1) + L['highlight'][c] * np.clip((y - 0.55) / 0.45, 0, 1)
        luts.append((np.clip(y, 0, 1) * 65535).astype(np.uint16))
    return luts


def auto_correction(sample, target_luma=0.44, strength=0.6):
    """Exposure (EV) and white-balance gains from a sample frame: grey-world on near-neutral mid-tones, applied partly."""
    f = sample.astype(np.float32) / 65535
    y = f @ np.array([0.2126, 0.7152, 0.0722], np.float32)
    mx, mn = f.max(2), f.min(2); neutral = ((mx - mn) < 0.12) & (y > 0.15) & (y < 0.85)
    gains = [1.0, 1.0, 1.0]
    if neutral.sum() > 500:
        m = f[neutral].mean(0); g = m.mean()
        gains = [float(1 + strength * (g / max(m[c], 1e-3) - 1)) for c in range(3)]
        gains = [min(1.15, max(0.87, x)) for x in gains]
    mid = np.median(y)
    ev = float(np.clip(math.log2(target_luma / max(mid, 0.02)) * strength, -0.6, 0.6)) if mid > 0 else 0.0
    return gains, ev


# ---------------------------------------------------------------- framing
def faces_in(img_u16, scale_to=960):
    g = cv2.cvtColor((img_u16 >> 8).astype(np.uint8), cv2.COLOR_RGB2GRAY)
    k = scale_to / g.shape[1]; g = cv2.resize(g, (scale_to, int(g.shape[0] * k)))
    det = cv2.CascadeClassifier(cv2.data.haarcascades + 'haarcascade_frontalface_default.xml')
    fs = det.detectMultiScale(g, 1.1, 5, minSize=(max(18, scale_to // 45),) * 2)
    return [((x + w / 2) / g.shape[1], (y + h / 2) / g.shape[0], w / g.shape[1]) for x, y, w, h in fs]


def plan_frame(shot, fmt, src_w, src_h, W, H, faces):
    """Fit mode, focus point and move for this format. Faces steer the crop when no focus is given."""
    portrait_src = src_h > src_w
    fit = shot.get('fit_v' if fmt == '9x16' else 'fit', 'auto')
    if fit == 'auto':
        fit = 'blurfill' if (fmt == '16x9' and portrait_src) else 'fill'
    focus = shot.get('focus_v' if fmt == '9x16' else 'focus')
    move = shot.get('move_v' if fmt == '9x16' else 'move', 'push')
    pan = None
    if focus is None:
        if faces:
            wsum = sum(f[2] for f in faces)
            fx = sum(f[0] * f[2] for f in faces) / wsum; fy = sum(f[1] * f[2] for f in faces) / wsum
            focus = [0.5 + (fx - 0.5) * (0.9 if fmt == '9x16' else 0.5), min(0.55, 0.5 + (fy - 0.5) * 0.6)]
            span = max(f[0] for f in faces) - min(f[0] for f in faces)
            win = (src_h * W / H) / src_w if fit == 'fill' else 1.0
            if fmt == '9x16' and fit == 'fill' and span > win * 0.8 and move in ('push', 'auto') and len(faces) >= 3:
                pan = (min(f[0] for f in faces), max(f[0] for f in faces))      # a wide group: travel across it
        else:
            focus = [0.5, 0.5]
    return fit, focus, move, pan


def window(t_frac, move, zoom, focus, pan):
    """Zoom factor and centre (fractions of the source) at a point in the shot."""
    p = ease(t_frac)
    if move == 'pull':
        z = 1 + zoom * (1 - p)
    elif move == 'hold':
        z = 1 + min(zoom, 0.015)
    elif move in ('pan_left', 'pan_right'):
        z = 1 + max(zoom, 0.08)
    elif move == 'none':
        z = 1.0
    else:
        z = 1 + zoom * p
    cx, cy = focus
    if pan:
        cx = pan[0] + (pan[1] - pan[0]) * p
    elif move == 'pan_left':
        cx = 0.62 - 0.24 * p
    elif move == 'pan_right':
        cx = 0.38 + 0.24 * p
    return z, cx, cy


def warp(frame, W, H, z, cx, cy, fit):
    """Sub-pixel crop-and-scale of a 16-bit frame to WxH (fill) or fitted inside it (blurfill foreground)."""
    h0, w0 = frame.shape[:2]
    s0 = max(W / w0, H / h0) if fit == 'fill' else min(W / w0, H / h0)
    S = s0 * z
    ow, oh = (W, H) if fit == 'fill' else (int(round(w0 * S / z / 2)) * 2, int(round(h0 * S / z / 2)) * 2)
    vw, vh = ow / S, oh / S                                        # visible source size
    x = min(max(cx * w0, vw / 2), w0 - vw / 2); y = min(max(cy * h0, vh / 2), h0 - vh / 2)
    M = np.float32([[S, 0, ow / 2 - S * x], [0, S, oh / 2 - S * y]])
    return cv2.warpAffine(frame, M, (ow, oh), flags=cv2.INTER_CUBIC, borderMode=cv2.BORDER_REFLECT)


def blurfill(frame, fg, W, H):
    """Vertical clip in a landscape frame: the clip itself, sharp, over a soft, darker, blurred copy."""
    h0, w0 = frame.shape[:2]; s = max(W / w0, H / h0) / 6
    small = cv2.resize(frame, (max(2, int(w0 * s)), max(2, int(h0 * s))), interpolation=cv2.INTER_AREA)
    small = cv2.GaussianBlur(small, (0, 0), 6)
    bg = cv2.resize(small, (int(w0 * s * 6) + 2, int(h0 * s * 6) + 2), interpolation=cv2.INTER_LINEAR)
    y0 = (bg.shape[0] - H) // 2; x0 = (bg.shape[1] - W) // 2; bg = bg[y0:y0 + H, x0:x0 + W].astype(np.float32) * 0.42
    fh, fw = fg.shape[:2]; X = (W - fw) // 2; Y = (H - fh) // 2
    a = np.zeros((H, W), np.float32); a[Y:Y + fh, X:X + fw] = 1; a = cv2.GaussianBlur(a, (0, 0), 3)[..., None]
    out = bg.copy(); out[Y:Y + fh, X:X + fw] = fg
    return (bg * (1 - a) + out * a).astype(np.uint16)


# ---------------------------------------------------------------- text layers
def tracked(d, cx, cy, s, f, fill, track):
    """Centred text with letter-spacing (tracking), for the small caps subline."""
    ws = [f.getlength(c) for c in s]; tot = sum(ws) + track * max(0, len(s) - 1); x = cx - tot / 2
    for c, w in zip(s, ws):
        d.text((x, cy), c, font=f, fill=fill, anchor='lm'); x += w + track


def title_layer(W, H, text, sub):
    """Opening title: text layer (RGBA float), a soft band profile to sit behind it, and the box to meter.
    The band's strength is set per shot from how bright the picture is behind the title (see render_shot)."""
    k = W / 1920 if W > H else W / 1080
    f1 = font('Montserrat.ttf', int(64 * k), 600); f2 = font('Montserrat.ttf', int(30 * k), 500)
    y = int(H * (0.80 if W > H else 0.70)); ys = y + int(80 * k)
    sh = Image.new('RGBA', (W, H), (0, 0, 0, 0)); ds = ImageDraw.Draw(sh)
    ds.text((W // 2, y), text, font=f1, fill=(0, 0, 0, 170), anchor='mm')
    if sub:
        tracked(ds, W // 2, ys, sub.upper(), f2, (0, 0, 0, 170), 6 * k)
    sh = sh.filter(ImageFilter.GaussianBlur(7 * k))
    im = sh.copy(); d = ImageDraw.Draw(im)
    d.text((W // 2, y), text, font=f1, fill=(255, 255, 255, 255), anchor='mm')
    if sub:
        d.line([(W // 2 - int(54 * k), y + int(46 * k)), (W // 2 + int(54 * k), y + int(46 * k))], fill=(255, 255, 255, 210), width=max(1, int(2 * k)))
        tracked(d, W // 2, ys, sub.upper(), f2, (240, 240, 240, 255), 6 * k)
    yy = np.arange(H, dtype=np.float32)
    band = np.exp(-((yy - (y + 40 * k)) / (H * 0.14)) ** 2)[:, None, None]           # vertical falloff, full width
    box = (max(0, y - int(50 * k)), min(H, ys + int(30 * k)), int(W * 0.25), int(W * 0.75))
    return np.asarray(im).astype(np.float32) / 255, band, box


def logo_stamp(E):
    """Changes when the logo file is replaced, so the end card re-renders with the new one."""
    p = Path(E.get('logo') or '')
    return p.stat().st_mtime if E.get('logo') and p.exists() else None


def endcard_frames(E, W, H, n):
    """Brand end card: deep navy, soft light, the logo, then the event line. Yields 16-bit RGB frames."""
    col = np.array(E.get('brand_color', [7, 26, 82]), np.float32) / 255
    yy, xx = np.mgrid[0:H, 0:W].astype(np.float32)
    glow = np.exp(-(((xx - W * 0.5) / (W * 0.55)) ** 2 + ((yy - H * 0.42) / (H * 0.6)) ** 2))
    bg = (col[None, None] * (0.55 + 0.6 * glow[..., None])).clip(0, 1)
    k = W / 1920 if W > H else W / 1080
    logo = None
    if E.get('logo') and Path(E['logo']).exists():
        lg = Image.open(E['logo']).convert('RGBA'); lg = lg.crop(lg.getbbox())
        lg.thumbnail((int(W * (0.30 if W > H else 0.58)), int(H * (0.26 if W > H else 0.2))), Image.LANCZOS); logo = lg
    ec = E.get('endcard', {})
    txt = Image.new('RGBA', (W, H), (0, 0, 0, 0)); d = ImageDraw.Draw(txt)
    ty = int(H * 0.5 + (logo.size[1] / 2 if logo else 0) + 70 * k)
    if ec.get('text'):
        d.text((W // 2, ty), ec['text'], font=font('Montserrat.ttf', int(36 * k), 500), fill=(255, 255, 255, 255), anchor='mm')
    if ec.get('sub'):
        d.text((W // 2, ty + int(50 * k)), ec['sub'].upper(), font=font('Montserrat.ttf', int(22 * k), 400), fill=(215, 222, 240, 255), anchor='mm')
    txt = np.asarray(txt).astype(np.float32) / 255
    for i in range(n):
        t = i / FPS; f = bg.copy()
        if logo:
            s = 1 + 0.03 * ease(i / max(1, n - 1)); lw, lh = int(logo.size[0] * s), int(logo.size[1] * s)
            l = np.asarray(logo.resize((lw, lh), Image.LANCZOS)).astype(np.float32) / 255
            a = l[..., 3:] * ease(t / 0.9); X, Y = (W - lw) // 2, int(H * 0.5 - lh / 2 - 20 * k)
            f[Y:Y + lh, X:X + lw] = f[Y:Y + lh, X:X + lw] * (1 - a) + l[..., :3] * a
        a = txt[..., 3:] * ease((t - 0.9) / 0.8); f = f * (1 - a) + txt[..., :3] * a
        f = f * (1 - ease((t - (n / FPS - 0.8)) / 0.8))                  # fade to black at the very end
        yield (f * 65535).astype(np.uint16)


# ---------------------------------------------------------------- shot rendering
def decode_cmd(src, info, t0, length, speed, W0, H0, stab_trf, denoise):
    vf = []
    if info.get('hdr'):
        vf.append('zscale=t=linear:npl=100,format=gbrpf32le,zscale=p=bt709,tonemap=hable:desat=0,zscale=t=bt709:m=bt709:r=tv')
    if stab_trf:
        vf.append(f"vidstabtransform=input='{stab_trf.as_posix()}':smoothing=18:zoom=3:optzoom=0:interpol=bicubic")
    if denoise:
        vf.append('hqdn3d=1.5:1.2:4:3')
    if speed < 0.999:
        vf.append(f'setpts={1 / speed:.5f}*PTS')
    vf.append(f'framerate=fps={FPS}' if info['fps'] * speed < FPS - 1 else f'fps={FPS}')
    vf.append(f'scale={W0}:{H0}:flags=lanczos:in_color_matrix=auto,format=rgb48le')
    return ['ffmpeg', '-v', 'error', '-ss', f'{t0:.3f}', '-t', f'{length * speed + 0.2:.3f}', '-i', str(src),
            '-vf', ','.join(vf), '-f', 'rawvideo', '-pix_fmt', 'rgb48le', '-']


def stabilise(src, t0, length, work, key):
    trf = work / f'stab_{key}.trf'
    if not trf.exists():
        r = run(['ffmpeg', '-v', 'error', '-ss', f'{t0:.3f}', '-t', f'{length + 0.2:.3f}', '-i', src, '-vf',
                 f"vidstabdetect=shakiness=6:accuracy=12:result='{trf.as_posix()}'", '-f', 'null', '-'], check=False)
        if r.returncode != 0:
            print('  stabilisation unavailable for this clip:', (r.stderr or '')[-200:].strip()); return None
    return trf


def render_shot(E, i, shot, slot, head, tail, fmt, W, H, work, draft):
    src = Path(E['source_dir']) / shot['src'] if not Path(shot['src']).is_absolute() else Path(shot['src'])
    info = stream_info(src); speed = float(shot.get('speed', 1.0)); n = frames_of(slot + head + tail)
    zoom = float(shot.get('zoom', 0.06 if info['kind'] == 'video' else 0.09))
    tcfg = E.get('title') if E.get('title') and int(E['title'].get('shot', -1)) == i else None
    key = hashlib.sha1(json.dumps([VERSION, str(src), shot, slot, head, tail, fmt, W, H, E.get('look'), tcfg, draft],
                                  sort_keys=True).encode()).hexdigest()[:16]
    out = work / f'{fmt}_s{i:03d}_{key}.mp4'
    if out.exists():
        return out
    if info['kind'] == 'video':
        t_in = float(shot.get('in', 0)); t0 = max(0.0, t_in - head * speed)
        end = video_end(src, info)
        avail = end - t0 - 0.05
        if (slot + head + tail) * speed > avail:
            need_s = (slot + head + tail) * speed
            if info['fps'] * min(speed, avail / (slot + head + tail)) >= FPS - 1 or avail / need_s > 0.87:
                speed = min(speed, avail / (slot + head + tail))       # a gentle slow-down instead of a frozen ending
            else:
                print(f'  WARNING shot {i}: clip too short for {slot:.2f}s; it will hold its last frame')
        src_w, src_h = info['w'], info['h']
    else:
        photo, _ = open_photo(src); src_w, src_h = photo.size
    # working size: big enough for the move and the crop without upscaling the source past its own size
    cover = max(W / src_w, H / src_h) * (1 + zoom + 0.05)
    k = min(1.0, cover)
    W0 = int(src_w * k) // 2 * 2; H0 = int(src_h * k) // 2 * 2
    W0, H0 = max(W0, 2), max(H0, 2)
    # sample frame for faces and automatic correction
    if info['kind'] == 'video':
        mid = float(shot.get('in', 0)) + slot * speed / 2
        r = subprocess.run(['ffmpeg', '-v', 'error', '-ss', f'{mid:.3f}', '-i', str(src), '-frames:v', '1', '-vf',
                            f'scale={W0}:{H0}:in_color_matrix=auto,format=rgb48le', '-f', 'rawvideo', '-'], capture_output=True, stdin=subprocess.DEVNULL)
        sample = np.frombuffer(r.stdout, np.uint16)[:W0 * H0 * 3].reshape(H0, W0, 3) if len(r.stdout) >= W0 * H0 * 6 else None
    else:
        still = (np.asarray(photo.resize((W0, H0), Image.LANCZOS)).astype(np.uint16) * 257)
        sample = still
    faces = faces_in(sample) if sample is not None else []
    fit, focus, move, pan = plan_frame(shot, fmt, src_w, src_h, W, H, faces)
    gains, ev = auto_correction(sample) if (sample is not None and shot.get('auto_correct', True)) else ([1, 1, 1], 0.0)
    ev += float(shot.get('exposure', 0)); t = float(shot.get('temp', 0))           # temp: + warmer, - cooler
    gains = [gains[0] * (1 + 0.04 * t), gains[1], gains[2] * (1 - 0.04 * t)]
    luts = look_luts(E.get('look', 'neutral'), gains, ev)
    L = LOOKS[E.get('look', 'neutral')]; sat = float(shot.get('sat', L['sat']))
    rng = np.random.default_rng(i); grain = [(rng.standard_normal((H, W)) * L['grain'] * 65535).astype(np.float32) for _ in range(6)]
    title = None; band_peak = None
    if tcfg:
        title = (title_layer(W, H, tcfg['text'], tcfg.get('sub', '')), float(tcfg.get('at', 0.6)) + head, float(tcfg.get('hold', 3.2)))
    enc = subprocess.Popen(['ffmpeg', '-v', 'error', '-y', '-f', 'rawvideo', '-pix_fmt', 'rgb48le', '-s', f'{W}x{H}', '-r', str(FPS), '-i', '-',
                            '-vf', 'scale=out_color_matrix=bt709:out_range=tv,format=yuv420p10le', '-c:v', 'libx264',
                            '-preset', 'veryfast' if draft else 'medium', '-crf', '20' if draft else '12', '-bf', '0', '-pix_fmt', 'yuv420p10le',
                            '-colorspace', 'bt709', '-color_primaries', 'bt709', '-color_trc', 'bt709', '-frames:v', str(n), str(out)],
                           stdin=subprocess.PIPE, stderr=subprocess.PIPE)
    dec = None
    if info['kind'] == 'video':
        stab = stabilise(src, t0, slot + head + tail, work, key) if shot.get('stabilize') else None
        dec = subprocess.Popen(decode_cmd(src, info, t0, slot + head + tail, speed, W0, H0, stab, shot.get('denoise')),
                               stdout=subprocess.PIPE, stderr=subprocess.DEVNULL)
    last = None; fsize = W0 * H0 * 6
    for f in range(n):
        if dec:
            buf = dec.stdout.read(fsize)
            if len(buf) == fsize:
                last = np.frombuffer(buf, np.uint16).reshape(H0, W0, 3)
            elif last is None:
                sys.exit(f'could not decode {src}')
            frame = last
        else:
            frame = still
        z, cx, cy = window(f / max(1, n - 1), move, zoom, focus, pan)
        if fit == 'blurfill':
            out16 = blurfill(frame, warp(frame, W, H, z, cx, cy, 'fit'), W, H)
        else:
            out16 = warp(frame, W, H, z, cx, cy, 'fill')
        g = np.stack([luts[c][out16[..., c]] for c in range(3)], -1).astype(np.float32)
        if abs(sat - 1) > 0.005:
            y = g @ np.array([0.2126, 0.7152, 0.0722], np.float32); g = y[..., None] + (g - y[..., None]) * sat
        g += grain[f % 6][..., None]
        if title:
            (lay, band, box), at, hold = title; tt = f / FPS - at
            a = ease(tt / 0.6) * (1 - ease((tt - hold) / 0.6)) if tt > 0 else 0
            if a > 0:
                if band_peak is None:                              # meter the picture behind the title once
                    y0, y1, x0, x1 = box; L = float((g[y0:y1, x0:x1] @ LUMA).mean() / 65535)
                    band_peak = float(np.clip(1 - 0.36 / max(L, 1e-3), 0.18, 0.62))
                g = g * (1 - band * band_peak * a)
                al = lay[..., 3:] * a; g = g * (1 - al) + lay[..., :3] * 65535 * al
        enc.stdin.write(np.clip(g, 0, 65535).astype('<u2').tobytes())
    if dec:
        dec.stdout.close(); dec.wait()
    enc.stdin.close(); err = enc.stderr.read().decode(errors='replace'); enc.wait()
    if enc.returncode != 0:
        sys.exit(f'encode failed for shot {i}: {err[-500:]}')
    return out


def render_endcard(E, n, W, H, work, fmt):
    out = work / f'{fmt}_endcard_{hashlib.sha1(json.dumps([VERSION, E.get("endcard"), E.get("logo"), logo_stamp(E), E.get("brand_color"), n, W, H]).encode()).hexdigest()[:12]}.mp4'
    if out.exists():
        return out
    enc = subprocess.Popen(['ffmpeg', '-v', 'error', '-y', '-f', 'rawvideo', '-pix_fmt', 'rgb48le', '-s', f'{W}x{H}', '-r', str(FPS), '-i', '-',
                            '-vf', 'scale=out_color_matrix=bt709:out_range=tv,format=yuv420p10le', '-c:v', 'libx264', '-crf', '12', '-bf', '0',
                            '-pix_fmt', 'yuv420p10le', '-colorspace', 'bt709', '-color_primaries', 'bt709', '-color_trc', 'bt709', str(out)],
                           stdin=subprocess.PIPE, stderr=subprocess.DEVNULL)
    for f in endcard_frames(E, W, H, n):
        enc.stdin.write(f.astype('<u2').tobytes())
    enc.stdin.close(); enc.wait(); return out


# ---------------------------------------------------------------- sound
def shot_audio(E, shot, slot, path):
    """Exact-length PCM for one slot: natural sound inside its window, silence elsewhere."""
    n = int(round(slot * SR)); src = Path(E['source_dir']) / shot['src']
    if shot.get('nat') and abs(float(shot.get('speed', 1.0)) - 1) > 0.01:
        print(f'  note: natural sound ignored on {shot["src"]}: it is slowed down, so speech would not match the picture')
    elif shot.get('nat') and src.suffix.lower() in VIDEO_EXT and probe(src)['audio']:
        t_in = float(shot.get('in', 0)); a, b = shot.get('nat_window', [t_in, t_in + slot])
        a, b = max(a, t_in), min(b, t_in + slot); s0 = a - t_in
        g = float(shot.get('nat_gain_db', 0))
        env = (f"volume='clip((t-{s0:.3f})/0.06,0,1)*clip(({s0 + b - a:.3f}-t)/0.12,0,1)':eval=frame,volume={g}dB")
        run(['ffmpeg', '-y', '-v', 'error', '-ss', f'{t_in:.3f}', '-t', f'{slot + 0.1:.3f}', '-i', src, '-vn',
             '-af', f'aresample={SR},aformat=channel_layouts=stereo,loudnorm=I=-18:TP=-2:LRA=7,{env},apad,atrim=end_sample={n}',
             '-c:a', 'pcm_s16le', path])
        return (a - t_in, b - t_in)
    run(['ffmpeg', '-y', '-v', 'error', '-f', 'lavfi', '-i', f'anullsrc=r={SR}:cl=stereo', '-af', f'atrim=end_sample={n}', '-c:a', 'pcm_s16le', path])
    return None


def lufs(path):
    r = run(['ffmpeg', '-hide_banner', '-nostats', '-i', path, '-af', 'loudnorm=print_format=json', '-f', 'null', '-'], check=False)
    try:
        return float(json.loads(r.stderr[r.stderr.rindex('{'):r.stderr.rindex('}') + 1])['input_i'])
    except Exception:
        return -23.0


def mix(E, starts, durs, windows, total, nat_wav, work):
    music = E.get('music'); m0 = float(E.get('music_start_s', 0)); fade = float(E.get('music_fade_s', 3.0))
    duck = '+'.join(f"clip((t-{starts[k] + w[0] - 0.25:.3f})/0.25,0,1)*clip(({starts[k] + w[1] + 0.35:.3f}-t)/0.35,0,1)"
                    for k, w in enumerate(windows) if w) or '0'
    if music:
        g_mu = -16.0 - lufs(music)
        af = (f"[1:a]atrim=start={m0:.3f}:end={m0 + total + 0.5:.3f},asetpts=PTS-STARTPTS,aresample={SR},aformat=channel_layouts=stereo,"
              f"volume={g_mu:.2f}dB,afade=t=in:d=0.4,afade=t=out:st={max(0, total - fade):.3f}:d={fade:.3f},"
              f"volume='1-0.78*min(1,{duck})':eval=frame[m];[0:a][m]amix=inputs=2:duration=first:normalize=0,alimiter=limit=0.95[a]")
        cmd = ['ffmpeg', '-y', '-v', 'error', '-i', nat_wav, '-i', music, '-filter_complex', af, '-map', '[a]', '-c:a', 'pcm_f32le', work / 'mix.wav']
    else:
        cmd = ['ffmpeg', '-y', '-v', 'error', '-i', nat_wav, '-c:a', 'pcm_f32le', work / 'mix.wav']
    run(cmd)
    g = -14.0 - lufs(work / 'mix.wav')
    run(['ffmpeg', '-y', '-v', 'error', '-i', work / 'mix.wav', '-af', f'volume={g:.2f}dB,aresample=192000,alimiter=limit=0.79:level=false,aresample={SR}',
         '-c:a', 'pcm_s16le', work / 'final_mix.wav'])
    return work / 'final_mix.wav'


# ---------------------------------------------------------------- assembly, exports, QA
def assemble(segs, trans, starts, W, H, total, audio, master, work):
    """Join shots: cuts by stream copy; transitions with xfade, centred on the cut so music timing is kept."""
    runs, cur = [], [segs[0]]; tr = []
    for k in range(1, len(segs)):
        if trans[k][0] == 'cut':
            cur.append(segs[k])
        else:
            runs.append(cur); cur = [segs[k]]; tr.append((k, trans[k]))
    runs.append(cur); files = []
    for r_i, r in enumerate(runs):
        lst = work / f'run_{r_i}.txt'; lst.write_text(''.join(f"file '{p.as_posix()}'\n" for p in r), encoding='utf-8')
        f = work / f'run_{r_i}.mp4'; run(['ffmpeg', '-y', '-v', 'error', '-f', 'concat', '-safe', '0', '-i', lst, '-c', 'copy', f]); files.append(f)
    cmd = ['ffmpeg', '-y', '-v', 'error']
    for f in files:
        cmd += ['-i', f]
    cmd += ['-i', audio]
    fc, prev = '', '[0:v]'
    for j, (k, (kind, d)) in enumerate(tr):
        out = f'[x{j}]'; fc += f"{prev}[{j + 1}:v]xfade=transition={TRANSITIONS[kind]}:duration={d:.3f}:offset={starts[k] - d / 2:.3f}{out};"; prev = out
    fc += f"{prev}trim=duration={total:.3f},setpts=PTS-STARTPTS,format=yuv420p[v]"
    run(cmd + ['-filter_complex', fc, '-map', '[v]', '-map', f'{len(files)}:a', '-c:v', 'libx264', '-preset', 'slow', '-crf', '14',
               '-pix_fmt', 'yuv420p', '-profile:v', 'high', '-colorspace', 'bt709', '-color_primaries', 'bt709', '-color_trc', 'bt709',
               '-c:a', 'aac', '-b:a', '320k', '-ar', str(SR), '-shortest', '-movflags', '+faststart', master])


def uploads(master, fmt, W, H, out_dir, name):
    up = out_dir / 'upload'; up.mkdir(exist_ok=True)
    if fmt == '16x9':
        rate = '45M' if W >= 3840 else '16M'
        run(['ffmpeg', '-y', '-v', 'error', '-i', master, '-c:v', 'libx264', '-preset', 'slow', '-b:v', rate, '-maxrate', rate, '-bufsize', '60M',
             '-pix_fmt', 'yuv420p', '-c:a', 'aac', '-b:a', '320k', '-movflags', '+faststart', up / f'{name}_YouTube_LinkedIn.mp4'])
    else:
        run(['ffmpeg', '-y', '-v', 'error', '-i', master, '-vf', 'scale=1080:1920:flags=lanczos', '-c:v', 'libx264', '-preset', 'slow',
             '-b:v', '16M', '-maxrate', '16M', '-bufsize', '32M', '-pix_fmt', 'yuv420p', '-c:a', 'aac', '-b:a', '320k', '-movflags', '+faststart',
             up / f'{name}_Instagram_TikTok.mp4'])


def qa(master, starts, durs, shots, total, qa_dir, tag):
    qa_dir.mkdir(exist_ok=True); checks = []
    r = run(['ffprobe', '-v', 'error', '-show_entries', 'stream=codec_type,start_time,duration', '-of', 'csv=p=0', master], check=False)
    sd = {l.split(',')[0]: [float(x) for x in l.split(',')[1:3]] for l in r.stdout.split() if l.count(',') == 2}
    if abs(sd.get('video', [0, 0])[1] - total) > 1.5 / FPS:
        checks.append(f'video length {sd.get("video")} vs planned {total:.3f}')
    if abs(sd.get('video', [0, 0])[0]) > 0.005 or abs(sd.get('video', [0, 0])[1] - sd.get('audio', [0, 0])[1]) > 0.05:
        checks.append(f'stream timing {sd}')
    r = run(['ffmpeg', '-nostats', '-i', master, '-af', 'ebur128=peak=true', '-f', 'null', '-'], check=False)
    I = [l for l in r.stderr.splitlines() if l.strip().startswith('I:')]; P = [l for l in r.stderr.splitlines() if l.strip().startswith('Peak:')]
    loud = f'{I[-1].strip() if I else "?"}  true {P[-1].strip() if P else "?"}'
    if P and float(P[-1].split()[1]) > -1.0:
        checks.append('true peak above -1 dBTP')
    # the end card is deliberately still, so only the edit itself is checked for frozen picture
    upto = starts[-1] if len(starts) > len(shots) else total
    r = run(['ffmpeg', '-nostats', '-t', f'{upto:.3f}', '-i', master, '-vf', 'freezedetect=n=0.003:d=0.35', '-f', 'null', '-'], check=False)
    fr = [l for l in r.stderr.splitlines() if 'freeze_start' in l]
    if fr:
        checks.append(f'{len(fr)} frozen stretch(es): ' + ', '.join(l.split('freeze_start:')[1].strip()[:7] for l in fr[:6]))
    tiles = []
    for k, (s, d) in enumerate(zip(starts, durs)):
        p = qa_dir / f'{tag}_shot_{k:02d}.jpg'
        run(['ffmpeg', '-y', '-v', 'error', '-ss', f'{s + d * 0.6:.3f}', '-i', master, '-frames:v', '1', '-vf', 'scale=480:-2', p]); tiles.append(p)
    ims = [Image.open(p) for p in tiles]; tw, th = ims[0].size; cols = 6 if tw > th else 8; rows = (len(ims) + cols - 1) // cols
    sh = Image.new('RGB', (cols * tw, rows * (th + 24)), (14, 14, 14)); d = ImageDraw.Draw(sh)
    for k, im in enumerate(ims):
        x, y = (k % cols) * tw, (k // cols) * (th + 24); sh.paste(im, (x, y))
        d.text((x + 4, y + th + 3), f'{k:02d} {starts[k]:.1f}s {Path(shots[k]["src"]).name[:24] if k < len(shots) else "end card"}', font=font('Montserrat.ttf', 15, 500), fill=(255, 210, 120))
    sh.save(qa_dir / f'{tag}_shots.jpg', quality=85)
    run(['ffmpeg', '-y', '-v', 'error', '-i', master, '-filter_complex', 'showwavespic=s=2400x300:colors=0x9fd3ff', '-frames:v', '1', qa_dir / f'{tag}_wave.png'])
    wv = Image.open(qa_dir / f'{tag}_wave.png').convert('RGB'); d = ImageDraw.Draw(wv)
    for s in starts:
        x = int(s / total * wv.size[0]); d.line([(x, 0), (x, wv.size[1])], fill=(255, 130, 0), width=1)
    wv.save(qa_dir / f'{tag}_wave.png')
    rep = f'{tag}: {total:.2f}s  {loud}\n' + ('\n'.join(checks) if checks else 'all checks passed') + '\n'
    (qa_dir / f'{tag}_qa.txt').write_text(rep, encoding='utf-8'); print(rep)


def fcpxml(E, starts, durs, out_path):
    """A plain FCPXML 1.9 timeline (cuts, source in-points, music on a lane) for File > Import > Timeline in DaVinci Resolve."""
    def rt(sec): return f'{int(round(sec * FPS))}/{FPS}s'
    assets, refs = [], {}
    for s in E['shots']:
        p = (Path(E['source_dir']) / s['src']).resolve()
        if str(p) not in refs:
            refs[str(p)] = f'r{len(refs) + 2}'
            dur = probe(p)['dur'] if p.suffix.lower() in VIDEO_EXT else 3600
            assets.append(f'<asset id="{refs[str(p)]}" name="{p.name}" start="0s" duration="{rt(dur)}" hasVideo="1" '
                          f'hasAudio="{1 if p.suffix.lower() in VIDEO_EXT else 0}" format="r1"><media-rep kind="original-media" src="{p.as_uri()}"/></asset>')
    if E.get('music'):
        m = Path(E['music']).resolve(); refs['music'] = f'r{len(refs) + 2}'
        assets.append(f'<asset id="{refs["music"]}" name="{m.name}" start="0s" duration="{rt(probe_audio(m))}" hasAudio="1">'
                      f'<media-rep kind="original-media" src="{m.as_uri()}"/></asset>')
    clips = []
    for k, (s, st, d) in enumerate(zip(E['shots'], starts, durs)):
        p = str((Path(E['source_dir']) / s['src']).resolve()); inn = float(s.get('in', 0))
        conn = ''
        if k == 0 and E.get('music'):
            conn = f'<asset-clip ref="{refs["music"]}" lane="-1" offset="{rt(inn)}" start="{rt(float(E.get("music_start_s", 0)))}" duration="{rt(sum(durs))}" name="music"/>'
        clips.append(f'<asset-clip ref="{refs[p]}" offset="{rt(st)}" start="{rt(inn)}" duration="{rt(d)}" name="{Path(p).name}">{conn}</asset-clip>')
    W, H = (1920, 1080)
    xml = ('<?xml version="1.0" encoding="UTF-8"?>\n<!DOCTYPE fcpxml>\n<fcpxml version="1.9"><resources>'
           f'<format id="r1" name="FFVideoFormat1080p30" frameDuration="1/{FPS}s" width="{W}" height="{H}"/>' + ''.join(assets) +
           f'</resources><library><event name="{E["out"]}"><project name="{E["out"]}"><sequence format="r1" duration="{rt(sum(durs))}" tcStart="0s" tcFormat="NDF">'
           '<spine>' + ''.join(clips) + '</spine></sequence></project></event></library></fcpxml>\n')
    Path(out_path).write_text(xml, encoding='utf-8')


def probe_audio(p):
    r = run(['ffprobe', '-v', 'error', '-show_entries', 'format=duration', '-of', 'csv=p=0', p], check=False)
    return float(r.stdout.strip() or 0)


# ---------------------------------------------------------------- main
def main():
    ap = argparse.ArgumentParser(); ap.add_argument('edl'); ap.add_argument('--format', default='both', choices=['16x9', '9x16', 'both'])
    ap.add_argument('--res', default='auto', choices=['auto', '1080', '4k']); ap.add_argument('--draft', action='store_true')
    a = ap.parse_args(); need('ffmpeg'); need('ffprobe')
    E = json.loads(Path(a.edl).read_text(encoding='utf-8'))
    src_dir = Path(E['source_dir']); out_dir = Path(E.get('output_dir') or src_dir / 'Edits'); out_dir.mkdir(parents=True, exist_ok=True)
    work = out_dir / '_work'; work.mkdir(exist_ok=True); qa_dir = out_dir / '_qa'
    for k in ('logo', 'music'):
        if E.get(k) and not Path(E[k]).is_absolute():
            E[k] = str((Path(a.edl).parent / E[k]).resolve())
    res = a.res
    if res == 'auto':
        vids = [probe(src_dir / s['src']) for s in E['shots'] if (src_dir / s['src']).suffix.lower() in VIDEO_EXT]
        res = '4k' if vids and sum(1 for v in vids if max(v['w'], v['h']) >= 3840) / len(vids) >= 0.5 else '1080'
    beats, tempo = beats_of(E['music']) if E.get('music') else ([], 0.0)
    durs, end_dur = timeline(E, beats)
    shots = E['shots']; starts = [sum(durs[:k]) for k in range(len(durs))]; total = sum(durs) + end_dur
    print(f'{E["out"]}: {len(shots)} shots + end card = {total:.2f}s at {"draft 540p" if a.draft else res}; music tempo {tempo:.0f} bpm')
    for k, (s, st, d) in enumerate(zip(shots, starts, durs)):
        print(f'  {k:02d} {st:6.2f}-{st + d:6.2f}  {s["src"]}  in {s.get("in", 0)}  {s.get("transition_in", "cut")}')
    trans = [('cut', 0)] + [((s.get('transition_in') or 'cut'), float(s.get('trans', 0.5))) for s in shots[1:]] + [(E.get('endcard', {}).get('transition_in', 'dip'), 0.8)]
    bad = [f'shot {k}: "{t}"' for k, (t, _) in enumerate(trans) if t != 'cut' and t not in TRANSITIONS]
    if bad:
        sys.exit('Unknown transition_in (' + ', '.join(bad) + '). Use cut, ' + ', '.join(TRANSITIONS) + '.')
    trans = [(t if t in TRANSITIONS or t == 'cut' else 'cut', d) for t, d in trans]
    # natural sound, once for both formats
    wavs, windows = [], []
    for k, (s, d) in enumerate(zip(shots, durs)):
        p = work / f'a{k:03d}.wav'; windows.append(shot_audio(E, s, d, p)); wavs.append(p)
    p = work / 'a_end.wav'; run(['ffmpeg', '-y', '-v', 'error', '-f', 'lavfi', '-i', f'anullsrc=r={SR}:cl=stereo', '-af', f'atrim=end_sample={int(round(end_dur * SR))}', '-c:a', 'pcm_s16le', p]); wavs.append(p)
    (work / 'alist.txt').write_text(''.join(f"file '{w.as_posix()}'\n" for w in wavs), encoding='utf-8')
    run(['ffmpeg', '-y', '-v', 'error', '-f', 'concat', '-safe', '0', '-i', work / 'alist.txt', '-c', 'copy', work / 'nat.wav'])
    audio = mix(E, starts + [total - end_dur], durs + [end_dur], windows + [None], total, work / 'nat.wav', work)
    fmts = ['16x9', '9x16'] if a.format == 'both' else [a.format]
    for fmt in fmts:
        if a.draft:
            W, H = (960, 540) if fmt == '16x9' else (540, 960)
        else:
            W, H = ((3840, 2160) if res == '4k' else (1920, 1080)) if fmt == '16x9' else ((2160, 3840) if res == '4k' else (1080, 1920))
        segs = []
        for k, (s, d) in enumerate(zip(shots, durs)):
            head = trans[k][1] / 2 if trans[k][0] != 'cut' else 0.0
            tail = trans[k + 1][1] / 2 if trans[k + 1][0] != 'cut' else 0.0
            print(f'  [{fmt}] shot {k:02d}/{len(shots) - 1}  {s["src"]}', flush=True)
            segs.append(render_shot(E, k, s, d, head, tail, fmt, W, H, work, a.draft))
        head = trans[-1][1] / 2 if trans[-1][0] != 'cut' else 0.0
        segs.append(render_endcard(E, frames_of(end_dur + head), W, H, work, fmt))
        name = f'{E["out"]}_{fmt}' + ('_draft' if a.draft else '_master')
        master = out_dir / f'{name}.mp4'
        assemble(segs, trans, starts + [total - end_dur], W, H, total, audio, master, work)
        if not a.draft:
            uploads(master, fmt, W, H, out_dir, E['out'])
        qa(master, starts + [total - end_dur], durs + [end_dur], shots, total, qa_dir, f'{E["out"]}_{fmt}')
    fcpxml(E, starts, durs, out_dir / f'{E["out"]}.fcpxml')
    print('done:', out_dir)


if __name__ == '__main__':
    main()

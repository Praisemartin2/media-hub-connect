#!/usr/bin/env python3
"""Render a polished event highlight (16:9 and 9:16 from one timeline) from an edit list.

usage: python render_event.py EDIT.json [--format 16x9|9x16|both] [--res auto|1080|4k] [--draft]

Pipeline per shot:
  1. A small grey pass over the shot measures camera shake and plans a stabilised camera path (motion.py).
  2. ffmpeg decodes the source window as 16-bit RGB (rotation, HDR tone-map, denoise). Slow motion and speed ramps
     are timed in Python, and frames that fall between two real frames are built from optical flow, so slowed
     24/30 fps footage plays smoothly instead of stuttering.
  3. One warp per frame does stabilisation, the camera move and the crop together (the picture is resampled once).
  4. Per-shot exposure and white-balance match, the event look (optionally with extra punch), transition effects
     (whip, zoom, blur), fine grain and the opening title with the logo.
  5. ffmpeg encodes a 10-bit intermediate. Shots are joined with cuts or transitions, mixed with music and natural
     sound, and exported as a master plus upload copies. QA files go to Edits/_qa. Originals are never modified.
The edit-list fields are documented in README.md.
"""
import argparse, functools, hashlib, json, math, os, subprocess, sys, tempfile
from pathlib import Path
import numpy as np
import cv2
from PIL import Image, ImageDraw, ImageFilter, ImageFont, ImageOps
from common import need, run, probe, open_photo, VIDEO_EXT, FONTS, HERE
import motion

FPS = 30
VERSION = 5                                   # bump when the per-shot look changes, so cached shots re-render
LUMA = np.array([0.2126, 0.7152, 0.0722], np.float32)
SR = 48000
# transition -> the xfade used at the join. whip, zoom and blur also get a motion effect on both sides of the cut
TRANSITIONS = {'dissolve': 'fade', 'dip': 'fadeblack', 'flash': 'fadewhite', 'whip': 'fade', 'zoom': 'fade', 'blur': 'fade'}
FX = {'whip', 'zoom', 'blur'}
TRANS_DEFAULT = {'dissolve': 0.5, 'dip': 0.6, 'flash': 0.3, 'whip': 0.3, 'zoom': 0.4, 'blur': 0.5}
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


@functools.lru_cache(maxsize=None)
def video_end(path):
    """Time just after the last decodable frame (the container can run past the picture)."""
    info = probe(path)
    r = run(['ffprobe', '-v', 'error', '-select_streams', 'v:0', '-show_entries', 'packet=pts_time', '-of', 'csv=p=0', path], check=False)
    pts = [float(x) for x in r.stdout.split() if x.replace('.', '', 1).replace('-', '', 1).isdigit()]
    if not pts:
        return info['dur']
    st = run(['ffprobe', '-v', 'error', '-show_entries', 'format=start_time', '-of', 'csv=p=0', path], check=False).stdout.strip()
    return max(pts) + 1 / max(info['fps'], 1) - float(st or 0)


def speed_slow(shot, fps_src):
    """The slow speed used by ramp presets: as slow as the clip's frame rate allows while staying smooth."""
    return float(shot.get('slow', 0.3 if fps_src >= 100 else 0.4 if fps_src >= 50 else 0.5))


def is_slowed(shot):
    sp = shot.get('speed', 1.0)
    return not (isinstance(sp, (int, float)) and abs(float(sp) - 1) <= 0.01)


def blur_fast(img, sigma):
    """Gaussian blur of any size at a steady cost: large radii are done on a smaller copy."""
    if sigma < 0.3:
        return img
    if sigma <= 3:
        return cv2.GaussianBlur(img, (0, 0), sigma)
    h, w = img.shape[:2]; f = sigma / 3
    small = cv2.resize(img, (max(2, int(w / f)), max(2, int(h / f))), interpolation=cv2.INTER_AREA)
    return cv2.resize(cv2.GaussianBlur(small, (0, 0), 3), (w, h), interpolation=cv2.INTER_LINEAR)


# ---------------------------------------------------------------- logo
@functools.lru_cache(maxsize=8)
def logo_image(path, style='original'):
    """The logo cropped to its content. style 'white': a one-colour white version for laying over footage
    (coloured letters become white; a solid light box behind letters becomes transparent)."""
    lg = Image.open(path).convert('RGBA')
    if style == 'white':
        a = np.asarray(lg).astype(np.float32) / 255
        lum = a[..., :3] @ LUMA; alpha = a[..., 3]
        light = ((alpha > 0.8) & (lum > 0.85)).astype(np.uint8)
        k = max(9, min(lg.size) // 6)
        solid = cv2.morphologyEx(light, cv2.MORPH_OPEN, cv2.getStructuringElement(cv2.MORPH_RECT, (k, k)))
        box = np.zeros_like(light); nl, lab, st, _ = cv2.connectedComponentsWithStats(solid)
        big = [st[j] for j in range(1, nl) if st[j][4] > 0.01 * light.size]
        if big and sum(b[4] for b in big) > 0.05 * light.size:      # a solid panel (letters may split it into pieces)
            x0 = min(b[0] for b in big); y0 = min(b[1] for b in big)
            x1 = max(b[0] + b[2] for b in big); y1 = max(b[1] + b[3] for b in big)
            m = 4; box[max(0, y0 - m):y1 + m, max(0, x0 - m):x1 + m] = 1  # keep only what is drawn on the panel
        ink = np.where(box > 0, np.clip((0.62 - lum) / 0.32, 0, 1) * alpha * (alpha > 0.9), alpha)   # panel edges drop out
        out = np.dstack([np.ones_like(ink)] * 3 + [ink])
        lg = Image.fromarray((out * 255).astype(np.uint8), 'RGBA')
    bb = lg.getbbox()
    return lg.crop(bb) if bb else lg


def logo_stamp(E):
    """Changes when the logo file is replaced, so titles and the end card re-render with the new one."""
    p = Path(E.get('logo') or '')
    return p.stat().st_mtime if E.get('logo') and p.exists() else None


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
            c = [b for b in film_beats if b > t + max(0.4, d * 0.6)]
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
def look_luts(look, gains, ev, punch=0.0):
    """Three 65536-entry LUTs: white balance and exposure gains, the tone curve, and split toning, in 16-bit.
    punch (0..1) adds a little contrast and stronger warm-highlight / cool-shadow colour contrast."""
    L = LOOKS[look] if isinstance(look, str) else look
    xs, ys = zip(*L['curve']); v = np.linspace(0, 1, 65536, dtype=np.float32)
    luts = []
    for c in range(3):
        x = np.clip(v * gains[c] * (2 ** ev), 0, 1)
        # soft shoulder instead of a hard clip for highlights pushed by the exposure gain
        x = np.where(x > 0.9, 0.9 + (1 - np.exp(-(x - 0.9) * 8)) / 8 * 0.8, x)
        y = np.interp(x, xs, ys)
        y = y + punch * 0.04 * np.sin((y - 0.5) * 2 * np.pi)                         # gentle extra S-curve
        k = 1 + 1.2 * punch
        y = y + k * L['shadow'][c] * np.clip(1 - y / 0.35, 0, 1) + k * L['highlight'][c] * np.clip((y - 0.55) / 0.45, 0, 1)
        luts.append((np.clip(y, 0, 1) * 65535).astype(np.float32))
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


def apply_luts(img16, luts):
    """16-bit RGB through the three LUTs, as three float32 channel planes."""
    return [np.take(l, c) for l, c in zip(luts, cv2.split(img16))]


def finish(ch, sat, punch):
    """Saturation, plus with punch: local contrast (clarity) and vibrance that spares skin tones. In and out: R, G, B planes."""
    r, g, b = ch
    y = r * LUMA[0] + g * LUMA[1] + b * LUMA[2]
    if punch > 0:
        H, W = y.shape
        base = cv2.resize(cv2.GaussianBlur(cv2.resize(y, (max(2, W // 8), max(2, H // 8)), interpolation=cv2.INTER_AREA), (0, 0), 3),
                          (W, H), interpolation=cv2.INTER_LINEAR)
        d = (y - base) * np.float32(0.35 * punch)
        # clarity, kept in range: a dark pixel pushed below zero would read as fully saturated and turn into a hot speck
        r = np.maximum(r + d, 0); g = np.maximum(g + d, 0); b = np.maximum(b + d, 0)
        y = r * LUMA[0] + g * LUMA[1] + b * LUMA[2]
        mx = cv2.max(cv2.max(r, g), b); mn = cv2.min(cv2.min(r, g), b)
        s = np.clip((mx - mn) / (mx + 64.0), 0, 1)
        skin = ((r > g) & (g > b) & (s > 0.12) & (s < 0.6)).astype(np.float32)
        t = 1.0 - s
        vib = np.float32(sat) * (1.0 + np.float32(0.3 * punch) * t * t * (1.0 - 0.7 * skin))
    elif abs(sat - 1) > 0.005:
        vib = np.float32(sat)
    else:
        return [r, g, b]
    return [np.maximum(y + (c - y) * vib, 0) for c in (r, g, b)]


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


def warp_matrix(w0, h0, W, H, z, cx, cy, fit):
    """2x3 matrix (source pixels -> output) for a crop-and-scale to WxH (fill) or fitted inside it, and the output size."""
    s0 = max(W / w0, H / h0) if fit == 'fill' else min(W / w0, H / h0)
    S = s0 * z
    ow, oh = (W, H) if fit == 'fill' else (int(round(w0 * S / z / 2)) * 2, int(round(h0 * S / z / 2)) * 2)
    vw, vh = ow / S, oh / S                                        # visible source size
    x = min(max(cx * w0, vw / 2), w0 - vw / 2); y = min(max(cy * h0, vh / 2), h0 - vh / 2)
    return np.float64([[S, 0, ow / 2 - S * x], [0, S, oh / 2 - S * y]]), (ow, oh)


def to3(M):
    return np.vstack([M, [0, 0, 1]])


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


# ---------------------------------------------------------------- transition effects (on both sides of the cut)
def fx_apply(g, kind, e, outgoing):
    """whip: a fast motion-blurred pan; zoom: a punch-in with radial blur; blur: a soft defocus. e = strength 0..1."""
    if e < 0.004:
        return g
    H, W = g.shape[:2]
    if kind == 'whip':
        shift = (-1 if outgoing else 1) * 0.45 * W * e * e
        g = cv2.warpAffine(g, np.float32([[1, 0, shift], [0, 1, 0]]), (W, H), flags=cv2.INTER_LINEAR, borderMode=cv2.BORDER_REFLECT)
        L = int(e * 0.2 * W) | 1
        return cv2.blur(g, (L, 1)) if L > 2 else g
    if kind == 'zoom':
        s = 1 + 0.6 * e * e
        sharp = cv2.warpAffine(g, cv2.getRotationMatrix2D((W / 2, H / 2), 0, s), (W, H), flags=cv2.INTER_LINEAR, borderMode=cv2.BORDER_REFLECT)
        w = min(1.0, e / 0.3)
        if w < 0.02:
            return sharp
        small = cv2.resize(g, (W // 2, H // 2), interpolation=cv2.INTER_AREA); acc = np.zeros_like(small); K = 7
        for j in range(K):
            acc += cv2.warpAffine(small, cv2.getRotationMatrix2D((W / 4, H / 4), 0, s * (1 + 0.035 * e * j)), (W // 2, H // 2),
                                  flags=cv2.INTER_LINEAR, borderMode=cv2.BORDER_REFLECT)
        rad = cv2.resize(acc / K, (W, H), interpolation=cv2.INTER_LINEAR)
        return sharp * (1 - w) + rad * w
    if kind == 'blur':
        return blur_fast(g, e * W / 110) * (1 + 0.06 * e)
    return g


def fx_strength(t, n_sec, fx_in, fx_out):
    """Strength of the incoming and outgoing effect at time t (seconds from the shot's first rendered frame)."""
    e_in = e_out = 0.0
    if fx_in:
        d = fx_in[1]; e_in = 1 - ease((t - d / 2) / (d / 2))
    if fx_out:
        d = fx_out[1]; e_out = ease((t - (n_sec - d)) / (d / 2))
    return e_in, e_out


# ---------------------------------------------------------------- text layers
def tracked(d, cx, cy, s, f, fill, track):
    """Centred text with letter-spacing (tracking), for the small caps subline."""
    ws = [f.getlength(c) for c in s]; tot = sum(ws) + track * max(0, len(s) - 1); x = cx - tot / 2
    for c, w in zip(s, ws):
        d.text((x, cy), c, font=f, fill=fill, anchor='lm'); x += w + track


def title_layer(W, H, text, sub, logo=None, logo_style='white', logo_size=1.0):
    """Opening title: text layer (RGBA float), a soft band profile to sit behind it, and the box to meter.
    With a logo, a small logo sits above the title. The band's strength is set per shot from how bright the picture
    is behind the title (see render_shot)."""
    k = W / 1920 if W > H else W / 1080
    f1 = font('Montserrat.ttf', int(64 * k), 600); f2 = font('Montserrat.ttf', int(30 * k), 500)
    y = int(H * (0.80 if W > H else 0.70)); ys = y + int(80 * k)
    lg = None; top = y - int(50 * k)
    if logo and Path(logo).exists():
        lg = logo_image(str(logo), logo_style).copy()
        lg.thumbnail((int(W * (0.19 if W > H else 0.42) * logo_size), int(H * (0.095 if W > H else 0.062) * logo_size)), Image.LANCZOS)
        ly = y - int(60 * k) - lg.size[1]; lx = (W - lg.size[0]) // 2; top = ly - int(10 * k)
    sh = Image.new('RGBA', (W, H), (0, 0, 0, 0)); ds = ImageDraw.Draw(sh)
    ds.text((W // 2, y), text, font=f1, fill=(0, 0, 0, 170), anchor='mm')
    if sub:
        tracked(ds, W // 2, ys, sub.upper(), f2, (0, 0, 0, 170), 6 * k)
    if lg:
        shadow = Image.new('RGBA', lg.size, (0, 0, 0, 0)); shadow.putalpha(lg.getchannel('A').point(lambda v: v * 150 // 255))
        sh.alpha_composite(shadow, (lx, ly))
    sh = sh.filter(ImageFilter.GaussianBlur(7 * k))
    im = sh.copy(); d = ImageDraw.Draw(im)
    if lg:
        im.alpha_composite(lg, (lx, ly))
    d.text((W // 2, y), text, font=f1, fill=(255, 255, 255, 255), anchor='mm')
    if sub:
        d.line([(W // 2 - int(54 * k), y + int(46 * k)), (W // 2 + int(54 * k), y + int(46 * k))], fill=(255, 255, 255, 210), width=max(1, int(2 * k)))
        tracked(d, W // 2, ys, sub.upper(), f2, (240, 240, 240, 255), 6 * k)
    yy = np.arange(H, dtype=np.float32); mid = (top + ys) / 2
    band = np.exp(-((yy - mid) / (H * (0.14 if not lg else 0.17))) ** 2)[:, None, None]   # vertical falloff, full width
    box = (max(0, top), min(H, ys + int(30 * k)), int(W * 0.25), int(W * 0.75))
    return np.asarray(im).astype(np.float32) / 255, band, box


def endcard_frames(E, W, H, n, bg_frame=None):
    """Brand end card, as 16-bit RGB frames.
    style 'card': deep navy, soft light, the logo, then the event line.
    style 'blur': the last shot's final frame softly blurs and darkens behind the logo and the event line."""
    ec = E.get('endcard', {}); style = ec.get('style', 'card') if bg_frame is not None else 'card'
    k = W / 1920 if W > H else W / 1080
    if style == 'blur':
        base = bg_frame.astype(np.float32) / 65535
    else:
        col = np.array(E.get('brand_color', [7, 26, 82]), np.float32) / 255
        yy, xx = np.mgrid[0:H, 0:W].astype(np.float32)
        glow = np.exp(-(((xx - W * 0.5) / (W * 0.55)) ** 2 + ((yy - H * 0.42) / (H * 0.6)) ** 2))
        bg = (col[None, None] * (0.55 + 0.6 * glow[..., None])).clip(0, 1)
    logo = None
    if E.get('logo') and Path(E['logo']).exists():
        lg = logo_image(str(E['logo']), ec.get('logo_style', 'original')).copy()
        sc = float(ec.get('logo_size', 1.0)) * (0.75 if style == 'blur' else 1.0)
        lg.thumbnail((int(W * (0.30 if W > H else 0.58) * sc), int(H * (0.26 if W > H else 0.2) * sc)), Image.LANCZOS); logo = lg
    txt = Image.new('RGBA', (W, H), (0, 0, 0, 0)); d = ImageDraw.Draw(txt)
    ty = int(H * 0.5 + (logo.size[1] / 2 if logo else 0) + 70 * k)
    if ec.get('text'):
        d.text((W // 2, ty), ec['text'], font=font('Montserrat.ttf', int(36 * k), 500), fill=(255, 255, 255, 255), anchor='mm')
    if ec.get('sub'):
        d.text((W // 2, ty + int(50 * k)), ec['sub'].upper(), font=font('Montserrat.ttf', int(22 * k), 400), fill=(215, 222, 240, 255), anchor='mm')
    txt = np.asarray(txt).astype(np.float32) / 255
    t_logo, t_txt = (0.35, 1.0) if style == 'blur' else (0.0, 0.9)
    for i in range(n):
        t = i / FPS
        if style == 'blur':
            r = ease(t / 0.9); s = 1 + 0.05 * ease(i / max(1, n - 1))
            f = cv2.warpAffine(base, cv2.getRotationMatrix2D((W / 2, H / 2), 0, s), (W, H), flags=cv2.INTER_LINEAR, borderMode=cv2.BORDER_REFLECT)
            f = blur_fast(f, r * W / 90) * (1 - 0.55 * r)
        else:
            f = bg.copy()
        if logo:
            s = 1 + 0.03 * ease(i / max(1, n - 1)); lw, lh = int(logo.size[0] * s), int(logo.size[1] * s)
            l = np.asarray(logo.resize((lw, lh), Image.LANCZOS)).astype(np.float32) / 255
            a = l[..., 3:] * ease((t - t_logo) / 0.9); X, Y = (W - lw) // 2, int(H * 0.5 - lh / 2 - 20 * k)
            f[Y:Y + lh, X:X + lw] = f[Y:Y + lh, X:X + lw] * (1 - a) + l[..., :3] * a
        a = txt[..., 3:] * ease((t - t_txt) / 0.8); f = f * (1 - a) + txt[..., :3] * a
        f = f * (1 - ease((t - (n / FPS - 0.8)) / 0.8))                  # fade to black at the very end
        yield (np.clip(f, 0, 1) * 65535).astype(np.uint16)


# ---------------------------------------------------------------- decoding
def decode_cmd(src, info, t0, span, mode, speed, W0, H0, denoise, gray_w=None):
    """ffmpeg command that writes frames to stdout.
    mode 'A': ffmpeg does the timing (constant speed, enough real frames): one decoded frame per output frame.
    mode 'B': frames at the clip's own rate; Python times them (ramps, slow motion with in-between frames).
    gray_w: a small grey copy for motion analysis instead of 16-bit RGB."""
    vf = []
    if info.get('hdr') and not gray_w:
        vf.append('zscale=t=linear:npl=100,format=gbrpf32le,zscale=p=bt709,tonemap=hable:desat=0,zscale=t=bt709:m=bt709:r=tv')
    if denoise and not gray_w:
        vf.append('hqdn3d=1.5:1.2:4:3')
    if mode == 'A':
        if abs(speed - 1) > 0.001:
            vf.append(f'setpts={1 / speed:.5f}*PTS')
        vf.append(f'fps={FPS}')
    else:
        vf.append(f'fps={info["fps"]:.3f}')
    if gray_w:
        gh = int(round(gray_w * H0 / W0 / 2)) * 2
        vf.append(f'scale={gray_w}:{gh}:flags=area,format=gray'); pix = 'gray'
    else:
        vf.append(f'scale={W0}:{H0}:flags=lanczos:in_color_matrix=auto,format=rgb48le'); pix = 'rgb48le'
    return ['ffmpeg', '-v', 'error', '-ss', f'{t0:.3f}', '-t', f'{span + 0.3:.3f}', '-i', str(src),
            '-vf', ','.join(vf), '-f', 'rawvideo', '-pix_fmt', pix, '-']


def stab_plan(src, info, t0, span, mode, speed, smode, max_crop, work):
    """Stabilisation plan for the decoded frames of a shot (cached; shared by both formats)."""
    key = hashlib.sha1(json.dumps([2, str(src), round(t0, 4), round(span, 4), mode, round(speed, 5), smode, max_crop]).encode()).hexdigest()[:16]
    f = work / f'stab_{key}.npz'
    if f.exists():
        z = np.load(f, allow_pickle=False)
        if 'none' in z.files:
            return None
        P = {k: z[k] for k in ('X', 'S', 'phi')}
        P.update({k: float(z[k]) for k in ('aw', 'ah', 'sz', 'shake_px', 'rot_deg', 'left_px', 'tracked')}); return P
    aw = min(motion.AW, info['w']); ah = int(round(aw * info['h'] / info['w'] / 2)) * 2
    r = subprocess.run(decode_cmd(src, info, t0, span, mode, speed, info['w'], info['h'], False, gray_w=aw),
                       capture_output=True, stdin=subprocess.DEVNULL)
    a = np.frombuffer(r.stdout, np.uint8); m = a.size // (aw * ah)
    frames = list(a[:m * aw * ah].reshape(m, ah, aw))
    P = motion.plan(frames, FPS if mode == 'A' else info['fps'], smode, max_crop) if m >= 4 else None
    tmp = work / f'stab_{key}.{os.getpid()}.tmp.npz'                     # write then rename: safe with parallel jobs
    if P is None:
        np.savez(tmp, none=np.zeros(1))
    else:
        np.savez(tmp, **{k: np.asarray(v) for k, v in P.items()})
    os.replace(tmp, f)
    return P


# ---------------------------------------------------------------- shot rendering
def render_shot(E, i, shot, slot, head, tail, fmt, W, H, work, draft, fx_in=None, fx_out=None, beats=()):
    src = Path(E['source_dir']) / shot['src'] if not Path(shot['src']).is_absolute() else Path(shot['src'])
    info = stream_info(src); n = frames_of(slot + head + tail); head_f = frames_of(head); slot_f = max(1, n - head_f - frames_of(tail))
    zoom = float(shot.get('zoom', 0.06 if info['kind'] == 'video' else 0.09))
    punch = float(shot.get('punch', E.get('punch', 0.0)))
    pulse = shot.get('pulse', False); pulse = float(E.get('pulse_amount', 0.02)) if pulse is True else float(pulse or 0)
    beats = [b for b in beats if -0.2 < b < n / FPS] if pulse else []
    tcfg = E.get('title') if E.get('title') and int(E['title'].get('shot', -1)) == i else None
    smode = shot.get('stabilize', E.get('stabilize', 'auto'))
    smode = {True: 'smooth', False: None, 'off': None, 'none': None}.get(smode, smode)
    max_crop = float(shot.get('stab_crop', E.get('stab_crop', 1.15)))
    key = hashlib.sha1(json.dumps([VERSION, str(src), shot, slot, head, tail, fmt, W, H, E.get('look'), tcfg, draft, punch, pulse,
                                   [round(b, 3) for b in beats], fx_in, fx_out, smode, max_crop,
                                   logo_stamp(E) if tcfg else None, E.get('logo') if tcfg else None], sort_keys=True).encode()).hexdigest()[:16]
    out = work / f'{fmt}_s{i:03d}_{key}.mp4'; side = out.with_suffix('.json')
    if out.exists() and side.exists():
        return out
    note = {'src': shot['src'], 'stab': None, 'mode': 'photo', 'inbetweens': 0}
    P = None; mode = None; spd = 1.0
    if info['kind'] == 'video':
        fps_src = info['fps'] or 30.0
        pts = motion.speed_points(shot.get('speed', 1.0), speed_slow(shot, fps_src))
        tau = motion.time_map(pts, n, FPS, head_f, slot_f)
        s0 = max(0.0, float(shot.get('in', 0)) - tau[head_f])           # source time of the first rendered frame
        avail = video_end(str(src)) - 0.05 - s0
        if tau[n] > avail:
            k = avail / tau[n]
            if k >= 0.75:                                                # a gentle slow-down instead of a frozen ending
                pts = [(u, v * k) for u, v in pts]; tau = tau * k
                print(f'  note shot {i}: clip ends early, slowed to {k:.2f}x to fill the slot')
            else:
                print(f'  WARNING shot {i}: clip too short for {slot:.2f}s; it will hold its last frame')
        speeds = [v for _, v in pts]; const = max(speeds) - min(speeds) < 1e-3; spd = speeds[0]
        ratio = fps_src * spd / FPS
        mode = 'A' if const and ratio >= 0.98 and abs(ratio - round(ratio)) < 0.02 * round(ratio) else 'B'
        if smode:
            P = stab_plan(src, info, s0, float(tau[n]), mode, spd, smode, max_crop, work)
        src_w, src_h = info['w'], info['h']
        note.update(mode=mode, speed_min=round(min(speeds), 3), fps=fps_src)
    else:
        photo, _ = open_photo(src); src_w, src_h = photo.size
    sz = P['sz'] if P else 1.0
    if P:
        note['stab'] = {k: round(float(P[k]), 3) for k in ('sz', 'shake_px', 'rot_deg', 'left_px', 'tracked')}
    # working size: big enough for stabilisation, the move and the crop without upscaling the source past its own size
    cover = max(W / src_w, H / src_h) * (1 + zoom + 0.05 + pulse) * sz
    k = min(1.0, cover)
    W0 = max(2, int(src_w * k) // 2 * 2); H0 = max(2, int(src_h * k) // 2 * 2)
    # sample frame for faces and automatic correction
    if info['kind'] == 'video':
        mid = float(shot.get('in', 0)) + slot * spd / 2
        r = subprocess.run(['ffmpeg', '-v', 'error', '-ss', f'{mid:.3f}', '-i', str(src), '-frames:v', '1', '-vf',
                            f'scale={W0}:{H0}:in_color_matrix=auto,format=rgb48le', '-f', 'rawvideo', '-'], capture_output=True, stdin=subprocess.DEVNULL)
        sample = np.frombuffer(r.stdout, np.uint16)[:W0 * H0 * 3].reshape(H0, W0, 3) if len(r.stdout) >= W0 * H0 * 6 else None
        still = None
    else:
        still = (np.asarray(photo.resize((W0, H0), Image.LANCZOS)).astype(np.uint16) * 257)
        sample = still
    faces = faces_in(sample) if sample is not None else []
    if P:                                                                 # face positions inside the stabilised crop
        faces = [(0.5 + (x - 0.5) * sz, 0.5 + (y - 0.5) * sz, w * sz) for x, y, w in faces if abs(x - 0.5) * sz < 0.5 and abs(y - 0.5) * sz < 0.5]
    fit, focus, move, pan = plan_frame(shot, fmt, src_w, src_h, W, H, faces)
    gains, ev = auto_correction(sample) if (sample is not None and shot.get('auto_correct', True)) else ([1, 1, 1], 0.0)
    ev += float(shot.get('exposure', 0)); t = float(shot.get('temp', 0))           # temp: + warmer, - cooler
    gains = [gains[0] * (1 + 0.04 * t), gains[1], gains[2] * (1 - 0.04 * t)]
    luts = look_luts(E.get('look', 'neutral'), gains, ev, punch)
    L = LOOKS[E.get('look', 'neutral')]; sat = float(shot.get('sat', L['sat']))
    rng = np.random.default_rng(i); grain = [(rng.standard_normal((H, W)) * L['grain'] * 65535).astype(np.float32) for _ in range(6)]
    title = None; band_peak = None
    if tcfg:
        lg = E.get('logo') if tcfg.get('logo', True) else None
        title = (title_layer(W, H, tcfg['text'], tcfg.get('sub', ''), lg, tcfg.get('logo_style', 'white'), float(tcfg.get('logo_size', 1.0))),
                 float(tcfg.get('at', 0.6)) + head, float(tcfg.get('hold', 3.2)))
    enc = subprocess.Popen(['ffmpeg', '-v', 'error', '-y', '-f', 'rawvideo', '-pix_fmt', 'rgb48le', '-s', f'{W}x{H}', '-r', str(FPS), '-i', '-',
                            '-vf', 'scale=out_color_matrix=bt709:out_range=tv,format=yuv420p10le', '-c:v', 'libx264',
                            '-preset', 'veryfast' if draft else 'medium', '-crf', '20' if draft else '12', '-bf', '0', '-pix_fmt', 'yuv420p10le',
                            '-colorspace', 'bt709', '-color_primaries', 'bt709', '-color_trc', 'bt709', '-frames:v', str(n), str(out)],
                           stdin=subprocess.PIPE, stderr=subprocess.PIPE)
    dec = None; buf = {}; nxt = 0; eof = False; fsize = W0 * H0 * 6; fi = motion.FlowInterp() if mode == 'B' else None
    if info['kind'] == 'video':
        dec = subprocess.Popen(decode_cmd(src, info, s0, float(tau[n]), mode, spd, W0, H0, shot.get('denoise')),
                               stdout=subprocess.PIPE, stderr=subprocess.DEVNULL)

    def frame_at(j):
        """Decoded frame j (or the last one there is), reading forward as needed."""
        nonlocal nxt, eof
        while not eof and nxt <= j:
            b = dec.stdout.read(fsize)
            if len(b) < fsize:
                eof = True; break
            buf[nxt] = np.frombuffer(b, np.uint16).reshape(H0, W0, 3); nxt += 1
            for old in [q for q in buf if q < nxt - 3]:
                del buf[old]
        if not buf:
            sys.exit(f'could not decode {src}')
        return buf[min(j, max(buf))] if j in buf or j > max(buf) else buf[min(buf)]

    for f in range(n):
        tt = f / FPS
        z, cx, cy = window(f / max(1, n - 1), move, zoom, focus, pan)
        if beats:                                                          # beat pulse: a quick, small push on each beat
            z *= 1 + pulse * max([ease((tt - b + 0.033) / 0.066) * math.exp(-max(0.0, tt - b) / 0.16) for b in beats] + [0.0])
        interp = None
        if dec is None:
            frame, pidx = still, 0.0
        elif mode == 'A':
            frame, pidx = frame_at(f), float(f)
        else:
            pidx = float(tau[f] * info['fps']); j = int(math.floor(pidx)); fr = pidx - j
            if shot.get('interp', 'flow') == 'flow' and 0.04 < fr < 0.96:
                A, B = frame_at(j), frame_at(j + 1)
                if B is not A:
                    interp = (A, B, fr, j); note['inbetweens'] += 1
                frame = A
            else:
                frame = frame_at(int(round(pidx)))
        V, Wv, Hv = motion.matrix(P, pidx, W0, H0)

        def sample_with(M, size):
            if interp:
                A, B, fr, j = interp
                return fi.sample(A, B, fr, M, size, key=j)
            return cv2.warpAffine(frame, np.float32(M), size, flags=cv2.INTER_CUBIC, borderMode=cv2.BORDER_REFLECT)
        if fit == 'blurfill':
            vf = sample_with(V[:2], (int(Wv) // 2 * 2, int(Hv) // 2 * 2)) if (P or interp) else frame
            Mf, size = warp_matrix(vf.shape[1], vf.shape[0], W, H, z, cx, cy, 'fit')
            out16 = blurfill(vf, cv2.warpAffine(vf, np.float32(Mf), size, flags=cv2.INTER_CUBIC, borderMode=cv2.BORDER_REFLECT), W, H)
        else:
            Mf, size = warp_matrix(Wv, Hv, W, H, z, cx, cy, 'fill')
            out16 = sample_with((to3(Mf) @ V)[:2], (W, H))
        g = cv2.merge(finish(apply_luts(out16, luts), sat, punch))
        if fx_in or fx_out:
            e_in, e_out = fx_strength(tt, n / FPS, fx_in, fx_out)
            if fx_in:
                g = fx_apply(g, fx_in[0], e_in, outgoing=False)
            if fx_out:
                g = fx_apply(g, fx_out[0], e_out, outgoing=True)
        g += grain[f % 6][..., None]
        if title:
            (lay, band, box), at, hold = title; ta = tt - at
            a = ease(ta / 0.6) * (1 - ease((ta - hold) / 0.6)) if ta > 0 else 0
            if a > 0:
                if band_peak is None:                              # meter the picture behind the title once
                    y0, y1, x0, x1 = box; Lm = float((g[y0:y1, x0:x1] @ LUMA).mean() / 65535)
                    band_peak = float(np.clip(1 - 0.36 / max(Lm, 1e-3), 0.18, 0.62))
                g = g * (1 - band * band_peak * a)
                al = lay[..., 3:] * a; g = g * (1 - al) + lay[..., :3] * 65535 * al
        enc.stdin.write(np.clip(g, 0, 65535).astype('<u2').tobytes())
    if dec:
        dec.stdout.close(); dec.wait()
    enc.stdin.close(); err = enc.stderr.read().decode(errors='replace'); enc.wait()
    if enc.returncode != 0:
        sys.exit(f'encode failed for shot {i}: {err[-500:]}')
    side.write_text(json.dumps(note), encoding='utf-8')
    return out


def _shot_job(args):
    """One shot in a worker process (parallel rendering)."""
    try:
        cv2.setNumThreads(max(1, (os.cpu_count() or 2) // max(1, args[-1])))
        return render_shot(*args[:-1])
    except SystemExit as e:
        raise RuntimeError(str(e))


def last_frame(seg, W, H):
    """Final frame of a rendered segment as 16-bit RGB (for the blurred end card)."""
    r = subprocess.run(['ffmpeg', '-v', 'error', '-sseof', '-0.2', '-i', str(seg), '-vf', 'scale=in_range=tv:in_color_matrix=bt709,format=rgb48le',
                        '-f', 'rawvideo', '-'], capture_output=True, stdin=subprocess.DEVNULL)
    a = np.frombuffer(r.stdout, np.uint16); m = a.size // (W * H * 3)
    return a[(m - 1) * W * H * 3:m * W * H * 3].reshape(H, W, 3) if m else None


def render_endcard(E, n, W, H, work, fmt, last_seg=None):
    style = E.get('endcard', {}).get('style', 'card')
    bgkey = last_seg.name if (style == 'blur' and last_seg) else None
    out = work / f'{fmt}_endcard_{hashlib.sha1(json.dumps([VERSION, E.get("endcard"), E.get("logo"), logo_stamp(E), E.get("brand_color"), n, W, H, bgkey]).encode()).hexdigest()[:12]}.mp4'
    if out.exists():
        return out
    bg = last_frame(last_seg, W, H) if bgkey else None
    enc = subprocess.Popen(['ffmpeg', '-v', 'error', '-y', '-f', 'rawvideo', '-pix_fmt', 'rgb48le', '-s', f'{W}x{H}', '-r', str(FPS), '-i', '-',
                            '-vf', 'scale=out_color_matrix=bt709:out_range=tv,format=yuv420p10le', '-c:v', 'libx264', '-crf', '12', '-bf', '0',
                            '-pix_fmt', 'yuv420p10le', '-colorspace', 'bt709', '-color_primaries', 'bt709', '-color_trc', 'bt709', str(out)],
                           stdin=subprocess.PIPE, stderr=subprocess.DEVNULL)
    for f in endcard_frames(E, W, H, n, bg):
        enc.stdin.write(f.astype('<u2').tobytes())
    enc.stdin.close(); enc.wait(); return out


# ---------------------------------------------------------------- sound
def shot_audio(E, shot, slot, path):
    """Exact-length PCM for one slot: natural sound inside its window, silence elsewhere."""
    n = int(round(slot * SR)); src = Path(E['source_dir']) / shot['src']
    if shot.get('nat') and is_slowed(shot):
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


def edit_review(shots, durs, notes, tiles):
    """Pacing, variety and motion notes, plus hard checks for a moment used twice."""
    checks, lines = [], []
    n = len(shots); total = sum(durs)
    q = [[d for d, s in zip(durs, np.cumsum([0] + durs[:-1])) if a * total / 4 <= s < (a + 1) * total / 4] for a in range(4)]
    lines.append(f'pacing: {n} shots, average {total / max(1, n):.2f}s; by quarter ' +
                 ', '.join(f'{np.mean(x):.2f}s' if x else '-' for x in q) + f'; {n / max(total, 1) * 60:.0f} cuts per minute')
    # same moment twice (overlapping source ranges of one clip) is a hard check
    rng = []
    for s, d, nt in zip(shots, durs, notes):
        sp = s.get('speed', 1.0); avg = float(sp) if isinstance(sp, (int, float)) else (nt or {}).get('speed_min', 0.5) * 0.5 + 0.5
        rng.append((s['src'], float(s.get('in', 0)), float(s.get('in', 0)) + d * avg))
    for a in range(n):
        for b in range(a + 1, n):
            if rng[a][0] == rng[b][0] and Path(rng[a][0]).suffix.lower() in VIDEO_EXT:
                ov = min(rng[a][2], rng[b][2]) - max(rng[a][1], rng[b][1])
                if ov > 0.3:
                    checks.append(f'shots {a} and {b} show the same moment of {Path(rng[a][0]).name} ({max(rng[a][1], rng[b][1]):.1f}s): pick another moment for one')
            elif rng[a][0] == rng[b][0] and Path(rng[a][0]).suffix.lower() not in VIDEO_EXT:
                checks.append(f'shots {a} and {b} use the same photo {Path(rng[a][0]).name}')
    uses = {}
    for s in shots:
        uses[s['src']] = uses.get(s['src'], 0) + 1
    many = [f'{Path(k).name} x{v}' for k, v in uses.items() if v > 2]
    if many:
        lines.append('clips used more than twice: ' + ', '.join(many))
    adj = [str(k) for k in range(1, n) if shots[k]['src'] == shots[k - 1]['src']]
    if adj:
        lines.append('back-to-back shots from the same clip (jump-cut risk) at shot ' + ', '.join(adj))
    # look-alike shots: small thumbnails of the QA frames compared pairwise
    th = []
    for p in tiles[:n]:
        im = cv2.imread(str(p))
        th.append(cv2.resize(im, (48, 27), interpolation=cv2.INTER_AREA).astype(np.float32).ravel() if im is not None else None)
    sim = []
    for a in range(n):
        for b in range(a + 2, n):
            if th[a] is None or th[b] is None:
                continue
            x, y = th[a] - th[a].mean(), th[b] - th[b].mean(); c = float(x @ y / (np.linalg.norm(x) * np.linalg.norm(y) + 1e-6))
            if c > 0.9:
                sim.append((c, a, b))
    if sim:
        lines.append('look-alike shots (similar framing and colour; vary them if they feel repetitive): ' +
                     ', '.join(f'{a}&{b}' for _, a, b in sorted(sim, reverse=True)[:8]))
    slow = sum(d for s, d in zip(shots, durs) if is_slowed(s))
    lines.append(f'slow motion: {slow:.1f}s ({slow / max(total, 1) * 100:.0f}% of the edit) in {sum(1 for s in shots if is_slowed(s))} shots; '
                 f'{sum((nt or {}).get("inbetweens", 0) for nt in notes)} in-between frames built from optical flow')
    st = [nt['stab'] for nt in notes if nt and nt.get('stab')]
    if st:
        lines.append(f'stabilised {len(st)} shots: measured shake {np.mean([s["shake_px"] for s in st]):.1f}px on average (at 1920 wide), '
                     f'smoothed with a {np.mean([(s["sz"] - 1) * 100 for s in st]):.0f}% crop on average (max {max((s["sz"] - 1) * 100 for s in st):.0f}%)')
    hard = [f'{k}' for k, nt in enumerate(notes) if nt and nt.get('stab') and nt['stab']['sz'] >= 1.149]
    if hard:
        lines.append('very shaky (used the full crop; consider a steadier moment): shot ' + ', '.join(hard))
    return checks, lines


def qa(master, starts, durs, shots, total, qa_dir, tag, notes):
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
    c2, lines = edit_review(shots, durs[:len(shots)], notes, tiles)
    checks += c2
    rep = f'{tag}: {total:.2f}s  {loud}\n' + ('\n'.join(checks) if checks else 'all checks passed') + '\n\nnotes:\n' + '\n'.join(f'- {l}' for l in lines) + '\n'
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
    ap.add_argument('--jobs', type=int, default=max(1, min(4, (os.cpu_count() or 2) // 2)),
                    help='shots rendered at the same time (default: half the CPU cores, at most 4; use 1 or 2 if memory runs low)')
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
    film_beats = [b - float(E.get('music_start_s', 0)) for b in beats]
    durs, end_dur = timeline(E, beats)
    shots = E['shots']; starts = [sum(durs[:k]) for k in range(len(durs))]; total = sum(durs) + end_dur
    print(f'{E["out"]}: {len(shots)} shots + end card = {total:.2f}s at {"draft 540p" if a.draft else res}; music tempo {tempo:.0f} bpm')
    for k, (s, st, d) in enumerate(zip(shots, starts, durs)):
        print(f'  {k:02d} {st:6.2f}-{st + d:6.2f}  {s["src"]}  in {s.get("in", 0)}  {s.get("transition_in", "cut")}')
    ec = E.get('endcard', {})
    ec_tr = ec.get('transition_in', 'cut' if ec.get('style') == 'blur' else 'dip')
    trans = [('cut', 0)] + [((s.get('transition_in') or 'cut'), float(s.get('trans', TRANS_DEFAULT.get(s.get('transition_in') or 'cut', 0.5))))
                            for s in shots[1:]] + [(ec_tr, float(ec.get('trans', 0.8)))]
    bad = [f'shot {k}: "{t}"' for k, (t, _) in enumerate(trans) if t != 'cut' and t not in TRANSITIONS]
    if bad:
        sys.exit('Unknown transition_in (' + ', '.join(bad) + '). Use cut, ' + ', '.join(TRANSITIONS) + '.')
    for k, s in enumerate(shots):
        if not isinstance(s.get('speed', 1.0), (int, float)):
            try:
                motion.speed_points(s['speed'])
            except Exception as e:
                sys.exit(f'shot {k}: {e}')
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
        jobs = []
        for k, (s, d) in enumerate(zip(shots, durs)):
            head = trans[k][1] / 2 if trans[k][0] != 'cut' else 0.0
            tail = trans[k + 1][1] / 2 if trans[k + 1][0] != 'cut' else 0.0
            fx_in = list(trans[k]) if trans[k][0] in FX else None
            fx_out = list(trans[k + 1]) if trans[k + 1][0] in FX else None
            local_beats = [b - (starts[k] - head) for b in film_beats]
            jobs.append((E, k, s, d, head, tail, fmt, W, H, work, a.draft, fx_in, fx_out, local_beats, a.jobs))
        segs = [None] * len(jobs)
        if a.jobs > 1:
            from concurrent.futures import ProcessPoolExecutor, as_completed
            import multiprocessing
            # 'spawn' everywhere: forking a process that already runs OpenCV threads can deadlock the workers
            with ProcessPoolExecutor(max_workers=a.jobs, mp_context=multiprocessing.get_context('spawn')) as ex:
                fut = {ex.submit(_shot_job, j): j[1] for j in jobs}
                for done, f in enumerate(as_completed(fut), 1):
                    segs[fut[f]] = f.result()
                    print(f'  [{fmt}] {done}/{len(jobs)} shots done (shot {fut[f]:02d} {shots[fut[f]]["src"]})', flush=True)
        else:
            for j in jobs:
                print(f'  [{fmt}] shot {j[1]:02d}/{len(shots) - 1}  {j[2]["src"]}', flush=True)
                segs[j[1]] = render_shot(*j[:-1])
        notes = []
        for seg in segs:
            try:
                notes.append(json.loads(seg.with_suffix('.json').read_text(encoding='utf-8')))
            except Exception:
                notes.append(None)
        head = trans[-1][1] / 2 if trans[-1][0] != 'cut' else 0.0
        segs.append(render_endcard(E, frames_of(end_dur + head), W, H, work, fmt, segs[-1]))
        name = f'{E["out"]}_{fmt}' + ('_draft' if a.draft else '_master')
        master = out_dir / f'{name}.mp4'
        assemble(segs, trans, starts + [total - end_dur], W, H, total, audio, master, work)
        if not a.draft:
            uploads(master, fmt, W, H, out_dir, E['out'])
        qa(master, starts + [total - end_dur], durs + [end_dur], shots, total, qa_dir, f'{E["out"]}_{fmt}', notes)
    fcpxml(E, starts, durs, out_dir / f'{E["out"]}.fcpxml')
    print('done:', out_dir)


if __name__ == '__main__':
    main()

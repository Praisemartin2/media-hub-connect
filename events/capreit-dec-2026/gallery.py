#!/usr/bin/env python3
"""Build a polished, cohesive photo gallery for one event: cull, straighten, recompose, match, export.

usage: python gallery.py "EVENT_FOLDER" [--name "Holiday Celebration 2026"] [--look neutral|warm]
                         [--landscape auto|3:2|4:3|16:9|native] [--portrait auto|4:5|2:3|3:4|native]
                         [--keep a,b] [--drop c,d] [--keep-bursts] [--no-straighten] [--workers N]

Originals are never touched. Writes EVENT_FOLDER/Gallery/:
  <Name>_001.jpg ...     the gallery: full resolution, JPEG quality 95, numbered in the order they were taken
  Web/<Name>_001.jpg     2048 px long side, sRGB, lightly output-sharpened, for email, LinkedIn, Teams, web
  Set aside/             edited copies of photos left out (near-identical burst frames, badly blurred), to rescue by hand
  _review/contact_sheet.jpg      the whole gallery, numbered
  _review/before_after_N.jpg     original | edited, with what was changed
  _review/set_aside.jpg          what was left out, and why
  _review/gallery_report.csv     every source photo: decision, reasons, flags, corrections
  _review/faces_N.jpg            every face in the gallery, large, numbered: the check for closed eyes and mid-chew
                                 (done by eye: automatic blink detectors miss too many open eyes on small faces)
  _review/check_these.jpg        kept photos flagged as soft-focus on faces or very dark: look at each

What the edit does (all of it deliberately gentle, the aim is "nobody notices it was edited"):
  - straighten: rolls of 0.4-3.5 degrees measured from vertical lines (door frames, pillars, poles), then crops in
  - recompose: unifies the odd aspect ratio with the rest of the set, never cutting heads, and taking room from
    the ceiling rather than the feet on full-length shots; anything that would need more than 18% trimmed is left as is
  - colour: white balance pulled halfway toward one shared target for the whole event (cohesion, keeps the mood)
  - exposure: each photo nudged toward the event's typical brightness (60% of the way, at most half a stop)
  - shadows lifted and highlights recovered a little, a gentle shared S-curve, slight vibrance that spares skin
  - chroma (colour) noise cleaned on dark or high-ISO photos; no skin smoothing, no face retouching, no luma blur
"""
import argparse, csv, math, re, sys
from concurrent.futures import ProcessPoolExecutor
from pathlib import Path
import numpy as np
import cv2
from PIL import Image, ImageDraw, ImageFilter, ImageOps
from common import media_files, open_photo, font
from ingest import FACE, SMILE, phash, orb_feats, same_moment

EYE = cv2.CascadeClassifier(cv2.data.haarcascades + 'haarcascade_eye_tree_eyeglasses.xml')
ANALYSE_SIDE = 1600
CURVES = {   # shared tone curve per look, on display-referred values (gentle S, blacks barely lifted)
    'neutral': [(0, 0.006), (0.18, 0.168), (0.5, 0.5), (0.82, 0.838), (1, 0.99)],
    'warm':    [(0, 0.008), (0.18, 0.165), (0.5, 0.505), (0.82, 0.842), (1, 0.99)],
}
ASPECTS = {'3:2': 1.5, '4:3': 4 / 3, '16:9': 16 / 9, '4:5': 0.8, '2:3': 2 / 3, '3:4': 0.75, '9:16': 9 / 16, '1:1': 1.0}

_lin = np.arange(256, dtype=np.float32) / 255
SRGB_TO_LIN = np.where(_lin <= 0.04045, _lin / 12.92, ((_lin + 0.055) / 1.055) ** 2.4).astype(np.float32)


def lin_to_srgb(x):
    return np.where(x <= 0.0031308, x * 12.92, 1.055 * np.power(np.maximum(x, 0.0031308), 1 / 2.4) - 0.055)


# ---------------------------------------------------------------- analysis (on a 1600 px copy)
def tilt_degrees(gray):
    """Camera roll from the vertical vanishing point of near-vertical lines (door frames, pillars, glasses, poles).
    Works when the phone was pointed down at a table or up at a stage: verticals then converge, but their
    vanishing point still sits straight below/above the centre unless the camera was rolled.
    Returns (correction in degrees for cv2.getRotationMatrix2D, confidence 0-1)."""
    h, w = gray.shape
    edges = cv2.Canny(cv2.GaussianBlur(gray, (3, 3), 0), 60, 160)
    ls = cv2.HoughLinesP(edges, 1, np.pi / 720, 60, minLineLength=int(0.07 * max(h, w)), maxLineGap=5)
    if ls is None:
        return 0.0, 0.0
    segs = []
    for x1, y1, x2, y2 in ls[:, 0].astype(np.float64):
        if abs((math.degrees(math.atan2(x2 - x1, y2 - y1)) + 90) % 180 - 90) < 20:           # within 20 deg of vertical
            segs.append((x1, y1, x2, y2, math.hypot(x2 - x1, y2 - y1)))
    if len(segs) < 4:
        return 0.0, 0.0
    S = np.array(segs); L = S[:, 4]; mid = (S[:, :2] + S[:, 2:4]) / 2; d = (S[:, 2:4] - S[:, :2]) / L[:, None]
    lines = np.cross(np.c_[S[:, :2], np.ones(len(S))], np.c_[S[:, 2:4], np.ones(len(S))])
    lines /= np.linalg.norm(lines[:, :2], axis=1)[:, None]

    def residual(vp):                                           # angle between each segment and the ray to the VP
        to = vp[:2][None] - mid * vp[2] if abs(vp[2]) > 1e-12 else np.repeat(vp[None, :2], len(S), 0)
        to = to / (np.linalg.norm(to, axis=1)[:, None] + 1e-12)
        return np.degrees(np.arccos(np.clip(np.abs((to * d).sum(1)), 0, 1)))
    rng = np.random.default_rng(0); best, bw = None, 0.0
    for _ in range(400):
        i, j = rng.choice(len(S), 2, replace=False, p=L / L.sum())
        vp = np.cross(lines[i], lines[j])
        if not np.isfinite(vp).all() or np.linalg.norm(vp) == 0:
            continue
        inl = residual(vp / np.linalg.norm(vp)) < 0.75; wt = L[inl].sum()
        if wt > bw:
            best, bw = inl, wt
    if best is None or best.sum() < 4:
        return 0.0, 0.0
    A = (lines[best] * np.sqrt(L[best])[:, None]); vp = np.linalg.svd(A.T @ A)[2][-1]       # least-squares VP of the inliers
    if abs(vp[2]) > 1e-9 * np.abs(vp[:2]).max():
        dx, dy = vp[0] / vp[2] - w / 2, vp[1] / vp[2] - h / 2
    else:
        dx, dy = vp[0], vp[1]
    if dy < 0:
        dx, dy = -dx, -dy
    roll = math.degrees(math.atan2(dx, dy))                     # + : content turned counter-clockwise
    conf = min(1.0, best.sum() / 8) * min(1.0, (bw / L.sum()) / 0.5)
    return round(-roll, 2), round(conf, 2)


ALT = cv2.CascadeClassifier(cv2.data.haarcascades + 'haarcascade_frontalface_alt2.xml')


def find_faces(rgb, g):
    """Faces that two detectors agree on and that are either a confident match or skin-toned.
    (One detector alone also finds coffee cups, bottles and floor patterns at event tables.)"""
    w = g.shape[1]; ycc = cv2.cvtColor(rgb, cv2.COLOR_RGB2YCrCb); out = []
    boxes, _, wts = FACE.detectMultiScale3(g, 1.1, 6, minSize=(max(24, w // 45),) * 2, outputRejectLevels=True)
    for (x, y, fw, fh), wt in zip(boxes, np.ravel(wts) if len(boxes) else []):
        m = int(0.35 * fw); reg = g[max(0, y - m):y + fh + m, max(0, x - m):x + fw + m]
        if not len(ALT.detectMultiScale(reg, 1.05, 3, minSize=(int(fw * 0.6),) * 2)):
            continue
        c = ycc[y + fh // 5:y + fh * 4 // 5, x + fw // 5:x + fw * 4 // 5].astype(np.int16)
        skin = float(((c[..., 1] >= 133) & (c[..., 1] <= 180) & (c[..., 2] >= 70) & (c[..., 2] <= 135)).mean())
        if wt >= 3.0 or skin >= 0.6:
            out.append((int(x), int(y), int(fw), int(fh)))
    return out


def analyse(path):
    im, t = open_photo(path); W, H = im.size
    raw = Image.open(path) if path.suffix.lower() not in ('.heic', '.heif') else None
    ex = {}
    try:
        e = (raw or im).getexif(); sub = e.get_ifd(0x8769)
        ex = {'make': str(e.get(0x010F) or '').strip(), 'model': str(e.get(0x0110) or '').strip(), 'iso': int(sub.get(34855) or 0)}
    except Exception:
        pass
    sm = im.copy(); sm.thumbnail((ANALYSE_SIDE, ANALYSE_SIDE), Image.LANCZOS); a = np.asarray(sm); k = W / sm.size[0]
    g = cv2.cvtColor(a, cv2.COLOR_RGB2GRAY); h, w = g.shape
    lap = cv2.Laplacian(g, cv2.CV_32F)
    tiles = [float(lap[i * h // 4:(i + 1) * h // 4, j * w // 4:(j + 1) * w // 4].var()) for i in range(4) for j in range(4)]
    peak = float(np.percentile(tiles, 90))                       # sharpest areas: shallow depth of field is fine
    faces = []; Y = g.astype(np.float32) / 255
    for (x, y, fw, fh) in find_faces(a, g):
        crop = cv2.equalizeHist(cv2.resize(g[y:y + fh, x:x + fw], (200, 200), interpolation=cv2.INTER_CUBIC))
        fsharp = float(cv2.Laplacian(cv2.resize(g[y:y + fh, x:x + fw], (160, 160), interpolation=cv2.INTER_AREA), cv2.CV_32F).var())
        # eye detection is only a tie-break between burst frames: Haar eye finders miss many open eyes on small faces
        eyes = len(EYE.detectMultiScale(crop[40:115, :], 1.05, 3, minSize=(20, 20))) if fw >= 60 else -1
        smile = len(SMILE.detectMultiScale(crop[105:190, 25:175], 1.1, 32, minSize=(60, 22))) > 0
        faces.append({'box': [x * k, y * k, fw * k, fh * k], 'sharp': fsharp, 'eyes': eyes, 'smile': smile,
                      'key': float(Y[y + fh // 5:y + fh * 4 // 5, x + fw // 5:x + fw * 4 // 5].mean())})
    lin = SRGB_TO_LIN[a]
    mx, mn = a.max(2).astype(np.float32), a.min(2).astype(np.float32); sat = (mx - mn) / np.maximum(mx, 1)
    neutral = (Y > 0.25) & (Y < 0.85) & (sat < 0.22)
    if neutral.mean() > 0.02:
        m = lin[neutral].mean(0); rb = (float(m[0] / max(m[1], 1e-6)), float(m[2] / max(m[1], 1e-6)))
    else:
        rb = None
    ylin = lin @ np.array([0.2126, 0.7152, 0.0722], np.float32)
    tilt, conf = tilt_degrees(g)
    return {'path': str(path), 'w': W, 'h': H, 'taken': t.strftime('%Y-%m-%d %H:%M:%S'), **ex,
            'peak_sharp': round(peak, 1), 'faces': faces, 'key_lin': float(np.median(ylin)),
            'key_gamma': float(np.median(Y)), 'hi_clip': float((g > 250).mean()), 'lo_clip': float((g < 5).mean()),
            'rb': rb, 'tilt': round(tilt, 2), 'tilt_conf': round(conf, 2), '_hash': phash(sm), '_orb': orb_feats(sm)}


# ---------------------------------------------------------------- geometry
def inscribed_scale(W, H, deg):
    t = math.radians(abs(deg)); c, s = math.cos(t), math.sin(t)
    return min(W / (W * c + H * s), H / (W * s + H * c))


def aspect_crop(w, h, faces, target, max_trim=0.18):
    """(x0, y0, cw, ch) for the target aspect, placed by the faces. None when it would trim too much or cut people."""
    r = w / h
    if not target or abs(r / target - 1) < 0.01:
        return 0, 0, w, h
    if r < target:                                              # too tall: trim height
        ch = w / target; c = h - ch
        if c / h > max_trim:
            return None
        if faces:
            top = min(f[1] for f in faces); bot = max(f[1] + f[3] for f in faces); fh = np.mean([f[3] for f in faces])
            cy = np.mean([f[1] + f[3] / 2 for f in faces])
            t_max = max(0.0, top - 0.6 * fh)                       # keep headroom above the highest head
            t_min = max(0.0, bot + 1.0 * fh - ch)                  # keep chins and shoulders below the lowest face
            full_length = fh < 0.09 * h and bot < 0.5 * h          # small faces high in frame: bodies reach the bottom
            ideal = c if full_length else cy - 0.4 * ch            # full length: take it from the ceiling, not the feet
            hi = min(c, t_max)
            t = float(np.clip(ideal, t_min, hi)) if t_min <= hi else float(np.clip(cy - 0.45 * ch, 0, c))
        else:
            t = c / 2
        return 0, t, w, ch
    # too wide: trim the sides only on shots without people. At event tables the people at the edges are often
    # turned away from the camera, so no face is found for them and a side crop would cut them out.
    cw = h * target; c = w - cw
    if c / w > max_trim or faces:
        return None
    return c / 2, 0, cw, h


def plan_geometry(r, a):
    W, H = r['w'], r['h']; faces = [f['box'] for f in r['faces']]
    # bigger tilts than 4.5 degrees are usually deliberate (dance floor, creative angle): left alone
    deg = r['tilt'] if (not a.no_straighten and r['tilt_conf'] >= 0.6 and 0.4 <= abs(r['tilt']) <= 4.5) else 0.0
    s = inscribed_scale(W, H, deg) if deg else 1.0
    rw, rh = W * s, H * s; rx, ry = (W - rw) / 2, (H - rh) / 2
    if deg:   # faces into the rotated frame
        M = cv2.getRotationMatrix2D((W / 2, H / 2), deg, 1.0)
        fr = []
        for x, y, fw, fh in faces:
            cx, cy = M @ np.array([x + fw / 2, y + fh / 2, 1.0]); fr.append([cx - fw / 2 - rx, cy - fh / 2 - ry, fw, fh])
        faces = fr
    else:
        faces = [[x - rx, y - ry, fw, fh] for x, y, fw, fh in faces]
    target = a.target_land if rw >= rh else a.target_port
    box = aspect_crop(rw, rh, faces, target)
    note = []
    if box is None:
        box = (0, 0, rw, rh)
    elif box[2] < rw - 1 or box[3] < rh - 1:
        note.append(f'crop {"%.0f" % (100 * (1 - box[2] * box[3] / (rw * rh)))}% to {a.label_land if rw >= rh else a.label_port}')
    if deg:
        note.insert(0, f'straightened {deg:+.1f} deg')
    x0, y0, cw, ch = box
    return {'deg': deg, 'x0': rx + x0, 'y0': ry + y0, 'cw': int(round(cw)) // 2 * 2, 'ch': int(round(ch)) // 2 * 2, 'note': note}


# ---------------------------------------------------------------- tone and colour
def curve_lut(points, n=65536):
    xs, ys = zip(*points); x = np.linspace(0, 1, n, dtype=np.float32)
    from scipy.interpolate import PchipInterpolator
    return np.clip(PchipInterpolator(xs, ys)(lin_to_srgb(x)), 0, 1).astype(np.float32)   # linear in -> display out


def local_gain(ylin, shadow_ev=0.3, high_ev=0.35):
    """Edge-aware gain map from a bilateral-smoothed base layer: lift deep shadows, pull bright areas back a little."""
    h, w = ylin.shape; s = 768 / max(h, w)
    small = cv2.resize(ylin, (max(2, int(w * s)), max(2, int(h * s))), interpolation=cv2.INTER_AREA)
    b = np.log2(np.maximum(small, 1e-4)).astype(np.float32)
    b = cv2.bilateralFilter(b, 0, 0.8, 768 / 40)
    lift = shadow_ev * np.clip((-2.6 - b) / 1.8, 0, 1) ** 1.2     # full lift below ~0.03 linear, none above ~0.16
    pull = high_ev * np.clip((b + 1.3) / 1.3, 0, 1) ** 1.5       # starts at ~0.4 linear, full at clipping
    gm = np.power(2.0, lift - pull).astype(np.float32)
    return cv2.resize(gm, (w, h), interpolation=cv2.INTER_LINEAR)


def vibrance(rgb, amount):
    """Saturation boost that favours muted colours and spares skin tones."""
    mx, mn = rgb.max(2), rgb.min(2); s = (mx - mn) / np.maximum(mx, 1e-4)
    r, g, b = rgb[..., 0], rgb[..., 1], rgb[..., 2]
    skin = (r > g) & (g > b) & (s > 0.12) & (s < 0.65) & ((r - g) < 0.45 * (r - b) + 0.08)
    k = (amount * (1 - s) * np.where(skin, np.float32(0.3), np.float32(1.0))).astype(np.float32)
    y = (rgb @ np.array([0.2126, 0.7152, 0.0722], np.float32))[..., None]
    return (y + (rgb - y) * (1 + k[..., None])).astype(np.float32)


def process(job):
    r, geo, corr, out_full, out_web, label = job
    im, _ = open_photo(Path(r['path'])); src = np.asarray(im)
    W, H = r['w'], r['h']
    if geo['deg']:
        M = cv2.getRotationMatrix2D((W / 2, H / 2), geo['deg'], 1.0); M[0, 2] -= geo['x0']; M[1, 2] -= geo['y0']
        a = cv2.warpAffine(src, M, (geo['cw'], geo['ch']), flags=cv2.INTER_LANCZOS4, borderMode=cv2.BORDER_REFLECT)
    else:
        x0, y0 = int(round(geo['x0'])), int(round(geo['y0'])); a = src[y0:y0 + geo['ch'], x0:x0 + geo['cw']]
    lin = SRGB_TO_LIN[a]
    gains = np.array(corr['gains'], np.float32) * (2.0 ** corr['ev'])
    lin = lin * gains
    ylin = lin @ np.array([0.2126, 0.7152, 0.0722], np.float32)
    lin = lin * local_gain(ylin)[..., None]
    lin = np.where(lin > 0.8, 0.8 + 0.2 * (1 - np.exp(-(lin - 0.8) / 0.2)), lin)   # soft highlight shoulder
    lut = curve_lut(CURVES[corr['look']])
    out = lut[np.clip(lin * 65535, 0, 65535).astype(np.uint16)]
    out = np.clip(vibrance(out, corr['vib']), 0, 1)
    if corr['chroma_nr']:
        ycc = cv2.cvtColor(out, cv2.COLOR_RGB2YCrCb); sig = max(1.0, max(out.shape[:2]) / 3000)
        ycc[..., 1] = cv2.GaussianBlur(ycc[..., 1], (0, 0), sig); ycc[..., 2] = cv2.GaussianBlur(ycc[..., 2], (0, 0), sig)
        out = np.clip(cv2.cvtColor(ycc, cv2.COLOR_YCrCb2RGB), 0, 1)
    res = Image.fromarray((out * 255 + 0.5).astype(np.uint8))
    icc, exif = source_meta(Path(r['path']))
    out_full.parent.mkdir(parents=True, exist_ok=True)
    res.save(out_full, quality=95, subsampling=0, optimize=True, **({'icc_profile': icc} if icc else {}), **({'exif': exif} if exif else {}))
    web = res.copy(); web.thumbnail((2048, 2048), Image.LANCZOS)
    web = web.filter(ImageFilter.UnsharpMask(radius=1.0, percent=35, threshold=2))
    web = to_srgb(web, icc)
    out_web.parent.mkdir(parents=True, exist_ok=True)
    web.save(out_web, quality=90, subsampling=0, optimize=True, **({'exif': exif} if exif else {}))
    before = im.copy(); before.thumbnail((480, 360), Image.LANCZOS)
    after = res.copy(); after.thumbnail((480, 360), Image.LANCZOS)
    crops = []                                                   # every face, large, from the finished photo
    oh, ow = out.shape[:2]
    for x, y, fw, fh in [f['box'] for f in r['faces'] if f['box'][2] >= 0.025 * max(W, H)]:
        cx, cy = x + fw / 2, y + fh / 2
        if geo['deg']:
            cx, cy = M @ np.array([cx, cy, 1.0])
        else:
            cx, cy = cx - geo['x0'], cy - geo['y0']
        s = 0.75 * max(fw, fh); x0, y0, x1, y1 = int(cx - s), int(cy - s), int(cx + s), int(cy + s)
        if x0 >= 0 and y0 >= 0 and x1 <= ow and y1 <= oh:
            crops.append(np.asarray(res.crop((x0, y0, x1, y1)).resize((150, 150), Image.LANCZOS)))
    return label, np.asarray(before), np.asarray(after), crops


def source_meta(path):
    """The source's colour profile and its EXIF with orientation reset (pixels are already upright) and GPS removed."""
    try:
        if path.suffix.lower() in ('.heic', '.heif'):
            import pillow_heif; pillow_heif.register_heif_opener()
        im = Image.open(path); icc = im.info.get('icc_profile'); ex = im.getexif()
        if 0x0112 in ex:
            ex[0x0112] = 1
        if 0x8825 in ex:
            del ex[0x8825]
        return icc, ex.tobytes()
    except Exception:
        return None, None


def to_srgb(im, icc):
    if not icc:
        return im
    try:
        from PIL import ImageCms
        import io
        src = ImageCms.ImageCmsProfile(io.BytesIO(icc))
        if 'srgb' in (ImageCms.getProfileDescription(src) or '').lower():
            return im
        return ImageCms.profileToProfile(im, src, ImageCms.createProfile('sRGB'), outputMode='RGB')
    except Exception:
        return im


# ---------------------------------------------------------------- sheets
def grid(tiles, labels, cols, tw, th, title, colors=None):
    rows = (len(tiles) + cols - 1) // cols; g = 10; px = tw + g
    sh = Image.new('RGB', (cols * px + g, rows * (th + 26) + 44), (16, 16, 16)); d = ImageDraw.Draw(sh)
    d.text((10, 10), title, font=font(size=20), fill=(240, 240, 240))
    for k, (t, l) in enumerate(zip(tiles, labels)):
        x, y = g + (k % cols) * px, 44 + (k // cols) * (th + 26); im = Image.fromarray(t)
        sh.paste(im, (x + (tw - im.size[0]) // 2, y + th - im.size[1]))                 # bottom-aligned, label just under
        d.text((x + 2, y + th + 4), l, font=font(size=15), fill=(colors[k] if colors else (255, 210, 120)))
    return sh


def pair(b, a):
    c = Image.new('RGB', (968, 360), (16, 16, 16)); B, A = Image.fromarray(b), Image.fromarray(a)
    c.paste(B, ((480 - B.size[0]) // 2, (360 - B.size[1]) // 2)); c.paste(A, (488 + (480 - A.size[0]) // 2, (360 - A.size[1]) // 2))
    return np.asarray(c)


# ---------------------------------------------------------------- main
def ratio_arg(v, dominant):
    if v == 'native':
        return None, 'native'
    if v == 'auto':
        return dominant, 'set'
    return ASPECTS[v], v


def main():
    ap = argparse.ArgumentParser(); ap.add_argument('event'); ap.add_argument('--name')
    ap.add_argument('--look', choices=list(CURVES), default='neutral')
    ap.add_argument('--landscape', default='auto', choices=['auto', 'native'] + [k for k, v in ASPECTS.items() if v >= 1])
    ap.add_argument('--portrait', default='auto', choices=['auto', 'native'] + [k for k, v in ASPECTS.items() if v <= 1])
    ap.add_argument('--keep', default='', help='comma list of file names (or parts) to keep whatever the detectors say')
    ap.add_argument('--drop', default='', help='comma list of file names (or parts) to leave out')
    ap.add_argument('--keep-bursts', action='store_true', help='keep every frame of a burst, not just the best')
    ap.add_argument('--no-straighten', action='store_true')
    ap.add_argument('--workers', type=int, default=0)
    a = ap.parse_args()
    ev = Path(a.event); out = ev / 'Gallery'; rev = out / '_review'; rev.mkdir(parents=True, exist_ok=True)
    name = a.name or ev.name
    slug = re.sub(r'[^A-Za-z0-9]+', '_', ' '.join(w.capitalize() if w.isupper() else w for w in name.split())).strip('_')
    files = [p for k, p in media_files(ev) if k == 'photo']
    if not files:
        sys.exit(f'No photos found in {ev}')
    nw = a.workers or max(1, min(4, (__import__('os').cpu_count() or 2) - 1))
    print(f'{len(files)} photos in {ev.name}; analysing with {nw} workers')
    with ProcessPoolExecutor(nw) as ex:
        rows = list(ex.map(analyse, files, chunksize=2))
    rows.sort(key=lambda r: (r['taken'], r['path']))

    # ---- cull: bursts, blur, non-photos, user overrides
    keep_s = [s.strip().lower() for s in a.keep.split(',') if s.strip()]; drop_s = [s.strip().lower() for s in a.drop.split(',') if s.strip()]
    med_peak = float(np.median([r['peak_sharp'] for r in rows])); grp = 0
    for i, r in enumerate(rows):
        r['group'] = None
        for q in rows[max(0, i - 8):i]:
            if (r['_hash'] != q['_hash']).sum() <= 22 and (r['w'] > r['h']) == (q['w'] > q['h']) and same_moment(r['_orb'], q['_orb']) >= 0.012:
                r['group'] = q['group']; break
        if r['group'] is None:
            grp += 1; r['group'] = grp
        judged = [f for f in r['faces'] if f['eyes'] >= 0]
        r['eyes_ok'] = (sum(1 for f in judged if f['eyes'] > 0) / len(judged)) if judged else 1.0
        fs = max([f['sharp'] for f in r['faces']], default=None)
        r['score'] = (min(r['peak_sharp'] / max(med_peak, 1), 2.0) * 1.2 + (min(fs / 300, 1.5) * 0.8 if fs is not None else 0)
                      + r['eyes_ok'] * 0.9 + 0.25 * min(sum(f['smile'] for f in r['faces']), 4) / 4
                      + 0.15 * min(len(r['faces']), 6) / 6 - 2.0 * max(0, r['hi_clip'] - 0.03) - 1.0 * max(0, r['lo_clip'] - 0.25))
        r['reasons'], r['flags'] = [], []
        if r['peak_sharp'] < max(0.22 * med_peak, 25):
            r['reasons'].append('badly blurred')
        elif fs is not None and len(r['faces']) <= 3 and fs < 25 and r['peak_sharp'] < 0.6 * med_peak:
            r['flags'].append('faces look soft')
        if r['key_gamma'] < 0.07:
            r['flags'].append('very dark')
        if Path(r['path']).suffix.lower() in ('.png', '.webp') and not r.get('make'):
            r['reasons'].append('no camera data (screenshot or graphic?)')
    if not a.keep_bursts:
        for g in set(r['group'] for r in rows):
            mem = [r for r in rows if r['group'] == g]
            if len(mem) > 1:
                best = max(mem, key=lambda r: r['score'])
                for r in mem:
                    if r is not best:
                        r['reasons'].append(f'near-identical to {Path(best["path"]).name} (kept the better frame)')
    for r in rows:
        n = Path(r['path']).name.lower()
        if any(s in n for s in drop_s):
            r['reasons'] = ['left out by request']
        elif any(s in n for s in keep_s):
            r['reasons'] = []
        r['keep'] = not r['reasons']
    kept = [r for r in rows if r['keep']]; aside = [r for r in rows if not r['keep']]

    # ---- cohesion targets for the whole event
    rbs = [r['rb'] for r in kept if r['rb']] or [(1.0, 1.0)]
    mr, mb = float(np.median([x[0] for x in rbs])), float(np.median([x[1] for x in rbs]))
    tr, tb = 1 + 0.5 * (mr - 1), 1 + 0.5 * (mb - 1)
    if a.look == 'warm':
        tr, tb = tr * 1.02, tb * 0.98
    key_t = float(np.clip(np.median([r['key_lin'] for r in kept] or [0.15]), 0.10, 0.22))
    land = [r['w'] / r['h'] for r in rows if r['w'] >= r['h']]; port = [r['w'] / r['h'] for r in rows if r['w'] < r['h']]

    def dominant(vals, pool):
        if not vals:
            return None
        snap = [min(pool, key=lambda k: abs(ASPECTS[k] - v)) for v in vals]
        return ASPECTS[max(set(snap), key=snap.count)]
    a.target_land, a.label_land = ratio_arg(a.landscape, dominant(land, ['3:2', '4:3', '16:9', '1:1']))
    a.target_port, a.label_port = ratio_arg(a.portrait, dominant(port, ['2:3', '3:4', '4:5', '9:16', '1:1']))
    print(f'event targets: white balance r/g {tr:.3f} b/g {tb:.3f}; brightness {key_t:.3f} linear; '
          f'landscape {a.label_land} portrait {a.label_port}')

    jobs, report = [], []
    for n, r in enumerate(kept + aside, 1):
        geo = plan_geometry(r, a)
        if r['rb']:
            gr = float(np.clip(tr / r['rb'][0], 0.92, 1.08)); gb = float(np.clip(tb / r['rb'][1], 0.92, 1.08))
        else:
            gr = gb = 1.0
        norm = 0.2126 * gr + 0.7152 + 0.0722 * gb; gains = [gr / norm, 1 / norm, gb / norm]
        ev_ = float(np.clip(0.6 * math.log2(key_t / max(r['key_lin'], 1e-4)), -0.35, 0.5))
        if ev_ < 0 and r['faces'] and np.mean([f['key'] for f in r['faces']]) < 0.55:
            ev_ = 0.0                                            # a bright floor or wall is no reason to darken the people
        if abs(ev_) < 0.08:
            ev_ = 0.0
        corr = {'gains': gains, 'ev': ev_, 'look': a.look, 'vib': 0.12 if a.look == 'warm' else 0.10,
                'chroma_nr': bool(r['key_gamma'] < 0.3 or (r.get('iso') or 0) >= 1600)}
        notes = list(geo['note'])
        if ev_:
            notes.append(f'{ev_:+.2f} EV')
        if max(abs(gr - 1), abs(gb - 1)) >= 0.015:
            notes.append('white balance')
        if corr['chroma_nr']:
            notes.append('colour noise')
        if r['keep']:
            num = len([j for j in jobs if j[0]]) + 1; fname = f'{slug}_{num:03d}.jpg'
            dst, web, lab = out / fname, out / 'Web' / fname, f'{num:03d}'
        else:
            fname = Path(r['path']).stem + '.jpg'; dst, web, lab = out / 'Set aside' / fname, out / 'Set aside' / 'Web' / fname, Path(r['path']).name
        jobs.append((r['keep'], (r, geo, corr, dst, web, lab)))
        report.append({'source': str(Path(r['path']).relative_to(ev)), 'output': str(dst.relative_to(out)), 'keep': int(r['keep']),
                       'reasons': '; '.join(r['reasons']), 'flags': '; '.join(r['flags']), 'changes': ', '.join(notes) or 'tone only',
                       'taken': r['taken'], 'size': f'{r["w"]}x{r["h"]}', 'sharpness': r['peak_sharp'], 'faces': len(r['faces']),
                       'eyes_ok': round(r['eyes_ok'], 2), 'burst_group': r['group'], 'tilt_measured': r['tilt'], 'score': round(r['score'], 2)})
    print(f'{len(kept)} kept, {len(aside)} set aside; editing ...')
    with ProcessPoolExecutor(nw) as ex:
        done = list(ex.map(process, [j for _, j in jobs], chunksize=1))
    with open(rev / 'gallery_report.csv', 'w', newline='', encoding='utf-8') as f:
        w = csv.DictWriter(f, list(report[0])); w.writeheader(); w.writerows(report)

    # ---- review sheets
    nk = len(kept); ks = done[:nk]; asd = done[nk:]
    grid([x[2] for x in ks], [x[0] for x in ks], 6, 480, 360, f'{name}: gallery ({nk} photos)').save(rev / 'contact_sheet.jpg', quality=85)
    pairs = [pair(b, af) for _, b, af, _ in ks]; labs = [f'{l}  {report[i]["changes"]}'[:110] for i, (l, _, _, _) in enumerate(ks)]
    for s in range(0, len(pairs), 8):
        grid(pairs[s:s + 8], labs[s:s + 8], 2, 976, 360, f'{name}: original | edited  ({s // 8 + 1})').save(rev / f'before_after_{s // 8 + 1}.jpg', quality=85)
    fc = [(c, l) for l, _, _, cs in ks for c in cs]                # every face in the gallery, for a blink / mid-chew check
    for old in rev.glob('faces_*.jpg'):
        old.unlink()
    for s in range(0, len(fc), 96):
        part = fc[s:s + 96]
        grid([c for c, _ in part], [l for _, l in part], 12, 160, 150, f'{name}: every face (photo number under each): look for closed eyes, mid-chew, '
             f'awkward moments  ({s // 96 + 1})').save(rev / f'faces_{s // 96 + 1}.jpg', quality=85)
    if asd:
        grid([x[2] for x in asd], [f'{x[0][:20]}: {report[nk + i]["reasons"][:34]}' for i, x in enumerate(asd)], 4, 480, 360,
             f'{name}: set aside ({len(asd)}). Rescue any with --keep NAME', [(255, 150, 120)] * len(asd)).save(rev / 'set_aside.jpg', quality=85)
    fl = [(i, x) for i, x in enumerate(ks) if report[i]['flags']]
    if fl:
        grid([x[2] for _, x in fl], [f'{x[0]}: {report[i]["flags"]}'[:50] for i, x in fl], 4, 480, 360,
             f'{name}: check these by eye (detectors are not always right)', [(255, 220, 90)] * len(fl)).save(rev / 'check_these.jpg', quality=85)
    elif (rev / 'check_these.jpg').exists():
        (rev / 'check_these.jpg').unlink()
    print(f'done: {out}\n  {nk} photos in the gallery, {len(asd)} set aside, {len(fl)} flagged to check'
          f'\n  review: {rev / "contact_sheet.jpg"}, before_after_*.jpg, set_aside.jpg, gallery_report.csv')


if __name__ == '__main__':
    main()

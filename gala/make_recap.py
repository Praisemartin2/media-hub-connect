#!/usr/bin/env python3
"""NVAA Holiday Gala recap (16:9, 1080p). Photos are read from PHOTOS and never stored in the repo.

usage: python3 make_recap.py PHOTOS_DIR WORK_DIR MUSIC.mp3|none [music_start_s] [LOGO.png]
"""
import os, subprocess, sys
from PIL import Image, ImageDraw, ImageFilter, ImageFont, ImageOps

PH, WK, MUSIC = sys.argv[1], sys.argv[2], sys.argv[3]
MSTART = float(sys.argv[4]) if len(sys.argv) > 4 else 0.0
LOGO = sys.argv[5] if len(sys.argv) > 5 else None
HERE = os.path.dirname(os.path.abspath(__file__))
F = os.path.join(HERE, '..', 'bday', 'assets', 'fonts')
W, H, FPS, XF = 1920, 1080, 30, 0.6
NAVY, GOLD, IVORY = (10, 24, 52), (203, 166, 86), (246, 241, 229)
os.makedirs(WK, exist_ok=True)
CINZEL, SERIF, SCRIPT, SANS = 'Cinzel.ttf', 'CormorantGaramond-Regular.ttf', 'GreatVibes-Regular.ttf', 'Montserrat.ttf'

def font(name, size):
    f = ImageFont.truetype(os.path.join(F, name), size)
    if name == SANS: f.set_variation_by_axes([600])     # the variable font opens as Thin
    return f
PLANE = '/usr/share/fonts/truetype/dejavu/DejaVuSans.ttf'

def run(cmd):
    r = subprocess.run(cmd, capture_output=True, text=True, stdin=subprocess.DEVNULL)
    if r.returncode: print(' '.join(cmd)[:3000]); print(r.stderr[-3000:]); sys.exit(1)

def tracked(d, xy, text, f, fill, track=0, anchor='l'):
    # caps with letter-spacing; anchor l / m (centre) on x
    widths = [d.textlength(c, font=f) for c in text]; total = sum(widths) + track * (len(text) - 1)
    x = xy[0] - (total / 2 if anchor == 'm' else 0)
    for c, w in zip(text, widths):
        d.text((x, xy[1]), c, font=f, fill=fill); x += w + track
    return total

def photo(name): return ImageOps.exif_transpose(Image.open(os.path.join(PH, name))).convert('RGB')

def backdrop(name, out, wash=0.72):
    # blurred, navy-washed photo behind the title and end cards
    im = ImageOps.fit(photo(name), (W, H)).filter(ImageFilter.GaussianBlur(14))
    im = Image.blend(im, Image.new('RGB', (W, H), NAVY), wash); im.save(out, quality=95)

def rule(d, cx, y, half=170):
    d.line([(cx - half, y), (cx - 14, y)], fill=GOLD, width=2); d.line([(cx + 14, y), (cx + half, y)], fill=GOLD, width=2)
    d.regular_polygon((cx, y, 6), 4, rotation=0, fill=GOLD)

def layer(): return Image.new('RGBA', (W, H), (0, 0, 0, 0))

# ---------- text layers ----------
def title_layers():
    a = layer(); d = ImageDraw.Draw(a)
    d.text((W // 2, 430), 'One Night in Paris', font=font(SCRIPT, 176), fill=GOLD, anchor='mm')
    a.save(f'{WK}/t_a.png')
    b = layer(); d = ImageDraw.Draw(b)
    tracked(d, (W // 2, 232), 'NVAA 2026 HOLIDAY GALA', font(CINZEL, 44), IVORY, 14, 'm')
    rule(d, W // 2, 590)
    tracked(d, (W // 2, 640), 'DECEMBER 3, 2026', font(SANS, 30), IVORY, 9, 'm')
    tracked(d, (W // 2, 692), 'THE WESTIN ALEXANDRIA OLD TOWN', font(SANS, 24), (214, 208, 196), 7, 'm')
    # boarding-pass nod: DMV -> PAR
    f1 = font(CINZEL, 34); y = 800
    wl = d.textlength('DMV', font=f1); wr = d.textlength('PAR', font=f1); gap = 190
    x0 = W // 2 - (wl + gap + wr) / 2
    d.text((x0, y), 'DMV', font=f1, fill=GOLD); d.text((x0 + wl + gap, y), 'PAR', font=f1, fill=GOLD)
    d.line([(x0 + wl + 26, y + 24), (x0 + wl + gap - 26, y + 24)], fill=GOLD, width=2)
    d.text((x0 + wl + gap / 2, y + 22), '✈', font=ImageFont.truetype(PLANE, 40), fill=GOLD, anchor='mm')
    b.save(f'{WK}/t_b.png')

def end_layers():
    a = layer(); d = ImageDraw.Draw(a)
    d.text((W // 2, 400), 'Merci', font=font(SCRIPT, 210), fill=GOLD, anchor='mm')
    a.save(f'{WK}/e_a.png')
    b = layer(); d = ImageDraw.Draw(b)
    rule(d, W // 2, 560)
    tracked(d, (W // 2, 606), 'NVAA HOLIDAY GALA 2026', font(CINZEL, 46), IVORY, 12, 'm')
    d.text((W // 2, 712), 'One Night in Paris  ·  December 3, 2026', font=font(SERIF, 44), fill=(226, 220, 206), anchor='mm')
    if not LOGO: tracked(d, (W // 2, 820), 'TEAM CAPREIT', font(SANS, 26), GOLD, 10, 'm')
    b.save(f'{WK}/e_b.png')

def logo_layers():
    # closing logo card: the logo alone, centred (it is drawn for dark backgrounds)
    lg = Image.open(LOGO).convert('RGBA'); lg = lg.crop(lg.getbbox()); lg.thumbnail((880, 440), Image.LANCZOS)
    a = layer(); a.alpha_composite(lg, (W // 2 - lg.size[0] // 2, H // 2 - lg.size[1] // 2)); a.save(f'{WK}/l_a.png')
    layer().save(f'{WK}/l_b.png')

def caption(text, out):
    im = layer(); d = ImageDraw.Draw(im)
    grad = Image.new('L', (1, 300)); grad.putdata([int(150 * (i / 299) ** 1.6) for i in range(300)])
    im.paste((6, 14, 32, 255), (0, H - 300, W, H), grad.resize((W, 300)))       # soft navy foot for legibility
    d = ImageDraw.Draw(im)
    d.line([(96, H - 128), (96 + 80, H - 128)], fill=GOLD, width=3)
    tracked(d, (96, H - 108), text, font(CINZEL, 46), IVORY, 8)
    im.save(out)

def panel(head, sub, small, out_base, out_text, side_w=960):
    base = Image.new('RGB', (W, H), NAVY); d = ImageDraw.Draw(base)
    d.rectangle([side_w - 3, 0, side_w, H], fill=GOLD); base.save(out_base)
    t = layer(); d = ImageDraw.Draw(t); cx = side_w // 2; y = 400 - 40 * (len(head) - 1)
    for line in head:
        tracked(d, (cx, y), line, font(CINZEL, 70), IVORY, 10, 'm'); y += 102
    rule(d, cx, y + 26, 150)
    d.text((cx, y + 96), sub, font=font(SERIF, 54), fill=GOLD, anchor='mm')
    if small: tracked(d, (cx, y + 172), small, font(SANS, 22), (214, 208, 196), 6, 'm')
    t.save(out_text)

# ---------- shots ----------
GRADE = "eq=contrast=1.05:saturation=1.07:gamma={g},unsharp=5:5:0.5"
def zoom(n, focus=(0.5, 0.5), amp=0.07, pull=False, size=(W, H)):
    z = f"1+{amp}-{amp}*on/{n}" if pull else f"1+{amp}*on/{n}"
    x = f"max(0,min(iw-iw/zoom,iw*{focus[0]}-iw/zoom/2))"; y = f"max(0,min(ih-ih/zoom,ih*{focus[1]}-ih/zoom/2))"
    return f"zoompan=z='{z}':x='{x}':y='{y}':d=1:s={size[0]}x{size[1]}:fps={FPS}"

ENC = ['-c:v', 'libx264', '-preset', 'medium', '-crf', '16', '-bf', '0', '-pix_fmt', 'yuv420p', '-r', str(FPS), '-an']
def fadea(st, d=0.7, out=None, dur=None):
    s = f"format=rgba,fade=t=in:st={st}:d={d}:alpha=1"
    if out is not None: s += f",fade=t=out:st={dur - out:.2f}:d=0.45:alpha=1"
    return s

def shot_photo(i, name, dur, cap=None, focus=(0.5, 0.5), amp=0.07, pull=False, gamma=1.0, crop=None):
    im = photo(name)
    if crop: im = im.crop(crop)
    still = f'{WK}/still_{i:02d}.jpg'; ImageOps.fit(im, (3840, 2160), Image.LANCZOS).save(still, quality=95)
    n = int(dur * FPS); fc = f"[0:v]{zoom(n, focus, amp, pull)},{GRADE.format(g=gamma)},vignette=PI/7[b]"
    cmd = ['ffmpeg', '-y', '-v', 'error', '-loop', '1', '-framerate', str(FPS), '-t', f'{dur}', '-i', still]
    if cap:
        caption(cap, f'{WK}/cap_{i:02d}.png')
        cmd += ['-loop', '1', '-framerate', str(FPS), '-t', f'{dur}', '-i', f'{WK}/cap_{i:02d}.png']
        fc += f";[1:v]{fadea(0.8, 0.6, 0.95, dur)}[c];[b][c]overlay=0:0[v]"
    else: fc += ";[b]null[v]"
    run(cmd + ['-filter_complex', fc, '-map', '[v]', '-t', f'{dur}'] + ENC + [f'{WK}/s{i:02d}.mp4'])

def shot_split(i, name, dur, head, sub, small, crop_y0, gamma=1.0, focus=(0.5, 0.5), x0=0, x1=None):
    side = 960; pw = W - side
    im = photo(name); w, h = im.size; x1 = x1 or w; ch = int((x1 - x0) * H / pw)
    im = im.crop((x0, crop_y0, x1, min(h, crop_y0 + ch))); still = f'{WK}/still_{i:02d}.jpg'
    ImageOps.fit(im, (pw * 2, H * 2), Image.LANCZOS).save(still, quality=95)
    panel(head, sub, small, f'{WK}/pan_{i:02d}.png', f'{WK}/pant_{i:02d}.png', side)
    n = int(dur * FPS)
    fc = (f"[0:v]{zoom(n, focus, 0.08, size=(pw, H))},{GRADE.format(g=gamma)}[p];[1:v][p]overlay={side}:0[b];"
          f"[2:v]{fadea(0.7, 0.7, 0.9, dur)}[t];[b][t]overlay=0:0[v]")
    run(['ffmpeg', '-y', '-v', 'error', '-loop', '1', '-framerate', str(FPS), '-t', f'{dur}', '-i', still,
         '-loop', '1', '-framerate', str(FPS), '-t', f'{dur}', '-i', f'{WK}/pan_{i:02d}.png',
         '-loop', '1', '-framerate', str(FPS), '-t', f'{dur}', '-i', f'{WK}/pant_{i:02d}.png',
         '-filter_complex', fc, '-map', '[v]', '-t', f'{dur}'] + ENC + [f'{WK}/s{i:02d}.mp4'])

def shot_card(i, bg_name, dur, la, lb, fade_out=False, wash=0.72, first=True):
    bg = f'{WK}/bg_{i:02d}.jpg'; backdrop(bg_name, bg, wash); n = int(dur * FPS)
    fc = (f"[0:v]scale=2880:1620,{zoom(n, amp=0.05)}[b];[1:v]{fadea(0.5, 0.9)}[a];[2:v]{fadea(1.4, 0.8)}[c];"
          f"[b][a]overlay=0:0[x];[x][c]overlay=0:0" + (f",fade=t=out:st={dur-1.3:.2f}:d=1.3" if fade_out else (",fade=t=in:st=0:d=0.7" if first else "")) + "[v]")
    run(['ffmpeg', '-y', '-v', 'error', '-loop', '1', '-framerate', str(FPS), '-t', f'{dur}', '-i', bg,
         '-loop', '1', '-framerate', str(FPS), '-t', f'{dur}', '-i', la, '-loop', '1', '-framerate', str(FPS), '-t', f'{dur}', '-i', lb,
         '-filter_complex', fc, '-map', '[v]', '-t', f'{dur}'] + ENC + [f'{WK}/s{i:02d}.mp4'])

P = lambda k: f'{k}-image.jpg'
title_layers(); end_layers()
durs = []
def add(d): durs.append(d); return len(durs) - 1
shot_card(add(4.8), P('979ed0ef'), 4.8, f'{WK}/t_a.png', f'{WK}/t_b.png')
shot_photo(add(4.0), P('979ed0ef'), 4.0, focus=(0.5, 0.45))
shot_photo(add(3.8), P('ee2abe84'), 3.8, focus=(0.5, 0.5), pull=True, crop=(0, 600, 1450, 1416))
shot_photo(add(3.8), P('5dceca6a'), 3.8, focus=(0.5, 0.42), gamma=1.06, crop=(0, 800, 1450, 1616))
shot_photo(add(4.0), P('29f8f53c'), 4.0, focus=(0.5, 0.5), gamma=1.08)
shot_photo(add(3.6), P('1b35e29f'), 3.6, focus=(0.55, 0.5), pull=True, gamma=1.08)
shot_photo(add(4.0), P('1d2b6314'), 4.0, focus=(0.5, 0.48), gamma=1.08)
shot_photo(add(3.8), P('bbdfab40'), 3.8, focus=(0.5, 0.5), pull=True, gamma=1.08)
shot_photo(add(3.8), P('88785633'), 3.8, focus=(0.45, 0.45), gamma=1.03, crop=(0, 900, 1450, 1716))
shot_photo(add(3.6), P('459bd44e'), 3.6, focus=(0.5, 0.5), gamma=1.12, crop=(130, 330, 1900, 1326))
shot_photo(add(5.2), P('16ac6dc9'), 5.2, focus=(0.44, 0.55), amp=0.09, gamma=1.12)
if LOGO:
    logo_layers()
    shot_card(add(4.6), P('16ac6dc9'), 4.6, f'{WK}/e_a.png', f'{WK}/e_b.png', first=False)
    shot_card(add(4.6), P('16ac6dc9'), 4.6, f'{WK}/l_a.png', f'{WK}/l_b.png', fade_out=True, wash=0.9)
else:
    shot_card(add(5.6), P('16ac6dc9'), 5.6, f'{WK}/e_a.png', f'{WK}/e_b.png', fade_out=True)

# ---------- crossfades ----------
cmd = ['ffmpeg', '-y', '-v', 'error']
for i in range(len(durs)): cmd += ['-i', f'{WK}/s{i:02d}.mp4']
fc = ''; prev = '[0:v]'; off = 0.0
for i in range(1, len(durs)):
    off += durs[i - 1] - XF; out = f'[x{i}]'
    fc += f"{prev}[{i}:v]xfade=transition=fade:duration={XF}:offset={off:.3f}{out};"; prev = out
total = sum(durs) - XF * (len(durs) - 1)
run(cmd + ['-filter_complex', fc.rstrip(';'), '-map', prev, '-c:v', 'libx264', '-preset', 'slow', '-crf', '17', '-pix_fmt', 'yuv420p',
           '-r', str(FPS), f'{WK}/picture.mp4'])

# ---------- sound: silent track, or music if a file is given ----------
OUT = f'{WK}/NVAA_Gala_Recap_1080p.mp4'
if MUSIC.lower() == 'none':
    run(['ffmpeg', '-y', '-v', 'error', '-i', f'{WK}/picture.mp4', '-f', 'lavfi', '-t', f'{total:.2f}', '-i', 'anullsrc=r=48000:cl=stereo',
         '-map', '0:v', '-map', '1:a', '-c:v', 'copy', '-c:a', 'aac', '-b:a', '96k', '-shortest', '-movflags', '+faststart', OUT])
else:
    mdur = float(subprocess.run(['ffprobe', '-v', 'error', '-show_entries', 'format=duration', '-of', 'csv=p=0', MUSIC], capture_output=True, text=True).stdout)
    # a track that ends on its own inside the film keeps its ending; a longer one fades out under the end card
    tail = "apad" if mdur - MSTART <= total + 0.5 else f"afade=t=out:st={total - 3.2:.2f}:d=3.2"
    af = (f"[1:a]atrim=start={MSTART}:end={MSTART + total + 0.2:.2f},asetpts=PTS-STARTPTS,afade=t=in:d=0.3,"
          f"loudnorm=I=-15:TP=-1.5:LRA=11,aresample=48000,{tail},atrim=end={total:.2f}[a]")
    run(['ffmpeg', '-y', '-v', 'error', '-i', f'{WK}/picture.mp4', '-i', MUSIC, '-filter_complex', af, '-map', '0:v', '-map', '[a]',
         '-c:v', 'copy', '-c:a', 'aac', '-b:a', '192k', '-shortest', '-movflags', '+faststart', OUT])
print('done', round(total, 2), 's')

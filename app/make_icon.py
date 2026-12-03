"""Draws the HQ app icon (glowing core) at 1024x1024: the cyan core sphere from the projects map with dashed rings,
on a near-black macOS-style rounded square. Usage: python make_icon.py out.png"""
import math
import sys

from PIL import Image, ImageChops, ImageDraw, ImageFilter

S = 2048                      # draw at 2x, downsample at the end
C = S // 2
CY = (63, 242, 255)


def radial(size, stops, center=None, radius=None):
    """RGBA radial gradient; stops = [(t 0..1, (r,g,b,a)), ...]."""
    w, h = size
    cx, cy = center or (w / 2, h / 2)
    R = radius or min(w, h) / 2
    img = Image.new("RGBA", size)
    px = img.load()
    for y in range(h):
        for x in range(w):
            t = min(1.0, math.hypot(x - cx, y - cy) / R)
            for (t0, c0), (t1, c1) in zip(stops, stops[1:]):
                if t <= t1:
                    f = 0 if t1 == t0 else (t - t0) / (t1 - t0)
                    px[x, y] = tuple(round(a + (b - a) * f) for a, b in zip(c0, c1))
                    break
            else:
                px[x, y] = stops[-1][1]
    return img


def rounded_mask():
    m = Image.new("L", (S, S), 0)
    pad, r = 200, 370                       # Apple's template: 824/1024 body, ~185 corner radius
    ImageDraw.Draw(m).rounded_rectangle((pad, pad, S - pad, S - pad), radius=r, fill=255)
    return m


def dashed_ring(draw, r, width, pattern, alpha, phase=0):
    """pattern in degrees, e.g. [40, 20, 10, 20] (sums to a divisor of 360, like the hub's rings)."""
    a, i = phase, 0
    while a < phase + 360:
        seg = pattern[i % len(pattern)]
        if i % 2 == 0:
            draw.arc((C - r, C - r, C + r, C + r), a, a + seg, fill=CY + (alpha,), width=width)
        a += seg; i += 1


# background: deep blue-black with a faint lift in the middle
small = radial((256, 256), [(0, (12, 34, 48, 255)), (.6, (4, 14, 22, 255)), (1, (2, 7, 13, 255))])
bg = small.resize((S, S), Image.BICUBIC)

# rings (on their own layer so they can glow)
rings = Image.new("RGBA", (S, S))
d = ImageDraw.Draw(rings)
dashed_ring(d, 560, 14, [40, 20, 10, 20], 150, phase=-30)
dashed_ring(d, 470, 34, [4, 8], 70)
dashed_ring(d, 400, 10, [30, 10], 190, phase=12)
glow_r = rings.filter(ImageFilter.GaussianBlur(18))

# soft outer glow behind the core
aura = radial((512, 512), [(0, CY + (150,)), (.35, CY + (70,)), (.7, CY + (14,)), (1, CY + (0,))]).resize((1400, 1400), Image.BICUBIC)

# the core sphere: bright centre fading to cyan, soft edge
core = radial((300, 300), [(0, (240, 254, 255, 255)), (.3, CY + (240,)), (.72, CY + (90,)), (1, CY + (0,))]).resize((760, 760), Image.BICUBIC)
spec = radial((100, 100), [(0, (255, 255, 255, 200)), (1, (255, 255, 255, 0))]).resize((150, 150), Image.BICUBIC)

img = bg.copy()
img.alpha_composite(aura, (C - 700, C - 700))
img.alpha_composite(glow_r)
img.alpha_composite(rings)
img.alpha_composite(core, (C - 380, C - 380))
img.alpha_composite(spec, (C - 75, C - 75))

# subtle top-edge highlight on the rounded square
edge = Image.new("RGBA", (S, S))
ImageDraw.Draw(edge).rounded_rectangle((202, 202, S - 202, S - 202), radius=368, outline=CY + (60,), width=6)
img.alpha_composite(edge)

out = Image.new("RGBA", (S, S))
out.paste(img, (0, 0), ImageChops.multiply(rounded_mask(), img.getchannel("A")))
shadow = Image.new("RGBA", (S, S))
ImageDraw.Draw(shadow).rounded_rectangle((200, 230, S - 200, S - 170), radius=370, fill=(0, 0, 0, 120))
shadow = shadow.filter(ImageFilter.GaussianBlur(28))
shadow.alpha_composite(out)
shadow.resize((1024, 1024), Image.LANCZOS).save(sys.argv[1] if len(sys.argv) > 1 else "icon.png")

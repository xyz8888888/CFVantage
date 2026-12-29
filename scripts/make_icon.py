"""Generate the CFVantage 优选工作台 multi-resolution ICO and UI favicon."""
from __future__ import annotations

from pathlib import Path
from PIL import Image, ImageDraw, ImageFilter

ROOT = Path(__file__).resolve().parents[1]
SIZE = 2048  # draw huge, downsample for crisp anti-aliasing
K = SIZE / 1024.0


def sc(v: float) -> int:
    return int(round(v * K))


def lerp(a, b, t):
    return tuple(int(round(a[i] + (b[i] - a[i]) * t)) for i in range(3))


def rounded_mask(size: int, radius: int) -> Image.Image:
    mask = Image.new("L", (size, size), 0)
    ImageDraw.Draw(mask).rounded_rectangle((0, 0, size - 1, size - 1), radius=radius, fill=255)
    return mask


def diag_gradient(size: int, c1, c2, c3):
    """Smooth diagonal gradient computed at 512px then upscaled (avoids banding)."""
    small = 512
    g = Image.new("RGB", (small, small))
    px = g.load()
    for y in range(small):
        ty = y / (small - 1)
        for x in range(small):
            tx = x / (small - 1)
            t = min(1.0, max(0.0, tx * 0.55 + ty * 0.80))
            base = lerp(c1, c2, t / 0.62) if t < 0.62 else lerp(c2, c3, (t - 0.62) / 0.38)
            px[x, y] = base
    return g.resize((size, size), Image.BICUBIC)


def build_icon() -> Image.Image:
    mask = rounded_mask(SIZE, sc(224))
    bg = Image.new("RGBA", (SIZE, SIZE), (0, 0, 0, 0))
    bg.paste(diag_gradient(SIZE, (9, 15, 28), (15, 36, 64), (9, 25, 47)), (0, 0), mask)

    # Soft radial glow behind the globe
    glow = Image.new("RGBA", (SIZE, SIZE), (0, 0, 0, 0))
    ImageDraw.Draw(glow).ellipse((sc(150), sc(120), sc(860), sc(840)), fill=(56, 189, 248, 85))
    glow = glow.filter(ImageFilter.GaussianBlur(sc(150)))
    glow.putalpha(Image.composite(glow.getchannel("A"), Image.new("L", (SIZE, SIZE), 0), mask))
    bg = Image.alpha_composite(bg, glow)

    cx, cy, R = sc(492), sc(518), sc(288)
    ring_w = sc(34)
    inner_r = R - ring_w

    art = Image.new("RGBA", (SIZE, SIZE), (0, 0, 0, 0))

    # Ring outer glow
    ring_glow = Image.new("RGBA", (SIZE, SIZE), (0, 0, 0, 0))
    ImageDraw.Draw(ring_glow).ellipse((cx - R, cy - R, cx + R, cy + R),
                                      outline=(56, 189, 248, 190), width=ring_w + sc(20))
    ring_glow = ring_glow.filter(ImageFilter.GaussianBlur(sc(24)))
    art = Image.alpha_composite(art, ring_glow)

    # Globe interior gradient (clipped)
    inner = Image.new("RGBA", (SIZE, SIZE), (0, 0, 0, 0))
    igrad = diag_gradient(SIZE, (18, 58, 118), (24, 105, 184), (11, 44, 92))
    inner.paste(igrad, (0, 0))
    inner_mask = Image.new("L", (SIZE, SIZE), 0)
    ImageDraw.Draw(inner_mask).ellipse((cx - inner_r, cy - inner_r, cx + inner_r, cy + inner_r), fill=255)
    inner.putalpha(inner_mask.point(lambda v: int(v * 0.88)))
    art = Image.alpha_composite(art, inner)

    # Latitude / longitude grid clipped to inner circle
    grid = Image.new("RGBA", (SIZE, SIZE), (0, 0, 0, 0))
    gd = ImageDraw.Draw(grid)
    lc = (147, 197, 253, 130)
    lw = max(4, sc(9))
    for frac in (-0.55, -0.25, 0.25, 0.55):
        y = cy + int(inner_r * frac)
        half = int((inner_r ** 2 - (inner_r * frac) ** 2) ** 0.5)
        gd.line((cx - half, y, cx + half, y), fill=lc, width=lw)
    for frac in (0.36, 0.70):
        w = int(inner_r * frac)
        gd.ellipse((cx - w, cy - inner_r, cx + w, cy + inner_r), outline=lc, width=lw)
    gd.line((cx, cy - inner_r, cx, cy + inner_r), fill=lc, width=lw)
    grid.putalpha(Image.composite(grid.getchannel("A"), Image.new("L", (SIZE, SIZE), 0), inner_mask))
    art = Image.alpha_composite(art, grid)

    # Outer ring
    d = ImageDraw.Draw(art)
    d.ellipse((cx - R, cy - R, cx + R, cy + R), outline=(96, 185, 250, 255), width=ring_w)
    # subtle top-left highlight on ring
    hl = Image.new("RGBA", (SIZE, SIZE), (0, 0, 0, 0))
    hd = ImageDraw.Draw(hl)
    hd.arc((cx - R + ring_w // 2, cy - R + ring_w // 2, cx + R - ring_w // 2, cy + R - ring_w // 2),
           205, 305, fill=(240, 249, 255, 235), width=max(4, ring_w // 3))
    art = Image.alpha_composite(art, hl)

    # Bold lightning bolt centered in the globe
    bolt = [
        (sc(608), sc(268)),
        (sc(432), sc(548)),
        (sc(558), sc(548)),
        (sc(470), sc(778)),
        (sc(692), sc(452)),
        (sc(570), sc(452)),
        (sc(654), sc(268)),
    ]
    # soft dark drop shadow under bolt
    shadow = Image.new("RGBA", (SIZE, SIZE), (0, 0, 0, 0))
    ImageDraw.Draw(shadow).polygon([(x + sc(10), y + sc(16)) for x, y in bolt], fill=(3, 10, 22, 150))
    shadow = shadow.filter(ImageFilter.GaussianBlur(sc(18)))
    art = Image.alpha_composite(art, shadow)
    # cyan glow
    bglow = Image.new("RGBA", (SIZE, SIZE), (0, 0, 0, 0))
    ImageDraw.Draw(bglow).polygon(bolt, fill=(125, 211, 252, 120))
    bglow = bglow.filter(ImageFilter.GaussianBlur(sc(28)))
    art = Image.alpha_composite(art, bglow)
    # bolt body: vertical white -> ice blue gradient masked by polygon
    bolt_layer = Image.new("RGBA", (SIZE, SIZE), (0, 0, 0, 0))
    bgrad = Image.new("RGBA", (SIZE, SIZE), (255, 255, 255, 255))
    bp = bgrad.load()
    y0, y1 = sc(260), sc(785)
    for y in range(y0, y1 + 1):
        t = (y - y0) / max(1, y1 - y0)
        col = lerp((255, 255, 255), (186, 230, 253), t)
        for x in range(sc(400), sc(720)):
            bp[x, y] = col + (255,)
    bmask = Image.new("L", (SIZE, SIZE), 0)
    ImageDraw.Draw(bmask).polygon(bolt, fill=255)
    bolt_layer.paste(bgrad, (0, 0), bmask)
    art = Image.alpha_composite(art, bolt_layer)

    bg = Image.alpha_composite(bg, art)

    # Thin crisp rim
    rim = Image.new("RGBA", (SIZE, SIZE), (0, 0, 0, 0))
    ImageDraw.Draw(rim).rounded_rectangle((sc(14), sc(14), SIZE - sc(14), SIZE - sc(14)),
                                          radius=sc(212), outline=(125, 180, 250, 190), width=sc(16))
    bg = Image.alpha_composite(bg, rim)

    out = Image.new("RGBA", (SIZE, SIZE), (0, 0, 0, 0))
    out.paste(bg, (0, 0), mask)
    return out


def main():
    icon = build_icon()
    master = icon.resize((1024, 1024), Image.LANCZOS)
    assets = ROOT / "assets"
    assets.mkdir(exist_ok=True)
    master.save(assets / "icon.png")
    png256 = icon.resize((256, 256), Image.LANCZOS)
    png256.save(ROOT / "ui" / "icon.png")
    sizes = [16, 24, 32, 48, 64, 128, 256]
    png256.save(assets / "icon.ico", format="ICO", sizes=[(s, s) for s in sizes])

    # preview sheet of small sizes scaled up (for visual QA)
    sheet = Image.new("RGBA", (620, 180), (11, 17, 27, 255))
    x = 20
    for s in (16, 24, 32, 48, 64, 128):
        small = icon.resize((s, s), Image.LANCZOS)
        big = small.resize((s * 2, s * 2), Image.NEAREST) if s <= 32 else small
        sheet.paste(big, (x, (180 - big.height) // 2), big)
        x += big.width + 20
    preview = ROOT / "assets" / "_preview.png"
    sheet.save(preview)
    print("WROTE", assets / "icon.ico", assets / "icon.png", ROOT / "ui" / "icon.png", preview)


if __name__ == "__main__":
    main()

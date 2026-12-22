"""Marks drawn on a card's pictures before they're uploaded: an outline round what changed, and a play mark on a
video's first frame. The approver reads cards on a phone, where a small change in a full screenshot is easy to miss
("I'm having to look really hard to even see what you're talking about")."""
import tempfile
from pathlib import Path

from PIL import Image, ImageChops, ImageDraw, ImageFilter, ImageFont, ImageOps, ImageStat

YELLOW = (255, 214, 10)

MIN_PORTRAIT_W, MIN_PORTRAIT_H = 750, 1200
MIN_LANDSCAPE_W, MIN_LANDSCAPE_H = 1440, 720
MIN_CREATIVE_SQUARE_SIDE = 1000
MIN_CREATIVE_LANDSCAPE_W, MIN_CREATIVE_LANDSCAPE_H = 1200, 600
MIN_CROP_SIDE = 64
MAX_ASPECT_RATIO = 2.1
MAX_DEAD_MARGIN_RATIO = 0.45
PADDED_FLOOR_DEAD_MARGIN_RATIO = 0.15
DEAD_MARGIN_TOLERANCE = 12
UPSCALE_MIN_EDGE_MEAN = 0.8
UPSCALE_MAX_RT_RATIO = 0.78


def _min_floor_for(w, h, *, is_creative=False):
    """Return (kind, min_w, min_h) for an image's orientation; native ad creative floors apply only when is_creative=True."""
    if is_creative:
        if h > w and (w / float(h)) < 0.9:
            return "portrait", MIN_PORTRAIT_W, MIN_PORTRAIT_H
        if h > 0 and 0.9 <= (w / float(h)) <= 1.1:
            return "square creative", MIN_CREATIVE_SQUARE_SIDE, MIN_CREATIVE_SQUARE_SIDE
        return "landscape creative", MIN_CREATIVE_LANDSCAPE_W, MIN_CREATIVE_LANDSCAPE_H
    if h > w:
        return "portrait", MIN_PORTRAIT_W, MIN_PORTRAIT_H
    return "landscape", MIN_LANDSCAPE_W, MIN_LANDSCAPE_H


def _content_box_and_dead_margin(rgb):
    """Return (dead_ratio, content_w, content_h, padded_sides) outside the tight non-background bounding box."""
    w, h = rgb.size
    if w <= 0 or h <= 0:
        return 0.0, w, h, 0
    corners = [rgb.getpixel((0, 0)), rgb.getpixel((w - 1, 0)), rgb.getpixel((0, h - 1)), rgb.getpixel((w - 1, h - 1))]
    # Only run dead-margin check when at least 3 of 4 corners share the same uniform backdrop color.
    bg = max(corners, key=lambda c: sum(max(abs(c[i] - o[i]) for i in range(3)) <= DEAD_MARGIN_TOLERANCE for o in corners))
    if sum(max(abs(bg[i] - o[i]) for i in range(3)) <= DEAD_MARGIN_TOLERANCE for o in corners) < 3:
        return 0.0, w, h, 0
    backdrop = Image.new("RGB", (w, h), bg)
    diff = ImageChops.difference(rgb, backdrop).convert("L")
    mask = diff.point(lambda v: 255 if v > DEAD_MARGIN_TOLERANCE else 0)
    bbox = mask.getbbox()
    if bbox is None:
        return 0.0, w, h, 0  # Solid-color image: no padded inner subject.
    bx0, by0, bx1, by1 = bbox
    content_w = max(0, bx1 - bx0)
    content_h = max(0, by1 - by0)
    padded_sides = int(bx0 > 0) + int(by0 > 0) + int(bx1 < w) + int(by1 < h)
    dead_ratio = 1.0 - ((content_w * content_h) / float(w * h))
    return dead_ratio, content_w, content_h, padded_sides


def _upscale_reason(img):
    """Detect Pillow/sips/CSS bitmap upscaling (both smooth LANCZOS/BICUBIC/BILINEAR and 2x NEAREST pixel doubling)."""
    g = img.convert("L")
    w, h = g.size
    if w < 128 or h < 128:
        return None
    if w > 1600 or h > 1600:
        cx, cy = w // 2, h // 2
        cw, ch = min(w, 1600), min(h, 1600)
        g = g.crop((cx - cw // 2, cy - ch // 2, cx + cw // 2, cy + ch // 2))
        w, h = g.size

    # 1. Smooth upscaling detector: a 2x-upscaled image has almost no energy above half-Nyquist.
    b3 = g.filter(ImageFilter.BoxBlur(1))
    edge_mean = ImageStat.Stat(ImageChops.difference(g, b3)).mean[0]
    if edge_mean >= UPSCALE_MIN_EDGE_MEAN:
        half = g.resize((max(1, w // 2), max(1, h // 2)), Image.Resampling.LANCZOS)
        rt = half.resize((w, h), Image.Resampling.LANCZOS)
        rt_mean = ImageStat.Stat(ImageChops.difference(g, rt)).mean[0]
        if (rt_mean / edge_mean) < UPSCALE_MAX_RT_RATIO:
            return (
                f"looks upscaled/blurry (high-frequency detail ratio {rt_mean / edge_mean:.2f} < {UPSCALE_MAX_RT_RATIO}); "
                "re-capture natively at 2x-3x DPR or re-export vector instead of upscaling a small bitmap"
            )

    # 2. Nearest-neighbor 2x pixel-doubling detector on a 256x256 center sample.
    sw, sh = min(w, 256) & ~1, min(h, 256) & ~1
    if sw >= 64 and sh >= 64:
        sx, sy = ((w - sw) // 2) & ~1, ((h - sh) // 2) & ~1
        sample = g.crop((sx, sy, sx + sw, sy + sh))
        px = sample.tobytes()
        even_x = odd_x = even_y = odd_y = 0
        nx = ny = 0
        for y in range(0, sh - 2, 2):
            row0 = y * sw
            row1 = (y + 1) * sw
            row2 = (y + 2) * sw
            for x in range(0, sw - 2, 2):
                even_x += abs(px[row0 + x] - px[row0 + x + 1])
                odd_x += abs(px[row0 + x + 1] - px[row0 + x + 2])
                even_y += abs(px[row0 + x] - px[row1 + x])
                odd_y += abs(px[row1 + x] - px[row2 + x])
                nx += 1
                ny += 1
        if nx > 0 and ny > 0:
            ex, ox = even_x / nx, odd_x / nx
            ey, oy = even_y / ny, odd_y / ny
            if ox > 2.5 and oy > 2.5 and ex < 0.5 and ey < 0.5:
                return (
                    "looks nearest-neighbor pixel-doubled (2x2 identical blocks); "
                    "re-capture natively at 2x-3x DPR instead of upscaling a small bitmap"
                )
    return None


def check_image_quality(path, where, *, allow_small_crop=False, allow_wide_chart=False, is_creative=False):
    """Validate native resolution, anti-cramming/dead-margin, and anti-upscaling sharpness on a card image."""
    errs = []
    try:
        with Image.open(Path(path).expanduser()) as raw:
            img = ImageOps.exif_transpose(raw)
            w, h = img.size
            rgb = img.convert("RGB")
    except (OSError, ValueError, SyntaxError, Image.DecompressionBombError):
        return [f"{where}: picture file at {path} could not be read as an image"]

    dead = 0.0
    content_w, content_h, padded_sides = w, h, 0
    if not allow_small_crop:
        dead, content_w, content_h, padded_sides = _content_box_and_dead_margin(rgb)

    if allow_small_crop:
        if w < MIN_CROP_SIDE or h < MIN_CROP_SIDE:
            errs.append(f"{where}: small-widget crop is {w}x{h}px (must be at least {MIN_CROP_SIDE}x{MIN_CROP_SIDE}px)")
    else:
        kind, min_w, min_h = _min_floor_for(w, h, is_creative=is_creative)
        if w < min_w or h < min_h:
            errs.append(
                f"{where}: {kind} image is {w}x{h}px — minimum is {min_w}x{min_h}px "
                "(re-capture natively at 2x-3x DPR or export at full creative size; "
                "set small_crop: true only for a labeled element crop beside full-screen context)"
            )
        elif dead >= PADDED_FLOOR_DEAD_MARGIN_RATIO and padded_sides >= 2:
            c_kind, c_min_w, c_min_h = _min_floor_for(content_w, content_h, is_creative=is_creative)
            if content_w < c_min_w or content_h < c_min_h:
                errs.append(
                    f"{where}: padded canvas {w}x{h}px hides undersized {c_kind} subject {content_w}x{content_h}px "
                    f"({dead * 100:.0f}% solid outer margin) — never pad margins to clear the {c_min_w}x{c_min_h}px "
                    "resolution floor; re-capture natively at 2x-3x DPR or re-export from source"
                )

    if not allow_wide_chart and not allow_small_crop and h > 0 and (w / h) > MAX_ASPECT_RATIO:
        errs.append(
            f"{where}: aspect ratio is {w / h:.2f}:1 ({w}x{h}px, limit {MAX_ASPECT_RATIO}:1) — "
            "upload one screen per file instead of cramming multiple phones into one wide collage "
            "(Pod Base's lightbox supports 2-up compare; set wide_chart: true only for a genuine single-unit wide chart/landscape frame)"
        )

    if not allow_wide_chart and not allow_small_crop and dead > MAX_DEAD_MARGIN_RATIO:
        errs.append(
            f"{where}: {dead * 100:.0f}% dead outer margin around the subject (limit {int(MAX_DEAD_MARGIN_RATIO * 100)}%) — "
            "crop tightly to the actual screen/subject without dark slide padding"
        )

    if not allow_small_crop:
        if reason := _upscale_reason(rgb):
            errs.append(f"{where}: {reason}")

    return errs


def _save(img, src):
    out = Path(tempfile.mkdtemp(prefix="approvals-")) / Path(src).name
    if out.suffix.lower() in (".jpg", ".jpeg"):
        img.convert("RGB").save(out, quality=90)
    else:
        img.save(out)
    return out


def outlined(path, box):
    """A copy of the picture with a yellow rounded outline round box = [x, y, width, height], in its own pixels."""
    img = Image.open(path)
    x, y, w, h = (float(v) for v in box)
    width = max(4, round(min(img.size) / 120))
    pad = width
    ImageDraw.Draw(img).rounded_rectangle([x - pad, y - pad, x + w + pad, y + h + pad],
                                          radius=max(8, width * 3), outline=YELLOW, width=width)
    return _save(img, path)


def with_play_mark(path):
    """A copy of a video's first frame with a white play button in the middle, so it reads as a video to tap."""
    img = Image.open(path).convert("RGBA")
    layer = Image.new("RGBA", img.size, (0, 0, 0, 0))
    d = ImageDraw.Draw(layer)
    r = min(img.size) // 9
    cx, cy = img.size[0] // 2, img.size[1] // 2
    d.ellipse([cx - r, cy - r, cx + r, cy + r], fill=(0, 0, 0, 120), outline=(255, 255, 255, 235), width=max(3, r // 12))
    t = r * 0.5
    d.polygon([(cx - t * 0.6, cy - t), (cx - t * 0.6, cy + t), (cx + t, cy)], fill=(255, 255, 255, 235))
    return _save(Image.alpha_composite(img, layer), path)


def card_frame(path, mark=None, size=(1200, 900)):
    """A copy sized to a carousel card's landscape frame, which Slack fills by cropping. With a mark, the frame zooms
    onto what changed, outlined; without one, the whole picture is letterboxed so nothing is cut off."""
    img = Image.open(path).convert("RGB")
    if mark:
        img = Image.open(outlined(path, mark)).convert("RGB")
        x, y, w, h = (float(v) for v in mark)
        cx, cy = x + w / 2, y + h / 2
        fw = max(w * 1.5, h * 1.5 * 4 / 3, img.width * 0.5)
        fh = fw * 3 / 4
        if fh > img.height:
            fh = img.height
            fw = min(img.width, fh * 4 / 3)
        left = min(max(0, cx - fw / 2), img.width - fw)
        top = min(max(0, cy - fh / 2), img.height - fh)
        img = img.crop((round(left), round(top), round(left + fw), round(top + fh)))
    frame = Image.new("RGB", size, (236, 237, 240))
    pad = 24
    scale = min((size[0] - 2 * pad) / img.width, (size[1] - 2 * pad) / img.height)
    img = img.resize((max(1, round(img.width * scale)), max(1, round(img.height * scale))), Image.LANCZOS)
    frame.paste(img, ((size[0] - img.width) // 2, (size[1] - img.height) // 2))
    out = Path(tempfile.mkdtemp(prefix="approvals-")) / (Path(path).stem + "-card.jpg")
    frame.save(out, quality=90)
    return out


def gallery_comparison(entries, destination):
    """Lay out the author's before/after pairs in order. Crop around a marked change when supplied."""
    width, gap, pad = 1280, 16, 16
    tile_width = (width - 2 * pad - gap) // 2
    font = ImageFont.load_default(size=42)
    tiles = []
    for path, label, mark in entries:
        with Image.open(path) as raw:
            img = ImageOps.exif_transpose(raw).convert("RGB")
        if mark:
            x, y, w, h = mark
            margin = max(12, round(min(w, h) * .15))
            box = (max(0, x - margin), max(0, y - margin),
                   min(img.width, x + w + margin), min(img.height, y + h + margin))
            if box[0] < box[2] and box[1] < box[3]:
                img = img.crop(box)
        img = ImageOps.contain(img, (tile_width, tile_width * 2), Image.Resampling.LANCZOS)
        prefix, separator, _ = label.partition(":")
        if separator and prefix.casefold() in ("before", "today", "after", "with the change"):
            label = prefix
        lines = [""]
        for word in label.split():
            line = f"{lines[-1]} {word}".strip()
            if lines[-1] and font.getlength(line) > tile_width:
                lines.append(word)
            else:
                lines[-1] = line
        tiles.append((img, lines))

    rows = [tiles[i:i + 2] for i in range(0, len(tiles), 2)]
    line_height = 50
    row_sizes = [(max(len(lines) for _, lines in row) * line_height,
                  max(img.height for img, _ in row)) for row in rows]
    canvas = Image.new("RGB", (width, 2 * pad + sum(a + b + gap for a, b in row_sizes) - gap), "white")
    draw = ImageDraw.Draw(canvas)
    top = pad
    for row, (label_height, image_height) in zip(rows, row_sizes):
        for col, (img, lines) in enumerate(row):
            left = pad + col * (tile_width + gap)
            for i, line in enumerate(lines):
                draw.text((left, top + i * line_height), line, font=font, fill="#222222")
            canvas.paste(img, (left + (tile_width - img.width) // 2, top + label_height))
        top += label_height + image_height + gap
    canvas.save(destination, quality=90)

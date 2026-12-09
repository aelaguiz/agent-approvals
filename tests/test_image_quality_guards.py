"""Tests for ST-17280 Pillar B image quality guards (min-res, anti-cramming, dead-margin, anti-upscaling, journey SCREEN=780)."""
from pathlib import Path

from PIL import Image, ImageDraw

from approvals import cards, journey, pictures


def _draw_crisp_ui(size, bg=(18, 22, 32)):
    """Render a sharp native-resolution UI-like frame with crisp 1px borders and high-contrast gridlines."""
    img = Image.new("RGB", size, bg)
    d = ImageDraw.Draw(img)
    w, h = size
    # Crisp 1px outer frame & inner cards spanning >70% of the canvas
    d.rectangle([20, 20, w - 21, h - 21], outline=(220, 230, 245), width=2)
    step_y = max(36, h // 12)
    for y in range(60, h - 60, step_y):
        d.rectangle([48, y, w - 49, min(h - 40, y + step_y - 12)], fill=(34, 42, 58), outline=(140, 165, 205), width=1)
        # Crisp 1px text-like bars inside each card
        for x in range(68, w - 80, 14):
            d.line([(x, y + 10), (x, min(h - 45, y + 24))], fill=(235, 240, 250), width=1)
    return img


def test_native_portrait_and_landscape_defaults_and_creative_creatives(tmp_path):
    # Amir's approved AP-6126 / RQ-1893 R1 defaults: >=750x1200 portrait, >=1440x720 landscape.
    for name, size in [
        ("phone_iphone_se.png", (750, 1334)),
        ("desktop.png", (1440, 900)),
    ]:
        p = tmp_path / name
        _draw_crisp_ui(size).save(p)
        assert pictures.check_image_quality(p, name) == [], (name, size)

    # Native ad creatives pass when marked is_creative=True (creative/meta_action cards or per-picture creative: true),
    # without relaxing the 1440x720 default floor for 1x desktop screenshots.
    for name, size in [
        ("feed_ad_square.png", (1080, 1080)),
        ("link_ad_landscape.png", (1200, 628)),
        ("youtube_thumb.png", (1280, 720)),
    ]:
        p = tmp_path / name
        _draw_crisp_ui(size).save(p)
        assert pictures.check_image_quality(p, name, is_creative=True) == [], (name, size)


def test_min_resolution_enforces_approved_defaults_and_rejects_1x_desktop(tmp_path):
    small_phone = tmp_path / "small_phone.png"
    _draw_crisp_ui((390, 844)).save(small_phone)
    errs = pictures.check_image_quality(small_phone, "option 1")
    assert any("750x1200" in e for e in errs), errs

    # 1x desktop screenshots must still fail the default 1440x720 floor (C-67).
    for size in [(1440, 700), (1280, 800), (1366, 768), (1000, 600)]:
        p = tmp_path / f"desktop_{size[0]}x{size[1]}.png"
        _draw_crisp_ui(size).save(p)
        errs = pictures.check_image_quality(p, "image")
        assert any("1440x720" in e for e in errs), (size, errs)

    # Tiny creatives still fail even with is_creative=True.
    small_square = tmp_path / "small_square.png"
    _draw_crisp_ui((800, 800)).save(small_square)
    errs = pictures.check_image_quality(small_square, "image", is_creative=True)
    assert any("1000x1000" in e for e in errs), errs

    small_link = tmp_path / "small_link.png"
    _draw_crisp_ui((1000, 600)).save(small_link)
    errs = pictures.check_image_quality(small_link, "image", is_creative=True)
    assert any("1200x600" in e for e in errs), errs


def test_padding_small_screen_to_clear_floor_is_rejected(tmp_path):
    # Exact Protocol B outside-read case: 600x1000 phone screen centred on a black 750x1200 canvas (33% dead margin).
    centered = tmp_path / "padded_centered.png"
    canvas = Image.new("RGB", (750, 1200), (0, 0, 0))
    canvas.paste(_draw_crisp_ui((600, 1000)), (75, 100))
    canvas.save(centered)
    errs = pictures.check_image_quality(centered, "option 1")
    assert any("padded canvas" in e and "750x1200" in e for e in errs), errs

    # wide_chart=True must NOT bypass the padded-canvas floor check.
    errs_wc = pictures.check_image_quality(centered, "option 1", allow_wide_chart=True)
    assert any("padded canvas" in e for e in errs_wc), errs_wc

    # Also reject corner-aligned padding on 2 sides.
    corner = tmp_path / "padded_corner.png"
    canvas2 = Image.new("RGB", (750, 1200), (0, 0, 0))
    canvas2.paste(_draw_crisp_ui((600, 1000)), (0, 0))
    canvas2.save(corner)
    errs2 = pictures.check_image_quality(corner, "option 2")
    assert any("padded canvas" in e for e in errs2), errs2


def test_small_crop_exemption_passes_without_false_block(tmp_path):
    crop = tmp_path / "badge_crop.png"
    _draw_crisp_ui((280, 140)).save(crop)
    assert pictures.check_image_quality(crop, "gallery item 2", allow_small_crop=True) == []


def test_anti_cramming_aspect_ratio_and_wide_chart_exemption(tmp_path):
    # Repro of AP-6116?see=options-1: 2000x862 (2.32:1) multi-phone collage
    collage = tmp_path / "three_phones.png"
    _draw_crisp_ui((2000, 862)).save(collage)
    errs = pictures.check_image_quality(collage, "options: option 1")
    assert any("2.32:1" in e and "2.1:1" in e for e in errs), errs

    # Genuine single-unit wide chart passes cleanly with wide_chart=True
    assert pictures.check_image_quality(collage, "image", allow_wide_chart=True) == []


def test_dead_margin_rejects_excessive_dark_padding(tmp_path):
    padded = tmp_path / "padded_slide.png"
    img = Image.new("RGB", (1600, 1000), (14, 17, 24))
    inner = _draw_crisp_ui((600, 500))
    img.paste(inner, (500, 250))  # inner covers only 300k / 1.6M = 18.75% (81% dead margin)
    img.save(padded)
    errs = pictures.check_image_quality(padded, "image")
    assert any("dead outer margin" in e for e in errs), errs


def test_anti_upscaling_catches_lanczos_bicubic_bilinear_and_nearest(tmp_path):
    small = _draw_crisp_ui((375, 667))
    for name, resample in [
        ("lanczos", Image.Resampling.LANCZOS),
        ("bicubic", Image.Resampling.BICUBIC),
        ("bilinear", Image.Resampling.BILINEAR),
        ("nearest", Image.Resampling.NEAREST),
    ]:
        up = tmp_path / f"up_{name}.png"
        small.resize((750, 1334), resample).save(up)
        errs = pictures.check_image_quality(up, f"option ({name})")
        assert any("upscaled" in e or "pixel-doubled" in e for e in errs), (name, errs)


def test_journey_screen_bumped_to_780():
    assert journey.SCREEN == 780


def test_cards_validate_wires_exemptions(tmp_path):
    crop = tmp_path / "crop.png"
    _draw_crisp_ui((300, 160)).save(crop)
    base = {
        "type": "design",
        "title": "Test card",
        "summary": "Summary line",
        "asks": "Approve?",
        "stands": {"whole": "nothing larger", "his_latest": "none", "state": "not-on-his-mind"},
        "gallery": [{"image": str(crop), "label": "Widget crop beside full screen", "small_crop": True}],
    }
    errs = cards.validate(base)
    assert not any("gallery item 1" in e for e in errs), errs

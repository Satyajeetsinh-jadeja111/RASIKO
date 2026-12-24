import io

import pytest
from django.core.exceptions import ValidationError
from django.core.files.uploadedfile import SimpleUploadedFile
from PIL import Image

from apps.core.images import reencode, validate_image


def image_upload(*, fmt="PNG", size=(8, 8), exif=None):
    output = io.BytesIO()
    Image.new("RGB", size, "#3a7").save(output, format=fmt, exif=exif or b"")
    return SimpleUploadedFile("photo.png", output.getvalue(), content_type="image/png")


def test_upload_content_is_decoded_and_reencoded_without_client_metadata():
    exif = Image.Exif()
    exif[315] = "Synthetic uploader name"
    upload = image_upload(fmt="JPEG", exif=exif)

    processed = reencode(upload, max_side=4)
    with Image.open(processed) as result:
        assert result.format == "WEBP"
        assert result.size == (4, 4)
        assert not result.getexif().get(315)


def test_upload_rejects_spoofed_and_unsupported_formats():
    for payload in (b"<html>not an image</html>", b"<svg xmlns='http://www.w3.org/2000/svg'/>"):
        upload = SimpleUploadedFile("photo.png", payload, content_type="image/png")
        with pytest.raises(ValidationError):
            validate_image(upload)


def test_upload_rejects_over_limit_before_decode(settings):
    settings.MAX_IMAGE_UPLOAD_BYTES = 16
    upload = SimpleUploadedFile("large.png", b"x" * 17, content_type="image/png")
    with pytest.raises(ValidationError, match="too large"):
        validate_image(upload)


def test_upload_rejects_excessive_dimensions(monkeypatch):
    monkeypatch.setattr("apps.core.images.MAX_PIXELS", 16)
    with pytest.raises(ValidationError, match="dimensions"):
        validate_image(image_upload(size=(5, 5)))


def test_truncated_image_is_a_validation_error():
    valid = image_upload().read()
    truncated = SimpleUploadedFile("broken.png", valid[:-12], content_type="image/png")
    with pytest.raises(ValidationError):
        reencode(truncated)


def test_non_allowed_decoder_is_never_selected(monkeypatch):
    tiff=image_upload(fmt="TIFF")
    from apps.core import images
    real_open=Image.open
    seen=[]
    def restricted_open(*args,**kwargs):
        seen.append(kwargs.get("formats"))
        return real_open(*args,**kwargs)
    monkeypatch.setattr(images.Image,"open",restricted_open)
    with pytest.raises(ValidationError):
        validate_image(tiff)
    assert seen==[sorted(images.ALLOWED_FORMATS)]
    assert "TIFF" not in seen[0]

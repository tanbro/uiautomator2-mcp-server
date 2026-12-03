import sys
from base64 import b64encode
from contextlib import closing
from io import BytesIO
from pathlib import Path
from typing import Any

if sys.version_info >= (3, 13):  # pragma: no cover
    from typing import TypeIs
else:  # pragma: no cover
    from typing_extensions import TypeIs

from PIL.Image import Image

__all__ = ("encode_image", "is_pil_image", "raise_if_not_pil_image", "save_image")


def is_pil_image(val: Any) -> TypeIs[Image]:
    return isinstance(val, Image)


def raise_if_not_pil_image(val: Any) -> Image:
    if not isinstance(val, Image):
        raise TypeError(f"{val!r} is not PIL Image object")
    return val


def encode_image(im: Image, format: str) -> tuple[str, int, int]:
    """Encode a PIL image as a base64 data URL, returning (data_url, height, width)."""
    with closing(im):
        with BytesIO() as fp:
            im.save(fp, format)
            im_data = fp.getvalue()
        return (
            f"data:image/{format};base64," + b64encode(im_data).decode(),
            im.height,
            im.width,
        )


def save_image(im: Image, file: str) -> str:
    """Save a PIL image to file, creating parent directories. Returns the absolute path."""
    file_path = Path(file)
    file_path.parent.mkdir(parents=True, exist_ok=True)
    with closing(im):
        im.save(file_path)
    return file_path.resolve().as_posix()

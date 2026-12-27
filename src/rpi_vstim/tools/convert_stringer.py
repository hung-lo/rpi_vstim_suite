"""Convert the published Stringer images (images_natimg2800_all.mat) to PNG files.

Each source image spans three screens. By default only the center third is kept, which
gives the files in assets/natural_images/stringer_natimg2800_center_crop.
"""

from __future__ import annotations

import argparse
import hashlib
import sys
from pathlib import Path
from typing import Any

CROPS = ("left", "center", "right", "none")


def convert(images: Any, output: Path, *, crop: str = "center") -> int:
    """Write an array of height x width x count as grayscale PNG files with a manifest."""
    import numpy as np
    from PIL import Image

    if crop not in CROPS:
        raise ValueError(f"crop must be one of {', '.join(CROPS)}")
    if images.ndim != 3 or images.shape[1] % 3:
        raise ValueError(f"expected height x (3 screens) x images, got shape {images.shape}")
    third = images.shape[1] // 3
    if crop != "none":
        start = CROPS.index(crop) * third
        images = images[:, start : start + third, :]
    output.mkdir(parents=True)  # An existing folder is refused, so no image is ever replaced.
    prefix = "natimg" if crop == "none" else f"natimg_{crop}"
    manifest = []
    for index in range(images.shape[2]):
        image = images[:, :, index]
        if image.dtype != np.uint8:
            image = image.astype(np.float32)
            image = image - image.min()
            if image.max() > 0:
                image = image / image.max()
            image = (image * 255).astype(np.uint8)
        path = output / f"{prefix}_{index:04d}.png"
        Image.fromarray(np.ascontiguousarray(image)).save(path)
        manifest.append(f"{hashlib.sha256(path.read_bytes()).hexdigest()}  {path.name}\n")
    (output / "MANIFEST.sha256").write_text("".join(manifest), encoding="ascii")
    return images.shape[2]


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter
    )
    parser.add_argument("mat_file", type=Path)
    parser.add_argument("output", type=Path, help="new folder for the PNG files")
    parser.add_argument("--crop", choices=CROPS, default="center")
    args = parser.parse_args(argv)
    try:
        from scipy.io import loadmat
    except ImportError:
        print("this tool needs SciPy and Pillow: pip install scipy pillow", file=sys.stderr)
        return 2
    try:
        count = convert(loadmat(args.mat_file)["imgs"], args.output, crop=args.crop)
    except (KeyError, OSError, ValueError) as exc:
        print(f"conversion failed: {exc}", file=sys.stderr)
        return 1
    print(f"{count} images written to {args.output}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

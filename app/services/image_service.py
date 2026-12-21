"""
Adapte les photos aux limites de l'hébergement d'images (Cloudinary).

Les photographes peuvent importer des fichiers jusqu'à 20 Mo, mais l'offre
gratuite de Cloudinary refuse les images de plus de 10 Mo ou de plus de
25 mégapixels. Les photos qui dépassent sont donc recompressées (et si besoin
légèrement réduites) avant l'envoi. Les autres sont envoyées telles quelles,
sans aucune perte.

Avec une offre Cloudinary payante, relever ces limites par variables
d'environnement : STORAGE_MAX_IMAGE_BYTES et STORAGE_MAX_IMAGE_PIXELS.
"""

import io
import math
import os

from PIL import Image

# Limites de l'offre Cloudinary « Free » (vérifiées sur le compte)
STORAGE_MAX_BYTES = int(os.getenv("STORAGE_MAX_IMAGE_BYTES", str(10 * 1024 * 1024)))
STORAGE_MAX_PIXELS = int(os.getenv("STORAGE_MAX_IMAGE_PIXELS", "25000000"))

# Petite marge de sécurité sous les limites
_TARGET_BYTES = int(STORAGE_MAX_BYTES * 0.95)
_TARGET_PIXELS = int(STORAGE_MAX_PIXELS * 0.96)

# Qualités JPEG essayées, de la meilleure à la plus compacte
_QUALITIES = (92, 88, 84, 80, 75, 70)


def _decode_resized_jpeg(data: bytes, target: tuple[int, int]) -> Image.Image:
    """
    JPEG : décodage + réduction avec OpenCV, en une seule passe.
    Pillow utilise ~370 Mo pour réduire une photo de 40 Mpx (image intermédiaire,
    4 octets par pixel) ; OpenCV ~190 Mo. imdecode applique aussi la rotation EXIF.
    """
    import cv2
    import numpy as np

    arr = cv2.imdecode(np.frombuffer(data, np.uint8), cv2.IMREAD_COLOR)
    if arr is None:
        raise ValueError("Image illisible")

    # Après rotation EXIF, largeur et hauteur peuvent être inversées
    tw, th = target
    if (arr.shape[1] > arr.shape[0]) != (tw > th):
        tw, th = th, tw

    if arr.shape[1] * arr.shape[0] > _TARGET_PIXELS:
        small = cv2.resize(arr, (tw, th), interpolation=cv2.INTER_AREA)
        del arr  # libère la version pleine résolution au plus tôt
        arr = small

    cv2.cvtColor(arr, cv2.COLOR_BGR2RGB, dst=arr)
    return Image.fromarray(arr)


def _decode_with_pillow(data: bytes, target: tuple[int, int]) -> Image.Image:
    """PNG / WEBP : transparence sur fond blanc, rotation EXIF, réduction si besoin."""
    from PIL import ImageOps

    img = Image.open(io.BytesIO(data))
    img = ImageOps.exif_transpose(img)

    if img.mode in ("RGBA", "LA") or (img.mode == "P" and "transparency" in img.info):
        rgba = img.convert("RGBA")
        img = Image.new("RGB", rgba.size, (255, 255, 255))
        img.paste(rgba, mask=rgba.getchannel("A"))
        del rgba
    elif img.mode != "RGB":
        img = img.convert("RGB")

    if img.width * img.height > _TARGET_PIXELS:
        tw, th = target
        if (img.width > img.height) != (tw > th):
            tw, th = th, tw
        img = img.resize((tw, th), Image.LANCZOS)

    return img


def fit_for_storage(data: bytes, content_type: str) -> tuple[bytes, str]:
    """
    Retourne (contenu, type MIME) prêt à être envoyé à Cloudinary.
    Ne modifie pas une image qui respecte déjà les limites.
    """

    with Image.open(io.BytesIO(data)) as probe:  # lit seulement l'en-tête
        width, height = probe.size
        is_jpeg = probe.format == "JPEG"
        icc_profile = probe.info.get("icc_profile")  # garde les couleurs d'origine

    if len(data) <= _TARGET_BYTES and width * height <= _TARGET_PIXELS:
        return data, content_type

    # Facteur de réduction pour passer sous la limite de pixels
    scale = min(1.0, math.sqrt(_TARGET_PIXELS / (width * height)))
    target = (max(1, int(width * scale)), max(1, int(height * scale)))

    img = _decode_resized_jpeg(data, target) if is_jpeg else _decode_with_pillow(data, target)

    while True:
        for quality in _QUALITIES:
            buffer = io.BytesIO()
            img.save(
                buffer,
                format="JPEG",
                quality=quality,
                optimize=True,
                progressive=True,
                subsampling="4:2:0" if quality < 88 else "4:4:4",
                icc_profile=icc_profile,
            )
            if buffer.tell() <= _TARGET_BYTES:
                return buffer.getvalue(), "image/jpeg"

        # Cas extrême (image très « bruitée ») : on réduit encore un peu
        img = img.resize((int(img.width * 0.85), int(img.height * 0.85)), Image.LANCZOS)

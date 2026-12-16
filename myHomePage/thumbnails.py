"""On-demand image thumbnails for the public pages (low-bandwidth friendly).

Card images are shown at ~200 px but the uploads are often several MB. ``thumbnail()``
returns a WebP copy no wider than the requested size (made once, cached on disk under
MEDIA_ROOT/cache/thumbs/ and keyed by the source path, size and modification time),
plus the image's aspect ratio so the page can reserve the right box before loading.

Sources that are animated, SVG or unreadable are served as they are. Originals are never
modified; the viewer still opens the original (``full_url``).
"""
import hashlib
import logging
import os
from urllib.parse import quote

from django.conf import settings
from django.core.cache import cache

logger = logging.getLogger(__name__)

CACHE_DIR = 'cache'
THUMB_DIR = CACHE_DIR + '/thumbs'
WEBP_QUALITY = 80


class Thumb:
    __slots__ = ('url', 'full_url', 'width', 'height', 'is_png')

    def __init__(self, url, full_url, width=None, height=None, is_png=False):
        self.url = url
        self.full_url = full_url
        self.width = width
        self.height = height
        self.is_png = is_png

    @property
    def ar(self):
        """width / height, formatted for CSS (empty when unknown)."""
        if not self.width or not self.height:
            return ''
        return '{:.4f}'.format(self.width / self.height)


def _media_url(rel):
    return settings.MEDIA_URL + quote(rel)


def thumbnail(field_file, max_width, crop_height=None):
    """Thumb for an ImageField file (None when there is no file).

    With ``crop_height`` the picture is cropped around its centre to the
    max_width:crop_height ratio (fills a fixed box, like CSS object-fit: cover) and
    scaled down to at most that size; without it only the width is limited.
    """
    if not field_file:
        return None
    name = getattr(field_file, 'name', '') or ''
    try:
        full_url = field_file.url
    except Exception:
        return None
    path = os.path.join(settings.MEDIA_ROOT, name)
    is_png = name.lower().endswith('.png')
    try:
        stat = os.stat(path)
    except OSError:
        return Thumb(full_url, full_url, is_png=is_png)

    crop_height = int(crop_height) if crop_height else 0
    key = 'thumb:{}:{}x{}:{}:{}'.format(name, int(max_width), crop_height, int(stat.st_mtime), stat.st_size)
    cached = cache.get(key)
    if cached:
        return Thumb(*cached)

    result = _make(name, path, stat, int(max_width), crop_height, full_url, is_png)
    cache.set(key, (result.url, result.full_url, result.width, result.height, result.is_png), 24 * 3600)
    return result


def _make(name, path, stat, max_width, crop_height, full_url, is_png):
    try:
        from PIL import Image, ImageOps
        with Image.open(path) as image:
            if getattr(image, 'is_animated', False) or image.format not in ('JPEG', 'PNG', 'WEBP', 'BMP', 'TIFF'):
                width, height = image.size
                return Thumb(full_url, full_url, width, height, is_png)
            image = ImageOps.exif_transpose(image)
            width, height = image.size
            digest = hashlib.sha1('{}|{}|{}'.format(name, int(stat.st_mtime), stat.st_size).encode('utf-8')).hexdigest()[:20]
            rel = '{}/{}_{}{}.webp'.format(THUMB_DIR, digest, max_width, 'x{}'.format(crop_height) if crop_height else '')
            target = os.path.join(settings.MEDIA_ROOT, *rel.split('/'))
            crop = None
            if crop_height:
                # Largest centred region with the box ratio, then no larger than the box.
                ratio = max_width / crop_height
                if width / height > ratio:
                    cw, ch = max(1, round(height * ratio)), height
                else:
                    cw, ch = width, max(1, round(width / ratio))
                left, top = (width - cw) // 2, (height - ch) // 2
                crop = (left, top, left + cw, top + ch)
                scale = min(1.0, max_width / cw)
                new_size = (max(1, round(cw * scale)), max(1, round(ch * scale)))
            elif width > max_width:
                new_size = (max_width, max(1, round(height * max_width / width)))
            else:
                new_size = (width, height)
            if not os.path.exists(target):
                os.makedirs(os.path.dirname(target), exist_ok=True)
                mode = 'RGBA' if image.mode in ('RGBA', 'LA', 'P') else 'RGB'
                resized = image.convert(mode)
                if crop:
                    resized = resized.crop(crop)
                if new_size != resized.size:
                    resized = resized.resize(new_size, Image.LANCZOS)
                temp = target + '.tmp'
                resized.save(temp, 'WEBP', quality=WEBP_QUALITY, method=4)
                os.replace(temp, target)
            # Not worth it when the "thumbnail" is not smaller than the original file
            # (a cropped one is always used: the crop is what the page needs).
            if not crop and os.path.getsize(target) >= stat.st_size:
                return Thumb(full_url, full_url, width, height, is_png)
            return Thumb(_media_url(rel), full_url, new_size[0], new_size[1], is_png)
    except Exception:
        logger.exception('Thumbnail failed for %s', name)
        return Thumb(full_url, full_url, is_png=is_png)

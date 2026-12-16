from django import template

from ..thumbnails import thumbnail as make_thumbnail

register = template.Library()


@register.simple_tag
def thumbnail(field_file, max_width=400, crop_height=None):
    """{% thumbnail obj.image 400 as t %}         width-limited copy
    {% thumbnail obj.image 400 300 as t %}     centre-cropped to 4:3, at most 400x300
    -> t.url, t.full_url, t.width, t.height, t.ar, t.is_png"""
    return make_thumbnail(field_file, max_width, crop_height)

"""Gzip for text responses only (HTML, JSON, CSS, JS, SVG, XML, plain text).

Django's GZipMiddleware also compresses streamed files: images and archives gain
nothing, and videos lose Content-Length and byte ranges (no seeking). This subclass
leaves those alone. Nginx may compress again in production; it skips responses that
already carry Content-Encoding.
"""
from django.middleware.gzip import GZipMiddleware

COMPRESSIBLE = ('text/', 'application/json', 'application/javascript', 'application/xml', 'image/svg+xml')


class TextGZipMiddleware(GZipMiddleware):
    def process_response(self, request, response):
        content_type = (response.get('Content-Type') or '').lower()
        if response.streaming or not content_type.startswith(COMPRESSIBLE):
            return response
        return super().process_response(request, response)

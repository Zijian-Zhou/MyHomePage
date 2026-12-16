"""Markdown rendering for the site's own content (bio, news, publications, research,
sections, previews).

Earlier every field was rendered as ``markdown(escape(text))``: all inline HTML showed up
as text, so ``<video>`` / ``<audio>`` embeds, ``<br>`` and even Markdown quotes (``>``)
did not work. Now Markdown is rendered with inline HTML and the result is cleaned with an
allowlist (same base list as GitHub READMEs, plus media and trusted video iframes):

* unknown tags are unwrapped, dangerous ones (script, style, object, form, svg, ...)
  are removed with their content;
* only harmless attributes survive (no event handlers, no style);
* links / sources must be site-relative, http(s) or mailto (no javascript:, data:);
* ``<iframe>`` only over https from the hosts in the system setting
  ``iframe_allowed_hosts`` (System Configurations), sandboxed.
"""
from urllib.parse import urlsplit

import markdown
from bs4 import BeautifulSoup, Comment

from .readme_render import ALLOWED_ATTRS as _README_ATTRS
from .readme_render import ALLOWED_TAGS as _README_TAGS
from .readme_render import DROP_WITH_CONTENT as _README_DROP

ALLOWED_TAGS = set(_README_TAGS) | {'video', 'audio', 'source', 'track', 'figure', 'figcaption', 'iframe', 'cite', 'q'}
DROP_WITH_CONTENT = set(_README_DROP) - {'iframe'}
ALLOWED_ATTRS = {key: set(value) for key, value in _README_ATTRS.items()}
ALLOWED_ATTRS.update({
    'video': {'src', 'controls', 'width', 'height', 'poster', 'preload', 'loop', 'muted', 'playsinline', 'autoplay'},
    'audio': {'src', 'controls', 'preload', 'loop', 'muted'},
    'source': {'src', 'srcset', 'media', 'type'},
    'track': {'src', 'kind', 'srclang', 'label', 'default'},
    'iframe': {'src', 'width', 'height', 'title', 'allowfullscreen'},
    'a': {'href', 'name', 'target'},
})
URL_ATTRS = {'href', 'src', 'poster'}
MARKDOWN_EXTENSIONS = ['extra', 'sane_lists']


def _safe_url(url):
    """Site-relative, in-page, http(s) or mailto URLs; None for anything else."""
    url = (url or '').strip()
    if not url:
        return None
    if url.startswith(('#', '/')) and not url.startswith('//'):
        return url
    scheme = urlsplit(url).scheme.lower()
    if scheme in ('http', 'https', 'mailto'):
        return url
    if not scheme and ':' not in url.split('/')[0]:
        return url  # relative path such as "files/a.pdf"
    return None


def host_allowed(host, allowed):
    host = (host or '').lower().rstrip('.')
    for entry in allowed:
        if entry.startswith('*.'):
            if host.endswith(entry[1:]):
                return True
        elif host == entry:
            return True
    return False


def _iframe_hosts():
    from .models import SystemConfig
    try:
        return SystemConfig.get_iframe_allowed_hosts()
    except Exception:  # database not ready (migrations, checks): allow nothing
        return []


def sanitize(html):
    allowed_hosts = None  # read from the settings on the first <iframe> only
    soup = BeautifulSoup(html, 'html.parser')
    for comment in soup.find_all(string=lambda s: isinstance(s, Comment)):
        comment.extract()
    for tag in soup.find_all(True):
        if tag.decomposed:
            continue
        name = tag.name.lower()
        if name in DROP_WITH_CONTENT:
            tag.decompose()
            continue
        if name not in ALLOWED_TAGS:
            tag.unwrap()
            continue
        allowed = ALLOWED_ATTRS['*'] | ALLOWED_ATTRS.get(name, set())
        for attr in list(tag.attrs):
            if attr.lower() not in allowed:
                del tag.attrs[attr]
        for attr in URL_ATTRS & set(tag.attrs):
            safe = _safe_url(tag.get(attr))
            if safe is None:
                del tag.attrs[attr]
            else:
                tag[attr] = safe
        if name == 'source' and tag.get('srcset'):
            parts = []
            for item in tag['srcset'].split(','):
                bits = item.strip().split()
                if bits and _safe_url(bits[0]):
                    parts.append(' '.join(bits))
            if parts:
                tag['srcset'] = ', '.join(parts)
            else:
                del tag.attrs['srcset']
        if name == 'iframe':
            src = tag.get('src') or ''
            parts = urlsplit(src)
            if allowed_hosts is None:
                allowed_hosts = _iframe_hosts()
            if parts.scheme != 'https' or not host_allowed(parts.hostname, allowed_hosts):
                tag.decompose()
                continue
            tag['sandbox'] = 'allow-scripts allow-same-origin allow-presentation allow-popups'
            tag['loading'] = 'lazy'
            tag['referrerpolicy'] = 'strict-origin-when-cross-origin'
        elif name in ('video', 'audio'):
            tag['preload'] = tag.get('preload') if tag.get('preload') in ('none', 'metadata') else 'metadata'
        elif name == 'img':
            tag['loading'] = 'lazy'
            tag['decoding'] = 'async'
        elif name == 'a' and tag.get('href'):
            href = tag['href']
            if tag.get('target') not in (None, '_blank'):
                del tag.attrs['target']
            if href.startswith(('http://', 'https://')) or tag.get('target') == '_blank':
                tag['rel'] = 'noopener noreferrer'
        if name == 'code' and tag.get('class'):
            tag['class'] = [c for c in tag['class'] if c.startswith('language-')]
            if not tag['class']:
                del tag['class']
        if name == 'pre' and tag.get('class'):
            del tag.attrs['class']
    return str(soup)


def render_markdown(text):
    """Markdown (with allowlisted inline HTML) -> safe HTML. Empty input -> ''."""
    if not text:
        return ''
    return sanitize(markdown.markdown(text, extensions=MARKDOWN_EXTENSIONS, output_format='html'))

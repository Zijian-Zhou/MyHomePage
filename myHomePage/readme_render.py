"""Render a GitHub README for the repository detail page.

READMEs are third-party content, so - unlike the site's own Markdown fields, which
escape all HTML - the Markdown is rendered *with* inline HTML (badges, ``<br>``,
``<details>``, aligned images are common) and the result is then cleaned with an
allowlist: unknown tags are unwrapped, dangerous ones (script, style, iframe, form,
...) are removed with their content, only harmless attributes survive and every link
must be http(s), mailto or an in-page anchor. Relative links and images are pointed at
the repository on GitHub.
"""
import posixpath
from urllib.parse import quote, urlsplit

import markdown
from bs4 import BeautifulSoup, Comment

ALLOWED_TAGS = {
    'a', 'abbr', 'b', 'blockquote', 'br', 'code', 'dd', 'del', 'details', 'div', 'dl', 'dt', 'em',
    'h1', 'h2', 'h3', 'h4', 'h5', 'h6', 'hr', 'i', 'img', 'ins', 'kbd', 'li', 'mark', 'ol', 'p',
    'picture', 'pre', 's', 'samp', 'small', 'source', 'span', 'strike', 'strong', 'sub', 'summary',
    'sup', 'table', 'tbody', 'td', 'tfoot', 'th', 'thead', 'tr', 'tt', 'u', 'ul', 'var',
}
DROP_WITH_CONTENT = {'script', 'style', 'iframe', 'object', 'embed', 'form', 'input', 'button', 'textarea',
                     'select', 'svg', 'math', 'noscript', 'template', 'link', 'meta', 'base', 'frame', 'frameset'}
ALLOWED_ATTRS = {
    '*': {'id', 'title', 'align', 'dir', 'lang'},
    'a': {'href', 'name'},
    'img': {'src', 'alt', 'width', 'height'},
    'source': {'srcset', 'media', 'type'},
    'td': {'colspan', 'rowspan'},
    'th': {'colspan', 'rowspan', 'scope'},
    'ol': {'start'},
    'code': {'class'},
    'pre': {'class'},
    'details': {'open'},
}
MAX_README_CHARS = 500_000


def _absolute(url, full_name, branch, *, raw):
    """Resolve a README-relative URL against the repository; None if not allowed."""
    url = (url or '').strip()
    if not url:
        return None
    if url.startswith('#'):
        return url
    parts = urlsplit(url)
    if parts.scheme:
        return url if parts.scheme.lower() in ('http', 'https', 'mailto') else None
    if url.startswith('//'):
        return 'https:' + url
    path = posixpath.normpath(parts.path.lstrip('/')) if parts.path else ''
    if path == '.':
        path = ''
    # The README sits at the repository root: "../x" cannot go above it.
    while path == '..' or path.startswith('../'):
        path = path[3:]
    suffix = ('?' + parts.query if parts.query else '') + ('#' + parts.fragment if parts.fragment else '')
    if raw:
        return 'https://raw.githubusercontent.com/{}/{}/{}{}'.format(full_name, quote(branch), quote(path), suffix)
    if not path:
        return 'https://github.com/{}{}'.format(full_name, suffix)
    return 'https://github.com/{}/blob/{}/{}{}'.format(full_name, quote(branch), quote(path), suffix)


def sanitize(html, full_name, branch):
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
        if name == 'a':
            href = _absolute(tag.get('href'), full_name, branch, raw=False)
            if href is None:
                tag.attrs.pop('href', None)
            else:
                tag['href'] = href
                if not href.startswith('#'):
                    tag['target'] = '_blank'
                    tag['rel'] = 'noopener noreferrer nofollow'
        elif name == 'img':
            src = _absolute(tag.get('src'), full_name, branch, raw=True)
            if src is None or src.startswith('#') or src.startswith('mailto:'):
                tag.decompose()
                continue
            tag['src'] = src
            tag['loading'] = 'lazy'
            tag['referrerpolicy'] = 'no-referrer'
        elif name == 'source':
            srcset = tag.get('srcset', '')
            fixed = []
            for item in srcset.split(','):
                bits = item.strip().split()
                if not bits:
                    continue
                url = _absolute(bits[0], full_name, branch, raw=True)
                if url and not url.startswith(('#', 'mailto:')):
                    fixed.append(' '.join([url] + bits[1:]))
            if fixed:
                tag['srcset'] = ', '.join(fixed)
            else:
                tag.decompose()
                continue
        if name == 'pre' and tag.get('class'):
            tag['class'] = [c for c in tag['class'] if c == 'readme-plain']
            if not tag['class']:
                del tag['class']
        if name == 'code' and tag.get('class'):
            tag['class'] = [c for c in tag['class'] if c.startswith('language-')]
            if not tag['class']:
                del tag['class']
    return str(soup)


def render_readme(text, filename, full_name, branch):
    """README text -> safe HTML. Markdown files are rendered; anything else is shown as text."""
    text = (text or '')[:MAX_README_CHARS]
    if not text.strip():
        return ''
    lower = (filename or '').lower()
    if lower.endswith(('.md', '.markdown', '.mdown', '.mkd')) or '.' not in lower:
        html = markdown.markdown(text, extensions=['extra', 'sane_lists', 'toc'], output_format='html')
    else:
        from django.utils.html import escape
        html = '<pre class="readme-plain">{}</pre>'.format(escape(text))
    return sanitize(html, full_name, branch or 'HEAD')

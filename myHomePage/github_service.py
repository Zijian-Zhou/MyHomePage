"""GitHub sync: public repositories and the contribution heatmap of a profile.

* Repositories come from ``GET /users/{username}/repos``, which only ever returns
  public repositories (with or without a token). The token (Profile > GitHub Token,
  a read-only fine-grained token is enough) raises the API limit from 60 to 5000
  requests an hour.
* The heatmap comes from the GraphQL API when a token is set (the official source;
  GraphQL always needs a token). Without a token, or if GraphQL fails, the public
  ``github.com/users/{username}/contributions`` page is parsed instead.

Stored data: ``GitHubRepository`` rows (display choices "visible" / "order" survive
re-syncs) and ``Profile.github_contributions``:
``{"total": int, "source": "graphql"|"html", "fetched_at": iso, "weeks": [[{"date", "count", "level"}, ...], ...]}``.
"""
import logging
import re
from datetime import date

import requests
from django.utils import timezone
from django.utils.dateparse import parse_datetime

logger = logging.getLogger(__name__)

API = 'https://api.github.com'
USERNAME_RE = re.compile(r'^[A-Za-z0-9](?:[A-Za-z0-9-]{0,38})$')
MAX_REPO_PAGES = 5  # 500 repositories
LEVELS = {'NONE': 0, 'FIRST_QUARTILE': 1, 'SECOND_QUARTILE': 2, 'THIRD_QUARTILE': 3, 'FOURTH_QUARTILE': 4}

CONTRIBUTIONS_QUERY = """
query($login: String!) {
  user(login: $login) {
    contributionsCollection {
      contributionCalendar {
        totalContributions
        weeks { contributionDays { date contributionCount contributionLevel } }
      }
    }
  }
}
"""


class GitHubError(Exception):
    pass


def _msg(en, zh):
    from django.utils.translation import get_language
    return zh if (get_language() or '').lower().startswith('zh') else en


class GitHubService:
    def __init__(self, username, token=''):
        username = (username or '').strip().strip('/').rsplit('/', 1)[-1]
        if not USERNAME_RE.match(username):
            raise GitHubError(_msg('Set a valid GitHub username on the profile first.',
                                   '请先在个人资料中填写有效的 GitHub 用户名。'))
        self.username = username
        self.token = (token or '').strip()

    # ------------------------------------------------------------------ http

    def _proxies(self):
        from .models import SystemConfig
        proxy = (SystemConfig.get_scholar_proxy() or '').strip()
        attempts = []
        if proxy:
            attempts.append(('proxy', {'http': proxy, 'https': proxy}))
        attempts.append(('direct', None))
        return attempts

    def _request(self, method, url, *, api=True, **kwargs):
        headers = kwargs.pop('headers', {})
        if api:
            headers.setdefault('Accept', 'application/vnd.github+json')
            headers.setdefault('X-GitHub-Api-Version', '2022-11-28')
            if self.token:
                headers['Authorization'] = 'Bearer ' + self.token
        headers.setdefault('User-Agent', 'MyHomePage-GitHub-Sync')
        last_error = None
        for mode, proxies in self._proxies():
            try:
                session = requests.Session()
                session.trust_env = False
                response = session.request(method, url, headers=headers, proxies=proxies, timeout=30, **kwargs)
            except requests.RequestException as exc:
                last_error = exc
                logger.warning('GitHub request via %s failed: %s', mode, exc)
                continue
            if response.status_code == 401:
                raise GitHubError(_msg('GitHub rejected the token (401). Check or replace the GitHub token.',
                                       'GitHub 拒绝了令牌（401），请检查或更换 GitHub 令牌。'))
            if response.status_code == 403 and response.headers.get('X-RateLimit-Remaining') == '0':
                raise GitHubError(_msg('GitHub API rate limit reached; add a GitHub token or try again later.',
                                       'GitHub API 调用次数已用完，请填写 GitHub 令牌或稍后再试。'))
            if response.status_code == 404:
                raise GitHubError(_msg('GitHub user "{}" was not found.'.format(self.username),
                                       '找不到 GitHub 用户“{}”。'.format(self.username)))
            if response.status_code >= 400:
                raise GitHubError('GitHub HTTP {}'.format(response.status_code))
            return response
        raise GitHubError(_msg('Cannot reach GitHub: {}'.format(last_error), '无法连接 GitHub：{}'.format(last_error)))

    # ------------------------------------------------------------------ repositories

    def fetch_repositories(self):
        repos = []
        for page in range(1, MAX_REPO_PAGES + 1):
            response = self._request('GET', '{}/users/{}/repos'.format(API, self.username), params={
                'type': 'owner', 'sort': 'pushed', 'per_page': 100, 'page': page,
            })
            batch = response.json()
            if not isinstance(batch, list):
                raise GitHubError('Unexpected GitHub response')
            repos.extend(r for r in batch if not r.get('private'))  # public only, always
            if len(batch) < 100:
                break
        return repos

    # ------------------------------------------------------------------ contributions

    def fetch_contributions(self):
        if self.token:
            try:
                return self._contributions_graphql()
            except GitHubError as exc:
                logger.warning('GitHub GraphQL contributions failed, falling back to HTML: %s', exc)
        return self._contributions_html()

    def _contributions_graphql(self):
        response = self._request('POST', API + '/graphql',
                                 json={'query': CONTRIBUTIONS_QUERY, 'variables': {'login': self.username}})
        payload = response.json()
        if payload.get('errors'):
            raise GitHubError('; '.join(e.get('message', '') for e in payload['errors'])[:300])
        calendar = (((payload.get('data') or {}).get('user') or {}).get('contributionsCollection') or {}) \
            .get('contributionCalendar')
        if not calendar:
            raise GitHubError('No contribution calendar in GitHub response')
        weeks = [
            [{'date': d['date'], 'count': int(d['contributionCount']), 'level': LEVELS.get(d.get('contributionLevel'), 0)}
             for d in week.get('contributionDays', [])]
            for week in calendar.get('weeks', [])
        ]
        return {'total': int(calendar.get('totalContributions') or 0), 'weeks': weeks, 'source': 'graphql'}

    def _contributions_html(self):
        response = self._request('GET', 'https://github.com/users/{}/contributions'.format(self.username),
                                 api=False, headers={'Accept': 'text/html'})
        html = response.text
        cells = {}
        for tag in re.findall(r'<td[^>]*ContributionCalendar-day[^>]*>', html):
            day = re.search(r'data-date="(\d{4}-\d{2}-\d{2})"', tag)
            ident = re.search(r'\bid="([^"]+)"', tag)
            level = re.search(r'data-level="(\d)"', tag)
            if day and ident:
                cells[ident.group(1)] = {'date': day.group(1), 'count': 0, 'level': int(level.group(1)) if level else 0}
        for target, text in re.findall(r'<tool-tip[^>]*\bfor="([^"]+)"[^>]*>([^<]*)</tool-tip>', html):
            if target in cells:
                count = re.match(r'\s*([\d,]+)\s+contribution', text)
                cells[target]['count'] = int(count.group(1).replace(',', '')) if count else 0
        if not cells:
            raise GitHubError(_msg('Could not read the GitHub contribution calendar.', '无法读取 GitHub 贡献日历。'))
        days = sorted(cells.values(), key=lambda d: d['date'])
        # Group into GitHub-style weeks (Sunday first).
        weeks, current = [], []
        for d in days:
            if current and date.fromisoformat(d['date']).weekday() == 6:
                weeks.append(current)
                current = []
            current.append(d)
        if current:
            weeks.append(current)
        return {'total': sum(d['count'] for d in days), 'weeks': weeks, 'source': 'html'}

    # ------------------------------------------------------------------ sync

    def sync(self, profile):
        """Fetch repositories and the heatmap, store them; returns a summary dict."""
        from .models import GitHubRepository

        repos = self.fetch_repositories()
        seen = []
        created = 0
        for r in repos:
            html_url = r.get('html_url') or ''
            if not html_url.startswith('https://github.com/'):
                continue
            homepage = (r.get('homepage') or '').strip()
            if not homepage.lower().startswith(('http://', 'https://')):
                homepage = ''
            values = {
                'profile': profile,
                'name': (r.get('name') or '')[:200],
                'full_name': (r.get('full_name') or '')[:300],
                'description': (r.get('description') or '')[:2000],
                'html_url': html_url[:500],
                'homepage': homepage[:500],
                'language': (r.get('language') or '')[:60],
                'stars': int(r.get('stargazers_count') or 0),
                'forks': int(r.get('forks_count') or 0),
                'topics': [str(t)[:50] for t in (r.get('topics') or [])][:20],
                'is_fork': bool(r.get('fork')),
                'is_archived': bool(r.get('archived')),
                'pushed_at': parse_datetime(r['pushed_at']) if r.get('pushed_at') else None,
                'default_branch': (r.get('default_branch') or '')[:200],
            }
            obj, was_created = GitHubRepository.objects.update_or_create(
                repo_id=int(r['id']), defaults=values,
                create_defaults=dict(values, is_visible=not values['is_fork']),
            ) if _supports_create_defaults() else _update_or_create(int(r['id']), values)
            created += int(was_created)
            seen.append(obj.repo_id)
        removed, _ = GitHubRepository.objects.filter(profile=profile).exclude(repo_id__in=seen).delete()
        readmes = self.sync_readmes(GitHubRepository.objects.filter(profile=profile))

        contributions = self.fetch_contributions()
        contributions['fetched_at'] = timezone.now().isoformat()
        profile.github_contributions = contributions
        profile.github_synced_at = timezone.now()
        profile.save(update_fields=['github_contributions', 'github_synced_at'])
        return {
            'repositories': len(seen), 'created': created, 'removed': removed,
            'contributions': contributions['total'], 'source': contributions['source'],
            'readmes': readmes,
        }

    # ------------------------------------------------------------------ README

    def fetch_readme(self, full_name):
        """(filename, text) of the repository's root README, or ('', '') when it has none."""
        import base64
        try:
            response = self._request('GET', '{}/repos/{}/readme'.format(API, full_name))
        except GitHubError as exc:
            if 'was not found' in str(exc) or 'HTTP 404' in str(exc):
                return '', ''
            raise
        payload = response.json()
        if payload.get('encoding') == 'base64' and payload.get('content'):
            text = base64.b64decode(payload['content']).decode('utf-8', errors='replace')
        else:
            text = ''
        return (payload.get('name') or '')[:200], text

    def sync_readmes(self, repositories):
        """Refresh READMEs of repositories pushed since the last fetch (shown ones first).

        Stops quietly at the API rate limit: the remaining READMEs keep their previous
        content and are fetched by a later sync. Returns how many were refreshed.
        """
        from .readme_render import render_readme
        refreshed = 0
        todo = [r for r in repositories.order_by('-is_visible', '-pushed_at')
                if (r.is_visible or not r.is_fork) and (r.readme_fetched_for is None or r.readme_fetched_for != r.pushed_at)]
        for repo in todo:
            try:
                name, text = self.fetch_readme(repo.full_name)
            except GitHubError as exc:
                logger.warning('README fetch stopped at %s: %s', repo.full_name, exc)
                break
            repo.readme_name = name
            repo.readme_text = text
            repo.readme_html = render_readme(text, name, repo.full_name, repo.default_branch) if text else ''
            repo.readme_fetched_for = repo.pushed_at
            repo.save(update_fields=['readme_name', 'readme_text', 'readme_html', 'readme_fetched_for'])
            refreshed += 1
        return refreshed


def _supports_create_defaults():
    import django
    return django.VERSION >= (5, 0)


def _update_or_create(repo_id, values):
    """update_or_create for Django 4.2: new repositories start hidden when they are forks."""
    from .models import GitHubRepository
    obj = GitHubRepository.objects.filter(repo_id=repo_id).first()
    if obj is None:
        return GitHubRepository.objects.create(repo_id=repo_id, is_visible=not values['is_fork'], **values), True
    for key, value in values.items():
        setattr(obj, key, value)
    obj.save()
    return obj, False


def sync_profile(profile):
    """Sync one profile's GitHub data (raises GitHubError with a user-facing message)."""
    return GitHubService(profile.github_username, profile.github_token).sync(profile)

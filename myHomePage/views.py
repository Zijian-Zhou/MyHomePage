from django.shortcuts import get_object_or_404, render, redirect
from django.views import View
from .models import Profile, Publication, PublicationFile, Research, News, Section, SectionItem, SystemConfig, MediaFile, GitHubRepository
from django.contrib.auth.decorators import login_required, user_passes_test
from django.contrib import messages
from django.utils.translation import gettext_lazy as _
from .services import ORCIDOAuth, ORCID_OAUTH_SESSION_KEY
from django.conf import settings
from django.contrib.auth.models import User, Group
from django.http import FileResponse, HttpResponse, JsonResponse, Http404
from django.core.paginator import Paginator
from django.db.models import Prefetch
from PIL import Image, ImageDraw, ImageOps
from io import BytesIO
import logging
import secrets
from django.utils import timezone
import os

from django.views.static import serve as static_serve

logger = logging.getLogger(__name__)


def site_icon(request):
    """Return the active profile image as a circular PNG favicon."""
    profile = Profile.objects.filter(
        is_active=True,
        is_draft=False,
    ).exclude(profile_image='').first()
    if not profile or not profile.profile_image:
        raise Http404

    try:
        with profile.profile_image.open('rb') as source:
            image = ImageOps.exif_transpose(Image.open(source)).convert('RGBA')

        size = 192
        resampling = getattr(Image, 'Resampling', Image).LANCZOS
        image = ImageOps.fit(image, (size, size), method=resampling, centering=(0.5, 0.5))

        # Draw the mask at a higher resolution to keep the circular edge smooth.
        mask_size = size * 4
        mask = Image.new('L', (mask_size, mask_size), 0)
        ImageDraw.Draw(mask).ellipse((0, 0, mask_size - 1, mask_size - 1), fill=255)
        mask = mask.resize((size, size), resampling)
        image.putalpha(mask)

        output = BytesIO()
        image.save(output, format='PNG', optimize=True)
    except (OSError, ValueError):
        logger.exception('Failed to generate the profile-based site icon.')
        raise Http404

    response = HttpResponse(output.getvalue(), content_type='image/png')
    response['Cache-Control'] = 'public, max-age=86400'
    return response

def _safe_page(paginator, page_number):
    try:
        return paginator.page(page_number)
    except Exception:
        return paginator.page(1)


LANGUAGE_COLORS = {
    'Python': '#3572A5', 'Jupyter Notebook': '#DA5B0B', 'JavaScript': '#f1e05a', 'TypeScript': '#3178c6',
    'HTML': '#e34c26', 'CSS': '#563d7c', 'Vue': '#41b883', 'Java': '#b07219', 'Kotlin': '#A97BFF',
    'C': '#555555', 'C++': '#f34b7d', 'C#': '#178600', 'Go': '#00ADD8', 'Rust': '#dea584', 'Shell': '#89e051',
    'PHP': '#4F5D95', 'Ruby': '#701516', 'Swift': '#F05138', 'MATLAB': '#e16737', 'R': '#198CE7',
    'TeX': '#3D6117', 'Dart': '#00B4AB', 'Scala': '#c22d40', 'Dockerfile': '#384d54', 'Lua': '#000080',
}
MONTHS_EN = ['Jan', 'Feb', 'Mar', 'Apr', 'May', 'Jun', 'Jul', 'Aug', 'Sep', 'Oct', 'Nov', 'Dec']


def _github_calendar(data, is_chinese_page):
    """Shape Profile.github_contributions for the heatmap: 7 cells per week (padded),
    month labels at the first week of each month."""
    from datetime import date
    weeks = (data or {}).get('weeks') or []
    if not weeks:
        return None
    columns, months, last_month = [], [], None
    for index, week in enumerate(weeks):
        cells = [None] * 7
        for day in week:
            try:
                d = date.fromisoformat(day['date'])
            except (KeyError, ValueError, TypeError):
                continue
            weekday = (d.weekday() + 1) % 7  # Sunday first, like GitHub
            count = int(day.get('count') or 0)
            label = ('{}：{} 次贡献'.format(day['date'], count) if is_chinese_page
                     else '{} contribution{} on {}'.format(count, '' if count == 1 else 's', day['date']))
            cells[weekday] = {'date': day['date'], 'count': count, 'level': min(4, max(0, int(day.get('level') or 0))),
                              'label': label}
            if d.month != last_month and d.day <= 7:
                months.append({'column': index + 1,
                               'label': '{}月'.format(d.month) if is_chinese_page else MONTHS_EN[d.month - 1]})
                last_month = d.month
        columns.append(cells)
    if months and months[0]['column'] == 1 and len(months) > 1 and months[1]['column'] <= 3:
        months.pop(0)  # avoid overlapping labels when the year starts late in a month
    return {
        'total': int((data or {}).get('total') or 0),
        'weeks': columns,
        'week_count': len(columns),
        'months': months,
    }


def _build_home_context(request=None):
    cards_per_page = SystemConfig.get_cards_per_page()
    is_chinese_page = False
    if request is not None:
        path = getattr(request, 'path', '') or ''
        is_chinese_page = path.startswith('/zh-hans/') or path.startswith('/zh-cn/')
    profile = Profile.objects.filter(is_active=True, is_draft=False).first()
    publications_qs = (
        Publication.objects.filter(is_active=True, is_draft=False)
        .prefetch_related(Prefetch('files', queryset=PublicationFile.objects.filter(is_active=True).order_by('order', 'id')))
        .order_by('-order', '-year')
    )
    research_qs = Research.objects.filter(is_active=True, is_draft=False).order_by('-order')
    news_qs = News.objects.filter(is_active=True, is_draft=False).order_by('-order', '-display_time')
    sections = Section.objects.filter(is_active=True, is_draft=False).prefetch_related('items').order_by('-order')
    footer_items = SystemConfig.get_footer_items()

    pub_page_num = request.GET.get('pub_page', '1') if request else '1'
    research_page_num = request.GET.get('research_page', '1') if request else '1'
    news_page_num = request.GET.get('news_page', '1') if request else '1'

    publications_paginator = Paginator(publications_qs, cards_per_page)
    research_paginator = Paginator(research_qs, cards_per_page)
    news_paginator = Paginator(news_qs, cards_per_page)

    publications_page = _safe_page(publications_paginator, pub_page_num)
    research_page = _safe_page(research_paginator, research_page_num)
    news_page = _safe_page(news_paginator, news_page_num)

    github_repos = GitHubRepository.objects.none()
    github_calendar = None
    if profile and profile.github_username:
        github_repos = GitHubRepository.objects.filter(profile=profile, is_visible=True).order_by('-order', '-pushed_at')
        github_calendar = _github_calendar(profile.github_contributions, is_chinese_page)
    github_page = _safe_page(Paginator(github_repos, cards_per_page),
                             request.GET.get('gh_page', '1') if request else '1')
    for repo in github_page.object_list:
        repo.language_color = LANGUAGE_COLORS.get(repo.language, '#8b949e')

    has_contact_data = bool(
        profile and (
            profile.get_display_address() or profile.email or profile.phone or profile.orcid_id or
            profile.google_scholar_id or profile.github_username or
            profile.researchgate_url or profile.linkedin_url
        )
    )

    visible_sections = []
    for section in sections:
        all_items = [
            item for item in section.items.all()
            if item.is_active and not item.is_draft and (item.get_display_content() or item.get_display_title())
        ]
        if all_items:
            sec_page_num = request.GET.get('sec_{}_page'.format(section.id), '1') if request else '1'
            sec_paginator = Paginator(all_items, cards_per_page)
            section.visible_items_page = _safe_page(sec_paginator, sec_page_num)
            section.visible_items = section.visible_items_page.object_list
            visible_sections.append(section)

    return {
        'profile': profile,
        'is_chinese_page': is_chinese_page,
        'publications': publications_page.object_list,
        'research_list': research_page.object_list,
        'news_list': news_page.object_list,
        'publications_page': publications_page,
        'research_page': research_page,
        'news_page': news_page,
        'sections': visible_sections,
        'footer_items': footer_items,
        'show_about': bool(profile),
        'show_publications': publications_qs.exists(),
        'show_research': research_qs.exists(),
        'show_news': news_qs.exists(),
        'show_contact': has_contact_data,
        'show_custom_sections': bool(visible_sections),
        'github_page': github_page,
        'github_repos': github_page.object_list,
        'github_calendar': github_calendar,
        'show_github': bool(github_calendar or github_page.paginator.count),
        'cards_per_page': cards_per_page,
        'show_language_switcher': SystemConfig.is_chinese_enabled(),
    }


# Create your views here.
class Index(View):
    def get(self, request):
        return render(request, 'index.html', _build_home_context(request))

    def post(self, request):
        return render(request, 'index.html', _build_home_context(request))


def index(request):
    """Homepage view"""
    context = _build_home_context(request)
    return render(request, 'index.html', context)


def publication_file_download(request, access_key):
    publication_file = get_object_or_404(
        PublicationFile.objects.select_related('publication'),
        access_key=access_key,
        is_active=True,
        publication__is_active=True,
        publication__is_draft=False,
    )
    if not publication_file.file:
        raise Http404
    return FileResponse(
        publication_file.file.open('rb'),
        as_attachment=True,
        filename=os.path.basename(publication_file.file.name),
    )


def publication_detail(request, pk):
    publication = get_object_or_404(
        Publication.objects.prefetch_related(
            Prefetch('files', queryset=PublicationFile.objects.filter(is_active=True).order_by('order', 'id'))
        ),
        pk=pk,
        is_active=True,
        is_draft=False,
    )
    context = _build_home_context(request)
    detail_publications = list(
        Publication.objects.filter(is_active=True, is_draft=False)
        .order_by('-order', '-year', '-id')
    )
    current_index = next((idx for idx, item in enumerate(detail_publications) if item.pk == publication.pk), None)
    context['publication'] = publication
    context['previous_publication'] = detail_publications[current_index - 1] if current_index and current_index > 0 else None
    context['next_publication'] = (
        detail_publications[current_index + 1]
        if current_index is not None and current_index + 1 < len(detail_publications)
        else None
    )
    return render(request, 'publication_detail.html', context)


def news_detail(request, pk):
    news = get_object_or_404(News, pk=pk, is_active=True, is_draft=False)
    context = _build_home_context(request)
    detail_news = list(
        News.objects.filter(is_active=True, is_draft=False)
        .order_by('-order', '-display_time', '-id')
    )
    current_index = next((idx for idx, item in enumerate(detail_news) if item.pk == news.pk), None)
    context['news'] = news
    context['previous_news'] = detail_news[current_index - 1] if current_index and current_index > 0 else None
    context['next_news'] = detail_news[current_index + 1] if current_index is not None and current_index + 1 < len(detail_news) else None
    return render(request, 'news_detail.html', context)


def github_repo_detail(request, pk):
    """Repository detail page: basic info + the root README (shown repositories only)."""
    profile = Profile.objects.filter(is_active=True, is_draft=False).first()
    if profile is None:
        raise Http404
    repos = list(GitHubRepository.objects.filter(profile=profile, is_visible=True).order_by('-order', '-pushed_at'))
    index = next((i for i, r in enumerate(repos) if r.pk == pk), None)
    if index is None:
        raise Http404
    repo = repos[index]
    repo.language_color = LANGUAGE_COLORS.get(repo.language, '#8b949e')
    context = _build_home_context(request)
    context['repo'] = repo
    context['previous_repo'] = repos[index - 1] if index > 0 else None
    context['next_repo'] = repos[index + 1] if index + 1 < len(repos) else None
    return render(request, 'github_repo_detail.html', context)


def section_item_detail(request, pk):
    """Detail page of a custom-section item (only when its detail page is enabled)."""
    item = get_object_or_404(
        SectionItem.objects.select_related('section'),
        pk=pk, enable_detail=True, is_active=True, is_draft=False,
        section__is_active=True, section__is_draft=False,
    )
    context = _build_home_context(request)
    siblings = [
        sibling for sibling in item.section.items.all()  # same order as on the homepage
        if sibling.enable_detail and sibling.is_active and not sibling.is_draft
    ]
    index = next((i for i, sibling in enumerate(siblings) if sibling.pk == item.pk), None)
    context['item'] = item
    context['section_obj'] = item.section
    context['previous_item'] = siblings[index - 1] if index else None
    context['next_item'] = siblings[index + 1] if index is not None and index + 1 < len(siblings) else None
    return render(request, 'section_item_detail.html', context)


def research_detail(request, pk):
    research = get_object_or_404(Research, pk=pk, is_active=True, is_draft=False)
    context = _build_home_context(request)
    detail_research = list(
        Research.objects.filter(is_active=True, is_draft=False)
        .order_by('-order', '-start_date', '-id')
    )
    current_index = next((idx for idx, item in enumerate(detail_research) if item.pk == research.pk), None)
    context['research'] = research
    context['previous_research'] = detail_research[current_index - 1] if current_index and current_index > 0 else None
    context['next_research'] = detail_research[current_index + 1] if current_index is not None and current_index + 1 < len(detail_research) else None
    return render(request, 'research_detail.html', context)

@login_required
@user_passes_test(lambda u: u.is_staff)
def orcid_callback(request):
    """ORCID OAuth callback: store the token on the profile that started the flow.

    The flow is started from the profile's admin page, which saves a random `state`
    and the profile id in the session; a callback without that exact state is refused.
    """
    from . import audit

    pending = request.session.pop(ORCID_OAUTH_SESSION_KEY, None) or {}
    profile_id = pending.get('profile_id')
    fallback = redirect('admin:myHomePage_profile_changelist')

    state = request.GET.get('state', '')
    if not pending.get('state') or not state or not secrets.compare_digest(str(pending['state']), state):
        messages.error(request, _('ORCID authorization could not be verified; please start it again from the profile page.'))
        return fallback

    profile = Profile.objects.filter(pk=profile_id).first()
    if profile is None:
        messages.error(request, _('The profile to authorize no longer exists.'))
        return fallback
    back = redirect('admin:myHomePage_profile_change', profile.pk)

    if 'error' in request.GET:
        error_msg = request.GET.get('error_description', request.GET.get('error', 'Unknown error'))
        logger.error('ORCID authorization error: %s', error_msg)
        messages.error(request, _('ORCID authorization failed: %(error)s') % {'error': error_msg})
        return back

    code = request.GET.get('code')
    if not code:
        messages.error(request, _('No authorization code received from ORCID'))
        return back

    try:
        oauth = ORCIDOAuth(profile)
        # The same language-neutral callback URL that was sent to ORCID.
        redirect_uri = request.build_absolute_uri('/orcid/callback/')
        access_token = oauth.get_access_token(code, redirect_uri)
        if not access_token:
            raise ValueError(_('ORCID did not return an access token'))
        profile.orcid_access_token = access_token
        profile.orcid_authorized_at = timezone.now()
        profile.save(update_fields=['orcid_access_token', 'orcid_authorized_at'])
        audit.record('object_change', object_repr='Profile: {}'.format(profile), message='ORCID authorized')
        messages.success(request, _('Successfully obtained ORCID access token'))
    except ValueError as e:
        logger.error('Failed to get access token: %s', str(e))
        messages.error(request, str(e))
    except Exception as e:
        logger.error('Unexpected error during ORCID callback: %s', str(e))
        messages.error(request, _('An unexpected error occurred during ORCID authorization'))
    return back

@login_required
@user_passes_test(lambda u: u.is_staff)
def user_management(request):
    users = User.objects.all().select_related('profile')
    groups = Group.objects.all()
    
    context = {
        'users': users,
        'groups': groups,
    }
    return render(request, 'admin/user_management.html', context)


def rsa_public_key(request):
    from .security import get_public_key_spki_b64
    return JsonResponse({"spki_b64": get_public_key_spki_b64()})


def media_file_access(request, access_key):
    try:
        media_file = MediaFile.objects.get(access_key=access_key)
    except MediaFile.DoesNotExist:
        raise Http404

    if not media_file.is_active:
        user = getattr(request, 'user', None)
        if not (user and user.is_authenticated and user.is_staff):
            return render(request, '403.html', status=403)

    if not media_file.file:
        raise Http404

    rel_path = media_file.file.name
    if not rel_path.startswith('markdown_assets/'):
        raise Http404
    return static_serve(request, rel_path.replace('markdown_assets/', '', 1), document_root=os.path.join(settings.MEDIA_ROOT, 'markdown_assets'))


def media_asset_access(request, path):
    rel_name = 'markdown_assets/' + path
    try:
        media_file = MediaFile.objects.get(file=rel_name)
    except MediaFile.DoesNotExist:
        raise Http404

    if not media_file.is_active:
        user = getattr(request, 'user', None)
        if not (user and user.is_authenticated and user.is_staff):
            return render(request, '403.html', status=403)

    return static_serve(request, path, document_root=os.path.join(settings.MEDIA_ROOT, 'markdown_assets'))

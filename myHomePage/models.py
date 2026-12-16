from django.db import models
from django.contrib.auth.models import User
from django.core.validators import MinValueValidator, MaxValueValidator
from django.core.exceptions import ValidationError
from django.utils.translation import gettext_lazy as _
from django.utils.translation import get_language
from django.utils import timezone
from django.utils.html import escape
from django.utils.safestring import mark_safe
import markdown
from .markdown_render import render_markdown
import hashlib
import secrets
from .crypto_fields import EncryptedTextField
import re
import json


FOOTER_HREF_PREFIXES = ('http://', 'https://', 'mailto:', 'tel:', '/', '#')
FOOTER_ICON_CLASS_RE = re.compile(r'^[a-z][a-z0-9-]*(?: [a-z][a-z0-9-]*){0,5}$')
FOOTER_ICON_URL_PREFIXES = ('http://', 'https://', '/')


def is_safe_footer_href(href):
    """Footer links may be web, mail, phone, site-relative or anchor links (no javascript:)."""
    if not href:
        return True
    if any(ch.isspace() for ch in href) or href.startswith('//'):
        return False
    return href.lower().startswith(FOOTER_HREF_PREFIXES)


def footer_icon_type(icon):
    """Return 'class' for Font Awesome classes, 'image' for an image URL, '' otherwise."""
    if not icon:
        return ''
    if FOOTER_ICON_CLASS_RE.match(icon):
        return 'class'
    if (icon.lower().startswith(FOOTER_ICON_URL_PREFIXES) and not icon.startswith('//')
            and not any(ch.isspace() or ch in '"\'<>' for ch in icon)):
        return 'image'
    return ''


def _use_zh_content():
    lang = (get_language() or '').lower()
    try:
        return SystemConfig.is_chinese_enabled() and lang.startswith('zh')
    except Exception:
        return lang.startswith('zh')

class Profile(models.Model):
    """用户个人资料模型"""
    user = models.OneToOneField(User, on_delete=models.CASCADE)
    display_name = models.CharField(_('Display Name'), max_length=100, help_text=_('Name to be displayed on the homepage'), default='')
    title = models.CharField(max_length=100)
    institution = models.CharField(max_length=200)
    bio = models.TextField()
    bio_zh = models.TextField(_('Bio (Chinese)'), blank=True, default='')
    profile_image = models.ImageField(upload_to='profile_images/', null=True, blank=True)
    is_active = models.BooleanField(_('Active'), default=True)
    is_draft = models.BooleanField(_('Draft'), default=False)
    order = models.IntegerField(_('Order'), default=0)
    
    # 联系方式
    email = models.EmailField(blank=True)
    phone = models.CharField(max_length=20, blank=True)
    address = models.TextField(blank=True)
    address_zh = models.TextField(_('Address (Chinese)'), blank=True, default='')
    
    # 学术档案链接
    orcid_id = models.CharField(max_length=50, blank=True, help_text="ORCID ID (e.g., 0000-0000-0000-0000)")
    google_scholar_id = models.CharField(max_length=100, blank=True, help_text="Google Scholar ID")
    github_username = models.CharField(max_length=100, blank=True, help_text="GitHub Username")
    researchgate_url = models.URLField(blank=True, help_text="ResearchGate Profile URL")
    linkedin_url = models.URLField(blank=True, help_text="LinkedIn Profile URL")
    
    # API credentials (per profile; edited next to each platform's ID in the admin)
    orcid_client_id = models.CharField(_('ORCID Client ID'), max_length=200, blank=True, default='')
    # Secrets are encrypted at rest (crypto_fields.EncryptedTextField).
    orcid_client_secret = EncryptedTextField(_('ORCID Client Secret'), blank=True, default='')
    orcid_access_token = EncryptedTextField(_('ORCID Access Token'), blank=True, default='')
    orcid_authorized_at = models.DateTimeField(_('ORCID Authorized At'), null=True, blank=True)
    github_token = EncryptedTextField(_('GitHub Token'), blank=True, default='')
    linkedin_token = EncryptedTextField(_('LinkedIn Token'), blank=True, default='')

    # 自动同步设置
    auto_sync_orcid = models.BooleanField(default=False, help_text=_("Automatically sync publications from ORCID"))
    auto_sync_google_scholar = models.BooleanField(default=False, help_text=_("Automatically sync publications from Google Scholar"))
    last_sync_time = models.DateTimeField(null=True, blank=True)
    # GitHub (public repositories + contribution heatmap, see services.GitHubService)
    auto_sync_github = models.BooleanField(_('Auto-sync GitHub'), default=False)
    github_synced_at = models.DateTimeField(_('GitHub synced at'), null=True, blank=True)
    github_contributions = models.JSONField(_('GitHub contributions'), default=dict, blank=True)
    
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        verbose_name = _('Profile')
        verbose_name_plural = _('Profiles')
        ordering = ['order', '-created_at']

    def __str__(self):
        """返回原始显示名称，用于管理界面显示"""
        return self.display_name or self.user.get_full_name() or self.user.username
    
    def get_formatted_bio(self):
        """Convert markdown bio to safe HTML (raw HTML is escaped)."""
        content = self.get_display_bio()
        if not content:
            return ''
        return render_markdown(content)

    def get_display_bio(self):
        if _use_zh_content() and self.bio_zh:
            return self.bio_zh
        return self.bio

    def get_display_address(self):
        if _use_zh_content() and self.address_zh:
            return self.address_zh
        return self.address
    
    def get_institutions(self):
        """获取机构列表，每个机构独占一行"""
        if not self.institution:
            return []
        return [inst.strip() for inst in self.institution.split(';') if inst.strip()]
    
    def get_display_names(self):
        """获取显示名称列表"""
        if not self.display_name:
            return []
        return [name.strip() for name in self.display_name.split(';') if name.strip()]
    
    def get_formatted_display_name(self):
        """获取格式化后的显示名称，英文名在前，其他名称在括号中"""
        names = self.get_display_names()
        if not names:
            return self.user.get_full_name() or self.user.username
        
        # 尝试找到英文名（假设英文名只包含英文字母和空格）
        english_name = None
        other_names = []
        
        for name in names:
            # 检查是否包含非英文字符
            if any(not c.isascii() for c in name):
                other_names.append(name)
            else:
                english_name = name
        
        if not english_name and names:
            english_name = names[0]
            other_names = names[1:]
        
        if other_names:
            return f"{english_name} ({', '.join(other_names)})"
        return english_name
    
    def get_html_title(self):
        """获取HTML标题"""
        return self.display_name or self.user.get_full_name() or self.user.username
    
    def get_admin_display_name(self):
        """获取管理界面显示名称"""
        return self.display_name or self.user.get_full_name() or self.user.username
        
    def get_orcid_url(self):
        """获取ORCID完整URL"""
        if self.orcid_id:
            return f"https://orcid.org/{self.orcid_id}"
        return None
        
    def get_google_scholar_url(self):
        """获取Google Scholar完整URL"""
        if self.google_scholar_id:
            return f"https://scholar.google.com/citations?user={self.google_scholar_id}"
        return None
        
    def get_github_url(self):
        """获取GitHub完整URL"""
        if self.github_username:
            return f"https://github.com/{self.github_username}"
        return None

class Publication(models.Model):
    """Publication model"""
    title = models.CharField(_('Title'), max_length=500)
    authors = models.TextField(_('Authors'))
    journal = models.CharField(_('Journal'), max_length=500)
    year = models.IntegerField(_('Year'), null=True, blank=True)
    month = models.IntegerField(_('Month'), null=True, blank=True, 
        validators=[MinValueValidator(1), MaxValueValidator(12)],
        help_text=_('Month (1-12)'))
    day = models.IntegerField(_('Day'), null=True, blank=True,
        validators=[MinValueValidator(1), MaxValueValidator(31)],
        help_text=_('Day (1-31)'))
    doi = models.CharField(_('DOI'), max_length=100, null=True, blank=True, default=None)
    url = models.URLField(_('URL'), blank=True)
    enable_detail = models.BooleanField(_('Enable Detail Page'), default=False)
    detail_content = models.TextField(_('Detail Content'), blank=True, default='')
    detail_content_zh = models.TextField(_('Detail Content (Chinese)'), blank=True, default='')
    is_active = models.BooleanField(_('Active'), default=True)
    is_draft = models.BooleanField(_('Draft'), default=False)
    order = models.IntegerField(_('Order'), default=0)
    image = models.ImageField(_('Image'), upload_to='publication_images/', blank=True, null=True)
    stretch_image = models.BooleanField(
        _('Stretch Image'), default=True,
        help_text=_('Homepage card: fill the fixed 4:3 image area (cropped around the centre). '
                    'Off: show the whole picture at the card width.'),
    )
    display_time = models.DateTimeField(_('Display Time'), default=timezone.now)
    created_at = models.DateTimeField(_('Created at'), auto_now_add=True)
    updated_at = models.DateTimeField(_('Updated at'), auto_now=True)
    
    # Author metadata
    highlighted_authors = models.TextField(_('Highlighted Authors'), blank=True,
        help_text=_('Comma-separated list of author names to be highlighted'))
    corresponding_authors = models.TextField(_('Corresponding Authors'), blank=True,
        help_text=_('Comma-separated list of corresponding author names'))
    bibtex_key = models.CharField(_('BibTeX Key'), max_length=200, blank=True, unique=True)
    raw_bibtex = models.TextField(_('Raw BibTeX'), blank=True)
    bibtex_type = models.CharField(_('BibTeX Type'), max_length=50, blank=True)
    date = models.DateField(_('Publication Date'), null=True, blank=True)
    keywords = models.TextField(_('Keywords'), blank=True, help_text=_('Keywords separated by commas'))

    class Meta:
        ordering = ['-order', '-year']
        verbose_name = _('Publication')
        verbose_name_plural = _('Publications')

    def __str__(self):
        return self.title

    def get_formatted_authors(self):
        """Render authors safely and only inject controlled markup tags."""
        if not self.authors:
            return ''

        author_list = [a.strip() for a in self.authors.split(' and ') if a.strip()]
        highlighted = {a.strip() for a in self.highlighted_authors.split(';') if a.strip()} if self.highlighted_authors else set()
        corresponding = {a.strip() for a in self.corresponding_authors.split(';') if a.strip()} if self.corresponding_authors else set()

        global_highlighted = set()
        try:
            global_highlighted = {a.strip() for a in SystemConfig.get_highlighted_authors().split(';') if a.strip()}
        except Exception:
            pass
        highlighted |= global_highlighted

        rendered = []
        for author in author_list:
            display_name = escape(author)
            if author in highlighted:
                display_name = f'<strong>{display_name}</strong>'
            if author in corresponding:
                display_name = f'{display_name}<sup>*</sup>'
            rendered.append(display_name)

        return mark_safe(' and '.join(rendered))

    def get_active_files(self):
        cached = getattr(self, '_prefetched_objects_cache', {}).get('files')
        if cached is not None:
            return [item for item in cached if item.is_active]
        return self.files.filter(is_active=True).order_by('order', 'id')

    def get_display_detail_content(self):
        if _use_zh_content() and self.detail_content_zh:
            return self.detail_content_zh
        return self.detail_content

    def get_formatted_detail_content(self):
        content = self.get_display_detail_content()
        if not content:
            return ''
        return render_markdown(content)

    def get_info_summary_markdown(self):
        lines = [
            '### {}'.format(self.title),
            '',
            '- **Authors:** {}'.format(self.authors or '-'),
            '- **Venue:** {}'.format(self.journal or '-'),
        ]
        if self.year:
            lines.append('- **Year:** {}'.format(self.year))
        if self.date:
            lines.append('- **Publication date:** {}'.format(self.date))
        if self.doi:
            lines.append('- **DOI:** {}'.format(self.doi))
        if self.url:
            lines.append('- **URL:** {}'.format(self.url))
        if self.keywords:
            lines.append('- **Keywords:** {}'.format(self.keywords))
        return '\n'.join(lines)

    def get_formatted_detail_or_summary(self):
        if self.enable_detail and self.get_display_detail_content():
            return self.get_formatted_detail_content()
        return render_markdown(self.get_info_summary_markdown())


class PublicationFile(models.Model):
    """Downloadable files attached to a publication."""
    PDF = 'PDF'
    SLIDES = 'Slides'
    CODE = 'Code'
    DATA = 'Data'
    SUPPLEMENT = 'Supplement'
    OTHER = 'Other'
    DISPLAY_CHOICES = (
        (PDF, 'PDF'),
        (SLIDES, 'Slides'),
        (CODE, 'Code'),
        (DATA, 'Data'),
        (SUPPLEMENT, 'Supplement'),
        (OTHER, 'Other'),
    )

    publication = models.ForeignKey(Publication, on_delete=models.CASCADE, related_name='files', verbose_name=_('Publication'))
    file = models.FileField(_('File'), upload_to='publication_files/', blank=True, null=True)
    url = models.URLField(_('URL'), max_length=500, blank=True, default='')
    display_text = models.CharField(_('Display Text'), max_length=80, choices=DISPLAY_CHOICES, default=PDF)
    custom_display_text = models.CharField(_('Custom Display Text'), max_length=80, blank=True, default='')
    access_key = models.CharField(max_length=64, unique=True, db_index=True, blank=True, default='')
    is_active = models.BooleanField(_('Active'), default=True)
    order = models.IntegerField(_('Order'), default=0)
    created_at = models.DateTimeField(_('Created at'), auto_now_add=True)
    updated_at = models.DateTimeField(_('Updated at'), auto_now=True)

    class Meta:
        verbose_name = _('Publication File')
        verbose_name_plural = _('Publication Files')
        ordering = ['order', 'id']

    def __str__(self):
        return self.get_display_text()

    def get_display_text(self):
        return self.custom_display_text or self.display_text or self.PDF

    def get_download_url(self):
        if self.url:
            return self.url
        if not self.access_key:
            return ''
        return '/publication-file/{}/'.format(self.access_key)

    def is_url_item(self):
        return bool(self.url)

    def clean(self):
        super().clean()
        if not self.file and not self.url:
            raise ValidationError(_('Please provide either a file or a URL.'))

    def save(self, *args, **kwargs):
        if not self.access_key:
            # 256 random bits from the OS CSPRNG (64 hex chars, same shape as before).
            candidate = secrets.token_hex(32)
            while PublicationFile.objects.filter(access_key=candidate).exists():
                candidate = secrets.token_hex(32)
            self.access_key = candidate
        super().save(*args, **kwargs)

class Research(models.Model):
    """Research project model."""
    title = models.CharField(max_length=200)
    title_zh = models.CharField(_('Title (Chinese)'), max_length=200, blank=True, default='')
    summary = models.TextField(_('Summary'), blank=True, default='', help_text=_('Maximum 500 words.'))
    summary_zh = models.TextField(_('Summary (Chinese)'), blank=True, default='', help_text=_('Maximum 500 words.'))
    description = models.TextField()
    description_zh = models.TextField(_('Description (Chinese)'), blank=True, default='')
    enable_detail = models.BooleanField(_('Enable Detail Page'), default=False)
    start_date = models.DateField()
    end_date = models.DateField(blank=True, null=True)
    is_current = models.BooleanField(default=False)
    is_active = models.BooleanField(_('Active'), default=True)
    is_draft = models.BooleanField(_('Draft'), default=False)
    order = models.IntegerField(_('Order'), default=0)
    image = models.ImageField(upload_to='research_images/', blank=True, null=True)
    stretch_image = models.BooleanField(
        _('Stretch Image'), default=True,
        help_text=_('Homepage card: fill the fixed 4:3 image area (cropped around the centre). '
                    'Off: show the whole picture at the card width.'),
    )
    display_time = models.DateTimeField(_('Display Time'), default=timezone.now)
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        verbose_name = _('Research')
        verbose_name_plural = _('Researches')
        ordering = ['order', '-start_date']

    def __str__(self):
        return self.title

    def get_display_title(self):
        if _use_zh_content() and self.title_zh:
            return self.title_zh
        return self.title

    def get_display_description(self):
        if _use_zh_content() and self.description_zh:
            return self.description_zh
        return self.description

    def get_display_summary(self):
        if _use_zh_content() and self.summary_zh:
            return self.summary_zh
        if self.summary:
            return self.summary
        return News._truncate_summary(self.get_display_description(), 300)

    def get_formatted_description(self):
        description = self.get_display_description()
        if not description:
            return ''
        return render_markdown(description)

    def get_formatted_summary(self):
        summary = self.get_display_summary()
        if not summary:
            return ''
        return render_markdown(summary)

    def clean(self):
        super().clean()
        errors = {}
        for field_name in ('summary', 'summary_zh'):
            value = getattr(self, field_name, '') or ''
            tokens = re.findall(r'[\u4e00-\u9fff]|[A-Za-z0-9]+', value)
            if len(tokens) > 500:
                errors[field_name] = _('Summary must not exceed 500 words.')
        if errors:
            raise ValidationError(errors)

class SystemConfig(models.Model):
    """系统配置模型"""
    CATEGORY_CHOICES = [
        ('enable_chinese', _('Enable Chinese')),
        ('cards_per_page', _('Cards Per Page')),
        ('items_per_page', _('Items Per Page')),
        ('scholar_proxy', _('Google Scholar Proxy')),
        ('sync_interval', _('Sync Interval')),
        ('highlighted_authors', _('Highlighted Authors')),
        ('footer_items', _('Footer Items')),
        ('resource_log_retention_hours', _('Resource Log Retention Hours')),
        ('audit_log_retention_days', _('Audit Log Retention Days')),
        ('iframe_allowed_hosts', _('Iframe Allowed Hosts')),
    ]
    
    category = models.CharField(max_length=50, choices=CATEGORY_CHOICES, verbose_name=_('Category'))
    value = models.TextField(verbose_name=_('Value'), blank=True, default='')
    description = models.TextField(verbose_name=_('Description'), blank=True, help_text=_('Description of this configuration'))
    is_active = models.BooleanField(default=True, verbose_name=_('Is Active'))
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        verbose_name = _('System Configuration')
        verbose_name_plural = _('System Configurations')
        ordering = ['category', 'created_at']

    def get_category_label(self):
        lang = (get_language() or '').lower()
        if lang.startswith('zh'):
            zh_labels = {
                'enable_chinese': '启用中文',
                'cards_per_page': '每页卡片数',
                'items_per_page': '后台列表每页条数',
                'scholar_proxy': 'Google Scholar 代理',
                'sync_interval': '同步间隔',
                'highlighted_authors': '高亮作者',
                'footer_items': '页脚显示项',
                'resource_log_retention_hours': '\u8d44\u6e90\u76d1\u63a7\u65e5\u5fd7\u4fdd\u7559\u65f6\u957f',
                'audit_log_retention_days': '审计日志保留天数',
                'iframe_allowed_hosts': 'iframe 允许的域名',
            }
            return zh_labels.get(self.category, self.category)
        return self.get_category_display()

    def __str__(self):
        return f"{self.get_category_label()}: {self.value}"

    @classmethod
    def get_value(cls, category, default=None):
        """Get configuration value"""
        try:
            return cls.objects.get(category=category, is_active=True).value
        except cls.DoesNotExist:
            return default

    @classmethod
    def set_value(cls, category, value, description=''):
        """Set configuration value"""
        config, created = cls.objects.update_or_create(
            category=category,
            defaults={
                'value': value,
                'description': description,
                'is_active': True
            }
        )
        return config

    @classmethod
    def get_sync_interval_hours(cls):
        """Get synchronization interval (hours)"""
        try:
            return float(cls.get_value('sync_interval', 24))
        except (ValueError, TypeError):
            return 24.0  # Default 24 hours

    @classmethod
    def get_sync_interval_seconds(cls):
        """Get synchronization interval (seconds)"""
        return int(cls.get_sync_interval_hours() * 3600)

    @classmethod
    def get_scholar_proxy(cls):
        """Get Google Scholar proxy"""
        return cls.get_value('scholar_proxy', '')

    @classmethod
    def get_highlighted_authors(cls):
        return cls.get_value('highlighted_authors', '')

    @classmethod
    def get_footer_items(cls):
        """
        Parse footer item configuration from JSON.
        Expected base format:
        {
            "item": {"content": "...", "href": "..."}
        }
        Also supports a list in "item" for multiple entries.
        """
        raw = cls.get_value('footer_items', '')
        if not raw:
            return []

        try:
            import json
            data = json.loads(raw)
        except Exception:
            return []

        item_data = data.get('item')
        if isinstance(item_data, dict):
            item_data = [item_data]
        if not isinstance(item_data, list):
            return []

        items = []
        for entry in item_data:
            if not isinstance(entry, dict):
                continue
            content = str(entry.get('content', '')).strip()
            href = str(entry.get('href', '')).strip()
            icon = str(entry.get('icon', '')).strip()
            if not content:
                continue
            # Values are validated on save; re-check here so legacy or hand-edited
            # rows can never render an unsafe link or icon.
            if not is_safe_footer_href(href):
                href = ''
            icon_type = footer_icon_type(icon)
            items.append({
                'content': content,
                'href': href,
                'icon': icon if icon_type else '',
                'icon_type': icon_type,
            })
        return items

    @classmethod
    def is_chinese_enabled(cls):
        value = str(cls.get_value('enable_chinese', '1')).strip().lower()
        return value not in ('0', 'false', 'off', 'no')

    @classmethod
    def get_cards_per_page(cls):
        try:
            value = int(float(cls.get_value('cards_per_page', 6)))
            return max(1, value)
        except (ValueError, TypeError):
            return 6

    @classmethod
    def get_items_per_page(cls):
        """Rows per page in every admin list (default 20)."""
        try:
            return min(500, max(1, int(float(cls.get_value('items_per_page', 20)))))
        except (ValueError, TypeError):
            return 20

    @classmethod
    def get_resource_log_retention_hours(cls):
        try:
            value = float(cls.get_value('resource_log_retention_hours', 168))
            return max(1.0, value)
        except (ValueError, TypeError):
            return 168.0

    @classmethod
    def get_audit_log_retention_days(cls):
        try:
            return max(1, int(float(cls.get_value('audit_log_retention_days', 180))))
        except (ValueError, TypeError):
            return 180

    # Video hosts allowed in <iframe> embeds until the setting is edited.
    DEFAULT_IFRAME_ALLOWED_HOSTS = (
        'www.youtube.com', 'youtube.com', 'www.youtube-nocookie.com',
        'player.vimeo.com', 'player.bilibili.com', 'www.bilibili.com',
    )

    @staticmethod
    def parse_host_list(value):
        """Split a host list (lines, commas or spaces) into normalised entries.

        Returns (hosts, invalid). A pasted URL is reduced to its host; "*.example.com"
        stands for every subdomain of example.com.
        """
        import re
        from urllib.parse import urlsplit
        hosts, invalid = [], []
        for raw in re.split(r'[\s,;]+', value or ''):
            entry = raw.strip().lower().rstrip('.')
            if not entry:
                continue
            if '://' in entry:
                entry = urlsplit(entry).hostname or ''
            else:
                entry = entry.split('/', 1)[0].split(':', 1)[0]
            wildcard = entry.startswith('*.')
            name = entry[2:] if wildcard else entry
            if re.fullmatch(r'(?:[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?\.)+[a-z]{2,63}', name or ''):
                if entry not in hosts:
                    hosts.append(entry)
            else:
                invalid.append(raw.strip())
        return hosts, invalid

    @classmethod
    def get_iframe_allowed_hosts(cls):
        """Hosts whose https pages may be embedded with <iframe> in Markdown content.

        No configuration row yet: the defaults. An empty (or inactive) value: no iframes.
        """
        row = cls.objects.filter(category='iframe_allowed_hosts').first()
        if row is None:
            return list(cls.DEFAULT_IFRAME_ALLOWED_HOSTS)
        if not row.is_active:
            return []
        return cls.parse_host_list(row.value)[0]


def _bilingual(en, zh):
    """Label that follows the active language (used where .po entries do not exist)."""
    from django.utils.functional import lazy
    return lazy(lambda: zh if (get_language() or '').lower().startswith('zh') else en, str)()


class AuditLog(models.Model):
    """Unified audit trail: logins, admin data changes and system operations."""

    CATEGORY_LOGIN = 'login'
    CATEGORY_OPERATION = 'operation'
    CATEGORY_SYSTEM = 'system'
    CATEGORY_SECURITY = 'security'
    CATEGORY_CHOICES = [
        (CATEGORY_LOGIN, _bilingual('Login', '登录')),
        (CATEGORY_OPERATION, _bilingual('Operation', '操作')),
        (CATEGORY_SYSTEM, _bilingual('System', '系统')),
        (CATEGORY_SECURITY, _bilingual('Anomaly', '异常')),
    ]

    STATUS_SUCCESS = 'success'
    STATUS_FAILURE = 'failure'
    STATUS_ALERT = 'alert'
    STATUS_CHOICES = [
        (STATUS_SUCCESS, _bilingual('Success', '成功')),
        (STATUS_FAILURE, _bilingual('Failure', '失败')),
        (STATUS_ALERT, _bilingual('Alert', '告警')),
    ]

    ACTION_CHOICES = [
        ('login_success', _bilingual('Login succeeded', '登录成功')),
        ('login_failed', _bilingual('Login failed', '登录失败')),
        ('login_locked', _bilingual('Login locked out', '登录被锁定')),
        ('logout', _bilingual('Logout', '登出')),
        ('object_add', _bilingual('Created', '新增')),
        ('object_change', _bilingual('Changed', '修改')),
        ('object_delete', _bilingual('Deleted', '删除')),
        ('sync', _bilingual('Publication sync', '出版物同步')),
        ('backup_create', _bilingual('Backup created', '新建备份')),
        ('backup_import', _bilingual('Backup imported', '导入备份')),
        ('backup_restore', _bilingual('Backup restored', '恢复备份')),
        ('backup_delete', _bilingual('Backup deleted', '删除备份')),
        ('audit_export', _bilingual('Audit log exported', '导出审计日志')),
        ('audit_prune', _bilingual('Audit log pruned', '清理审计日志')),
        # Anomaly / attack traffic (myHomePage/security_monitor.py)
        ('security_attack', _bilingual('Attack payload', '攻击特征')),
        ('security_probe', _bilingual('Vulnerability probe', '漏洞探测')),
        ('security_scanner', _bilingual('Scanner detected', '扫描工具')),
        ('security_flood', _bilingual('Request flood', '请求过载')),
        ('security_not_found_burst', _bilingual('404 burst', '大量 404')),
        ('security_suspicious', _bilingual('Suspicious request', '可疑请求')),
        ('security_server_error', _bilingual('Server error', '服务器错误')),
    ]

    created_at = models.DateTimeField(_bilingual('Time', '时间'), auto_now_add=True, db_index=True)
    category = models.CharField(_bilingual('Category', '分类'), max_length=20, choices=CATEGORY_CHOICES, db_index=True)
    action = models.CharField(_bilingual('Action', '动作'), max_length=40, choices=ACTION_CHOICES, db_index=True)
    status = models.CharField(_bilingual('Result', '结果'), max_length=10, choices=STATUS_CHOICES,
                              default=STATUS_SUCCESS, db_index=True)
    user = models.ForeignKey(User, verbose_name=_bilingual('User', '用户'), null=True, blank=True,
                             on_delete=models.SET_NULL, related_name='+')
    username = models.CharField(_bilingual('Username', '用户名'), max_length=150, blank=True, db_index=True)
    ip_address = models.GenericIPAddressField(_bilingual('IP address', 'IP 地址'), null=True, blank=True)
    user_agent = models.CharField(_bilingual('User agent', '浏览器'), max_length=300, blank=True)
    path = models.CharField(_bilingual('Request path', '请求路径'), max_length=300, blank=True)
    object_repr = models.CharField(_bilingual('Object', '对象'), max_length=200, blank=True)
    message = models.TextField(_bilingual('Details', '详情'), blank=True)
    # Anomaly rows merge repeats from the same source: how often, and when last seen.
    hits = models.PositiveIntegerField(_bilingual('Hits', '次数'), default=1)
    last_seen_at = models.DateTimeField(_bilingual('Last seen', '最近一次'), null=True, blank=True)

    class Meta:
        verbose_name = _bilingual('Audit Log', '审计日志')
        verbose_name_plural = _bilingual('Audit Logs', '日志审计')
        ordering = ['-created_at']
        indexes = [models.Index(fields=['category', '-created_at'])]

    def __str__(self):
        return '{} {} {}'.format(self.created_at, self.action, self.username)


class ResourceMetricLog(models.Model):
    """Historical samples collected by the system resource monitor."""
    created_at = models.DateTimeField(_('Created at'), default=timezone.now, db_index=True)
    cpu_percent = models.FloatField(_('CPU Percent'), null=True, blank=True)
    memory_percent = models.FloatField(_('Memory Percent'), null=True, blank=True)
    memory_total = models.BigIntegerField(_('Memory Total'), null=True, blank=True)
    memory_used = models.BigIntegerField(_('Memory Used'), null=True, blank=True)
    memory_available = models.BigIntegerField(_('Memory Available'), null=True, blank=True)
    disk_percent = models.FloatField(_('Disk Percent'), null=True, blank=True)
    disk_total = models.BigIntegerField(_('Disk Total'), null=True, blank=True)
    disk_used = models.BigIntegerField(_('Disk Used'), null=True, blank=True)
    disk_free = models.BigIntegerField(_('Disk Free'), null=True, blank=True)
    network_sent = models.BigIntegerField(_('Network Sent'), null=True, blank=True)
    network_received = models.BigIntegerField(_('Network Received'), null=True, blank=True)
    upload_speed = models.FloatField(_('Upload Speed'), null=True, blank=True)
    download_speed = models.FloatField(_('Download Speed'), null=True, blank=True)
    process_memory_rss = models.BigIntegerField(_('Process Memory RSS'), null=True, blank=True)
    process_threads = models.IntegerField(_('Process Threads'), null=True, blank=True)

    class Meta:
        verbose_name = _('Resource Metric Log')
        verbose_name_plural = _('Resource Metric Logs')
        ordering = ['-created_at']

    def __str__(self):
        return '{} CPU={} MEM={}'.format(self.created_at, self.cpu_percent, self.memory_percent)


class AIConfig(models.Model):
    """Configuration for LLM providers used by admin assistance features."""
    OPENAI = 'openai'
    OPENAI_COMPATIBLE = 'openai_compatible'
    GLM_BIGMODEL = 'glm_bigmodel'
    DEEPSEEK = 'deepseek'
    SCNET_QWEN = 'scnet_qwen'
    SCNET_MINIMAX = 'scnet_minimax'
    PROVIDER_CHOICES = (
        (OPENAI, 'OpenAI Official'),
        (OPENAI_COMPATIBLE, 'OpenAI Compatible'),
        (GLM_BIGMODEL, 'GLM BigModel'),
        (DEEPSEEK, 'DeepSeek'),
        (SCNET_QWEN, 'SCNet Qwen'),
        (SCNET_MINIMAX, 'SCNet MiniMax'),
    )

    name = models.CharField(_('Name'), max_length=100, unique=True)
    provider = models.CharField(_('Provider'), max_length=100, choices=PROVIDER_CHOICES, blank=True, default=OPENAI_COMPATIBLE)
    base_url = models.URLField(_('Base URL'), max_length=500, blank=True, default='')
    api_key = EncryptedTextField(_('API Key'), blank=True, default='')  # encrypted at rest
    model_name = models.CharField(_('Model'), max_length=200, blank=True, default='')
    config_json = models.TextField(_('Configuration JSON'), blank=True, default='')
    # Empty = ai_services.DEFAULT_SYSTEM_PROMPT. The JSON output contract required by a
    # task is appended by the caller and cannot be edited here.
    system_prompt = models.TextField(_('System Prompt'), blank=True, default='')
    description = models.TextField(_('Description'), blank=True, default='')
    is_default = models.BooleanField(_('Default'), default=False)
    # Token usage reported by the provider (every call: generations and health checks).
    request_count = models.PositiveIntegerField(_('Requests'), default=0)
    prompt_tokens = models.BigIntegerField(_('Input tokens'), default=0)
    completion_tokens = models.BigIntegerField(_('Output tokens'), default=0)
    total_tokens = models.BigIntegerField(_('Total tokens'), default=0)
    last_used_at = models.DateTimeField(_('Last used'), null=True, blank=True)
    is_active = models.BooleanField(_('Is Active'), default=True)
    last_check_at = models.DateTimeField(_('Last Check At'), null=True, blank=True)
    last_check_ok = models.BooleanField(_('Last Check OK'), null=True, blank=True)
    last_check_message = models.TextField(_('Last Check Message'), blank=True, default='')
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        verbose_name = _('AI Configuration')
        verbose_name_plural = _('AI Configurations')
        ordering = ['-is_default', 'name']

    def __str__(self):
        return self.name

    @classmethod
    def get_default(cls):
        return cls.objects.filter(is_active=True, is_default=True).first() or cls.objects.filter(is_active=True).first()

    @classmethod
    def active_provider_configs(cls):
        return [
            item.to_provider_config()
            for item in cls.objects.filter(is_active=True).order_by('-is_default', 'name')
            if item.is_complete_for_text()
        ]

    def get_extra_config(self):
        if not self.config_json:
            return {}
        try:
            data = json.loads(self.config_json)
        except Exception:
            return {}
        return data if isinstance(data, dict) else {}

    def get_api_base(self):
        base = (self.base_url or '').strip()
        if base:
            return base.rstrip('/')
        defaults = {
            self.OPENAI: 'https://api.openai.com/v1',
            self.OPENAI_COMPATIBLE: 'https://api.openai.com/v1',
            self.GLM_BIGMODEL: 'https://open.bigmodel.cn/api/paas/v4',
            self.DEEPSEEK: 'https://api.deepseek.com',
            self.SCNET_QWEN: 'https://api.scnet.cn/api/llm/v1',
            self.SCNET_MINIMAX: 'https://api.scnet.cn/api/llm/v1',
        }
        return defaults.get(self.provider, '').rstrip('/')

    def get_params(self):
        params = self.get_extra_config()
        return params if params else {'temperature': 0.2}

    def is_complete_for_text(self):
        return bool(self.get_api_base() and self.api_key and self.model_name)

    def to_provider_config(self):
        return {
            'id': self.pk,
            'name': self.name,
            'provider_type': self.provider or self.OPENAI_COMPATIBLE,
            'api_base': self.get_api_base(),
            'api_key': self.api_key or '',
            'model_name': self.model_name or '',
            'params': self.get_params(),
        }

    def set_check_result(self, ok, message=''):
        self.last_check_at = timezone.now()
        self.last_check_ok = bool(ok)
        self.last_check_message = str(message or '')[:2000]
        self.is_active = bool(ok)
        self.save(update_fields=['last_check_at', 'last_check_ok', 'last_check_message', 'is_active', 'updated_at'])

    def clean(self):
        super().clean()
        if self.config_json:
            try:
                payload = json.loads(self.config_json)
            except (ValueError, TypeError):
                raise ValidationError({'config_json': _('AI Configuration value must be valid JSON.')})
            if not isinstance(payload, dict):
                raise ValidationError({'config_json': _('AI Configuration must be a JSON object.')})

class News(models.Model):
    """News model for sharing information"""
    title = models.CharField(_('Title'), max_length=200)
    title_zh = models.CharField(_('Title (Chinese)'), max_length=200, blank=True, default='')
    summary = models.TextField(_('Summary'), blank=True, default='', help_text=_('Maximum 500 words.'))
    summary_zh = models.TextField(_('Summary (Chinese)'), blank=True, default='', help_text=_('Maximum 500 words.'))
    content = models.TextField(_('Content'))
    content_zh = models.TextField(_('Content (Chinese)'), blank=True, default='')
    enable_detail = models.BooleanField(_('Enable Detail Page'), default=False)
    image = models.ImageField(_('Image'), upload_to='news_images/', blank=True, null=True)
    stretch_image = models.BooleanField(
        _('Stretch Image'), default=True,
        help_text=_('Homepage card: fill the fixed 4:3 image area (cropped around the centre). '
                    'Off: show the whole picture at the card width.'),
    )
    display_time = models.DateTimeField(_('Display Time'), default=timezone.now)
    created_at = models.DateTimeField(_('Created at'), auto_now_add=True)
    updated_at = models.DateTimeField(_('Updated at'), auto_now=True)
    is_active = models.BooleanField(_('Active'), default=True)
    is_draft = models.BooleanField(_('Draft'), default=False)
    order = models.IntegerField(_('Order'), default=0)

    class Meta:
        verbose_name = _('News')
        verbose_name_plural = _('News')
        ordering = ['-order', '-display_time']

    def __str__(self):
        return self.title

    def get_display_title(self):
        if _use_zh_content() and self.title_zh:
            return self.title_zh
        return self.title

    def get_display_content(self):
        if _use_zh_content() and self.content_zh:
            return self.content_zh
        return self.content

    def get_display_summary(self):
        if _use_zh_content() and self.summary_zh:
            return self.summary_zh
        if self.summary:
            return self.summary
        return self._truncate_summary(self.get_display_content(), 300)

    def get_formatted_content(self):
        """Convert markdown content to safe HTML (raw HTML is escaped)."""
        content = self.get_display_content()
        if not content:
            return ''
        return render_markdown(content)

    def get_formatted_summary(self):
        summary = self.get_display_summary()
        if not summary:
            return ''
        return render_markdown(summary)

    @staticmethod
    def _truncate_summary(value, limit):
        text = (value or '').strip()
        if not text:
            return ''
        tokens = list(re.finditer(r'[\u4e00-\u9fff]|[A-Za-z0-9]+', text))
        if len(tokens) <= limit:
            return text
        word_count = 0
        for token in tokens:
            word_count += 1
            if word_count == limit:
                summary = text[:token.end()]
                break
        summary = re.sub(r'\s+', ' ', summary).strip()
        return summary.rstrip('.,;:!?，。；：！？') + '...'

    def clean(self):
        super().clean()
        errors = {}
        for field_name in ('summary', 'summary_zh'):
            value = getattr(self, field_name, '') or ''
            tokens = re.findall(r'[\u4e00-\u9fff]|[A-Za-z0-9]+', value)
            if len(tokens) > 500:
                errors[field_name] = _('Summary must not exceed 500 words.')
        if errors:
            raise ValidationError(errors)

class Section(models.Model):
    title = models.CharField(_('Title'), max_length=200)
    title_zh = models.CharField(_('Title (Chinese)'), max_length=200, blank=True, default='')
    order = models.IntegerField(_('Order'), default=0)
    is_active = models.BooleanField(_('Active'), default=True)
    is_draft = models.BooleanField(_('Draft'), default=False)
    display_time = models.DateTimeField(_('Display Time'), default=timezone.now)
    created_at = models.DateTimeField(_('Created at'), auto_now_add=True)
    updated_at = models.DateTimeField(_('Updated at'), auto_now=True)

    class Meta:
        verbose_name = _('Section')
        verbose_name_plural = _('Sections')
        ordering = ['order', '-created_at']

    def __str__(self):
        return self.title

    def get_display_title(self):
        if _use_zh_content() and self.title_zh:
            return self.title_zh
        return self.title



class SectionItem(models.Model):
    section = models.ForeignKey(Section, on_delete=models.CASCADE, related_name='items', verbose_name=_('Section'))
    title = models.CharField(_('Title'), max_length=200, blank=True)
    title_zh = models.CharField(_('Title (Chinese)'), max_length=200, blank=True, default='')
    content = models.TextField(_('Content'))
    content_zh = models.TextField(_('Content (Chinese)'), blank=True, default='')
    is_active = models.BooleanField(_('Active'), default=True)
    is_draft = models.BooleanField(_('Draft'), default=False)
    order = models.IntegerField(_('Order'), default=0)
    enable_detail = models.BooleanField(_('Enable Detail Page'), default=False)
    detail_content = models.TextField(_('Detail Content'), blank=True, default='')
    detail_content_zh = models.TextField(_('Detail Content (Chinese)'), blank=True, default='')
    display_time = models.DateTimeField(_('Display Time'), default=timezone.now)
    created_at = models.DateTimeField(_('Created at'), auto_now_add=True)
    updated_at = models.DateTimeField(_('Updated at'), auto_now=True)

    class Meta:
        verbose_name = _('Section Item')
        verbose_name_plural = _('Section Items')
        ordering = ['order', '-created_at']

    def __str__(self):
        return self.title or self.section.title

    def get_display_title(self):
        if _use_zh_content() and self.title_zh:
            return self.title_zh
        return self.title

    def get_display_content(self):
        if _use_zh_content() and self.content_zh:
            return self.content_zh
        return self.content

    def get_formatted_content(self):
        """Convert markdown content to safe HTML (raw HTML is escaped)."""
        content = self.get_display_content()
        if not content:
            return ''
        return render_markdown(content)

    def get_display_detail_content(self):
        """Detail-page text; falls back to the card content when left empty."""
        if _use_zh_content() and self.detail_content_zh:
            return self.detail_content_zh
        return self.detail_content or self.get_display_content()

    def get_formatted_detail_content(self):
        content = self.get_display_detail_content()
        if not content:
            return ''
        return render_markdown(content)

    def get_card_title(self):
        """Title shown on the card and detail page; falls back to the section title."""
        return self.get_display_title() or self.section.get_display_title()


class GitHubRepository(models.Model):
    """A public GitHub repository of a profile, kept up to date by the GitHub sync.

    Only the display choices (visible / order) are edited in the admin; everything
    else is overwritten by each sync.
    """
    profile = models.ForeignKey(Profile, on_delete=models.CASCADE, related_name='github_repositories')
    repo_id = models.BigIntegerField(_('GitHub ID'), unique=True)
    name = models.CharField(_('Name'), max_length=200)
    full_name = models.CharField(_('Full name'), max_length=300)
    description = models.TextField(_('Description'), blank=True, default='')
    html_url = models.URLField(_('URL'), max_length=500)
    homepage = models.URLField(_('Homepage'), max_length=500, blank=True, default='')
    language = models.CharField(_('Language'), max_length=60, blank=True, default='')
    stars = models.PositiveIntegerField(_('Stars'), default=0)
    forks = models.PositiveIntegerField(_('Forks'), default=0)
    topics = models.JSONField(_('Topics'), default=list, blank=True)
    is_fork = models.BooleanField(_('Fork'), default=False)
    is_archived = models.BooleanField(_('Archived'), default=False)
    pushed_at = models.DateTimeField(_('Last push'), null=True, blank=True)
    default_branch = models.CharField(_('Default branch'), max_length=200, blank=True, default='')
    # Root README (fetched again only after new pushes; rendered + sanitised at sync time)
    readme_name = models.CharField(_('README file'), max_length=200, blank=True, default='')
    readme_text = models.TextField(_('README source'), blank=True, default='')
    readme_html = models.TextField(_('README (rendered)'), blank=True, default='')
    readme_fetched_for = models.DateTimeField(_('README fetched for push'), null=True, blank=True)
    is_visible = models.BooleanField(_('Show on homepage'), default=True)
    order = models.IntegerField(_('Order'), default=0)
    synced_at = models.DateTimeField(_('Synced at'), auto_now=True)

    class Meta:
        verbose_name = _('GitHub Repository')
        verbose_name_plural = _('GitHub Repositories')
        ordering = ['-order', '-pushed_at']

    def __str__(self):
        return self.full_name


class MediaFile(models.Model):
    title = models.CharField(_('Title'), max_length=200)
    file = models.FileField(_('File'), upload_to='markdown_assets/')
    access_key = models.CharField(max_length=64, unique=True, db_index=True, blank=True, default='')
    is_active = models.BooleanField(_('Active'), default=True)
    is_draft = models.BooleanField(_('Draft'), default=False)
    created_at = models.DateTimeField(_('Created at'), auto_now_add=True)
    updated_at = models.DateTimeField(_('Updated at'), auto_now=True)

    class Meta:
        verbose_name = _('Media File')
        verbose_name_plural = _('Media Files')
        ordering = ['-created_at']

    def __str__(self):
        return self.title

    def _build_access_key(self):
        # 256 random bits from the OS CSPRNG (64 hex chars, same shape as before).
        return secrets.token_hex(32)

    def save(self, *args, **kwargs):
        if not self.access_key:
            candidate = self._build_access_key()
            while MediaFile.objects.filter(access_key=candidate).exists():
                candidate = self._build_access_key()
            self.access_key = candidate
        super().save(*args, **kwargs)

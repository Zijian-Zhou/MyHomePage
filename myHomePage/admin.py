from django.contrib import admin
from django.conf import settings
from django.urls import path
from django.http import FileResponse, Http404, HttpResponseRedirect, JsonResponse
from django.core.exceptions import PermissionDenied
from django.contrib import messages
from django.utils.translation import gettext_lazy as _
from django.utils.translation import get_language
from django.utils.html import escape, format_html, format_html_join
from django.urls import reverse
from django.utils import timezone
from datetime import timedelta, datetime
from .models import Profile, Publication, PublicationFile, Research, SystemConfig, ResourceMetricLog, News, Section, SectionItem, MediaFile, AIConfig
from .models import footer_icon_type, is_safe_footer_href
from .models import AuditLog
from .models import GitHubRepository
from . import audit
from . import file_manager as fm
from urllib.parse import urlencode
from .services import sync_publications, ORCIDService, GoogleScholarService, ORCIDOAuth, deduplicate_publications
from .services import ORCID_OAUTH_SESSION_KEY
import secrets
from django.contrib.auth.decorators import user_passes_test
from django.contrib.admin.sites import AdminSite
from django.template.response import TemplateResponse
from django import forms
from django.contrib.auth.models import User, Group
from django.contrib.auth.admin import UserAdmin as DjangoUserAdmin
import bibtexparser
import json
import logging
import os
import platform
import shutil
import markdown
from .markdown_render import render_markdown
from .partial_save import ChangedFieldsOnlyMixin
from django.db.models import Sum
from contextlib import contextmanager
from django.shortcuts import redirect

logger = logging.getLogger(__name__)


def _static_v(path):
    """Cache-busted URL for ModelAdmin Media assets.

    Django passes absolute paths in Media through unchanged, so a query string can be
    appended. The suffix changes with the app version and the file's mtime, so browsers
    (and Nginx's 7-day static cache) pick up edited scripts without manual bumps.
    """
    source = os.path.join(settings.BASE_DIR, 'static', *path.split('/'))
    try:
        stamp = int(os.path.getmtime(source))
    except OSError:
        stamp = 0
    return '{}{}?v={}-{}'.format(settings.STATIC_URL, path, settings.APP_VERSION, stamp)


@contextmanager
def _without_env_proxies():
    proxy_keys = (
        'HTTP_PROXY', 'HTTPS_PROXY', 'ALL_PROXY',
        'http_proxy', 'https_proxy', 'all_proxy',
        'NO_PROXY', 'no_proxy',
    )
    old_values = {key: os.environ.get(key) for key in proxy_keys}
    for key in proxy_keys:
        os.environ.pop(key, None)
    os.environ['NO_PROXY'] = '*'
    os.environ['no_proxy'] = '*'
    try:
        yield
    finally:
        for key in proxy_keys:
            if old_values[key] is None:
                os.environ.pop(key, None)
            else:
                os.environ[key] = old_values[key]


def _is_zh_mode():
    return (get_language() or '').lower().startswith('zh')


def _bilingual_label(en, zh):
    from django.utils.functional import lazy
    return lazy(lambda: zh if _is_zh_mode() else en, str)()


def _category_label_map():
    if _is_zh_mode():
        return {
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
    return {
        'enable_chinese': _('Enable Chinese'),
        'cards_per_page': _('Cards Per Page'),
        'items_per_page': _('Items Per Page'),
        'scholar_proxy': _('Google Scholar Proxy'),
        'sync_interval': _('Sync Interval'),
        'highlighted_authors': _('Highlighted Authors'),
        'footer_items': _('Footer Items'),
        'resource_log_retention_hours': _('Resource Log Retention Hours'),
        'audit_log_retention_days': _('Audit Log Retention Days'),
        'iframe_allowed_hosts': _('Iframe Allowed Hosts'),
    }


def _validate_footer_items_json(value):
    value = (value or '').strip()
    if not value:
        return value
    try:
        payload = json.loads(value)
    except (ValueError, TypeError):
        raise forms.ValidationError(_('Footer Items value must be valid JSON.'))

    item_data = payload.get('item')
    if isinstance(item_data, dict):
        item_data = [item_data]
    if not isinstance(item_data, list) or not item_data:
        raise forms.ValidationError(_('Footer Items must contain "item" as an object or list.'))

    zh = _is_zh_mode()
    normalized = []
    for index, entry in enumerate(item_data, start=1):
        if not isinstance(entry, dict) or not str(entry.get('content', '')).strip():
            raise forms.ValidationError(
                '第 {} 个页脚项缺少显示名称。'.format(index) if zh
                else _('Each footer item must include a non-empty "content".')
            )
        content = str(entry.get('content', '')).strip()
        href = str(entry.get('href', '') or '').strip()
        icon = str(entry.get('icon', '') or '').strip()
        if not is_safe_footer_href(href):
            raise forms.ValidationError(
                '页脚项“{}”的链接无效：仅支持 http(s)://、mailto:、tel:、以 / 开头的站内路径或 # 锚点。'.format(content) if zh
                else 'Footer item "{}" has an invalid link: use http(s)://, mailto:, tel:, a site path starting with /, or a # anchor.'.format(content)
            )
        if icon and not footer_icon_type(icon):
            raise forms.ValidationError(
                '页脚项“{}”的图标无效：请填写 Font Awesome 类名（如 fab fa-github）或图片地址（http(s):// 或 / 开头）。'.format(content) if zh
                else 'Footer item "{}" has an invalid icon: use Font Awesome classes (e.g. fab fa-github) or an image URL (http(s):// or starting with /).'.format(content)
            )
        item = {'content': content}
        if icon:
            item['icon'] = icon
        if href:
            item['href'] = href
        normalized.append(item)
    return json.dumps({'item': normalized}, ensure_ascii=False)



def _footer_editor_labels():
    if _is_zh_mode():
        return {
            'title': '页脚项',
            'hint': '页脚项按顺序显示在版权信息之后。图标可填写 Font Awesome 类名（如 fab fa-github、fas fa-envelope）、图片地址，或点击上传按钮上传图片（PNG/JPG/GIF/WEBP/ICO，≤ 2 MB，自动保存到媒体文件）。',
            'name': '显示名称',
            'icon': '图标',
            'link': '链接',
            'preview': '预览',
            'actions': '操作',
            'name_placeholder': '必填，如 研究组',
            'icon_placeholder': '选填，如 fab fa-github',
            'link_placeholder': '选填，如 https://example.com',
            'add': '添加页脚项',
            'up': '上移',
            'down': '下移',
            'remove': '删除',
            'empty': '暂无页脚项，点击“添加页脚项”新增。',
            'name_required': '请填写所有页脚项的显示名称。',
            'raw_toggle': '编辑原始 JSON',
            'invalid_json': 'JSON 格式无效，请修正后再切换回表格编辑。',
            'upload': '上传图标',
            'uploading': '上传中……',
            'upload_failed': '图标上传失败',
            'upload_too_large': '图标文件不能超过 2 MB。',
        }
    return {
        'title': 'Footer items',
        'hint': 'Items are shown in order after the copyright line. The icon accepts Font Awesome classes (e.g. fab fa-github, fas fa-envelope), an image URL, or an uploaded image (PNG/JPG/GIF/WEBP/ICO, up to 2 MB, saved to Media Files).',
        'name': 'Display name',
        'icon': 'Icon',
        'link': 'Link',
        'preview': 'Preview',
        'actions': 'Actions',
        'name_placeholder': 'Required, e.g. Research Group',
        'icon_placeholder': 'Optional, e.g. fab fa-github',
        'link_placeholder': 'Optional, e.g. https://example.com',
        'add': 'Add footer item',
        'up': 'Move up',
        'down': 'Move down',
        'remove': 'Remove',
        'empty': 'No footer items yet. Click "Add footer item" to create one.',
        'name_required': 'Please fill in the display name of every footer item.',
        'raw_toggle': 'Edit raw JSON',
        'invalid_json': 'The JSON is invalid. Fix it before switching back to the table editor.',
        'upload': 'Upload icon',
        'uploading': 'Uploading...',
        'upload_failed': 'Icon upload failed',
        'upload_too_large': 'The icon must not exceed 2 MB.',
    }


def _validate_ai_config_json(value):
    value = (value or '').strip()
    if not value:
        return value
    try:
        payload = json.loads(value)
    except (ValueError, TypeError):
        raise forms.ValidationError(
            '\u0041\u0049 \u914d\u7f6e\u5fc5\u987b\u662f\u5408\u6cd5 \u004a\u0053\u004f\u004e\u3002'
            if _is_zh_mode()
            else _('AI Configuration value must be valid JSON.')
        )

    if not isinstance(payload, dict):
        raise forms.ValidationError(
            '\u0041\u0049 \u914d\u7f6e\u5fc5\u987b\u662f \u004a\u0053\u004f\u004e \u5bf9\u8c61\u3002'
            if _is_zh_mode()
            else _('AI Configuration must be a JSON object.')
        )

    providers = payload.get('providers')
    if providers is not None:
        if not isinstance(providers, list):
            raise forms.ValidationError(
                '\u0041\u0049 \u914d\u7f6e\u4e2d\u7684 \u0070\u0072\u006f\u0076\u0069\u0064\u0065\u0072\u0073 \u5fc5\u987b\u662f\u6570\u7ec4\u3002'
                if _is_zh_mode()
                else _('AI Configuration providers must be a list.')
            )
        for provider in providers:
            if not isinstance(provider, dict) or not str(provider.get('name', '')).strip():
                raise forms.ValidationError(
                    '\u6bcf\u4e2a \u0041\u0049 \u0070\u0072\u006f\u0076\u0069\u0064\u0065\u0072 \u5fc5\u987b\u5305\u542b\u975e\u7a7a \u006e\u0061\u006d\u0065\u3002'
                    if _is_zh_mode()
                    else _('Each AI provider must include a non-empty name.')
                )
    return value

def _strip_zh_fields(fieldsets):
    cleaned = []
    for title, opts in fieldsets:
        fields = tuple(f for f in opts.get('fields', ()) if not str(f).endswith('_zh'))
        if not fields:
            continue
        copied = dict(opts)
        copied['fields'] = fields
        cleaned.append((title, copied))
    return tuple(cleaned)


def _apply_zh_field_labels(form, label_map):
    if not _is_zh_mode():
        return form
    for field_name, label in label_map.items():
        if field_name in form.base_fields:
            form.base_fields[field_name].label = label
    if 'stretch_image' in form.base_fields:
        form.base_fields['stretch_image'].help_text = (
            '首页卡片：开启时图片按比例填满固定的 4:3 图片区域（超出部分居中裁掉）；'
            '关闭时按卡片宽度完整显示整张图片。'
        )
    return form


def _mark_detail_content(form, en_field, zh_field):
    """Label a detail-page Markdown field pair "Detail Content" and give it a Preview button
    (static/js/admin/markdown_preview.js picks up textareas with data-markdown-preview)."""
    zh = _is_zh_mode()
    labels = {
        en_field: '详情内容' if zh else 'Detail Content',
        zh_field: '详情内容（中文）' if zh else 'Detail Content (Chinese)',
    }
    help_text = (
        '详情页显示的内容，支持 Markdown，可使用文件管理中复制的链接。' if zh
        else 'Shown on the detail page. Markdown is supported; links copied from File Manager can be used.'
    )
    for name, label in labels.items():
        field = form.base_fields.get(name)
        if field is None:
            continue
        field.label = label
        field.help_text = help_text
        field.widget.attrs['data-markdown-preview'] = '1'
    return form


class SystemConfigAdminForm(forms.ModelForm):
    class Meta:
        model = SystemConfig
        fields = '__all__'

    def clean_value(self):
        value = self.cleaned_data.get('value', '')
        category = self.cleaned_data.get('category') or getattr(self.instance, 'category', '')
        if category == 'enable_chinese':
            normalized = str(value).strip().lower()
            if normalized in ('1', 'true', 'on', 'yes'):
                return '1'
            if normalized in ('0', 'false', 'off', 'no'):
                return '0'
            raise forms.ValidationError(
                '启用中文配置必须是 "1"（启用）或 "0"（禁用）。'
                if _is_zh_mode()
                else _('Enable Chinese must be "1" (enabled) or "0" (disabled).')
            )
        if category == 'cards_per_page':
            try:
                parsed = int(float(str(value).strip() or '6'))
            except (ValueError, TypeError):
                raise forms.ValidationError(
                    '每页卡片数必须是正整数。'
                    if _is_zh_mode()
                    else _('Cards Per Page must be a positive integer.')
                )
            if parsed < 1:
                raise forms.ValidationError(
                    '每页卡片数必须是正整数。'
                    if _is_zh_mode()
                    else _('Cards Per Page must be a positive integer.')
                )
            return str(parsed)
        if category == 'resource_log_retention_hours':
            try:
                parsed = float(str(value).strip() or '168')
            except (ValueError, TypeError):
                raise forms.ValidationError(
                    '\u8d44\u6e90\u76d1\u63a7\u65e5\u5fd7\u4fdd\u7559\u65f6\u957f\u5fc5\u987b\u662f\u6b63\u6570\u3002'
                    if _is_zh_mode()
                    else _('Resource Log Retention Hours must be a positive number.')
                )
            if parsed <= 0:
                raise forms.ValidationError(
                    '\u8d44\u6e90\u76d1\u63a7\u65e5\u5fd7\u4fdd\u7559\u65f6\u957f\u5fc5\u987b\u662f\u6b63\u6570\u3002'
                    if _is_zh_mode()
                    else _('Resource Log Retention Hours must be a positive number.')
                )
            return str(parsed)
        if category == 'footer_items':
            return _validate_footer_items_json(value)
        if category == 'items_per_page':
            try:
                parsed = int(float(str(value).strip() or '20'))
            except (ValueError, TypeError):
                parsed = 0
            if not 1 <= parsed <= 500:
                raise forms.ValidationError(
                    '后台列表每页条数必须是 1 到 500 之间的整数。' if _is_zh_mode()
                    else 'Items Per Page must be an integer between 1 and 500.'
                )
            return str(parsed)
        if category == 'audit_log_retention_days':
            try:
                parsed = int(float(str(value).strip() or '180'))
            except (ValueError, TypeError):
                parsed = 0
            if parsed < 1:
                raise forms.ValidationError(
                    '审计日志保留天数必须是正整数。' if _is_zh_mode()
                    else 'Audit Log Retention Days must be a positive integer.'
                )
            return str(parsed)
        if category == 'iframe_allowed_hosts':
            hosts, invalid = SystemConfig.parse_host_list(value)
            if invalid:
                raise forms.ValidationError(
                    '以下不是有效的域名：{}'.format('、'.join(invalid)) if _is_zh_mode()
                    else 'Not valid host names: {}'.format(', '.join(invalid))
                )
            return '\n'.join(hosts)
        return (value or '').strip()

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        if 'category' in self.fields:
            labels = _category_label_map()
            self.fields['category'].choices = [
                (key, labels.get(key, label))
                for key, label in self.fields['category'].choices
            ]


class SystemConfigCategoryFilter(admin.SimpleListFilter):
    title = _('Category')
    parameter_name = 'category'

    def lookups(self, request, model_admin):
        labels = _category_label_map()
        keys = [choice[0] for choice in SystemConfig.CATEGORY_CHOICES]
        return [(key, labels.get(key, key)) for key in keys]

    def queryset(self, request, queryset):
        value = self.value()
        if not value:
            return queryset
        return queryset.filter(category=value)


def is_staff_user(user):
    return user.is_authenticated and user.is_staff

class CustomAdminSite(AdminSite):
    index_template = 'admin/custom_index.html'
    app_index_template = 'admin/custom_app_index.html'

    def get_urls(self):
        urls = super().get_urls()
        custom_urls = [
            path('', self.admin_view(self.index), name='index'),
            path('toggle-dark-mode/', self.admin_view(self.toggle_dark_mode), name='toggle-dark-mode'),
            path('auto-translate-field/', self.admin_view(self.auto_translate_field), name='auto-translate-field'),
            path('system-resources/', self.admin_view(self.system_resources), name='system-resources'),
            path('system-resources/data/', self.admin_view(self.system_resources_data), name='system-resources-data'),
            path('markdown-preview/', self.admin_view(self.markdown_preview), name='markdown-preview'),
            path('system-backup/', self.admin_view(self.system_backup), name='system-backup'),
            path('system-backup/<str:name>/download/', self.admin_view(self.system_backup_download), name='system-backup-download'),
            path('system-backup/status/', self.admin_view(self.system_backup_status), name='system-backup-status'),
            path('system-backup/<str:name>/restore/', self.admin_view(self.system_backup_restore), name='system-backup-restore'),
            path('system-backup/<str:name>/delete/', self.admin_view(self.system_backup_delete), name='system-backup-delete'),
        ]
        return custom_urls + urls

    # ------------------------------------------------------------------
    # System backup (superusers only: archives contain password hashes and API keys)
    # ------------------------------------------------------------------
    def _backup_labels(self):
        if _is_zh_mode():
            return {
                'title': '系统备份',
                'subtitle': '备份内容包括全部数据库记录（内容、配置、用户、AI 配置、审计日志、资源监控历史等）和 media 目录下的所有上传文件。',
                'create_title': '新建备份',
                'note': '备注',
                'note_placeholder': '选填，如 升级前备份',
                'create': '立即备份',
                'import_title': '导入外部备份',
                'import_hint': '上传由 MyHomePage 系统备份功能生成的 .zip 文件。导入后会出现在下方列表中，可再选择恢复。',
                'import': '导入',
                'drop_title': '点击选择或将备份文件拖到此处',
                'drop_active': '松开鼠标以选择该文件',
                'drop_hint': '仅支持 .zip 格式的 MyHomePage 备份文件',
                'remove_file': '移除',
                'invalid_type': '请选择 .zip 格式的备份文件。',
                'list_title': '已有备份',
                'empty': '暂无备份。',
                'name': '文件名',
                'kind': '来源',
                'created_at': '创建时间',
                'version': '版本',
                'records': '数据记录',
                'media_files': '媒体文件',
                'size': '大小',
                'actions': '操作',
                'download': '下载',
                'restore': '恢复',
                'delete': '删除',
                'invalid': '无效备份',
                'kind_manual': '手动',
                'kind_pre-restore': '恢复前自动备份',
                'kind_imported': '外部导入',
                'storage': '备份存储目录',
                'current_version': '当前版本',
                'processing': '处理中，请勿关闭页面……',
                'warning': '恢复会用备份内容整体替换当前的数据库和 media 文件，所有用户需要使用备份中的账号重新登录。恢复前系统会自动创建一份“恢复前自动备份”。审计日志和资源监控历史不会被回滚，而是与备份中的记录合并。备份文件包含密码哈希和 API 密钥，请妥善保管。',
                'confirm_restore': '确定要从备份“{name}”恢复吗？\n\n当前数据库和 media 文件将被整体替换（系统会先自动备份当前状态），恢复完成后需要重新登录。',
                'confirm_delete': '确定要删除备份“{name}”吗？此操作无法撤销。',
                'created': '备份已创建：{name}',
                'imported': '备份已导入：{name}',
                'deleted': '备份已删除：{name}',
                'restored': '已从备份“{name}”恢复（恢复前的状态已保存为“{safety}”）。请使用备份中的账号重新登录。',
                'no_file': '请选择要导入的备份文件。',
                'failed': '操作失败：{error}',
                'errors': {
                    'not_found': '备份文件不存在。',
                    'not_a_zip': '文件不是有效的 zip 压缩包。',
                    'missing_manifest': '压缩包中缺少 manifest.json，不是 MyHomePage 备份文件。',
                    'invalid_manifest': 'manifest.json 无效，不是 MyHomePage 备份文件。',
                    'unsupported_format': '不支持的备份格式版本：{version}。',
                    'missing_data': '压缩包中缺少 data.json。',
                    'unsafe_path': '压缩包包含不安全的路径：{name}。',
                    'unexpected_member': '压缩包包含无法识别的文件：{name}。',
                    'corrupt_archive': '压缩包已损坏（校验失败）。',
                    'newer_schema': '该备份来自更新的版本（v{version}），包含当前系统没有的数据库迁移：{migrations}。请先升级系统再恢复。',
                    'disk_full': '磁盘空间不足，无法完成恢复。',
                    'busy': '已有一个备份或恢复任务正在进行，请等它完成后再试。',
                },
                'queued_create': '已开始创建备份，在后台进行，完成后会显示在下方列表中。',
                'queued_restore': '已开始从“{name}”恢复，在后台进行。恢复完成后所有人需要重新登录。',
                'running_create': '正在后台创建备份…',
                'running_restore': '正在后台从“{name}”恢复…（完成后需要重新登录）',
                'running_hint': '可以离开此页面，任务不受影响。本页会自动刷新。',
                'result_failed': '上次的{action}失败：{error}',
                'action_create': '备份',
                'action_restore': '恢复',
                'worker_down': '无法提交后台任务：请确认 worker 和 broker 容器正在运行。（{error}）',
                'blocked_while_running': '备份或恢复正在进行，暂时不能删除备份。',
            }
        return {
            'title': 'System Backup',
            'subtitle': 'A backup contains every database record (content, configuration, users, AI settings, audit log, resource-monitor history, ...) and all uploaded files under media.',
            'create_title': 'Create backup',
            'note': 'Note',
            'note_placeholder': 'Optional, e.g. before upgrade',
            'create': 'Back up now',
            'import_title': 'Import external backup',
            'import_hint': 'Upload a .zip file produced by the MyHomePage system backup. It is added to the list below, from which it can be restored.',
            'import': 'Import',
            'drop_title': 'Click to choose or drag a backup file here',
            'drop_active': 'Release to select this file',
            'drop_hint': 'Only .zip archives created by MyHomePage System Backup',
            'remove_file': 'Remove',
            'invalid_type': 'Please choose a .zip backup file.',
            'list_title': 'Backups',
            'empty': 'No backups yet.',
            'name': 'File name',
            'kind': 'Source',
            'created_at': 'Created',
            'version': 'Version',
            'records': 'Records',
            'media_files': 'Media files',
            'size': 'Size',
            'actions': 'Actions',
            'download': 'Download',
            'restore': 'Restore',
            'delete': 'Delete',
            'invalid': 'Invalid backup',
            'kind_manual': 'Manual',
            'kind_pre-restore': 'Automatic (before restore)',
            'kind_imported': 'Imported',
            'storage': 'Backup directory',
            'current_version': 'Current version',
            'processing': 'Processing, please keep this page open...',
            'warning': 'Restoring replaces the whole database and media directory with the backup contents, and everyone has to sign in again with the accounts stored in the backup. An automatic "before restore" backup of the current state is created first. The audit log and resource-monitor history are not rolled back but merged with the records in the backup. Backups contain password hashes and API keys, so keep them safe.',
            'confirm_restore': 'Restore from backup "{name}"?\n\nThe current database and media files will be replaced (the current state is backed up automatically first) and you will need to sign in again.',
            'confirm_delete': 'Delete backup "{name}"? This cannot be undone.',
            'created': 'Backup created: {name}',
            'imported': 'Backup imported: {name}',
            'deleted': 'Backup deleted: {name}',
            'restored': 'Restored from backup "{name}" (the previous state was saved as "{safety}"). Please sign in again with an account from the backup.',
            'no_file': 'Please choose a backup file to import.',
            'failed': 'Operation failed: {error}',
            'errors': {
                'not_found': 'Backup file not found.',
                'not_a_zip': 'The file is not a valid zip archive.',
                'missing_manifest': 'manifest.json is missing; this is not a MyHomePage backup.',
                'invalid_manifest': 'manifest.json is invalid; this is not a MyHomePage backup.',
                'unsupported_format': 'Unsupported backup format version: {version}.',
                'missing_data': 'data.json is missing from the archive.',
                'unsafe_path': 'The archive contains an unsafe path: {name}.',
                'unexpected_member': 'The archive contains an unexpected file: {name}.',
                'corrupt_archive': 'The archive is corrupted (CRC check failed).',
                'newer_schema': 'This backup comes from a newer version (v{version}) with database migrations this installation does not have: {migrations}. Upgrade first, then restore.',
                'disk_full': 'Not enough free disk space to restore.',
                'busy': 'Another backup or restore is already running; try again when it has finished.',
            },
            'queued_create': 'The backup was started in the background; it will appear in the list below when it is ready.',
            'queued_restore': 'Restoring from "{name}" was started in the background. Everyone has to sign in again afterwards.',
            'running_create': 'Creating a backup in the background...',
            'running_restore': 'Restoring from "{name}" in the background... (sign in again when it is done)',
            'running_hint': 'You can leave this page; the task keeps running. This page refreshes by itself.',
            'result_failed': 'The last {action} failed: {error}',
            'action_create': 'backup',
            'action_restore': 'restore',
            'worker_down': 'Could not queue the background task: check that the worker and broker containers are running. ({error})',
            'blocked_while_running': 'A backup or restore is running; backups cannot be deleted right now.',
        }

    def _queue_backup_operation(self, request, labels, action, name='', note=''):
        """Take the operation lock and hand the work to the worker. Returns True when queued."""
        from . import backup as backup_service
        from .tasks import backup_operation_task
        username = request.user.get_username()
        try:
            backup_service.start_operation(action, name=name, user=username)
        except backup_service.BackupError as exc:
            messages.error(request, labels['failed'].format(error=self._backup_error_text(labels, exc)))
            return False
        try:
            backup_operation_task.delay(action, name=name, note=note, username=username)
        except Exception as exc:  # broker unreachable
            backup_service.finish_operation({'action': action, 'name': name, 'user': username,
                                             'status': 'failure', 'error': str(exc)[:300]})
            messages.error(request, labels['worker_down'].format(error=exc))
            return False
        return True

    def system_backup_status(self, request):
        """Polled by the backup page while an operation runs."""
        from . import backup as backup_service
        self._require_superuser(request)
        operation = backup_service.current_operation()
        return JsonResponse({'running': bool(operation), 'action': (operation or {}).get('action', '')})

    def _backup_error_text(self, labels, exc):
        template = labels['errors'].get(exc.code, exc.code)
        try:
            return template.format(**exc.params)
        except (KeyError, IndexError):
            return template

    def markdown_preview(self, request):
        """Render Markdown exactly like the public site does (raw HTML escaped)."""
        if request.method != 'POST':
            return JsonResponse({'error': 'Method not allowed.'}, status=405)
        content = request.POST.get('content', '')
        rendered = render_markdown(content) if content else ''
        return JsonResponse({'html': rendered})

    def _require_superuser(self, request):
        if not request.user.is_superuser:
            raise PermissionDenied

    def system_backup(self, request):
        from . import backup as backup_service

        self._require_superuser(request)
        labels = self._backup_labels()
        if request.method == 'POST':
            action = request.POST.get('action')
            try:
                if action == 'create':
                    # Runs in the Celery worker: a backup can take long and must never
                    # tie up (or bring down) the web process.
                    if self._queue_backup_operation(request, labels, 'create', note=request.POST.get('note', '')):
                        messages.success(request, labels['queued_create'])
                elif action == 'import':
                    uploaded = request.FILES.get('backup_file')
                    if not uploaded:
                        messages.error(request, labels['no_file'])
                    else:
                        info = backup_service.import_backup(uploaded)
                        messages.success(request, labels['imported'].format(name=info['name']))
                        audit.record('backup_import', object_repr=info['name'],
                                     message='Uploaded file: {}'.format(uploaded.name))
            except backup_service.BackupError as exc:
                error = self._backup_error_text(labels, exc)
                messages.error(request, labels['failed'].format(error=error))
                audit.record('backup_import' if action == 'import' else 'backup_create', status='failure', message=error)
            except Exception as exc:
                logger.exception('System backup action %s failed.', action)
                messages.error(request, labels['failed'].format(error=exc))
                audit.record('backup_import' if action == 'import' else 'backup_create', status='failure', message=str(exc))
            return redirect('admin:system-backup')

        backups = []
        for item in backup_service.list_backups():
            manifest = item['manifest'] or {}
            created_at = manifest.get('created_at')
            created_dt = None
            if created_at:
                try:
                    created_dt = timezone.localtime(datetime.fromisoformat(created_at))
                except (TypeError, ValueError):
                    created_dt = None
            backups.append({
                'name': item['name'],
                'size': item['size'],
                'kind_label': labels.get('kind_' + item['kind'], item['kind']),
                'created_at': created_dt or item['modified'],
                'version': manifest.get('app_version', ''),
                'note': manifest.get('note', ''),
                'records': (manifest.get('database') or {}).get('record_count'),
                'media_files': (manifest.get('media') or {}).get('file_count'),
                'error': self._backup_error_text(labels, item['error']) if item['error'] else '',
            })

        operation = backup_service.current_operation()
        running_text = ''
        if operation:
            running_text = (labels['running_restore'].format(name=operation.get('name', ''))
                            if operation.get('action') == 'restore' else labels['running_create'])
        # Failures of the last background operation (successes show up in the list itself).
        failure_text = ''
        result = backup_service.last_result()
        if not operation and result and result.get('status') == 'failure':
            if result.get('code'):
                error = self._backup_error_text(labels, backup_service.BackupError(result['code'], **(result.get('params') or {})))
            else:
                error = result.get('error') or '?'
            failure_text = labels['result_failed'].format(
                action=labels['action_restore'] if result.get('action') == 'restore' else labels['action_create'],
                error=error)
        context = {
            **self.each_context(request),
            'title': labels['title'],
            'labels': labels,
            'backups': backups,
            'operation_running': bool(operation),
            'operation_text': running_text,
            'operation_failure': failure_text,
            'status_url': reverse('admin:system-backup-status'),
            'backup_root': str(backup_service.backup_root()),
            'js_labels': {
                'confirm_restore': labels['confirm_restore'],
                'confirm_delete': labels['confirm_delete'],
                'processing': labels['processing'],
                'drop_title': labels['drop_title'],
                'drop_active': labels['drop_active'],
                'invalid_type': labels['invalid_type'],
            },
        }
        request.current_app = self.name
        return TemplateResponse(request, 'admin/system_backup.html', context)

    def system_backup_download(self, request, name):
        from . import backup as backup_service

        self._require_superuser(request)
        try:
            path = backup_service.resolve_backup(name)
        except backup_service.BackupError:
            raise Http404
        return FileResponse(open(path, 'rb'), as_attachment=True, filename=path.name, content_type='application/zip')

    def system_backup_delete(self, request, name):
        from . import backup as backup_service
        if request.method == 'POST' and backup_service.current_operation():
            self._require_superuser(request)
            messages.error(request, self._backup_labels()['blocked_while_running'])
            return redirect('admin:system-backup')
        return self._system_backup_delete(request, name)

    def _system_backup_delete(self, request, name):
        from . import backup as backup_service

        self._require_superuser(request)
        if request.method != 'POST':
            return redirect('admin:system-backup')
        labels = self._backup_labels()
        try:
            backup_service.delete_backup(name)
            messages.success(request, labels['deleted'].format(name=name))
            audit.record('backup_delete', object_repr=name)
        except backup_service.BackupError as exc:
            error = self._backup_error_text(labels, exc)
            messages.error(request, labels['failed'].format(error=error))
            audit.record('backup_delete', status='failure', object_repr=name, message=error)
        except OSError as exc:
            messages.error(request, labels['failed'].format(error=exc))
            audit.record('backup_delete', status='failure', object_repr=name, message=str(exc))
        return redirect('admin:system-backup')

    def system_backup_restore(self, request, name):
        from . import backup as backup_service

        self._require_superuser(request)
        if request.method != 'POST':
            return redirect('admin:system-backup')
        labels = self._backup_labels()
        try:
            backup_service.resolve_backup(name)
        except backup_service.BackupError as exc:
            messages.error(request, labels['failed'].format(error=self._backup_error_text(labels, exc)))
            return redirect('admin:system-backup')
        # Runs in the Celery worker (see tasks.backup_operation_task). When it finishes the
        # sessions are gone, so the page's next refresh lands on the login page.
        if self._queue_backup_operation(request, labels, 'restore', name=name):
            messages.success(request, labels['queued_restore'].format(name=name))
        return redirect('admin:system-backup')

    def has_permission(self, request):
        return is_staff_user(request.user)

    def toggle_dark_mode(self, request):
        if 'dark_mode' in request.session:
            request.session['dark_mode'] = not request.session['dark_mode']
        else:
            request.session['dark_mode'] = True
        return JsonResponse({'dark_mode': request.session['dark_mode']})

    def auto_translate_field(self, request):
        if request.method != 'POST':
            return JsonResponse({'error': _('Unsupported request method')}, status=405)

        try:
            payload = json.loads(request.body.decode('utf-8') or '{}')
        except (ValueError, TypeError):
            return JsonResponse({'error': _('Invalid JSON payload.')}, status=400)

        text = str(payload.get('text') or '').strip()
        source_lang = str(payload.get('source_lang') or 'auto').strip() or 'auto'
        target_lang = str(payload.get('target_lang') or '').strip()
        if not text:
            return JsonResponse({'error': _('Text is empty.')}, status=400)
        if target_lang not in ('en', 'zh'):
            return JsonResponse({'error': _('Unsupported target language.')}, status=400)

        try:
            with _without_env_proxies():
                import translators as ts
        except ModuleNotFoundError:
            return JsonResponse(
                {'error': _('The translators package is not installed in this environment.')},
                status=500
            )
        except Exception as exc:
            logger.warning('The translators package failed to initialize: %s', exc)
            return JsonResponse(
                {'error': _('The translators package is installed but failed to initialize.')},
                status=500
            )

        from_language = 'auto' if source_lang == 'auto' else source_lang
        to_language = 'zh' if target_lang == 'zh' else 'en'

        errors = []
        for translator in ('alibaba', 'sogou', 'google', 'bing'):
            try:
                with _without_env_proxies():
                    translated = ts.translate_text(
                        query_text=text,
                        translator=translator,
                        from_language=from_language,
                        to_language=to_language,
                    )
                return JsonResponse({'translated_text': translated, 'translator': translator})
            except Exception as exc:
                errors.append(f'{translator}: {exc.__class__.__name__}')
                logger.warning('Auto translation failed with %s: %s', translator, exc)

        return JsonResponse(
            {'error': _('Auto translation failed.') + ' ' + '; '.join(errors)},
            status=502
        )

    def each_context(self, request):
        context = super().each_context(request)
        context['dark_mode'] = request.session.get('dark_mode', False)
        context['site_title'] = _('HomePage Administration')
        context['site_header'] = _('HomePage Administration')
        context['index_title'] = _('HomePage Administration')
        context['footer_items'] = SystemConfig.get_footer_items()
        context['show_language_switcher'] = SystemConfig.is_chinese_enabled()
        context['is_zh_mode'] = _is_zh_mode()
        return context

    def _resource_labels(self):
        if _is_zh_mode():
            return {
                'title': '\u7cfb\u7edf\u8d44\u6e90\u76d1\u63a7',
                'subtitle': '\u67e5\u770b\u670d\u52a1\u5668 CPU\u3001\u5185\u5b58\u3001\u78c1\u76d8\u548c\u7f51\u7edc\u8d44\u6e90\u4f7f\u7528\u60c5\u51b5\u3002',
                'refresh': '\u5237\u65b0',
                'auto_refresh': '\u81ea\u52a8\u5237\u65b0',
                'last_updated': '\u4e0a\u6b21\u66f4\u65b0',
                'cpu': 'CPU',
                'memory': '\u5185\u5b58',
                'disk': '\u78c1\u76d8',
                'network': '\u7f51\u7edc',
                'process': '\u8fdb\u7a0b',
                'system': '\u7cfb\u7edf',
                'usage': '\u4f7f\u7528\u7387',
                'used': '\u5df2\u7528',
                'free': '\u53ef\u7528',
                'total': '\u603b\u91cf',
                'sent': '\u5df2\u53d1\u9001',
                'received': '\u5df2\u63a5\u6536',
                'upload_speed': '\u4e0a\u884c\u901f\u5ea6',
                'download_speed': '\u4e0b\u884c\u901f\u5ea6',
                'load': '\u8d1f\u8f7d',
                'uptime': '\u8fd0\u884c\u65f6\u957f',
                'python': 'Python',
                'platform': '\u5e73\u53f0',
                'process_memory': '\u5f53\u524d\u8fdb\u7a0b\u5185\u5b58',
                'process_threads': '\u7ebf\u7a0b\u6570',
                'process_start': '\u542f\u52a8\u65f6\u95f4',
                'chart_title': '\u8fd1\u671f\u4f7f\u7528\u7387\u62a5\u8868',
                'chart_hint': '\u6570\u636e\u7531\u540e\u7aef\u76d1\u63a7\u7ebf\u7a0b\u6301\u7eed\u91c7\u6837\uff0c\u53ef\u67e5\u770b\u5b9e\u65f6\u548c\u5386\u53f2\u6570\u636e\u3002',
                'history_range': '\u5386\u53f2\u8303\u56f4',
                'realtime_data': '\u5b9e\u65f6\u6570\u636e',
                'history_data': '\u5386\u53f2\u6570\u636e',
                'unavailable': '\u4e0d\u53ef\u7528',
                'error': '\u8d44\u6e90\u6570\u636e\u83b7\u53d6\u5931\u8d25',
                'storage': '存储占用',
                'storage_hint': '数据库、媒体文件和备份文件占用的磁盘空间（每分钟统计一次），进度条表示占整个磁盘的比例。',
                'database': '数据库',
                'media_files': '媒体文件',
                'backups': '备份文件',
                'engine': '类型',
                'files': '文件数',
                'location': '位置',
                'last_modified': '最后修改',
                'latest_backup': '最新备份',
                'largest_folders': '最大目录',
                'none': '无',
            }
        return {
            'title': 'System Resource Monitor',
            'subtitle': 'Inspect server CPU, memory, disk, and network usage.',
            'refresh': 'Refresh',
            'auto_refresh': 'Auto refresh',
            'last_updated': 'Last updated',
            'cpu': 'CPU',
            'memory': 'Memory',
            'disk': 'Disk',
            'network': 'Network',
            'process': 'Process',
            'system': 'System',
            'usage': 'Usage',
            'used': 'Used',
            'free': 'Free',
            'total': 'Total',
            'sent': 'Sent',
            'received': 'Received',
            'upload_speed': 'Upload speed',
            'download_speed': 'Download speed',
            'load': 'Load',
            'uptime': 'Uptime',
            'python': 'Python',
            'platform': 'Platform',
            'process_memory': 'Current process memory',
            'process_threads': 'Threads',
            'process_start': 'Start time',
            'chart_title': 'Recent Usage Report',
            'chart_hint': 'Data is continuously sampled by the backend monitor thread for realtime and historical views.',
            'history_range': 'History range',
            'realtime_data': 'Realtime data',
            'history_data': 'History data',
            'unavailable': 'Unavailable',
            'error': 'Failed to load resource data',
            'storage': 'Storage usage',
            'storage_hint': 'Disk space used by the database, media files, and backups (refreshed every minute); bars show the share of the whole disk.',
            'database': 'Database',
            'media_files': 'Media files',
            'backups': 'Backups',
            'engine': 'Engine',
            'files': 'Files',
            'location': 'Location',
            'last_modified': 'Last modified',
            'latest_backup': 'Latest backup',
            'largest_folders': 'Largest folders',
            'none': 'None',
        }

    def _format_bytes(self, value):
        try:
            value = float(value)
        except (TypeError, ValueError):
            return None
        units = ['B', 'KB', 'MB', 'GB', 'TB']
        for unit in units:
            if value < 1024 or unit == units[-1]:
                return f'{value:.1f} {unit}' if unit != 'B' else f'{int(value)} {unit}'
            value /= 1024
        return None

    def _collect_resource_data(self):
        now = timezone.localtime()
        data = {
            'timestamp': now.isoformat(),
            'timestamp_display': now.strftime('%Y-%m-%d %H:%M:%S'),
            'system': {
                'platform': platform.platform(),
                'python': platform.python_version(),
                'processor': platform.processor() or platform.machine(),
            },
            'cpu': {'percent': None, 'count': os.cpu_count()},
            'memory': {},
            'disk': {},
            'network': {},
            'process': {'pid': os.getpid()},
            'available': False,
        }
        try:
            import psutil
        except Exception as exc:
            disk = shutil.disk_usage(str(settings.BASE_DIR))
            data['available'] = True
            data['warning'] = str(exc)
            data['disk'] = {
                'percent': round((disk.used / disk.total) * 100, 1) if disk.total else None,
                'total': disk.total,
                'used': disk.used,
                'free': disk.free,
                'total_display': self._format_bytes(disk.total),
                'used_display': self._format_bytes(disk.used),
                'free_display': self._format_bytes(disk.free),
            }
            data['memory'] = self._fallback_memory_data()
            return data

        data['available'] = True
        cpu_percent = psutil.cpu_percent(interval=0.1)
        vm = psutil.virtual_memory()
        disk = psutil.disk_usage(str(settings.BASE_DIR))
        net = psutil.net_io_counters()
        proc = psutil.Process(os.getpid())
        boot_time = datetime.fromtimestamp(psutil.boot_time(), tz=timezone.get_current_timezone())
        uptime = now - boot_time

        data.update({
            'cpu': {
                'percent': round(cpu_percent, 1),
                'count': psutil.cpu_count(logical=True),
                'physical_count': psutil.cpu_count(logical=False),
            },
            'memory': {
                'percent': round(vm.percent, 1),
                'total': vm.total,
                'used': vm.used,
                'available': vm.available,
                'total_display': self._format_bytes(vm.total),
                'used_display': self._format_bytes(vm.used),
                'available_display': self._format_bytes(vm.available),
            },
            'disk': {
                'percent': round(disk.percent, 1),
                'total': disk.total,
                'used': disk.used,
                'free': disk.free,
                'total_display': self._format_bytes(disk.total),
                'used_display': self._format_bytes(disk.used),
                'free_display': self._format_bytes(disk.free),
            },
            'network': {
                'sent': net.bytes_sent,
                'received': net.bytes_recv,
                'sent_display': self._format_bytes(net.bytes_sent),
                'received_display': self._format_bytes(net.bytes_recv),
            },
            'process': {
                'pid': proc.pid,
                'memory_rss': proc.memory_info().rss,
                'memory_rss_display': self._format_bytes(proc.memory_info().rss),
                'threads': proc.num_threads(),
                'create_time': datetime.fromtimestamp(proc.create_time(), tz=timezone.get_current_timezone()).strftime('%Y-%m-%d %H:%M:%S'),
            },
            'system': {
                'platform': platform.platform(),
                'python': platform.python_version(),
                'processor': platform.processor() or platform.machine(),
                'boot_time': boot_time.strftime('%Y-%m-%d %H:%M:%S'),
                'uptime': str(uptime).split('.')[0],
            }
        })
        if hasattr(os, 'getloadavg'):
            try:
                data['system']['load_avg'] = ', '.join(f'{item:.2f}' for item in os.getloadavg())
            except OSError:
                data['system']['load_avg'] = None
        return data

    def _fallback_memory_data(self):
        if os.name == 'nt':
            try:
                import ctypes

                class MEMORYSTATUSEX(ctypes.Structure):
                    _fields_ = [
                        ('dwLength', ctypes.c_ulong),
                        ('dwMemoryLoad', ctypes.c_ulong),
                        ('ullTotalPhys', ctypes.c_ulonglong),
                        ('ullAvailPhys', ctypes.c_ulonglong),
                        ('ullTotalPageFile', ctypes.c_ulonglong),
                        ('ullAvailPageFile', ctypes.c_ulonglong),
                        ('ullTotalVirtual', ctypes.c_ulonglong),
                        ('ullAvailVirtual', ctypes.c_ulonglong),
                        ('sullAvailExtendedVirtual', ctypes.c_ulonglong),
                    ]

                status = MEMORYSTATUSEX()
                status.dwLength = ctypes.sizeof(status)
                ctypes.windll.kernel32.GlobalMemoryStatusEx(ctypes.byref(status))
                used = status.ullTotalPhys - status.ullAvailPhys
                return {
                    'percent': round(float(status.dwMemoryLoad), 1),
                    'total': status.ullTotalPhys,
                    'used': used,
                    'available': status.ullAvailPhys,
                    'total_display': self._format_bytes(status.ullTotalPhys),
                    'used_display': self._format_bytes(used),
                    'available_display': self._format_bytes(status.ullAvailPhys),
                }
            except Exception:
                return {}
        try:
            values = {}
            with open('/proc/meminfo', 'r') as handle:
                for line in handle:
                    key, raw_value = line.split(':', 1)
                    values[key] = int(raw_value.strip().split()[0]) * 1024
            total = values.get('MemTotal')
            available = values.get('MemAvailable')
            if total and available is not None:
                used = total - available
                return {
                    'percent': round((used / total) * 100, 1),
                    'total': total,
                    'used': used,
                    'available': available,
                    'total_display': self._format_bytes(total),
                    'used_display': self._format_bytes(used),
                    'available_display': self._format_bytes(available),
                }
        except Exception:
            return {}
        return {}

    def system_resources(self, request):
        labels = self._resource_labels()
        context = {
            **self.each_context(request),
            'title': labels['title'],
            'labels': labels,
            'resource_data_url': reverse('admin:system-resources-data'),
        }
        request.current_app = self.name
        return TemplateResponse(request, 'admin/system_resources.html', context)

    def system_resources_data(self, request):
        try:
            history_minutes = int(request.GET.get('history_minutes', '60'))
        except (TypeError, ValueError):
            history_minutes = 60
        history_minutes = max(5, min(history_minutes, 24 * 60))

        latest = ResourceMetricLog.objects.order_by('-created_at').first()
        if latest is None:
            try:
                from .resource_monitor import save_sample
                latest = save_sample()
            except Exception:
                return JsonResponse(self._collect_resource_data())

        payload = self._metric_log_to_resource_payload(latest)
        payload['storage'] = self._storage_stats(payload.get('disk', {}).get('total'))
        payload['history_minutes'] = history_minutes
        payload['history'] = self._resource_history(history_minutes)
        return JsonResponse(payload)

    STORAGE_CACHE_KEY = 'admin-resource-storage-stats'
    STORAGE_CACHE_SECONDS = 60

    @staticmethod
    def _dir_usage(root):
        """Total bytes and file count under ``root`` (symlinks are not followed)."""
        total = count = 0
        stack = [root]
        while stack:
            current = stack.pop()
            try:
                entries = list(os.scandir(current))
            except OSError:
                continue
            for entry in entries:
                try:
                    if entry.is_symlink():
                        continue
                    if entry.is_dir(follow_symlinks=False):
                        stack.append(entry.path)
                    elif entry.is_file(follow_symlinks=False):
                        total += entry.stat(follow_symlinks=False).st_size
                        count += 1
                except OSError:
                    continue
        return total, count

    def _database_usage(self):
        from django.db import connection
        vendor = connection.vendor
        info = {'engine': vendor, 'size': None, 'location': '', 'last_modified': ''}
        try:
            if vendor == 'sqlite':
                path = str(connection.settings_dict['NAME'])
                size = 0
                for candidate in (path, path + '-wal', path + '-shm'):
                    if os.path.exists(candidate):
                        size += os.path.getsize(candidate)
                info['size'] = size
                info['location'] = path
                if os.path.exists(path):
                    info['last_modified'] = timezone.localtime(
                        datetime.fromtimestamp(os.path.getmtime(path), tz=timezone.get_current_timezone())
                    ).strftime('%Y-%m-%d %H:%M:%S')
            elif vendor == 'postgresql':
                with connection.cursor() as cursor:
                    cursor.execute('SELECT pg_database_size(current_database())')
                    info['size'] = int(cursor.fetchone()[0])
                info['location'] = connection.settings_dict.get('NAME', '')
            elif vendor == 'mysql':
                with connection.cursor() as cursor:
                    cursor.execute(
                        'SELECT COALESCE(SUM(data_length + index_length), 0) FROM information_schema.tables '
                        'WHERE table_schema = DATABASE()'
                    )
                    info['size'] = int(cursor.fetchone()[0])
                info['location'] = connection.settings_dict.get('NAME', '')
        except Exception:
            logger.exception('Failed to measure database size.')
        return info

    def _storage_stats(self, disk_total=None):
        """Database / media / backup sizes for the monitor. Cached briefly because
        walking the media tree on every 5-second refresh would be wasteful."""
        from django.core.cache import cache
        stats = cache.get(self.STORAGE_CACHE_KEY)
        if stats is None:
            labels = self._resource_labels()
            media_root = str(settings.MEDIA_ROOT)
            media_size, media_count = self._dir_usage(media_root)
            folders = []
            try:
                for entry in os.scandir(media_root):
                    if entry.is_dir(follow_symlinks=False):
                        size, _count = self._dir_usage(entry.path)
                        folders.append((size, entry.name))
            except OSError:
                pass
            folders.sort(reverse=True)

            backup_root = str(getattr(settings, 'BACKUP_ROOT', ''))
            backup_size = backup_count = 0
            latest = None
            if backup_root and os.path.isdir(backup_root):
                for entry in os.scandir(backup_root):
                    if entry.is_file(follow_symlinks=False) and entry.name.lower().endswith('.zip'):
                        st = entry.stat(follow_symlinks=False)
                        backup_size += st.st_size
                        backup_count += 1
                        latest = st.st_mtime if latest is None else max(latest, st.st_mtime)

            database = self._database_usage()
            stats = {
                'database': database,
                'media': {
                    'size': media_size,
                    'files': media_count,
                    'location': media_root,
                    'largest': ', '.join(
                        '{} ({})'.format(name, self._format_bytes(size)) for size, name in folders[:3] if size
                    ) or labels['none'],
                },
                'backups': {
                    'size': backup_size,
                    'files': backup_count,
                    'location': backup_root,
                    'latest': timezone.localtime(
                        datetime.fromtimestamp(latest, tz=timezone.get_current_timezone())
                    ).strftime('%Y-%m-%d %H:%M:%S') if latest else labels['none'],
                },
            }
            cache.set(self.STORAGE_CACHE_KEY, stats, self.STORAGE_CACHE_SECONDS)

        result = {}
        unavailable = self._resource_labels()['unavailable']
        for key, item in stats.items():
            item = dict(item)
            size = item.get('size')
            item['size_display'] = self._format_bytes(size) if size is not None else unavailable
            try:
                share = float(size) / float(disk_total) * 100 if size is not None and disk_total else None
            except (TypeError, ValueError, ZeroDivisionError):
                share = None
            item['disk_share'] = round(share, 4) if share is not None else None
            if share is None:
                item['disk_share_display'] = '--'
            elif 0 < share < 0.01:
                item['disk_share_display'] = '<0.01%'
            else:
                item['disk_share_display'] = '{:.2f}%'.format(share)
            if 'files' in item:
                item['files_display'] = '{:,}'.format(item['files'])
            result[key] = item
        return result

    def _metric_log_to_resource_payload(self, log):
        now = timezone.localtime(log.created_at)
        data = {
            'timestamp': now.isoformat(),
            'timestamp_display': now.strftime('%Y-%m-%d %H:%M:%S'),
            'available': True,
            'cpu': {
                'percent': log.cpu_percent,
                'count': os.cpu_count(),
            },
            'memory': {
                'percent': log.memory_percent,
                'total': log.memory_total,
                'used': log.memory_used,
                'available': log.memory_available,
                'total_display': self._format_bytes(log.memory_total),
                'used_display': self._format_bytes(log.memory_used),
                'available_display': self._format_bytes(log.memory_available),
            },
            'disk': {
                'percent': log.disk_percent,
                'total': log.disk_total,
                'used': log.disk_used,
                'free': log.disk_free,
                'total_display': self._format_bytes(log.disk_total),
                'used_display': self._format_bytes(log.disk_used),
                'free_display': self._format_bytes(log.disk_free),
            },
            'network': {
                'sent': log.network_sent,
                'received': log.network_received,
                'upload_speed': log.upload_speed,
                'download_speed': log.download_speed,
                'sent_display': self._format_bytes(log.network_sent),
                'received_display': self._format_bytes(log.network_received),
                'upload_speed_display': self._format_speed(log.upload_speed),
                'download_speed_display': self._format_speed(log.download_speed),
            },
            'process': {
                'pid': os.getpid(),
                'memory_rss': log.process_memory_rss,
                'memory_rss_display': self._format_bytes(log.process_memory_rss),
                'threads': log.process_threads,
            },
            'system': {
                'platform': platform.platform(),
                'python': platform.python_version(),
                'processor': platform.processor() or platform.machine(),
            },
        }
        try:
            import psutil
            boot_time = datetime.fromtimestamp(psutil.boot_time(), tz=timezone.get_current_timezone())
            data['system']['boot_time'] = boot_time.strftime('%Y-%m-%d %H:%M:%S')
            data['system']['uptime'] = str(timezone.localtime() - boot_time).split('.')[0]
            proc = psutil.Process(os.getpid())
            data['process']['create_time'] = datetime.fromtimestamp(
                proc.create_time(),
                tz=timezone.get_current_timezone(),
            ).strftime('%Y-%m-%d %H:%M:%S')
        except Exception:
            pass
        if hasattr(os, 'getloadavg'):
            try:
                data['system']['load_avg'] = ', '.join(f'{item:.2f}' for item in os.getloadavg())
            except OSError:
                data['system']['load_avg'] = None
        return data

    def _format_speed(self, value):
        formatted = self._format_bytes(value)
        return '{} /s'.format(formatted) if formatted else None

    def _resource_history(self, minutes):
        cutoff = timezone.now() - timedelta(minutes=minutes)
        logs = list(ResourceMetricLog.objects.filter(created_at__gte=cutoff).order_by('created_at'))
        if len(logs) > 360:
            step = max(1, len(logs) // 360)
            logs = logs[::step]
        return [
            {
                'timestamp': timezone.localtime(log.created_at).isoformat(),
                'timestamp_display': timezone.localtime(log.created_at).strftime('%H:%M:%S'),
                'cpu': log.cpu_percent or 0,
                'memory': log.memory_percent or 0,
                'disk': log.disk_percent or 0,
                'upload_speed': log.upload_speed or 0,
                'download_speed': log.download_speed or 0,
            }
            for log in logs
        ]

    def index(self, request, extra_context=None):
        app_list = self.get_app_list(request)
        context = {
            **self.each_context(request),
            'title': self.index_title,
            'app_list': app_list,
            **(extra_context or {}),
        }
        request.current_app = self.name
        return TemplateResponse(request, self.index_template or 'admin/index.html', context)

    def get_app_list(self, request, app_label=None):
        # Django >= 4.1 calls get_app_list(request, app_label) from app_index (the page of
        # one app, e.g. /admin/myHomePage/); without this parameter that page raised
        # "get_app_list() takes 2 positional arguments but 3 were given".
        model_name_map = {
            'profile': _('Profiles'),
            'publication': _('Publications'),
            'research': _('Research Projects'),
            'systemconfig': _('System Configurations'),
            'aiconfig': _('AI Configurations'),
            'news': _('News'),
            'section': _('Custom Sections'),
            'mediafile': '文件管理' if _is_zh_mode() else 'File Manager',
            'githubrepository': 'GitHub 仓库' if _is_zh_mode() else 'GitHub Repositories',
            'auditlog': '日志审计' if _is_zh_mode() else 'Audit Logs',
        }

        app_list = super().get_app_list(request, app_label)
        for app in app_list:
            if app.get('app_label') == 'myHomePage':
                app['name'] = _('Homepage Content')
                app['models'].append({
                    'name': self._resource_labels()['title'],
                    'object_name': 'SystemResourceMonitor',
                    'perms': {'view': True, 'add': False, 'change': False, 'delete': False},
                    'admin_url': reverse('admin:system-resources'),
                    'add_url': None,
                    'view_only': True,
                })
                if request.user.is_superuser:
                    app['models'].append({
                        'name': self._backup_labels()['title'],
                        'object_name': 'SystemBackup',
                        'perms': {'view': True, 'add': False, 'change': False, 'delete': False},
                        'admin_url': reverse('admin:system-backup'),
                        'add_url': None,
                        'view_only': True,
                    })
            for model in app['models']:
                info = (app['app_label'], model['object_name'].lower())
                try:
                    model['admin_url'] = reverse(f'admin:{info[0]}_{info[1]}_changelist')
                except Exception:
                    continue
                model_name = model_name_map.get(model['object_name'].lower())
                if model_name:
                    model['name'] = model_name
        return app_list


admin_site = CustomAdminSite(name='admin')


# Every list in this admin uses System Configuration > Items Per Page (default 20).
_original_get_changelist_instance = admin.ModelAdmin.get_changelist_instance


def _get_changelist_instance(self, request):
    if getattr(self, 'admin_site', None) is admin_site:
        self.list_per_page = SystemConfig.get_items_per_page()
    return _original_get_changelist_instance(self, request)


admin.ModelAdmin.get_changelist_instance = _get_changelist_instance

class UserAdmin(DjangoUserAdmin):
    # Inherit Django's auth UserAdmin so passwords are hashed: the change form shows
    # a read-only hash with a link to the dedicated password-change view, and the
    # add form uses UserCreationForm. A plain ModelAdmin would store raw text.
    list_display = ('username', 'email', 'first_name', 'last_name', 'is_staff', 'is_active', 'date_joined')
    list_filter = ('is_staff', 'is_active', 'groups')
    search_fields = ('username', 'first_name', 'last_name', 'email')
    ordering = ('username',)
    filter_horizontal = ('groups', 'user_permissions')
    fieldsets = (
        (None, {'fields': ('username', 'password')}),
        (_('Personal info'), {'fields': ('first_name', 'last_name', 'email')}),
        (_('Permissions'), {
            'fields': ('is_active', 'is_staff', 'is_superuser', 'groups', 'user_permissions'),
        }),
        (_('Important dates'), {'fields': ('last_login', 'date_joined')}),
    )

class GroupAdmin(admin.ModelAdmin):
    list_display = ('name',)
    search_fields = ('name',)
    ordering = ('name',)
    filter_horizontal = ('permissions',)

# Register models
admin_site.register(User, UserAdmin)
admin_site.register(Group, GroupAdmin)

# Add dark mode support to all admin classes


class DraftSaveMixin:
    def _save_as_draft(self, request, obj):
        if '_saveasdraft' not in request.POST:
            return False
        if hasattr(obj, 'is_draft'):
            obj.is_draft = True
            obj.save(update_fields=['is_draft'])
            self.message_user(request, _('Saved as draft.'))
        return True

    def response_change(self, request, obj):
        if self._save_as_draft(request, obj):
            url = reverse('admin:%s_%s_change' % (obj._meta.app_label, obj._meta.model_name), args=[obj.pk])
            return HttpResponseRedirect(url)
        return super().response_change(request, obj)

    def response_add(self, request, obj, post_url_continue=None):
        if self._save_as_draft(request, obj):
            url = reverse('admin:%s_%s_change' % (obj._meta.app_label, obj._meta.model_name), args=[obj.pk])
            return HttpResponseRedirect(url)
        return super().response_add(request, obj, post_url_continue)


class BaseAdmin(ChangedFieldsOnlyMixin, admin.ModelAdmin):
    # custom.css, dark_mode.css and dark_mode.js are loaded once for every admin page
    # by templates/admin/base_site.html. Re-adding them through Media loaded them a
    # second time after theme.css (overriding it) and created a duplicate theme toggle.
    pass


class _SecretInput(forms.PasswordInput):
    """Password box that never renders the stored value, followed by a "Clear" checkbox
    (named <field>__clear) when a value is saved."""

    def __init__(self, saved=False, clear_label='Clear', attrs=None):
        super().__init__(attrs=attrs, render_value=False)
        self.saved = saved
        self.clear_label = clear_label

    def render(self, name, value, attrs=None, renderer=None):
        box = super().render(name, value, attrs, renderer)
        if not self.saved:
            return box
        return format_html(
            '<span class="secret-input">{}<label class="secret-clear">'
            '<input type="checkbox" name="{}__clear" value="1"> {}</label></span>',
            box, name, self.clear_label,
        )


class _SecretField(forms.CharField):
    """A credential input that never renders the stored value.

    Left blank it keeps the saved value (so it does not count as a change); the
    matching "Clear" checkbox empties it.
    """

    def has_changed(self, initial, data):
        return bool((data or '').strip()) and (data or '').strip() != (initial or '')


class _SecretFieldsMixin:
    """Form fields listed in SECRET_FIELDS never render their stored value: blank keeps
    it, the "Clear" checkbox empties it. (Values are encrypted at rest by the model.)"""

    SECRET_FIELDS = ()

    def _apply_secret_widgets(self):
        zh = _is_zh_mode()
        for name in self.SECRET_FIELDS:
            if name not in self.fields:
                continue
            old = self.fields[name]
            saved = bool(getattr(self.instance, name, ''))
            placeholder = ('已保存，留空则保持不变' if zh else 'Saved - leave blank to keep') if saved else ''
            self.fields[name] = _SecretField(
                required=False,
                max_length=None,
                label=old.label,
                help_text=old.help_text,
                widget=_SecretInput(saved=saved, clear_label='清除' if zh else 'Clear', attrs={
                    'autocomplete': 'new-password', 'class': 'vTextField', 'placeholder': placeholder,
                }),
            )

    def _resolve_secrets(self, data):
        changed = {}
        for name in self.SECRET_FIELDS:
            if name not in self.fields:
                continue
            saved = getattr(self.instance, name, '') or ''
            typed = (data.get(name) or '').strip()
            if self.data.get(self.add_prefix(name) + '__clear'):
                data[name] = ''
            elif typed:
                data[name] = typed
            else:
                data[name] = saved
            changed[name] = data[name] != saved
        return changed


class ProfileAdminForm(_SecretFieldsMixin, forms.ModelForm):
    SECRET_FIELDS = ('orcid_client_secret', 'orcid_access_token', 'github_token', 'linkedin_token')

    class Meta:
        model = Profile
        fields = '__all__'

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        zh = _is_zh_mode()
        labels = {
            'orcid_id': ('ORCID ID', 'ORCID ID'),
            'google_scholar_id': ('Google Scholar ID', 'Google Scholar ID'),
            'github_username': ('GitHub Username', 'GitHub 用户名'),
            'linkedin_url': ('LinkedIn URL', 'LinkedIn 链接'),
            'researchgate_url': ('ResearchGate URL', 'ResearchGate 链接'),
            'auto_sync_orcid': ('Auto-sync ORCID', '自动同步 ORCID'),
            'auto_sync_google_scholar': ('Auto-sync Google Scholar', '自动同步 Google Scholar'),
            'auto_sync_github': ('Auto-sync GitHub', '自动同步 GitHub'),
            'orcid_client_id': ('ORCID Client ID', 'ORCID Client ID'),
            'orcid_client_secret': ('ORCID Client Secret', 'ORCID Client Secret'),
            'orcid_access_token': ('ORCID Access Token', 'ORCID 访问令牌'),
            'github_token': ('GitHub Token', 'GitHub 令牌'),
            'linkedin_token': ('LinkedIn Token', 'LinkedIn 令牌'),
        }
        helps = {
            'orcid_client_id': (
                'From ORCID Developer Tools (orcid.org > Developer tools). Register the redirect URI shown below.',
                '在 ORCID 开发者工具（orcid.org > Developer tools）中获取，并登记下方显示的回调地址。',
            ),
            'orcid_access_token': (
                'Filled in by "Authorize ORCID"; can also be pasted manually.',
                '点击“授权 ORCID”后自动填入，也可以手动粘贴。',
            ),
            'github_token': (
                'Optional. A read-only fine-grained personal access token (public repositories), for GitHub features.',
                '可选。只读的细粒度个人访问令牌（公开仓库即可），供 GitHub 相关功能使用。',
            ),
            'linkedin_token': (
                'Optional. Reserved for LinkedIn features; LinkedIn member tokens usually expire after 60 days.',
                '可选。预留给 LinkedIn 相关功能；LinkedIn 个人令牌通常 60 天后过期。',
            ),
        }
        for name, (en, zh_label) in labels.items():
            if name in self.fields:
                self.fields[name].label = zh_label if zh else en
                if name in helps:
                    self.fields[name].help_text = helps[name][1] if zh else helps[name][0]
        self._apply_secret_widgets()

    def clean(self):
        data = super().clean()
        changed = self._resolve_secrets(data)
        if changed.get('orcid_access_token'):
            self.instance.orcid_authorized_at = timezone.now() if data.get('orcid_access_token') else None
        return data


@admin.register(Profile)
class ProfileAdmin(DraftSaveMixin, BaseAdmin):
    list_display = ('get_admin_display_name', 'orcid_link', 'google_scholar_link', 'sync_status', 'actions_column')
    list_filter = ('auto_sync_orcid', 'auto_sync_google_scholar', 'is_draft')
    search_fields = ('user__username', 'orcid_id', 'google_scholar_id')
    actions = ['sync_selected']
    form = ProfileAdminForm
    readonly_fields = ('orcid_authorization', 'github_sync')
    
    class Media:
        css = {
            'all': (_static_v('css/admin.css'),)
        }
        js = (_static_v('js/admin/sync_overlay.js'), _static_v('js/admin/profile_bio_preview.js'))

    def get_fields(self, request, obj=None):
        fields = super().get_fields(request, obj)
        if SystemConfig.is_chinese_enabled():
            return fields
        return tuple(f for f in fields if f not in ('bio_zh', 'address_zh'))

    # ---------------------------------------------------------- platforms & credentials
    # Each platform's credentials sit right after its ID / link, followed by its
    # auto-sync switch, instead of in a separate group at the bottom.
    PLATFORM_FIELDS = (
        'orcid_id', 'orcid_client_id', 'orcid_client_secret', 'orcid_access_token',
        'orcid_authorization', 'auto_sync_orcid',
        'google_scholar_id', 'auto_sync_google_scholar',
        'github_username', 'github_token', 'github_sync', 'auto_sync_github',
        'linkedin_url', 'linkedin_token',
        'researchgate_url',
    )

    def get_fieldsets(self, request, obj=None):
        # Sync bookkeeping is shown in the ORCID / GitHub status rows, not as raw fields.
        hidden = {'orcid_authorized_at', 'github_contributions', 'github_synced_at'}
        fields = [f for f in self.get_fields(request, obj) if f not in hidden]
        platform = [f for f in self.PLATFORM_FIELDS if f in fields]
        rest = [f for f in fields if f not in self.PLATFORM_FIELDS]
        anchor = len(rest)
        for name in ('address_zh', 'address', 'phone', 'email'):
            if name in rest:
                anchor = rest.index(name) + 1
                break
        return [(None, {'fields': rest[:anchor] + platform + rest[anchor:]})]

    def orcid_authorization(self, obj):
        zh = _is_zh_mode()
        if not obj or not obj.pk:
            return '保存个人资料后即可授权。' if zh else 'Save the profile first, then authorize.'
        request = audit.current_request()
        callback = request.build_absolute_uri('/orcid/callback/') if request else '/orcid/callback/'
        if obj.orcid_access_token:
            when = timezone.localtime(obj.orcid_authorized_at).strftime('%Y-%m-%d %H:%M') if obj.orcid_authorized_at else ''
            status = format_html('<span class="profile-orcid-ok">{}</span>',
                                 ('已授权 {}' if zh else 'Authorized {}').format(when).strip())
            button = '重新授权' if zh else 'Re-authorize'
        else:
            status = format_html('<span class="profile-orcid-missing">{}</span>', '未授权' if zh else 'Not authorized')
            button = '授权 ORCID' if zh else 'Authorize ORCID'
        return format_html(
            '<div class="profile-orcid-auth">{}<a class="button" href="{}">{}</a></div>'
            '<div class="profile-orcid-callback">{} <code>{}</code></div>',
            status,
            reverse('admin:myHomePage_profile_orcid_authorize', args=[obj.pk]),
            button,
            '在 ORCID 开发者工具中登记的回调地址：' if zh else 'Redirect URI to register in ORCID Developer Tools:',
            callback,
        )
    orcid_authorization.short_description = _bilingual_label('ORCID Authorization', 'ORCID 授权')

    def github_sync(self, obj):
        """Status of the GitHub sync plus a "Sync now" button."""
        zh = _is_zh_mode()
        if not obj or not obj.pk:
            return '保存个人资料后即可同步。' if zh else 'Save the profile first, then sync.'
        data = obj.github_contributions or {}
        repos = obj.github_repositories.count()
        if obj.github_synced_at:
            when = timezone.localtime(obj.github_synced_at).strftime('%Y-%m-%d %H:%M')
            status = format_html(
                '<span class="profile-orcid-ok">{}</span>',
                ('上次同步 {}：{} 个公开仓库，{} 次贡献' if zh else 'Synced {}: {} public repositories, {} contributions')
                .format(when, repos, data.get('total', 0)),
            )
        else:
            status = format_html('<span class="profile-orcid-missing">{}</span>', '尚未同步' if zh else 'Not synced yet')
        source = ''
        if data.get('source') == 'html':
            source = ('热力图来自公开贡献页面（未使用令牌）。' if zh
                      else 'Heatmap read from the public contributions page (no token used).')
        elif data.get('source') == 'graphql':
            source = '热力图来自 GitHub GraphQL API（使用令牌）。' if zh else 'Heatmap from the GitHub GraphQL API (token).'
        return format_html(
            '<div class="profile-orcid-auth">{}<a class="button" href="{}">{}</a>'
            '<a class="button profile-edit-button" href="{}">{}</a></div>'
            '<div class="profile-orcid-callback">{}</div>',
            status,
            reverse('admin:myHomePage_profile_github_sync', args=[obj.pk]),
            '立即同步 GitHub' if zh else 'Sync GitHub now',
            reverse('admin:myHomePage_githubrepository_changelist') + '?profile__id__exact={}'.format(obj.pk),
            '管理仓库显示' if zh else 'Manage repositories',
            source or ('只同步公开仓库的名称和基本信息，以及贡献热力图。' if zh
                       else 'Only public repositories (name and basic info) and the contribution heatmap are synced.'),
        )
    github_sync.short_description = _bilingual_label('GitHub Sync', 'GitHub 同步')

    def github_sync_view(self, request, pk):
        from .github_service import GitHubError, sync_profile
        profile = self.get_object(request, str(pk))
        if profile is None:
            raise Http404
        if not self.has_change_permission(request, profile):
            raise PermissionDenied
        zh = _is_zh_mode()
        try:
            result = sync_profile(profile)
            messages.success(request, (
                'GitHub 同步完成：{repositories} 个公开仓库（新增 {created}，移除 {removed}），{contributions} 次贡献。' if zh
                else 'GitHub synced: {repositories} public repositories ({created} new, {removed} removed), {contributions} contributions.'
            ).format(**result))
            audit.record('sync', object_repr=str(profile),
                         message='GitHub sync: {repositories} repositories, {contributions} contributions ({source}).'.format(**result))
        except GitHubError as exc:
            messages.error(request, ('GitHub 同步失败：{}' if zh else 'GitHub sync failed: {}').format(exc))
            audit.record('sync', status='failure', object_repr=str(profile), message='GitHub sync failed: {}'.format(exc))
        return redirect(reverse('admin:myHomePage_profile_change', args=[profile.pk]))

    def orcid_authorize(self, request, pk):
        """Start ORCID OAuth for this profile; the callback stores the token on it."""
        profile = self.get_object(request, str(pk))
        if profile is None:
            raise Http404
        if not self.has_change_permission(request, profile):
            raise PermissionDenied
        change_url = reverse('admin:myHomePage_profile_change', args=[profile.pk])
        try:
            oauth = ORCIDOAuth(profile)
        except ValueError as exc:
            messages.error(request, str(exc))
            return redirect(change_url)
        state = secrets.token_urlsafe(32)
        request.session[ORCID_OAUTH_SESSION_KEY] = {'state': state, 'profile_id': profile.pk}
        # Language-neutral callback URL; it must match the one registered at ORCID.
        return redirect(oauth.get_authorization_url(request.build_absolute_uri('/orcid/callback/'), state))

    def get_form(self, request, obj=None, **kwargs):
        form = super().get_form(request, obj, **kwargs)
        markdown_help = (
            '\u652f\u6301 Markdown \u8bed\u6cd5\uff0c\u53ef\u4f7f\u7528\u5a92\u4f53\u6587\u4ef6\u7ba1\u7406\u4e2d\u751f\u6210\u7684\u94fe\u63a5\u3002'
            if _is_zh_mode()
            else _('Markdown is supported. Links generated by Media Files can be used here.')
        )
        for field_name in ('bio', 'bio_zh'):
            if field_name in form.base_fields:
                form.base_fields[field_name].help_text = markdown_help
                current_class = form.base_fields[field_name].widget.attrs.get('class', '')
                form.base_fields[field_name].widget.attrs['class'] = (
                    current_class + ' markdown-enabled-field vLargeTextField'
                ).strip()
        return _apply_zh_field_labels(form, {
            'display_name': '显示名称',
            'title': '职称',
            'institution': '机构',
            'bio': '简介',
            'bio_zh': '简介（中文）',
            'profile_image': '头像',
            'address': '地址',
            'address_zh': '地址（中文）',
            'email': '邮箱',
            'phone': '电话',
            'orcid_id': 'ORCID ID',
            'google_scholar_id': 'Google Scholar ID',
            'github_username': 'GitHub 用户名',
            'researchgate_url': 'ResearchGate 链接',
            'linkedin_url': 'LinkedIn 链接',
            'auto_sync_orcid': '自动同步 ORCID',
            'auto_sync_google_scholar': '自动同步 Google Scholar',
            'is_active': '启用',
            'is_draft': '草稿',
            'order': '排序',
        })
    
    def get_admin_display_name(self, obj):
        """获取管理界面显示名称"""
        return obj.display_name or obj.user.get_full_name() or obj.user.username
    get_admin_display_name.short_description = _('Display Name')
    get_admin_display_name.admin_order_field = 'display_name'
    
    def get_urls(self):
        urls = super().get_urls()
        custom_urls = [
            path('preview-bio/', self.admin_site.admin_view(self.preview_bio), name='profile-preview-bio'),
            path('<int:pk>/orcid-authorize/', self.admin_site.admin_view(self.orcid_authorize),
                 name='myHomePage_profile_orcid_authorize'),
            path('<int:pk>/github-sync/', self.admin_site.admin_view(self.github_sync_view),
                 name='myHomePage_profile_github_sync'),
            path('sync/<int:profile_id>/', self.admin_site.admin_view(self.sync_publications), name='sync-publications'),
        ]
        return custom_urls + urls

    def preview_bio(self, request):
        if request.method != 'POST':
            return JsonResponse({'error': _('Unsupported request method')}, status=405)
        content = request.POST.get('content', '')
        rendered = render_markdown(content) if content else ''
        return JsonResponse({'html': rendered})
    
    def sync_publications(self, request, profile_id):
        try:
            profile = Profile.objects.get(id=profile_id)
            imported_count = 0
            errors = []
            before_count = Publication.objects.count()
            
            # 获取同步间隔设置
            sync_interval = SystemConfig.objects.filter(
                category='sync_interval',
                is_active=True
            ).first()
            
            # 检查是否需要同步（仅当启用了自动同步时）
            if (profile.auto_sync_orcid or profile.auto_sync_google_scholar) and \
               sync_interval and profile.last_sync_time and \
               (timezone.now() - profile.last_sync_time).total_seconds() <= float(sync_interval.value) * 3600:
                messages.info(request, _('Time since last sync is less than the configured interval, but forced sync'))
            
            # 同步 ORCID 出版物
            if profile.orcid_id:
                try:
                    orcid_service = ORCIDService(profile.orcid_id, profile.orcid_access_token)
                    imported_count += orcid_service.sync_publications(profile)
                except Exception as e:
                    error_msg = _('ORCID sync failed: %(error)s') % {'error': str(e)}
                    errors.append(error_msg)
                    logger.error(error_msg)
            
            # 同步 Google Scholar 出版物
            if profile.google_scholar_id:
                try:
                    scholar_service = GoogleScholarService(profile.google_scholar_id)
                    imported_count += scholar_service.sync_publications(profile)
                except Exception as e:
                    error_msg = _('Google Scholar sync failed: %(error)s') % {'error': str(e)}
                    errors.append(error_msg)
                    logger.error(error_msg)

            # GitHub (public repositories + heatmap)
            github_note = self._sync_github_for(request, profile, errors)
            
            # 更新最后同步时间
            profile.last_sync_time = timezone.now()
            profile.save()
            
            # 显示所有错误信息
            for error in errors:
                messages.error(request, error)
            
            # Ensure duplicates are merged after sync
            dedupe_stats = deduplicate_publications()
            after_count = Publication.objects.count()
            net_new = max(after_count - before_count, 0)

            if net_new > 0:
                messages.success(
                    request,
                    _('Successfully synchronized %(count)d publications') % {'count': net_new}
                )
                if dedupe_stats.get("removed"):
                    messages.info(
                        request,
                        _('Deduplicated %(count)d entries') % {'count': dedupe_stats.get("removed", 0)}
                    )
            elif not errors:
                messages.info(request, _('No new publications to sync'))

            audit.record(
                'sync', status='failure' if errors else 'success', object_repr=str(profile),
                message='New publications: {}. Duplicates merged: {}.{}{}'.format(
                    net_new, dedupe_stats.get('removed', 0), github_note,
                    (' Errors: ' + ' | '.join(str(e) for e in errors)) if errors else ''),
            )
        except Exception as e:
            logger.error(f"Sync failed: {str(e)}")
            messages.error(request, _('Sync failed: %(error)s') % {'error': str(e)})
            audit.record('sync', status='failure', object_repr='Profile #{}'.format(profile_id), message=str(e))

        return HttpResponseRedirect(reverse('admin:myHomePage_profile_changelist'))
    
    def sync_status(self, obj):
        if not obj.last_sync_time:
            return format_html('<span class="sync-status never">{}</span>', _('Never synced'))
        
        now = timezone.now()
        time_diff = now - obj.last_sync_time
        
        # 获取同步间隔设置
        sync_interval = SystemConfig.objects.filter(
            category='sync_interval',
            is_active=True
        ).first()
        
        if sync_interval:
            try:
                interval_hours = float(sync_interval.value)
            except (ValueError, TypeError):
                interval_hours = 1.0
            if time_diff < timedelta(hours=interval_hours):
                status = _('Recently synced')
                status_class = 'recent'
            elif time_diff < timedelta(days=1):
                status = _('Synced today')
                status_class = 'today'
            else:
                status = _('Synced %(days)d days ago') % {'days': time_diff.days}
                status_class = 'old'
        else:
            if time_diff < timedelta(hours=1):
                status = _('Recently synced')
                status_class = 'recent'
            elif time_diff < timedelta(days=1):
                status = _('Synced today')
                status_class = 'today'
            else:
                status = _('Synced %(days)d days ago') % {'days': time_diff.days}
                status_class = 'old'

        last_time = timezone.localtime(obj.last_sync_time).strftime('%Y-%m-%d %H:%M')
        return format_html(
            '<span class="sync-status {}">{}</span> <span class="sync-time">({})</span>',
            status_class,
            status,
            last_time
        )
    
    sync_status.short_description = _('Sync Status')
    
    def actions_column(self, obj):
        edit = format_html(
            '<a href="{}" class="profile-edit-button"><i class="fas fa-pen" aria-hidden="true"></i> {}</a>',
            reverse('admin:myHomePage_profile_change', args=[obj.id]),
            '编辑' if _is_zh_mode() else 'Edit',
        )
        if not (obj.orcid_id or obj.google_scholar_id or obj.github_username):
            sync = format_html('<span class="sync-button disabled">{}</span>', _('Not configured'))
        else:
            sync = format_html(
                '<a href="{}" class="sync-button">{}</a>',
                reverse('admin:sync-publications', args=[obj.id]),
                _('Sync now')
            )
        return format_html('<div class="profile-actions">{}{}</div>', edit, sync)
    
    actions_column.short_description = _('Actions')
    
    def _sync_github_for(self, request, profile, errors):
        """GitHub part of a profile sync. Adds a success message, or appends the error to
        `errors`; returns a short note for the audit log ('' when GitHub is not set up)."""
        from .github_service import GitHubError, sync_profile
        if not (profile.github_username or '').strip():
            return ''
        zh = _is_zh_mode()
        try:
            result = sync_profile(profile)
        except GitHubError as exc:
            errors.append(('GitHub 同步失败：{}' if zh else 'GitHub sync failed: {}').format(exc))
            return ' GitHub: failed.'
        except Exception as exc:  # network / unexpected
            logger.exception('GitHub sync failed for %s', profile)
            errors.append(('GitHub 同步失败：{}' if zh else 'GitHub sync failed: {}').format(exc))
            return ' GitHub: failed.'
        messages.success(request, (
            'GitHub 已同步：{repositories} 个公开仓库，{contributions} 次贡献。' if zh
            else 'GitHub synced: {repositories} public repositories, {contributions} contributions.'
        ).format(**result))
        return ' GitHub: {repositories} repositories, {contributions} contributions ({source}).'.format(**result)

    def sync_selected(self, request, queryset):
        total_imported = 0
        batch_errors = []
        github_notes = []
        before_count = Publication.objects.count()
        sync_interval = SystemConfig.objects.filter(
            category='sync_interval',
            is_active=True
        ).first()
        
        for profile in queryset:
            try:
                # 检查是否需要同步（仅当启用了自动同步时）
                if (profile.auto_sync_orcid or profile.auto_sync_google_scholar) and \
                   sync_interval and profile.last_sync_time and \
                   (timezone.now() - profile.last_sync_time).total_seconds() <= float(sync_interval.value) * 3600:
                    messages.info(request, _('Profile %(id)d: Time since last sync is less than the configured interval, but forced sync') % {'id': profile.id})
                
                imported_count = 0
                
                # 同步 ORCID 出版物
                if profile.orcid_id:
                    orcid_service = ORCIDService(profile.orcid_id, profile.orcid_access_token)
                    imported_count += orcid_service.sync_publications(profile)
                
                # 同步 Google Scholar 出版物
                if profile.google_scholar_id:
                    scholar_service = GoogleScholarService(profile.google_scholar_id)
                    imported_count += scholar_service.sync_publications(profile)
                
                # 更新最后同步时间
                profile.last_sync_time = timezone.now()
                profile.save()
                
                total_imported += imported_count
            except Exception as e:
                logger.error(f"Sync failed (Profile {profile.id}): {str(e)}")
                messages.error(request, _('Sync failed (Profile %(id)d): %(error)s') % {'id': profile.id, 'error': str(e)})
                batch_errors.append('{}: {}'.format(profile, e))

            # GitHub runs on its own: a publication-sync failure does not skip it, and
            # vice versa.
            github_errors = []
            github_notes.append(self._sync_github_for(request, profile, github_errors))
            for error in github_errors:
                messages.error(request, error)
                batch_errors.append('{}: {}'.format(profile, error))
        
        # Ensure duplicates are merged after batch sync
        dedupe_stats = deduplicate_publications()
        after_count = Publication.objects.count()
        net_new = max(after_count - before_count, 0)

        if net_new > 0:
            messages.success(
                request,
                _('Successfully synchronized %(count)d publications') % {'count': net_new}
            )
            if dedupe_stats.get("removed"):
                messages.info(
                    request,
                    _('Deduplicated %(count)d entries') % {'count': dedupe_stats.get("removed", 0)}
                )
        audit.record(
            'sync', status='failure' if batch_errors else 'success',
            object_repr=', '.join(str(p) for p in queryset)[:200],
            message='Batch sync. New publications: {}. Duplicates merged: {}.{}{}'.format(
                net_new, dedupe_stats.get('removed', 0), ''.join(github_notes),
                (' Errors: ' + ' | '.join(batch_errors)) if batch_errors else ''),
        )

    sync_selected.short_description = _('Sync selected profiles')

    def orcid_link(self, obj):
        if obj.orcid_id:
            return format_html(
                '<a href="https://orcid.org/{}" target="_blank" rel="noopener noreferrer">{}</a>',
                obj.orcid_id,
                obj.orcid_id
            )
        return '-'
    orcid_link.short_description = _('ORCID ID')
    
    def google_scholar_link(self, obj):
        if obj.google_scholar_id:
            return format_html(
                '<a href="https://scholar.google.com/citations?user={}" target="_blank" rel="noopener noreferrer">{}</a>',
                obj.google_scholar_id,
                obj.google_scholar_id
            )
        return '-'
    google_scholar_link.short_description = _('Google Scholar ID')

class PublicationAdminForm(forms.ModelForm):
    bibtex_input = forms.CharField(
        widget=forms.Textarea(attrs={'rows': 10, 'class': 'vLargeTextField'}),
        required=False,
        label=_('BibTeX Input')
    )
    bibtex_file = forms.FileField(
        required=False,
        label=_('BibTeX File')
    )

    class Meta:
        model = Publication
        fields = '__all__'


class PublicationFileInline(admin.TabularInline):
    model = PublicationFile
    extra = 1
    fields = ('file', 'url', 'display_text', 'custom_display_text', 'is_active', 'order')
    verbose_name = _('File List')
    verbose_name_plural = _('File List')

    def get_formset(self, request, obj=None, **kwargs):
        self.verbose_name = '\u6587\u4ef6\u5217\u8868' if _is_zh_mode() else _('File List')
        self.verbose_name_plural = '\u6587\u4ef6\u5217\u8868' if _is_zh_mode() else _('File List')
        formset = super().get_formset(request, obj, **kwargs)
        if _is_zh_mode():
            for field_name, label in {
                'file': '\u6587\u4ef6',
                'url': '\u7eaf URL',
                'display_text': '\u9996\u9875\u663e\u793a\u6587\u5b57',
                'custom_display_text': '\u81ea\u5b9a\u4e49\u663e\u793a\u6587\u5b57',
                'is_active': '\u542f\u7528',
                'order': '\u6392\u5e8f',
            }.items():
                if field_name in formset.form.base_fields:
                    formset.form.base_fields[field_name].label = label
        return formset

class PublicationAdmin(DraftSaveMixin, BaseAdmin):
    form = PublicationAdminForm
    inlines = (PublicationFileInline,)
    list_display = ('title', 'get_formatted_authors', 'journal', 'year', 'display_time', 'is_active', 'is_draft', 'order')
    search_fields = ('title', 'authors', 'journal')
    list_filter = ('is_active', 'is_draft', 'year')
    
    fieldsets = (
        (_('Basic Information'), {
            'fields': ('title', 'authors', 'journal', 'year', 'date', 'is_active', 'is_draft', 'order', 'image', 'stretch_image')
        }),
        (_('Detail Page'), {
            'fields': ('enable_detail', 'detail_content', 'detail_content_zh'),
            'description': _('Paste publication detail content here. Markdown is supported.')
        }),
        (_('Author Settings'), {
            'fields': ('highlighted_authors', 'corresponding_authors'),
            'description': _('Specify authors to highlight and mark as corresponding authors')
        }),
        (_('Links'), {
            'fields': ('doi', 'url')
        }),
        (_('BibTeX Information'), {
            'fields': ('bibtex_key', 'bibtex_type', 'raw_bibtex'),
            'classes': ('collapse',)
        }),
        (_('BibTeX Import'), {
            'fields': ('bibtex_input', 'bibtex_file'),
            'description': _('Paste BibTeX data or upload a BibTeX file to automatically fill the fields')
        }),
        (_('Timestamps'), {
            'fields': ('display_time', 'created_at', 'updated_at'),
            'classes': ('collapse',)
        }),
    )
    readonly_fields = ('created_at', 'updated_at')

    class Media:
        js = (_static_v('js/admin/publication_admin.js'),)
        css = {
            'all': (_static_v('css/admin/publication_admin.css'),)
        }

    def get_form(self, request, obj=None, **kwargs):
        form = super().get_form(request, obj, **kwargs)
        return _apply_zh_field_labels(form, {
            'title': '\u6807\u9898',
            'authors': '\u4f5c\u8005',
            'journal': '\u671f\u520a/\u4f1a\u8bae',
            'year': '\u5e74\u4efd',
            'month': '\u6708\u4efd',
            'day': '\u65e5',
            'date': '\u53d1\u8868\u65e5\u671f',
            'doi': 'DOI',
            'url': 'URL',
            'enable_detail': '\u5f00\u542f\u8be6\u60c5\u9875',
            'detail_content': '\u8be6\u60c5\u5185\u5bb9',
            'detail_content_zh': '\u8be6\u60c5\u5185\u5bb9\uff08\u4e2d\u6587\uff09',
            'image': '\u56fe\u7247',
            'stretch_image': '拉伸图片',
            'highlighted_authors': '\u9ad8\u4eae\u4f5c\u8005',
            'corresponding_authors': '\u901a\u8baf\u4f5c\u8005',
            'bibtex_key': 'BibTeX \u952e',
            'bibtex_type': 'BibTeX \u7c7b\u578b',
            'raw_bibtex': '\u539f\u59cb BibTeX',
            'is_active': '\u542f\u7528',
            'is_draft': '\u8349\u7a3f',
            'order': '\u6392\u5e8f',
            'bibtex_input': 'BibTeX \u8f93\u5165',
            'bibtex_file': 'BibTeX \u6587\u4ef6',
        })

    def get_fieldsets(self, request, obj=None):
        fieldsets = super().get_fieldsets(request, obj)
        if not SystemConfig.is_chinese_enabled():
            return _strip_zh_fields(fieldsets)
        if not _is_zh_mode():
            return fieldsets
        title_map = {
            'Basic Information': '\u57fa\u672c\u4fe1\u606f',
            'Detail Page': '\u8be6\u60c5\u9875',
            'Author Settings': '\u4f5c\u8005\u8bbe\u7f6e',
            'Links': '\u94fe\u63a5',
            'BibTeX Information': 'BibTeX \u4fe1\u606f',
            'BibTeX Import': 'BibTeX \u5bfc\u5165',
            'Timestamps': '\u65f6\u95f4\u4fe1\u606f',
        }
        return tuple((title_map.get(str(title), title), opts) for title, opts in fieldsets)

    def get_formatted_authors(self, obj):
        return obj.get_formatted_authors()
    get_formatted_authors.short_description = _('Authors')

    def get_urls(self):
        urls = super().get_urls()
        custom_urls = [
            path('preview-detail/', self.admin_site.admin_view(self.preview_detail), name='publication-preview-detail'),
            path('<path:object_id>/ai-providers/', self.admin_site.admin_view(self.ai_providers), name='publication-ai-providers'),
            path('<path:object_id>/generate-detail/', self.admin_site.admin_view(self.generate_detail), name='publication-generate-detail'),
            path('<path:object_id>/save-detail/', self.admin_site.admin_view(self.save_detail), name='publication-save-detail'),
            path('parse-bibtex/', self.admin_site.admin_view(self.parse_bibtex), name='parse-bibtex'),
            path('import-bibtex/', self.admin_site.admin_view(self.import_bibtex), name='import-bibtex'),
        ]
        return custom_urls + urls

    def preview_detail(self, request):
        if request.method != 'POST':
            return JsonResponse({'error': _('Unsupported request method')}, status=405)
        content = request.POST.get('content', '')
        html = render_markdown(content) if content else ''
        return JsonResponse({'html': html})

    def _detail_preview_html(self, content):
        return render_markdown(content or '') if content else ''

    def _read_template_file(self, filename):
        path = os.path.join(settings.BASE_DIR, 'templates', filename)
        try:
            with open(path, 'r', encoding='utf-8') as handle:
                return handle.read()
        except Exception:
            return ''

    def _extract_pdf_text(self, file_path, max_chars=12000):
        if not file_path or not os.path.exists(file_path):
            return ''
        try:
            try:
                from pypdf import PdfReader
            except Exception:
                from PyPDF2 import PdfReader
            reader = PdfReader(file_path)
            chunks = []
            total = 0
            for page in getattr(reader, 'pages', []):
                try:
                    text = page.extract_text() or ''
                except Exception:
                    text = ''
                text = ' '.join(text.split())
                if not text:
                    continue
                chunks.append(text)
                total += len(text)
                if total >= max_chars:
                    break
            return ' '.join(chunks)[:max_chars]
        except Exception as exc:
            logger.warning('Failed to extract publication PDF text: %s', exc)
            return ''

    def _publication_ai_payload(self, publication, metadata):
        data = {
            'title': metadata.get('title') or publication.title,
            'authors': metadata.get('authors') or publication.authors,
            'journal': metadata.get('journal') or publication.journal,
            'year': metadata.get('year') or publication.year,
            'date': metadata.get('date') or publication.date,
            'doi': metadata.get('doi') or publication.doi,
            'url': metadata.get('url') or publication.url,
            'keywords': metadata.get('keywords') or publication.keywords,
            'raw_bibtex': metadata.get('raw_bibtex') or publication.raw_bibtex,
        }
        files = []
        pdf_chunks = []
        for item in publication.get_active_files():
            file_name = os.path.basename(item.file.name) if item.file else ''
            file_label = item.get_display_text()
            entry = {'label': file_label, 'file_name': file_name}
            if file_name.lower().endswith('.pdf') and item.file:
                pdf_text = self._extract_pdf_text(item.file.path)
                entry['extracted_text_chars'] = len(pdf_text)
                if pdf_text:
                    pdf_chunks.append('File: {} ({})\n{}'.format(file_name, file_label, pdf_text))
            files.append(entry)
        data['files'] = files
        data['pdf_text'] = '\n\n'.join(pdf_chunks)[:18000]
        return data

    def _parse_llm_detail_response(self, content):
        raw = (content or '').strip()
        if raw.startswith('```'):
            raw = raw.strip('`')
            raw = raw[4:].strip() if raw.lower().startswith('json') else raw.strip()
        try:
            data = json.loads(raw)
        except Exception:
            return {'en': raw, 'zh': ''}
        return {
            'en': str(data.get('detail_content') or data.get('en') or data.get('detail_content_en') or '').strip(),
            'zh': str(data.get('detail_content_zh') or data.get('zh') or '').strip(),
        }

    def _ai_publication(self, request, object_id):
        """The publication the AI endpoints act on, or a JsonResponse error."""
        publication = self.get_object(request, object_id)
        if publication is None:
            return None, JsonResponse({'error': _('Publication must be saved before AI generation.')}, status=404)
        if not self.has_change_permission(request, publication):
            return None, JsonResponse({'error': _('Permission denied.')}, status=403)
        return publication, None

    def ai_providers(self, request, object_id):
        """Active, complete providers - listed at once, without live calls.

        (Probing every provider on each dialog open was slow, spent tokens, and a failed
        probe even disabled the provider.) The last health-check result is passed along.
        """
        if request.method != 'GET':
            return JsonResponse({'error': _('Unsupported request method')}, status=405)
        _publication, error = self._ai_publication(request, object_id)
        if error:
            return error
        results = []
        for item in AIConfig.objects.filter(is_active=True).order_by('-is_default', 'name'):
            if not item.is_complete_for_text():
                continue
            results.append({
                'id': item.pk,
                'name': item.name,
                'provider': item.provider,
                'model_name': item.model_name,
                'is_default': item.is_default,
                'last_check_ok': item.last_check_ok,
            })
        return JsonResponse({'providers': results})

    def generate_detail(self, request, object_id):
        if request.method != 'POST':
            return JsonResponse({'error': _('Unsupported request method')}, status=405)
        publication, error = self._ai_publication(request, object_id)
        if error:
            return error
        try:
            payload = json.loads(request.body.decode('utf-8') or '{}')
        except Exception:
            payload = {}
        provider_id = payload.get('provider_id')
        if not provider_id:
            return JsonResponse({'error': _('Please select an LLM provider.')}, status=400)
        metadata = payload.get('metadata') if isinstance(payload.get('metadata'), dict) else {}
        feedback = (payload.get('feedback') or '').strip()
        previous = payload.get('previous') if isinstance(payload.get('previous'), dict) else {}
        source_data = self._publication_ai_payload(publication, metadata)
        template_zh = self._read_template_file('paper_introduction_framework.md')
        template_en = self._read_template_file('paper_introduction_framework_en.md')
        # The provider's own System Prompt (AI Configurations) replaces the default role text;
        # the output contract below is always appended because the response is parsed.
        output_contract = (
            'Task: generate publication detail content in Markdown. '
            'Return strict JSON only with keys "detail_content" and "detail_content_zh".'
        )
        user_prompt = json.dumps({
            'task': 'Generate or revise homepage publication detail introduction.',
            'metadata': source_data,
            'english_template': template_en,
            'chinese_template': template_zh,
            'previous_result': previous,
            'user_feedback': feedback,
            'requirements': [
                'detail_content must be English Markdown.',
                'detail_content_zh must be Simplified Chinese Markdown.',
                'Use the provided templates as structure, but adapt to the actual paper.',
                'Prefer evidence from PDF text when available.',
            ],
        }, ensure_ascii=False, default=str)  # dates from the saved publication
        try:
            from .ai_services import generate_text_with_provider
            content = generate_text_with_provider(provider_id, None, user_prompt, temperature=0.2,
                                                  output_contract=output_contract)
            parsed = self._parse_llm_detail_response(content)
        except Exception as exc:
            return JsonResponse({'error': str(exc)}, status=500)
        return JsonResponse({
            'detail_content': parsed['en'],
            'detail_content_zh': parsed['zh'],
            'html': self._detail_preview_html(parsed['en']),
            'html_zh': self._detail_preview_html(parsed['zh']),
        })

    def save_detail(self, request, object_id):
        if request.method != 'POST':
            return JsonResponse({'error': _('Unsupported request method')}, status=405)
        publication, error = self._ai_publication(request, object_id)
        if error:
            return error
        try:
            payload = json.loads(request.body.decode('utf-8') or '{}')
        except Exception:
            payload = {}
        publication.detail_content = payload.get('detail_content') or ''
        publication.detail_content_zh = payload.get('detail_content_zh') or ''
        publication.enable_detail = True
        publication.save(update_fields=['detail_content', 'detail_content_zh', 'enable_detail', 'updated_at'])
        audit.record('object_change', object_repr='Publication: {}'.format(publication)[:200],
                     message='AI-generated detail content saved.')
        return JsonResponse({'ok': True})

    def _entry_to_raw_bibtex(self, entry):
        database = bibtexparser.bibdatabase.BibDatabase()
        database.entries = [entry]
        return bibtexparser.dumps(database).strip()

    def parse_bibtex(self, request):
        """Parse BibTeX data"""
        if not request.user.is_authenticated:
            return JsonResponse({'error': _('Please login first')}, status=401)
            
        if request.method != 'POST':
            return JsonResponse({'error': _('Unsupported request method')}, status=405)
            
        bibtex_data = request.POST.get('bibtex_text')
        if not bibtex_data:
            return JsonResponse({'error': _('No BibTeX data provided')}, status=400)
            
        try:
            # Parse BibTeX data
            parser = bibtexparser.bparser.BibTexParser(common_strings=True)
            bib_database = bibtexparser.loads(bibtex_data, parser=parser)
            
            if not bib_database.entries:
                return JsonResponse({'error': _('No valid BibTeX entries found')}, status=400)
                
            # Get first entry
            entry = bib_database.entries[0]
            logger.info('Parsed BibTeX entry: %s', entry)
            
            # Check for existing entry with same BibTeX key
            if 'ID' in entry:
                existing = Publication.objects.filter(bibtex_key=entry['ID']).first()
                if existing:
                    return JsonResponse({
                        'error': _('Entry with BibTeX key already exists: %(key)s') % {'key': entry['ID']},
                        'exists': True,
                        'bibtex_key': entry['ID'],
                        'id': existing.id
                    }, status=400)
            
            # Process date
            date = None
            if 'year' in entry:
                try:
                    if 'month' in entry:
                        date = datetime.strptime(f"{entry['year']}-{entry['month']}", "%Y-%b").date()
                    else:
                        date = datetime.strptime(f"{entry['year']}-01-01", "%Y-%m-%d").date()
                except ValueError:
                    date = datetime.now().date()
            
            # Process authors
            authors = entry.get('author', '')
            if authors:
                # Remove any LaTeX formatting
                authors = authors.replace('\\', '').strip('{}')
            
            # Process title
            title = entry.get('title', '')
            if title:
                title = title.replace('\\', '').strip('{}')
            
            # Process journal/booktitle
            journal = entry.get('journal', '') or entry.get('booktitle', '')
            if journal:
                journal = journal.replace('\\', '').strip('{}')
            
            # Process DOI
            doi = entry.get('doi', '')
            if doi:
                doi = doi.strip('{}')
            
            # Process URL
            url = entry.get('url', '')
            if not url and doi:
                url = f"https://doi.org/{doi}"
            
            # Process keywords
            keywords = entry.get('keywords', '').split(',') if 'keywords' in entry else []
            keywords = [k.strip() for k in keywords if k.strip()]
            
            # Prepare response data
            response_data = {
                'title': title,
                'authors': authors,
                'year': entry.get('year', ''),
                'journal': journal,
                'volume': entry.get('volume', ''),
                'number': entry.get('number', ''),
                'pages': entry.get('pages', ''),
                'publisher': entry.get('publisher', ''),
                'doi': doi,
                'url': url,
                'bibtex_type': entry.get('ENTRYTYPE', ''),
                'raw_bibtex': bibtex_data,
                'bibtex_key': entry.get('ID', ''),
                'date': date.strftime('%Y-%m-%d') if date else None,
                'keywords': ', '.join(keywords),
                'highlighted_authors': '',
                'corresponding_authors': ''
            }
            
            logger.info('Response data: %s', response_data)
            return JsonResponse(response_data)
            
        except Exception as e:
            logger.error('Failed to parse BibTeX data: %s', str(e), exc_info=True)
            return JsonResponse({'error': _('Failed to parse BibTeX data: %(error)s') % {'error': str(e)}}, status=400)

    def import_bibtex(self, request):
        """Import BibTeX data in batch"""
        if not request.user.is_authenticated:
            return JsonResponse({'error': _('Please login first')}, status=401)
            
        if request.method != 'POST':
            return JsonResponse({'error': _('Unsupported request method')}, status=405)
            
        # Get BibTeX data
        bibtex_data = None
        if 'bibtex_file' in request.FILES:
            bibtex_data = request.FILES['bibtex_file'].read().decode('utf-8')
        elif 'bibtex_text' in request.POST:
            bibtex_data = request.POST['bibtex_text']
            
        if not bibtex_data:
            return JsonResponse({'error': _('No BibTeX data provided')}, status=400)
            
        try:
            # Parse BibTeX data
            parser = bibtexparser.bparser.BibTexParser(common_strings=True)
            bib_database = bibtexparser.loads(bibtex_data, parser=parser)
            
            if not bib_database.entries:
                return JsonResponse({'error': _('No valid BibTeX entries found')}, status=400)
                
            # Process each entry
            imported = 0
            skipped = 0
            errors = []
            
            for entry in bib_database.entries:
                try:
                    # Check for existing entry
                    if 'ID' in entry:
                        existing = Publication.objects.filter(bibtex_key=entry['ID']).first()
                        if existing:
                            skipped += 1
                            errors.append(_('Skipped existing entry: %(key)s') % {'key': entry['ID']})
                            continue
                    
                    # Check for existing entry by DOI
                    doi = entry.get('doi', '')
                    if doi and Publication.objects.filter(doi=doi).exists():
                        skipped += 1
                        errors.append(_('Skipped existing entry with DOI: %(doi)s') % {'doi': doi})
                        continue
                    
                    # Process date
                    date = None
                    if 'year' in entry:
                        try:
                            if 'month' in entry:
                                date = datetime.strptime(f"{entry['year']}-{entry['month']}", "%Y-%b").date()
                            else:
                                date = datetime.strptime(f"{entry['year']}-01-01", "%Y-%m-%d").date()
                        except ValueError:
                            date = datetime.now().date()
                    
                    # Process keywords
                    keywords = entry.get('keywords', '').split(',') if 'keywords' in entry else []
                    keywords = [k.strip() for k in keywords if k.strip()]
                    
                    # Create new entry
                    publication = Publication(
                        title=entry.get('title', ''),
                        authors=entry.get('author', ''),
                        year=entry.get('year', ''),
                        journal=entry.get('journal', ''),
                        doi=entry.get('doi', ''),
                        url=entry.get('url', '') or (entry.get('doi', '') and f"https://doi.org/{entry['doi']}"),
                        bibtex_type=entry.get('ENTRYTYPE', ''),
                        raw_bibtex=self._entry_to_raw_bibtex(entry),
                        bibtex_key=entry.get('ID', ''),
                        date=date,
                        keywords=', '.join(keywords)
                    )
                    publication.save()
                    imported += 1
                    
                except Exception as e:
                    errors.append(_('Failed to process entry: %(error)s') % {'error': str(e)})
                    continue
            
            # Return import results
            message = _('Successfully imported %(count)d entries') % {'count': imported}
            if skipped > 0:
                message += _('; skipped %(count)d existing entries') % {'count': skipped}
            if errors:
                message += _('; %(count)d entries failed') % {'count': len(errors)}
                
            return JsonResponse({
                'success': True,
                'message': message,
                'imported': imported,
                'skipped': skipped,
                'errors': errors
            })
            
        except Exception as e:
            return JsonResponse({'error': _('Failed to import BibTeX data: %(error)s') % {'error': str(e)}}, status=400)

class ResearchAdmin(DraftSaveMixin, BaseAdmin):
    list_display = ('title', 'enable_detail', 'is_active', 'is_draft', 'order', 'display_time', 'start_date', 'end_date', 'is_current')
    search_fields = ('title', 'title_zh', 'summary', 'summary_zh', 'description', 'description_zh')
    list_filter = ('enable_detail', 'is_current', 'is_active', 'is_draft', 'start_date')
    date_hierarchy = 'start_date'
    fieldsets = (
        (_('Basic Information'), {
            'fields': (
                'title', 'title_zh',
                'summary', 'summary_zh',
                'description', 'description_zh',
                'enable_detail', 'is_active', 'is_draft', 'order'
            )
        }),
        (_('Timeline'), {
            'fields': ('start_date', 'end_date', 'is_current')
        }),
        (_('Media'), {
            'fields': ('image', 'stretch_image')
        }),
        (_('Timestamps'), {
            'fields': ('display_time', 'created_at', 'updated_at'),
            'classes': ('collapse',)
        }),
    )
    readonly_fields = ('created_at', 'updated_at')

    def get_form(self, request, obj=None, **kwargs):
        form = super().get_form(request, obj, **kwargs)
        form = _apply_zh_field_labels(form, {
            'title': '\u6807\u9898',
            'title_zh': '\u6807\u9898\uff08\u4e2d\u6587\uff09',
            'summary': '\u6458\u8981',
            'summary_zh': '\u6458\u8981\uff08\u4e2d\u6587\uff09',
            'enable_detail': '\u5f00\u542f\u8be6\u60c5\u9875',
            'start_date': '\u5f00\u59cb\u65f6\u95f4',
            'end_date': '\u7ed3\u675f\u65f6\u95f4',
            'is_current': '\u6b63\u5728\u8fdb\u884c',
            'image': '\u56fe\u7247',
            'stretch_image': '拉伸图片',
            'is_active': '\u542f\u7528',
            'is_draft': '\u8349\u7a3f',
            'order': '\u6392\u5e8f',
        })
        return _mark_detail_content(form, 'description', 'description_zh')

    def get_fieldsets(self, request, obj=None):
        fieldsets = super().get_fieldsets(request, obj)
        if not SystemConfig.is_chinese_enabled():
            return _strip_zh_fields(fieldsets)
        return fieldsets

    class Media:
        js = (_static_v('js/admin/markdown_preview.js'),)

@admin.register(SystemConfig)
class SystemConfigAdmin(ChangedFieldsOnlyMixin, admin.ModelAdmin):
    form = SystemConfigAdminForm
    list_display = ('category_display', 'value', 'description_display', 'is_active')
    list_filter = (SystemConfigCategoryFilter, 'is_active')
    search_fields = ('category', 'value', 'description')

    change_form_template = 'admin/myHomePage/systemconfig/change_form.html'

    def _category_map(self):
        return _category_label_map()

    def _ensure_config_entries(self):
        expected = [choice[0] for choice in SystemConfig.CATEGORY_CHOICES]
        existing = set(SystemConfig.objects.values_list('category', flat=True))
        for category in expected:
            if category in existing:
                continue
            if category == 'sync_interval':
                default_value = '24'
            elif category == 'enable_chinese':
                default_value = '1'
            elif category == 'cards_per_page':
                default_value = '6'
            elif category == 'items_per_page':
                default_value = '20'
            elif category == 'resource_log_retention_hours':
                default_value = '168'
            elif category == 'audit_log_retention_days':
                default_value = '180'
            elif category == 'iframe_allowed_hosts':
                default_value = '\n'.join(SystemConfig.DEFAULT_IFRAME_ALLOWED_HOSTS)
            else:
                default_value = ''
            SystemConfig.objects.create(
                category=category,
                value=default_value,
                description='',
                is_active=True,
            )

    def category_display(self, obj):
        return self._category_map().get(obj.category, obj.category)
    category_display.short_description = _('Category')

    def description_display(self, obj):
        return self._category_map().get(obj.category, obj.description)
    description_display.short_description = _('Description')

    def get_form(self, request, obj=None, **kwargs):
        form = super().get_form(request, obj, **kwargs)
        if 'value' in form.base_fields:
            form.base_fields['value'].required = False
        if obj and obj.category == 'enable_chinese':
            enabled_label = '启用' if _is_zh_mode() else _('Enabled')
            disabled_label = '禁用' if _is_zh_mode() else _('Disabled')
            help_text = '控制是否在全站启用中文内容字段。' if _is_zh_mode() else _(
                'Control whether Chinese content fields are enabled across the site.'
            )
            form.base_fields['value'].widget = forms.RadioSelect(choices=(
                ('1', enabled_label),
                ('0', disabled_label),
            ))
            form.base_fields['value'].help_text = help_text
        if obj and obj.category == 'cards_per_page':
            form.base_fields['value'].help_text = (
                '设置首页每个栏目每页最多显示的卡片数量。'
                if _is_zh_mode()
                else _('Maximum number of cards displayed per page in each homepage section.')
            )
        if obj and obj.category == 'resource_log_retention_hours':
            form.base_fields['value'].help_text = (
                '\u8d44\u6e90\u76d1\u63a7\u5386\u53f2\u65e5\u5fd7\u4fdd\u7559\u65f6\u957f\uff08\u5c0f\u65f6\uff09\uff0c\u9ed8\u8ba4 168 \u5c0f\u65f6\u3002'
                if _is_zh_mode()
                else _('How long resource monitor logs are retained, in hours. Default is 168 hours.')
            )
        if obj and obj.category == 'items_per_page':
            form.base_fields['value'].help_text = (
                '管理后台所有列表每页最多显示的记录数，默认 20（1-500）。'
                if _is_zh_mode()
                else 'Maximum rows per page in every admin list. Default 20 (1-500).'
            )
        if obj and obj.category == 'audit_log_retention_days':
            form.base_fields['value'].help_text = (
                '登录日志和操作日志的保留天数，默认 180 天；超过期限的日志每小时自动清理一次。'
                if _is_zh_mode()
                else 'How many days login and operation logs are kept (default 180). Older entries are removed hourly.'
            )
        if obj and obj.category == 'iframe_allowed_hosts':
            form.base_fields['value'].widget = forms.Textarea(attrs={'rows': 8, 'spellcheck': 'false'})
            form.base_fields['value'].help_text = (
                'Markdown 内容中允许通过 &lt;iframe&gt; 嵌入的网站域名，每行一个（也可用逗号分隔）。'
                '只允许 https；“*.example.com”表示 example.com 的所有子域名；粘贴完整网址会自动只保留域名。'
                '留空或停用此项则不允许任何 iframe。'
                if _is_zh_mode()
                else 'Sites that Markdown content may embed with &lt;iframe&gt;, one host per line (commas also work). '
                     'Only https pages are embedded; "*.example.com" covers every subdomain of example.com; '
                     'a pasted URL is reduced to its host. Leave empty or deactivate to allow no iframes.'
            )
        if obj and obj.category == 'scholar_proxy':
            form.base_fields['value'].help_text = _('Format: http://username:password@host:port or http://host:port')
        if obj and obj.category == 'footer_items':
            if _is_zh_mode():
                form.base_fields['value'].help_text = (
                    '每个页脚项包含显示名称（必填）、图标和链接（选填）。'
                    '存储格式：{"item":[{"content":"名称","icon":"fab fa-github","href":"https://example.com"}]}'
                )
            else:
                form.base_fields['value'].help_text = (
                    'Each footer item has a display name (required) plus an optional icon and link. '
                    'Stored as {"item":[{"content":"Name","icon":"fab fa-github","href":"https://example.com"}]}'
                )
        return _apply_zh_field_labels(form, {
            'category': '分类',
            'value': '值',
            'description': '描述',
            'is_active': '启用',
        })

    def save_model(self, request, obj, form, change):
        # Allow empty values for all categories except sync_interval, which defaults to 24 hours.
        value = (obj.value or '').strip()
        if obj.category == 'enable_chinese':
            value = '1' if str(value).strip().lower() in ('1', 'true', 'on', 'yes') else '0'
        if obj.category == 'cards_per_page':
            try:
                value = str(max(1, int(float(value or '6'))))
            except (ValueError, TypeError):
                value = '6'
        if obj.category == 'resource_log_retention_hours':
            try:
                value = str(max(1.0, float(value or '168')))
            except (ValueError, TypeError):
                value = '168'
        if obj.category == 'footer_items':
            value = _validate_footer_items_json(value)
        if obj.category == 'sync_interval' and not value:
            obj.value = '24'
        elif obj.category == 'enable_chinese' and not value:
            obj.value = '1'
        elif obj.category == 'cards_per_page' and not value:
            obj.value = '6'
        elif obj.category == 'resource_log_retention_hours' and not value:
            obj.value = '168'
        elif obj.category == 'audit_log_retention_days' and not value:
            obj.value = '180'
        elif obj.category == 'items_per_page' and not value:
            obj.value = '20'
        else:
            obj.value = value
        super().save_model(request, obj, form, change)

    class Media:
        js = (
            _static_v('js/admin/systemconfig_json_validate.js'),
            _static_v('js/admin/systemconfig_switch_category.js'),
            _static_v('js/admin/footer_items_editor.js'),
        )
        css = {'all': (_static_v('css/admin/footer_items_editor.css'),)}
    
    def get_urls(self):
        urls = super().get_urls()
        custom_urls = [
            path('footer-icon-upload/', self.admin_site.admin_view(self.footer_icon_upload), name='systemconfig-footer-icon-upload'),
        ]
        return custom_urls + urls

    FOOTER_ICON_MAX_BYTES = 2 * 1024 * 1024
    FOOTER_ICON_FORMATS = {'PNG', 'JPEG', 'GIF', 'WEBP', 'ICO'}
    FOOTER_ICON_EXTENSIONS = {'.png', '.jpg', '.jpeg', '.gif', '.webp', '.ico'}

    def footer_icon_upload(self, request):
        """Store an uploaded footer icon as an active MediaFile and return its public URL.

        SVG is intentionally not accepted: media files are served from this origin and
        an SVG may carry scripts.
        """
        zh = _is_zh_mode()
        if request.method != 'POST':
            return JsonResponse({'error': 'Method not allowed.'}, status=405)
        if not self.has_change_permission(request):
            return JsonResponse({'error': '没有权限。' if zh else 'Permission denied.'}, status=403)

        uploaded = request.FILES.get('icon')
        if not uploaded:
            return JsonResponse({'error': '请选择图标文件。' if zh else 'Please choose an icon file.'}, status=400)
        if uploaded.size > self.FOOTER_ICON_MAX_BYTES:
            return JsonResponse({'error': '图标文件不能超过 2 MB。' if zh else 'The icon must not exceed 2 MB.'}, status=400)

        unsupported = (
            '仅支持 PNG、JPG、GIF、WEBP 或 ICO 格式的图片。' if zh
            else 'Only PNG, JPG, GIF, WEBP or ICO images are supported.'
        )
        if os.path.splitext(uploaded.name or '')[1].lower() not in self.FOOTER_ICON_EXTENSIONS:
            return JsonResponse({'error': unsupported}, status=400)
        try:
            from PIL import Image
            with Image.open(uploaded) as image:
                image_format = image.format
                image.verify()
        except Exception:
            return JsonResponse({'error': '文件不是有效的图片。' if zh else 'The file is not a valid image.'}, status=400)
        if image_format not in self.FOOTER_ICON_FORMATS:
            return JsonResponse({'error': unsupported}, status=400)
        uploaded.seek(0)

        name = str(request.POST.get('name') or '').strip()[:120]
        title = ('页脚图标 - {}' if zh else 'Footer icon - {}').format(name or uploaded.name)[:200]
        media_file = MediaFile(title=title, file=uploaded, is_active=True, is_draft=False)
        media_file.save()
        return JsonResponse({
            'url': reverse('media_file_access', args=[media_file.access_key]),
            'media_id': media_file.pk,
            'title': media_file.title,
        })
    
    def changelist_view(self, request, extra_context=None):
        self._ensure_config_entries()
        return super().changelist_view(request, extra_context=extra_context)

    def changeform_view(self, request, object_id=None, form_url='', extra_context=None):
        self._ensure_config_entries()
        extra_context = extra_context or {}
        category_switch_map = {}
        for config in SystemConfig.objects.all().only('id', 'category'):
            category_switch_map[config.category] = reverse('admin:myHomePage_systemconfig_change', args=[config.id])
        current_category = ''
        if object_id:
            obj = self.get_object(request, object_id)
            if obj:
                current_category = obj.category
        extra_context['systemconfig_category_switch_map'] = category_switch_map
        extra_context['systemconfig_current_category'] = current_category
        extra_context['footer_editor_labels'] = {
            **_footer_editor_labels(),
            'upload_url': reverse('admin:systemconfig-footer-icon-upload'),
        }
        return super().changeform_view(request, object_id, form_url, extra_context)


class AIConfigAdminForm(_SecretFieldsMixin, forms.ModelForm):
    SECRET_FIELDS = ('api_key',)

    class Meta:
        model = AIConfig
        fields = '__all__'

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self._apply_secret_widgets()
        # Show the prompt actually in effect: an empty value means the default.
        if 'system_prompt' in self.fields and not (self.initial.get('system_prompt') or '').strip():
            from .ai_services import DEFAULT_SYSTEM_PROMPT
            self.initial['system_prompt'] = DEFAULT_SYSTEM_PROMPT

    def clean(self):
        data = super().clean()
        self._resolve_secrets(data)
        return data

    def clean_config_json(self):
        return _validate_ai_config_json(self.cleaned_data.get('config_json', ''))


class AIConfigAdmin(ChangedFieldsOnlyMixin, admin.ModelAdmin):
    form = AIConfigAdminForm
    list_display = ('name', 'provider', 'model_name', 'token_usage', 'check_status', 'test_link', 'is_default', 'is_active', 'base_url')
    list_filter = ('provider', 'is_default', 'is_active', 'last_check_ok')
    search_fields = ('name', 'provider', 'model_name', 'base_url', 'description')
    readonly_fields = ('last_check_at', 'last_check_ok', 'last_check_message', 'usage_summary')
    actions = ('check_selected_availability', 'reset_token_usage')
    fieldsets = (
        (_('Basic Information'), {
            'fields': ('name', 'provider', 'model_name', 'base_url', 'api_key')
        }),
        (_bilingual_label('System Prompt', '系统提示词'), {
            'fields': ('system_prompt',)
        }),
        (_bilingual_label('Token Usage', 'Token 用量'), {
            'fields': ('usage_summary',)
        }),
        (_('Advanced Configuration'), {
            'fields': ('config_json', 'description', 'is_default', 'is_active')
        }),
        (_('Availability Check'), {
            'fields': ('last_check_at', 'last_check_ok', 'last_check_message'),
            'classes': ('collapse',)
        }),
    )

    def get_form(self, request, obj=None, **kwargs):
        from .ai_services import DEFAULT_SYSTEM_PROMPT
        form = super().get_form(request, obj, **kwargs)
        field = form.base_fields.get('system_prompt')
        if field is not None:
            field.widget = forms.Textarea(attrs={'rows': 6, 'class': 'vLargeTextField'})
            field.initial = DEFAULT_SYSTEM_PROMPT
            field.help_text = (
                '发送给该模型的系统提示词（角色与写作要求），用于 AI 生成论文详情等。'
                '输出格式要求（返回 JSON）会自动附加，无需写在这里。清空后恢复默认。'
                if _is_zh_mode() else
                'System prompt sent to this model (role and writing rules), used by AI generation such as '
                'publication details. The required output format (JSON) is appended automatically. '
                'Clear it to go back to the default.'
            )
        if 'config_json' in form.base_fields:
            form.base_fields['config_json'].required = False
            form.base_fields['config_json'].help_text = (
                '\u004a\u0053\u004f\u004e \u683c\u5f0f\u3002\u793a\u4f8b\uff1a{"temperature":0.2,"max_tokens":2048}'
                if _is_zh_mode()
                else _('JSON format. Example: {"temperature":0.2,"max_tokens":2048}')
            )
        return _apply_zh_field_labels(form, {
            'name': '\u540d\u79f0',
            'system_prompt': '系统提示词',
            'provider': '\u63d0\u4f9b\u5546',
            'base_url': '\u0042\u0061\u0073\u0065 \u0055\u0052\u004c',
            'api_key': '\u0041\u0050\u0049 \u5bc6\u94a5',
            'model_name': '\u6a21\u578b',
            'config_json': '\u914d\u7f6e \u004a\u0053\u004f\u004e',
            'description': '\u63cf\u8ff0',
            'is_default': '\u9ed8\u8ba4',
            'is_active': '\u542f\u7528',
            'last_check_at': '\u4e0a\u6b21\u68c0\u6d4b\u65f6\u95f4',
            'last_check_ok': '\u4e0a\u6b21\u68c0\u6d4b\u7ed3\u679c',
            'last_check_message': '\u4e0a\u6b21\u68c0\u6d4b\u4fe1\u606f',
        })

    def save_model(self, request, obj, form, change):
        from .ai_services import DEFAULT_SYSTEM_PROMPT
        # Unchanged default text is stored as empty, so later improvements of the default apply.
        if (obj.system_prompt or '').strip() == DEFAULT_SYSTEM_PROMPT.strip():
            obj.system_prompt = ''
        if obj.is_default:
            AIConfig.objects.exclude(pk=obj.pk).update(is_default=False)
        super().save_model(request, obj, form, change)

    # ---- token usage ----
    @staticmethod
    def _fmt(n):
        n = int(n or 0)
        if n >= 1_000_000:
            return '{:.2f}M'.format(n / 1_000_000)
        if n >= 10_000:
            return '{:.1f}K'.format(n / 1000)
        return '{:,}'.format(n)

    def token_usage(self, obj):
        zh = _is_zh_mode()
        if not obj.request_count:
            return format_html('<span class="ai-usage-empty">{}</span>', '未使用' if zh else 'Unused')
        title = ('输入 {} / 输出 {} / 共 {} 次调用' if zh else 'Input {} / output {} / {} calls').format(
            '{:,}'.format(obj.prompt_tokens), '{:,}'.format(obj.completion_tokens), obj.request_count)
        return format_html(
            '<span class="ai-usage" title="{}"><strong>{}</strong> <small>{} {}</small></span>',
            title, self._fmt(obj.total_tokens), obj.request_count, '次' if zh else 'calls')
    token_usage.short_description = _bilingual_label('Tokens used', 'Token 消耗')
    token_usage.admin_order_field = 'total_tokens'

    def usage_summary(self, obj):
        zh = _is_zh_mode()
        if not obj or not obj.pk or not obj.request_count:
            return '尚未调用。' if zh else 'Not used yet.'
        last = timezone.localtime(obj.last_used_at).strftime('%Y-%m-%d %H:%M') if obj.last_used_at else '-'
        rows = [
            ('总计' if zh else 'Total', '{:,}'.format(obj.total_tokens)),
            ('输入' if zh else 'Input', '{:,}'.format(obj.prompt_tokens)),
            ('输出' if zh else 'Output', '{:,}'.format(obj.completion_tokens)),
            ('调用次数' if zh else 'Calls', '{:,}'.format(obj.request_count)),
            ('最近使用' if zh else 'Last used', last),
        ]
        cells = format_html_join('', '<div class="ai-usage-cell"><span>{}</span><strong>{}</strong></div>', rows)
        note = ('按服务商返回的 usage 统计，包含生成和可用性检测。' if zh
                else "As reported by the provider's usage field; includes generations and availability checks.")
        return format_html('<div class="ai-usage-grid">{}</div><div class="help">{}</div>', cells, note)
    usage_summary.short_description = _bilingual_label('Usage', '用量')

    def reset_token_usage(self, request, queryset):
        queryset.update(request_count=0, prompt_tokens=0, completion_tokens=0, total_tokens=0, last_used_at=None)
        self.message_user(request, '已清零所选模型的 Token 统计。' if _is_zh_mode() else 'Token counters reset.')
    reset_token_usage.short_description = _bilingual_label('Reset token counters', '清零 Token 统计')

    def get_urls(self):
        urls = super().get_urls()
        custom_urls = [
            path(
                '<path:object_id>/check/',
                self.admin_site.admin_view(self.check_view),
                name='myHomePage_aiconfig_check',
            ),
            path(
                'check-all/',
                self.admin_site.admin_view(self.check_all_view),
                name='myHomePage_aiconfig_check_all',
            ),
        ]
        return custom_urls + urls

    def changelist_view(self, request, extra_context=None):
        extra_context = extra_context or {}
        extra_context['ai_check_all_url'] = reverse('admin:myHomePage_aiconfig_check_all')
        return super().changelist_view(request, extra_context=extra_context)

    def check_status(self, obj):
        if obj.last_check_ok is True:
            label = '\u6b63\u5e38' if _is_zh_mode() else 'OK'
            color = '#15803d'
        elif obj.last_check_ok is False:
            label = '\u5931\u8d25' if _is_zh_mode() else 'Failed'
            color = '#b91c1c'
        else:
            label = '\u672a\u68c0\u6d4b' if _is_zh_mode() else 'Not checked'
            color = '#6b7280'
        return format_html('<span style="color:{};font-weight:700;">{}</span>', color, label)
    check_status.short_description = _('Availability')

    def test_link(self, obj):
        url = reverse('admin:myHomePage_aiconfig_check', args=[obj.pk])
        label = '\u68c0\u6d4b' if _is_zh_mode() else 'Test'
        return format_html('<a class="button" href="{}">{}</a>', url, label)
    test_link.short_description = _('Keep-alive Test')

    def _message_check_results(self, request, results):
        ok_count = sum(1 for item in results if item.get('ok') is True)
        skipped_count = sum(1 for item in results if item.get('ok') is None)
        failed = [item for item in results if item.get('ok') is False]
        if failed:
            detail = '; '.join('{}: {}'.format(item.get('name', ''), item.get('detail', '')) for item in failed[:3])
            messages.warning(
                request,
                _('%(ok)s provider(s) available, %(failed)s failed, %(skipped)s skipped. %(detail)s') % {
                    'ok': ok_count,
                    'failed': len(failed),
                    'skipped': skipped_count,
                    'detail': detail,
                }
            )
        else:
            messages.success(
                request,
                _('%(ok)s provider(s) available, %(skipped)s skipped.') % {
                    'ok': ok_count,
                    'skipped': skipped_count,
                }
            )

    def check_view(self, request, object_id):
        from .ai_services import check_ai_config
        obj = self.get_object(request, object_id)
        if obj is None:
            messages.error(request, _('AI Configuration does not exist.'))
            return redirect('admin:myHomePage_aiconfig_changelist')
        self._message_check_results(request, [check_ai_config(obj)])
        return redirect('admin:myHomePage_aiconfig_changelist')

    def check_all_view(self, request):
        from .ai_services import check_all_ai_configs
        self._message_check_results(request, check_all_ai_configs())
        return redirect('admin:myHomePage_aiconfig_changelist')

    def check_selected_availability(self, request, queryset):
        from .ai_services import check_all_ai_configs
        self._message_check_results(request, check_all_ai_configs(queryset))
    check_selected_availability.short_description = _('Run keep-alive test for selected AI configurations')

    class Media:
        js = (_static_v('js/admin/ai_config_json_validate.js'),)
        css = {'all': (_static_v('css/admin/publication_admin.css'),)}  # token usage styles

class NewsAdmin(DraftSaveMixin, BaseAdmin):
    list_display = ('title', 'enable_detail', 'is_active', 'is_draft', 'order', 'display_time', 'created_at', 'updated_at')
    list_filter = ('enable_detail', 'is_active', 'is_draft')
    search_fields = ('title', 'title_zh', 'summary', 'summary_zh', 'content', 'content_zh')
    ordering = ('-order', '-display_time')
    fieldsets = (
        (_('Basic Information'), {
            'fields': (
                'title', 'title_zh',
                'summary', 'summary_zh',
                'content', 'content_zh',
                'enable_detail', 'is_active', 'is_draft', 'order'
            )
        }),
        (_('Media'), {
            'fields': ('image', 'stretch_image')
        }),
        (_('Timestamps'), {
            'fields': ('display_time', 'created_at', 'updated_at'),
            'classes': ('collapse',)
        }),
    )
    readonly_fields = ('created_at', 'updated_at')

    def get_fieldsets(self, request, obj=None):
        fieldsets = super().get_fieldsets(request, obj)
        if not SystemConfig.is_chinese_enabled():
            return _strip_zh_fields(fieldsets)
        return fieldsets

    def get_form(self, request, obj=None, **kwargs):
        form = super().get_form(request, obj, **kwargs)
        form = _apply_zh_field_labels(form, {
            'title': '标题',
            'title_zh': '标题（中文）',
            'summary': '\u6458\u8981',
            'summary_zh': '\u6458\u8981\uff08\u4e2d\u6587\uff09',
            'enable_detail': '\u5f00\u542f\u8be6\u60c5\u9875',
            'image': '图片',
            'stretch_image': '拉伸图片',
            'is_active': '启用',
            'is_draft': '草稿',
            'order': '排序',
        })
        return _mark_detail_content(form, 'content', 'content_zh')

    class Media:
        js = (_static_v('js/admin/markdown_preview.js'),)



class SectionItemInline(admin.StackedInline):
    # Stacked (not tabular): each item gets room for Markdown content, the
    # Translate / Preview actions and the detail-page switch.
    model = SectionItem
    extra = 0
    ordering = ('order', 'id')
    fieldsets = (
        (None, {'fields': (('title', 'title_zh'), 'content', 'content_zh',
                           ('enable_detail', 'is_active', 'is_draft'),
                           'detail_content', 'detail_content_zh',  # shown only when enable_detail is ticked
                           ('order', 'display_time'))}),
    )

    def get_fieldsets(self, request, obj=None):
        fieldsets = super().get_fieldsets(request, obj)
        if SystemConfig.is_chinese_enabled():
            return fieldsets
        cleaned = []
        for name, opts in fieldsets:
            rows = []
            for row in opts['fields']:
                if isinstance(row, (tuple, list)):
                    row = tuple(f for f in row if not f.endswith('_zh'))
                    if row:
                        rows.append(row if len(row) > 1 else row[0])
                elif not row.endswith('_zh'):
                    rows.append(row)
            cleaned.append((name, dict(opts, fields=tuple(rows))))
        return tuple(cleaned)

    def formfield_for_dbfield(self, db_field, request, **kwargs):
        formfield = super().formfield_for_dbfield(db_field, request, **kwargs)
        if db_field.name in ('detail_content', 'detail_content_zh'):
            formfield.help_text = (
                '详情页显示的内容，支持 Markdown；留空时显示上面的内容。' if _is_zh_mode()
                else 'Shown on the detail page (Markdown). Falls back to the content above when empty.'
            )
        if _is_zh_mode():
            label_map = {
                'title': '标题',
                'title_zh': '标题（中文）',
                'content': '内容',
                'content_zh': '内容（中文）',
                'enable_detail': '启用详情页',
                'detail_content': '详情页内容',
                'detail_content_zh': '详情页内容（中文）',
                'is_active': '启用',
                'is_draft': '草稿',
                'order': '排序',
                'display_time': '显示时间',
            }
            if db_field.name in label_map:
                formfield.label = label_map[db_field.name]
        return formfield


@admin.register(Section)
class SectionAdmin(DraftSaveMixin, BaseAdmin):
    class Media:
        js = (_static_v('js/admin/markdown_preview.js'), _static_v('js/admin/section_items_admin.js'))
        css = {'all': (_static_v('css/admin/section_items_admin.css'),)}

    list_display = ('title', 'order', 'display_time', 'is_active', 'is_draft', 'created_at', 'updated_at')
    inlines = (SectionItemInline,)
    list_filter = ('is_active', 'is_draft')
    search_fields = ('title', 'title_zh', 'items__title', 'items__content')
    ordering = ('order', '-created_at')
    fieldsets = (
        (_('Basic Information'), {
            'fields': ('title', 'title_zh', 'is_active', 'is_draft', 'order')
        }),
        (_('Timestamps'), {
            'fields': ('display_time', 'created_at', 'updated_at'),
            'classes': ('collapse',)
        }),
    )
    readonly_fields = ('created_at', 'updated_at')

    def get_form(self, request, obj=None, **kwargs):
        form = super().get_form(request, obj, **kwargs)
        return _apply_zh_field_labels(form, {
            'title': '栏目标题',
            'title_zh': '栏目标题（中文）',
            'is_active': '启用',
            'is_draft': '草稿',
            'order': '排序',
        })

    def get_fieldsets(self, request, obj=None):
        fieldsets = super().get_fieldsets(request, obj)
        if not SystemConfig.is_chinese_enabled():
            return _strip_zh_fields(fieldsets)
        return fieldsets


@admin.register(MediaFile)
class MediaFileAdmin(DraftSaveMixin, BaseAdmin):
    list_display = ('title', 'file_url', 'markdown_link', 'is_active', 'is_draft', 'created_at')
    list_filter = ('is_active', 'is_draft')
    search_fields = ('title', 'file')
    ordering = ('-created_at',)
    readonly_fields = ('created_at', 'updated_at', 'file_url', 'markdown_link')
    fieldsets = (
        (_('Basic Information'), {
            'fields': ('title', 'file', 'is_active', 'is_draft')
        }),
        (_('Markdown Usage'), {
            'fields': ('file_url', 'markdown_link'),
            'description': _('Copy the generated URL/Markdown and use it in markdown-enabled fields.')
        }),
        (_('Timestamps'), {
            'fields': ('created_at', 'updated_at'),
            'classes': ('collapse',)
        }),
    )

    def file_url(self, obj):
        if not obj.file or not obj.access_key:
            return '-'
        url = reverse('media_file_access', args=[obj.access_key])
        return format_html(
            '<a href="{}" target="_blank" rel="noopener noreferrer">{}</a>',
            url,
            url
        )
    file_url.short_description = _('File URL')

    def markdown_link(self, obj):
        if not obj.file or not obj.access_key:
            return '-'
        alt_text = obj.title or 'resource'
        lower_name = (obj.file.name or '').lower()
        access_url = reverse('media_file_access', args=[obj.access_key])
        if lower_name.endswith(('.png', '.jpg', '.jpeg', '.gif', '.webp', '.svg')):
            markdown = '![{}]({})'.format(alt_text, access_url)
        else:
            markdown = '[{}]({})'.format(alt_text, access_url)
        return format_html('<code>{}</code>', markdown)
    markdown_link.short_description = _('Markdown Snippet')

    def get_form(self, request, obj=None, **kwargs):
        form = super().get_form(request, obj, **kwargs)
        if 'title' in form.base_fields:
            form.base_fields['title'].help_text = _('Leave empty to auto-fill from selected filename')
        return _apply_zh_field_labels(form, {
            'title': '标题',
            'file': '文件',
            'is_active': '启用',
            'is_draft': '草稿',
        })

    # ------------------------------------------------------------ file manager
    # The changelist is replaced by a file manager over MEDIA_ROOT (myHomePage/file_manager.py).
    # The add/change forms stay available for a record's title and Active/Draft flags.

    FM_SORTS = ('name', '-name', 'size', '-size', 'modified', '-modified')
    FM_FILTERS = ('all', 'image', 'document', 'unused')

    def get_urls(self):
        custom = [
            path('files/action/', self.admin_site.admin_view(self.file_action), name='mediafile-file-action'),
            path('files/raw/', self.admin_site.admin_view(self.file_raw), name='mediafile-file-raw'),
        ]
        return custom + super().get_urls()

    @staticmethod
    def _fm_labels(zh):
        pairs = {
            'title': ('File Manager', '文件管理'),
            'folders': ('Folders', '文件夹'),
            'all_files': ('All media', '全部文件'),
            'unused_files': ('Unused files', '未使用的文件'),
            'total': ('Total', '合计'),
            'files_unit': ('files', '个文件'),
            'search_placeholder': ('Search all file names', '搜索所有文件名'),
            'search': ('Search', '搜索'),
            'clear': ('Clear', '清除'),
            'filter_all': ('All', '全部'),
            'filter_image': ('Images', '图片'),
            'filter_document': ('Documents', '文档'),
            'filter_unused': ('Unused', '未使用'),
            'sort': ('Sort', '排序'),
            'sort_name': ('Name A-Z', '名称 A-Z'),
            'sort_-name': ('Name Z-A', '名称 Z-A'),
            'sort_size': ('Smallest first', '从小到大'),
            'sort_-size': ('Largest first', '从大到小'),
            'sort_modified': ('Oldest first', '最早修改'),
            'sort_-modified': ('Newest first', '最近修改'),
            'new_folder': ('New Folder', '新建文件夹'),
            'upload': ('Upload Files', '上传文件'),
            'drop_title': ('Drop files here or click to choose', '拖拽文件到这里，或点击选择'),
            'drop_hint': ('Images, PDF, Office documents, archives, audio and video; up to 50 MB each. HTML and SVG are not accepted.',
                          '支持图片、PDF、Office 文档、压缩包、音视频，单个不超过 50 MB；不接受 HTML 和 SVG。'),
            'readonly_note': ('Files in this folder are managed by their records. Files no record uses any more can be deleted here.',
                              '此文件夹中的文件由对应的内容记录管理；不再被使用的文件可以在这里删除。'),
            'private_note': ('Private folder: these files are only downloadable through their publication pages, never by direct link.',
                             '私有文件夹：这些文件只能通过论文页面下载，不能直接链接访问。'),
            'col_name': ('Name', '名称'),
            'col_size': ('Size', '大小'),
            'col_modified': ('Modified', '修改时间'),
            'col_used_by': ('Used by', '使用位置'),
            'col_actions': ('Actions', '操作'),
            'unused': ('Unused', '未使用'),
            'unregistered': ('Not published', '未发布'),
            'inactive': ('Inactive', '未启用'),
            'draft': ('Draft', '草稿'),
            'private': ('Private', '私有'),
            'linked_path': ('linked by path', '按路径链接'),
            'linked_key': ('linked', '已链接'),
            'copy_link': ('Copy link', '复制链接'),
            'copy_markdown': ('Copy Markdown', '复制 Markdown'),
            'copied': ('Copied', '已复制'),
            'download': ('Download', '下载'),
            'rename': ('Rename', '重命名'),
            'move': ('Move', '移动'),
            'details': ('Details', '详情'),
            'publish': ('Publish', '发布'),
            'delete': ('Delete', '删除'),
            'delete_selected': ('Delete selected', '删除所选'),
            'selected': ('selected', '项已选'),
            'select_all': ('Select all', '全选'),
            'empty': ('This folder is empty.', '此文件夹为空。'),
            'no_results': ('No files match.', '没有匹配的文件。'),
            'search_results': ('Search results for', '搜索结果：'),
            'up': ('Parent folder', '上一级'),
            'root': ('Media', '媒体根目录'),
            'cancel': ('Cancel', '取消'),
            'ok': ('OK', '确定'),
            'folder_name': ('Folder name', '文件夹名称'),
            'new_name': ('New name', '新名称'),
            'move_to': ('Move to folder', '移动到文件夹'),
            'confirm_delete': ('Delete {n} item(s)? This cannot be undone.', '确定删除 {n} 项吗？此操作无法撤销。'),
            'confirm_links': ('These records link to it and the links will break:', '以下内容链接了它，删除后链接会失效：'),
            'confirm_move_links': ('These records link to it by path; renaming or moving breaks those links:', '以下内容按路径链接了它，重命名或移动后链接会失效：'),
            'cannot_delete': ('Used by a record; change it there first', '仍被内容记录使用，请先在记录中修改'),
            'preview': ('Preview', '预览'),
            'edit': ('Edit', '编辑'),
            'more': ('More', '更多'),
            'edit_title': ('Edit file', '编辑文件'),
            'file_name': ('File name', '文件名'),
            'title_label': ('Title', '标题'),
            'title_hint': ('Used as the link text in Markdown snippets.', '用作 Markdown 片段中的链接文字。'),
            'active_label': ('Active - the public link works', '启用 - 公开链接可以访问'),
            'draft_label': ('Draft', '草稿'),
            'info_path': ('Path', '路径'),
            'info_type': ('Type', '类型'),
            'info_size': ('Size', '大小'),
            'info_modified': ('Modified', '修改时间'),
            'info_dimensions': ('Dimensions', '尺寸'),
            'info_used_by': ('Used by', '使用位置'),
            'info_link': ('Public link', '公开链接'),
            'none': ('None', '无'),
            'save': ('Save', '保存'),
            'managed_note': ('This file belongs to its record; change it from the record.', '此文件属于对应的内容记录，请在记录中修改。'),
            'open_record': ('Open record', '打开记录'),
            'loading': ('Loading...', '加载中…'),
            'preview_failed': ('Preview failed to load.', '预览加载失败。'),
            'too_large': ('This file is too large to preview; download it instead.', '文件过大，无法预览，请下载查看。'),
            'truncated': ('Only the beginning of the file is shown.', '仅显示文件开头部分。'),
        }
        return {key: (zh_text if zh else en) for key, (en, zh_text) in pairs.items()}

    def _fm_redirect(self, request, source=None):
        source = source if source is not None else request.POST
        params = {
            'path': source.get('return_path', source.get('path', '')),
            'q': source.get('q', ''),
            'filter': source.get('filter', ''),
            'sort': source.get('sort', ''),
        }
        query = urlencode({k: v for k, v in params.items() if v and v != 'all' and v != 'name'})
        url = reverse('admin:myHomePage_mediafile_changelist')
        return redirect(url + ('?' + query if query else ''))

    @staticmethod
    def _fm_meta(entry):
        """Per-file data for the Edit / Preview dialogs."""
        from django.template.defaultfilters import filesizeformat
        owner = next((ref for ref in entry.references if ref.via == 'field'), None)
        return {
            'path': entry.path,
            'name': entry.name,
            'ext': os.path.splitext(entry.name)[1].lstrip('.').upper(),
            'kind': entry.kind,
            'preview': entry.preview,
            'size': entry.size,
            'size_label': str(filesizeformat(entry.size)),
            'modified': timezone.localtime(entry.modified).strftime('%Y-%m-%d %H:%M'),
            'editable': entry.editable,
            'title': entry.record.title if entry.record else '',
            'is_active': entry.record.is_active if entry.record else True,
            'is_draft': entry.record.is_draft if entry.record else False,
            'url': entry.public_url,
            'raw_url': reverse('admin:mediafile-file-raw') + '?' + urlencode({'path': entry.path}),
            'owner_url': owner.url if owner else '',
            'refs': [{'label': r.label, 'url': r.url, 'via': r.via} for r in entry.references],
        }

    def changelist_view(self, request, extra_context=None):
        if not self.has_view_or_change_permission(request):
            raise PermissionDenied
        zh = _is_zh_mode()
        labels = self._fm_labels(zh)
        os.makedirs(os.path.join(fm.media_root(), fm.UPLOAD_ROOT), exist_ok=True)

        q = (request.GET.get('q') or '').strip()[:100]
        current_filter = request.GET.get('filter') if request.GET.get('filter') in self.FM_FILTERS else 'all'
        sort = request.GET.get('sort') if request.GET.get('sort') in self.FM_SORTS else 'name'
        try:
            current = fm.normalize(request.GET.get('path', ''))
            if current and not os.path.isdir(fm.absolute(current)):
                raise fm.FileManagerError('Folder not found.', '文件夹不存在。')
        except fm.FileManagerError as exc:
            messages.error(request, exc.text(zh))
            current = ''

        index = fm.ReferenceIndex()
        all_files = index.annotate(fm.walk_files(''))
        unused_total = sum(1 for f in all_files if not f.used)
        top_folders, _top_files = fm.list_folder('', zh)

        if q:
            mode = 'search'
            folders = []
            files = [f for f in all_files if q.lower() in f.name.lower()][:fm.SEARCH_LIMIT]
        elif current_filter != 'all' and not current:
            mode = 'global'
            folders, files = [], all_files
        else:
            mode = 'folder'
            folders, files = fm.list_folder(current, zh)
            index.annotate(files)
        if current_filter == 'image':
            files = [f for f in files if f.kind == 'image']
        elif current_filter == 'document':
            files = [f for f in files if f.kind in ('pdf', 'document')]
        elif current_filter == 'unused':
            files = [f for f in files if not f.used]
        if current_filter != 'all':
            folders = []

        key, reverse_order = sort.lstrip('-'), sort.startswith('-')
        sort_key = {
            'name': lambda e: (e.label or e.name).lower(),
            'size': lambda e: e.size,
            'modified': lambda e: e.modified,
        }[key]
        folders = sorted(folders, key=sort_key, reverse=reverse_order)
        files = sorted(files, key=sort_key, reverse=reverse_order)

        crumbs = []
        if current:
            parts = current.split('/')
            for i, part in enumerate(parts):
                crumbs.append({
                    'label': fm.folder_label(part, zh) if i == 0 else part,
                    'path': '/'.join(parts[:i + 1]),
                })
        editable_here = mode == 'folder' and fm.is_editable(current)
        context = {
            **self.admin_site.each_context(request),
            'title': labels['title'],
            'labels': labels,
            'opts': self.model._meta,
            'current': current,
            'parent': current.rsplit('/', 1)[0] if '/' in current else '',
            'active_root': fm.top_folder(current),
            'crumbs': crumbs,
            'mode': mode,
            'q': q,
            'current_filter': current_filter,
            'sort': sort,
            'sorts': [(s, labels['sort_' + s]) for s in self.FM_SORTS],
            'filters': [(f, labels['filter_' + f]) for f in self.FM_FILTERS],
            'folders': folders,
            'files': files,
            'top_folders': top_folders,
            'total_files': len(all_files),
            'total_size': sum(f.size for f in all_files),
            'unused_total': unused_total,
            'editable_here': editable_here,
            'readonly_here': mode == 'folder' and bool(current) and not fm.is_editable(current),
            'private_here': mode == 'folder' and fm.is_private(current),
            'upload_root': fm.UPLOAD_ROOT,
            'can_add': self.has_add_permission(request),
            'can_change': self.has_change_permission(request),
            'can_delete': self.has_delete_permission(request),
            'move_targets': fm.editable_folders(),
            'upload_extensions': ','.join(sorted(fm.UPLOAD_EXTENSIONS)),
            'js_labels': {k: labels[k] for k in (
                'copied', 'cancel', 'ok', 'folder_name', 'new_name', 'move_to', 'confirm_delete',
                'confirm_links', 'confirm_move_links', 'new_folder', 'rename', 'move', 'drop_title',
                'selected', 'upload', 'delete', 'preview', 'edit', 'edit_title', 'file_name', 'title_label',
                'title_hint', 'active_label', 'draft_label', 'info_path', 'info_type', 'info_size',
                'info_modified', 'info_dimensions', 'info_used_by', 'info_link', 'none', 'save',
                'managed_note', 'open_record', 'loading', 'preview_failed', 'too_large', 'truncated',
                'download', 'linked_path', 'linked_key')} | {'uploads_label': fm.folder_label(fm.UPLOAD_ROOT, zh)},
            'file_meta': {f.path: self._fm_meta(f) for f in files},
        }
        request.current_app = self.admin_site.name
        return TemplateResponse(request, 'admin/myHomePage/mediafile/file_manager.html', context)

    def file_action(self, request):
        if request.method != 'POST':
            return JsonResponse({'error': 'Method not allowed.'}, status=405)
        zh = _is_zh_mode()
        action = request.POST.get('action', '')
        force = request.POST.get('force') == '1'
        needed = {
            'upload': self.has_add_permission, 'mkdir': self.has_add_permission,
            'register': self.has_add_permission, 'rename': self.has_change_permission,
            'move': self.has_change_permission, 'update': self.has_change_permission,
            'delete': self.has_delete_permission,
        }.get(action)
        if needed is None:
            messages.error(request, '未知操作。' if zh else 'Unknown action.')
            return self._fm_redirect(request)
        if not needed(request):
            raise PermissionDenied

        def report(exc):
            text = exc.text(zh)
            if exc.references:
                text += ' ' + '; '.join(ref.label for ref in exc.references[:5])
            messages.error(request, text)

        index = fm.ReferenceIndex()
        target = request.POST.get('path', '')
        try:
            if action == 'upload':
                folder = request.POST.get('folder', '')
                saved, errors = fm.upload(folder, request.FILES.getlist('files'))
                for exc in errors:
                    report(exc)
                for name in saved:
                    audit.record('object_add', object_repr='media/' + name, message='File manager: uploaded')
                if saved:
                    messages.success(request, ('已上传 {} 个文件。' if zh else 'Uploaded {} file(s).').format(len(saved)))
                elif not errors:
                    messages.warning(request, '请选择要上传的文件。' if zh else 'Please choose files to upload.')
            elif action == 'mkdir':
                rel = fm.make_folder(request.POST.get('folder', ''), request.POST.get('name', ''))
                audit.record('object_add', object_repr='media/' + rel, message='File manager: created folder')
                messages.success(request, ('已创建文件夹 {}。' if zh else 'Created folder {}.').format(rel.rsplit('/', 1)[-1]))
            elif action == 'rename':
                rel = fm.rename(target, request.POST.get('name', ''), index, force)
                audit.record('object_change', object_repr='media/' + rel,
                             message='File manager: renamed from media/{}'.format(fm.normalize(target)))
                messages.success(request, ('已重命名为 {}。' if zh else 'Renamed to {}.').format(rel.rsplit('/', 1)[-1]))
            elif action == 'move':
                rel = fm.move(target, request.POST.get('dest', ''), index, force)
                audit.record('object_change', object_repr='media/' + rel,
                             message='File manager: moved from media/{}'.format(fm.normalize(target)))
                messages.success(request, ('已移动到 {}。' if zh else 'Moved to {}.').format(rel.rsplit('/', 1)[0]))
            elif action == 'update':
                before = fm.normalize(target)
                rel = fm.update_meta(
                    target, index,
                    name=request.POST.get('name', ''),
                    title=request.POST.get('title', ''),
                    is_active=request.POST.get('is_active') == '1',
                    is_draft=request.POST.get('is_draft') == '1',
                    force=force,
                )
                note = '' if rel == before else ' (renamed from media/{})'.format(before)
                audit.record('object_change', object_repr='media/' + rel, message='File manager: edited' + note)
                messages.success(request, ('已保存 {}。' if zh else 'Saved {}.').format(rel.rsplit('/', 1)[-1]))
            elif action == 'register':
                record = fm.register(target)
                audit.record('object_add', object_repr='media/' + record.file.name, message='File manager: published')
                messages.success(request, '已发布，现在可以复制链接。' if zh else 'Published; the link can be copied now.')
            elif action == 'delete':
                paths = request.POST.getlist('paths') or ([target] if target else [])
                done = 0
                for rel in paths:
                    try:
                        fm.delete(rel, index, force)
                    except fm.FileManagerError as exc:
                        report(exc)
                        continue
                    done += 1
                    audit.record('object_delete', object_repr='media/' + fm.normalize(rel), message='File manager: deleted')
                if done:
                    messages.success(request, ('已删除 {} 项。' if zh else 'Deleted {} item(s).').format(done))
        except fm.FileManagerError as exc:
            report(exc)
        except OSError as exc:
            logger.exception('File manager action %s failed', action)
            messages.error(request, ('操作失败：{}' if zh else 'Operation failed: {}').format(exc.strerror or exc))
        return self._fm_redirect(request)

    def file_raw(self, request):
        """Serve any media file to staff: inline for raster images (thumbnails), else as a download."""
        if not self.has_view_or_change_permission(request):
            raise PermissionDenied
        try:
            rel = fm.normalize(request.GET.get('path', ''))
            path = fm.absolute(rel)
        except fm.FileManagerError:
            raise Http404
        if not rel or not os.path.isfile(path):
            raise Http404
        preview = fm.preview_type(rel)
        inline = request.GET.get('inline') == '1' and bool(preview)
        response = FileResponse(open(path, 'rb'), as_attachment=not inline, filename=os.path.basename(path))
        if inline and preview == 'text':
            # Text is always shown as plain text (never rendered as HTML/Markdown).
            response['Content-Type'] = 'text/plain; charset=utf-8'
        response['X-Content-Type-Options'] = 'nosniff'
        if inline and preview == 'pdf':
            # The browser's PDF viewer will not run inside a CSP sandbox; it is shown in
            # a same-origin frame of the preview dialog.
            response['X-Frame-Options'] = 'SAMEORIGIN'
        else:
            response['Content-Security-Policy'] = "default-src 'none'; img-src 'self'; media-src 'self'; sandbox"
        response['Cache-Control'] = 'private, max-age=60'
        return response

    class Media:
        css = {'all': (_static_v('css/admin/mediafile_admin.css'),)}
        js = (_static_v('js/admin/mediafile_admin.js'),)

# Register models with the custom admin site
admin_site.register(Profile, ProfileAdmin)
admin_site.register(Publication, PublicationAdmin)
admin_site.register(Research, ResearchAdmin)
admin_site.register(SystemConfig, SystemConfigAdmin)
admin_site.register(AIConfig, AIConfigAdmin)
admin_site.register(News, NewsAdmin)
admin_site.register(Section, SectionAdmin)
admin_site.register(MediaFile, MediaFileAdmin)


class GitHubRepositoryAdmin(BaseAdmin):
    """Public repositories synced from GitHub. Only "show on homepage" and the order are
    edited here; everything else is refreshed by Profile > Sync GitHub now."""

    list_display = ('repo_link', 'is_visible', 'order', 'language', 'stars', 'forks', 'pushed_display', 'flags')
    list_editable = ('is_visible', 'order')
    list_filter = ('is_visible', 'is_fork', 'is_archived', 'language')
    search_fields = ('name', 'full_name', 'description', 'language')
    ordering = ('-order', '-pushed_at')
    fields = ('full_name', 'description', 'html_url', 'homepage', 'language', 'stars', 'forks', 'topics',
              'is_fork', 'is_archived', 'default_branch', 'pushed_at', 'readme_name', 'readme_fetched_for',
              'synced_at', 'is_visible', 'order')
    readonly_fields = ('full_name', 'description', 'html_url', 'homepage', 'language', 'stars', 'forks', 'topics',
                       'is_fork', 'is_archived', 'default_branch', 'pushed_at', 'readme_name', 'readme_fetched_for',
                       'synced_at')

    def has_add_permission(self, request):
        return False

    def repo_link(self, obj):
        return format_html('<a href="{}" target="_blank" rel="noopener noreferrer">{}</a>', obj.html_url, obj.name)
    repo_link.short_description = _bilingual_label('Repository', '仓库')
    repo_link.admin_order_field = 'name'

    def pushed_display(self, obj):
        return timezone.localtime(obj.pushed_at).strftime('%Y-%m-%d') if obj.pushed_at else '-'
    pushed_display.short_description = _bilingual_label('Last push', '最近推送')
    pushed_display.admin_order_field = 'pushed_at'

    def flags(self, obj):
        zh = _is_zh_mode()
        tags = []
        if obj.is_fork:
            tags.append('Fork')
        if obj.is_archived:
            tags.append('已归档' if zh else 'Archived')
        return ', '.join(tags) or '-'
    flags.short_description = _bilingual_label('Type', '类型')

    def get_form(self, request, obj=None, **kwargs):
        form = super().get_form(request, obj, **kwargs)
        return _apply_zh_field_labels(form, {'is_visible': '在首页显示', 'order': '排序'})


admin_site.register(GitHubRepository, GitHubRepositoryAdmin)


class AuditLogAdmin(admin.ModelAdmin):
    """Read-only audit trail (superusers only): logins, admin changes, operations."""

    change_list_template = 'admin/myHomePage/auditlog/change_list.html'
    list_display = ('time_display', 'category_badge', 'action_display', 'status_badge', 'hits_display',
                    'user_display', 'ip_address', 'object_display', 'message_display')
    list_display_links = ('time_display',)
    list_filter = ('category', 'action', 'status', 'created_at')
    search_fields = ('username', 'ip_address', 'object_repr', 'message', 'path')
    date_hierarchy = 'created_at'
    list_per_page = 50
    ordering = ('-created_at',)
    actions = ['export_csv']
    readonly_fields = ('created_at', 'category', 'action', 'status', 'user', 'username', 'ip_address',
                       'user_agent', 'path', 'object_repr', 'message', 'hits', 'last_seen_at')
    fields = readonly_fields

    PRUNE_CACHE_KEY = 'audit-log-last-prune'

    def get_urls(self):
        custom = [
            path('export-all/', self.admin_site.admin_view(self.export_all_view), name='myHomePage_auditlog_export_all'),
        ]
        return custom + super().get_urls()

    def export_all_view(self, request):
        """Download every audit entry (ignores the current filters and page)."""
        if not self.has_view_permission(request):
            raise PermissionDenied
        return self._csv_response(request, AuditLog.objects.all(), 'all')

    # ---- permissions: superusers may read; nobody may add, edit or delete ----
    def has_module_permission(self, request):
        return request.user.is_active and request.user.is_superuser

    def has_view_permission(self, request, obj=None):
        return request.user.is_active and request.user.is_superuser

    def has_add_permission(self, request):
        return False

    def has_change_permission(self, request, obj=None):
        return False

    def has_delete_permission(self, request, obj=None):
        return False

    # ---- columns ----
    def time_display(self, obj):
        return timezone.localtime(obj.created_at).strftime('%Y-%m-%d %H:%M:%S')
    time_display.short_description = AuditLog._meta.get_field('created_at').verbose_name
    time_display.admin_order_field = 'created_at'

    def category_badge(self, obj):
        return format_html('<span class="audit-badge audit-cat-{}">{}</span>', obj.category, obj.get_category_display())
    category_badge.short_description = AuditLog._meta.get_field('category').verbose_name
    category_badge.admin_order_field = 'category'

    def action_display(self, obj):
        return obj.get_action_display()
    action_display.short_description = AuditLog._meta.get_field('action').verbose_name
    action_display.admin_order_field = 'action'

    def status_badge(self, obj):
        return format_html('<span class="audit-badge audit-status-{}">{}</span>', obj.status, obj.get_status_display())
    status_badge.short_description = AuditLog._meta.get_field('status').verbose_name
    status_badge.admin_order_field = 'status'

    def hits_display(self, obj):
        """Anomaly rows merge repeats: show the count and when it was last seen."""
        if obj.hits <= 1:
            return '-' if obj.category != AuditLog.CATEGORY_SECURITY else '1'
        last = timezone.localtime(obj.last_seen_at).strftime('%m-%d %H:%M') if obj.last_seen_at else ''
        return format_html('<span class="audit-hits" title="{}">×{}</span>', last, obj.hits)
    hits_display.short_description = AuditLog._meta.get_field('hits').verbose_name
    hits_display.admin_order_field = 'hits'

    def user_display(self, obj):
        return obj.username or (obj.user.get_username() if obj.user_id else '-')
    user_display.short_description = AuditLog._meta.get_field('username').verbose_name
    user_display.admin_order_field = 'username'

    def object_display(self, obj):
        return obj.object_repr or '-'
    object_display.short_description = AuditLog._meta.get_field('object_repr').verbose_name

    def message_display(self, obj):
        text = (obj.message or '').strip()
        if not text:
            return '-'
        short = text if len(text) <= 120 else text[:117] + '...'
        return format_html('<span class="audit-message" title="{}">{}</span>', text, short)
    message_display.short_description = AuditLog._meta.get_field('message').verbose_name

    # ---- export ----
    CSV_HEADER = ['time', 'category', 'action', 'status', 'hits', 'last_seen', 'username', 'ip_address',
                  'object', 'message', 'path', 'user_agent']

    @staticmethod
    def _csv_row(row):
        return [
            timezone.localtime(row.created_at).strftime('%Y-%m-%d %H:%M:%S'),
            row.category, row.action, row.status, row.hits,
            timezone.localtime(row.last_seen_at).strftime('%Y-%m-%d %H:%M:%S') if row.last_seen_at else '',
            row.username or '', row.ip_address or '',
            row.object_repr, row.message, row.path, row.user_agent,
        ]

    def _csv_response(self, request, queryset, label):
        """Stream the rows as UTF-8 CSV (with BOM so Excel shows Chinese correctly)."""
        import csv
        from django.http import StreamingHttpResponse

        class _Echo:
            def write(self, value):
                return value

        writer = csv.writer(_Echo())
        counter = {'n': 0}

        def rows():
            yield '\ufeff'  # BOM so Excel opens UTF-8 (Chinese) correctly
            yield writer.writerow(self.CSV_HEADER)
            for row in queryset.order_by('-created_at').iterator(chunk_size=2000):
                counter['n'] += 1
                yield writer.writerow(self._csv_row(row))
            # Runs while the response streams, i.e. after the request middleware finished:
            # pass the request / user explicitly.
            audit.record('audit_export', request=request, user=request.user,
                         message='Exported {} entries as CSV ({}).'.format(counter['n'], label))

        response = StreamingHttpResponse(rows(), content_type='text/csv; charset=utf-8')
        stamp = timezone.localtime().strftime('%Y%m%d-%H%M%S')
        response['Content-Disposition'] = 'attachment; filename="audit-log-{}-{}.csv"'.format(label, stamp)
        return response

    def export_csv(self, request, queryset):
        return self._csv_response(request, queryset, 'selected')
    export_csv.short_description = _bilingual_label('Export selected as CSV', '导出所选为 CSV')

    # ---- changelist: 24-hour summary and lazy retention cleanup ----
    def changelist_view(self, request, extra_context=None):
        from datetime import timedelta
        from django.core.cache import cache

        if not cache.get(self.PRUNE_CACHE_KEY):
            cache.set(self.PRUNE_CACHE_KEY, 1, 3600)
            audit.prune()

        since = timezone.now() - timedelta(hours=24)
        recent = AuditLog.objects.filter(created_at__gte=since)
        zh = _is_zh_mode()
        summary = [
            {'key': 'login-ok', 'label': '登录成功' if zh else 'Successful logins',
             'value': recent.filter(action='login_success').count()},
            {'key': 'login-failed', 'label': '登录失败' if zh else 'Failed logins',
             'value': recent.filter(action='login_failed').count()},
            {'key': 'locked', 'label': '锁定次数' if zh else 'Lockouts',
             'value': recent.filter(action='login_locked').count()},
            {'key': 'operations', 'label': '操作数' if zh else 'Operations',
             'value': recent.filter(category=AuditLog.CATEGORY_OPERATION).count()},
            {'key': 'anomalies', 'label': '异常事件' if zh else 'Anomalies',
             'value': recent.filter(category=AuditLog.CATEGORY_SECURITY).aggregate(n=Sum('hits'))['n'] or 0,
             'url': '?category__exact=' + AuditLog.CATEGORY_SECURITY},
        ]
        extra_context = extra_context or {}
        extra_context['audit_summary'] = summary
        extra_context['audit_summary_title'] = '近 24 小时' if zh else 'Last 24 hours'
        extra_context['audit_export_all_url'] = reverse('admin:myHomePage_auditlog_export_all')
        extra_context['audit_export_all_label'] = '导出全部日志' if zh else 'Export all logs'
        extra_context['audit_total'] = AuditLog.objects.count()
        extra_context['audit_retention_note'] = (
            '日志保留 {} 天（可在系统配置中修改）'.format(SystemConfig.get_audit_log_retention_days()) if zh
            else 'Entries are kept for {} days (configurable in System Configuration).'.format(
                SystemConfig.get_audit_log_retention_days())
        )
        return super().changelist_view(request, extra_context=extra_context)


admin_site.register(AuditLog, AuditLogAdmin)


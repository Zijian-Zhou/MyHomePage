from celery import shared_task
from datetime import datetime, timedelta
from django.contrib.sessions.models import Session
from django.utils import timezone
from .models import Profile, SystemConfig
from .services import sync_publications
from django.db import models

from . import audit

@shared_task
def sync_publications_task():
    """定期同步出版物的Celery任务"""
    # 获取同步间隔
    sync_interval = SystemConfig.get_sync_interval_seconds()
    
    # 获取需要同步的用户配置
    profiles = Profile.objects.filter(
        # 启用了自动同步
        models.Q(auto_sync_orcid=True) | models.Q(auto_sync_google_scholar=True)
    ).filter(
        # 从未同步或上次同步时间超过间隔
        models.Q(last_sync_time__isnull=True) |
        models.Q(last_sync_time__lt=timezone.now() - timedelta(seconds=sync_interval))
    )
    
    total_imported = 0
    for profile in profiles:
        try:
            imported = sync_publications(profile)
            total_imported += imported
            audit.record('sync', category='system', username='system', request=False, object_repr=str(profile),
                         message='Scheduled sync. Imported: {}.'.format(imported))
        except Exception as e:
            print(f"Error syncing publications for {profile}: {str(e)}")
            audit.record('sync', category='system', status='failure', username='system', request=False,
                         object_repr=str(profile), message='Scheduled sync failed: {}'.format(e))
            continue
    
    sync_github_profiles(sync_interval)
    return total_imported


def sync_github_profiles(sync_interval):
    """Scheduled GitHub sync (repositories + heatmap), on the same interval as publications."""
    from .github_service import GitHubError, sync_profile
    due = Profile.objects.filter(auto_sync_github=True).exclude(github_username='').filter(
        models.Q(github_synced_at__isnull=True) |
        models.Q(github_synced_at__lt=timezone.now() - timedelta(seconds=sync_interval))
    )
    for profile in due:
        try:
            result = sync_profile(profile)
            audit.record('sync', category='system', username='system', request=False, object_repr=str(profile),
                         message='Scheduled GitHub sync: {repositories} repositories, {contributions} contributions ({source}).'.format(**result))
        except Exception as e:
            # Remember the attempt so a failing account is retried after the interval, not every minute.
            Profile.objects.filter(pk=profile.pk).update(github_synced_at=timezone.now())
            audit.record('sync', category='system', status='failure', username='system', request=False,
                         object_repr=str(profile), message='Scheduled GitHub sync failed: {}'.format(e))


def get_sync_interval():
    """获取同步间隔时间（秒）"""
    return SystemConfig.get_sync_interval_seconds()


@shared_task
def clear_expired_sessions_task():
    deleted, _ = Session.objects.filter(expire_date__lt=timezone.now()).delete()
    # Hourly housekeeping also enforces the audit-log retention period.
    audit.prune()
    return deleted

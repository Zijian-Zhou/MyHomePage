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


@shared_task
def backup_operation_task(action, name='', note='', username=''):
    """Create or restore a backup in the worker (the web request only queues it).

    The lock was taken by the view (backup.start_operation); the outcome is stored with
    backup.finish_operation for the backup page and recorded in the audit log.
    """
    from django.contrib.auth import get_user_model
    from . import backup

    def actor():
        return get_user_model().objects.filter(username=username).first() or False

    result = {'action': action, 'name': name, 'user': username}
    try:
        if action == 'create':
            info = backup.create_backup(note=note)
            result.update(status='success', name=info['name'])
            audit.record('backup_create', request=False, user=actor(), username=username,
                         object_repr=info['name'], message=(note or '')[:500])
        elif action == 'restore':
            restored = backup.restore_backup(name)
            result.update(status='success', safety=restored['safety_backup']['name'])
            # Written after the restore, so it lands in the restored database.
            audit.record('backup_restore', request=False, user=actor(), username=username, object_repr=name,
                         message='Safety backup of the previous state: {}'.format(restored['safety_backup']['name']))
        else:
            raise ValueError('Unknown backup action: {}'.format(action))
    except backup.BackupError as exc:
        result.update(status='failure', code=exc.code, params={k: str(v) for k, v in exc.params.items()})
        audit.record('backup_restore' if action == 'restore' else 'backup_create', status='failure',
                     request=False, user=actor(), username=username, object_repr=name, message=exc.code)
    except Exception as exc:
        result.update(status='failure', error=str(exc)[:500])
        audit.record('backup_restore' if action == 'restore' else 'backup_create', status='failure',
                     request=False, user=actor(), username=username, object_repr=name, message=str(exc)[:500])
    finally:
        backup.finish_operation(result)
    return result

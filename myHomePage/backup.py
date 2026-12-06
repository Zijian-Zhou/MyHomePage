"""Full-site backups: create, inspect, import and restore.

A backup is a zip archive containing:

* ``manifest.json`` - format marker, app version, creation time, counts and the
  applied migrations of the source database;
* ``data.json``     - all database records (``dumpdata`` with natural foreign keys,
  without content types, permissions and sessions); API keys / tokens stay encrypted;
* ``history.jsonl`` - the audit log and the resource-monitor history, one JSON object
  per line (written and read in batches: these tables can hold tens of thousands of
  rows, far too many to push through the record-by-record fixture loader);
* ``media/...``     - every file under ``MEDIA_ROOT``.

Restoring first writes an automatic "pre-restore" backup of the current state,
swaps the media directory and then replaces the database inside one transaction.
If loading the data fails, the transaction is rolled back and the previous media
files are moved back, so the site is left unchanged.
"""
import io
from datetime import timedelta
import json
import os
import re
import shutil
import tempfile
import time
import zipfile
from datetime import datetime
from pathlib import Path, PurePosixPath

from django.conf import settings
from django.core.management import call_command
from django.db import connection, transaction
from django.db.migrations.recorder import MigrationRecorder
from django.utils import timezone

BACKUP_FORMAT = 'myhomepage-backup'
BACKUP_FORMAT_VERSION = 1
MANIFEST_NAME = 'manifest.json'
DATA_NAME = 'data.json'
MEDIA_PREFIX = 'media/'
HISTORY_NAME = 'history.jsonl'
HISTORY_MODELS = ['myHomePage.AuditLog', 'myHomePage.ResourceMetricLog']
BATCH = 2000
# Already-compressed media is stored as is: deflating it again only costs CPU.
STORED_EXTENSIONS = {'.jpg', '.jpeg', '.png', '.gif', '.webp', '.avif', '.ico', '.pdf', '.zip', '.gz', '.tgz',
                     '.7z', '.rar', '.mp3', '.mp4', '.m4a', '.webm', '.mov', '.ogg', '.docx', '.xlsx', '.pptx',
                     '.woff', '.woff2'}

# Content types and permissions are recreated by migrations (records reference them
# by natural key); sessions are transient.
# The audit log and the resource-monitor history ARE backed up, but a restore merges
# them with the current history instead of rolling it back (see restore_backup()).
DUMP_EXCLUDES = ['contenttypes', 'auth.permission', 'sessions']

BACKUP_NAME_RE = re.compile(r'^[A-Za-z0-9][A-Za-z0-9._-]{0,150}\.zip$')
KIND_MANUAL = 'manual'
KIND_PRE_RESTORE = 'pre-restore'
KIND_IMPORTED = 'imported'
_NAME_PREFIXES = {
    KIND_MANUAL: 'myhomepage-backup',
    KIND_PRE_RESTORE: 'myhomepage-pre-restore',
    KIND_IMPORTED: 'imported',
}


class BackupError(Exception):
    """A user-facing backup problem (invalid archive, incompatible version, ...)."""

    def __init__(self, code, **params):
        self.code = code
        self.params = params
        super().__init__(code)


def backup_root():
    root = Path(settings.BACKUP_ROOT)
    root.mkdir(parents=True, exist_ok=True)
    return root


def _media_root():
    return Path(settings.MEDIA_ROOT)


def _applied_migrations():
    applied = MigrationRecorder(connection).applied_migrations()
    result = {}
    for app_label, name in sorted(applied):
        result.setdefault(app_label, []).append(name)
    return result


def _unique_path(root, filename):
    stem, suffix = os.path.splitext(filename)
    candidate = root / filename
    counter = 1
    while candidate.exists():
        candidate = root / '{}-{}{}'.format(stem, counter, suffix)
        counter += 1
    return candidate


def _timestamp():
    return timezone.localtime().strftime('%Y%m%d-%H%M%S')


def _iter_media_files():
    media_root = _media_root()
    if not media_root.is_dir():
        return
    for dirpath, dirnames, filenames in os.walk(media_root, followlinks=False):
        dirnames.sort()
        for filename in sorted(filenames):
            path = Path(dirpath) / filename
            if path.is_symlink() or not path.is_file():
                continue
            yield path, path.relative_to(media_root).as_posix()


def _encrypt_secrets(records):
    """dumpdata exports decrypted values: put API keys / tokens back in their encrypted
    form so backups never contain them in plain text (loaddata decrypts them again)."""
    from django.apps import apps
    from .crypto_fields import encrypt, encrypted_field_names
    secret_fields = {}
    for model in apps.get_models():
        names = encrypted_field_names(model)
        if names:
            secret_fields[model._meta.label.lower()] = names  # label_lower keeps the app's case
    for record in records:
        names = secret_fields.get(str(record.get('model', '')).lower())
        if not names:
            continue
        fields = record.get('fields', {})
        for name in names:
            if fields.get(name):
                fields[name] = encrypt(fields[name])
    return records


def _secret_model_labels():
    from django.apps import apps
    from .crypto_fields import encrypted_field_names
    return [m._meta.label for m in apps.get_models() if encrypted_field_names(m)]


def _write_data(archive, main_path, extra_records):
    """Stream the dumpdata file into data.json and append the (encrypted) extra records."""
    size = main_path.stat().st_size
    with open(main_path, 'rb') as src:
        head = src.read(4096).lstrip()
        empty = head.startswith(b'[') and head[1:].lstrip().startswith(b']')
        tail_start = max(0, size - 4096)
        src.seek(tail_start)
        end = tail_start + src.read().rfind(b']')
        src.seek(0)
        with archive.open(DATA_NAME, 'w', force_zip64=True) as dst:
            remaining = end
            while remaining > 0:
                chunk = src.read(min(1024 * 1024, remaining))
                if not chunk:
                    break
                dst.write(chunk)
                remaining -= len(chunk)
            if extra_records:
                if not empty:
                    dst.write(b',')
                dst.write(','.join(json.dumps(r, ensure_ascii=False) for r in extra_records).encode('utf-8'))
            dst.write(b']')


def _json_default(value):
    if isinstance(value, datetime):
        return value.isoformat()
    raise TypeError(type(value).__name__)


def _write_history(archive):
    """Audit log + resource-monitor history as JSON lines, read in batches."""
    from .models import AuditLog, ResourceMetricLog
    audit_fields = [f.name for f in AuditLog._meta.concrete_fields if f.name not in ('id', 'user')]
    metric_fields = [f.name for f in ResourceMetricLog._meta.concrete_fields if f.name != 'id']
    counts = {'audit': 0, 'metrics': 0}
    with archive.open(HISTORY_NAME, 'w', force_zip64=True) as dst:
        for row in AuditLog.objects.order_by('pk').values(*audit_fields, 'user__username').iterator(chunk_size=BATCH):
            row['user'] = row.pop('user__username') or ''
            dst.write((json.dumps({'m': 'audit', 'f': row}, ensure_ascii=False, default=_json_default) + '\n').encode('utf-8'))
            counts['audit'] += 1
        for row in ResourceMetricLog.objects.order_by('pk').values(*metric_fields).iterator(chunk_size=BATCH):
            dst.write((json.dumps({'m': 'metric', 'f': row}, default=_json_default) + '\n').encode('utf-8'))
            counts['metrics'] += 1
    return counts


def _exported_record_count(excluded_labels):
    from django.apps import apps
    excluded = {label.lower() for label in excluded_labels}
    total = 0
    for model in apps.get_models():
        label = model._meta.label.lower()
        if label in excluded or model._meta.app_label.lower() in excluded or not model._meta.managed:
            continue
        if model._meta.proxy:
            continue
        total += model._base_manager.count()
    return total


def create_backup(kind=KIND_MANUAL, note=''):
    """Write a new backup archive and return its summary (see ``describe_backup``).

    Memory stays flat: dumpdata streams to a temporary file, history tables are
    written in batches and media files are copied file by file.
    """
    root = backup_root()
    target = _unique_path(root, '{}-{}.zip'.format(_NAME_PREFIXES.get(kind, 'myhomepage-backup'), _timestamp()))
    partial = target.with_name(target.name + '.part')
    secret_labels = _secret_model_labels()
    excluded = DUMP_EXCLUDES + HISTORY_MODELS + secret_labels

    media_count = 0
    media_bytes = 0
    try:
        with tempfile.TemporaryDirectory(prefix='.backup-', dir=str(root)) as work:
            main_path = Path(work) / 'main.json'
            call_command('dumpdata', use_natural_foreign_keys=True, exclude=excluded,
                         output=str(main_path), verbosity=0)
            secret_records = []
            if secret_labels:
                buffer = io.StringIO()  # a few rows only (profiles, AI providers)
                call_command('dumpdata', *secret_labels, use_natural_foreign_keys=True, stdout=buffer, verbosity=0)
                secret_records = _encrypt_secrets(json.loads(buffer.getvalue() or '[]'))

            with zipfile.ZipFile(partial, 'w', compression=zipfile.ZIP_DEFLATED, allowZip64=True) as archive:
                _write_data(archive, main_path, secret_records)
                history = _write_history(archive)
                for file_path, rel in _iter_media_files():
                    stored = file_path.suffix.lower() in STORED_EXTENSIONS
                    archive.write(file_path, MEDIA_PREFIX + rel,
                                  compress_type=zipfile.ZIP_STORED if stored else zipfile.ZIP_DEFLATED)
                    media_count += 1
                    media_bytes += file_path.stat().st_size
                record_count = _exported_record_count(DUMP_EXCLUDES + HISTORY_MODELS) + history['audit'] + history['metrics']
                manifest = {
                    'format': BACKUP_FORMAT,
                    'format_version': BACKUP_FORMAT_VERSION,
                    'app_version': settings.APP_VERSION,
                    'created_at': timezone.now().isoformat(),
                    'kind': kind,
                    'note': (note or '').strip()[:500],
                    'database': {'vendor': connection.vendor, 'record_count': record_count},
                    'history': history,
                    'media': {'file_count': media_count, 'total_bytes': media_bytes},
                    'migrations': _applied_migrations(),
                }
                archive.writestr(MANIFEST_NAME, json.dumps(manifest, ensure_ascii=False, indent=2).encode('utf-8'))
        os.replace(partial, target)
    finally:
        if partial.exists():
            partial.unlink()
    return describe_backup(target)


def _check_member_name(name):
    """Reject absolute paths, drive letters, backslashes and parent-directory segments."""
    if not name or name.startswith('/') or '\\' in name or ':' in name or '\x00' in name:
        raise BackupError('unsafe_path', name=name)
    parts = PurePosixPath(name).parts
    if any(part in ('..', '') for part in parts):
        raise BackupError('unsafe_path', name=name)
    if name not in (MANIFEST_NAME, DATA_NAME, HISTORY_NAME) and not name.startswith(MEDIA_PREFIX):
        raise BackupError('unexpected_member', name=name)


def _read_manifest(archive):
    try:
        manifest = json.loads(archive.read(MANIFEST_NAME).decode('utf-8'))
    except KeyError:
        raise BackupError('missing_manifest')
    except (ValueError, UnicodeDecodeError):
        raise BackupError('invalid_manifest')
    if not isinstance(manifest, dict) or manifest.get('format') != BACKUP_FORMAT:
        raise BackupError('invalid_manifest')
    try:
        format_version = int(manifest.get('format_version', 0))
    except (TypeError, ValueError):
        raise BackupError('invalid_manifest')
    if format_version < 1 or format_version > BACKUP_FORMAT_VERSION:
        raise BackupError('unsupported_format', version=manifest.get('format_version'))
    return manifest


def inspect_backup(path, deep=False):
    """Validate an archive and return its manifest.

    ``deep`` also checks every member name and the zip CRCs (used for imports and
    before restoring); the listing only reads the manifest.
    """
    try:
        with zipfile.ZipFile(path) as archive:
            manifest = _read_manifest(archive)
            if deep:
                names = archive.namelist()
                if DATA_NAME not in names:
                    raise BackupError('missing_data')
                for name in names:
                    _check_member_name(name)
                if archive.testzip() is not None:
                    raise BackupError('corrupt_archive')
            return manifest
    except zipfile.BadZipFile:
        raise BackupError('not_a_zip')


def _kind_from_name(name):
    if name.startswith(_NAME_PREFIXES[KIND_IMPORTED] + '-'):
        return KIND_IMPORTED
    if name.startswith(_NAME_PREFIXES[KIND_PRE_RESTORE] + '-'):
        return KIND_PRE_RESTORE
    return KIND_MANUAL


def describe_backup(path):
    path = Path(path)
    stat = path.stat()
    info = {
        'name': path.name,
        'size': stat.st_size,
        'modified': datetime.fromtimestamp(stat.st_mtime, tz=timezone.get_current_timezone()),
        'kind': _kind_from_name(path.name),
        'manifest': None,
        'error': None,
    }
    try:
        info['manifest'] = inspect_backup(path)
    except BackupError as exc:
        info['error'] = exc
    return info


def list_backups():
    root = backup_root()
    paths = [p for p in root.iterdir() if p.is_file() and p.suffix.lower() == '.zip']
    paths.sort(key=lambda p: p.stat().st_mtime, reverse=True)
    return [describe_backup(p) for p in paths]


def resolve_backup(name):
    """Map a user-supplied archive name to a path inside BACKUP_ROOT (or raise)."""
    if not name or not BACKUP_NAME_RE.match(name):
        raise BackupError('not_found')
    root = backup_root().resolve()
    path = (root / name).resolve()
    if path.parent != root or not path.is_file():
        raise BackupError('not_found')
    return path


def delete_backup(name):
    resolve_backup(name).unlink()


def _sanitize_upload_name(filename):
    stem = os.path.splitext(os.path.basename(filename or ''))[0]
    stem = re.sub(r'[^A-Za-z0-9._-]+', '-', stem).strip('.-_')[:80]
    return stem or 'backup'


def import_backup(uploaded_file):
    """Validate an uploaded archive and store it in BACKUP_ROOT."""
    root = backup_root()
    fd, temp_name = tempfile.mkstemp(prefix='.upload-', suffix='.part', dir=root)
    temp_path = Path(temp_name)
    try:
        with os.fdopen(fd, 'wb') as handle:
            for chunk in uploaded_file.chunks():
                handle.write(chunk)
        inspect_backup(temp_path, deep=True)
        target = _unique_path(root, '{}-{}-{}.zip'.format(
            _NAME_PREFIXES[KIND_IMPORTED], _timestamp(), _sanitize_upload_name(uploaded_file.name)))
        os.replace(temp_path, target)
    finally:
        if temp_path.exists():
            temp_path.unlink()
    return describe_backup(target)


def _check_compatibility(manifest):
    """Refuse archives whose schema is newer than this installation."""
    current = _applied_migrations()
    unknown = []
    for app_label, names in (manifest.get('migrations') or {}).items():
        known = set(current.get(app_label, []))
        unknown.extend('{}.{}'.format(app_label, n) for n in names if n not in known)
    if unknown:
        raise BackupError('newer_schema', migrations=', '.join(unknown[:5]) + (' ...' if len(unknown) > 5 else ''),
                          version=manifest.get('app_version', '?'))


def _extract_media(archive, destination):
    destination.mkdir(parents=True, exist_ok=True)
    root = destination.resolve()
    for info in archive.infolist():
        if not info.filename.startswith(MEDIA_PREFIX) or info.is_dir():
            continue
        rel = info.filename[len(MEDIA_PREFIX):]
        if not rel:
            continue
        target = (destination / rel).resolve()
        if root not in target.parents:
            raise BackupError('unsafe_path', name=info.filename)
        target.parent.mkdir(parents=True, exist_ok=True)
        with archive.open(info) as src, open(target, 'wb') as dst:
            shutil.copyfileobj(src, dst)


def _move_children(source, destination):
    for child in list(source.iterdir()):
        shutil.move(str(child), str(destination / child.name))


def _clear_children(directory):
    for child in list(directory.iterdir()):
        if child.is_dir() and not child.is_symlink():
            shutil.rmtree(child)
        else:
            child.unlink()


AUDIT_IDENTITY = ('created_at', 'category', 'action', 'username', 'ip_address', 'path',
                  'object_repr', 'message')


def _ms(value):
    """Datetimes are compared at millisecond precision (older fixtures stored only ms)."""
    if value is None or not hasattr(value, 'microsecond'):
        return value
    return value.replace(microsecond=value.microsecond // 1000 * 1000)


def _audit_key(row):
    return tuple(_ms(row.get(f)) if f == 'created_at' else row.get(f) for f in AUDIT_IDENTITY)


def _snapshot_history():
    """Current audit log (with usernames) and resource-monitor samples, before a restore."""
    from .models import AuditLog, ResourceMetricLog
    audit_fields = [f.name for f in AuditLog._meta.concrete_fields if f.name not in ('id', 'user')]
    audit = []
    for row in AuditLog.objects.values(*audit_fields, 'user__username').iterator(chunk_size=BATCH):
        row['user'] = row.pop('user__username') or ''
        audit.append(row)
    metric_fields = [f.name for f in ResourceMetricLog._meta.concrete_fields if f.name != 'id']
    metrics = list(ResourceMetricLog.objects.values(*metric_fields).iterator(chunk_size=BATCH))
    return {'audit': audit, 'metrics': metrics}


def _read_history(archive):
    """Rows of history.jsonl (absent in older backups)."""
    from django.utils.dateparse import parse_datetime
    from .models import AuditLog, ResourceMetricLog
    datetime_fields = {
        'audit': {f.name for f in AuditLog._meta.concrete_fields if f.get_internal_type() == 'DateTimeField'},
        'metric': {f.name for f in ResourceMetricLog._meta.concrete_fields if f.get_internal_type() == 'DateTimeField'},
    }
    result = {'audit': [], 'metrics': []}
    if HISTORY_NAME not in archive.namelist():
        return result
    with archive.open(HISTORY_NAME) as src:
        for line in src:
            line = line.strip()
            if not line:
                continue
            item = json.loads(line.decode('utf-8'))
            kind, fields = item.get('m'), item.get('f') or {}
            if kind not in datetime_fields:
                continue
            for name in datetime_fields[kind]:
                if fields.get(name):
                    fields[name] = parse_datetime(fields[name])
            result['audit' if kind == 'audit' else 'metrics'].append(fields)
    return result


def _merge_history(*sources):
    """Union of the given history snapshots with what the restored database holds.

    Rows already present (e.g. from an older backup whose data.json carried them) are
    not duplicated; anomaly rows found twice keep the larger hit count and the later
    "last seen". Everything is inserted in batches and keeps its original timestamps.
    """
    from django.contrib.auth.models import User
    from .models import AuditLog, ResourceMetricLog

    users = dict(User.objects.values_list('username', 'pk'))
    audit_fields = {f.name for f in AuditLog._meta.concrete_fields if f.name not in ('id', 'user')}

    # Multiset union: distinct events can share every identity field (same millisecond),
    # so rows are counted, not collapsed. For each key keep as many rows as the source
    # that has the most of them; the database already holds `existing` of those.
    existing = {}
    for row in AuditLog.objects.values('pk', 'hits', 'last_seen_at', *AUDIT_IDENTITY):
        existing.setdefault(_audit_key(row), []).append(row)
    wanted = {}       # key -> rows of the source with the most rows for that key
    best = {}         # key -> (max hits, latest last_seen) across all sources
    for source in sources:
        grouped = {}
        for row in source.get('audit') or []:
            grouped.setdefault(_audit_key(row), []).append(row)
        for key, rows in grouped.items():
            if len(rows) > len(wanted.get(key, [])):
                wanted[key] = rows
            hits, seen = best.get(key, (1, None))
            for row in rows:
                hits = max(hits, row.get('hits') or 1)
                if row.get('last_seen_at') and (seen is None or row['last_seen_at'] > seen):
                    seen = row['last_seen_at']
            best[key] = (hits, seen)

    new_rows = []
    for key, rows in wanted.items():
        present = existing.get(key, [])
        hits, seen = best[key]
        if len(present) == 1 and len(rows) == 1:
            # The same (anomaly) row on both sides: keep the larger count / later sighting.
            row = present[0]
            if (row['hits'] or 1) < hits or (seen and (row['last_seen_at'] is None or row['last_seen_at'] < seen)):
                AuditLog.objects.filter(pk=row['pk']).update(
                    hits=max(row['hits'] or 1, hits),
                    last_seen_at=max([v for v in (row['last_seen_at'], seen) if v], default=None))
            continue
        for row in rows[len(present):]:
            values = {k: v for k, v in row.items() if k in audit_fields}
            if len(rows) == 1:
                values['hits'], values['last_seen_at'] = hits, seen
            values['user_id'] = users.get(row.get('user') or '')
            new_rows.append(AuditLog(**values))
    originals = [obj.created_at for obj in new_rows]
    for start_index in range(0, len(new_rows), BATCH):
        batch = new_rows[start_index:start_index + BATCH]
        created = AuditLog.objects.bulk_create(batch)
        # created_at is auto_now_add: the insert stamped "now"; put the original times back.
        for obj, original in zip(created, originals[start_index:start_index + BATCH]):
            obj.created_at = original
        if created and all(obj.pk for obj in created):
            AuditLog.objects.bulk_update(created, ['created_at'], batch_size=500)
        else:  # database without RETURNING support: match the freshly inserted rows
            for obj in created:
                AuditLog.objects.filter(**{f: getattr(obj, f) for f in AUDIT_IDENTITY if f != 'created_at'}) \
                    .filter(created_at__gte=timezone.now() - timedelta(minutes=10)).update(created_at=obj.created_at)

    metric_fields = {f.name for f in ResourceMetricLog._meta.concrete_fields if f.name != 'id'}
    seen_times = {_ms(v) for v in ResourceMetricLog.objects.values_list('created_at', flat=True)}
    batch = []
    for source in sources:
        for row in source.get('metrics') or []:
            moment = _ms(row.get('created_at'))
            if moment in seen_times:
                continue
            seen_times.add(moment)
            batch.append(ResourceMetricLog(**{k: v for k, v in row.items() if k in metric_fields}))
            if len(batch) >= BATCH:
                ResourceMetricLog.objects.bulk_create(batch)
                batch = []
    if batch:
        ResourceMetricLog.objects.bulk_create(batch)


def restore_backup(name):
    """Replace the database and media with the archive's contents.

    Returns ``{'restored': <summary>, 'safety_backup': <summary>}``.
    """
    path = resolve_backup(name)
    manifest = inspect_backup(path, deep=True)
    _check_compatibility(manifest)

    with zipfile.ZipFile(path) as archive:
        needed = sum(i.file_size for i in archive.infolist())
    if shutil.disk_usage(str(backup_root())).free < needed * 2:
        raise BackupError('disk_full')

    safety = create_backup(kind=KIND_PRE_RESTORE, note='Automatic backup before restoring {}'.format(path.name))

    media_root = _media_root()
    media_root.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(prefix='.restore-', dir=str(backup_root())) as work:
        work = Path(work)
        new_media = work / 'media_new'
        old_media = work / 'media_old'
        old_media.mkdir()
        with zipfile.ZipFile(path) as archive:
            archive.extract(DATA_NAME, str(work))
            _extract_media(archive, new_media)
            backup_history = _read_history(archive)

        # 1) swap media (reversible), 2) replace the database atomically.
        _move_children(media_root, old_media)
        try:
            _move_children(new_media, media_root)
            with transaction.atomic():
                current_history = _snapshot_history()
                call_command('flush', interactive=False, verbosity=0)
                call_command('loaddata', str(work / DATA_NAME), ignore=True, verbosity=0)
                _merge_history(backup_history, current_history)
        except Exception:
            _clear_children(media_root)
            _move_children(old_media, media_root)
            raise

    return {'restored': describe_backup(path), 'safety_backup': safety}


# ---------------------------------------------------------------- background operations
# Creating and restoring backups run in the Celery worker (tasks.backup_operation_task),
# never inside a web request. One operation at a time: a lock file in BACKUP_ROOT, shared
# by the web and worker containers. The outcome is kept for the backup page to show.
LOCK_NAME = '.operation.lock'
STATUS_NAME = '.operation-result.json'
STALE_LOCK_SECONDS = 3 * 3600


def _lock_path():
    return backup_root() / LOCK_NAME


def current_operation():
    """The running operation ({action, name, user, started_at}) or None."""
    path = _lock_path()
    try:
        info = json.loads(path.read_text(encoding='utf-8'))
    except FileNotFoundError:
        return None
    except (ValueError, OSError):
        info = {}
    started = info.get('started_ts') or path.stat().st_mtime
    if time.time() - float(started) > STALE_LOCK_SECONDS:
        path.unlink(missing_ok=True)  # the worker died mid-way; allow a new operation
        return None
    return info


def start_operation(action, name='', user=''):
    """Take the lock or raise BackupError('busy')."""
    current_operation()  # clears a stale lock
    info = {'action': action, 'name': name, 'user': user,
            'started_at': timezone.now().isoformat(), 'started_ts': time.time()}
    try:
        fd = os.open(str(_lock_path()), os.O_CREAT | os.O_EXCL | os.O_WRONLY)
    except FileExistsError:
        raise BackupError('busy')
    with os.fdopen(fd, 'w', encoding='utf-8') as handle:
        json.dump(info, handle)
    return info


def finish_operation(result):
    """Store the outcome and release the lock."""
    result = dict(result, finished_at=timezone.now().isoformat())
    status_path = backup_root() / STATUS_NAME
    temp = status_path.with_name(status_path.name + '.tmp')
    temp.write_text(json.dumps(result, ensure_ascii=False), encoding='utf-8')
    os.replace(temp, status_path)
    _lock_path().unlink(missing_ok=True)


def last_result():
    try:
        return json.loads((backup_root() / STATUS_NAME).read_text(encoding='utf-8'))
    except (FileNotFoundError, ValueError, OSError):
        return None

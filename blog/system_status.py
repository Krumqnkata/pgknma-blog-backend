"""„Състояние на системата“ on the admin start page.

Every check is quick and local: the page never calls the AI or another
service, it shows when they last worked.
"""

import logging
import os
import platform
import shutil
import threading
import time
import uuid
from datetime import timedelta
from pathlib import Path

import django
from django.conf import settings
from django.core.cache import cache
from django.db import connection
from django.db.models import Count, Q
from django.template.defaultfilters import filesizeformat
from django.utils import timezone

from .models import AIProvider, PersonalDataCleanupRun, PostVideo, PushDelivery, SiteSettings

logger = logging.getLogger(__name__)

PROCESS_STARTED_AT = timezone.now()  # imported from apps.py, when the server starts
OK, WARN, INFO = 'ok', 'warn', 'info'


def row(label, text, tone=OK):
    # „преди 5 мин.“ at the end of a sentence already has its full stop.
    return {'label': label, 'text': text.replace('..', '.'), 'tone': tone}


def ago(moment, now):
    minutes = int((now - moment).total_seconds() // 60)
    if minutes < 1:
        return 'току-що'
    if minutes < 60:
        return f'преди {minutes} мин.'
    if minutes < 48 * 60:
        return f'преди {minutes // 60} ч.'
    return timezone.localtime(moment).strftime('%d.%m.%Y %H:%M')


def _count(number, one, many):
    return f'{number} {one if number == 1 else many}'


# --- Site and server -------------------------------------------------------------

def site(site_settings, now):
    if site_settings.maintenance_mode:
        return row('Сайт', 'Режим на поддръжка: посетителите не виждат сайта.', WARN)
    return row('Сайт', 'Работи нормално.')


def web_server(site_settings, now):
    minutes = int((now - PROCESS_STARTED_AT).total_seconds() // 60)
    if minutes < 1:
        return row('Уеб сървър', 'Пуснат току-що.')
    if minutes < 60:
        uptime = f'{minutes} мин.'
    elif minutes < 48 * 60:
        uptime = f'{minutes // 60} ч.'
    else:
        uptime = f'{minutes // (24 * 60)} дни'
    workers = sum(1 for thread in threading.enumerate() if thread.name.startswith('waitress'))
    text = f'Работи без прекъсване от {uptime}'
    return row('Уеб сървър', f'{text}, с {_count(workers, "нишка", "нишки")}.' if workers else f'{text}.')


def database(site_settings, now):
    started = time.perf_counter()
    with connection.cursor() as cursor:
        cursor.execute('SELECT 1')
        cursor.fetchone()
    milliseconds = (time.perf_counter() - started) * 1000
    names = {'mysql': 'MySQL', 'sqlite': 'SQLite', 'postgresql': 'PostgreSQL'}
    text = names.get(connection.vendor, connection.vendor)
    slow = milliseconds > 200
    return row('База данни', f'{text} отговаря за {max(1, round(milliseconds))} ms.' + (' Бавно е.' if slow else ''), WARN if slow else OK)


def cache_store(site_settings, now):
    key, value = 'blog:system-status', uuid.uuid4().hex
    cache.set(key, value, 30)
    if cache.get(key) != value:
        return row('Кеш', 'Не пази данни. Сайтът работи, но по-бавно и без част от ограниченията.', WARN)
    return row('Кеш', 'Работи.')


def disk(site_settings, now):
    usage = shutil.disk_usage(settings.BASE_DIR)
    low = usage.free < 5 * 1024 ** 3 or usage.free < usage.total * 0.05
    text = f'Свободни {filesizeformat(usage.free)} от {filesizeformat(usage.total)}.'
    return row('Диск', text + (' Почти няма място!' if low else ''), WARN if low else OK)


def memory_and_load(site_settings, now):
    """Only on Linux, where the site runs."""
    try:
        lines = Path('/proc/meminfo').read_text(encoding='ascii').splitlines()
        load = os.getloadavg()[1]  # the average of the last 5 minutes
    except (OSError, AttributeError):
        return None
    values = {name: int(rest.split()[0]) * 1024 for name, _, rest in (line.partition(':') for line in lines)}
    total, free = values['MemTotal'], values['MemAvailable']
    cores = os.cpu_count() or 1
    busy, low = load > cores * 1.5, free < total * 0.1
    text = f'Свободна памет {filesizeformat(free)} от {filesizeformat(total)}. Процесорът е зает на {round(load / cores * 100)}%.'
    if busy or low:
        text += ' Сървърът е претоварен.'
    return row('Памет и процесор', text, WARN if busy or low else OK)


def versions(site_settings, now):
    return row('Версии', f'Django {django.get_version()}, Python {platform.python_version()}.', INFO)


# --- Automatic work --------------------------------------------------------------

def _timer(label, last_run, now, allowed=timedelta(minutes=30)):
    if last_run is None:
        return row(label, 'Още не е пускан (или е от преди обновлението).', WARN)
    late = now - last_run > allowed
    text = f'Последно пускане: {ago(last_run, now)}'
    if late:
        text += ' Таймерът на сървъра може да е спрял.'
    return row(label, text, WARN if late else OK)


def ai_timer(site_settings, now):
    return _timer('Таймер за ИИ задачи (на 5 мин.)', site_settings.ai_tasks_last_run_at, now)


def notifications_timer(site_settings, now):
    return _timer('Таймер за известия', site_settings.notifications_last_run_at, now)


def cleanup_timer(site_settings, now):
    label = 'Таймер за изтриване на стари лични данни (всяка нощ)'
    last = PersonalDataCleanupRun.objects.filter(dry_run=False).order_by('-started_at').first()
    if last is not None and last.status == PersonalDataCleanupRun.STATUS_FAILED:
        return row(label, f'Последното пускане {ago(last.started_at, now)} завърши с грешка. Вижте „История на почистването“.', WARN)
    return _timer(label, last.started_at if last else None, now, timedelta(hours=27))


def video_queue(site_settings, now):
    counts = PostVideo.objects.aggregate(
        waiting=Count('pk', filter=Q(status=PostVideo.Status.QUEUED)),
        working=Count('pk', filter=Q(status=PostVideo.Status.PROCESSING)),
        failed=Count('pk', filter=Q(status=PostVideo.Status.FAILED)),
        stuck=Count('pk', filter=Q(status=PostVideo.Status.QUEUED, created_at__lt=now - timedelta(minutes=30))),
    )
    parts = []
    if counts['working']:
        parts.append(f'обработва се {counts["working"]}')
    if counts['waiting']:
        parts.append(f'чакат {counts["waiting"]}')
    if counts['failed']:
        parts.append(f'неуспешни {counts["failed"]} (вижте „Видеа към публикации“)')
    if not parts:
        return row('Обработка на видеа', 'Няма чакащи.')
    text = ', '.join(parts)
    return row('Обработка на видеа', f'{text[0].upper()}{text[1:]}.', WARN if counts['failed'] or counts['stuck'] else OK)


# --- AI --------------------------------------------------------------------------

def ai(site_settings, now):
    from .ai import config

    if not site_settings.enable_ai:
        return row('ИИ', 'Изключен от общото копче в настройките.', INFO)
    tasks = (
        ('публичното съдържание', config.public_model(site_settings), False),
        ('модерацията', config.student_text_model(site_settings), True),
        ('асистента', config.assistant_model(site_settings), True),
    )
    broken = [name for name, model, students in tasks if not config.model_ready(model, student_text=students)]
    if broken:
        return row('ИИ', f'Включен, но няма работещ модел за {" и ".join(broken)}. Вижте „Настройки на сайта“.', WARN)
    return row('ИИ', f'Включен. Асистентът ползва {tasks[2][1]}.')


def ai_providers(site_settings, now):
    if not site_settings.enable_ai:
        return None
    rows = []
    for provider in AIProvider.objects.filter(is_active=True):
        good, bad = provider.last_success_at, provider.last_error_at
        text = f'Последен отговор: {ago(good, now)}.' if good else 'Още не е отговарял.'
        failing = bool(bad and (good is None or bad > good))
        if failing:
            text += f' Последна грешка {ago(bad, now)}: {provider.last_error}'
        rows.append(row(provider.name, text, WARN if failing else OK if good else INFO))
    return rows


def assistant_today(site_settings, now):
    from .ai import config
    from .ai.views import answers_today

    if not config.assistant_ai_enabled(site_settings):
        return None
    used, limit = answers_today(), site_settings.ai_assistant_daily_limit
    full = used >= limit
    text = f'Отговори от ИИ днес: {min(used, limit)} от {limit}.'
    return row('ИИ асистент', text + (' До утре отговаря само с готовите отговори.' if full else ''), WARN if full else OK)


# --- Messages to people ----------------------------------------------------------

def email(site_settings, now):
    if not settings.RESEND_API_KEY:
        return row('Имейли', 'Липсва ключът за Resend: писмата за потвърждение не се изпращат.', WARN)
    return row('Имейли', 'Ключът за Resend е настроен.')


def push(site_settings, now):
    if not settings.WEB_PUSH_ENABLED:
        return row('Push известия', 'Изключени на сървъра.', INFO)
    day = PushDelivery.objects.filter(last_attempt_at__gte=now - timedelta(days=1)).aggregate(
        sent=Count('pk', filter=Q(status=PushDelivery.Status.SENT)),
        failed=Count('pk', filter=Q(status=PushDelivery.Status.FAILED)),
    )
    bad = day['failed'] > day['sent']
    return row('Push известия', f'За последните 24 часа: изпратени {day["sent"]}, неуспешни {day["failed"]}.', WARN if bad else OK)


def registrations(site_settings, now):
    if site_settings.enable_user_registration:
        return row('Регистрации', 'Отворени.')
    return row('Регистрации', 'Спрени: нови потребители не могат да се регистрират.', INFO)


GROUPS = (
    ('Сайт и сървър', (site, web_server, database, cache_store, disk, memory_and_load, versions)),
    ('Автоматични задачи', (ai_timer, notifications_timer, cleanup_timer, video_queue)),
    ('Изкуствен интелект', (ai, ai_providers, assistant_today)),
    ('Хора и съобщения', (registrations, email, push)),
)


def collect():
    """[{'title', 'rows'}] for the start page. A broken check becomes a warning, not an error page."""
    site_settings = SiteSettings.objects.get_or_create(pk=1)[0]
    now = timezone.now()
    groups = []
    for title, checks in GROUPS:
        rows = []
        for check in checks:
            try:
                result = check(site_settings, now)
            except Exception:
                logger.exception('System status check failed: %s', check.__name__)
                result = row(check.__name__, 'Проверката не успя. Подробности има в дневника на сървъра.', WARN)
            rows += result if isinstance(result, list) else [result] if result else []
        groups.append({'title': title, 'rows': rows})
    return groups


def headline(groups):
    problems = [item['label'] for group in groups for item in group['rows'] if item['tone'] == WARN]
    if not problems:
        return row('', 'Всичко работи.')
    return row('', f'Нужно е внимание: {", ".join(problems)}.', WARN)

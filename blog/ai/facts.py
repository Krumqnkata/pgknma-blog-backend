"""Facts from the database that go to the assistant with every question.

The ready answers of the rules are facts too. The model gets them together
with what the search found and writes the answer itself.
"""

from datetime import timedelta

from django.db.models import Q
from django.utils import timezone

from blog.models import ScheduleEntry
from blog.public_content import public_events_queryset, public_posts_queryset

from .intents import DAY_FIELDS, gamification_rules_text, lesson_subject, match_all_builtin, schedule_class
from .text import WEEKDAY_NAMES, is_personal

UPCOMING_EVENTS = 8
LATEST_POSTS = 5
# Ready answers that repeat the calendar above, with less detail.
_IN_THE_CALENDAR = {'holidays', 'events_upcoming'}
MAX_HOLIDAYS = 30


_PROGRESS_STEMS = ('точк', 'нив', 'миси', 'значк')
_ABOUT_ME = {'искам', 'мога', 'трябва', 'стигна', 'стигам', 'вдигна', 'спечеля', 'взема'}


def about_own_progress(ctx):
    """„Колко точки имам“, but also „как да стигна следващото ниво“."""
    return is_personal(ctx.question) or bool(ctx.has(*_PROGRESS_STEMS) and _ABOUT_ME & set(ctx.words))


def day_text(day):
    return f'{WEEKDAY_NAMES[day.weekday()]}, {day:%d.%m.%Y}'


def _back_at_school(last, holidays):
    """The first weekday after a holiday that is not in another holiday."""
    day = last + timedelta(days=1)
    while day.weekday() > 4 or any(first <= day <= end for first, end in holidays):
        day += timedelta(days=1)
    return day


def _period(event):
    """First and last day. An end at midnight means the period ended the day before."""
    first = timezone.localtime(event.start_datetime).date()
    if not event.end_datetime:
        return first, first
    end = timezone.localtime(event.end_datetime)
    last = end.date() if end.hour or end.minute else end.date() - timedelta(days=1)
    return first, max(first, last)


def _event_text(event, today, holidays):
    start = timezone.localtime(event.start_datetime)
    first, last = _period(event)
    text = f'{event.title}: {day_text(start.date())}'
    if start.hour or start.minute:
        text += f' от {start:%H:%M}'
    if last != first:
        text += f' до {day_text(last)} включително ({(last - first).days + 1} дни общо)'
        if event.category == 'Holiday':
            text += f'; първи учебен ден след нея: {day_text(_back_at_school(last, holidays))}'
        if first <= today <= last:
            text += f' — тече в момента, остават {(last - today).days + 1} дни с днешния'
    if event.location:
        text += f', {event.location}'
    return text


def upcoming_events(ctx):
    """The next events; for a question about holidays also every later day off."""
    now = timezone.now()
    events = (
        public_events_queryset()
        .filter(Q(start_datetime__gte=now) | Q(end_datetime__gt=now) | Q(start_datetime__date=ctx.today))
        .order_by('start_datetime')
    )
    shown = list(events[:UPCOMING_EVENTS])
    days_off = list(events.filter(category='Holiday')[:MAX_HOLIDAYS])
    # Days off for some classes only („… (XII клас)“) say nothing about the rest.
    holidays = [_period(event) for event in days_off if 'клас' not in event.title]
    if ctx.has('вакан', 'почив', 'празн', 'неучеб'):
        shown += [event for event in days_off if event not in shown]
    return [_event_text(event, ctx.today, holidays) for event in shown]


def latest_posts():
    return list(public_posts_queryset()[:LATEST_POSTS])


def week_timetable(ctx):
    """The whole week of the class in the question (or earlier in the conversation)."""
    if ctx.site_settings is not None and not ctx.site_settings.enable_program_page:
        return ''
    class_name = schedule_class(ctx)
    if not class_name:
        return ''
    entries = list(ScheduleEntry.objects.filter(class_name__iexact=class_name).order_by('lesson_number'))
    if not entries:
        return f'За {class_name} няма въведена програма.'
    lines = [f'Програма на {class_name} (/program; в колко часа започват и свършват часовете, не е известно):']
    for index, name in enumerate(DAY_FIELDS):
        lessons = [
            f'{entry.lesson_number}. {lesson_subject(entry, name)}'
            for entry in entries if lesson_subject(entry, name)
        ]
        lines.append(f'{WEEKDAY_NAMES[index]}: ' + ('; '.join(lessons) if lessons else 'няма часове'))
    return '\n'.join(lines)


def collect(ctx, rule=None):
    """(text for the model, sources of the ready answers, every page in the text)."""
    answers = [rule] if rule is not None else []
    answers += [answer for answer in match_all_builtin(ctx) if rule is None or answer.key != rule.key]
    parts = [f'Днес е {day_text(ctx.today)}, {timezone.localtime():%H:%M} ч.']
    events = upcoming_events(ctx)
    parts.append('Календар (/events):\n' + ('\n'.join(events) if events else 'няма предстоящи събития'))
    posts = latest_posts()
    if posts:
        parts.append('Най-новите публикации (/news):\n' + '\n'.join(
            f'{post.title} ({post.visible_at:%d.%m.%Y}, /post/{post.pk})' for post in posts
        ))
    timetable = week_timetable(ctx)
    if timetable:
        parts.append(timetable)
    if ctx.has(*_PROGRESS_STEMS) and all(answer.key != 'gamification_rules' for answer in answers):
        parts.append(gamification_rules_text())
    parts += [answer.text for answer in answers if answer.key not in _IN_THE_CALENDAR]
    sources = []
    for answer in answers:
        sources += [source for source in answer.sources if source not in sources]
    pages = [
        *sources, *({'title': post.title, 'url': f'/post/{post.pk}'} for post in posts),
        {'title': 'Календар', 'url': '/events'}, {'title': 'Новини', 'url': '/news'}, {'title': 'Програма', 'url': '/program'},
    ]
    return '\n\n'.join(parts), sources, pages

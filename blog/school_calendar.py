"""Holidays and school vacations in the events calendar.

* Official Bulgarian holidays are computed here (fixed dates, Orthodox Easter
  and the day off after a holiday on a weekend, art. 154(2) of the Labour
  Code). They are certain, so they are published right away.
* Vacations and non-school days come from the MON page „Ваканции“. The AI
  reads the dates from its text and this module checks every date against the
  text. The events are created unpublished; a person approves them, or they
  are published on their own after a few days when the check passed.

No event made here sends notifications: a whole year of holidays at once
would flood everybody.
"""

import hashlib
import html
import json
import logging
import re
from dataclasses import dataclass
from datetime import date, datetime, time, timedelta

import requests
from django.db import transaction
from django.utils import timezone

from blog import team_chat_bot
from blog.models import Event, SchoolCalendarImport

logger = logging.getLogger(__name__)

HOLIDAY_CATEGORY = 'Holiday'
NATIONWIDE = 'Цялата страна'
EVERYBODY = 'Всички — ученици и учители'
MON_CHECK_INTERVAL = timedelta(hours=20)
MAX_PAGE_BYTES = 2 * 1024 * 1024
REQUEST_TIMEOUT = 20
USER_AGENT = 'Mozilla/5.0 (compatible; PGKNMA-Blog/1.0; +https://pgknma.space)'
BLOCK_START = 'Ваканции и неучебни дни за учебната'
BLOCK_END_MARKERS = ('Национален дворец', 'Календар ваканции', 'Електронни страници')
MAX_BLOCK_CHARS = 6000
MAX_ITEM_DAYS = 21
KINDS = {'vacation': 'Ваканция', 'non_school_day': 'Неучебен ден'}
EXAM_WORDS = ('изпит', 'дзи', 'нво', 'матур')


class CalendarParseError(ValueError):
    """The AI answer could not be read as a list of dates."""


# --- Official holidays -------------------------------------------------------

@dataclass
class Holiday:
    start: date
    end: date
    title: str
    key: str
    description: str
    attendees: str = EVERYBODY


# Holidays whose weekend falls give a day off on the next working day (art. 154(2)).
_MOVABLE_FIXED = (
    (1, 1, 'Нова година'),
    (3, 3, 'Ден на Освобождението на България'),
    (5, 1, 'Ден на труда'),
    (5, 6, 'Гергьовден, Ден на храбростта'),
    (5, 24, 'Ден на българската азбука, просвета и култура'),
    (9, 6, 'Ден на Съединението'),
    (9, 22, 'Ден на Независимостта на България'),
    (12, 24, 'Бъдни вечер'),
    (12, 25, 'Коледа'),
    (12, 26, 'Коледа (втори ден)'),
)

_HOLIDAY_TEXT = 'Официален празник в България. Почивен ден за всички — ученици и учители.'


def orthodox_easter(year):
    """Orthodox Easter Sunday (Meeus' Julian algorithm, valid 1900–2099)."""
    a, b, c = year % 4, year % 7, year % 19
    d = (19 * c + 15) % 30
    e = (2 * a + 4 * b - d + 34) % 7
    month, day = divmod(d + e + 114, 31)
    return date(year, month, day + 1) + timedelta(days=13)


def bulgarian_holidays(year):
    """Official holidays of `year` as calendar events (Christmas and Easter grouped)."""
    easter = orthodox_easter(year)
    easter_days = {easter + timedelta(days=offset) for offset in (-2, -1, 0, 1)}
    fixed = {date(year, month, day): name for month, day, name in _MOVABLE_FIXED}
    holidays = [
        Holiday(date(year, 1, 1), date(year, 1, 1), 'Нова година', f'holiday:{year}-01-01', _HOLIDAY_TEXT),
        Holiday(date(year, 3, 3), date(year, 3, 3), 'Ден на Освобождението на България (3 март)', f'holiday:{year}-03-03', _HOLIDAY_TEXT),
        Holiday(
            easter - timedelta(days=2), easter + timedelta(days=1), 'Великден',
            f'holiday:{year}-easter',
            'Великденски празници: Разпети петък, Велика събота, Великден и Велики понеделник. '
            'Почивни дни за всички — ученици и учители.',
        ),
        Holiday(date(year, 5, 1), date(year, 5, 1), 'Ден на труда (1 май)', f'holiday:{year}-05-01', _HOLIDAY_TEXT),
        Holiday(date(year, 5, 6), date(year, 5, 6), 'Гергьовден, Ден на храбростта (6 май)', f'holiday:{year}-05-06', _HOLIDAY_TEXT),
        Holiday(
            date(year, 5, 24), date(year, 5, 24),
            'Ден на светите братя Кирил и Методий, на българската азбука, просвета и култура (24 май)',
            f'holiday:{year}-05-24', _HOLIDAY_TEXT,
        ),
        Holiday(date(year, 9, 6), date(year, 9, 6), 'Ден на Съединението (6 септември)', f'holiday:{year}-09-06', _HOLIDAY_TEXT),
        Holiday(date(year, 9, 22), date(year, 9, 22), 'Ден на Независимостта на България (22 септември)', f'holiday:{year}-09-22', _HOLIDAY_TEXT),
        Holiday(date(year, 12, 24), date(year, 12, 26), 'Коледа (Бъдни вечер и Рождество Христово)', f'holiday:{year}-christmas', _HOLIDAY_TEXT),
    ]
    buditeli = date(year, 11, 1)
    if buditeli.weekday() < 5:
        holidays.append(Holiday(
            buditeli, buditeli, 'Ден на народните будители (1 ноември)', f'holiday:{year}-11-01',
            'Неприсъствен ден за училищата и другите учебни заведения.',
            'Ученици и учители — неприсъствен ден за училищата',
        ))

    taken = set(fixed) | easter_days
    for day in sorted(fixed):
        if day.weekday() < 5:
            continue
        candidate = day + timedelta(days=1)
        while candidate.weekday() >= 5 or candidate in taken:
            candidate += timedelta(days=1)
        taken.add(candidate)
        weekday = 'събота' if day.weekday() == 5 else 'неделя'
        holidays.append(Holiday(
            candidate, candidate,
            f'Почивен ден за празника {fixed[day]} ({day:%d.%m})',
            f'holiday-moved:{candidate.isoformat()}',
            f'Почивен ден за всички, защото {fixed[day]} ({day:%d.%m.%Y}) е в {weekday} '
            '(чл. 154, ал. 2 от Кодекса на труда).',
        ))
    return sorted(holidays, key=lambda holiday: holiday.start)


def _day_start(day):
    return timezone.make_aware(datetime.combine(day, time.min))


def _day_end(day):
    return timezone.make_aware(datetime.combine(day, time(23, 59)))


def _manual_holiday_on(start, end):
    """A Holiday event typed in by hand for the same days (so nothing is doubled)."""
    return Event.objects.filter(
        category=HOLIDAY_CATEGORY,
        auto_key='',
        start_datetime__gte=_day_start(start),
        start_datetime__lt=_day_start(start + timedelta(days=1)),
    ).filter(
        end_datetime__gte=_day_start(end),
        end_datetime__lt=_day_start(end + timedelta(days=1)),
    ).exists() or (
        start == end and Event.objects.filter(
            category=HOLIDAY_CATEGORY,
            auto_key='',
            end_datetime__isnull=True,
            start_datetime__gte=_day_start(start),
            start_datetime__lt=_day_start(start + timedelta(days=1)),
        ).exists()
    )


def _new_event(*, start, end, title, description, attendees, key, published, calendar_import=None, now=None):
    now = now or timezone.now()
    return Event(
        title=title[:255],
        start_datetime=_day_start(start),
        end_datetime=_day_end(end),
        location=NATIONWIDE,
        category=HOLIDAY_CATEGORY,
        description=description,
        attendees_text=attendees[:255],
        published=published,
        # Already "sent": a calendar full of holidays must not notify anybody.
        publication_notified_at=now,
        reminder_notified_at=now,
        auto_key=key[:80],
        calendar_import=calendar_import,
    )


def create_holiday_events(today=None):
    """Add this and next year's official holidays that are still ahead. Returns the count."""
    today = today or timezone.localdate()
    holidays = [
        holiday
        for year in (today.year, today.year + 1)
        for holiday in bulgarian_holidays(year)
        if holiday.end >= today
    ]
    existing = set(Event.objects.filter(auto_key__in=[holiday.key for holiday in holidays]).values_list('auto_key', flat=True))
    events = [
        _new_event(
            start=holiday.start, end=holiday.end, title=holiday.title,
            description=holiday.description, attendees=holiday.attendees,
            key=holiday.key, published=True,
        )
        for holiday in holidays
        if holiday.key not in existing and not _manual_holiday_on(holiday.start, holiday.end)
    ]
    Event.objects.bulk_create(events)
    return len(events)


# --- The MON page ------------------------------------------------------------

def _page_text(raw_html):
    text = re.sub(r'(?is)<(script|style|noscript)\b.*?</\1>', ' ', raw_html)
    text = re.sub(r'(?s)<[^>]+>', ' ', text)
    return re.sub(r'\s+', ' ', html.unescape(text)).strip()


def extract_calendar_block(raw_html):
    """The part of the page with this year's vacations, or '' if it is not there."""
    text = _page_text(raw_html)
    start = text.find(BLOCK_START)
    if start == -1:
        return ''
    block = text[start:start + MAX_BLOCK_CHARS]
    ends = [block.find(marker) for marker in BLOCK_END_MARKERS if block.find(marker) > 0]
    return block[:min(ends)].strip() if ends else block.strip()


def fetch_mon_page(url):
    response = requests.get(
        url,
        headers={'User-Agent': USER_AGENT, 'Accept-Language': 'bg'},
        timeout=REQUEST_TIMEOUT,
        stream=True,
    )
    response.raise_for_status()
    chunks, size = [], 0
    for chunk in response.iter_content(chunk_size=65536):
        size += len(chunk)
        if size > MAX_PAGE_BYTES:
            raise ValueError('Страницата на МОН е по-голяма от 2 MB.')
        chunks.append(chunk)
    # MON sends „text/html“ without a charset; requests then guesses ISO-8859-1.
    declared = 'charset=' in (response.headers.get('Content-Type') or '').lower()
    return b''.join(chunks).decode(response.encoding if declared and response.encoding else 'utf-8', errors='replace')


def school_year_of(block):
    match = re.search(r'учебната\s+(\d{4})\s*[–—-]\s*(\d{4})', block)
    if not match:
        return ''
    return f'{match.group(1)}/{match.group(2)}'


def order_reference_of(block):
    match = re.search(r'Заповед\s*№\s*([^\s]+(?:\s*г\.)?)', block)
    return match.group(1).strip()[:120] if match else ''


def _plain_dates(text):
    """The text with „21.06. 2027 г.“ written as „21.06.2027“, for exact date lookups."""
    return re.sub(r'(\d)\s*\.\s*(?=\d)', r'\1.', text)


# --- Reading the AI answer ---------------------------------------------------

def _json_object(text):
    text = re.sub(r'^```(?:json)?\s*|\s*```$', '', (text or '').strip(), flags=re.IGNORECASE)
    start, end = text.find('{'), text.rfind('}')
    if start == -1 or end <= start:
        raise CalendarParseError('Няма JSON в отговора.')
    try:
        data = json.loads(text[start:end + 1])
    except ValueError as exc:
        raise CalendarParseError('Невалиден JSON.') from exc
    if not isinstance(data, dict) or not isinstance(data.get('items'), list):
        raise CalendarParseError('Липсва списъкът с дати.')
    return data['items']


@dataclass
class CalendarItem:
    kind: str
    title: str
    start: date
    end: date
    grades: str = ''
    whole_school: bool = False


def _parse_date(value):
    """„31.10.2026“, „31.10.2026 г.“ or „2026-10-31“."""
    value = re.sub(r'\s*г\.?\s*$', '', str(value or '').strip())
    value = re.sub(r'\s+', '', value)
    for pattern in ('%d.%m.%Y', '%Y-%m-%d'):
        try:
            return datetime.strptime(value, pattern).date()
        except ValueError:
            continue
    raise ValueError(value)


def parse_items(text):
    items, seen = [], set()
    for raw in _json_object(text):
        if not isinstance(raw, dict):
            continue
        kind = str(raw.get('kind') or '').strip()
        title = re.sub(r'\s+', ' ', str(raw.get('title') or '')).strip()[:200]
        grades = re.sub(r'\s+', ' ', str(raw.get('grades') or '')).strip()[:60]
        try:
            start = _parse_date(raw.get('start'))
            end = _parse_date(raw.get('end') or raw.get('start'))
        except ValueError as exc:
            raise CalendarParseError(f'Невалидна дата в „{title or "?"}“.') from exc
        if kind not in KINDS or not title:
            raise CalendarParseError('Липсва вид или заглавие на дата.')
        key = (kind, start, end, grades)
        if key in seen:
            continue
        seen.add(key)
        items.append(CalendarItem(kind, title, start, end, grades))
    if not items:
        raise CalendarParseError('ИИ не върна нито една дата.')
    return items


def verify_items(items, block, school_year):
    """Problems found by comparing the dates with the MON text. Empty list = all good."""
    problems = []
    text = _plain_dates(block)
    try:
        first_year, second_year = (int(part) for part in school_year.split('/'))
    except ValueError:
        return ['Не е ясно за коя учебна година е графикът.']
    year_start, year_end = date(first_year, 9, 1), date(second_year, 8, 31)
    for item in items:
        label = f'„{item.title}“'
        if item.end < item.start:
            problems.append(f'{label}: краят е преди началото.')
        if (item.end - item.start).days > MAX_ITEM_DAYS:
            problems.append(f'{label}: по-дълго от {MAX_ITEM_DAYS} дни.')
        for day in {item.start, item.end}:
            if not year_start <= day <= year_end:
                problems.append(f'{label}: {day:%d.%m.%Y} е извън учебната {school_year}.')
            if f'{day:%d.%m.%Y}' not in text:
                problems.append(f'{label}: датата {day:%d.%m.%Y} я няма в текста на МОН.')

    # Every date listed before the end of the second term must be covered by an item.
    listed_part = text.split('Край на втория учебен срок')[0]
    skip = set(re.findall(r'Начало на втория учебен срок\D{0,20}(\d{2}\.\d{2}\.\d{4})', listed_part))
    for value in sorted(set(re.findall(r'\b(\d{2}\.\d{2}\.\d{4})', listed_part)) - skip):
        try:
            day = datetime.strptime(value, '%d.%m.%Y').date()
        except ValueError:
            continue
        if not year_start <= day <= year_end:
            continue  # e.g. the date of the order itself
        if not any(item.start <= day <= item.end for item in items):
            problems.append(f'Датата {value} от текста на МОН не е в нито една ваканция или неучебен ден.')
    return problems


# --- Import, approval and publishing ------------------------------------------

# --- Grades: MON writes for grades I–XII, the school has only some of them ----

_ROMAN_LOOKALIKES = str.maketrans({'І': 'I', 'Х': 'X', 'Ⅰ': 'I', 'Ⅴ': 'V', 'Ⅹ': 'X', 'і': 'I', 'х': 'X'})
_ROMAN_VALUES = {'I': 1, 'V': 5, 'X': 10}
_GRADE = r'(?:[IVX]+|\d{1,2})'


def _grade_value(token):
    if token.isdigit():
        return int(token)
    total, previous = 0, 0
    for letter in reversed(token):
        value = _ROMAN_VALUES[letter]
        total += -value if value < previous else value
        previous = max(previous, value)
    return total


def roman(number):
    for value, letters in ((10, 'X'), (9, 'IX'), (5, 'V'), (4, 'IV'), (1, 'I')):
        if number >= value:
            return letters + roman(number - value)
    return ''


def grade_numbers(text):
    """{1, …, 11} for „I – ХІ клас“ (Cyrillic look-alike letters too). None if unreadable."""
    text = (text or '').translate(_ROMAN_LOOKALIKES).upper()
    numbers = set()
    for first, last in re.findall(rf'\b({_GRADE})\s*[–—-]\s*({_GRADE})\b', text):
        numbers.update(range(_grade_value(first), _grade_value(last) + 1))
    rest = re.sub(rf'\b{_GRADE}\s*[–—-]\s*{_GRADE}\b', ' ', text)
    numbers.update(_grade_value(token) for token in re.findall(rf'\b({_GRADE})\b', rest))
    numbers = {number for number in numbers if 1 <= number <= 12}
    return numbers or None


def grades_label(numbers):
    numbers = sorted(numbers)
    if len(numbers) > 1 and numbers[-1] - numbers[0] == len(numbers) - 1:
        return f'{roman(numbers[0])} – {roman(numbers[-1])} клас'
    names = [roman(number) for number in numbers]
    return (', '.join(names[:-1]) + ' и ' + names[-1] if len(names) > 1 else names[0]) + ' клас'


def for_school(item, first_grade=8, last_grade=12):
    """The item as it applies to the school's grades, or None if it does not apply."""
    school = set(range(first_grade, last_grade + 1))
    numbers = grade_numbers(item.grades) if item.grades else None
    if item.grades and numbers is None:
        return item  # a format we cannot read: keep MON's wording
    applies = school if numbers is None else numbers & school
    if not applies:
        return None
    label = grades_label(applies)
    title = item.title.replace(item.grades, label) if item.grades and item.grades in item.title else item.title
    return CalendarItem(item.kind, title, item.start, item.end, label, whole_school=applies == school)


def _attendees(item):
    grades = f' ({item.grades})' if item.grades else ''
    if item.kind == 'vacation':
        return f'Ученици{grades}. За учителите е работно време.'
    if any(word in item.title.lower() for word in EXAM_WORDS):
        exam_for = f'Изпит за {item.grades}. ' if item.grades and not item.whole_school else ''
        return f'{exam_for}Неучебен ден за учениците, които не се явяват на изпита.'
    return f'Ученици{grades}. Неучебен ден.'


def _title(item):
    if item.whole_school:
        return item.title
    if item.grades and item.grades.replace(' ', '') not in item.title.replace(' ', ''):
        return f'{item.title} ({item.grades})'
    return item.title


def _description(item, calendar_import):
    order = f', заповед № {calendar_import.order_reference}' if calendar_import.order_reference else ''
    return (
        f'{KINDS[item.kind]} по графика на МОН за учебната {calendar_import.school_year} г.{order}.\n\n'
        f'{_attendees(item)}\n\n'
        f'Източник: [Министерство на образованието и науката]({calendar_import.source_url})'
    )


def _item_key(item, school_year):
    grades = re.sub(r'[^0-9A-Za-zА-Яа-яІ]+', '', item.grades)
    return f'mon:{school_year}:{item.kind}:{item.start:%Y%m%d}:{item.end:%Y%m%d}:{grades}'


def _replace_older(calendar_import, statuses):
    older = SchoolCalendarImport.objects.filter(
        school_year=calendar_import.school_year, status__in=statuses,
    ).exclude(pk=calendar_import.pk)
    for previous in older:
        previous.events.all().delete()
        previous.status = SchoolCalendarImport.Status.REPLACED
        previous.save(update_fields=['status'])


def import_calendar(block, *, url, items, model, site_settings, now=None):
    """Store the dates as unpublished events. Returns the SchoolCalendarImport."""
    now = now or timezone.now()
    school_year = school_year_of(block)
    problems = verify_items(items, block, school_year)
    days = max(1, site_settings.ai_drafts_auto_publish_days or 7)
    with transaction.atomic():
        calendar_import = SchoolCalendarImport.objects.create(
            school_year=school_year or '?',
            order_reference=order_reference_of(block),
            source_url=url,
            source_text=block,
            source_hash=hashlib.sha256(block.encode('utf-8')).hexdigest(),
            status=SchoolCalendarImport.Status.NEEDS_REVIEW if problems else SchoolCalendarImport.Status.PENDING,
            verification_note='\n'.join(problems) if problems else 'Всички дати са намерени в текста на МОН.',
            auto_publish_at=None if problems else now + timedelta(days=days),
            ai_model=model,
        )
        # A newer text for the same year replaces drafts nobody approved yet.
        _replace_older(calendar_import, (SchoolCalendarImport.Status.PENDING, SchoolCalendarImport.Status.NEEDS_REVIEW))
        first_grade = site_settings.school_first_grade or 8
        last_grade = max(first_grade, site_settings.school_last_grade or 12)
        items = [school_item for school_item in (for_school(item, first_grade, last_grade) for item in items) if school_item]
        Event.objects.bulk_create([
            _new_event(
                start=item.start, end=item.end, title=_title(item),
                description=_description(item, calendar_import), attendees=_attendees(item),
                key=_item_key(item, school_year), published=False,
                calendar_import=calendar_import, now=now,
            )
            for item in items
            if not _manual_holiday_on(item.start, item.end)
        ])
    return calendar_import


def publish_import(calendar_import, now=None):
    """Publish the import's events and retire older imports of the same year."""
    now = now or timezone.now()
    with transaction.atomic():
        calendar_import = SchoolCalendarImport.objects.select_for_update().get(pk=calendar_import.pk)
        if calendar_import.status == SchoolCalendarImport.Status.PUBLISHED:
            return calendar_import
        _replace_older(calendar_import, (SchoolCalendarImport.Status.PUBLISHED,))
        calendar_import.events.update(published=True)
        calendar_import.status = SchoolCalendarImport.Status.PUBLISHED
        calendar_import.published_at = now
        calendar_import.auto_publish_at = None
        calendar_import.save(update_fields=['status', 'published_at', 'auto_publish_at'])
    return calendar_import


def reject_import(calendar_import):
    """Drop the import's events. The text is remembered, so it is not imported again."""
    with transaction.atomic():
        calendar_import.events.all().delete()
        calendar_import.status = SchoolCalendarImport.Status.REJECTED
        calendar_import.auto_publish_at = None
        calendar_import.save(update_fields=['status', 'auto_publish_at'])
    return calendar_import


def auto_publish_due(now=None):
    """Publish the checked imports whose waiting time is over. Returns them."""
    now = now or timezone.now()
    due = SchoolCalendarImport.objects.filter(
        status=SchoolCalendarImport.Status.PENDING,
        auto_publish_at__isnull=False,
        auto_publish_at__lte=now,
    )
    published = []
    for calendar_import in due:
        published.append(publish_import(calendar_import, now=now))
        team_chat_bot.calendar_published_automatically(calendar_import)
    return published


def check_mon_page(site_settings, *, now=None, fetch=fetch_mon_page):
    """Look at the MON page; import it if its text is new. Returns the import or None.

    Raises AIQuotaExceeded. Network and AI errors are logged and retried next day.
    """
    from blog.ai import config, prompts
    from blog.ai.client import AIQuotaExceeded, AIUnavailable, run_chat

    now = now or timezone.now()
    url = site_settings.school_calendar_source_url or 'https://www.mon.bg/dyasno-menyu/vakantsii/'
    try:
        block = extract_calendar_block(fetch(url))
    except (requests.RequestException, ValueError) as exc:
        logger.warning('Could not read the MON vacations page: %s', exc)
        return None
    if not block:
        logger.warning('The MON vacations page has no „%s“ block.', BLOCK_START)
        return None
    digest = hashlib.sha256(block.encode('utf-8')).hexdigest()
    if SchoolCalendarImport.objects.filter(source_hash=digest).exists():
        return None

    model = config.public_model(site_settings)
    try:
        result = run_chat(
            model=model,
            messages=[
                {'role': 'system', 'content': prompts.SCHOOL_CALENDAR_SYSTEM},
                {'role': 'user', 'content': block},
            ],
            max_tokens=1500,
            temperature=0,
        )
        items = parse_items(result.text)
    except AIQuotaExceeded:
        raise
    except (AIUnavailable, CalendarParseError) as exc:
        logger.warning('The AI could not read the MON vacations: %s', exc)
        return None
    calendar_import = import_calendar(block, url=url, items=items, model=result.model, site_settings=site_settings, now=now)
    team_chat_bot.calendar_import_ready(calendar_import)
    return calendar_import


def run_school_calendar(site_settings, *, now=None, force=False, fetch=fetch_mon_page):
    """The `calendar` task of run_ai_tasks. Returns a short report."""
    from blog.ai.client import credentials_configured

    now = now or timezone.now()
    report = {'holidays': 0, 'imported': None, 'published': []}
    if site_settings.enable_school_holidays:
        report['holidays'] = create_holiday_events(timezone.localdate(now))
    if site_settings.ai_drafts_auto_publish:
        report['published'] = auto_publish_due(now)

    mon_enabled = site_settings.enable_ai and site_settings.enable_ai_school_calendar and credentials_configured()
    last = site_settings.school_calendar_checked_at
    if mon_enabled and (force or last is None or now - last >= MON_CHECK_INTERVAL):
        type(site_settings).objects.filter(pk=site_settings.pk).update(school_calendar_checked_at=now)
        site_settings.school_calendar_checked_at = now
        report['imported'] = check_mon_page(site_settings, now=now, fetch=fetch)
    return report

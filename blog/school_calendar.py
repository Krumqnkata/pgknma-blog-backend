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
from html.parser import HTMLParser
import json
import logging
import re
from dataclasses import dataclass
from datetime import date, datetime, time, timedelta

import requests
from django.db import transaction
from django.db.models import Q
from django.utils import timezone

from blog import team_chat_bot
from blog.models import CalendarObservance, Event, SchoolCalendarImport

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
KINDS = {'vacation': 'Ваканция', 'non_school_day': 'Неучебен ден', 'last_school_day': 'Последен учебен ден'}
KIND_CATEGORY = {'last_school_day': 'Academic'}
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


def _same_name(first, second):
    """„Нова година“ ~ „Нова година“, „Ден на труда“ ~ „Ден на труда (1 май)“, but not
    „Коледна ваканция“ ~ „Коледа (Бъдни вечер…)“."""
    from blog.ai.text import contains_stem, stems

    first_stems, second_stems = stems(first), stems(second)
    if not first_stems or not second_stems:
        return False
    small, big = sorted((first_stems, second_stems), key=len)
    return all(contains_stem(big, stem) for stem in small)


def _manual_duplicate(title, start, end, category=None):
    """A hand-made event with the same name on overlapping days."""
    queryset = Event.objects.filter(auto_key='', start_datetime__lt=_day_start(end + timedelta(days=1))).filter(
        Q(end_datetime__gte=_day_start(start))
        | Q(end_datetime__isnull=True, start_datetime__gte=_day_start(start))
    )
    if category:
        queryset = queryset.filter(category=category)
    return any(_same_name(title, other) for other in queryset.values_list('title', flat=True))


def _new_event(*, start, end, title, description, attendees, key, published, calendar_import=None, now=None,
               category=HOLIDAY_CATEGORY, location=NATIONWIDE):
    now = now or timezone.now()
    return Event(
        title=title[:255],
        start_datetime=_day_start(start),
        end_datetime=_day_end(end),
        location=location,
        category=category,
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
    events = []
    for holiday in holidays:
        if _manual_duplicate(holiday.title, holiday.start, holiday.end, HOLIDAY_CATEGORY):
            # Somebody typed it in by hand: theirs stays, ours goes.
            Event.objects.filter(auto_key=holiday.key).delete()
            continue
        if holiday.key in existing or _manual_holiday_on(holiday.start, holiday.end):
            continue
        events.append(_new_event(
            start=holiday.start, end=holiday.end, title=holiday.title,
            description=holiday.description, attendees=holiday.attendees,
            key=holiday.key, published=True,
        ))
    Event.objects.bulk_create(events)
    return len(events)


# --- Observed days (not days off) ----------------------------------------------

OBSERVANCE_NOTE = 'Отбелязва се в училище. Това не е почивен ден.'


def _observance_key(observance, year):
    return f'observance:{observance.pk}:{year}'


def create_observance_events(today=None, observances=None):
    """Add this and next year's observed days that are still ahead. Returns the count."""
    today = today or timezone.localdate()
    if observances is None:
        observances = CalendarObservance.objects.filter(is_active=True)
    planned = []
    for observance in observances:
        for year in (today.year, today.year + 1):
            start = observance.date_in(year)
            if start is None:
                continue
            end = start + timedelta(days=max(1, observance.duration_days) - 1)
            if end >= today:
                planned.append((observance, year, start, end))
    existing = set(Event.objects.filter(
        auto_key__in=[_observance_key(observance, year) for observance, year, _, _ in planned],
    ).values_list('auto_key', flat=True))
    events = [
        _new_event(
            start=start, end=end, title=observance.title,
            description='\n\n'.join(part for part in (observance.description.strip(), OBSERVANCE_NOTE) if part),
            attendees='Всички. Не е почивен ден.', key=_observance_key(observance, year), published=True,
            category=observance.category, location='Училище',
        )
        for observance, year, start, end in planned
        if _observance_key(observance, year) not in existing and not _manual_duplicate(observance.title, start, end)
    ]
    Event.objects.bulk_create(events)
    return len(events)


def refresh_observance(observance, today=None):
    """After an edit in the admin: replace the observance's upcoming events."""
    today = today or timezone.localdate()
    Event.objects.filter(
        auto_key__startswith=f'observance:{observance.pk}:',
        end_datetime__gte=_day_start(today),
    ).delete()
    if observance.is_active:
        return create_observance_events(today, [observance])
    return 0


# --- The MON page ------------------------------------------------------------

class _TextOnly(HTMLParser):
    """The visible text of a page (no scripts or styles). Linear, unlike regex tag stripping."""

    SKIPPED = {'script', 'style', 'noscript'}

    def __init__(self):
        super().__init__(convert_charrefs=True)
        self.parts = []
        self.skipping = 0

    def handle_starttag(self, tag, attrs):
        if tag in self.SKIPPED:
            self.skipping += 1
        self.parts.append(' ')

    def handle_endtag(self, tag):
        if tag in self.SKIPPED and self.skipping:
            self.skipping -= 1
        self.parts.append(' ')

    def handle_data(self, data):
        if not self.skipping:
            self.parts.append(data)


def _page_text(raw_html):
    parser = _TextOnly()
    parser.feed(raw_html)
    parser.close()
    return re.sub(r'\s+', ' ', ''.join(parser.parts)).strip()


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
        raise CalendarParseError('ИИ върна отговор, който не може да се прочете.')
    try:
        data = json.loads(text[start:end + 1])
    except ValueError as exc:
        raise CalendarParseError('ИИ върна отговор, който не може да се прочете.') from exc
    if not isinstance(data, dict) or not isinstance(data.get('items'), list):
        raise CalendarParseError('В отговора на ИИ липсват датите.')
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
            raise CalendarParseError('В отговора на ИИ една от датите е без име или вид.')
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


_DATE = r'\d{2}\.\d{2}\.\d{4}'
_GRADES_BEFORE_KLAS = re.compile(
    r'((?:[IVXІХ]+|\d{1,2})(?:\s*(?:[–—-]|и|,)\s*(?:[IVXІХ]+|\d{1,2}))*)\s*клас'
)


def grades_in_text(item, text):
    """The grades MON writes next to the item's dates, e.g. „І – ХІ клас“; '' = all grades.

    Read from the MON text itself, so a model that forgets the grades cannot
    turn „I–XI“ into „everybody“. None when the dates are not in the text.
    """
    plain = _plain_dates(text)
    start_text = f'{item.start:%d.%m.%Y}'
    own = {start_text, f'{item.end:%d.%m.%Y}'}
    found = []
    # The same date can be listed for several groups („02.07.2027 г. V – VІ клас … 02.07.2027 г. VII – ХІ клас“).
    for occurrence in re.finditer(re.escape(start_text), plain):
        rest = plain[occurrence.start():]
        others = [match for match in re.finditer(_DATE, rest) if match.group() not in own]
        end = others[0].start() if others else min(len(rest), 300)
        segment = rest[:end]
        # „05.05.2027 г. и 07.05.2027 г. – неучебни дни за І – ХІ клас“: the grades follow the next date.
        if 'клас' not in segment and others and re.fullmatch(r'[\sг.и,]*', re.sub(_DATE, '', segment)):
            end = others[1].start() if len(others) > 1 else min(len(rest), end + 300)
            segment = rest[:end]
        match = _GRADES_BEFORE_KLAS.search(re.sub(_DATE, ' ', segment))
        found.append(match.group(1).strip() if match else '')
    if not found:
        return None
    if '' in found:
        return ''
    return ' и '.join(dict.fromkeys(found)) + ' клас'


def with_text_grades(item, text):
    grades = grades_in_text(item, text)
    if grades is None or grades == item.grades:
        return item
    return CalendarItem(item.kind, item.title, item.start, item.end, grades)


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
    if item.kind == 'last_school_day':
        return f'Ученици{grades}. Край на втория учебен срок.'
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


def block_hash(block):
    return hashlib.sha256(block.encode('utf-8')).hexdigest()


def import_calendar(block, *, url, items, model, site_settings, now=None, calendar_import=None):
    """Store the dates as unpublished events. Returns the SchoolCalendarImport.

    `calendar_import`: an unsaved instance to fill (the admin's „paste the text“ form).
    """
    now = now or timezone.now()
    school_year = school_year_of(block)
    problems = verify_items(items, block, school_year)
    days = max(1, site_settings.ai_drafts_auto_publish_days or 7)
    with transaction.atomic():
        calendar_import = calendar_import or SchoolCalendarImport()
        calendar_import.school_year = school_year or '?'
        calendar_import.order_reference = order_reference_of(block)
        calendar_import.source_url = url
        calendar_import.source_text = block
        calendar_import.source_hash = block_hash(block)
        calendar_import.status = SchoolCalendarImport.Status.NEEDS_REVIEW if problems else SchoolCalendarImport.Status.PENDING
        calendar_import.verification_note = '\n'.join(problems) if problems else 'Всички дати са намерени в текста на МОН.'
        calendar_import.auto_publish_at = None if problems else now + timedelta(days=days)
        calendar_import.ai_model = model[:120]
        calendar_import.save()
        # A newer text for the same year replaces drafts nobody approved yet.
        _replace_older(calendar_import, (SchoolCalendarImport.Status.PENDING, SchoolCalendarImport.Status.NEEDS_REVIEW))
        first_grade = site_settings.school_first_grade or 8
        last_grade = max(first_grade, site_settings.school_last_grade or 12)
        school_items = {}
        for item in items:
            school_item = for_school(with_text_grades(item, block), first_grade, last_grade)
            if school_item:
                # Two MON groups can become the same school group (V–VI and VII–XI → VIII–XI).
                school_items.setdefault((school_item.kind, school_item.start, school_item.end, school_item.grades), school_item)
        items = list(school_items.values())
        Event.objects.bulk_create([
            _new_event(
                start=item.start, end=item.end, title=_title(item),
                description=_description(item, calendar_import), attendees=_attendees(item),
                key=_item_key(item, school_year), published=False,
                calendar_import=calendar_import, now=now,
                category=KIND_CATEGORY.get(item.kind, HOLIDAY_CATEGORY),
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
    from blog.ai.client import AIQuotaExceeded, AIUnavailable

    now = now or timezone.now()
    url = site_settings.school_calendar_source_url or 'https://www.mon.bg/dyasno-menyu/vakantsii/'
    try:
        block = extract_calendar_block(fetch(url))
    except (requests.RequestException, ValueError) as exc:
        logger.warning('Could not read the MON vacations page: %s', exc)
        team_chat_bot.calendar_page_unreachable()
        return None
    if not block:
        logger.warning('The MON vacations page has no „%s“ block.', BLOCK_START)
        team_chat_bot.calendar_page_unreachable()
        return None
    if SchoolCalendarImport.objects.filter(source_hash=block_hash(block)).exists():
        return None
    try:
        items, model = read_calendar_text(block, site_settings)
    except AIQuotaExceeded:
        raise
    except (AIUnavailable, CalendarParseError) as exc:
        logger.warning('The AI could not read the MON vacations: %s', exc)
        return None
    calendar_import = import_calendar(block, url=url, items=items, model=model, site_settings=site_settings, now=now)
    team_chat_bot.calendar_import_ready(calendar_import)
    return calendar_import


def block_from_text(text):
    """The calendar block from pasted text (or the whole text, if the heading is missing)."""
    text = re.sub(r'\s+', ' ', html.unescape(text or '')).strip()
    if BLOCK_START not in text:
        return text[:MAX_BLOCK_CHARS]
    return extract_calendar_block(text)


def read_calendar_text(block, site_settings):
    """Ask the AI for the dates in the MON text. Returns (items, model).

    Raises AIQuotaExceeded, AIUnavailable or CalendarParseError.
    """
    from blog.ai import config, prompts
    from blog.ai.client import run_chat

    result = run_chat(
        model=config.public_model(site_settings),
        messages=[
            {'role': 'system', 'content': prompts.SCHOOL_CALENDAR_SYSTEM},
            {'role': 'user', 'content': block},
        ],
        max_tokens=1800,
        temperature=0,
    )
    return parse_items(result.text), result.model


def run_school_calendar(site_settings, *, now=None, force=False, fetch=fetch_mon_page):
    """The `calendar` task of run_ai_tasks. Returns a short report."""
    from blog.ai import config

    now = now or timezone.now()
    report = {'holidays': 0, 'observances': 0, 'imported': None, 'published': []}
    if site_settings.enable_school_holidays:
        report['holidays'] = create_holiday_events(timezone.localdate(now))
    if site_settings.enable_school_observances:
        report['observances'] = create_observance_events(timezone.localdate(now))
    if site_settings.ai_drafts_auto_publish:
        report['published'] = auto_publish_due(now)

    mon_enabled = (
        site_settings.enable_ai and site_settings.enable_ai_school_calendar
        and config.model_ready(config.public_model(site_settings))
    )
    last = site_settings.school_calendar_checked_at
    if mon_enabled and (force or last is None or now - last >= MON_CHECK_INTERVAL):
        type(site_settings).objects.filter(pk=site_settings.pk).update(school_calendar_checked_at=now)
        site_settings.school_calendar_checked_at = now
        report['imported'] = check_mon_page(site_settings, now=now, fetch=fetch)
    return report

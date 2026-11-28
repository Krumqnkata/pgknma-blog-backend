import json
from datetime import date, datetime, time, timedelta
from pathlib import Path
from unittest.mock import Mock, patch

from django.contrib.auth.models import User
from django.test import TestCase, override_settings
from django.utils import timezone

from . import team_chat_bot
from .ai.client import AIResult
from .ai.intents import AskContext, match_builtin
from .automatic_notifications import notify_event_if_published
from .models import Event, Notification, SchoolCalendarImport, SiteSettings, TeamChatMessage
from .school_calendar import (
    CalendarItem,
    auto_publish_due,
    bulgarian_holidays,
    check_mon_page,
    create_holiday_events,
    extract_calendar_block,
    for_school,
    grade_numbers,
    order_reference_of,
    orthodox_easter,
    parse_items,
    publish_import,
    reject_import,
    run_school_calendar,
    school_year_of,
    verify_items,
)

AI_KEYS = {'CF_ACCOUNT_ID': 'test-account', 'CF_API_TOKEN': 'test-token'}
MON_HTML = (Path(__file__).parent / 'test_data' / 'mon_vacations_2026_2027.html').read_text(encoding='utf-8')

# What a model should read from the MON text for 2026/2027.
MON_ITEMS = [
    ('vacation', 'Есенна ваканция', '2026-10-31', '2026-11-02', ''),
    ('vacation', 'Коледна ваканция', '2026-12-24', '2027-01-03', ''),
    ('vacation', 'Междусрочна ваканция', '2027-01-30', '2027-02-02', ''),
    ('vacation', 'Пролетна ваканция', '2027-04-03', '2027-04-11', 'І – ХІ клас'),
    ('vacation', 'Пролетна ваканция', '2027-04-08', '2027-04-11', 'XII клас'),
    ('non_school_day', 'Неучебен ден', '2027-05-05', '2027-05-05', 'І – ХІ клас'),
    ('non_school_day', 'Неучебен ден', '2027-05-07', '2027-05-07', 'І – ХІ клас'),
    ('non_school_day', 'Неучебен ден (ДЗИ по български език и литература)', '2027-05-19', '2027-05-19', ''),
    ('non_school_day', 'Неучебен ден (втори ДЗИ)', '2027-05-21', '2027-05-21', ''),
    ('non_school_day', 'Неучебен ден', '2027-05-25', '2027-05-25', ''),
    ('non_school_day', 'Неучебен ден (НВО по български език и литература)', '2027-06-18', '2027-06-18', ''),
    ('non_school_day', 'Неучебен ден (НВО по математика)', '2027-06-21', '2027-06-21', 'VII и X клас'),
]


def ai_answer(items=MON_ITEMS):
    payload = {'items': [
        {'kind': kind, 'title': title, 'start': start, 'end': end, 'grades': grades}
        for kind, title, start, end, grades in items
    ]}
    return AIResult(text=json.dumps(payload, ensure_ascii=False), model='@cf/test', usage={})


def settings_for_calendar(**overrides):
    site_settings, _ = SiteSettings.objects.get_or_create(pk=1)
    site_settings.enable_ai = True
    site_settings.enable_ai_school_calendar = True
    site_settings.enable_school_holidays = True
    for name, value in overrides.items():
        setattr(site_settings, name, value)
    site_settings.save()
    return site_settings


def bot_messages():
    return TeamChatMessage.objects.filter(author__isnull=True, author_name=team_chat_bot.BOT_NAME)


class HolidayTests(TestCase):
    def test_orthodox_easter(self):
        self.assertEqual(orthodox_easter(2026), date(2026, 4, 12))
        self.assertEqual(orthodox_easter(2027), date(2027, 5, 2))
        self.assertEqual(orthodox_easter(2028), date(2028, 4, 16))

    def _starts(self, year):
        return {holiday.start: holiday for holiday in bulgarian_holidays(year)}

    def test_days_off_after_weekend_holidays(self):
        self.assertIn(date(2026, 12, 28), self._starts(2026))  # 26.12.2026 is a Saturday
        self.assertIn(date(2027, 5, 4), self._starts(2027))  # 1 May on Holy Saturday, Monday is Easter
        self.assertIn(date(2027, 12, 27), self._starts(2027))
        self.assertIn(date(2027, 12, 28), self._starts(2027))
        self.assertIn(date(2028, 1, 3), self._starts(2028))  # 1.1.2028 is a Saturday
        self.assertIn(date(2028, 5, 8), self._starts(2028))  # 6.5.2028 is a Saturday
        self.assertNotIn(date(2026, 3, 4), self._starts(2026))  # 3.3.2026 is a Tuesday

    def test_easter_is_four_days_and_never_moves(self):
        easter = self._starts(2027)[date(2027, 4, 30)]
        self.assertEqual(easter.end, date(2027, 5, 3))
        self.assertFalse(any(holiday.key.startswith('holiday-moved') and holiday.start == date(2027, 5, 5) for holiday in bulgarian_holidays(2027)))

    def test_buditeli_only_on_a_weekday(self):
        self.assertNotIn(date(2026, 11, 1), self._starts(2026))  # Sunday
        buditeli = self._starts(2027)[date(2027, 11, 1)]
        self.assertIn('неприсъствен', buditeli.attendees)

    def test_creates_events_once_without_notifications(self):
        created = create_holiday_events(date(2026, 11, 28))
        self.assertGreater(created, 10)
        self.assertFalse(Event.objects.filter(start_datetime__date__lt=date(2026, 12, 24)).exists())
        christmas = Event.objects.get(auto_key='holiday:2026-christmas')
        self.assertTrue(christmas.published)
        self.assertEqual(christmas.category, 'Holiday')
        self.assertEqual(christmas.attendees_text, 'Всички — ученици и учители')
        self.assertIsNone(notify_event_if_published(christmas.pk))
        self.assertFalse(Notification.objects.exists())
        self.assertEqual(create_holiday_events(date(2026, 11, 28)), 0)

    def test_hand_made_holiday_is_not_doubled(self):
        Event.objects.create(
            title='Трети март', category='Holiday', location='Училище', description='.', attendees_text='Всички',
            start_datetime=timezone.make_aware(datetime.combine(date(2027, 3, 3), time(0, 0))),
            end_datetime=timezone.make_aware(datetime.combine(date(2027, 3, 3), time(23, 59))),
        )
        create_holiday_events(date(2026, 11, 28))
        self.assertFalse(Event.objects.filter(auto_key='holiday:2027-03-03').exists())


class SchoolGradeTests(TestCase):
    def test_reads_mon_grades(self):
        self.assertEqual(grade_numbers('І – ХІ клас'), set(range(1, 12)))  # Cyrillic І and Х
        self.assertEqual(grade_numbers('VII и X клас'), {7, 10})
        self.assertEqual(grade_numbers('8 – 12 клас'), set(range(8, 13)))
        self.assertIsNone(grade_numbers(''))

    def test_only_the_schools_grades(self):
        spring = for_school(CalendarItem('vacation', 'Пролетна ваканция', date(2027, 4, 3), date(2027, 4, 11), 'І – ХІ клас'))
        self.assertEqual(spring.grades, 'VIII – XI клас')
        self.assertFalse(spring.whole_school)
        christmas = for_school(CalendarItem('vacation', 'Коледна ваканция', date(2026, 12, 24), date(2027, 1, 3)))
        self.assertEqual(christmas.grades, 'VIII – XII клас')
        self.assertTrue(christmas.whole_school)
        self.assertIsNone(for_school(CalendarItem('vacation', 'X', date(2027, 7, 1), date(2027, 7, 2), 'V – VІ клас')))
        exam = for_school(CalendarItem('non_school_day', 'НВО (VII и X клас)', date(2027, 6, 21), date(2027, 6, 21), 'VII и X клас'))
        self.assertEqual((exam.grades, exam.title), ('X клас', 'НВО (X клас)'))


class MonPageTests(TestCase):
    def setUp(self):
        self.block = extract_calendar_block(MON_HTML)
        self.items = parse_items(ai_answer().text)

    def test_block_year_and_order(self):
        self.assertTrue(self.block.startswith('Ваканции и неучебни дни за учебната'))
        self.assertNotIn('Национален дворец', self.block)
        self.assertNotIn('var x', self.block)
        self.assertEqual(school_year_of(self.block), '2026/2027')
        self.assertEqual(order_reference_of(self.block), 'РД09-3345/31.08.2026 г.')

    def test_correct_dates_pass(self):
        self.assertEqual(verify_items(self.items, self.block, '2026/2027'), [])

    def test_date_not_in_text_fails(self):
        items = self.items[:1] + [CalendarItem('vacation', 'Коледна ваканция', date(2026, 12, 23), date(2027, 1, 3))] + self.items[2:]
        problems = verify_items(items, self.block, '2026/2027')
        self.assertTrue(any('23.12.2026' in problem for problem in problems))

    def test_missing_date_fails(self):
        problems = verify_items([item for item in self.items if item.start != date(2027, 5, 25)], self.block, '2026/2027')
        self.assertTrue(any('25.05.2027' in problem for problem in problems))

    def test_bad_answer(self):
        with self.assertRaises(ValueError):
            parse_items('{"items": [{"kind": "vacation", "title": "X", "start": "в края на октомври"}]}')

    def test_dates_as_written_by_mon(self):
        item = parse_items('{"items": [{"kind": "vacation", "title": "Есенна", "start": "31.10.2026 г.", "end": "02.11.2026"}]}')[0]
        self.assertEqual((item.start, item.end), (date(2026, 10, 31), date(2026, 11, 2)))


@override_settings(**AI_KEYS)
class MonImportTests(TestCase):
    def setUp(self):
        self.site_settings = settings_for_calendar()
        self.now = timezone.make_aware(datetime(2026, 9, 2, 10, 0))

    def _check(self, answer=None):
        with patch('blog.ai.client.run_chat') as run_chat:
            run_chat.return_value = answer or ai_answer()
            result = check_mon_page(self.site_settings, now=self.now, fetch=lambda url: MON_HTML)
        return result, run_chat

    def test_import_creates_unpublished_events(self):
        calendar_import, _ = self._check()
        self.assertEqual(calendar_import.status, SchoolCalendarImport.Status.PENDING)
        self.assertEqual(calendar_import.school_year, '2026/2027')
        self.assertEqual(calendar_import.auto_publish_at, self.now + timedelta(days=7))
        self.assertEqual(calendar_import.events.count(), len(MON_ITEMS))
        self.assertFalse(calendar_import.events.filter(published=True).exists())
        spring = calendar_import.events.get(title='Пролетна ваканция (XII клас)')
        self.assertIn('За учителите е работно време', spring.attendees_text)
        self.assertTrue(calendar_import.events.filter(title='Пролетна ваканция (VIII – XI клас)').exists())
        christmas = calendar_import.events.get(title='Коледна ваканция')
        self.assertEqual(christmas.attendees_text, 'Ученици (VIII – XII клас). За учителите е работно време.')
        nvo = calendar_import.events.get(title__contains='НВО по математика')
        self.assertTrue(nvo.attendees_text.startswith('Изпит за X клас.'))
        exam = calendar_import.events.get(title__contains='ДЗИ по български')
        self.assertIn('не се явяват', exam.attendees_text)
        self.assertEqual(bot_messages().count(), 1)

    def test_same_text_is_not_imported_twice(self):
        self._check()
        result, run_chat = self._check()
        self.assertIsNone(result)
        run_chat.assert_not_called()

    def test_wrong_date_needs_review_and_never_publishes_alone(self):
        items = [item for item in MON_ITEMS if item[2] != '2027-05-25']
        calendar_import, _ = self._check(ai_answer(items))
        self.assertEqual(calendar_import.status, SchoolCalendarImport.Status.NEEDS_REVIEW)
        self.assertIsNone(calendar_import.auto_publish_at)
        self.assertEqual(auto_publish_due(self.now + timedelta(days=30)), [])

    def test_auto_publish_after_waiting(self):
        calendar_import, _ = self._check()
        self.assertEqual(auto_publish_due(self.now + timedelta(days=6)), [])
        published = auto_publish_due(self.now + timedelta(days=7, minutes=1))
        self.assertEqual([item.pk for item in published], [calendar_import.pk])
        calendar_import.refresh_from_db()
        self.assertEqual(calendar_import.status, SchoolCalendarImport.Status.PUBLISHED)
        self.assertFalse(calendar_import.events.filter(published=False).exists())
        self.assertFalse(Notification.objects.exists())

    def test_newer_schedule_replaces_older(self):
        old, _ = self._check()
        publish_import(old)
        changed = MON_HTML.replace('25.05.2027 г. – неучебен ден', '24.05.2027 г. – неучебен ден')
        with patch('blog.ai.client.run_chat') as run_chat:
            run_chat.return_value = ai_answer([
                item if item[2] != '2027-05-25' else ('non_school_day', 'Неучебен ден', '2027-05-24', '2027-05-24', '')
                for item in MON_ITEMS
            ])
            new = check_mon_page(self.site_settings, now=self.now, fetch=lambda url: changed)
        self.assertEqual(new.status, SchoolCalendarImport.Status.PENDING)
        publish_import(new)
        old.refresh_from_db()
        self.assertEqual(old.status, SchoolCalendarImport.Status.REPLACED)
        self.assertFalse(old.events.exists())

    def test_reject_deletes_events(self):
        calendar_import, _ = self._check()
        reject_import(calendar_import)
        self.assertFalse(calendar_import.events.exists())
        self.assertEqual(calendar_import.status, SchoolCalendarImport.Status.REJECTED)

    def test_page_checked_once_a_day(self):
        fetch = Mock(return_value=MON_HTML)
        with patch('blog.ai.client.run_chat', return_value=ai_answer()):
            run_school_calendar(self.site_settings, now=self.now, fetch=fetch)
            run_school_calendar(self.site_settings, now=self.now + timedelta(hours=2), fetch=fetch)
            self.assertEqual(fetch.call_count, 1)
            run_school_calendar(self.site_settings, now=self.now + timedelta(hours=2), fetch=fetch, force=True)
            run_school_calendar(self.site_settings, now=self.now + timedelta(hours=23), fetch=fetch)
        self.assertEqual(fetch.call_count, 3)

    def test_switched_off(self):
        site_settings = settings_for_calendar(enable_ai_school_calendar=False, enable_school_holidays=False, enable_school_observances=False)
        fetch = Mock(return_value=MON_HTML)
        report = run_school_calendar(site_settings, now=self.now, fetch=fetch)
        fetch.assert_not_called()
        self.assertEqual(report['holidays'], 0)
        self.assertFalse(Event.objects.exists())

    def test_assistant_finds_the_named_vacation(self):
        calendar_import, _ = self._check()
        publish_import(calendar_import)
        create_holiday_events(date(2026, 9, 2))
        with patch('django.utils.timezone.now', return_value=self.now):
            answer = match_builtin(AskContext('кога е коледната ваканция', today=date(2026, 9, 2)))
        self.assertIn('Коледна ваканция', answer.text)


@override_settings(CF_ACCOUNT_ID='', CF_API_TOKEN='')
class MonWithoutKeysTests(TestCase):
    def test_holidays_still_added_without_keys(self):
        site_settings = settings_for_calendar()
        fetch = Mock(return_value=MON_HTML)
        report = run_school_calendar(site_settings, now=timezone.make_aware(datetime(2026, 11, 28, 9, 0)), fetch=fetch)
        fetch.assert_not_called()
        self.assertGreater(report['holidays'], 0)


class CalendarAdminTests(TestCase):
    def setUp(self):
        SiteSettings.objects.get_or_create(pk=1)
        self.admin = User.objects.create_superuser('boss', 'boss@example.com', 'pass-12345')
        self.client.force_login(self.admin)
        block = extract_calendar_block(MON_HTML)
        self.calendar_import = SchoolCalendarImport.objects.create(
            school_year='2026/2027', source_url='https://www.mon.bg/dyasno-menyu/vakantsii/',
            source_text=block, source_hash='x' * 64,
        )

    def test_pages_load(self):
        self.assertEqual(self.client.get('/admin/blog/schoolcalendarimport/').status_code, 200)
        self.assertEqual(self.client.get(f'/admin/blog/schoolcalendarimport/{self.calendar_import.pk}/change/').status_code, 200)
        self.assertEqual(self.client.get('/admin/blog/sitesettings/1/change/').status_code, 200)

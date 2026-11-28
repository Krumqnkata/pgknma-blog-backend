from datetime import date, datetime
from unittest.mock import Mock, patch

import requests
from django.contrib.auth.models import User
from django.test import TestCase, override_settings
from django.utils import timezone

from . import team_chat_bot
from .models import CalendarObservance, Event, Notification, SchoolCalendarImport, SiteSettings, TeamChatMessage
from .school_calendar import block_from_text, check_mon_page, create_observance_events, extract_calendar_block, refresh_observance
from .test_school_calendar import AI_KEYS, MON_HTML, MON_ITEMS, ai_answer, settings_for_calendar

LAST_DAYS = [
    ('last_school_day', 'Последен учебен ден', '2027-05-13', '2027-05-13', 'ХІІ клас'),
    ('last_school_day', 'Последен учебен ден', '2027-06-02', '2027-06-02', 'І – III клас'),
    ('last_school_day', 'Последен учебен ден', '2027-06-16', '2027-06-16', 'IV – VІ клас'),
    ('last_school_day', 'Последен учебен ден', '2027-07-02', '2027-07-02', 'VII – ХІ клас'),
]


class ObservanceRuleTests(TestCase):
    def test_seeded_days_and_dates(self):
        by_title = {observance.title: observance for observance in CalendarObservance.objects.all()}
        self.assertEqual(by_title['Ден на програмиста'].date_in(2026), date(2026, 9, 13))
        self.assertEqual(by_title['Ден на програмиста'].date_in(2028), date(2028, 9, 12))  # leap year
        self.assertEqual(by_title['Ден на безопасния интернет'].date_in(2026), date(2026, 2, 10))
        self.assertEqual(by_title['Ден на Ада Лъвлейс'].date_in(2026), date(2026, 10, 13))
        self.assertEqual(by_title['Международен ден на момичетата в ИКТ'].date_in(2026), date(2026, 4, 23))
        self.assertEqual(by_title['Hour of Code — Седмица на компютърните науки'].date_in(2025), date(2025, 12, 8))
        self.assertEqual(by_title['Hour of Code — Седмица на компютърните науки'].date_in(2026), date(2026, 12, 7))
        self.assertEqual(by_title['Първи учебен ден'].date_in(2024), date(2024, 9, 16))  # Sunday → Monday
        self.assertEqual(by_title['Първи учебен ден'].date_in(2026), date(2026, 9, 15))

    def test_last_weekday_rule(self):
        observance = CalendarObservance(title='Ден на сисадмина', rule='nth_weekday', month=7, weekday=4, nth=-1)
        self.assertEqual(observance.date_in(2026), date(2026, 7, 31))
        self.assertEqual(CalendarObservance(title='X', rule='nth_weekday', month=12, weekday=4, nth=-1).date_in(2026), date(2026, 12, 25))

    def test_validation(self):
        from django.core.exceptions import ValidationError

        with self.assertRaises(ValidationError):
            CalendarObservance(title='X', rule='fixed', month=2, day=30).full_clean()
        with self.assertRaises(ValidationError):
            CalendarObservance(title='X', rule='nth_weekday', month=2).full_clean()


class ObservanceEventTests(TestCase):
    def test_events_once_and_no_notifications(self):
        created = create_observance_events(date(2026, 11, 28))
        self.assertGreater(created, 10)
        week = Event.objects.get(auto_key__startswith=f'observance:{CalendarObservance.objects.get(title__startswith="Hour").pk}:2026')
        self.assertEqual(timezone.localtime(week.start_datetime).date(), date(2026, 12, 7))
        self.assertEqual(timezone.localtime(week.end_datetime).date(), date(2026, 12, 13))
        self.assertIn('не е почивен ден', week.description)
        self.assertEqual(week.category, 'Academic')
        self.assertNotEqual(week.category, 'Holiday')
        self.assertFalse(Notification.objects.exists())
        self.assertEqual(create_observance_events(date(2026, 11, 28)), 0)

    def test_editing_moves_the_upcoming_event(self):
        create_observance_events(date(2026, 11, 28))
        teacher = CalendarObservance.objects.get(title='Световен ден на учителя')
        teacher.day = 6
        teacher.save()
        with patch('django.utils.timezone.localdate', return_value=date(2026, 11, 28)):
            refresh_observance(teacher, today=date(2026, 11, 28))
        event = Event.objects.get(auto_key=f'observance:{teacher.pk}:2027')
        self.assertEqual(timezone.localtime(event.start_datetime).date(), date(2027, 10, 6))

    def test_switching_off_removes_upcoming(self):
        create_observance_events(date(2026, 11, 28))
        baba_marta = CalendarObservance.objects.get(title='Баба Марта')
        baba_marta.is_active = False
        baba_marta.save()
        refresh_observance(baba_marta, today=date(2026, 11, 28))
        self.assertFalse(Event.objects.filter(auto_key__startswith=f'observance:{baba_marta.pk}:').exists())


class HandMadeDuplicateTests(TestCase):
    def _manual(self, title, start, end, category='Holiday'):
        return Event.objects.create(
            title=title, category=category, location='ПГКНМА', description='.', attendees_text='8-12 клас; Учители',
            start_datetime=timezone.make_aware(datetime.combine(start, datetime.min.time())),
            end_datetime=timezone.make_aware(datetime.combine(end, datetime.max.time().replace(microsecond=0))),
        )

    def test_hand_made_new_year_over_two_days_wins(self):
        from .school_calendar import create_holiday_events

        create_holiday_events(date(2026, 11, 28))
        self.assertTrue(Event.objects.filter(auto_key='holiday:2027-01-01').exists())
        self._manual('Нова година', date(2026, 12, 31), date(2027, 1, 1))  # typed in later, 31.12–01.01
        create_holiday_events(date(2026, 11, 28))
        self.assertFalse(Event.objects.filter(auto_key='holiday:2027-01-01').exists())
        self.assertEqual(Event.objects.filter(title='Нова година').count(), 1)

    def test_vacation_does_not_hide_christmas(self):
        from .school_calendar import create_holiday_events

        self._manual('Коледна ваканция', date(2026, 12, 24), date(2027, 1, 3))
        create_holiday_events(date(2026, 11, 28))
        self.assertTrue(Event.objects.filter(auto_key='holiday:2026-christmas').exists())

    def test_hand_made_observance_is_not_doubled(self):
        self._manual('Ден на програмиста', date(2027, 9, 13), date(2027, 9, 13), category='Academic')
        create_observance_events(date(2026, 11, 28))
        self.assertEqual(Event.objects.filter(title='Ден на програмиста').count(), 1)


@override_settings(**AI_KEYS)
class LastSchoolDayAndPasteTests(TestCase):
    def setUp(self):
        self.site_settings = settings_for_calendar()
        self.now = timezone.make_aware(datetime(2026, 9, 2, 10, 0))

    def test_last_school_day_for_the_schools_grades(self):
        with patch('blog.ai.client.run_chat', return_value=ai_answer(MON_ITEMS + LAST_DAYS)):
            calendar_import = check_mon_page(self.site_settings, now=self.now, fetch=lambda url: MON_HTML)
        self.assertEqual(calendar_import.status, SchoolCalendarImport.Status.PENDING, calendar_import.verification_note)
        last_days = calendar_import.events.filter(title__startswith='Последен учебен ден').order_by('start_datetime')
        self.assertEqual([event.title for event in last_days], ['Последен учебен ден (XII клас)', 'Последен учебен ден (VIII – XI клас)'])
        self.assertTrue(all(event.category == 'Academic' for event in last_days))

    def test_grades_come_from_the_mon_text_not_the_ai(self):
        forgetful = [(kind, title, start, end, '') for kind, title, start, end, _ in MON_ITEMS + LAST_DAYS]
        with patch('blog.ai.client.run_chat', return_value=ai_answer(forgetful)):
            calendar_import = check_mon_page(self.site_settings, now=self.now, fetch=lambda url: MON_HTML)
        titles = set(calendar_import.events.values_list('title', flat=True))
        self.assertIn('Пролетна ваканция (VIII – XI клас)', titles)
        self.assertIn('Пролетна ваканция (XII клас)', titles)
        self.assertIn('Последен учебен ден (VIII – XI клас)', titles)
        self.assertEqual(calendar_import.events.filter(title__startswith='Последен учебен ден').count(), 2)

    def test_same_school_group_is_not_doubled(self):
        both = LAST_DAYS + [('last_school_day', 'Последен учебен ден', '2027-07-02', '2027-07-02', 'V – VІ клас')]
        with patch('blog.ai.client.run_chat', return_value=ai_answer(MON_ITEMS + both)):
            calendar_import = check_mon_page(self.site_settings, now=self.now, fetch=lambda url: MON_HTML)
        self.assertEqual(calendar_import.events.filter(title='Последен учебен ден (VIII – XI клас)').count(), 1)

    def test_blocked_page_warns_the_team_once(self):
        def blocked(url):
            raise requests.HTTPError('403 Client Error: Forbidden')

        self.assertIsNone(check_mon_page(self.site_settings, now=self.now, fetch=blocked))
        check_mon_page(self.site_settings, now=self.now, fetch=blocked)
        messages = TeamChatMessage.objects.filter(author_name=team_chat_bot.BOT_NAME, text__contains='не успя да прочете')
        self.assertEqual(messages.count(), 1)

    def test_pasted_text_is_read_like_the_page(self):
        block = extract_calendar_block(MON_HTML)
        pasted = 'Меню Начало\n' + block.replace(' – ', '\n– ') + '\nНационален дворец на децата'
        self.assertEqual(block_from_text(pasted), block_from_text(block))

    def test_admin_paste_form_creates_the_import(self):
        admin_user = User.objects.create_superuser('boss', 'boss@example.com', 'pass-12345')
        self.client.force_login(admin_user)
        self.assertEqual(self.client.get('/admin/blog/schoolcalendarimport/add/').status_code, 200)
        with patch('blog.ai.client.run_chat', return_value=ai_answer()):
            response = self.client.post('/admin/blog/schoolcalendarimport/add/', {'pasted_text': extract_calendar_block(MON_HTML)})
        self.assertEqual(response.status_code, 302, response.content.decode()[:500])
        calendar_import = SchoolCalendarImport.objects.get()
        self.assertEqual(calendar_import.school_year, '2026/2027')
        self.assertEqual(calendar_import.status, SchoolCalendarImport.Status.PENDING)
        self.assertEqual(calendar_import.events.count(), len(MON_ITEMS))
        with patch('blog.ai.client.run_chat', return_value=ai_answer()) as run_chat:
            again = self.client.post('/admin/blog/schoolcalendarimport/add/', {'pasted_text': extract_calendar_block(MON_HTML)})
        self.assertContains(again, 'вече е внесен')
        run_chat.assert_not_called()

    def test_admin_paste_form_rejects_text_without_dates(self):
        admin_user = User.objects.create_superuser('boss', 'boss@example.com', 'pass-12345')
        self.client.force_login(admin_user)
        response = self.client.post('/admin/blog/schoolcalendarimport/add/', {'pasted_text': 'някакъв текст'})
        self.assertContains(response, 'няма дати')

    def test_observance_admin(self):
        SiteSettings.objects.get_or_create(pk=1)
        admin_user = User.objects.create_superuser('boss', 'boss@example.com', 'pass-12345')
        self.client.force_login(admin_user)
        self.assertEqual(self.client.get('/admin/blog/calendarobservance/').status_code, 200)
        programmer = CalendarObservance.objects.get(title='Ден на програмиста')
        self.assertEqual(self.client.get(f'/admin/blog/calendarobservance/{programmer.pk}/change/').status_code, 200)

"""„Състояние на системата“ on the admin start page."""

from datetime import timedelta
from unittest.mock import patch

from django.contrib.auth.models import Group, User
from django.test import TestCase, override_settings
from django.urls import reverse
from django.utils import timezone

from . import system_status
from .models import AIProvider, PersonalDataCleanupRun, PostVideo, SiteSettings

AI_KEYS = {'CF_ACCOUNT_ID': 'test-account', 'CF_API_TOKEN': 'test-token'}


class SystemStatusTests(TestCase):
    def setUp(self):
        self.now = timezone.now()
        SiteSettings.objects.update_or_create(pk=1, defaults={
            'enable_ai': True, 'ai_tasks_last_run_at': self.now, 'notifications_last_run_at': self.now,
        })
        PersonalDataCleanupRun.objects.create(
            retention_days=90, cutoff_at=self.now, status=PersonalDataCleanupRun.STATUS_SUCCEEDED,
        )

    def rows(self):
        return {item['label']: item for group in system_status.collect() for item in group['rows']}

    @override_settings(**AI_KEYS, RESEND_API_KEY='test')
    def test_everything_fine(self):
        AIProvider.objects.filter(kind='cloudflare').update(last_success_at=self.now)
        groups = system_status.collect()
        self.assertEqual(system_status.headline(groups)['text'], 'Всичко работи.')
        rows = self.rows()
        for label in ('Уеб сървър', 'База данни', 'Кеш', 'Диск', 'Версии', 'Обработка на видеа', 'Cloudflare Workers AI'):
            self.assertIn(label, rows)
        self.assertIn('0 от 70', rows['ИИ асистент']['text'])

    def test_problems_are_named(self):
        PersonalDataCleanupRun.objects.create(
            retention_days=90, cutoff_at=self.now, status=PersonalDataCleanupRun.STATUS_FAILED,
        )
        PostVideo.objects.create(status=PostVideo.Status.FAILED)
        rows = self.rows()
        self.assertEqual(rows['Обработка на видеа']['tone'], 'warn')
        self.assertIn('завърши с грешка', rows['Таймер за изтриване на стари лични данни (всяка нощ)']['text'])
        self.assertIn('няма работещ модел', rows['ИИ']['text'])  # no keys in the tests
        self.assertIn('Обработка на видеа', system_status.headline(system_status.collect())['text'])

    @override_settings(**AI_KEYS)
    def test_last_error_of_the_provider_is_shown_until_it_works_again(self):
        provider = AIProvider.objects.filter(kind='cloudflare')
        provider.update(
            last_success_at=self.now - timedelta(hours=1), last_error_at=self.now, last_error='Лимитът е изчерпан.',
        )
        self.assertIn('Лимитът е изчерпан.', self.rows()['Cloudflare Workers AI']['text'])
        provider.update(last_success_at=self.now + timedelta(seconds=1))
        self.assertEqual(self.rows()['Cloudflare Workers AI']['tone'], 'ok')

    def test_a_broken_check_does_not_break_the_page(self):
        with patch('blog.system_status.shutil.disk_usage', side_effect=OSError), self.assertLogs('blog.system_status', 'ERROR'):
            self.assertEqual(self.rows()['disk']['tone'], 'warn')

    def test_only_people_who_manage_the_site_see_it(self):
        author = User.objects.create_user('author', password='x', is_staff=True)
        author.groups.add(Group.objects.get(name='Автори'))
        self.client.force_login(author)
        self.assertNotContains(self.client.get(reverse('admin:index')), 'Състояние на системата')

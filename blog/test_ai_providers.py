"""AI providers from the admin: requests, keys, the choice of a model, and the freer assistant."""

import importlib
from datetime import date, datetime, timedelta
from types import SimpleNamespace
from unittest.mock import Mock, patch

import requests
from django.apps import apps
from django.contrib.auth.models import Group, User
from django.test import SimpleTestCase, TestCase, override_settings
from django.urls import reverse
from django.utils import timezone

from .ai import config
from .ai.assistant import answer_question, plain_text
from .ai.client import AIQuotaExceeded, AIUnavailable, run_chat
from .ai.intents import AskContext, match_builtin
from .ai.text import fix_weekdays
from .ai.secrets import decrypt, encrypt
from .models import AIModel, AIProvider, AssistantUnansweredQuestion, Event, ScheduleEntry, SiteSettings
from .test_ai_assistant import AI_KEYS, enable_assistant, fake_cloudflare

MESSAGES = [{'role': 'system', 'content': 'Правила'}, {'role': 'user', 'content': 'Въпрос'}]


def reply(status=200, body=None):
    response = Mock(status_code=status)
    response.json.return_value = body if body is not None else {'choices': [{'message': {'content': 'Здравей!'}}]}
    return response


def turn_on(name, **changes):
    provider = AIProvider.objects.get(name=name)
    provider.is_active, provider.api_key_encrypted = True, encrypt('sk-secret')
    for field, value in changes.items():
        setattr(provider, field, value)
    provider.save()
    return provider


class OpenAICompatibleTests(TestCase):
    def setUp(self):
        self.provider = turn_on('Mistral AI')
        self.model = self.provider.models.get()

    def ask(self, *responses):
        # The body is changed between the attempts, so each one is copied.
        self.sent = []

        def post(url, json=None, **kwargs):
            self.sent.append((url, dict(json), kwargs))
            answer = responses[min(len(self.sent), len(responses)) - 1]
            if isinstance(answer, Exception):
                raise answer
            return answer

        with patch('blog.ai.client.requests.post', side_effect=post):
            return run_chat(model=self.model, messages=MESSAGES, max_tokens=100)

    def test_request_and_answer(self):
        self.assertEqual(self.ask(reply()).text, 'Здравей!')
        url, body, options = self.sent[0]
        self.assertEqual(url, 'https://api.mistral.ai/v1/chat/completions')
        self.assertEqual((body['model'], body['max_tokens']), ('mistral-small-latest', 100))
        self.assertEqual(options['headers']['Authorization'], 'Bearer sk-secret')
        self.assertFalse(options['allow_redirects'])
        self.provider.refresh_from_db()
        self.assertIsNotNone(self.provider.last_success_at)

    def test_options_the_model_refuses_are_changed(self):
        self.ask(
            reply(400, {'error': {'message': "Unsupported parameter: 'max_tokens'. Use 'max_completion_tokens'."}}),
            reply(400, {'error': {'message': "Unsupported value: 'temperature'"}}),
            reply(),
        )
        body = self.sent[-1][1]
        self.assertNotIn('max_tokens', body)
        self.assertNotIn('temperature', body)
        self.assertGreater(body['max_completion_tokens'], 100)

    def test_errors_are_typed_and_remembered(self):
        for response, error in (
            (reply(401, {}), AIUnavailable), (reply(404, {}), AIUnavailable), (reply(500, {}), AIUnavailable),
            (reply(429, {}), AIQuotaExceeded), (reply(402, {}), AIQuotaExceeded),
            (reply(302, {}), AIUnavailable), (requests.ConnectionError(), AIUnavailable),
            (reply(200, {'choices': []}), AIUnavailable),
        ):
            with self.subTest(error=error), patch('blog.ai.client.logger'), self.assertRaises(error):
                self.ask(response)
        self.provider.refresh_from_db()
        self.assertIn('празен отговор', self.provider.last_error)

    def test_provider_that_is_off_is_never_called(self):
        AIProvider.objects.filter(pk=self.provider.pk).update(is_active=False)
        self.model = AIModel.objects.get(pk=self.model.pk)
        with self.assertRaises(AIUnavailable):
            self.ask(reply())
        self.assertEqual(self.sent, [])


class AnthropicTests(TestCase):
    def ask(self, **response):
        model = turn_on('Anthropic (Claude)').models.get(model_id='claude-haiku-5-5')
        answer = SimpleNamespace(**{
            'stop_reason': 'end_turn', 'content': [
                SimpleNamespace(type='thinking', thinking=''), SimpleNamespace(type='text', text='Здравей!'),
            ], 'usage': SimpleNamespace(input_tokens=5, output_tokens=7), **response,
        })
        with patch('anthropic.Anthropic') as client:
            client.return_value.messages.create.return_value = answer
            result = run_chat(
                model=model, max_tokens=100,
                messages=[MESSAGES[0], {'role': 'assistant', 'content': 'Стара реплика'}, MESSAGES[1]],
            )
        self.sent = client.return_value.messages.create.call_args.kwargs
        return result

    def test_request_and_answer(self):
        self.assertEqual(self.ask().text, 'Здравей!')
        self.assertEqual(self.sent['system'], 'Правила')
        self.assertEqual(self.sent['messages'], [MESSAGES[1]])
        self.assertNotIn('temperature', self.sent)

    def test_refusal_is_not_an_answer(self):
        with self.assertRaises(AIUnavailable):
            self.ask(stop_reason='refusal', content=[])


class ProviderAdminTests(TestCase):
    def setUp(self):
        self.client.force_login(User.objects.create_superuser('admin', 'a@example.com', 'x'))
        self.provider = AIProvider.objects.get(name='Groq')
        self.url = reverse('admin:blog_aiprovider_change', args=[self.provider.pk])

    def save(self, **changes):
        model = self.provider.models.get()
        return self.client.post(self.url, {
            'name': 'Groq', 'kind': 'openai', 'base_url': 'https://api.groq.com/openai/v1', 'account_id': '',
            'note': '', 'api_key': '', 'models-TOTAL_FORMS': 1, 'models-INITIAL_FORMS': 1,
            'models-0-id': model.pk, 'models-0-provider': self.provider.pk, 'models-0-label': model.label,
            'models-0-model_id': model.model_id, 'models-0-note': '', **changes,
        })

    def test_key_is_encrypted_never_shown_and_kept_when_left_empty(self):
        self.assertEqual(self.save(api_key='gsk-very-secret', is_active='on').status_code, 302)
        self.provider.refresh_from_db()
        self.assertNotIn('gsk-very-secret', self.provider.api_key_encrypted)
        self.assertEqual(self.provider.api_key, 'gsk-very-secret')
        page = self.client.get(self.url)
        self.assertNotContains(page, 'gsk-very-secret')
        self.assertNotContains(page, self.provider.api_key_encrypted)
        self.assertEqual(self.save(is_active='on', note='Бележка').status_code, 302)
        self.provider.refresh_from_db()
        self.assertEqual(self.provider.api_key, 'gsk-very-secret')

    def test_the_key_never_goes_to_a_new_address_by_itself(self):
        self.save(api_key='gsk-very-secret', is_active='on')
        self.assertContains(self.save(base_url='https://evil.example/v1', is_active='on'), 'въведете ключа отново')
        self.provider.refresh_from_db()
        self.assertEqual(self.provider.base_url, 'https://api.groq.com/openai/v1')

    def test_unsafe_addresses_and_missing_key_are_refused(self):
        for address in ('http://api.example.com/v1', 'https://192.168.1.10/v1', 'https://intranet/v1'):
            with self.subTest(address=address):
                self.assertEqual(self.save(base_url=address, api_key='x').status_code, 200)
        self.assertContains(self.save(is_active='on'), 'Първо въведете ключа')

    def test_save_and_test_shows_the_answer_of_the_model(self):
        with patch('blog.ai.client.requests.post', return_value=reply()) as post:
            response = self.save(api_key='gsk-very-secret', blog_aiprovider_save_and_test='1')
            page = self.client.get(response.url)
        post.assert_called_once()
        self.assertContains(page, 'отговори за')
        with patch('blog.ai.client.requests.post', return_value=reply(401, {})), patch('blog.ai.client.logger'):
            page = self.client.get(self.save(blog_aiprovider_save_and_test='1').url)
        self.assertContains(page, 'не приема ключа')

    def test_settings_offer_only_usable_models(self):
        turn_on('OpenAI')
        page = self.client.get(reverse('admin:blog_sitesettings_change', args=[SiteSettings.objects.get_or_create(pk=1)[0].pk]))
        fields = page.context['adminform'].form.fields
        public = {str(item) for item in fields['ai_public_model'].queryset}
        assistant = {str(item) for item in fields['ai_assistant_model'].queryset}
        self.assertIn('GPT-6 Luna · OpenAI', public)
        self.assertNotIn('GPT-6 Luna · OpenAI', assistant)  # not allowed for text from students
        self.assertNotIn('Claude Opus 5.6 · Anthropic (Claude)', public)  # off
        self.assertEqual(fields['ai_assistant_model'].empty_label, 'Препоръчителен: GPT-OSS 120B')

    def test_only_site_managers_open_it(self):
        author = User.objects.create_user('author', password='x', is_staff=True)
        author.groups.add(Group.objects.get(name='Автори'))
        self.client.force_login(author)
        self.assertEqual(self.client.get(self.url).status_code, 403)
        self.assertTrue(Group.objects.get(name='Управление на сайта').permissions.filter(codename='change_aiprovider').exists())


class SecretsTests(SimpleTestCase):
    def test_round_trip_and_changed_secret_key(self):
        stored = encrypt('ключ')
        self.assertEqual(decrypt(stored), 'ключ')
        with override_settings(SECRET_KEY='another'):
            self.assertEqual(decrypt(stored), '')
        self.assertEqual((encrypt(''), decrypt('')), ('', ''))


class MigrationTests(TestCase):
    def test_existing_roles_get_the_new_permissions(self):
        """Groups made before this version do not have them."""
        editors, managers = Group.objects.get(name='Редактори'), Group.objects.get(name='Управление на сайта')
        for group in (editors, managers):
            group.permissions.remove(*group.permissions.filter(content_type__model__in=('postvideo', 'aiprovider', 'aimodel')))
        importlib.import_module('blog.migrations.0094_seed_ai_providers').grant(apps, None)
        self.assertTrue(editors.permissions.filter(codename='add_postvideo').exists())
        self.assertTrue(managers.permissions.filter(codename='change_aimodel').exists())
        self.assertFalse(editors.permissions.filter(codename='change_aiprovider').exists())


@override_settings(**AI_KEYS)
class FreeAssistantTests(TestCase):
    def setUp(self):
        self.site_settings = enable_assistant()
        now = timezone.now()
        Event.objects.create(
            title='Коледен концерт', start_datetime=now + timedelta(days=3), location='Актова зала',
            description='-', attendees_text='Всички',
        )

    def ask(self, question, answer='Концертът е след три дни.', **options):
        fake, self.calls = fake_cloudflare(answer)
        with patch('blog.ai.client.requests.post', side_effect=fake):
            return answer_question(question, site_settings=self.site_settings, **options)

    def test_ready_answer_is_a_fact_for_the_ai(self):
        result = self.ask('Какви събития предстоят?')
        self.assertEqual((result.answer_source, result.answer), ('ai', 'Концертът е след три дни.'))
        prompt = self.calls['chat'][0]['messages'][-1]['content']
        self.assertIn('Коледен концерт', prompt)
        self.assertIn('Днес е', prompt)
        self.assertIn('/events', [source['url'] for source in result.sources])

    def test_ready_answer_is_used_when_the_ai_fails_or_the_limit_is_reached(self):
        failing = Mock(status_code=500)
        failing.json.return_value = {'success': False}
        released = []
        with patch('blog.ai.client.requests.post', return_value=failing), patch('blog.ai.client.logger'):
            result = answer_question(
                'Какви събития предстоят?', site_settings=self.site_settings,
                reserve_ai=lambda: True, release_ai=lambda: released.append(1),
            )
        self.assertEqual((result.answer_source, released), ('rule', [1]))
        self.assertIn('Коледен концерт', result.answer)
        self.assertEqual(self.ask('Какви събития предстоят?', reserve_ai=lambda: False).answer_source, 'rule')

    def test_rules_first_keeps_the_old_order(self):
        self.site_settings.ai_assistant_mode = SiteSettings.AssistantMode.RULES_FIRST
        self.assertEqual(self.ask('Какви събития предстоят?').answer_source, 'rule')
        self.assertEqual(self.calls['chat'], [])

    def test_other_topics_are_declined_and_not_logged(self):
        result = self.ask('Напиши ми код на Python', 'Помагам само за училището и сайта. [[ДРУГА_ТЕМА]]')
        self.assertEqual((result.answer, result.sources), ('Помагам само за училището и сайта.', []))
        self.assertFalse(AssistantUnansweredQuestion.objects.exists())

    def test_instructions_history_and_short_follow_up(self):
        self.site_settings.ai_assistant_instructions = 'Обръщай се на „ти“.'
        self.ask('а кога?', history=[
            {'role': 'user', 'content': 'Кога е концертът?'}, {'role': 'assistant', 'content': 'Скоро.'},
        ])
        messages = self.calls['chat'][0]['messages']
        self.assertIn('Обръщай се на „ти“.', messages[0]['content'])
        self.assertEqual([item['role'] for item in messages], ['system', 'user', 'assistant', 'user'])

    def test_only_the_pages_the_answer_used_are_shown(self):
        result = self.ask('Какви събития предстоят?', 'Концертът е скоро.\n[[ИЗТОЧНИК: /events, https://evil.example/x]]')
        self.assertEqual(result.answer, 'Концертът е скоро.')
        self.assertEqual([source['url'] for source in result.sources], ['/events'])

    def test_first_school_day_skips_weekends_and_other_days_off(self):
        def day_off(title, first, last):
            Event.objects.create(
                title=title, start_datetime=timezone.make_aware(first), end_datetime=timezone.make_aware(last),
                category='Holiday', location='-', description='-', attendees_text='Всички',
            )
        year = timezone.localdate().year + 1
        monday = datetime(year, 3, 1)
        monday += timedelta(days=-monday.weekday() % 7)
        day_off('Ваканция', monday, monday + timedelta(days=5))  # up to Friday
        day_off('Почивен ден', monday + timedelta(days=7), monday + timedelta(days=8))
        self.ask('Кога свършва ваканцията?')
        prompt = self.calls['chat'][0]['messages'][-1]['content']
        self.assertIn(f'първи учебен ден след нея: вторник, {monday + timedelta(days=8):%d.%m.%Y}', prompt)

    def test_question_about_the_class_is_not_about_the_ranking(self):
        self.assertIsNone(match_builtin(AskContext('Тормозят ме в клас', site_settings=self.site_settings)))
        self.assertEqual(match_builtin(AskContext('Кой води в класацията?', site_settings=self.site_settings)).key, 'leaderboard')

    def test_wrong_weekdays_are_corrected(self):
        today = date(2026, 12, 24)
        self.assertEqual(
            fix_weekdays('От понеделник, 30 януари 2027 до сряда, 02.02.2027. Понеделник, 4 януари е учебен.', today),
            'От събота, 30 януари 2027 до вторник, 02.02.2027. Понеделник, 4 януари е учебен.',
        )
        self.assertEqual(fix_weekdays('В петък имаш 7 часа, а в сряда 31 февруари няма.', today),
                         'В петък имаш 7 часа, а в сряда 31 февруари няма.')

    def test_forgotten_marker_still_logs_the_question(self):
        result = self.ask('Колко ученици има?', 'Броят на учениците не е посочен в сайта. Пишете на /contact.')
        self.assertEqual([source['url'] for source in result.sources], ['/contact'])
        self.assertTrue(AssistantUnansweredQuestion.objects.filter(question='Колко ученици има?').exists())

    def test_question_about_levels_gets_the_rules_and_the_own_progress(self):
        pupil = User.objects.create_user('maria', password='x')
        self.ask('Как да стигна следващото ниво?', user=pupil)
        prompt = self.calls['chat'][0]['messages'][-1]['content']
        self.assertIn('Точки се печелят за', prompt)
        self.assertIn('Потребителско име: maria', prompt)
        self.ask('Как се вдига ниво?', user=pupil)
        self.assertNotIn('maria', self.calls['chat'][0]['messages'][-1]['content'])

    def test_empty_lessons_are_left_out_of_the_timetable(self):
        ScheduleEntry.objects.create(class_name='11Б', lesson_number=1, friday='Математика')
        ScheduleEntry.objects.create(class_name='11Б', lesson_number=2, friday='-')
        self.ask('Каква е програмата на 11б в петък?')
        prompt = self.calls['chat'][0]['messages'][-1]['content']
        self.assertIn('петък: 1. Математика\n', prompt)
        self.assertNotIn('2. час', prompt)

    def test_student_text_needs_an_allowed_provider(self):
        openai = turn_on('OpenAI')
        self.site_settings.ai_assistant_model = openai.models.get()
        self.assertFalse(config.assistant_ai_enabled(self.site_settings))
        openai.student_text_allowed = True
        openai.save()
        self.site_settings.ai_assistant_model = openai.models.get()
        self.assertTrue(config.assistant_ai_enabled(self.site_settings))


class PlainTextTests(SimpleTestCase):
    def test_markdown_is_removed(self):
        self.assertEqual(
            plain_text('## Програма\n**Понеделник**\n- Математика\n* БЕЛ\n\n\n\n| Ден | Час |\n|---|---|\n| Вторник | 2 |'),
            'Програма\nПонеделник\n• Математика\n• БЕЛ\n\nДен — Час\nВторник — 2',
        )

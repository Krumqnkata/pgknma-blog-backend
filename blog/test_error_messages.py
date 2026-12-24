"""Everything that goes wrong is explained in Bulgarian, also after a library update."""

import re
from pathlib import Path
from unittest.mock import Mock, patch

from django import forms
from django.conf import settings
from django.contrib.auth import password_validation
from django.contrib.auth.models import User
from django.core import validators
from django.core.cache import cache
from django.core.exceptions import ValidationError
from django.template.loader import render_to_string
from django.test import Client, SimpleTestCase, TestCase, override_settings
from rest_framework import exceptions, serializers
from rest_framework_simplejwt import exceptions as jwt_exceptions
from rest_framework_simplejwt.serializers import TokenObtainSerializer

from .api_errors import exception_handler, wait_text
from .management.commands.compile_admin_translations import parse_po
from .models import UserProfile

CYRILLIC = re.compile('[а-яА-Я]')


def subclasses(cls):
    for child in cls.__subclasses__():
        yield child
        yield from subclasses(child)


class LibraryTextTests(SimpleTestCase):
    """A new version of a library can bring a new English text: add it to locale/bg."""

    def assertBulgarian(self, text, where):
        self.assertRegex(str(text), CYRILLIC, f'{where}: добавете превод в locale/bg/LC_MESSAGES/django.po')

    def test_api_fields(self):
        for field in {serializers.Field, *subclasses(serializers.Field)}:
            if not field.__module__.startswith('rest_framework.'):
                continue
            for key, text in getattr(field, 'default_error_messages', {}).items():
                # Only for addresses instead of numbers, which this API does not use.
                if key not in ('no_match', 'incorrect_match', 'invalid_unicode'):
                    self.assertBulgarian(text, f'{field.__name__}.{key}')

    def test_api_and_session_exceptions(self):
        for error in {*subclasses(exceptions.APIException), *subclasses(jwt_exceptions.DetailDictMixin)}:
            if error.__module__.startswith('rest_framework') and hasattr(error, 'default_detail'):
                self.assertBulgarian(error.default_detail, error.__name__)
        self.assertBulgarian(TokenObtainSerializer.default_error_messages['no_active_account'], 'login')

    def test_form_fields_and_validators(self):
        for field in {forms.Field, *subclasses(forms.Field)}:
            if field.__module__.startswith('django.'):
                for key, text in getattr(field, 'default_error_messages', {}).items():
                    if key in ('max_length', 'min_length') and not str(text):
                        continue  # plural: its text exists only with a number
                    self.assertBulgarian(text, f'{field.__name__}.{key}')
        for name, check in vars(validators).items():
            if isinstance(getattr(check, 'message', None), str) or hasattr(getattr(check, 'message', None), '_proxy____args'):
                self.assertBulgarian(check.message, name)

    def test_short_password_uses_the_plural(self):
        with self.assertRaises(ValidationError) as caught:
            password_validation.MinimumLengthValidator(8).validate('123')
        self.assertEqual(caught.exception.messages, ['Паролата е твърде къса. Нужни са поне 8 знака.'])

    def test_compiled_translations_are_up_to_date(self):
        folder = Path(settings.BASE_DIR) / 'locale' / 'bg' / 'LC_MESSAGES'
        compiled = (folder / 'django.mo').read_bytes()
        for text in parse_po((folder / 'django.po').read_text(encoding='utf-8')).values():
            self.assertIn(text.encode(), compiled, 'Пуснете: python manage.py compile_admin_translations')


class ApiErrorTests(TestCase):
    def setUp(self):
        cache.clear()
        self.addCleanup(cache.clear)

    def login(self, **data):
        answer = Mock(json=lambda: {'success': True})
        with patch('blog.serializer.requests.post', return_value=answer):
            return self.client.post('/api/auth/token/', {'captcha_answer': 'x', **data}, 'application/json')

    @override_settings(TURNSTILE_SECRET_KEY='test')
    def test_wrong_password(self):
        user = User.objects.create_user('maria', password='x-Parola-91')
        UserProfile.objects.get_or_create(user=user)
        response = self.login(username='maria', password='greshna')
        self.assertEqual(response.status_code, 401)
        self.assertEqual(response.json()['detail'], 'Грешно потребителско име или парола. Проверете ги и опитайте пак.')
        self.assertEqual(self.login(username='maria').json(), {'password': ['Това поле е задължително.']})

    def test_ended_session(self):
        response = self.client.get('/api/notifications/', HTTP_AUTHORIZATION='Bearer abc')
        self.assertEqual(response.json()['detail'], 'Сесията изтече. Влезте отново.')

    def test_missing_content(self):
        response = self.client.get('/api/posts/999999/')
        self.assertEqual(response.json(), {'detail': 'Съдържанието не е намерено. Може да е изтрито или преместено.'})

    def test_too_many_tries_says_how_long_to_wait(self):
        response = exception_handler(exceptions.Throttled(wait=41.2), {})
        self.assertEqual(
            response.data, {'detail': 'Твърде много опити за кратко време. Опитайте пак след 42 секунди.'},
        )
        self.assertEqual(response.headers['Retry-After'], '42')
        self.assertEqual(
            [wait_text(seconds) for seconds in (0.2, 90, 61 * 60, 23 * 3600)],
            ['след 1 секунда', 'след 2 минути', 'след 61 минути', 'след 23 часа'],
        )


@override_settings(DEBUG=False, ALLOWED_HOSTS=['testserver'], SECURE_SSL_REDIRECT=False)
class ErrorPageTests(TestCase):
    def test_missing_page(self):
        response = self.client.get('/admin/nyama-takava/', follow=True)
        response = response if response.status_code == 404 else self.client.get('/nyama-takava/')
        self.assertContains(response, 'Няма такава страница', status_code=404)

    def test_deleted_post(self):
        self.assertContains(self.client.get('/post/999999'), 'Няма такава страница', status_code=404)

    def test_form_that_was_open_for_too_long(self):
        response = Client(enforce_csrf_checks=True).post('/admin/login/', {'username': 'x', 'password': 'y'})
        self.assertContains(response, 'Формата не беше приета', status_code=403)

    def test_no_access(self):
        user = User.objects.create_user('ekip', password='x', is_staff=True)
        self.client.force_login(user)
        response = self.client.get('/admin/auth/user/')
        self.assertContains(response, 'Нямате достъп до тази страница', status_code=403)
        self.assertContains(response, 'Влезли сте като ekip', status_code=403)

    def test_server_error_page_works_without_context(self):
        self.assertIn('Нещо се счупи при нас', render_to_string('500.html'))
        self.assertIn('Заявката не може да се изпълни', render_to_string('400.html'))

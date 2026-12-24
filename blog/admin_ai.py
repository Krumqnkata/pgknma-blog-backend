"""Admin of the AI providers, their models and the choice of a model per task."""

import time
from ipaddress import ip_address
from urllib.parse import urlsplit

from django import forms
from django.contrib import admin, messages
from django.core.exceptions import ValidationError
from django.utils import timezone
from unfold.admin import ModelAdmin, TabularInline
from unfold.decorators import action as unfold_action
from unfold.widgets import UnfoldAdminPasswordWidget

from .ai import config
from .ai.client import AIError, run_chat
from .ai.secrets import decrypt, encrypt
from .models import AIModel, AIProvider

LOCAL_HOSTS = {'localhost', '127.0.0.1'}
MAX_TESTED_MODELS = 5


def validate_api_address(url):
    """The key is sent to this address: only https, and never to a machine inside the network."""
    parts = urlsplit(url)
    host = parts.hostname or ''
    if host in LOCAL_HOSTS:
        return
    if parts.scheme != 'https':
        raise ValidationError('Адресът трябва да започва с https://, за да не се вижда ключът по пътя.')
    if parts.username or parts.password or parts.query or parts.fragment:
        raise ValidationError('Въведете само адреса, без ключ или параметри в него.')
    try:
        public = ip_address(host).is_global
    except ValueError:
        public = '.' in host
    if not public:
        raise ValidationError('Адресът трябва да е публичен.')


class AIProviderForm(forms.ModelForm):
    api_key = forms.CharField(
        required=False, label='Ключ (API key)', max_length=500, strip=True,
        widget=UnfoldAdminPasswordWidget(attrs={'autocomplete': 'new-password'}),
    )

    class Meta:
        model = AIProvider
        fields = '__all__'

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        field = self.fields.get('api_key')
        if field is None:  # view-only access
            return
        if decrypt(self.instance.api_key_encrypted):
            field.help_text = 'Има записан ключ. Не се показва. Попълнете само ако искате да го смените.'
        elif self.instance.api_key_encrypted:
            field.help_text = 'Записаният ключ не може да се прочете (сменен е SECRET_KEY). Въведете го отново.'
        elif self.instance.kind == AIProvider.Kind.CLOUDFLARE and self.instance.api_key:
            field.help_text = 'Ползва се ключът от настройките на сървъра. Попълнете само ако искате друг.'
        else:
            field.help_text = 'Взима се от сайта на доставчика. Пази се шифрован и след запис не се показва.'

    def clean_base_url(self):
        url = (self.cleaned_data.get('base_url') or '').strip().rstrip('/')
        if url:
            validate_api_address(url)
        return url.removesuffix('/chat/completions')

    def clean(self):
        cleaned = super().clean()
        kind, url = cleaned.get('kind'), cleaned.get('base_url', '')
        if kind == AIProvider.Kind.OPENAI and not url and 'base_url' not in self.errors:
            self.add_error('base_url', 'Въведете адреса на API от документацията на доставчика.')
        saved = self.instance
        if saved.pk and saved.api_key_encrypted and not cleaned.get('api_key'):
            old = AIProvider.objects.get(pk=saved.pk)
            if old.kind != kind or urlsplit(old.base_url).netloc != urlsplit(url).netloc:
                # Otherwise the old key would go to the new address.
                self.add_error('api_key', 'Сменихте доставчика или адреса — въведете ключа отново.')
        if cleaned.get('is_active') and not self.errors:
            has_key = cleaned.get('api_key') or (saved.pk and saved.api_key) or (
                kind == AIProvider.Kind.CLOUDFLARE and AIProvider(kind=kind).api_key
            )
            if not has_key:
                self.add_error('is_active', 'Първо въведете ключа, после включете доставчика.')
        return cleaned

    def save(self, commit=True):
        if self.cleaned_data.get('api_key'):
            self.instance.api_key_encrypted = encrypt(self.cleaned_data['api_key'])
            self.instance.last_error = ''
            self.instance.last_error_at = None
        return super().save(commit)


class AIModelInline(TabularInline):
    model = AIModel
    extra = 0
    fields = ('label', 'model_id', 'note')
    verbose_name = 'Модел'
    verbose_name_plural = 'Модели, които могат да се избират в „Настройки на сайта“'


@admin.register(AIProvider)
class AIProviderAdmin(ModelAdmin):
    form = AIProviderForm
    inlines = (AIModelInline,)
    list_display = ('name', 'state', 'student_text_allowed', 'model_count', 'last_success_at')
    list_filter = ('is_active', 'kind')
    readonly_fields = ('health',)
    actions_submit_line = ('save_and_test',)
    fieldsets = (
        (None, {
            'description': (
                'Доставчикът е фирмата, чийто изкуствен интелект отговаря. 1) Въведете ключа и включете доставчика. '
                '2) Добавете модели. 3) Натиснете „Запиши и провери връзката“. 4) Изберете модела в „Настройки на сайта“. '
                'При платените доставчици сложете и месечен лимит в техния сайт.'
            ),
            'fields': ('name', 'is_active', 'kind', 'api_key', 'base_url', 'account_id'),
        }),
        ('Лични данни', {'fields': ('student_text_allowed',)}),
        ('Състояние', {'fields': ('health', 'note')}),
    )

    @admin.display(description='Състояние')
    def state(self, obj):
        from .admin import status_badge

        if not obj.is_active:
            return status_badge('Изключен', 'muted')
        if not obj.is_configured:
            return status_badge('Липсва ключ', 'warn')
        if obj.last_error_at and (obj.last_success_at is None or obj.last_error_at > obj.last_success_at):
            return status_badge('Последната заявка не успя', 'warn')
        return status_badge('Включен', 'ok')

    @admin.display(description='Модели')
    def model_count(self, obj):
        return obj.models.count()

    @admin.display(description='Последни заявки')
    def health(self, obj):
        def moment(value):
            return timezone.localtime(value).strftime('%d.%m.%Y %H:%M') if value else 'още няма'

        text = f'Последен успешен отговор: {moment(obj.last_success_at)}.'
        if obj.last_error_at:
            text += f' Последна грешка: {moment(obj.last_error_at)} — {obj.last_error}'
        return text

    @unfold_action(description='Запиши и провери връзката', permissions=['test_connection'])
    def save_and_test(self, request, obj):
        # Unfold calls this before the models below are saved, so the test waits for the response.
        request._test_ai_provider = True

    def has_test_connection_permission(self, request, object_id=None):
        return self.has_change_permission(request)

    def response_add(self, request, obj, post_url_continue=None):
        self._test(request, obj)
        return super().response_add(request, obj, post_url_continue)

    def response_change(self, request, obj):
        self._test(request, obj)
        return super().response_change(request, obj)

    def _test(self, request, provider):
        """Ask each model for one short answer and show what happened."""
        if not getattr(request, '_test_ai_provider', False):
            return
        models = list(provider.models.all()[:MAX_TESTED_MODELS])
        if not models:
            self.message_user(request, 'Добавете поне един модел, за да проверите връзката.', messages.WARNING)
        for model in models:
            started = time.monotonic()
            try:
                result = run_chat(
                    model=model, max_tokens=30, even_if_off=True,
                    messages=[{'role': 'user', 'content': 'Отговори само с думите: Връзката работи.'}],
                )
            except AIError as exc:
                self.message_user(request, f'✗ {model.label}: {exc}', messages.ERROR)
            else:
                seconds = f'{time.monotonic() - started:.1f}'.replace('.', ',')
                self.message_user(request, f'✓ {model.label} отговори за {seconds} сек.: „{result.text[:80]}“', messages.SUCCESS)


class AIModelChoiceMixin:
    """The model menus in „Настройки на сайта“: only models that can really be used."""

    _TASKS = {
        'ai_public_model': (config.DEFAULT_PUBLIC_MODEL, False),
        'ai_student_model': (config.DEFAULT_STUDENT_TEXT_MODEL, True),
        'ai_assistant_model': (config.DEFAULT_ASSISTANT_MODEL, True),
    }

    def formfield_for_foreignkey(self, db_field, request, **kwargs):
        task = self._TASKS.get(db_field.name)
        if task is None:
            return super().formfield_for_foreignkey(db_field, request, **kwargs)
        default_id, student_text = task
        usable = AIModel.objects.select_related('provider').filter(provider__is_active=True)
        if student_text:
            usable = usable.filter(provider__student_text_allowed=True)
        kwargs['queryset'] = usable
        field = super().formfield_for_foreignkey(db_field, request, **kwargs)
        recommended = config.default_model(default_id)
        field.empty_label = f'Препоръчителен: {recommended.label}' if recommended else 'Не е избран'
        return field

    @admin.display(description='Кой модел работи в момента')
    def ai_connection_status(self, obj):
        from django.utils.html import format_html_join

        tasks = (
            ('Публично съдържание', config.public_model(obj), False),
            ('Модерация', config.student_text_model(obj), True),
            ('Асистент', config.assistant_model(obj), True),
        )
        rows = []
        for label, model, student_text in tasks:
            if model is None:
                text = '✗ няма избран модел'
            elif config.model_ready(model, student_text=student_text):
                text = f'✓ {model}'
            elif not model.provider.is_active:
                text = f'✗ {model} — доставчикът е изключен'
            elif not model.provider.is_configured:
                text = f'✗ {model} — липсва ключ'
            else:
                text = f'✗ {model} — доставчикът не е разрешен за текст от ученици'
            rows.append((label, text))
        return format_html_join('', '<div>{}: {}</div>', rows)

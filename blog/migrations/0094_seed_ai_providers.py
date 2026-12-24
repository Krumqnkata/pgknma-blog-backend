"""AI providers and models to choose from, the old model choice, and permissions for existing roles."""

from django.db import migrations

GEMMA_4 = '@cf/google/gemma-4-26b-a4b-it'
MISTRAL_SMALL = '@cf/mistralai/mistral-small-3.1-24b-instruct'

# name, kind, address, may get text from students, note, models (label, id, note)
PROVIDERS = (
    ('Cloudflare Workers AI', 'cloudflare', '', True, 'Безплатен до 10 000 неврона на ден.', (
        ('GPT-OSS 120B', '@cf/openai/gpt-oss-120b', 'Най-умният за асистента. Около 100 неврона на отговор.'),
        ('Mistral Small 3.1 24B', MISTRAL_SMALL, 'Добър български, работи при Cloudflare.'),
        ('Gemma 4 26B', GEMMA_4, 'Най-евтин, хубав български. Слаб в сметките.'),
        ('Qwen 3.8 27B', '@cf/qwen/qwen3.8-27b', 'Умен, но по-бавен и харчи повече неврони.'),
    )),
    ('OpenAI', 'openai', 'https://api.openai.com/v1', False, 'Платен. Ключ: platform.openai.com.', (
        ('GPT-6 Luna', 'gpt-6-luna', 'Най-евтиният от новите.'),
    )),
    ('Anthropic (Claude)', 'anthropic', '', False, 'Платен. Ключ: platform.claude.com.', (
        ('Claude Haiku 5.5', 'claude-haiku-5-5', 'Бърз и евтин.'),
        ('Claude Opus 5.6', 'claude-opus-5-6', 'Най-силен, по-скъп.'),
    )),
    ('Mistral AI', 'openai', 'https://api.mistral.ai/v1', False,
     'Европейски. Безплатният план може да обучава модели с текстовете. Ключ: console.mistral.ai.', (
         ('Mistral Small', 'mistral-small-latest', ''),
     )),
    ('Groq', 'openai', 'https://api.groq.com/openai/v1', False, 'Има безплатен план, много бърз. Ключ: console.groq.com.', (
        ('GPT-OSS 120B', 'openai/gpt-oss-120b', ''),
    )),
)


def seed(apps, schema_editor):
    provider_model = apps.get_model('blog', 'AIProvider')
    ai_model = apps.get_model('blog', 'AIModel')
    for name, kind, address, student_text, note, models in PROVIDERS:
        provider, created = provider_model.objects.get_or_create(name=name, defaults={
            'kind': kind, 'base_url': address, 'student_text_allowed': student_text, 'note': note,
            'is_active': kind == 'cloudflare',
        })
        if created:
            for label, model_id, model_note in models:
                ai_model.objects.create(provider=provider, label=label, model_id=model_id, note=model_note)


def keep_choice(apps, schema_editor):
    """An empty choice means „the recommended model“, so only another one is copied."""
    cloudflare = apps.get_model('blog', 'AIProvider').objects.get(name='Cloudflare Workers AI')
    ai_model = apps.get_model('blog', 'AIModel')
    for site_settings in apps.get_model('blog', 'SiteSettings').objects.all():
        for old, new, recommended in (
            ('ai_model_public', 'ai_public_model', GEMMA_4),
            ('ai_model_student_text', 'ai_student_model', MISTRAL_SMALL),
        ):
            chosen = getattr(site_settings, old)
            if chosen and chosen != recommended:
                model, _ = ai_model.objects.get_or_create(
                    provider=cloudflare, model_id=chosen, defaults={'label': chosen.rsplit('/', 1)[-1]},
                )
                setattr(site_settings, new, model)
        site_settings.save()


def restore_choice(apps, schema_editor):
    for site_settings in apps.get_model('blog', 'SiteSettings').objects.all():
        for old, new, recommended in (
            ('ai_model_public', 'ai_public_model', GEMMA_4),
            ('ai_model_student_text', 'ai_student_model', MISTRAL_SMALL),
        ):
            chosen = getattr(site_settings, new)
            setattr(site_settings, old, chosen.model_id if chosen else recommended)
        site_settings.save()


ACTIONS = ('view', 'add', 'change', 'delete')


def grant(apps, schema_editor):
    """Whoever works with the files of a post may work with its videos too;
    whoever manages the site settings may manage the AI providers.

    Django creates the permissions only after all migrations, so they are
    created here with the same names.
    """
    content_type = apps.get_model('contenttypes', 'ContentType')
    permission = apps.get_model('auth', 'Permission')

    def get(model, action):
        verbose = apps.get_model('blog', model)._meta.verbose_name
        kind, _ = content_type.objects.get_or_create(app_label='blog', model=model.lower())
        return permission.objects.get_or_create(
            content_type=kind, codename=f'{action}_{model.lower()}', defaults={'name': f'Can {action} {verbose}'},
        )[0]

    pairs = [(f'{action}_postdocument', [get('PostVideo', action)]) for action in ACTIONS]
    pairs.append(('change_sitesettings', [
        get(model, action) for model in ('AIProvider', 'AIModel') for action in ACTIONS
    ]))
    for source, targets in pairs:
        existing = permission.objects.filter(content_type__app_label='blog', codename=source).first()
        if existing is None:
            continue  # a new database: the roles are created later, already complete
        for group in existing.group_set.all():
            group.permissions.add(*targets)
        for user in existing.user_set.all():
            user.user_permissions.add(*targets)


class Migration(migrations.Migration):

    dependencies = [
        ('blog', '0093_videos_and_ai_providers'),
        ('auth', '0012_alter_user_first_name_max_length'),
        ('contenttypes', '0002_remove_content_type_name'),
    ]

    operations = [
        migrations.RunPython(seed, migrations.RunPython.noop),
        migrations.RunPython(keep_choice, restore_choice),
        migrations.RunPython(grant, migrations.RunPython.noop),
    ]

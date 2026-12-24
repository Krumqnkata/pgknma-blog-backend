import hashlib
import secrets
import uuid
from datetime import date, timedelta
from django.conf import settings
from django.contrib.auth.models import Group, User
from django.contrib.contenttypes.fields import GenericForeignKey, GenericRelation
from django.contrib.contenttypes.models import ContentType
from django.db import models, transaction
from django.db.models import BooleanField
from django.db.models.signals import m2m_changed, post_delete, post_save, pre_delete
from django.dispatch import receiver
from django.utils import timezone
from django.core.exceptions import ValidationError
from django.core.validators import (
    FileExtensionValidator,
    MaxValueValidator,
    MinValueValidator,
)
from .avatars import (
    AVATAR_PRESETS,
    avatar_preset_url,
    profile_avatar_upload_path,
    validate_avatar_upload_size,
)
from .team_chat_storage import team_chat_protected_storage
from .post_images import make_post_image_variants
from .video_storage import protected_video_storage


def team_chat_attachment_upload_path(instance, filename):
    return f'{instance.pk}/image.webp'


def team_chat_attachment_thumbnail_upload_path(instance, filename):
    return f'{instance.pk}/thumbnail.webp'


def calculate_file_sha256(file_obj):
    """Return a content hash without changing the caller's file position."""

    digest = hashlib.sha256()
    was_closed = bool(getattr(file_obj, 'closed', False))
    try:
        original_position = file_obj.tell()
    except (AttributeError, OSError, ValueError):
        original_position = None

    try:
        if hasattr(file_obj, 'seek'):
            file_obj.seek(0)
        if hasattr(file_obj, 'chunks'):
            chunks = file_obj.chunks()
        else:
            chunks = iter(lambda: file_obj.read(1024 * 1024), b'')
        for chunk in chunks:
            digest.update(chunk)
    finally:
        if was_closed and hasattr(file_obj, 'close'):
            file_obj.close()
        elif original_position is not None and hasattr(file_obj, 'seek'):
            try:
                file_obj.seek(original_position)
            except (OSError, ValueError):
                pass

    return digest.hexdigest()

def post_media_upload_path(instance, filename, field_type):
    """
    Build a predictable path for media that belongs to a saved post.

    The admin saves a new post before committing its uploads, so every file is
    stored below ``posts/<post id>/``.  Failing explicitly here prevents a
    future code path from silently bringing back permanent UUID directories.
    """
    post_id = None
    if hasattr(instance, 'post') and instance.post.pk:
        # Instance is a related model (PostImage, PostDocument) with a saved parent post.
        post_id = instance.post.pk
    elif hasattr(instance, 'pk') and instance.pk:
        # Instance is the main Post model and it has been saved.
        post_id = instance.pk

    if post_id is None:
        raise ValueError(
            'The post must be saved before its media files are uploaded.'
        )

    return f'posts/{post_id}/{field_type}/{filename}'


def post_banner_upload_path(instance, filename):
    return post_media_upload_path(instance, filename, 'banner')

def post_gallery_upload_path(instance, filename):
    return post_media_upload_path(instance, filename, 'gallery')

def post_gallery_display_upload_path(instance, filename):
    return post_media_upload_path(instance, filename, 'gallery-display')

def post_gallery_thumbnail_upload_path(instance, filename):
    return post_media_upload_path(instance, filename, 'gallery-thumbnails')

def post_document_upload_path(instance, filename):
    return post_media_upload_path(instance, filename, 'documents')

def meme_upload_path(instance, filename):
    owner = f'user-{instance.user_id}' if instance.user_id else 'anonymous'
    return f'memes/{owner}/{filename}'


def validate_meme_image_size(image):
    """Keep public meme uploads within a reasonable, configurable size."""
    max_size = getattr(settings, 'MAX_MEME_UPLOAD_SIZE', 5 * 1024 * 1024)
    if image and image.size > max_size:
        max_size_mb = max_size / (1024 * 1024)
        raise ValidationError(
            f"Изображението не може да е по-голямо от {max_size_mb:g} MB."
        )


DOCUMENT_EXTENSIONS = (
    'pdf',
    'docx',
    'doc',
    'xlsx',
    'xls',
    'pptx',
    'ppt',
    'zip',
    'rar',
    '7z',
    'csv',
    'txt',
    'json',
    'rtf',
)


def validate_image_upload_size(image):
    max_size = getattr(settings, 'MAX_IMAGE_UPLOAD_SIZE', 10 * 1024 * 1024)
    if image and image.size > max_size:
        max_size_mb = max_size / (1024 * 1024)
        raise ValidationError(
            f"Изображението не може да е по-голямо от {max_size_mb:g} MB."
        )


def validate_document_upload_size(document):
    max_size = getattr(
        settings,
        'MAX_DOCUMENT_UPLOAD_SIZE',
        25 * 1024 * 1024,
    )
    if document and document.size > max_size:
        max_size_mb = max_size / (1024 * 1024)
        raise ValidationError(
            f"Документът не може да е по-голям от {max_size_mb:g} MB."
        )


def default_poll_end_date():
    return timezone.now() + timedelta(days=7)


def poll_media_upload_path(instance, filename):
    """
    Generates an upload path for poll-related media.
    """
    # Check if we're dealing with a PollQuestion or a PollOption
    if isinstance(instance, PollQuestion):
        poll_id = instance.pk if instance.pk else uuid.uuid4().hex
        return f'polls/{poll_id}/question/{filename}'
    elif isinstance(instance, PollOption):
        poll_id = instance.question.pk if instance.question.pk else uuid.uuid4().hex
        return f'polls/{poll_id}/options/{filename}'
    # Fallback path
    return f'polls/unknown/{filename}'

class Category(models.Model):
    full_name = models.CharField(max_length=100, help_text="Пълното име на категорията, което ще се показва на сайта.", verbose_name="Пълно име")
    short_name = models.SlugField(max_length=100, unique=True, help_text="Кратко име в URL съвместим формат (слаг). Например: 'novini-ot-uchilishte'.", verbose_name="Кратко име (за адреса)")
    def __str__(self):
        return self.full_name

    class Meta:
        verbose_name = "Категория"
        verbose_name_plural = "Категории"

class Posts(models.Model):
    title = models.CharField(max_length=100, blank=False, verbose_name="Заглавие", help_text="Заглавието на публикацията до 100 символа.")
    categories = models.ManyToManyField(
        Category,
        related_name='posts',
        blank=True,
        verbose_name="Категории",
        help_text="Категориите, към които принадлежи публикацията. 'Общи' се добавя автоматично. Максимум 3.",
    )
    banner = models.ImageField(upload_to=post_banner_upload_path, blank=True, null=True, validators=[validate_image_upload_size], verbose_name="Банер", help_text="Банер изображение, което ще се показва в горната част на публикацията.")
    hook = models.TextField(max_length=100, verbose_name="Кратко въведение", help_text="Кратко въведение или 'кукичка', което да привлече вниманието на читателя до 100 символа.")
    content = models.TextField(blank=False, verbose_name="Текст", help_text="Пълното съдържание на публикацията. Поддържа се Markdown формат.")
    author = models.ForeignKey(
        User,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        verbose_name="Автор",
        help_text="Авторът на публикацията. Полето се попълва автоматично.",
    )
    created_at = models.DateTimeField(
        auto_now_add=True,
        verbose_name="Създадена на",
        help_text="Записва се автоматично при първото създаване на публикацията.",
    )
    published_at = models.DateTimeField(
        blank=True,
        null=True,
        verbose_name="Публикувай на",
        help_text="Оставете празно за незабавно публикуване. Бъдеща дата пази статията скрита до зададения момент.",
    )
    published = BooleanField(
        default=False,
        verbose_name="Публикувана",
        help_text="Включете, за да бъде публикацията публикувана веднага или на зададената дата.",
    )
    allowed = models.BooleanField(default=False, verbose_name="Одобрена", help_text="Отбележете, за да одобрите публикацията за показване (за публикации, изискващи одобрение).")
    publication_notified_at = models.DateTimeField(
        null=True,
        blank=True,
        editable=False,
        verbose_name="Известие за публикуване изпратено на",
    )
    ai_summary = models.TextField(
        blank=True,
        default='',
        verbose_name="Резюме „Накратко“",
        help_text=(
            "Прави се автоматично от ИИ. Можете да го поправите ръчно — тогава "
            "ИИ повече няма да го презаписва. Оставете празно, за да се "
            "генерира наново."
        ),
    )
    ai_summary_source_hash = models.CharField(
        max_length=64,
        blank=True,
        default='',
        editable=False,
        verbose_name="Отпечатък на текста за резюмето",
    )
    ai_summary_updated_at = models.DateTimeField(
        null=True,
        blank=True,
        editable=False,
        verbose_name="Резюмето е обновено на",
    )
    ai_summary_manual = models.BooleanField(
        default=False,
        editable=False,
        verbose_name="Резюмето е редактирано ръчно",
    )

    class Meta:
        permissions = [
            ('view_only_posts', 'Може да вижда собствените си публикации'),
            ('can_view_all_posts', 'Може да вижда всички публикувани публикации'),
            ('can_view_all_pnp_posts', 'Може да вижда всички публикации, включително чернови'),
            ('can_allow_posts', 'Може да одобрява публикации'),
            ('can_edit_users_post', 'Може да редактира публикации на други потребители'),
        ]
        verbose_name = "Публикация"
        verbose_name_plural = "Публикации"

    def __str__(self):
        return self.title

    def clean(self):
        super().clean()
        if self.pk and self.categories.count() > 3:
            raise ValidationError(
                {'categories': 'Могат да бъдат избрани най-много 3 категории.'}
            )

    def save(self, *args, **kwargs):
        super().save(*args, **kwargs)

    def ai_summary_source_digest(self):
        """Hash of the text the summary is based on; a change means a new summary."""
        source = '\n'.join((self.title or '', self.hook or '', self.content or ''))
        return hashlib.sha256(source.encode('utf-8')).hexdigest()


class AssistantRule(models.Model):
    """A ready answer that the AI assistant gives without calling the AI."""

    class Origin(models.TextChoices):
        MANUAL = 'manual', 'Човек'
        AI = 'ai', 'ИИ чернова'

    class Review(models.TextChoices):
        APPROVED = 'approved', 'Одобрено'
        PENDING = 'pending', 'Чака преглед'
        REJECTED = 'rejected', 'Отхвърлено'

    title = models.CharField(max_length=150, verbose_name="Заглавие")
    phrases = models.TextField(
        help_text=(
            "По една фраза на ред. Правилото отговаря, ако във въпроса има ВСИЧКИ "
            "думи от поне една фраза (форма и окончания нямат значение). "
            "Пример: „кога ваканция“, „коледна ваканция“."
        ),
        verbose_name="Ключови фрази",
    )
    answer = models.TextField(verbose_name="Отговор")
    link_title = models.CharField(max_length=120, blank=True, default='', verbose_name="Текст на линка")
    link_url = models.CharField(
        max_length=300,
        blank=True,
        default='',
        verbose_name="Линк",
        help_text="Страница от сайта (напр. /events) или пълен адрес (https://…).",
    )
    priority = models.SmallIntegerField(
        default=0,
        verbose_name="Приоритет",
        help_text="При няколко съвпадения печели правилото с по-висок приоритет.",
    )
    is_active = models.BooleanField(default=True, verbose_name="Активно")
    origin = models.CharField(
        max_length=10,
        choices=Origin.choices,
        default=Origin.MANUAL,
        editable=False,
        verbose_name="Създадено от",
    )
    review_status = models.CharField(
        max_length=10,
        choices=Review.choices,
        default=Review.APPROVED,
        editable=False,
        db_index=True,
        verbose_name="Преглед",
    )
    verified = models.BooleanField(
        default=False,
        editable=False,
        verbose_name="Потвърдено от втората проверка",
    )
    ai_note = models.CharField(max_length=255, blank=True, default='', editable=False, verbose_name="Бележка от ИИ")
    auto_publish_at = models.DateTimeField(
        null=True,
        blank=True,
        editable=False,
        verbose_name="Пуска се автоматично на",
    )
    hit_count = models.PositiveIntegerField(default=0, editable=False, verbose_name="Използвано")
    last_hit_at = models.DateTimeField(null=True, blank=True, editable=False, verbose_name="Последно използвано")
    created_at = models.DateTimeField(auto_now_add=True, verbose_name="Създадено на")
    updated_at = models.DateTimeField(auto_now=True, verbose_name="Променено на")

    @property
    def is_unreviewed_ai(self):
        """Written by the AI and not yet approved by a person: answers carry the „ИИ“ label."""
        return self.origin == self.Origin.AI and self.review_status != self.Review.APPROVED

    class Meta:
        verbose_name = "Правило на ИИ асистента"
        verbose_name_plural = "Правила на ИИ асистента"
        ordering = ('-priority', 'title')

    def __str__(self):
        return self.title

    def clean(self):
        super().clean()
        url = (self.link_url or '').strip()
        if url and not (url.startswith('/') or url.startswith('https://')):
            raise ValidationError({'link_url': 'Линкът трябва да започва с „/“ или „https://“.'})
        if not any(line.strip() for line in (self.phrases or '').splitlines()):
            raise ValidationError({'phrases': 'Добавете поне една фраза.'})


class AssistantUnansweredQuestion(models.Model):
    """A question nobody could answer. Stored without any link to the user."""

    STATUS_NEW = 'new'
    STATUS_RESOLVED = 'resolved'
    STATUS_CHOICES = ((STATUS_NEW, 'Ново'), (STATUS_RESOLVED, 'Решено'))

    question = models.CharField(max_length=500, verbose_name="Въпрос")
    normalized = models.CharField(max_length=255, unique=True, editable=False, verbose_name="Нормализиран текст")
    times_asked = models.PositiveIntegerField(default=1, verbose_name="Пъти зададен")
    first_asked_at = models.DateTimeField(auto_now_add=True, verbose_name="Първо зададен")
    last_asked_at = models.DateTimeField(default=timezone.now, verbose_name="Последно зададен")
    status = models.CharField(max_length=10, choices=STATUS_CHOICES, default=STATUS_NEW, verbose_name="Статус")
    draft_rule = models.ForeignKey(
        AssistantRule,
        null=True,
        blank=True,
        on_delete=models.SET_NULL,
        related_name='source_questions',
        editable=False,
        verbose_name="ИИ чернова",
    )
    draft_checked_at = models.DateTimeField(
        null=True,
        blank=True,
        editable=False,
        verbose_name="Проверено от ИИ на",
    )

    class Meta:
        verbose_name = "Неотговорен въпрос към асистента"
        verbose_name_plural = "Неотговорени въпроси към асистента"
        ordering = ('-times_asked', '-last_asked_at')

    def __str__(self):
        return self.question


class AssistantConversation(models.Model):
    """A saved assistant conversation of a logged-in user (private to that user)."""

    user = models.ForeignKey(User, on_delete=models.CASCADE, related_name='assistant_conversations')
    title = models.CharField(max_length=120, verbose_name="Заглавие")
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(default=timezone.now, db_index=True)

    class Meta:
        verbose_name = "Разговор с ИИ асистента"
        verbose_name_plural = "Разговори с ИИ асистента"
        ordering = ('-updated_at',)

    def __str__(self):
        return self.title


class AssistantMessage(models.Model):
    ROLE_CHOICES = (('user', 'Потребител'), ('assistant', 'Асистент'))
    SOURCE_CHOICES = (('rule', 'Правило'), ('ai', 'ИИ'), ('none', 'Без отговор'))

    conversation = models.ForeignKey(AssistantConversation, on_delete=models.CASCADE, related_name='messages')
    role = models.CharField(max_length=10, choices=ROLE_CHOICES)
    content = models.TextField()
    answer_source = models.CharField(max_length=10, choices=SOURCE_CHOICES, blank=True, default='')
    rule_key = models.CharField(max_length=80, blank=True, default='')
    sources = models.JSONField(default=list, blank=True)
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ('created_at', 'pk')


class KnowledgeChunk(models.Model):
    """One piece of site content the assistant can search (with an optional embedding)."""

    source_type = models.CharField(max_length=30, db_index=True)
    source_id = models.CharField(max_length=80)
    part = models.PositiveSmallIntegerField(default=0)
    title = models.CharField(max_length=255)
    url = models.CharField(max_length=300, blank=True, default='')
    text = models.TextField()
    stems = models.TextField(blank=True, default='')
    content_hash = models.CharField(max_length=64)
    embedding = models.BinaryField(null=True, blank=True)
    embedding_model = models.CharField(max_length=120, blank=True, default='')
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        verbose_name = "Част от знанията на асистента"
        verbose_name_plural = "Знания на асистента"
        constraints = [
            models.UniqueConstraint(
                fields=('source_type', 'source_id', 'part'),
                name='blog_knowledge_chunk_unique_part',
            ),
        ]

    def __str__(self):
        return f'{self.source_type}:{self.source_id}#{self.part} {self.title}'


class AIContentCheck(models.Model):
    """Result of the AI moderation check for one comment, song or meme.

    The check never hides or deletes anything; it only helps moderators. It is
    removed together with the checked object through GenericRelation.
    """

    VERDICT_OK = 'ok'
    VERDICT_FLAGGED = 'flagged'
    VERDICT_ERROR = 'error'
    VERDICT_CHOICES = (
        (VERDICT_OK, 'Изглежда наред'),
        (VERDICT_FLAGGED, 'Възможно неподходящо'),
        (VERDICT_ERROR, 'Неуспешна проверка'),
    )
    CATEGORY_CHOICES = (
        ('profanity', 'Нецензурни думи'),
        ('insult', 'Обидно'),
        ('bullying', 'Тормоз'),
        ('personal_data', 'Лични данни'),
        ('spam', 'Спам'),
        ('other', 'Друго'),
    )

    content_type = models.ForeignKey(ContentType, on_delete=models.CASCADE)
    object_id = models.PositiveIntegerField()
    content_object = GenericForeignKey('content_type', 'object_id')
    verdict = models.CharField(max_length=10, choices=VERDICT_CHOICES, verbose_name="Резултат")
    category = models.CharField(max_length=20, choices=CATEGORY_CHOICES, blank=True, default='', verbose_name="Категория")
    reason = models.CharField(max_length=300, blank=True, default='', verbose_name="Причина")
    model_name = models.CharField(max_length=120, blank=True, default='', verbose_name="Модел")
    attempts = models.PositiveSmallIntegerField(default=0, verbose_name="Опити")
    checked_at = models.DateTimeField(default=timezone.now, verbose_name="Проверено на")

    class Meta:
        verbose_name = "ИИ проверка на съдържание"
        verbose_name_plural = "ИИ проверки на съдържание"
        constraints = [
            models.UniqueConstraint(
                fields=('content_type', 'object_id'),
                name='blog_ai_content_check_unique_object',
            ),
        ]
        indexes = [
            models.Index(fields=('verdict', 'checked_at'), name='blog_ai_check_verdict_idx'),
        ]

    def __str__(self):
        return f'{self.content_type} #{self.object_id}: {self.get_verdict_display()}'


class Comments(models.Model):
    content = models.TextField(blank=False, verbose_name="Коментар", help_text="Съдържанието на коментара.")
    user = models.ForeignKey(
        User,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        verbose_name="Потребител",
        help_text="Потребителят, който е написал коментара.",
    )
    created_at = models.DateTimeField(auto_now_add=True, verbose_name="Написан на", help_text="Дата и час на създаване на коментара.")
    post = models.ForeignKey(Posts, on_delete=models.CASCADE, verbose_name="Публикация", help_text="Публикацията, към която е коментарът.")
    parent = models.ForeignKey('self', null=True, blank=True, on_delete=models.SET_NULL, related_name='replies', verbose_name="Отговор на", help_text="Родителският коментар, ако този е отговор.")
    ai_checks = GenericRelation(AIContentCheck)

    class Meta:
        ordering = ['created_at']
        verbose_name = "Коментар"
        verbose_name_plural = "Коментари"

    def clean(self):
        super().clean()
        if (
            self.parent_id
            and self.post_id
            and self.parent.post_id != self.post_id
        ):
            raise ValidationError({
                'parent': (
                    'Коментарът, на който отговаряте, '
                    'е от друга публикация.'
                )
            })

    def save(self, *args, **kwargs):
        raw = kwargs.pop('raw', False)
        if not raw:
            self.full_clean()
        return super().save(*args, **kwargs)

    def __str__(self):
        return self.content


SLOT_CHOICES = (
    ('startClass', 'Начало на час'),
    ('endClass', 'Край на час'),
    ('beforeLunch', 'Преди голямо междучасие'),
    ('afterLunch', 'След голямо междучасие'),
    ('morning', 'Сутрешен звънец'), # Default
    ('special', 'Специален повод'),
)

def meme_week_start(day=None):
    """Monday of the meme week (Monday 00:00 – Sunday 23:59, local school time)."""
    day = day or timezone.localdate()
    return day - timedelta(days=day.weekday())


STATUS_CHOICES = (
    ('pending', 'Чакащо одобрение'),
    ('approved', 'Одобрено'),
    ('rejected', 'Отхвърлено'),
)

class BellSongSuggestion(models.Model):
    user = models.ForeignKey(
        User,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        verbose_name="Потребител",
        help_text="Потребителят, който е направил предложението.",
    )
    title = models.CharField(max_length=255, verbose_name="Заглавие на песента", help_text="Името на песента.")
    link = models.URLField(max_length=2048, verbose_name="Линк към песента", help_text="URL към песента в Spotify или YouTube.")
    slot = models.CharField(max_length=20, choices=SLOT_CHOICES, default='morning', verbose_name="Кога да звучи", help_text="Изберете кога да звучи песента.")
    note = models.TextField(blank=True, null=True, verbose_name="Бележка", help_text="Допълнителна информация или коментар към предложението.")
    status = models.CharField(max_length=10, choices=STATUS_CHOICES, default='pending', verbose_name="Статус", help_text="Статус на предложението (чакащо, одобрено, отхвърлено).")
    submitted_at = models.DateTimeField(auto_now_add=True, verbose_name="Изпратено на", help_text="Дата и час на изпращане на предложението.")
    voted_by = models.ManyToManyField(User, related_name='voted_songs', blank=True, verbose_name="Гласували потребители", help_text="Потребители, които са гласували за тази песен.")
    votes = models.IntegerField(default=0, verbose_name="Гласове", help_text="Брой на гласовете за песента.")
    ai_checks = GenericRelation(AIContentCheck)

    class Meta:
        verbose_name = "Предложение за песен за звънец"
        verbose_name_plural = "Предложения за песни за звънец"
        ordering = ['-submitted_at']
        constraints = [
            models.CheckConstraint(
                condition=models.Q(votes__gte=0),
                name='blog_song_votes_nonnegative',
            ),
        ]

    def __str__(self):
        return f"{self.title} ({self.get_status_display()})"

class MemeOfWeek(models.Model):
    user = models.ForeignKey(
        User,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        verbose_name="Потребител",
        help_text="Потребителят, който е качил мемето.",
    )
    title = models.CharField(max_length=100, blank=False, null=True, verbose_name="Заглавие", help_text="Заглавие на мемето.")
    image = models.ImageField(
        upload_to=meme_upload_path,
        blank=False,
        null=True,
        validators=[validate_meme_image_size],
        verbose_name="Изображение",
        help_text="Файлът с изображението на мемето.",
    )
    status = models.CharField(
        max_length=10,
        choices=STATUS_CHOICES,
        default='pending',
        verbose_name="Статус",
        help_text="Статус на мемето: изчакващо, одобрено или отхвърлено.",
    )
    created_at = models.DateTimeField(auto_now_add=True, verbose_name="Дата на качване", null=True, help_text="Дата и час на качване на мемето.")
    voted_by = models.ManyToManyField(User, related_name='voted_memes', blank=True, verbose_name="Гласували потребители", help_text="Потребители, които са гласували за това меме.")
    votes = models.IntegerField(default=0, verbose_name="Гласове", help_text="Брой на гласовете за мемето.")
    week_start = models.DateField(
        null=True,
        blank=True,
        db_index=True,
        verbose_name="Седмица",
        help_text=(
            "Понеделникът на седмицата, в която мемето участва. Попълва се "
            "автоматично при одобрение — мемето влиза в седмицата на одобрението."
        ),
    )
    ai_checks = GenericRelation(AIContentCheck)

    class Meta:
        verbose_name = "Меме на седмицата"
        verbose_name_plural = "Мемета на седмицата"
        ordering = ['-created_at']
        constraints = [
            models.CheckConstraint(
                condition=models.Q(votes__gte=0),
                name='blog_meme_votes_nonnegative',
            ),
        ]

    def save(self, *args, **kwargs):
        if self.status == 'approved' and self.week_start is None:
            self.week_start = meme_week_start()
            update_fields = kwargs.get('update_fields')
            if update_fields is not None:
                kwargs['update_fields'] = {*update_fields, 'week_start'}
        return super().save(*args, **kwargs)

    def __str__(self):
        if self.title:
            return f"{self.title} ({self.get_status_display()})"
        username = self.user.username if self.user else "изтрит потребител"
        return f"Meme by {username}"


class MemeWeekResult(models.Model):
    """The closed result of one meme week. Created once, after the week ends."""

    week_start = models.DateField(unique=True, verbose_name="Седмица (понеделник)")
    winner = models.ForeignKey(
        MemeOfWeek,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name='week_wins',
        verbose_name="Победител",
    )
    winner_votes = models.PositiveIntegerField(default=0, verbose_name="Гласове на победителя")
    meme_count = models.PositiveIntegerField(default=0, verbose_name="Мемета в седмицата")
    finalized_at = models.DateTimeField(auto_now_add=True, verbose_name="Приключена на")
    announced_at = models.DateTimeField(null=True, blank=True, verbose_name="Обявена на")
    points_awarded_at = models.DateTimeField(null=True, blank=True, verbose_name="Точки дадени на")

    class Meta:
        verbose_name = "Резултат от седмица (мемета)"
        verbose_name_plural = "Резултати по седмици (мемета)"
        ordering = ('-week_start',)

    def __str__(self):
        winner = self.winner.title if self.winner_id and self.winner else 'без победител'
        return f"{self.week_start:%d.%m.%Y}: {winner}"


class UserProfile(models.Model):
    class AvatarSource(models.TextChoices):
        INITIALS = 'initials', 'Инициали'
        UPLOAD = 'upload', 'Качена снимка'
        PRESET = 'preset', 'Готов аватар'
        GOOGLE = 'google', 'Google снимка'

    user = models.OneToOneField(
        User,
        on_delete=models.CASCADE,
        help_text="Свързаният потребителски акаунт.",
        verbose_name="Потребител",
    )
    avatar = models.ImageField(
        upload_to=profile_avatar_upload_path,
        blank=True,
        null=True,
        validators=[validate_avatar_upload_size],
        verbose_name='Профилна снимка',
        help_text='Локално съхранена и оптимизирана WebP профилна снимка.',
    )
    avatar_source = models.CharField(
        max_length=10,
        choices=AvatarSource.choices,
        default=AvatarSource.INITIALS,
        verbose_name='Източник на аватара',
    )
    avatar_preset = models.CharField(
        max_length=24,
        choices=AVATAR_PRESETS,
        blank=True,
        default='',
        verbose_name='Готов аватар',
    )
    avatar_user_selected = models.BooleanField(
        default=False,
        verbose_name='Направен изричен избор',
        help_text=(
            'Предотвратява автоматичен Google импорт след избор от потребителя '
            'или нулиране от администратор.'
        ),
    )
    avatar_updated_at = models.DateTimeField(
        blank=True,
        null=True,
        verbose_name='Аватарът е променен на',
    )
    email_verified = models.BooleanField(
        default=True,
        verbose_name='Потвърден имейл',
        help_text=(
            'Само публичните регистрации с имейл и парола започват като '
            'непотвърдени. Google и администраторските акаунти са потвърдени.'
        ),
    )
    email_verified_at = models.DateTimeField(
        blank=True,
        null=True,
        verbose_name='Имейлът е потвърден на',
    )
    gamification_points = models.PositiveIntegerField(
        default=0,
        db_index=True,
        verbose_name='Точки',
        help_text='Кеширан баланс, поддържан от gamification service.',
    )
    leaderboard_opt_in = models.BooleanField(
        default=False,
        verbose_name='Участва в класацията',
        help_text='Профилът се показва публично само след изрично съгласие.',
    )
    public_profile_enabled = models.BooleanField(
        default=True,
        verbose_name='Публичен профил',
        help_text='Позволява на останалите да отварят профилната страница.',
    )
    show_email_on_profile = models.BooleanField(
        default=False,
        verbose_name='Публичен имейл',
        help_text='Имейлът никога не е публичен без изрично включване.',
    )
    show_comments_on_profile = models.BooleanField(
        default=True,
        verbose_name='Публични коментари',
        help_text='Показва последните коментари към публични публикации.',
    )
    bio = models.CharField(
        max_length=500,
        blank=True,
        default='',
        verbose_name='За мен',
    )

    class Meta:
        verbose_name = 'Потребителски профил'
        verbose_name_plural = 'Потребителски профили'

    @property
    def avatar_url(self):
        if self.avatar_source == self.AvatarSource.PRESET:
            return avatar_preset_url(self.avatar_preset)
        if (
            self.avatar_source in {self.AvatarSource.UPLOAD, self.AvatarSource.GOOGLE}
            and self.avatar
        ):
            return self.avatar.url
        return None

    def __str__(self):
        return f"Профил на {self.user.username}"


class GamificationLevel(models.Model):
    number = models.PositiveSmallIntegerField(unique=True, verbose_name='Ниво')
    title = models.CharField(max_length=80, verbose_name='Име')
    icon = models.CharField(
        max_length=40,
        default='star',
        verbose_name='Икона',
        help_text='Име на икона от lucide-react.',
    )
    minimum_points = models.PositiveIntegerField(
        unique=True,
        verbose_name='Минимални точки',
    )

    class Meta:
        verbose_name = 'Ниво'
        verbose_name_plural = 'Нива'
        ordering = ('minimum_points',)

    def __str__(self):
        return f'Ниво {self.number} — {self.title}'


class Badge(models.Model):
    class Rarity(models.TextChoices):
        COMMON = 'common', 'Обикновена'
        RARE = 'rare', 'Рядка'
        EPIC = 'epic', 'Епична'
        SEASONAL = 'seasonal', 'Сезонна'

    slug = models.SlugField(max_length=80, unique=True, verbose_name="Кратко име (за адреса)")
    title = models.CharField(max_length=100, verbose_name='Име')
    description = models.TextField(verbose_name='Описание')
    icon = models.CharField(
        max_length=40,
        default='award',
        verbose_name='Икона',
        help_text='Име на икона от lucide-react.',
    )
    rarity = models.CharField(
        max_length=12,
        choices=Rarity.choices,
        default=Rarity.COMMON,
        verbose_name='Рядкост',
    )
    requirement = models.JSONField(
        default=dict,
        blank=True,
        verbose_name='Условие',
        help_text='Структурирано условие за автоматично отключване.',
    )
    active = models.BooleanField(default=True, verbose_name='Активна')
    starts_at = models.DateTimeField(null=True, blank=True, verbose_name='Начало')
    ends_at = models.DateTimeField(null=True, blank=True, verbose_name='Край')
    hidden = models.BooleanField(default=False, verbose_name='Тайна')
    points_reward = models.PositiveIntegerField(
        default=0,
        verbose_name='Бонус точки',
    )
    repeatable = models.BooleanField(default=False, verbose_name='Повторяема')
    digital_rewards = models.ManyToManyField(
        'DigitalReward',
        blank=True,
        related_name='badges',
        verbose_name='Дигитални награди',
    )

    class Meta:
        verbose_name = 'Значка'
        verbose_name_plural = 'Значки'
        ordering = ('title',)

    def __str__(self):
        return self.title


class UserBadge(models.Model):
    user = models.ForeignKey(
        User,
        on_delete=models.CASCADE,
        related_name='earned_badges',
        verbose_name='Потребител',
    )
    badge = models.ForeignKey(
        Badge,
        on_delete=models.CASCADE,
        related_name='awards',
        verbose_name='Значка',
    )
    award_key = models.CharField(
        max_length=120,
        default='default',
        verbose_name='Ключ на наградата',
    )
    awarded_at = models.DateTimeField(auto_now_add=True, verbose_name='Получена на')
    awarded_by = models.ForeignKey(
        User,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name='manually_awarded_badges',
        verbose_name='Дадена от',
    )
    reason = models.CharField(max_length=255, blank=True, default='', verbose_name="Причина")

    class Meta:
        verbose_name = 'Получена значка'
        verbose_name_plural = 'Получени значки'
        ordering = ('-awarded_at',)
        constraints = [
            models.UniqueConstraint(
                fields=('user', 'badge', 'award_key'),
                name='blog_unique_badge_award_key',
            ),
        ]

    def __str__(self):
        return f'{self.user} — {self.badge}'


class PointTransaction(models.Model):
    class Source(models.TextChoices):
        ACTIVITY = 'activity', 'Активност'
        BADGE = 'badge', 'Значка'
        ADMIN = 'admin', 'Администратор'
        REVERSAL = 'reversal', 'Корекция'

    user = models.ForeignKey(
        User,
        on_delete=models.CASCADE,
        related_name='point_transactions',
        verbose_name='Потребител',
    )
    action = models.CharField(max_length=60, db_index=True, verbose_name='Действие')
    points = models.SmallIntegerField(verbose_name='Промяна')
    balance_after = models.PositiveIntegerField(verbose_name='Баланс след промяната')
    description = models.CharField(max_length=255, verbose_name='Описание')
    source = models.CharField(
        max_length=12,
        choices=Source.choices,
        default=Source.ACTIVITY,
        verbose_name='Източник',
    )
    reference_type = models.CharField(max_length=60, blank=True, default='', verbose_name="Вид на източника")
    reference_id = models.CharField(max_length=80, blank=True, default='', verbose_name="Номер на източника")
    idempotency_key = models.CharField(
        max_length=190,
        unique=True,
        null=True,
        blank=True,
        verbose_name='Idempotency ключ',
    )
    created_by = models.ForeignKey(
        User,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name='created_point_transactions',
        verbose_name='Извършено от',
    )
    reversal_of = models.OneToOneField(
        'self',
        on_delete=models.PROTECT,
        null=True,
        blank=True,
        related_name='reversal',
        verbose_name='Корекция на',
    )
    metadata = models.JSONField(default=dict, blank=True, verbose_name="Допълнителни данни")
    created_at = models.DateTimeField(auto_now_add=True, verbose_name='Създадена на')

    class Meta:
        verbose_name = 'Транзакция с точки'
        verbose_name_plural = 'История на точките'
        ordering = ('-created_at', '-pk')
        constraints = [
            models.CheckConstraint(
                condition=~models.Q(points=0),
                name='blog_point_transaction_nonzero',
            ),
        ]
        indexes = [
            models.Index(fields=('user', 'created_at'), name='points_user_created_idx'),
            models.Index(
                fields=('reference_type', 'reference_id'),
                name='points_reference_idx',
            ),
        ]

    def __str__(self):
        sign = '+' if self.points > 0 else ''
        return f'{self.user}: {sign}{self.points} — {self.description}'


class GamificationPointRule(models.Model):
    ACTION_CHOICES = (
        ('poll_vote', 'Гласуване в анкета'),
        ('comment', 'Валиден коментар'),
        ('song_approved', 'Одобрено предложение за песен'),
        ('meme_approved', 'Одобрено меме'),
        ('meme_week_winner', 'Меме на седмицата (победител)'),
        ('post_read', 'Прочетена публикация'),
        ('calendar_visit', 'Посещение на календара'),
        ('game_quiz', 'Игра: Дневна викторина'),
        ('game_word', 'Игра: Познай думата'),
        ('game_code', 'Игра: Разбий кода'),
        ('game_robot', 'Игра: Подреди алгоритъма'),
        ('game_memory', 'Игра: Открий двойките'),
        ('game_hunt', 'Игра: Лов на следи'),
    )

    action = models.CharField(
        max_length=40,
        unique=True,
        choices=ACTION_CHOICES,
        verbose_name='Действие',
    )
    points = models.PositiveSmallIntegerField(default=1, verbose_name='Точки')
    daily_limit = models.PositiveSmallIntegerField(
        null=True,
        blank=True,
        verbose_name='Дневен лимит',
        help_text='Оставете празно за неограничен брой наградени действия на ден.',
    )
    active = models.BooleanField(default=True, verbose_name='Активно')

    class Meta:
        verbose_name = 'Правило за точки'
        verbose_name_plural = 'Правила за точки'
        ordering = ('action',)

    def __str__(self):
        return f'{self.get_action_display()}: {self.points} т.'


class Mission(models.Model):
    slug = models.SlugField(max_length=100, unique=True, verbose_name="Кратко име (за адреса)")
    title = models.CharField(max_length=120, verbose_name='Име')
    description = models.TextField(verbose_name='Описание')
    start_date = models.DateTimeField(verbose_name='Начало')
    end_date = models.DateTimeField(verbose_name='Край')
    reward_points = models.PositiveIntegerField(default=0, verbose_name='Награда')
    active = models.BooleanField(default=True, verbose_name='Активна')
    requirements = models.JSONField(
        default=list,
        verbose_name='Изисквания',
        help_text='Списък с key, action, label и target за всяка цел.',
    )
    availability_notified_at = models.DateTimeField(
        null=True,
        blank=True,
        editable=False,
        verbose_name='Известие за мисията изпратено на',
    )

    class Meta:
        verbose_name = 'Мисия'
        verbose_name_plural = 'Мисии'
        ordering = ('-start_date',)
        constraints = [
            models.CheckConstraint(
                condition=models.Q(end_date__gt=models.F('start_date')),
                name='blog_mission_end_after_start',
            ),
        ]

    def __str__(self):
        return self.title


class UserMissionProgress(models.Model):
    user = models.ForeignKey(
        User,
        on_delete=models.CASCADE,
        related_name='mission_progress',
        verbose_name='Потребител',
    )
    mission = models.ForeignKey(
        Mission,
        on_delete=models.CASCADE,
        related_name='user_progress',
        verbose_name='Мисия',
    )
    progress = models.JSONField(default=dict, blank=True, verbose_name='Прогрес')
    completed_at = models.DateTimeField(null=True, blank=True, verbose_name='Завършена на')
    rewarded_at = models.DateTimeField(null=True, blank=True, verbose_name='Наградена на')
    updated_at = models.DateTimeField(auto_now=True, verbose_name='Обновена на')

    class Meta:
        verbose_name = 'Прогрес по мисия'
        verbose_name_plural = 'Прогрес по мисии'
        constraints = [
            models.UniqueConstraint(
                fields=('user', 'mission'),
                name='blog_unique_user_mission_progress',
            ),
        ]

    def __str__(self):
        return f'{self.user} — {self.mission}'


class MissionActivity(models.Model):
    user = models.ForeignKey(
        User,
        on_delete=models.CASCADE,
        related_name='mission_activities',
        verbose_name="Потребител",
    )
    mission = models.ForeignKey(
        Mission,
        on_delete=models.CASCADE,
        related_name='activities',
        verbose_name="Мисия",
    )
    action = models.CharField(max_length=50, db_index=True, verbose_name="Действие")
    reference_id = models.CharField(max_length=100, verbose_name="Номер на източника")
    created_at = models.DateTimeField(auto_now_add=True, verbose_name="Кога")

    class Meta:
        verbose_name = 'Активност по мисия'
        verbose_name_plural = 'Активности по мисии'
        constraints = [
            models.UniqueConstraint(
                fields=('user', 'mission', 'action', 'reference_id'),
                name='blog_unique_mission_activity',
            ),
        ]
        indexes = [
            models.Index(
                fields=('user', 'mission', 'action'),
                name='mission_activity_lookup_idx',
            ),
        ]


class DigitalReward(models.Model):
    class Kind(models.TextChoices):
        AVATAR_FRAME = 'avatar_frame', 'Рамка за аватар'
        PROFILE_BORDER = 'profile_border', 'Рамка за профил'
        PROFILE_THEME = 'profile_theme', 'Тема за профил'
        USER_TITLE = 'user_title', 'Титла'
        SPECIAL_ICON = 'special_icon', 'Специална икона'

    key = models.SlugField(max_length=100, unique=True, verbose_name="Ключ")
    title = models.CharField(max_length=100, verbose_name='Име')
    kind = models.CharField(max_length=20, choices=Kind.choices, verbose_name='Вид')
    config = models.JSONField(default=dict, blank=True, verbose_name='Настройки')
    active = models.BooleanField(default=True, verbose_name='Активна')

    class Meta:
        verbose_name = 'Дигитална награда'
        verbose_name_plural = 'Дигитални награди'

    def __str__(self):
        return self.title


class UserDigitalReward(models.Model):
    user = models.ForeignKey(
        User,
        on_delete=models.CASCADE,
        related_name='digital_rewards',
        verbose_name="Потребител",
    )
    reward = models.ForeignKey(
        DigitalReward,
        on_delete=models.CASCADE,
        related_name='owners',
        verbose_name="Награда",
    )
    unlocked_at = models.DateTimeField(auto_now_add=True, verbose_name="Отключена на")
    source_badge = models.ForeignKey(
        Badge,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name='unlocked_rewards',
        verbose_name="От значка",
    )
    selected = models.BooleanField(default=False, verbose_name="Избрана")

    class Meta:
        verbose_name = 'Отключена дигитална награда'
        verbose_name_plural = 'Отключени дигитални награди'
        constraints = [
            models.UniqueConstraint(
                fields=('user', 'reward'),
                name='blog_unique_user_digital_reward',
            ),
        ]


class LifetimeProfileActivity(models.Model):
    class Activity(models.TextChoices):
        COMMENT = 'comment', 'Публикуван коментар'
        POLL_VOTE = 'poll_vote', 'Участие в анкета'
        MEME_APPROVED = 'meme_approved', 'Одобрено меме'
        SONG_APPROVED = 'song_approved', 'Одобрена песен'

    user = models.ForeignKey(
        User,
        on_delete=models.CASCADE,
        related_name='lifetime_profile_activities',
        verbose_name='Потребител',
    )
    activity = models.CharField(
        max_length=20,
        choices=Activity.choices,
        verbose_name='Активност',
    )
    reference_id = models.PositiveBigIntegerField(
        verbose_name='Идентификатор на първоначалния запис',
    )
    recorded_at = models.DateTimeField(
        auto_now_add=True,
        verbose_name='Зачетена на',
    )

    class Meta:
        verbose_name = 'Пожизнена профилна активност'
        verbose_name_plural = 'Пожизнени профилни активности'
        ordering = ('-recorded_at', '-pk')
        constraints = [
            models.UniqueConstraint(
                fields=('user', 'activity', 'reference_id'),
                name='blog_unique_lifetime_profile_activity',
            ),
        ]

    def __str__(self):
        return f'{self.user} — {self.get_activity_display()}'


class EmailVerificationToken(models.Model):
    user = models.ForeignKey(
        User,
        on_delete=models.CASCADE,
        related_name='email_verification_tokens',
        verbose_name='Потребител',
    )
    token_hash = models.CharField(
        max_length=64,
        unique=True,
        editable=False,
        verbose_name='Хеш на токена',
    )
    created_at = models.DateTimeField(
        auto_now_add=True,
        verbose_name='Създаден на',
    )
    expires_at = models.DateTimeField(verbose_name='Изтича на')
    used_at = models.DateTimeField(
        blank=True,
        null=True,
        verbose_name='Използван на',
    )

    class Meta:
        verbose_name = 'Токен за потвърждение на имейл'
        verbose_name_plural = 'Токени за потвърждение на имейли'
        ordering = ('-created_at',)
        indexes = [
            models.Index(
                fields=('user', 'used_at', 'created_at'),
                name='blog_email_verify_user_idx',
            ),
            models.Index(
                fields=('expires_at',),
                name='blog_email_verify_exp_idx',
            ),
        ]

    def __str__(self):
        return f'Потвърждение за {self.user.username}'


@receiver(post_save, sender=User)
def ensure_blog_user_profile(sender, instance, created, raw=False, **kwargs):
    if created and not raw:
        UserProfile.objects.get_or_create(user=instance)


GENERAL_CATEGORY_SLUG = 'default'
MAX_POST_CATEGORIES = 3


@receiver(m2m_changed, sender=Posts.categories.through)
def enforce_post_category_limits(sender, instance, action, reverse, model, pk_set, **kwargs):
    if reverse:
        return

    if action == 'pre_clear':
        # M2M set() calls clear() first then add(). Allow clear
        # unconditionally — Общи will be re-added in post_add if missing.
        return

    if action == 'post_clear':
        general = Category.objects.filter(short_name=GENERAL_CATEGORY_SLUG).first()
        if general:
            instance.categories.add(general)
        return

    if action == 'post_remove':
        general = Category.objects.filter(short_name=GENERAL_CATEGORY_SLUG).first()
        if general and not instance.categories.filter(pk=general.pk).exists():
            instance.categories.add(general)
        return

    if action == 'pre_add':
        general = Category.objects.filter(short_name=GENERAL_CATEGORY_SLUG).first()
        if general and not instance.categories.filter(pk=general.pk).exists():
            pk_set.add(general.pk)
        current = instance.categories.count()
        added = sum(
            1 for pk in (pk_set or set())
            if not instance.categories.filter(pk=pk).exists()
        )
        if current + added > MAX_POST_CATEGORIES:
            raise ValidationError(
                f'Могат да бъдат избрани най-много {MAX_POST_CATEGORIES} категории.'
            )


# Create your models here.

class ConsentRecord(models.Model):
    # Данни за потребителя
    user = models.ForeignKey(User, on_delete=models.SET_NULL, null=True, blank=True, help_text="Потребителят, дал съгласие (ако е логнат).", verbose_name="Потребител")
    ip_address = models.CharField(max_length=45, blank=True, null=True, help_text="IP адрес на потребителя.", verbose_name="IP адрес")
    network_operator = models.CharField(max_length=255, blank=True, default='', help_text="Организацията/операторът за IP адреса според локалната MaxMind ASN база.", verbose_name="Мрежов оператор")
    network_asn = models.BigIntegerField(blank=True, null=True, help_text="Autonomous System Number (ASN) за IP адреса.", verbose_name="Мрежа (ASN)")

    # Резултат
    STATUS_CHOICES = [
        ('INFORMED', 'Информиран (Необходими)'),
        ('ACCEPTED', 'Приел'),
        ('REJECTED', 'Отказал'),
    ]
    consent_status = models.CharField(max_length=10, choices=STATUS_CHOICES, help_text="Статус на даденото съгласие.", verbose_name="Съгласие")

    # Доказателство
    timestamp = models.DateTimeField(auto_now_add=True, help_text="Дата и час на записа на съгласието.", verbose_name="Кога")
    policy_version = models.CharField(max_length=50, default='v1.0', help_text="Версия на политиката за бисквитки, за която е дадено съгласието.", verbose_name="Версия на политиката")

    class Meta:
        verbose_name = "Съгласие за бисквитки"
        verbose_name_plural = "Съгласия за бисквитки"

    def __str__(self):
        return f"Consent: {self.consent_status} at {self.timestamp.strftime('%Y-%m-%d %H:%M')}"


class Cookie(models.Model):
    """Legacy empty model retained for migration and admin compatibility."""
    pass


# Backwards compatibility for older imports without nesting a registered model.
Cookie.ConsentRecord = ConsentRecord


class PollQuestion(models.Model):
    title = models.CharField(max_length=255, verbose_name="Заглавие", help_text="Заглавието на анкетата.")
    subtitle = models.CharField(max_length=255, blank=True, null=True, verbose_name="Подзаглавие", help_text="Подзаглавие на анкетата (по избор).")
    task_description = models.TextField(verbose_name="Описание на задачата", help_text="Текст на въпроса или описание на задачата.", blank=True, default='')
    image = models.ImageField(upload_to=poll_media_upload_path, blank=True, null=True, validators=[validate_image_upload_size], verbose_name="Изображение към въпроса", help_text="Изображение, което се показва с въпроса.")
    start_date = models.DateTimeField(verbose_name="Начална дата", default=timezone.now, help_text="Дата и час, от които анкетата е активна.")
    end_date = models.DateTimeField(verbose_name="Крайна дата", default=default_poll_end_date, help_text="Дата и час, до които анкетата е активна.")
    created_at = models.DateTimeField(auto_now_add=True, verbose_name="Създаден на", help_text="Дата и час на създаване на анкетата.")
    activation_notified_at = models.DateTimeField(
        null=True,
        blank=True,
        editable=False,
        verbose_name="Известие за активиране изпратено на",
    )

    def __str__(self):
        return self.title

    def clean(self):
        super().clean()
        if self.start_date and self.end_date and self.end_date <= self.start_date:
            raise ValidationError({
                'end_date': "Крайната дата трябва да е след началната дата."
            })

    class Meta:
        verbose_name = "Въпрос за анкета"
        verbose_name_plural = "Въпроси за анкети"
        ordering = ['-start_date']
        constraints = [
            models.CheckConstraint(
                condition=models.Q(end_date__gt=models.F('start_date')),
                name='blog_poll_end_after_start',
            ),
        ]


class PollOption(models.Model):
    question = models.ForeignKey(PollQuestion, related_name='options', on_delete=models.CASCADE, verbose_name="Въпрос", help_text="Въпросът, към който принадлежи тази опция.")
    text = models.CharField(max_length=255, verbose_name="Текст на опция", help_text="Текстът на отговора.")
    image = models.ImageField(upload_to=poll_media_upload_path, blank=True, null=True, validators=[validate_image_upload_size], verbose_name="Изображение към опция", help_text="Изображение, което се показва с тази опция.")
    is_correct = models.BooleanField(default=False, verbose_name="Правилен отговор", help_text="Отбележете, ако това е правилният отговор на въпроса.")
    key = models.CharField(max_length=1, choices=[('a', 'A'), ('b', 'B'), ('c', 'C'), ('d', 'D')], verbose_name="Ключ", help_text="Буквеният ключ за тази опция (a, b, c, d).")

    def __str__(self):
        return f"{self.question.title} - {self.text}"

    class Meta:
        verbose_name = "Опция за анкета"
        verbose_name_plural = "Опции за анкети"
        unique_together = ('question', 'key')
        ordering = ['key']


class PollAnswer(models.Model):
    user = models.ForeignKey(
        User,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        verbose_name="Потребител",
        help_text="Потребителят, който е отговорил.",
    )
    question = models.ForeignKey(PollQuestion, on_delete=models.CASCADE, verbose_name="Въпрос", help_text="Въпросът, на който е отговорено.")
    selected_option = models.ForeignKey(PollOption, on_delete=models.RESTRICT, verbose_name="Избрана опция", help_text="Опцията, която потребителят е избрал.")
    created_at = models.DateTimeField(auto_now_add=True, verbose_name="Отговорено на", help_text="Дата и час на отговаряне.")

    def __str__(self):
        username = self.user.username if self.user else "изтрит потребител"
        return f"{username} answered {self.question.title}"

    def clean(self):
        super().clean()
        if (
            self.question_id
            and self.selected_option_id
            and self.selected_option.question_id != self.question_id
        ):
            raise ValidationError({
                'selected_option': "Този отговор не е от избраната анкета."
            })

    def save(self, *args, **kwargs):
        raw = kwargs.pop('raw', False)
        if not raw:
            self.full_clean()
        return super().save(*args, **kwargs)

    class Meta:
        verbose_name = "Отговор на анкета"
        verbose_name_plural = "Отговори на анкети"
        ordering = ['-created_at']
        constraints = [
            models.UniqueConstraint(
                fields=('user', 'question'),
                name='blog_unique_poll_answer_per_user',
            ),
        ]


POLL_OPTION_KEYS = (('a', 'A'), ('b', 'B'), ('c', 'C'), ('d', 'D'))


class PollDraft(models.Model):
    """A weekly quiz proposed by the AI. It becomes a PollQuestion once approved."""

    class Status(models.TextChoices):
        PENDING = 'pending', 'Чака избор'
        PUBLISHED = 'published', 'Избрана (насрочена анкета)'
        NOT_CHOSEN = 'not_chosen', 'Не е избрана'
        FAILED = 'failed', 'Неуспешен опит на ИИ'

    class Verification(models.TextChoices):
        CONFIRMED = 'confirmed', '✓ Потвърден от втора проверка'
        DISPUTED = 'disputed', '⚠ Втората проверка избра друг отговор'
        UNCHECKED = 'unchecked', '? Не е проверен'

    week_start = models.DateField(
        help_text="Анкетата се показва от този понеделник до неделя включително.",
        verbose_name="Седмица (понеделник)",
    )
    status = models.CharField(
        max_length=20,
        choices=Status.choices,
        default=Status.PENDING,
        verbose_name="Статус",
    )
    title = models.CharField(max_length=255, blank=True, default='', verbose_name="Заглавие")
    task_description = models.TextField(blank=True, default='', verbose_name="Въпрос")
    option_a = models.CharField(max_length=255, blank=True, default='', verbose_name="Отговор A")
    option_b = models.CharField(max_length=255, blank=True, default='', verbose_name="Отговор B")
    option_c = models.CharField(max_length=255, blank=True, default='', verbose_name="Отговор C")
    option_d = models.CharField(max_length=255, blank=True, default='', verbose_name="Отговор D")
    correct_key = models.CharField(
        max_length=1,
        choices=POLL_OPTION_KEYS,
        blank=True,
        default='',
        verbose_name="Верен отговор",
    )
    explanation = models.TextField(
        blank=True,
        default='',
        verbose_name="Обяснение от ИИ",
        help_text="Защо отговорът е верен. Вижда се само в админа.",
    )
    verification = models.CharField(
        max_length=20,
        choices=Verification.choices,
        default=Verification.UNCHECKED,
        verbose_name="Втора проверка",
    )
    verification_note = models.CharField(max_length=255, blank=True, default='', verbose_name="Бележка от проверката")
    ai_model = models.CharField(max_length=120, blank=True, default='', verbose_name="ИИ модел")
    poll = models.ForeignKey(
        PollQuestion,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name='ai_drafts',
        verbose_name="Създадена анкета",
    )
    created_at = models.DateTimeField(auto_now_add=True, verbose_name="Създадена на")

    class Meta:
        verbose_name = "ИИ чернова за анкета"
        verbose_name_plural = "ИИ чернови за анкети"
        ordering = ['-week_start', 'created_at']

    def __str__(self):
        week = self.week_start.strftime('%d.%m.%Y') if self.week_start else '—'
        return f"{week}: {self.title or 'без заглавие'}"

    def options(self):
        """(key, text) pairs in a–d order."""
        return [(key, getattr(self, f'option_{key}')) for key, _ in POLL_OPTION_KEYS]

    def clean(self):
        super().clean()
        if self.status == self.Status.FAILED:
            return
        errors = {}
        if not self.title.strip():
            errors['title'] = 'Въведете заглавие.'
        for key, text in self.options():
            if not text.strip():
                errors[f'option_{key}'] = 'Въведете текст на отговора.'
        if not self.correct_key:
            errors['correct_key'] = 'Изберете верния отговор.'
        if errors:
            raise ValidationError(errors)


class ContactSubmission(models.Model):
    REASON_CHOICES = [
        ('general', 'Общо запитване'),
        ('suggestion', 'Предложение за блога'),
        ('technical_issue', 'Технически проблем'),
        ('event_question', 'Въпрос за събитие'),
        ('bug_report', 'Открит бъг'),
        ('partnership', 'Партньорство/Сътрудничество'),

    ]
    user = models.ForeignKey(User, on_delete=models.SET_NULL, null=True, blank=True, verbose_name="Потребител", help_text="Потребителят, изпратил съобщението (ако е логнат).")
    name = models.CharField(max_length=100, verbose_name="Име", help_text="Име на изпращача.")
    email = models.EmailField(verbose_name="Имейл", help_text="Имейл адрес на изпращача.")
    reason = models.CharField(
        max_length=20,
        choices=REASON_CHOICES,
        default='general',
        verbose_name="Причина за контакт",
        help_text="Причината, поради която потребителят се свързва."
    )
    message = models.TextField(verbose_name="Съобщение", help_text="Съдържание на съобщението.")
    submitted_at = models.DateTimeField(auto_now_add=True, verbose_name="Изпратено на", help_text="Дата и час на изпращане.")

    def __str__(self):
        return f"Съобщение от {self.name} ({self.email}) относно '{self.get_reason_display()}'"

    class Meta:
        verbose_name = "Контактно съобщение"
        verbose_name_plural = "Контактни съобщения"
        ordering = ['-submitted_at']


class Notification(models.Model):
    class Audience(models.TextChoices):
        PUBLIC = 'public', 'Всички посетители'
        AUTHENTICATED = 'authenticated', 'Само регистрирани потребители'

    class SourcePolicy(models.TextChoices):
        DEACTIVATE = 'deactivate', 'Скрий при недостъпен източник'
        DETACH = 'detach', 'Запази историята без връзка'

    user = models.ForeignKey(
        User,
        on_delete=models.CASCADE,
        null=True,
        blank=True,
        related_name='notifications',
        verbose_name='Получател',
        help_text='Празно поле означава общо известие за всички.',
    )
    text = models.TextField(verbose_name="Текст на известието", help_text="Съдържанието на известието, което ще се показва на потребителите.")
    enabled = models.BooleanField(default=True, verbose_name="Активирано", help_text="Отбележете, за да активирате и покажете известието на сайта.")
    category = models.CharField(max_length=30, blank=True, default='general', verbose_name="Категория")
    action_url = models.CharField(max_length=255, blank=True, default='', verbose_name="Връзка при натискане")
    audience = models.CharField(
        max_length=20,
        choices=Audience.choices,
        default=Audience.PUBLIC,
        verbose_name='Аудитория',
        help_text='Използва се само когато няма избран конкретен получател.',
    )
    deduplication_key = models.CharField(
        max_length=160,
        unique=True,
        null=True,
        blank=True,
        editable=False,
        verbose_name='Ключ срещу повторно изпращане',
    )
    source_content_type = models.ForeignKey(
        ContentType,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name='+',
        editable=False,
        verbose_name='Тип на източника',
    )
    source_object_id = models.CharField(
        max_length=64,
        null=True,
        blank=True,
        editable=False,
        verbose_name='ID на източника',
    )
    source_object = GenericForeignKey(
        'source_content_type',
        'source_object_id',
        for_concrete_model=False,
    )
    source_policy = models.CharField(
        max_length=12,
        choices=SourcePolicy.choices,
        blank=True,
        default='',
        editable=False,
        verbose_name='Поведение при недостъпен източник',
    )
    source_unavailable_at = models.DateTimeField(
        null=True,
        blank=True,
        editable=False,
        verbose_name='Източникът е недостъпен от',
    )
    important = models.BooleanField(
        default=False,
        verbose_name='Важно / без автоматично архивиране',
        help_text=(
            'Важните известия остават активни, докато не бъдат изключени '
            'или архивирани ръчно.'
        ),
    )
    expires_at = models.DateTimeField(
        null=True,
        blank=True,
        db_index=True,
        verbose_name='Автоматично архивиране на',
        help_text=(
            'След тази дата известието се скрива от камбанката и се премества '
            'в архива. Оставете празно за автоматичен срок според категорията.'
        ),
    )
    created_at = models.DateTimeField(auto_now_add=True, verbose_name="Създадено на", help_text="Дата и час на създаване на известието.")

    def __str__(self):
        return self.text

    def save(self, *args, **kwargs):
        from .notification_retention import default_notification_expiry

        expiry_changed = False
        if self.important:
            if self.expires_at is not None:
                self.expires_at = None
                expiry_changed = True
        elif self.expires_at is None:
            self.expires_at = default_notification_expiry(
                self.category,
                created_at=self.created_at,
            )
            expiry_changed = True

        update_fields = kwargs.get('update_fields')
        if expiry_changed and update_fields is not None:
            kwargs['update_fields'] = tuple(set(update_fields) | {'expires_at'})
        super().save(*args, **kwargs)

    class Meta:
        verbose_name = "Известие"
        verbose_name_plural = "Известия"
        ordering = ['-created_at']
        indexes = [
            models.Index(
                fields=('source_content_type', 'source_object_id'),
                name='notification_source_idx',
            ),
        ]


class NotificationReadState(models.Model):
    user = models.ForeignKey(
        User,
        on_delete=models.CASCADE,
        related_name='notification_read_states',
        verbose_name='Потребител',
    )
    notification = models.ForeignKey(
        Notification,
        on_delete=models.CASCADE,
        related_name='read_states',
        verbose_name='Известие',
    )
    read_at = models.DateTimeField(auto_now=True, verbose_name='Прочетено на')
    archived_at = models.DateTimeField(
        null=True,
        blank=True,
        verbose_name='Архивирано на',
    )

    class Meta:
        verbose_name = 'Прочетено известие'
        verbose_name_plural = 'Прочетени известия'
        ordering = ('-read_at',)
        constraints = [
            models.UniqueConstraint(
                fields=('user', 'notification'),
                name='blog_unique_notification_read_state',
            ),
        ]
        indexes = [
            models.Index(
                fields=('user', 'read_at'),
                name='notification_read_user_idx',
            ),
            models.Index(
                fields=('user', 'archived_at'),
                name='notification_archive_user_idx',
            ),
        ]

    def __str__(self):
        return f'{self.user} — {self.notification_id}'


class TeamChatMessage(models.Model):
    author = models.ForeignKey(
        User,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name='team_chat_messages',
        verbose_name='Автор',
    )
    author_name = models.CharField(
        max_length=300,
        verbose_name='Име на автора при изпращане',
    )
    text = models.TextField(
        blank=True,
        max_length=4000,
        verbose_name='Съобщение',
    )
    reply_to = models.ForeignKey(
        'self',
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name='replies',
        verbose_name='Отговор на',
    )
    mentions = models.ManyToManyField(
        User,
        blank=True,
        related_name='team_chat_mentions',
        verbose_name='Споменати потребители',
    )
    discussion = models.ForeignKey(
        'TeamChatDiscussion',
        on_delete=models.CASCADE,
        null=True,
        blank=True,
        related_name='messages',
        verbose_name='Дискусия',
    )
    created_at = models.DateTimeField(
        auto_now_add=True,
        db_index=True,
        verbose_name='Изпратено на',
    )
    updated_at = models.DateTimeField(
        auto_now=True,
        db_index=True,
        verbose_name='Обновено на',
    )
    edited_at = models.DateTimeField(
        null=True,
        blank=True,
        verbose_name='Редактирано на',
    )
    deleted_at = models.DateTimeField(
        null=True,
        blank=True,
        db_index=True,
        verbose_name='Изтрито на',
    )
    deleted_by = models.ForeignKey(
        User,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name='deleted_team_chat_messages',
        verbose_name='Изтрито от',
    )
    is_pinned = models.BooleanField(
        default=False,
        db_index=True,
        verbose_name='Закачено',
    )
    pinned_at = models.DateTimeField(
        null=True,
        blank=True,
        verbose_name='Закачено на',
    )
    pinned_by = models.ForeignKey(
        User,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name='pinned_team_chat_messages',
        verbose_name='Закачено от',
    )

    class Meta:
        verbose_name = 'Съобщение в екипния чат'
        verbose_name_plural = 'Съобщения в екипния чат'
        ordering = ('created_at', 'pk')
        default_permissions = ()

    def __str__(self):
        return f'{self.author_name}: {self.text[:80]}'


class TeamChatSharedObject(models.Model):
    message = models.ForeignKey(
        TeamChatMessage,
        on_delete=models.CASCADE,
        related_name='shared_objects',
        verbose_name='Съобщение',
    )
    content_type = models.ForeignKey(
        ContentType,
        on_delete=models.CASCADE,
        related_name='+',
        verbose_name='Тип на записа',
    )
    object_id = models.CharField(
        max_length=64,
        verbose_name='ID на записа',
    )
    content_object = GenericForeignKey(
        'content_type',
        'object_id',
        for_concrete_model=False,
    )
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        verbose_name = 'Споделен запис в екипния чат'
        verbose_name_plural = 'Споделени записи в екипния чат'
        default_permissions = ()
        constraints = [
            models.UniqueConstraint(
                fields=('message', 'content_type', 'object_id'),
                name='unique_team_chat_shared_obj',
            ),
        ]
        indexes = [
            models.Index(
                fields=('content_type', 'object_id'),
                name='team_chat_shared_obj_idx',
            ),
        ]

    def __str__(self):
        return f'{self.content_type_id}:{self.object_id}'


class TeamChatReaction(models.Model):
    class Emoji(models.TextChoices):
        LIKE = '👍', 'Харесвам'
        DONE = '✅', 'Готово'
        SEEN = '👀', 'Прегледано'
        IMPORTANT = '❗', 'Важно'

    message = models.ForeignKey(
        TeamChatMessage,
        on_delete=models.CASCADE,
        related_name='reactions',
        verbose_name='Съобщение',
    )
    user = models.ForeignKey(
        User,
        on_delete=models.CASCADE,
        related_name='team_chat_reactions',
        verbose_name='Потребител',
    )
    emoji = models.CharField(
        max_length=8,
        choices=Emoji.choices,
        verbose_name='Реакция',
    )
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        verbose_name = 'Реакция в екипния чат'
        verbose_name_plural = 'Реакции в екипния чат'
        default_permissions = ()
        constraints = [
            models.UniqueConstraint(
                fields=('message', 'user', 'emoji'),
                name='unique_team_chat_reaction',
            ),
        ]

    def __str__(self):
        return f'{self.message_id}:{self.user_id}:{self.emoji}'


class TeamChatMessageRevision(models.Model):
    class Event(models.TextChoices):
        EDITED = 'edited', 'Редактирано'
        DELETED = 'deleted', 'Изтрито'
        PINNED = 'pinned', 'Закачено'
        UNPINNED = 'unpinned', 'Откачено'

    message = models.ForeignKey(
        TeamChatMessage,
        on_delete=models.CASCADE,
        related_name='revisions',
        verbose_name='Съобщение',
    )
    event = models.CharField(
        max_length=12,
        choices=Event.choices,
        verbose_name='Действие',
    )
    previous_text = models.TextField(
        blank=True,
        verbose_name='Предишен текст',
    )
    actor = models.ForeignKey(
        User,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name='team_chat_revision_actions',
        verbose_name='Извършено от',
    )
    actor_name = models.CharField(
        max_length=300,
        verbose_name='Име при извършване',
    )
    created_at = models.DateTimeField(
        auto_now_add=True,
        verbose_name='Извършено на',
    )

    class Meta:
        verbose_name = 'Ревизия на съобщение в екипния чат'
        verbose_name_plural = 'Ревизии на съобщенията в екипния чат'
        ordering = ('-created_at', '-pk')
        default_permissions = ()

    def __str__(self):
        return f'{self.get_event_display()} — {self.message_id}'


class TeamChatReadState(models.Model):
    user = models.OneToOneField(
        User,
        on_delete=models.CASCADE,
        related_name='team_chat_read_state',
        verbose_name='Потребител',
    )
    last_read_message_id = models.PositiveBigIntegerField(
        default=0,
        verbose_name='Последно прочетено съобщение',
    )
    read_at = models.DateTimeField(
        auto_now=True,
        verbose_name='Прочетено на',
    )

    class Meta:
        verbose_name = 'Състояние на екипния чат'
        verbose_name_plural = 'Състояния на екипния чат'
        default_permissions = ()

    def __str__(self):
        return f'{self.user} — {self.last_read_message_id}'


class TeamChatDiscussion(models.Model):
    class Status(models.TextChoices):
        OPEN = 'open', 'Отворена'
        RESOLVED = 'resolved', 'Приключена'

    class Visibility(models.TextChoices):
        TEAM = 'team', 'Целият екип'
        GROUPS = 'groups', 'Избрани роли'
        PRIVATE = 'private', 'Конкретни хора'

    title = models.CharField(
        max_length=200,
        verbose_name='Заглавие',
    )
    created_by = models.ForeignKey(
        User,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name='created_team_chat_discussions',
        verbose_name='Създадена от',
    )
    created_by_name = models.CharField(
        max_length=300,
        verbose_name='Име на създателя',
    )
    participants = models.ManyToManyField(
        User,
        blank=True,
        related_name='team_chat_discussions',
        verbose_name='Участници',
    )
    visibility = models.CharField(
        max_length=12,
        choices=Visibility.choices,
        default=Visibility.TEAM,
        db_index=True,
        verbose_name='Достъп',
    )
    allowed_groups = models.ManyToManyField(
        Group,
        blank=True,
        related_name='allowed_team_chat_discussions',
        verbose_name='Роли с достъп',
    )
    allowed_users = models.ManyToManyField(
        User,
        blank=True,
        related_name='allowed_team_chat_discussions',
        verbose_name='Потребители с достъп',
    )
    origin_message = models.OneToOneField(
        TeamChatMessage,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name='origin_discussion',
        verbose_name='Начално съобщение',
    )
    source_content_type = models.ForeignKey(
        ContentType,
        on_delete=models.CASCADE,
        null=True,
        blank=True,
        related_name='+',
        verbose_name='Тип на административния запис',
    )
    source_object_id = models.CharField(
        max_length=64,
        null=True,
        blank=True,
        verbose_name='ID на административния запис',
    )
    source_object = GenericForeignKey(
        'source_content_type',
        'source_object_id',
        for_concrete_model=False,
    )
    status = models.CharField(
        max_length=12,
        choices=Status.choices,
        default=Status.OPEN,
        db_index=True,
        verbose_name='Състояние',
    )
    created_at = models.DateTimeField(
        auto_now_add=True,
        verbose_name='Създадена на',
    )
    updated_at = models.DateTimeField(
        auto_now=True,
        db_index=True,
        verbose_name='Обновена на',
    )
    resolved_at = models.DateTimeField(
        null=True,
        blank=True,
        verbose_name='Приключена на',
    )
    resolved_by = models.ForeignKey(
        User,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name='resolved_team_chat_discussions',
        verbose_name='Приключена от',
    )
    resolved_by_name = models.CharField(
        max_length=300,
        blank=True,
        verbose_name='Име при приключване',
    )

    class Meta:
        verbose_name = 'Дискусия в екипния чат'
        verbose_name_plural = 'Дискусии в екипния чат'
        ordering = ('-updated_at', '-pk')
        default_permissions = ()
        permissions = (
            (
                'manage_team_chat_discussion_access',
                'Може да управлява достъпа до екипни дискусии',
            ),
        )
        constraints = [
            models.CheckConstraint(
                condition=(
                    models.Q(
                        source_content_type__isnull=True,
                        source_object_id__isnull=True,
                    )
                    | models.Q(
                        source_content_type__isnull=False,
                        source_object_id__isnull=False,
                    )
                ),
                name='team_chat_discussion_source_pair',
            ),
            models.CheckConstraint(
                condition=(
                    models.Q(origin_message__isnull=True)
                    | models.Q(source_content_type__isnull=True)
                ),
                name='team_discussion_single_origin',
            ),
        ]
        indexes = [
            models.Index(
                fields=('status', 'updated_at'),
                name='team_discussion_status_idx',
            ),
            models.Index(
                fields=('source_content_type', 'source_object_id'),
                name='team_discussion_source_idx',
            ),
        ]

    def __str__(self):
        return self.title


class TeamChatDiscussionReadState(models.Model):
    discussion = models.ForeignKey(
        TeamChatDiscussion,
        on_delete=models.CASCADE,
        related_name='read_states',
        verbose_name='Дискусия',
    )
    user = models.ForeignKey(
        User,
        on_delete=models.CASCADE,
        related_name='team_chat_discussion_read_states',
        verbose_name='Потребител',
    )
    last_read_message_id = models.PositiveBigIntegerField(
        default=0,
        verbose_name='Последно прочетено съобщение',
    )
    read_at = models.DateTimeField(
        auto_now=True,
        verbose_name='Прочетено на',
    )

    class Meta:
        verbose_name = 'Прочит на екипна дискусия'
        verbose_name_plural = 'Прочити на екипни дискусии'
        default_permissions = ()
        constraints = [
            models.UniqueConstraint(
                fields=('discussion', 'user'),
                name='unique_team_discussion_read',
            ),
        ]

    def __str__(self):
        return f'{self.discussion_id}:{self.user_id}:{self.last_read_message_id}'


class TeamChatAttachment(models.Model):
    id = models.UUIDField(
        primary_key=True,
        default=uuid.uuid4,
        editable=False,
    )
    message = models.ForeignKey(
        TeamChatMessage,
        on_delete=models.CASCADE,
        related_name='attachments',
        verbose_name='Съобщение',
    )
    uploaded_by = models.ForeignKey(
        User,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name='team_chat_attachments',
        verbose_name='Качено от',
    )
    uploaded_by_name = models.CharField(
        max_length=300,
        verbose_name='Име на качилия',
    )
    image = models.ImageField(
        storage=team_chat_protected_storage,
        upload_to=team_chat_attachment_upload_path,
        width_field='width',
        height_field='height',
        verbose_name='Изображение',
    )
    thumbnail = models.ImageField(
        storage=team_chat_protected_storage,
        upload_to=team_chat_attachment_thumbnail_upload_path,
        verbose_name='Миниатюра',
    )
    original_name = models.CharField(
        max_length=255,
        blank=True,
        verbose_name='Оригинално име',
    )
    original_format = models.CharField(
        max_length=12,
        verbose_name='Оригинален формат',
    )
    content_type = models.CharField(
        max_length=40,
        default='image/webp',
        verbose_name='MIME тип',
    )
    byte_size = models.PositiveIntegerField(
        verbose_name='Размер в байтове',
    )
    width = models.PositiveIntegerField(verbose_name='Ширина')
    height = models.PositiveIntegerField(verbose_name='Височина')
    is_animated = models.BooleanField(
        default=False,
        verbose_name='Анимирано',
    )
    alt_text = models.CharField(
        max_length=255,
        blank=True,
        verbose_name='Алтернативен текст',
    )
    created_at = models.DateTimeField(
        auto_now_add=True,
        db_index=True,
        verbose_name='Качено на',
    )

    class Meta:
        verbose_name = 'Изображение в екипния чат'
        verbose_name_plural = 'Изображения в екипния чат'
        ordering = ('created_at', 'pk')
        default_permissions = ()
        indexes = [
            models.Index(
                fields=('uploaded_by', 'created_at'),
                name='team_attachment_rate_idx',
            ),
        ]

    def __str__(self):
        return f'{self.message_id}: {self.original_name or self.pk}'


class NotificationPreference(models.Model):
    user = models.OneToOneField(
        User,
        on_delete=models.CASCADE,
        related_name='notification_preferences',
        verbose_name='Потребител',
    )
    general_enabled = models.BooleanField(
        default=True,
        verbose_name='Официални известия',
    )
    points_enabled = models.BooleanField(
        default=True,
        verbose_name='Получени точки',
    )
    levels_enabled = models.BooleanField(
        default=True,
        verbose_name='Нови нива',
    )
    badges_enabled = models.BooleanField(
        default=True,
        verbose_name='Получени значки',
    )
    missions_enabled = models.BooleanField(
        default=True,
        verbose_name='Завършени мисии',
    )
    rewards_enabled = models.BooleanField(
        default=True,
        verbose_name='Дигитални награди',
    )
    posts_enabled = models.BooleanField(default=True, verbose_name='Нови публикации')
    events_enabled = models.BooleanField(default=True, verbose_name='Събития и напомняния')
    polls_enabled = models.BooleanField(default=True, verbose_name='Нови анкети')
    memes_enabled = models.BooleanField(default=True, verbose_name='Меме на седмицата')
    changelog_enabled = models.BooleanField(default=True, verbose_name='Промени по сайта')
    comment_replies_enabled = models.BooleanField(default=True, verbose_name='Отговори на коментари')
    submissions_enabled = models.BooleanField(default=True, verbose_name='Решения за предложения')
    mission_available_enabled = models.BooleanField(default=True, verbose_name='Нови мисии')
    security_enabled = models.BooleanField(default=True, verbose_name='Сигурност на профила')
    updated_at = models.DateTimeField(auto_now=True, verbose_name='Обновени на')

    class Meta:
        verbose_name = 'Настройки за известия'
        verbose_name_plural = 'Настройки за известия'

    def __str__(self):
        return f'Известия на {self.user}'


class PushSubscription(models.Model):
    """A browser push endpoint, optionally linked to an authenticated user."""

    user = models.ForeignKey(
        User,
        on_delete=models.CASCADE,
        related_name='push_subscriptions',
        verbose_name='Потребител',
        null=True,
        blank=True,
    )
    # Browser endpoints can be much longer than MySQL's safe indexed varchar
    # length under utf8mb4. Store the full value unindexed and index its digest.
    endpoint = models.TextField(verbose_name='Адрес за известия (endpoint)')
    endpoint_hash = models.CharField(
        max_length=64,
        unique=True,
        editable=False,
        verbose_name='SHA-256 на Push endpoint-а',
    )
    management_token_hash = models.CharField(
        max_length=64,
        blank=True,
        editable=False,
        verbose_name='SHA-256 на токена за управление',
    )
    p256dh = models.CharField(max_length=255, verbose_name='Публичен ключ на браузъра')
    auth = models.CharField(max_length=255, verbose_name='Auth ключ на браузъра')
    user_agent = models.CharField(max_length=255, blank=True, verbose_name='Браузър')
    active = models.BooleanField(default=True, verbose_name='Активен')
    general_enabled = models.BooleanField(default=True, verbose_name='Официални известия')
    posts_enabled = models.BooleanField(default=True, verbose_name='Нови публикации')
    events_enabled = models.BooleanField(default=True, verbose_name='Събития и напомняния')
    polls_enabled = models.BooleanField(default=True, verbose_name='Нови анкети')
    memes_enabled = models.BooleanField(default=True, verbose_name='Меме на седмицата')
    changelog_enabled = models.BooleanField(default=True, verbose_name='Промени по сайта')
    failure_count = models.PositiveSmallIntegerField(default=0, verbose_name='Поредни грешки')
    created_at = models.DateTimeField(auto_now_add=True, verbose_name='Създаден на')
    updated_at = models.DateTimeField(auto_now=True, verbose_name='Обновен на')
    last_success_at = models.DateTimeField(null=True, blank=True, verbose_name='Последно успешно изпращане')

    class Meta:
        verbose_name = 'Push абонамент'
        verbose_name_plural = 'Push абонаменти'
        ordering = ('-updated_at',)
        indexes = [
            models.Index(fields=('user', 'active'), name='push_user_active_idx'),
        ]

    def __str__(self):
        owner = self.user or 'Анонимно устройство'
        return f'{owner} — {self.endpoint[:60]}'

    @staticmethod
    def digest_endpoint(endpoint):
        return hashlib.sha256(endpoint.encode('utf-8')).hexdigest()

    @staticmethod
    def digest_management_token(token):
        return hashlib.sha256(token.encode('utf-8')).hexdigest()

    def management_token_matches(self, token):
        if not token or not self.management_token_hash:
            return False
        return secrets.compare_digest(
            self.management_token_hash,
            self.digest_management_token(token),
        )

    def save(self, *args, **kwargs):
        self.endpoint_hash = self.digest_endpoint(self.endpoint)
        return super().save(*args, **kwargs)


class PushDelivery(models.Model):
    class Status(models.TextChoices):
        PENDING = 'pending', 'Изчаква'
        SENT = 'sent', 'Изпратено'
        FAILED = 'failed', 'Неуспешно'
        CANCELLED = 'cancelled', 'Отказано'

    subscription = models.ForeignKey(
        PushSubscription,
        on_delete=models.CASCADE,
        related_name='deliveries',
        verbose_name='Push абонамент',
    )
    notification = models.ForeignKey(
        Notification,
        on_delete=models.CASCADE,
        related_name='push_deliveries',
        verbose_name='Известие',
    )
    status = models.CharField(
        max_length=10,
        choices=Status.choices,
        default=Status.PENDING,
        verbose_name='Статус',
    )
    attempts = models.PositiveSmallIntegerField(default=0, verbose_name='Опити')
    last_attempt_at = models.DateTimeField(null=True, blank=True, verbose_name='Последен опит')
    sent_at = models.DateTimeField(null=True, blank=True, verbose_name='Изпратено на')
    cancelled_at = models.DateTimeField(null=True, blank=True, verbose_name='Отказано на')
    created_at = models.DateTimeField(auto_now_add=True, verbose_name='Създадено на')

    class Meta:
        verbose_name = 'Push доставка'
        verbose_name_plural = 'Push доставки'
        constraints = [
            models.UniqueConstraint(
                fields=('subscription', 'notification'),
                name='blog_unique_push_delivery',
            ),
        ]
        indexes = [
            models.Index(fields=('status', 'created_at'), name='push_delivery_status_idx'),
        ]

    def __str__(self):
        return f'{self.notification_id} → {self.subscription_id} ({self.status})'


class GamificationNotification(Notification):
    """Admin-only proxy used to keep automatic game events separate."""

    class Meta:
        proxy = True
        verbose_name = 'Известие от геймификацията'
        verbose_name_plural = 'Известия от геймификацията'
        ordering = ['-created_at']


class TermsOfService(models.Model):
    user = models.ForeignKey(User, on_delete=models.SET_NULL, null=True, blank=True, verbose_name="Автор", help_text="Авторът, който е създал/редактирал условията.")
    content = models.TextField(null=False, help_text="Пълният текст на Условията за ползване. Поддържа се Markdown.", verbose_name="Текст")
    date = models.DateTimeField(auto_now_add=True, help_text="Дата на последната промяна.", verbose_name="Дата")

    def __str__(self):
        username = self.user.username if self.user else "изтрит потребител"
        return f"{self.content} качено на : {username}"

    class Meta:
        verbose_name = "Условие за ползване"
        verbose_name_plural = "Условия за ползване"

class PrivacyPolicy(models.Model):
    user = models.ForeignKey(User, on_delete=models.SET_NULL, null=True, blank=True, verbose_name="Автор", help_text="Авторът, който е създал/редактирал политиката.")
    content = models.TextField(null=False, help_text="Пълният текст на Политиката за поверителност. Поддържа се Markdown.", verbose_name="Текст")
    date = models.DateTimeField(auto_now_add=True, help_text="Дата на последната промяна.", verbose_name="Дата")

    def __str__(self):
        username = self.user.username if self.user else "изтрит потребител"
        return f"{self.content} качено на : {username}"

    class Meta:
        verbose_name = "Политика за поверителност"
        verbose_name_plural = "Политики за поверителност"

class PostImage(models.Model):
    post = models.ForeignKey(Posts, related_name='images', on_delete=models.CASCADE, help_text="Публикацията, към която е свързана тази снимка.", verbose_name="Публикация")
    image = models.ImageField(upload_to=post_gallery_upload_path, validators=[validate_image_upload_size], help_text="Файлът с изображението.", verbose_name="Изображение")
    display_image = models.ImageField(
        upload_to=post_gallery_display_upload_path, blank=True,
        verbose_name="Изображение за показване",
    )
    thumbnail_image = models.ImageField(
        upload_to=post_gallery_thumbnail_upload_path, blank=True,
        verbose_name="Миниатюра",
    )
    title = models.CharField(
        max_length=150,
        blank=True,
        verbose_name="Заглавие",
        help_text="Кратко видимо заглавие или описание под снимката.",
    )
    alt_text = models.CharField(
        max_length=255,
        blank=True,
        verbose_name="Алтернативен текст",
        help_text="Опишете какво има на снимката за екранни четци и търсачки.",
    )
    position = models.PositiveIntegerField(
        default=0,
        verbose_name="Позиция",
        help_text="Редът на снимката в галерията.",
    )
    is_featured = models.BooleanField(
        default=False,
        verbose_name="Водеща снимка",
        help_text="Водещата снимка се показва по-голяма и първа в галерията.",
    )
    focus_x = models.PositiveSmallIntegerField(
        default=50,
        validators=[MinValueValidator(0), MaxValueValidator(100)],
        verbose_name="Хоризонтален фокус (%)",
        help_text="0 е левият край, 50 е центърът, а 100 е десният край.",
    )
    focus_y = models.PositiveSmallIntegerField(
        default=50,
        validators=[MinValueValidator(0), MaxValueValidator(100)],
        verbose_name="Вертикален фокус (%)",
        help_text="0 е горният край, 50 е центърът, а 100 е долният край.",
    )
    file_hash = models.CharField(
        max_length=64,
        null=True,
        blank=True,
        editable=False,
        verbose_name="SHA-256 отпечатък",
    )

    def __str__(self):
        name = self.title or (self.image.name.rsplit('/', 1)[-1] if self.image else '')
        return f"Снимка: {name}" if name else "Снимка"

    class Meta:
        verbose_name = "Снимка към публикация"
        verbose_name_plural = "Снимки към публикации"
        ordering = ('position', 'pk')
        constraints = [
            models.UniqueConstraint(
                fields=('post', 'file_hash'),
                name='unique_post_image_content',
            ),
            models.CheckConstraint(
                condition=models.Q(focus_x__gte=0, focus_x__lte=100),
                name='post_image_focus_x_0_100',
            ),
            models.CheckConstraint(
                condition=models.Q(focus_y__gte=0, focus_y__lte=100),
                name='post_image_focus_y_0_100',
            ),
        ]

    def save(self, *args, **kwargs):
        new_image = bool(self.image and not getattr(self.image, '_committed', True))
        update_fields = kwargs.get('update_fields')
        process_image = new_image and (update_fields is None or 'image' in update_fields)
        if self.image:
            if not self.file_hash or new_image:
                uploaded_file = getattr(self.image, 'file', None)
                self.file_hash = (
                    getattr(uploaded_file, '_post_image_sha256', None)
                    or calculate_file_sha256(self.image)
                )

        if update_fields is not None and self.file_hash:
            kwargs['update_fields'] = tuple(set(update_fields) | {'file_hash'})

        with transaction.atomic():
            if (
                self.post_id
                and self.file_hash
                and type(self).objects.filter(
                    post_id=self.post_id,
                    file_hash=self.file_hash,
                ).exclude(pk=self.pk).exists()
            ):
                raise ValidationError({
                    'image': 'Тази снимка вече присъства в галерията.'
                })
            if self.is_featured and self.post_id:
                type(self).objects.filter(
                    post_id=self.post_id,
                    is_featured=True,
                ).exclude(pk=self.pk).update(is_featured=False)
            if process_image:
                validate_image_upload_size(self.image)
                variants = make_post_image_variants(self.image.file, self.file_hash)
                if variants:
                    self.display_image = variants[0]
                    self.thumbnail_image = variants[1]
                else:
                    self.display_image = None
                    self.thumbnail_image = None
                if update_fields is not None:
                    kwargs['update_fields'] = tuple(set(kwargs['update_fields']) | {
                        'display_image', 'thumbnail_image',
                    })
            pending_fields = [
                field for field in (self.image, self.display_image, self.thumbnail_image)
                if field and not getattr(field, '_committed', True)
            ]
            try:
                return super().save(*args, **kwargs)
            except Exception:
                # Django's DB transaction cannot roll back files already written
                # by FileField.pre_save. Only remove files from this failed save.
                for field in pending_fields:
                    if field._committed and field.name:
                        field.storage.delete(field.name)
                raise

class PostDocument(models.Model):
    post = models.ForeignKey(Posts, related_name='documents', on_delete=models.CASCADE, help_text="Публикацията, към която е свързан този документ.", verbose_name="Публикация")
    file = models.FileField(
        upload_to=post_document_upload_path,
        validators=[
            FileExtensionValidator(allowed_extensions=DOCUMENT_EXTENSIONS),
            validate_document_upload_size,
        ],
        help_text="Файлът с документа (PDF, DOCX, DOC, XLSX, XLS, PPTX, PPT, ZIP, RAR, 7Z, CSV, TXT, JSON, RTF).",
        verbose_name="Файл",
    )
    uploaded_at = models.DateTimeField(auto_now_add=True, help_text="Дата и час на качване на документа.", verbose_name="Качен на")

    def __str__(self):
        return self.file.name

    class Meta:
        verbose_name = "Документ към публикация"
        verbose_name_plural = "Документи към публикации"


def post_video_source_path(instance, filename):
    return f'{instance.pk}/original'


def post_video_file_path(instance, filename):
    # Not below posts/<id>/: a video is uploaded before a new post is saved.
    # The random part keeps videos of unpublished posts from being guessed.
    return f'post-videos/{instance.pk}/{uuid.uuid4().hex}.mp4'


def post_video_poster_path(instance, filename):
    return f'post-videos/{instance.pk}/{uuid.uuid4().hex}.jpg'


class PostVideo(models.Model):
    """A video in a post, kept on our own server.

    The uploaded original is private. The server makes a small copy for the
    web from it (blog/videos.py) and then deletes the original.
    """

    class Status(models.TextChoices):
        UPLOADING = 'uploading', 'Качва се'
        QUEUED = 'queued', 'Чака обработка'
        PROCESSING = 'processing', 'Обработва се'
        READY = 'ready', 'Готово'
        FAILED = 'failed', 'Неуспешно'

    post = models.ForeignKey(
        Posts, related_name='videos', on_delete=models.CASCADE, null=True, blank=True,
        verbose_name='Публикация', help_text='Празно, докато публикацията не е записана.',
    )
    title = models.CharField(
        max_length=150, blank=True, verbose_name='Заглавие',
        help_text='Показва се под видеото. По избор.',
    )
    position = models.PositiveIntegerField(default=0, verbose_name='Позиция')
    status = models.CharField(
        max_length=12, choices=Status.choices, default=Status.UPLOADING, verbose_name='Състояние',
    )
    error = models.CharField(max_length=300, blank=True, verbose_name='Причина за грешката')
    progress = models.PositiveSmallIntegerField(default=0, verbose_name='Обработено (%)')
    source = models.FileField(
        storage=protected_video_storage, upload_to=post_video_source_path, blank=True,
        verbose_name='Качен оригинал', help_text='Изтрива се, щом видеото стане готово.',
    )
    video = models.FileField(upload_to=post_video_file_path, blank=True, verbose_name='Видео за сайта')
    poster = models.FileField(upload_to=post_video_poster_path, blank=True, verbose_name='Кадър преди пускане')
    original_name = models.CharField(max_length=200, blank=True, verbose_name='Име на файла')
    original_size = models.PositiveBigIntegerField(default=0, verbose_name='Размер на оригинала')
    size = models.PositiveBigIntegerField(default=0, verbose_name='Размер на сайта')
    duration = models.PositiveIntegerField(default=0, verbose_name='Продължителност (секунди)')
    width = models.PositiveIntegerField(default=0, verbose_name='Ширина')
    height = models.PositiveIntegerField(default=0, verbose_name='Височина')
    uploaded_by = models.ForeignKey(
        settings.AUTH_USER_MODEL, on_delete=models.SET_NULL, null=True, blank=True,
        related_name='uploaded_post_videos', verbose_name='Качено от',
    )
    attempts = models.PositiveSmallIntegerField(default=0, editable=False, verbose_name='Опити за обработка')
    heartbeat_at = models.DateTimeField(null=True, blank=True, editable=False, verbose_name='Последен знак от обработката')
    created_at = models.DateTimeField(auto_now_add=True, verbose_name='Качено на')

    class Meta:
        verbose_name = 'Видео към публикация'
        verbose_name_plural = 'Видеа към публикации'
        ordering = ('position', 'pk')

    def __str__(self):
        return self.title or self.original_name or f'Видео {self.pk}'


class Event(models.Model):
    title = models.CharField(max_length=255, verbose_name="Заглавие", help_text="Име на събитието.")
    start_datetime = models.DateTimeField(verbose_name="Начална дата и час", help_text="Кога започва събитието.")
    end_datetime = models.DateTimeField(blank=True, null=True, verbose_name="Крайна дата и час (по избор)", help_text="Кога приключва събитието (ако е приложимо).")
    location = models.CharField(max_length=255, verbose_name="Местоположение", help_text="Къде ще се проведе събитието.")
    category = models.CharField(
        max_length=100,
        choices=[
            ('Academic', 'Академично'),
            ('Sports', 'Спортно'),
            ('Arts', 'Изкуства'),
            ('Community', 'Общностно'),
            ('Holiday', 'Празник'),
            ('Other', 'Друго'),
        ],
        verbose_name="Категория",
        help_text="Тип на събитието.",
    )
    description = models.TextField(verbose_name="Описание", help_text="Подробно описание на събитието. Поддържа се Markdown.")
    attendees_text = models.CharField(max_length=255, verbose_name="Участници (текст)", help_text="Кой може да присъства (напр. 'Всички ученици', '8-12 клас').")
    published = models.BooleanField(default=True, verbose_name="Публикувано", help_text="Отбележете, за да се показва събитието на сайта.")
    created_at = models.DateTimeField(auto_now_add=True, verbose_name="Създадено на", help_text="Дата на създаване на записа за събитието.")
    publication_notified_at = models.DateTimeField(
        null=True,
        blank=True,
        editable=False,
        verbose_name="Известие за публикуване изпратено на",
    )
    reminder_notified_at = models.DateTimeField(
        null=True,
        blank=True,
        editable=False,
        verbose_name="Напомняне изпратено на",
    )
    auto_key = models.CharField(
        max_length=80,
        blank=True,
        default='',
        editable=False,
        db_index=True,
        verbose_name="Автоматичен ключ",
        help_text="Попълва се, когато събитието е създадено от календара (празници или график на МОН).",
    )
    calendar_import = models.ForeignKey(
        'SchoolCalendarImport',
        null=True,
        blank=True,
        on_delete=models.CASCADE,
        related_name='events',
        editable=False,
        verbose_name="Внос от МОН",
    )

    def __str__(self):
        return self.title

    def clean(self):
        super().clean()
        if (
            self.start_datetime
            and self.end_datetime
            and self.end_datetime <= self.start_datetime
        ):
            raise ValidationError({
                'end_datetime': "Краят на събитието трябва да е след началото."
            })

    class Meta:
        verbose_name = "Събитие"
        verbose_name_plural = "Събития"
        ordering = ['start_datetime']
        constraints = [
            models.CheckConstraint(
                condition=(
                    models.Q(end_datetime__isnull=True)
                    | models.Q(end_datetime__gt=models.F('start_datetime'))
                ),
                name='blog_event_end_after_start',
            ),
        ]


class CalendarObservance(models.Model):
    """A day the calendar marks every year (Ден на програмиста, Баба Марта…). Not a day off."""

    class Rule(models.TextChoices):
        FIXED = 'fixed', 'Всяка година на една и съща дата'
        NTH_WEEKDAY = 'nth_weekday', 'N-ти ден от седмицата в месеца (напр. втория вторник на февруари)'
        DAY_OF_YEAR = 'day_of_year', 'N-ти ден от годината (напр. 256-ия)'
        WEEK_OF = 'week_of', 'Седмицата (понеделник–неделя), в която е датата'

    WEEKDAYS = (
        (0, 'понеделник'), (1, 'вторник'), (2, 'сряда'), (3, 'четвъртък'),
        (4, 'петък'), (5, 'събота'), (6, 'неделя'),
    )
    NTH_CHOICES = ((1, 'първия'), (2, 'втория'), (3, 'третия'), (4, 'четвъртия'), (-1, 'последния'))

    title = models.CharField(max_length=200, verbose_name="Име")
    description = models.TextField(blank=True, default='', verbose_name="Описание", help_text="Показва се в събитието. Поддържа се Markdown.")
    rule = models.CharField(max_length=15, choices=Rule.choices, default=Rule.FIXED, verbose_name="Кога е")
    month = models.PositiveSmallIntegerField(
        null=True, blank=True, validators=[MinValueValidator(1), MaxValueValidator(12)], verbose_name="Месец",
        help_text="1–12. За „всяка година на една и съща дата“ и за „N-ти ден от седмицата“.",
    )
    day = models.PositiveSmallIntegerField(
        null=True, blank=True, validators=[MinValueValidator(1), MaxValueValidator(31)], verbose_name="Ден от месеца",
    )
    weekday = models.PositiveSmallIntegerField(null=True, blank=True, choices=WEEKDAYS, verbose_name="Ден от седмицата")
    nth = models.SmallIntegerField(null=True, blank=True, choices=NTH_CHOICES, verbose_name="Кой поред")
    day_of_year = models.PositiveSmallIntegerField(
        null=True, blank=True, validators=[MinValueValidator(1), MaxValueValidator(366)], verbose_name="Ден от годината",
    )
    duration_days = models.PositiveSmallIntegerField(
        default=1, validators=[MinValueValidator(1), MaxValueValidator(31)], verbose_name="Продължителност (дни)",
        help_text="1 за един ден, 7 за седмица.",
    )
    move_off_weekend = models.BooleanField(
        default=False, verbose_name="Ако е събота или неделя — в понеделник",
        help_text="Напр. първият учебен ден.",
    )
    category = models.CharField(
        max_length=100,
        choices=[('Academic', 'Академично'), ('Community', 'Общностно'), ('Arts', 'Изкуства'), ('Sports', 'Спортно'), ('Other', 'Друго')],
        default='Other',
        verbose_name="Категория в календара",
    )
    is_active = models.BooleanField(default=True, verbose_name="Показва се в календара")
    created_at = models.DateTimeField(auto_now_add=True, verbose_name="Създадено на")
    updated_at = models.DateTimeField(auto_now=True, verbose_name="Променено на")

    class Meta:
        verbose_name = "Отбелязван ден"
        verbose_name_plural = "Отбелязвани дни"
        ordering = ('month', 'day', 'title')

    def __str__(self):
        return self.title

    def clean(self):
        super().clean()
        errors = {}
        if self.rule in (self.Rule.FIXED, self.Rule.WEEK_OF):
            if not self.month:
                errors['month'] = 'Изберете месец.'
            if not self.day:
                errors['day'] = 'Изберете ден.'
            if self.month and self.day:
                try:
                    date(2024, self.month, self.day)  # a leap year allows 29 February
                except ValueError:
                    errors['day'] = 'Такава дата няма.'
        elif self.rule == self.Rule.NTH_WEEKDAY:
            if not self.month:
                errors['month'] = 'Изберете месец.'
            if self.weekday is None:
                errors['weekday'] = 'Изберете ден от седмицата.'
            if not self.nth:
                errors['nth'] = 'Изберете кой поред.'
        elif self.rule == self.Rule.DAY_OF_YEAR and not self.day_of_year:
            errors['day_of_year'] = 'Въведете кой ден от годината.'
        if errors:
            raise ValidationError(errors)

    def date_in(self, year):
        """The first day of the observance in `year`, or None if it cannot be computed."""
        if self.rule == self.Rule.FIXED:
            try:
                start = date(year, self.month, self.day)
            except (TypeError, ValueError):
                return None
        elif self.rule == self.Rule.NTH_WEEKDAY:
            if not self.month or self.weekday is None or not self.nth:
                return None
            if self.nth > 0:
                first = date(year, self.month, 1)
                start = first + timedelta(days=(self.weekday - first.weekday()) % 7 + 7 * (self.nth - 1))
                if start.month != self.month:
                    return None
            else:
                last = (date(year + (self.month == 12), self.month % 12 + 1, 1) - timedelta(days=1))
                start = last - timedelta(days=(last.weekday() - self.weekday) % 7)
        elif self.rule == self.Rule.WEEK_OF:
            try:
                day = date(year, self.month, self.day)
            except (TypeError, ValueError):
                return None
            return day - timedelta(days=day.weekday())
        elif self.rule == self.Rule.DAY_OF_YEAR:
            if not self.day_of_year:
                return None
            start = date(year, 1, 1) + timedelta(days=self.day_of_year - 1)
            if start.year != year:
                return None
        else:
            return None
        if self.move_off_weekend and start.weekday() >= 5:
            start += timedelta(days=7 - start.weekday())
        return start


class SchoolCalendarImport(models.Model):
    """Vacations and non-school days read from the MON page for one school year.

    Its events are created unpublished. A person approves the import, or it is
    published on its own after a few days when the dates passed the check.
    """

    class Status(models.TextChoices):
        PENDING = 'pending', 'Чака одобрение'
        NEEDS_REVIEW = 'needs_review', 'За ръчен преглед'
        PUBLISHED = 'published', 'Публикувано'
        REJECTED = 'rejected', 'Отхвърлено'
        REPLACED = 'replaced', 'Заменено от по-нов график'

    school_year = models.CharField(max_length=9, verbose_name="Учебна година")
    order_reference = models.CharField(max_length=120, blank=True, default='', verbose_name="Заповед")
    source_url = models.URLField(max_length=300, verbose_name="Източник")
    source_text = models.TextField(verbose_name="Текст от МОН")
    source_hash = models.CharField(max_length=64, unique=True, editable=False)
    status = models.CharField(
        max_length=15,
        choices=Status.choices,
        default=Status.PENDING,
        db_index=True,
        verbose_name="Статус",
    )
    verification_note = models.TextField(blank=True, default='', verbose_name="Резултат от проверката")
    auto_publish_at = models.DateTimeField(null=True, blank=True, verbose_name="Пуска се автоматично на")
    published_at = models.DateTimeField(null=True, blank=True, verbose_name="Публикувано на")
    ai_model = models.CharField(max_length=120, blank=True, default='', verbose_name="ИИ модел")
    created_at = models.DateTimeField(auto_now_add=True, verbose_name="Намерено на")

    class Meta:
        verbose_name = "Ваканции от МОН"
        verbose_name_plural = "Ваканции от МОН"
        ordering = ('-created_at',)

    def __str__(self):
        return f"Ваканции {self.school_year}"


class ScheduleEntry(models.Model):
    """One lesson period for a class. Entries are replaced together by CSV import."""

    class_name = models.CharField(max_length=32, verbose_name="Клас")
    lesson_number = models.PositiveSmallIntegerField(verbose_name="Час")
    monday = models.CharField(max_length=255, blank=True, verbose_name="Понеделник")
    tuesday = models.CharField(max_length=255, blank=True, verbose_name="Вторник")
    wednesday = models.CharField(max_length=255, blank=True, verbose_name="Сряда")
    thursday = models.CharField(max_length=255, blank=True, verbose_name="Четвъртък")
    friday = models.CharField(max_length=255, blank=True, verbose_name="Петък")

    class Meta:
        verbose_name = "Запис в учебната програма"
        verbose_name_plural = "Учебна програма"
        ordering = ("class_name", "lesson_number")
        constraints = [
            models.UniqueConstraint(
                fields=("class_name", "lesson_number"),
                name="blog_unique_schedule_class_lesson",
            ),
        ]

    def __str__(self):
        return f"{self.class_name} — {self.lesson_number}. час"


class ScheduleImport(models.Model):
    """A restorable CSV snapshot of the school schedule."""

    source_file = models.FileField(upload_to='schedule_imports/%Y/%m/', verbose_name="Качен файл")
    imported_at = models.DateTimeField(auto_now_add=True, verbose_name="Импортирана на")
    imported_by = models.ForeignKey(
        User,
        null=True,
        blank=True,
        on_delete=models.SET_NULL,
        related_name='schedule_imports',
        verbose_name="Импортирана от",
    )
    entry_count = models.PositiveIntegerField(default=0, verbose_name="Брой редове")
    is_current = models.BooleanField(default=False, verbose_name="Текуща версия")

    class Meta:
        verbose_name = "Импорт на учебна програма"
        verbose_name_plural = "История на импортираните програми"
        ordering = ('-imported_at',)

    def __str__(self):
        return f"Програма от {self.imported_at.strftime('%d.%m.%Y %H:%M')}"


class PageView(models.Model):
    path = models.CharField(
        max_length=255,
        db_index=True,
        verbose_name='Страница',
    )
    post = models.ForeignKey(
        Posts,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name='page_views',
        verbose_name='Публикация',
    )
    user = models.ForeignKey(
        User,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name='page_views',
        verbose_name='Потребител',
    )
    created_at = models.DateTimeField(auto_now_add=True, db_index=True, verbose_name="Видяна на")

    class Meta:
        verbose_name = 'Преглед на страница'
        verbose_name_plural = 'Прегледи на страници'
        ordering = ('-created_at',)
        indexes = [
            models.Index(
                fields=('post', 'created_at'),
                name='page_view_post_created_idx',
            ),
        ]

    def __str__(self):
        return self.path


class Changelog(models.Model):
    content = models.TextField(help_text="Съдържание на промените в Markdown формат.", verbose_name="Текст")
    created_at = models.DateTimeField(auto_now_add=True, help_text="Дата на създаване.", verbose_name="Създаден на")
    updated_at = models.DateTimeField(auto_now=True, help_text="Дата на последна редакция.", verbose_name="Променен на")
    is_active = models.BooleanField(default=True, help_text="Отбележете, за да се вземе предвид този запис.", verbose_name="Активен")
    notification_notified_at = models.DateTimeField(
        null=True,
        blank=True,
        editable=False,
        help_text='Кога е изпратено автоматичното известие за този запис.',
        verbose_name="Известието е изпратено на",
    )

    class Meta:
        verbose_name = "Запис в дневника на промените"
        verbose_name_plural = "Дневник на промените"
        ordering = ['-updated_at']

    def __str__(self):
        return f"Промени от {self.updated_at.strftime('%Y-%m-%d %H:%M')}"


class AIProvider(models.Model):
    """A company (or server) whose AI models the site can use. Managed in the admin."""

    class Kind(models.TextChoices):
        CLOUDFLARE = 'cloudflare', 'Cloudflare Workers AI'
        OPENAI = 'openai', 'Съвместим с OpenAI (OpenAI, Mistral, Groq, OpenRouter и др.)'
        ANTHROPIC = 'anthropic', 'Anthropic (Claude)'

    name = models.CharField(max_length=80, unique=True, verbose_name='Име')
    kind = models.CharField(max_length=12, choices=Kind.choices, default=Kind.OPENAI, verbose_name='Вид')
    is_active = models.BooleanField(
        default=False, verbose_name='Включен',
        help_text='Включете го, след като въведете ключа.',
    )
    base_url = models.URLField(
        max_length=300, blank=True, verbose_name='Адрес на API',
        help_text='Само за „Съвместим с OpenAI“, напр. https://api.openai.com/v1. За Cloudflare и Anthropic оставете празно.',
    )
    account_id = models.CharField(
        max_length=80, blank=True, verbose_name='Номер на акаунта',
        help_text='Само за Cloudflare. Празно = от настройките на сървъра.',
    )
    api_key_encrypted = models.TextField(blank=True, editable=False, verbose_name='Ключ (шифрован)')
    student_text_allowed = models.BooleanField(
        default=False, verbose_name='Може да получава текст от ученици',
        help_text=(
            'Нужно е за асистента и за модерацията. Включете го само ако условията на доставчика '
            'позволяват ученици под 18 г. и той не обучава модели с текстовете. '
            'Добавете го и в политиката за поверителност.'
        ),
    )
    note = models.CharField(max_length=300, blank=True, verbose_name='Бележка')
    last_success_at = models.DateTimeField(null=True, blank=True, editable=False, verbose_name='Последен успешен отговор')
    last_error_at = models.DateTimeField(null=True, blank=True, editable=False, verbose_name='Последна грешка на')
    last_error = models.CharField(max_length=300, blank=True, editable=False, verbose_name='Последна грешка')

    class Meta:
        verbose_name = 'ИИ доставчик'
        verbose_name_plural = 'ИИ доставчици'
        ordering = ('-is_active', 'name')

    def __str__(self):
        return self.name

    @property
    def api_key(self):
        from .ai.secrets import decrypt

        own = decrypt(self.api_key_encrypted)
        if own or self.kind != self.Kind.CLOUDFLARE:
            return own
        return settings.CF_API_TOKEN

    @property
    def cloudflare_account(self):
        return self.account_id or settings.CF_ACCOUNT_ID

    @property
    def is_configured(self):
        """Everything a request needs is filled in."""
        if not self.api_key:
            return False
        if self.kind == self.Kind.CLOUDFLARE:
            return bool(self.cloudflare_account)
        return self.kind == self.Kind.ANTHROPIC or bool(self.base_url)

    @property
    def is_ready(self):
        return self.is_active and self.is_configured


class AIModel(models.Model):
    """One model of a provider that can be chosen in „Настройки на сайта“."""

    provider = models.ForeignKey(AIProvider, on_delete=models.CASCADE, related_name='models', verbose_name='Доставчик')
    label = models.CharField(max_length=120, verbose_name='Име в менюто', help_text='Както да се вижда в настройките.')
    model_id = models.CharField(
        max_length=160, verbose_name='Име на модела при доставчика',
        help_text='Препишете го точно от страницата с модели на доставчика, напр. @cf/openai/gpt-oss-120b.',
    )
    note = models.CharField(max_length=300, blank=True, verbose_name='Бележка', help_text='Напр. цена или за какво е добър.')

    class Meta:
        verbose_name = 'ИИ модел'
        verbose_name_plural = 'ИИ модели'
        ordering = ('provider__name', 'label')
        constraints = [
            models.UniqueConstraint(fields=('provider', 'model_id'), name='unique_ai_model_per_provider'),
        ]

    def __str__(self):
        return f'{self.label} · {self.provider.name}'

    @property
    def is_ready(self):
        return self.provider.is_ready


class SiteSettings(models.Model):
    class AssistantMode(models.TextChoices):
        AI_FIRST = 'ai_first', 'ИИ отговаря сам, с данни от сайта'
        RULES_FIRST = 'rules_first', 'Първо готовите отговори, после ИИ'

    class VideoHeight(models.IntegerChoices):
        P480 = 480, '480p — най-лек файл'
        P720 = 720, '720p — препоръчително'
        P1080 = 1080, '1080p — най-ясно, но тежко'

    singleton_key = models.PositiveSmallIntegerField(
        default=1,
        unique=True,
        editable=False,
    )
    maintenance_mode = models.BooleanField(default=False, verbose_name="Режим на поддръжка", help_text="Ако е активиран, сайтът ще показва страница за поддръжка на всички потребители, които не са администратори.")
    enable_bell_suggestions = models.BooleanField(default=True, verbose_name="Активирани 'Предложения за песни'", help_text="Позволява на потребителите да предлагат песни за училищния звънец.")
    enable_weekly_poll = models.BooleanField(default=True, verbose_name="Активирана 'Седмична анкета'", help_text="Активира/деактивира показването на седмичната анкета на сайта.")
    enable_meme_of_the_week = models.BooleanField(default=True, verbose_name="Активирано 'Меме на седмицата'", help_text="Позволява на потребителите да качват и гласуват за мемета.")
    enable_user_registration = models.BooleanField(default=True, verbose_name="Активирани 'Регистрации на потребители'", help_text="Позволява на нови потребители да се регистрират в системата.")
    auto_verify_on_email_failure = models.BooleanField(
        default=False,
        verbose_name='Автоматично потвърждение при проблем с имейл услугата',
        help_text=(
            'Аварийна настройка: ако Resend не успее да изпрати писмото, '
            'новият акаунт се потвърждава автоматично. Оставете изключено '
            'при нормална работа.'
        ),
    )
    enable_program_page = models.BooleanField(default=True, verbose_name="Активирана страница 'Програма'", help_text="Показва или скрива страницата с учебната програма.")
    enable_ai = models.BooleanField(
        default=False,
        verbose_name="ИИ функции (общо копче)",
        help_text=(
            "Главното копче за изкуствения интелект. Когато е изключено, "
            "всички ИИ функции са спрени, независимо от копчетата по-долу."
        ),
    )
    enable_ai_summaries = models.BooleanField(
        default=True,
        verbose_name="ИИ: резюмета на статиите („Накратко“)",
        help_text="Автоматично кратко резюме в началото на всяка статия.",
    )
    enable_ai_moderation = models.BooleanField(
        default=True,
        verbose_name="ИИ: помощ при модерацията",
        help_text=(
            "Маркира в админ панела коментари, предложения за песни и мемета, "
            "които може да са неподходящи. Нищо не се трие автоматично."
        ),
    )
    enable_ai_assistant = models.BooleanField(
        default=True,
        verbose_name="ИИ: асистент за посетителите",
        help_text="Чат, който отговаря на въпроси само от съдържанието на сайта.",
    )
    ai_public_model = models.ForeignKey(
        AIModel, on_delete=models.PROTECT, null=True, blank=True, related_name='+',
        verbose_name="ИИ модел за публично съдържание",
        help_text="За резюметата на статиите, черновите на анкетите и ваканциите от МОН.",
    )
    enable_ai_poll_drafts = models.BooleanField(
        default=True,
        verbose_name="ИИ: чернови за седмичната анкета",
        help_text=(
            "Всеки четвъртък ИИ подготвя 3 викторини за следващата седмица. "
            "Изберете една от „ИИ чернови за анкети“. Ако за седмицата вече има "
            "анкета, черновите не се правят."
        ),
    )
    ai_poll_topic = models.CharField(
        max_length=255,
        default='ИТ и технологии',
        verbose_name="ИИ анкети: тема",
        help_text="За какво да са въпросите, напр. „ИТ и технологии“ или „История на компютрите“.",
    )
    ai_tasks_last_run_at = models.DateTimeField(
        null=True,
        blank=True,
        editable=False,
        verbose_name="ИИ задачи: последно пускане",
    )
    notifications_last_run_at = models.DateTimeField(
        null=True,
        blank=True,
        editable=False,
        verbose_name="Известия: последно пускане",
    )
    team_chat_notify_polls = models.BooleanField(
        default=True,
        verbose_name="Екипен чат: седмичната анкета",
        help_text="Съобщение, когато ИИ черновите са готови, когато анкета е пусната автоматично или седмицата остане без анкета.",
    )
    team_chat_notify_pending_digest = models.BooleanField(
        default=True,
        verbose_name="Екипен чат: дневно обобщение на чакащото",
        help_text="Веднъж дневно след 8:00: колко статии, песни, мемета и др. чакат преглед. Нищо, ако всичко е прегледано.",
    )
    team_chat_notify_ai_flags = models.BooleanField(
        default=True,
        verbose_name="Екипен чат: маркирано от ИИ",
        help_text="Веднага, когато ИИ маркира коментар, песен или меме като възможно неподходящо.",
    )
    team_chat_notify_contact = models.BooleanField(
        default=True,
        verbose_name="Екипен чат: нов контактен формуляр",
        help_text="Веднага при ново съобщение от формата за контакт. В чата се вижда само причината; името се вижда само от хората с достъп до формулярите.",
    )
    ai_poll_auto_publish = models.BooleanField(
        default=True,
        verbose_name="ИИ анкети: автоматично публикуване",
        help_text=(
            "Ако до понеделник никой не е избрал чернова, сайтът сам пуска "
            "първата, чийто верен отговор е потвърден от втората проверка. "
            "Ако няма потвърдена, тази седмица остава без анкета."
        ),
    )
    ai_student_model = models.ForeignKey(
        AIModel, on_delete=models.PROTECT, null=True, blank=True, related_name='+',
        verbose_name="ИИ модел за модерацията",
        help_text=(
            "Чете коментари, песни и мемета от ученици и пише черновите на правила. "
            "Доставчикът му трябва да е разрешен за текст от ученици."
        ),
    )
    ai_assistant_model = models.ForeignKey(
        AIModel, on_delete=models.PROTECT, null=True, blank=True, related_name='+',
        verbose_name="ИИ модел за асистента",
        help_text="Отговаря на посетителите. Доставчикът му трябва да е разрешен за текст от ученици.",
    )
    ai_assistant_use_ai = models.BooleanField(
        default=True,
        verbose_name="ИИ асистент: ползва ИИ",
        help_text=(
            "Изключете това, за да отговаря само с готовите отговори — "
            "тогава въпросите не се изпращат към ИИ."
        ),
    )
    ai_assistant_mode = models.CharField(
        max_length=12,
        choices=AssistantMode.choices,
        default=AssistantMode.AI_FIRST,
        verbose_name="ИИ асистент: как отговаря",
        help_text=(
            "При „ИИ отговаря сам“ готовите отговори и данните от сайта се дават на ИИ и той "
            "съставя отговора. Ако ИИ не работи, посетителят получава готовия отговор."
        ),
    )
    ai_assistant_instructions = models.TextField(
        blank=True,
        max_length=2000,
        verbose_name="ИИ асистент: допълнителни указания",
        help_text="Как да говори и какво да знае, напр. „Говори на „ти“ и бъди по-шеговит“. По избор.",
    )
    ai_assistant_daily_limit = models.PositiveSmallIntegerField(
        default=70,
        verbose_name="ИИ асистент: отговори от ИИ на ден (най-много)",
        help_text=(
            "За всички посетители общо. При безплатния план на Cloudflare 70 оставят място и за "
            "резюметата и модерацията. След лимита работят готовите отговори."
        ),
    )
    enable_ai_rule_drafts = models.BooleanField(
        default=True,
        verbose_name="ИИ асистент: чернови на правила",
        help_text=(
            "ИИ предлага готово правило за въпросите в „Въпроси без отговор“, когато "
            "отговорът го има в сайта. Втора заявка проверява, че всичко в отговора е от сайта."
        ),
    )
    ai_rule_drafts_per_day = models.PositiveSmallIntegerField(
        default=10,
        verbose_name="ИИ асистент: чернови на ден (най-много)",
        help_text="Една чернова струва около 150 неврона от дневния лимит от 10 000.",
    )
    enable_school_holidays = models.BooleanField(
        default=True,
        verbose_name="Календар: официални празници",
        help_text=(
            "Официалните празници (и почивните дни след празник в събота или неделя) "
            "се добавят сами в „Събития“ за тази и следващата година. Без ИИ."
        ),
    )
    enable_school_observances = models.BooleanField(
        default=True,
        verbose_name="Календар: отбелязвани дни",
        help_text="Дните от „Отбелязвани дни“ (Ден на програмиста, Баба Марта…) се добавят сами в „Събития“. Не са почивни.",
    )
    enable_ai_school_calendar = models.BooleanField(
        default=True,
        verbose_name="Календар: ваканции от МОН",
        help_text=(
            "Веднъж дневно сайтът проверява страницата на МОН с ваканциите. При нов "
            "график ИИ извлича датите, а сайтът проверява, че всяка дата е в текста на МОН."
        ),
    )
    school_calendar_source_url = models.URLField(
        max_length=300,
        default='https://www.mon.bg/dyasno-menyu/vakantsii/',
        verbose_name="Календар: страница на МОН",
        help_text="Сменете само ако МОН премести страницата „Ваканции“.",
    )
    school_first_grade = models.PositiveSmallIntegerField(
        default=8,
        validators=[MinValueValidator(1), MaxValueValidator(12)],
        verbose_name="Календар: първи клас в училището",
        help_text="МОН пише ваканциите за I–XII клас. В календара се показват само класовете на училището.",
    )
    school_last_grade = models.PositiveSmallIntegerField(
        default=12,
        validators=[MinValueValidator(1), MaxValueValidator(12)],
        verbose_name="Календар: последен клас в училището",
    )
    school_calendar_checked_at = models.DateTimeField(
        null=True,
        blank=True,
        editable=False,
        verbose_name="Календар: последна проверка",
    )
    ai_drafts_auto_publish = models.BooleanField(
        default=True,
        verbose_name="ИИ чернови: автоматично публикуване",
        help_text=(
            "Ваканции и правила, които никой не е одобрил до срока, се пускат сами — "
            "но само ако са минали проверката. Пуснатите сами правила показват етикет „ИИ“."
        ),
    )
    ai_drafts_auto_publish_days = models.PositiveSmallIntegerField(
        default=7,
        verbose_name="ИИ чернови: дни до автоматично публикуване",
    )
    team_chat_notify_ai_drafts = models.BooleanField(
        default=True,
        verbose_name="Екипен чат: ИИ чернови за ваканции и правила",
        help_text="Съобщение, когато има нови чернови и когато чернова е пусната автоматично.",
    )

    video_max_mb = models.PositiveSmallIntegerField(
        default=100,
        validators=[MinValueValidator(1), MaxValueValidator(2000)],
        verbose_name="Видео: най-голям файл (MB)",
        help_text=(
            "Размерът на файла, който се качва. Качва се на части, затова може и над 100 MB. "
            "Сайтът после прави по-лека версия."
        ),
    )
    video_max_minutes = models.PositiveSmallIntegerField(
        default=5,
        validators=[MinValueValidator(1), MaxValueValidator(60)],
        verbose_name="Видео: най-много минути",
    )
    video_max_per_post = models.PositiveSmallIntegerField(
        default=3,
        validators=[MinValueValidator(1), MaxValueValidator(10)],
        verbose_name="Видео: най-много в една публикация",
    )
    video_max_height = models.PositiveSmallIntegerField(
        choices=VideoHeight.choices,
        default=VideoHeight.P720,
        verbose_name="Видео: качество на сайта",
        help_text="По-ниското качество се зарежда по-бързо с мобилен интернет. Важи за новите видеа.",
    )

    def __str__(self):
        # Shown as the page title and in the breadcrumbs instead of "SiteSettings object (1)".
        return "Настройки на сайта"

    class Meta:
        verbose_name = "Настройки на сайта"
        verbose_name_plural = "Настройки на сайта"
        constraints = [
            models.CheckConstraint(
                condition=models.Q(singleton_key=1),
                name='blog_site_settings_singleton_key',
            ),
        ]

    def save(self, *args, **kwargs):
        self.singleton_key = 1
        if not self.pk:
            if SiteSettings.objects.exists():
                raise ValidationError(
                    'Настройките на сайта вече съществуват. Променете тях, вместо да добавяте нови.'
                )
            self.pk = 1
        return super(SiteSettings, self).save(*args, **kwargs)


class HeaderLogo(models.Model):
    """Logo shown in the site header for a season, holiday or one-off occasion."""

    class Kind(models.TextChoices):
        SEASON = 'season', 'Сезон'
        HOLIDAY = 'holiday', 'Празник'

    class DateMode(models.TextChoices):
        YEARLY = 'yearly', 'Всяка година (ден и месец)'
        EASTER = 'easter', 'Спрямо православния Великден'
        ONCE = 'once', 'Еднократно (конкретни дати)'

    class Effect(models.TextChoices):
        NONE = 'none', 'Без ефект'
        SNOW = 'snow', 'Сняг'
        LEAVES = 'leaves', 'Падащи листа'
        PETALS = 'petals', 'Цветчета'
        HEARTS = 'hearts', 'Сърца'
        CONFETTI = 'confetti', 'Конфети'
        STARS = 'stars', 'Блещукащи звезди'
        BALLOONS = 'balloons', 'Балони'
        MARTENITSA = 'martenitsa', 'Мартенички'
        TRICOLOR = 'tricolor', 'Трикольор (бяло, зелено, червено)'
        BATS = 'bats', 'Прилепи'
        EGGS = 'eggs', 'Шарени яйца'
        LETTERS = 'letters', 'Букви от азбуката'

    name = models.CharField(max_length=80, verbose_name='Име', help_text='Вътрешно име, напр. „Есен“ или „Ден на будителите“.')
    kind = models.CharField(max_length=10, choices=Kind.choices, default=Kind.HOLIDAY, verbose_name='Тип', help_text='Празниците винаги имат предимство пред сезоните.')
    is_active = models.BooleanField(default=True, verbose_name='Активно', help_text='Изключете, за да не се показва, без да го изтривате.')
    priority = models.SmallIntegerField(default=0, verbose_name='Приоритет', help_text='Ако два записа от един тип се засичат, печели по-високият приоритет, а при равенство – по-краткият период.')
    date_mode = models.CharField(max_length=10, choices=DateMode.choices, default=DateMode.YEARLY, verbose_name='Начин на задаване на периода')
    start_month = models.PositiveSmallIntegerField(null=True, blank=True, validators=[MinValueValidator(1), MaxValueValidator(12)], verbose_name='Начален месец')
    start_day = models.PositiveSmallIntegerField(null=True, blank=True, validators=[MinValueValidator(1), MaxValueValidator(31)], verbose_name='Начален ден')
    end_month = models.PositiveSmallIntegerField(null=True, blank=True, validators=[MinValueValidator(1), MaxValueValidator(12)], verbose_name='Краен месец')
    end_day = models.PositiveSmallIntegerField(null=True, blank=True, validators=[MinValueValidator(1), MaxValueValidator(31)], verbose_name='Краен ден', help_text='Включително. Периодът може да минава през Нова година (напр. 1.12 – 28.02).')
    easter_offset_start = models.SmallIntegerField(default=0, validators=[MinValueValidator(-60), MaxValueValidator(60)], verbose_name='Начало спрямо Великден (дни)', help_text='Напр. -1 за Велика събота.')
    easter_offset_end = models.SmallIntegerField(default=0, validators=[MinValueValidator(-60), MaxValueValidator(60)], verbose_name='Край спрямо Великден (дни)', help_text='Напр. 1 за Велики понеделник.')
    start_date = models.DateField(null=True, blank=True, verbose_name='Начална дата')
    end_date = models.DateField(null=True, blank=True, verbose_name='Крайна дата', help_text='Включително.')
    image = models.ImageField(
        upload_to='header-logos/',
        blank=True,
        validators=[FileExtensionValidator(['png', 'gif', 'webp', 'jpg', 'jpeg'])],
        verbose_name='Лого',
        help_text='PNG, WebP, JPG или GIF (може анимирано), до 2 MB и 1024 px. Показва се на ~40 px височина върху тъмния хедър – най-добре квадратно с прозрачен фон. Записите без лого не се показват.',
    )
    static_image = models.ImageField(
        upload_to='header-logos/still/',
        blank=True,
        validators=[FileExtensionValidator(['png', 'webp', 'jpg', 'jpeg'])],
        verbose_name='Статично лого (по избор)',
        help_text='За посетители с включено „намалено движение“. Ако е празно при анимирано лого, се използва първият кадър автоматично.',
    )
    image_still = models.ImageField(upload_to='header-logos/still/', blank=True, editable=False, verbose_name="Неподвижно изображение")
    greeting = models.CharField(max_length=80, blank=True, verbose_name='Поздрав', help_text='Показва се до логото, напр. „Честит Ден на народните будители!“.')
    alt_text = models.CharField(max_length=120, blank=True, verbose_name='Алтернативен текст', help_text='За екранни четци. Ако е празно, се използва поздравът.')
    effect = models.CharField(max_length=10, choices=Effect.choices, default=Effect.NONE, verbose_name='Ефект в хедъра', help_text='Лека анимация; не се показва на хора с включено „намалено движение“.')
    created_at = models.DateTimeField(auto_now_add=True, verbose_name='Създадено')
    updated_at = models.DateTimeField(auto_now=True, verbose_name='Последна промяна')

    class Meta:
        verbose_name = 'Празнично лого'
        verbose_name_plural = 'Празнични логота'
        ordering = ['kind', 'start_month', 'start_day', 'name']

    def __str__(self):
        return self.name

    def clean(self):
        from .header_logos import month_day, validate_header_logo_file

        errors = {}
        if self.date_mode == self.DateMode.YEARLY:
            for field in ('start_month', 'start_day', 'end_month', 'end_day'):
                if getattr(self, field) is None:
                    errors[field] = 'Задължително за годишен период.'
            if not errors:
                for prefix in ('start', 'end'):
                    month = getattr(self, f'{prefix}_month')
                    day = getattr(self, f'{prefix}_day')
                    # 2024 is a leap year, so 29 February is accepted.
                    if month_day(2024, month, day).day != day:
                        errors[f'{prefix}_day'] = 'Месецът няма толкова дни.'
        elif self.date_mode == self.DateMode.EASTER:
            if self.easter_offset_end < self.easter_offset_start:
                errors['easter_offset_end'] = 'Краят не може да е преди началото.'
        elif self.date_mode == self.DateMode.ONCE:
            if not self.start_date:
                errors['start_date'] = 'Задължително за еднократен период.'
            if not self.end_date:
                errors['end_date'] = 'Задължително за еднократен период.'
            if self.start_date and self.end_date and self.end_date < self.start_date:
                errors['end_date'] = 'Крайната дата не може да е преди началната.'
        for field in ('image', 'static_image'):
            try:
                validate_header_logo_file(getattr(self, field))
            except ValidationError as error:
                errors[field] = error.messages
        if errors:
            raise ValidationError(errors)

    def save(self, *args, **kwargs):
        from .header_logos import make_still_frame

        previous = (
            HeaderLogo.objects.filter(pk=self.pk).values_list('image', flat=True).first()
            if self.pk else None
        )
        if (self.image.name or None) != (previous or None):
            if self.image_still:
                self.image_still.delete(save=False)
            still = make_still_frame(self.image)
            if still:
                self.image_still.save(still.name, still, save=False)
        super().save(*args, **kwargs)


@receiver(post_save, sender=HeaderLogo, dispatch_uid='blog.header_logo_saved')
@receiver(post_delete, sender=HeaderLogo, dispatch_uid='blog.header_logo_deleted')
def clear_header_logo_cache_on_change(sender, **kwargs):
    from .header_logos import clear_header_logo_cache

    transaction.on_commit(clear_header_logo_cache)


class GoogleIdentity(models.Model):
    """Stable Google account binding; e-mail is metadata, never the identity key."""

    user = models.OneToOneField(
        User,
        on_delete=models.CASCADE,
        related_name='google_identity',
    )
    issuer = models.CharField(max_length=64)
    subject = models.CharField(max_length=255)
    email_at_link_time = models.EmailField()
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        constraints = [
            models.UniqueConstraint(
                fields=('issuer', 'subject'),
                name='blog_unique_google_identity',
            ),
        ]
        verbose_name = "Google самоличност"
        verbose_name_plural = "Google самоличности"

    def __str__(self):
        return f"{self.issuer}:{self.subject}"


class BlogLoginSession(models.Model):
    """Server-side state for one issued pair of blog JWT tokens."""

    AUTH_PASSWORD = 'password'
    AUTH_GOOGLE = 'google'
    AUTH_METHOD_CHOICES = (
        (AUTH_PASSWORD, 'Парола'),
        (AUTH_GOOGLE, 'Google'),
    )

    REVOKED_LOGOUT = 'logout'
    REVOKED_USER = 'user'
    REVOKED_PASSWORD_CHANGE = 'password_change'
    REVOKED_ACCOUNT_DEACTIVATED = 'account_deactivated'
    REVOKED_ADMIN = 'admin'
    REVOKED_REASON_CHOICES = (
        (REVOKED_LOGOUT, 'Изход'),
        (REVOKED_USER, 'Прекратена от потребителя'),
        (REVOKED_PASSWORD_CHANGE, 'Смяна на парола'),
        (REVOKED_ACCOUNT_DEACTIVATED, 'Деактивиран профил'),
        (REVOKED_ADMIN, 'Прекратена от администратор'),
    )

    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    user = models.ForeignKey(
        User,
        on_delete=models.CASCADE,
        related_name='blog_login_sessions',
        verbose_name='Потребител',
    )
    auth_method = models.CharField(
        max_length=16,
        choices=AUTH_METHOD_CHOICES,
        verbose_name='Метод за вход',
    )
    ip_address = models.GenericIPAddressField(
        null=True,
        blank=True,
        verbose_name='IP адрес',
    )
    network_operator = models.CharField(
        max_length=255,
        blank=True,
        default='',
        verbose_name='Мрежов оператор',
    )
    network_asn = models.BigIntegerField(
        null=True,
        blank=True,
        verbose_name="Мрежа (ASN)",
    )
    device_label = models.CharField(
        max_length=120,
        blank=True,
        default='',
        verbose_name='Устройство',
    )
    device_identifier_hash = models.CharField(
        max_length=64,
        blank=True,
        default='',
        editable=False,
        verbose_name='Хеш на идентификатора на устройството',
    )
    created_at = models.DateTimeField(auto_now_add=True, verbose_name='Вход на')
    last_seen_at = models.DateTimeField(verbose_name='Последна активност')
    expires_at = models.DateTimeField(verbose_name='Изтича на')
    revoked_at = models.DateTimeField(
        null=True,
        blank=True,
        verbose_name='Прекратена на',
    )
    revoked_reason = models.CharField(
        max_length=32,
        choices=REVOKED_REASON_CHOICES,
        blank=True,
        default='',
        verbose_name='Причина за прекратяване',
    )
    refresh_jti = models.CharField(
        max_length=255,
        null=True,
        blank=True,
        unique=True,
        editable=False,
        verbose_name="Идентификатор на токена",
    )

    class Meta:
        verbose_name = 'Сесия за вход в блога'
        verbose_name_plural = 'Сесии за вход в блога'
        ordering = ('-created_at',)
        indexes = [
            models.Index(
                fields=('user', 'revoked_at', 'expires_at'),
                name='blog_session_active_idx',
            ),
            models.Index(
                fields=('user', 'created_at'),
                name='blog_session_history_idx',
            ),
        ]

    @property
    def is_active(self):
        return self.revoked_at is None and self.expires_at > timezone.now()

    def __str__(self):
        return f'{self.user} · {self.get_auth_method_display()} · {self.created_at:%d.%m.%Y %H:%M}'


class PersonalDataCleanupRun(models.Model):
    """Audit record for one execution of the personal-data retention job."""

    STATUS_RUNNING = 'running'
    STATUS_SUCCEEDED = 'succeeded'
    STATUS_FAILED = 'failed'
    STATUS_CHOICES = (
        (STATUS_RUNNING, 'Изпълнява се'),
        (STATUS_SUCCEEDED, 'Успешно'),
        (STATUS_FAILED, 'Грешка'),
    )

    started_at = models.DateTimeField(
        auto_now_add=True,
        verbose_name='Стартирано на',
    )
    finished_at = models.DateTimeField(
        null=True,
        blank=True,
        verbose_name='Завършено на',
    )
    retention_days = models.PositiveIntegerField(
        verbose_name='Срок в дни',
    )
    cutoff_at = models.DateTimeField(
        verbose_name='Изтриване на записи преди',
    )
    dry_run = models.BooleanField(
        default=False,
        verbose_name='Само проверка',
    )
    status = models.CharField(
        max_length=12,
        choices=STATUS_CHOICES,
        default=STATUS_RUNNING,
        verbose_name='Статус',
    )
    result_counts = models.JSONField(
        default=dict,
        blank=True,
        verbose_name='Резултати по категории',
    )
    error_message = models.TextField(
        blank=True,
        default='',
        verbose_name='Грешка',
    )

    class Meta:
        verbose_name = 'Изпълнение на почистването на лични данни'
        verbose_name_plural = 'История на почистването на лични данни'
        ordering = ('-started_at',)
        indexes = [
            models.Index(
                fields=('started_at',),
                name='cleanup_run_started_idx',
            ),
            models.Index(
                fields=('status', 'started_at'),
                name='cleanup_run_status_idx',
            ),
        ]

    @property
    def affected_records(self):
        return sum(
            value
            for value in self.result_counts.values()
            if isinstance(value, int) and not isinstance(value, bool)
        )

    def __str__(self):
        return f'{self.get_status_display()} · {self.started_at:%d.%m.%Y %H:%M}'


def _sync_song_votes(song_ids):
    through = BellSongSuggestion.voted_by.through
    for song_id in song_ids:
        count = through.objects.filter(bellsongsuggestion_id=song_id).count()
        BellSongSuggestion.objects.filter(pk=song_id).update(votes=count)


def _sync_meme_votes(meme_ids):
    through = MemeOfWeek.voted_by.through
    for meme_id in meme_ids:
        count = through.objects.filter(memeofweek_id=meme_id).count()
        MemeOfWeek.objects.filter(pk=meme_id).update(votes=count)


@receiver(m2m_changed, sender=BellSongSuggestion.voted_by.through)
def sync_song_vote_counter(sender, instance, action, reverse, pk_set, **kwargs):
    cache_name = '_song_vote_ids_before_clear'
    if action == 'pre_clear' and reverse:
        setattr(instance, cache_name, list(instance.voted_songs.values_list('pk', flat=True)))
        return
    if action not in {'post_add', 'post_remove', 'post_clear'}:
        return
    if reverse:
        song_ids = pk_set or getattr(instance, cache_name, [])
    else:
        song_ids = [instance.pk]
    _sync_song_votes(song_ids)


@receiver(m2m_changed, sender=MemeOfWeek.voted_by.through)
def sync_meme_vote_counter(sender, instance, action, reverse, pk_set, **kwargs):
    cache_name = '_meme_vote_ids_before_clear'
    if action == 'pre_clear' and reverse:
        setattr(instance, cache_name, list(instance.voted_memes.values_list('pk', flat=True)))
        return
    if action not in {'post_add', 'post_remove', 'post_clear'}:
        return
    if reverse:
        meme_ids = pk_set or getattr(instance, cache_name, [])
    else:
        meme_ids = [instance.pk]
    _sync_meme_votes(meme_ids)


@receiver(pre_delete, sender=User)
def remember_vote_targets_before_user_delete(sender, instance, **kwargs):
    instance._song_vote_ids_before_delete = list(
        instance.voted_songs.values_list('pk', flat=True)
    )
    instance._meme_vote_ids_before_delete = list(
        instance.voted_memes.values_list('pk', flat=True)
    )


@receiver(post_delete, sender=User)
def sync_vote_counters_after_user_delete(sender, instance, **kwargs):
    _sync_song_votes(getattr(instance, '_song_vote_ids_before_delete', []))
    _sync_meme_votes(getattr(instance, '_meme_vote_ids_before_delete', []))


# Register the game models under the existing blog app/migration history.
from .games.models import GamePuzzle, GameRequest, GameSession, GameSettings  # noqa: E402,F401

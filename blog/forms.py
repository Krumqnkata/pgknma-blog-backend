# blog/forms.py
import json
import re

from django import forms
from django.conf import settings
from django.core.exceptions import ValidationError
from django.core.validators import FileExtensionValidator
import csv
from io import StringIO
from django.urls import reverse
from django.utils.html import format_html

from .models import (
    Badge,
    BellSongSuggestion,
    DigitalReward,
    GamificationPointRule,
    MemeOfWeek,
    Mission,
    PollQuestion,
    PostDocument,
    Posts,
    ScheduleEntry,
    UserDigitalReward,
    calculate_file_sha256,
)
from .admin_videos import PostVideosField, setup_field as setup_video_field, validate_field as validate_video_field
from .gamification.services import MAX_SELECTED_USER_TITLES


MAX_GALLERY_IMAGES = 10
MAX_GALLERY_DOCUMENTS = 10
ADMIN_SELECTION_LIMIT = 200

MISSION_ACTION_CHOICES = (
    ('post_read', 'Прочетена публикация'),
    ('poll_vote', 'Гласуване в анкета'),
    ('calendar_visit', 'Посещение на училищния календар'),
    ('comment', 'Публикуван валиден коментар'),
)
MISSION_ACTION_VALUES = {value for value, _label in MISSION_ACTION_CHOICES}
MISSION_REQUIREMENT_KEY_PATTERN = re.compile(r'^[a-z][a-z0-9_]{0,49}$')

BADGE_CONDITION_TYPES = (
    ('manual', 'Само ръчно даване'),
    ('action_count', 'Брой извършени действия'),
    ('active_days', 'Активност в различни дни'),
    ('total_points', 'Достигнат общ брой точки'),
)


class BadgeAdminForm(forms.ModelForm):
    condition_type = forms.ChoiceField(
        label='Автоматично условие',
        choices=BADGE_CONDITION_TYPES,
        initial='manual',
    )
    condition_action = forms.ChoiceField(
        label='Следено действие',
        choices=(('', 'Изберете действие'),) + GamificationPointRule.ACTION_CHOICES,
        required=False,
    )
    condition_target = forms.IntegerField(
        label='Необходим брой',
        min_value=1,
        max_value=1000000,
        initial=1,
    )
    requirement = forms.JSONField(required=False, widget=forms.HiddenInput())

    class Meta:
        model = Badge
        fields = '__all__'

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        requirement = self.instance.requirement or {}
        condition_type = requirement.get('type')
        if not condition_type:
            if 'action' in requirement:
                condition_type = 'action_count'
            elif 'activity_days' in requirement:
                condition_type = 'active_days'
            elif requirement.get('manual_or_event'):
                condition_type = 'manual'
        self.fields['condition_type'].initial = condition_type or 'manual'
        self.fields['condition_action'].initial = requirement.get('action', '')
        self.fields['condition_target'].initial = requirement.get(
            'target',
            requirement.get('count', requirement.get('activity_days', 1)),
        )

    def clean(self):
        cleaned = super().clean()
        condition_type = cleaned.get('condition_type')
        action = cleaned.get('condition_action')
        target = cleaned.get('condition_target') or 1
        if condition_type == 'action_count' and not action:
            self.add_error('condition_action', 'Изберете действие за автоматичното условие.')
        if condition_type == 'manual':
            cleaned['requirement'] = {'type': 'manual'}
        elif condition_type == 'action_count':
            cleaned['requirement'] = {
                'type': 'action_count',
                'action': action,
                'target': target,
            }
        else:
            cleaned['requirement'] = {'type': condition_type, 'target': target}
        return cleaned


class DigitalRewardAdminForm(forms.ModelForm):
    EFFECT_STYLES = (
        ('solid', 'Плътна'),
        ('gradient', 'Градиент'),
        ('glow', 'Със сияние'),
    )
    visual_color = forms.CharField(
        label='Основен цвят',
        initial='#8b5cf6',
        widget=forms.TextInput(attrs={'type': 'color'}),
    )
    secondary_color = forms.CharField(
        label='Допълнителен цвят',
        initial='#22d3ee',
        widget=forms.TextInput(attrs={'type': 'color'}),
    )
    effect_style = forms.ChoiceField(label='Визуален ефект', choices=EFFECT_STYLES)
    display_text = forms.CharField(
        label='Текст на титлата',
        max_length=60,
        required=False,
        help_text='Използва се при награда от вид „Титла“.',
    )
    display_icon = forms.CharField(
        label='Икона',
        max_length=40,
        required=False,
        initial='sparkles',
        help_text='Име на поддържана lucide икона.',
    )
    config = forms.JSONField(required=False, widget=forms.HiddenInput())

    class Meta:
        model = DigitalReward
        fields = '__all__'

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        config = self.instance.config or {}
        self.fields['visual_color'].initial = config.get('color', '#8b5cf6')
        self.fields['secondary_color'].initial = config.get('secondary_color', '#22d3ee')
        self.fields['effect_style'].initial = config.get('style', 'solid')
        self.fields['display_text'].initial = config.get('text', '')
        self.fields['display_icon'].initial = config.get('icon', 'sparkles')

    def clean(self):
        cleaned = super().clean()
        color_pattern = re.compile(r'^#[0-9a-fA-F]{6}$')
        color = cleaned.get('visual_color', '')
        secondary = cleaned.get('secondary_color', '')
        if not color_pattern.fullmatch(color):
            self.add_error('visual_color', 'Изберете валиден шестцифрен цвят.')
        if not color_pattern.fullmatch(secondary):
            self.add_error('secondary_color', 'Изберете валиден шестцифрен цвят.')
        if cleaned.get('kind') == DigitalReward.Kind.USER_TITLE and not cleaned.get('display_text'):
            self.add_error('display_text', 'Въведете текста на титлата.')
        cleaned['config'] = {
            'color': color,
            'secondary_color': secondary,
            'style': cleaned.get('effect_style', 'solid'),
            'text': (cleaned.get('display_text') or '').strip(),
            'icon': (cleaned.get('display_icon') or 'sparkles').strip(),
        }
        return cleaned


class UserDigitalRewardAdminForm(forms.ModelForm):
    class Meta:
        model = UserDigitalReward
        fields = '__all__'

    def clean_selected(self):
        selected = self.cleaned_data.get('selected', False)
        if not selected:
            return selected

        user = self.cleaned_data.get('user') or getattr(self.instance, 'user', None)
        reward = self.cleaned_data.get('reward') or getattr(self.instance, 'reward', None)
        if not user or not reward:
            return selected
        if not reward.active:
            raise ValidationError('Неактивна награда не може да бъде използвана.')
        if reward.kind != DigitalReward.Kind.USER_TITLE:
            return selected

        selected_titles = UserDigitalReward.objects.filter(
            user=user,
            reward__kind=DigitalReward.Kind.USER_TITLE,
            reward__active=True,
            selected=True,
        ).exclude(pk=self.instance.pk)
        if selected_titles.count() >= MAX_SELECTED_USER_TITLES:
            raise ValidationError(
                'Потребителят вече използва максималните 3 титли.'
            )
        return selected


class MissionRequirementsWidget(forms.Textarea):
    """Progressively enhanced JSON editor for mission goals in Django admin."""

    def __init__(self, attrs=None):
        default_attrs = {
            'rows': 10,
            'data-mission-requirements-input': 'true',
        }
        if attrs:
            default_attrs.update(attrs)
        super().__init__(default_attrs)

    class Media:
        css = {
            'all': ('blog/admin/mission_requirements.css',),
        }
        js = ('blog/admin/mission_requirements.js',)


class MissionRequirementsField(forms.JSONField):
    widget = MissionRequirementsWidget

    def prepare_value(self, value):
        if value is None:
            value = []
        if isinstance(value, str):
            return value
        return json.dumps(value, ensure_ascii=False, indent=2)


class MissionAdminForm(forms.ModelForm):
    requirements = MissionRequirementsField(
        label='Условия на мисията',
        initial=list,
        help_text=(
            'Добавете действията, които потребителят трябва да извърши, '
            'и необходимия брой за всяко от тях.'
        ),
    )

    class Meta:
        model = Mission
        fields = '__all__'

    def clean_requirements(self):
        requirements = self.cleaned_data['requirements']
        if not isinstance(requirements, list):
            raise ValidationError('Условията трябва да бъдат списък от цели.')
        if not requirements:
            raise ValidationError('Добавете поне едно условие към мисията.')

        cleaned = []
        used_keys = set()
        for index, requirement in enumerate(requirements, start=1):
            if not isinstance(requirement, dict):
                raise ValidationError(f'Условие №{index} е в невалиден формат.')

            key = str(requirement.get('key', '')).strip()
            label = str(requirement.get('label', '')).strip()
            action = str(requirement.get('action', '')).strip()
            target = requirement.get('target')

            if not MISSION_REQUIREMENT_KEY_PATTERN.fullmatch(key):
                raise ValidationError(
                    f'Условие №{index}: системният ключ трябва да започва с '
                    'малка латинска буква и да съдържа само букви, цифри и _.'
                )
            if key in used_keys:
                raise ValidationError(
                    f'Условие №{index}: системният ключ „{key}“ се повтаря.'
                )
            if not label:
                raise ValidationError(f'Условие №{index}: въведете описание.')
            if action not in MISSION_ACTION_VALUES:
                raise ValidationError(
                    f'Условие №{index}: изберете поддържано действие.'
                )
            if isinstance(target, bool):
                raise ValidationError(
                    f'Условие №{index}: необходимият брой трябва да е число.'
                )
            try:
                target = int(target)
            except (TypeError, ValueError):
                raise ValidationError(
                    f'Условие №{index}: необходимият брой трябва да е число.'
                )
            if not 1 <= target <= 10000:
                raise ValidationError(
                    f'Условие №{index}: необходимият брой трябва да е между 1 и 10 000.'
                )

            used_keys.add(key)
            cleaned.append({
                'key': key,
                'label': label,
                'action': action,
                'target': target,
            })

        return cleaned


def format_upload_limit(size_bytes):
    size_mb = size_bytes / (1024 * 1024)
    if size_mb >= 1:
        return f'{size_mb:g} MB'
    size_kb = size_bytes / 1024
    if size_kb >= 1:
        return f'{size_kb:g} KB'
    return f'{size_bytes:g} B'


def validate_image_size(uploaded_file):
    max_size = getattr(
        settings,
        'MAX_IMAGE_UPLOAD_SIZE',
        10 * 1024 * 1024,
    )
    if uploaded_file.size > max_size:
        raise ValidationError(
            f"Всяко изображение трябва да е до {format_upload_limit(max_size)}."
        )


def validate_document_size(uploaded_file):
    max_size = getattr(
        settings,
        'MAX_DOCUMENT_UPLOAD_SIZE',
        25 * 1024 * 1024,
    )
    if uploaded_file.size > max_size:
        raise ValidationError(
            f"Всеки документ трябва да е до {format_upload_limit(max_size)}."
        )


class MultipleFileInput(forms.FileInput):
    allow_multiple_selected = True


class _NothingUploadedIsNoChange:
    """No upload gives an empty list, which Django counts as a change; then
    every save wrote „Качи нови изображения…“ into the action log."""

    def has_changed(self, initial, data):
        return not self.disabled and bool(data)


class MultipleFileField(_NothingUploadedIsNoChange, forms.FileField):
    default_error_messages = {
        **forms.FileField.default_error_messages,
        "too_many_files": "Може да качите най-много %(max_files)s файла наведнъж.",
    }

    def __init__(self, *args, **kwargs):
        self.max_files = kwargs.pop("max_files", None)
        kwargs.setdefault("widget", MultipleFileInput())
        super().__init__(*args, **kwargs)

    def clean(self, data, initial=None):
        single_file_clean = super().clean
        if isinstance(data, (list, tuple)):
            if self.max_files is not None and len(data) > self.max_files:
                raise ValidationError(
                    self.error_messages["too_many_files"],
                    code="too_many_files",
                    params={"max_files": self.max_files},
                )
            result = [single_file_clean(d, initial) for d in data]
        else:
            result = single_file_clean(data, initial)
        return result


class MultipleImageField(_NothingUploadedIsNoChange, forms.ImageField):
    default_error_messages = {
        **forms.ImageField.default_error_messages,
        "too_many_files": "Може да качите най-много %(max_files)s изображения наведнъж.",
    }

    def __init__(self, *args, **kwargs):
        self.max_files = kwargs.pop("max_files", None)
        kwargs.setdefault(
            "widget",
            MultipleFileInput(
                attrs={
                    "accept": "image/*",
                    "data-gallery-upload": "true",
                }
            ),
        )
        super().__init__(*args, **kwargs)

    def clean(self, data, initial=None):
        single_image_clean = super().clean
        if isinstance(data, (list, tuple)):
            if self.max_files is not None and len(data) > self.max_files:
                raise ValidationError(
                    self.error_messages["too_many_files"],
                    code="too_many_files",
                    params={"max_files": self.max_files},
                )
            return [single_image_clean(image, initial) for image in data]
        return single_image_clean(data, initial)


class ScheduleCsvImportForm(forms.Form):
    csv_file = forms.FileField(
        label="CSV файл с програмата",
        validators=[FileExtensionValidator(allowed_extensions=['csv'])],
        help_text=(
            "Файлът трябва да има колони: Клас; Час; Понеделник; Вторник; "
            "Сряда; Четвъртък; Петък. При успешен импорт текущата програма се заменя изцяло."
        ),
    )

    required_columns = ('Клас', 'Час', 'Понеделник', 'Вторник', 'Сряда', 'Четвъртък', 'Петък')

    def clean_csv_file(self):
        uploaded_file = self.cleaned_data['csv_file']
        if uploaded_file.size > 2 * 1024 * 1024:
            raise ValidationError("CSV файлът трябва да е до 2 MB.")

        raw_content = uploaded_file.read()
        try:
            content = raw_content.decode('utf-8-sig')
        except UnicodeDecodeError:
            try:
                content = raw_content.decode('cp1251')
            except UnicodeDecodeError as exc:
                raise ValidationError("Файлът трябва да е записан в UTF-8 или Windows-1251.") from exc

        try:
            delimiter = csv.Sniffer().sniff(content[:4096], delimiters=';,\t').delimiter
        except csv.Error:
            delimiter = ';'

        reader = csv.DictReader(StringIO(content), delimiter=delimiter)
        if not reader.fieldnames:
            raise ValidationError("CSV файлът няма заглавен ред.")

        fieldnames = tuple((field or '').strip() for field in reader.fieldnames)
        missing_columns = [column for column in self.required_columns if column not in fieldnames]
        if missing_columns:
            raise ValidationError(
                "Липсват задължителни колони: " + ", ".join(missing_columns) + "."
            )

        entries = []
        seen_entries = set()
        for line_number, row in enumerate(reader, start=2):
            normalized_row = {
                (key or '').strip(): (value or '').strip()
                for key, value in row.items()
            }
            if not any(normalized_row.values()):
                continue

            class_name = normalized_row['Клас']
            lesson_value = normalized_row['Час']
            if not class_name or not lesson_value:
                raise ValidationError(f"Ред {line_number}: полетата „Клас“ и „Час“ са задължителни.")
            try:
                lesson_number = int(lesson_value)
            except ValueError as exc:
                raise ValidationError(f"Ред {line_number}: „Час“ трябва да е цяло число.") from exc
            if not 1 <= lesson_number <= 20:
                raise ValidationError(f"Ред {line_number}: „Час“ трябва да е между 1 и 20.")

            entry_key = (class_name.casefold(), lesson_number)
            if entry_key in seen_entries:
                raise ValidationError(
                    f"Ред {line_number}: клас {class_name} има повторен {lesson_number}. час."
                )
            seen_entries.add(entry_key)
            entries.append(ScheduleEntry(
                class_name=class_name,
                lesson_number=lesson_number,
                monday=normalized_row['Понеделник'],
                tuesday=normalized_row['Вторник'],
                wednesday=normalized_row['Сряда'],
                thursday=normalized_row['Четвъртък'],
                friday=normalized_row['Петък'],
            ))

        if not entries:
            raise ValidationError("CSV файлът не съдържа редове с програма.")

        self.entries = entries
        uploaded_file.seek(0)
        return uploaded_file


allowed_document_extensions = ['pdf', 'docx', 'doc', 'xlsx', 'xls', 'pptx', 'ppt', 'zip', 'rar', '7z', 'csv', 'txt', 'json', 'rtf']


class PostAdminForm(forms.ModelForm):
    gallery_images = MultipleImageField(
        required=False,
        label="Качи нови изображения за галерията",
        max_files=MAX_GALLERY_IMAGES,
        validators=[validate_image_size],
    )
    gallery_documents = MultipleFileField(
        required=False,
        label="Качи нови документи",
        max_files=MAX_GALLERY_DOCUMENTS,
        validators=[
            FileExtensionValidator(allowed_extensions=allowed_document_extensions),
            validate_document_size,
        ],
    )
    delete_documents = forms.MultipleChoiceField(
        required=False,
        widget=forms.CheckboxSelectMultiple,
        label="Съществуващи документи"
    )
    post_videos = PostVideosField(required=False, label="Видеа")
    # Set by PostsAdmin.get_form.
    request_user = None

    class Meta:
        model = Posts
        fields = '__all__'

    class Media:
        js = ('blog/admin/post_gallery_upload.js',)

    def clean(self):
        cleaned = super().clean()
        categories = cleaned.get('categories')
        from blog.models import Category, GENERAL_CATEGORY_SLUG, MAX_POST_CATEGORIES

        if categories is not None:
            if len(categories) > MAX_POST_CATEGORIES:
                raise ValidationError(
                    {'categories': f'Могат да бъдат избрани най-много {MAX_POST_CATEGORIES} категории.'}
                )
            general = Category.objects.filter(short_name=GENERAL_CATEGORY_SLUG).first()
            if general and general not in categories:
                cleaned['categories'] = list(categories) + [general]

        return cleaned

    def clean_post_videos(self):
        return validate_video_field(
            self.cleaned_data['post_videos'], post=self.instance, user=self.request_user,
        )

    def clean_gallery_images(self):
        images = self.cleaned_data.get('gallery_images') or []
        if not isinstance(images, (list, tuple)):
            images = [images]

        known_hashes = {}
        if self.instance and self.instance.pk:
            for existing in self.instance.images.only(
                'pk',
                'image',
                'file_hash',
            ):
                digest = existing.file_hash
                if not digest and existing.image:
                    try:
                        digest = calculate_file_sha256(existing.image)
                    except (FileNotFoundError, OSError, ValueError):
                        continue
                if digest:
                    known_hashes[digest] = existing.image.name.rsplit('/', 1)[-1]

        for uploaded_file in images:
            digest = calculate_file_sha256(uploaded_file)
            duplicate_name = known_hashes.get(digest)
            if duplicate_name:
                raise ValidationError(
                    'Снимката „%(uploaded)s“ дублира „%(existing)s“ '
                    'в същата публикация.',
                    params={
                        'uploaded': uploaded_file.name,
                        'existing': duplicate_name,
                    },
                )
            uploaded_file._post_image_sha256 = digest
            known_hashes[digest] = uploaded_file.name

        return images

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        image_limit = getattr(
            settings,
            'MAX_IMAGE_UPLOAD_SIZE',
            10 * 1024 * 1024,
        )
        document_limit = getattr(
            settings,
            'MAX_DOCUMENT_UPLOAD_SIZE',
            25 * 1024 * 1024,
        )
        self.fields['gallery_images'].label = (
            'Качи нови изображения за галерията '
            f'(до {MAX_GALLERY_IMAGES} файла, по '
            f'{format_upload_limit(image_limit)})'
        )
        self.fields['gallery_documents'].label = (
            f'Качи нови документи (до {MAX_GALLERY_DOCUMENTS} файла, по '
            f'{format_upload_limit(document_limit)}; PDF, DOCX, DOC, XLSX, '
            'XLS, PPTX, PPT, ZIP, RAR, 7Z, CSV, TXT, JSON, RTF)'
        )
        self.fields['gallery_images'].widget.attrs['data-max-files'] = str(
            MAX_GALLERY_IMAGES
        )
        self.fields['gallery_images'].widget.attrs['data-max-file-size'] = str(
            image_limit
        )
        if 'post_videos' in self.fields:
            setup_video_field(self, self.request_user)
        if self.instance and self.instance.pk:
            # Populate delete_documents for existing documents
            existing_documents = self.instance.documents.all()
            document_choices = []
            for doc in existing_documents:
                # Display file icon and name for document choices
                file_icon = "📄" # Generic document icon, could be more specific
                if doc.file.name.lower().endswith('.pdf'):
                    file_icon = "PDF"
                elif doc.file.name.lower().endswith('.docx'):
                    file_icon = "Word"
                elif doc.file.name.lower().endswith('.xlsx'):
                    file_icon = "Excel"
                elif doc.file.name.lower().endswith('.zip'):
                    file_icon = "ZIP"

                label_text = doc.file.name.split('/')[-1] if doc.file else "Няма файл"
                label = format_html("{} Изтрий: {}", file_icon, label_text)
                document_choices.append((doc.pk, label))
            self.fields['delete_documents'].choices = document_choices

        else:
            # Existing documents can only be selected after the post is saved.
            self.fields['delete_documents'].widget = forms.HiddenInput()


class MemeSelectionForm(forms.Form):
    selection_limit = ADMIN_SELECTION_LIMIT

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)

        memes = (
            MemeOfWeek.objects.select_related("user")
            .order_by("-created_at", "-pk")[:self.selection_limit]
        )

        # Create a checkbox field for each meme
        for meme in memes:
            field_name = f'meme_{meme.id}'
            username = meme.user.username if meme.user else "неизвестен потребител"
            title = meme.title or f"Meme by {username}"
            status_text = meme.get_status_display()
            date_text = meme.created_at.strftime('%d.%m.%Y') if meme.created_at else "Без дата"
            votes_text = f" | Гласове: {meme.votes}" if meme.votes else ""
            status_class = meme.status

            if meme.pk and meme.image:
                image_preview = format_html(
                    '<img src="{}" class="selection-thumbnail" alt="" />',
                    reverse('meme-image', kwargs={'pk': meme.pk}),
                )
            else:
                image_preview = ""

            self.fields[field_name] = forms.BooleanField(
                required=False,
                label=format_html(
                    '{}{} <span class="status-{}">[{}]</span> | {}{}',
                    image_preview,
                    title,
                    status_class,
                    status_text,
                    date_text,
                    votes_text,
                ),
                widget=forms.CheckboxInput(attrs={'data-meme-id': meme.id})
            )

    def get_selected_queryset(self):
        selected_ids = [
            field_name.removeprefix("meme_")
            for field_name, value in self.cleaned_data.items()
            if value and field_name.startswith("meme_")
        ]
        return MemeOfWeek.objects.filter(pk__in=selected_ids)


class SongSuggestionSelectionForm(forms.Form):
    selection_limit = ADMIN_SELECTION_LIMIT

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)

        suggestions = BellSongSuggestion.objects.order_by(
            "-submitted_at",
            "-pk",
        )[:self.selection_limit]

        # Create a checkbox field for each suggestion
        for suggestion in suggestions:
            field_name = f'suggestion_{suggestion.id}'
            title = suggestion.title
            status_text = suggestion.get_status_display()
            date_text = suggestion.submitted_at.strftime('%d.%m.%Y') if suggestion.submitted_at else "Без дата"
            votes_text = f" | Гласове: {suggestion.votes}" if suggestion.votes else ""
            slot_text = f" | Слот: {suggestion.get_slot_display()}"

            self.fields[field_name] = forms.BooleanField(
                required=False,
                label=f'{title} [{status_text}]{slot_text} | {date_text}{votes_text}',
                widget=forms.CheckboxInput(attrs={'data-suggestion-id': suggestion.id})
            )

    def get_selected_queryset(self):
        selected_ids = [
            field_name.removeprefix("suggestion_")
            for field_name, value in self.cleaned_data.items()
            if value and field_name.startswith("suggestion_")
        ]
        return BellSongSuggestion.objects.filter(pk__in=selected_ids)


class PollQuestionSelectionForm(forms.Form):
    selection_limit = ADMIN_SELECTION_LIMIT

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)

        polls = PollQuestion.objects.order_by(
            "-created_at",
            "-pk",
        )[:self.selection_limit]

        # Create a checkbox field for each poll
        for poll in polls:
            field_name = f'poll_{poll.id}'
            title = poll.title
            start_date = poll.start_date.strftime('%d.%m.%Y') if poll.start_date else "Без дата"
            end_date = poll.end_date.strftime('%d.%m.%Y') if poll.end_date else "Без дата"

            self.fields[field_name] = forms.BooleanField(
                required=False,
                label=f'{title} | Начало: {start_date} | Край: {end_date}',
                widget=forms.CheckboxInput(attrs={'data-poll-id': poll.id})
            )

    def get_selected_queryset(self):
        selected_ids = [
            field_name.removeprefix("poll_")
            for field_name, value in self.cleaned_data.items()
            if value and field_name.startswith("poll_")
        ]
        return PollQuestion.objects.filter(pk__in=selected_ids)

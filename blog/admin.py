from blog.models import AIContentCheck, AssistantRule, AssistantUnansweredQuestion, KnowledgeChunk, MemeWeekResult, SchoolCalendarImport, CalendarObservance, Posts, Category, UserProfile, Comments, PollQuestion, PollOption, PollAnswer, PollDraft, ContactSubmission, Notification, GamificationNotification, NotificationPreference, NotificationReadState, PushSubscription, PushDelivery, PageView, TermsOfService, Event, PostImage, BellSongSuggestion, PrivacyPolicy, MemeOfWeek, Cookie, SiteSettings, PostDocument, Changelog, ScheduleEntry, ScheduleImport, BlogLoginSession, PersonalDataCleanupRun, Badge, DigitalReward, GamificationLevel, GamificationPointRule, Mission, MissionActivity, PointTransaction, UserBadge, UserDigitalReward, UserMissionProgress, calculate_file_sha256
from django.contrib import admin
from django.contrib.contenttypes.models import ContentType
from django.core.exceptions import PermissionDenied, ValidationError
from django.db import models, transaction
from django import forms
from django.forms.models import BaseInlineFormSet
from django.http import Http404, HttpResponseNotAllowed
from django.urls import path, reverse
from django.utils.formats import date_format
from django.utils.html import format_html, format_html_join
from django.utils.safestring import mark_safe
from django.utils.http import url_has_allowed_host_and_scheme
from django.utils.text import Truncator, capfirst
from django.utils import timezone
import re
from datetime import datetime, time, timedelta
from unfold_markdown.widgets import MarkdownWidget
from unfold.widgets import UnfoldAdminCheckboxSelectMultipleWidget, UnfoldBooleanSwitchWidget
from .forms import (
    MemeSelectionForm,
    BadgeAdminForm,
    DigitalRewardAdminForm,
    MissionAdminForm,
    PollQuestionSelectionForm,
    PostAdminForm,
    SongSuggestionSelectionForm,
    ScheduleCsvImportForm,
    UserDigitalRewardAdminForm,
)
from unfold.admin import ModelAdmin, StackedInline, TabularInline
from unfold.decorators import action as unfold_action
from unfold.enums import ActionVariant
from django.contrib.auth.models import User, Group
from django.contrib.auth.admin import UserAdmin as BaseUserAdmin
from django.contrib.auth.admin import GroupAdmin as BaseGroupAdmin
from unfold.forms import UserChangeForm, UserCreationForm
from django.contrib import messages
from django.shortcuts import redirect
from django.template.response import TemplateResponse
from django.core.files.base import ContentFile
from django.core.files.uploadedfile import SimpleUploadedFile
from io import StringIO
import csv
from .session_auth import revoke_login_session
from .avatars import reset_profile_avatar
from .gamification.services import award_badge, change_points, evaluate_badge_for_all_users
from .games import admin as games_admin  # noqa: F401
from . import admin_header_logos  # noqa: F401
from .admin_ai import AIModelChoiceMixin
from .admin_videos import PostVideoUploadMixin, save_field as save_video_field
from .admin_roles import ADMIN_ROLE_BY_NAME
from .notification_categories import GENERAL

try:
    admin.site.unregister(Group)
except admin.sites.NotRegistered:
    pass


class GroupedFieldsetsMixin:
    """Split a long form into short, named sections without losing any field.

    `fieldset_groups` lists the sections. Fields Django would show that are not
    listed (for example a new model field added later) go to „Други“, so the
    form never silently drops something. Fields that are not on the form for
    this user are left out of the sections.
    """

    fieldset_groups = ()

    def get_fieldsets(self, request, obj=None):
        if not self.fieldset_groups:
            return super().get_fieldsets(request, obj)
        available = list(self.get_fields(request, obj))
        used = set()
        fieldsets = []
        for title, options in self.fieldset_groups:
            fields = [field for field in options['fields'] if field in available]
            if not fields:
                continue
            used.update(fields)
            fieldsets.append((title, {**options, 'fields': tuple(fields)}))
        leftovers = tuple(field for field in available if field not in used)
        if leftovers:
            # On a form with tabs, „Други“ is a tab too, or it would sit above them.
            tabbed = any('tab' in options.get('classes', ()) for _, options in self.fieldset_groups)
            fieldsets.append(('Други', {'fields': leftovers, 'classes': ('tab',) if tabbed else ()}))
        return fieldsets


def status_badge(text, tone):
    """Coloured label for change lists. tone: ok, warn, info, muted, danger."""
    return format_html('<span class="ux-badge ux-badge-{}">{}</span>', tone, text)


class PollStatusFilter(admin.SimpleListFilter):
    title = 'Състояние'
    parameter_name = 'poll_state'

    def lookups(self, request, model_admin):
        return (('active', 'Активна'), ('upcoming', 'Предстои'), ('past', 'Приключила'))

    def queryset(self, request, queryset):
        now = timezone.now()
        if self.value() == 'active':
            return queryset.filter(start_date__lte=now, end_date__gte=now)
        if self.value() == 'upcoming':
            return queryset.filter(start_date__gt=now)
        if self.value() == 'past':
            return queryset.filter(end_date__lt=now)
        return queryset


class EventTimeFilter(admin.SimpleListFilter):
    title = 'Кога'
    parameter_name = 'when'

    def lookups(self, request, model_admin):
        return (('upcoming', 'Предстоящи'), ('past', 'Минали'))

    def queryset(self, request, queryset):
        now = timezone.now()
        if self.value() == 'upcoming':
            return queryset.filter(start_datetime__gte=now)
        if self.value() == 'past':
            return queryset.filter(start_datetime__lt=now)
        return queryset


class PostStatusFilter(admin.SimpleListFilter):
    title = 'Статус'
    parameter_name = 'post_state'

    def lookups(self, request, model_admin):
        return (
            ('draft', 'Чернова'),
            ('pending', 'Чака одобрение'),
            ('scheduled', 'Планирана'),
            ('live', 'Публикувана'),
        )

    def queryset(self, request, queryset):
        now = timezone.now()
        if self.value() == 'draft':
            return queryset.filter(published=False)
        if self.value() == 'pending':
            return queryset.filter(published=True, allowed=False)
        if self.value() == 'scheduled':
            return queryset.filter(published=True, allowed=True, published_at__gt=now)
        if self.value() == 'live':
            return queryset.filter(published=True, allowed=True).exclude(published_at__gt=now)
        return queryset


MODERATION_STATUS_TONES = {'pending': 'warn', 'approved': 'ok', 'rejected': 'muted'}


class PendingFirstMixin:
    """Change list shows pending items first, then the newest."""

    pending_date_field = 'created_at'

    def get_ordering(self, request):
        # An expression, not an annotation: ModelAdmin.get_queryset orders
        # before subclasses could annotate.
        pending_first = models.Case(
            models.When(status='pending', then=models.Value(0)),
            default=models.Value(1),
            output_field=models.IntegerField(),
        )
        return (pending_first.asc(), f'-{self.pending_date_field}')


class QuickStatusMixin:
    """„✓ Одобри“ / „✕ Откажи“ buttons in the list for pending items.

    Works on a phone without the status menu + „Запис“. The status is changed
    with save(), so the usual signals still notify the student.
    """

    QUICK_STATUSES = {'approved': 'Одобрено', 'rejected': 'Отказано'}

    def get_urls(self):
        opts = self.model._meta
        return [
            path(
                '<path:object_id>/quick-status/<str:status>/',
                self.admin_site.admin_view(self.quick_status_view),
                name=f'{opts.app_label}_{opts.model_name}_quick_status',
            ),
        ] + super().get_urls()

    def quick_status_view(self, request, object_id, status):
        if request.method != 'POST':
            return HttpResponseNotAllowed(['POST'])
        if status not in self.QUICK_STATUSES:
            raise Http404
        obj = self.get_object(request, object_id)
        if obj is None:
            raise Http404
        if not self.has_change_permission(request, obj):
            raise PermissionDenied
        if obj.status != status:
            obj.status = status
            obj.save(update_fields=('status',))
            self.log_change(request, obj, [{'changed': {'fields': ['Статус']}}])
        name = getattr(obj, 'title', '') or str(obj)
        self.message_user(request, f'{self.QUICK_STATUSES[status]}: „{name}“.', messages.SUCCESS)

        opts = self.model._meta
        back = request.META.get('HTTP_REFERER', '')
        if not url_has_allowed_host_and_scheme(back, allowed_hosts={request.get_host()}, require_https=request.is_secure()):
            back = reverse(f'admin:{opts.app_label}_{opts.model_name}_changelist')
        return redirect(back)

    QUICK_BUTTONS = (
        ('approved', 'ux-quick-ok', '✓ Одобри'),
        ('rejected', 'ux-quick-no', '✕ Откажи'),
    )

    @admin.display(description='Бързо решение')
    def quick_status_buttons(self, obj):
        # Pending items get both buttons; decided ones keep the opposite one,
        # so a decision can be changed with one click.
        opts = self.model._meta
        url_name = f'admin:{opts.app_label}_{opts.model_name}_quick_status'
        # The buttons post the list's own form (it carries the CSRF token) to
        # their own address, so no nested <form> is needed.
        buttons = format_html_join(
            '',
            '<button type="submit" class="ux-quick-btn {}" formaction="{}" formmethod="post" formnovalidate>{}</button>',
            (
                (css, reverse(url_name, args=(obj.pk, status)), label)
                for status, css, label in self.QUICK_BUTTONS
                if status != obj.status
            ),
        )
        return format_html('<span class="ux-quick">{}</span>', buttons)


class DateSelectionForm(forms.Form):
    delete_before_date = forms.DateField(
        label="Изтрий записите преди:",
        widget=forms.DateInput(attrs={'type': 'date'})
    )


class PointAdjustmentForm(forms.Form):
    points = forms.IntegerField(
        label='Промяна в точки',
        min_value=-10000,
        max_value=10000,
        help_text='Използвайте отрицателна стойност за отнемане.',
    )
    reason = forms.CharField(
        label='Причина',
        max_length=255,
        widget=forms.Textarea(attrs={'rows': 3}),
    )


class BadgeAwardForm(forms.Form):
    badge = forms.ModelChoiceField(
        label='Значка',
        queryset=Badge.objects.filter(active=True).order_by('title'),
    )
    reason = forms.CharField(
        label='Причина',
        max_length=255,
        required=False,
    )


class BlogSessionStatusFilter(admin.SimpleListFilter):
    title = 'Статус'
    parameter_name = 'session_status'

    def lookups(self, request, model_admin):
        return (
            ('active', 'Активна'),
            ('revoked', 'Прекратена'),
            ('expired', 'Изтекла'),
        )

    def queryset(self, request, queryset):
        now = timezone.now()
        if self.value() == 'active':
            return queryset.filter(revoked_at__isnull=True, expires_at__gt=now)
        if self.value() == 'revoked':
            return queryset.filter(revoked_at__isnull=False)
        if self.value() == 'expired':
            return queryset.filter(revoked_at__isnull=True, expires_at__lte=now)
        return queryset


@admin.register(BlogLoginSession)
class BlogLoginSessionAdmin(ModelAdmin):
    list_display = (
        'user',
        'auth_method',
        'session_status',
        'ip_address',
        'network_operator',
        'device_label',
        'created_at',
        'last_seen_at',
    )
    list_filter = (
        BlogSessionStatusFilter,
        'auth_method',
        'created_at',
    )
    search_fields = (
        'user__username',
        'user__email',
        'ip_address',
        'network_operator',
    )
    ordering = ('-created_at',)
    readonly_fields = (
        'id',
        'user',
        'auth_method',
        'ip_address',
        'network_operator',
        'network_asn',
        'device_label',
        'created_at',
        'last_seen_at',
        'expires_at',
        'revoked_at',
        'revoked_reason',
    )
    exclude = ('refresh_jti',)
    actions = ('revoke_selected_sessions',)

    @admin.display(description='Статус')
    def session_status(self, obj):
        if obj.revoked_at is not None:
            return 'Прекратена'
        if obj.expires_at <= timezone.now():
            return 'Изтекла'
        return 'Активна'

    @admin.action(
        description='Прекрати избраните сесии',
        permissions=('change',),
    )
    def revoke_selected_sessions(self, request, queryset):
        if not request.user.is_superuser:
            raise PermissionDenied
        changed = 0
        with transaction.atomic():
            sessions = BlogLoginSession.objects.select_for_update().filter(
                pk__in=queryset.values('pk')
            )
            for login_session in sessions:
                if revoke_login_session(
                    login_session,
                    BlogLoginSession.REVOKED_ADMIN,
                ):
                    changed += 1
        self.message_user(
            request,
            f'Прекратени сесии: {changed}.',
            messages.SUCCESS,
        )

    def get_actions(self, request):
        actions = super().get_actions(request)
        if not request.user.is_superuser:
            actions.pop('revoke_selected_sessions', None)
        return actions

    def has_add_permission(self, request):
        return False

    def has_change_permission(self, request, obj=None):
        return request.user.is_superuser

    def has_delete_permission(self, request, obj=None):
        return False


@admin.register(PersonalDataCleanupRun)
class PersonalDataCleanupRunAdmin(ModelAdmin):
    list_display = (
        'started_at',
        'status',
        'dry_run',
        'retention_days',
        'affected_records_display',
        'finished_at',
        'error_preview',
    )
    list_filter = ('status', 'dry_run', 'started_at')
    ordering = ('-started_at',)
    date_hierarchy = 'started_at'
    readonly_fields = (
        'id',
        'started_at',
        'finished_at',
        'retention_days',
        'cutoff_at',
        'dry_run',
        'status',
        'affected_records_display',
        'result_summary',
        'result_counts',
        'error_message',
    )
    fields = readonly_fields

    RESULT_LABELS = {
        'consent_records': 'Съгласия за бисквитки',
        'blog_login_sessions': 'Сесии в блога',
        'valentine_sessions': 'Сесии във валентинките',
        'valentine_login_attempts': 'Опити за вход във валентинките',
        'expired_django_sessions': 'Изтекли Django сесии',
        'expired_jwt_tokens': 'Изтекли JWT токени',
    }

    @admin.display(description='Общо записи')
    def affected_records_display(self, obj):
        return obj.affected_records

    @admin.display(description='Резултат')
    def result_summary(self, obj):
        if not obj.result_counts:
            return '—'
        return '\n'.join(
            f'{self.RESULT_LABELS.get(key, key)}: {value}'
            for key, value in sorted(obj.result_counts.items())
        )

    @admin.display(description='Грешка')
    def error_preview(self, obj):
        return Truncator(obj.error_message).chars(80) if obj.error_message else '—'

    def has_module_permission(self, request):
        return request.user.is_active and request.user.is_superuser

    def has_view_permission(self, request, obj=None):
        return request.user.is_active and request.user.is_superuser

    def has_add_permission(self, request):
        return False

    def has_change_permission(self, request, obj=None):
        return False

    def has_delete_permission(self, request, obj=None):
        return False


@admin.register(ScheduleEntry)
class ScheduleEntryAdmin(ModelAdmin):
    change_list_template = 'admin/scheduleentry/change_list.html'
    list_display = ('class_name', 'lesson_number', 'monday', 'tuesday', 'wednesday', 'thursday', 'friday')
    list_filter = ('class_name',)
    search_fields = ('class_name', 'monday', 'tuesday', 'wednesday', 'thursday', 'friday')
    ordering = ('class_name', 'lesson_number')

    def get_urls(self):
        opts = self.model._meta
        custom_urls = [
            path(
                'import-csv/',
                self.admin_site.admin_view(self.import_csv_view),
                name=f'{opts.app_label}_{opts.model_name}_import_csv',
            ),
        ]
        return custom_urls + super().get_urls()

    def import_csv_view(self, request):
        if not self.has_change_permission(request):
            raise PermissionDenied

        if request.method == 'POST':
            form = ScheduleCsvImportForm(request.POST, request.FILES)
            if form.is_valid():
                entries = form.entries
                with transaction.atomic():
                    self._create_current_snapshot_if_missing(request)
                    previous_count = ScheduleEntry.objects.count()
                    ScheduleImport.objects.filter(is_current=True).update(is_current=False)
                    ScheduleImport.objects.create(
                        source_file=form.cleaned_data['csv_file'],
                        imported_by=request.user,
                        entry_count=len(entries),
                        is_current=True,
                    )
                    ScheduleEntry.objects.all().delete()
                    ScheduleEntry.objects.bulk_create(entries)
                self.message_user(
                    request,
                    f'Програмата е обновена: добавени са {len(entries)} реда и са заменени {previous_count} стари реда.',
                    messages.SUCCESS,
                )
                return redirect('admin:blog_scheduleentry_changelist')
        else:
            form = ScheduleCsvImportForm()

        context = {
            **self.admin_site.each_context(request),
            'opts': self.model._meta,
            'title': 'Импортиране на учебна програма от CSV',
            'form': form,
        }
        return TemplateResponse(request, 'admin/scheduleentry/import_csv.html', context)

    def _create_current_snapshot_if_missing(self, request):
        """Preserve the schedule that existed before history support was enabled."""
        if ScheduleImport.objects.filter(is_current=True).exists():
            return

        existing_entries = list(ScheduleEntry.objects.all())
        if not existing_entries:
            return

        csv_buffer = StringIO()
        writer = csv.writer(csv_buffer, delimiter=';')
        writer.writerow(['Клас', 'Час', 'Понеделник', 'Вторник', 'Сряда', 'Четвъртък', 'Петък'])
        for entry in existing_entries:
            writer.writerow([
                entry.class_name,
                entry.lesson_number,
                entry.monday,
                entry.tuesday,
                entry.wednesday,
                entry.thursday,
                entry.friday,
            ])

        snapshot = ScheduleImport(
            imported_by=request.user,
            entry_count=len(existing_entries),
            is_current=True,
        )
        snapshot.source_file.save(
            'schedule_before_history.csv',
            ContentFile(csv_buffer.getvalue().encode('utf-8-sig')),
            save=False,
        )
        snapshot.save()


@admin.register(ScheduleImport)
class ScheduleImportAdmin(ModelAdmin):
    list_display = ('__str__', 'imported_by', 'entry_count', 'is_current', 'restore_link')
    list_filter = ('is_current', 'imported_at')
    readonly_fields = ('source_file', 'imported_at', 'imported_by', 'entry_count', 'is_current')
    ordering = ('-imported_at',)

    def get_urls(self):
        opts = self.model._meta
        custom_urls = [
            path(
                '<int:pk>/restore/',
                self.admin_site.admin_view(self.restore_view),
                name=f'{opts.app_label}_{opts.model_name}_restore',
            ),
        ]
        return custom_urls + super().get_urls()

    @admin.display(description='Действие')
    def restore_link(self, obj):
        if obj.is_current:
            return 'Текуща версия'
        url = reverse('admin:blog_scheduleimport_restore', args=(obj.pk,))
        return format_html('<a class="button" href="{}">Върни тази версия</a>', url)

    def restore_view(self, request, pk):
        schedule_import = self.get_object(request, pk)
        if schedule_import is None:
            raise Http404
        if not self.has_change_permission(request, schedule_import):
            raise PermissionDenied

        if request.method == 'POST':
            with schedule_import.source_file.open('rb') as source_file:
                uploaded_file = SimpleUploadedFile(
                    schedule_import.source_file.name.rsplit('/', 1)[-1],
                    source_file.read(),
                    content_type='text/csv',
                )
            form = ScheduleCsvImportForm({}, {'csv_file': uploaded_file})
            if not form.is_valid():
                self.message_user(
                    request,
                    'Версията не може да бъде възстановена, защото CSV файлът е невалиден: '
                    + '; '.join(form.errors.get('csv_file', [])),
                    messages.ERROR,
                )
                return redirect('admin:blog_scheduleimport_changelist')

            with transaction.atomic():
                ScheduleImport.objects.filter(is_current=True).update(is_current=False)
                schedule_import.is_current = True
                schedule_import.save(update_fields=['is_current'])
                ScheduleEntry.objects.all().delete()
                ScheduleEntry.objects.bulk_create(form.entries)
            self.message_user(request, 'Старата версия на програмата е възстановена успешно.', messages.SUCCESS)
            return redirect('admin:blog_scheduleentry_changelist')

        context = {
            **self.admin_site.each_context(request),
            'opts': self.model._meta,
            'title': 'Възстановяване на учебна програма',
            'schedule_import': schedule_import,
        }
        return TemplateResponse(request, 'admin/scheduleimport/restore_confirm.html', context)

    def has_add_permission(self, request):
        return False

    def has_delete_permission(self, request, obj=None):
        return False

# 2. Регистрираме Group наново, но с Unfold класа
@admin.register(Group)
class GroupAdmin(BaseGroupAdmin, ModelAdmin):
    list_display = ('name', 'role_description', 'permission_count', 'member_count')
    search_fields = ('name',)
    filter_horizontal = ("permissions",)
    fieldsets = (
        (None, {"fields": ("name",)}),
        ("Права", {
            "fields": ("permissions",),
            "classes": ["permissions-box"],
        }),
    )

    def get_queryset(self, request):
        return super().get_queryset(request).prefetch_related('permissions', 'user_set')

    @admin.display(description='Предназначение')
    def role_description(self, obj):
        role = ADMIN_ROLE_BY_NAME.get(obj.name)
        return role.description if role else 'Персонализирана роля'

    @admin.display(description='Права')
    def permission_count(self, obj):
        return len(obj.permissions.all())

    @admin.display(description='Потребители')
    def member_count(self, obj):
        return len(obj.user_set.all())

    def has_add_permission(self, request):
        return request.user.is_active and request.user.is_superuser

    def has_change_permission(self, request, obj=None):
        return request.user.is_active and request.user.is_superuser

    def has_delete_permission(self, request, obj=None):
        return request.user.is_active and request.user.is_superuser


admin.site.unregister(User)


@admin.register(UserProfile)
class UserProfileAdmin(ModelAdmin):
    list_display = (
        'user',
        'gamification_points',
        'public_profile_enabled',
        'email_verified',
        'avatar_preview',
        'avatar_source',
        'avatar_preset',
        'avatar_updated_at',
    )
    list_filter = (
        'public_profile_enabled', 'show_email_on_profile',
        'show_comments_on_profile', 'leaderboard_opt_in', 'email_verified', 'avatar_source',
        'avatar_updated_at',
    )
    search_fields = ('user__username', 'user__email')
    ordering = ('-gamification_points', 'user__username')
    readonly_fields = (
        'user',
        'avatar_preview',
        'avatar_source',
        'avatar_preset',
        'avatar_user_selected',
        'avatar_updated_at',
        'email_verified',
        'email_verified_at',
        'gamification_points',
        'leaderboard_opt_in',
    )
    exclude = ('avatar',)
    actions = ('reset_selected_avatars', 'adjust_points', 'award_selected_badge')

    def get_queryset(self, request):
        return super().get_queryset(request).select_related('user')

    def get_readonly_fields(self, request, obj=None):
        fields = set(super().get_readonly_fields(request, obj))
        if not request.user.is_superuser:
            fields.update(field.name for field in self.model._meta.fields)
        return tuple(fields)

    def get_search_fields(self, request):
        if not request.user.is_superuser:
            return ('user__username',)
        return super().get_search_fields(request)

    def _gamification_action_response(self, request, queryset, form, title, action):
        return TemplateResponse(
            request,
            'admin/gamification_action.html',
            {
                'form': form,
                'title': title,
                'queryset': queryset,
                'action': action,
                'opts': self.model._meta,
                'selected_count': queryset.count(),
            },
        )

    @admin.action(
        description='Дай или отнеми точки с причина',
        permissions=('change',),
    )
    def adjust_points(self, request, queryset):
        if not self.has_change_permission(request):
            raise PermissionDenied
        if 'apply' in request.POST:
            form = PointAdjustmentForm(request.POST)
            if form.is_valid():
                changed = 0
                with transaction.atomic():
                    for profile in queryset.select_for_update().select_related('user'):
                        point_transaction, created = change_points(
                            user=profile.user,
                            points=form.cleaned_data['points'],
                            action='admin_adjustment',
                            description=form.cleaned_data['reason'],
                            source=PointTransaction.Source.ADMIN,
                            created_by=request.user,
                            evaluate_badges=False,
                        )
                        changed += int(created)
                self.message_user(
                    request,
                    f'Коригирани профили: {changed}.',
                    messages.SUCCESS,
                )
                return redirect(request.get_full_path())
        else:
            form = PointAdjustmentForm()
        return self._gamification_action_response(
            request, queryset, form, 'Корекция на точки', 'adjust_points'
        )

    @admin.action(
        description='Дай значка на избраните потребители',
        permissions=('change',),
    )
    def award_selected_badge(self, request, queryset):
        if not self.has_change_permission(request):
            raise PermissionDenied
        if 'apply' in request.POST:
            form = BadgeAwardForm(request.POST)
            if form.is_valid():
                awarded = 0
                for profile in queryset.select_related('user'):
                    _, created = award_badge(
                        profile.user,
                        form.cleaned_data['badge'],
                        awarded_by=request.user,
                        reason=form.cleaned_data['reason'],
                    )
                    awarded += int(created)
                self.message_user(
                    request,
                    f'Дадени нови значки: {awarded}.',
                    messages.SUCCESS,
                )
                return redirect(request.get_full_path())
        else:
            form = BadgeAwardForm()
        return self._gamification_action_response(
            request, queryset, form, 'Даване на значка', 'award_selected_badge'
        )

    @admin.display(description='Преглед')
    def avatar_preview(self, obj):
        if obj.avatar_url:
            return format_html(
                '<img src="{}" alt="" width="56" height="56" '
                'style="border-radius:50%;object-fit:cover;" />',
                obj.avatar_url,
            )
        initial = (obj.user.username or '?')[:1].upper()
        return format_html(
            '<span style="display:inline-flex;width:56px;height:56px;'
            'align-items:center;justify-content:center;border-radius:50%;'
            'background:#e2e8f0;color:#334155;font-weight:700;">{}</span>',
            initial,
        )

    @admin.action(
        description='Върни избраните профили към инициали',
        permissions=('change',),
    )
    def reset_selected_avatars(self, request, queryset):
        if not self.has_change_permission(request):
            raise PermissionDenied
        changed = 0
        with transaction.atomic():
            profiles = UserProfile.objects.select_for_update().filter(
                pk__in=queryset.values('pk')
            )
            for profile in profiles:
                reset_profile_avatar(profile, user_selected=True)
                self.log_change(
                    request,
                    profile,
                    'Профилната снимка е върната към инициали.',
                )
                changed += 1
        self.message_user(
            request,
            f'Нулирани профилни снимки: {changed}.',
            messages.SUCCESS,
        )

    def has_add_permission(self, request):
        return False

    def has_delete_permission(self, request, obj=None):
        return False


@admin.register(User)
class UserAdmin(BaseUserAdmin, ModelAdmin):
    form = UserChangeForm
    add_form = UserCreationForm
    list_display = (
        'username', 'email', 'first_name', 'last_name', 'assigned_roles',
        'is_staff', 'last_login', 'date_joined',
    )
    ordering = ('-last_login',)  # По подразбиране — последно логвалите се първи
    list_filter = ('is_staff', 'is_superuser', 'is_active', 'groups', 'last_login')
    search_fields = ('username', 'first_name', 'last_name', 'email', 'groups__name')

    def get_queryset(self, request):
        return super().get_queryset(request).prefetch_related('groups')

    def get_list_display(self, request):
        if not request.user.is_superuser:
            return (
                'username', 'first_name', 'last_name', 'is_active', 'last_login',
            )
        return super().get_list_display(request)

    def get_list_filter(self, request):
        if not request.user.is_superuser:
            return ('is_active', 'last_login')
        return super().get_list_filter(request)

    def get_search_fields(self, request):
        if not request.user.is_superuser:
            return ('username', 'first_name', 'last_name')
        return super().get_search_fields(request)

    @admin.display(description='Роли')
    def assigned_roles(self, obj):
        names = [group.name for group in obj.groups.all()]
        if names:
            return ', '.join(names)
        # A superuser needs no role: it can do everything anyway.
        return 'Пълен достъп' if obj.is_superuser else 'Без роля'

    # Editing an existing user (superusers only). Roles come from „Групи“;
    # the 295 single permissions are rarely needed, so they are folded away.
    change_fieldsets = (
        ('Вход', {'fields': ('username', 'password')}),
        ('Лична информация', {'fields': ('first_name', 'last_name', 'email')}),
        ('Роля и достъп', {
            'description': (
                'Изберете роля от „Групи“ — тя дава нужните права. '
                '„Достъп до админ панела“ позволява влизане тук; „Пълен достъп“ дава всички права.'
            ),
            'fields': ('is_active', 'is_staff', 'is_superuser', 'groups'),
        }),
        ('Отделни права (рядко нужни)', {
            'classes': ('collapse',),
            'description': 'Обикновено е достатъчна роля от „Групи“. Добавяйте отделни права само по изключение.',
            'fields': ('user_permissions',),
        }),
        ('Дати', {'fields': ('last_login', 'date_joined')}),
    )

    def get_fieldsets(self, request, obj=None):
        if not request.user.is_superuser and obj is not None:
            return (
                (None, {
                    'fields': (
                        'username', 'first_name', 'last_name', 'is_active',
                        'last_login', 'date_joined',
                    ),
                }),
            )
        if obj is not None:
            return self.change_fieldsets
        return super().get_fieldsets(request, obj)

    def has_add_permission(self, request):
        return request.user.is_active and request.user.is_superuser

    def has_change_permission(self, request, obj=None):
        return request.user.is_active and request.user.is_superuser

    def has_delete_permission(self, request, obj=None):
        return request.user.is_active and request.user.is_superuser


class PostImageInlineFormSet(BaseInlineFormSet):
    """Validate gallery-wide rules before any inline image is saved."""

    def clean(self):
        super().clean()
        if any(self.errors):
            return

        featured_count = 0
        known_hashes = {}
        for form in self.forms:
            cleaned_data = getattr(form, 'cleaned_data', {})
            if not cleaned_data or cleaned_data.get('DELETE'):
                continue

            if cleaned_data.get('is_featured'):
                featured_count += 1

            image = cleaned_data.get('image')
            if not image:
                continue
            digest = form.instance.file_hash
            if not digest or 'image' in form.changed_data:
                try:
                    digest = calculate_file_sha256(image)
                except (FileNotFoundError, OSError, ValueError):
                    continue
                image._post_image_sha256 = digest
                uploaded_file = getattr(image, 'file', None)
                if uploaded_file is not None:
                    uploaded_file._post_image_sha256 = digest
                form.instance.file_hash = digest
                if form.instance.pk and not form.changed_data:
                    form.instance._gallery_hash_needs_backfill = True

            duplicate_name = known_hashes.get(digest)
            if duplicate_name:
                raise ValidationError(
                    'Галерията съдържа дублирани снимки: '
                    f'„{duplicate_name}“ и „{image.name.rsplit("/", 1)[-1]}“.'
                )
            known_hashes[digest] = image.name.rsplit('/', 1)[-1]

        if featured_count > 1:
            raise ValidationError(
                'Изберете само една водеща снимка за галерията.'
            )

    def save(self, commit=True):
        instances = super().save(commit=commit)
        if commit:
            for form in self.initial_forms:
                instance = form.instance
                if getattr(instance, '_gallery_hash_needs_backfill', False):
                    PostImage.objects.filter(
                        pk=instance.pk,
                        file_hash__isnull=True,
                    ).update(file_hash=instance.file_hash)
        return instances


class PostImageInline(StackedInline):
    model = PostImage
    formset = PostImageInlineFormSet
    extra = 0
    fields = (
        'image_preview',
        'image',
        'title',
        'alt_text',
        'is_featured',
        'focus_x',
        'focus_y',
        'position',
    )
    readonly_fields = ('image_preview',)
    ordering_field = 'position'
    hide_ordering_field = True
    # Unfold keeps the drag handle in the header while the detailed fields stay
    # collapsed.  An inline with validation errors opens automatically.
    collapsible = True
    show_change_link = True
    # admin_ux.js shows the gallery only under the „Снимки и файлове“ tab.
    classes = ('ux-into-tab', 'ux-tab-снимки-и-файлове')
    verbose_name = 'Снимка в галерията'
    verbose_name_plural = (
        'Галерия — влачете дръжката, за да промените реда; натиснете заглавието за детайли'
    )

    @admin.display(description='Преглед на кадрирането')
    def image_preview(self, obj):
        if not obj or not obj.image:
            return 'Ще се появи след записване.'
        return format_html(
            '<img src="{}" alt="{}" loading="lazy" decoding="async" '
            'style="width:220px;height:150px;object-fit:cover;'
            'object-position:{}% {}%;border-radius:10px;" />',
            (obj.thumbnail_image or obj.image).url,
            obj.alt_text or obj.title or '',
            obj.focus_x,
            obj.focus_y,
        )

@admin.register(Posts)
class PostsAdmin(PostVideoUploadMixin, GroupedFieldsetsMixin, ModelAdmin):
    form = PostAdminForm
    # Tabs instead of one long page. The gallery list shows only with
    # „Снимки и файлове“ (admin_ux.js, see `classes` on PostImageInline).
    fieldset_groups = (
        ('Основно', {
            'classes': ('tab',),
            'description': 'Само тези полета са задължителни: заглавие, кратко въведение и текст.',
            'fields': ('title', 'hook', 'content', 'categories'),
        }),
        ('Снимки и файлове', {
            'classes': ('tab',),
            'description': 'Банерът се показва най-горе. Снимките от галерията, видеата и документите са по избор.',
            'fields': ('banner', 'gallery_images', 'post_videos', 'gallery_documents', 'delete_documents'),
        }),
        ('Публикуване', {
            'classes': ('tab',),
            'description': (
                'Без отметка „Публикувана“ статията се пази като чернова. '
                'Празна дата = излиза веднага; бъдеща дата = излиза тогава.'
            ),
            'fields': ('published', 'published_at', 'allowed', 'author', 'created_at'),
        }),
        ('ИИ резюме', {
            'classes': ('tab',),
            'description': 'Кратко резюме „Накратко“ над статията.',
            'fields': ('ai_summary_info', 'ai_summary'),
        }),
    )
    inlines = (PostImageInline,)
    readonly_fields_base = ('author', 'created_at', 'ai_summary_info')
    list_display = ('title', 'author', 'categories_display', 'publication_status', 'views_30_days', 'published_at')
    list_filter = (PostStatusFilter, 'published', 'allowed', 'categories', 'published_at', 'created_at')
    search_fields = ('title', 'content')
    exclude = ('author',)
    actions = ('regenerate_ai_summary',)

    def formfield_for_manytomany(self, db_field, request, **kwargs):
        # A short list of checkboxes (at most 3 can be chosen) instead of the
        # two-box picker, which was wider than the screen.
        if db_field.name == 'categories':
            kwargs['widget'] = UnfoldAdminCheckboxSelectMultipleWidget()
        return super().formfield_for_manytomany(db_field, request, **kwargs)

    @admin.display(description='Състояние на резюмето')
    def ai_summary_info(self, obj):
        if not obj or not obj.pk:
            return 'Резюмето се прави автоматично след публикуване.'
        if obj.ai_summary_manual:
            return 'Редактирано ръчно — ИИ няма да го презаписва.'
        if not obj.ai_summary:
            return 'Още няма резюме. Ще се появи до няколко минути след публикуване.'
        updated = timezone.localtime(obj.ai_summary_updated_at).strftime('%d.%m.%Y %H:%M') if obj.ai_summary_updated_at else '—'
        if obj.ai_summary_source_hash != obj.ai_summary_source_digest():
            return f'Направено от ИИ на {updated}. Статията е променена — ще се обнови автоматично.'
        return f'Направено от ИИ на {updated}.'

    @admin.action(
        description='Генерирай ИИ резюме наново',
        permissions=['change'],
    )
    def regenerate_ai_summary(self, request, queryset):
        from .ai import config
        from .ai.client import AIError
        from .ai.summaries import generate_summary

        if not config.ai_feature_enabled(config.SUMMARIES):
            self.message_user(
                request,
                'ИИ резюметата са изключени (копче в „Настройки на сайта“ или липсващи ключове).',
                messages.WARNING,
            )
            return
        done = failed = 0
        for post in queryset:
            if not self.has_change_permission(request, post):
                continue
            try:
                generate_summary(post)
                done += 1
            except AIError as exc:
                failed += 1
                self.message_user(request, f'„{post.title}“: {exc}', messages.ERROR)
        if done:
            self.message_user(request, f'Готови резюмета: {done}.', messages.SUCCESS)

    @admin.display(description='Статус', ordering='published_at')
    def publication_status(self, obj):
        if not obj.published:
            return status_badge('Чернова', 'muted')
        if not obj.allowed:
            return status_badge('Чака одобрение', 'warn')
        if obj.published_at and obj.published_at > timezone.now():
            local = timezone.localtime(obj.published_at)
            return status_badge(f'Планирана за {local:%d.%m.%Y %H:%M}', 'info')
        return status_badge('Публикувана', 'ok')

    @admin.display(description='Прегледи (30 дни)', ordering='views_30')
    def views_30_days(self, obj):
        return getattr(obj, 'views_30', '—')

    @admin.display(description='Категории')
    def categories_display(self, obj):
        return ', '.join(c.full_name for c in obj.categories.all()) or '—'

    def get_form(self, request, obj=None, change=False, **kwargs):
        form = super().get_form(request, obj, change=change, **kwargs)
        form.request_user = request.user
        return form

    # V V V ДОБАВЯНЕ НА MARKDOWN ВИДЖЕТ V V V
    def formfield_for_dbfield(self, db_field, request, **kwargs):
        if db_field.name == "content":
            kwargs["widget"] = MarkdownWidget(attrs={"rows": 25})
        formfield = super().formfield_for_dbfield(db_field, request, **kwargs)
        if db_field.name == "hook" and formfield is not None:
            # Up to 100 characters: three rows are enough and keep the form short.
            formfield.widget.attrs["rows"] = 3
        return formfield

    # V V V КОРЕКЦИЯ НА READONLY_FIELDS V V V
    def get_readonly_fields(self, request, obj=None):
        user = request.user
        base_fields = list(self.readonly_fields_base)
        if not user.has_perm('blog.can_allow_posts'):
            base_fields.append('allowed')
        return tuple(base_fields)

    def save_model(self, request, obj, form, change):
        documents_to_delete = form.cleaned_data.get('delete_documents') or []
        if documents_to_delete and not request.user.has_perm('blog.delete_postdocument'):
            raise PermissionDenied

        is_new_post = obj.pk is None
        pending_banner = obj.banner if is_new_post and obj.banner else None

        # ImageField calculates upload_to before an AutoField primary key is
        # assigned.  Save a new post without the banner first, then commit the
        # banner below so it always lands in posts/<post id>/banner/.
        if pending_banner is not None:
            obj.banner = None

        if is_new_post:
            obj.author = request.user
        if 'ai_summary' in (getattr(form, 'changed_data', None) or ()):
            # A summary typed by a person wins over the AI. Clearing the field
            # hands it back to the AI, which writes a new one on the next run.
            obj.ai_summary = (obj.ai_summary or '').strip()
            obj.ai_summary_manual = bool(obj.ai_summary)
            obj.ai_summary_updated_at = timezone.now()
            if not obj.ai_summary:
                obj.ai_summary_source_hash = ''
        super().save_model(request, obj, form, change)

        if pending_banner is not None:
            obj.banner = pending_banner
            obj.save(update_fields=('banner',))

        # Use the form's cleaned values so image/content and size validation
        # cannot be bypassed by reading request.FILES directly.
        images = form.cleaned_data.get('gallery_images') or []
        if not isinstance(images, (list, tuple)):
            images = [images]
        last_position = obj.images.aggregate(
            max_position=models.Max('position')
        )['max_position']
        next_position = 0 if last_position is None else last_position + 1
        has_featured_image = obj.images.filter(is_featured=True).exists()
        created_images = []
        try:
            with transaction.atomic():
                for offset, image in enumerate(images):
                    created_images.append(PostImage.objects.create(
                        post=obj,
                        image=image,
                        position=next_position + offset,
                        is_featured=not has_featured_image and offset == 0,
                        file_hash=getattr(image, '_post_image_sha256', None),
                    ))
        except Exception:
            # The admin wraps DB work in a transaction, but a rolled-back
            # multipart upload otherwise leaves successful earlier files.
            for created in created_images:
                for field in (created.image, created.display_image, created.thumbnail_image):
                    if field:
                        field.storage.delete(field.name)
            raise

        # Handle multiple document uploads
        documents = form.cleaned_data.get('gallery_documents') or []
        if not isinstance(documents, (list, tuple)):
            documents = [documents]
        for document in documents:
            PostDocument.objects.create(post=obj, file=document)

        # Handle document deletion
        if documents_to_delete:
            PostDocument.objects.filter(pk__in=documents_to_delete, post=obj).delete()

        save_video_field(form.cleaned_data.get('post_videos'), post=obj, user=request.user)


    # V V V КОРЕКЦИЯ НА GET_QUERYSET V V V
    def get_queryset(self, request):
        qs = super().get_queryset(request).prefetch_related('categories').annotate(
            views_30=models.Count(
                'page_views',
                filter=models.Q(page_views__created_at__gte=timezone.now() - timedelta(days=30)),
            ),
        )
        user = request.user
        if user.is_superuser:
            return qs
        if user.has_perm('blog.can_view_all_pnp_posts'):
            return qs
        if user.has_perm('blog.can_view_all_posts'):
            return qs.filter(published=True)
        if user.has_perm('blog.view_only_posts'):
            return qs.filter(author=user)
        return qs.filter(author=user, published=True)

    def has_change_permission(self, request, obj=None):
        if not super().has_change_permission(request, obj):
            return False
        if obj is None or request.user.is_superuser or obj.author_id == request.user.pk:
            return True
        return request.user.has_perm('blog.can_edit_users_post')

    def has_delete_permission(self, request, obj=None):
        if not super().has_delete_permission(request, obj):
            return False
        if obj is None or request.user.is_superuser or obj.author_id == request.user.pk:
            return True
        return request.user.has_perm('blog.can_edit_users_post')

class AICheckListFilter(admin.SimpleListFilter):
    title = 'ИИ проверка'
    parameter_name = 'ai_check'

    def lookups(self, request, model_admin):
        return (
            ('flagged', '⚠️ Маркирани от ИИ'),
            ('ok', '✓ Изглеждат наред'),
            ('unchecked', 'Непроверени'),
        )

    def queryset(self, request, queryset):
        if self.value() == 'flagged':
            return queryset.filter(ai_checks__verdict=AIContentCheck.VERDICT_FLAGGED)
        if self.value() == 'ok':
            return queryset.filter(ai_checks__verdict=AIContentCheck.VERDICT_OK)
        if self.value() == 'unchecked':
            return queryset.exclude(
                ai_checks__verdict__in=(AIContentCheck.VERDICT_OK, AIContentCheck.VERDICT_FLAGGED)
            )
        return queryset


class AICheckAdminMixin:
    """Adds the „ИИ“ column. The check only helps; moderators still decide."""

    def get_queryset(self, request):
        return super().get_queryset(request).prefetch_related('ai_checks')

    @admin.display(description='ИИ')
    def ai_check_display(self, obj):
        check = next(iter(obj.ai_checks.all()), None)
        if check is None:
            return format_html('<span title="{}">…</span>', 'Още не е проверено')
        if check.verdict == AIContentCheck.VERDICT_FLAGGED:
            return format_html(
                '<span title="{}" style="color:#b45309;font-weight:600">⚠️ {}</span>',
                check.reason or 'Без обяснение',
                check.get_category_display() or 'Възможно неподходящо',
            )
        if check.verdict == AIContentCheck.VERDICT_OK:
            return format_html('<span title="{}">✓</span>', 'Изглежда наред')
        return format_html('<span title="{}">—</span>', 'Проверката не успя')


@admin.register(Category)
class CategoryAdmin(ModelAdmin):
    list_display = ('full_name', 'short_name')
    search_fields = ('full_name',)

@admin.register(Comments)
class CommentsAdmin(AICheckAdminMixin, ModelAdmin):
    readonly_fields = ('user', 'content', 'created_at', 'post', 'parent')
    list_display = ('content_preview', 'user', 'post', 'created_display', 'ai_check_display')
    list_filter = (AICheckListFilter, 'created_at')
    search_fields = ('user__username', 'content')

    def get_ordering(self, request):
        # Comments marked by the AI first, then the newest. An expression, not an
        # annotation: ModelAdmin.get_queryset orders before subclasses annotate.
        flagged = AIContentCheck.objects.filter(
            content_type=ContentType.objects.get_for_model(Comments),
            object_id=models.OuterRef('pk'),
            verdict=AIContentCheck.VERDICT_FLAGGED,
        )
        return (models.Exists(flagged).desc(), '-created_at')

    @admin.display(description='Коментар')
    def content_preview(self, obj):
        return Truncator(obj.content).chars(90)

    @admin.display(description='Написан на', ordering='created_at')
    def created_display(self, obj):
        return timezone.localtime(obj.created_at).strftime('%d.%m.%Y %H:%M')

    def has_add_permission(self, request):
        return False

class PollOptionInline(admin.TabularInline):
    model = PollOption
    extra = 4
    max_num = 4
    verbose_name = "Опция"
    verbose_name_plural = "Опции (Системата автоматично ще запази само един маркиран като 'верен' отговор и максимум до 4 отговора на анкета!)"
    fields = ('key', 'text', 'image', 'image_preview', 'is_correct')
    readonly_fields = ('key', 'image_preview')

    def image_preview(self, obj):
        if obj.image:
            return format_html(
                '<img src="{}" style="max-width: 100px; max-height: 100px;" alt="" />',
                obj.image.url,
            )
        return "Няма"
    image_preview.short_description = "Преглед"

@admin.register(PollQuestion)
class PollQuestionAdmin(GroupedFieldsetsMixin, ModelAdmin):
    fieldset_groups = (
        ('Въпрос', {
            'fields': ('title', 'subtitle', 'task_description', 'image', 'image_preview'),
        }),
        ('Кога се показва', {
            'description': (
                'По подразбиране анкетата е активна 7 дни от момента на създаване. '
                'Анкетите от „ИИ чернови“ получават датите сами (понеделник – неделя).'
            ),
            'fields': ('start_date', 'end_date'),
        }),
    )
    list_display = ('title', 'state_display', 'start_date', 'end_date', 'answers_count', 'correct_rate')
    list_filter = (PollStatusFilter, 'start_date', 'end_date')
    search_fields = ('title', 'subtitle', 'task_description')
    inlines = [PollOptionInline]

    def get_queryset(self, request):
        return super().get_queryset(request).annotate(
            answer_total=models.Count('pollanswer', distinct=True),
            answer_correct=models.Count(
                'pollanswer',
                filter=models.Q(pollanswer__selected_option__is_correct=True),
                distinct=True,
            ),
        )

    @admin.display(description='Състояние')
    def state_display(self, obj):
        now = timezone.now()
        if obj.start_date > now:
            return status_badge('Предстои', 'info')
        if obj.end_date < now:
            return status_badge('Приключила', 'muted')
        return status_badge('Активна', 'ok')

    @admin.display(description='Отговори', ordering='answer_total')
    def answers_count(self, obj):
        return obj.answer_total

    @admin.display(description='Верни')
    def correct_rate(self, obj):
        if not obj.answer_total:
            return '—'
        return f'{round(100 * obj.answer_correct / obj.answer_total)}%'

    fields = ('title', 'subtitle', 'task_description', 'image', 'image_preview', 'start_date', 'end_date')
    readonly_fields = ('image_preview',)

    def image_preview(self, obj):
        if obj.image:
            return format_html(
                '<img src="{}" style="max-width: 200px; max-height: 200px;" alt="" />',
                obj.image.url,
            )
        return "Няма изображение"
    image_preview.short_description = "Преглед на изображението"

    def formfield_for_dbfield(self, db_field, request, **kwargs):
        if db_field.name == "task_description":
            kwargs["widget"] = MarkdownWidget(attrs={"rows": 10})
        return super().formfield_for_dbfield(db_field, request, **kwargs)

    def save_formset(self, request, form, formset, change):
        # Populate deleted_objects/save_m2m without persisting partial changes.
        formset.save(commit=False)
        active_forms = [
            inline_form
            for inline_form in formset.forms
            if inline_form.cleaned_data
            and not inline_form.cleaned_data.get("DELETE")
            and (inline_form.instance.pk or inline_form.has_changed())
        ]
        letters = ("a", "b", "c", "d")

        if len(active_forms) > len(letters):
            raise ValidationError("Анкетата може да има най-много 4 опции.")

        with transaction.atomic():
            for deleted_object in formset.deleted_objects:
                deleted_object.delete()

            # Move persisted keys out of the a-d range first. This avoids a
            # transient unique(question, key) collision while gaps are closed.
            persisted_options = list(
                form.instance.options.order_by("key", "pk")
            )
            temporary_keys = ("W", "X", "Y", "Z")
            for index, option in enumerate(persisted_options):
                PollOption.objects.filter(pk=option.pk).update(
                    key=temporary_keys[index]
                )

            saved_options = []
            for index, inline_form in enumerate(active_forms):
                option = inline_form.save(commit=False)
                option.question = form.instance
                option.key = letters[index]
                option.save()
                saved_options.append(option)

            formset.save_m2m()

            # Preserve the previous behaviour: if several answers are marked,
            # the last visible one wins.
            correct_options = [
                option for option in saved_options if option.is_correct
            ]
            if len(correct_options) > 1:
                correct_option = correct_options[-1]
                form.instance.options.exclude(pk=correct_option.pk).update(
                    is_correct=False
                )

@admin.register(PollDraft)
class PollDraftAdmin(ModelAdmin):
    """AI quiz drafts: the admin edits one if needed and picks it for its week."""

    list_display = ('week_display', 'title_display', 'correct_answer_display', 'verification_display', 'status')
    list_filter = ('status', 'verification', 'week_start')
    search_fields = ('title', 'task_description')
    list_display_links = ('week_display', 'title_display')
    actions_submit_line = ('publish_this_draft',)
    fieldsets = (
        ('Състояние', {
            'fields': ('week_display', 'status', 'verification', 'verification_note', 'poll_link'),
        }),
        ('Въпрос', {
            'description': 'Можете да поправите текста, преди да изберете черновата.',
            'fields': ('title', 'task_description'),
        }),
        ('Отговори', {
            'fields': ('option_a', 'option_b', 'option_c', 'option_d', 'correct_key', 'explanation'),
        }),
        ('Технически данни', {
            'classes': ('collapse',),
            'fields': ('ai_model', 'created_at'),
        }),
    )
    editable_fields = ('title', 'task_description', 'option_a', 'option_b', 'option_c', 'option_d', 'correct_key')

    def has_add_permission(self, request):
        return False

    def get_readonly_fields(self, request, obj=None):
        always = ('week_display', 'status', 'verification', 'verification_note', 'poll_link', 'explanation', 'ai_model', 'created_at')
        if obj is None or obj.status == PollDraft.Status.PENDING:
            return always
        return always + self.editable_fields

    def get_actions_submit_line(self, request, object_id):
        draft = PollDraft.objects.filter(pk=object_id).only('status').first() if object_id else None
        if draft is None or draft.status != PollDraft.Status.PENDING:
            return []
        return super().get_actions_submit_line(request, object_id)

    def has_publish_draft_permission(self, request, object_id=None):
        # A method, not 'blog.add_pollquestion': Unfold's system check looks a
        # dotted permission up in the database, which breaks `manage.py check`
        # before the first migrate (CI, fresh servers).
        return request.user.has_perm('blog.add_pollquestion')

    @unfold_action(
        description='Запази и избери тази анкета',
        permissions=['publish_draft'],
        variant=ActionVariant.PRIMARY,
    )
    def publish_this_draft(self, request, obj):
        from .ai.polls import PollPublishError, publish_draft

        try:
            poll = publish_draft(obj)
        except (PollPublishError, ValidationError) as exc:
            message = exc.messages[0] if isinstance(exc, ValidationError) else str(exc)
            self.message_user(request, f'Анкетата не е пусната: {message}', messages.ERROR)
            return
        start = timezone.localtime(poll.start_date).strftime('%d.%m.%Y')
        self.message_user(
            request,
            f'Готово! „{poll.title}“ ще се показва от понеделник {start} до неделя. '
            'Другите чернови за тази седмица са отбелязани като неизбрани.',
            messages.SUCCESS,
        )

    @admin.display(description='Седмица', ordering='week_start')
    def week_display(self, obj):
        monday = obj.week_start
        sunday = monday + timedelta(days=6)
        return f"{monday:%d.%m} – {sunday:%d.%m.%Y}"

    @admin.display(description='Въпрос', ordering='title')
    def title_display(self, obj):
        if obj.status == PollDraft.Status.FAILED:
            return f'Неуспешен опит: {obj.verification_note or "ИИ не върна въпрос"}'
        return obj.title

    @admin.display(description='Верен отговор')
    def correct_answer_display(self, obj):
        if not obj.correct_key:
            return '—'
        return f"{obj.correct_key.upper()}) {getattr(obj, f'option_{obj.correct_key}')}"

    @admin.display(description='Втора проверка', ordering='verification')
    def verification_display(self, obj):
        if obj.status == PollDraft.Status.FAILED:
            return '—'
        return obj.get_verification_display()

    @admin.display(description='Анкета')
    def poll_link(self, obj):
        if not obj.poll_id:
            return 'Още не е избрана.'
        url = reverse('admin:blog_pollquestion_change', args=[obj.poll_id])
        return format_html('<a href="{}" class="text-primary-600 underline">Отвори анкетата</a>', url)


@admin.register(PollAnswer)
class PollAnswerAdmin(ModelAdmin):
    list_display = ('user', 'question', 'selected_option', 'created_at')
    list_filter = ('created_at', 'question')
    search_fields = ('user__username', 'question__title')
    readonly_fields = ('user', 'question', 'selected_option', 'created_at')

    def has_add_permission(self, request):
        return False

    def has_change_permission(self, request, obj=None):
        return False

@admin.register(BellSongSuggestion)
class BellSongSuggestionAdmin(QuickStatusMixin, PendingFirstMixin, AICheckAdminMixin, ModelAdmin):
    # Status can be changed straight from the list (quick buttons, or select + „Запис“); pending first.
    pending_date_field = 'submitted_at'
    list_display = (
        'title', 'quick_status_buttons', 'status', 'slot', 'votes', 'user', 'submitted_at', 'ai_check_display',
    )
    list_display_links = ('title',)
    list_editable = ('status',)
    list_filter = ('status', 'slot', AICheckListFilter)
    search_fields = ('title', 'link', 'user__username')
    readonly_fields = ('user', 'submitted_at', 'title', 'link', 'embedded_media_display', 'votes', 'slot', 'note',)
    
    # 1. Регистрираме двата екшъна
    actions = ['approve_selected', 'reject_selected', 'delete_by_date']

    
    @admin.action(
        description='Изтрий избраните записи по дата (преди...)',
        permissions=['delete'],
    )
    def delete_by_date(self, request, queryset):
        if not self.has_delete_permission(request):
            raise PermissionDenied

        if 'apply' in request.POST:
            form = DateSelectionForm(request.POST)
            if form.is_valid():
                date = form.cleaned_data['delete_before_date']
                selected_for_deletion = queryset.filter(
                    submitted_at__date__lt=date
                )
                selected_objects = list(selected_for_deletion)

                with transaction.atomic():
                    self.log_deletions(request, selected_for_deletion)
                    selected_for_deletion.delete()
                
                self.message_user(
                    request,
                    (
                        f'Успешно бяха изтрити {len(selected_objects)} от '
                        f'избраните записи преди дата {date}.'
                    ),
                    messages.SUCCESS
                )
                return redirect(request.get_full_path())
        else:
            form = DateSelectionForm()

        # Показваме междинна страница с формата
        # Използваме 'admin/forms/default.html' или персонализиран шаблон
        return TemplateResponse(
            request,
            "admin/delete_confirmation_by_date.html", # Трябва да създадеш този файл
            {
                'form': form,
                'title': "Избор на дата за изтриване",
                'opts': self.model._meta,
                'queryset': queryset,
                'action': 'delete_by_date',
                'selected_count': queryset.count(),
            }
        )

    # 2. Функция за масово одобряване
    @admin.action(
        description='Одобри избраните предложения',
        permissions=['change'],
    )
    def approve_selected(self, request, queryset):
        if not self.has_change_permission(request):
            raise PermissionDenied
        updated = 0
        with transaction.atomic():
            for suggestion in queryset.select_for_update():
                if suggestion.status != 'approved':
                    suggestion.status = 'approved'
                    suggestion.save(update_fields=('status',))
                    updated += 1
        self.message_user(request, f'Успешно одобрихте {updated} предложения за песни.')

    # 3. Функция за масово отхвърляне
    @admin.action(
        description='Отхвърли избраните предложения',
        permissions=['change'],
    )
    def reject_selected(self, request, queryset):
        if not self.has_change_permission(request):
            raise PermissionDenied
        updated = 0
        with transaction.atomic():
            for suggestion in queryset.select_for_update():
                if suggestion.status != 'rejected':
                    suggestion.status = 'rejected'
                    suggestion.save(update_fields=('status',))
                    updated += 1
        self.message_user(request, f'Успешно отхвърлихте {updated} предложения за песни.')

    fieldsets = (
        (None, {
            'fields': ('title', 'link', 'embedded_media_display', 'user', 'submitted_at')
        }),
        ('Настройки на предложението', {
            'fields': ('slot', 'note', 'status', 'votes')
        }),
    )

    def embedded_media_display(self, obj):
        if not obj.link:
            return "Няма линк"

        youtube_match = re.search(r'(?:https?://)?(?:www\.)?(?:m\.)?(?:youtube\.com|youtu\.be)/(?:watch\?v=|embed/|v/|)([a-zA-Z0-9_-]{11})(?:\S+)?', obj.link)
        spotify_match = re.search(r'(?:https?://)?(?:www\.)?(?:open\.spotify\.com)/(?:track|episode)/([a-zA-Z0-9]{22})(?:\S+)?', obj.link)

        if youtube_match:
            video_id = youtube_match.group(1)
            youtube_direct_url = f"https://www.youtube.com/watch?v={video_id}"
            return format_html(
                '<a href="{}" target="_blank" rel="noopener noreferrer">'
                'Гледай в YouTube: {}</a>',
                youtube_direct_url,
                obj.title,
            )
        elif spotify_match:
            track_id = spotify_match.group(1)
            return format_html(
                '<iframe src="https://open.spotify.com/embed/track/{}" '
                'width="300" height="152" frameborder="0" '
                'allowtransparency="true" allow="encrypted-media" '
                'loading="lazy" title="Spotify: {}"></iframe>',
                track_id,
                obj.title,
            )
        else:
            return format_html(
                '<a href="{}" target="_blank" rel="noopener noreferrer">{}</a> '
                '(Неподдържан формат)',
                obj.link,
                obj.link,
            )

    embedded_media_display.short_description = "Медия"

    def has_add_permission(self, request):
        return False

@admin.register(Notification)
class NotificationAdmin(ModelAdmin):
    list_display = (
        'text',
        'recipient_display',
        'enabled',
        'important',
        'expires_at',
        'created_at',
    )
    list_filter = ('enabled', 'important', 'audience', 'created_at', 'expires_at')
    search_fields = ('text', 'user__username')
    readonly_fields = ('created_at',)
    fields = (
        'text',
        'user',
        'audience',
        'action_url',
        'enabled',
        'important',
        'expires_at',
        'created_at',
    )

    def get_queryset(self, request):
        # This admin section is intentionally reserved for messages created by
        # an administrator. Automatic content, security, submission and game
        # events remain in the database but do not clutter "Official notices".
        return super().get_queryset(request).filter(category=GENERAL)

    def save_model(self, request, obj, form, change):
        obj.category = GENERAL
        super().save_model(request, obj, form, change)

    @admin.display(description='Получател', ordering='user__username')
    def recipient_display(self, obj):
        if obj.user:
            return obj.user
        if obj.audience == Notification.Audience.AUTHENTICATED:
            return 'Регистрирани потребители'
        return 'Всички посетители'

    def formfield_for_dbfield(self, db_field, request, **kwargs):
        if db_field.name == 'text':
            kwargs['widget'] = MarkdownWidget(attrs={'rows': 3})
        return super().formfield_for_dbfield(db_field, request, **kwargs)


@admin.register(GamificationNotification)
class GamificationNotificationAdmin(ModelAdmin):
    list_display = (
        'text_preview',
        'recipient_display',
        'event_display',
        'created_at',
    )
    list_filter = ('category', 'created_at')
    search_fields = ('text', 'user__username')
    readonly_fields = (
        'text',
        'user',
        'event_display',
        'action_url',
        'enabled',
        'created_at',
    )
    fields = (
        'text',
        'user',
        'event_display',
        'action_url',
        'enabled',
        'created_at',
    )
    actions = None

    CATEGORY_LABELS = {
        'gamification_points': 'Точки',
        'gamification_level': 'Ново ниво',
        'gamification_badge': 'Значка',
        'gamification_reward': 'Дигитална награда',
        'gamification_mission': 'Мисия',
    }

    def get_queryset(self, request):
        return super().get_queryset(request).filter(
            category__startswith='gamification_',
        ).select_related('user')

    def has_add_permission(self, request):
        return False

    def has_change_permission(self, request, obj=None):
        return False

    def has_delete_permission(self, request, obj=None):
        return False

    def has_view_permission(self, request, obj=None):
        return (
            request.user.has_perm('blog.view_notification')
            or super().has_view_permission(request, obj)
        )

    @admin.display(description='Съобщение')
    def text_preview(self, obj):
        return Truncator(obj.text).chars(90)

    @admin.display(description='Получател', ordering='user__username')
    def recipient_display(self, obj):
        return obj.user or 'Всички потребители'

    @admin.display(description='Събитие', ordering='category')
    def event_display(self, obj):
        return self.CATEGORY_LABELS.get(obj.category, obj.category)


@admin.register(NotificationPreference)
class NotificationPreferenceAdmin(ModelAdmin):
    list_display = (
        'user',
        'general_enabled',
        'points_enabled',
        'badges_enabled',
        'missions_enabled',
        'posts_enabled',
        'events_enabled',
        'polls_enabled',
        'memes_enabled',
        'changelog_enabled',
        'updated_at',
    )
    list_filter = (
        'general_enabled',
        'points_enabled',
        'levels_enabled',
        'posts_enabled',
        'events_enabled',
        'polls_enabled',
        'memes_enabled',
        'changelog_enabled',
        'badges_enabled',
        'missions_enabled',
        'rewards_enabled',
    )
    search_fields = ('user__username', 'user__email')
    readonly_fields = ('updated_at',)


@admin.register(NotificationReadState)
class NotificationReadStateAdmin(ModelAdmin):
    list_display = ('user', 'notification', 'read_at', 'archived_at')
    list_filter = ('read_at', 'archived_at')
    search_fields = ('user__username', 'notification__text')
    readonly_fields = ('user', 'notification', 'read_at', 'archived_at')

    def has_add_permission(self, request):
        return False

    def has_change_permission(self, request, obj=None):
        return False

    def has_delete_permission(self, request, obj=None):
        return False


@admin.register(PushSubscription)
class PushSubscriptionAdmin(ModelAdmin):
    list_display = ('owner_display', 'browser_display', 'active', 'general_enabled', 'posts_enabled', 'events_enabled', 'polls_enabled', 'memes_enabled', 'changelog_enabled', 'failure_count', 'last_success_at', 'updated_at')
    list_filter = ('active', 'general_enabled', 'posts_enabled', 'events_enabled', 'polls_enabled', 'memes_enabled', 'changelog_enabled', 'updated_at', 'last_success_at')
    search_fields = ('user__username', 'user__email', 'endpoint', 'user_agent')
    readonly_fields = (
        'user', 'endpoint', 'endpoint_hash', 'management_token_hash', 'p256dh', 'auth', 'user_agent', 'active',
        'general_enabled', 'posts_enabled', 'events_enabled', 'polls_enabled', 'memes_enabled', 'changelog_enabled',
        'failure_count', 'created_at', 'updated_at', 'last_success_at',
    )
    fields = readonly_fields

    @admin.display(description='Браузър')
    def browser_display(self, obj):
        return Truncator(obj.user_agent or 'Неизвестен браузър').chars(70)

    @admin.display(description='Собственик', ordering='user__username')
    def owner_display(self, obj):
        return obj.user or 'Анонимно устройство'

    def has_add_permission(self, request):
        return False

    def has_change_permission(self, request, obj=None):
        return False


@admin.register(PushDelivery)
class PushDeliveryAdmin(ModelAdmin):
    list_display = ('notification', 'subscription', 'status', 'attempts', 'last_attempt_at', 'sent_at', 'cancelled_at')
    list_filter = ('status', 'last_attempt_at', 'sent_at', 'cancelled_at')
    search_fields = ('notification__text', 'subscription__user__username', 'subscription__endpoint')
    readonly_fields = (
        'subscription', 'notification', 'status', 'attempts',
        'last_attempt_at', 'sent_at', 'cancelled_at', 'created_at',
    )
    fields = readonly_fields

    def has_add_permission(self, request):
        return False

    def has_change_permission(self, request, obj=None):
        return False

@admin.register(PageView)
class PageViewAdmin(ModelAdmin):
    list_display = ('path', 'post', 'user', 'created_at')
    list_filter = ('created_at',)
    search_fields = ('path', 'post__title', 'user__username')
    readonly_fields = ('path', 'post', 'user', 'created_at')
    date_hierarchy = 'created_at'

    def has_add_permission(self, request):
        return False

    def has_change_permission(self, request, obj=None):
        return False

    def has_delete_permission(self, request, obj=None):
        return False


@admin.register(ContactSubmission)
class ContactSubmissionAdmin(ModelAdmin):
    list_display = ('name', 'reason_display', 'message_preview', 'email', 'submitted_at')
    list_filter = ('reason', 'submitted_at')

    @admin.display(description='Причина', ordering='reason')
    def reason_display(self, obj):
        return status_badge(obj.get_reason_display(), 'info')

    @admin.display(description='Съобщение')
    def message_preview(self, obj):
        return Truncator(obj.message).chars(80)
    search_fields = ('name', 'email', 'message')
    readonly_fields = ('name', 'email', 'message', 'submitted_at', 'user')

    def has_add_permission(self, request):
        return False

    def has_change_permission(self, request, obj=None):
        return False

@admin.register(TermsOfService)
class TermsOfServiceAdmin(ModelAdmin):
    list_display = ('user', 'content_preview', 'date')
    list_filter = ('date',)
    search_fields = ('user__username', 'content')

    def formfield_for_dbfield(self, db_field, request, **kwargs):
        if db_field.name == "content":
            kwargs["widget"] = MarkdownWidget()
        return super().formfield_for_dbfield(db_field, request, **kwargs)

    def save_model(self, request, obj, form, change):
        if not hasattr(obj, 'user') or not obj.user:
            obj.user = request.user
        super().save_model(request, obj, form, change)

    def content_preview(self, obj):
        if obj.content:
            return format_html("{}", Truncator(obj.content).chars(150))
        return None
    content_preview.short_description = 'Преглед'

    def has_delete_permission(self, request, obj=None):
        return False

@admin.register(PrivacyPolicy)
class PrivacyPolicyAdmin(ModelAdmin):
    list_display = ('user', 'content_preview', 'date')
    list_filter = ('date',)
    search_fields = ('user__username', 'content')

    def formfield_for_dbfield(self, db_field, request, **kwargs):
        if db_field.name == "content":
            kwargs["widget"] = MarkdownWidget()
        return super().formfield_for_dbfield(db_field, request, **kwargs)

    def save_model(self, request, obj, form, change):
        if not hasattr(obj, 'user') or not obj.user:
            obj.user = request.user
        super().save_model(request, obj, form, change)

    def content_preview(self, obj):
        if obj.content:
            return format_html("{}", Truncator(obj.content).chars(150))
        return None
    content_preview.short_description = 'Преглед'

    def has_delete_permission(self, request, obj=None):
        return False

@admin.register(Event)
class EventAdmin(GroupedFieldsetsMixin, ModelAdmin):
    list_display = ('title', 'time_display', 'location', 'category', 'published')
    list_filter = (EventTimeFilter, 'published', 'category', 'start_datetime')
    search_fields = ('title', 'description', 'location', 'attendees_text')
    readonly_fields = ('created_at',)

    def get_ordering(self, request):
        # Upcoming events first (nearest at the top), then past ones (newest
        # first). Expressions, not annotations: see PendingFirstMixin.
        now = timezone.now()
        upcoming = models.Q(start_datetime__gte=now)
        past_last = models.Case(
            models.When(upcoming, then=models.Value(0)),
            default=models.Value(1),
            output_field=models.IntegerField(),
        )
        upcoming_start = models.Case(
            models.When(upcoming, then=models.F('start_datetime')),
            default=None,
            output_field=models.DateTimeField(),
        )
        return (past_last.asc(), upcoming_start.asc(nulls_last=True), models.F('start_datetime').desc())

    fieldset_groups = (
        ('Какво', {
            'fields': ('title', 'category', 'description'),
        }),
        ('Кога и къде', {
            'description': 'Крайният час е по избор.',
            'fields': ('start_datetime', 'end_datetime', 'location', 'attendees_text'),
        }),
        ('Показване', {
            'fields': ('published',),
        }),
        ('Информация', {
            'classes': ('collapse',),
            'fields': ('created_at',),
        }),
    )

    @admin.display(description='Кога', ordering='start_datetime')
    def time_display(self, obj):
        # Date and „след 2 дни“ in one column.
        now = timezone.now()
        end = obj.end_datetime or obj.start_datetime
        if obj.start_datetime > now:
            days = (timezone.localdate(obj.start_datetime) - timezone.localdate()).days
            label = 'Днес' if days == 0 else ('Утре' if days == 1 else f'След {days} дни')
            badge = status_badge(label, 'info')
        elif end >= now:
            badge = status_badge('Тече сега', 'ok')
        else:
            badge = status_badge('Мина', 'muted')
        when = date_format(timezone.localtime(obj.start_datetime), 'DATETIME_FORMAT')
        return format_html('<span class="ux-when"><span>{}</span>{}</span>', when, badge)

    def formfield_for_dbfield(self, db_field, request, **kwargs):
        if db_field.name == "description":
            kwargs["widget"] = MarkdownWidget(attrs={"rows": 10})
        return super().formfield_for_dbfield(db_field, request, **kwargs)

@admin.register(Changelog)
class ChangelogAdmin(ModelAdmin):
    list_display = ('__str__', 'is_active', 'created_at', 'updated_at')
    list_filter = ('is_active', 'updated_at')
    search_fields = ('content',)
    readonly_fields = ('created_at', 'updated_at')

    def formfield_for_dbfield(self, db_field, request, **kwargs):
        if db_field.name == "content":
            kwargs["widget"] = MarkdownWidget(attrs={"rows": 15})
        return super().formfield_for_dbfield(db_field, request, **kwargs)

@admin.register(PostImage)
class PostImageAdmin(ModelAdmin):
    list_display = (
        'image_preview',
        'title',
        'post',
        'position',
        'is_featured',
    )
    list_filter = ('is_featured', 'post')
    search_fields = ('title', 'alt_text', 'post__title')
    ordering = ('post', 'position', 'pk')
    readonly_fields = ('post', 'image_preview', 'file_hash')
    fields = (
        'post',
        'image_preview',
        'image',
        'title',
        'alt_text',
        'is_featured',
        'focus_x',
        'focus_y',
        'position',
        'file_hash',
    )

    @admin.display(description='Преглед')
    def image_preview(self, obj):
        if obj.image:
            return format_html(
                '<img src="{}" alt="{}" loading="lazy" decoding="async" '
                'style="width:150px;height:110px;object-fit:cover;'
                'object-position:{}% {}%;border-radius:8px;" />',
                (obj.thumbnail_image or obj.image).url,
                obj.alt_text or obj.title or '',
                obj.focus_x,
                obj.focus_y,
            )
        return "Няма изображение"

    def has_add_permission(self, request):
        return False  # Images are created from the parent post form.

    def get_queryset(self, request):
        queryset = super().get_queryset(request).select_related('post', 'post__author')
        if request.user.is_superuser or request.user.has_perm('blog.can_view_all_pnp_posts'):
            return queryset
        return queryset.filter(post__author=request.user)

    def get_list_filter(self, request):
        if request.user.is_superuser or request.user.has_perm('blog.can_view_all_pnp_posts'):
            return super().get_list_filter(request)
        return ('is_featured',)

@admin.register(PostDocument)
class PostDocumentAdmin(ModelAdmin):
    list_display = ('post', 'get_file_name')
    list_filter = ('post',)
    search_fields = ('file', 'post__title')
    readonly_fields = ('post', 'file')

    def get_file_name(self, obj):
        if obj.file:
            return obj.file.name.split('/')[-1]
        return "N/A"
    get_file_name.short_description = 'File Name'

    def has_add_permission(self, request):
        # Documents are added via the Post admin, not directly
        return False

    def get_queryset(self, request):
        queryset = super().get_queryset(request).select_related('post', 'post__author')
        if request.user.is_superuser or request.user.has_perm('blog.can_view_all_pnp_posts'):
            return queryset
        return queryset.filter(post__author=request.user)

    def get_list_filter(self, request):
        if request.user.is_superuser or request.user.has_perm('blog.can_view_all_pnp_posts'):
            return super().get_list_filter(request)
        return ()

@admin.register(MemeOfWeek)
class MemeOfWeekAdmin(QuickStatusMixin, PendingFirstMixin, AICheckAdminMixin, ModelAdmin):
    # Status can be changed straight from the list (quick buttons, or select + „Запис“); pending first.
    list_display = (
        'title', 'image_preview', 'quick_status_buttons', 'status', 'votes', 'week_start', 'user', 'ai_check_display',
    )
    list_display_links = ('title',)
    list_editable = ('status',)
    list_filter = ('status', 'week_start', 'created_at', AICheckListFilter)
    search_fields = ('title', 'user__username')
    readonly_fields = (
        'user', 'created_at', 'image', 'image_preview', 'votes', 'title', 'week_start',
    )
    exclude = ('voted_by',)

    def image_preview(self, obj):
        if obj.pk and obj.image:
            return format_html(
                '<img src="{}" style="max-width: 150px; max-height: 150px;" alt="" />',
                reverse('meme-image', kwargs={'pk': obj.pk}),
            )
        return "Няма изображение"
    image_preview.short_description = "Изображение"

    def has_add_permission(self, request):
        return False  # Това ще забрани добавянето на нов мемета през админ панела


@admin.register(AssistantRule)
class AssistantRuleAdmin(ModelAdmin):
    """Ready answers of the AI assistant. They are checked before the AI is asked."""

    list_display = ('title', 'is_active', 'review_display', 'priority', 'hit_count', 'last_hit_at', 'updated_at')
    list_filter = ('is_active', 'review_status', 'origin')
    search_fields = ('title', 'phrases', 'answer')
    readonly_fields = (
        'hit_count', 'last_hit_at', 'origin', 'review_status', 'verified', 'ai_note',
        'auto_publish_at', 'source_questions_display',
    )
    actions = ('approve_rules', 'reject_rules')
    fieldsets = (
        (None, {
            'description': (
                'Асистентът първо проверява тези правила. Ако във въпроса има всички думи '
                'от някоя фраза, отговаря с текста отдолу — без ИИ и без да харчи лимит.'
            ),
            'fields': ('title', 'phrases', 'answer', 'link_title', 'link_url', 'priority', 'is_active'),
        }),
        ('ИИ чернова', {
            'description': (
                'Черновите от ИИ са написани по съдържанието на сайта. Запазването от човек '
                'ги одобрява — тогава етикетът на отговора става „Отговор от сайта“.'
            ),
            'fields': ('origin', 'review_status', 'verified', 'ai_note', 'auto_publish_at', 'source_questions_display'),
        }),
        ('Статистика', {'fields': ('hit_count', 'last_hit_at')}),
    )

    def get_fieldsets(self, request, obj=None):
        fieldsets = super().get_fieldsets(request, obj)
        if obj is None or obj.origin != AssistantRule.Origin.AI:
            return tuple(fieldset for fieldset in fieldsets if fieldset[0] != 'ИИ чернова')
        return fieldsets

    def save_model(self, request, obj, form, change):
        # A person saved an AI draft: that is the approval.
        if change and obj.origin == AssistantRule.Origin.AI and obj.review_status != AssistantRule.Review.APPROVED:
            obj.review_status = AssistantRule.Review.APPROVED
            obj.auto_publish_at = None
            super().save_model(request, obj, form, change)
            obj.source_questions.update(status=AssistantUnansweredQuestion.STATUS_RESOLVED)
            return
        super().save_model(request, obj, form, change)

    @admin.display(description='Преглед', ordering='review_status')
    def review_display(self, obj):
        if obj.origin != AssistantRule.Origin.AI:
            return '—'
        if obj.review_status == AssistantRule.Review.PENDING:
            if obj.is_active:
                return 'ИИ, пуснато само — чака одобрение'
            if obj.verified and obj.auto_publish_at:
                return f'ИИ чернова — сама на {timezone.localtime(obj.auto_publish_at):%d.%m}'
            return 'ИИ чернова — непотвърдена, няма да се пусне сама'
        return obj.get_review_status_display()

    @admin.display(description='Въпроси, от които е черновата')
    def source_questions_display(self, obj):
        questions = list(obj.source_questions.values_list('question', 'times_asked')[:10])
        if not questions:
            return '—'
        return format_html_join(mark_safe('<br>'), '„{}“ ({} пъти)', questions)

    @admin.action(description='Одобри избраните ИИ чернови', permissions=['change'])
    def approve_rules(self, request, queryset):
        from .ai.rule_drafts import approve_rule

        rules = list(queryset.filter(origin=AssistantRule.Origin.AI).exclude(review_status=AssistantRule.Review.APPROVED))
        for rule in rules:
            approve_rule(rule)
        self.message_user(request, f'Одобрени и включени: {len(rules)}.', messages.SUCCESS)

    @admin.action(description='Отхвърли избраните ИИ чернови', permissions=['change'])
    def reject_rules(self, request, queryset):
        from .ai.rule_drafts import reject_rule

        rules = list(queryset.filter(origin=AssistantRule.Origin.AI).exclude(review_status=AssistantRule.Review.REJECTED))
        for rule in rules:
            reject_rule(rule)
        self.message_user(request, f'Отхвърлени и изключени: {len(rules)}.', messages.SUCCESS)


@admin.register(AssistantUnansweredQuestion)
class AssistantUnansweredQuestionAdmin(ModelAdmin):
    """Questions the assistant could not answer — without any user data."""

    list_display = ('question', 'times_asked', 'last_asked_at', 'status', 'create_rule_link')
    list_filter = ('status',)
    search_fields = ('question',)
    readonly_fields = ('question', 'times_asked', 'first_asked_at', 'last_asked_at', 'status', 'draft_rule', 'draft_checked_at')
    actions = ('mark_resolved',)

    def has_add_permission(self, request):
        return False

    @admin.display(description='Правило')
    def create_rule_link(self, obj):
        from urllib.parse import urlencode

        if obj.draft_rule_id:
            return format_html(
                '<a href="{}">ИИ чернова: {}</a>',
                reverse('admin:blog_assistantrule_change', args=[obj.draft_rule_id]),
                obj.draft_rule.get_review_status_display().lower(),
            )
        query = urlencode({'title': obj.question[:150], 'phrases': obj.question[:200]})
        return format_html('<a href="{}?{}">Създай правило</a>', reverse('admin:blog_assistantrule_add'), query)

    def get_queryset(self, request):
        return super().get_queryset(request).select_related('draft_rule')

    @admin.action(description='Маркирай като решени', permissions=['change'])
    def mark_resolved(self, request, queryset):
        updated = queryset.update(status=AssistantUnansweredQuestion.STATUS_RESOLVED)
        self.message_user(request, f'Маркирани като решени: {updated}.', messages.SUCCESS)


class SchoolCalendarPasteForm(forms.ModelForm):
    """„Add“ = paste the text of the MON page; the AI reads the dates as usual."""

    pasted_text = forms.CharField(
        label='Текст от страницата на МОН',
        widget=forms.Textarea(attrs={'rows': 14}),
        help_text=(
            'Отворете mon.bg/dyasno-menyu/vakantsii, маркирайте текста от „Ваканции и неучебни дни '
            'за учебната …“ до края на списъка, копирайте го и го поставете тук.'
        ),
    )

    class Meta:
        model = SchoolCalendarImport
        fields = ()

    def clean_pasted_text(self):
        from .ai.client import AIError
        from .ai.config import get_site_settings
        from .school_calendar import CalendarParseError, block_from_text, block_hash, read_calendar_text

        block = block_from_text(self.cleaned_data['pasted_text'])
        if not re.search(r'\d{2}\.\d{2}\.\d{4}', block):
            raise ValidationError('В текста няма дати. Копирайте списъка с ваканциите от страницата на МОН.')
        if SchoolCalendarImport.objects.filter(source_hash=block_hash(block)).exists():
            raise ValidationError('Този текст вече е внесен.')
        try:
            self.calendar_items, self.calendar_model = read_calendar_text(block, get_site_settings())
        except CalendarParseError as exc:
            raise ValidationError(f'ИИ не успя да прочете датите: {exc} Опитайте пак.')
        except AIError as exc:
            raise ValidationError(f'ИИ не е достъпен в момента: {exc}')
        self.calendar_block = block
        return block


class SchoolCalendarEventInline(TabularInline):
    model = Event
    fk_name = 'calendar_import'
    extra = 0
    can_delete = False
    show_change_link = True
    fields = ('title', 'start_datetime', 'end_datetime', 'attendees_text', 'published')
    readonly_fields = fields
    verbose_name = 'Дата'
    verbose_name_plural = 'Ваканции и неучебни дни (поправете ги от „Събития“)'

    def has_add_permission(self, request, obj=None):
        return False


@admin.register(CalendarObservance)
class CalendarObservanceAdmin(ModelAdmin):
    """Days the calendar marks every year. Saving refreshes their upcoming events."""

    list_display = ('title', 'next_date', 'duration_days', 'category', 'is_active')
    list_filter = ('is_active', 'category', 'rule')
    search_fields = ('title', 'description')
    fieldsets = (
        (None, {
            'description': (
                'Тези дни се добавят сами в „Събития“ за тази и следващата година. Не са почивни '
                'и не пращат известия. След промяна предстоящите събития се обновяват.'
            ),
            'fields': ('title', 'description', 'category', 'is_active'),
        }),
        ('Кога е', {
            'fields': ('rule', 'month', 'day', 'weekday', 'nth', 'day_of_year', 'duration_days', 'move_off_weekend'),
        }),
    )

    @admin.display(description='Следваща дата')
    def next_date(self, obj):
        today = timezone.localdate()
        for year in (today.year, today.year + 1):
            start = obj.date_in(year)
            if start and start + timedelta(days=max(1, obj.duration_days) - 1) >= today:
                return start.strftime('%d.%m.%Y')
        return '—'

    def save_model(self, request, obj, form, change):
        from .school_calendar import refresh_observance

        super().save_model(request, obj, form, change)
        refresh_observance(obj)

    def _drop_upcoming(self, observances):
        today = timezone.localdate()
        for observance in observances:
            Event.objects.filter(
                auto_key__startswith=f'observance:{observance.pk}:',
                end_datetime__gte=timezone.make_aware(datetime.combine(today, time.min)),
            ).delete()

    def delete_model(self, request, obj):
        self._drop_upcoming([obj])
        super().delete_model(request, obj)

    def delete_queryset(self, request, queryset):
        self._drop_upcoming(list(queryset))
        super().delete_queryset(request, queryset)


@admin.register(SchoolCalendarImport)
class SchoolCalendarImportAdmin(ModelAdmin):
    """Vacations read from the MON page: approve, or they go live on their own."""

    list_display = ('school_year', 'order_reference', 'status', 'event_count', 'auto_publish_at', 'created_at')
    list_filter = ('status', 'school_year')
    inlines = (SchoolCalendarEventInline,)
    actions = ('publish_selected', 'reject_selected')
    actions_submit_line = ('publish_this_import', 'reject_this_import')
    readonly_fields = (
        'school_year', 'order_reference', 'source_link', 'status', 'verification_note',
        'auto_publish_at', 'published_at', 'ai_model', 'created_at', 'source_text',
    )
    fieldsets = (
        ('Състояние', {
            'description': (
                'Датите са извлечени от ИИ от страницата на МОН. Сайтът е проверил, че '
                'всяка дата е в текста на МОН. Сравнете ги с текста отдолу и одобрете.'
            ),
            'fields': ('school_year', 'order_reference', 'status', 'verification_note', 'auto_publish_at', 'published_at'),
        }),
        ('Текст от МОН', {
            'classes': ('collapse',),
            'fields': ('source_link', 'source_text', 'ai_model', 'created_at'),
        }),
    )

    def get_form(self, request, obj=None, **kwargs):
        if obj is None:
            kwargs['form'] = SchoolCalendarPasteForm
        return super().get_form(request, obj, **kwargs)

    def get_fieldsets(self, request, obj=None):
        if obj is None:
            return ((None, {
                'description': (
                    'Ако сайтът не може да прочете страницата на МОН сам, поставете текста тук. '
                    'ИИ ще извади датите, а сайтът ще провери всяка от тях спрямо текста.'
                ),
                'fields': ('pasted_text',),
            }),)
        return super().get_fieldsets(request, obj)

    def get_readonly_fields(self, request, obj=None):
        return () if obj is None else super().get_readonly_fields(request, obj)

    def get_inlines(self, request, obj):
        return () if obj is None else super().get_inlines(request, obj)

    def save_model(self, request, obj, form, change):
        if change:
            return super().save_model(request, obj, form, change)
        from .ai.config import get_site_settings
        from .school_calendar import import_calendar

        site_settings = get_site_settings()
        import_calendar(
            form.calendar_block,
            url=site_settings.school_calendar_source_url,
            items=form.calendar_items,
            model=form.calendar_model,
            site_settings=site_settings,
            calendar_import=obj,
        )

    def get_actions_submit_line(self, request, object_id):
        calendar_import = SchoolCalendarImport.objects.filter(pk=object_id).only('status').first() if object_id else None
        if calendar_import is None or calendar_import.status not in (
            SchoolCalendarImport.Status.PENDING, SchoolCalendarImport.Status.NEEDS_REVIEW,
        ):
            return []
        return super().get_actions_submit_line(request, object_id)

    def has_publish_calendar_permission(self, request, object_id=None):
        # A method, not a dotted permission: see PollDraftAdmin.has_publish_draft_permission.
        return request.user.has_perm('blog.change_event')

    @admin.display(description='Дати')
    def event_count(self, obj):
        return obj.events.count()

    @admin.display(description='Източник')
    def source_link(self, obj):
        return format_html('<a href="{0}" target="_blank" rel="noopener">{0}</a>', obj.source_url)

    def _publish(self, request, imports):
        from .school_calendar import publish_import

        done = 0
        for calendar_import in imports:
            if calendar_import.status in (SchoolCalendarImport.Status.PENDING, SchoolCalendarImport.Status.NEEDS_REVIEW):
                publish_import(calendar_import)
                done += 1
        self.message_user(request, f'Публикувани графици: {done}. Датите вече се виждат в „Събития“.', messages.SUCCESS)

    def _reject(self, request, imports):
        from .school_calendar import reject_import

        done = 0
        for calendar_import in imports:
            if calendar_import.status in (SchoolCalendarImport.Status.PENDING, SchoolCalendarImport.Status.NEEDS_REVIEW):
                reject_import(calendar_import)
                done += 1
        self.message_user(request, f'Отхвърлени графици: {done}. Датите им са изтрити.', messages.SUCCESS)

    @admin.action(description='Одобри и публикувай', permissions=['publish_calendar'])
    def publish_selected(self, request, queryset):
        self._publish(request, queryset)

    @admin.action(description='Отхвърли', permissions=['publish_calendar'])
    def reject_selected(self, request, queryset):
        self._reject(request, queryset)

    @unfold_action(description='Одобри и публикувай', permissions=['publish_calendar'], variant=ActionVariant.PRIMARY)
    def publish_this_import(self, request, obj):
        self._publish(request, [obj])

    @unfold_action(description='Отхвърли', permissions=['publish_calendar'])
    def reject_this_import(self, request, obj):
        self._reject(request, [obj])


@admin.register(MemeWeekResult)
class MemeWeekResultAdmin(ModelAdmin):
    """Closed meme weeks. Read-only: results are produced by the scheduler."""

    list_display = ('week_start', 'winner', 'winner_votes', 'meme_count', 'announced_at', 'points_awarded_at')
    list_filter = ('week_start',)
    search_fields = ('winner__title', 'winner__user__username')
    readonly_fields = ('week_start', 'winner', 'winner_votes', 'meme_count', 'finalized_at', 'announced_at', 'points_awarded_at')

    def has_add_permission(self, request):
        return False

    def has_change_permission(self, request, obj=None):
        return False


@admin.register(GamificationLevel)
class GamificationLevelAdmin(ModelAdmin):
    list_display = ('number', 'title', 'minimum_points', 'icon')
    ordering = ('minimum_points',)
    search_fields = ('title',)

    def has_delete_permission(self, request, obj=None):
        return False


@admin.register(Badge)
class BadgeAdmin(ModelAdmin):
    form = BadgeAdminForm
    list_display = (
        'title', 'rarity', 'active', 'hidden', 'repeatable', 'points_reward',
    )
    list_filter = ('active', 'hidden', 'repeatable', 'rarity')
    search_fields = ('title', 'slug', 'description')
    filter_horizontal = ('digital_rewards',)
    fieldsets = (
        ('Основна информация', {'fields': ('slug', 'title', 'description', 'icon', 'rarity')}),
        ('Автоматично отключване', {'fields': ('condition_type', 'condition_action', 'condition_target')}),
        ('Награди', {'fields': ('points_reward', 'digital_rewards')}),
        ('Достъпност и период', {'fields': ('active', 'hidden', 'repeatable', 'starts_at', 'ends_at')}),
    )

    def save_model(self, request, obj, form, change):
        super().save_model(request, obj, form, change)
        awarded = evaluate_badge_for_all_users(obj)
        if awarded:
            self.message_user(
                request,
                f'Значката беше дадена автоматично на {awarded} потребители.',
                messages.SUCCESS,
            )

    def has_delete_permission(self, request, obj=None):
        return False


@admin.register(UserBadge)
class UserBadgeAdmin(ModelAdmin):
    list_display = ('user', 'badge', 'awarded_at', 'awarded_by', 'reason')
    list_filter = ('badge', 'awarded_at')
    search_fields = ('user__username', 'badge__title', 'reason')
    readonly_fields = (
        'user', 'badge', 'award_key', 'awarded_at', 'awarded_by', 'reason',
    )

    def has_add_permission(self, request):
        return False

    def has_change_permission(self, request, obj=None):
        return False

    def has_delete_permission(self, request, obj=None):
        return False


@admin.register(PointTransaction)
class PointTransactionAdmin(ModelAdmin):
    list_display = (
        'user', 'points', 'balance_after', 'action', 'source', 'created_at',
    )
    list_filter = ('source', 'action', 'created_at')
    search_fields = ('user__username', 'description', 'idempotency_key')
    readonly_fields = (
        'user', 'action', 'points', 'balance_after', 'description', 'source',
        'reference_type', 'reference_id', 'idempotency_key', 'created_by',
        'reversal_of', 'metadata', 'created_at',
    )

    def has_add_permission(self, request):
        return False

    def has_change_permission(self, request, obj=None):
        return False

    def has_delete_permission(self, request, obj=None):
        return False


@admin.register(GamificationPointRule)
class GamificationPointRuleAdmin(ModelAdmin):
    list_display = ('action', 'points', 'daily_limit', 'active')
    list_editable = ('points', 'daily_limit', 'active')
    list_filter = ('active',)
    ordering = ('action',)

    def has_delete_permission(self, request, obj=None):
        return False


@admin.register(Mission)
class MissionAdmin(ModelAdmin):
    form = MissionAdminForm
    list_display = (
        'title', 'start_date', 'end_date', 'reward_points', 'active',
    )
    list_filter = ('active', 'start_date', 'end_date')
    search_fields = ('title', 'slug', 'description')

    def has_delete_permission(self, request, obj=None):
        return False


@admin.register(UserMissionProgress)
class UserMissionProgressAdmin(ModelAdmin):
    list_display = (
        'user', 'mission', 'completed_at', 'rewarded_at', 'updated_at',
    )
    list_filter = ('mission', 'completed_at', 'rewarded_at')
    search_fields = ('user__username', 'mission__title')
    readonly_fields = (
        'user', 'mission', 'progress', 'completed_at', 'rewarded_at',
        'updated_at',
    )

    def has_add_permission(self, request):
        return False

    def has_change_permission(self, request, obj=None):
        return False

    def has_delete_permission(self, request, obj=None):
        return False


@admin.register(MissionActivity)
class MissionActivityAdmin(ModelAdmin):
    list_display = ('user', 'mission', 'action', 'reference_id', 'created_at')
    list_filter = ('mission', 'action', 'created_at')
    search_fields = ('user__username', 'reference_id')
    readonly_fields = ('user', 'mission', 'action', 'reference_id', 'created_at')

    def has_add_permission(self, request):
        return False

    def has_change_permission(self, request, obj=None):
        return False

    def has_delete_permission(self, request, obj=None):
        return False


@admin.register(DigitalReward)
class DigitalRewardAdmin(ModelAdmin):
    form = DigitalRewardAdminForm
    list_display = ('title', 'kind', 'key', 'active')
    list_filter = ('kind', 'active')
    search_fields = ('title', 'key')
    fieldsets = (
        ('Основна информация', {'fields': ('key', 'title', 'kind', 'active')}),
        ('Визуален дизайн', {'fields': ('visual_color', 'secondary_color', 'effect_style', 'display_text', 'display_icon')}),
    )

    def has_delete_permission(self, request, obj=None):
        return False


@admin.register(UserDigitalReward)
class UserDigitalRewardAdmin(ModelAdmin):
    form = UserDigitalRewardAdminForm
    list_display = ('user', 'reward', 'unlocked_at', 'source_badge', 'selected')
    list_filter = ('reward__kind', 'selected', 'unlocked_at')
    search_fields = ('user__username', 'reward__title')
    readonly_fields = ('unlocked_at',)
    autocomplete_fields = ('user', 'reward', 'source_badge')

    def get_readonly_fields(self, request, obj=None):
        fields = list(super().get_readonly_fields(request, obj))
        if obj is not None:
            fields.extend(('user', 'reward', 'source_badge'))
        return tuple(fields)

    def save_model(self, request, obj, form, change):
        if obj.selected and obj.reward.kind != DigitalReward.Kind.USER_TITLE:
            UserDigitalReward.objects.filter(
                user=obj.user,
                reward__kind=obj.reward.kind,
            ).exclude(pk=obj.pk).update(selected=False)
        super().save_model(request, obj, form, change)

    def has_delete_permission(self, request, obj=None):
        return False

@admin.register(Cookie.ConsentRecord)
class ConsentRecordAdmin(ModelAdmin):
    list_display = ('user_display', 'ip_address', 'network_operator', 'network_asn_display', 'consent_status', 'timestamp', 'policy_version')
    list_filter = ('consent_status', 'policy_version')
    search_fields = ('ip_address', 'network_operator', 'user__username')
    readonly_fields = ('user', 'ip_address', 'network_operator', 'network_asn', 'consent_status', 'timestamp', 'policy_version')

    def has_add_permission(self, request):
        return False # Records are created via API, not admin

    def has_change_permission(self, request, obj=None):
        return False # Records should not be changeable

    def has_delete_permission(self, request, obj=None):
        return False

    def user_display(self, obj):
        return obj.user.username if obj.user else "Анонимен"
    user_display.short_description = "Потребител"

    def network_asn_display(self, obj):
        return f"AS{obj.network_asn}" if obj.network_asn else "—"
    network_asn_display.short_description = "ASN"

@admin.register(SiteSettings)
class SiteSettingsAdmin(AIModelChoiceMixin, ModelAdmin):
    change_form_template = 'admin/site_settings_change_form.html'
    list_display = ('__str__', 'maintenance_mode', 'enable_bell_suggestions', 'enable_weekly_poll', 'enable_meme_of_the_week', 'enable_user_registration', 'auto_verify_on_email_failure', 'enable_program_page', 'enable_ai')
    readonly_fields = ('ai_connection_status', 'ai_knowledge_status', 'school_calendar_status')
    fieldsets = (
        (None, {
            'fields': (
                'maintenance_mode',
                'enable_bell_suggestions',
                'enable_weekly_poll',
                'enable_meme_of_the_week',
                'enable_user_registration',
                'auto_verify_on_email_failure',
                'enable_program_page',
            ),
        }),
        ('Изкуствен интелект (ИИ)', {
            'description': (
                'Общото копче спира всички ИИ функции наведнъж. Отделните '
                'копчета действат само когато общото е включено. Доставчиците, ключовете и '
                'моделите в менютата се добавят в „ИИ доставчици и модели“.'
            ),
            'fields': (
                'enable_ai',
                'enable_ai_summaries',
                'enable_ai_moderation',
                'ai_public_model',
                'ai_student_model',
                'ai_connection_status',
            ),
        }),
        ('ИИ асистент', {
            'fields': (
                'enable_ai_assistant',
                'ai_assistant_use_ai',
                'ai_assistant_mode',
                'ai_assistant_model',
                'ai_assistant_instructions',
                'ai_assistant_daily_limit',
                'enable_ai_rule_drafts',
                'ai_rule_drafts_per_day',
                'ai_knowledge_status',
            ),
        }),
        ('Видеа в публикациите', {
            'fields': (
                'video_max_mb',
                'video_max_minutes',
                'video_max_per_post',
                'video_max_height',
            ),
        }),
        ('ИИ чернови за седмичната анкета', {
            'description': (
                'Всеки четвъртък ИИ подготвя 3 викторини за следващата седмица '
                'и проверява верния отговор с втора заявка. Изберете една от '
                'менюто „ИИ чернови за анкети“.'
            ),
            'fields': (
                'enable_ai_poll_drafts',
                'ai_poll_topic',
                'ai_poll_auto_publish',
            ),
        }),
        ('Календар: празници и ваканции', {
            'description': (
                'Официалните празници се изчисляват от сайта. Ваканциите се взимат от '
                'страницата на МОН веднъж дневно; ИИ извлича датите, а сайтът проверява, '
                'че всяка е в текста на МОН. Прегледайте ги в „Ваканции от МОН“.'
            ),
            'fields': (
                'enable_school_holidays',
                'enable_school_observances',
                'enable_ai_school_calendar',
                'school_calendar_source_url',
                'school_first_grade',
                'school_last_grade',
                'school_calendar_status',
            ),
        }),
        ('ИИ чернови: автоматично публикуване', {
            'description': (
                'Важи за ваканциите от МОН и за черновите на правила за асистента. '
                'Пуска се само чернова, минала проверката.'
            ),
            'fields': (
                'ai_drafts_auto_publish',
                'ai_drafts_auto_publish_days',
            ),
        }),
        ('Екипен чат: автоматични съобщения', {
            'description': (
                'Сайтът пише в екипния чат като „Сайтът (автоматично)“. '
                'Към съобщението е прикачен записът, но всеки го вижда само ако има достъп до него.'
            ),
            'fields': (
                'team_chat_notify_polls',
                'team_chat_notify_pending_digest',
                'team_chat_notify_ai_flags',
                'team_chat_notify_contact',
                'team_chat_notify_ai_drafts',
            ),
        }),
    )

    @admin.display(description='Последна проверка на МОН')
    def school_calendar_status(self, obj):
        latest = SchoolCalendarImport.objects.order_by('-created_at').first()
        checked = (
            timezone.localtime(obj.school_calendar_checked_at).strftime('%d.%m.%Y %H:%M')
            if obj.school_calendar_checked_at else 'още не е проверявано'
        )
        if latest is None:
            return f'{checked}. Още няма намерен график.'
        return f'{checked}. Последен график: {latest.school_year} — {latest.get_status_display()}.'

    @admin.display(description='Знания на асистента')
    def ai_knowledge_status(self, obj):
        from django.db.models import Count, Max, Q
        from .ai.client import EMBEDDING_MODEL

        stats = KnowledgeChunk.objects.aggregate(
            total=Count('pk'),
            embedded=Count('pk', filter=Q(embedding_model=EMBEDDING_MODEL)),
            pages=Count('pk', filter=Q(source_type='page')),
            updated=Max('updated_at'),
        )
        if not stats['total']:
            return 'Още няма индекс. Създава се автоматично от `run_ai_tasks` (на всеки 5 минути).'
        updated = timezone.localtime(stats['updated']).strftime('%d.%m.%Y %H:%M') if stats['updated'] else '—'
        pages_note = '' if stats['pages'] else ' ⚠️ Няма текстове от фронтенда (site-knowledge.json) — проверете AI_SITE_KNOWLEDGE_PATH/URL.'
        return (
            f"{stats['total']} части ({stats['embedded']} със семантично търсене, "
            f"{stats['pages']} от страниците на фронтенда). Последна промяна: {updated}.{pages_note}"
        )

    def get_urls(self):
        opts = self.model._meta
        custom_urls = [
            path(
                'cleanup/',
                self.admin_site.admin_view(self.cleanup_view),
                name=f'{opts.app_label}_{opts.model_name}_cleanup',
            ),
            path(
                '<path:object_id>/delete-memes/',
                self.admin_site.admin_view(self.delete_memes_view),
                name=f'{opts.app_label}_{opts.model_name}_delete_memes',
            ),
            path(
                '<path:object_id>/delete-suggestions/',
                self.admin_site.admin_view(self.delete_suggestions_view),
                name=f'{opts.app_label}_{opts.model_name}_delete_suggestions',
            ),
            path(
                '<path:object_id>/delete-polls/',
                self.admin_site.admin_view(self.delete_polls_view),
                name=f'{opts.app_label}_{opts.model_name}_delete_polls',
            ),
        ]
        return custom_urls + super().get_urls()

    def _has_related_delete_permission(self, request, model):
        model_admin = self.admin_site._registry.get(model)
        if model_admin is not None:
            return model_admin.has_delete_permission(request)
        opts = model._meta
        return request.user.has_perm(f'{opts.app_label}.delete_{opts.model_name}')

    def _get_change_object(self, request, object_id):
        obj = self.get_object(request, object_id)
        if obj is None:
            raise Http404
        if not self.has_change_permission(request, obj):
            raise PermissionDenied
        return obj

    def _delete_selected_view(
        self,
        request,
        object_id,
        *,
        form_class,
        prefix,
        model,
        object_label,
    ):
        if request.method != 'POST':
            return HttpResponseNotAllowed(['POST'])

        obj = self._get_change_object(request, object_id)
        if not self._has_related_delete_permission(request, model):
            raise PermissionDenied

        form = form_class(request.POST, prefix=prefix)
        if not form.is_valid():
            self.message_user(
                request,
                'Избраните записи не са валидни. Нищо не беше изтрито.',
                messages.ERROR,
            )
            return redirect(reverse('admin:blog_sitesettings_cleanup'))

        selected_objects = list(form.get_selected_queryset())
        if not selected_objects:
            self.message_user(
                request,
                'Не сте избрали записи за изтриване.',
                messages.WARNING,
            )
            return redirect(reverse('admin:blog_sitesettings_cleanup'))

        selected_ids = [
            selected_object.pk for selected_object in selected_objects
        ]
        with transaction.atomic():
            selected_queryset = model.objects.filter(pk__in=selected_ids)
            related_admin = self.admin_site._registry.get(model)
            if related_admin is not None:
                related_admin.log_deletions(request, selected_queryset)
            selected_queryset.delete()
        self.message_user(
            request,
            f'Изтрити са {len(selected_objects)} {object_label}.',
            messages.SUCCESS,
        )
        return redirect(reverse('admin:blog_sitesettings_cleanup'))

    def delete_memes_view(self, request, object_id):
        return self._delete_selected_view(
            request,
            object_id,
            form_class=MemeSelectionForm,
            prefix='memes',
            model=MemeOfWeek,
            object_label='мем(а)',
        )

    def delete_suggestions_view(self, request, object_id):
        return self._delete_selected_view(
            request,
            object_id,
            form_class=SongSuggestionSelectionForm,
            prefix='suggestions',
            model=BellSongSuggestion,
            object_label='предложени(я) за песни',
        )

    def delete_polls_view(self, request, object_id):
        return self._delete_selected_view(
            request,
            object_id,
            form_class=PollQuestionSelectionForm,
            prefix='polls',
            model=PollQuestion,
            object_label='анкет(и)',
        )

    def _cleanup_permissions(self, request):
        return {
            'can_delete_memes': self._has_related_delete_permission(request, MemeOfWeek),
            'can_delete_suggestions': self._has_related_delete_permission(request, BellSongSuggestion),
            'can_delete_polls': self._has_related_delete_permission(request, PollQuestion),
        }

    def _can_cleanup(self, request):
        return self.has_change_permission(request) and any(self._cleanup_permissions(request).values())

    def cleanup_view(self, request):
        """„Почистване на записи“: delete old memes, song suggestions and polls.

        Moved here from the settings page, so irreversible actions are not
        next to everyday switches. Same rules as before: change permission for
        the settings plus delete permission for each kind of record.
        """
        if not self._can_cleanup(request):
            raise PermissionDenied
        # The deletion URLs carry the settings record's id (kept from before).
        settings_obj = self.model.objects.order_by('pk').first() or self.model.objects.create()
        permissions = self._cleanup_permissions(request)
        context = {
            **self.admin_site.each_context(request),
            **permissions,
            'title': 'Почистване на записи',
            'opts': self.model._meta,
            'original': settings_obj,
            'meme_selection_form': MemeSelectionForm(prefix='memes') if permissions['can_delete_memes'] else None,
            'suggestion_selection_form': (
                SongSuggestionSelectionForm(prefix='suggestions') if permissions['can_delete_suggestions'] else None
            ),
            'poll_selection_form': PollQuestionSelectionForm(prefix='polls') if permissions['can_delete_polls'] else None,
        }
        request.current_app = self.admin_site.name
        return TemplateResponse(request, 'admin/site_cleanup.html', context)

    def render_change_form(
        self,
        request,
        context,
        add=False,
        change=False,
        form_url='',
        obj=None,
    ):
        # The irreversible deletion lists live on their own page („Почистване“);
        # the settings page only links to it for people who may use it.
        context['can_cleanup'] = self._can_cleanup(request)
        return super().render_change_form(
            request,
            context,
            add=add,
            change=change,
            form_url=form_url,
            obj=obj,
        )

    def __str__(self):
        return "Настройки на сайта"

    def changelist_view(self, request, extra_context=None):
        if not self.has_view_or_change_permission(request):
            raise PermissionDenied

        obj = SiteSettings.objects.order_by('pk').first()
        if obj is None:
            if not super().has_add_permission(request):
                raise PermissionDenied
            obj = SiteSettings.objects.create()
        return redirect(
            reverse('admin:blog_sitesettings_change', args=(obj.pk,))
        )

    def has_add_permission(self, request):
        return (
            not SiteSettings.objects.exists()
            and super().has_add_permission(request)
        )

    def has_delete_permission(self, request, obj=None):
        return False

    def formfield_for_dbfield(self, db_field, request, **kwargs):
        if isinstance(db_field, models.BooleanField):
            kwargs["widget"] = UnfoldBooleanSwitchWidget()
        return super().formfield_for_dbfield(db_field, request, **kwargs)


# One look for an empty cell everywhere („—“, as in the custom columns).
admin.site.empty_value_display = '—'


# „Журнал на действията“: the django_admin_logs list, in Bulgarian and with
# Unfold's look. Importing it registers the original first, so swap it here.
from django.contrib.admin.models import ADDITION, CHANGE, DELETION, LogEntry  # noqa: E402
from django_admin_logs.admin import LogEntryAdmin as _BaseLogEntryAdmin  # noqa: E402

if admin.site.is_registered(LogEntry):
    admin.site.unregister(LogEntry)


@admin.register(LogEntry)
class LogEntryAdmin(_BaseLogEntryAdmin, ModelAdmin):
    list_display = ('action_time_display', 'user_link', 'action_message', 'content_type_display', 'object_link')
    # The detail page: readable names and the change as text, not Django's
    # raw fields („Repr на обекта“ and the escaped JSON in „Промени съобщение“).
    fields = (
        'action_time_display', 'user_link', 'action_kind', 'content_type_display', 'object_link',
        'change_details',
    )
    readonly_fields = fields

    ACTION_KINDS = {ADDITION: 'Добавяне', CHANGE: 'Промяна', DELETION: 'Изтриване'}

    @admin.display(description='Вид действие')
    def action_kind(self, obj):
        return self.ACTION_KINDS.get(obj.action_flag, obj.get_action_flag_display())

    @admin.display(description='Подробности')
    def change_details(self, obj):
        return obj.get_change_message() or None

    def change_view(self, request, object_id, form_url='', extra_context=None):
        # The tab title shows the record's name, not the whole change text.
        obj = self.get_object(request, object_id)
        if obj is not None:
            extra_context = {**(extra_context or {}), 'subtitle': Truncator(obj.object_repr).chars(60)}
        return super().change_view(request, object_id, form_url, extra_context)

    @admin.display(description='Кога', ordering='action_time')
    def action_time_display(self, obj):
        return date_format(timezone.localtime(obj.action_time), 'DATETIME_FORMAT')

    @admin.display(description='Вид запис', ordering='content_type')
    def content_type_display(self, obj):
        if obj.content_type is None:
            return None
        model = obj.content_type.model_class()
        return capfirst(model._meta.verbose_name) if model else obj.content_type.name

    @admin.display(description='Потребител', ordering='user__username')
    def user_link(self, obj):
        return super().user_link(obj)

    @admin.display(description='Действие')
    def action_message(self, obj):
        # Long change lists („Променени … и …“) are cut, so the other columns
        # stay on screen; the full text is in the tooltip.
        message = super().action_message(obj)
        short = Truncator(message).chars(80)
        if short == message:
            return message
        return format_html('<span title="{}">{}</span>', message, short)

    @admin.display(description='Запис')
    def object_link(self, obj):
        return super().object_link(obj)

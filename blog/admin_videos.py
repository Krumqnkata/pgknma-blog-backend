"""Video upload in the post form: the field, its endpoints and the list of videos.

The browser sends a video in parts of 8 MB, because Cloudflare refuses
requests over 100 MB and a dropped connection then costs one part, not the
whole file. The form itself only carries the ids of the uploaded videos.
"""

import json
from pathlib import Path

from django import forms
from django.contrib import admin
from django.core.exceptions import PermissionDenied, ValidationError
from django.core.files.base import ContentFile
from django.db import transaction
from django.db.models import Max
from django.http import JsonResponse
from django.template.defaultfilters import filesizeformat
from django.urls import path, reverse
from django.utils.html import format_html
from django.views.decorators.http import require_GET, require_POST
from unfold.admin import ModelAdmin

from . import videos
from .models import PostVideo, SiteSettings

CHUNK_BYTES = 8 * 1024 * 1024
MAX_UNSAVED_PER_USER = 10


def site_settings():
    return SiteSettings.objects.get_or_create(pk=1)[0]


def _refuse(message, status=400, **extra):
    return JsonResponse({'error': message, **extra}, status=status)


def video_state(video):
    """What the form shows for one video."""
    return {
        'id': video.pk,
        'title': video.title,
        'name': video.original_name,
        'status': video.status,
        'label': video.get_status_display(),
        'progress': video.progress,
        'error': video.error,
        'can_retry': video.status == PostVideo.Status.FAILED and bool(video.source),
        'url': video.video.url if video.video else '',
        'poster': video.poster.url if video.poster else '',
        'size': filesizeformat(video.size) if video.size else '',
        'original_size': filesizeformat(video.original_size),
    }


class PostVideosWidget(forms.HiddenInput):
    """A hidden JSON value; post_videos.js draws the list and the upload button."""

    input_type = 'hidden'
    template_name = 'blog/widgets/post_videos.html'
    # Not `hidden` for Django: the row with its label has to be visible.
    is_hidden = False

    class Media:
        js = ('blog/admin/post_videos.js',)


class PostVideosField(forms.CharField):
    """{"items": [{"id": 5, "title": "…"}], "removed": [3]}"""

    widget = PostVideosWidget

    def clean(self, value):
        value = super().clean(value)
        if not value:
            return {'items': [], 'removed': []}
        try:
            data = json.loads(value)
            items = [
                {'id': int(item['id']), 'title': str(item.get('title') or '').strip()[:150]}
                for item in data.get('items', [])
            ]
            removed = [int(pk) for pk in data.get('removed', [])]
        except (AttributeError, KeyError, TypeError, ValueError) as exc:
            raise ValidationError('Списъкът с видеа не може да се прочете. Презаредете страницата.') from exc
        return {'items': items, 'removed': removed}


def setup_field(form, user):
    """Fill the field with the videos of the post and the current limits."""
    field = form.fields['post_videos']
    limits = site_settings()
    post = form.instance if form.instance and form.instance.pk else None
    saved = list(post.videos.all()) if post else []
    field.initial = json.dumps({'items': [{'id': video.pk, 'title': video.title} for video in saved], 'removed': []})
    field.help_text = (
        f'До {limits.video_max_mb} MB и {limits.video_max_minutes} мин., най-много {limits.video_max_per_post} '
        'в публикация. Сайтът сам прави по-лека версия. Можете да запишете публикацията веднага: '
        'видеото се показва в нея, щом стане готово.'
    )
    field.widget.attrs.update({
        'data-saved-ids': ','.join(str(video.pk) for video in saved),
        'data-start-url': reverse('admin:blog_posts_video_start'),
        'data-status-url': reverse('admin:blog_posts_video_status'),
        'data-max-bytes': str(limits.video_max_mb * 1024 * 1024),
        'data-max-minutes': str(limits.video_max_minutes),
        'data-max-count': str(limits.video_max_per_post),
        'data-extensions': ','.join(videos.EXTENSIONS),
        'data-can-add': 'true' if user and user.has_perm('blog.add_postvideo') else 'false',
        'data-can-remove': 'true' if user and user.has_perm('blog.delete_postvideo') else 'false',
    })


def validate_field(value, *, post, user):
    """The user may add only their own unsaved uploads and remove only with permission."""
    limits = site_settings()
    saved = set(post.videos.values_list('pk', flat=True)) if post and post.pk else set()
    ids = [item['id'] for item in value['items']]
    new = [pk for pk in ids if pk not in saved]
    if new:
        usable = PostVideo.objects.filter(pk__in=new, post__isnull=True, uploaded_by=user).exclude(
            status=PostVideo.Status.UPLOADING,
        ).count()
        if usable != len(set(new)):
            raise ValidationError('Някое от видеата вече не е на сървъра. Премахнете го от списъка и го качете пак.')
        if len(saved - set(value['removed'])) + len(new) > limits.video_max_per_post:
            raise ValidationError(f'В една публикация може да има най-много {limits.video_max_per_post} видеа.')
    if saved & set(value['removed']) and not user.has_perm('blog.delete_postvideo'):
        raise ValidationError('Нямате право да премахвате видеа.')
    return value


def save_field(value, *, post, user):
    """Attach, rename and remove the videos after the post itself is saved.

    Videos of the post that are not in the list stay: another tab may have
    added them meanwhile.
    """
    if not value:
        return
    last = post.videos.aggregate(last=Max('position'))['last']
    position = 0 if last is None else last + 1
    for item in value['items']:
        attached = PostVideo.objects.filter(pk=item['id'], post=post).exclude(title=item['title'])
        if attached.update(title=item['title']):
            continue
        fresh = PostVideo.objects.filter(pk=item['id'], post__isnull=True, uploaded_by=user)
        position += fresh.update(post=post, title=item['title'], position=position)
    for video in post.videos.filter(pk__in=value['removed']):
        video.delete()


class PostVideoUploadMixin:
    """Upload endpoints of the post form (added to PostsAdmin)."""

    def get_urls(self):
        view = self.admin_site.admin_view
        return [
            path('videos/start/', view(require_POST(self.video_start)), name='blog_posts_video_start'),
            path('videos/status/', view(require_GET(self.video_status)), name='blog_posts_video_status'),
            path('videos/<int:pk>/part/', view(require_POST(self.video_part)), name='blog_posts_video_part'),
            path('videos/<int:pk>/finish/', view(require_POST(self.video_finish)), name='blog_posts_video_finish'),
            path('videos/<int:pk>/cancel/', view(require_POST(self.video_cancel)), name='blog_posts_video_cancel'),
            path('videos/<int:pk>/retry/', view(require_POST(self.video_retry)), name='blog_posts_video_retry'),
        ] + super().get_urls()

    def _own_upload(self, request, pk, **filters):
        """The user's own video that is not in a post yet, locked until the request ends."""
        return PostVideo.objects.select_for_update().filter(
            pk=pk, uploaded_by=request.user, post__isnull=True, **filters,
        ).first()

    def video_start(self, request):
        if not request.user.has_perm('blog.add_postvideo'):
            raise PermissionDenied
        limits = site_settings()
        name = Path(request.POST.get('name', '')).name[:200]
        try:
            size = int(request.POST.get('size', ''))
        except ValueError:
            return _refuse('Липсва размерът на файла.')
        if Path(name).suffix.lower().lstrip('.') not in videos.EXTENSIONS:
            return _refuse('Този вид файл не се приема. Подходящи са MP4, MOV и WebM.')
        if not 0 < size <= limits.video_max_mb * 1024 * 1024:
            return _refuse(f'Файлът е {filesizeformat(size)}, а ограничението е {limits.video_max_mb} MB.')
        if videos.free_bytes() < videos.MIN_FREE_BYTES + 2 * size:
            return _refuse('На сървъра няма достатъчно свободно място за видеото.', 507)
        unsaved = PostVideo.objects.filter(uploaded_by=request.user, post__isnull=True)
        if unsaved.count() >= MAX_UNSAVED_PER_USER:
            return _refuse(
                f'Имате {MAX_UNSAVED_PER_USER} качени видеа, които не са записани в публикация. '
                'Изтрийте ги от „Видеа към публикации“ или изчакайте — изтриват се сами след 24 часа.'
            )
        video = PostVideo.objects.create(uploaded_by=request.user, original_name=name, original_size=size)
        video.source.save('original', ContentFile(b''))
        base = {'pk': video.pk}
        return JsonResponse({
            'id': video.pk,
            'part_size': CHUNK_BYTES,
            'part_url': reverse('admin:blog_posts_video_part', kwargs=base),
            'finish_url': reverse('admin:blog_posts_video_finish', kwargs=base),
            'cancel_url': reverse('admin:blog_posts_video_cancel', kwargs=base),
        })

    @transaction.atomic
    def video_part(self, request, pk):
        video = self._own_upload(request, pk, status=PostVideo.Status.UPLOADING)
        if video is None:
            return _refuse('Качването е прекъснато. Изберете файла отново.', 404)
        part = request.FILES.get('part')
        source = Path(video.source.path)
        received = source.stat().st_size
        try:
            offset = int(request.POST.get('offset', ''))
        except ValueError:
            offset = -1
        if part is None or offset != received:
            # The browser goes on from here, for example after a lost answer.
            return _refuse('Частта не съвпада.', 409, received=received)
        if part.size > CHUNK_BYTES or received + part.size > video.original_size:
            return _refuse('Файлът е по-голям от обявения.')
        with source.open('ab') as handle:
            for chunk in part.chunks():
                handle.write(chunk)
        return JsonResponse({'received': received + part.size})

    @transaction.atomic
    def video_finish(self, request, pk):
        video = self._own_upload(request, pk, status=PostVideo.Status.UPLOADING)
        if video is None:
            return _refuse('Качването е прекъснато. Изберете файла отново.', 404)
        received = Path(video.source.path).stat().st_size
        if received != video.original_size:
            return _refuse('Файлът не е качен докрай.', 409, received=received)
        try:
            videos.check_length(videos.probe(video.source.path).duration, site_settings().video_max_minutes)
        except videos.VideoError as exc:
            video.delete()
            return _refuse(exc.reason)
        video.status = PostVideo.Status.QUEUED
        video.save(update_fields=('status',))
        transaction.on_commit(videos.start_worker)
        return JsonResponse(video_state(video))

    @transaction.atomic
    def video_cancel(self, request, pk):
        """Drop an upload that is not in a post."""
        video = self._own_upload(request, pk)
        if video is not None:
            video.delete()
        return JsonResponse({'ok': True})

    def _can_see(self, request, video):
        if video.post_id is None:
            return video.uploaded_by_id == request.user.pk or request.user.is_superuser
        return self.has_view_or_change_permission(request) and self.get_queryset(request).filter(pk=video.post_id).exists()

    def video_status(self, request):
        ids = [int(pk) for pk in request.GET.get('ids', '').split(',') if pk.isdigit()][:20]
        found = PostVideo.objects.filter(pk__in=ids)
        return JsonResponse({'videos': [video_state(video) for video in found if self._can_see(request, video)]})

    def video_retry(self, request, pk):
        video = PostVideo.objects.filter(pk=pk).select_related('post').first()
        if video is None or not self._can_see(request, video):
            return _refuse('Видеото вече го няма.', 404)
        if video.post_id and not self.has_change_permission(request, video.post):
            raise PermissionDenied
        if not retry(video):
            return _refuse('Оригиналът вече го няма. Качете видеото отново.')
        return JsonResponse(video_state(video))


def retry(video):
    """Put a failed video back in the queue. False when that is not possible."""
    if video.status != PostVideo.Status.FAILED or not video.source:
        return False
    video.status, video.error, video.attempts, video.progress = PostVideo.Status.QUEUED, '', 0, 0
    video.save(update_fields=('status', 'error', 'attempts', 'progress'))
    transaction.on_commit(videos.start_worker)
    return True


STATUS_TONES = {
    PostVideo.Status.READY: 'ok',
    PostVideo.Status.FAILED: 'danger',
    PostVideo.Status.PROCESSING: 'info',
    PostVideo.Status.QUEUED: 'info',
}


@admin.register(PostVideo)
class PostVideoAdmin(ModelAdmin):
    """Overview of all videos. They are added from the post form."""

    list_display = ('preview', '__str__', 'post', 'state', 'length', 'sizes', 'created_at')
    list_display_links = ('__str__',)
    list_filter = ('status', 'created_at')
    list_select_related = ('post',)
    search_fields = ('title', 'original_name', 'post__title')
    fields = ('preview', 'title', 'position', 'post', 'state', 'error', 'length', 'sizes', 'original_name', 'uploaded_by', 'created_at')
    readonly_fields = tuple(name for name in fields if name not in ('title', 'position'))
    actions = ('process_again',)

    @admin.display(description='Кадър')
    def preview(self, obj):
        if not obj.poster:
            return '—'
        return format_html(
            '<a href="{}" target="_blank" rel="noopener"><img src="{}" alt="Отвори видеото" loading="lazy" '
            'style="width:150px;height:85px;object-fit:cover;border-radius:8px;" /></a>',
            obj.video.url, obj.poster.url,
        )

    @admin.display(description='Състояние', ordering='status')
    def state(self, obj):
        from .admin import status_badge

        text = obj.get_status_display()
        if obj.status == PostVideo.Status.PROCESSING:
            text = f'{text}: {obj.progress}%'
        return status_badge(text, STATUS_TONES.get(obj.status, 'muted'))

    @admin.display(description='Продължителност', ordering='duration')
    def length(self, obj):
        return f'{obj.duration // 60}:{obj.duration % 60:02d}' if obj.duration else '—'

    @admin.display(description='Размер (качен → на сайта)', ordering='size')
    def sizes(self, obj):
        return f'{filesizeformat(obj.original_size)} → {filesizeformat(obj.size) if obj.size else "…"}'

    @admin.action(description='Обработи пак неуспешните', permissions=['change'])
    def process_again(self, request, queryset):
        done = sum(retry(video) for video in queryset)
        self.message_user(request, f'Пуснати за обработка: {done}.')

    def has_add_permission(self, request):
        return False

    def get_queryset(self, request):
        queryset = super().get_queryset(request)
        if request.user.is_superuser or request.user.has_perm('blog.can_view_all_pnp_posts'):
            return queryset
        return queryset.filter(post__author=request.user) | queryset.filter(post__isnull=True, uploaded_by=request.user)

"""Videos in posts: checks the uploaded file and makes a light copy for the site.

The upload itself (in parts) is in admin_videos.py. The work happens in
`manage.py process_videos`, started right after an upload; the 5-minute AI
timer picks up anything that was left behind.
"""

import logging
import os
import re
import shutil
import subprocess
import sys
import tempfile
import threading
import time
from dataclasses import dataclass
from datetime import timedelta
from pathlib import Path

from django.conf import settings
from django.core.files import File
from django.db import OperationalError, transaction
from django.utils import timezone

from .models import PostVideo, SiteSettings

logger = logging.getLogger(__name__)

EXTENSIONS = ('mp4', 'mov', 'm4v', 'webm', 'mkv', '3gp')
# Bits per second for each quality: 5 minutes at 720p are at most about 60 MB.
MAX_BITRATE = {480: 900_000, 720: 1_600_000, 1080: 3_200_000}
MAX_PIXELS = 4096 * 2304
MAX_ATTEMPTS = 3
STALE_AFTER = timedelta(minutes=2)
HEARTBEAT_SECONDS = 5
ENCODE_TIMEOUT_SECONDS = 60 * 60
KEEP_UNUSED = timedelta(hours=24)
MIN_FREE_BYTES = 3 * 1024 ** 3

# Read only from the uploaded file itself, and only as mp4/mov or webm/mkv: other
# formats can make ffmpeg open more files or addresses.
SAFE_INPUT = ('-protocol_whitelist', 'file', '-format_whitelist', 'mov,matroska')

_DURATION = re.compile(r'Duration: (\d+):(\d+):(\d+(?:\.\d+)?)')
_VIDEO_STREAM = re.compile(r'Stream #\S+.*?: Video: .*?\b(\d{2,5})x(\d{2,5})\b')


class VideoError(Exception):
    """A reason the author can act on. `reason` is our own text, never one of a library."""

    def __init__(self, reason):
        super().__init__(reason)
        self.reason = reason


@dataclass
class VideoInfo:
    duration: float  # 0 when the file does not say
    width: int
    height: int


def ffmpeg_path():
    if settings.FFMPEG_PATH:
        return settings.FFMPEG_PATH
    import imageio_ffmpeg

    return imageio_ffmpeg.get_ffmpeg_exe()


def free_bytes():
    return shutil.disk_usage(settings.BASE_DIR).free


def _quiet_flags():
    """Below-normal priority, so the site stays fast while a video is processed."""
    if os.name == 'nt':
        return {'creationflags': subprocess.BELOW_NORMAL_PRIORITY_CLASS | subprocess.CREATE_NO_WINDOW}
    return {}


def _command(*arguments):
    prefix = ['nice', '-n', '10'] if os.name != 'nt' and shutil.which('nice') else []
    return [*prefix, ffmpeg_path(), '-hide_banner', '-nostdin', *map(str, arguments)]


def probe(path):
    """Length and size of the picture. Raises VideoError when it is not a usable video."""
    try:
        result = subprocess.run(
            _command(*SAFE_INPUT, '-i', path),
            capture_output=True, timeout=30, check=False, **_quiet_flags(),
        )
    except subprocess.TimeoutExpired as exc:
        raise VideoError('Файлът не може да се прочете.') from exc
    text = result.stderr.decode('utf-8', 'replace')
    stream = _VIDEO_STREAM.search(text)
    if not stream:
        raise VideoError('Файлът не е видео или е повреден. Подходящи са MP4, MOV и WebM.')
    width, height = int(stream.group(1)), int(stream.group(2))
    if width * height > MAX_PIXELS:
        raise VideoError(f'Картината е твърде голяма ({width}×{height}). Най-много е 4K.')
    duration = 0.0
    length = _DURATION.search(text)
    if length:
        hours, minutes, seconds = length.groups()
        duration = int(hours) * 3600 + int(minutes) * 60 + float(seconds)
    return VideoInfo(duration, width, height)


def check_length(duration, max_minutes):
    if duration > max_minutes * 60 + 1:
        minutes, seconds = divmod(round(duration), 60)
        raise VideoError(
            f'Видеото е {minutes}:{seconds:02d} мин., а ограничението е {max_minutes} мин. '
            'Скъсете го или вдигнете ограничението в „Настройки на сайта“.'
        )


def _scale_filter(height):
    """Limit the shorter side, so vertical phone videos keep their quality too."""
    return (
        f"scale=w='if(gte(iw,ih),-2,trunc(min({height},iw)/2)*2)'"
        f":h='if(gte(iw,ih),trunc(min({height},ih)/2)*2,-2)',setsar=1,format=yuv420p"
    )


def encode(source, target, *, info, height, max_minutes, on_progress=None):
    """Write a small H.264 MP4 that starts playing before it is fully loaded."""
    bitrate = MAX_BITRATE.get(height, MAX_BITRATE[720])
    command = _command(
        '-y', '-loglevel', 'error', '-progress', 'pipe:1', '-nostats',
        *SAFE_INPUT, '-i', source,
        '-map', '0:v:0', '-map', '0:a:0?', '-sn', '-dn',
        # The length written in a file can be wrong; never encode more than the limit.
        '-t', max_minutes * 60 + 2,
        '-vf', _scale_filter(height), '-fpsmax', '30',
        '-c:v', 'libx264', '-preset', 'veryfast', '-crf', '26', '-profile:v', 'high',
        '-maxrate', bitrate, '-bufsize', bitrate * 2, '-threads', '2',
        '-c:a', 'aac', '-b:a', '96k', '-ac', '2',
        # Phones write the GPS position into the file.
        '-map_metadata', '-1', '-map_chapters', '-1',
        '-movflags', '+faststart', '-f', 'mp4', target,
    )
    with tempfile.TemporaryFile() as errors:
        process = subprocess.Popen(command, stdout=subprocess.PIPE, stderr=errors, text=True, **_quiet_flags())
        timer = threading.Timer(ENCODE_TIMEOUT_SECONDS, process.kill)
        timer.start()
        try:
            for line in process.stdout:
                key, _, value = line.strip().partition('=')
                if key == 'out_time_us' and value.isdigit() and on_progress:
                    done = int(value) / 1_000_000
                    on_progress(min(99, int(done * 100 / info.duration)) if info.duration else 0)
            process.wait()
        finally:
            timer.cancel()
            if process.poll() is None:
                process.kill()
                process.wait()
        if process.returncode != 0:
            errors.seek(0)
            logger.warning('ffmpeg failed: %s', errors.read()[-500:].decode('utf-8', 'replace'))
            raise VideoError('Видеото не може да се обработи. Опитайте с MP4 файл.')


def make_poster(video_path, target, duration):
    """The still picture shown before the video starts."""
    result = subprocess.run(
        _command(
            '-y', '-loglevel', 'error', '-ss', f'{min(1.0, duration / 3):.2f}', *SAFE_INPUT, '-i', video_path,
            '-frames:v', '1', '-q:v', '4', '-f', 'image2', target,
        ),
        capture_output=True, timeout=60, check=False, **_quiet_flags(),
    )
    return result.returncode == 0 and Path(target).exists()


def _patiently(action, tries=6):
    """Try again when the database is busy (a lock or a deadlock with somebody's save)."""
    for left in range(tries - 1, -1, -1):
        try:
            return action()
        except OperationalError:
            if not left:
                raise
            time.sleep(1)


def claim_next():
    """Reserve the next waiting video, or None. Only one is processed at a time."""
    now = timezone.now()
    with transaction.atomic():
        # The settings row is the lock between two workers started together.
        SiteSettings.objects.select_for_update().filter(pk=1).first()
        stale = PostVideo.objects.filter(status=PostVideo.Status.PROCESSING, heartbeat_at__lt=now - STALE_AFTER)
        stale.filter(attempts__gte=MAX_ATTEMPTS).update(
            status=PostVideo.Status.FAILED, error='Обработката прекъсна няколко пъти. Опитайте пак.',
        )
        stale.update(status=PostVideo.Status.QUEUED)
        if PostVideo.objects.filter(status=PostVideo.Status.PROCESSING).exists():
            return None
        video = PostVideo.objects.filter(status=PostVideo.Status.QUEUED).order_by('created_at', 'pk').first()
        if video is None:
            return None
        video.status = PostVideo.Status.PROCESSING
        video.attempts += 1
        video.progress = 0
        video.error = ''
        video.heartbeat_at = now
        video.save(update_fields=('status', 'attempts', 'progress', 'error', 'heartbeat_at'))
        return video


def process(video, site_settings=None):
    """Make the copy for the site. The result is stored on the video."""
    site_settings = site_settings or SiteSettings.objects.get_or_create(pk=1)[0]
    max_minutes = site_settings.video_max_minutes
    last_beat = [timezone.now()]

    def beat(percent):
        now = timezone.now()
        if (now - last_beat[0]).total_seconds() >= HEARTBEAT_SECONDS:
            last_beat[0] = now
            try:
                PostVideo.objects.filter(pk=video.pk).update(progress=percent, heartbeat_at=now)
            except OperationalError:
                pass  # the next one will do

    try:
        if free_bytes() < MIN_FREE_BYTES:
            raise VideoError('На сървъра няма достатъчно свободно място.')
        source = video.source.path
        info = probe(source)
        check_length(info.duration, max_minutes)
        with tempfile.TemporaryDirectory(prefix='pgknma-video-') as folder:
            target, poster = Path(folder) / 'video.mp4', Path(folder) / 'poster.jpg'
            encode(
                source, target, info=info, height=site_settings.video_max_height,
                max_minutes=max_minutes, on_progress=beat,
            )
            result = probe(target)
            check_length(result.duration, max_minutes)
            has_poster = make_poster(target, poster, result.duration)
            if not PostVideo.objects.filter(pk=video.pk).exists():
                return  # deleted in the admin meanwhile
            with target.open('rb') as handle:
                video.video.save('video.mp4', File(handle), save=False)
            if has_poster:
                with poster.open('rb') as handle:
                    video.poster.save('poster.jpg', File(handle), save=False)
            video.size = target.stat().st_size
    except VideoError as exc:
        PostVideo.objects.filter(pk=video.pk).update(status=PostVideo.Status.FAILED, error=exc.reason[:300])
        return
    except Exception:
        logger.exception('Video %s failed', video.pk)
        PostVideo.objects.filter(pk=video.pk).update(
            status=PostVideo.Status.FAILED, error='Грешка на сървъра при обработката. Опитайте пак.',
        )
        return
    video.duration = max(1, round(result.duration))
    video.width, video.height = result.width, result.height
    video.status, video.progress, video.error = PostVideo.Status.READY, 100, ''
    video.source = ''  # django-cleanup deletes the original
    try:
        _patiently(lambda: video.save(update_fields=(
            'video', 'poster', 'size', 'duration', 'width', 'height', 'status', 'progress', 'error', 'source',
        )))
    except PostVideo.NotUpdated:
        # Deleted in the admin in the last moment: do not leave its files behind.
        for stored in (video.video, video.poster):
            if stored:
                stored.storage.delete(stored.name)


def process_queue():
    """Process every waiting video. Returns how many were taken."""
    count = 0
    while (video := _patiently(claim_next)) is not None:
        process(video)
        count += 1
    return count


def delete_unused(now=None):
    """Delete unfinished uploads and videos never saved in a post, after a day."""
    old = PostVideo.objects.filter(post__isnull=True, created_at__lt=(now or timezone.now()) - KEEP_UNUSED)
    count = 0
    for video in old.exclude(status=PostVideo.Status.PROCESSING):
        video.delete()
        count += 1
    return count


def start_worker():
    """Run process_videos in its own process, so the upload answers at once."""
    options = {'start_new_session': True} if os.name != 'nt' else _quiet_flags()
    try:
        subprocess.Popen(
            [sys.executable, str(settings.BASE_DIR / 'manage.py'), 'process_videos'],
            cwd=settings.BASE_DIR, stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
            close_fds=True, **options,
        )
    except OSError:
        logger.exception('process_videos did not start; the timer will do the work')

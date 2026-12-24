"""Videos in posts: upload in parts, limits, permissions and the light copy."""

import json
import shutil
import subprocess
import tempfile
from datetime import timedelta
from pathlib import Path
from unittest.mock import patch

from django.contrib.auth.models import Group, User
from django.core.files.base import ContentFile
from django.core.files.uploadedfile import SimpleUploadedFile
from django.db import OperationalError
from django.test import TestCase, override_settings
from django.urls import reverse
from django.utils import timezone

from . import admin_videos, videos
from .models import Posts, PostVideo, SiteSettings
from .video_storage import protected_video_storage


class VideoTestCase(TestCase):
    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        cls.folder = Path(tempfile.mkdtemp(prefix='pgknma-video-test-'))
        cls.addClassCleanup(shutil.rmtree, cls.folder, ignore_errors=True)
        clip = cls.folder / 'clip.mp4'
        # 3 seconds with sound, a place in the metadata like phones write, 1280x960.
        subprocess.run([
            videos.ffmpeg_path(), '-y', '-loglevel', 'error',
            '-f', 'lavfi', '-i', 'testsrc2=size=1280x960:rate=60:duration=3',
            '-f', 'lavfi', '-i', 'sine=frequency=440:duration=3',
            '-c:v', 'libx264', '-preset', 'ultrafast', '-crf', '10', '-c:a', 'aac', '-shortest',
            '-metadata', 'location=+42.4258+025.6345/', '-metadata', 'comment=secret-place', str(clip),
        ], check=True, timeout=60)
        cls.clip = clip.read_bytes()

    def setUp(self):
        media = override_settings(MEDIA_ROOT=self.folder / 'media')
        media.enable()
        self.addCleanup(media.disable)
        # The storage of the originals keeps its folder from the start of the server.
        private = str(self.folder / 'private')
        for name in ('base_location', 'location'):
            protected_video_storage.__dict__[name] = private
            self.addCleanup(protected_video_storage.__dict__.pop, name, None)
        worker = patch('blog.videos.start_worker')
        self.worker = worker.start()
        self.addCleanup(worker.stop)

        self.settings_row = SiteSettings.objects.get_or_create(pk=1)[0]
        self.admin = User.objects.create_superuser('admin', 'a@example.com', 'x')
        self.author = User.objects.create_user('author', password='x', is_staff=True)
        self.author.groups.add(Group.objects.get(name='Автори'))
        self.post = Posts.objects.create(title='Публикация', hook='h', content='c', author=self.author)
        self.client.force_login(self.author)

    def queued(self, content=None, **fields):
        content = self.clip if content is None else content
        fields = {'uploaded_by': self.author, 'status': PostVideo.Status.QUEUED, 'original_size': len(content), **fields}
        video = PostVideo.objects.create(**fields)
        video.source.save('original', ContentFile(content))
        return video


class UploadTests(VideoTestCase):
    def start(self, name='клип.mp4', size=None):
        return self.client.post(reverse('admin:blog_posts_video_start'), {
            'name': name, 'size': len(self.clip) if size is None else size,
        })

    def part(self, start, offset, data):
        return self.client.post(start['part_url'], {'offset': offset, 'part': SimpleUploadedFile('part', data)})

    def test_upload_in_parts_resumes_and_starts_the_work(self):
        start = self.start().json()
        half = len(self.clip) // 2
        self.assertEqual(self.part(start, 0, self.clip[:half]).json(), {'received': half})
        # A lost answer: the browser sends the same part again and learns where to go on.
        again = self.part(start, 0, self.clip[:half])
        self.assertEqual((again.status_code, again.json()['received']), (409, half))
        self.assertEqual(self.client.post(start['finish_url']).status_code, 409)
        self.part(start, half, self.clip[half:])

        with self.captureOnCommitCallbacks(execute=True):
            done = self.client.post(start['finish_url'])
        self.assertEqual(done.json()['status'], 'queued')
        self.worker.assert_called_once()
        video = PostVideo.objects.get(pk=start['id'])
        self.assertEqual(Path(video.source.path).read_bytes(), self.clip)
        self.assertTrue(Path(video.source.path).is_relative_to(self.folder / 'private'))

    def test_limits_are_checked_on_the_server(self):
        self.assertIn('не се приема', self.start(name='virus.exe').json()['error'])
        too_big = self.settings_row.video_max_mb * 1024 * 1024 + 1
        self.assertIn('ограничението е 100 MB', self.start(size=too_big).json()['error'])
        with patch('blog.videos.free_bytes', return_value=0):
            self.assertEqual(self.start().status_code, 507)

        start = self.start(size=10).json()
        self.assertEqual(self.part(start, 0, self.clip[:50]).status_code, 400)
        self.assertEqual(Path(PostVideo.objects.get(pk=start['id']).source.path).stat().st_size, 0)

    def test_file_that_is_not_a_video_is_refused_and_deleted(self):
        content = b'<html>not a video</html>'
        start = self.start(size=len(content)).json()
        self.part(start, 0, content)
        response = self.client.post(start['finish_url'])
        self.assertEqual(response.status_code, 400)
        self.assertIn('не е видео', response.json()['error'])
        self.assertFalse(PostVideo.objects.exists())

    def test_playlist_that_points_to_other_files_is_refused(self):
        content = b'#EXTM3U\n#EXTINF:3,\nfile:///etc/passwd\n#EXT-X-ENDLIST\n'
        start = self.start(size=len(content)).json()
        self.part(start, 0, content)
        self.assertEqual(self.client.post(start['finish_url']).status_code, 400)

    def test_nobody_else_can_touch_an_upload(self):
        start = self.start().json()
        other = User.objects.create_user('other', password='x', is_staff=True)
        other.groups.add(Group.objects.get(name='Автори'))
        self.client.force_login(other)
        self.assertEqual(self.part(start, 0, b'x').status_code, 404)
        self.client.post(start['cancel_url'])
        self.assertTrue(PostVideo.objects.filter(pk=start['id']).exists())
        status = self.client.get(reverse('admin:blog_posts_video_status'), {'ids': start['id']})
        self.assertEqual(status.json(), {'videos': []})

        self.client.force_login(User.objects.create_user('plain', password='x', is_staff=True))
        self.assertEqual(self.start().status_code, 403)
        self.client.logout()
        self.assertEqual(self.start().status_code, 302)


class ProcessTests(VideoTestCase):
    def test_makes_a_light_copy_and_deletes_the_original(self):
        video = self.queued()
        source = Path(video.source.path)
        with self.captureOnCommitCallbacks(execute=True):
            self.assertEqual(videos.process_queue(), 1)
        video.refresh_from_db()
        self.assertEqual((video.status, video.error), (PostVideo.Status.READY, ''))
        self.assertEqual((video.width, video.height, video.duration), (960, 720, 3))
        self.assertLess(video.size, video.original_size)
        self.assertFalse(video.source)
        self.assertFalse(source.exists())
        self.assertTrue(Path(video.poster.path).read_bytes().startswith(b'\xff\xd8'))

        result = Path(video.video.path).read_bytes()
        self.assertNotIn(b'secret-place', result)
        self.assertNotIn(b'+42.4258', result)
        self.assertLess(result.index(b'moov'), result.index(b'mdat'))  # plays before it is fully loaded

    def test_too_long_video_fails_with_a_clear_reason_and_can_be_tried_again(self):
        video = self.queued()
        with patch('blog.videos.check_length', side_effect=videos.VideoError('Видеото е твърде дълго.')):
            videos.process_queue()
        video.refresh_from_db()
        self.assertEqual((video.status, video.error), (PostVideo.Status.FAILED, 'Видеото е твърде дълго.'))
        self.assertTrue(admin_videos.retry(video))
        videos.process_queue()
        video.refresh_from_db()
        self.assertEqual(video.status, PostVideo.Status.READY)

    def test_check_length(self):
        videos.check_length(300, 5)
        with self.assertRaisesMessage(videos.VideoError, 'Видеото е 6:10 мин., а ограничението е 5 мин.'):
            videos.check_length(370, 5)

    def test_one_at_a_time_and_an_interrupted_one_is_taken_again(self):
        first, second = self.queued(), self.queued()
        self.assertEqual(videos.claim_next(), first)
        self.assertIsNone(videos.claim_next())
        PostVideo.objects.filter(pk=first.pk).update(heartbeat_at=timezone.now() - timedelta(minutes=5))
        self.assertEqual(videos.claim_next(), first)
        PostVideo.objects.filter(pk=first.pk).update(
            heartbeat_at=timezone.now() - timedelta(minutes=5), attempts=videos.MAX_ATTEMPTS,
        )
        self.assertEqual(videos.claim_next(), second)
        first.refresh_from_db()
        self.assertEqual(first.status, PostVideo.Status.FAILED)

    def test_busy_database_does_not_stop_the_work(self):
        with patch.object(videos, 'claim_next', side_effect=[OperationalError('database is locked'), None]) as claim, \
                patch.object(videos.time, 'sleep'):
            self.assertEqual(videos.process_queue(), 0)
        self.assertEqual(claim.call_count, 2)

    def test_videos_without_a_post_are_deleted_after_a_day(self):
        old, new, used = self.queued(b'x'), self.queued(b'x'), self.queued(b'x', post=self.post)
        PostVideo.objects.exclude(pk=new.pk).update(created_at=timezone.now() - timedelta(hours=25))
        path = Path(old.source.path)
        with self.captureOnCommitCallbacks(execute=True):
            self.assertEqual(videos.delete_unused(), 1)
        self.assertCountEqual(PostVideo.objects.all(), [new, used])
        self.assertFalse(path.exists())


class PostFormTests(VideoTestCase):
    def save(self, value, post=None, user=None):
        """What the post form does with the hidden field."""
        user, post = user or self.author, post or self.post
        cleaned = admin_videos.PostVideosField(required=False).clean(json.dumps(value))
        admin_videos.save_field(
            admin_videos.validate_field(cleaned, post=post, user=user), post=post, user=user,
        )

    def test_attach_rename_and_remove(self):
        video = self.queued(b'x')
        self.save({'items': [{'id': video.pk, 'title': 'Концерт'}]})
        video.refresh_from_db()
        self.assertEqual((video.post, video.title), (self.post, 'Концерт'))
        self.save({'items': [{'id': video.pk, 'title': 'Коледен концерт'}]})
        video.refresh_from_db()
        self.assertEqual(video.title, 'Коледен концерт')
        self.save({'items': []})  # not in the list, not removed: another tab added it
        self.assertTrue(PostVideo.objects.exists())
        self.save({'items': [], 'removed': [video.pk]}, user=self.admin)
        self.assertFalse(PostVideo.objects.exists())

    def test_foreign_videos_and_too_many_are_refused(self):
        foreign = self.queued(b'x', uploaded_by=self.admin)
        with self.assertRaisesMessage(Exception, 'вече не е на сървъра'):
            self.save({'items': [{'id': foreign.pk, 'title': ''}]})
        mine = [self.queued(b'x') for _ in range(self.settings_row.video_max_per_post + 1)]
        with self.assertRaisesMessage(Exception, 'най-много 3 видеа'):
            self.save({'items': [{'id': video.pk, 'title': ''} for video in mine]})
        with self.assertRaisesMessage(Exception, 'Презаредете страницата'):
            self.save({'items': ['x']})

    def test_form_shows_the_field_with_its_limits(self):
        video = self.queued(b'x', post=self.post)
        self.client.force_login(self.admin)
        page = self.client.get(reverse('admin:blog_posts_change', args=[self.post.pk])).content.decode()
        self.assertIn('data-ux-videos', page)
        self.assertIn(f'data-saved-ids="{video.pk}"', page)
        self.assertIn('До 100 MB и 5 мин., най-много 3', page)
        self.assertIn('blog/admin/post_videos.js', page)
        self.assertEqual(self.client.get(reverse('admin:blog_postvideo_changelist')).status_code, 200)
        self.assertEqual(self.client.get(reverse('admin:blog_postvideo_change', args=[video.pk])).status_code, 200)

    def test_public_post_shows_only_ready_videos(self):
        Posts.objects.filter(pk=self.post.pk).update(published=True, allowed=True)
        self.queued(b'x', post=self.post)
        url = f'/api/posts/{self.post.pk}/'
        self.assertEqual(self.client.get(url).json()['videos'], [])
        self.queued(post=self.post, title='Клип')
        videos.process_queue()  # the first one is not a video and fails
        shown = self.client.get(url).json()['videos']
        self.assertEqual([item['title'] for item in shown], ['Клип'])
        self.assertIn('/post-videos/', shown[0]['video_url'])
        self.assertTrue(shown[0]['poster_url'])

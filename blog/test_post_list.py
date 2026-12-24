"""The light post list: GET /api/posts/?view=cards and ?search=."""

import tempfile

from django.contrib.auth.models import User
from django.test import TestCase, override_settings

from .models import Category, PostImage, Posts


@override_settings(MEDIA_ROOT=tempfile.mkdtemp())
class PostCardListTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        cls.author = User.objects.create_user('ivan_writer', password='x')
        cls.category = Category.objects.create(short_name='it', full_name='ИТ новини')
        cls.posts = [
            Posts.objects.create(
                title=f'Статия {number}', hook='Кратко', content='дума ' * 450,
                author=cls.author, published=True, allowed=True,
            )
            for number in range(3)
        ]
        for post in cls.posts:
            post.categories.add(cls.category)

    def cards(self, **params):
        response = self.client.get('/api/posts/', {'view': 'cards', **params})
        self.assertEqual(response.status_code, 200)
        data = response.json()
        return data['results'] if isinstance(data, dict) else data

    def test_cards_leave_out_the_heavy_fields(self):
        card = self.cards()[0]
        for heavy in ('content', 'documents', 'images', 'ai_summary', 'author_equipped_rewards'):
            self.assertNotIn(heavy, card)
        full = next(post for post in self.client.get('/api/posts/').json() if post['id'] == card['id'])
        for shared in ('title', 'category_name', 'categories', 'banner', 'published_at', 'views_this_month'):
            self.assertEqual(card[shared], full[shared])
        self.assertEqual(card['author_username'], 'ivan_writer')
        self.assertEqual(card['read_time'], 3)  # 451 words at 200 per minute

    def test_cards_carry_only_the_cover_photo_and_the_count(self):
        post = self.posts[0]
        PostImage.objects.bulk_create([
            PostImage(post=post, image='posts/1/a.webp', file_hash='a', position=0),
            PostImage(post=post, image='posts/1/b.webp', file_hash='b', position=1, is_featured=True),
            PostImage(post=post, image='posts/1/c.webp', file_hash='c', position=2),
        ])
        card = next(card for card in self.cards() if card['id'] == post.pk)
        self.assertEqual(card['photo_count'], 3)
        self.assertEqual(len(card['gallery']), 1)
        self.assertIn('b.webp', card['gallery'][0]['image_url'])

    def test_number_of_queries_does_not_grow_with_the_posts(self):
        with self.assertNumQueries(self._count_queries()):
            self.cards()
        for number in range(5):
            post = Posts.objects.create(
                title=f'Още {number}', hook='x', content='y', author=self.author, published=True, allowed=True,
            )
            post.categories.add(self.category)
        with self.assertNumQueries(self.baseline):
            self.cards()

    def _count_queries(self):
        from django.db import connection
        from django.test.utils import CaptureQueriesContext

        with CaptureQueriesContext(connection, ) as captured:
            self.cards()
        self.baseline = len(captured)
        return self.baseline

    def test_search_looks_in_text_and_author(self):
        special = Posts.objects.create(
            title='Роботика', hook='x', content='Финал в Пловдив', author=self.author, published=True, allowed=True,
        )
        self.assertEqual([card['id'] for card in self.cards(search='Пловдив')], [special.pk])
        self.assertEqual(len(self.cards(search='ivan_writer')), 4)
        self.assertEqual(self.cards(search='няма такова'), [])

    def test_hidden_posts_stay_hidden(self):
        Posts.objects.create(title='Чернова', hook='x', content='y', author=self.author, published=False, allowed=True)
        self.assertEqual(self.cards(search='Чернова'), [])

    def test_full_list_is_unchanged_without_the_parameter(self):
        data = self.client.get('/api/posts/').json()
        post = (data['results'] if isinstance(data, dict) else data)[0]
        self.assertIn('content', post)
        self.assertIn('documents', post)

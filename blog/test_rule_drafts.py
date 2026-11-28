import json
from datetime import datetime, timedelta
from unittest.mock import patch

from django.contrib import admin
from django.contrib.auth.models import User
from django.test import RequestFactory, TestCase, override_settings
from django.utils import timezone

from . import team_chat_bot
from .admin import AssistantRuleAdmin
from .ai.assistant import answer_question
from .ai.client import AIResult
from .ai.retrieval import Hit
from .ai.rule_drafts import (
    approve_rule,
    auto_publish_rules,
    candidates,
    draft_for,
    reject_rule,
    run_rule_drafts,
)
from .ai.rules import log_unanswered
from .models import AssistantRule, AssistantUnansweredQuestion, SiteSettings, TeamChatMessage

AI_KEYS = {'CF_ACCOUNT_ID': 'test-account', 'CF_API_TOKEN': 'test-token'}

HITS = [Hit(1, 'faq', 'Как да вляза в профила си', '/faq', 'Входът е от бутона „Вход“ горе вдясно с имейл и парола.', 0.8)]


def chat(payload):
    return AIResult(text=json.dumps(payload, ensure_ascii=False), model='@cf/test', usage={})


DRAFT = {
    'answerable': True,
    'title': 'Как се влиза в профила',
    'answer': 'Натиснете „Вход“ горе вдясно и въведете имейл и парола.',
    'phrases': ['вляза профил', 'вход сайта'],
    'link_url': '/faq',
}
SUPPORTED = {'supported': True, 'reason': ''}


def settings_for_drafts(**overrides):
    site_settings, _ = SiteSettings.objects.get_or_create(pk=1)
    site_settings.enable_ai = True
    site_settings.enable_ai_assistant = True
    site_settings.enable_ai_rule_drafts = True
    for name, value in overrides.items():
        setattr(site_settings, name, value)
    site_settings.save()
    return site_settings


@override_settings(**AI_KEYS)
class RuleDraftTests(TestCase):
    def setUp(self):
        self.site_settings = settings_for_drafts()
        self.now = timezone.make_aware(datetime(2026, 11, 28, 10, 0))
        log_unanswered('как да вляза в профила си')
        self.question = AssistantUnansweredQuestion.objects.get()

    def _draft(self, *answers, hits=HITS, embed=None):
        with patch('blog.ai.rule_drafts.search', return_value=hits), \
                patch('blog.ai.rule_drafts.run_embeddings', side_effect=embed or (lambda texts: [[1.0, 0.0] for _ in texts])), \
                patch('blog.ai.rule_drafts.run_chat', side_effect=list(answers)) as run_chat:
            rule = draft_for(self.question, self.site_settings, now=self.now)
        return rule, run_chat

    def test_checked_draft_waits_inactive(self):
        rule, run_chat = self._draft(chat(DRAFT), chat(SUPPORTED))
        self.assertEqual(run_chat.call_count, 2)
        self.assertFalse(rule.is_active)
        self.assertEqual(rule.origin, AssistantRule.Origin.AI)
        self.assertEqual(rule.review_status, AssistantRule.Review.PENDING)
        self.assertTrue(rule.verified)
        self.assertEqual(rule.auto_publish_at, self.now + timedelta(days=7))
        self.assertEqual(rule.link_url, '/faq')
        self.question.refresh_from_db()
        self.assertEqual(self.question.draft_rule, rule)

    def test_nothing_without_site_content(self):
        rule, run_chat = self._draft(hits=[])
        self.assertIsNone(rule)
        run_chat.assert_not_called()
        self.question.refresh_from_db()
        self.assertEqual(self.question.draft_checked_at, self.now)
        self.assertFalse(candidates(self.now + timedelta(days=1)).exists())
        self.assertTrue(candidates(self.now + timedelta(days=8)).exists())

    def test_nothing_when_model_cannot_answer(self):
        rule, _ = self._draft(chat({'answerable': False}))
        self.assertIsNone(rule)
        self.assertFalse(AssistantRule.objects.exists())

    def test_unconfirmed_draft_never_goes_live_alone(self):
        rule, _ = self._draft(chat(DRAFT), chat({'supported': False, 'reason': 'няма го'}))
        self.assertFalse(rule.verified)
        self.assertIsNone(rule.auto_publish_at)
        self.assertEqual(auto_publish_rules(self.now + timedelta(days=30)), 0)

    def test_link_outside_the_context_is_dropped(self):
        rule, _ = self._draft(chat({**DRAFT, 'link_url': 'https://evil.example'}), chat(SUPPORTED))
        self.assertEqual(rule.link_url, '')

    def test_phrases_match_the_question_and_skip_built_in_rules(self):
        rule, _ = self._draft(chat({**DRAFT, 'phrases': ['кога ваканция', 'профил']}), chat(SUPPORTED))
        phrases = rule.phrases.splitlines()
        self.assertNotIn('кога ваканция', phrases)  # the built-in holidays rule answers it from live data
        self.assertNotIn('профил', phrases)  # one word is too broad
        rule.is_active = True
        rule.save()
        self.assertEqual(answer_question('как да вляза в профила си', user=None).answer_source, 'ai')

    def test_label_is_ai_until_approved(self):
        rule, _ = self._draft(chat(DRAFT), chat(SUPPORTED))
        self.assertEqual(auto_publish_rules(self.now + timedelta(days=7, minutes=1)), 1)
        result = answer_question('как да вляза в профила си', user=None)
        self.assertEqual(result.answer_source, 'ai')
        self.assertEqual(result.answer, DRAFT['answer'])
        approve_rule(rule)
        self.assertEqual(answer_question('как да вляза в профила си', user=None).answer_source, 'rule')
        self.question.refresh_from_db()
        self.assertEqual(self.question.status, AssistantUnansweredQuestion.STATUS_RESOLVED)

    def test_rejected_draft_stays_off(self):
        rule, _ = self._draft(chat(DRAFT), chat(SUPPORTED))
        reject_rule(rule)
        self.assertEqual(auto_publish_rules(self.now + timedelta(days=30)), 0)
        self.assertFalse(candidates(self.now + timedelta(days=30)).exists())

    def test_same_question_in_other_words_joins_the_draft(self):
        log_unanswered('kak da vlqza v profila')  # shlyokavitsa
        log_unanswered('кога е абитуриентският бал')
        other_words = AssistantUnansweredQuestion.objects.get(question='kak da vlqza v profila')
        unrelated = AssistantUnansweredQuestion.objects.get(question='кога е абитуриентският бал')
        def embed(texts):
            return [[1.0, 0.05] if 'проф' in text or 'profil' in text else [0.0, 1.0] for text in texts]

        rule, _ = self._draft(chat(DRAFT), chat(SUPPORTED), embed=embed)
        other_words.refresh_from_db()
        unrelated.refresh_from_db()
        self.assertEqual(other_words.draft_rule, rule)
        self.assertIsNone(unrelated.draft_rule)

    def test_already_answered_question_is_resolved_without_ai(self):
        AssistantRule.objects.create(title='Вход', phrases='вляза профил', answer='С бутона „Вход“.')
        rule, run_chat = self._draft()
        self.assertIsNone(rule)
        run_chat.assert_not_called()
        self.question.refresh_from_db()
        self.assertEqual(self.question.status, AssistantUnansweredQuestion.STATUS_RESOLVED)

    def test_daily_limit(self):
        log_unanswered('кога е абитуриентският бал')
        site_settings = settings_for_drafts(ai_rule_drafts_per_day=1)
        with patch('blog.ai.rule_drafts.search', return_value=[]), \
                patch('blog.ai.rule_drafts.run_embeddings', return_value=[[1.0, 0.0], [0.0, 1.0]]):
            first = run_rule_drafts(site_settings, now=self.now)
            second = run_rule_drafts(site_settings, now=self.now + timedelta(minutes=5))
        self.assertEqual(first['checked'], 1)
        self.assertEqual(second['checked'], 0)

    def test_team_chat_hears_about_new_drafts(self):
        with patch('blog.ai.rule_drafts.search', return_value=HITS), \
                patch('blog.ai.rule_drafts.run_embeddings', return_value=[]), \
                patch('blog.ai.rule_drafts.run_chat', side_effect=[chat(DRAFT), chat(SUPPORTED)]):
            report = run_rule_drafts(self.site_settings, now=self.now)
        self.assertEqual(report['drafts'], 1)
        self.assertTrue(TeamChatMessage.objects.filter(author_name=team_chat_bot.BOT_NAME, text__contains='чернова').exists())

    def test_switched_off(self):
        site_settings = settings_for_drafts(enable_ai_rule_drafts=False)
        with patch('blog.ai.rule_drafts.run_chat') as run_chat:
            report = run_rule_drafts(site_settings, now=self.now)
        run_chat.assert_not_called()
        self.assertEqual(report['checked'], 0)

    def test_saving_the_draft_in_the_admin_approves_it(self):
        rule, _ = self._draft(chat(DRAFT), chat(SUPPORTED))
        staff = User.objects.create_superuser('editor', 'editor@example.com', 'pass-12345')
        request = RequestFactory().post('/')
        request.user = staff
        rule.is_active = True
        AssistantRuleAdmin(AssistantRule, admin.site).save_model(request, rule, form=None, change=True)
        rule.refresh_from_db()
        self.assertEqual(rule.review_status, AssistantRule.Review.APPROVED)
        self.assertIsNone(rule.auto_publish_at)

    def test_admin_pages_load(self):
        rule, _ = self._draft(chat(DRAFT), chat(SUPPORTED))
        staff = User.objects.create_superuser('editor', 'editor@example.com', 'pass-12345')
        self.client.force_login(staff)
        self.assertEqual(self.client.get('/admin/blog/assistantrule/?review_status__exact=pending').status_code, 200)
        page = self.client.get(f'/admin/blog/assistantrule/{rule.pk}/change/')
        self.assertContains(page, 'как да вляза в профила си')
        self.assertContains(self.client.get('/admin/blog/assistantunansweredquestion/'), 'ИИ чернова')

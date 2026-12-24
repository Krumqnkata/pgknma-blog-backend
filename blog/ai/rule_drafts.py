"""AI drafts of assistant rules for the questions nobody could answer.

For a question in „Въпроси без отговор“ (and the same question written in
other words) the AI writes a ready answer from the site's content. A second
request checks that every fact in the answer is in that content. Nothing is
made when the site has no answer.

Drafts start inactive. A person approves them; otherwise a checked draft goes
live after a few days, and its answers carry the „ИИ“ label until a person
approves it.
"""

import json
import logging
import math
import re
from datetime import datetime, time, timedelta

from django.db import transaction
from django.utils import timezone

from blog import team_chat_bot
from blog.models import AssistantRule, AssistantUnansweredQuestion

from . import config, prompts
from .client import AIQuotaExceeded, AIUnavailable, run_chat, run_embeddings
from .intents import AskContext, match_builtin
from .retrieval import build_context, search
from .rules import best_phrase_match, match_admin_rule
from .text import normalize, stems

logger = logging.getLogger(__name__)

RETRY_AFTER = timedelta(days=7)
MAX_PER_RUN = 3
GROUP_SIMILARITY = 0.86
MAX_GROUP = 8
MAX_CANDIDATES_TO_GROUP = 40
CONTEXT_CHARS = 8000
MAX_ANSWER_CHARS = 900
MAX_PHRASES = 8


class RuleDraftParseError(ValueError):
    """The model did not answer with a usable rule."""


# --- Parsing -----------------------------------------------------------------

def _json_object(text):
    text = re.sub(r'^```(?:json)?\s*|\s*```$', '', (text or '').strip(), flags=re.IGNORECASE)
    start, end = text.find('{'), text.rfind('}')
    if start == -1 or end <= start:
        raise RuleDraftParseError('ИИ върна отговор, който не може да се прочете.')
    try:
        data = json.loads(text[start:end + 1])
    except ValueError as exc:
        raise RuleDraftParseError('ИИ върна отговор, който не може да се прочете.') from exc
    if not isinstance(data, dict):
        raise RuleDraftParseError('ИИ върна отговор, който не може да се прочете.')
    return data


def _flag(value):
    if isinstance(value, str):
        return value.strip().lower() in ('true', 'yes', 'да', '1')
    return bool(value)


def parse_rule_draft(text):
    """{'answerable', 'title', 'answer', 'phrases', 'link_url'}."""
    data = _json_object(text)
    if not _flag(data.get('answerable')):
        return {'answerable': False}
    title = re.sub(r'\s+', ' ', str(data.get('title') or '')).strip()[:150]
    answer = str(data.get('answer') or '').strip()[:MAX_ANSWER_CHARS]
    phrases = data.get('phrases') if isinstance(data.get('phrases'), list) else []
    if not title or not answer:
        raise RuleDraftParseError('ИИ не даде заглавие или отговор.')
    return {
        'answerable': True,
        'title': title,
        'answer': answer,
        'phrases': [re.sub(r'\s+', ' ', str(item)).strip()[:80] for item in phrases if str(item).strip()],
        'link_url': str(data.get('link_url') or '').strip(),
    }


def parse_verification(text):
    data = _json_object(text)
    return _flag(data.get('supported')), re.sub(r'\s+', ' ', str(data.get('reason') or '')).strip()[:200]


# --- Choosing the questions ----------------------------------------------------

def rule_drafts_enabled(site_settings):
    return bool(
        config.assistant_visible(site_settings)
        and site_settings.enable_ai_rule_drafts
        and config.rule_drafts_ready(site_settings)
    )


def _midnight(now):
    return timezone.make_aware(datetime.combine(timezone.localdate(now), time.min))


def attempts_today(now=None):
    """Drafting attempts since midnight. Grouped questions share one timestamp."""
    now = now or timezone.now()
    return (
        AssistantUnansweredQuestion.objects.filter(draft_checked_at__gte=_midnight(now))
        .values('draft_checked_at').distinct().count()
    )


def candidates(now=None):
    now = now or timezone.now()
    return (
        AssistantUnansweredQuestion.objects.filter(
            status=AssistantUnansweredQuestion.STATUS_NEW,
            draft_rule__isnull=True,
        )
        .exclude(draft_checked_at__gte=now - RETRY_AFTER)
        .order_by('-times_asked', '-last_asked_at', 'pk')
    )


def _cosine(first, second):
    dot = sum(a * b for a, b in zip(first, second))
    norm = math.sqrt(sum(a * a for a in first)) * math.sqrt(sum(b * b for b in second))
    return dot / norm if norm else 0.0


def similar_questions(lead, others):
    """The other questions that ask the same thing (by meaning or by the same words)."""
    if not others:
        return []
    lead_stems = set(stems(lead.question))
    group = [other for other in others if lead_stems and set(stems(other.question)) == lead_stems]
    rest = [other for other in others if other not in group]
    if rest:
        try:
            vectors = run_embeddings([lead.question] + [other.question for other in rest])
        except AIUnavailable as exc:
            logger.info('No embeddings for grouping questions: %s', exc)
        else:
            group += [other for other, vector in zip(rest, vectors[1:]) if _cosine(vectors[0], vector) >= GROUP_SIMILARITY]
    return group[:MAX_GROUP - 1]


def already_answered(question, site_settings):
    """A rule (admin or built-in) answers the question now, e.g. after new content."""
    if match_admin_rule(question, count_hit=False) is not None:
        return True
    return match_builtin(AskContext(question, site_settings=site_settings)) is not None


# --- Building one draft ----------------------------------------------------------

def _clean_phrases(phrases, group, site_settings):
    """Specific phrases (2+ words) that built-in rules do not already answer,
    plus whatever is needed for every grouped question to match."""
    kept, seen = [], set()
    for phrase in phrases:
        key = ' '.join(stems(phrase))
        if len(stems(phrase)) < 2 or key in seen:
            continue
        if match_builtin(AskContext(phrase, site_settings=site_settings)) is not None:
            continue  # a built-in rule answers this from live data; do not shadow it
        seen.add(key)
        kept.append(phrase)
    kept = kept[:MAX_PHRASES]
    for question in group:
        if not best_phrase_match('\n'.join(kept), stems(question.question)):
            kept.append(normalize(question.question)[:120])
    return kept


def _user_message(group, context):
    questions = '\n'.join(f'- {question.question}' for question in group)
    return f'ВЪПРОСИ:\n{questions}\n\nКОНТЕКСТ:\n{context}'


def _verify(answer, lead, context, model):
    try:
        result = run_chat(
            model=model,
            messages=[
                {'role': 'system', 'content': prompts.RULE_VERIFY_SYSTEM},
                {'role': 'user', 'content': f'КОНТЕКСТ:\n{context}\n\nВЪПРОС: {lead.question}\n\nОТГОВОР: {answer}'},
            ],
            max_tokens=120,
            temperature=0,
        )
        supported, reason = parse_verification(result.text)
    except AIQuotaExceeded:
        raise
    except (AIUnavailable, RuleDraftParseError) as exc:
        return False, f'Втората проверка не успя: {exc}'[:255]
    if supported:
        return True, 'Втората проверка потвърди, че отговорът е от съдържанието на сайта.'
    return False, (f'Втората проверка не потвърди отговора: {reason}' if reason else 'Втората проверка не потвърди отговора.')[:255]


def draft_for(lead, site_settings, *, now=None):
    """Try to write a draft for `lead` and the same questions. Returns the rule or None."""
    now = now or timezone.now()
    others = [question for question in candidates(now).exclude(pk=lead.pk)[:MAX_CANDIDATES_TO_GROUP]]
    group = [lead] + similar_questions(lead, others)
    ids = [question.pk for question in group]

    def mark_checked():
        AssistantUnansweredQuestion.objects.filter(pk__in=ids).update(draft_checked_at=now)

    if already_answered(lead.question, site_settings):
        AssistantUnansweredQuestion.objects.filter(pk__in=ids).update(
            draft_checked_at=now, status=AssistantUnansweredQuestion.STATUS_RESOLVED,
        )
        return None

    hits = search(lead.question, limit=10)
    if not hits:
        mark_checked()
        return None
    context, _ = build_context(hits, max_chars=CONTEXT_CHARS)
    model = config.student_text_model(site_settings)
    try:
        result = run_chat(
            model=model,
            messages=[
                {'role': 'system', 'content': prompts.RULE_DRAFT_SYSTEM},
                {'role': 'user', 'content': _user_message(group, context)},
            ],
            max_tokens=500,
            temperature=0.2,
        )
        parsed = parse_rule_draft(result.text)
    except AIQuotaExceeded:
        raise
    except (AIUnavailable, RuleDraftParseError) as exc:
        logger.warning('AI rule draft failed: %s', exc)
        mark_checked()
        return None
    if not parsed['answerable']:
        mark_checked()
        return None

    verified, note = _verify(parsed['answer'], lead, context, model)
    titles = {hit.url: hit.title.replace(' (продължение)', '') for hit in hits if hit.url}
    link_url = parsed['link_url'] if parsed['link_url'] in titles else ''
    phrases = _clean_phrases(parsed['phrases'], group, site_settings)
    days = max(1, site_settings.ai_drafts_auto_publish_days or 7)
    with transaction.atomic():
        rule = AssistantRule.objects.create(
            title=parsed['title'],
            phrases='\n'.join(phrases),
            answer=parsed['answer'],
            link_title=titles.get(link_url, '')[:120],
            link_url=link_url[:300],
            is_active=False,
            origin=AssistantRule.Origin.AI,
            review_status=AssistantRule.Review.PENDING,
            verified=verified,
            ai_note=note,
            auto_publish_at=now + timedelta(days=days) if verified else None,
        )
        AssistantUnansweredQuestion.objects.filter(pk__in=ids).update(draft_rule=rule, draft_checked_at=now)
    return rule


# --- Approving and publishing ------------------------------------------------------

def approve_rule(rule):
    """A person approved the rule: it is active and its answers lose the „ИИ“ label."""
    rule.review_status = AssistantRule.Review.APPROVED
    rule.is_active = True
    rule.auto_publish_at = None
    rule.save(update_fields=['review_status', 'is_active', 'auto_publish_at', 'updated_at'])
    rule.source_questions.update(status=AssistantUnansweredQuestion.STATUS_RESOLVED)
    return rule


def reject_rule(rule):
    rule.review_status = AssistantRule.Review.REJECTED
    rule.is_active = False
    rule.auto_publish_at = None
    rule.save(update_fields=['review_status', 'is_active', 'auto_publish_at', 'updated_at'])
    return rule


def auto_publish_rules(now=None):
    """Switch on the checked drafts nobody looked at in time. Returns how many."""
    now = now or timezone.now()
    due = AssistantRule.objects.filter(
        origin=AssistantRule.Origin.AI,
        review_status=AssistantRule.Review.PENDING,
        is_active=False,
        verified=True,
        auto_publish_at__isnull=False,
        auto_publish_at__lte=now,
    )
    count = 0
    for rule in due:
        rule.is_active = True
        rule.auto_publish_at = None
        rule.save(update_fields=['is_active', 'auto_publish_at', 'updated_at'])
        count += 1
    return count


def run_rule_drafts(site_settings, *, now=None, max_per_run=MAX_PER_RUN):
    """The `rule_drafts` task of run_ai_tasks. Raises AIQuotaExceeded."""
    now = now or timezone.now()
    report = {'drafts': 0, 'checked': 0, 'published': 0}
    if site_settings.ai_drafts_auto_publish:
        report['published'] = auto_publish_rules(now)
        team_chat_bot.rule_published_automatically(report['published'])
    if not rule_drafts_enabled(site_settings):
        return report
    remaining = max(0, (site_settings.ai_rule_drafts_per_day or 0) - attempts_today(now))
    try:
        for _ in range(min(remaining, max_per_run)):
            lead = candidates(now).first()
            if lead is None:
                break
            rule = draft_for(lead, site_settings, now=now)
            report['checked'] += 1
            if rule is not None:
                report['drafts'] += 1
            now += timedelta(microseconds=1)  # each attempt has its own timestamp
    finally:
        team_chat_bot.rule_drafts_ready(report['drafts'])
    return report

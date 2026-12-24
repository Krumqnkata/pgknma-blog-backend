"""The AI assistant.

The AI writes the answer itself. It gets verified facts from the site: the
ready answers (admin rules and the built-in rules of intents.py), the calendar
and timetable (facts.py) and the best matching content (retrieval.py).

The ready answers are used directly for greetings, when the AI is off, does
not work or reached its daily limit, and always when „Първо готовите отговори“
is chosen in the admin. Questions nobody could answer are logged without any
user data, so admins can add a rule for them.
"""

import re
from dataclasses import dataclass, field

from blog.models import SiteSettings, UserBadge, UserProfile

from . import config, facts, prompts
from .client import AIQuotaExceeded, AIUnavailable, run_chat
from .intents import AskContext, match_builtin
from .retrieval import build_context, search
from .rules import log_unanswered, match_admin_rule
from .text import fix_weekdays

CONTACT_SOURCE = {'title': 'Контакт', 'url': '/contact'}
FAQ_SOURCE = {'title': 'Често задавани въпроси', 'url': '/faq'}

NO_ANSWER_TEXT = (
    'Не намерих отговор на този въпрос в сайта. Опитайте да попитате по друг начин, '
    'вижте „Често задавани въпроси“ или пишете на екипа чрез страницата за контакт.'
)
RULES_ONLY_TEXT = (
    'Нямам готов отговор на този въпрос. Мога да помогна с програмата, събитията, новините, '
    'анкетата, мемето на седмицата, точките и мисиите. За други въпроси вижте '
    '„Често задавани въпроси“ или пишете на екипа чрез страницата за контакт.'
)
LIMIT_TEXT = (
    'За днес свободните въпроси към ИИ свършиха. Все още мога да отговарям за програмата, '
    'събитията, новините, анкетата, мемето на седмицата и точките — питайте!'
)
AI_DOWN_TEXT = (
    'ИИ в момента не е достъпен, затова мога да отговарям само на въпроси, за които имам '
    'готов отговор — програмата, събитията, новините, точките. Опитайте след малко.'
)
_SAYS_UNKNOWN = re.compile(
    r'не знам|нямам (?:такава |достатъчно )?информация|не намерих|не мога да (?:намеря|отговоря)|няма информация'
    r'|не (?:е|са) (?:посочен|публикуван|уточнен)'
)
# Ready answers that are as good as anything the AI would say, and cost nothing.
_ALWAYS_READY = {'greeting', 'thanks', 'personal_login'}
MAX_ANSWER_TOKENS = 700
HISTORY_TURNS = 6


@dataclass
class AssistantResult:
    answer: str
    sources: list = field(default_factory=list)
    answer_source: str = 'none'   # rule | ai | none
    rule_key: str = ''


def personal_context(user):
    """Short summary of the user's own progress, sent to the AI only for personal questions."""
    from blog.gamification.services import active_missions_for_user, level_state

    profile, _ = UserProfile.objects.get_or_create(user=user)
    state = level_state(profile.gamification_points)
    lines = [f'Потребителско име: {user.username}', f'Точки: {profile.gamification_points}']
    if state.current:
        lines.append(f'Ниво: {state.current.number} „{state.current.title}“')
    if state.next:
        lines.append(f'Следващо ниво: {state.next.number} „{state.next.title}“, остават {state.points_to_next} точки')
    for mission in active_missions_for_user(user):
        goals = ', '.join(f'{req["label"]} {req["current"]}/{req["target"]}' for req in mission['requirements'])
        done = 'изпълнена' if mission['completed_at'] else f'{mission["progress_percent"]}%'
        lines.append(f'Мисия „{mission["title"]}“ ({done}): {goals}')
    badges = [row.badge.title for row in UserBadge.objects.filter(user=user).select_related('badge')[:15]]
    lines.append('Значки: ' + (', '.join(badges) if badges else 'няма'))
    return '\n'.join(lines)


# „[[ИЗТОЧНИК: /events, /post/12]]“: the pages the model says it used.
_USED_PAGES = re.compile(r'\[\[ИЗТОЧНИ\w*:?([^\]]*)\]\]')
_ANY_MARKER = re.compile(r'\[\[[^\]]*\]\]')
_MARKDOWN_TABLE_LINE = re.compile(r'^\s*\|?[\s:|-]*-{3,}[\s:|-]*\|?\s*$')


def plain_text(text):
    """The chat shows plain text: take out the Markdown some models add anyway."""
    lines = []
    # Narrow spaces and unusual hyphens look broken in some fonts.
    text = text.replace('\u202f', ' ').replace('\u2011', '-')
    for line in text.replace('**', '').replace('__', '').replace('`', '').splitlines():
        if _MARKDOWN_TABLE_LINE.match(line):
            continue
        stripped = line.strip()
        if stripped.startswith('|') and stripped.endswith('|'):
            line = ' — '.join(cell.strip() for cell in stripped.strip('|').split('|') if cell.strip())
        line = re.sub(r'^\s*#{1,6}\s+', '', line)
        line = re.sub(r'^(\s*)[-*]\s+', r'\1• ', line)
        lines.append(line.rstrip())
    return re.sub(r'\n{3,}', '\n\n', '\n'.join(lines)).strip()


def _messages(question, history, *, site_facts, found, personal, instructions):
    system = prompts.ASSISTANT_SYSTEM
    if instructions:
        system += f'\n\nУказания от екипа на сайта:\n{instructions}'
    messages = [{'role': 'system', 'content': system}]
    for turn in history[-HISTORY_TURNS:]:
        if turn.get('role') in ('user', 'assistant') and turn.get('content'):
            messages.append({'role': turn['role'], 'content': str(turn['content'])[:1000]})
    parts = [f'ДАННИ ОТ САЙТА:\n{site_facts}']
    if found:
        parts.append(f'НАМЕРЕНО В САЙТА:\n{found}')
    if personal:
        parts.append(f'ЛИЧНИ ДАННИ НА ПИТАЩИЯ:\n{personal}')
    parts.append(f'ВЪПРОС:\n{question}')
    messages.append({'role': 'user', 'content': '\n\n'.join(parts)})
    return messages


def _search_text(question, history):
    """A short follow-up („а кога свършва?“) is searched together with the question before it."""
    if len(question.split()) <= 5:
        earlier = [turn['content'] for turn in history if turn.get('role') == 'user' and turn.get('content')]
        if earlier:
            return f'{str(earlier[-1])[:300]} {question}'
    return question


def _used_sources(text, sources):
    """The pages the model named, as long as they are ones we gave it."""
    named = {address.strip().rstrip('/') for match in _USED_PAGES.findall(text) for address in match.split(',')}
    return [source for source in sources if source['url'].rstrip('/') in named]


def _unique(sources, limit=3):
    seen, result = set(), []
    for source in sources:
        if source['url'] not in seen:
            seen.add(source['url'])
            result.append(source)
    return result[:limit]


def answer_question(question, *, user=None, history=(), site_settings=None, reserve_ai=None, release_ai=None):
    """Answer one question. `reserve_ai`/`release_ai` guard the site-wide daily AI limit."""
    site_settings = site_settings or config.get_site_settings()
    history = list(history)
    ctx = AskContext(question, user=user, history=history, site_settings=site_settings)
    rule = match_admin_rule(question) or match_builtin(ctx)
    ready = AssistantResult(
        rule.text, rule.sources, 'ai' if rule.ai_written else 'rule', rule.key,
    ) if rule is not None else None

    rules_first = site_settings.ai_assistant_mode == SiteSettings.AssistantMode.RULES_FIRST
    if ready is not None and (rules_first or rule.key in _ALWAYS_READY):
        return ready
    if not config.assistant_ai_enabled(site_settings):
        if ready is not None:
            return ready
        log_unanswered(question)
        return AssistantResult(RULES_ONLY_TEXT, [FAQ_SOURCE, CONTACT_SOURCE], 'none')
    if reserve_ai is not None and not reserve_ai():
        return ready or AssistantResult(LIMIT_TEXT, [], 'none', 'daily_limit')

    logged_in = bool(user and user.is_authenticated)
    hits = search(_search_text(question, history))
    found, _ = build_context(hits)
    site_facts, fact_sources, fact_pages = facts.collect(ctx, rule)
    try:
        result = run_chat(
            model=config.assistant_model(site_settings),
            messages=_messages(
                question, history, site_facts=site_facts, found=found,
                personal=personal_context(user) if logged_in and facts.about_own_progress(ctx) else '',
                instructions=site_settings.ai_assistant_instructions.strip(),
            ),
            max_tokens=MAX_ANSWER_TOKENS,
            temperature=0.4,
        )
    except (AIQuotaExceeded, AIUnavailable) as exc:
        if release_ai:
            release_ai()
        if ready is not None:
            return ready
        if isinstance(exc, AIQuotaExceeded):
            return AssistantResult(LIMIT_TEXT, [], 'none', 'daily_limit')
        return AssistantResult(AI_DOWN_TEXT, [], 'none', 'ai_unavailable')

    pages = [*fact_pages, *({'title': hit.title.replace(' (продължение)', ''), 'url': hit.url} for hit in hits if hit.url)]
    used = _used_sources(result.text, pages)
    # An answer without a page behind it may be an „I don't know“ whose marker was forgotten.
    unknown = prompts.UNKNOWN_MARKER in result.text or not used
    off_topic = prompts.OFF_TOPIC_MARKER in result.text
    text = fix_weekdays(plain_text(_ANY_MARKER.sub('', result.text)), ctx.today)
    if off_topic and text:
        return AssistantResult(text, [], 'ai')
    # Models sometimes add the marker to a good answer; trust it only with a real "I don't know".
    if unknown and (not text or _SAYS_UNKNOWN.search(text.lower())):
        log_unanswered(question)
        return AssistantResult(text or NO_ANSWER_TEXT, [CONTACT_SOURCE], 'ai' if text else 'none')
    if not text:
        return ready or AssistantResult(NO_ANSWER_TEXT, [FAQ_SOURCE, CONTACT_SOURCE], 'none')
    return AssistantResult(text, _unique(used or fact_sources), 'ai')

"""Sends requests to the AI providers set in the admin (AIProvider, AIModel).

Three kinds are supported: Cloudflare Workers AI, every provider with an
OpenAI-compatible API, and Anthropic. Nothing else in the site talks to them
directly: callers use run_chat() and handle AIUnavailable and AIQuotaExceeded.
"""

import logging
import re
from dataclasses import dataclass, field
from datetime import timedelta

import requests
from django.conf import settings
from django.utils import timezone

from blog.models import AIModel, AIProvider

logger = logging.getLogger(__name__)

# Cloudflare answers with one of these error codes when the free daily
# allocation of neurons is used up.
QUOTA_ERROR_CODES = {3036, 4006}
# Reasoning models count their thinking in the token limit; without extra room
# they stop before the answer.
THINKING_ROOM = 1200
_THINKING = re.compile(r'<think>.*?</think>', re.DOTALL)


class AIError(Exception):
    """Base class for every AI failure. Callers must never let it break a page."""


class AIUnavailable(AIError):
    """No key, no network, an error from the provider or an empty answer."""


class AIQuotaExceeded(AIError):
    """The limit of the provider (daily, per minute or paid credit) is reached."""


@dataclass
class AIResult:
    text: str
    model: str
    usage: dict = field(default_factory=dict)


def model_name(model):
    """The provider's name of a model, to store next to a result."""
    return model.model_id if isinstance(model, AIModel) else str(model or '')


def cloudflare_provider():
    """The Cloudflare provider from the admin; also used for the embeddings."""
    return AIProvider.objects.filter(kind=AIProvider.Kind.CLOUDFLARE).order_by('-is_active', 'pk').first()


def _remember(provider, error=''):
    """Keep when the provider last worked or failed, for „Състояние на системата“."""
    now = timezone.now()
    if error:
        AIProvider.objects.filter(pk=provider.pk).update(last_error_at=now, last_error=error[:300])
    elif provider.last_success_at is None or now - provider.last_success_at > timedelta(minutes=1):
        provider.last_success_at = now
        AIProvider.objects.filter(pk=provider.pk).update(last_success_at=now)


def _post_json(provider, url, body, headers):
    """POST and return (status code, parsed body). Redirects are not followed: they could carry the key away."""
    try:
        response = requests.post(
            url, json=body, headers=headers, allow_redirects=False,
            timeout=(5, settings.AI_REQUEST_TIMEOUT_SECONDS),
        )
    except requests.RequestException as exc:
        raise AIUnavailable(f'Няма връзка с {provider}.') from exc
    try:
        payload = response.json()
    except ValueError:
        payload = {}
    return response.status_code, payload if isinstance(payload, dict) else {}


def _http_error(provider, status):
    if status in (401, 403):
        return AIUnavailable(f'{provider} не приема ключа или няма достъп до модела (HTTP {status}).')
    if status == 404:
        return AIUnavailable(f'{provider} няма такъв модел или адресът на API е грешен (HTTP 404).')
    return AIUnavailable(f'{provider} върна грешка (HTTP {status}).')


# --- Cloudflare ------------------------------------------------------------------

def _model_options(model_id, max_tokens):
    """Request differences between model families, found while testing them."""
    if 'gemma-4' in model_id or 'qwen3' in model_id:
        # Without this they spend the whole budget "thinking" in English.
        return {'max_completion_tokens': max_tokens, 'chat_template_kwargs': {'enable_thinking': False}}
    if 'gpt-oss' in model_id:
        return {'max_completion_tokens': max_tokens + THINKING_ROOM, 'reasoning_effort': 'low'}
    return {'max_tokens': max_tokens}


def extract_text(result):
    """Models answer either with {'response': ...} or in the OpenAI format."""
    if not isinstance(result, dict):
        return ''
    text = result.get('response')
    if not isinstance(text, str):
        choices = result.get('choices') or []
        choice = choices[0] if choices and isinstance(choices[0], dict) else {}
        text = (choice.get('message') or {}).get('content') or choice.get('text')
    return _THINKING.sub('', text).strip() if isinstance(text, str) else ''


def _error_codes(payload):
    errors = payload.get('errors')
    return {
        item['code'] for item in (errors if isinstance(errors, list) else [])
        if isinstance(item, dict) and isinstance(item.get('code'), int)
    }


def _cloudflare(provider, model_id, body):
    url = f'{settings.AI_API_BASE_URL}/accounts/{provider.cloudflare_account}/ai/run/{model_id}'
    status, payload = _post_json(provider, url, body, {'Authorization': f'Bearer {provider.api_key}'})
    codes = _error_codes(payload)
    if status == 429 or codes & QUOTA_ERROR_CODES:
        raise AIQuotaExceeded('Безплатният лимит на Cloudflare за днес е изчерпан. Нулира се в 02:00 (през лятото в 03:00).')
    if status >= 300 or not payload.get('success', False):
        logger.warning('Workers AI request failed: status=%s codes=%s model=%s', status, sorted(codes), model_id)
        raise _http_error(provider, status)
    return payload.get('result') or {}


def _cloudflare_chat(provider, model_id, messages, max_tokens, temperature):
    result = _cloudflare(provider, model_id, {
        'messages': messages, 'temperature': temperature, **_model_options(model_id, max_tokens),
    })
    return extract_text(result), result.get('usage')


# --- OpenAI-compatible -----------------------------------------------------------

def _openai_chat(provider, model_id, messages, max_tokens, temperature):
    url = f'{provider.base_url.rstrip("/")}/chat/completions'
    headers = {'Authorization': f'Bearer {provider.api_key}'}
    body = {
        'model': model_id, 'messages': messages, 'temperature': temperature, **_model_options(model_id, max_tokens),
    }
    for _attempt in range(3):
        status, payload = _post_json(provider, url, body, headers)
        if status not in (400, 422):
            break
        # Providers and models differ in what they accept: change what was refused and ask again.
        complaint = str(payload.get('error') or payload)
        if 'max_completion_tokens' in complaint and 'max_tokens' in body:
            body['max_completion_tokens'] = body.pop('max_tokens') + THINKING_ROOM
        elif 'temperature' in complaint and 'temperature' in body:
            del body['temperature']
        elif 'reasoning_effort' in complaint and 'reasoning_effort' in body:
            del body['reasoning_effort']
        elif 'chat_template_kwargs' in complaint and 'chat_template_kwargs' in body:
            del body['chat_template_kwargs']
            body['max_completion_tokens'] += THINKING_ROOM
        else:
            break
    if status in (402, 429):
        raise AIQuotaExceeded(f'Лимитът или кредитът при {provider} е изчерпан.')
    if status >= 300:
        logger.warning('AI request failed: provider=%s status=%s model=%s', provider.pk, status, model_id)
        raise _http_error(provider, status)
    return extract_text(payload), payload.get('usage')


# --- Anthropic -------------------------------------------------------------------

def _anthropic_chat(provider, model_id, messages, max_tokens, temperature):
    import anthropic

    system = '\n\n'.join(item['content'] for item in messages if item['role'] == 'system')
    turns = [item for item in messages if item['role'] != 'system']
    while turns and turns[0]['role'] != 'user':
        turns.pop(0)
    client = anthropic.Anthropic(
        api_key=provider.api_key, timeout=settings.AI_REQUEST_TIMEOUT_SECONDS, max_retries=1,
    )
    try:
        # No temperature: the current Claude models refuse it. Low effort: these are short tasks.
        response = client.messages.create(
            model=model_id, max_tokens=max_tokens + THINKING_ROOM, system=system, messages=turns,
            output_config={'effort': 'low'},
        )
    except anthropic.RateLimitError as exc:
        raise AIQuotaExceeded(f'Лимитът при {provider} е достигнат.') from exc
    except anthropic.APIStatusError as exc:
        if 'credit balance' in str(exc):
            raise AIQuotaExceeded(f'Кредитът при {provider} е изчерпан.') from exc
        logger.warning('AI request failed: provider=%s status=%s model=%s', provider.pk, exc.status_code, model_id)
        raise _http_error(provider, exc.status_code) from exc
    except anthropic.APIError as exc:
        raise AIUnavailable(f'Няма връзка с {provider}.') from exc
    if response.stop_reason == 'refusal':
        raise AIUnavailable('Моделът отказа да отговори на този текст.')
    text = ''.join(block.text for block in response.content if block.type == 'text').strip()
    return text, {'prompt_tokens': response.usage.input_tokens, 'completion_tokens': response.usage.output_tokens}


_SENDERS = {
    AIProvider.Kind.CLOUDFLARE: _cloudflare_chat,
    AIProvider.Kind.OPENAI: _openai_chat,
    AIProvider.Kind.ANTHROPIC: _anthropic_chat,
}


def run_chat(*, model, messages, max_tokens=400, temperature=0.3, even_if_off=False):
    """Send a chat request and return the answer text.

    `model` is an AIModel from the admin. Raises AIUnavailable or
    AIQuotaExceeded; never returns an empty text.
    """
    if not isinstance(model, AIModel):
        raise AIUnavailable('Няма избран ИИ модел.')
    provider = model.provider
    if not provider.is_configured or not (provider.is_active or even_if_off):
        raise AIUnavailable(f'{provider} не е включен или няма ключ.')
    # Never log the messages: they can contain text written by students.
    try:
        text, usage = _SENDERS[provider.kind](provider, model.model_id, messages, max_tokens, temperature)
        if not text:
            raise AIUnavailable('Моделът върна празен отговор.')
    except AIError as exc:
        _remember(provider, str(exc))
        raise
    _remember(provider)
    return AIResult(text=text, model=model.model_id, usage=usage if isinstance(usage, dict) else {})


# --- Embeddings ------------------------------------------------------------------

EMBEDDING_MODEL = '@cf/baai/bge-m3'  # multilingual, 1024 dimensions, ~1075 neurons / 1M tokens


def run_embeddings(texts, model=EMBEDDING_MODEL):
    """Return one vector (list of floats) per text, in the same order.

    Always Cloudflare: vectors of different models cannot be compared. Without
    it the assistant searches by words only.
    """
    texts = [str(text)[:6000] for text in texts]
    if not texts:
        return []
    provider = cloudflare_provider()
    if provider is None or not provider.is_ready:
        raise AIUnavailable('Cloudflare не е включен.')
    result = _cloudflare(provider, model, {'text': texts})
    vectors = result.get('data') if isinstance(result, dict) else None
    if not isinstance(vectors, list) or len(vectors) != len(texts):
        raise AIUnavailable('Cloudflare върна неочакван отговор при търсенето по смисъл.')
    return vectors

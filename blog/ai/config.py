"""Which AI features are switched on and which model each one uses.

A feature runs only when the main admin switch, its own switch and a model
with a working provider are all present.
"""

from blog.models import AIModel, SiteSettings

from .models_catalog import DEFAULT_ASSISTANT_MODEL, DEFAULT_PUBLIC_MODEL, DEFAULT_STUDENT_TEXT_MODEL

SUMMARIES = 'summaries'
MODERATION = 'moderation'
ASSISTANT = 'assistant'
POLLS = 'polls'


def get_site_settings():
    site_settings, _ = SiteSettings.objects.get_or_create(pk=1)
    return site_settings


def default_model(model_id):
    """The recommended model, used while the choice in the admin is empty."""
    return AIModel.objects.filter(model_id=model_id).select_related('provider').first()


def public_model(site_settings=None):
    """Model for public content: summaries, polls, the MON calendar."""
    site_settings = site_settings or get_site_settings()
    return site_settings.ai_public_model or default_model(DEFAULT_PUBLIC_MODEL)


def student_text_model(site_settings=None):
    """Model that reads text written by students: moderation and rule drafts."""
    site_settings = site_settings or get_site_settings()
    return site_settings.ai_student_model or default_model(DEFAULT_STUDENT_TEXT_MODEL)


def assistant_model(site_settings=None):
    """Model that answers the visitors."""
    site_settings = site_settings or get_site_settings()
    return site_settings.ai_assistant_model or default_model(DEFAULT_ASSISTANT_MODEL)


def model_ready(model, *, student_text=False):
    """The provider is on, has a key and may receive this kind of text."""
    if model is None or not model.is_ready:
        return False
    return model.provider.student_text_allowed or not student_text


# feature: (switch in SiteSettings, its model, does it read text from students)
_FEATURES = {
    SUMMARIES: ('enable_ai_summaries', public_model, False),
    MODERATION: ('enable_ai_moderation', student_text_model, True),
    ASSISTANT: ('enable_ai_assistant', assistant_model, True),
    POLLS: ('enable_ai_poll_drafts', public_model, False),
}


def ai_feature_enabled(feature, site_settings=None):
    """The feature may call its provider: switches on, key present."""
    if feature not in _FEATURES:
        raise ValueError(f'Unknown AI feature: {feature}')
    switch, get_model, student_text = _FEATURES[feature]
    site_settings = site_settings or get_site_settings()
    return bool(
        site_settings.enable_ai
        and getattr(site_settings, switch)
        and model_ready(get_model(site_settings), student_text=student_text)
    )


def rule_drafts_ready(site_settings):
    return model_ready(student_text_model(site_settings), student_text=True)


def assistant_visible(site_settings=None):
    """The assistant is shown. It answers from its rules even without AI."""
    site_settings = site_settings or get_site_settings()
    return bool(site_settings.enable_ai and site_settings.enable_ai_assistant)


def assistant_ai_enabled(site_settings=None):
    """The assistant may ask the AI model."""
    site_settings = site_settings or get_site_settings()
    return bool(site_settings.ai_assistant_use_ai and ai_feature_enabled(ASSISTANT, site_settings))

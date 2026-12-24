"""The model the site uses for a task when nothing is chosen in the admin.

All three run on the free plan of Cloudflare. Other models and providers are
added in the admin („ИИ доставчици и модели“).
"""

GEMMA_4 = '@cf/google/gemma-4-26b-a4b-it'
MISTRAL_SMALL = '@cf/mistralai/mistral-small-3.1-24b-instruct'
GPT_OSS_120B = '@cf/openai/gpt-oss-120b'

DEFAULT_PUBLIC_MODEL = GEMMA_4
DEFAULT_STUDENT_TEXT_MODEL = MISTRAL_SMALL
DEFAULT_ASSISTANT_MODEL = GPT_OSS_120B

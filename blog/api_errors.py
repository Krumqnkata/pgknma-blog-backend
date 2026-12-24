"""The errors of the site API, in words people understand.

Most texts come translated from locale/bg. Here are the ones a translation
cannot fix, because REST Framework builds them in English.
"""

import math

from django.http import Http404
from rest_framework.exceptions import NotFound, Throttled
from rest_framework.views import exception_handler as default_handler


def _count(number, one, many):
    return f'{number} {one if number == 1 else many}'


def wait_text(seconds):
    """„след 40 секунди“, „след 5 минути“, „след 3 часа“."""
    seconds = max(1, math.ceil(seconds))
    if seconds < 90:
        return 'след ' + _count(seconds, 'секунда', 'секунди')
    if seconds < 90 * 60:
        return 'след ' + _count(math.ceil(seconds / 60), 'минута', 'минути')
    return 'след ' + _count(math.ceil(seconds / 3600), 'час', 'часа')


def exception_handler(exc, context):
    if isinstance(exc, Http404):
        exc = NotFound()  # Django's own text is „No Posts matches the given query.“
    response = default_handler(exc, context)
    if response is not None and isinstance(exc, Throttled):
        when = wait_text(exc.wait) if exc.wait else 'след малко'
        response.data = {'detail': f'Твърде много опити за кратко време. Опитайте пак {when}.'}
    return response

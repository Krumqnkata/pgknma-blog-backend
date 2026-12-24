from django.core.management.base import BaseCommand

from blog.videos import delete_unused, process_queue


class Command(BaseCommand):
    help = (
        'Обработва качените видеа: прави по-лека версия за сайта и изтрива оригинала. '
        'Пуска се сама след качване; таймерът за ИИ задачи довършва прекъснатото.'
    )

    def handle(self, *args, **options):
        done = process_queue()
        deleted = delete_unused()
        self.stdout.write(f'Видеа: обработени {done}, изтрити неизползвани {deleted}.')

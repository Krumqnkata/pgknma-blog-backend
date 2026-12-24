from django.conf import settings
from django.core.management.base import BaseCommand
from django.utils import timezone

from blog.ai import config
from blog.ai.client import AIQuotaExceeded
from blog.ai.knowledge_index import sync_knowledge
from blog.ai.polls import run_weekly_poll_tasks
from blog.ai.rule_drafts import run_rule_drafts
from blog.ai.moderation import CHECKED_MODELS, check_pending_content, pending_objects
from blog.ai.summaries import post_needs_summary, public_posts_needing_summary, summarize_pending_posts
from blog.models import PostVideo
from blog.school_calendar import run_school_calendar
from blog.videos import delete_unused, process_queue

# videos first: normally there are none, it only finishes what an interrupted
# process_videos left behind. Then polls and calendar: their automatic
# publishing needs no AI and must not wait behind a used-up quota.
# rule_drafts last: it searches the fresh index.
TASKS = ('videos', 'polls', 'calendar', 'summaries', 'moderation', 'knowledge', 'rule_drafts')


class Command(BaseCommand):
    help = (
        'Прави ИИ резюметата на статиите, ИИ проверката на ново съдържание и '
        'обновява знанията на ИИ асистента. Подготвя ИИ черновите за седмичната '
        'анкета (от четвъртък) и пуска избраната в понеделник. Добавя празниците и '
        'ваканциите от МОН в „Събития“ и пише чернови на правила за асистента. '
        'Пуска се от systemd таймер на всеки 5 минути.'
    )

    def add_arguments(self, parser):
        parser.add_argument(
            '--only',
            choices=TASKS,
            help='Изпълни само една задача.',
        )
        parser.add_argument(
            '--limit',
            type=int,
            default=settings.AI_BATCH_SIZE,
            help='Максимален брой обработени записи от всеки вид (резюмета и проверки).',
        )
        parser.add_argument(
            '--dry-run',
            action='store_true',
            help='Само показва колко записа чакат, без да вика ИИ.',
        )

    def handle(self, *args, **options):
        site_settings = config.get_site_settings()
        if not options['dry_run']:
            # Shown in „Състояние на системата“ on the admin start page.
            type(site_settings).objects.filter(pk=site_settings.pk).update(ai_tasks_last_run_at=timezone.now())
        limit = max(1, options['limit'])
        tasks = [options['only']] if options['only'] else list(TASKS)

        for task in tasks:
            if task == 'videos':
                if options['dry_run']:
                    waiting = PostVideo.objects.filter(status=PostVideo.Status.QUEUED).count()
                    self.stdout.write(f'videos: чакащи {waiting}.')
                    continue
                self.stdout.write(f'videos: обработени {process_queue()}, изтрити неизползвани {delete_unused()}.')
                continue
            if task == 'polls':
                if options['dry_run']:
                    self.stdout.write('polls: черновите се правят от четвъртък, публикуването е в понеделник.')
                    continue
                try:
                    report = run_weekly_poll_tasks(site_settings)
                except AIQuotaExceeded:
                    self._quota_warning()
                    return
                published = report['published']
                self.stdout.write(
                    'polls: нови чернови {created}, неуспешни {failed}{published}.'.format(
                        created=report['created'],
                        failed=report['failed'],
                        published=f', публикувана „{published.title}“' if published else '',
                    )
                )
                continue
            if task == 'calendar':
                if options['dry_run']:
                    self.stdout.write('calendar: празниците се добавят при всяко пускане, МОН се проверява веднъж дневно.')
                    continue
                try:
                    report = run_school_calendar(site_settings, force=options['only'] == 'calendar')
                except AIQuotaExceeded:
                    self._quota_warning()
                    return
                imported = report['imported']
                self.stdout.write(
                    'calendar: нови празници {holidays}, нови отбелязвани дни {observances}{imported}{published}.'.format(
                        holidays=report['holidays'],
                        observances=report['observances'],
                        imported=f', нов график на МОН {imported.school_year} ({imported.get_status_display()})' if imported else '',
                        published=f', публикувани автоматично {len(report["published"])}' if report['published'] else '',
                    )
                )
                continue
            if task == 'rule_drafts':
                if options['dry_run']:
                    self.stdout.write('rule_drafts: черновите се правят за въпросите без отговор.')
                    continue
                try:
                    report = run_rule_drafts(site_settings)
                except AIQuotaExceeded:
                    self._quota_warning()
                    return
                self.stdout.write(
                    'rule_drafts: проверени въпроси {checked}, нови чернови {drafts}, пуснати автоматично {published}.'.format(**report)
                )
                continue
            if task == 'knowledge':
                if not config.assistant_visible(site_settings):
                    self.stdout.write('knowledge: асистентът е изключен в админа.')
                    continue
                if options['dry_run']:
                    self.stdout.write('knowledge: знанията се обновяват при всяко пускане.')
                    continue
                try:
                    stats = sync_knowledge(
                        embed=config.assistant_ai_enabled(site_settings),
                        site_settings=site_settings,
                    )
                except AIQuotaExceeded:
                    self._quota_warning()
                    return
                self.stdout.write(
                    'knowledge: нови {created}, променени {updated}, изтрити {deleted}, embeddings {embedded}.'.format(**stats)
                )
                continue

            feature = config.SUMMARIES if task == 'summaries' else config.MODERATION
            if not config.ai_feature_enabled(feature, site_settings):
                self.stdout.write(f'{task}: изключено (копче в админа или липсващи ключове).')
                continue
            if options['dry_run']:
                self.stdout.write(f'{task}: чакащи записи — {self._pending_count(task)}.')
                continue
            try:
                if task == 'summaries':
                    done, failed = summarize_pending_posts(limit)
                    self.stdout.write(f'summaries: готови {done}, неуспешни {failed}.')
                else:
                    checked, flagged = check_pending_content(limit)
                    self.stdout.write(f'moderation: проверени {checked}, маркирани {flagged}.')
            except AIQuotaExceeded:
                self._quota_warning()
                return

    def _quota_warning(self):
        self.stdout.write(self.style.WARNING(
            'Лимитът на ИИ доставчика е изчерпан. Опитва пак при следващите пускания '
            '(безплатният лимит на Cloudflare се подновява в 00:00 UTC).'
        ))

    def _pending_count(self, task):
        if task == 'summaries':
            return sum(1 for post in public_posts_needing_summary().iterator() if post_needs_summary(post))
        return sum(pending_objects(model, date_field).count() for model, date_field, _ in CHECKED_MODELS)

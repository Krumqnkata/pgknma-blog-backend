from django.db import migrations

# (title, description, category, rule fields)
OBSERVANCES = [
    # IT and programming
    ('Ден на безопасния интернет',
     'Международен ден за по-безопасен и по-отговорен интернет, отбелязван и в българските училища.',
     'Academic', {'rule': 'nth_weekday', 'month': 2, 'weekday': 1, 'nth': 2}),
    ('Ден на числото π',
     '14 март (3.14) — денят на математиката и на числото π.',
     'Academic', {'rule': 'fixed', 'month': 3, 'day': 14}),
    ('Международен ден на момичетата в ИКТ',
     'Ден, който насърчава момичетата да учат и да работят в информационните и комуникационните технологии.',
     'Academic', {'rule': 'nth_weekday', 'month': 4, 'weekday': 3, 'nth': 4}),
    ('Ден на програмиста',
     'Отбелязва се на 256-ия ден от годината (256 = 2⁸): 13 септември, а във високосна година — 12 септември.',
     'Academic', {'rule': 'day_of_year', 'day_of_year': 256}),
    ('Рожден ден на Джон Атанасов',
     'Джон Атанасов (1903–1995), американски физик с български произход, е един от създателите на първия '
     'електронен цифров компютър.',
     'Academic', {'rule': 'fixed', 'month': 10, 'day': 4}),
    ('Ден на Ада Лъвлейс',
     'Ден на жените в науката, технологиите, инженерството и математиката, кръстен на Ада Лъвлейс — '
     'авторката на първата компютърна програма.',
     'Academic', {'rule': 'nth_weekday', 'month': 10, 'weekday': 1, 'nth': 2}),
    ('Европейска седмица на програмирането (EU Code Week)',
     'Седмици с уроци и събития по програмиране в цяла Европа. Точните дати се обявяват всяка година на '
     'https://codeweek.eu — ако се различават, поправете събитието.',
     'Academic', {'rule': 'nth_weekday', 'month': 10, 'weekday': 5, 'nth': 2, 'duration_days': 16}),
    ('Hour of Code — Седмица на компютърните науки',
     'Световна седмица, в която всеки опитва „един час програмиране“. Отбелязва се около 9 декември — '
     'рождения ден на Грейс Хопър.',
     'Academic', {'rule': 'week_of', 'month': 12, 'day': 9, 'duration_days': 7}),
    # School and Bulgarian days
    ('Годишнина от гибелта на Васил Левски',
     'На 19 февруари се почита паметта на Апостола на свободата Васил Левски.',
     'Community', {'rule': 'fixed', 'month': 2, 'day': 19}),
    ('Баба Марта',
     'Ден на мартениците — пожелание за здраве и пролет.',
     'Community', {'rule': 'fixed', 'month': 3, 'day': 1}),
    ('Ден на Ботев и на загиналите за свободата на България',
     'На 2 юни в 12:00 часа сирените звучат една минута в памет на Христо Ботев и на загиналите за свободата на България.',
     'Community', {'rule': 'fixed', 'month': 6, 'day': 2}),
    ('Първи учебен ден',
     'Началото на учебната година. Ако 15 септември е в събота или неделя, учебната година започва в понеделник.',
     'Academic', {'rule': 'fixed', 'month': 9, 'day': 15, 'move_off_weekend': True}),
    ('Световен ден на учителя',
     'Ден на благодарност към учителите.',
     'Community', {'rule': 'fixed', 'month': 10, 'day': 5}),
]


def seed(apps, schema_editor):
    observance_model = apps.get_model('blog', 'CalendarObservance')
    for title, description, category, rule in OBSERVANCES:
        if observance_model.objects.filter(title=title).exists():
            continue
        observance_model.objects.create(title=title, description=description, category=category, **rule)


class Migration(migrations.Migration):

    dependencies = [
        ('blog', '0091_calendar_observances'),
    ]

    operations = [
        migrations.RunPython(seed, migrations.RunPython.noop),
    ]

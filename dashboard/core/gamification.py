import datetime
from django.db.models import Sum
from django.utils import timezone

from .models import (
    CATEGORY_DISTRACTING,
    DailyPriority,
    DEFAULT_GLOBAL_LIMIT_MINUTES,
    FocusSession,
    SiteLimit,
    UsageLog,
    UserProfile,
    UserSettings,
    classify_domain,
)


def get_rank_title(level: int) -> str:
    """Return progression rank label derived from earned user level."""
    lvl = max(1, int(level or 1))
    if lvl >= 5:
        return 'Focus Adept'
    if lvl >= 3:
        return 'Attention Architect'
    if lvl == 2:
        return 'Habit Builder'
    return 'Focus Novice'


def _day_exceeded_limits(day_logs, user, limits_dict, global_limit_sec):
    """Return True if any domain log on a day exceeded its configured limit."""
    for log in day_logs:
        if isinstance(log, dict):
            domain = log['website_url']
            secs = log['time_spent_seconds']
        else:
            domain = log.website_url
            secs = log.time_spent_seconds

        cat = classify_domain(domain, user=user)
        site_limit = limits_dict.get(domain)
        if site_limit is not None and secs > site_limit:
            return True
        if site_limit is None and cat == CATEGORY_DISTRACTING and secs > global_limit_sec:
            return True
    return False


def compute_streak_and_grove(user, settings_obj=None, today=None):
    """
    Compute strict clean-day streak and 30-day Green Grove status strictly from UsageLog rows.
    """
    today = today or timezone.localdate()
    if settings_obj is None:
        settings_obj, _ = UserSettings.objects.get_or_create(user=user)

    user_logs = UsageLog.objects.filter(user=user)
    limits_dict = {
        lim.domain: lim.daily_limit_minutes * 60
        for lim in SiteLimit.objects.filter(user=user, enabled=True)
    }
    global_limit_sec = (settings_obj.daily_limit_minutes or DEFAULT_GLOBAL_LIMIT_MINUTES) * 60

    streak = 0
    check_date = today - datetime.timedelta(days=1)
    while True:
        day_logs = list(user_logs.filter(date=check_date))
        if not day_logs:
            break
        if _day_exceeded_limits(day_logs, user, limits_dict, global_limit_sec):
            break
        streak += 1
        check_date -= datetime.timedelta(days=1)

    today_logs = list(user_logs.filter(date=today))
    today_total = sum(l.time_spent_seconds for l in today_logs)
    if today_logs and not _day_exceeded_limits(today_logs, user, limits_dict, global_limit_sec) and today_total > 0:
        streak += 1

    if settings_obj.streak_days != streak:
        settings_obj.streak_days = streak
        settings_obj.save(update_fields=['streak_days'])

    grove_start_date = today - datetime.timedelta(days=29)
    grove_logs_qs = (
        user_logs
        .filter(date__gte=grove_start_date, date__lte=today)
        .values('date', 'website_url', 'time_spent_seconds')
    )
    grove_logs_by_date = {}
    for row in grove_logs_qs:
        d_str = row['date'].isoformat()
        grove_logs_by_date.setdefault(d_str, []).append(row)

    grove_days = []
    total_trees_grown = 0
    for i in range(29, -1, -1):
        d_obj = today - datetime.timedelta(days=i)
        d_str = d_obj.isoformat()
        day_logs = grove_logs_by_date.get(d_str, [])

        if not day_logs:
            grove_days.append({
                'date': d_str,
                'status': 'empty',
                'day_name': d_obj.strftime('%a'),
                'day_num': d_obj.day,
                'formatted_date': d_obj.strftime('%b %d'),
                'total_seconds': 0,
            })
            continue

        day_total_sec = sum(row['time_spent_seconds'] for row in day_logs)
        day_exceeded = _day_exceeded_limits(day_logs, user, limits_dict, global_limit_sec)
        if not day_exceeded and day_total_sec > 0:
            grove_days.append({
                'date': d_str,
                'status': 'grown',
                'day_name': d_obj.strftime('%a'),
                'day_num': d_obj.day,
                'formatted_date': d_obj.strftime('%b %d'),
                'total_seconds': day_total_sec,
            })
            total_trees_grown += 1
        elif day_exceeded:
            grove_days.append({
                'date': d_str,
                'status': 'withered',
                'day_name': d_obj.strftime('%a'),
                'day_num': d_obj.day,
                'formatted_date': d_obj.strftime('%b %d'),
                'total_seconds': day_total_sec,
            })
        else:
            grove_days.append({
                'date': d_str,
                'status': 'empty',
                'day_name': d_obj.strftime('%a'),
                'day_num': d_obj.day,
                'formatted_date': d_obj.strftime('%b %d'),
                'total_seconds': day_total_sec,
            })

    return {
        'streak': streak,
        'grove_days': grove_days,
        'total_trees_grown': total_trees_grown,
    }


def recalculate_user_gamification(user, streak_override=None, total_grown_override=None):
    """
    Dynamically calculate XP, level, rank, and badge unlocks from real user activity:
      - Completed FocusSession duration minutes (+1 XP / focus minute)
      - Completed DailyPriority items (+15 XP / completed task)
      - Grown / clean-limit tracked days (+20 XP / grown day in last 30d)
    """
    profile, _ = UserProfile.objects.get_or_create(user=user)
    settings_obj, _ = UserSettings.objects.get_or_create(user=user)

    if streak_override is None or total_grown_override is None:
        discipline = compute_streak_and_grove(user, settings_obj=settings_obj)
        streak = discipline['streak']
        total_grown = discipline['total_trees_grown']
    else:
        streak = int(streak_override or 0)
        total_grown = int(total_grown_override or 0)

    sessions_qs = FocusSession.objects.filter(user=user, completed=True)
    completed_sessions_count = sessions_qs.count()
    total_focus_minutes = sessions_qs.aggregate(total=Sum('duration_minutes'))['total'] or 0
    completed_priorities_count = DailyPriority.objects.filter(user=user, is_completed=True).count()

    total_xp = int(total_focus_minutes + (completed_priorities_count * 15) + (total_grown * 20))
    level = 1 + (total_xp // 100)
    xp_progress = total_xp % 100
    rank = get_rank_title(level)

    has_first_focus = completed_sessions_count >= 1
    has_priority_pro = completed_priorities_count >= 3
    has_iron_will = (total_grown >= 1 or streak >= 1)
    has_deep_worker = total_focus_minutes >= 120
    has_zen_master = streak >= 10

    changed_fields = []
    desired = {
        'xp': total_xp,
        'level': level,
        'has_first_focus': has_first_focus,
        'has_priority_pro': has_priority_pro,
        'has_iron_will': has_iron_will,
        'has_deep_worker': has_deep_worker,
        'has_zen_master': has_zen_master,
    }
    for field, val in desired.items():
        if getattr(profile, field) != val:
            setattr(profile, field, val)
            changed_fields.append(field)
    if changed_fields:
        profile.save(update_fields=changed_fields)

    badges = [
        {
            'key': 'first_focus',
            'title': 'First Focus',
            'short_rule': '1 Session',
            'criteria': 'Complete 1 focus session',
            'unlocked': has_first_focus,
            'current': min(completed_sessions_count, 1),
            'target': 1,
            'unit': 'session',
        },
        {
            'key': 'priority_pro',
            'title': 'Priority Pro',
            'short_rule': '3 Priorities',
            'criteria': 'Complete 3 daily priorities',
            'unlocked': has_priority_pro,
            'current': min(completed_priorities_count, 3),
            'target': 3,
            'unit': 'tasks',
        },
        {
            'key': 'iron_will',
            'title': 'Iron Will',
            'short_rule': '1 Clean Day',
            'criteria': 'Stay within site limits for 1 tracked day',
            'unlocked': has_iron_will,
            'current': min(max(total_grown, streak), 1),
            'target': 1,
            'unit': 'day',
        },
        {
            'key': 'deep_worker',
            'title': 'Deep Worker',
            'short_rule': '2h Focus',
            'criteria': 'Log 120 minutes of focus sessions',
            'unlocked': has_deep_worker,
            'current': min(total_focus_minutes, 120),
            'target': 120,
            'unit': 'min',
        },
        {
            'key': 'zen_master',
            'title': 'Zen Master',
            'short_rule': '10d Streak',
            'criteria': 'Maintain a 10-day clean streak',
            'unlocked': has_zen_master,
            'current': min(streak, 10),
            'target': 10,
            'unit': 'days',
        },
    ]

    return {
        'level': level,
        'xp': total_xp,
        'xp_progress': xp_progress,
        'xp_to_next_level': 100 - xp_progress,
        'rank': rank,
        'streak': streak,
        'completed_sessions_count': completed_sessions_count,
        'total_focus_minutes': total_focus_minutes,
        'completed_priorities_count': completed_priorities_count,
        'has_first_focus': has_first_focus,
        'has_priority_pro': has_priority_pro,
        'has_iron_will': has_iron_will,
        'has_deep_worker': has_deep_worker,
        'has_zen_master': has_zen_master,
        'badges': badges,
    }

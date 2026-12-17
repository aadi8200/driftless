import datetime
import json
import logging
import os
import re
from google.auth.transport import requests as google_requests
from google.oauth2 import id_token as google_id_token
from django.conf import settings
from django.contrib.auth import authenticate, login, logout
from django.contrib.auth.decorators import login_required
from django.contrib.auth.models import User
from django.core.mail import send_mail
from django.core.validators import EmailValidator, ValidationError
from django.db.models import Sum, Max, Case, When, Value, IntegerField
from django.http import JsonResponse
from django.shortcuts import render, redirect
from django.utils import timezone
from rest_framework import status
from rest_framework.authtoken.models import Token
from rest_framework.decorators import api_view, permission_classes, throttle_classes, authentication_classes
from rest_framework.permissions import AllowAny, IsAuthenticated
from rest_framework.response import Response
from rest_framework.throttling import UserRateThrottle

from .gamification import (
    compute_streak_and_grove,
    get_rank_title,
    recalculate_user_gamification,
)
from .models import (
    UsageLog,
    UserSettings,
    UserProfile,
    PERSONA_CHOICES,
    SiteLimit,
    CategoryOverride,
    FocusSession,
    DailyPriority,
    DEFAULT_GLOBAL_LIMIT_MINUTES,
    get_default_limit_for_domain,
    classify_domain,
    clean_domain,
    CATEGORY_PRODUCTIVE,
    CATEGORY_DISTRACTING,
    CATEGORY_OTHERS,
    CATEGORY_PRODUCTIVITY,
    CATEGORY_SOCIAL,
    CATEGORY_ENTERTAINMENT,
    CATEGORY_OTHER
)
from .serializers import (
    RegisterSerializer,
    UsageLogSerializer,
    UserSettingsSerializer,
    SiteLimitSerializer,
    CategoryOverrideSerializer,
    FocusSessionSerializer,
    DailyPrioritySerializer,
    apply_persona_defaults
)


class SyncRateThrottle(UserRateThrottle):
    rate = '120/min'


# ─────────────────────────────────────────────────────────────────────────────
# PAGE VIEWS
# ─────────────────────────────────────────────────────────────────────────────

def landing_page(request):
    """Serves the public DRIFTLESS landing page with hero video and overview."""
    if 'next' in request.GET:
        from urllib.parse import urlencode
        return redirect(f"/auth/?{urlencode({'next': request.GET['next']})}")
    return render(request, 'landing.html')


def privacy_page(request):
    """Serves the public Driftless Privacy Policy (/privacy and /privacy/) for Google OAuth compliance."""
    support_email = (
        getattr(settings, 'SUPPORT_EMAIL', '')
        or getattr(settings, 'EMAIL_HOST_USER', '')
        or os.environ.get('SUPPORT_EMAIL', '')
        or 'aadipandeyb102@gmail.com'
    )
    return render(request, 'privacy.html', {
        'support_email': support_email,
    })


def auth_page(request):
    """Serves the unified Login / Sign-Up page."""
    if request.user.is_authenticated:
        profile, _ = UserProfile.objects.get_or_create(user=request.user)
        return redirect('/dashboard/' if profile.onboarding_completed else '/onboarding/')
    client_id = getattr(settings, 'GOOGLE_CLIENT_ID', '') or os.environ.get('GOOGLE_CLIENT_ID', '')
    return render(request, 'auth.html', {
        'google_client_id': client_id,
        'GOOGLE_CLIENT_ID': client_id,
    })


ONBOARDING_PERSONA_CARDS = [
    ('student',      'Student',                 'Academic study portals, Shorts/Reels guard, and evening focus blocks'),
    ('professional', 'Work Professional',       'Deep-work dev, docs, and office productivity tools protected'),
    ('influencer',   'Social Media Influencer', 'Balances publishing platforms against passive scroll budgets'),
    ('creator',      'Creator',                 'Keeps studio, editing, and research tabs open during work hours'),
    ('other',        'Other',                   'Clean balanced baseline customizable for any workflow'),
]


@login_required
def onboarding_page(request):
    """First-time user onboarding page to confirm Name and Persona."""
    profile, _ = UserProfile.objects.get_or_create(user=request.user)
    if profile.onboarding_completed:
        return redirect('/dashboard/')

    full_name = (request.user.get_full_name() or request.user.first_name or request.user.username).strip()
    return render(request, 'onboarding.html', {
        'full_name': full_name,
        'email': request.user.email,
        'current_persona': profile.persona or 'student',
        'persona_choices': ONBOARDING_PERSONA_CARDS,
    })


@api_view(['POST'])
@permission_classes([IsAuthenticated])
def onboarding_submit_view(request):
    """POST /api/onboarding/ — saves display name + persona and completes onboarding."""
    display_name = (request.data.get('name') or request.data.get('full_name') or '').strip()
    if not display_name:
        return Response({'ok': False, 'error': 'Please enter your display name.'}, status=status.HTTP_400_BAD_REQUEST)

    raw_persona = (request.data.get('persona') or 'student').strip().lower()
    alias_map = {
        'pro': 'professional',
        'work professional': 'professional',
        'social media influencer': 'influencer',
    }
    persona = alias_map.get(raw_persona, raw_persona)
    valid_personas = dict(PERSONA_CHOICES)
    if persona not in valid_personas:
        return Response({'ok': False, 'error': 'Please choose a valid persona option.'}, status=status.HTTP_400_BAD_REQUEST)

    name_parts = display_name.split(' ', 1)
    request.user.first_name = name_parts[0][:150]
    request.user.last_name = name_parts[1][:150] if len(name_parts) > 1 else ''
    request.user.save(update_fields=['first_name', 'last_name'])

    profile, _ = UserProfile.objects.get_or_create(user=request.user)
    profile.persona = persona
    profile.onboarding_completed = True
    profile.save(update_fields=['persona', 'onboarding_completed'])

    UserSettings.objects.get_or_create(user=request.user)
    apply_persona_defaults(request.user, persona, keep_user_sites=True)

    return Response({
        'ok': True,
        'redirect': '/dashboard/',
        'redirect_url': '/dashboard/',
        'name': display_name,
        'persona': persona,
        'onboarding_completed': True,
        'is_onboarded': True,
    }, status=status.HTTP_200_OK)


@login_required
def dashboard_page(request):
    """Serves the analytics dashboard (requires session login & completed onboarding)."""
    token, _ = Token.objects.get_or_create(user=request.user)
    profile, _ = UserProfile.objects.get_or_create(user=request.user)
    if not profile.onboarding_completed:
        return redirect('/onboarding/')
    gamif = recalculate_user_gamification(request.user)
    display_name = (request.user.get_full_name() or request.user.first_name or request.user.username).strip()
    return render(request, 'dashboard.html', {
        'api_token': token.key,
        'username': request.user.username,
        'display_name': display_name,
        'persona': profile.persona,
        'level': gamif['level'],
        'xp': gamif['xp'],
        'xp_progress': gamif['xp_progress'],
        'rank': gamif['rank'],
        'has_first_focus': gamif['has_first_focus'],
        'has_priority_pro': gamif['has_priority_pro'],
        'has_zen_master': gamif['has_zen_master'],
        'has_deep_worker': gamif['has_deep_worker'],
        'has_iron_will': gamif['has_iron_will'],
    })


# ─────────────────────────────────────────────────────────────────────────────
# AUTH API ENDPOINTS
# ─────────────────────────────────────────────────────────────────────────────

logger = logging.getLogger(__name__)


@api_view(['POST'])
@authentication_classes([])
@permission_classes([AllowAny])
def google_auth_view(request):
    """
    POST /api/auth/google/
    Body: { credential } (Google Identity Services ID token) OR { email, name, demo: true }
    Verifies real Google ID tokens via google-auth, maps/creates Django User,
    starts Django session via login(), and returns JSON redirect/token payload.
    """
    credential = request.data.get('credential')
    demo = bool(request.data.get('demo', False))
    email = None
    name = None
    sub = None

    # 1. Real Google ID token verification via google-auth
    if credential or not demo:
        if not credential or not isinstance(credential, str):
            return Response(
                {'ok': False, 'error': 'Missing Google ID token credential.'},
                status=status.HTTP_400_BAD_REQUEST,
            )
        client_id = getattr(settings, 'GOOGLE_CLIENT_ID', '') or os.environ.get('GOOGLE_CLIENT_ID', '')
        if not client_id:
            return Response(
                {'ok': False, 'error': 'Google Sign-In is not configured on the server (missing GOOGLE_CLIENT_ID).'},
                status=status.HTTP_400_BAD_REQUEST,
            )
        try:
            idinfo = google_id_token.verify_oauth2_token(
                credential,
                google_requests.Request(),
                audience=client_id,
            )
        except Exception as exc:
            logger.warning("Google ID token verification failed: %s", exc)
            return Response(
                {'ok': False, 'error': 'Invalid or expired Google ID token.'},
                status=status.HTTP_401_UNAUTHORIZED,
            )

        sub = (idinfo.get('sub') or '').strip()
        email = (idinfo.get('email') or '').strip().lower()
        email_verified = bool(idinfo.get('email_verified'))
        name = (idinfo.get('name') or '').strip()
        if not sub or not email or not email_verified:
            return Response(
                {'ok': False, 'error': 'Google account email must be verified.'},
                status=status.HTTP_401_UNAUTHORIZED,
            )
    else:
        # 2. Explicit Demo Mode selection (only when GOOGLE_CLIENT_ID demo flow is used)
        email = (request.data.get('email') or '').strip().lower()
        name = (request.data.get('name') or '').strip()

    if not email or '@' not in email:
        return Response({'ok': False, 'error': 'A valid Google email is required.'}, status=status.HTTP_400_BAD_REQUEST)

    # Retrieve existing user cleanly or create a new account without touching existing passwords
    user = User.objects.filter(email__iexact=email).first()
    if not user:
        base_username = re.sub(r'[^a-zA-Z0-9_]', '', email.split('@')[0]) or 'driftless_user'
        username = base_username
        idx = 1
        while User.objects.filter(username__iexact=username).exists():
            username = f"{base_username}_{idx}"
            idx += 1

        first_name = name.split(' ')[0] if name else ''
        last_name = ' '.join(name.split(' ')[1:]) if name and ' ' in name else ''
        user = User.objects.create(
            username=username,
            email=email,
            first_name=first_name,
            last_name=last_name
        )
        user.set_unusable_password()
        user.save()
    elif name and not user.first_name and not user.last_name:
        user.first_name = name.split(' ')[0]
        user.last_name = ' '.join(name.split(' ')[1:]) if ' ' in name else ''
        user.save(update_fields=['first_name', 'last_name'])

    # Mark profile as verified without prematurely completing first-time onboarding
    profile, _ = UserProfile.objects.get_or_create(user=user)
    profile.is_verified = True
    profile.save(update_fields=['is_verified'])

    # Ensure settings and defaults
    UserSettings.objects.get_or_create(user=user)
    apply_persona_defaults(user, profile.persona or 'student')

    token, _ = Token.objects.get_or_create(user=user)
    login(request, user)

    redirect_url = '/dashboard/' if profile.onboarding_completed else '/onboarding/'
    display_name = (user.get_full_name() or user.first_name or user.username).strip()

    return Response({
        'ok': True,
        'success': True,
        'token': token.key,
        'username': user.username,
        'name': display_name,
        'onboarding_completed': profile.onboarding_completed,
        'is_onboarded': profile.onboarding_completed,
        'sub': sub,
        'redirect': redirect_url,
        'redirect_url': redirect_url,
    }, status=status.HTTP_200_OK)


@api_view(['POST'])
@authentication_classes([])
@permission_classes([AllowAny])
def register_view(request):
    """
    POST /api/auth/register/
    Body: { username, email?, phone?, password, persona? }
    Streamlined manual signup with strict EmailValidator backend validation.
    Immediately creates user, sets is_verified=True, logs in, and directs new users to /onboarding/.
    """
    email = (request.data.get('email') or '').strip().lower()
    if email:
        try:
            EmailValidator()(email)
        except ValidationError:
            return Response({'error': 'Please enter a valid email address.', 'email': ['Please enter a valid email address.']}, status=status.HTTP_400_BAD_REQUEST)

    serializer = RegisterSerializer(data=request.data)
    if serializer.is_valid():
        user = serializer.save()
        profile, _ = UserProfile.objects.get_or_create(user=user)
        profile.is_verified = True
        profile.onboarding_completed = False
        profile.save(update_fields=['is_verified', 'onboarding_completed'])

        token, _ = Token.objects.get_or_create(user=user)
        login(request, user)
        return Response({
            'ok': True,
            'success': True,
            'token': token.key,
            'username': user.username,
            'is_verified': True,
            'onboarding_completed': False,
            'is_onboarded': False,
            'redirect': '/onboarding/',
            'redirect_url': '/onboarding/',
        }, status=status.HTTP_201_CREATED)
    return Response(serializer.errors, status=status.HTTP_400_BAD_REQUEST)


@api_view(['POST'])
@authentication_classes([])
@permission_classes([AllowAny])
def login_view(request):
    """
    POST /api/auth/login/
    Body: { username|email|phone, password }
    """
    identifier = (
        request.data.get('username') or
        request.data.get('email')    or
        request.data.get('phone')    or ''
    ).strip()
    password = request.data.get('password', '')

    if not identifier or not password:
        return Response({'error': 'Identifier and password are required.'},
                        status=status.HTTP_400_BAD_REQUEST)

    resolved_username = None

    if '@' in identifier:
        try:
            resolved_username = User.objects.get(email__iexact=identifier).username
        except User.DoesNotExist:
            pass
    elif re.match(r'^[+]?\d[\d\s\-()]{8,}$', identifier):
        normalized = re.sub(r'[\s\-()]+', '', identifier)
        try:
            resolved_username = UserProfile.objects.get(phone=normalized).user.username
        except UserProfile.DoesNotExist:
            pass
    else:
        resolved_username = identifier

    if not resolved_username:
        return Response({'error': 'No account found with that identifier.'},
                        status=status.HTTP_401_UNAUTHORIZED)

    user = authenticate(request, username=resolved_username, password=password)
    if user is None:
        return Response({'error': 'Invalid credentials. Please check your password.'},
                        status=status.HTTP_401_UNAUTHORIZED)

    token, _ = Token.objects.get_or_create(user=user)
    login(request, user)
    profile, _ = UserProfile.objects.get_or_create(user=user)
    redirect_url = '/dashboard/' if profile.onboarding_completed else '/onboarding/'
    return Response({
        'ok': True,
        'token': token.key,
        'username': user.username,
        'onboarding_completed': profile.onboarding_completed,
        'is_onboarded': profile.onboarding_completed,
        'redirect': redirect_url,
        'redirect_url': redirect_url,
    })


@api_view(['POST'])
@permission_classes([IsAuthenticated])
def logout_view(request):
    """POST /api/auth/logout/ — deletes user auth token & logs out session."""
    if hasattr(request.user, 'auth_token'):
        request.user.auth_token.delete()
    logout(request)
    return Response({'detail': 'Logged out.'})


@api_view(['POST'])
@permission_classes([IsAuthenticated])
def regenerate_token_view(request):
    """POST /api/auth/regenerate-token/ — replaces current token with a fresh one."""
    if hasattr(request.user, 'auth_token'):
        request.user.auth_token.delete()
    new_token = Token.objects.create(user=request.user)
    return Response({'token': new_token.key})


# ─────────────────────────────────────────────────────────────────────────────
# USAGE LOG API
# ─────────────────────────────────────────────────────────────────────────────

@api_view(['POST'])
@permission_classes([IsAuthenticated])
@throttle_classes([SyncRateThrottle])
def usage_log_view(request):
    """
    POST /api/usage/
    Accepts single usage log or batch list. Increments time_spent_seconds.
    """
    data = request.data
    many = isinstance(data, list)

    serializer = UsageLogSerializer(data=data, many=many)
    if not serializer.is_valid():
        return Response(serializer.errors, status=status.HTTP_400_BAD_REQUEST)

    entries = serializer.validated_data if many else [serializer.validated_data]
    created_count = updated_count = 0

    for entry in entries:
        domain = entry['website_url']
        category = classify_domain(domain, user=request.user)
        
        obj, created = UsageLog.objects.get_or_create(
            user        = request.user,
            website_url = domain,
            date        = entry['date'],
            defaults    = {
                'time_spent_seconds': 0,
                'category': category,
            },
        )
        obj.time_spent_seconds += entry['time_spent_seconds']
        obj.category = category  # ensure latest category classification
        obj.save(update_fields=['time_spent_seconds', 'category', 'updated_at'])
        if created:
            created_count += 1
        else:
            updated_count += 1

    settings_obj, _ = UserSettings.objects.get_or_create(user=request.user)
    settings_obj.last_extension_sync = timezone.now()
    settings_obj.save(update_fields=['last_extension_sync'])
    recalculate_user_gamification(request.user)

    return Response(
        {'created': created_count, 'updated': updated_count},
        status=status.HTTP_200_OK
    )


def _priority_rank_annotation():
    return Case(
        When(priority='high', then=Value(0)),
        When(priority='medium', then=Value(1)),
        default=Value(2),
        output_field=IntegerField(),
    )


def _priorities_payload(user, target_date=None, gamif=None):
    target_date = target_date or timezone.localdate()
    today_qs = (
        DailyPriority.objects
        .filter(user=user, date=target_date)
        .annotate(priority_order=_priority_rank_annotation())
        .order_by('is_completed', 'priority_order', '-created_at')
    )
    items = DailyPrioritySerializer(today_qs, many=True).data
    today_total = len(items)
    today_completed = sum(1 for it in items if it['is_completed'])
    all_time_total = DailyPriority.objects.filter(user=user).count()
    all_time_completed = DailyPriority.objects.filter(user=user, is_completed=True).count()

    # Recent past days summary (preserving historical stats cleanly)
    past_qs = (
        DailyPriority.objects
        .filter(user=user, date__lt=target_date)
        .values('date')
        .annotate(
            total_tasks=Sum(Value(1)),
            completed_tasks=Sum(Case(When(is_completed=True, then=Value(1)), default=Value(0), output_field=IntegerField())),
        )
        .order_by('-date')[:7]
    )
    past_days = [{
        'date': row['date'].isoformat(),
        'formatted_date': row['date'].strftime('%b %d'),
        'total_tasks': row['total_tasks'],
        'completed_tasks': row['completed_tasks'],
    } for row in past_qs]

    return {
        'date': target_date.isoformat(),
        'items': items,
        'today_total': today_total,
        'today_completed': today_completed,
        'all_time_total': all_time_total,
        'all_time_completed': all_time_completed,
        'past_days': past_days,
        **({'gamification': gamif} if gamif is not None else {}),
    }


# ─────────────────────────────────────────────────────────────────────────────
# SUMMARY API — used by Dashboard & Extension Popup
# ─────────────────────────────────────────────────────────────────────────────

@api_view(['GET'])
@permission_classes([IsAuthenticated])
def summary_view(request):
    """
    GET /api/summary/
    Unified payload providing real user stats, weekly/daily breakdowns, focus efficiency,
    site limits, focus sessions, daily priorities, gamification, and settings.
    """
    today    = timezone.localdate()
    week_ago = today - datetime.timedelta(days=6)

    user_logs = UsageLog.objects.filter(user=request.user)
    settings_obj, _ = UserSettings.objects.get_or_create(user=request.user)
    profile, _ = UserProfile.objects.get_or_create(user=request.user)

    if (
        request.GET.get('source') == 'extension'
        or request.headers.get('X-Driftless-Client') == 'extension'
    ):
        settings_obj.last_extension_sync = timezone.now()
        settings_obj.save(update_fields=['last_extension_sync'])

    # Auto-populate recommended site lists from user persona if unseeded
    has_blocked = bool(settings_obj.blocked_sites and settings_obj.blocked_sites.strip())
    has_allowed = bool(settings_obj.allowed_sites and settings_obj.allowed_sites.strip())
    if not has_blocked and not has_allowed:
        apply_persona_defaults(request.user, getattr(profile, 'persona', 'student'))
        settings_obj.refresh_from_db()

    # ── Weekly: per-day per-category totals (Productive, Distracting, Others) ─
    weekly_qs = (
        user_logs
        .filter(date__gte=week_ago, date__lte=today)
        .values('date', 'website_url', 'time_spent_seconds')
        .order_by('date')
    )

    weekly_map = {}
    for row in weekly_qs:
        d = row['date'].isoformat()
        if d not in weekly_map:
            weekly_map[d] = {
                CATEGORY_PRODUCTIVE: 0,
                CATEGORY_DISTRACTING: 0,
                CATEGORY_OTHERS: 0,
            }
        cat = classify_domain(row['website_url'], user=request.user)
        if cat in (CATEGORY_PRODUCTIVE, 'Productivity'):
            weekly_map[d][CATEGORY_PRODUCTIVE] += row['time_spent_seconds']
        elif cat in (CATEGORY_DISTRACTING, 'Social', 'Entertainment'):
            weekly_map[d][CATEGORY_DISTRACTING] += row['time_spent_seconds']
        else:
            weekly_map[d][CATEGORY_OTHERS] += row['time_spent_seconds']

    weekly = []
    for i in range(7):
        d = (week_ago + datetime.timedelta(days=i)).isoformat()
        cats = weekly_map.get(d, {
            CATEGORY_PRODUCTIVE: 0,
            CATEGORY_DISTRACTING: 0,
            CATEGORY_OTHERS: 0,
        })
        p_sec = cats.get(CATEGORY_PRODUCTIVE, 0)
        dist_sec = cats.get(CATEGORY_DISTRACTING, 0)
        oth_sec = cats.get(CATEGORY_OTHERS, 0)
        weekly.append({
            'date': d,
            'total_seconds': p_sec + dist_sec + oth_sec,
            'productive_seconds':  p_sec,
            'distracting_seconds': dist_sec,
            'others_seconds':      oth_sec,
            # Backward-compatibility aliases
            'productivity_seconds':  p_sec,
            'social_seconds':        dist_sec,
            'entertainment_seconds': 0,
            'other_seconds':         oth_sec,
        })

    # ── Daily: breakdown by site for today ────────────────────────────────────
    daily_qs = (
        user_logs
        .filter(date=today)
        .values('website_url')
        .annotate(total_seconds=Sum('time_spent_seconds'))
        .order_by('-total_seconds')
    )
    daily = [{
        'website_url':   r['website_url'],
        'total_seconds': r['total_seconds'],
        'category':      classify_domain(r['website_url'], user=request.user),
    } for r in daily_qs]

    # ── Stats & Focus Efficiency ──────────────────────────────────────────────
    today_total         = sum(r['total_seconds'] for r in daily)
    top_site            = daily[0]['website_url'] if daily else None
    productive_seconds  = sum(r['total_seconds'] for r in daily if r['category'] == CATEGORY_PRODUCTIVE)
    distracting_seconds = sum(r['total_seconds'] for r in daily if r['category'] == CATEGORY_DISTRACTING)
    others_seconds      = sum(r['total_seconds'] for r in daily if r['category'] == CATEGORY_OTHERS)

    denominator = productive_seconds + distracting_seconds
    if denominator > 0:
        focus_efficiency = round((productive_seconds / denominator) * 100)
    elif today_total > 0:
        focus_efficiency = round((productive_seconds / today_total) * 100)
    else:
        focus_efficiency = 0

    # ── Strict Streak & 30-Day Green Grove (via shared helper) ────────────────
    discipline = compute_streak_and_grove(request.user, settings_obj=settings_obj, today=today)
    streak = discipline['streak']
    grove_days = discipline['grove_days']
    total_trees_grown = discipline['total_trees_grown']

    # ── Per-Site Distraction Tracker ──────────────────────────────────────────
    site_limits = {
        sl.domain: sl
        for sl in SiteLimit.objects.filter(user=request.user)
    }

    blocked_domains = [clean_domain(s) for s in re.split(r'[\r\n,]+', settings_obj.blocked_sites) if clean_domain(s)]
    all_distracting = list(dict.fromkeys(blocked_domains + list(site_limits.keys())))

    distractions = []
    for domain in all_distracting:
        sl = site_limits.get(domain)
        used_secs = next((r['total_seconds'] for r in daily if r['website_url'] == domain), 0)
        used_mins = used_secs // 60
        if sl:
            limit_mins = sl.daily_limit_minutes
        elif settings_obj.daily_limit_minutes and settings_obj.daily_limit_minutes != DEFAULT_GLOBAL_LIMIT_MINUTES:
            limit_mins = settings_obj.daily_limit_minutes
        else:
            limit_mins = get_default_limit_for_domain(domain, fallback=DEFAULT_GLOBAL_LIMIT_MINUTES)
        pct = min(round((used_mins / max(limit_mins, 1)) * 100), 100)
        distractions.append({
            'website_url':   domain,
            'category':      CATEGORY_DISTRACTING,
            'used_minutes':  used_mins,
            'limit_minutes': limit_mins,
            'percentage':    pct,
            'enabled':       sl.enabled if sl else True,
            'limit_id':      sl.id if sl else None,
        })

    for entry in daily:
        if entry['website_url'] not in all_distracting and entry['category'] == CATEGORY_DISTRACTING:
            used_mins = entry['total_seconds'] // 60
            if settings_obj.daily_limit_minutes and settings_obj.daily_limit_minutes != DEFAULT_GLOBAL_LIMIT_MINUTES:
                limit_mins = settings_obj.daily_limit_minutes
            else:
                limit_mins = get_default_limit_for_domain(entry['website_url'], fallback=DEFAULT_GLOBAL_LIMIT_MINUTES)
            pct = min(round((used_mins / max(limit_mins, 1)) * 100), 100)
            distractions.append({
                'website_url':   entry['website_url'],
                'category':      entry['category'],
                'used_minutes':  used_mins,
                'limit_minutes': limit_mins,
                'percentage':    pct,
                'enabled':       True,
                'limit_id':      None,
            })

    # ── Focus Sessions Summary ────────────────────────────────────────────────
    all_completed_sessions = FocusSession.objects.filter(user=request.user, completed=True)
    total_sessions_count = all_completed_sessions.count()
    today_sessions = all_completed_sessions.filter(started_at__date=today)
    today_sessions_count = today_sessions.count()
    longest_session = (
        all_completed_sessions.aggregate(Max('duration_minutes'))['duration_minutes__max'] or 0
    )

    data_days_count = user_logs.values('date').distinct().count()
    extension_connected = bool(settings_obj.last_extension_sync or data_days_count > 0)

    # Dynamic real-action gamification (strictly Level 1 / 0 XP / all badges locked for new accounts)
    gamif = recalculate_user_gamification(
        request.user,
        streak_override=streak,
        total_grown_override=total_trees_grown,
    )
    priorities_data = _priorities_payload(request.user, target_date=today, gamif=gamif)

    return Response({
        'weekly': weekly,
        'daily':  daily,
        'stats': {
            'today_total_seconds':       today_total,
            'productive_seconds':        productive_seconds,
            'distracting_seconds':       distracting_seconds,
            'others_seconds':            others_seconds,
            'social_seconds':            distracting_seconds,
            'entertainment_seconds':     0,
            'focus_efficiency':          focus_efficiency,
            'top_site':                  top_site,
            'streak':                    streak,
            'today_sessions_count':      today_sessions_count,
            'total_sessions_count':      total_sessions_count,
            'longest_session_minutes':   longest_session,
            'data_days_count':           data_days_count,
            'extension_connected':       extension_connected,
            'last_extension_sync':       settings_obj.last_extension_sync.isoformat() if settings_obj.last_extension_sync else None,
        },
        'grove': {
            'days':           grove_days,
            'total_grown':    total_trees_grown,
            'current_streak': streak,
        },
        'distractions': distractions,
        'priorities':   priorities_data,
        'settings': {
            'focus_mode_active':     settings_obj.focus_mode_active,
            'daily_limit_minutes':   settings_obj.daily_limit_minutes,
            'focus_goal_minutes':    settings_obj.focus_goal_minutes,
            'streak_days':           streak,
            'require_challenge':     settings_obj.require_challenge,
            'blocked_sites':         settings_obj.blocked_sites,
            'allowed_sites':         settings_obj.allowed_sites,
            'schedule_enabled':      settings_obj.schedule_enabled,
            'schedule_start':        settings_obj.schedule_start,
            'schedule_end':          settings_obj.schedule_end,
            'extension_connected':   extension_connected,
            'last_extension_sync':   settings_obj.last_extension_sync.isoformat() if settings_obj.last_extension_sync else None,
        },
        'user': {
            'username': request.user.username,
            'name': (request.user.get_full_name() or request.user.first_name or request.user.username),
            'persona':  profile.persona,
            'onboarding_completed': profile.onboarding_completed,
            'is_onboarded': profile.onboarding_completed,
            'level': gamif['level'],
            'xp': gamif['xp'],
            'xp_progress': gamif['xp_progress'],
            'xp_to_next_level': gamif['xp_to_next_level'],
            'rank': gamif['rank'],
            'has_first_focus': gamif['has_first_focus'],
            'has_priority_pro': gamif['has_priority_pro'],
            'has_zen_master': gamif['has_zen_master'],
            'has_deep_worker': gamif['has_deep_worker'],
            'has_iron_will': gamif['has_iron_will'],
            'badges': gamif['badges'],
        }
    })


# ─────────────────────────────────────────────────────────────────────────────
# SETTINGS API
# ─────────────────────────────────────────────────────────────────────────────

@api_view(['GET', 'PATCH'])
@permission_classes([IsAuthenticated])
def settings_view(request):
    """
    GET   /api/settings/
    PATCH /api/settings/
    """
    settings_obj, _ = UserSettings.objects.get_or_create(user=request.user)

    if request.method == 'GET':
        serializer = UserSettingsSerializer(settings_obj)
        data = serializer.data
        profile, _ = UserProfile.objects.get_or_create(user=request.user)
        data['persona'] = profile.persona
        return Response(data)

    # Handle persona updates on UserProfile if sent in PATCH
    if 'persona' in request.data:
        raw_persona = str(request.data.get('persona', '')).strip().lower()
        valid_personas = dict(PERSONA_CHOICES)
        if raw_persona in valid_personas:
            profile, _ = UserProfile.objects.get_or_create(user=request.user)
            if profile.persona != raw_persona:
                profile.persona = raw_persona
                profile.save(update_fields=['persona'])
                apply_persona_defaults(request.user, raw_persona, keep_user_sites=True)
                settings_obj.refresh_from_db()

    serializer = UserSettingsSerializer(settings_obj, data=request.data, partial=True)
    if serializer.is_valid():
        serializer.save()
        resp_data = serializer.data
        profile, _ = UserProfile.objects.get_or_create(user=request.user)
        resp_data['persona'] = profile.persona
        return Response(resp_data)
    return Response(serializer.errors, status=status.HTTP_400_BAD_REQUEST)


# ─────────────────────────────────────────────────────────────────────────────
# SITE LIMITS API
# ─────────────────────────────────────────────────────────────────────────────

@api_view(['GET', 'POST'])
@permission_classes([IsAuthenticated])
def limits_list_create_view(request):
    """
    GET  /api/limits/ — list site limits for request.user
    POST /api/limits/ — create or update site limit { domain, daily_limit_minutes, enabled? }
    """
    if request.method == 'GET':
        limits = SiteLimit.objects.filter(user=request.user)
        serializer = SiteLimitSerializer(limits, many=True)
        return Response(serializer.data)

    domain = clean_domain(request.data.get('domain', ''))
    if not domain:
        return Response({'error': 'Domain is required.'}, status=status.HTTP_400_BAD_REQUEST)

    raw_mins = request.data.get('daily_limit_minutes')
    if raw_mins in (None, ''):
        limit_minutes = get_default_limit_for_domain(domain, fallback=DEFAULT_GLOBAL_LIMIT_MINUTES)
    else:
        try:
            limit_minutes = int(raw_mins)
        except (TypeError, ValueError):
            return Response({'error': 'Limit must be an integer between 1 and 1440 minutes.'}, status=status.HTTP_400_BAD_REQUEST)
        if limit_minutes < 1 or limit_minutes > 1440:
            return Response({'error': 'Limit must be between 1 and 1440 minutes.'}, status=status.HTTP_400_BAD_REQUEST)

    enabled = request.data.get('enabled', True)

    obj, created = SiteLimit.objects.update_or_create(
        user=request.user,
        domain=domain,
        defaults={
            'daily_limit_minutes': limit_minutes,
            'enabled': enabled,
        }
    )
    serializer = SiteLimitSerializer(obj)
    status_code = status.HTTP_201_CREATED if created else status.HTTP_200_OK
    return Response(serializer.data, status=status_code)


@api_view(['PATCH', 'DELETE'])
@permission_classes([IsAuthenticated])
def limits_detail_view(request, pk):
    """
    PATCH  /api/limits/<pk>/
    DELETE /api/limits/<pk>/
    """
    try:
        limit_obj = SiteLimit.objects.get(pk=pk, user=request.user)
    except SiteLimit.DoesNotExist:
        return Response({'error': 'Limit not found.'}, status=status.HTTP_404_NOT_FOUND)

    if request.method == 'DELETE':
        limit_obj.delete()
        return Response({'detail': 'Deleted.'}, status=status.HTTP_204_NO_CONTENT)

    serializer = SiteLimitSerializer(limit_obj, data=request.data, partial=True)
    if serializer.is_valid():
        serializer.save()
        return Response(serializer.data)
    return Response(serializer.errors, status=status.HTTP_400_BAD_REQUEST)


# ─────────────────────────────────────────────────────────────────────────────
# CATEGORIES API
# ─────────────────────────────────────────────────────────────────────────────

@api_view(['GET', 'POST'])
@permission_classes([IsAuthenticated])
def categories_list_create_view(request):
    """
    GET  /api/categories/ — list user's category overrides
    POST /api/categories/ — create/update category override { domain, category }
    """
    if request.method == 'GET':
        overrides = CategoryOverride.objects.filter(user=request.user)
        serializer = CategoryOverrideSerializer(overrides, many=True)
        return Response(serializer.data)

    domain = clean_domain(request.data.get('domain', ''))
    raw_cat = (request.data.get('category', '') or '').strip()
    
    if raw_cat in ('Productive sites', 'Productivity', 'Productive', CATEGORY_PRODUCTIVE):
        category = CATEGORY_PRODUCTIVE
    elif raw_cat in ('Distracting sites', 'Social', 'Entertainment', 'Distracting', CATEGORY_DISTRACTING):
        category = CATEGORY_DISTRACTING
    elif raw_cat in ('Others', 'Other', CATEGORY_OTHERS):
        category = CATEGORY_OTHERS
    else:
        return Response({'error': 'Valid domain and category are required.'}, status=status.HTTP_400_BAD_REQUEST)

    obj, created = CategoryOverride.objects.update_or_create(
        user=request.user,
        domain=domain,
        defaults={'category': category}
    )
    # Also retroactively update any existing UsageLog category for this user & domain
    UsageLog.objects.filter(user=request.user, website_url=domain).update(category=category)

    serializer = CategoryOverrideSerializer(obj)
    return Response(serializer.data, status=status.HTTP_201_CREATED if created else status.HTTP_200_OK)


@api_view(['DELETE'])
@permission_classes([IsAuthenticated])
def categories_detail_view(request, pk):
    """DELETE /api/categories/<pk>/ — removes user category override."""
    try:
        override = CategoryOverride.objects.get(pk=pk, user=request.user)
    except CategoryOverride.DoesNotExist:
        return Response({'error': 'Override not found.'}, status=status.HTTP_404_NOT_FOUND)

    domain = override.domain
    override.delete()
    # Recalculate default category for past logs
    default_cat = classify_domain(domain, user=request.user)
    UsageLog.objects.filter(user=request.user, website_url=domain).update(category=default_cat)
    return Response({'detail': 'Override removed.'}, status=status.HTTP_204_NO_CONTENT)


# ─────────────────────────────────────────────────────────────────────────────
# FOCUS SESSIONS API
# ─────────────────────────────────────────────────────────────────────────────

@api_view(['GET', 'POST'])
@permission_classes([IsAuthenticated])
def sessions_view(request):
    """
    GET  /api/sessions/ — return recent focus sessions
    POST /api/sessions/ — log completed focus session { duration_minutes: 25 } and update XP/badges
    """
    if request.method == 'GET':
        sessions = FocusSession.objects.filter(user=request.user)[:10]
        serializer = FocusSessionSerializer(sessions, many=True)
        return Response(serializer.data)

    try:
        duration = int(request.data.get('duration_minutes', 25))
    except (TypeError, ValueError):
        return Response({'error': 'duration_minutes must be a valid integer.'}, status=status.HTTP_400_BAD_REQUEST)
    if duration < 1 or duration > 360:
        return Response({'error': 'duration_minutes must be between 1 and 360 minutes.'}, status=status.HTTP_400_BAD_REQUEST)

    session = FocusSession.objects.create(
        user=request.user,
        duration_minutes=duration,
        completed=True
    )
    gamif = recalculate_user_gamification(request.user)
    serializer = FocusSessionSerializer(session)
    data = dict(serializer.data)
    data['gamification'] = gamif
    return Response(data, status=status.HTTP_201_CREATED)


# ─────────────────────────────────────────────────────────────────────────────
# DAILY PRIORITIES API (DB-persisted, user + date scoped)
# ─────────────────────────────────────────────────────────────────────────────

@api_view(['GET', 'POST'])
@permission_classes([IsAuthenticated])
def priorities_list_create_view(request):
    """
    GET  /api/priorities/?date=YYYY-MM-DD — return priorities for user + date & past completion stats
    POST /api/priorities/ — create a new priority item for user + date
    """
    raw_date = (request.GET.get('date') or (request.data.get('date') if request.method == 'POST' else '') or '').strip()
    if raw_date:
        try:
            target_date = datetime.date.fromisoformat(raw_date)
        except ValueError:
            return Response({'error': 'Invalid date format (expected YYYY-MM-DD).'}, status=status.HTTP_400_BAD_REQUEST)
    else:
        target_date = timezone.localdate()

    if request.method == 'GET':
        gamif = recalculate_user_gamification(request.user)
        return Response(_priorities_payload(request.user, target_date=target_date, gamif=gamif))

    payload = {
        'title': request.data.get('title', ''),
        'priority': (request.data.get('priority') or 'medium').strip().lower(),
        'target_minutes': None if request.data.get('target_minutes') in (None, '') else request.data.get('target_minutes'),
        'category': request.data.get('category', '') or '',
        'date': target_date,
        'is_completed': bool(request.data.get('is_completed', False)),
    }
    serializer = DailyPrioritySerializer(data=payload)
    if not serializer.is_valid():
        return Response(serializer.errors, status=status.HTTP_400_BAD_REQUEST)

    completed_at = timezone.now() if payload['is_completed'] else None
    item = DailyPriority.objects.create(
        user=request.user,
        title=serializer.validated_data['title'],
        priority=serializer.validated_data['priority'],
        target_minutes=serializer.validated_data.get('target_minutes'),
        category=serializer.validated_data.get('category', ''),
        date=target_date,
        is_completed=payload['is_completed'],
        completed_at=completed_at,
    )
    gamif = recalculate_user_gamification(request.user)
    resp = dict(DailyPrioritySerializer(item).data)
    resp['gamification'] = gamif
    return Response(resp, status=status.HTTP_201_CREATED)


@api_view(['PATCH', 'DELETE'])
@permission_classes([IsAuthenticated])
def priorities_detail_view(request, pk):
    """
    PATCH  /api/priorities/<pk>/ — edit fields or toggle is_completed, updating real XP/badges
    DELETE /api/priorities/<pk>/ — delete user's priority item
    """
    try:
        item = DailyPriority.objects.get(pk=pk, user=request.user)
    except DailyPriority.DoesNotExist:
        return Response({'error': 'Priority task not found.'}, status=status.HTTP_404_NOT_FOUND)

    if request.method == 'DELETE':
        item.delete()
        gamif = recalculate_user_gamification(request.user)
        return Response({'detail': 'Deleted.', 'gamification': gamif}, status=status.HTTP_200_OK)

    patch_data = dict(request.data)
    if 'target_minutes' in patch_data and patch_data['target_minutes'] == '':
        patch_data['target_minutes'] = None
    if 'priority' in patch_data and isinstance(patch_data['priority'], str):
        patch_data['priority'] = patch_data['priority'].strip().lower()

    serializer = DailyPrioritySerializer(item, data=patch_data, partial=True)
    if not serializer.is_valid():
        return Response(serializer.errors, status=status.HTTP_400_BAD_REQUEST)

    was_completed = item.is_completed
    updated_item = serializer.save()
    if 'is_completed' in patch_data and updated_item.is_completed != was_completed:
        updated_item.completed_at = timezone.now() if updated_item.is_completed else None
        updated_item.save(update_fields=['completed_at'])

    gamif = recalculate_user_gamification(request.user)
    resp = dict(DailyPrioritySerializer(updated_item).data)
    resp['gamification'] = gamif
    return Response(resp, status=status.HTTP_200_OK)


# ─────────────────────────────────────────────────────────────────────────────
# PRIVACY & DATA EXPORT / DELETION API
# ─────────────────────────────────────────────────────────────────────────────

@api_view(['GET'])
@permission_classes([IsAuthenticated])
def data_export_view(request):
    """GET /api/data/export/ — downloads complete user data in JSON format."""
    user = request.user
    logs = list(UsageLog.objects.filter(user=user).values('website_url', 'category', 'time_spent_seconds', 'date'))
    limits = list(SiteLimit.objects.filter(user=user).values('domain', 'daily_limit_minutes', 'enabled'))
    categories = list(CategoryOverride.objects.filter(user=user).values('domain', 'category'))
    sessions = list(FocusSession.objects.filter(user=user).values('duration_minutes', 'started_at', 'completed'))
    priorities = list(DailyPriority.objects.filter(user=user).values('title', 'priority', 'target_minutes', 'category', 'date', 'is_completed', 'completed_at'))
    
    settings_obj = getattr(user, 'settings', None)
    settings_data = {
        'focus_mode_active': settings_obj.focus_mode_active if settings_obj else False,
        'daily_limit_minutes': settings_obj.daily_limit_minutes if settings_obj else DEFAULT_GLOBAL_LIMIT_MINUTES,
        'streak_days': settings_obj.streak_days if settings_obj else 0,
        'schedule_enabled': settings_obj.schedule_enabled if settings_obj else False,
        'schedule_start': settings_obj.schedule_start if settings_obj else '20:00',
        'schedule_end': settings_obj.schedule_end if settings_obj else '22:00',
    }

    payload = {
        'user': user.username,
        'exported_at': datetime.datetime.now(datetime.timezone.utc).isoformat(),
        'settings': settings_data,
        'usage_logs': logs,
        'site_limits': limits,
        'category_overrides': categories,
        'focus_sessions': sessions,
        'daily_priorities': priorities,
    }
    return JsonResponse(payload, json_dumps_params={'indent': 2})


@api_view(['POST'])
@permission_classes([IsAuthenticated])
def data_delete_view(request):
    """POST /api/data/delete/ — purges user's usage logs, focus sessions, and resets derived progress."""
    UsageLog.objects.filter(user=request.user).delete()
    FocusSession.objects.filter(user=request.user).delete()
    recalculate_user_gamification(request.user)
    return Response({'detail': 'All browsing records and focus sessions have been erased.'})


@api_view(['GET'])
@permission_classes([IsAuthenticated])
def deploy_status_view(request):
    """GET /api/deploy-status/ — protected non-sensitive build/template/static verification."""
    from .diagnostics import get_deploy_diagnostics
    return Response(get_deploy_diagnostics())
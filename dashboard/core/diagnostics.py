import os
import re
from django.conf import settings
from django.template.loader import get_template


BUILD_MARKER = 'orbit-diag-2026-12-16'


def get_deploy_diagnostics():
    """Return non-sensitive runtime, template, and static-asset verification data."""
    auth_path = ''
    auth_title = ''
    auth_has_hero = False
    landing_has_hero = False
    try:
        tmpl = get_template('auth.html')
        auth_path = str(getattr(getattr(tmpl, 'origin', None), 'name', '') or '')
        source = getattr(getattr(tmpl, 'template', None), 'source', '') or ''
        match = re.search(r'<title>(.*?)</title>', source, re.S)
        auth_title = match.group(1).strip() if match else ''
        auth_has_hero = '<video' in source
    except Exception as exc:
        auth_path = f'error: {exc.__class__.__name__}'

    try:
        landing_tmpl = get_template('landing.html')
        landing_src = getattr(getattr(landing_tmpl, 'template', None), 'source', '') or ''
        landing_has_hero = 'landingHeroVideo' in landing_src
    except Exception:
        pass

    static_root = str(getattr(settings, 'STATIC_ROOT', '') or '')
    base_dir = str(getattr(settings, 'BASE_DIR', '') or '')
    return {
        'build_marker': BUILD_MARKER,
        'git_commit': os.environ.get('RENDER_GIT_COMMIT', ''),
        'render_service_id': os.environ.get('RENDER_SERVICE_ID', ''),
        'render_service_name': os.environ.get('RENDER_SERVICE_NAME', ''),
        'render_external_url': os.environ.get('RENDER_EXTERNAL_URL', ''),
        'django_settings_module': os.environ.get('DJANGO_SETTINGS_MODULE', ''),
        'debug': bool(getattr(settings, 'DEBUG', False)),
        'base_dir': base_dir,
        'cwd': os.getcwd(),
        'auth_template_path': auth_path,
        'auth_template_title': auth_title,
        'auth_template_has_hero_video': auth_has_hero,
        'landing_template_has_hero_video': landing_has_hero,
        'static_root': static_root,
        'staticfiles_storage': getattr(settings, 'STATICFILES_STORAGE', ''),
        'hero_video_in_static_root': bool(
            static_root and os.path.exists(os.path.join(static_root, 'videos', 'driftless-hero.mp4'))
        ),
        'hero_video_in_core_static': bool(
            base_dir and os.path.exists(os.path.join(base_dir, 'core', 'static', 'videos', 'driftless-hero.mp4'))
        ),
    }

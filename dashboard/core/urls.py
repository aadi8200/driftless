from django.urls import path
from . import views

urlpatterns = [
    # ── Page routes ──────────────────────────────────────────────────────────
    path('',            views.landing_page,    name='landing'),
    path('auth/',       views.auth_page,       name='auth'),
    path('login/',      views.auth_page,       name='login'),
    path('privacy',     views.privacy_page,    name='privacy-no-slash'),
    path('privacy/',    views.privacy_page,    name='privacy'),
    path('onboarding/', views.onboarding_page, name='onboarding'),
    path('dashboard/',  views.dashboard_page,  name='dashboard'),

    # ── Auth API ─────────────────────────────────────────────────────────────
    path('api/auth/register/',          views.register_view,          name='api-register'),
    path('api/auth/login/',             views.login_view,             name='api-login'),
    path('api/auth/logout/',            views.logout_view,            name='api-logout'),
    path('api/auth/regenerate-token/',  views.regenerate_token_view,  name='api-regenerate-token'),
    path('api/auth/google/',            views.google_auth_view,       name='api-google-auth'),
    path('api/onboarding/',             views.onboarding_submit_view, name='api-onboarding'),

    # ── Usage & Analytics API ────────────────────────────────────────────────
    path('api/usage/',     views.usage_log_view, name='api-usage'),
    path('api/summary/',   views.summary_view,   name='api-summary'),

    # ── Settings API ─────────────────────────────────────────────────────────
    path('api/settings/',  views.settings_view,  name='api-settings'),

    # ── Per-Site Limits API ──────────────────────────────────────────────────
    path('api/limits/',         views.limits_list_create_view, name='api-limits'),
    path('api/limits/<int:pk>/', views.limits_detail_view,     name='api-limits-detail'),

    # ── Category Overrides API ───────────────────────────────────────────────
    path('api/categories/',         views.categories_list_create_view, name='api-categories'),
    path('api/categories/<int:pk>/', views.categories_detail_view,     name='api-categories-detail'),

    # ── Focus Sessions API ───────────────────────────────────────────────────
    path('api/sessions/',  views.sessions_view,  name='api-sessions'),

    # ── Daily Priorities API ─────────────────────────────────────────────────
    path('api/priorities/',          views.priorities_list_create_view, name='api-priorities'),
    path('api/priorities/<int:pk>/', views.priorities_detail_view,      name='api-priorities-detail'),

    # ── Privacy & Data Management API ────────────────────────────────────────
    path('api/data/export/',  views.data_export_view,  name='api-data-export'),
    path('api/data/delete/',  views.data_delete_view,  name='api-data-delete'),

    # ── Protected Deployment Diagnostics ─────────────────────────────────────
    path('api/deploy-status/', views.deploy_status_view, name='api-deploy-status'),
]
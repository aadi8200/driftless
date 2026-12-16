import datetime
from django.test import TestCase
from django.contrib.auth.models import User
from rest_framework.test import APIClient
from rest_framework.authtoken.models import Token
from core.models import (
    UsageLog,
    UserSettings,
    SiteLimit,
    CategoryOverride,
    FocusSession,
    clean_domain,
    classify_domain,
    CATEGORY_PRODUCTIVITY,
    CATEGORY_SOCIAL,
    CATEGORY_ENTERTAINMENT,
    CATEGORY_OTHER
)


class DriftlessModelAndHelperTests(TestCase):
    def setUp(self):
        self.user = User.objects.create_user(username='test_user', password='password123')

    def test_clean_domain(self):
        self.assertEqual(clean_domain('https://www.youtube.com/watch?v=123'), 'youtube.com')
        self.assertEqual(clean_domain('http://github.com:8000/profile'), 'github.com')
        self.assertEqual(clean_domain('  INSTAGRAM.COM/  '), 'instagram.com')
        self.assertEqual(clean_domain(''), '')

    def test_classification_logic(self):
        # Productive defaults
        self.assertEqual(classify_domain('github.com'), CATEGORY_PRODUCTIVITY)
        self.assertEqual(classify_domain('cs.stanford.edu'), CATEGORY_PRODUCTIVITY)
        self.assertEqual(classify_domain('iitb.ac.in'), CATEGORY_PRODUCTIVITY)
        
        # Social & Entertainment
        self.assertEqual(classify_domain('instagram.com'), CATEGORY_SOCIAL)
        self.assertEqual(classify_domain('netflix.com'), CATEGORY_ENTERTAINMENT)
        
        # Fallback to Other
        self.assertEqual(classify_domain('randomunknownblog.xyz'), CATEGORY_OTHER)

    def test_user_category_override(self):
        # Overriding a social domain to Productive for this user
        CategoryOverride.objects.create(
            user=self.user,
            domain='instagram.com',
            category=CATEGORY_PRODUCTIVITY
        )
        self.assertEqual(classify_domain('instagram.com', user=self.user), CATEGORY_PRODUCTIVITY)


class DriftlessApiAndDataIsolationTests(TestCase):
    def setUp(self):
        self.client = APIClient()
        self.user_a = User.objects.create_user(username='alice', password='password123')
        self.user_b = User.objects.create_user(username='bob', password='password123')

        self.token_a = Token.objects.create(user=self.user_a)
        self.token_b = Token.objects.create(user=self.user_b)

    def test_registration_and_persona_defaults(self):
        res = self.client.post('/api/auth/register/', {
            'username': 'newuser',
            'password': 'password123',
            'persona': 'student'
        }, format='json')
        self.assertEqual(res.status_code, 201)
        self.assertIn('token', res.data)
        
        new_u = User.objects.get(username='newuser')
        limits = SiteLimit.objects.filter(user=new_u)
        self.assertTrue(limits.exists(), "Persona preset limits should be applied on registration")

    def test_per_user_data_isolation_limits(self):
        # User A creates a limit
        self.client.credentials(HTTP_AUTHORIZATION=f'Token {self.token_a.key}')
        res_a = self.client.post('/api/limits/', {
            'domain': 'reddit.com',
            'daily_limit_minutes': 25
        }, format='json')
        self.assertEqual(res_a.status_code, 201)
        limit_id = res_a.data['id']

        # User B queries limits — must NOT see User A's limit
        self.client.credentials(HTTP_AUTHORIZATION=f'Token {self.token_b.key}')
        res_b = self.client.get('/api/limits/')
        self.assertEqual(res_b.status_code, 200)
        self.assertEqual(len(res_b.data), 0)

        # User B cannot modify or delete User A's limit
        res_del = self.client.delete(f'/api/limits/{limit_id}/')
        self.assertEqual(res_del.status_code, 404)
        self.assertTrue(SiteLimit.objects.filter(id=limit_id).exists())

    def test_per_user_data_isolation_usage_and_summary(self):
        today = datetime.date.today().isoformat()

        # Alice logs productive time
        self.client.credentials(HTTP_AUTHORIZATION=f'Token {self.token_a.key}')
        self.client.post('/api/usage/', [{
            'website_url': 'github.com',
            'time_spent_seconds': 3600,
            'date': today
        }], format='json')

        # Bob logs social time
        self.client.credentials(HTTP_AUTHORIZATION=f'Token {self.token_b.key}')
        self.client.post('/api/usage/', [{
            'website_url': 'instagram.com',
            'time_spent_seconds': 1200,
            'date': today
        }], format='json')

        # Check Alice's summary
        self.client.credentials(HTTP_AUTHORIZATION=f'Token {self.token_a.key}')
        summary_a = self.client.get('/api/summary/').data
        self.assertEqual(summary_a['stats']['productive_seconds'], 3600)
        self.assertEqual(summary_a['stats']['social_seconds'], 0)
        self.assertEqual(summary_a['stats']['focus_efficiency'], 100)

        # Check Bob's summary
        self.client.credentials(HTTP_AUTHORIZATION=f'Token {self.token_b.key}')
        summary_b = self.client.get('/api/summary/').data
        self.assertEqual(summary_b['stats']['productive_seconds'], 0)
        self.assertEqual(summary_b['stats']['social_seconds'], 1200)
        self.assertEqual(summary_b['stats']['focus_efficiency'], 0)

    def test_token_regeneration(self):
        self.client.credentials(HTTP_AUTHORIZATION=f'Token {self.token_a.key}')
        res = self.client.post('/api/auth/regenerate-token/')
        self.assertEqual(res.status_code, 200)
        new_token = res.data['token']
        self.assertNotEqual(new_token, self.token_a.key)

        # Old token is rejected
        self.client.credentials(HTTP_AUTHORIZATION=f'Token {self.token_a.key}')
        res_old = self.client.get('/api/summary/')
        self.assertEqual(res_old.status_code, 401)

        # New token works
        self.client.credentials(HTTP_AUTHORIZATION=f'Token {new_token}')
        res_new = self.client.get('/api/summary/')
        self.assertEqual(res_new.status_code, 200)

    def test_three_categories_classification(self):
        # 1. Productive site from allowed_sites list
        settings = UserSettings.objects.create(
            user=self.user_a,
            allowed_sites='github.com\ncustomworksite.org',
            blocked_sites='instagram.com\ncustomfun.xyz'
        )
        self.assertEqual(classify_domain('customworksite.org', user=self.user_a), 'Productive sites')
        self.assertEqual(classify_domain('customfun.xyz', user=self.user_a), 'Distracting sites')
        self.assertEqual(classify_domain('unknownunrelated.com', user=self.user_a), 'Others')

    def test_site_lists_and_limits_summary(self):
        self.client.credentials(HTTP_AUTHORIZATION=f'Token {self.token_a.key}')
        settings = UserSettings.objects.create(
            user=self.user_a,
            blocked_sites='reddit.com\nyoutube.com',
            allowed_sites='github.com',
            daily_limit_minutes=45
        )

        # Set custom limit on reddit.com = 15m
        self.client.post('/api/limits/', {
            'domain': 'reddit.com',
            'daily_limit_minutes': 15,
            'enabled': True
        }, format='json')

        # Log 6m on reddit.com
        today = datetime.date.today().isoformat()
        self.client.post('/api/usage/', [{
            'website_url': 'reddit.com',
            'time_spent_seconds': 360,
            'date': today
        }], format='json')

        # Summary check
        res = self.client.get('/api/summary/')
        self.assertEqual(res.status_code, 200)
        data = res.data

        # Check distractions list: reddit.com has custom limit 15m, 6m used
        reddit_entry = next((d for d in data['distractions'] if d['website_url'] == 'reddit.com'), None)
        self.assertIsNotNone(reddit_entry)
        self.assertEqual(reddit_entry['used_minutes'], 6)
        self.assertEqual(reddit_entry['limit_minutes'], 15)

        # youtube.com uses global default 45m, 0m used
        youtube_entry = next((d for d in data['distractions'] if d['website_url'] == 'youtube.com'), None)
        self.assertIsNotNone(youtube_entry)
        self.assertEqual(youtube_entry['used_minutes'], 0)
        self.assertEqual(youtube_entry['limit_minutes'], 45)

        # Verify weekly categories
        self.assertIn('productive_seconds', data['weekly'][0])
        self.assertIn('distracting_seconds', data['weekly'][0])
        self.assertIn('others_seconds', data['weekly'][0])

    def test_scheduled_focus_mode_settings(self):
        self.client.credentials(HTTP_AUTHORIZATION=f'Token {self.token_a.key}')
        
        # Initial GET
        res = self.client.get('/api/settings/')
        self.assertEqual(res.status_code, 200)
        self.assertIn('schedule_enabled', res.data)
        self.assertIn('schedule_start', res.data)
        self.assertIn('schedule_end', res.data)

        # PATCH update schedule
        patch_res = self.client.patch('/api/settings/', {
            'schedule_enabled': True,
            'schedule_start': '21:30',
            'schedule_end': '23:45',
        }, format='json')
        self.assertEqual(patch_res.status_code, 200)
        self.assertTrue(patch_res.data['schedule_enabled'])
        self.assertEqual(patch_res.data['schedule_start'], '21:30')
        self.assertEqual(patch_res.data['schedule_end'], '23:45')

        # Verify persisted in DB
        settings = UserSettings.objects.get(user=self.user_a)
        self.assertTrue(settings.schedule_enabled)
        self.assertEqual(settings.schedule_start, '21:30')
        self.assertEqual(settings.schedule_end, '23:45')

    def test_green_grove_summary(self):
        self.client.credentials(HTTP_AUTHORIZATION=f'Token {self.token_a.key}')
        settings = UserSettings.objects.create(
            user=self.user_a,
            daily_limit_minutes=30
        )
        SiteLimit.objects.create(
            user=self.user_a,
            domain='youtube.com',
            daily_limit_minutes=20,
            enabled=True
        )

        today = datetime.date.today()
        yesterday = today - datetime.timedelta(days=1)
        two_days_ago = today - datetime.timedelta(days=2)

        # Day -2: Successful day (spent 10m on youtube.com, limit is 20m) -> 'grown'
        UsageLog.objects.create(
            user=self.user_a,
            website_url='youtube.com',
            time_spent_seconds=600,
            date=two_days_ago
        )

        # Day -1: Exceeded limit (spent 25m on youtube.com, limit is 20m) -> 'withered'
        UsageLog.objects.create(
            user=self.user_a,
            website_url='youtube.com',
            time_spent_seconds=1500,
            date=yesterday
        )

        res = self.client.get('/api/summary/')
        self.assertEqual(res.status_code, 200)
        self.assertIn('grove', res.data)
        grove = res.data['grove']
        self.assertEqual(len(grove['days']), 30)

        # Find status for day -2 and day -1
        day_minus_2 = next((d for d in grove['days'] if d['date'] == two_days_ago.isoformat()), None)
        day_minus_1 = next((d for d in grove['days'] if d['date'] == yesterday.isoformat()), None)

        self.assertIsNotNone(day_minus_2)
        self.assertEqual(day_minus_2['status'], 'grown')

        self.assertIsNotNone(day_minus_1)
        self.assertEqual(day_minus_1['status'], 'withered')

        self.assertGreaterEqual(grove['total_grown'], 1)


class DriftlessAuthenticationUpgradeTests(TestCase):
    def setUp(self):
        self.client = APIClient()
        self.user = User.objects.create_user(username='emma', email='emma@example.com', password='oldpassword123')

    def test_streamlined_registration_success(self):
        res = self.client.post('/api/auth/register/', {
            'username': 'newpilot',
            'email': 'newpilot@example.com',
            'password': 'password123',
            'persona': 'student'
        }, format='json')
        self.assertEqual(res.status_code, 201)
        self.assertTrue(res.data['success'])
        self.assertIn('token', res.data)
        self.assertEqual(res.data['redirect'], '/onboarding/')
        self.assertEqual(res.data['redirect_url'], '/onboarding/')
        self.assertTrue(res.data['is_verified'])

        # Verify user created, marked verified, and awaits onboarding
        new_u = User.objects.get(username='newpilot')
        self.assertEqual(new_u.email, 'newpilot@example.com')
        self.assertTrue(new_u.profile.is_verified)
        self.assertFalse(new_u.profile.onboarding_completed)

    def test_registration_strict_email_validation(self):
        # Invalid email (no @ or domain, e.g. 'abcd')
        res_invalid = self.client.post('/api/auth/register/', {
            'username': 'invaliduser',
            'email': 'abcd',
            'password': 'password123',
            'persona': 'student'
        }, format='json')
        self.assertEqual(res_invalid.status_code, 400)
        self.assertIn('Please enter a valid email address.', str(res_invalid.data))

    def test_registration_duplicate_email(self):
        # Existing email 'emma@example.com'
        res_dup = self.client.post('/api/auth/register/', {
            'username': 'emma2',
            'email': 'emma@example.com',
            'password': 'password123',
            'persona': 'student'
        }, format='json')
        self.assertEqual(res_dup.status_code, 400)
        self.assertIn('already exists', str(res_dup.data))

    def test_google_authentication(self):
        # Test Quick Google Sign-In Demo Mode -> sends first-time user to /onboarding/
        res_google = self.client.post('/api/auth/google/', {
            'email': 'alex.river@gmail.com',
            'name': 'Alex River',
            'demo': True
        }, format='json')
        self.assertEqual(res_google.status_code, 200)
        self.assertTrue(res_google.data['success'])
        self.assertIn('token', res_google.data)
        self.assertEqual(res_google.data['redirect'], '/onboarding/')
        self.assertEqual(res_google.data['redirect_url'], '/onboarding/')

        alex_user = User.objects.get(email='alex.river@gmail.com')
        self.assertTrue(alex_user.profile.is_verified)
        self.assertFalse(alex_user.profile.onboarding_completed)

    def test_gamification_profile_and_summary_payload(self):
        # Authenticate and query summary
        self.client.force_authenticate(user=self.user)
        res = self.client.get('/api/summary/')
        self.assertEqual(res.status_code, 200)
        self.assertIn('user', res.data)
        user_data = res.data['user']
        self.assertEqual(user_data['level'], 5)
        self.assertEqual(user_data['xp'], 80)
        self.assertEqual(user_data['xp_progress'], 80)
        self.assertTrue(user_data['has_zen_master'])
        self.assertTrue(user_data['has_deep_worker'])
        self.assertTrue(user_data['has_iron_will'])

    def test_deploy_status_endpoint_requires_auth_and_reports_orbit_template(self):
        from django.conf import settings
        self.client.force_authenticate(user=None)
        unauth_res = self.client.get('/api/deploy-status/')
        self.assertEqual(unauth_res.status_code, 401)

        self.client.force_authenticate(user=self.user)
        auth_res = self.client.get('/api/deploy-status/')
        self.assertEqual(auth_res.status_code, 200)
        self.assertEqual(auth_res.data['auth_template_title'], 'Driftless — Sign In')
        self.assertFalse(auth_res.data['auth_template_has_hero_video'])
        self.assertTrue(auth_res.data['landing_template_has_hero_video'])
        self.assertTrue(auth_res.data['hero_video_in_core_static'])
        self.assertNotIn(settings.SECRET_KEY, str(auth_res.data))

    def test_landing_and_dedicated_auth_routes(self):
        from django.test import Client
        web = Client()

        landing_res = web.get('/')
        self.assertEqual(landing_res.status_code, 200)
        landing_html = landing_res.content.decode('utf-8')
        self.assertIn('driftless-hero.mp4', landing_html)
        self.assertIn('Join / Sign In', landing_html)
        self.assertNotIn('Chrome Manifest V3 Extension &amp; ORBIT Web Analytics', landing_html)
        self.assertIn('/auth/', landing_html)

        auth_res = web.get('/auth/')
        self.assertEqual(auth_res.status_code, 200)
        auth_html = auth_res.content.decode('utf-8')
        self.assertIn('Driftless — Sign In', auth_html)
        self.assertIn('Welcome back', auth_html)
        self.assertNotIn('<video', auth_html)

        dash_redirect = web.get('/dashboard/')
        self.assertEqual(dash_redirect.status_code, 302)
        self.assertEqual(dash_redirect['Location'], '/auth/?next=/dashboard/')

    def test_google_id_token_valid_onboarding_and_returning_user_flow(self):
        from unittest.mock import patch
        from django.test import override_settings, Client

        test_client_id = '736282724068-6eeb03jt5jk7rm9pu05dqg0ip0imk0s5.apps.googleusercontent.com'
        mock_payload = {
            'sub': 'google-sub-999',
            'email': 'verified.student@gmail.com',
            'email_verified': True,
            'name': 'Verified Student',
            'aud': test_client_id,
        }
        web = Client()
        with override_settings(GOOGLE_CLIENT_ID=test_client_id):
            auth_res = web.get('/auth/')
            self.assertEqual(auth_res['Cross-Origin-Opener-Policy'], 'same-origin-allow-popups')
            self.assertContains(auth_res, 'https://accounts.google.com/gsi/client')
            self.assertContains(auth_res, test_client_id)

            # 1. First-time Google sign-in redirects to /onboarding/
            with patch('core.views.google_id_token.verify_oauth2_token', return_value=mock_payload) as mock_verify:
                res = web.post(
                    '/api/auth/google/',
                    data={'credential': 'fake-google-id-token'},
                    content_type='application/json',
                )
            mock_verify.assert_called_once()
            self.assertEqual(mock_verify.call_args[1]['audience'], test_client_id)

        self.assertEqual(res.status_code, 200)
        payload = res.json()
        self.assertTrue(payload['ok'])
        self.assertEqual(payload['redirect_url'], '/onboarding/')
        self.assertEqual(payload['sub'], 'google-sub-999')
        self.assertFalse(payload['onboarding_completed'])

        # 2. Protected /dashboard/ redirects incomplete onboarding to /onboarding/
        dash_redirect = web.get('/dashboard/')
        self.assertEqual(dash_redirect.status_code, 302)
        self.assertEqual(dash_redirect['Location'], '/onboarding/')

        # 3. /onboarding/ pre-fills editable Google display name
        onboard_res = web.get('/onboarding/')
        self.assertEqual(onboard_res.status_code, 200)
        self.assertContains(onboard_res, 'Verified Student')

        # 4. Submitting onboarding saves edited Name + Persona and redirects to /dashboard/
        save_res = web.post(
            '/api/onboarding/',
            data={'name': 'Aadi Pandey', 'persona': 'professional'},
            content_type='application/json',
        )
        self.assertEqual(save_res.status_code, 200)
        self.assertEqual(save_res.json()['redirect_url'], '/dashboard/')

        user = User.objects.get(email='verified.student@gmail.com')
        self.assertEqual(user.get_full_name(), 'Aadi Pandey')
        self.assertEqual(user.profile.persona, 'professional')
        self.assertTrue(user.profile.onboarding_completed)

        # 5. Dashboard renders Live-Only view with saved Name, Persona, Sync Token, and NO Demo Data toggle
        dash_res = web.get('/dashboard/')
        self.assertEqual(dash_res.status_code, 200)
        dash_html = dash_res.content.decode('utf-8')
        self.assertIn('Aadi Pandey', dash_html)
        self.assertIn('professional', dash_html)
        self.assertIn('Copy Token', dash_html)
        self.assertNotIn('Demo Data', dash_html)
        self.assertNotIn('loadDemoFallback', dash_html)

        # 6. Returning user signing in again goes directly to /dashboard/
        web.logout()
        with override_settings(GOOGLE_CLIENT_ID=test_client_id):
            with patch('core.views.google_id_token.verify_oauth2_token', return_value=mock_payload):
                ret_res = web.post(
                    '/api/auth/google/',
                    data={'credential': 'fake-google-id-token'},
                    content_type='application/json',
                )
        self.assertEqual(ret_res.status_code, 200)
        self.assertEqual(ret_res.json()['redirect_url'], '/dashboard/')
        self.assertTrue(ret_res.json()['onboarding_completed'])

    def test_extension_token_validation_and_live_sync_flow(self):
        # Invalid token rejected with 401
        api = APIClient()
        api.credentials(HTTP_AUTHORIZATION='Token invalid_token_12345')
        bad_res = api.get('/api/summary/')
        self.assertEqual(bad_res.status_code, 401)

        # Valid token returns user's saved display name, persona, and accepts live usage sync
        u = User.objects.create_user(username='extuser', email='ext@example.com', first_name='Riya', last_name='Sharma', password='pw')
        from core.models import UserProfile
        UserProfile.objects.create(user=u, persona='creator', onboarding_completed=True)
        tok = Token.objects.create(user=u)

        api.credentials(HTTP_AUTHORIZATION=f'Token {tok.key}')
        today = datetime.date.today().isoformat()
        sync_res = api.post('/api/usage/', [{'website_url': 'github.com', 'time_spent_seconds': 900, 'date': today}], format='json')
        self.assertEqual(sync_res.status_code, 200)

        sum_res = api.get('/api/summary/')
        self.assertEqual(sum_res.status_code, 200)
        self.assertEqual(sum_res.data['user']['name'], 'Riya Sharma')
        self.assertEqual(sum_res.data['user']['persona'], 'creator')
        self.assertEqual(sum_res.data['stats']['productive_seconds'], 900)

        # Updating persona via PATCH /api/settings/ works cleanly without NameError
        patch_res = api.patch('/api/settings/', {'persona': 'professional'}, format='json')
        self.assertEqual(patch_res.status_code, 200)
        self.assertEqual(patch_res.data['persona'], 'professional')

    def test_google_id_token_validation_failures(self):
        from unittest.mock import patch
        from django.test import override_settings, Client

        test_client_id = '736282724068-6eeb03jt5jk7rm9pu05dqg0ip0imk0s5.apps.googleusercontent.com'
        web = Client()

        # Missing credential
        res_missing = web.post('/api/auth/google/', data={}, content_type='application/json')
        self.assertEqual(res_missing.status_code, 400)

        # Missing server GOOGLE_CLIENT_ID
        with override_settings(GOOGLE_CLIENT_ID=''):
            with patch('os.environ.get', return_value=''):
                res_no_cfg = web.post(
                    '/api/auth/google/',
                    data={'credential': 'some-token'},
                    content_type='application/json',
                )
        self.assertEqual(res_no_cfg.status_code, 400)

        # Invalid/expired token raises ValueError
        with override_settings(GOOGLE_CLIENT_ID=test_client_id):
            with patch('core.views.google_id_token.verify_oauth2_token', side_effect=ValueError('Wrong audience')):
                res_bad = web.post(
                    '/api/auth/google/',
                    data={'credential': 'bad-token'},
                    content_type='application/json',
                )
        self.assertEqual(res_bad.status_code, 401)
        self.assertNotIn('_auth_user_id', web.session)

        # Unverified Google email rejected
        unverified = {'sub': 'sub-2', 'email': 'unverified@gmail.com', 'email_verified': False}
        with override_settings(GOOGLE_CLIENT_ID=test_client_id):
            with patch('core.views.google_id_token.verify_oauth2_token', return_value=unverified):
                res_unverified = web.post(
                    '/api/auth/google/',
                    data={'credential': 'unverified-token'},
                    content_type='application/json',
                )
        self.assertEqual(res_unverified.status_code, 401)
        self.assertFalse(User.objects.filter(email='unverified@gmail.com').exists())




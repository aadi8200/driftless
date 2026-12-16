import logging
import sys
from django.apps import AppConfig


logger = logging.getLogger(__name__)


class CoreConfig(AppConfig):
    default_auto_field = 'django.db.models.BigAutoField'
    name = 'core'

    def ready(self):
        # Log safe runtime/template/static verification on server boot without affecting CLI checks/migrations.
        if any(cmd in sys.argv for cmd in ('collectstatic', 'migrate', 'makemigrations', 'check', 'test')):
            return
        try:
            from .diagnostics import get_deploy_diagnostics
            diag = get_deploy_diagnostics()
            logger.info(
                "[DRIFTLESS DEPLOY] marker=%s commit=%s service=%s url=%s auth_title=%r has_video_tag=%s static_video=%s",
                diag['build_marker'],
                diag['git_commit'],
                diag['render_service_id'],
                diag['render_external_url'],
                diag['auth_template_title'],
                diag['auth_template_has_hero_video'],
                diag['hero_video_in_static_root'],
            )
        except Exception:
            pass

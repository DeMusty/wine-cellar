import logging
import uuid

from django.conf import settings
from django.contrib.auth import get_user_model
from django.db import transaction
from django.http import HttpResponseBadRequest, JsonResponse
from django.shortcuts import redirect
from django.urls import reverse, reverse_lazy
from django.utils import translation
from django.utils.http import url_has_allowed_host_and_scheme
from django.utils.translation import gettext as _
from django.views import View
from django.views.generic import TemplateView, UpdateView

from wine_cellar.apps.user.forms import UserSettingsForm
from wine_cellar.apps.user.models import UserSettings
from wine_cellar.apps.user.whats_new import (
    WHATS_NEW_CACHE_TIMEOUT,
    get_latest_whats_new_version,
    whats_new_cache,
    whats_new_cache_key,
)

logger = logging.getLogger(__name__)


class UserSettingsView(UpdateView):
    template_name = "settings.html"
    form_class = UserSettingsForm
    success_url = reverse_lazy("user-settings")

    def form_valid(self, form):
        response = super().form_valid(form)
        user_language = form.cleaned_data["language"]
        translation.activate(user_language)
        response.set_cookie(settings.LANGUAGE_COOKIE_NAME, user_language)
        return response

    def get_object(self, queryset=None):
        user = self.request.user
        return get_user_settings(user)


class BackgroundRemovalSettingsView(TemplateView):
    template_name = "background_removal_settings.html"

    def get_context_data(self, **kwargs):
        from wine_cellar.apps.wine.background_removal import (
            job_is_active,
            service_ready,
        )
        from wine_cellar.apps.wine.models import BackgroundRemovalJob

        context = super().get_context_data(**kwargs)
        job = BackgroundRemovalJob.objects.filter(user=self.request.user).first()
        context["background_removal_configured"] = bool(settings.BACKGROUND_REMOVAL_URL)
        context["background_removal_ready"] = service_ready()
        context["background_removal_job"] = job
        context["background_removal_active"] = job_is_active(job)
        context["background_removal_stale"] = bool(
            job and job.status in ("pending", "running") and not job_is_active(job)
        )
        context["background_removal_start_failed"] = (
            self.request.GET.get("background_removal") == "unavailable"
        )
        return context


class BackgroundRemovalStartView(View):
    http_method_names = ["post"]

    def post(self, request):
        from wine_cellar.apps.wine.background_removal import (
            job_is_active,
            remove_wine_image_backgrounds,
            service_ready,
        )
        from wine_cellar.apps.wine.models import BackgroundRemovalJob

        operation = request.POST.get("operation", "remove")
        if operation not in ("remove", "center"):
            return HttpResponseBadRequest("Unknown thumbnail operation")
        if operation == "remove" and not service_ready():
            url = reverse("background-removal-settings")
            return redirect(f"{url}?background_removal=unavailable")
        with transaction.atomic():
            get_user_model().objects.select_for_update().get(pk=request.user.pk)
            job = BackgroundRemovalJob.objects.filter(user=request.user).first()
            if job_is_active(job):
                return redirect("background-removal-settings")
            token = uuid.uuid4().hex
            BackgroundRemovalJob.objects.update_or_create(
                user=request.user,
                defaults={
                    "token": token,
                    "status": "pending",
                    "total": 0,
                    "processed": 0,
                    "failed": 0,
                    "skipped": 0,
                },
            )
        try:
            if operation == "center":
                remove_wine_image_backgrounds.delay(
                    request.user.pk, token, center_existing=True
                )
            else:
                remove_wine_image_backgrounds.delay(request.user.pk, token)
        except Exception:
            logger.exception(
                "Could not queue background removal job for user %s", request.user.pk
            )
            BackgroundRemovalJob.objects.filter(
                user=request.user, token=token, status="pending"
            ).update(status="error")
        return redirect("background-removal-settings")


class BackgroundRemovalStatusView(View):
    http_method_names = ["get"]

    def get(self, request):
        from wine_cellar.apps.wine.background_removal import (
            job_is_active,
            service_ready,
        )
        from wine_cellar.apps.wine.models import BackgroundRemovalJob

        job = BackgroundRemovalJob.objects.filter(user=request.user).first()
        if not job:
            return JsonResponse(
                {"message": str(_("The job no longer exists."))}, status=404
            )

        active = bool(job_is_active(job))
        if active:
            message = _("Thumbnail processing is in progress.")
        elif job.status in ("pending", "running"):
            message = _("The previous job stopped responding. You can start it again.")
        elif job.status == "error":
            message = _("The job could not finish. You can retry the remaining images.")
        else:
            message = _("Thumbnail processing job finished.")

        counts = _(
            "Processed: %(processed)s / %(total)s. Failed: %(failed)s. "
            "Skipped: %(skipped)s."
        ) % {
            "processed": job.processed,
            "total": job.total,
            "failed": job.failed,
            "skipped": job.skipped,
        }
        ready = service_ready() if not active else False
        service_message = ""
        if not active and not settings.BACKGROUND_REMOVAL_URL:
            service_message = _("Background removal is not configured.")
        elif not active and not ready:
            service_message = _(
                "The background removal service is unavailable. "
                "Try again when it is ready."
            )
        return JsonResponse(
            {
                "active": active,
                "message": str(message),
                "counts": counts,
                "ready": ready,
                "center_ready": not active,
                "service_message": str(service_message),
            },
            headers={"Cache-Control": "no-store"},
        )


def get_user_settings(user):
    if not hasattr(user, "user_settings"):
        user.user_settings = UserSettings()
    return user.user_settings


class WhatsNewDismissView(View):
    http_method_names = ["post"]

    def post(self, request, *args, **kwargs):
        user_settings = get_user_settings(request.user)
        new_version = get_latest_whats_new_version()
        user_settings.last_seen_whats_new_version = new_version
        user_settings.save()

        whats_new_cache.set(
            whats_new_cache_key(request.user.pk),
            new_version,
            timeout=WHATS_NEW_CACHE_TIMEOUT,
        )

        next_url = request.POST.get("next")
        if next_url and url_has_allowed_host_and_scheme(
            next_url,
            allowed_hosts={request.get_host()},
            require_https=request.is_secure(),
        ):
            return redirect(next_url)
        return redirect("homepage")

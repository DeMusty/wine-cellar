import io
import logging
import math
from datetime import timedelta
from functools import partial

import requests
from celery import shared_task
from django.conf import settings
from django.core.files.base import ContentFile
from django.db import transaction
from django.db.models import F, Q
from django.utils import timezone
from PIL import Image, ImageOps, UnidentifiedImageError

from wine_cellar.apps.wine.models import BackgroundRemovalJob, WineImage

logger = logging.getLogger(__name__)
STALE_AFTER = timedelta(minutes=5)
THUMBNAIL_SIZE = (168, 225)


def service_ready():
    if not settings.BACKGROUND_REMOVAL_URL:
        return False
    try:
        response = requests.get(
            f"{settings.BACKGROUND_REMOVAL_URL}/ready",
            timeout=(2, 2),
            allow_redirects=False,
        )
        return response.status_code == 200 and response.json().get("status") == "ready"
    except (requests.RequestException, ValueError, AttributeError):
        logger.info("Background removal service is unavailable", exc_info=True)
        return False


def job_is_active(job):
    return (
        job
        and job.status in ("pending", "running")
        and job.updated >= timezone.now() - STALE_AFTER
    )


def _center_thumbnail(image):
    if image.format != "PNG" or "A" not in image.getbands():
        raise ValueError("Background removal did not return a transparent PNG")
    image = image.convert("RGBA")
    alpha = image.getchannel("A")
    bounds = alpha.point(lambda value: 255 if value >= 8 else 0).getbbox()
    if not bounds:
        raise ValueError("The image has no visible foreground")

    left, top, right, bottom = bounds
    pad_x = max(1, math.ceil((right - left) * 0.03))
    pad_y = max(1, math.ceil((bottom - top) * 0.03))
    cropped = image.crop(
        (
            max(0, left - pad_x),
            max(0, top - pad_y),
            min(image.width, right + pad_x),
            min(image.height, bottom + pad_y),
        )
    )
    width, height = THUMBNAIL_SIZE
    scale = min((width * 0.9) / cropped.width, (height * 0.9) / cropped.height)
    cropped = cropped.resize(
        (max(1, round(cropped.width * scale)), max(1, round(cropped.height * scale))),
        Image.Resampling.LANCZOS,
    )
    canvas = Image.new("RGBA", THUMBNAIL_SIZE, (0, 0, 0, 0))
    canvas.paste(
        cropped, ((width - cropped.width) // 2, (height - cropped.height) // 2)
    )
    output = io.BytesIO()
    canvas.save(output, format="PNG")
    return output.getvalue()


def _process_image(image):
    with image.image.open("rb") as source:
        with Image.open(source) as original:
            oriented = ImageOps.exif_transpose(original)
            mode = (
                "RGBA"
                if "A" in oriented.getbands() or "transparency" in oriented.info
                else "RGB"
            )
            oriented = oriented.convert(mode)
            data = io.BytesIO()
            oriented.save(data, format="PNG")

    response = requests.post(
        f"{settings.BACKGROUND_REMOVAL_URL}/v1/remove-background",
        files={"image": ("image.png", data.getvalue(), "image/png")},
        timeout=(5, 120),
        allow_redirects=False,
    )
    if response.status_code == 503:
        raise requests.ConnectionError("Background removal service is not ready")
    response.raise_for_status()
    if response.status_code != 200:
        raise ValueError(f"Unexpected response status: {response.status_code}")
    with Image.open(io.BytesIO(response.content)) as result:
        return _center_thumbnail(result)


def _process_existing_thumbnail(image):
    with image.background_removed_thumbnail.open("rb") as source:
        with Image.open(source) as thumbnail:
            return _center_thumbnail(thumbnail)


def _delete_replaced_thumbnail(storage, name):
    try:
        storage.delete(name)
    except Exception:
        logger.exception(
            "Could not delete replaced background-removed thumbnail %s", name
        )


@shared_task(name="remove_wine_image_backgrounds")
def remove_wine_image_backgrounds(user_id, token, center_existing=False):
    try:
        _remove_wine_image_backgrounds(user_id, token, center_existing)
    except Exception:
        logger.exception("Background removal job failed for user %s", user_id)
        BackgroundRemovalJob.objects.filter(
            user_id=user_id, token=token, status__in=["pending", "running"]
        ).update(status="error", updated=timezone.now())
        raise


def _remove_wine_image_backgrounds(user_id, token, center_existing):
    if not center_existing and not settings.BACKGROUND_REMOVAL_URL:
        BackgroundRemovalJob.objects.filter(
            user_id=user_id, token=token, status="pending"
        ).update(status="error", updated=timezone.now())
        return
    if not BackgroundRemovalJob.objects.filter(
        user_id=user_id, token=token, status="pending"
    ).update(status="running", updated=timezone.now()):
        return

    images = WineImage.objects.filter(user_id=user_id)
    if center_existing:
        images = images.filter(background_removed_centered=False).exclude(
            Q(background_removed_thumbnail="")
            | Q(background_removed_thumbnail__isnull=True)
        )
    else:
        images = images.filter(
            Q(background_removed_thumbnail="")
            | Q(background_removed_thumbnail__isnull=True)
        )
    image_ids = list(images.order_by("pk").values_list("pk", flat=True))
    BackgroundRemovalJob.objects.filter(user_id=user_id, token=token).update(
        total=len(image_ids), updated=timezone.now()
    )
    for image_id in image_ids:
        if not BackgroundRemovalJob.objects.filter(
            user_id=user_id, token=token, status="running"
        ).exists():
            return
        image = WineImage.objects.filter(pk=image_id, user_id=user_id).first()
        if (
            not image
            or not image.image
            or (
                center_existing
                and (
                    not image.background_removed_thumbnail
                    or image.background_removed_centered
                )
            )
            or (not center_existing and image.background_removed_thumbnail)
        ):
            _increment_job(user_id, token, "skipped")
            continue
        source_name = image.image.name
        previous_thumbnail = image.background_removed_thumbnail.name
        try:
            output = (
                _process_existing_thumbnail(image)
                if center_existing
                else _process_image(image)
            )
        except (requests.ConnectionError, requests.Timeout):
            logger.warning("Background removal service unavailable", exc_info=True)
            BackgroundRemovalJob.objects.filter(user_id=user_id, token=token).update(
                status="error", updated=timezone.now()
            )
            return
        except (requests.RequestException, OSError, ValueError, UnidentifiedImageError):
            logger.warning(
                "Background removal failed for image %s", image_id, exc_info=True
            )
            _increment_job(user_id, token, "failed")
            continue

        saved = None
        try:
            with transaction.atomic():
                job = (
                    BackgroundRemovalJob.objects.select_for_update()
                    .filter(user_id=user_id, token=token, status="running")
                    .first()
                )
                if not job:
                    return
                current = (
                    WineImage.objects.select_for_update()
                    .filter(pk=image_id, user_id=user_id, image=source_name)
                    .first()
                )
                if (
                    not current
                    or current.background_removed_thumbnail.name != previous_thumbnail
                    or (center_existing and current.background_removed_centered)
                ):
                    job.skipped += 1
                else:
                    old_storage = current.background_removed_thumbnail.storage
                    current.background_removed_thumbnail.save(
                        f"background_removed_{image_id}.png",
                        ContentFile(output),
                        save=False,
                    )
                    saved = current.background_removed_thumbnail
                    current.background_removed_centered = True
                    current.save(
                        update_fields=[
                            "background_removed_thumbnail",
                            "background_removed_centered",
                        ]
                    )
                    if previous_thumbnail:
                        transaction.on_commit(
                            partial(
                                _delete_replaced_thumbnail,
                                old_storage,
                                previous_thumbnail,
                            )
                        )
                    job.processed += 1
                job.save(update_fields=["processed", "skipped", "updated"])
        except Exception:
            if saved:
                saved.delete(save=False)
            raise

    BackgroundRemovalJob.objects.filter(
        user_id=user_id, token=token, status="running"
    ).update(status="done", updated=timezone.now())


def _increment_job(user_id, token, field):
    BackgroundRemovalJob.objects.filter(
        user_id=user_id, token=token, status="running"
    ).update(**{field: F(field) + 1}, updated=timezone.now())

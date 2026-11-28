import io
from datetime import timedelta
from types import SimpleNamespace
from unittest.mock import Mock

import pytest
import requests
from django.core.files.base import ContentFile
from django.urls import reverse
from django.utils import timezone
from PIL import Image, ImageDraw

from wine_cellar.apps.wine.background_removal import (
    _center_thumbnail,
    remove_wine_image_backgrounds,
)
from wine_cellar.apps.wine.models import BackgroundRemovalJob, ImageType, WineImage


def png_bytes(mode="RGBA", size=(400, 600)):
    output = io.BytesIO()
    image = Image.new(mode, size, (255, 0, 0, 0) if mode == "RGBA" else "red")
    if mode == "RGBA":
        ImageDraw.Draw(image).rectangle(
            (size[0] * 0.6, size[1] * 0.3, size[0] * 0.75, size[1] * 0.8),
            fill=(255, 0, 0, 255),
        )
    image.save(output, format="PNG")
    return output.getvalue()


def response(content=None, status=200):
    return SimpleNamespace(
        status_code=status,
        content=content,
        json=lambda: {"status": "ready"},
        raise_for_status=lambda: None,
    )


@pytest.mark.django_db
def test_job_creates_separate_transparent_thumbnails_and_only_processes_owner(
    settings,
    tmp_path,
    monkeypatch,
    user,
    user_factory,
    vintage_factory,
    wine_image_factory,
):
    settings.MEDIA_ROOT = tmp_path
    settings.BACKGROUND_REMOVAL_URL = "http://withoutbg/api"
    vintage = vintage_factory(user=user)
    front = wine_image_factory(user=user, vintage=vintage, image_type=ImageType.FRONT)
    back = wine_image_factory(user=user, vintage=vintage, image_type=ImageType.BACK)
    other_user = user_factory()
    other = wine_image_factory(
        user=other_user, vintage=vintage_factory(user=other_user)
    )
    original = front.image.read()
    thumbnail = front.thumbnail.read()
    post = Mock(return_value=response(png_bytes()))
    monkeypatch.setattr("wine_cellar.apps.wine.background_removal.requests.post", post)

    job = BackgroundRemovalJob.objects.create(
        user=user, token="first", status="pending"
    )
    remove_wine_image_backgrounds(user.pk, job.token)
    job.refresh_from_db()
    front.refresh_from_db()
    back.refresh_from_db()
    other.refresh_from_db()

    assert (job.status, job.total, job.processed, job.failed) == ("done", 2, 2, 0)
    assert post.call_count == 2
    assert post.call_args.args[0] == "http://withoutbg/api/v1/remove-background"
    assert front.image.read() == original
    assert front.thumbnail.read() == thumbnail
    assert not other.background_removed_thumbnail
    with front.background_removed_thumbnail.open("rb") as f:
        with Image.open(f) as result:
            assert result.mode == "RGBA"
            assert result.size == (168, 225)
            assert result.getpixel((0, 0))[3] == 0
            left, top, right, bottom = result.getchannel("A").getbbox()
            assert abs((left + right) / 2 - 84) <= 1
            assert abs((top + bottom) / 2 - 112.5) <= 1
            assert bottom - top >= 180
            assert top > 0 and bottom < 225
    assert vintage.image_thumbnail == front.background_removed_thumbnail.url
    assert vintage.image_urls[0] == front.image.url
    assert vintage.image_thumbnails == [
        front.background_removed_thumbnail.url,
        back.background_removed_thumbnail.url,
    ]

    job.token = "second"
    job.status = "pending"
    job.processed = 0
    job.save()
    remove_wine_image_backgrounds(user.pk, job.token)
    job.refresh_from_db()
    assert (job.total, job.processed) == (0, 0)
    assert post.call_count == 2


@pytest.mark.django_db
def test_service_outage_stops_job_and_retry_processes_remaining(
    settings, tmp_path, monkeypatch, user, vintage_factory, wine_image_factory
):
    settings.MEDIA_ROOT = tmp_path
    settings.BACKGROUND_REMOVAL_URL = "http://withoutbg/api"
    vintage = vintage_factory(user=user)
    first = wine_image_factory(user=user, vintage=vintage)
    second = wine_image_factory(user=user, vintage=vintage)
    post = Mock(
        side_effect=[response(png_bytes()), requests.ConnectionError("offline")]
    )
    monkeypatch.setattr("wine_cellar.apps.wine.background_removal.requests.post", post)
    job = BackgroundRemovalJob.objects.create(
        user=user, token="first", status="pending"
    )
    remove_wine_image_backgrounds(user.pk, job.token)
    job.refresh_from_db()
    first.refresh_from_db()
    second.refresh_from_db()
    assert (job.status, job.processed, job.total) == ("error", 1, 2)
    assert first.background_removed_thumbnail
    assert not second.background_removed_thumbnail

    job.token = "retry"
    job.status = "pending"
    job.processed = 0
    job.save()
    post.side_effect = None
    post.return_value = response(png_bytes())
    remove_wine_image_backgrounds(user.pk, job.token)
    job.refresh_from_db()
    assert (job.status, job.total, job.processed) == ("done", 1, 1)


@pytest.mark.django_db
def test_changed_image_and_invalid_result_are_not_saved(
    settings, tmp_path, monkeypatch, user, vintage_factory, wine_image_factory
):
    settings.MEDIA_ROOT = tmp_path
    settings.BACKGROUND_REMOVAL_URL = "http://withoutbg/api"
    vintage = vintage_factory(user=user)
    changed = wine_image_factory(user=user, vintage=vintage)
    invalid = wine_image_factory(user=user, vintage=vintage)

    def process(*args, **kwargs):
        if WineImage.objects.filter(pk=changed.pk, image=changed.image.name).exists():
            WineImage.objects.filter(pk=changed.pk).update(image="new-image.png")
            return response(png_bytes())
        return response(png_bytes(mode="RGB"))

    monkeypatch.setattr(
        "wine_cellar.apps.wine.background_removal.requests.post", process
    )
    job = BackgroundRemovalJob.objects.create(
        user=user, token="first", status="pending"
    )
    remove_wine_image_backgrounds(user.pk, job.token)
    job.refresh_from_db()
    changed.refresh_from_db()
    invalid.refresh_from_db()
    assert (job.status, job.processed, job.failed, job.skipped) == ("done", 0, 1, 1)
    assert not changed.background_removed_thumbnail
    assert not invalid.background_removed_thumbnail


@pytest.mark.django_db
def test_settings_visible_disabled_and_start_protected(
    settings, client, user, monkeypatch
):
    client.force_login(user)
    settings.BACKGROUND_REMOVAL_URL = ""
    page = client.get(reverse("background-removal-settings"))
    assert b"Remove backgrounds" in page.content
    assert b"Background removal is not configured" in page.content
    assert b"disabled" in page.content
    result = client.post(reverse("background-removal-start"))
    assert (
        result.url
        == f"{reverse('background-removal-settings')}?background_removal=unavailable"
    )
    assert not BackgroundRemovalJob.objects.filter(user=user).exists()

    settings.BACKGROUND_REMOVAL_URL = "http://withoutbg/api"
    get = Mock(side_effect=requests.ConnectionError("offline"))
    monkeypatch.setattr("wine_cellar.apps.wine.background_removal.requests.get", get)
    page = client.get(reverse("background-removal-settings"))
    assert b"service is unavailable" in page.content
    client.post(reverse("background-removal-start"))
    assert not BackgroundRemovalJob.objects.filter(user=user).exists()


@pytest.mark.django_db
def test_start_rejects_duplicate_and_allows_stale_job(
    settings, client, user, monkeypatch
):
    settings.BACKGROUND_REMOVAL_URL = "http://withoutbg/api"
    client.force_login(user)
    monkeypatch.setattr(
        "wine_cellar.apps.wine.background_removal.requests.get",
        Mock(return_value=response()),
    )
    delay = Mock()
    monkeypatch.setattr(remove_wine_image_backgrounds, "delay", delay)
    url = reverse("background-removal-start")
    result = client.post(url)
    assert result.url == reverse("background-removal-settings")
    job = BackgroundRemovalJob.objects.get(user=user)
    token = job.token
    result = client.post(url)
    assert result.url == reverse("background-removal-settings")
    assert delay.call_count == 1
    BackgroundRemovalJob.objects.filter(pk=job.pk).update(
        updated=timezone.now() - timedelta(minutes=6)
    )
    client.post(url)
    job.refresh_from_db()
    assert job.token != token
    assert delay.call_count == 2
    remove_wine_image_backgrounds(user.pk, token)
    job.refresh_from_db()
    assert job.status == "pending"


@pytest.mark.django_db
def test_status_reports_completion_and_is_scoped_to_user(
    settings, client, user, user_factory, monkeypatch
):
    settings.BACKGROUND_REMOVAL_URL = "http://withoutbg/api"
    monkeypatch.setattr(
        "wine_cellar.apps.wine.background_removal.requests.get",
        Mock(return_value=response()),
    )
    job = BackgroundRemovalJob.objects.create(
        user=user, token="job", status="running", total=1
    )
    url = reverse("background-removal-status")
    client.force_login(user_factory())
    assert client.get(url).status_code == 404
    client.force_login(user)
    assert client.get(url).json()["active"] is True
    job.status = "done"
    job.failed = 1
    job.save()
    result = client.get(url).json()
    assert result["active"] is False
    assert result["ready"] is True
    assert result["message"] == "Thumbnail processing job finished."
    assert result["counts"] == "Processed: 0 / 1. Failed: 1. Skipped: 0."


@pytest.mark.django_db
def test_center_existing_thumbnails_without_service(
    settings,
    tmp_path,
    monkeypatch,
    user,
    user_factory,
    vintage_factory,
    wine_image_factory,
    django_capture_on_commit_callbacks,
):
    settings.MEDIA_ROOT = tmp_path
    settings.BACKGROUND_REMOVAL_URL = ""
    image = wine_image_factory(user=user, vintage=vintage_factory(user=user))
    image.background_removed_thumbnail.save("old.png", ContentFile(png_bytes()))
    other_user = user_factory()
    other = wine_image_factory(
        user=other_user, vintage=vintage_factory(user=other_user)
    )
    other.background_removed_thumbnail.save("other.png", ContentFile(png_bytes()))
    old_name = image.background_removed_thumbnail.name
    storage = image.background_removed_thumbnail.storage
    original = image.image.read()
    thumbnail = image.thumbnail.read()
    monkeypatch.setattr(
        "wine_cellar.apps.wine.background_removal.requests.post",
        Mock(side_effect=AssertionError("Service must not be called")),
    )
    job = BackgroundRemovalJob.objects.create(
        user=user, token="center", status="pending"
    )
    with django_capture_on_commit_callbacks(execute=True):
        remove_wine_image_backgrounds(user.pk, job.token, center_existing=True)
    job.refresh_from_db()
    image.refresh_from_db()
    other.refresh_from_db()
    assert (job.status, job.total, job.processed, job.failed) == ("done", 1, 1, 0)
    assert image.background_removed_centered
    assert not other.background_removed_centered
    assert image.background_removed_thumbnail.name != old_name
    assert not storage.exists(old_name)
    assert image.image.read() == original
    assert image.thumbnail.read() == thumbnail
    with image.background_removed_thumbnail.open("rb") as f, Image.open(f) as result:
        assert result.size == (168, 225)
        left, top, right, bottom = result.getchannel("A").getbbox()
        assert abs((left + right) / 2 - 84) <= 1
        assert abs((top + bottom) / 2 - 112.5) <= 1

    job.token = "again"
    job.status = "pending"
    job.processed = 0
    job.save()
    remove_wine_image_backgrounds(user.pk, job.token, center_existing=True)
    job.refresh_from_db()
    assert (job.total, job.processed) == (0, 0)


def test_center_rejects_empty_alpha_and_fits_wide_subject():
    empty = io.BytesIO()
    Image.new("RGBA", (100, 100)).save(empty, format="PNG")
    with Image.open(io.BytesIO(empty.getvalue())) as image:
        with pytest.raises(ValueError, match="no visible foreground"):
            _center_thumbnail(image)
    with Image.open(io.BytesIO(png_bytes(size=(600, 150)))) as image:
        result = _center_thumbnail(image)
    with Image.open(io.BytesIO(result)) as image:
        left, top, right, bottom = image.getchannel("A").getbbox()
        assert 0 < left < right < 168
        assert 0 < top < bottom < 225
        assert abs((left + right) / 2 - 84) <= 1
        assert abs((top + bottom) / 2 - 112.5) <= 1


@pytest.mark.django_db
def test_center_preserves_thumbnail_on_invalid_or_changed_input(
    settings, tmp_path, monkeypatch, user, vintage_factory, wine_image_factory
):
    settings.MEDIA_ROOT = tmp_path
    settings.BACKGROUND_REMOVAL_URL = ""
    vintage = vintage_factory(user=user)
    changed = wine_image_factory(user=user, vintage=vintage)
    changed.background_removed_thumbnail.save("old.png", ContentFile(png_bytes()))
    invalid = wine_image_factory(user=user, vintage=vintage)
    empty = io.BytesIO()
    Image.new("RGBA", (100, 100)).save(empty, format="PNG")
    invalid.background_removed_thumbnail.save(
        "empty.png", ContentFile(empty.getvalue())
    )
    old_name = changed.background_removed_thumbnail.name
    invalid_name = invalid.background_removed_thumbnail.name

    from wine_cellar.apps.wine import background_removal

    process = background_removal._process_existing_thumbnail

    def replace_during_processing(image):
        output = process(image)
        if image.pk == changed.pk:
            WineImage.objects.filter(pk=image.pk).update(
                background_removed_thumbnail="new-thumbnail.png"
            )
        return output

    monkeypatch.setattr(
        background_removal, "_process_existing_thumbnail", replace_during_processing
    )
    job = BackgroundRemovalJob.objects.create(
        user=user, token="center", status="pending"
    )
    remove_wine_image_backgrounds(user.pk, job.token, center_existing=True)
    job.refresh_from_db()
    changed.refresh_from_db()
    invalid.refresh_from_db()
    assert (job.status, job.processed, job.skipped, job.failed) == ("done", 0, 1, 1)
    assert changed.background_removed_thumbnail.name == "new-thumbnail.png"
    assert changed.background_removed_thumbnail.storage.exists(old_name)
    assert invalid.background_removed_thumbnail.name == invalid_name
    assert invalid.background_removed_thumbnail.storage.exists(invalid_name)
    assert not invalid.background_removed_centered


@pytest.mark.django_db
def test_center_action_available_without_service_and_respects_active_job(
    settings, client, user, monkeypatch
):
    settings.BACKGROUND_REMOVAL_URL = ""
    client.force_login(user)
    delay = Mock()
    monkeypatch.setattr(remove_wine_image_backgrounds, "delay", delay)
    page = client.get(reverse("background-removal-settings"))
    assert b"Center existing thumbnails" in page.content
    url = reverse("background-removal-start")
    result = client.post(url, {"operation": "center"})
    assert result.url == reverse("background-removal-settings")
    assert delay.call_count == 1
    assert delay.call_args.kwargs == {"center_existing": True}
    client.post(url, {"operation": "center"})
    assert delay.call_count == 1
    assert client.post(url, {"operation": "invalid"}).status_code == 400


@pytest.mark.django_db(transaction=True)
def test_deleting_image_cleans_up_only_processed_thumbnail(
    settings, tmp_path, user, vintage_factory, wine_image_factory
):
    settings.MEDIA_ROOT = tmp_path
    image = wine_image_factory(user=user, vintage=vintage_factory(user=user))
    stale_image = WineImage.objects.get(pk=image.pk)
    image.background_removed_thumbnail.save("processed.png", ContentFile(png_bytes()))
    original_name = image.image.name
    processed_name = image.background_removed_thumbnail.name
    storage = image.background_removed_thumbnail.storage
    stale_image.delete()
    assert not storage.exists(processed_name)
    assert storage.exists(original_name)

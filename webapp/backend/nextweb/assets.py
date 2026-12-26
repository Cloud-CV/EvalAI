"""Check files before storing them. Never extract or execute an uploaded script."""

import stat
import warnings
from pathlib import PurePosixPath
from zipfile import BadZipFile, ZipFile

from botocore.exceptions import ClientError
from challenges.models import ChallengePhase
from django.db import transaction
from django.http import FileResponse, Http404, HttpResponse
from django.shortcuts import get_object_or_404
from django.utils import timezone
from PIL import Image, UnidentifiedImageError
from rest_framework.decorators import (
    api_view,
    permission_classes,
    throttle_classes,
)
from rest_framework.exceptions import ValidationError
from rest_framework.permissions import AllowAny
from rest_framework.response import Response

from .access import challenge_for, is_host, member_api, require_host
from .control import local, record
from .preview import draw_title
from .scorers import MAX_BYTES, InvalidPredictions, kind_for, lines


def checked_zip(upload):
    if (
        not upload.name.lower().endswith(".zip")
        or upload.size > 128 * 1024 * 1024
    ):
        raise ValidationError("Choose a ZIP file up to 128 MB.")
    try:
        with ZipFile(upload) as archive:
            files = archive.infolist()
            if (
                not files
                or len(files) > 4096
                or sum(item.file_size for item in files) > 512 * 1024 * 1024
            ):
                raise ValidationError(
                    "The archive is empty or too large when opened."
                )
            names = set()
            for item in files:
                path = PurePosixPath(item.filename)
                if (
                    path.is_absolute()
                    or ".." in path.parts
                    or "\\" in item.filename
                    or ":" in item.filename
                    or stat.S_ISLNK(item.external_attr >> 16)
                    or item.flag_bits & 1
                    or item.filename in names
                ):
                    raise ValidationError(
                        "Use only unique, relative paths and regular files."
                    )
                names.add(item.filename)
            if (
                not any(not item.is_dir() for item in files)
                or archive.testzip() is not None
            ):
                raise ValidationError(
                    "The archive contains no readable files."
                )
            return names
    except (
        BadZipFile,
        OSError,
        ValueError,
        RuntimeError,
        NotImplementedError,
    ) as exc:
        raise ValidationError("Choose a valid unencrypted ZIP file.") from exc
    finally:
        upload.seek(0)


def checked_image(upload):
    if upload.size > 8 * 1024 * 1024:
        raise ValidationError("Choose a cover image up to 8 MB.")
    try:
        with warnings.catch_warnings():
            warnings.simplefilter("error", Image.DecompressionBombWarning)
            image = Image.open(upload)
            if (
                image.format not in {"JPEG", "PNG", "WEBP"}
                or image.width * image.height > 18000000
            ):
                raise ValidationError(
                    "Choose a PNG, JPEG or WebP up to 18 megapixels."
                )
            image.verify()
    except (
        Image.DecompressionBombError,
        Image.DecompressionBombWarning,
        UnidentifiedImageError,
        ValueError,
        OSError,
    ) as exc:
        raise ValidationError(
            "Choose a valid PNG, JPEG or WebP file."
        ) from exc
    finally:
        upload.seek(0)


@member_api("POST")
@transaction.atomic
def change_file(request, cid):
    c = challenge_for(cid, lock=True)
    require_host(request.user, c)
    if len(request.FILES) != 1:
        raise ValidationError("Choose one file.")
    key = next(iter(request.FILES))
    upload = request.FILES[key]
    obj = c
    if key == "test_annotation":
        phase = request.data.get("phase", "")
        if not str(phase).isdigit():
            raise ValidationError("Choose a phase.")
        obj = get_object_or_404(ChallengePhase, challenge=c, pk=phase)
        if obj.name != request.data.get("confirmation") or not upload.size:
            raise ValidationError(
                "Enter the exact phase name and choose a nonempty file."
            )
        if local() and kind_for(c) == "lines":
            try:
                lines(upload.read(MAX_BYTES + 1))
            except InvalidPredictions as exc:
                raise ValidationError(str(exc)) from exc
            finally:
                upload.seek(0)
    elif key == "evaluation_script":
        checked_zip(upload)
    elif key == "image":
        checked_image(upload)
    else:
        raise ValidationError("Unknown file type.")
    field = getattr(obj, key)
    field.save(upload.name, upload, save=False)
    if local():
        # File changes otherwise trigger the live worker restart signal.
        type(obj).objects.filter(pk=obj.pk).update(
            **{key: field.name}, modified_at=timezone.now()
        )
    else:
        obj.save()
    record(c, request.user, "Replaced " + key.replace("_", " "))
    return Response({"updated": True})


# A catalog page shows twelve covers. They must not use up a visitor's requests.
@api_view(["GET"])
@permission_classes([AllowAny])
@throttle_classes([])
def cover(request, cid):
    c = challenge_for(cid)
    if not c.image or not (
        (c.published and c.approved_by_admin) or is_host(request.user, c)
    ):
        raise Http404
    try:
        stream = c.image.open("rb")
        image = Image.open(stream)
        mime = {
            "JPEG": "image/jpeg",
            "PNG": "image/png",
            "WEBP": "image/webp",
        }.get(image.format)
        stream.seek(0)
    except (
        ClientError,
        FileNotFoundError,
        UnidentifiedImageError,
        Image.DecompressionBombError,
    ) as exc:
        raise Http404 from exc
    if not mime:
        stream.close()
        raise Http404
    return FileResponse(stream, content_type=mime)


@api_view(["GET"])
@permission_classes([AllowAny])
def card(request, cid):
    """The image in a link preview of a challenge that has no cover."""
    c = challenge_for(cid)
    picture = c.published and c.approved_by_admin and draw_title(c.title)
    if not picture:
        raise Http404
    return HttpResponse(picture, content_type="image/jpeg")

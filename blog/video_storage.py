"""Private storage for uploaded video originals."""

from django.conf import settings
from django.core.files.storage import FileSystemStorage
from django.utils.deconstruct import deconstructible


@deconstructible
class ProtectedVideoStorage(FileSystemStorage):
    """Keep originals outside MEDIA_ROOT: they carry GPS data and are not checked yet."""

    def __init__(self):
        super().__init__(
            location=settings.VIDEO_UPLOAD_ROOT,
            base_url=None,
            file_permissions_mode=0o600,
            directory_permissions_mode=0o700,
        )


protected_video_storage = ProtectedVideoStorage()

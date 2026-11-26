"""Duck-typed stand-ins for icloudpy's shared album classes (icloud-docker pins an older icloudpy)."""

import io
from datetime import UTC, datetime
from types import SimpleNamespace

TAKEN = datetime(2025, 7, 4, 13, 22, 10, tzinfo=UTC)
ADDED = datetime(2025, 7, 5, 18, 2, 11, tzinfo=UTC)


class FakeAsset:
    """Stands in for ``SharedAsset``."""

    def __init__(
        self,
        id="S1",
        filename="IMG_8812.JPG",
        created=TAKEN,
        size=1000,
        fingerprint="fp-beach-1",
        item_type="image",
        live_video=None,
        position=None,
        contributed_by="person-sam",
        added_date=ADDED,
        body=None,
        content_length=None,
    ):
        self.id = id
        self.filename = filename
        self.created = created
        self.size = size
        self.fingerprint = fingerprint
        self.item_type = item_type
        self.live_video = live_video
        self.position = position
        self.contributed_by = contributed_by
        self.added_date = added_date
        self.body = body
        self.content_length = content_length
        self.versions = {"original": {"size": size, "type": "public.jpeg"}}
        if live_video:
            self.versions["live_video"] = live_video
        self.requests = []

    def download(self, version="original", **kwargs):
        self.requests.append((version, kwargs))
        if self.body is None:
            data = b"x" * self.versions[version]["size"]
        elif callable(self.body):
            data = self.body(version)
        else:
            data = self.body
        return SimpleNamespace(raw=io.BytesIO(data), status_code=200, headers={"Content-Length": str(self.content_length or len(data))})

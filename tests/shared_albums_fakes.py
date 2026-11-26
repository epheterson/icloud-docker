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
        thumbnail_url=...,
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
        self.thumbnail_url = f"https://thumbs.invalid/{id}" if thumbnail_url is ... else thumbnail_url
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
        return SimpleNamespace(
            raw=io.BytesIO(data),
            status_code=200,
            headers={"Content-Length": str(self.content_length or len(data))},
        )


class FakeSharedAlbum:
    """Stands in for ``SharedAlbum``."""

    def __init__(
        self,
        guid,
        name="Beach Week",
        ctag="t1",
        assets=(),
        owner_first_name="Sam",
        owner_person_id="person-sam",
        created=TAKEN,
        error=None,
    ):
        self.guid = guid
        self.name = name
        self.ctag = ctag
        self.owner_first_name = owner_first_name
        self.owner_person_id = owner_person_id
        self.created = created
        self.error = error
        self.assets_list = list(assets)
        self.listed = 0

    def assets(self, page_size=500):
        self.listed += 1
        yield from self.assets_list[:1]
        if self.error:
            raise self.error
        yield from self.assets_list[1:]


class FakeSharedStreams:
    """Stands in for ``SharedStreamsService``; ``albums`` can be changed between cycles."""

    def __init__(self, albums, rootctag="r1", changed_ids=(), session=None):
        self.session = session
        self.albums = albums
        self.rootctag = rootctag
        self.changed_ids = set(changed_ids)
        self.error = None

    def changes(self, rootctag=None):
        if self.error:
            raise self.error
        return SimpleNamespace(albums=self.albums, rootctag=self.rootctag, changed_ids=self.changed_ids)

    def views(self, albums):
        pass

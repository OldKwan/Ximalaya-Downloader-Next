"""Account-owned favorite metadata. Playback URLs are resolved only at download time."""
from dataclasses import dataclass, field


@dataclass(frozen=True)
class FavoriteTrack:
    track_id: str
    title: str
    album_id: str = ""
    album_title: str = ""


@dataclass(frozen=True)
class FavoritesPage:
    tracks: list[FavoriteTrack] = field(default_factory=list)
    total: int = 0
    page: int = 1
    has_more: bool = False


@dataclass(frozen=True)
class FavoritesIdentity:
    uid: str
    nickname: str
    browser: str
    backend: str

    @property
    def scope(self) -> str:
        return f"favorites:{self.uid}:{self.backend}"

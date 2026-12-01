"""Provider-neutral discovery pages for resumable synchronization."""

from dataclasses import dataclass
from datetime import datetime


@dataclass(frozen=True, slots=True)
class CatalogPage:
    external_ids: tuple[str, ...]
    next_cursor: str | None
    total_count: int | None = None


@dataclass(frozen=True, slots=True)
class DeltaPage:
    external_ids: tuple[str, ...]
    next_cursor: str | None
    watermark: str
    upstream_updated_at: datetime | None = None
    total_count: int | None = None


@dataclass(frozen=True, slots=True)
class IdWindow:
    """One bounded portion of a fixed provider ID range."""

    after: int
    ceiling: int
    end: int

    @classmethod
    def open(cls, *, watermark: str, cursor: str | None, ceiling: int, size: int) -> "IdWindow":
        if cursor is None:
            after = int(watermark)
        else:
            last, upper = cursor.split(":", 1)
            after, ceiling = int(last), int(upper)
        if after < 0 or ceiling < 0:
            raise ValueError("Catalogue ID bounds must be nonnegative.")
        return cls(after, ceiling, min(after + max(1, size), ceiling))

    @property
    def ids(self) -> range:
        return range(self.after + 1, self.end + 1)

    def page(self, external_ids: tuple[str, ...]) -> DeltaPage:
        cursor = f"{self.end}:{self.ceiling}" if self.end < self.ceiling else None
        return DeltaPage(external_ids, cursor, str(max(self.after, self.end)))

"""OpenReview source: API v2 notes for a venue mapped to Paper records."""

from datetime import datetime, timezone
from typing import List, Dict, Any

from ..base_fetcher import BaseFetcher
from ..models import Paper


class OpenReviewFetcher(BaseFetcher):
    source_name = "openreview"

    def fetch(self, query: str, limit: int = 50, start: int = 0, **kwargs) -> List[Paper]:
        """`query` is a venue id, e.g. 'ICLR.cc/2024/Conference'."""
        resp = self._query(f"{self.config.openreview_api_endpoint}/notes",
                           params={"content.venueid": query, "limit": limit, "offset": start})
        return [self._note_to_paper(note) for note in resp.json().get("notes", [])]

    # helper to convert OpenReview's note format to our Paper dataclass
    def _note_to_paper(self, note: Dict[str, Any]) -> Paper:
        content = note.get("content", {})

        def val(key):  # v2 wraps fields as {"value": ...}
            v = content.get(key)
            return v.get("value") if isinstance(v, dict) else v

        authors = val("authors") or []
        if not isinstance(authors, list):
            authors = [authors]
        pdf = val("pdf")
        if pdf and pdf.startswith("/"):
            pdf = f"{self.config.openreview_api_endpoint}{pdf}"
        return Paper(
            source=self.source_name,
            source_id=note["id"],
            title=val("title") or "",
            abstract=val("abstract") or "",
            authors=authors,
            categories=val("keywords") or [],
            # cdate is epoch milliseconds; as a plain string its first four digits
            # were read downstream as the year ("1697")
            published=(datetime.fromtimestamp(note["cdate"] / 1000, timezone.utc).date().isoformat()
                       if note.get("cdate") else None),
            pdf_url=pdf,
        )

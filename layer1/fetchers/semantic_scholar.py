"""Semantic Scholar source: S2 Graph API paper search mapped to Paper records."""

from typing import List

from ..config import Config
from ..base_fetcher import BaseFetcher, FetchError
from ..models import Paper


class SemanticScholarFetcher(BaseFetcher):
    source_name = "semantic_scholar"

    # additional attribute : api key
    def __init__(self, config: Config):
        super().__init__(config)
        # Optional key raises the rate limit; absent -> shared anonymous pool.
        # the testing was done without a key, so the fetcher works fine without it, but if you have one you can set it in the config or env vars to speed things up.
        api_key = getattr(config, "semantic_scholar_api_key", None)
        if api_key:
            self.session.headers.update({"x-api-key": api_key})

    _FIELDS = ("title,abstract,authors,year,externalIds,openAccessPdf,"
               "fieldsOfStudy,references.paperId,url")

    def fetch(self, query: str, limit: int = 50, start: int = 0, **kwargs) -> List[Paper]:
        resp = self._query(f"{self.config.semantic_scholar_api_endpoint}/paper/search",
                           params={"query": query, "limit": limit, "offset": start,
                                   "fields": self._FIELDS})
        return [self._paper(item) for item in resp.json().get("data") or []]

    def fetch_ids(self, ids: List[str]) -> List[Paper]:
        """Exact papers by S2 id or prefixed id ("DOI:10.1/x", "CorpusId:1").
        Ids S2 does not know are left out."""
        out = []
        for one in ids:
            resp = self._get(f"{self.config.semantic_scholar_api_endpoint}/paper/{one}",
                             params={"fields": self._FIELDS})
            if resp is not None:
                out.append(self._paper(resp.json()))
            elif "HTTP 404" not in self.last_error:
                raise FetchError(f"{self.source_name}: {self.last_error}")
        return out

    def _paper(self, item: dict) -> Paper:
        ext = item.get("externalIds") or {}
        oa = item.get("openAccessPdf") or {}
        return Paper(
            source=self.source_name,
            source_id=item["paperId"],
            title=item.get("title") or "",
            abstract=item.get("abstract") or "",
            authors=[a.get("name", "") for a in item.get("authors") or []],
            categories=item.get("fieldsOfStudy") or [],
            published=str(item["year"]) if item.get("year") else None,
            pdf_url=oa.get("url") or None,
            doi=ext.get("DOI"),
            references=[r["paperId"] for r in item.get("references") or []
                        if r.get("paperId")],
            extra={"externalIds": ext, "url": item.get("url")},
        )

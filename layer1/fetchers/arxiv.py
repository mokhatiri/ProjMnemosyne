"""arXiv source: queries the public Atom API and maps entries to Paper records."""

import time
import xml.etree.ElementTree as ET
from typing import List

from ..base_fetcher import BaseFetcher, FetchError
from ..models import Paper


class ArxivFetcher(BaseFetcher):
    source_name = "arxiv"

    def fetch(self, query: str, max_results: int = 50, start: int = 0,
              sort_by: str = "submittedDate", **kwargs) -> List[Paper]:
        """`query` is an arXiv search_query, e.g. 'cat:cs.AI AND abs:transformer'.
        `sort_by` is "submittedDate" (newest first) or "relevance" (what a
        literature search wants)."""
        resp = self._query(self.config.arxiv_api_endpoint, params={
            "search_query": query,
            "start": start,
            "max_results": max_results,
            "sortBy": sort_by,
            "sortOrder": "descending",
        })
        return self._parse(resp)

    def fetch_ids(self, arxiv_ids: List[str]) -> List[Paper]:
        """Exact papers by arXiv id ("2007.12652" or "2007.12652v4"): what a
        research project needs when it starts from named papers, not a query."""
        if not arxiv_ids:
            return []
        resp = self._query(self.config.arxiv_api_endpoint, params={
            "id_list": ",".join(arxiv_ids), "max_results": len(arxiv_ids)})
        return self._parse(resp)

    def _parse(self, resp) -> List[Paper]:
        ns = {"atom": "http://www.w3.org/2005/Atom",
              "arxiv": "http://arxiv.org/schemas/atom"}
        papers: List[Paper] = []
        root = ET.fromstring(resp.text)
        for entry in root.findall("atom:entry", ns):
            arxiv_url = entry.findtext("atom:id", default="", namespaces=ns)
            arxiv_id = arxiv_url.rsplit("/abs/", 1)[-1]  # e.g. 2401.01234v1
            if "/api/errors" in arxiv_url:   # arXiv reports bad queries as an entry
                raise FetchError(f"arxiv: {entry.findtext('atom:summary', '', ns).strip()}")

            pdf_url = None
            for link in entry.findall("atom:link", ns):
                if link.get("title") == "pdf":
                    pdf_url = link.get("href")

            authors = [a.findtext("atom:name", default="", namespaces=ns)
                       for a in entry.findall("atom:author", ns)]
            categories = [c.get("term") for c in entry.findall("atom:category", ns)
                          if c.get("term")]

            papers.append(Paper(
                source=self.source_name,
                source_id=arxiv_id,
                title=" ".join(entry.findtext("atom:title", "", ns).split()),
                abstract=" ".join(entry.findtext("atom:summary", "", ns).split()),
                authors=[a for a in authors if a],
                categories=categories,
                published=entry.findtext("atom:published", None, ns),
                pdf_url=pdf_url,
                doi=entry.findtext("arxiv:doi", None, ns),
            ))
        # arXiv asks for >= 3s between programmatic requests.
        time.sleep(3)
        return papers

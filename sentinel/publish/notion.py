"""Send formatted reports to a configured Notion parent page."""

import httpx
from pydantic import BaseModel, ValidationError


class NotionError(Exception):
    """A transport or API failure with safe retry information."""

    def __init__(
        self, message: str, *, retryable: bool = False, uncertain: bool = False, delay: int = 0
    ) -> None:
        """Record how the failed operation may safely be retried."""
        super().__init__(message)
        self.retryable = retryable
        self.uncertain = uncertain
        self.delay = delay


class _Page(BaseModel):
    id: str
    url: str


class _ChildPage(BaseModel):
    title: str


class _Block(BaseModel):
    id: str
    child_page: _ChildPage | None = None


class _Children(BaseModel):
    results: list[_Block]
    next_cursor: str | None = None
    has_more: bool = False


class NotionPublisher:
    """Create a page or find a previous delivery under the same parent."""

    def __init__(self, client: httpx.Client, token: str, parent: str) -> None:
        """Bind this client to a single Notion parent page."""
        self.client = client
        self.parent = parent
        self.headers = {"Authorization": f"Bearer {token}", "Notion-Version": "2026-12-01"}

    def _request(
        self,
        method: str,
        path: str,
        *,
        params: dict[str, str] | None = None,
        payload: dict[str, object] | None = None,
    ) -> httpx.Response:
        try:
            response = self.client.request(
                method,
                f"https://api.notion.com/v1/{path}",
                headers=self.headers,
                params=params,
                json=payload,
            )
        except httpx.RequestError as exc:
            pre_send = isinstance(
                exc, (httpx.ConnectError, httpx.ConnectTimeout, httpx.PoolTimeout)
            )
            raise NotionError(
                "Notion connection failed.",
                retryable=True,
                uncertain=method == "POST" and not pre_send,
            ) from exc
        if response.is_success:
            return response
        status = response.status_code
        retry_after = response.headers.get("Retry-After", "")
        delay = int(retry_after) if retry_after.isdecimal() and len(retry_after) <= 9 else 0
        throttled = status in (429, 529)
        raise NotionError(
            f"Notion returned HTTP {status}.",
            retryable=throttled or status >= 500 or status == 409,
            uncertain=method == "POST" and ((status >= 500 and not throttled) or status == 409),
            delay=delay,
        )

    def find(self, title: str) -> str | None:
        """Find an exact child page by title, including paginated results."""
        cursor = None
        seen: set[str] = set()
        matches: set[str] = set()
        while True:
            response = self._request(
                "GET",
                f"blocks/{self.parent}/children",
                params={"start_cursor": cursor} if cursor else {},
            )
            try:
                children = _Children.model_validate_json(response.content)
            except ValidationError as exc:
                raise NotionError(
                    "Notion returned an invalid child page list.", retryable=True
                ) from exc
            matches.update(
                block.id
                for block in children.results
                if block.child_page is not None and block.child_page.title == title
            )
            if not children.next_cursor and children.has_more:
                raise NotionError("Notion omitted a pagination cursor.", retryable=True)
            if not children.next_cursor:
                break
            cursor = children.next_cursor
            if cursor in seen:
                raise NotionError("Notion repeated a pagination cursor.", retryable=True)
            seen.add(cursor)
        if len(matches) > 1:
            raise NotionError(
                "Multiple Notion pages match the delivery title. Review them manually."
            )
        return f"https://www.notion.so/{matches.pop().replace('-', '')}" if matches else None

    def create(self, title: str, markdown: str) -> str:
        """Send the entire Markdown document in one request."""
        response = self._request(
            "POST",
            "pages",
            payload={
                "parent": {"page_id": self.parent},
                "properties": {
                    "title": {
                        "type": "title",
                        "title": [{"type": "text", "text": {"content": title}}],
                    }
                },
                "markdown_version": "v2",
                "markdown": markdown,
            },
        )
        try:
            return _Page.model_validate_json(response.content).url
        except ValidationError as exc:
            raise NotionError(
                "Notion returned an invalid page receipt.", retryable=True, uncertain=True
            ) from exc

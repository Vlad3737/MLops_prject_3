import asyncio

import httpx
from opentelemetry import trace


class DomainError(Exception):
    def __init__(self, status: int, code: str, message: str = ""):
        super().__init__(f"{status} {code} {message}")
        self.status = status
        self.code = code
        self.message = message


class OutcomeUnknown(DomainError):
    """The write may have happened, but the response was lost."""


class DomainClient:
    def __init__(self, base_url: str, timeout_s: float, read_retries: int, write_retries: int):
        self.http = httpx.AsyncClient(base_url=base_url, timeout=httpx.Timeout(timeout_s, connect=2.0))
        self.read_retries = read_retries
        self.write_retries = write_retries

    async def close(self):
        await self.http.aclose()

    @staticmethod
    def _headers(token: str, ns: str, fault: str = None, extra: dict = None) -> dict:
        h = {"Authorization": f"Bearer {token}", "X-Namespace": ns}
        if fault:
            h["X-Fault"] = fault
        if extra:
            h.update(extra)
        return h

    @staticmethod
    def _raise_for(resp: httpx.Response):
        try:
            detail = resp.json().get("detail", {})
        except ValueError:
            detail = {}
        if isinstance(detail, dict):
            raise DomainError(resp.status_code, detail.get("code", "http_error"), detail.get("message", ""))
        raise DomainError(resp.status_code, "http_error", str(detail)[:200])

    async def get(self, path: str, token: str, ns: str, fault: str = None) -> dict:
        last = None
        for attempt in range(self.read_retries + 1):
            try:
                resp = await self.http.get(path, headers=self._headers(token, ns, fault))
            except (httpx.TimeoutException, httpx.TransportError) as e:
                last = DomainError(504, "domain_unreachable", type(e).__name__)
            else:
                if resp.status_code < 400:
                    return resp.json()
                if resp.status_code < 500:
                    self._raise_for(resp)
                last = DomainError(resp.status_code, "domain_unavailable", "")
            trace.get_current_span().add_event("domain_retry", {"path": path, "attempt": attempt, "error": str(last)[:200],
                                                                "will_retry": attempt < self.read_retries})
            if attempt < self.read_retries:
                await asyncio.sleep(0.3 * (attempt + 1))
        raise last

    async def create_ticket(self, payload: dict, token: str, ns: str, idempotency_key: str, fault: str = None) -> tuple[dict, bool]:
        """POST with Idempotency-Key. Retries reuse the same key, so the server returns the same ticket."""
        last = None
        for attempt in range(self.write_retries + 1):
            try:
                resp = await self.http.post("/api/v1/tickets", json=payload,
                                            headers=self._headers(token, ns, fault, {"Idempotency-Key": idempotency_key}))
            except (httpx.TimeoutException, httpx.TransportError) as e:
                last = OutcomeUnknown(504, "write_outcome_unknown", type(e).__name__)
            else:
                if resp.status_code < 400:
                    return resp.json(), resp.headers.get("Idempotent-Replay") == "true"
                if resp.status_code < 500:
                    self._raise_for(resp)
                last = OutcomeUnknown(resp.status_code, "write_outcome_unknown", "server error")
            trace.get_current_span().add_event("domain_write_retry", {"attempt": attempt, "error": str(last)[:200],
                                                                      "will_retry": attempt < self.write_retries})
            if attempt < self.write_retries:
                await asyncio.sleep(0.5 * (attempt + 1))
        raise last

"""In-process docling-serve stand-in served through httpx.MockTransport.

Implements the three calls of an asynchronous file conversion: submit, poll,
result. Every request is recorded, so tests can check the form fields and that
a file never reached docling.
"""

import re
from typing import Any

import httpx


class FakeDocling:
    def __init__(self) -> None:
        self.requests: list[httpx.Request] = []
        self.submitted: list[str] = []
        self.markdown: dict[str, str] = {}
        self.default_markdown = "# Converted\n\n| a | b |\n|---|---|\n| 1 | 2 |"
        # Statuses the poll answers before it answers success.
        self.poll_statuses: list[str] = []
        # Forced HTTP statuses for the submit, consumed one per request.
        self.submit_status_queue: list[int] = []
        self.task_failure: str | None = None
        self.result_status = "success"
        self.api_key: str | None = None
        self._tasks: dict[str, str] = {}
        self.cleared: list[float] = []

    def transport(self) -> httpx.MockTransport:
        return httpx.MockTransport(self._handle)

    @property
    def calls(self) -> int:
        return len(self.requests)

    def _handle(self, request: httpx.Request) -> httpx.Response:
        self.requests.append(request)
        if self.api_key is not None and request.headers.get("X-Api-Key") != self.api_key:
            return httpx.Response(401, json={"detail": "bad key"})
        path = request.url.path
        if path == "/health":
            return httpx.Response(200, json={"status": "ok"})
        if path == "/v1/convert/file/async" and request.method == "POST":
            return self._submit(request)
        if path == "/v1/clear/results":
            self.cleared.append(float(request.url.params["older_then"]))
            return httpx.Response(200, json={"status": "ok"})
        poll = re.fullmatch(r"/v1/status/poll/(.+)", path)
        if poll:
            return self._poll(poll.group(1))
        result = re.fullmatch(r"/v1/result/(.+)", path)
        if result:
            return self._result(result.group(1))
        return httpx.Response(404, json={"detail": "not found"})

    def _submit(self, request: httpx.Request) -> httpx.Response:
        if self.submit_status_queue:
            return httpx.Response(self.submit_status_queue.pop(0), text="forced error")
        body = request.read().decode("utf-8", errors="replace")
        match = re.search(r'name="files"; filename="([^"]+)"', body)
        filename = match.group(1) if match else "unknown"
        self.submitted.append(filename)
        task_id = f"task-{len(self._tasks) + 1}"
        self._tasks[task_id] = filename
        return httpx.Response(200, json={"task_id": task_id, "task_status": "pending"})

    def _poll(self, task_id: str) -> httpx.Response:
        if task_id not in self._tasks:
            return httpx.Response(404, json={"detail": "Task not found."})
        if self.poll_statuses:
            status = self.poll_statuses.pop(0)
        elif self.task_failure is not None:
            status = "failure"
        else:
            status = "success"
        body: dict[str, Any] = {"task_id": task_id, "task_status": status}
        if status == "failure":
            body["error_message"] = self.task_failure
        return httpx.Response(200, json=body)

    def _result(self, task_id: str) -> httpx.Response:
        filename = self._tasks[task_id]
        return httpx.Response(
            200,
            json={
                "document": {"md_content": self.markdown.get(filename, self.default_markdown)},
                "status": self.result_status,
                "errors": [] if self.result_status in ("success", "partial_success") else
                ["conversion error"],
            },
        )

    def form_fields(self, index: int = 0) -> str:
        """The raw multipart body of the index-th submit."""
        submits = [r for r in self.requests if r.url.path == "/v1/convert/file/async"]
        return submits[index].read().decode("utf-8", errors="replace")

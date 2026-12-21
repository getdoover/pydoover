"""Asynchronous Doover Data API client.

Usage::

    from pydoover.api import AsyncDataClient

    async with AsyncDataClient("https://data.doover.com/api", token="...") as client:
        channel = await client.fetch_channel(123, "my_channel")
"""

import asyncio
import json
import logging
from datetime import datetime, timezone
from typing import Any

import aiohttp

from ...models.data import (
    ConnectionHistoryResponse,
    merge_connection_history,
    MessageCountsResponse,
    AgentNotificationResponse,
    Aggregate,
    Alarm,
    Attachment,
    BatchAggregateResponse,
    BatchMessageResponse,
    BatchMutationItem,
    BatchMutationResponse,
    Channel,
    ConfirmedDeviceToken,
    File,
    Message,
    MessageLogEntry,
    PageLimitError,
    ProcessorTokenResponse,
    RotatedDeviceToken,
    SubscriptionInfo,
    TimeseriesResponse,
    TurnCredential,
)
from ...models.data.alarm import (
    AlarmMessages,
    AlarmOperator,
    Condition,
    NotificationPolicy,
)
from ...models.data.notification import (
    Notification,
    NotificationEndpoint,
    NotificationEndpointSummary,
    NotificationSeverity,
    NotificationSubscription,
    NotificationTopicFilterMode,
    NotificationType,
)
from ...models.data.permission import AgentPermission
from ...models.data.wss_connection import (
    ConnectionDetail,
    ConnectionSubscription,
    ConnectionSubscriptionLog,
)
from .._compress import MIN_COMPRESS_SIZE, compress_body
from .._json import dumps as _json_dumps
from .._json import loads as _json_loads
from ..auth._base import AsyncAuthClient
from ._base import (
    CONNECTION_HISTORY_CHUNK,
    CONNECTION_HISTORY_PAGE,
    UNSET,
    BaseClient,
    Unset,
    _build_alarm_payload,
    _build_batch_payload,
    _build_user_agent,
    _check_condition_shape,
    _consume_auth_kwargs,
    _raise_for_status,
    _serialise_alarm_messages,
    _serialise_conditions,
    _to_snowflake,
    build_async_auth,
)
from ._iterators import AsyncMessageIterator, AsyncMultiAgentMessageIterator, Order

log = logging.getLogger(__name__)


class AsyncDataClient(BaseClient):
    """Asynchronous Doover Data API client using ``aiohttp``."""

    def __init__(self, base_url: str | None = None, **kwargs):
        timeout = kwargs.get("timeout", 60.0)
        auth, resolved_base_url, owns_auth = build_async_auth(
            base_url=base_url,
            timeout=timeout,
            **_consume_auth_kwargs(kwargs),
        )
        super().__init__(resolved_base_url, auth=auth, owns_auth=owns_auth, **kwargs)
        self.auth: AsyncAuthClient = auth
        self._session: aiohttp.ClientSession | None = None
        self._user_agent = _build_user_agent("aiohttp", aiohttp.__version__)

    async def setup(self):
        """Create the underlying aiohttp session."""
        if self._session and not self._session.closed:
            await self._session.close()
            await asyncio.sleep(0.05)

        self._session = aiohttp.ClientSession(
            headers={"User-Agent": self._user_agent},
        )

    async def close(self):
        """Close the underlying aiohttp sessions."""
        if self._session:
            await self._session.close()
            await asyncio.sleep(0.05)  # let SSL cleanup finish
            self._session = None
        if self._owns_auth:
            await self.auth.close()

    async def __aenter__(self):
        await self.setup()
        return self

    async def __aexit__(self, *exc):
        await self.close()

    def _ensure_session(self):
        if not self._session or self._session.closed:
            raise RuntimeError(
                "Session not initialised. Call `await client.setup()` or use `async with`."
            )

    # -- Core request --------------------------------------------------------

    async def _request(
        self,
        method: str,
        path: str,
        data: dict | None = None,
        files: list[File] | None = None,
        params: dict[str, Any] | None = None,
        organisation_id: int | None = None,
    ) -> Any:
        self._ensure_session()
        assert self._session is not None
        await self.auth.ensure_token()
        url = self._build_url(path)
        if params:
            url += self._build_query(params)
        headers = self._auth_headers(organisation_id)

        # Compress the JSON body once (not per retry). Multipart uploads are
        # left untouched — attachments are typically already-compressed binary.
        compressed_body: bytes | None = None
        if self.compress and data is not None and files is None:
            raw = _json_dumps(data)
            if len(raw) >= MIN_COMPRESS_SIZE:
                compressed_body = compress_body(raw, self.compress, self.compress_level)
                headers = {
                    **headers,
                    "Content-Type": "application/json",
                    "Content-Encoding": self.compress,
                }

        def _session_broken() -> bool:
            if not self._session or self._session.closed:
                return True
            connector = self._session.connector
            return connector is None or connector.closed

        for attempt in range(self.max_retries):
            try:
                if _session_broken():
                    log.warning("Session/connector closed. Reinitialising.")
                    await self.setup()

                kwargs: dict[str, Any] = {"headers": headers}

                if files is not None:
                    form = aiohttp.FormData()
                    form.add_field(
                        "json_payload",
                        json.dumps(data or {}),
                        content_type="application/json",
                    )
                    for i, f in enumerate(files, start=1):
                        form.add_field(
                            f"attachment-{i}",
                            f.data,
                            filename=f.filename,
                            content_type=f.content_type,
                        )
                    kwargs["data"] = form
                elif compressed_body is not None:
                    kwargs["data"] = compressed_body
                elif data is not None:
                    kwargs["json"] = data

                async with self._session.request(method, url, **kwargs) as resp:
                    status = resp.status

                    if status >= 500:
                        text = await resp.text()
                        log.info(
                            f"Server error {status} on {method} {url}: "
                            f"{text[:200]} attempt={attempt + 1}/{self.max_retries}"
                        )
                        if attempt == self.max_retries - 1:
                            _raise_for_status(status, text, url)
                        continue

                    if 400 <= status < 500:
                        text = await resp.text()
                        _raise_for_status(status, text, url)

                    if resp.content_length == 0:
                        return None
                    return await resp.json(loads=_json_loads)

            except aiohttp.ClientError as e:
                if _session_broken() or (
                    isinstance(e, aiohttp.ClientConnectionError)
                    and "connector is closed" in str(e).lower()
                ):
                    log.warning("Detected closed session/connector. Reinitialising.")
                    await self.setup()
                log.info(
                    f"Client error on {method} {url}: {e} "
                    f"attempt={attempt + 1}/{self.max_retries}",
                    exc_info=e,
                )
                if attempt == self.max_retries - 1:
                    raise

            except asyncio.TimeoutError:
                log.info(
                    f"Timeout on {method} {url} attempt={attempt + 1}/{self.max_retries}"
                )
                if attempt == self.max_retries - 1:
                    raise

            delay = self.retry_delay * (2**attempt)
            log.info(f"Retrying {method} {url} in {delay}s...")
            await asyncio.sleep(delay)

    # ── Channels ───────────────────────────────────────────────────────────

    async def list_channels(
        self,
        agent_id: int,
        include_aggregate: bool = True,
        include_daily_summaries: bool = True,
        organisation_id: int | None = None,
    ) -> list[Channel]:
        data = await self._request(
            "GET",
            f"/agents/{agent_id}/channels",
            params={
                "include_aggregate": include_aggregate,
                "include_daily_summaries": include_daily_summaries,
            },
            organisation_id=organisation_id,
        )
        return [Channel.from_dict(c) for c in data]

    async def fetch_channel(
        self,
        agent_id: int,
        channel_name: str,
        include_aggregate: bool = True,
        organisation_id: int | None = None,
    ) -> Channel:
        data = await self._request(
            "GET",
            f"/agents/{agent_id}/channels/{channel_name}",
            params={"include_aggregate": include_aggregate},
            organisation_id=organisation_id,
        )
        return Channel.from_dict(data)

    async def create_channel(
        self,
        agent_id: int,
        channel_name: str,
        is_private: bool = False,
        message_schema: dict | None = None,
        aggregate_schema: dict | None = None,
        organisation_id: int | None = None,
        history_since: int | None = None,
        default_ttl: int | None = None,
        proto_schema: dict | None = None,
    ) -> int:
        """Create a channel. Returns the new channel's snowflake ID.

        ``history_since`` is the earliest message timestamp (ms) the channel
        returns; ``default_ttl`` is the fallback TTL in seconds for messages
        posted without one. ``proto_schema`` is ``{"message": ..., "descriptor":
        <base64 FileDescriptorSet>}`` or ``{"message": ..., "hash": ...}``: the
        protobuf message for the channel's ``/pb`` MQTT topics.
        """
        payload: dict[str, Any] = {"is_private": is_private}
        if message_schema is not None:
            payload["message_schema"] = message_schema
        if aggregate_schema is not None:
            payload["aggregate_schema"] = aggregate_schema
        if history_since is not None:
            payload["history_since"] = history_since
        if default_ttl is not None:
            payload["default_ttl"] = default_ttl
        if proto_schema is not None:
            payload["proto_schema"] = proto_schema
        data = await self._request(
            "POST",
            f"/agents/{agent_id}/channels/{channel_name}",
            data=payload,
            organisation_id=organisation_id,
        )
        return int(data["id"])

    async def put_channel(
        self,
        agent_id: int,
        channel_name: str,
        is_private: bool,
        message_schema: dict | None = None,
        aggregate_schema: dict | None = None,
        organisation_id: int | None = None,
        history_since: int | None = None,
        default_ttl: int | None = None,
        proto_schema: dict | None = None,
    ) -> Channel:
        payload: dict[str, Any] = {"is_private": is_private}
        if message_schema is not None:
            payload["message_schema"] = message_schema
        if aggregate_schema is not None:
            payload["aggregate_schema"] = aggregate_schema
        if history_since is not None:
            payload["history_since"] = history_since
        if default_ttl is not None:
            payload["default_ttl"] = default_ttl
        if proto_schema is not None:
            payload["proto_schema"] = proto_schema
        data = await self._request(
            "PUT",
            f"/agents/{agent_id}/channels/{channel_name}",
            data=payload,
            organisation_id=organisation_id,
        )
        return Channel.from_dict(data)

    async def list_data_series(
        self,
        agent_id: int,
        field_name: str,
        before: int | datetime | None = None,
        after: int | datetime | None = None,
        limit: int | None = None,
        organisation_id: int | None = None,
    ) -> dict[str, Any]:
        return await self._request(
            "GET",
            f"/agents/{agent_id}/data_series",
            params={
                "field_name": field_name,
                "before": _to_snowflake(before),
                "after": _to_snowflake(after),
                "limit": limit,
            },
            organisation_id=organisation_id,
        )

    async def archive_channel(
        self,
        agent_id: int,
        channel_name: str,
        organisation_id: int | None = None,
    ) -> None:
        """Archive a channel, hiding it from listings and stopping its hooks."""
        await self._request(
            "POST",
            f"/agents/{agent_id}/channels/{channel_name}/archive",
            organisation_id=organisation_id,
        )

    async def unarchive_channel(
        self,
        agent_id: int,
        channel_name: str,
        organisation_id: int | None = None,
    ) -> None:
        """Restore a previously archived channel."""
        await self._request(
            "POST",
            f"/agents/{agent_id}/channels/{channel_name}/unarchive",
            organisation_id=organisation_id,
        )

    # ── Messages ───────────────────────────────────────────────────────────

    async def list_messages(
        self,
        agent_id: int,
        channel_name: str,
        before: int | datetime | None = None,
        after: int | datetime | None = None,
        limit: int | None = None,
        field_names: list[str] | None = None,
        organisation_id: int | None = None,
        order: Order | None = None,
    ) -> list[Message]:
        data = await self._request(
            "GET",
            f"/agents/{agent_id}/channels/{channel_name}/messages",
            params={
                "before": _to_snowflake(before),
                "after": _to_snowflake(after),
                "limit": limit,
                "field_name": field_names,
                "order": order,
            },
            organisation_id=organisation_id,
        )
        return [Message.from_dict(m) for m in data]

    async def fetch_messages_page(
        self,
        agent_id: int,
        channel_name: str,
        before: int | datetime | None = None,
        after: int | datetime | None = None,
        limit: int | None = None,
        field_names: list[str] | None = None,
        order: Order | None = None,
        organisation_id: int | None = None,
    ) -> BatchMessageResponse:
        """One page of messages plus the server's ``next`` cursor: the next
        page's ``after`` for ``order="asc"``, its ``before`` for ``"desc"``."""
        data = await self._request(
            "GET",
            f"/agents/{agent_id}/channels/{channel_name}/messages",
            params={
                "before": _to_snowflake(before),
                "after": _to_snowflake(after),
                "limit": limit,
                "field_name": field_names,
                "order": order,
                "paginated": True,
            },
            organisation_id=organisation_id,
        )
        return BatchMessageResponse.from_dict(data)

    def iter_messages(
        self,
        agent_id: int,
        channel_name: str,
        before: int | datetime | None = None,
        after: int | datetime | None = None,
        field_names: list[str] | None = None,
        organisation_id: int | None = None,
        page_size: int = 50,
        order: Order | None = None,
    ) -> AsyncMessageIterator:
        """Return an async paginating iterator over channel messages.

        ``order`` defaults to oldest first for ``after`` alone, else newest first.

        Use as ``async for msg in client.iter_messages(...)`` or call
        ``await .collect()`` to load all matching messages into a list.
        """
        return AsyncMessageIterator(
            self,
            agent_id,
            channel_name,
            before=before,
            after=after,
            field_names=field_names,
            organisation_id=organisation_id,
            page_size=page_size,
            order=order,
        )

    async def fetch_message(
        self,
        agent_id: int,
        channel_name: str,
        message_id: int,
        organisation_id: int | None = None,
    ) -> Message:
        data = await self._request(
            "GET",
            f"/agents/{agent_id}/channels/{channel_name}/messages/{message_id}",
            organisation_id=organisation_id,
        )
        return Message.from_dict(data)

    async def fetch_message_logs(
        self,
        agent_id: int,
        channel_name: str,
        message_id: int,
        organisation_id: int | None = None,
    ) -> list[MessageLogEntry]:
        data = await self._request(
            "GET",
            f"/agents/{agent_id}/channels/{channel_name}/messages/{message_id}/logs",
            organisation_id=organisation_id,
        )
        return [MessageLogEntry.from_dict(entry) for entry in data]

    async def create_message(
        self,
        agent_id: int,
        channel_name: str,
        data: dict[str, Any],
        timestamp: int | None = None,
        files: list[File] | None = None,
        message_id: int | None = None,
        organisation_id: int | None = None,
        ttl: int | None = None,
    ) -> Message:
        payload: dict[str, Any] = {"data": data}
        if timestamp is not None:
            if isinstance(timestamp, datetime):
                timestamp = int(timestamp.timestamp() * 1000)
            payload["ts"] = timestamp
        if ttl is not None:
            payload["ttl"] = ttl

        if message_id is not None:
            path = f"/agents/{agent_id}/channels/{channel_name}/messages/{message_id}"
        else:
            path = f"/agents/{agent_id}/channels/{channel_name}/messages"

        result = await self._request(
            "POST",
            path,
            data=payload,
            files=files,
            organisation_id=organisation_id,
        )
        return Message.from_dict(result)

    async def update_message(
        self,
        agent_id: int,
        channel_name: str,
        message_id: int,
        data: dict[str, Any],
        replace_data: bool = False,
        files: list[File] | None = None,
        suppress_response: bool = False,
        clear_attachments: bool = False,
        organisation_id: int | None = None,
    ) -> Message | None:
        method = "PUT" if replace_data else "PATCH"
        result = await self._request(
            method,
            f"/agents/{agent_id}/channels/{channel_name}/messages/{message_id}",
            data={"data": data},
            files=files,
            params={
                "suppress_response": suppress_response if suppress_response else None,
                "clear_attachments": clear_attachments if clear_attachments else None,
            },
            organisation_id=organisation_id,
        )
        if suppress_response or not result:
            return None
        return Message.from_dict(result)

    async def delete_message(
        self,
        agent_id: int,
        channel_name: str,
        message_id: int,
        organisation_id: int | None = None,
    ):
        await self._request(
            "DELETE",
            f"/agents/{agent_id}/channels/{channel_name}/messages/{message_id}",
            organisation_id=organisation_id,
        )

    async def fetch_message_attachment(
        self,
        attachment: Attachment,
        organisation_id: int | None = None,
    ) -> bytes:
        """Download a message attachment. Follows the redirect to S3."""
        self._ensure_session()
        assert self._session is not None
        await self.auth.ensure_token()

        async with self._session.get(
            attachment.url,
            headers=self._auth_headers(organisation_id),
            allow_redirects=True,
        ) as resp:
            text = await resp.text() if resp.status >= 400 else ""
            _raise_for_status(resp.status, text, attachment.url)
            return await resp.read()

    async def fetch_timeseries(
        self,
        agent_id: int,
        channel_name: str,
        field_names: list[str],
        before: int | datetime | None = None,
        after: int | datetime | None = None,
        limit: int | None = None,
        organisation_id: int | None = None,
    ) -> TimeseriesResponse:
        data = await self._request(
            "GET",
            f"/agents/{agent_id}/channels/{channel_name}/messages/timeseries",
            params={
                "field_name": field_names,
                "before": _to_snowflake(before),
                "after": _to_snowflake(after),
                "limit": limit,
            },
            organisation_id=organisation_id,
        )
        return TimeseriesResponse.from_dict(data)

    # ── Aggregates ─────────────────────────────────────────────────────────

    async def fetch_channel_aggregate(
        self,
        agent_id: int,
        channel_name: str,
        organisation_id: int | None = None,
    ) -> Aggregate:
        data = await self._request(
            "GET",
            f"/agents/{agent_id}/channels/{channel_name}/aggregate",
            organisation_id=organisation_id,
        )
        return Aggregate.from_dict(data)

    async def update_channel_aggregate(
        self,
        agent_id: int,
        channel_name: str,
        data: dict[str, Any],
        replace_data: bool = False,
        files: list[File] | None = None,
        suppress_response: bool = False,
        clear_attachments: bool = False,
        log_update: bool = False,
        replace_keys: list[str] | None = None,
        return_aggregate: bool = True,
        organisation_id: int | None = None,
    ) -> Aggregate | None:
        # ``return_aggregate`` mirrors the device-agent client's kwarg so the
        # shared TagsManager can call this over either transport. When False,
        # skip returning the updated aggregate — over REST that is exactly the
        # ``suppress_response`` path (the server does not echo the aggregate).
        if not return_aggregate:
            suppress_response = True
        method = "PUT" if replace_data else "PATCH"
        result = await self._request(
            method,
            f"/agents/{agent_id}/channels/{channel_name}/aggregate",
            data=data,
            files=files,
            params={
                "suppress_response": suppress_response if suppress_response else None,
                "clear_attachments": clear_attachments if clear_attachments else None,
                "log_update": log_update if log_update else None,
                "replace": replace_keys or None,
            },
            organisation_id=organisation_id,
        )
        if suppress_response or not result:
            return None
        return Aggregate.from_dict(result)

    async def fetch_channel_aggregate_attachment(
        self,
        agent_id: int,
        channel_name: str,
        attachment_id: int,
        organisation_id: int | None = None,
    ) -> bytes:
        """Download an aggregate attachment. Follows the redirect to S3."""
        self._ensure_session()
        assert self._session is not None
        await self.auth.ensure_token()
        url = self._build_url(
            f"/agents/{agent_id}/channels/{channel_name}"
            f"/aggregate/attachments/{attachment_id}"
        )
        async with self._session.get(
            url,
            headers=self._auth_headers(organisation_id),
            allow_redirects=True,
        ) as resp:
            text = await resp.text() if resp.status >= 400 else ""
            _raise_for_status(resp.status, text, url)
            return await resp.read()

    # ── Multi-agent batch ──────────────────────────────────────────────────

    async def fetch_multi_agent_messages(
        self,
        channel_name: str,
        agent_ids: list[int],
        before: int | datetime | None = None,
        after: int | datetime | None = None,
        limit: int | None = None,
        agent_message_limit: int | None = None,
        field_names: list[str] | None = None,
        organisation_id: int | None = None,
    ) -> BatchMessageResponse:
        data = await self._request(
            "GET",
            f"/agents/channels/{channel_name}/messages",
            params={
                "agent_id": agent_ids,
                "before": _to_snowflake(before),
                "after": _to_snowflake(after),
                "limit": limit,
                "agent_message_limit": agent_message_limit,
                "field_name": field_names,
            },
            organisation_id=organisation_id,
        )
        return BatchMessageResponse.from_dict(data)

    def iter_multi_agent_messages(
        self,
        channel_name: str,
        agent_ids: list[int],
        before: int | datetime | None = None,
        after: int | datetime | None = None,
        agent_message_limit: int | None = None,
        field_names: list[str] | None = None,
        organisation_id: int | None = None,
        page_size: int = 50,
    ) -> AsyncMultiAgentMessageIterator:
        """Return an async paginating iterator over multi-agent channel messages.

        Use as ``async for msg in client.iter_multi_agent_messages(...)`` or call
        ``await .collect()`` to load all matching messages into a list.
        """
        return AsyncMultiAgentMessageIterator(
            self,
            channel_name,
            agent_ids,
            before=before,
            after=after,
            agent_message_limit=agent_message_limit,
            field_names=field_names,
            organisation_id=organisation_id,
            page_size=page_size,
        )

    async def fetch_multi_agent_aggregates(
        self,
        channel_name: str,
        agent_ids: list[int],
        organisation_id: int | None = None,
    ) -> BatchAggregateResponse:
        data = await self._request(
            "GET",
            f"/agents/channels/{channel_name}/aggregates",
            params={"agent_id": agent_ids},
            organisation_id=organisation_id,
        )
        return BatchAggregateResponse.from_dict(data)

    async def fetch_multi_agent_connection_history(
        self,
        agent_ids: list[int],
        before: int | datetime | None = None,
        after: int | datetime | None = None,
        limit: int | None = None,
        min_gap_ms: int | None = None,
        cursor: int | None = None,
        organisation_id: int | None = None,
    ) -> ConnectionHistoryResponse:
        """One page of connection state over time for many agents.

        For each agent: the state at the window's start and end and the
        share of time it was up; then the changes of state inside the
        window, newest first, ``limit`` to a page (default 1000, at most
        5000). Page back by repeating the call with the same ``before`` and
        ``after`` and the response's ``next`` as ``cursor`` until it is
        ``None``, or use ``fetch_all_connection_history``. The window does
        not move while paging, so the agents read the same on every page;
        the server refuses a ``cursor`` with neither bound given, since
        such a window starts later on every request. A state
        held shorter than ``min_gap_ms`` (default one minute) is folded
        into the one before it; pass 0 for every change. Uptime is measured
        on every change whatever ``min_gap_ms`` is. The window defaults to
        the last 7 days and may not exceed 31; ``before`` is clipped to
        now. Agents the caller cannot read are left out.
        """
        data = await self._request(
            "GET",
            "/agents/connection_history",
            params={
                "agent_id": agent_ids,
                "before": _to_snowflake(before),
                "after": _to_snowflake(after),
                "limit": limit,
                "min_gap_ms": min_gap_ms,
                "cursor": cursor,
            },
            organisation_id=organisation_id,
        )
        return ConnectionHistoryResponse.from_dict(data)

    async def fetch_all_connection_history(
        self,
        agent_ids: list[int],
        before: int | datetime | None = None,
        after: int | datetime | None = None,
        min_gap_ms: int | None = None,
        organisation_id: int | None = None,
        max_pages: int = 50,
    ) -> ConnectionHistoryResponse:
        """The whole window's connection timeline for many agents.

        Every page of ``fetch_multi_agent_connection_history``, for any
        number of agents (read 250 at a time, the chunks side by side), merged newest first
        with ``next`` ``None``. Raises :class:`PageLimitError` rather than
        return part of a timeline if a chunk is still not drained after
        ``max_pages`` pages.
        """
        # A window with neither bound moves with "now", and the server
        # refuses to page one. Fix its end here and the same start follows
        # each time.
        if before is None and after is None:
            before = datetime.now(timezone.utc)

        async def drain(chunk: list[int]) -> ConnectionHistoryResponse:
            pages: list[ConnectionHistoryResponse] = []
            cursor = None
            while True:
                page = await self.fetch_multi_agent_connection_history(
                    chunk,
                    before=before,
                    after=after,
                    limit=CONNECTION_HISTORY_PAGE,
                    min_gap_ms=min_gap_ms,
                    cursor=cursor,
                    organisation_id=organisation_id,
                )
                pages.append(page)
                if page.next is None:
                    return merge_connection_history(pages)
                if len(pages) >= max_pages:
                    raise PageLimitError(
                        f"connection history ran past {max_pages} pages for one "
                        "chunk of agents; narrow the window or raise min_gap_ms."
                    )
                cursor = page.next

        chunks = [
            agent_ids[i : i + CONNECTION_HISTORY_CHUNK]
            for i in range(0, len(agent_ids), CONNECTION_HISTORY_CHUNK)
        ] or [agent_ids]
        return merge_connection_history(
            list(await asyncio.gather(*(drain(chunk) for chunk in chunks)))
        )

    async def fetch_multi_agent_message_counts(
        self,
        channel_name: str,
        agent_ids: list[int],
        before: int | datetime | None = None,
        after: int | datetime | None = None,
        organisation_id: int | None = None,
    ) -> MessageCountsResponse:
        """Messages stored per UTC day on ``channel_name`` for many agents.

        Cheap enough to ask for a quarter at a time; ``totals`` sums every
        agent by day. The window defaults to the last 7 days and may not
        exceed 92. A message deleted through the API is subtracted; one
        expired by retention still counts.
        """
        data = await self._request(
            "GET",
            f"/agents/channels/{channel_name}/messages/counts",
            params={
                "agent_id": agent_ids,
                "before": _to_snowflake(before),
                "after": _to_snowflake(after),
            },
            organisation_id=organisation_id,
        )
        return MessageCountsResponse.from_dict(data)

    # ── Batch mutations ────────────────────────────────────────────────────
    #
    # Each item carries its own agent and channel, so one request can span
    # both.  Batches are data-only: attachments are not supported, and a batch
    # may partially succeed, so callers should inspect ``response.failures``
    # and retry just those items rather than the whole batch.

    async def batch_create_messages(
        self,
        items: list[BatchMutationItem],
        organisation_id: int | None = None,
    ) -> BatchMutationResponse:
        """Create up to ``MAX_BATCH_MUTATIONS`` messages in one request.

        Give an item a ``message_id`` to make its creation idempotent - without
        one the server generates an id, so a retry after a lost response
        creates a duplicate message.
        """
        return await self._batch_mutate_messages("POST", items, organisation_id)

    async def batch_update_messages(
        self,
        items: list[BatchMutationItem],
        replace_data: bool = False,
        organisation_id: int | None = None,
    ) -> BatchMutationResponse:
        """Merge (or, with ``replace_data``, replace) up to 50 messages.

        Every item must carry a ``message_id``.
        """
        method = "PUT" if replace_data else "PATCH"
        return await self._batch_mutate_messages(method, items, organisation_id)

    async def batch_delete_messages(
        self,
        items: list[BatchMutationItem],
        organisation_id: int | None = None,
    ) -> BatchMutationResponse:
        """Delete up to ``MAX_BATCH_MUTATIONS`` messages in one request."""
        return await self._batch_mutate_messages("DELETE", items, organisation_id)

    async def _batch_mutate_messages(
        self,
        method: str,
        items: list[BatchMutationItem],
        organisation_id: int | None = None,
    ) -> BatchMutationResponse:
        data = await self._request(
            method,
            "/agents/messages",
            data=_build_batch_payload(items),
            organisation_id=organisation_id,
        )
        return BatchMutationResponse.from_dict(data)

    async def batch_update_aggregates(
        self,
        items: list[BatchMutationItem],
        organisation_id: int | None = None,
    ) -> BatchMutationResponse:
        """Apply up to ``MAX_BATCH_MUTATIONS`` aggregate merge patches.

        Each item's ``replace`` lists any paths to overwrite outright rather
        than merge.  Unlike the single-aggregate endpoint this cannot log the
        update as a message or carry attachments.
        """
        data = await self._request(
            "PATCH",
            "/agents/aggregates",
            data=_build_batch_payload(items),
            organisation_id=organisation_id,
        )
        return BatchMutationResponse.from_dict(data)

    # ── Alarms ─────────────────────────────────────────────────────────────

    async def list_alarms(
        self,
        agent_id: int,
        channel_name: str,
        organisation_id: int | None = None,
    ) -> list[Alarm]:
        data = await self._request(
            "GET",
            f"/agents/{agent_id}/channels/{channel_name}/alarms",
            organisation_id=organisation_id,
        )
        return [Alarm.from_dict(a) for a in data]

    async def list_agent_alarms(
        self,
        agent_id: int,
        organisation_id: int | None = None,
    ) -> list[Alarm]:
        """List every alarm across all of an agent's channels.

        Each alarm carries its :attr:`~pydoover.models.Alarm.channel_name`.
        Alarms on private channels are omitted unless the caller can read
        private channels.
        """
        data = await self._request(
            "GET",
            f"/agents/{agent_id}/alarms",
            organisation_id=organisation_id,
        )
        return [Alarm.from_dict(a) for a in data]

    async def fetch_alarm(
        self,
        agent_id: int,
        channel_name: str,
        alarm_id: int,
        organisation_id: int | None = None,
    ) -> Alarm:
        data = await self._request(
            "GET",
            f"/agents/{agent_id}/channels/{channel_name}/alarms/{alarm_id}",
            organisation_id=organisation_id,
        )
        return Alarm.from_dict(data)

    async def create_alarm(
        self,
        agent_id: int,
        channel_name: str,
        name: str,
        key: str | None = None,
        operator: AlarmOperator | str | None = None,
        value: Any = UNSET,
        description: str = "",
        enabled: bool = True,
        expiry_mins: float | None = None,
        organisation_id: int | None = None,
        *,
        conditions: list[Condition] | None = None,
        topic_name: str | None = None,
        notification_policy: NotificationPolicy | str | None = None,
        alarm_pending_ms: int | None = None,
        rate_threshold: float | None = None,
        rate_window_ms: int | None = None,
        messages: AlarmMessages | None = None,
    ) -> Alarm:
        """Create an alarm.

        Pass ``conditions``, a list of :class:`~pydoover.models.Condition` all
        of which must hold for the alarm to fire::

            client.create_alarm(
                agent_id, "tag_values", "Overheating under load",
                conditions=[
                    Condition.threshold("sensors.temperature", "gt", 30),
                    Condition.threshold("power_kw", "gt", 5),
                    Condition.time_between(time(5, 0), time(21, 0)),
                ],
            )

        For a single condition the older ``key``/``operator``/``value`` form is
        equivalent; the two are mutually exclusive. At least one condition must
        be on a reading.
        """
        payload = _build_alarm_payload(
            name=name,
            key=key,
            operator=operator,
            value=value,
            description=description,
            enabled=enabled,
            expiry_mins=expiry_mins,
            topic_name=topic_name,
            notification_policy=notification_policy,
            alarm_pending_ms=alarm_pending_ms,
            rate_threshold=rate_threshold,
            rate_window_ms=rate_window_ms,
            messages=messages,
            conditions=conditions,
        )
        data = await self._request(
            "POST",
            f"/agents/{agent_id}/channels/{channel_name}/alarms",
            data=payload,
            organisation_id=organisation_id,
        )
        return Alarm.from_dict(data)

    async def put_alarm(
        self,
        agent_id: int,
        channel_name: str,
        alarm_id: int,
        name: str,
        key: str | None = None,
        operator: AlarmOperator | str | None = None,
        value: Any = UNSET,
        description: str = "",
        enabled: bool = True,
        expiry_mins: float | None = None,
        organisation_id: int | None = None,
        *,
        conditions: list[Condition] | None = None,
        topic_name: str | None = None,
        notification_policy: NotificationPolicy | str | None = None,
        alarm_pending_ms: int | None = None,
        rate_threshold: float | None = None,
        rate_window_ms: int | None = None,
        messages: AlarmMessages | None = None,
    ) -> Alarm:
        """Create or replace an alarm at a known ID. See :meth:`create_alarm`."""
        payload = _build_alarm_payload(
            name=name,
            key=key,
            operator=operator,
            value=value,
            description=description,
            enabled=enabled,
            expiry_mins=expiry_mins,
            topic_name=topic_name,
            notification_policy=notification_policy,
            alarm_pending_ms=alarm_pending_ms,
            rate_threshold=rate_threshold,
            rate_window_ms=rate_window_ms,
            messages=messages,
            conditions=conditions,
        )
        data = await self._request(
            "PUT",
            f"/agents/{agent_id}/channels/{channel_name}/alarms/{alarm_id}",
            data=payload,
            organisation_id=organisation_id,
        )
        return Alarm.from_dict(data)

    async def update_alarm(
        self,
        agent_id: int,
        channel_name: str,
        alarm_id: int,
        name: str | None = None,
        key: str | None = None,
        operator: AlarmOperator | str | None = None,
        value: Any = UNSET,
        description: str | None = None,
        enabled: bool | None = None,
        expiry_mins: float | None | Unset = UNSET,
        organisation_id: int | None = None,
        *,
        topic_name: str | None = None,
        notification_policy: NotificationPolicy | str | None = None,
        alarm_pending_ms: int | None | Unset = UNSET,
        rate_threshold: float | None | Unset = UNSET,
        rate_window_ms: int | None | Unset = UNSET,
        messages: AlarmMessages | None | Unset = UNSET,
        conditions: list[Condition] | None = None,
    ) -> Alarm:
        """Partially update an alarm.

        Every nullable field distinguishes "leave alone" (omit it) from "clear
        it" (pass ``None``). A threshold alarm becomes a rate alarm by passing
        ``value=None`` together with both rate fields, and back again by
        passing both rate fields as ``None`` together with a ``value``.

        ``conditions`` replaces the whole set rather than merging. Send each
        condition's ``id`` back so the server can tell an edit from a
        replacement — that is what preserves a rate condition's baseline when a
        sibling changes. A condition without an ``id`` is treated as new.

        ``messages`` merges state by state and field by field: a state left
        out keeps its stored override. Pass ``messages=None`` to clear every
        override.
        """
        _check_condition_shape(
            conditions,
            key=key,
            operator=operator,
            value=value,
            rate_threshold=rate_threshold,
            rate_window_ms=rate_window_ms,
        )
        payload: dict[str, Any] = {}
        if conditions is not None:
            payload["conditions"] = _serialise_conditions(conditions)
        if name is not None:
            payload["name"] = name
        if topic_name is not None:
            payload["topic_name"] = topic_name
        if notification_policy is not None:
            payload["notification_policy"] = NotificationPolicy(
                notification_policy
            ).value
        if key is not None:
            payload["key"] = key
        if operator is not None:
            payload["operator"] = AlarmOperator(operator).value
        if description is not None:
            payload["description"] = description
        if enabled is not None:
            payload["enabled"] = enabled
        if value is not UNSET:
            payload["value"] = value
        if expiry_mins is not UNSET:
            payload["expiry_mins"] = expiry_mins
        if alarm_pending_ms is not UNSET:
            payload["alarm_pending_ms"] = alarm_pending_ms
        if rate_threshold is not UNSET:
            payload["rate_threshold"] = rate_threshold
        if rate_window_ms is not UNSET:
            payload["rate_window_ms"] = rate_window_ms
        if messages is not UNSET:
            payload["messages"] = _serialise_alarm_messages(messages)
        data = await self._request(
            "PATCH",
            f"/agents/{agent_id}/channels/{channel_name}/alarms/{alarm_id}",
            data=payload,
            organisation_id=organisation_id,
        )
        return Alarm.from_dict(data)

    async def delete_alarm(
        self,
        agent_id: int,
        channel_name: str,
        alarm_id: int,
        organisation_id: int | None = None,
    ):
        await self._request(
            "DELETE",
            f"/agents/{agent_id}/channels/{channel_name}/alarms/{alarm_id}",
            organisation_id=organisation_id,
        )

    # ── Connections ────────────────────────────────────────────────────────

    async def list_connections(
        self,
        agent_id: int,
        organisation_id: int | None = None,
    ) -> list[ConnectionDetail]:
        data = await self._request(
            "GET",
            f"/agents/{agent_id}/wss_connections",
            organisation_id=organisation_id,
        )
        return [ConnectionDetail.from_dict(c) for c in data]

    async def fetch_connection(
        self,
        connection_id: int,
        organisation_id: int | None = None,
    ) -> ConnectionDetail:
        data = await self._request(
            "GET",
            f"/connections/{connection_id}",
            organisation_id=organisation_id,
        )
        return ConnectionDetail.from_dict(data)

    async def fetch_connection_history(
        self,
        agent_id: int,
        default_connection: bool,
        before: int | datetime | None = None,
        after: int | datetime | None = None,
        limit: int | None = None,
        organisation_id: int | None = None,
    ) -> list[ConnectionDetail]:
        data = await self._request(
            "GET",
            f"/agents/{agent_id}/wss_connections/history",
            params={
                "default_connection": default_connection,
                "before": _to_snowflake(before),
                "after": _to_snowflake(after),
                "limit": limit,
            },
            organisation_id=organisation_id,
        )
        return [ConnectionDetail.from_dict(c) for c in data]

    async def fetch_subscription_history(
        self,
        agent_id: int,
        channel_agent_id: int,
        channel_name: str,
        before: int | datetime | None = None,
        after: int | datetime | None = None,
        limit: int | None = None,
        organisation_id: int | None = None,
    ) -> list[ConnectionSubscriptionLog]:
        data = await self._request(
            "GET",
            f"/agents/{agent_id}/wss_connections/subscriptions/history",
            params={
                "channel": json.dumps(
                    {"agent_id": str(channel_agent_id), "name": channel_name}
                ),
                "before": _to_snowflake(before),
                "after": _to_snowflake(after),
                "limit": limit,
            },
            organisation_id=organisation_id,
        )
        return [ConnectionSubscriptionLog.from_dict(s) for s in data]

    async def fetch_channel_subscriptions(
        self,
        agent_id: int,
        channel_name: str,
        organisation_id: int | None = None,
    ) -> list[ConnectionSubscription]:
        data = await self._request(
            "GET",
            f"/agents/{agent_id}/channels/{channel_name}/subscriptions",
            organisation_id=organisation_id,
        )
        return [ConnectionSubscription.from_dict(s) for s in data]

    # ── Permissions ────────────────────────────────────────────────────────

    async def fetch_agent_permissions(
        self,
        agent_id: int,
        organisation_id: int | None = None,
    ) -> AgentPermission:
        data = await self._request(
            "GET",
            f"/agents/{agent_id}/permissions",
            organisation_id=organisation_id,
        )
        return AgentPermission.from_dict(data)

    # ── Notifications ──────────────────────────────────────────────────────

    async def send_notification(
        self,
        agent_id: int,
        message: str | Notification,
        *,
        title: str | None = None,
        severity: NotificationSeverity | int | None = None,
        topic: str | None = None,
        organisation_id: int | None = None,
    ) -> Message:
        """Send a notification for an agent.

        Publishes a :class:`~pydoover.models.Notification` payload to the agent's
        ``notifications`` channel, which the Doover cloud fans out to matching
        subscriptions (email / SMS / web push / http).

        Parameters
        ----------
        agent_id : int
            The agent to send the notification on behalf of.
        message : str | Notification
            Either the message body, or a fully-constructed
            :class:`Notification` (in which case ``title``, ``severity`` and
            ``topic`` are ignored).
        title : str, optional
            An optional title / headline for the notification.
        severity : NotificationSeverity | int, optional
            Severity level. Subscribers only receive notifications at or above
            their subscription severity.
        topic : str, optional
            Optional topic used to match subscription ``topic_filter`` entries.
        organisation_id : int, optional
            The organisation context for the request.

        Returns
        -------
        Message
            The created channel message.
        """
        if isinstance(message, Notification):
            notification = message
        else:
            notification = Notification(
                message=message, title=title, severity=severity, topic=topic
            )
        return await self.create_message(
            agent_id=agent_id,
            channel_name=Notification.NOTIFICATIONS_CHANNEL,
            data=notification.to_dict(),
            organisation_id=organisation_id,
        )

    async def fetch_notifications(
        self,
        agent_id: int,
        organisation_id: int | None = None,
    ) -> AgentNotificationResponse:
        data = await self._request(
            "GET",
            f"/agents/{agent_id}/notifications",
            organisation_id=organisation_id,
        )
        return AgentNotificationResponse.from_dict(data)

    async def list_notification_endpoints(
        self,
        agent_id: int,
        name: str | None = None,
        organisation_id: int | None = None,
    ) -> list[NotificationEndpoint]:
        data = await self._request(
            "GET",
            f"/agents/{agent_id}/notifications/endpoints",
            params={"name": name},
            organisation_id=organisation_id,
        )
        return [NotificationEndpoint.from_dict(e) for e in data["endpoints"]]

    async def create_notification_endpoint(
        self,
        agent_id: int,
        name: str,
        type: NotificationType | int,
        extra_data: dict[str, Any],
        default: bool,
        priority: int | None = None,
        organisation_id: int | None = None,
    ) -> int:
        """Create a notification endpoint. Returns the new endpoint's snowflake ID."""
        payload: dict[str, Any] = {
            "name": name,
            "type": NotificationType(type).wire,
            "extra_data": extra_data,
            "default": default,
        }
        if priority is not None:
            payload["priority"] = priority
        data = await self._request(
            "POST",
            f"/agents/{agent_id}/notifications/endpoints",
            data=payload,
            organisation_id=organisation_id,
        )
        return int(data["id"])

    async def update_notification_endpoint(
        self,
        agent_id: int,
        endpoint_id: int,
        name: str | None = None,
        extra_data: dict[str, Any] | None = None,
        priority: int | None | Unset = UNSET,
        organisation_id: int | None = None,
    ):
        payload: dict[str, Any] = {}
        if name is not None:
            payload["name"] = name
        if extra_data is not None:
            payload["extra_data"] = extra_data
        if priority is not UNSET:
            payload["priority"] = priority
        await self._request(
            "PATCH",
            f"/agents/{agent_id}/notifications/endpoints/{endpoint_id}",
            data=payload,
            organisation_id=organisation_id,
        )

    async def delete_notification_endpoint(
        self,
        agent_id: int,
        endpoint_id: int,
        organisation_id: int | None = None,
    ):
        await self._request(
            "DELETE",
            f"/agents/{agent_id}/notifications/endpoints/{endpoint_id}",
            organisation_id=organisation_id,
        )

    async def test_notification_endpoint(
        self,
        agent_id: int,
        endpoint_id: int,
        organisation_id: int | None = None,
    ) -> bool:
        data = await self._request(
            "POST",
            f"/agents/{agent_id}/notifications/endpoints/{endpoint_id}/test",
            organisation_id=organisation_id,
        )
        return data["success"]

    async def list_notification_subscriptions(
        self,
        agent_id: int,
        subscribed_to: int | None = None,
        organisation_id: int | None = None,
    ) -> list[NotificationSubscription]:
        data = await self._request(
            "GET",
            f"/agents/{agent_id}/notifications/subscriptions",
            params={"subscribed_to": subscribed_to},
            organisation_id=organisation_id,
        )
        return [NotificationSubscription.from_dict(s) for s in data["subscriptions"]]

    async def create_notification_subscription(
        self,
        agent_id: int,
        subscribe_to: int,
        severity: NotificationSeverity | int,
        topic_filter: list[str],
        endpoint_id: int | None = None,
        organisation_id: int | None = None,
        topic_filter_mode: NotificationTopicFilterMode | str | None = None,
        topic_filter_exclude: list[str] | None = None,
    ) -> list[dict[str, int]]:
        """Returns a list of created subscriptions, each with ``id`` and ``endpoint_id``.

        ``topic_filter`` entries are exact topic values by default; pass
        ``topic_filter_mode="regex"`` to have each entry matched as a regular
        expression against the whole canonical topic. Entries are ORed either
        way.

        ``topic_filter_exclude`` entries are always regular expressions, in
        either mode, and suppress delivery even when ``topic_filter`` matches.
        Use them to mute one topic without narrowing a broad filter, so topics
        added later still arrive. This route replaces the whole subscription,
        so omitting them clears any already stored.
        """
        payload: dict[str, Any] = {
            "subscribe_to": str(subscribe_to),
            "severity": NotificationSeverity(severity).value,
            "topic_filter": topic_filter,
        }
        if topic_filter_mode is not None:
            payload["topic_filter_mode"] = NotificationTopicFilterMode(
                topic_filter_mode
            ).value
        if topic_filter_exclude is not None:
            payload["topic_filter_exclude"] = topic_filter_exclude
        if endpoint_id is not None:
            payload["endpoint_id"] = str(endpoint_id)
        data = await self._request(
            "POST",
            f"/agents/{agent_id}/notifications/subscriptions",
            data=payload,
            organisation_id=organisation_id,
        )
        return [
            {"id": int(s["id"]), "endpoint_id": int(s["endpoint_id"])}
            for s in data["subscriptions"]
        ]

    async def update_notification_subscription(
        self,
        agent_id: int,
        subscription_id: int,
        severity: NotificationSeverity | int | None = None,
        topic_filter: list[str] | None = None,
        organisation_id: int | None = None,
        topic_filter_mode: NotificationTopicFilterMode | str | None = None,
        topic_filter_exclude: list[str] | None = None,
    ):
        """Partially update a subscription.

        ``topic_filter_exclude`` entries are always regular expressions and
        suppress delivery even when ``topic_filter`` matches. Omit it to leave
        the stored exclusions alone; pass an empty list to clear them.
        """
        payload: dict[str, Any] = {}
        if severity is not None:
            payload["severity"] = NotificationSeverity(severity).value
        if topic_filter is not None:
            payload["topic_filter"] = topic_filter
        if topic_filter_mode is not None:
            payload["topic_filter_mode"] = NotificationTopicFilterMode(
                topic_filter_mode
            ).value
        if topic_filter_exclude is not None:
            payload["topic_filter_exclude"] = topic_filter_exclude
        await self._request(
            "PATCH",
            f"/agents/{agent_id}/notifications/subscriptions/{subscription_id}",
            data=payload,
            organisation_id=organisation_id,
        )

    async def delete_notification_subscription(
        self,
        agent_id: int,
        subscription_id: int,
        organisation_id: int | None = None,
    ):
        await self._request(
            "DELETE",
            f"/agents/{agent_id}/notifications/subscriptions/{subscription_id}",
            organisation_id=organisation_id,
        )

    async def list_default_notification_subscriptions(
        self,
        agent_id: int,
        subscribed_to: int | None = None,
        organisation_id: int | None = None,
    ) -> list[NotificationSubscription]:
        data = await self._request(
            "GET",
            f"/agents/{agent_id}/notifications/subscriptions/default",
            params={"subscribed_to": subscribed_to},
            organisation_id=organisation_id,
        )
        return [NotificationSubscription.from_dict(s) for s in data["subscriptions"]]

    async def delete_default_notification_subscription(
        self,
        agent_id: int,
        subscribed_to: int,
        organisation_id: int | None = None,
    ):
        await self._request(
            "DELETE",
            f"/agents/{agent_id}/notifications/subscriptions/default/{subscribed_to}",
            organisation_id=organisation_id,
        )

    async def list_notification_subscribers(
        self,
        agent_id: int,
        organisation_id: int | None = None,
    ) -> list[NotificationSubscription]:
        data = await self._request(
            "GET",
            f"/agents/{agent_id}/notifications/subscribers",
            organisation_id=organisation_id,
        )
        return [NotificationSubscription.from_dict(s) for s in data["subscribers"]]

    async def update_web_push_endpoint(
        self,
        old_endpoint: str,
        endpoint: str,
        key_p256dh: str,
        key_auth: str,
        expires_at: int,
        organisation_id: int | None = None,
    ):
        await self._request(
            "POST",
            "/agents/me/notifications/update_web_push",
            data={
                "old_endpoint": old_endpoint,
                "endpoint": endpoint,
                "key_p256dh": key_p256dh,
                "key_auth": key_auth,
                "expires_at": expires_at,
            },
            organisation_id=organisation_id,
        )

    async def list_notification_endpoint_summaries(
        self,
        agent_id: int,
        organisation_id: int | None = None,
    ) -> list[NotificationEndpointSummary]:
        """List endpoint delivery readiness without destinations or credentials.

        This is the listing available to a delegated subscription manager;
        :meth:`list_notification_endpoints` requires full endpoint access.
        """
        data = await self._request(
            "GET",
            f"/agents/{agent_id}/notifications/endpoints/summary",
            organisation_id=organisation_id,
        )
        return [NotificationEndpointSummary.from_dict(e) for e in data["endpoints"]]

    async def update_default_notification_subscription(
        self,
        agent_id: int,
        subscribed_to: int,
        severity: NotificationSeverity | int | None = None,
        topic_filter: list[str] | None = None,
        topic_filter_mode: NotificationTopicFilterMode | str | None = None,
        organisation_id: int | None = None,
    ):
        """Update every default endpoint row for one logical subscription."""
        payload: dict[str, Any] = {}
        if severity is not None:
            payload["severity"] = NotificationSeverity(severity).value
        if topic_filter is not None:
            payload["topic_filter"] = topic_filter
        if topic_filter_mode is not None:
            payload["topic_filter_mode"] = NotificationTopicFilterMode(
                topic_filter_mode
            ).value
        await self._request(
            "PATCH",
            f"/agents/{agent_id}/notifications/subscriptions/default/{subscribed_to}",
            data=payload,
            organisation_id=organisation_id,
        )

    async def fetch_webpush_public_key(self) -> str:
        """Fetch the VAPID public key used to subscribe a browser to web push.

        Unauthenticated — the key is public by design.
        """
        data = await self._request("GET", "/notifications/webpush-public-key")
        return data["key"]

    # ── Processors ─────────────────────────────────────────────────────────

    async def fetch_subscription_info(
        self,
        subscription_id: int,
        organisation_id: int | None = None,
    ) -> SubscriptionInfo:
        data = await self._request(
            "GET",
            f"/processors/subscriptions/{subscription_id}",
            organisation_id=organisation_id,
        )
        return SubscriptionInfo.from_dict(data)

    async def fetch_schedule_info(
        self,
        schedule_id: int,
        organisation_id: int | None = None,
    ) -> SubscriptionInfo:
        data = await self._request(
            "GET",
            f"/processors/schedules/{schedule_id}",
            organisation_id=organisation_id,
        )
        return SubscriptionInfo.from_dict(data)

    async def put_schedule(
        self,
        agent_id: int,
        schedule_id: int,
        app_key: str,
        permissions: list[dict[str, str]],
        is_org: bool | None = None,
        organisation_id: int | None = None,
    ) -> ProcessorTokenResponse:
        payload: dict[str, Any] = {
            "app_key": app_key,
            "permissions": permissions,
        }
        if is_org is not None:
            payload["is_org"] = is_org
        data = await self._request(
            "PUT",
            f"/agents/{agent_id}/processors/schedules/{schedule_id}",
            data=payload,
            organisation_id=organisation_id,
        )
        return ProcessorTokenResponse.from_dict(data)

    async def put_subscription(
        self,
        agent_id: int,
        subscription_id: int,
        subscription_arn: str,
        app_key: str,
        permissions: list[dict[str, str]],
        is_org: bool | None = None,
        organisation_id: int | None = None,
        subscribed_to_agent: int | None = None,
    ):
        payload: dict[str, Any] = {
            "subscription_arn": subscription_arn,
            "app_key": app_key,
            "permissions": permissions,
        }
        if is_org is not None:
            payload["is_org"] = is_org
        if subscribed_to_agent is not None:
            payload["subscribed_to_agent"] = subscribed_to_agent
        await self._request(
            "PUT",
            f"/agents/{agent_id}/processors/subscriptions/{subscription_id}",
            data=payload,
            organisation_id=organisation_id,
        )

    async def put_ingestion_endpoint(
        self,
        agent_id: int,
        ingestion_id: int,
        lambda_arn: str,
        cidr_ranges: list[str],
        throttle_limit: int,
        app_key: str,
        permissions: list[dict[str, str]],
        signing_key: str | None = None,
        signing_key_hash_header: str | None = None,
        never_replace_token: bool = False,
        mini_token: bool = False,
        is_org: bool | None = None,
        organisation_id: int | None = None,
        origin: str | None = None,
    ) -> ProcessorTokenResponse:
        payload: dict[str, Any] = {
            "lambda_arn": lambda_arn,
            "cidr_ranges": cidr_ranges,
            "throttle_limit": throttle_limit,
            "app_key": app_key,
            "permissions": permissions,
            "never_replace_token": never_replace_token,
            "mini_token": mini_token,
        }
        if signing_key is not None:
            payload["signing_key"] = signing_key
        if signing_key_hash_header is not None:
            payload["signing_key_hash_header"] = signing_key_hash_header
        if is_org is not None:
            payload["is_org"] = is_org
        # Identifies the external system allowed to complete this ingestion's
        # unauthenticated setup handshake (an AWS IoT rule destination ARN).
        # Omitting it clears any previously registered origin.
        if origin is not None:
            payload["origin"] = origin
        data = await self._request(
            "PUT",
            f"/agents/{agent_id}/processors/ingestions/{ingestion_id}",
            data=payload,
            organisation_id=organisation_id,
        )
        return ProcessorTokenResponse.from_dict(data)

    async def delete_ingestion_endpoint(
        self,
        agent_id: int,
        ingestion_id: int,
        organisation_id: int | None = None,
    ) -> None:
        await self._request(
            "DELETE",
            f"/agents/{agent_id}/processors/ingestions/{ingestion_id}",
            organisation_id=organisation_id,
        )

    async def regenerate_schedule_token(
        self,
        agent_id: int,
        schedule_id: int,
        organisation_id: int | None = None,
    ) -> str:
        """Mint a fresh long-lived token for a processor schedule."""
        data = await self._request(
            "POST",
            f"/agents/{agent_id}/processors/schedules/{schedule_id}/token",
            organisation_id=organisation_id,
        )
        return data["token"]

    async def invoke_ingestion_endpoint(
        self,
        agent_id: int,
        ingestion_id: int,
        payload: dict[str, Any],
        wait: bool = False,
        json_response: bool = False,
        organisation_id: int | None = None,
    ) -> dict[str, Any] | None:
        """Forward a payload to an ingestion endpoint's Lambda.

        With ``wait=False`` (the default) the invocation is asynchronous and
        the response is ``None``. With ``wait=True`` the result carries
        ``status_code``, ``payload``, and — when the function failed —
        ``function_error`` and ``log_result``. ``json_response`` parses the
        Lambda's payload as JSON rather than returning it base64-encoded.
        """
        return await self._request(
            "POST",
            f"/agents/{agent_id}/processors/ingestions/{ingestion_id}/invoke",
            data=payload,
            params={"wait": wait, "json_response": json_response},
            organisation_id=organisation_id,
        )

    # ── TURN ───────────────────────────────────────────────────────────────

    async def fetch_turn_token(
        self,
        role: str,
        camera_name: str,
        device_id: int | None = None,
        organisation_id: int | None = None,
    ) -> TurnCredential:
        payload: dict[str, Any] = {"role": role, "camera_name": camera_name}
        if device_id is not None:
            payload["device_id"] = str(device_id)
        data = await self._request(
            "POST",
            "/turn/token",
            data=payload,
            organisation_id=organisation_id,
        )
        return TurnCredential.from_dict(data)

    # ── Device token rotation ─────────────────────────────────────────────

    async def rotate_device_token(self, agent_id: int) -> RotatedDeviceToken:
        """Trade in the current device token for a fresh one.

        Authenticated with the device's *current* v1 mini-token (the one
        already on this client). Mints a new token but does NOT advance the
        agent's revocation floor — the old token stays valid until
        :py:meth:`confirm_device_token` is called.

        Requires the agent to be opted in to self-rotation (admin sets
        ``token_self_rotation`` via the internal token-policy endpoint).
        """
        data = await self._request(
            "POST",
            f"/agents/{agent_id}/token/rotate",
        )
        return RotatedDeviceToken.from_dict(data)

    async def confirm_device_token(self, agent_id: int) -> ConfirmedDeviceToken:
        """Commit a rotation: retire every older token for this agent.

        Must be called with the NEW token as the bearer — its presence
        proves the device received and can use it. Call
        :py:meth:`~pydoover.api.data._base.BaseClient.set_token` (or
        whichever switch your auth layer uses) to install the new token
        *before* invoking this. The floor bump is idempotent at the server,
        so retrying a confirm after a transient failure is safe.
        """
        data = await self._request(
            "POST",
            f"/agents/{agent_id}/token/confirm",
        )
        return ConfirmedDeviceToken.from_dict(data)

    async def list_secrets(
        self, agent_id: int, inherited: bool = False
    ) -> list[dict[str, Any]]:
        """Secrets on an agent (metadata only). ``inherited`` adds those of the
        groups above it, which it may use."""
        params = {"inherited": "true"} if inherited else None
        return await self._request("GET", f"/agents/{agent_id}/secrets", params=params)

    async def get_secret_metadata(self, agent_id: int, name: str) -> dict[str, Any]:
        return await self._request("GET", f"/agents/{agent_id}/secrets/{name}")

    async def create_secret(
        self, agent_id: int, name: str, value: str, description: str | None = None
    ) -> dict[str, Any]:
        data = {"name": name, "value": value}
        if description is not None:
            data["description"] = description
        return await self._request("POST", f"/agents/{agent_id}/secrets", data=data)

    async def update_secret(
        self, agent_id: int, name: str, description: str | None
    ) -> dict[str, Any]:
        return await self._request(
            "PATCH",
            f"/agents/{agent_id}/secrets/{name}",
            data={"description": description},
        )

    async def set_secret_value(
        self, agent_id: int, name: str, value: str
    ) -> dict[str, Any]:
        return await self._request(
            "PUT", f"/agents/{agent_id}/secrets/{name}/value", data={"value": value}
        )

    async def delete_secret(self, agent_id: int, name: str) -> None:
        await self._request("DELETE", f"/agents/{agent_id}/secrets/{name}")

    async def get_secret(self, agent_id: int, name: str) -> dict[str, Any]:
        """A secret's value. Every read is audited."""
        return await self._request(
            "GET",
            f"/agents/{agent_id}/secrets/{name}/value",
        )

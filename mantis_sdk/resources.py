"""resource groups for the rest surface and the rich SpaceHandle returned by create_space.

these wrap HttpClient with a domain-oriented api (client.spaces, client.maps, ...).
the heavy synthesis create+poll logic lives in SpacesResource._poll_until_done."""
from __future__ import annotations

import io
import json
import logging
import time
import uuid
from collections.abc import Callable, Iterator
from typing import Any

import pandas as pd

from ._http import HttpClient
from .enums import AIProvider, DataType, ReducerModels, SpacePrivacy
from .exceptions import FeatureUnavailableError, MantisError, SpaceCreationError

logger = logging.getLogger("mantis_sdk")

# callback invoked on each progress poll: (percent, message, progress_tree).
ProgressCallback = Callable[[int, str | None, Any], None]
# callback to select among legacy umap variations (kept for signature compatibility).
VariationCallback = Callable[[dict], str]


def _visibility_from_privacy_level(
    privacy_level: SpacePrivacy | str | None,
    visibility: str | None,
) -> str:
    """Resolve the backend `visibility` field ('private' | 'unlisted').

    The backend hard-rejects the legacy `is_public` field (and 'public' as a
    visibility — public is set only by backend code). Map the legacy
    SpacePrivacy enum onto the two user-settable values: PUBLIC requests a
    link-shareable space ('unlisted'), PRIVATE/SHARED stay 'private'.
    An explicit `visibility=` argument wins over `privacy_level=`.
    """
    if visibility is not None:
        return str(visibility)
    level = str(privacy_level) if privacy_level is not None else str(SpacePrivacy.PRIVATE)
    return "unlisted" if level == str(SpacePrivacy.PUBLIC) else "private"


class SpaceHandle(dict):
    """rich handle for a created/opened space.

    subclasses dict so legacy code that does create_space(...)["space_id"] still works,
    while new code can call methods like .open(), .list_maps(), .get_annotations()."""

    def __init__(self, space_id: str, map_id: str | None, client: MantisClientProtocol):
        super().__init__(space_id=space_id, map_id=map_id)
        self.space_id = space_id
        self.map_id = map_id
        self._client = client

    def __repr__(self) -> str:
        return f"SpaceHandle(space_id={self.space_id!r}, map_id={self.map_id!r})"

    # --- maps ---
    def list_maps(self) -> list[dict]:
        """list maps belonging to this space via /api/listMaps/."""
        resp = self._client.http.request("GET", "/api/listMaps", params={"space_id": self.space_id})
        if isinstance(resp, dict):
            return resp.get("maps", resp.get("data", []))
        return resp or []

    # --- annotations ---
    def get_annotations(self) -> list[dict]:
        return self._client.annotations.list(self.map_id or self.space_id)

    # --- points (lazy, paginated) ---
    def iter_points(self, page_size: int = 200) -> Iterator[dict]:
        """yield idea ids for this space's primary map, paging transparently."""
        map_id = self.map_id or self.space_id
        offset = 0
        while True:
            resp = self._client.http.request(
                "GET", "/api/listIdeas",
                params={"map_id": map_id, "limit": page_size, "offset": offset},
            )
            batch = resp.get("ideas", resp) if isinstance(resp, dict) else resp
            if not batch:
                break
            yield from batch
            if len(batch) < page_size:
                break
            offset += page_size

    @property
    def points(self) -> Iterator[dict]:
        return self.iter_points()

    # --- browser ---
    async def aopen(self, colab: bool = False):
        return await self._client.spaces.aopen(self.space_id, colab=colab)

    def delete(self) -> Any:
        return self._client.http.request("DELETE", f"/api/spaces/delete/{self.space_id}")


class MantisClientProtocol:
    """structural type hint for the client passed to resources (avoids a circular import)."""

    http: HttpClient
    spaces: SpacesResource
    annotations: AnnotationsResource
    space_states: SpaceStatesResource
    aliases: AliasesResource


class _BaseResource:
    def __init__(self, client: MantisClientProtocol):
        self._client = client
        self.http = client.http


class SpacesResource(_BaseResource):
    """create, open, and manage spaces."""

    POLL_INTERVAL = 1.0

    def get_all(self) -> dict:
        """raw /api/getSpaces payload: {public, featured, private, shared, projects}."""
        return self.http.request("GET", "/api/getSpaces")

    def ids_by_name(self, space_name: str, privacy_levels: list[SpacePrivacy | str]) -> list[str]:
        spaces = self.get_all()
        ids: list[str] = []
        for level in privacy_levels:
            key = str(level)
            for space in spaces.get(key, []):
                if space.get("space_name") == space_name:
                    # current getSpaces returns "id"; tolerate the older "space_id" too.
                    sid = space.get("id") or space.get("space_id")
                    if sid:
                        ids.append(sid)
        return ids

    def create(
        self,
        space_name: str,
        data: pd.DataFrame | str,
        data_types: dict[str, DataType | str],
        *,
        custom_models: list[str | None] | None = None,
        reducer: ReducerModels | str = ReducerModels.UMAP,
        privacy_level: SpacePrivacy | str = SpacePrivacy.PRIVATE,
        visibility: str | None = None,
        ai_provider: AIProvider | str = AIProvider.OpenAI,
        chat_model: str = "gpt-4o-mini",
        embedding_model: str = "text-embedding-3-small",
        on_progress: ProgressCallback | None = None,
        on_receive_id: Callable[[str, str], None] | None = None,
        show_progress: bool = False,
        wait: bool = True,
        stall_timeout: float | None = 600.0,
        space_id: str | None = None,
        map_id: str | None = None,
        map_name: str | None = None,
        embedding_config: dict | None = None,
        reduction_config: dict | None = None,
        clustering_config: dict | None = None,
        labeling_config: dict | None = None,
    ) -> SpaceHandle:
        """create a space from a DataFrame or csv path, then (by default) poll to completion.

        returns a SpaceHandle carrying space_id and map_id. set wait=False to return as soon
        as the pipeline is enqueued. stall_timeout raises if progress stops advancing.

        pass an explicit space_id to add this map to an EXISTING space (the backend
        get_or_creates the space, so reusing a space_id is idempotent). pass a stable map_id
        to refresh that map in place on re-runs (the backend updates the map of that id rather
        than creating a new one) — this is how you keep one space with a fixed set of maps.

        map_name names the map; without it the backend falls back to "Untitled Map". defaults
        to space_name so a single-map space gets a sensible label out of the box.

        privacy_level/visibility control the space's access tier. the backend no longer
        accepts the legacy is_public field: it wants `visibility` in {'private','unlisted'}
        ('public' is set only by backend code). SpacePrivacy.PUBLIC maps to 'unlisted'
        (link-shareable); pass visibility='unlisted'/'private' explicitly to override."""
        buffer, columns, file_extension = self._load_data(data)

        data_types_sanitized = self._sanitize_data_types(columns, data_types)

        # custom_models must align with the number of columns we describe, not just the
        # subset the caller passed in data_types. default to all-None.
        if custom_models is None:
            custom_models = [None] * len(data_types_sanitized)
        if len(custom_models) != len(data_types_sanitized):
            raise MantisError(
                f"custom_models length ({len(custom_models)}) must match the number of "
                f"columns ({len(data_types_sanitized)})"
            )

        space_id = space_id or str(uuid.uuid4())
        file_key = f"{space_name}-{space_id}.{file_extension}"

        # pipeline config dicts. the backend's CreateMapSerializer (since the
        # Synthesis abstraction change, MantisAPI #1780) hard-requires all four
        # as dicts in the request — a create without them 400s with
        # "This configuration object is required." these are the minimal
        # self-defaulting shapes the backend accepts (verified against prod).
        embedding_config = embedding_config or {
            "method": "llm",
            "service": "vllm-embeddings",
            "model": "auto",
            "batch_size": 100,
        }
        # both request fields that name the reducer must carry the same string: .upper() used
        # to be applied here and not to red_model, which agreed for UMAP and PCA+UMAP but sent
        # "T-SNE" alongside red_model="t-SNE".
        reducer_value = ReducerModels.coerce(reducer)
        reduction_config = reduction_config or {
            "reduction_method": reducer_value,
            "start_dimension": None,
            "end_dimension": 2,
        }
        clustering_config = clustering_config or {"clustering_method": "k_means"}
        labeling_config = labeling_config or {
            "config_type": "metadata",
            "service": "vllm-instruct",
            "model": "auto",
        }

        form_data = {
            "space_id": space_id,
            "space_name": space_name,
            "map_name": map_name or space_name,  # backend defaults to "Untitled Map" if omitted
            "visibility": _visibility_from_privacy_level(privacy_level, visibility),
            "red_model": reducer_value,
            "custom_models": json.dumps(custom_models),
            "data_types": json.dumps(data_types_sanitized),
            "ai_provider": str(ai_provider),
            "file_key": file_key,
            "chat_model": chat_model,
            "embedding_model": embedding_model,
            "embedding_config": json.dumps(embedding_config),
            "reduction_config": json.dumps(reduction_config),
            "clustering_config": json.dumps(clustering_config),
            "labeling_config": json.dumps(labeling_config),
        }
        if map_id:  # stable map id → backend refreshes that map in place instead of minting one
            form_data["map_id"] = map_id
        files = {"file": (f"data.{file_extension}", buffer, f"text/{file_extension}")}

        resp = self.http.request("POST", "/synthesis/landscape", data=form_data, files=files)

        # current backend returns {map_id, space_id, status}; there is no layer_id anymore.
        map_id = resp.get("map_id")
        space_id = resp.get("space_id", space_id)
        if not map_id:
            raise SpaceCreationError(f"create response missing map_id: {resp}")

        if on_receive_id is not None:
            on_receive_id(space_id, map_id)

        if wait:
            self._poll_until_done(
                map_id, on_progress=on_progress, show_progress=show_progress, stall_timeout=stall_timeout
            )

        return SpaceHandle(space_id, map_id, self._client)

    def from_github(
        self,
        repo_url: str,
        space_name: str | None = None,
        *,
        privacy_level: SpacePrivacy | str = SpacePrivacy.PRIVATE,
        visibility: str | None = None,
        on_progress: ProgressCallback | None = None,
        show_progress: bool = False,
        wait: bool = True,
        **extra: Any,
    ) -> SpaceHandle:
        """create a space by analyzing a github repository (synthesis/github/)."""
        space_id = str(uuid.uuid4())
        payload = {
            "space_id": space_id,
            "space_name": space_name or repo_url.rstrip("/").split("/")[-1],
            "repo_url": repo_url,
            "visibility": _visibility_from_privacy_level(privacy_level, visibility),
            **extra,
        }
        resp = self.http.request("POST", "/synthesis/github", json=payload)
        map_id = resp.get("map_id")
        space_id = resp.get("space_id", space_id)
        if not map_id:
            raise SpaceCreationError(f"github create response missing map_id: {resp}")
        if wait:
            self._poll_until_done(map_id, on_progress=on_progress, show_progress=show_progress)
        return SpaceHandle(space_id, map_id, self._client)

    # the remaining backend creation pipelines are scaffolded; wire them as needed.
    def from_molecules(self, *args: Any, **kwargs: Any) -> SpaceHandle:
        raise FeatureUnavailableError("from_molecules wraps synthesis/molecules/ — not yet wired in the sdk")

    def from_h5ad(self, *args: Any, **kwargs: Any) -> SpaceHandle:
        raise FeatureUnavailableError("from_h5ad wraps synthesis/h5ad/create/ — not yet wired in the sdk")

    def embed_only(self, *args: Any, **kwargs: Any) -> SpaceHandle:
        raise FeatureUnavailableError("embed_only wraps synthesis/embed-only/ — not yet wired in the sdk")

    # --- helpers ---
    @staticmethod
    def _load_data(data: pd.DataFrame | str):
        file_extension = "csv"
        if isinstance(data, pd.DataFrame):
            buffer = io.BytesIO()
            data.to_csv(buffer, index=False)
            buffer.seek(0)
            return buffer, list(data.columns), file_extension
        if isinstance(data, str):
            file_extension = data.split(".")[-1] or "csv"
            columns = list(pd.read_csv(data, nrows=1).columns)
            return open(data, "rb"), columns, file_extension
        raise MantisError("data must be a pandas DataFrame or a file path string")

    @staticmethod
    def _sanitize_data_types(columns, data_types: dict[str, DataType | str]) -> list[dict]:
        """convert {column -> type} into the per-column boolean dicts the backend expects.
        columns not present in data_types are marked delete=True."""
        sanitized = []
        for column in columns:
            chosen = str(data_types.get(column, DataType.Delete))
            sanitized.append({str(dt): (str(dt) == chosen) for dt in DataType})
        return sanitized

    def _poll_until_done(
        self,
        map_id: str,
        *,
        on_progress: ProgressCallback | None = None,
        show_progress: bool = False,
        stall_timeout: float | None = 600.0,
    ) -> None:
        """poll synthesis/progress/<map_id>/ until completed or errored.

        stall_timeout guards against a pipeline that never advances (e.g. no celery worker):
        if progress doesn't change for that many seconds, raise instead of hanging forever.
        pass None to wait indefinitely."""
        bar = None
        if show_progress:
            try:
                from tqdm import tqdm

                bar = tqdm(total=100, desc="synthesizing space", unit="%")
            except ImportError:
                logger.debug("tqdm not installed; show_progress ignored")

        last = -1
        last_change = time.monotonic()
        try:
            while True:
                progress = self.http.request("GET", f"synthesis/progress/{map_id}")
                if progress.get("error"):
                    raise SpaceCreationError(progress["error"])

                pct = int(progress.get("progress", 0))
                if pct != last:
                    if on_progress is not None:
                        on_progress(pct, progress.get("message"), progress.get("progress_tree"))
                    if bar is not None:
                        bar.update(pct - max(last, 0))
                    last = pct
                    last_change = time.monotonic()

                if progress.get("completed") or pct >= 100:
                    return

                if stall_timeout is not None and (time.monotonic() - last_change) > stall_timeout:
                    raise SpaceCreationError(
                        f"synthesis stalled at {pct}% for over {stall_timeout:.0f}s "
                        f"(map_id={map_id}); is a celery worker running?"
                    )
                time.sleep(self.POLL_INTERVAL)
        finally:
            if bar is not None:
                bar.close()

    # --- browser open (delegates to the playwright Space) ---
    async def aopen(self, space_id: str, colab: bool = False):
        from .space import Space

        return await Space.create(
            space_id,
            _request=self._legacy_request_adapter(),
            cookie=self.http.cookie,
            config=self.http.config,
            colab=colab,
        )

    def _legacy_request_adapter(self):
        """adapt the new HttpClient.request to the (method, endpoint, **kwargs) signature
        the Space browser class expects for its occasional rest calls."""
        def _request(method: str, endpoint: str, rm_slash: bool = False, **kwargs):
            return self.http.request(method, endpoint, rm_slash=rm_slash, **kwargs)

        return _request


class MapsResource(_BaseResource):
    """read-side access to maps and their ideas/points."""

    def list(self, space_id: str) -> list[dict]:
        resp = self.http.request("GET", "/api/listMaps", params={"space_id": space_id})
        if isinstance(resp, dict):
            return resp.get("maps", resp.get("data", []))
        return resp or []

    def list_idea_ids(self, map_id: str) -> list[str]:
        resp = self.http.request("GET", "/api/listIdeas", params={"map_id": map_id})
        if isinstance(resp, dict):
            return resp.get("ideas", resp.get("ids", []))
        return resp or []

    def get_ideas(self, ids: list[str]) -> Any:
        return self.http.request("GET", "/api/getIdeas", params={"ids": ",".join(ids)})


class SpaceStatesResource(_BaseResource):
    """create/list space-states — a per-user live view of a space (selection, bags, active map).

    agents need a space-state id so their MCP tools know which space/map to act on; the backend
    only sets the X-Space-State-ID header when ws/chat is given a space_state_id. the browser
    mints one when you open a space; a headless sdk session mints one here (same cookie-auth
    endpoint the frontend uses)."""

    def create(self, space_id: str, name: str = "SDK") -> str:
        """get-or-create a space-state for (space, name) and return its id.

        space-state is unique on (space, name, created_by), so blindly POSTing the same name
        twice raises an integrity error (500) on re-runs. we reuse an existing state of this
        name when present — making the call idempotent."""
        for existing in self.list(space_id):
            if isinstance(existing, dict) and existing.get("name") == name and existing.get("id"):
                return existing["id"]
        resp = self.http.request(
            "POST", "/api/space-state", json={"space_id": space_id, "name": name}
        )
        if not isinstance(resp, dict) or "id" not in resp:
            raise MantisError(f"space-state create returned no id: {resp}")
        return resp["id"]

    def list(self, space_id: str) -> list[dict]:
        resp = self.http.request("GET", "/api/space-state", params={"space_id": space_id})
        if isinstance(resp, dict):
            return resp.get("states", resp.get("results", []))
        return resp if isinstance(resp, list) else (resp or [])


class FeaturedChatResource(_BaseResource):
    """pin a conversation to a space so it auto-loads for visitors."""

    def get(self, space_id: str) -> dict:
        """get the featured chat for a space. returns {featured_chat_id, user_chat_session_id}."""
        return self.http.request("GET", "/api/featured-chat", params={"space_id": space_id})

    def set(self, space_id: str, chat_id: str, *, messages: list[dict] | None = None,
            title: str | None = None) -> dict:
        """pin a chat as the space's featured conversation. clears all user copies.

        pass messages to ensure the chat is persisted (Agno may not have flushed yet)."""
        payload: dict = {"space_id": space_id, "chat_id": chat_id}
        if messages:
            payload["messages"] = messages
        if title:
            payload["title"] = title
        return self.http.request("PUT", "/api/featured-chat", json=payload)

    def clear(self, space_id: str) -> dict:
        """remove the featured chat from a space."""
        return self.http.request(
            "DELETE", "/api/featured-chat", params={"space_id": space_id}
        )

    def clone(self, space_id: str) -> str:
        """clone the featured chat for the current user. returns the new session_id."""
        resp = self.http.request(
            "POST", "/api/featured-chat/clone", json={"space_id": space_id}
        )
        if not isinstance(resp, dict) or "chat_session_id" not in resp:
            raise MantisError(f"featured chat clone failed: {resp}")
        return resp["chat_session_id"]


class AliasesResource(_BaseResource):
    """human-friendly URL aliases for spaces (/space/<alias> resolves to the space).

    lets a job maintain a STABLE url (e.g. /space/m4m) that always points at the same space.
    set() is owner-only and (on a backend with the idempotency fix) safe to re-call on the
    same space; resolve_or_create_space() encodes the idempotent recipe so re-runs don't make
    duplicate spaces."""

    def resolve(self, alias: str) -> str | None:
        """alias → space_id, or None if no accessible space has it."""
        try:
            resp = self.http.request("GET", "/api/getSpaceFromAlias", params={"alias": alias})
        except MantisError:
            return None  # backend returns 400 when not found; treat as "no such alias"
        return resp.get("project_id") if isinstance(resp, dict) else None

    def get(self, space_id: str) -> str | None:
        """space_id → its alias, or None."""
        try:
            resp = self.http.request("GET", "/api/getAliasFromSpaceId", params={"project_id": space_id})
        except MantisError:
            return None
        return resp.get("alias") if isinstance(resp, dict) else None

    def set(self, space_id: str, alias: str) -> Any:
        """point an alias at a space (owner-only)."""
        return self.http.request(
            "POST", "/api/setSpaceAlias", json={"space_id": space_id, "alias": alias}
        )

    def resolve_or_create_space(self, alias: str) -> tuple[str, bool]:
        """return (space_id, created) for `alias`, minting a DETERMINISTIC space id if absent.

        the guardrail for idempotency: if the alias already resolves, reuse that space (and do
        NOT re-set the alias — older backends 400 on that). otherwise derive a stable space id
        from the alias (uuid5) so concurrent first-runs converge on one space instead of racing
        to create two. the caller then creates maps into space_id and, only when created=True,
        calls set(space_id, alias) once."""
        existing = self.resolve(alias)
        if existing:
            return existing, False
        space_id = str(uuid.uuid5(uuid.NAMESPACE_URL, f"mantis-sdk-alias:{alias}"))
        return space_id, True


class AnnotationsResource(_BaseResource):
    """text annotations are now served over rest (the old ws/space/ socket was removed)."""

    def list(self, map_id: str) -> list[dict]:
        resp = self.http.request("GET", "/api/getAnnotations", params={"map_id": map_id})
        if isinstance(resp, dict):
            return resp.get("annotations", [])
        return resp or []

    def create(self, map_id: str, payload: dict) -> Any:
        body = {"map_id": map_id, **payload}
        return self.http.request("POST", "/api/createAnnotation", json=body)


class SearchResource(_BaseResource):
    """server-side cluster-question generation. the route is currently disabled backend-side."""

    def cluster_questions(
        self,
        space_id: str,
        *,
        depth: int = 3,
        breadth: int = 3,
        sample_size: int = 8,
        max_questions: int = 0,
        context: str = "",
        output_format: str = "json",
    ) -> Any:
        raise FeatureUnavailableError(
            "GET /api/getClusterQuestionTrees/ is disabled on the backend "
            "(conduit/urls.py). re-enable the route to use cluster_questions()."
        )

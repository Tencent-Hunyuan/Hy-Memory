"""
Agent Memory V2 - HydraDBGraphStore

HydraDB graph backend. Uses the same optional neo4j Python driver as the
Neo4j store, wrapped with a sync driver in a thread-pool executor.

HydraDB node ids are caller-supplied non-negative integers. Hy-Memory keeps
its string keys as properties and maps (label, key) onto a deterministic
63-bit id. Writes use auto-commit session.run only. There is no schema DDL.
"""

from typing import Optional, List, Dict, Any, Sequence, Tuple
from datetime import datetime
import asyncio
import concurrent.futures
import functools
import hashlib
import json
import logging

from ..models.memory import MemoryNode, MemoryLayer, MemoryStatus
from ..config import MemoryConfig
from ..structure import parse_hierarchy_path_payload
from .graph_store_base import (
    GraphStoreBase,
    embed_text_for_graph,
    make_entity_id,
    normalize_entity_name,
)

logger = logging.getLogger(__name__)

_GRAPH_POOL_SIZE = 64
_graph_executor = concurrent.futures.ThreadPoolExecutor(
    max_workers=_GRAPH_POOL_SIZE, thread_name_prefix="hydradb-graph"
)
_BATCH_LIMIT = 1024
_ID_MASK = (1 << 63) - 1

_MEMORY_KEY = "node_id"
_LABEL_KEYS = {
    "Memory": "node_id",
    "User": "isolation_key",
    "Topic": "topic_id",
    "HierarchyTopic": "hierarchy_topic_id",
    "Entity": "entity_id",
    "VdbRef": "node_id",
}


class HydraDBIdCollisionError(RuntimeError):
    """Raised when two different Hy-Memory keys map to the same HydraDB id."""


def hydra_node_id(label: str, key: str) -> int:
    """Map a (label, string key) pair to a deterministic non-negative int64."""
    payload = ("%s\0%s" % (label, key)).encode("utf-8")
    digest = hashlib.sha256(payload).digest()
    return int.from_bytes(digest[:8], "big") & _ID_MASK


def hydra_rel_id(rel_type: str, src: int, dst: int, extra: str = "") -> int:
    """Map a directed relationship onto a deterministic non-negative int64."""
    payload = ("%s\0%s\0%s\0%s" % (rel_type, src, dst, extra)).encode("utf-8")
    digest = hashlib.sha256(payload).digest()
    return int.from_bytes(digest[:8], "big") & _ID_MASK


def _run_in_graph_pool(func, *args, **kwargs):
    loop = asyncio.get_event_loop()
    if args or kwargs:
        return loop.run_in_executor(
            _graph_executor, functools.partial(func, *args, **kwargs)
        )
    return loop.run_in_executor(_graph_executor, func)


def _chunks(rows: Sequence[Dict[str, Any]], size: int = _BATCH_LIMIT):
    for i in range(0, len(rows), size):
        yield list(rows[i:i + size])


def _iso(value: Any) -> str:
    if value is None:
        return ""
    if isinstance(value, datetime):
        return value.isoformat()
    return str(value)


def _scalar(value: Any) -> Any:
    """HydraDB rejects null parameters. Convert missing values to empty scalars."""
    if value is None:
        return ""
    if isinstance(value, datetime):
        return value.isoformat()
    if isinstance(value, bool):
        return value
    if isinstance(value, int) and not isinstance(value, bool):
        return int(value)
    if isinstance(value, float):
        return float(value)
    if isinstance(value, str):
        return value
    if isinstance(value, (list, tuple)):
        out = []
        for item in value:
            if item is None:
                continue
            if isinstance(item, (int, float, bool, str)):
                out.append(item)
            else:
                out.append(str(item))
        return out
    return str(value)


def _clean_params(params: Optional[Dict[str, Any]]) -> Dict[str, Any]:
    cleaned: Dict[str, Any] = {}
    for key, value in (params or {}).items():
        if key == "rows" and isinstance(value, list):
            rows = []
            for row in value:
                item = {}
                for rk, rv in row.items():
                    # UNWIND batch rows only accept scalar fields.
                    if isinstance(rv, (list, tuple)):
                        item[rk] = json.dumps(list(rv))
                    else:
                        item[rk] = _scalar(rv)
                rows.append(item)
            cleaned[key] = rows
        else:
            cleaned[key] = _scalar(value)
    return cleaned


def _cosine(left: Sequence[float], right: Sequence[float]) -> float:
    if not left or not right:
        return 0.0
    n = min(len(left), len(right))
    dot = 0.0
    ln = 0.0
    rn = 0.0
    for i in range(n):
        a = float(left[i])
        b = float(right[i])
        dot += a * b
        ln += a * a
        rn += b * b
    if ln <= 0.0 or rn <= 0.0:
        return 0.0
    return dot / ((ln ** 0.5) * (rn ** 0.5))


def _as_float_list(value: Any) -> Optional[List[float]]:
    if value is None or value == "":
        return None
    if isinstance(value, str):
        try:
            value = json.loads(value)
        except (json.JSONDecodeError, TypeError):
            return None
    if not isinstance(value, (list, tuple)) or not value:
        return None
    try:
        return [float(x) for x in value]
    except (TypeError, ValueError):
        return None


class HydraDBGraphStore(GraphStoreBase):
    """HydraDB graph store using Bolt and the neo4j Python driver."""

    _supports_batch_topic_tags = True
    _supports_batch_memory_nodes = True
    _supports_batch_entity_mentions = True
    _supports_batch_related_edges = True
    _supports_batch_temporal_edges = True

    def __init__(self, config: MemoryConfig):
        super().__init__(config)
        self._driver = None
        graph_config = getattr(config, "graph_store", None)
        self._url = getattr(graph_config, "url", None) or "bolt://localhost:7687"
        self._username = getattr(graph_config, "username", None) or "hydradb"
        self._password = getattr(graph_config, "password", None) or ""
        self._database = getattr(graph_config, "database", None) or "default"

    def _redact(self, text: Any) -> str:
        message = str(text)
        if self._password:
            message = message.replace(self._password, "***")
        return message

    async def initialize(self) -> None:
        """Open a Bolt session. HydraDB has no schema indexes or constraints."""
        try:
            import neo4j
        except ImportError:
            raise ImportError(
                "neo4j is required. Install with: pip install neo4j"
            )
        if not self._password:
            raise ValueError(
                "HYDRADB_PASSWORD is required when MEMORY_GRAPH_PROVIDER=hydradb"
            )
        self._driver = neo4j.GraphDatabase.driver(
            self._url,
            auth=(self._username, self._password),
        )
        await _run_in_graph_pool(self._driver.verify_connectivity)
        logger.info(
            "HydraDBGraphStore initialized, url=%s, database=%s",
            self._url, self._database,
        )

    async def close(self) -> None:
        if self._driver:
            self._driver.close()
            self._driver = None
        logger.info("HydraDBGraphStore closed")

    async def _run(
        self, query: str, params: Optional[Dict[str, Any]] = None,
    ) -> List[Dict[str, Any]]:
        if self._driver is None:
            raise RuntimeError("HydraDBGraphStore is not initialized")
        cleaned = _clean_params(params)

        def _exec():
            with self._driver.session(database=self._database) as session:
                result = session.run(query, cleaned)
                rows = result.data()
                result.consume()
                return rows

        try:
            return await _run_in_graph_pool(_exec)
        except Exception as exc:
            raise RuntimeError(self._redact(exc)) from None

    async def _run_single(
        self, query: str, params: Optional[Dict[str, Any]] = None,
    ) -> Optional[Dict[str, Any]]:
        rows = await self._run(query, params)
        return rows[0] if rows else None

    async def _run_write(
        self, query: str, params: Optional[Dict[str, Any]] = None,
    ) -> None:
        await self._run(query, params)

    async def _check_collisions(
        self, label: str, rows: Sequence[Dict[str, Any]],
    ) -> None:
        if not rows:
            return
        key_prop = _LABEL_KEYS[label]
        ids = [int(row["id"]) for row in rows]
        wanted = {int(row["id"]): str(row[key_prop]) for row in rows}
        existing = await self._run(
            "MATCH (n) WHERE n.id IN $ids RETURN n.id AS id, n.%s AS key"
            % key_prop,
            {"ids": ids},
        )
        for row in existing:
            nid = int(row.get("id"))
            found = row.get("key")
            expect = wanted.get(nid)
            if expect is None:
                continue
            if found not in (None, "") and str(found) != expect:
                raise HydraDBIdCollisionError(
                    "HydraDB id %s already stores a different %s key"
                    % (nid, label)
                )

    async def _upsert_labeled(
        self, label: str, rows: Sequence[Dict[str, Any]],
    ) -> None:
        if not rows:
            return
        key_prop = _LABEL_KEYS[label]
        prepared = []
        for row in rows:
            item = dict(row)
            key = str(item[key_prop])
            item["id"] = hydra_node_id(label, key)
            item[key_prop] = key
            prepared.append(item)
        await self._check_collisions(label, prepared)
        fields = []
        for row in prepared:
            for name in row:
                if name != "id" and name not in fields:
                    fields.append(name)
        set_parts = ["n:%s" % label] + [
            "n.%s = row.%s" % (name, name) for name in fields
        ]
        query = (
            "UNWIND $rows AS row MERGE (n {id: row.id}) SET "
            + ", ".join(set_parts)
        )
        for chunk in _chunks(prepared):
            await self._run_write(query, {"rows": chunk})

    async def _merge_rels(
        self,
        rel_type: str,
        src_label: str,
        dst_label: str,
        rows: Sequence[Dict[str, Any]],
        extra_key: str = "",
    ) -> None:
        if not rows:
            return
        prepared = []
        prop_names = []
        for row in rows:
            src = int(row["src"])
            dst = int(row["dst"])
            extra = str(row.get(extra_key) or "") if extra_key else ""
            item = {
                "src": src,
                "dst": dst,
                "rid": hydra_rel_id(rel_type, src, dst, extra),
            }
            for key, value in row.items():
                if key in ("src", "dst"):
                    continue
                item[key] = value
                if key not in prop_names and key != "rid":
                    prop_names.append(key)
            prepared.append(item)
        set_clause = ""
        if prop_names:
            set_clause = " SET " + ", ".join(
                "r.%s = row.%s" % (name, name) for name in prop_names
            )
        query = (
            "UNWIND $rows AS row "
            "MATCH (a:%s {id: row.src}), (b:%s {id: row.dst}) "
            "MERGE (a)-[r:%s {id: row.rid}]->(b)%s"
            % (src_label, dst_label, rel_type, set_clause)
        )
        for chunk in _chunks(prepared):
            await self._run_write(query, {"rows": chunk})

    def _memory_params(self, node: MemoryNode) -> Dict[str, Any]:
        embedding = (
            getattr(node, "_graph_embedding", None)
            or getattr(node, "embedding", None)
        )
        behavior = getattr(node, "_graph_beh_embedding", None)
        created = getattr(node, "created_at", None) or datetime.now()
        valid_from = node.valid_from or datetime.now()
        return {
            "node_id": node.node_id,
            "isolation_key": node.get_isolation_key(),
            "user_id": node.user_id or "",
            "agent_id": node.agent_id or "",
            "source": node.source or "default",
            "layer": node.layer.value if hasattr(node.layer, "value") else str(node.layer),
            "content": node.content or "",
            "status": node.status.value if hasattr(node.status, "value") else str(node.status),
            "version": int(getattr(node, "version", 1) or 1),
            "confidence": float(node.confidence if node.confidence is not None else 1.0),
            "access_count": int(getattr(node, "access_count", 0) or 0),
            "created_at": _iso(created),
            "valid_from": _iso(valid_from),
            "valid_until": _iso(node.valid_until),
            "last_accessed_at": _iso(getattr(node, "last_accessed_at", None)),
            "superseded_by_id": getattr(node, "superseded_by_id", "") or "",
            "evidence_chain": json.dumps(getattr(node, "evidence_chain", []) or []),
            "custom_json": json.dumps(getattr(node, "custom", {}) or {}),
            "tags": json.dumps(getattr(node, "tags", []) or []),
            "extra_json": "{}",
            "embedding": json.dumps(list(embedding) if embedding else []),
            "beh_embedding": json.dumps(list(behavior) if behavior else []),
        }

    async def _existing_memory_map(
        self, node_ids: Sequence[str],
    ) -> Dict[str, Dict[str, Any]]:
        if not node_ids:
            return {}
        rows = await self._run(
            "MATCH (m:Memory) WHERE m.node_id IN $nids RETURN m",
            {"nids": list(node_ids)},
        )
        out = {}
        for row in rows:
            data = row.get("m") or {}
            if hasattr(data, "items"):
                data = dict(data)
            nid = data.get("node_id")
            if nid:
                out[str(nid)] = data
        return out

    def _merge_memory_row(
        self, incoming: Dict[str, Any], existing: Optional[Dict[str, Any]],
    ) -> Dict[str, Any]:
        row = dict(incoming)
        if not existing:
            return row
        # Match Neo4j ON MATCH: keep identity/create fields, refresh content.
        for field in (
            "isolation_key", "user_id", "agent_id", "layer",
            "created_at", "valid_from", "evidence_chain", "extra_json",
        ):
            if existing.get(field) not in (None, ""):
                row[field] = existing.get(field)
        if row.get("embedding") in (None, "", "[]") and existing.get("embedding"):
            stored = existing.get("embedding")
            row["embedding"] = stored if isinstance(stored, str) else json.dumps(stored)
        if row.get("beh_embedding") in (None, "", "[]") and existing.get("beh_embedding"):
            stored = existing.get("beh_embedding")
            row["beh_embedding"] = stored if isinstance(stored, str) else json.dumps(stored)
        return row

    # ================================================================
    # lifecycle
    # ================================================================

    async def get_stats(self) -> Dict[str, Any]:
        try:
            mc = await self._run_single("MATCH (m:Memory) RETURN count(m) AS cnt")
            uc = await self._run_single("MATCH (u:User) RETURN count(u) AS cnt")
            return {
                "backend": "hydradb",
                "url": self._url,
                "database": self._database,
                "memory_nodes": mc["cnt"] if mc else 0,
                "user_nodes": uc["cnt"] if uc else 0,
            }
        except Exception as e:
            logger.warning("get_stats failed: %s", self._redact(e))
            return {"backend": "hydradb", "error": self._redact(e)}

    async def ensure_user_node(
        self,
        isolation_key: str,
        user_id: str = "",
        agent_id: str = "",
    ) -> None:
        try:
            hid = hydra_node_id("User", isolation_key)
            existing = await self._run_single(
                "MATCH (u:User {id: $id}) RETURN u.isolation_key AS isolation_key, "
                "u.created_at AS created_at, u.user_id AS user_id, u.agent_id AS agent_id",
                {"id": hid},
            )
            created_at = datetime.now().isoformat()
            if existing:
                if existing.get("isolation_key") not in (None, "", isolation_key):
                    raise HydraDBIdCollisionError(
                        "HydraDB id %s already stores a different User key" % hid
                    )
                created_at = existing.get("created_at") or created_at
                user_id = existing.get("user_id") or user_id
                agent_id = existing.get("agent_id") or agent_id
            await self._upsert_labeled("User", [{
                "isolation_key": isolation_key,
                "user_id": user_id or "",
                "agent_id": agent_id or "",
                "created_at": created_at,
            }])
        except HydraDBIdCollisionError:
            raise
        except Exception as e:
            logger.warning("ensure_user_node failed: %s", self._redact(e))

    async def upsert_memory_node(self, node: MemoryNode) -> str:
        isolation_key = node.get_isolation_key()
        await self.ensure_user_node(isolation_key, node.user_id, node.agent_id)
        incoming = self._memory_params(node)
        existing = (await self._existing_memory_map([node.node_id])).get(node.node_id)
        row = self._merge_memory_row(incoming, existing)
        await self._upsert_labeled("Memory", [row])
        await self._merge_rels(
            "HAS_MEMORY", "User", "Memory",
            [{
                "src": hydra_node_id("User", isolation_key),
                "dst": hydra_node_id("Memory", node.node_id),
            }],
        )
        return node.node_id

    async def upsert_memory_nodes_batch(
        self, nodes: Sequence[MemoryNode],
    ) -> List[str]:
        projectable = [node for node in nodes if node.node_id]
        if not projectable:
            return []
        users = {}
        for node in projectable:
            ik = node.get_isolation_key()
            users[ik] = (node.user_id, node.agent_id)
        for ik, (uid, aid) in users.items():
            await self.ensure_user_node(ik, uid, aid)
        existing = await self._existing_memory_map(
            [node.node_id for node in projectable]
        )
        rows = []
        rels = []
        ids = []
        for node in projectable:
            incoming = self._memory_params(node)
            row = self._merge_memory_row(incoming, existing.get(node.node_id))
            rows.append(row)
            ids.append(node.node_id)
            rels.append({
                "src": hydra_node_id("User", node.get_isolation_key()),
                "dst": hydra_node_id("Memory", node.node_id),
            })
        await self._upsert_labeled("Memory", rows)
        await self._merge_rels("HAS_MEMORY", "User", "Memory", rels)
        return ids

    async def get_node(self, node_id: str) -> Optional[MemoryNode]:
        row = await self._run_single(
            "MATCH (m:Memory) WHERE m.node_id = $nid RETURN m",
            {"nid": node_id},
        )
        if not row:
            return None
        return self._record_to_memory_node(row["m"])

    async def get_nodes_by_ids(self, node_ids: List[str]) -> List[MemoryNode]:
        if not node_ids:
            return []
        rows = await self._run(
            "MATCH (m:Memory) WHERE m.node_id IN $nids RETURN m",
            {"nids": node_ids},
        )
        return [self._record_to_memory_node(r["m"]) for r in rows]

    async def get_all_nodes(
        self,
        isolation_key: str,
        layer: Optional[MemoryLayer] = None,
        status: Optional[MemoryStatus] = None,
        limit: int = 100,
    ) -> List[MemoryNode]:
        conditions = ["m.isolation_key = $ik"]
        params: Dict[str, Any] = {"ik": isolation_key, "lim": int(limit)}
        if layer:
            conditions.append("m.layer = $layer")
            params["layer"] = layer.value
        if status:
            conditions.append("m.status = $status")
            params["status"] = status.value
        rows = await self._run(
            "MATCH (m:Memory) WHERE %s RETURN m LIMIT $lim" % " AND ".join(conditions),
            params,
        )
        return [self._record_to_memory_node(r["m"]) for r in rows]

    async def get_nodes_by_user(
        self,
        user_id: str,
        layer: Optional[MemoryLayer] = None,
        status: Optional[MemoryStatus] = None,
        limit: int = 100,
    ) -> List[MemoryNode]:
        if not user_id:
            return []
        conditions = ["m.user_id = $uid"]
        params: Dict[str, Any] = {"uid": user_id, "lim": int(limit)}
        if layer:
            conditions.append("m.layer = $layer")
            params["layer"] = layer.value
        if status:
            conditions.append("m.status = $status")
            params["status"] = status.value
        rows = await self._run(
            "MATCH (m:Memory) WHERE %s RETURN m LIMIT $lim" % " AND ".join(conditions),
            params,
        )
        return [self._record_to_memory_node(r["m"]) for r in rows]

    async def get_profile(self, isolation_key: str) -> Optional[MemoryNode]:
        row = await self._run_single(
            "MATCH (m:Memory) WHERE m.isolation_key = $ik AND m.layer = $layer "
            "AND m.status = 'active' RETURN m LIMIT 1",
            {"ik": isolation_key, "layer": MemoryLayer.L4_IDENTITY.value},
        )
        if not row:
            return None
        return self._record_to_memory_node(row["m"])

    async def update_node(self, node_id: str, updates: Dict[str, Any]) -> bool:
        if not updates:
            return True
        set_clauses = []
        params: Dict[str, Any] = {"nid": node_id}
        for key, value in updates.items():
            safe_key = key.replace("-", "_")
            if safe_key == "id":
                continue
            set_clauses.append("m.%s = $%s" % (safe_key, safe_key))
            params[safe_key] = value
        if not set_clauses:
            return True
        try:
            await self._run_write(
                "MATCH (m:Memory) WHERE m.node_id = $nid SET %s"
                % ", ".join(set_clauses),
                params,
            )
            return True
        except Exception as e:
            logger.warning(
                "update_node failed for %s: %s", node_id, self._redact(e)
            )
            return False

    async def delete_node(self, node_id: str) -> bool:
        try:
            await self._run_write(
                "MATCH (m:Memory) WHERE m.node_id = $nid DETACH DELETE m",
                {"nid": node_id},
            )
            return True
        except Exception as e:
            logger.warning(
                "delete_node failed for %s: %s", node_id, self._redact(e)
            )
            return False

    async def delete_all_nodes(self, isolation_key: str) -> int:
        try:
            count_row = await self._run_single(
                "MATCH (m:Memory) WHERE m.isolation_key = $ik RETURN count(m) AS cnt",
                {"ik": isolation_key},
            )
            count = count_row["cnt"] if count_row else 0
            await self._run_write(
                "MATCH (m:Memory) WHERE m.isolation_key = $ik DETACH DELETE m",
                {"ik": isolation_key},
            )
            return int(count or 0)
        except Exception as e:
            logger.warning(
                "delete_all_nodes failed for %s: %s",
                isolation_key, self._redact(e),
            )
            return 0

    async def _delete_ids(self, ids: Sequence[int]) -> None:
        rows = [{"id": int(i)} for i in ids]
        for chunk in _chunks(rows):
            await self._run_write(
                "UNWIND $rows AS row MATCH (n {id: row.id}) DETACH DELETE n",
                {"rows": chunk},
            )

    async def clear_projection(
        self,
        user_id: str,
        agent_id: Optional[str] = None,
        *,
        layer: str = "l2_fact",
    ) -> Dict[str, int]:
        out = {"memories": 0, "topics": 0, "entities": 0}
        try:
            cond = "m.layer = $layer AND m.user_id = $uid"
            params: Dict[str, Any] = {"layer": layer, "uid": user_id}
            if agent_id:
                cond += " AND m.agent_id = $aid"
                params["aid"] = agent_id
            row = await self._run_single(
                "MATCH (m:Memory) WHERE %s RETURN count(m) AS cnt" % cond, params
            )
            out["memories"] = int((row or {}).get("cnt") or 0)
            await self._run_write(
                "MATCH (m:Memory) WHERE %s DETACH DELETE m" % cond, params
            )

            topic_scope = (
                "%s::%s" % (user_id, agent_id) if agent_id else "%s::" % user_id
            )
            topics = await self._run(
                "MATCH (t:Topic) WHERE t.isolation_key = $scope "
                "OR t.isolation_key STARTS WITH $prefix "
                "RETURN t.id AS id, t.topic_id AS topic_id",
                {"scope": topic_scope, "prefix": topic_scope},
            )
            orphan_topics = []
            for topic in topics:
                members = await self._run(
                    "MATCH (m:Memory)-[:TAGGED_WITH]->(t:Topic {id: $id}) "
                    "RETURN m.node_id AS node_id LIMIT 1",
                    {"id": int(topic["id"])},
                )
                if not members:
                    orphan_topics.append(int(topic["id"]))
            if orphan_topics:
                await self._delete_ids(orphan_topics)
            out["topics"] = len(orphan_topics)

            if agent_id:
                out["topics"] += await self.prune_hierarchy_topics(topic_scope)
            else:
                scope_rows = await self._run(
                    "MATCH (t:HierarchyTopic) WHERE t.isolation_key STARTS WITH $prefix "
                    "RETURN t.isolation_key AS isolation_key",
                    {"prefix": topic_scope},
                )
                seen = set()
                for scope_row in scope_rows:
                    scope = str(scope_row.get("isolation_key") or "")
                    if scope and scope not in seen:
                        seen.add(scope)
                        out["topics"] += await self.prune_hierarchy_topics(scope)

            entities = await self._run(
                "MATCH (e:Entity) WHERE e.isolation_key = $scope "
                "OR e.isolation_key STARTS WITH $prefix "
                "RETURN e.id AS id",
                {"scope": topic_scope, "prefix": topic_scope},
            )
            orphan_entities = []
            for entity in entities:
                members = await self._run(
                    "MATCH (m:Memory)-[:MENTIONS]->(e:Entity {id: $id}) "
                    "RETURN m.node_id AS node_id LIMIT 1",
                    {"id": int(entity["id"])},
                )
                if not members:
                    orphan_entities.append(int(entity["id"]))
            if orphan_entities:
                await self._delete_ids(orphan_entities)
            out["entities"] = len(orphan_entities)
        except Exception as e:
            logger.warning(
                "clear_projection failed for %s: %s", user_id, self._redact(e)
            )
        return out

    async def delete_by_metadata(
        self,
        user_id: str,
        agent_id: Optional[str] = None,
        session_id: Optional[str] = None,
    ) -> int:
        try:
            conditions = ["m.user_id = $uid"]
            params: Dict[str, Any] = {"uid": user_id}
            if agent_id is not None:
                conditions.append("m.agent_id = $aid")
                params["aid"] = agent_id
            if session_id is not None:
                ik = "%s::%s::%s" % (
                    user_id, agent_id or "default_agent", session_id,
                )
                conditions.append("m.isolation_key = $ik")
                params["ik"] = ik
            where = " AND ".join(conditions)
            count_row = await self._run_single(
                "MATCH (m:Memory) WHERE %s RETURN count(m) AS cnt" % where,
                params,
            )
            count = count_row["cnt"] if count_row else 0
            await self._run_write(
                "MATCH (m:Memory) WHERE %s DETACH DELETE m" % where, params
            )

            user_conds = ["u.user_id = $uid"]
            user_params: Dict[str, Any] = {"uid": user_id}
            if session_id is not None:
                ik = "%s::%s::%s" % (
                    user_id, agent_id or "default_agent", session_id,
                )
                user_conds.append("u.isolation_key = $ik")
                user_params["ik"] = ik
            elif agent_id is not None:
                user_conds.append("u.agent_id = $aid")
                user_params["aid"] = agent_id
            await self._run_write(
                "MATCH (u:User) WHERE %s DETACH DELETE u" % " AND ".join(user_conds),
                user_params,
            )

            topic_params: Dict[str, Any] = {"pfx": "%s::" % user_id}
            if agent_id is not None and session_id is None:
                topic_params["pfx"] = "%s::%s::" % (user_id, agent_id)
            elif session_id is not None:
                topic_params["pfx"] = "%s::%s::%s" % (
                    user_id, agent_id or "default_agent", session_id,
                )
                await self._run_write(
                    "MATCH (t:Topic) WHERE t.isolation_key = $pfx DETACH DELETE t",
                    topic_params,
                )
            else:
                await self._run_write(
                    "MATCH (t:Topic) WHERE t.isolation_key STARTS WITH $pfx "
                    "DETACH DELETE t",
                    topic_params,
                )

            hierarchy_scope = "%s::%s" % (user_id, agent_id or "default_agent")
            if session_id is not None:
                await self.prune_hierarchy_topics(hierarchy_scope)
            else:
                hierarchy_params: Dict[str, Any] = {"pfx": "%s::" % user_id}
                hierarchy_where = "t.isolation_key STARTS WITH $pfx"
                if agent_id is not None:
                    hierarchy_params["scope"] = hierarchy_scope
                    hierarchy_where = "t.isolation_key = $scope"
                await self._run_write(
                    "MATCH (t:HierarchyTopic) WHERE %s DETACH DELETE t"
                    % hierarchy_where,
                    hierarchy_params,
                )

            vdbrefs = await self._run(
                "MATCH (v:VdbRef) RETURN v.id AS id"
            )
            orphan_vdb = []
            for vref in vdbrefs:
                refs = await self._run(
                    "MATCH (m:Memory)-[:DERIVED_FROM]->(v:VdbRef {id: $id}) "
                    "RETURN m.node_id AS node_id LIMIT 1",
                    {"id": int(vref["id"])},
                )
                if not refs:
                    orphan_vdb.append(int(vref["id"]))
            if orphan_vdb:
                await self._delete_ids(orphan_vdb)

            logger.info(
                "[graph-store] delete_by_metadata user=%s agent=%s "
                "session=%s memory_nodes=%s",
                user_id, agent_id, session_id, count,
            )
            return int(count or 0)
        except Exception as e:
            logger.warning(
                "delete_by_metadata failed (user_id=%s): %s",
                user_id, self._redact(e),
            )
            return 0

    async def add_edge(
        self,
        source_id: str,
        target_id: str,
        edge_type: str,
        properties: Optional[Dict[str, Any]] = None,
    ) -> bool:
        props = properties or {}
        if str(edge_type).upper() != "RELATED_TO":
            logger.debug("Unsupported edge type: %s", edge_type)
            return False
        rtype = props.get("relation_type", "related")
        weight = float(props.get("weight", 1.0) or 1.0)
        src = hydra_node_id("Memory", source_id)
        dst = hydra_node_id("Memory", target_id)
        try:
            existing = await self._run(
                "MATCH (a:Memory {id: $src})-[r:RELATED_TO]->(b:Memory {id: $dst}) "
                "WHERE r.relation_type = $rtype "
                "RETURN r.weight AS weight, r.created_at AS created_at",
                {"src": src, "dst": dst, "rtype": rtype},
            )
            created_at = datetime.now().isoformat()
            if existing:
                old_w = existing[0].get("weight")
                if old_w is not None and float(old_w) > weight:
                    weight = float(old_w)
                created_at = existing[0].get("created_at") or created_at
            rows = [
                {
                    "src": src, "dst": dst, "relation_type": rtype,
                    "weight": weight, "created_at": created_at,
                },
                {
                    "src": dst, "dst": src, "relation_type": rtype,
                    "weight": weight, "created_at": created_at,
                },
            ]
            await self._merge_rels(
                "RELATED_TO", "Memory", "Memory", rows, extra_key="relation_type",
            )
            return True
        except Exception as e:
            logger.warning(
                "add_edge failed (%s)-[%s]->(%s): %s",
                source_id, edge_type, target_id, self._redact(e),
            )
            return False

    async def add_edges_batch(
        self,
        edges: Sequence[Tuple[str, str, str, Optional[Dict[str, Any]]]],
    ) -> List[bool]:
        valid: List[bool] = []
        rows: List[Dict[str, Any]] = []
        now = datetime.now().isoformat()
        for source_id, target_id, edge_type, properties in edges:
            if str(edge_type).upper() != "RELATED_TO":
                valid.append(False)
                continue
            props = properties or {}
            valid.append(True)
            rtype = props.get("relation_type", "related")
            weight = float(props.get("weight", 1.0) or 1.0)
            src = hydra_node_id("Memory", source_id)
            dst = hydra_node_id("Memory", target_id)
            rows.append({
                "src": src, "dst": dst, "relation_type": rtype,
                "weight": weight, "created_at": now,
            })
            rows.append({
                "src": dst, "dst": src, "relation_type": rtype,
                "weight": weight, "created_at": now,
            })
        if rows:
            await self._merge_rels(
                "RELATED_TO", "Memory", "Memory", rows, extra_key="relation_type",
            )
        return valid

    async def add_topic_tag(
        self,
        memory_node_id: str,
        topic_name: str,
        isolation_key: str,
        embed_service=None,
        similarity_threshold: float = 0.85,
    ) -> str:
        import uuid as _uuid

        now = datetime.now().isoformat()
        if embed_service is not None:
            try:
                tag_embedding = await embed_text_for_graph(embed_service, topic_name)
                existing = await self.get_all_topics(isolation_key)
                best_match = None
                best_sim = 0.0
                if existing and tag_embedding:
                    for topic in existing:
                        t_emb = _as_float_list(topic.get("embedding"))
                        if not t_emb:
                            continue
                        sim = _cosine(tag_embedding, t_emb)
                        if sim > best_sim:
                            best_sim = sim
                            best_match = topic
                if best_match and best_sim >= similarity_threshold:
                    topic_id = best_match["topic_id"]
                else:
                    topic_id = "topic_%s" % _uuid.uuid5(
                        _uuid.NAMESPACE_URL, "%s:%s" % (isolation_key, topic_name)
                    ).hex[:12]
                    await self._upsert_topic(
                        topic_id, isolation_key, topic_name, now, tag_embedding,
                    )
                await self._merge_rels(
                    "TAGGED_WITH", "Memory", "Topic",
                    [{
                        "src": hydra_node_id("Memory", memory_node_id),
                        "dst": hydra_node_id("Topic", topic_id),
                    }],
                )
                return topic_id
            except Exception as e:
                logger.warning(
                    "[tag-normalize] failed, fallback to exact match: %s",
                    self._redact(e),
                )

        topic_id = "topic_%s" % _uuid.uuid5(
            _uuid.NAMESPACE_URL, "%s:%s" % (isolation_key, topic_name)
        ).hex[:12]
        try:
            await self._upsert_topic(topic_id, isolation_key, topic_name, now, None)
            await self._merge_rels(
                "TAGGED_WITH", "Memory", "Topic",
                [{
                    "src": hydra_node_id("Memory", memory_node_id),
                    "dst": hydra_node_id("Topic", topic_id),
                }],
            )
        except Exception as e:
            logger.warning(
                "add_topic_tag failed for %s/%s: %s",
                memory_node_id, topic_name, self._redact(e),
            )
        return topic_id

    async def _upsert_topic(
        self,
        topic_id: str,
        isolation_key: str,
        name: str,
        now: str,
        embedding: Optional[List[float]],
    ) -> None:
        hid = hydra_node_id("Topic", topic_id)
        existing = await self._run_single(
            "MATCH (t:Topic {id: $id}) RETURN t.created_at AS created_at, "
            "t.embedding AS embedding, t.topic_id AS topic_id",
            {"id": hid},
        )
        created_at = now
        stored_emb = json.dumps(list(embedding) if embedding else [])
        if existing:
            if existing.get("topic_id") not in (None, "", topic_id):
                raise HydraDBIdCollisionError(
                    "HydraDB id %s already stores a different Topic key" % hid
                )
            created_at = existing.get("created_at") or now
            if stored_emb == "[]" and existing.get("embedding"):
                prev = existing.get("embedding")
                stored_emb = prev if isinstance(prev, str) else json.dumps(prev)
        await self._upsert_labeled("Topic", [{
            "topic_id": topic_id,
            "isolation_key": isolation_key,
            "name": name,
            "created_at": created_at,
            "embedding": stored_emb,
        }])

    @staticmethod
    def _match_existing_topic(
        topics: List[Dict[str, Any]],
        embedding: List[float],
        threshold: float,
    ) -> Optional[str]:
        best_id, best_sim = None, threshold
        for topic in topics:
            existing = _as_float_list(topic.get("embedding"))
            if not existing:
                continue
            similarity = _cosine(embedding, existing)
            if similarity >= best_sim:
                best_id, best_sim = topic.get("topic_id"), similarity
        return best_id

    async def add_topic_tags_batch(
        self,
        assignments: List[Tuple[str, str, str]],
        *,
        embed_service=None,
        similarity_threshold: float = 0.85,
    ) -> List[Tuple[str, str]]:
        if not assignments:
            return []
        import uuid as _uuid

        normalized = []
        seen = set()
        for memory_node_id, topic_name, isolation_key in assignments:
            item = (
                str(memory_node_id), str(topic_name).strip(), str(isolation_key),
            )
            if not all(item) or item in seen:
                continue
            seen.add(item)
            normalized.append(item)
        if not normalized:
            return []

        scopes = sorted({item[2] for item in normalized})
        topics_by_scope = {
            scope: list(await self.get_all_topics(scope) or [])
            for scope in scopes
        }
        existing_ids = {
            str(topic.get("topic_id"))
            for topics in topics_by_scope.values()
            for topic in topics
            if topic.get("topic_id")
        }
        missing_tags = list(dict.fromkeys(
            topic_name
            for _memory_id, topic_name, isolation_key in normalized
            if "topic_%s" % _uuid.uuid5(
                _uuid.NAMESPACE_URL, "%s:%s" % (isolation_key, topic_name)
            ).hex[:12] not in existing_ids
        ))
        embeddings: Dict[str, Optional[List[float]]] = {
            tag: None for tag in missing_tags
        }
        if embed_service is not None and missing_tags:
            try:
                batch_fn = getattr(embed_service, "embed_batch", None)
                vectors = (
                    await batch_fn(missing_tags)
                    if callable(batch_fn)
                    else [
                        await embed_text_for_graph(embed_service, tag)
                        for tag in missing_tags
                    ]
                )
                for tag, vector in zip(missing_tags, vectors or []):
                    if vector:
                        embeddings[tag] = list(vector)
            except Exception as exc:
                logger.debug(
                    "HydraDB batch topic embedding skipped: %s", self._redact(exc)
                )

        now = datetime.now().isoformat()
        resolved: List[Tuple[str, str]] = []
        topic_rows = []
        rels = []
        seen_topics = set()
        for memory_node_id, topic_name, isolation_key in normalized:
            topic_id = "topic_%s" % _uuid.uuid5(
                _uuid.NAMESPACE_URL, "%s:%s" % (isolation_key, topic_name)
            ).hex[:12]
            embedding = embeddings.get(topic_name)
            if topic_id not in existing_ids and embedding:
                matched = self._match_existing_topic(
                    topics_by_scope.get(isolation_key, []),
                    embedding,
                    similarity_threshold,
                )
                if matched:
                    topic_id = matched
            if topic_id not in existing_ids and topic_id not in seen_topics:
                seen_topics.add(topic_id)
                existing_ids.add(topic_id)
                topics_by_scope.setdefault(isolation_key, []).append({
                    "topic_id": topic_id,
                    "name": topic_name,
                    "embedding": embedding,
                })
                topic_rows.append({
                    "topic_id": topic_id,
                    "isolation_key": isolation_key,
                    "name": topic_name,
                    "created_at": now,
                    "embedding": json.dumps(list(embedding) if embedding else []),
                })
            rels.append({
                "src": hydra_node_id("Memory", memory_node_id),
                "dst": hydra_node_id("Topic", topic_id),
            })
            resolved.append((memory_node_id, topic_id))
        if topic_rows:
            await self._upsert_labeled("Topic", topic_rows)
        if rels:
            await self._merge_rels("TAGGED_WITH", "Memory", "Topic", rels)
        return resolved

    async def clear_hierarchy_memberships(self, memory_node_id: str) -> int:
        if not memory_node_id:
            return 0
        hid = hydra_node_id("Memory", memory_node_id)
        row = await self._run_single(
            "MATCH (m:Memory {id: $id})-[r:MEMBER_OF]->(:HierarchyTopic) "
            "RETURN count(r) AS cnt",
            {"id": hid},
        )
        count = int((row or {}).get("cnt") or 0)
        if count:
            await self._run_write(
                "MATCH (m:Memory {id: $id})-[r:MEMBER_OF]->(:HierarchyTopic) DELETE r",
                {"id": hid},
            )
        return count

    async def prune_hierarchy_topics(self, isolation_key: str) -> int:
        if not isolation_key:
            return 0
        total = 0
        while True:
            topics = await self._run(
                "MATCH (t:HierarchyTopic) WHERE t.isolation_key = $ik "
                "RETURN t.id AS id",
                {"ik": isolation_key},
            )
            orphans = []
            for topic in topics:
                hid = int(topic["id"])
                members = await self._run(
                    "MATCH (m:Memory)-[:MEMBER_OF]->(t:HierarchyTopic {id: $id}) "
                    "RETURN m.node_id AS node_id LIMIT 1",
                    {"id": hid},
                )
                children = await self._run(
                    "MATCH (c:HierarchyTopic)-[:SUBTOPIC_OF]->(t:HierarchyTopic {id: $id}) "
                    "RETURN c.hierarchy_topic_id AS topic_id LIMIT 1",
                    {"id": hid},
                )
                if not members and not children:
                    orphans.append(hid)
            if not orphans:
                break
            await self._delete_ids(orphans)
            total += len(orphans)
        return total

    async def add_topic_path(
        self, memory_node_id: str, topic_path: List[str], isolation_key: str,
        subject: str, *, node_types: Optional[List[str]] = None,
        role: str = "subject", embed_service=None,
    ) -> List[str]:
        if not memory_node_id or not subject:
            return []
        from ..structure import (
            hierarchy_path_payload,
            hierarchy_topic_id,
            normalize_hierarchy_node_types,
            normalize_topic_paths,
        )

        paths = normalize_topic_paths(topic_path)
        if not paths:
            return []
        path = paths[0]
        typed_identity = node_types is not None
        types = normalize_hierarchy_node_types(node_types, len(path))
        ids: List[str] = []
        parent_id = ""
        now = datetime.now().isoformat()
        try:
            for depth, name in enumerate(path, start=1):
                prefix = path[:depth]
                prefix_types = types[:depth]
                topic_id = hierarchy_topic_id(
                    isolation_key, subject, prefix,
                    prefix_types if typed_identity else None,
                )
                if not topic_id:
                    return []
                ids.append(topic_id)
                hid = hydra_node_id("HierarchyTopic", topic_id)
                exists = await self._run_single(
                    "MATCH (t:HierarchyTopic {id: $id}) "
                    "RETURN t.hierarchy_topic_id AS topic_id",
                    {"id": hid},
                )
                if not exists:
                    label = (
                        "%s: " % subject
                        + " > ".join(
                            "%s:%s" % (kind, segment)
                            for segment, kind in zip(prefix, prefix_types)
                        )
                    )
                    embedding = await embed_text_for_graph(embed_service, label)
                    await self._upsert_labeled("HierarchyTopic", [{
                        "hierarchy_topic_id": topic_id,
                        "isolation_key": isolation_key,
                        "subject": subject,
                        "name": name,
                        "path_json": hierarchy_path_payload(prefix, prefix_types),
                        "depth": int(depth),
                        "embedding": json.dumps(list(embedding) if embedding else []),
                        "created_at": now,
                    }])
                if parent_id:
                    await self._merge_rels(
                        "SUBTOPIC_OF", "HierarchyTopic", "HierarchyTopic",
                        [{
                            "src": hid,
                            "dst": hydra_node_id("HierarchyTopic", parent_id),
                        }],
                    )
                parent_id = topic_id
            await self._merge_rels(
                "MEMBER_OF", "Memory", "HierarchyTopic",
                [{
                    "src": hydra_node_id("Memory", memory_node_id),
                    "dst": hydra_node_id("HierarchyTopic", ids[-1]),
                }],
            )
            return ids
        except Exception as e:
            logger.warning(
                "add_topic_path failed for %s/%s: %s",
                memory_node_id, path, self._redact(e),
            )
            return []

    async def get_hierarchy_topics(
        self, isolation_key: str, *, subject: str = "",
    ) -> List[Dict[str, Any]]:
        rows = await self._run(
            "MATCH (t:HierarchyTopic) WHERE t.isolation_key = $ik "
            "RETURN t.hierarchy_topic_id AS topic_id, t.name AS name, "
            "t.subject AS subject, t.path_json AS path_json, "
            "t.depth AS depth, t.embedding AS embedding, t.id AS id",
            {"ik": isolation_key},
        )
        if subject:
            needle = subject.casefold()
            rows = [
                row for row in rows
                if str(row.get("subject") or "").casefold() == needle
            ]
        edge_rows = await self._run(
            "MATCH (c:HierarchyTopic)-[:SUBTOPIC_OF]->(p:HierarchyTopic) "
            "WHERE c.isolation_key = $ik AND p.isolation_key = $ik "
            "RETURN c.hierarchy_topic_id AS child_id, "
            "p.hierarchy_topic_id AS parent_id",
            {"ik": isolation_key},
        )
        parent_by_child = {row["child_id"]: row["parent_id"] for row in edge_rows}
        child_counts: Dict[str, int] = {}
        for edge in edge_rows:
            parent = edge["parent_id"]
            child_counts[parent] = child_counts.get(parent, 0) + 1
        out = []
        for row in rows:
            members = await self._run(
                "MATCH (m:Memory)-[:MEMBER_OF]->(t:HierarchyTopic {id: $id}) "
                "WHERE m.status = 'active' RETURN m.node_id AS node_id",
                {"id": int(row["id"])},
            )
            parsed_path = parse_hierarchy_path_payload(row.get("path_json") or "[]")
            out.append({
                "topic_id": row["topic_id"],
                "name": row["name"],
                "subject": row["subject"],
                "path": parsed_path["path"],
                "node_types": parsed_path["node_types"],
                "node_type": (
                    parsed_path["node_types"][-1]
                    if parsed_path["node_types"] else "facet"
                ),
                "depth": row.get("depth"),
                "embedding": _as_float_list(row.get("embedding")),
                "direct_member_count": len({m["node_id"] for m in members}),
                "parent_id": parent_by_child.get(row["topic_id"], ""),
                "child_count": child_counts.get(row["topic_id"], 0),
            })
        return out

    async def get_hierarchy_topic_memories(
        self, hierarchy_topic_id: str, *, limit: int = 200,
    ) -> List[Dict[str, Any]]:
        hid = hydra_node_id("HierarchyTopic", hierarchy_topic_id)
        return await self._run(
            "MATCH (m:Memory)-[:MEMBER_OF]->(t:HierarchyTopic {id: $tid}) "
            "WHERE m.status = 'active' "
            "RETURN m.node_id AS node_id, m.content AS content LIMIT $limit",
            {"tid": hid, "limit": int(limit)},
        )

    async def get_hierarchy_memberships(
        self, isolation_key: str,
    ) -> List[Dict[str, str]]:
        return await self._run(
            "MATCH (m:Memory)-[:MEMBER_OF]->(t:HierarchyTopic) "
            "WHERE t.isolation_key = $ik AND m.status = 'active' "
            "RETURN m.node_id AS node_id, t.hierarchy_topic_id AS topic_id",
            {"ik": isolation_key},
        )

    async def add_entity_mention(
        self,
        memory_node_id: str,
        name: str,
        label: str,
        isolation_key: str,
    ) -> str:
        if not memory_node_id or not name:
            return ""
        name_disp = str(name).strip()
        name_norm = normalize_entity_name(name_disp)
        lab = (label or "").strip().upper()
        if not name_norm or not lab:
            return ""
        entity_id = make_entity_id(isolation_key, lab, name_disp)
        now = datetime.now().isoformat()
        try:
            hid = hydra_node_id("Entity", entity_id)
            existing = await self._run_single(
                "MATCH (e:Entity {id: $id}) RETURN e.created_at AS created_at, "
                "e.entity_id AS entity_id",
                {"id": hid},
            )
            created_at = now
            if existing:
                created_at = existing.get("created_at") or now
            await self._upsert_labeled("Entity", [{
                "entity_id": entity_id,
                "isolation_key": isolation_key,
                "name": name_disp,
                "name_norm": name_norm,
                "label": lab,
                "created_at": created_at,
            }])
            await self._merge_rels(
                "MENTIONS", "Memory", "Entity",
                [{
                    "src": hydra_node_id("Memory", memory_node_id),
                    "dst": hid,
                }],
            )
            return entity_id
        except Exception as e:
            logger.warning(
                "add_entity_mention failed for %s/%s: %s",
                memory_node_id, name_disp, self._redact(e),
            )
            return ""

    async def replace_entity_mentions_batch(
        self,
        assignments: Sequence[Tuple[str, Sequence[Tuple[str, str]], str]],
    ) -> List[Tuple[str, str]]:
        now = datetime.now().isoformat()
        resolved: List[Tuple[str, str]] = []
        entity_rows = []
        rels = []
        seen_entities = set()
        for memory_node_id, entities, isolation_key in assignments:
            if not memory_node_id:
                continue
            await self.clear_entity_mentions(memory_node_id)
            for name, label in entities:
                name_disp = str(name).strip()
                name_norm = normalize_entity_name(name_disp)
                lab = (label or "").strip().upper()
                if not name_norm or not lab:
                    continue
                entity_id = make_entity_id(isolation_key, lab, name_disp)
                if entity_id not in seen_entities:
                    seen_entities.add(entity_id)
                    entity_rows.append({
                        "entity_id": entity_id,
                        "isolation_key": isolation_key,
                        "name": name_disp,
                        "name_norm": name_norm,
                        "label": lab,
                        "created_at": now,
                    })
                rels.append({
                    "src": hydra_node_id("Memory", memory_node_id),
                    "dst": hydra_node_id("Entity", entity_id),
                })
                resolved.append((memory_node_id, entity_id))
        if entity_rows:
            await self._upsert_labeled("Entity", entity_rows)
        if rels:
            await self._merge_rels("MENTIONS", "Memory", "Entity", rels)
        return resolved

    async def clear_entity_mentions(self, memory_node_id: str) -> int:
        if not memory_node_id:
            return 0
        try:
            hid = hydra_node_id("Memory", memory_node_id)
            row = await self._run_single(
                "MATCH (m:Memory {id: $id})-[r:MENTIONS]->(:Entity) "
                "RETURN count(r) AS cnt",
                {"id": hid},
            )
            count = int((row or {}).get("cnt") or 0)
            if count:
                await self._run_write(
                    "MATCH (m:Memory {id: $id})-[r:MENTIONS]->(:Entity) DELETE r",
                    {"id": hid},
                )
            return count
        except Exception as e:
            logger.warning(
                "clear_entity_mentions failed: %s", self._redact(e)
            )
            return 0

    async def find_memories_by_entities(
        self,
        isolation_key: str,
        entities: Sequence[Tuple[str, str]],
        limit: int = 100,
    ) -> List[Dict[str, Any]]:
        if not isolation_key or not entities:
            return []
        norms = sorted({
            normalize_entity_name(n) for n, _ in entities if n and str(n).strip()
        })
        if not norms:
            return []
        try:
            rows = await self._run(
                "MATCH (m:Memory)-[:MENTIONS]->(e:Entity) "
                "WHERE e.isolation_key = $ik AND e.name_norm IN $norms "
                "AND m.status = 'active' "
                "RETURN DISTINCT m.node_id AS node_id, e.name AS entity_name, "
                "e.label AS entity_label LIMIT $lim",
                {"ik": isolation_key, "norms": norms, "lim": int(limit)},
            )
            return [
                {
                    "node_id": r["node_id"],
                    "entity_name": r.get("entity_name"),
                    "entity_label": r.get("entity_label"),
                    "match_score": 1.0,
                }
                for r in rows
                if r.get("node_id")
            ]
        except Exception as e:
            logger.warning(
                "find_memories_by_entities failed: %s", self._redact(e)
            )
            return []

    async def get_all_topics(self, isolation_key: str) -> List[Dict[str, Any]]:
        try:
            rows = await self._run(
                "MATCH (t:Topic) WHERE t.isolation_key = $ik "
                "RETURN t.topic_id AS topic_id, t.name AS name, "
                "t.embedding AS embedding, t.id AS id",
                {"ik": isolation_key},
            )
            out = []
            for row in rows:
                members = await self._run(
                    "MATCH (m:Memory)-[:TAGGED_WITH]->(t:Topic {id: $id}) "
                    "WHERE m.status = 'active' RETURN m.node_id AS node_id",
                    {"id": int(row["id"])},
                )
                out.append({
                    "topic_id": row["topic_id"],
                    "name": row["name"],
                    "embedding": _as_float_list(row.get("embedding")),
                    "degree": len({m["node_id"] for m in members if m.get("node_id")}),
                })
            return out
        except Exception as e:
            logger.warning("get_all_topics failed: %s", self._redact(e))
            return []

    async def tag_bridge_search(
        self,
        topic_ids: List[str],
        limit: int = 20,
    ) -> List[Dict[str, Any]]:
        if not topic_ids:
            return []
        try:
            rows = await self._run(
                "MATCH (m:Memory)-[:TAGGED_WITH]->(t:Topic) "
                "WHERE t.topic_id IN $tids AND m.status = 'active' "
                "RETURN DISTINCT m.node_id AS node_id, m.content AS content, "
                "m.layer AS layer, m.confidence AS confidence, "
                "t.name AS topic_name, m.custom_json AS custom_json "
                "LIMIT $lim",
                {"tids": topic_ids, "lim": int(limit)},
            )
            return [dict(r) for r in rows]
        except Exception as e:
            logger.warning("tag_bridge_search failed: %s", self._redact(e))
            return []

    async def ensure_vdbref(self, node_id: str, layer: str) -> None:
        try:
            hid = hydra_node_id("VdbRef", node_id)
            existing = await self._run_single(
                "MATCH (v:VdbRef {id: $id}) RETURN v.layer AS layer, v.node_id AS node_id",
                {"id": hid},
            )
            stored_layer = layer
            if existing:
                stored_layer = existing.get("layer") or layer
            await self._upsert_labeled("VdbRef", [{
                "node_id": node_id,
                "layer": stored_layer or "",
            }])
        except Exception as e:
            logger.warning("ensure_vdbref failed: %s", self._redact(e))

    async def add_derived_from(
        self, memory_node_id: str, vdbref_node_id: str,
    ) -> bool:
        try:
            now = datetime.now().isoformat()
            src = hydra_node_id("Memory", memory_node_id)
            dst = hydra_node_id("VdbRef", vdbref_node_id)
            existing = await self._run(
                "MATCH (m:Memory {id: $src})-[r:DERIVED_FROM]->(v:VdbRef {id: $dst}) "
                "RETURN r.created_at AS created_at",
                {"src": src, "dst": dst},
            )
            created_at = existing[0].get("created_at") if existing else now
            await self._merge_rels(
                "DERIVED_FROM", "Memory", "VdbRef",
                [{"src": src, "dst": dst, "created_at": created_at or now}],
            )
            return True
        except Exception as e:
            logger.warning(
                "add_derived_from failed (%s)->(%s): %s",
                memory_node_id, vdbref_node_id, self._redact(e),
            )
            return False

    async def find_referencing_memories(
        self,
        vdb_node_ids: List[str],
        limit: int = 50,
        include_sources: Optional[List[str]] = None,
        exclude_sources: Optional[List[str]] = None,
    ) -> List[Dict[str, Any]]:
        if not vdb_node_ids:
            return []
        results = []
        source_filter = ""
        params_base: Dict[str, Any] = {"limit": int(limit)}
        if include_sources:
            source_filter += " AND m.source IN $include_sources"
            params_base["include_sources"] = list(include_sources)
        if exclude_sources:
            source_filter += " AND NOT m.source IN $exclude_sources"
            params_base["exclude_sources"] = list(exclude_sources)
        for vdb_id in vdb_node_ids:
            try:
                hid = hydra_node_id("VdbRef", vdb_id)
                params = dict(params_base)
                params["vid"] = hid
                rows = await self._run(
                    "MATCH (m:Memory)-[:DERIVED_FROM]->(v:VdbRef {id: $vid}) "
                    "WHERE m.status = 'active' %s "
                    "AND NOT m.node_id STARTS WITH 'catalog_' "
                    "RETURN m.node_id AS node_id, m.content AS content, "
                    "m.layer AS layer, m.confidence AS confidence, "
                    "m.custom_json AS custom_json, m.source AS memory_source "
                    "LIMIT $limit" % source_filter,
                    params,
                )
                for row in rows:
                    results.append({
                        "node_id": row["node_id"],
                        "content": row["content"],
                        "layer": row["layer"],
                        "confidence": row["confidence"],
                        "custom_json": row.get("custom_json", ""),
                        "evidence_vdb_id": vdb_id,
                        "retrieval_source": "reverse_evidence",
                        "memory_source": row.get("memory_source") or "default",
                    })
            except Exception as e:
                logger.warning(
                    "find_referencing_memories for %s: %s",
                    vdb_id, self._redact(e),
                )
        return results[:limit]

    async def get_evidence_vdbrefs(
        self, memory_node_id: str,
    ) -> List[Dict[str, Any]]:
        try:
            hid = hydra_node_id("Memory", memory_node_id)
            rows = await self._run(
                "MATCH (m:Memory {id: $mid})-[:DERIVED_FROM]->(v:VdbRef) "
                "RETURN v.node_id AS node_id, v.layer AS layer",
                {"mid": hid},
            )
            return [{"node_id": r["node_id"], "layer": r["layer"]} for r in rows]
        except Exception as e:
            logger.warning(
                "get_evidence_vdbrefs for %s: %s",
                memory_node_id, self._redact(e),
            )
            return []

    async def get_topic_memories(
        self, topic_id: str, *, limit: int = 200,
    ) -> List[Dict[str, Any]]:
        if not topic_id:
            return []
        try:
            hid = hydra_node_id("Topic", topic_id)
            rows = await self._run(
                "MATCH (m:Memory)-[:TAGGED_WITH]->(t:Topic {id: $tid}) "
                "WHERE m.status = 'active' "
                "RETURN DISTINCT m.node_id AS node_id, m.content AS content, "
                "m.created_at AS created_at "
                "ORDER BY created_at LIMIT $lim",
                {"tid": hid, "lim": int(limit)},
            )
            return [
                {"node_id": r.get("node_id"), "content": r.get("content")}
                for r in rows if r.get("node_id")
            ]
        except Exception as e:
            logger.warning(
                "get_topic_memories(%s): %s", topic_id, self._redact(e)
            )
            return []

    async def add_temporal_edge(
        self, prev_id: str, next_id: str, topic_id: str = "",
    ) -> bool:
        if not prev_id or not next_id or prev_id == next_id:
            return False
        try:
            src = hydra_node_id("Memory", prev_id)
            dst = hydra_node_id("Memory", next_id)
            existing = await self._run(
                "MATCH (a:Memory {id: $src})-[r:TEMPORAL_NEXT]->(b:Memory {id: $dst}) "
                "RETURN r.created_at AS created_at, r.topic_id AS topic_id",
                {"src": src, "dst": dst},
            )
            created_at = datetime.now().isoformat()
            stored_topic = topic_id or ""
            if existing:
                created_at = existing[0].get("created_at") or created_at
                if existing[0].get("topic_id") not in (None, ""):
                    stored_topic = existing[0].get("topic_id")
            await self._merge_rels(
                "TEMPORAL_NEXT", "Memory", "Memory",
                [{
                    "src": src, "dst": dst,
                    "topic_id": stored_topic, "created_at": created_at,
                }],
            )
            return True
        except Exception as e:
            logger.warning(
                "add_temporal_edge(%s->%s): %s",
                prev_id, next_id, self._redact(e),
            )
            return False

    async def add_temporal_edges_batch(
        self, edges: Sequence[Tuple[str, str, str]],
    ) -> List[bool]:
        rows = []
        flags = []
        now = datetime.now().isoformat()
        for prev_id, next_id, topic_id in edges:
            if not prev_id or not next_id or prev_id == next_id:
                flags.append(False)
                continue
            flags.append(True)
            rows.append({
                "src": hydra_node_id("Memory", prev_id),
                "dst": hydra_node_id("Memory", next_id),
                "topic_id": topic_id or "",
                "created_at": now,
            })
        if rows:
            await self._merge_rels("TEMPORAL_NEXT", "Memory", "Memory", rows)
        return flags

    async def get_related_edges(
        self,
        node_ids: List[str],
        *,
        max_edges: int = 2000,
        relation_types: Optional[List[str]] = None,
        include_temporal: bool = True,
        include_sources: Optional[List[str]] = None,
        exclude_sources: Optional[List[str]] = None,
    ) -> List[Dict[str, Any]]:
        if not node_ids:
            return []
        rtype_filter = ""
        params: Dict[str, Any] = {"ids": list(node_ids), "lim": int(max_edges) * 2}
        if relation_types:
            rtype_filter = "AND r.relation_type IN $rtypes"
            params["rtypes"] = list(relation_types)
        source_filter = ""
        if include_sources:
            source_filter += " AND b.source IN $include_sources"
            params["include_sources"] = list(include_sources)
        if exclude_sources:
            source_filter += " AND NOT b.source IN $exclude_sources"
            params["exclude_sources"] = list(exclude_sources)

        out: List[Dict[str, Any]] = []
        seen_pairs = set()
        try:
            rows = await self._run(
                "MATCH (a:Memory)-[r:RELATED_TO]->(b:Memory) "
                "WHERE a.node_id IN $ids %s %s "
                "RETURN a.node_id AS source_id, b.node_id AS target_id, "
                "r.relation_type AS relation_type, r.weight AS weight, "
                "b.status AS target_status, b.layer AS target_layer "
                "LIMIT $lim" % (rtype_filter, source_filter),
                params,
            )
            for row in rows:
                src, tgt = row.get("source_id"), row.get("target_id")
                if not src or not tgt or src == tgt:
                    continue
                pair = (frozenset((src, tgt)), row.get("relation_type") or "related")
                if pair in seen_pairs:
                    continue
                seen_pairs.add(pair)
                weight = row.get("weight")
                out.append({
                    "source_id": src,
                    "target_id": tgt,
                    "relation_type": row.get("relation_type") or "related",
                    "weight": float(weight) if weight is not None else 1.0,
                    "target_status": row.get("target_status"),
                    "target_layer": row.get("target_layer"),
                    "directed": False,
                })
                if len(out) >= max_edges:
                    break
        except Exception as e:
            logger.warning("get_related_edges: %s", self._redact(e))

        if include_temporal and (
            not relation_types or "temporal_next" in relation_types
        ):
            try:
                t_params = {
                    "ids": list(node_ids),
                    "lim": int(max_edges),
                }
                t_filter_fwd = ""
                t_filter_rev = ""
                if include_sources:
                    t_params["include_sources"] = list(include_sources)
                    t_filter_fwd += " AND b.source IN $include_sources"
                    t_filter_rev += " AND a.source IN $include_sources"
                if exclude_sources:
                    t_params["exclude_sources"] = list(exclude_sources)
                    t_filter_fwd += " AND NOT b.source IN $exclude_sources"
                    t_filter_rev += " AND NOT a.source IN $exclude_sources"
                fwd = await self._run(
                    "MATCH (a:Memory)-[r:TEMPORAL_NEXT]->(b:Memory) "
                    "WHERE a.node_id IN $ids %s "
                    "RETURN a.node_id AS source_id, b.node_id AS target_id, "
                    "b.status AS target_status, b.layer AS target_layer, "
                    "a.status AS source_status, a.layer AS source_layer "
                    "LIMIT $lim" % t_filter_fwd,
                    t_params,
                )
                rev = await self._run(
                    "MATCH (a:Memory)-[r:TEMPORAL_NEXT]->(b:Memory) "
                    "WHERE b.node_id IN $ids %s "
                    "RETURN a.node_id AS source_id, b.node_id AS target_id, "
                    "b.status AS target_status, b.layer AS target_layer, "
                    "a.status AS source_status, a.layer AS source_layer "
                    "LIMIT $lim" % t_filter_rev,
                    t_params,
                )
                for row in list(fwd) + list(rev):
                    src, tgt = row.get("source_id"), row.get("target_id")
                    if not src or not tgt or src == tgt:
                        continue
                    pair = (frozenset((src, tgt)), "temporal_next")
                    if pair in seen_pairs:
                        continue
                    seen_pairs.add(pair)
                    out.append({
                        "source_id": src,
                        "target_id": tgt,
                        "relation_type": "temporal_next",
                        "weight": 1.0,
                        "target_status": row.get("target_status"),
                        "target_layer": row.get("target_layer"),
                        "source_status": row.get("source_status"),
                        "source_layer": row.get("source_layer"),
                        "directed": True,
                    })
                    if len(out) >= max_edges:
                        break
            except Exception as e:
                logger.warning(
                    "get_related_edges(temporal): %s", self._redact(e)
                )
        return out

    async def expand_from_anchors(
        self,
        anchor_ids: List[str],
        hop: int = 1,
        max_nodes: int = 50,
    ) -> List[Dict[str, Any]]:
        if not anchor_ids:
            return []
        expanded = []
        seen = set(anchor_ids)
        for anchor_id in anchor_ids:
            try:
                hid = hydra_node_id("Memory", anchor_id)
                rows = await self._run(
                    "MATCH (a:Memory {id: $aid})-[r]->(b:Memory) "
                    "WHERE b.status = 'active' "
                    "RETURN b.node_id AS node_id, b.content AS content, "
                    "b.layer AS layer, b.confidence AS confidence, "
                    "type(r) AS edge_type LIMIT $lim",
                    {"aid": hid, "lim": int(max_nodes)},
                )
                rows2 = await self._run(
                    "MATCH (b:Memory)-[r]->(a:Memory {id: $aid}) "
                    "WHERE b.status = 'active' "
                    "RETURN b.node_id AS node_id, b.content AS content, "
                    "b.layer AS layer, b.confidence AS confidence, "
                    "type(r) AS edge_type LIMIT $lim",
                    {"aid": hid, "lim": int(max_nodes)},
                )
                for row in list(rows) + list(rows2):
                    nid = row["node_id"]
                    if nid not in seen:
                        seen.add(nid)
                        expanded.append({
                            "node_id": nid,
                            "content": row["content"],
                            "layer": row["layer"],
                            "confidence": row["confidence"],
                            "edge_type": row["edge_type"],
                            "from_anchor": anchor_id,
                            "source": "graph_expand",
                        })
            except Exception as e:
                logger.warning(
                    "expand_from_anchors for %s: %s",
                    anchor_id, self._redact(e),
                )
            if len(expanded) >= max_nodes:
                break
        return expanded[:max_nodes]

    async def expand_with_tags(
        self,
        anchor_ids: List[str],
        hop: int = 2,
        max_nodes: int = 500,
        isolation_key: str = "",
    ) -> List[Dict[str, Any]]:
        if not anchor_ids:
            return []
        seen = set(anchor_ids)
        all_expanded = []
        frontier = list(anchor_ids)
        for current_hop in range(1, hop + 1):
            if not frontier or len(all_expanded) >= max_nodes:
                break
            next_frontier = []
            try:
                for aid in frontier:
                    hid = hydra_node_id("Memory", aid)
                    related = await self._run(
                        "MATCH (a:Memory {id: $aid})-[:RELATED_TO]->(m:Memory) "
                        "WHERE m.status = 'active' "
                        "RETURN m.node_id AS node_id, m.content AS content, "
                        "m.layer AS layer, m.confidence AS confidence, "
                        "m.custom_json AS custom_json, m.isolation_key AS isolation_key",
                        {"aid": hid},
                    )
                    related_in = await self._run(
                        "MATCH (m:Memory)-[:RELATED_TO]->(a:Memory {id: $aid}) "
                        "WHERE m.status = 'active' "
                        "RETURN m.node_id AS node_id, m.content AS content, "
                        "m.layer AS layer, m.confidence AS confidence, "
                        "m.custom_json AS custom_json, m.isolation_key AS isolation_key",
                        {"aid": hid},
                    )
                    cross = await self._run(
                        "MATCH (a:Memory {id: $aid})-[:CROSS_ABSTRACTS_TO]->(m:Memory) "
                        "WHERE m.status = 'active' "
                        "RETURN m.node_id AS node_id, m.content AS content, "
                        "m.layer AS layer, m.confidence AS confidence, "
                        "m.custom_json AS custom_json, m.isolation_key AS isolation_key",
                        {"aid": hid},
                    )
                    cross_in = await self._run(
                        "MATCH (m:Memory)-[:CROSS_ABSTRACTS_TO]->(a:Memory {id: $aid}) "
                        "WHERE m.status = 'active' "
                        "RETURN m.node_id AS node_id, m.content AS content, "
                        "m.layer AS layer, m.confidence AS confidence, "
                        "m.custom_json AS custom_json, m.isolation_key AS isolation_key",
                        {"aid": hid},
                    )
                    for row in related + related_in + cross + cross_in:
                        if isolation_key and row.get("isolation_key") != isolation_key:
                            continue
                        nid = row["node_id"]
                        if nid not in seen:
                            seen.add(nid)
                            all_expanded.append({
                                "node_id": nid,
                                "content": row["content"],
                                "layer": row["layer"],
                                "confidence": row["confidence"],
                                "custom_json": row.get("custom_json", ""),
                                "hop": current_hop,
                                "source": "related_to",
                            })
                            next_frontier.append(nid)
                    tagged = await self._run(
                        "MATCH (a:Memory {id: $aid})-[:TAGGED_WITH]->(t:Topic)"
                        "<-[:TAGGED_WITH]-(m:Memory) "
                        "WHERE m.status = 'active' "
                        "RETURN m.node_id AS node_id, m.content AS content, "
                        "m.layer AS layer, m.confidence AS confidence, "
                        "m.custom_json AS custom_json, t.name AS via_tag, "
                        "m.isolation_key AS isolation_key",
                        {"aid": hid},
                    )
                    for row in tagged:
                        nid = row["node_id"]
                        if nid == aid:
                            continue
                        if isolation_key and row.get("isolation_key") != isolation_key:
                            continue
                        if nid not in seen:
                            seen.add(nid)
                            all_expanded.append({
                                "node_id": nid,
                                "content": row["content"],
                                "layer": row["layer"],
                                "confidence": row["confidence"],
                                "custom_json": row.get("custom_json", ""),
                                "hop": current_hop,
                                "source": "tag:%s" % row.get("via_tag"),
                            })
                            next_frontier.append(nid)
            except Exception as e:
                logger.warning(
                    "expand_with_tags hop %s: %s", current_hop, self._redact(e)
                )
            frontier = next_frontier
        return all_expanded[:max_nodes]

    async def vector_search(
        self,
        query_embedding: List[float],
        isolation_key: str,
        layers: Optional[List[str]] = None,
        limit: int = 10,
        score_threshold: float = 0.0,
        user_id: str = "",
        include_sources: Optional[List[str]] = None,
        exclude_sources: Optional[List[str]] = None,
    ) -> List[Dict[str, Any]]:
        """Exact client-side cosine over Memory.embedding lists.

        HydraDB has no vector index. Scores are raw cosine similarity, the
        same scale Kuzu returns and Neo4j converts back to after its
        (1+cos)/2 transform.
        """
        if self._driver is None or not query_embedding:
            return []
        try:
            if isolation_key:
                ik_filter = "m.isolation_key = $ik"
                ik_value = isolation_key
            elif user_id:
                ik_filter = "m.isolation_key STARTS WITH $ik"
                ik_value = user_id + "::"
            else:
                return []
            rows = await self._run(
                "MATCH (m:Memory) WHERE %s AND m.status = 'active' "
                "RETURN m.node_id AS node_id, m.content AS content, "
                "m.layer AS layer, m.confidence AS confidence, "
                "m.custom_json AS custom_json, m.source AS memory_source, "
                "m.embedding AS embedding" % ik_filter,
                {"ik": ik_value},
            )
            scored = []
            layer_set = set(layers or [])
            include_set = set(include_sources or [])
            exclude_set = set(exclude_sources or [])
            for row in rows:
                if layer_set and row.get("layer") not in layer_set:
                    continue
                source = row.get("memory_source") or "default"
                if include_set and source not in include_set:
                    continue
                if exclude_set and source in exclude_set:
                    continue
                embedding = _as_float_list(row.get("embedding"))
                if not embedding:
                    continue
                score = _cosine(query_embedding, embedding)
                if score < score_threshold:
                    continue
                scored.append((score, row, source))
            scored.sort(key=lambda item: item[0], reverse=True)
            return [
                {
                    "node_id": row["node_id"],
                    "content": row["content"],
                    "layer": row["layer"],
                    "confidence": row["confidence"],
                    "score": score,
                    "custom_json": row.get("custom_json"),
                    "retrieval_source": "graph_vector_search",
                    "memory_source": source,
                }
                for score, row, source in scored[:limit]
            ]
        except Exception as e:
            logger.warning("vector_search failed: %s", self._redact(e))
            return []

    async def beh_vector_search(
        self,
        query_beh_embedding: List[float],
        isolation_key: str,
        limit: int = 10,
    ) -> List[Dict[str, Any]]:
        if self._driver is None or not query_beh_embedding:
            return []
        try:
            rows = await self._run(
                "MATCH (m:Memory) WHERE m.isolation_key = $ik "
                "AND m.status = 'active' AND m.layer = 'l6_schema' "
                "RETURN m.node_id AS node_id, m.content AS content, "
                "m.embedding AS embedding, m.beh_embedding AS beh_embedding",
                {"ik": isolation_key},
            )
            scored = []
            for row in rows:
                beh = _as_float_list(row.get("beh_embedding"))
                if not beh:
                    continue
                sim = _cosine(query_beh_embedding, beh)
                scored.append((sim, row))
            scored.sort(key=lambda item: item[0], reverse=True)
            return [
                {
                    "node_id": row["node_id"],
                    "content": row["content"],
                    "embedding": _as_float_list(row.get("embedding")),
                    "beh_distance": 1.0 - sim,
                }
                for sim, row in scored[:limit]
            ]
        except Exception as e:
            logger.warning("beh_vector_search failed: %s", self._redact(e))
            return []

    async def update_embedding(
        self,
        node_id: str,
        embedding: Optional[List[float]] = None,
        beh_embedding: Optional[List[float]] = None,
    ) -> bool:
        if self._driver is None:
            return False
        try:
            sets = []
            params: Dict[str, Any] = {"nid": node_id}
            if embedding is not None:
                sets.append("m.embedding = $emb")
                params["emb"] = json.dumps(list(embedding))
            if beh_embedding is not None:
                sets.append("m.beh_embedding = $beh")
                params["beh"] = json.dumps(list(beh_embedding))
            if not sets:
                return True
            await self._run_write(
                "MATCH (m:Memory) WHERE m.node_id = $nid SET %s"
                % ", ".join(sets),
                params,
            )
            return True
        except Exception as e:
            logger.warning(
                "update_embedding failed for %s: %s", node_id, self._redact(e)
            )
            return False

    async def add_cross_abstracts_to(self, basic_id: str, core_id: str) -> bool:
        if self._driver is None:
            return False
        try:
            await self._merge_rels(
                "CROSS_ABSTRACTS_TO", "Memory", "Memory",
                [{
                    "src": hydra_node_id("Memory", basic_id),
                    "dst": hydra_node_id("Memory", core_id),
                    "created_at": datetime.now().isoformat(),
                }],
            )
            return True
        except Exception as e:
            logger.warning(
                "add_cross_abstracts_to failed (%s)->(%s): %s",
                basic_id, core_id, self._redact(e),
            )
            return False

    async def find_cores_from_basics(
        self,
        basic_ids: List[str],
        max_hops: int = 2,
    ) -> List[Dict[str, Any]]:
        if self._driver is None or not basic_ids:
            return []
        hops = max(1, int(max_hops))
        seen = set()
        out = []
        try:
            for basic_id in basic_ids:
                hid = hydra_node_id("Memory", basic_id)
                rows = await self._run(
                    "MATCH (start:Memory {id: $id})"
                    "-[:CROSS_ABSTRACTS_TO*1..%d]->(core:Memory) "
                    "WHERE core.status = 'active' "
                    "RETURN DISTINCT core.node_id AS node_id, "
                    "core.content AS content, core.confidence AS confidence"
                    % hops,
                    {"id": hid},
                )
                for row in rows:
                    nid = row.get("node_id")
                    if not nid or nid in seen:
                        continue
                    seen.add(nid)
                    out.append({
                        "node_id": nid,
                        "content": row.get("content"),
                        "confidence": row.get("confidence"),
                    })
            return out
        except Exception as e:
            logger.warning(
                "find_cores_from_basics failed: %s", self._redact(e)
            )
            return []

    async def get_cross_abstracts_targets(self, basic_id: str) -> List[str]:
        if self._driver is None:
            return []
        try:
            hid = hydra_node_id("Memory", basic_id)
            rows = await self._run(
                "MATCH (a:Memory {id: $nid})-[:CROSS_ABSTRACTS_TO]->(b:Memory) "
                "RETURN b.node_id AS node_id",
                {"nid": hid},
            )
            return [r["node_id"] for r in rows]
        except Exception as e:
            logger.warning(
                "get_cross_abstracts_targets for %s: %s",
                basic_id, self._redact(e),
            )
            return []

    @staticmethod
    def _record_to_memory_node(node_data: Any) -> MemoryNode:
        if hasattr(node_data, "items"):
            data = dict(node_data)
        elif isinstance(node_data, dict):
            data = node_data
        else:
            data = {}

        evidence_chain = data.get("evidence_chain", "[]")
        if isinstance(evidence_chain, str):
            try:
                evidence_chain = json.loads(evidence_chain or "[]")
            except (json.JSONDecodeError, TypeError):
                evidence_chain = []

        custom = data.get("custom_json", "{}")
        if isinstance(custom, str):
            try:
                custom = json.loads(custom or "{}")
            except (json.JSONDecodeError, TypeError):
                custom = {}

        tags = data.get("tags", "[]")
        if isinstance(tags, str):
            try:
                tags = json.loads(tags or "[]")
            except (json.JSONDecodeError, TypeError):
                tags = []

        def _parse_dt(val):
            if val is None or val == "":
                return None
            if isinstance(val, datetime):
                return val
            if isinstance(val, str):
                try:
                    return datetime.fromisoformat(val)
                except (ValueError, TypeError):
                    return None
            if hasattr(val, "to_native"):
                return val.to_native()
            return None

        embedding = _as_float_list(data.get("embedding")) or []
        return MemoryNode.from_dict({
            "node_id": data.get("node_id", ""),
            "user_id": data.get("user_id", ""),
            "agent_id": data.get("agent_id", ""),
            "source": data.get("source", "default") or "default",
            "layer": data.get("layer", "l1_raw"),
            "content": data.get("content", ""),
            "status": data.get("status", "active"),
            "version": data.get("version", 1),
            "confidence": data.get("confidence", 1.0),
            "access_count": data.get("access_count", 0),
            "created_at": _parse_dt(data.get("created_at")),
            "valid_from": _parse_dt(data.get("valid_from")),
            "valid_until": _parse_dt(data.get("valid_until")),
            "last_accessed_at": _parse_dt(data.get("last_accessed_at")),
            "superseded_by_id": data.get("superseded_by_id") or None,
            "evidence_chain": evidence_chain,
            "embedding": embedding,
            "custom": custom,
            "tags": tags,
        })

"""Checkpointer LangGraph yang menyimpan state agent chat di Supabase (PostgreSQL).

Kenapa bukan `PostgresSaver` resmi? `PostgresSaver` butuh koneksi Postgres langsung (password database),
yang melewati Row Level Security — sama berbahayanya dengan service_role key. Saver ini memakai client
Supabase milik pengguna yang sedang login (publishable key + token sesi), jadi setiap baris tetap
dilindungi RLS: pengguna hanya bisa membaca/menulis checkpoint miliknya sendiri.

Format penyimpanan mengikuti `BaseCheckpointSaver` LangGraph:
- `chat_checkpoints`        : satu baris per checkpoint (seluruh state agent, diserialisasi `serde` LangGraph)
- `chat_checkpoint_writes`  : pending writes per task (dipakai untuk melanjutkan interrupt / konfirmasi)

Agent chat dijalankan dengan `durability="exit"` (state disimpan sekali saat giliran selesai/berhenti),
dan saver hanya menyimpan checkpoint terbaru + induknya per thread (`KEEP` di `put`). Pemangkasan ini aman
karena state agent memakai reducer `add_messages` biasa (bukan `DeltaChannel`), sehingga setiap checkpoint
berisi state lengkap.
"""
from __future__ import annotations

import base64
import logging
import random
from typing import Any, Iterator, Optional, Sequence

from langchain_core.runnables import RunnableConfig
from langgraph.checkpoint.base import (
    WRITES_IDX_MAP, BaseCheckpointSaver, ChannelVersions, Checkpoint, CheckpointMetadata, CheckpointTuple,
    get_checkpoint_id, get_checkpoint_metadata, writes_sort_key,
)

from utils.retry import retry_call

logger = logging.getLogger(__name__)

CHECKPOINT_TABLE = "chat_checkpoints"
WRITES_TABLE = "chat_checkpoint_writes"
CHECKPOINT_KEY = "user_id,thread_id,checkpoint_ns,checkpoint_id"
WRITES_KEY = "user_id,thread_id,checkpoint_ns,checkpoint_id,task_id,idx"
CHECKPOINT_COLUMNS = "checkpoint_id,parent_checkpoint_id,checkpoint_type,checkpoint,metadata_type,metadata"


def _encode(typed: tuple[str, bytes]) -> tuple[str, str]:
    type_, data = typed
    return type_, base64.b64encode(data).decode("ascii")


class SupabaseCheckpointSaver(BaseCheckpointSaver[str]):
    """`BaseCheckpointSaver` di atas supabase-py (sinkron), dibatasi RLS per pengguna."""

    def __init__(self, client: Any, user_id: str, *, serde: Any = None) -> None:
        super().__init__(serde=serde)
        self.client = client
        self.user_id = user_id

    # ------------------------------------------------------------------ helper
    def _table(self, name: str) -> Any:
        return self.client.table(name)

    @staticmethod
    def _run(query: Any) -> Any:
        """Eksekusi query PostgREST; gangguan sementara (timeout/5xx) diulang sekali."""
        return retry_call(query.execute, max_attempts=2)

    def _decode(self, type_: str, data: str) -> Any:
        return self.serde.loads_typed((type_, base64.b64decode(data)))

    def _scoped(self, query: Any, thread_id: str, checkpoint_ns: str | None = None) -> Any:
        query = query.eq("user_id", self.user_id).eq("thread_id", thread_id)
        return query.eq("checkpoint_ns", checkpoint_ns) if checkpoint_ns is not None else query

    def _pending_writes(self, thread_id: str, checkpoint_ns: str, checkpoint_id: str) -> list[tuple[str, str, Any]]:
        rows = self._run(
            self._scoped(self._table(WRITES_TABLE).select("task_id,idx,channel,value_type,value,task_path"),
                         thread_id, checkpoint_ns).eq("checkpoint_id", checkpoint_id)
        ).data or []
        rows.sort(key=lambda r: writes_sort_key(r.get("task_path") or "", r["task_id"], int(r["idx"])))
        return [(r["task_id"], r["channel"], self._decode(r["value_type"], r["value"])) for r in rows]

    def _to_tuple(self, thread_id: str, checkpoint_ns: str, row: dict) -> CheckpointTuple:
        checkpoint_id = row["checkpoint_id"]
        parent_id = row.get("parent_checkpoint_id")
        return CheckpointTuple(
            config={"configurable": {"thread_id": thread_id, "checkpoint_ns": checkpoint_ns,
                                     "checkpoint_id": checkpoint_id}},
            checkpoint=self._decode(row["checkpoint_type"], row["checkpoint"]),
            metadata=self._decode(row["metadata_type"], row["metadata"]),
            parent_config=({"configurable": {"thread_id": thread_id, "checkpoint_ns": checkpoint_ns,
                                             "checkpoint_id": parent_id}} if parent_id else None),
            pending_writes=self._pending_writes(thread_id, checkpoint_ns, checkpoint_id),
        )

    # ------------------------------------------------------------------ API BaseCheckpointSaver
    def get_tuple(self, config: RunnableConfig) -> Optional[CheckpointTuple]:
        conf = config["configurable"]
        thread_id, checkpoint_ns = conf["thread_id"], conf.get("checkpoint_ns", "")
        query = self._scoped(self._table(CHECKPOINT_TABLE).select(CHECKPOINT_COLUMNS), thread_id, checkpoint_ns)
        if checkpoint_id := get_checkpoint_id(config):
            query = query.eq("checkpoint_id", checkpoint_id)
        else:
            query = query.order("checkpoint_id", desc=True).limit(1)
        rows = self._run(query).data or []
        return self._to_tuple(thread_id, checkpoint_ns, rows[0]) if rows else None

    def list(self, config: Optional[RunnableConfig], *, filter: Optional[dict[str, Any]] = None,
             before: Optional[RunnableConfig] = None, limit: Optional[int] = None) -> Iterator[CheckpointTuple]:
        query = self._table(CHECKPOINT_TABLE).select(f"thread_id,checkpoint_ns,{CHECKPOINT_COLUMNS}").eq(
            "user_id", self.user_id)
        if config:
            conf = config["configurable"]
            query = query.eq("thread_id", conf["thread_id"])
            if "checkpoint_ns" in conf:
                query = query.eq("checkpoint_ns", conf["checkpoint_ns"])
            if checkpoint_id := get_checkpoint_id(config):
                query = query.eq("checkpoint_id", checkpoint_id)
        if before and (before_id := get_checkpoint_id(before)):
            query = query.lt("checkpoint_id", before_id)
        query = query.order("checkpoint_id", desc=True)
        if limit and not filter:
            query = query.limit(limit)
        count = 0
        for row in self._run(query).data or []:
            item = self._to_tuple(row["thread_id"], row["checkpoint_ns"], row)
            if filter and not all(item.metadata.get(k) == v for k, v in filter.items()):
                continue
            yield item
            count += 1
            if limit and count >= limit:
                return

    def put(self, config: RunnableConfig, checkpoint: Checkpoint, metadata: CheckpointMetadata,
            new_versions: ChannelVersions) -> RunnableConfig:
        conf = config["configurable"]
        thread_id, checkpoint_ns = conf["thread_id"], conf.get("checkpoint_ns", "")
        parent_id = conf.get("checkpoint_id")
        checkpoint_type, checkpoint_data = _encode(self.serde.dumps_typed(checkpoint))
        metadata_type, metadata_data = _encode(self.serde.dumps_typed(get_checkpoint_metadata(config, metadata)))
        self._run(self._table(CHECKPOINT_TABLE).upsert({
            "user_id": self.user_id, "thread_id": thread_id, "checkpoint_ns": checkpoint_ns,
            "checkpoint_id": checkpoint["id"], "parent_checkpoint_id": parent_id,
            "checkpoint_type": checkpoint_type, "checkpoint": checkpoint_data,
            "metadata_type": metadata_type, "metadata": metadata_data,
        }, on_conflict=CHECKPOINT_KEY))
        if parent_id:
            self._prune_before(thread_id, checkpoint_ns, parent_id)
        return {"configurable": {"thread_id": thread_id, "checkpoint_ns": checkpoint_ns,
                                 "checkpoint_id": checkpoint["id"]}}

    def put_writes(self, config: RunnableConfig, writes: Sequence[tuple[str, Any]], task_id: str,
                   task_path: str = "") -> None:
        if not writes:
            return
        conf = config["configurable"]
        rows = []
        for idx, (channel, value) in enumerate(writes):
            value_type, value_data = _encode(self.serde.dumps_typed(value))
            rows.append({
                "user_id": self.user_id, "thread_id": conf["thread_id"],
                "checkpoint_ns": conf.get("checkpoint_ns", ""), "checkpoint_id": conf["checkpoint_id"],
                "task_id": task_id, "idx": WRITES_IDX_MAP.get(channel, idx), "channel": channel,
                "value_type": value_type, "value": value_data, "task_path": task_path,
            })
        # sama seperti PostgresSaver: write khusus (interrupt/error) menimpa, write biasa tidak menimpa
        overwrite = all(channel in WRITES_IDX_MAP for channel, _ in writes)
        self._run(self._table(WRITES_TABLE).upsert(rows, on_conflict=WRITES_KEY, ignore_duplicates=not overwrite))

    def delete_thread(self, thread_id: str) -> None:
        for table in (WRITES_TABLE, CHECKPOINT_TABLE):
            self._run(self._scoped(self._table(table).delete(), thread_id))

    def get_next_version(self, current: Optional[str], channel: None = None) -> str:
        # sama dengan InMemorySaver: versi string yang selalu naik
        if current is None:
            current_v = 0
        elif isinstance(current, int):
            current_v = current
        else:
            current_v = int(str(current).split(".")[0])
        return f"{current_v + 1:032}.{random.random():016}"

    # ------------------------------------------------------------------ pemangkasan
    def _prune_before(self, thread_id: str, checkpoint_ns: str, keep_from: str) -> None:
        """Hapus checkpoint & writes yang lebih tua dari induk checkpoint baru (simpan 2 terakhir)."""
        try:
            for table in (WRITES_TABLE, CHECKPOINT_TABLE):
                self._run(self._scoped(self._table(table).delete(), thread_id, checkpoint_ns)
                          .lt("checkpoint_id", keep_from))
        except Exception as exc:  # noqa: BLE001 - pemangkasan gagal tidak boleh menggagalkan chat
            logger.warning("Gagal memangkas checkpoint lama: %s", exc)


def chat_tables_ready(client: Any) -> tuple[bool, str]:
    """Cek apakah tabel checkpoint chat sudah dibuat (database/schema.sql terbaru)."""
    try:
        for table in (CHECKPOINT_TABLE, WRITES_TABLE):
            client.table(table).select("thread_id").limit(1).execute()
    except Exception as exc:  # noqa: BLE001
        return False, str(exc)[:200]
    return True, ""

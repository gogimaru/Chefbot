"""Agent chat "Asisten Dapur": menerima perintah bebas, mis. "remove the onion from shopping list".

Dibangun dengan `langchain.agents.create_agent` (loop model → tool → model dari LangChain/LangGraph)
plus middleware bawaan LangChain:

- `dynamic_prompt`               : system prompt + tanggal hari ini + resep aktif (dibaca saat itu juga)
- `ModelFallbackMiddleware`      : model utama → model cadangan (GROQ_FALLBACK_MODEL) → mode tanpa AI
- `ModelRetryMiddleware`         : ulangi panggilan model bila kena rate limit / gangguan sementara
- `ModelCallLimitMiddleware`     : batas 5 putaran tool per pesan (pesan "terlalu panjang")
- `HumanInTheLoopMiddleware`     : hapus/pindah/kurangi stok BERHENTI (interrupt) menunggu tombol Ya/Batal
- `ToolErrorMiddleware`          : error di dalam tool dikembalikan ke model sebagai pesan, bukan crash
- `wrap_model_call` + `trim_messages`: model hanya melihat 6 giliran terakhir
- `before_agent`                 : riwayat yang disimpan dibatasi STORED_TURNS giliran

Riwayat chat permanen: satu thread LangGraph per pengguna (`asisten-<user_id>`), disimpan oleh
checkpointer `SupabaseCheckpointSaver` (database/chat_checkpointer.py, dilindungi RLS). Percakapan dan
konfirmasi yang belum dijawab tetap ada setelah aplikasi ditutup. Bila tabelnya belum dibuat, dipakai
`InMemorySaver` (riwayat hanya bertahan selama aplikasi berjalan).

Jawaban dialirkan kata per kata lewat `stream_mode="messages"` (token dari node `model`).

"Mode tanpa AI" (GROQ_API_KEY kosong / semua model gagal) memakai `RuleBasedChatModel`: chat model
LangChain buatan sendiri yang memahami perintah umum dengan regex lalu memanggil tool yang sama,
sehingga konfirmasi dan aksinya tetap lewat jalur yang sama.
"""
from __future__ import annotations

import json
import logging
import re
import uuid
from datetime import date
from typing import Any, Callable, Optional

from langchain.agents import create_agent
from langchain.agents.middleware import (
    AgentMiddleware, HumanInTheLoopMiddleware, ModelCallLimitMiddleware, ModelFallbackMiddleware, ModelRequest,
    ModelRetryMiddleware, ToolErrorMiddleware, dynamic_prompt, hook_config, wrap_model_call,
)
from langchain_core.language_models import BaseChatModel
from langchain_core.messages import (
    AIMessage, AIMessageChunk, BaseMessage, HumanMessage, RemoveMessage, ToolMessage, trim_messages,
)
from langchain_core.outputs import ChatGeneration, ChatResult
from langgraph.checkpoint.base import BaseCheckpointSaver
from langgraph.checkpoint.memory import InMemorySaver
from langgraph.graph.message import REMOVE_ALL_MESSAGES
from langgraph.types import Command

from database.chat_checkpointer import SupabaseCheckpointSaver, chat_tables_ready

from services.llm import LLMUnavailableError, get_llm, llm_available, model_chain
from tools.kitchen_actions import CHAT_TOOLS, DESTRUCTIVE_ACTIONS, ChatContext, KitchenActions, _dump
from utils.prompts import ASSISTANT_SYSTEM
from utils.retry import is_retryable
from utils.units import format_qty, format_rupiah, normalize_unit

logger = logging.getLogger(__name__)

MAX_TOOL_ROUNDS = 5
HISTORY_TURNS = 6      # giliran yang dikirim ke model
STORED_TURNS = 30      # giliran yang disimpan (dan tampil lagi setelah aplikasi dibuka ulang)
RECURSION_LIMIT = 80
RULES_MODEL_NAME = "aturan"
RULES_NOTE = "\n\n_(Mode tanpa AI — LLM sedang tidak tersedia.)_"
PENDING_NOTE = "\n\n_(Aksi yang menunggu konfirmasi sebelumnya dibatalkan karena ada perintah baru.)_"
LIMIT_TEXT = "Maaf, permintaannya terlalu panjang. Coba pecah menjadi beberapa perintah."
CANCEL_PREFIX = "Dibatalkan: "
TOOL_LABELS = {
    "kelola_shopping_list": "Shopping list",
    "kelola_pantry": "Pantry",
    "kelola_profil": "Profil",
    "buat_resep": "Membuat resep",
    "kelola_resep_aktif": "Resep aktif",
    "cek_harga": "Cek harga",
}
YES_WORDS = {"ya", "iya", "y", "yes", "ok", "oke", "okay", "okey", "lanjut", "lanjutkan", "setuju", "yakin", "boleh",
             "sure", "confirm", "yup", "yep", "gas", "betul"}
NO_WORDS = {"batal", "batalkan", "tidak", "tidak jadi", "gak", "nggak", "enggak", "jangan", "no", "n", "cancel", "nope"}

# Cadangan bila tabel chat_checkpoints belum dibuat: riwayat hanya bertahan selama aplikasi berjalan
MEMORY_CHECKPOINTER = InMemorySaver()


# ======================================================================= helper pesan
def _count_turns(messages: list) -> int:
    return sum(isinstance(m, HumanMessage) for m in messages)


def trim_history(history: list, turns: int = HISTORY_TURNS) -> list:
    """Ambil `turns` giliran terakhir (dimulai dari pesan pengguna agar urutan tool tetap valid)."""
    return trim_messages(history, max_tokens=turns, token_counter=_count_turns, strategy="last", start_on="human")


def decision_of(text: str) -> Optional[str]:
    t = re.sub(r"[^\w\s]", "", text.lower()).strip()
    if t in YES_WORDS or t.startswith(("ya ", "yes ", "iya ", "ok ", "oke ")):
        return "ya"
    if t in NO_WORDS or t.startswith(("batal", "tidak ", "no ", "cancel", "jangan")):
        return "tidak"
    return None


def _turn_messages(messages: list[BaseMessage]) -> list[BaseMessage]:
    """Pesan sejak pesan pengguna terakhir (satu giliran)."""
    for idx in range(len(messages) - 1, -1, -1):
        if isinstance(messages[idx], HumanMessage):
            return messages[idx:]
    return list(messages)


def _uses_rules(messages: list[BaseMessage]) -> bool:
    return any(isinstance(m, AIMessage) and m.response_metadata.get("model_name") == RULES_MODEL_NAME
               for m in _turn_messages(messages))


def _parse(content: Any) -> Any:
    try:
        return json.loads(content) if isinstance(content, str) else None
    except ValueError:
        return None


def decided_text(message: ToolMessage) -> Optional[str]:
    """Teks hasil aksi yang sudah diputuskan pengguna (Ya → hasil aksi, Batal → 'Dibatalkan: ...')."""
    if message.additional_kwargs.get("lc_source") == "hitl_interrupt_decision":
        content = str(message.content)
        start = content.find(CANCEL_PREFIX)
        return content[start:] if start >= 0 else CANCEL_PREFIX.strip()
    data = _parse(message.content)
    if isinstance(data, dict) and data.get("dikonfirmasi"):
        return str(data.get("pesan") or "")
    return None


def format_result(message: ToolMessage) -> str:
    """Ringkas hasil tool menjadi teks (mode tanpa AI & saat giliran berhenti menunggu konfirmasi)."""
    result = _parse(message.content)
    if not isinstance(result, dict):
        return str(message.content)
    status = result.get("status")
    if status == "ambigu":
        return f"{result['pesan']} Pilihan: {', '.join(result['pilihan'])}."
    if status == "tidak_ditemukan":
        ada = result.get("item_yang_ada") or []
        return result["pesan"] + (f" Item yang ada: {', '.join(ada[:15])}." if ada else "")
    if "item" in result:
        if not result["item"]:
            return "Masih kosong."
        lines = []
        for item in result["item"]:
            detail = item.get("jumlah") or item.get("stok") or ""
            mark = " ✅" if item.get("sudah_dibeli") else ""
            lines.append(f"- {item['nama']} {detail}{mark}".rstrip())
        total = f"\nTotal estimasi: {result['total_estimasi']}" if result.get("total_estimasi") else ""
        return "\n".join(lines) + total
    return result.get("pesan") or json.dumps(result, ensure_ascii=False)


# ======================================================================= mode tanpa AI
_SHOP = r"(?:the\s+|my\s+)?(?:shopping\s*list|daftar\s+belanja(?:an)?|list\s+belanja|belanjaan|keranjang)"
_PANTRY = r"(?:the\s+|my\s+)?(?:pantry|stok|persediaan|dapur)"
_RULES = [
    (rf"^(?:hapus|buang|hilangkan|keluarkan|remove|delete|take)\s+(.+?)\s+(?:dari|from|off)\s+{_SHOP}$", "shop_del"),
    (rf"^(?:hapus|buang|hilangkan|remove|delete)\s+(.+?)\s+(?:dari|from)\s+{_PANTRY}$", "pantry_del"),
    (rf"^(?:tambah(?:kan)?|masukkan|masukin|add|put)\s+(.+?)\s+(?:ke dalam|ke|to|into|in|on)\s+{_SHOP}$", "shop_add"),
    (r"^(?:tandai|centang|mark|check)\s+(.+?)\s+(?:sudah\s+dibeli|udah\s+dibeli|dibeli|as\s+bought|bought|as\s+done|done)$",
     "shop_mark"),
    (rf"^(?:lihat|tampilkan|show|cek|apa\s+isi|isi|what'?s\s+(?:in|on))\s*{_SHOP}$", "shop_list"),
    (rf"^(?:lihat|tampilkan|show|cek|apa\s+isi|isi|what'?s\s+in)\s*{_PANTRY}$", "pantry_list"),
]
RULES_HELP = ("Asisten AI sedang tidak tersedia, tetapi perintah berikut tetap bisa dipakai:\n"
              "- `tambah 500 g ayam ke shopping list` / `add milk to shopping list`\n"
              "- `hapus bawang bombay dari shopping list` / `remove the onion from shopping list`\n"
              "- `tandai telur sudah dibeli` / `mark eggs as bought`\n"
              "- `hapus tahu dari pantry`\n"
              "- `lihat shopping list` / `lihat pantry`")


def _split_qty(text: str) -> tuple[Optional[float], Optional[str], str]:
    match = re.match(r"^(\d+(?:[.,]\d+)?)\s*([a-zA-Z]+)?\s+(.+)$", text.strip())
    if not match:
        return None, None, text.strip()
    qty = float(match.group(1).replace(",", "."))
    unit, rest = match.group(2), match.group(3)
    if unit and normalize_unit(unit) is None:
        rest, unit = f"{unit} {rest}", None
    return qty, unit, rest.strip()


def _clean_name(text: str) -> str:
    return re.sub(r"^(?:the|some|a|an|semua)\s+", "", text.strip()).strip()


def parse_command(text: str) -> Optional[dict]:
    """Ubah perintah umum menjadi tool call (tanpa LLM). None bila tidak dikenali."""
    t = re.sub(r"\s+", " ", text.lower().strip().rstrip(".!?"))
    t = re.sub(r"^(?:tolong|please|coba|bisa)\s+", "", t)
    for pattern, kind in _RULES:
        match = re.match(pattern, t)
        if not match:
            continue
        arg = _clean_name(match.group(1)) if match.groups() else ""
        if kind == "shop_del":
            return {"name": "kelola_shopping_list", "args": {"aksi": "hapus", "nama": arg}}
        if kind == "pantry_del":
            return {"name": "kelola_pantry", "args": {"aksi": "hapus", "nama": arg}}
        if kind == "shop_add":
            qty, unit, name = _split_qty(arg)
            args = {"aksi": "tambah", "nama": _clean_name(name), "jumlah": qty, "satuan": unit}
            return {"name": "kelola_shopping_list", "args": {k: v for k, v in args.items() if v is not None}}
        if kind == "shop_mark":
            return {"name": "kelola_shopping_list", "args": {"aksi": "tandai_dibeli", "nama": arg}}
        if kind == "shop_list":
            return {"name": "kelola_shopping_list", "args": {"aksi": "lihat"}}
        if kind == "pantry_list":
            return {"name": "kelola_pantry", "args": {"aksi": "lihat"}}
    return None


class RuleBasedChatModel(BaseChatModel):
    """Chat model LangChain tanpa AI: regex → tool call, lalu meringkas hasil tool menjadi teks."""

    @property
    def _llm_type(self) -> str:
        return RULES_MODEL_NAME

    def bind_tools(self, tools: Any, **kwargs: Any) -> "RuleBasedChatModel":
        return self

    def _generate(self, messages: list[BaseMessage], stop: Optional[list[str]] = None,
                  run_manager: Any = None, **kwargs: Any) -> ChatResult:
        turn = _turn_messages(messages)
        results = [m for m in turn if isinstance(m, ToolMessage)]
        if results:
            message = AIMessage(content="\n".join(format_result(m) for m in results) + RULES_NOTE)
        else:
            human = turn[0] if turn and isinstance(turn[0], HumanMessage) else None
            call = parse_command(human.text if human else "")
            if call:
                message = AIMessage(content="", tool_calls=[
                    {**call, "id": f"aturan_{uuid.uuid4().hex[:10]}", "type": "tool_call"}])
            else:
                message = AIMessage(content=RULES_HELP + RULES_NOTE)
        message.response_metadata = {"model_name": RULES_MODEL_NAME}
        return ChatResult(generations=[ChatGeneration(message=message)])


# ======================================================================= middleware
@dynamic_prompt
def kitchen_prompt(request: ModelRequest) -> str:
    """System prompt + konteks yang berubah tiap giliran (tanggal, resep aktif)."""
    ctx: ChatContext = request.runtime.context
    return f"{ASSISTANT_SYSTEM}\n\nTanggal hari ini: {date.today().isoformat()}.\n{active_recipe_context(ctx)}"


def active_recipe_context(ctx: ChatContext) -> str:
    """Ringkasan resep aktif (hasil Generate Resep terakhir) untuk system prompt, agar model bisa langsung
    menjawab pertanyaan tentang resep itu; langkah lengkap diambil lewat kelola_resep_aktif(lihat)."""
    result = ctx.get_result() or {}
    recipe = result.get("recipe") or {}
    if not recipe:
        return "Belum ada resep aktif (pengguna belum membuat resep)."
    flags = ctx.get_flags() or {}
    status = "sudah dikonfirmasi" if flags.get("confirmed") else "BELUM dikonfirmasi"
    bahan = ", ".join(f"{b['nama']} {format_qty(b['jumlah'], b['satuan'])}" for b in recipe.get("bahan", [])[:20])
    lines = [f"RESEP AKTIF (hasil Generate Resep terakhir, {status}): {recipe.get('nama_resep')} — "
             f"{recipe.get('porsi', '-')} porsi, {recipe.get('total_waktu_menit', '-')} menit, "
             f"kesulitan {recipe.get('tingkat_kesulitan', '-')}.", f"Bahan: {bahan}."]
    kcal = ((result.get("nutrition") or {}).get("per_porsi") or {}).get("kalori_kkal")
    cost = result.get("cost") or {}
    extra = []
    if kcal:
        extra.append(f"kalori {round(kcal)} kkal/porsi")
    if cost.get("total_belanja_rp"):
        extra.append(f"biaya belanja {format_rupiah(cost['total_belanja_rp'])}")
    to_buy = [i["nama"] for i in result.get("shopping_items") or []]
    if to_buy:
        extra.append("perlu dibeli: " + ", ".join(to_buy[:12]))
    if extra:
        lines.append("; ".join(extra) + ".")
    return "\n".join(lines)


@wrap_model_call
def recent_history_only(request: ModelRequest, handler: Callable) -> Any:
    """Model hanya melihat HISTORY_TURNS giliran terakhir; riwayat lengkap tetap tersimpan di checkpoint."""
    return handler(request.override(messages=trim_history(request.messages)))


class CapStoredHistory(AgentMiddleware):
    """Batasi riwayat yang disimpan di checkpoint agar ukurannya tidak terus membesar."""

    def before_agent(self, state: Any, runtime: Any) -> dict | None:
        messages = state["messages"]
        if _count_turns(messages) <= STORED_TURNS:
            return None
        return {"messages": [RemoveMessage(id=REMOVE_ALL_MESSAGES), *trim_history(messages, STORED_TURNS)]}


@wrap_model_call
def stay_in_rules_mode(request: ModelRequest, handler: Callable) -> Any:
    """Bila giliran ini sudah jatuh ke mode tanpa AI, lanjutkan dengan model aturan (tidak mencoba LLM lagi)."""
    if _uses_rules(request.messages):
        return handler(request.override(model=RuleBasedChatModel()))
    return handler(request)


class ToolRoundLimit(ModelCallLimitMiddleware):
    """ModelCallLimitMiddleware dengan pesan batas dalam Bahasa Indonesia."""

    @hook_config(can_jump_to=["end"])
    def before_model(self, state: Any, runtime: Any) -> dict | None:
        result = super().before_model(state, runtime)
        if result and result.get("jump_to") == "end":
            return {**result, "messages": [AIMessage(content=LIMIT_TEXT)]}
        return result


class EndAfterConfirmation(AgentMiddleware):
    """Setelah pengguna menekan Ya/Batal, tutup giliran dengan hasil aksinya tanpa memanggil LLM lagi."""

    @hook_config(can_jump_to=["end"])
    def before_model(self, state: Any, runtime: Any) -> dict | None:
        trailing: list[ToolMessage] = []
        for message in reversed(state["messages"]):
            if not isinstance(message, ToolMessage):
                break
            trailing.insert(0, message)
        texts = [text for text in (decided_text(m) for m in trailing) if text is not None]
        if not texts:
            return None
        return {"jump_to": "end", "messages": [AIMessage(content="\n".join(texts))]}


def _needs_confirmation(request: Any) -> bool:
    """Predikat HITL `when`: berhenti hanya untuk aksi berisiko yang itemnya jelas (tidak ambigu/tidak hilang)."""
    call = request.tool_call
    args = call.get("args") or {}
    if args.get("aksi") not in DESTRUCTIVE_ACTIONS.get(call["name"], set()):
        return False
    ctx: ChatContext = request.runtime.context
    try:
        plan, _ = KitchenActions(ctx).plan_destructive(call["name"], args)
    except Exception:  # noqa: BLE001 - lebih aman tetap meminta konfirmasi
        logger.exception("Gagal menyiapkan konfirmasi")
        plan = {"ringkasan": f"Jalankan {call['name']} ({args.get('aksi')})"}
    if plan is None:
        return False  # tool akan menjawab "tidak ditemukan"/"ambigu" ke LLM tanpa menghapus apa pun
    ctx.gated_calls[call["id"]] = plan["ringkasan"]
    return True


def _confirmation_text(tool_call: dict, state: Any, runtime: Any) -> str:
    return runtime.context.gated_calls.get(tool_call["id"]) or f"Jalankan {tool_call['name']}"


def _tool_error(exc: Exception, request: Any) -> str:
    logger.error("Tool chat %s gagal: %s", request.tool_call.get("name"), exc, exc_info=exc)
    return _dump({"status": "error", "pesan": str(exc)[:300]})


def thread_id(ctx: ChatContext) -> str:
    return f"asisten-{ctx.user_id}"


def _config(ctx: ChatContext) -> dict:
    return {"configurable": {"thread_id": thread_id(ctx)}, "recursion_limit": RECURSION_LIMIT}


def chat_checkpointer(ctx: ChatContext) -> BaseCheckpointSaver:
    """Supabase (permanen, RLS) bila tabelnya ada; kalau belum, InMemorySaver. Dicek sekali per sesi."""
    if "persistent" not in ctx.storage:
        ok, reason = chat_tables_ready(ctx.client) if ctx.client is not None else (False, "tanpa database")
        ctx.storage["persistent"] = ok
        if not ok:
            ctx.storage["alasan"] = reason
            logger.warning("Riwayat chat tidak permanen (tabel chat_checkpoints belum ada?): %s", reason)
    if ctx.storage["persistent"]:
        return SupabaseCheckpointSaver(ctx.client, ctx.user_id)
    return MEMORY_CHECKPOINTER


def build_chat_agent(ctx: ChatContext, rules_only: bool = False):
    """Rakit agent (murah, ±5 ms) agar selalu memakai model dari pengaturan terbaru."""
    middleware: list[Any] = [
        kitchen_prompt,
        recent_history_only,
        CapStoredHistory(),
        EndAfterConfirmation(),
        ToolRoundLimit(run_limit=MAX_TOOL_ROUNDS, exit_behavior="end"),
        ToolErrorMiddleware(on_error=_tool_error),
        HumanInTheLoopMiddleware(
            interrupt_on={
                name: {"allowed_decisions": ["approve", "reject"], "when": _needs_confirmation,
                       "description": _confirmation_text}
                for name in DESTRUCTIVE_ACTIONS
            },
            interrupt_mode="per_call",
        ),
    ]
    model: BaseChatModel = RuleBasedChatModel()
    if not rules_only and llm_available():
        try:
            models = [get_llm(0.2, name) for name in model_chain()]
        except LLMUnavailableError:
            models = []
        if models:
            model = models[0]
            middleware = [
                stay_in_rules_mode,
                ModelFallbackMiddleware(*models[1:], RuleBasedChatModel()),
                ModelRetryMiddleware(max_retries=1, retry_on=is_retryable, on_failure="error",
                                     initial_delay=1.5, backoff_factor=2.0, max_delay=30.0),
                *middleware,
            ]
    return create_agent(model, CHAT_TOOLS, middleware=middleware, context_schema=ChatContext,
                        checkpointer=chat_checkpointer(ctx), name="asisten_dapur")


# ======================================================================= tampilan dari riwayat
def _question(action: dict) -> str:
    return f"{action['ringkasan']}? Tekan **Ya** untuk melanjutkan atau **Batal** (atau ketik ya/batal)."


def _pending_from(interrupts: list, messages: list[BaseMessage], previous: list[dict] | None = None) -> list[dict]:
    """Ubah interrupt LangGraph menjadi daftar aksi untuk tombol Ya/Batal (urut sesuai tool call)."""
    entries = {i.id: {"id": i.id, "ringkasan": i.value.get("description", ""), "tool_call_id": i.value.get("tool_call_id"),
                      "tool": i.value.get("name", "")} for i in interrupts}
    if previous:
        ordered = [entries.pop(a["id"]) for a in previous if a["id"] in entries]
        return ordered + list(entries.values())
    last_ai = next((m for m in reversed(messages) if isinstance(m, AIMessage)), None)
    order = [call["id"] for call in (last_ai.tool_calls if last_ai is not None else [])]
    return sorted(entries.values(), key=lambda e: order.index(e["tool_call_id"]) if e["tool_call_id"] in order else 99)


def display_from_messages(messages: list[BaseMessage], pending: list[dict]) -> list[dict]:
    """Bangun ulang gelembung chat dari riwayat yang tersimpan (dipakai saat halaman dibuka ulang)."""
    turns: list[list[BaseMessage]] = []
    for message in messages:
        if isinstance(message, HumanMessage):
            turns.append([message])
        elif turns:
            turns[-1].append(message)
    display: list[dict] = []
    for idx, turn in enumerate(turns):
        display.append({"role": "user", "content": turn[0].text, "tools": []})
        tools = [m.name for m in turn if isinstance(m, ToolMessage)]
        last_ai = next((m for m in reversed(turn) if isinstance(m, AIMessage)), None)
        if idx == len(turns) - 1 and pending:  # giliran terakhir masih menunggu konfirmasi
            text = "\n\n".join(_question(a) for a in pending) + (RULES_NOTE if _uses_rules(turn) else "")
            display.append({"role": "assistant", "content": text, "tools": tools + [a["tool"] for a in pending]})
        elif last_ai is not None and last_ai.text.strip():
            display.append({"role": "assistant", "content": last_ai.text.strip(), "tools": tools})
    return display


# ======================================================================= menjalankan agent
def load_chat(ctx: ChatContext) -> list[dict]:
    """Muat riwayat & konfirmasi yang tertunda dari checkpoint (sekali per sesi). Return gelembung chat."""
    try:
        snapshot = build_chat_agent(ctx).get_state(_config(ctx))
    except Exception as exc:  # noqa: BLE001 - database bermasalah → lanjut tanpa riwayat permanen
        logger.warning("Gagal memuat riwayat chat: %s", exc)
        ctx.storage.update(persistent=False, alasan=str(exc)[:200])
        snapshot = build_chat_agent(ctx).get_state(_config(ctx))
    messages = list((snapshot.values or {}).get("messages", []))
    ctx.pending[:] = _pending_from(list(snapshot.interrupts), messages)
    ctx.storage["loaded"] = True
    return display_from_messages(messages, ctx.pending)


def reset_chat(ctx: ChatContext) -> None:
    """Hapus percakapan: hapus thread di checkpointer (termasuk konfirmasi yang tertunda)."""
    chat_checkpointer(ctx).delete_thread(thread_id(ctx))
    ctx.pending.clear()
    ctx.gated_calls.clear()


def _drive(ctx: ChatContext, payload: Any, *, on_event: Optional[Callable[[str], None]] = None,
           on_token: Optional[Callable[[str], None]] = None, resumed_calls: Optional[set] = None,
           rules_only: bool = False, config: Optional[dict] = None) -> dict:
    """Stream agent sampai selesai atau berhenti menunggu konfirmasi; kembalikan balasan untuk UI."""
    agent = build_chat_agent(ctx, rules_only=rules_only)
    new_results: list[ToolMessage] = []
    interrupts: dict[str, Any] = {}
    final: dict = {}
    stream_id, streamed = None, ""
    for mode, chunk in agent.stream(payload, config or _config(ctx), context=ctx,
                                    stream_mode=["updates", "custom", "messages", "values"], durability="exit"):
        if mode == "custom":
            if ctx.progress and isinstance(chunk, str):
                ctx.progress(chunk)
        elif mode == "messages":
            message, meta = chunk
            if on_token and meta.get("langgraph_node") == "model" and isinstance(message, AIMessage) and message.text:
                if message.id != stream_id:  # panggilan model baru (mis. setelah tool / model cadangan)
                    stream_id, streamed = message.id, ""
                streamed = streamed + message.text if isinstance(message, AIMessageChunk) else message.text
                on_token(streamed)
        elif mode == "values":
            final = chunk
        else:
            for node, update in (chunk or {}).items():
                if node == "__interrupt__":
                    interrupts.update({item.id: item for item in update})
                elif node == "tools" and isinstance(update, dict):
                    for message in update.get("messages", []):
                        # saat dilanjutkan, LangGraph memutar ulang hasil tool lama → ambil yang baru saja
                        if isinstance(message, ToolMessage) and (resumed_calls is None
                                                                 or message.tool_call_id in resumed_calls):
                            new_results.append(message)
                            if on_event:
                                on_event(TOOL_LABELS.get(message.name, message.name))

    messages = list(final.get("messages", []))
    rules = _uses_rules(messages)
    tools = [m.name for m in new_results]
    decided = [text for text in (decided_text(m) for m in new_results) if text is not None]
    previous = list(ctx.pending)
    ctx.pending[:] = _pending_from(list(interrupts.values()), messages, previous if resumed_calls else None)
    if not ctx.pending:
        ctx.gated_calls.clear()
    mode = "aturan" if rules else "llm"
    if resumed_calls is not None:  # tombol Ya/Batal
        return {"reply": "\n".join(decided), "mode": "konfirmasi", "tools": tools}
    if ctx.pending:  # berhenti: ada aksi yang menunggu Ya/Batal
        last_ai = next((m for m in reversed(messages) if isinstance(m, AIMessage)), None)
        parts = [last_ai.text.strip()] if last_ai is not None and last_ai.text.strip() and not rules else []
        parts += [format_result(m) for m in new_results]
        parts += [_question(a) for a in ctx.pending]
        for action in ctx.pending:  # tool yang sedang menunggu juga ditampilkan di keterangan 🔧
            tools.append(action["tool"])
            if on_event:
                on_event(TOOL_LABELS.get(action["tool"], action["tool"]))
        return {"reply": "\n\n".join(parts) + (RULES_NOTE if rules else ""), "mode": mode, "tools": tools}
    last_ai = next((m for m in reversed(messages) if isinstance(m, AIMessage)), None)
    reply = (last_ai.text.strip() if last_ai is not None else "") or "Selesai."
    return {"reply": reply, "mode": mode, "tools": tools}


def _decide(ctx: ChatContext, action_id: Optional[str], approve: bool) -> dict:
    targets = [a for a in ctx.pending if action_id is None or a["id"] == action_id]
    if not targets:
        return {"reply": "Tidak ada aksi yang menunggu konfirmasi." if approve else "Tidak ada yang dibatalkan."}
    resume = {a["id"]: {"type": "approve"} if approve else {"type": "reject", "message": CANCEL_PREFIX + a["ringkasan"]}
              for a in targets}
    out = _drive(ctx, Command(resume=resume), resumed_calls={a["tool_call_id"] for a in targets})
    if not approve:
        out["reply"] = CANCEL_PREFIX + "; ".join(a["ringkasan"] for a in targets)
    return {"reply": out["reply"] or "Selesai."}


def confirm_action(ctx: ChatContext, action_id: Optional[str] = None) -> dict:
    """Tombol Ya: lanjutkan graph untuk satu aksi (atau semua bila action_id None). Return {'reply'}."""
    return _decide(ctx, action_id, approve=True)


def cancel_action(ctx: ChatContext, action_id: Optional[str] = None) -> dict:
    """Tombol Batal: tolak satu aksi (atau semua). Return {'reply'}."""
    return _decide(ctx, action_id, approve=False)


def _retry_without_ai(ctx: ChatContext, human: HumanMessage, on_event: Any, on_token: Any) -> dict:
    """Giliran gagal tak terduga: ulangi dari checkpoint sebelum giliran ini dengan mode tanpa AI."""
    try:
        snapshot = build_chat_agent(ctx).get_state(_config(ctx))
    except Exception as exc:  # noqa: BLE001 - database bermasalah → lanjut dengan riwayat sementara
        logger.warning("Checkpointer chat gagal, beralih ke memori: %s", exc)
        ctx.storage.update(persistent=False, alasan=str(exc)[:200])
        return _drive(ctx, {"messages": [human]}, on_event=on_event, on_token=on_token)
    config = _config(ctx)
    if any(m.id == human.id for m in (snapshot.values or {}).get("messages", [])):
        if snapshot.parent_config:  # giliran gagal sempat tersimpan → cabang dari checkpoint sebelumnya
            config = {**config, "configurable": dict(snapshot.parent_config["configurable"])}
        else:
            chat_checkpointer(ctx).delete_thread(thread_id(ctx))
    return _drive(ctx, {"messages": [human]}, on_event=on_event, on_token=on_token, rules_only=True, config=config)


def run_chat(text: str, ctx: ChatContext, on_event: Optional[Callable[[str], None]] = None,
             on_token: Optional[Callable[[str], None]] = None) -> dict:
    """Proses satu pesan pengguna. Return {'reply', 'mode', 'tools'}.

    on_event(label) dipanggil saat tool berjalan; on_token(teks_sejauh_ini) saat jawaban dialirkan.
    """
    text = (text or "").strip()
    if not ctx.storage.get("loaded"):
        load_chat(ctx)
    note = ""
    if ctx.pending:
        decision = decision_of(text)
        if decision:
            out = confirm_action(ctx) if decision == "ya" else cancel_action(ctx)
            return {**out, "mode": "konfirmasi", "tools": []}
        cancel_action(ctx)
        note = PENDING_NOTE

    human = HumanMessage(content=text, id=uuid.uuid4().hex)
    try:
        out = _drive(ctx, {"messages": [human]}, on_event=on_event, on_token=on_token)
    except Exception as exc:  # noqa: BLE001 - gangguan tak terduga → ulangi giliran dengan mode tanpa AI
        logger.warning("Chat LLM gagal, memakai mode tanpa AI: %s", exc)
        out = _retry_without_ai(ctx, human, on_event, on_token)
    out["reply"] += note
    return out

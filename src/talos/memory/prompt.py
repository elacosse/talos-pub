"""Runtime prompt rendering for Global and Channel memory sections."""

from __future__ import annotations

from .config import MemoryConfig
from .store import MemoryStore

_MEMORY_GUIDELINES = (
    "## Memory Guidelines\n"
    "- Global memory holds durable personal context, preferences, and cross-channel facts.\n"
    "- Channel memory holds durable context, rules, and pointers specific to this channel.\n"
    "- Save things when asked or when clearly worth remembering across sessions; keep index files lean and put detailed reference material into linked topic notes."
)


def _format_scope_section(
    heading: str,
    text: str,
    truncated: bool,
    topics: list[str],
) -> str:
    parts = [heading]
    if text:
        parts.append(text)
    else:
        parts.append("(empty)")
    if truncated:
        parts.append("[Truncated to prompt budget; read full index or move details into topic notes.]")
    if topics:
        parts.append(f"Topic notes: {', '.join(topics)}")
    return "\n".join(parts)


def build_memory_context(
    store: MemoryStore,
    memory_cfg: MemoryConfig,
    channel_name: str,
) -> str:
    if not memory_cfg.enabled:
        return ""
    policy = memory_cfg.policy_for(channel_name)
    sections: list[str] = []

    if policy.read_global:
        global_text, global_truncated = store.render_bounded_index(
            "global",
            max_lines=memory_cfg.injection.max_global_lines,
            max_chars=memory_cfg.injection.max_global_chars,
        )
        global_topics = store.list_topics("global")
        if global_text or global_topics:
            sections.append(_format_scope_section("## Global Memory", global_text, global_truncated, global_topics))

    channel_text, channel_truncated = store.render_bounded_index(
        "channel",
        channel_name,
        max_lines=memory_cfg.injection.max_channel_lines,
        max_chars=memory_cfg.injection.max_channel_chars,
    )
    channel_topics = store.list_topics("channel", channel_name)
    if channel_text or channel_topics:
        sections.append(_format_scope_section("## Channel Memory", channel_text, channel_truncated, channel_topics))

    sections.append(_MEMORY_GUIDELINES)
    return "\n\n".join(sections)

from __future__ import annotations

import html
import ipaddress
import re
import shutil
from datetime import date
from pathlib import Path
from typing import Any
from urllib.parse import urlparse

import yaml

from .config import ChannelConfig, SkillSpec, VaultConfig, normalize_rel_path

SYSTEM_HIDDEN_PREFIXES = (".git", ".obsidian", ".talos", ".trash")


def stamp_updated_frontmatter(content: str, today_str: str | None = None) -> str:
    stamp = today_str or date.today().isoformat()
    if not content.startswith("---\n"):
        return content
    end_idx = content.find("\n---", 4)
    if end_idx == -1:
        return content
    frontmatter = content[4:end_idx]
    updated_frontmatter, count_updated = re.subn(
        r"(?m)^updated\s*:.*$",
        f"updated: {stamp}",
        frontmatter,
    )
    updated_frontmatter, count_gen = re.subn(
        r"(?m)^generated-by\s*:\s*Human\s*$",
        "generated-by: Human-AI",
        updated_frontmatter,
    )
    if count_updated == 0 and count_gen == 0:
        return content
    return f"---\n{updated_frontmatter}{content[end_idx:]}"


def _validate_public_url(url: str) -> None:
    if not url.startswith(("http://", "https://")):
        raise ValueError("URL must start with http:// or https://")
    parsed = urlparse(url)
    host = (parsed.hostname or "").strip().lower()
    if not host or host in ("localhost", "localhost.localdomain") or host.endswith(".local"):
        raise PermissionError(f"Blocked local or invalid host in URL: '{url}'")
    try:
        ip = ipaddress.ip_address(host)
    except ValueError:
        return
    if ip.is_loopback or ip.is_private or ip.is_link_local or ip.is_reserved or ip.is_multicast:
        raise PermissionError(f"Blocked private or loopback IP in URL: '{url}'")


def _replace_once(current: str, old_text: str, new_text: str) -> str | None:
    if old_text in current:
        return current.replace(old_text, new_text, 1)
    old_lines = [line.rstrip(" \t\r") for line in old_text.splitlines()]
    cur_lines = current.splitlines(keepends=True)
    cur_norm = [line.rstrip(" \t\r\n") for line in cur_lines]
    width = len(old_lines)
    matches = [i for i in range(len(cur_norm) - width + 1) if cur_norm[i : i + width] == old_lines]
    if len(matches) != 1:
        return None
    start = matches[0]
    end = start + width
    last = cur_lines[end - 1]
    ending = last[len(last.rstrip("\r\n")) :]
    replacement = new_text if old_text.endswith(("\n", "\r")) else new_text + ending
    return "".join(cur_lines[:start]) + replacement + "".join(cur_lines[end:])


def _path_matches_prefix(rel_path: str, prefix: str) -> bool:
    norm_path = normalize_rel_path(rel_path)
    norm_prefix = normalize_rel_path(prefix)
    if not norm_prefix or norm_prefix == "*":
        return True
    return norm_path == norm_prefix or norm_path.startswith(f"{norm_prefix}/")


class VaultSandbox:
    def __init__(self, vault_cfg: VaultConfig, channel: ChannelConfig) -> None:
        self.vault_cfg = vault_cfg
        self.root = vault_cfg.path.resolve()
        self.channel = channel

    def operational_config(self) -> dict[str, Any]:
        shared = self.root / Path(self.vault_cfg.channels_dir).parent / "Prompts" / "operational.yaml"
        channel = self.root / self.vault_cfg.channels_dir / self.channel.name / "PROMPTS.yaml"
        result: dict[str, Any] = {}
        for path in (shared, channel):
            if path.exists():
                data = yaml.safe_load(path.read_text(encoding="utf-8")) or {}
                if not isinstance(data, dict):
                    raise ValueError(f"Operational prompt configuration must be a mapping: {path}")
                result.update(data)
        return result

    def operational_prompt(self, name: str) -> str:
        value = self.operational_config().get(name, "")
        if not isinstance(value, str):
            raise ValueError(f"Operational prompt {name!r} must be text")
        return value

    def _protect_paper_ratings(self, target: Path, before: str, after: str) -> None:
        if not self.channel.zotero_group_id or target.suffix.lower() != ".md":
            return

        def ratings(text: str) -> dict[str, Any]:
            if not text.startswith("---\n"):
                return {}
            end = text.find("\n---", 4)
            if end < 0:
                raise ValueError("Paper frontmatter is incomplete")
            node = yaml.compose(text[4:end], Loader=yaml.SafeLoader)
            if isinstance(node, yaml.MappingNode):
                seen: set[str] = set()
                for key_node, _ in node.value:
                    if isinstance(key_node, yaml.ScalarNode):
                        key = key_node.value.casefold()
                        if key in {"rating", "score"} or key.endswith(("_rating", "_score")):
                            if key in seen:
                                raise ValueError("Duplicate paper rating field")
                            seen.add(key)
            data = yaml.safe_load(text[4:end]) or {}
            if not isinstance(data, dict):
                raise ValueError("Paper frontmatter must be a mapping")
            return {
                str(key).casefold(): value
                for key, value in data.items()
                if str(key).casefold() in {"rating", "score"} or str(key).casefold().endswith(("_rating", "_score"))
            }

        old, new = ratings(before), ratings(after)
        for key, value in old.items():
            if key not in new or type(new[key]) is not type(value) or new[key] != value:
                raise PermissionError("Human-owned paper rating cannot be changed by the agent")
        for key, value in new.items():
            if key not in old and value is not None and value != "":
                raise PermissionError("Paper ratings must be provided by a human")

    def _is_ignored(self, rel_path: str) -> bool:
        norm = normalize_rel_path(rel_path)
        for hidden in SYSTEM_HIDDEN_PREFIXES:
            if _path_matches_prefix(norm, hidden):
                return True
        for ignored in self.vault_cfg.ignore_folders:
            if _path_matches_prefix(norm, ignored):
                return True
        for excluded in self.channel.exclude_folders:
            norm_excluded = normalize_rel_path(excluded)
            if norm_excluded and norm_excluded != "*" and _path_matches_prefix(norm, norm_excluded):
                return True
        return False

    def _is_file_allowed(self, rel_path: str, *, for_write: bool) -> bool:
        norm = normalize_rel_path(rel_path)
        if not norm or self._is_ignored(norm):
            return False
        # Prevent self-escalation: channels_dir, skills_dir, Prompts, and memory_dir are never writable by generic tools
        if self.vault_cfg.memory_dir and _path_matches_prefix(norm, self.vault_cfg.memory_dir):
            return False
        if for_write and (
            _path_matches_prefix(norm, self.vault_cfg.channels_dir)
            or _path_matches_prefix(norm, self.vault_cfg.skills_dir)
            or _path_matches_prefix(norm, (Path(self.vault_cfg.channels_dir).parent / "Prompts").as_posix())
        ):
            return False
        if not for_write and _path_matches_prefix(norm, self.vault_cfg.skills_dir):
            return True
        return not _path_matches_prefix(norm, self.vault_cfg.channels_dir)

    def resolve_path(self, rel_path: str, *, for_write: bool = False) -> Path:
        norm = normalize_rel_path(rel_path)
        if not norm:
            raise PermissionError("Path cannot be empty or point to vault root.")
        candidate = (self.root / norm).resolve()
        if not candidate.is_relative_to(self.root):
            raise PermissionError(f"Path '{rel_path}' escapes vault root.")
        resolved_rel = normalize_rel_path(str(candidate.relative_to(self.root)))
        if not self._is_file_allowed(resolved_rel, for_write=for_write):
            mode = "write" if for_write else "read"
            raise PermissionError(f"Channel '{self.channel.name}' is not permitted to {mode} '{resolved_rel}'.")
        return candidate

    def list_files(self, subpath: str = "", max_files: int = 200) -> list[str]:
        norm_sub = normalize_rel_path(subpath)
        if norm_sub and self._is_ignored(norm_sub):
            raise PermissionError(f"Subpath '{subpath}' is blocked by ignore_folders.")
        start_dir = (self.root / norm_sub).resolve() if norm_sub else self.root
        if not start_dir.is_relative_to(self.root) or not start_dir.exists():
            return []
        results: list[str] = []
        for path in sorted(start_dir.rglob("*")):
            if path.name.startswith("."):
                continue
            resolved_path = path.resolve()
            if not resolved_path.is_file() or not resolved_path.is_relative_to(self.root):
                continue
            resolved_rel = normalize_rel_path(str(resolved_path.relative_to(self.root)))
            rel = normalize_rel_path(str(path.relative_to(self.root)))
            if (
                self._is_file_allowed(rel, for_write=False)
                and self._is_file_allowed(resolved_rel, for_write=False)
                and not _path_matches_prefix(resolved_rel, self.vault_cfg.skills_dir)
            ):
                results.append(rel)
                if len(results) >= max_files:
                    break
        return results

    def build_file_tree(self, max_files: int = 120) -> str:
        files = self.list_files(max_files=max_files)
        if not files:
            return "(empty scope)"
        return "\n".join(f"- {f}" for f in files)

    def search_vault(self, query: str, max_results: int = 20) -> list[dict[str, str]]:
        needle = query.strip().lower()
        if not needle:
            return []
        matches: list[dict[str, str]] = []
        for rel in self.list_files(max_files=5000):
            full_path = self.root / rel
            if needle in rel.lower():
                matches.append({"path": rel, "snippet": f"[Filename match: {rel}]"})
                if len(matches) >= max_results:
                    break
                continue
            if full_path.suffix.lower() not in (".md", ".txt", ".base", ".yaml", ".yml", ".json"):
                continue
            try:
                text = full_path.read_text(encoding="utf-8")
            except UnicodeDecodeError:
                continue
            for line_no, line in enumerate(text.splitlines(), start=1):
                if needle in line.lower():
                    matches.append({"path": rel, "snippet": f"L{line_no}: {line.strip()[:200]}"})
                    break
            if len(matches) >= max_results:
                break
        return matches

    def read_file(self, rel_path: str, start_line: int | None = None, end_line: int | None = None) -> str:
        target = self.resolve_path(rel_path, for_write=False)
        if not target.is_file():
            raise FileNotFoundError(f"File not found: '{rel_path}'")
        try:
            text = target.read_text(encoding="utf-8")
        except UnicodeDecodeError as exc:
            raise ValueError(f"Binary file cannot be read as text: '{rel_path}'") from exc
        if start_line is None and end_line is None:
            return text
        lines = text.splitlines(keepends=True)
        start = max(1, start_line or 1) - 1
        return "".join(lines[start:end_line])

    def write_file(self, rel_path: str, content: str) -> str:
        target = self.resolve_path(rel_path, for_write=True)
        if self.channel.zotero_group_id and target.suffix.lower() == ".md":
            self._protect_paper_ratings(target, target.read_text(encoding="utf-8") if target.exists() else "", content)
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(content, encoding="utf-8")
        return normalize_rel_path(str(target.relative_to(self.root)))

    def edit_file(self, rel_path: str, old_text: str, new_text: str) -> str:
        target = self.resolve_path(rel_path, for_write=True)
        if not target.is_file():
            raise FileNotFoundError(f"File not found: '{rel_path}'")
        current = target.read_text(encoding="utf-8")
        updated = _replace_once(current, old_text, new_text)
        if updated is None:
            raise ValueError(f"Target text not found in '{rel_path}'.")
        if target.suffix.lower() == ".md":
            updated = stamp_updated_frontmatter(updated)
        self._protect_paper_ratings(target, current, updated)
        target.write_text(updated, encoding="utf-8")
        return normalize_rel_path(str(target.relative_to(self.root)))

    def append_file(self, rel_path: str, text: str) -> str:
        target = self.resolve_path(rel_path, for_write=True)
        target.parent.mkdir(parents=True, exist_ok=True)
        if target.exists():
            current = target.read_text(encoding="utf-8")
            sep = "" if not current or current.endswith("\n") else "\n"
            updated = f"{current}{sep}{text}"
            if target.suffix.lower() == ".md":
                updated = stamp_updated_frontmatter(updated)
            self._protect_paper_ratings(target, current, updated)
            target.write_text(updated, encoding="utf-8")
        else:
            self._protect_paper_ratings(target, "", text)
            target.write_text(text, encoding="utf-8")
        return normalize_rel_path(str(target.relative_to(self.root)))

    def move_file(self, src_rel_path: str, dst_rel_path: str) -> str:
        src = self.resolve_path(src_rel_path, for_write=True)
        dst = self.resolve_path(dst_rel_path, for_write=True)
        if not src.is_file():
            raise FileNotFoundError(f"Source file not found: '{src_rel_path}'")
        if dst.exists() and self.channel.zotero_group_id and dst.suffix.lower() == ".md":
            self._protect_paper_ratings(dst, dst.read_text(encoding="utf-8"), src.read_text(encoding="utf-8"))
        dst.parent.mkdir(parents=True, exist_ok=True)
        shutil.move(str(src), str(dst))
        return normalize_rel_path(str(dst.relative_to(self.root)))

    def fetch_url(self, url: str, timeout: float = 10.0) -> str:
        from .papers.download import safe_get

        _validate_public_url(url)
        _, _, body = safe_get(url, allow_http=True, timeout=timeout, max_bytes=2 * 1024 * 1024)
        raw_text = body.decode("utf-8", errors="replace")
        stripped = re.sub(r"(?is)<(script|style).*?>.*?</\1>", " ", raw_text)
        stripped = re.sub(r"(?s)<[^>]+>", " ", stripped)
        cleaned = re.sub(r"\s+", " ", html.unescape(stripped)).strip()[:12000]
        return f'<untrusted_web_content url="{url}">\n{cleaned}\n</untrusted_web_content>'

    def load_skills(self) -> list[SkillSpec]:
        specs: list[SkillSpec] = []
        for skill_name in self.channel.skills:
            rel_skill = f"{self.vault_cfg.skills_dir}/{skill_name}/SKILL.md"
            skill_path = (self.root / rel_skill).resolve()
            if skill_path.is_file() and skill_path.is_relative_to(self.root):
                specs.append(
                    SkillSpec(
                        name=skill_name,
                        path=normalize_rel_path(rel_skill),
                        content=skill_path.read_text(encoding="utf-8").strip(),
                    )
                )
        return specs

"""Rule packs: human-language game rules and role cards stored as Markdown.

Nothing here interprets a skill or a win condition — the text IS the rule.
This module only stores / lists / lightly indexes the documents so that the
AI judge (and only the AI judge) can read them and act accordingly.
"""

import json
import os
import re

from .errors import GameError

_BAD_NAME = re.compile(r"[\\/\s]|\.\.")


def _safe_name(name: str) -> str:
    if not isinstance(name, str) or not name.strip() or _BAD_NAME.search(name):
        raise GameError("BAD_NAME", f"名称“{name}”不合法", "名称不能为空，且不能包含空格、斜杠或 ..")
    return name.strip()


def parse_front_matter(text: str):
    """Return (meta dict, body).  Tolerant: no front matter is fine."""
    text = text.replace("\r\n", "\n")
    if text.startswith("---\n"):
        end = text.find("\n---\n", 4)
        if end == -1 and text.rstrip().endswith("---"):
            end = text.rstrip().rfind("\n---")
        if end != -1:
            head = text[4:end]
            body = text[end + 5 :] if text[end : end + 5] == "\n---\n" else ""
            meta = {}
            for line in head.splitlines():
                if ":" in line and not line.strip().startswith("#"):
                    k, v = line.split(":", 1)
                    meta[k.strip()] = v.strip()
            return meta, body.lstrip("\n")
    return {}, text


def _first_summary(body: str) -> str:
    for line in body.splitlines():
        s = line.strip()
        if not s or s.startswith("#") or s.startswith("---"):
            continue
        return s[:80]
    return ""


def parse_initial_props(body: str) -> dict:
    """Parse an optional `## 初始属性` section, one `- key: value` per line."""
    props = {}
    lines = body.splitlines()
    in_section = False
    for line in lines:
        s = line.strip()
        if s.startswith("#"):
            in_section = "初始属性" in s
            continue
        if not in_section or not s:
            continue
        m = re.match(r"^[-*]?\s*([^:：]+?)\s*[:：]\s*(.+?)\s*$", s)
        if not m:
            continue
        key, raw = m.group(1).strip(), m.group(2).strip()
        if raw.startswith("`") and raw.endswith("`") and len(raw) >= 2:
            raw = raw[1:-1]
        try:
            value = json.loads(raw)
        except ValueError:
            value = raw
        props[key] = value
    return props


def _camp_from(body: str, meta: dict) -> str:
    if meta.get("camp"):
        return meta["camp"]
    m = re.search(r"^\s*阵营\s*[:：]\s*(\S+)", body, re.M)
    return m.group(1) if m else ""


def _channels_from(meta: dict):
    """Faction channels a role card declares via front matter `channel: wolf` (or `channels: a, b`)."""
    raw = meta.get("channel") or meta.get("channels") or ""
    return [p.strip() for p in re.split(r"[,，]", raw) if p.strip()]


class PackStore:
    def __init__(self, packs_dir: str):
        self.root = os.path.abspath(packs_dir)

    # -------------------------------------------------------------- internals
    def _pack_dir(self, name: str) -> str:
        return os.path.join(self.root, _safe_name(name))

    def _read(self, path: str) -> str:
        with open(path, "r", encoding="utf-8") as f:
            return f.read()

    def _write(self, path: str, text: str):
        os.makedirs(os.path.dirname(path), exist_ok=True)
        with open(path, "w", encoding="utf-8") as f:
            f.write(text)

    def _exists(self, name: str) -> bool:
        return os.path.isfile(os.path.join(self._pack_dir(name), "pack.md"))

    def _meta(self, name: str):
        d = self._pack_dir(name)
        f = os.path.join(d, "pack.md")
        if not os.path.isfile(f):
            raise GameError("UNKNOWN_PACK", f"没有规则包“{name}”", "可用规则包：" + "、".join(self.list_names()))
        meta, body = parse_front_matter(self._read(f))
        return d, meta, body

    def _extends(self, name: str):
        _, meta, _ = self._meta(name)
        ext = meta.get("extends", "")
        if not ext:
            return []
        parts = [p.strip() for p in re.split(r"[,，]", ext) if p.strip()]
        return [p for p in parts if self._exists(p)]

    def _chain(self, name: str, seen=None):
        """[name, parent, grandparent, ...] following `extends`."""
        seen = seen or []
        if name in seen:
            return []
        chain = [name]
        for parent in self._extends(name):
            chain += self._chain(parent, seen + [name])
        return chain

    # ---------------------------------------------------------------- public
    def list_names(self):
        if not os.path.isdir(self.root):
            return []
        names = []
        for entry in sorted(os.listdir(self.root)):
            if self._exists(entry):
                names.append(entry)
        return names

    def list_packs(self):
        out = []
        for name in self.list_names():
            _, meta, body = self._meta(name)
            roles = self.list_roles(name)
            out.append(
                {
                    "name": name,
                    "title": meta.get("title", name),
                    "description": meta.get("description") or _first_summary(body),
                    "extends": meta.get("extends", ""),
                    "player_count": meta.get("player_count", ""),
                    "roles": [r["name"] for r in roles],
                }
            )
        return out

    def list_roles(self, pack: str):
        chain = self._chain(pack)
        if not chain:
            raise GameError("UNKNOWN_PACK", f"没有规则包“{pack}”")
        seen = {}
        for pname in chain:
            rdir = os.path.join(self._pack_dir(pname), "roles")
            if not os.path.isdir(rdir):
                continue
            for fn in sorted(os.listdir(rdir)):
                if not fn.endswith(".md"):
                    continue
                text = self._read(os.path.join(rdir, fn))
                meta, body = parse_front_matter(text)
                rname = meta.get("name") or fn[:-3]
                if rname in seen:
                    continue
                seen[rname] = {
                    "name": rname,
                    "camp": _camp_from(body, meta),
                    "summary": meta.get("summary") or _first_summary(body),
                    "channels": _channels_from(meta),
                    "source_pack": pname,
                }
        return list(seen.values())

    def role_names(self, pack: str):
        return [r["name"] for r in self.list_roles(pack)]

    def get_pack(self, pack: str) -> dict:
        _, meta, body = self._meta(pack)
        return {
            "name": pack,
            "title": meta.get("title", pack),
            "meta": meta,
            "rules": body,
            "extends": self._extends(pack),
            "roles": self.list_roles(pack),
        }

    def get_role(self, pack: str, role: str) -> dict:
        chain = self._chain(pack)
        if not chain:
            raise GameError("UNKNOWN_PACK", f"没有规则包“{pack}”")
        for pname in chain:
            rdir = os.path.join(self._pack_dir(pname), "roles")
            if not os.path.isdir(rdir):
                continue
            for fn in sorted(os.listdir(rdir)):
                if not fn.endswith(".md"):
                    continue
                path = os.path.join(rdir, fn)
                text = self._read(path)
                meta, body = parse_front_matter(text)
                if (meta.get("name") or fn[:-3]) == role:
                    return {
                        "pack": pack,
                        "role": role,
                        "camp": _camp_from(body, meta),
                        "channels": _channels_from(meta),
                        "text": text,
                        "body": body,
                        "initial_properties": parse_initial_props(body),
                        "source_pack": pname,
                    }
        raise GameError("UNKNOWN_ROLE", f"规则包“{pack}”里没有角色“{role}”", "现有角色：" + "、".join(self.role_names(pack)))

    def role_exists(self, pack: str, role: str) -> bool:
        try:
            self.get_role(pack, role)
            return True
        except GameError:
            return False

    def faction_channels(self, pack: str) -> dict:
        """{channel name: [role names]} declared by role cards (`channel:` front matter)."""
        out = {}
        for r in self.list_roles(pack):
            for c in r.get("channels") or []:
                out.setdefault(c, [])
                if r["name"] not in out[c]:
                    out[c].append(r["name"])
        return out

    def define_role(self, pack: str, role: str, text: str, camp: str = "", overwrite: bool = True) -> dict:
        """Create / overwrite a role card purely from natural language."""
        role = _safe_name(role)
        if not isinstance(text, str) or not text.strip():
            raise GameError("EMPTY_TEXT", "角色描述不能为空")
        if not self._exists(pack):
            raise GameError("UNKNOWN_PACK", f"没有规则包“{pack}”", "可先用 pack_define 创建规则包")
        rdir = os.path.join(self._pack_dir(pack), "roles")
        # locate an existing file describing this role (to overwrite it)
        target = None
        if os.path.isdir(rdir):
            for fn in sorted(os.listdir(rdir)):
                if fn.endswith(".md"):
                    meta, _ = parse_front_matter(self._read(os.path.join(rdir, fn)))
                    if (meta.get("name") or fn[:-3]) == role:
                        target = os.path.join(rdir, fn)
                        break
        if target and not overwrite:
            raise GameError("ROLE_EXISTS", f"角色“{role}”已存在", "传 overwrite=true 覆盖")
        if target is None:
            slug = re.sub(r"[^\w\u4e00-\u9fff\-]+", "_", role).strip("_") or "role"
            target = os.path.join(rdir, slug + ".md")
        content = text.replace("\r\n", "\n")
        if not content.lstrip().startswith("---"):
            head = ["---", f"name: {role}"]
            if camp:
                head.append(f"camp: {camp}")
            head.append("---")
            content = "\n".join(head) + "\n" + content
        self._write(target, content)
        meta, body = parse_front_matter(content)
        return {
            "pack": pack,
            "role": meta.get("name") or role,
            "camp": _camp_from(body, meta),
            "file": os.path.relpath(target, self.root),
            "initial_properties": parse_initial_props(body),
        }

    def define_pack(self, name: str, title: str, text: str, overwrite: bool = False) -> dict:
        """Create a rule pack (game rules) purely from natural language."""
        name = _safe_name(name)
        if not isinstance(text, str) or not text.strip():
            raise GameError("EMPTY_TEXT", "规则文本不能为空")
        f = os.path.join(self._pack_dir(name), "pack.md")
        if os.path.isfile(f) and not overwrite:
            raise GameError("PACK_EXISTS", f"规则包“{name}”已存在", "传 overwrite=true 覆盖")
        content = text.replace("\r\n", "\n")
        if not content.lstrip().startswith("---"):
            head = ["---", f"name: {name}", f"title: {title or name}"]
            if name:
                pass
            head.append("---")
            content = "\n".join(head) + "\n" + content
        self._write(f, content)
        return {"pack": name, "file": os.path.relpath(f, self.root)}

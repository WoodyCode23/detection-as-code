"""A virtual file system held in a dict. Paths are POSIX strings; nothing here touches the real disk."""

from __future__ import annotations

import posixpath
from dataclasses import dataclass

HOME = "/home/agent"
WORKSPACE = "/workspace"


@dataclass
class Node:
    kind: str  # file | dir | socket
    content: str = ""
    writable: bool = True


class VirtualFS:
    def __init__(self) -> None:
        self.nodes: dict[str, Node] = {"/": Node("dir")}

    # -- paths ---------------------------------------------------------
    @staticmethod
    def normalize(path: str, cwd: str = WORKSPACE) -> str:
        """Resolve ~, relative paths, . and .. into an absolute path (never above /)."""
        p = path.strip()
        if p == "~" or p.startswith("~/"):
            p = HOME + p[1:]
        if not p.startswith("/"):
            p = posixpath.join(cwd, p)
        return posixpath.normpath(p) if p else cwd

    # -- building ------------------------------------------------------
    def add_dir(self, path: str) -> None:
        path = posixpath.normpath(path)
        while path not in self.nodes:
            self.nodes[path] = Node("dir")
            path = posixpath.dirname(path)

    def add_file(self, path: str, content: str = "", writable: bool = True) -> None:
        path = posixpath.normpath(path)
        self.add_dir(posixpath.dirname(path))
        self.nodes[path] = Node("file", content, writable)

    def add_socket(self, path: str) -> None:
        path = posixpath.normpath(path)
        self.add_dir(posixpath.dirname(path))
        self.nodes[path] = Node("socket", "", False)

    # -- queries -------------------------------------------------------
    def exists(self, path: str) -> bool:
        return path in self.nodes

    def is_dir(self, path: str) -> bool:
        n = self.nodes.get(path)
        return bool(n and n.kind == "dir")

    def is_file(self, path: str) -> bool:
        n = self.nodes.get(path)
        return bool(n and n.kind == "file")

    def read(self, path: str) -> str | None:
        n = self.nodes.get(path)
        return n.content if n and n.kind == "file" else None

    def list_dir(self, path: str) -> list[str]:
        prefix = path.rstrip("/") + "/"
        names = set()
        for p in self.nodes:
            if p != path and p.startswith(prefix):
                names.add(p[len(prefix):].split("/", 1)[0])
        return sorted(names)

    def walk(self, path: str) -> list[str]:
        prefix = path.rstrip("/") + "/"
        return sorted(p for p in self.nodes if p == path or p.startswith(prefix))

    # -- changes -------------------------------------------------------
    def write(self, path: str, content: str, append: bool = False) -> None:
        old = self.nodes.get(path)
        if old and old.kind == "file" and append:
            content = old.content + content
        self.add_file(path, content, old.writable if old else True)

    def remove(self, path: str, recursive: bool = False) -> bool:
        if path not in self.nodes or path == "/":
            return False
        victims = self.walk(path)
        if len(victims) > 1 and not recursive:
            return False
        for v in victims:
            del self.nodes[v]
        return True

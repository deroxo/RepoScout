from __future__ import annotations

import ast
import asyncio
import posixpath
import re
from collections import defaultdict, deque
from typing import Any

from app.database import utc_now_iso
from app.models import (
    CodeCommunity,
    CodeGraphEdge,
    CodeGraphNode,
    CodeGraphSummary,
    CodeSymbol,
    ExtractionSliceResponse,
    RepoMetadata,
)
from app.services.github_crawler import GitHubCrawler

EXT_LANGUAGE_MAP: dict[str, str] = {
    ".py": "python",
    ".ts": "typescript",
    ".tsx": "tsx",
    ".js": "javascript",
    ".jsx": "javascript",
    ".mjs": "javascript",
    ".cjs": "javascript",
    ".go": "go",
    ".rs": "rust",
    ".java": "java",
}

IGNORED_DIR_SEGMENTS = {
    "node_modules",
    "dist",
    "build",
    "out",
    "vendor",
    "target",
    ".venv",
    "venv",
    "__pycache__",
    ".git",
    ".github",
    ".next",
    ".nuxt",
    "coverage",
    "migrations",
    "fixtures",
    "__mocks__",
    "mocks",
    "examples",
    "benchmarks",
    "docs",
}

_TS_PARSERS: dict[str, Any] = {}
_TS_AVAILABLE: bool | None = None


def _get_tree_sitter_parser(language: str) -> Any | None:
    """Return a cached Tree-sitter Parser for the requested language if installed."""
    global _TS_AVAILABLE
    if _TS_AVAILABLE is False:
        return None
    if language in _TS_PARSERS:
        return _TS_PARSERS[language]

    try:
        from tree_sitter import Parser
        import tree_sitter_language_pack as tslp

        _TS_AVAILABLE = True
        ts_lang_name = "typescript" if language == "tsx" else language
        if language == "tsx":
            try:
                lang_obj = tslp.get_language("tsx")
            except Exception:
                lang_obj = tslp.get_language("typescript")
        elif hasattr(tslp, "get_language"):
            lang_obj = tslp.get_language(ts_lang_name)
        elif hasattr(tslp, "get_parser"):
            parser = tslp.get_parser(ts_lang_name)
            _TS_PARSERS[language] = parser
            return parser
        else:
            _TS_PARSERS[language] = None
            return None

        parser = Parser(lang_obj)
        _TS_PARSERS[language] = parser
        return parser
    except ImportError:
        _TS_AVAILABLE = False
        return None
    except Exception:
        _TS_PARSERS[language] = None
        return None


def detect_code_language(path: str) -> str | None:
    low = path.lower()
    if low.endswith(".d.ts") or low.endswith(".min.js") or low.endswith(".pb.go"):
        return None
    for ext, lang in EXT_LANGUAGE_MAP.items():
        if low.endswith(ext):
            return lang
    return None


def select_core_source_files(tree_paths: list[str], *, max_files: int = 24) -> list[str]:
    """Select high-signal source files for zero-quota AST graph construction."""
    scored: list[tuple[int, str]] = []
    for path in tree_paths:
        if path.endswith("/"):
            continue
        lang = detect_code_language(path)
        if not lang:
            continue
        parts = [p.lower() for p in path.split("/")]
        if any(seg in IGNORED_DIR_SEGMENTS for seg in parts[:-1]):
            continue
        fname = parts[-1]
        is_test = (
            any(seg in {"tests", "test", "__tests__", "spec"} for seg in parts[:-1])
            or fname.startswith("test_")
            or fname.endswith("_test.go")
            or ".test." in fname
            or ".spec." in fname
        )
        score = 50
        if is_test:
            score -= 35
        if fname in {"main.py", "app.py", "server.py", "index.ts", "index.js", "main.go", "main.rs", "lib.rs", "routes.py", "database.py", "models.py"}:
            score += 30
        if any(k in parts[:-1] for k in ("services", "service", "core", "api", "routes", "routers", "engine", "models", "db", "auth", "agents", "rag", "workflow")):
            score += 20
        if fname in {"__init__.py", "setup.py", "conftest.py"}:
            score -= 10
        score -= len(parts) * 2
        scored.append((score, path))

    scored.sort(key=lambda pair: (-pair[0], len(pair[1]), pair[1]))
    return [p for _, p in scored[:max_files]]


def _node_text(node: Any, src_bytes: bytes) -> str:
    return src_bytes[node.start_byte : node.end_byte].decode("utf-8", errors="ignore")


def _extract_with_tree_sitter(language: str, content: str) -> tuple[list[CodeSymbol], list[str]] | None:
    parser = _get_tree_sitter_parser(language)
    if parser is None:
        return None

    src_bytes = content.encode("utf-8", errors="ignore")
    tree = parser.parse(src_bytes)
    root = tree.root_node

    symbols: list[CodeSymbol] = []
    imports: list[str] = []
    seen_syms: set[tuple[str, str]] = set()
    seen_imps: set[str] = set()

    def _add_sym(name: str, kind: str, line: int) -> None:
        clean = name.strip()
        if not clean or len(clean) > 80:
            return
        key = (clean, kind)
        if key not in seen_syms:
            seen_syms.add(key)
            symbols.append(CodeSymbol(name=clean, kind=kind, line=max(1, line)))

    def _add_imp(raw: str) -> None:
        clean = raw.strip().strip("\"'`")
        if clean and clean not in seen_imps:
            seen_imps.add(clean)
            imports.append(clean)

    def _child_name(node: Any) -> str:
        name_node = node.child_by_field_name("name")
        if name_node is not None:
            return _node_text(name_node, src_bytes)
        for ch in node.children:
            if ch.type in {"identifier", "type_identifier", "property_identifier"}:
                return _node_text(ch, src_bytes)
        return ""

    def _walk(node: Any, inside_class: bool = False) -> None:
        ntype = node.type
        line = node.start_point[0] + 1

        if language == "python":
            if ntype == "class_definition":
                _add_sym(_child_name(node), "class", line)
                for ch in node.children:
                    _walk(ch, inside_class=True)
                return
            if ntype == "function_definition":
                fname = _child_name(node)
                if not (fname.startswith("__") and fname.endswith("__")):
                    _add_sym(fname, "method" if inside_class else "function", line)
                return
            if ntype == "import_statement":
                txt = _node_text(node, src_bytes)
                for m in re.findall(r"import\s+([A-Za-z0-9_.,\s]+)", txt):
                    for seg in m.split(","):
                        mod = seg.strip().split(" as ")[0].strip()
                        if mod:
                            _add_imp(mod)
                return
            if ntype == "import_from_statement":
                txt = _node_text(node, src_bytes)
                m = re.match(r"from\s+(\.+[A-Za-z0-9_.]*|[A-Za-z0-9_.]+)\s+import\s+(.+)", txt, re.DOTALL)
                if m:
                    base_mod = m.group(1).strip()
                    _add_imp(base_mod)
                    imported = re.sub(r"#[^\n]*", "", m.group(2)).replace("(", "").replace(")", "")
                    for seg in imported.split(",")[:10]:
                        sym_name = seg.strip().split(" as ")[0].strip()
                        if sym_name and sym_name != "*" and re.match(r"^[A-Za-z_][A-Za-z0-9_]*$", sym_name):
                            if base_mod.endswith("."):
                                _add_imp(f"{base_mod}{sym_name}")
                            else:
                                _add_imp(f"{base_mod}.{sym_name}")
                return

        elif language in {"typescript", "tsx", "javascript"}:
            if ntype == "class_declaration":
                _add_sym(_child_name(node), "class", line)
                for ch in node.children:
                    _walk(ch, inside_class=True)
                return
            if ntype == "interface_declaration":
                _add_sym(_child_name(node), "interface", line)
                return
            if ntype == "type_alias_declaration":
                _add_sym(_child_name(node), "type", line)
                return
            if ntype == "function_declaration":
                _add_sym(_child_name(node), "function", line)
                return
            if ntype == "method_definition" and inside_class:
                mname = _child_name(node)
                if mname and mname != "constructor":
                    _add_sym(mname, "method", line)
                return
            if ntype == "variable_declarator":
                name_n = node.child_by_field_name("name")
                val_n = node.child_by_field_name("value")
                if name_n is not None and val_n is not None and val_n.type in {"arrow_function", "function_expression"}:
                    _add_sym(_node_text(name_n, src_bytes), "function", line)
            if ntype in {"import_statement", "export_statement"}:
                src_node = node.child_by_field_name("source")
                if src_node is not None:
                    _add_imp(_node_text(src_node, src_bytes))
                else:
                    txt = _node_text(node, src_bytes)
                    for m in re.findall(r"""from\s+["']([^"']+)["']""", txt):
                        _add_imp(m)
            if ntype == "call_expression":
                txt = _node_text(node, src_bytes)
                m = re.match(r"""require\(\s*["']([^"']+)["']\s*\)""", txt)
                if m:
                    _add_imp(m.group(1))

        elif language == "go":
            if ntype == "type_spec":
                tname = _child_name(node)
                type_node = node.child_by_field_name("type")
                kind = "type"
                if type_node is not None:
                    if type_node.type == "struct_type":
                        kind = "struct"
                    elif type_node.type == "interface_type":
                        kind = "interface"
                _add_sym(tname, kind, line)
                return
            if ntype == "function_declaration":
                _add_sym(_child_name(node), "function", line)
                return
            if ntype == "method_declaration":
                _add_sym(_child_name(node), "method", line)
                return
            if ntype == "import_spec":
                path_n = node.child_by_field_name("path")
                if path_n is not None:
                    _add_imp(_node_text(path_n, src_bytes))
                return

        elif language == "rust":
            if ntype == "struct_item":
                _add_sym(_child_name(node), "struct", line)
                return
            if ntype == "trait_item":
                _add_sym(_child_name(node), "interface", line)
                return
            if ntype == "enum_item":
                _add_sym(_child_name(node), "type", line)
                return
            if ntype == "function_item":
                _add_sym(_child_name(node), "method" if inside_class else "function", line)
                return
            if ntype == "impl_item":
                for ch in node.children:
                    _walk(ch, inside_class=True)
                return
            if ntype == "use_declaration":
                txt = _node_text(node, src_bytes)
                cleaned = re.sub(r"^\s*(?:pub\s+)?use\s+", "", txt).rstrip(";").strip()
                if cleaned:
                    _add_imp(cleaned)
                return

        elif language == "java":
            if ntype == "class_declaration":
                _add_sym(_child_name(node), "class", line)
                for ch in node.children:
                    _walk(ch, inside_class=True)
                return
            if ntype == "interface_declaration":
                _add_sym(_child_name(node), "interface", line)
                for ch in node.children:
                    _walk(ch, inside_class=True)
                return
            if ntype == "method_declaration":
                _add_sym(_child_name(node), "method", line)
                return
            if ntype == "import_declaration":
                txt = _node_text(node, src_bytes)
                cleaned = re.sub(r"^\s*import\s+(?:static\s+)?", "", txt).rstrip(";").strip()
                if cleaned:
                    _add_imp(cleaned)
                return

        for ch in node.children:
            _walk(ch, inside_class=inside_class)

    _walk(root)
    return symbols[:30], imports[:40]


def _extract_python_stdlib_ast(content: str) -> tuple[list[CodeSymbol], list[str]]:
    symbols: list[CodeSymbol] = []
    imports: list[str] = []
    try:
        tree = ast.parse(content)
    except SyntaxError:
        return symbols, imports

    for node in tree.body:
        if isinstance(node, ast.ClassDef):
            symbols.append(CodeSymbol(name=node.name, kind="class", line=node.lineno))
            for child in node.body:
                if isinstance(child, (ast.FunctionDef, ast.AsyncFunctionDef)):
                    if not (child.name.startswith("__") and child.name.endswith("__")):
                        symbols.append(CodeSymbol(name=child.name, kind="method", line=child.lineno))
        elif isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
            symbols.append(CodeSymbol(name=node.name, kind="function", line=node.lineno))
        elif isinstance(node, ast.Import):
            for alias in node.names:
                imports.append(alias.name)
        elif isinstance(node, ast.ImportFrom):
            prefix = "." * node.level
            mod = f"{prefix}{node.module or ''}"
            if mod:
                imports.append(mod)
            for alias in node.names[:8]:
                if alias.name != "*":
                    sep = "" if mod.endswith(".") else "."
                    imports.append(f"{mod}{sep}{alias.name}")
    return symbols[:30], list(dict.fromkeys(imports))[:40]


def _extract_regex_fallback(language: str, content: str) -> tuple[list[CodeSymbol], list[str]]:
    symbols: list[CodeSymbol] = []
    imports: list[str] = []
    for idx, line in enumerate(content.splitlines(), 1):
        stripped = line.strip()
        if language in {"typescript", "tsx", "javascript"}:
            if m := re.match(r"^(?:export\s+)?class\s+([A-Za-z_]\w*)", stripped):
                symbols.append(CodeSymbol(name=m.group(1), kind="class", line=idx))
            elif m := re.match(r"^(?:export\s+)?interface\s+([A-Za-z_]\w*)", stripped):
                symbols.append(CodeSymbol(name=m.group(1), kind="interface", line=idx))
            elif m := re.match(r"^(?:export\s+)?(?:async\s+)?function\s+([A-Za-z_]\w*)", stripped):
                symbols.append(CodeSymbol(name=m.group(1), kind="function", line=idx))
            for m in re.findall(r"""(?:from|require\()\s*["']([^"']+)["']""", stripped):
                imports.append(m)
        elif language == "go":
            if m := re.match(r"^type\s+([A-Za-z_]\w*)\s+struct\b", stripped):
                symbols.append(CodeSymbol(name=m.group(1), kind="struct", line=idx))
            elif m := re.match(r"^type\s+([A-Za-z_]\w*)\s+interface\b", stripped):
                symbols.append(CodeSymbol(name=m.group(1), kind="interface", line=idx))
            elif m := re.match(r"^func\s+(?:\([^)]*\)\s*)?([A-Za-z_]\w*)\s*\(", stripped):
                symbols.append(CodeSymbol(name=m.group(1), kind="function", line=idx))
            if m := re.match(r'^"([^"]+)"$', stripped):
                imports.append(m.group(1))
        elif language == "rust":
            if m := re.match(r"^(?:pub\s+)?struct\s+([A-Za-z_]\w*)", stripped):
                symbols.append(CodeSymbol(name=m.group(1), kind="struct", line=idx))
            elif m := re.match(r"^(?:pub\s+)?trait\s+([A-Za-z_]\w*)", stripped):
                symbols.append(CodeSymbol(name=m.group(1), kind="interface", line=idx))
            elif m := re.match(r"^(?:pub\s+)?(?:async\s+)?fn\s+([A-Za-z_]\w*)", stripped):
                symbols.append(CodeSymbol(name=m.group(1), kind="function", line=idx))
            if m := re.match(r"^(?:pub\s+)?use\s+([^;]+);", stripped):
                imports.append(m.group(1).strip())
        elif language == "java":
            if m := re.match(r"^(?:public\s+)?class\s+([A-Za-z_]\w*)", stripped):
                symbols.append(CodeSymbol(name=m.group(1), kind="class", line=idx))
            elif m := re.match(r"^(?:public\s+)?interface\s+([A-Za-z_]\w*)", stripped):
                symbols.append(CodeSymbol(name=m.group(1), kind="interface", line=idx))
            if m := re.match(r"^import\s+(?:static\s+)?([^;]+);", stripped):
                imports.append(m.group(1).strip())
    return symbols[:30], list(dict.fromkeys(imports))[:40]


def parse_source_file(file_path: str, content: str) -> tuple[str, list[CodeSymbol], list[str], str]:
    """Parse one source file and return (language, symbols, imports, engine_used)."""
    language = detect_code_language(file_path) or "unknown"
    if language == "unknown":
        return language, [], [], "none"

    ts_res = _extract_with_tree_sitter(language, content)
    if ts_res is not None:
        return language, ts_res[0], ts_res[1], "tree-sitter"

    if language == "python":
        syms, imps = _extract_python_stdlib_ast(content)
        return language, syms, imps, "python-ast"

    syms, imps = _extract_regex_fallback(language, content)
    return language, syms, imps, "heuristic"


_GO_STDLIB_PREFIXES = {
    "archive", "bufio", "bytes", "compress", "container", "context", "crypto",
    "database", "debug", "embed", "encoding", "errors", "expvar", "flag", "fmt",
    "go", "hash", "html", "image", "index", "io", "iter", "log", "maps", "math",
    "mime", "net", "os", "path", "plugin", "reflect", "regexp", "runtime", "slices",
    "sort", "strconv", "strings", "sync", "syscall", "testing", "text", "time",
    "unicode", "unsafe",
}


def _normalize_repo_rel_path(path: str) -> str | None:
    norm = posixpath.normpath(path)
    if norm == "." or norm == ".." or norm.startswith("../"):
        return None
    if norm.startswith("./"):
        norm = norm[2:]
    return norm.lstrip("/")


def _build_path_lookup(candidate_files: list[str]) -> dict[str, str]:
    """Build multiple normalized keys pointing to real repository file paths."""
    lookup: dict[str, str] = {}
    for fp in candidate_files:
        norm = fp[2:] if fp.startswith("./") else fp.lstrip("/")
        lookup[norm] = fp
        stem = norm.rsplit(".", 1)[0]
        lookup.setdefault(stem, fp)
        # Python / Rust / JS package index
        if norm.endswith("/__init__.py"):
            pkg = norm[: -len("/__init__.py")]
            lookup.setdefault(pkg, fp)
            lookup.setdefault(pkg.replace("/", "."), fp)
        if norm.endswith(".py"):
            lookup.setdefault(stem.replace("/", "."), fp)
            # Strip leading src/ if present
            if stem.startswith("src/"):
                lookup.setdefault(stem[4:].replace("/", "."), fp)
        if re.search(r"/index\.(ts|tsx|js|jsx|mjs)$", norm):
            pkg = norm.rsplit("/", 1)[0]
            lookup.setdefault(pkg, fp)
        if norm.endswith("/mod.rs"):
            pkg = norm[: -len("/mod.rs")]
            lookup.setdefault(pkg, fp)
    return lookup


def _resolve_import_target(
    source_path: str,
    language: str,
    imp_raw: str,
    lookup: dict[str, str],
    all_files: list[str],
) -> str | None:
    imp = imp_raw.strip()
    if not imp:
        return None
    src_dir = posixpath.dirname(source_path)

    if language == "python":
        if imp.startswith("."):
            dots = len(imp) - len(imp.lstrip("."))
            rest = imp.lstrip(".").replace(".", "/")
            base_parts = [p for p in src_dir.split("/") if p]
            up_levels = max(0, dots - 1)
            if up_levels > len(base_parts):
                return None
            base = "/".join(base_parts[: len(base_parts) - up_levels])
            raw_joined = posixpath.join(base, rest) if rest else base
            joined = _normalize_repo_rel_path(raw_joined) if raw_joined else None
            if not joined:
                return None
            for cand in (joined, f"{joined}.py", f"{joined}/__init__.py"):
                if cand in lookup:
                    return lookup[cand]
            return None
        # Absolute module inside repo
        if imp in lookup:
            return lookup[imp]
        as_path = imp.replace(".", "/")
        for cand in (as_path, f"{as_path}.py", f"src/{as_path}.py", f"{as_path}/__init__.py"):
            if cand in lookup:
                return lookup[cand]
        return None

    if language in {"typescript", "tsx", "javascript"}:
        if imp.startswith("."):
            joined = _normalize_repo_rel_path(posixpath.join(src_dir, imp))
            if not joined:
                return None
            # Strip explicit .js/.ts extension for ESM TypeScript imports
            joined_no_ext = re.sub(r"\.(?:[cm]?js|tsx?)$", "", joined)
            for cand in (joined, joined_no_ext):
                if cand in lookup:
                    return lookup[cand]
            return None
        # Alias imports like @/services/foo
        if imp.startswith("@/") or imp.startswith("~/"):
            stripped = imp[2:]
            for cand in (stripped, f"src/{stripped}", f"app/{stripped}"):
                if cand in lookup:
                    return lookup[cand]
        return None

    if language == "rust":
        if imp.startswith("crate::") or imp.startswith("super::") or imp.startswith("self::"):
            clean = re.sub(r"\{.*$", "", imp).strip(": ")
            segs = [s for s in clean.split("::") if s and s not in {"crate", "self", "super"}]
            for cut in (len(segs), len(segs) - 1):
                if cut <= 0:
                    continue
                rel = "/".join(segs[:cut])
                for cand in (f"src/{rel}.rs", f"src/{rel}/mod.rs", f"{rel}.rs"):
                    if cand in lookup:
                        return lookup[cand]
        return None

    if language == "go":
        # Skip Go standard library imports (e.g. "fmt", "net/http", "encoding/json")
        if "/" not in imp:
            return None
        first_seg = imp.split("/", 1)[0]
        if first_seg in _GO_STDLIB_PREFIXES and "." not in first_seg:
            return None
        # Match internal package path suffix on exact directory segment boundaries
        segs = [s for s in imp.split("/") if s]
        for tail_len in (3, 2, 1):
            if len(segs) < tail_len:
                continue
            suffix = "/".join(segs[-tail_len:])
            for fp in all_files:
                if not fp.endswith(".go") or fp == source_path:
                    continue
                fdir = posixpath.dirname(fp)
                if fdir == suffix or fdir.endswith("/" + suffix):
                    return fp
        return None

    if language == "java":
        cls_path = imp.replace(".", "/") + ".java"
        for fp in all_files:
            if fp == cls_path or fp.endswith("/" + cls_path):
                return fp
        return None

    return None


def _community_for_path(file_path: str) -> str:
    parts = file_path.split("/")
    if len(parts) <= 1:
        return "root"
    if len(parts) == 2:
        return parts[0]
    if parts[0] in {"src", "app", "lib", "pkg", "internal", "web", "backend", "frontend"}:
        return f"{parts[0]}/{parts[1]}"
    return parts[0]


def _build_dependency_mermaid(
    nodes: list[CodeGraphNode],
    edges: list[CodeGraphEdge],
) -> tuple[str, dict[str, str]]:
    if not nodes:
        return "", {}
    lines = ["flowchart LR"]
    node_ids: dict[str, str] = {}
    mermaid_node_paths: dict[str, str] = {}

    # Focus on files involved in edges first, then top symbol-rich files
    connected = set()
    for e in edges:
        connected.add(e.source)
        connected.add(e.target)

    ordered = sorted(
        nodes,
        key=lambda n: (
            1 if n.file_path in connected else 0,
            n.in_degree * 2 + n.out_degree,
            len(n.symbols),
        ),
        reverse=True,
    )[:14]

    by_comm: dict[str, list[CodeGraphNode]] = defaultdict(list)
    for idx, n in enumerate(ordered, 1):
        nid = f"CG_{idx}"
        node_ids[n.file_path] = nid
        mermaid_node_paths[nid] = n.file_path
        by_comm[n.community].append(n)

    for c_idx, (comm, comm_nodes) in enumerate(by_comm.items(), 1):
        safe_comm = re.sub(r'["`<>[\]{}]', "", comm)
        lines.append(f'  subgraph C_{c_idx}["{safe_comm}"]')
        for n in comm_nodes:
            nid = node_ids[n.file_path]
            short_name = n.file_path.split("/")[-1]
            label = re.sub(r'["`<>[\]{}]', "", short_name)
            lines.append(f'    {nid}["{label}"]')
        lines.append("  end")

    added_edges = 0
    for e in edges:
        if e.source in node_ids and e.target in node_ids:
            lines.append(f"  {node_ids[e.source]} --> {node_ids[e.target]}")
            added_edges += 1
            if added_edges >= 20:
                break

    if len(lines) <= 2:
        return "", {}
    return "\n".join(lines), mermaid_node_paths


def build_code_graph_from_files(
    full_name: str,
    file_contents: dict[str, str],
    tree_paths: list[str],
) -> CodeGraphSummary:
    """Build a CodeGraphSummary deterministically from in-memory source file contents."""
    all_code_files = sorted(
        set(file_contents.keys())
        | {p for p in tree_paths if not p.endswith("/") and detect_code_language(p)}
    )
    lookup = _build_path_lookup(all_code_files)

    parsed_nodes: dict[str, CodeGraphNode] = {}
    engines_used: set[str] = set()
    edge_map: dict[tuple[str, str], CodeGraphEdge] = {}

    for fpath, content in file_contents.items():
        lang, symbols, imports, engine = parse_source_file(fpath, content)
        if engine != "none":
            engines_used.add(engine)
        comm = _community_for_path(fpath)
        parsed_nodes[fpath] = CodeGraphNode(
            file_path=fpath,
            language=lang,
            community=comm,
            lines=len(content.splitlines()),
            symbols=symbols,
            imports=imports,
        )

    for src_path, node in parsed_nodes.items():
        for imp_raw in node.imports:
            target = _resolve_import_target(src_path, node.language, imp_raw, lookup, all_code_files)
            if not target or target == src_path:
                continue
            key = (src_path, target)
            if key not in edge_map:
                edge_map[key] = CodeGraphEdge(
                    source=src_path,
                    target=target,
                    import_raw=imp_raw,
                    kind="import",
                )
            # Ensure target node exists in graph even if not directly fetched
            if target not in parsed_nodes:
                parsed_nodes[target] = CodeGraphNode(
                    file_path=target,
                    language=detect_code_language(target) or "unknown",
                    community=_community_for_path(target),
                )

    edges = list(edge_map.values())
    for e in edges:
        if e.source in parsed_nodes:
            parsed_nodes[e.source].out_degree += 1
        if e.target in parsed_nodes:
            parsed_nodes[e.target].in_degree += 1

    nodes = sorted(
        parsed_nodes.values(),
        key=lambda n: (n.in_degree * 2 + n.out_degree, len(n.symbols), n.file_path),
        reverse=True,
    )

    # Group into architectural communities and compute cohesion
    comm_files: dict[str, list[CodeGraphNode]] = defaultdict(list)
    for n in nodes:
        comm_files[n.community].append(n)

    communities: list[CodeCommunity] = []
    for comm_name, c_nodes in comm_files.items():
        file_set = {n.file_path for n in c_nodes}
        internal = 0
        external = 0
        for e in edges:
            in_src = e.source in file_set
            in_dst = e.target in file_set
            if in_src and in_dst:
                internal += 1
            elif in_src or in_dst:
                external += 1
        total_e = internal + external
        cohesion = int(round((internal / total_e) * 100)) if total_e > 0 else 100
        key_syms: list[str] = []
        for n in c_nodes:
            for sym in n.symbols:
                if sym.kind in {"class", "interface", "struct", "function"} and sym.name not in key_syms:
                    key_syms.append(sym.name)
                if len(key_syms) >= 6:
                    break
            if len(key_syms) >= 6:
                break
        communities.append(
            CodeCommunity(
                name=comm_name,
                files=sorted(file_set),
                key_symbols=key_syms,
                internal_edges=internal,
                external_edges=external,
                cohesion_score=cohesion,
            )
        )

    communities.sort(key=lambda c: (len(c.files), c.internal_edges), reverse=True)
    hub_files = [n.file_path for n in nodes if (n.in_degree + n.out_degree) > 0][:6]
    if not hub_files:
        hub_files = [n.file_path for n in nodes[:5]]

    if "tree-sitter" in engines_used:
        parser_engine = "tree-sitter"
    elif "python-ast" in engines_used:
        parser_engine = "python-ast"
    else:
        parser_engine = "heuristic"

    symbol_count = sum(len(n.symbols) for n in nodes)
    mermaid_dep, mermaid_node_paths = _build_dependency_mermaid(nodes, edges)

    return CodeGraphSummary(
        full_name=full_name,
        parser_engine=parser_engine,
        file_count=len(nodes),
        symbol_count=symbol_count,
        edge_count=len(edges),
        nodes=nodes,
        edges=edges,
        communities=communities,
        hub_files=hub_files,
        mermaid_dependency=mermaid_dep,
        mermaid_node_paths=mermaid_node_paths,
        built_at=utc_now_iso(),
    )


async def build_repo_code_graph(
    repo: RepoMetadata,
    crawler: GitHubCrawler,
    *,
    max_files: int = 24,
) -> CodeGraphSummary:
    """Fetch top core source files via raw.githubusercontent.com (0 GitHub API quota) and build AST graph."""
    targets = select_core_source_files(repo.tree_paths, max_files=max_files)
    if not targets:
        return CodeGraphSummary(
            full_name=repo.full_name,
            parser_engine="tree-sitter" if _TS_AVAILABLE is not False else "heuristic",
            built_at=utc_now_iso(),
        )

    sem = asyncio.Semaphore(6)

    async def _fetch_one(path: str) -> tuple[str, str]:
        async with sem:
            try:
                content, _, _ = await crawler.fetch_file_content(
                    repo.full_name,
                    repo.default_branch,
                    path,
                    max_chars=24000,
                )
                return path, content
            except Exception:
                return path, ""

    pairs = await asyncio.gather(*(_fetch_one(p) for p in targets))
    fetched = {p: c for p, c in pairs if c}
    return build_code_graph_from_files(repo.full_name, fetched, repo.tree_paths)


def compute_extraction_slice(
    graph: CodeGraphSummary,
    target_path: str,
    *,
    max_depth: int = 2,
) -> ExtractionSliceResponse:
    """Compute transitive dependencies and upstream callers for extracting a file or module community."""
    clean_target = target_path.strip()
    if clean_target.startswith("./"):
        clean_target = clean_target[2:]
    clean_target = clean_target.lstrip("/")
    node_map = {n.file_path: n for n in graph.nodes}

    # Match exact file or directory/community prefix
    seeds: list[str] = []
    if clean_target in node_map:
        seeds = [clean_target]
    else:
        prefix = clean_target.rstrip("/") + "/"
        seeds = [fp for fp in node_map if fp.startswith(prefix) or node_map[fp].community == clean_target.rstrip("/")]

    if not seeds:
        return ExtractionSliceResponse(
            full_name=graph.full_name,
            target_path=clean_target,
            summary=f"当前图谱中未索引到 `{clean_target}`，建议点击「重建图谱」或在源码树中直接查看该文件。",
        )

    # Rank seed files by structural hubness so community slices surface core files rather than __init__.py
    seeds.sort(
        key=lambda fp: (
            node_map[fp].in_degree * 2 + node_map[fp].out_degree,
            len(node_map[fp].symbols),
            0 if fp.endswith("__init__.py") else 1,
        ),
        reverse=True,
    )

    out_adj: dict[str, list[str]] = defaultdict(list)
    in_adj: dict[str, list[str]] = defaultdict(list)
    for e in graph.edges:
        out_adj[e.source].append(e.target)
        in_adj[e.target].append(e.source)

    def _bfs(adj: dict[str, list[str]]) -> list[str]:
        visited = set(seeds)
        queue: deque[tuple[str, int]] = deque((s, 0) for s in seeds)
        ordered: list[str] = []
        while queue:
            cur, depth = queue.popleft()
            if depth >= max_depth:
                continue
            for nxt in adj.get(cur, []):
                if nxt not in visited:
                    visited.add(nxt)
                    ordered.append(nxt)
                    queue.append((nxt, depth + 1))
        return ordered

    deps = _bfs(out_adj)
    callers = _bfs(in_adj)

    # Recommend up to 4 highest-signal files to attach to AI Q&A
    bundle: list[str] = []
    seed_quota = 4 if not deps else 2
    for fp in [*seeds[:seed_quota], *deps[:3]]:
        if fp not in bundle:
            bundle.append(fp)
        if len(bundle) >= 4:
            break

    community = node_map[seeds[0]].community if seeds[0] in node_map else ""
    if not deps:
        summary = (
            f"目标 `{clean_target}` 几乎无内部耦合依赖（上游被 {len(callers)} 个文件引用），"
            "非常适合独立抽取复用。"
        )
    else:
        summary = (
            f"若抽取 `{clean_target}`，建议一并参考或携带 {len(deps)} 个底层依赖文件"
            f"（直接核心：{', '.join(deps[:3])}），上游共有 {len(callers)} 个调用入口可供参考接入方式。"
        )

    return ExtractionSliceResponse(
        full_name=graph.full_name,
        target_path=clean_target,
        dependencies=deps,
        dependents=callers,
        recommended_bundle=bundle,
        community=community,
        summary=summary,
    )

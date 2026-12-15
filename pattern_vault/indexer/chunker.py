"""
Pattern Vault — Tree-sitter AST chunker.

Parses source files into semantic chunks (functions, classes, methods)
using tree-sitter. Falls back to simple line-based chunking if tree-sitter
grammars aren't available for a language.
"""

import importlib
from fnmatch import fnmatch
from dataclasses import dataclass, field
from pathlib import Path
from typing import Optional

# Language extension mapping
LANG_MAP: dict[str, str] = {
    ".py": "python",
    ".js": "javascript",
    ".jsx": "javascript",
    ".ts": "typescript",
    ".tsx": "typescript",
    ".go": "go",
    ".rs": "rust",
    ".rb": "ruby",
    ".java": "java",
    ".c": "c",
    ".cpp": "cpp",
    ".h": "c",
    ".hpp": "cpp",
    ".cs": "c_sharp",
    ".swift": "swift",
    ".kt": "kotlin",
    ".php": "php",
    ".sh": "bash",
    ".bash": "bash",
}

# Tree-sitter node types to extract per language
SYMBOL_TYPES: dict[str, list[str]] = {
    "python": [
        "function_definition",
        "class_definition",
        "decorated_definition",
    ],
    "javascript": [
        "function_declaration",
        "class_declaration",
        "arrow_function",
        "method_definition",
        "export_statement",
    ],
    "typescript": [
        "function_declaration",
        "class_declaration",
        "arrow_function",
        "method_definition",
        "export_statement",
        "interface_declaration",
        "type_alias_declaration",
    ],
    "go": [
        "function_declaration",
        "method_declaration",
        "type_declaration",
    ],
    "rust": [
        "function_item",
        "impl_item",
        "struct_item",
        "enum_item",
        "trait_item",
    ],
}

# Node types that wrap inner symbols worth splitting out on their own (e.g. a class
# body's methods). Used only when splitting an oversized chunk — normal chunking
# captures these whole, matched against SYMBOL_TYPES above.
CONTAINER_TYPES: dict[str, list[str]] = {
    "python": ["class_definition"],
    "javascript": ["class_declaration", "export_statement"],
    "typescript": ["class_declaration", "export_statement", "interface_declaration"],
}

# Default for languages not explicitly listed
DEFAULT_SYMBOL_TYPES = [
    "function_definition",
    "function_declaration",
    "class_definition",
    "class_declaration",
    "method_definition",
    "method_declaration",
]


@dataclass
class CodeChunk:
    """A semantic chunk of code extracted from a source file."""
    symbol_name: str
    symbol_type: str  # function, class, method, etc.
    code: str
    file_path: str
    language: str
    line_start: int
    line_end: int
    context: str = ""  # imports, decorators, or surrounding context


@dataclass
class FileManifest:
    """Manifest of files discovered in a directory."""
    files: list[dict] = field(default_factory=list)
    total_files: int = 0
    languages: dict[str, int] = field(default_factory=dict)
    skipped: int = 0


# Directories and files to always skip
SKIP_DIRS = {
    "node_modules", ".git", "__pycache__", ".venv", "venv", "env",
    ".env", "dist", "build", ".next", ".nuxt", "target", "vendor",
    ".tox", ".mypy_cache", ".pytest_cache", "coverage", ".coverage",
    ".idea", ".vscode", "egg-info", ".eggs",
}

SKIP_EXTENSIONS = {
    ".pyc", ".pyo", ".o", ".so", ".dylib", ".dll", ".exe",
    ".jpg", ".jpeg", ".png", ".gif", ".svg", ".ico", ".webp",
    ".woff", ".woff2", ".ttf", ".eot",
    ".zip", ".tar", ".gz", ".bz2", ".7z",
    ".lock", ".min.js", ".min.css", ".map",
}

MAX_FILE_SIZE = 500_000  # 500KB — skip huge generated files

# Grammars that live in a differently named package and expose language_<name>()
GRAMMAR_MODULES: dict[str, str] = {
    "typescript": "tree_sitter_typescript",
    "tsx": "tree_sitter_typescript",
}


def scan_directory(root: str | Path) -> FileManifest:
    """Walk a directory and build a manifest of source files."""
    root = Path(root).resolve()
    manifest = FileManifest()

    if not root.exists():
        return manifest

    for path in sorted(root.rglob("*")):
        # Skip directories in SKIP_DIRS
        if any(part in SKIP_DIRS for part in path.parts):
            continue
        if not path.is_file():
            continue
        if path.suffix in SKIP_EXTENSIONS:
            manifest.skipped += 1
            continue
        if path.stat().st_size > MAX_FILE_SIZE:
            manifest.skipped += 1
            continue
        if path.suffix not in LANG_MAP:
            manifest.skipped += 1
            continue

        lang = LANG_MAP[path.suffix]
        rel = str(path.relative_to(root))
        manifest.files.append({
            "path": str(path),
            "relative": rel,
            "language": lang,
            "size": path.stat().st_size,
        })
        manifest.languages[lang] = manifest.languages.get(lang, 0) + 1

    manifest.total_files = len(manifest.files)
    return manifest


def filter_manifest(
    manifest: FileManifest,
    include_languages: list[str] | None = None,
    include_paths: list[str] | None = None,
    exclude_paths: list[str] | None = None,
) -> FileManifest:
    include_language_set = {
        language.strip().lower()
        for language in (include_languages or [])
        if language.strip()
    }
    include_patterns = [pattern.strip() for pattern in (include_paths or []) if pattern.strip()]
    exclude_patterns = [pattern.strip() for pattern in (exclude_paths or []) if pattern.strip()]

    if not include_language_set and not include_patterns and not exclude_patterns:
        return manifest

    filtered_files: list[dict] = []
    filtered_languages: dict[str, int] = {}
    filtered_out = 0

    for file_info in manifest.files:
        relative_path = file_info["relative"].replace("\\", "/")
        language = str(file_info["language"]).lower()

        if include_language_set and language not in include_language_set:
            filtered_out += 1
            continue

        if include_patterns and not any(fnmatch(relative_path, pattern) for pattern in include_patterns):
            filtered_out += 1
            continue

        if exclude_patterns and any(fnmatch(relative_path, pattern) for pattern in exclude_patterns):
            filtered_out += 1
            continue

        filtered_files.append(file_info)
        filtered_languages[file_info["language"]] = filtered_languages.get(file_info["language"], 0) + 1

    return FileManifest(
        files=filtered_files,
        total_files=len(filtered_files),
        languages=filtered_languages,
        skipped=manifest.skipped + filtered_out,
    )


def _get_symbol_name(node, source_bytes: bytes) -> str:
    """Extract the name of a symbol from a tree-sitter node."""
    # Look for a 'name' child or 'identifier' child
    for child in node.children:
        if child.type in ("identifier", "name", "property_identifier"):
            return source_bytes[child.start_byte:child.end_byte].decode("utf-8", errors="replace")
        # For decorated definitions, recurse into the definition
        if child.type in SYMBOL_TYPES.get("python", []):
            return _get_symbol_name(child, source_bytes)
    return f"anonymous_{node.start_point[0]}"


def _try_load_parser(language: str):
    """Try to load a tree-sitter parser for the given language. Returns (Parser, Language) or (None, None)."""
    try:
        from tree_sitter import Language, Parser
        # Try the individual language package first
        lang_module = importlib.import_module(GRAMMAR_MODULES.get(language, f"tree_sitter_{language}"))
        factory = getattr(lang_module, "language", None) or getattr(lang_module, f"language_{language}")
        lang_obj = Language(factory())
        parser = Parser(lang_obj)
        return parser, lang_obj
    except (ImportError, AttributeError, Exception):
        pass

    # Try tree_sitter_languages package (older)
    try:
        from tree_sitter_languages import get_parser
        parser = get_parser(language)
        return parser, None
    except (ImportError, Exception):
        pass

    return None, None


def ast_languages() -> list[str]:
    """LANG_MAP languages with an installed tree-sitter grammar; the rest use blank-line chunks."""
    return sorted(lang for lang in set(LANG_MAP.values()) if _try_load_parser(lang)[0] is not None)


def chunk_file_treesitter(file_path: str | Path, language: str) -> list[CodeChunk]:
    """Chunk a file using tree-sitter AST parsing."""
    file_path = Path(file_path)
    source = file_path.read_bytes()
    source_text = source.decode("utf-8", errors="replace")

    # .tsx needs the tsx grammar; SYMBOL_TYPES stay keyed by "typescript"
    grammar = "tsx" if file_path.suffix == ".tsx" else language
    parser, _lang = _try_load_parser(grammar)
    if parser is None:
        return chunk_file_simple(file_path, language)

    tree = parser.parse(source)
    symbol_types = SYMBOL_TYPES.get(language, DEFAULT_SYMBOL_TYPES)

    chunks: list[CodeChunk] = []
    _extract_nodes(tree.root_node, source, source_text, str(file_path), language, symbol_types, chunks)
    return chunks


def _extract_nodes(
    node, source_bytes: bytes, source_text: str,
    file_path: str, language: str, symbol_types: list[str],
    chunks: list[CodeChunk],
):
    """Extract symbol nodes from the AST in source order.

    Uses an explicit stack: deeply nested files (e.g. generated C headers) exceed
    Python's recursion limit.
    """
    stack = [node]
    while stack:
        node = stack.pop()
        if node.type in symbol_types:
            code = source_bytes[node.start_byte:node.end_byte].decode("utf-8", errors="replace")
            name = _get_symbol_name(node, source_bytes)
            symbol_type = node.type.replace("_definition", "").replace("_declaration", "").replace("_item", "")

            chunks.append(CodeChunk(
                symbol_name=name,
                symbol_type=symbol_type,
                code=code,
                file_path=file_path,
                language=language,
                line_start=node.start_point[0] + 1,
                line_end=node.end_point[0] + 1,
            ))
            # Don't descend into symbols — we capture top-level symbols
            # and their full body (which includes nested defs)
            continue

        # Reversed so the first child is popped first, keeping source order
        stack.extend(reversed(node.children))


def chunk_file_simple(file_path: str | Path, language: str) -> list[CodeChunk]:
    """Fallback: chunk by blank-line-separated blocks."""
    file_path = Path(file_path)
    source = file_path.read_text(errors="replace")
    lines = source.split("\n")

    chunks: list[CodeChunk] = []
    block_lines: list[str] = []
    block_start = 1

    for i, line in enumerate(lines, start=1):
        if line.strip() == "" and block_lines:
            code = "\n".join(block_lines)
            if len(code.strip()) > 20:  # Skip trivial blocks
                chunks.append(CodeChunk(
                    symbol_name=f"block_{block_start}",
                    symbol_type="block",
                    code=code,
                    file_path=str(file_path),
                    language=language,
                    line_start=block_start,
                    line_end=i - 1,
                ))
            block_lines = []
            block_start = i + 1
        else:
            block_lines.append(line)

    # Don't forget the last block
    if block_lines:
        code = "\n".join(block_lines)
        if len(code.strip()) > 20:
            chunks.append(CodeChunk(
                symbol_name=f"block_{block_start}",
                symbol_type="block",
                code=code,
                file_path=str(file_path),
                language=language,
                line_start=block_start,
                line_end=len(lines),
            ))

    return chunks


def split_oversized_chunk(chunk: CodeChunk, max_chars: int) -> list[CodeChunk]:
    """
    Split a chunk whose code exceeds max_chars into pieces that fit.

    Tries inner AST symbols first (e.g. the methods of an oversized class),
    then blank-line blocks, then raw line count. Every piece keeps accurate
    line_start/line_end and no line is lost, duplicated, or cut mid-line. A
    piece that still exceeds max_chars after all three strategies (e.g. one
    enormous single line) is returned as-is — the caller is expected to count
    and drop it rather than cut mid-line.
    """
    if len(chunk.code) <= max_chars:
        return [chunk]

    pieces = _split_by_ast_symbols(chunk)
    if len(pieces) <= 1:
        pieces = _split_by_blank_lines(chunk)
    if len(pieces) <= 1:
        pieces = _split_by_line_count(chunk, max_chars)

    result: list[CodeChunk] = []
    for piece in pieces:
        if len(piece.code) <= max_chars:
            result.append(piece)
        else:
            # A method or blank-line block that's itself still oversized — slice it by
            # line count. If even that can't shrink it (one huge line), it comes back
            # unchanged and the caller counts it as oversized.
            result.extend(_split_by_line_count(piece, max_chars))
    return result


def _split_by_ast_symbols(chunk: CodeChunk) -> list[CodeChunk]:
    """Try to split a chunk at its inner AST symbols (e.g. the methods of a class).

    Parses chunk.code on its own and looks for symbol nodes nested inside
    container nodes (CONTAINER_TYPES). Returns [chunk] unchanged if no parser is
    available or no more than one inner symbol is found (nothing to split).
    """
    grammar = "tsx" if Path(chunk.file_path).suffix == ".tsx" else chunk.language
    parser, _lang = _try_load_parser(grammar)
    if parser is None:
        return [chunk]

    source_bytes = chunk.code.encode("utf-8")
    try:
        tree = parser.parse(source_bytes)
    except Exception:
        return [chunk]

    symbol_types = SYMBOL_TYPES.get(chunk.language, DEFAULT_SYMBOL_TYPES)
    container_types = CONTAINER_TYPES.get(chunk.language, [])
    nodes = []

    def visit(node):
        if node.type in container_types:
            for child in node.children:
                visit(child)
            return
        if node.type in symbol_types:
            nodes.append(node)
            return
        for child in node.children:
            visit(child)

    visit(tree.root_node)

    if len(nodes) <= 1:
        return [chunk]

    pieces: list[CodeChunk] = []
    for node in nodes:
        name = _get_symbol_name(node, source_bytes)
        symbol_type = node.type.replace("_definition", "").replace("_declaration", "").replace("_item", "")
        code = source_bytes[node.start_byte:node.end_byte].decode("utf-8", errors="replace")
        pieces.append(CodeChunk(
            symbol_name=f"{chunk.symbol_name}.{name}",
            symbol_type=symbol_type,
            code=code,
            file_path=chunk.file_path,
            language=chunk.language,
            line_start=chunk.line_start + node.start_point[0],
            line_end=chunk.line_start + node.end_point[0],
        ))
    return pieces


def _split_by_blank_lines(chunk: CodeChunk) -> list[CodeChunk]:
    """Split a chunk's code into blocks that each end on a blank line.

    Unlike chunk_file_simple, no block is dropped as trivial — every line must
    survive the split.
    """
    lines = chunk.code.split("\n")
    pieces: list[CodeChunk] = []
    block_start = 0

    for offset, line in enumerate(lines):
        if line.strip() == "" and offset > block_start:
            pieces.append(_make_split_piece(chunk, lines[block_start:offset + 1], block_start, offset))
            block_start = offset + 1

    if block_start <= len(lines) - 1:
        pieces.append(_make_split_piece(chunk, lines[block_start:], block_start, len(lines) - 1))

    return pieces or [chunk]


def _split_by_line_count(chunk: CodeChunk, max_chars: int) -> list[CodeChunk]:
    """Split a chunk's code into consecutive line groups that each fit under max_chars.

    A single line longer than max_chars on its own becomes its own (still
    oversized) piece — lines are never cut mid-line.
    """
    lines = chunk.code.split("\n")
    pieces: list[CodeChunk] = []
    block_start = 0
    current: list[str] = []

    for offset, line in enumerate(lines):
        candidate = current + [line]
        if current and len("\n".join(candidate)) > max_chars:
            pieces.append(_make_split_piece(chunk, current, block_start, offset - 1))
            current = [line]
            block_start = offset
        else:
            current = candidate

    if current:
        pieces.append(_make_split_piece(chunk, current, block_start, len(lines) - 1))

    return pieces


def _make_split_piece(chunk: CodeChunk, lines_slice: list[str], start_offset: int, end_offset: int) -> CodeChunk:
    """Build a CodeChunk for a slice of chunk.code, with absolute line numbers."""
    return CodeChunk(
        symbol_name=f"{chunk.symbol_name}_L{chunk.line_start + start_offset}",
        symbol_type=chunk.symbol_type,
        code="\n".join(lines_slice),
        file_path=chunk.file_path,
        language=chunk.language,
        line_start=chunk.line_start + start_offset,
        line_end=chunk.line_start + end_offset,
    )


def chunk_file(file_path: str | Path, language: Optional[str] = None) -> list[CodeChunk]:
    """Main entry point: chunk a file, auto-detecting language if needed."""
    file_path = Path(file_path)
    if language is None:
        language = LANG_MAP.get(file_path.suffix, "unknown")
    if language == "unknown":
        return chunk_file_simple(file_path, language)
    return chunk_file_treesitter(file_path, language)

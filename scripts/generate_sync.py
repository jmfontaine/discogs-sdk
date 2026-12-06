#!/usr/bin/env python3
"""Generate sync client code from the async source of truth.

Usage:
    just generate-sync   # write src/discogs_sdk/_sync/ and models/_lazy_fields.py
    just sync-check      # --check: exit 1 when either differs from what this
                         # script would write, writing nothing

The async code under src/discogs_sdk/_async/ is the single source of truth.
This script uses an AST-based transformer to produce the sync equivalent
under src/discogs_sdk/_sync/.

Branch directives:
    if True:  # ASYNC          — with else: splice in the else body only
    if True:  # ASYNC          — without else: remove entirely

The ``# ASYNC`` comment must sit on the ``if True:`` line itself. Any other
``if True:`` under _async/ is an error, and so is a directive without else
that is the only statement in the body of a function, class or other compound
statement, since removing it would leave that body empty (an ``else`` emptied
this way just disappears). Generation fails before anything is written, so a
failed run leaves src/discogs_sdk/_sync/ as it was.

Strings: runtime string literals are copied verbatim, except the entries of
``__all__`` (NAME_MAP on an exact match) and the exact literals listed in
REPR_RENAMES inside a ``__repr__``. Docstrings get NAME_MAP on whole words,
their code samples are rewritten to sync syntax, and a few fixed phrases are
reworded (DOC_CODE_REWRITES, DOC_PROSE_REWRITES). A docstring that still
mentions ``async def``, ``async with``, ``async for`` or ``await`` after that
is an error: word it so it holds for both clients. Where the
clients need different prose, follow the docstring with an ASYNC directive
whose else branch is a single string: the sync code gets that string as its
docstring instead, reworded and checked the same way. Such a directive
anywhere else is an error.
"""

from __future__ import annotations

import argparse
import ast
import copy
import filecmp
import re
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path
from typing import NoReturn

import ast_comments

ROOT = Path(__file__).resolve().parent.parent
SRC = ROOT / "src" / "discogs_sdk" / "_async"
DST = ROOT / "src" / "discogs_sdk" / "_sync"

HEADER = (
    "# This file is auto-generated from the async version.\n"
    "# Do not edit directly — edit the corresponding file in _async/ instead.\n"
)

NAME_MAP: dict[str, str] = {
    "__aenter__": "__enter__",
    "__aexit__": "__exit__",
    "__aiter__": "__iter__",
    "__anext__": "__next__",
    "aclose": "close",
    "AsyncAPIResource": "SyncAPIResource",
    "AsyncClient": "Client",
    "asynccontextmanager": "contextmanager",
    "AsyncDiscogs": "Discogs",
    "AsyncGenerator": "Generator",
    "AsyncIterator": "Iterator",
    "AsyncLazyResource": "LazyResource",
    "AsyncPage": "SyncPage",
    "StopAsyncIteration": "StopIteration",
}

MODELS = ROOT / "src" / "discogs_sdk" / "models"
FIELDS_MODULE = MODELS / "_lazy_fields.py"
FIELDS_IMPORT = "discogs_sdk.models._lazy_fields"
# Base class of every proxied model. Its public members (``raw``) reach every
# mixin through a shared base mixin.
BASE_MODEL = "SDKModel"

FIELDS_HEADER = '''# This file is auto-generated from the model definitions.
# Do not edit directly — edit the models in discogs_sdk/models/ instead.
"""Declared members of every model reachable through a lazy proxy.

A sync proxy resolves on attribute access, so consumers read model members
straight off the proxy. These mixins declare those members — and only those —
so a misspelled name is a static error rather than a dynamic ``Any``.

Everything is declared under ``TYPE_CHECKING``: at runtime the classes are
empty, which leaves the proxy's ``__getattr__`` free to resolve and delegate.
"""

from __future__ import annotations

from typing import TYPE_CHECKING
'''


_SCOPES = (ast.ClassDef, ast.FunctionDef, ast.AsyncFunctionDef)


def _display(path: Path) -> str:
    """Return *path* relative to the repository root when it lies inside it."""
    try:
        return str(path.relative_to(ROOT))
    except ValueError:
        return str(path)


def _fail(path: str, line: int, scope: list[str], message: str) -> NoReturn:
    where = ".".join(scope) or "<module>"
    print(f"ERROR: {path}:{line}: in {where}: {message}", file=sys.stderr)
    sys.exit(1)


def _is_async_branch(node: ast.If) -> bool:
    """Return True if ``node`` is ``if True:  # ASYNC``."""
    if not (isinstance(node.test, ast.Constant) and node.test.value is True):
        return False
    # ast_comments inserts Comment nodes with inline=True for trailing comments.
    # The ``# ASYNC`` comment ends up as the first item in the body.
    if node.body and isinstance(node.body[0], ast_comments.Comment):
        return node.body[0].inline and "ASYNC" in node.body[0].value
    return False


def _check_directives(node: ast.AST, path: str, scope: list[str]) -> None:
    """Fail on every ``if True:`` under *node* that is not an ASYNC directive.

    Covers the async-only branches too, although the generator drops them.
    """
    for child in ast.iter_child_nodes(node):
        if (
            isinstance(child, ast.If)
            and isinstance(child.test, ast.Constant)
            and child.test.value is True
            and not _is_async_branch(child)
        ):
            _fail(
                path,
                child.lineno,
                scope,
                "`if True:` is not an ASYNC directive; put `# ASYNC` on the "
                "`if True:` line",
            )
        inner = [*scope, child.name] if isinstance(child, _SCOPES) else scope
        _check_directives(child, path, inner)


def _has_statement(values: list[ast.AST]) -> bool:
    """Return True if *values* holds a statement (comments do not count)."""
    return any(isinstance(value, ast.stmt) for value in values)


def _needs_statement(node: ast.AST, field: str) -> bool:
    """Return True if *field* of *node* must keep a statement to stay valid.

    An emptied ``else`` just disappears, but a body cannot, and neither can the
    ``finally`` of a ``try`` without ``except`` clauses. A module may be empty.
    """
    if isinstance(node, ast.Module):
        return False
    if field == "body":
        return True
    return field == "finalbody" and not getattr(node, "handlers", None)


# Runtime strings are copied verbatim. The exceptions are the entries of
# ``__all__``, renamed on an exact NAME_MAP match, and these exact literals
# inside a ``__repr__``: the lazy proxy's repr names its class, which is renamed.
REPR_RENAMES = {"<AsyncLazyResource ": "<LazyResource "}

# Docstrings are shared by both clients. Their code (literal blocks, doctest
# lines and ``inline literals``) is rewritten to the sync form, and these fixed
# phrases are reworded everywhere; NAME_MAP applies to whole words only. A
# docstring that still reads as async afterwards is an error; the check works on
# words, so prose wrapped across lines or ending a sentence is caught too.
DOC_CODE_REWRITES = (
    ("async def ", "def "),
    ("async with ", "with "),
    ("async for ", "for "),
    ("await ", ""),
)
DOC_PROSE_REWRITES = (
    ("Async client", "Client"),
    # Ahead of "an async ", so that "an async iterator" reads "an iterator".
    ("async iterator", "iterator"),
    ("An async ", "A "),
    ("an async ", "a "),
)

_NAME_WORDS = re.compile(r"\b(?:" + "|".join(map(re.escape, NAME_MAP)) + r")\b")
_DOC_ASYNC_LEFTOVER = re.compile(r"\basync\s+(?:def|with|for)\b|\bawait\b")
_INLINE_LITERAL = re.compile(r"``[^`]+``")


def _rename_words(text: str) -> str:
    """Apply NAME_MAP to the whole-word matches in *text*."""
    return _NAME_WORDS.sub(lambda match: NAME_MAP[match.group()], text)


def _sync_code(code: str) -> str:
    for old, new in DOC_CODE_REWRITES:
        code = code.replace(old, new)
    return code


def _sync_docstring(doc: str) -> str:
    """Return *doc* reworded for the sync client."""
    lines = doc.split("\n")
    # The first line starts right after the quotes: give it the others' margin.
    margin = min(
        (len(line) - len(line.lstrip()) for line in lines[1:] if line.strip()),
        default=0,
    )
    # Indent of the paragraph that opened the current literal block, if any.
    block_indent: int | None = None
    synced: list[str] = []
    for number, line in enumerate(lines):
        stripped = line.lstrip()
        indent = margin if number == 0 else len(line) - len(stripped)
        if block_indent is not None and stripped and indent <= block_indent:
            block_indent = None
        if block_indent is not None or stripped.startswith((">>> ", "... ")):
            line = _sync_code(line)
        else:
            line = _INLINE_LITERAL.sub(lambda match: _sync_code(match.group()), line)
            if stripped.endswith("::"):
                block_indent = indent
        synced.append(line)
    text = "\n".join(synced)
    for old, new in DOC_PROSE_REWRITES:
        text = text.replace(old, new)
    return _rename_words(text)


def _docstring_of(statement: ast.AST) -> ast.Constant | None:
    """Return the string constant if *statement* is a bare string expression."""
    if (
        isinstance(statement, ast.Expr)
        and isinstance(statement.value, ast.Constant)
        and isinstance(statement.value.value, str)
    ):
        return statement.value
    return None


def _replacement_docstring_of(statement: ast.AST) -> ast.Constant | None:
    """Return the sync docstring if *statement* is an ASYNC directive holding one.

    That is a directive whose else branch is a single string expression.
    """
    if not (isinstance(statement, ast.If) and _is_async_branch(statement)):
        return None
    branch = [s for s in statement.orelse if not isinstance(s, ast_comments.Comment)]
    return _docstring_of(branch[0]) if len(branch) == 1 else None


def _lazy_model_of(node: ast.ClassDef) -> str | None:
    """Return the model name ``M`` if *node* subclasses ``AsyncLazyResource[M]``."""
    for base in node.bases:
        if (
            isinstance(base, ast.Subscript)
            and isinstance(base.value, ast.Name)
            and base.value.id in ("AsyncLazyResource", "LazyResource")
            and isinstance(base.slice, ast.Name)
        ):
            return base.slice.id
    return None


def _proxied_models() -> list[str]:
    """Every model a lazy proxy resolves to, read from the async source."""
    found: set[str] = set()
    for src_file in sorted(SRC.rglob("*.py")):
        for node in ast.walk(ast.parse(src_file.read_text())):
            if isinstance(node, ast.ClassDef) and (model := _lazy_model_of(node)):
                found.add(model)
    return sorted(found)


def _model_declarations() -> tuple[
    dict[str, list[str]], dict[str, str], dict[str, list[str]]
]:
    """Return each model's declared members, a symbol -> module index, and bases.

    Members are rendered from the model source, so the model definition stays the
    single source of truth: annotated fields keep their annotation, and properties
    and dunder methods keep their signature with an elided body. Only the class's
    own body is read; inherited members are not.

    The index maps every name a model module defines to that module, and every
    name it imports (``Any``, ``Mapping``) to where it imports it from; a
    definition wins over an import of the same name.
    """
    members: dict[str, list[str]] = {}
    symbols: dict[str, str] = {}
    imported: dict[str, str] = {}
    bases: dict[str, list[str]] = {}
    for model_file in sorted(MODELS.glob("*.py")):
        if model_file == FIELDS_MODULE:
            continue
        module = f"discogs_sdk.models.{model_file.stem}"
        tree = ast.parse(model_file.read_text())
        for node in ast.walk(tree):
            if (
                isinstance(node, ast.ImportFrom)
                and node.module
                and node.module != "__future__"
                and not node.level
            ):
                for alias in node.names:
                    imported.setdefault(alias.asname or alias.name, node.module)
        for node in tree.body:
            if isinstance(node, ast.Assign):
                for target in node.targets:
                    if isinstance(target, ast.Name):
                        symbols[target.id] = module
                continue
            if not isinstance(node, ast.ClassDef):
                continue
            symbols[node.name] = module
            bases[node.name] = [ast.unparse(base) for base in node.bases]
            rendered: list[str] = []
            for stmt in node.body:
                if isinstance(stmt, ast.AnnAssign) and isinstance(
                    stmt.target, ast.Name
                ):
                    rendered.append(f"{stmt.target.id}: {ast.unparse(stmt.annotation)}")
                elif isinstance(stmt, ast.FunctionDef):
                    stub = copy.deepcopy(stmt)
                    stub.body = [ast.Expr(value=ast.Constant(value=...))]
                    rendered.append(ast.unparse(stub))
            members[node.name] = rendered
    for name, source in imported.items():
        symbols.setdefault(name, source)
    return members, symbols, bases


def _referenced_names(declaration: str) -> set[str]:
    """Names a rendered member's annotations and signature refer to.

    The member's own name is left out, so a field that shares a name with an
    imported symbol never pulls that symbol into the generated imports.
    """
    node = ast.parse(declaration).body[0]
    if isinstance(node, ast.AnnAssign):
        roots: list[ast.AST] = [node.annotation]
    elif isinstance(node, ast.FunctionDef):
        roots = [*node.decorator_list, node.args]
        if node.returns:
            roots.append(node.returns)
    else:
        return set()
    return {
        name.id
        for root in roots
        for name in ast.walk(root)
        if isinstance(name, ast.Name)
    }


def _is_public_member(declaration: str) -> bool:
    """Whether a rendered base-model member is part of the consumer surface.

    Private names (validators, the ``_raw`` slot) and ``ClassVar`` settings such
    as ``model_config`` are pydantic machinery, not data a consumer reads.
    """
    node = ast.parse(declaration).body[0]
    if isinstance(node, ast.AnnAssign) and isinstance(node.target, ast.Name):
        name = node.target.id
        if ast.unparse(node.annotation).startswith("ClassVar"):
            return False
    elif isinstance(node, ast.FunctionDef):
        name = node.name
    else:
        return False
    return not name.startswith("_")


def _is_private_member(declaration: str) -> bool:
    """Whether a rendered member is private pydantic machinery, such as a validator.

    Dunder methods (``__getitem__``) are part of the consumer surface.
    """
    node = ast.parse(declaration).body[0]
    if isinstance(node, ast.AnnAssign) and isinstance(node.target, ast.Name):
        name = node.target.id
    elif isinstance(node, ast.FunctionDef):
        name = node.name
    else:
        return False
    return name.startswith("_") and not (name.startswith("__") and name.endswith("__"))


def _mixin_block(model: str, declarations: list[str], base: str | None) -> str:
    """Render the ``TYPE_CHECKING``-only mixin declaring *model*'s members."""
    body = (
        "\n".join(
            f"        {line}" for decl in declarations for line in decl.splitlines()
        )
        or "        pass"
    )
    bases = f"({base})" if base else ""
    return (
        f"class {model}Fields{bases}:\n"
        f'    """Members of :class:`{model}`."""\n\n'
        f"    if TYPE_CHECKING:\n{body}\n"
    )


def _render_field_mixins() -> str:
    """Render the member-declaration module from the model definitions."""
    members, symbols, bases = _model_declarations()
    base_declarations = [
        decl for decl in members[BASE_MODEL] if _is_public_member(decl)
    ]
    blocks = [_mixin_block(BASE_MODEL, base_declarations, None)]
    declared = list(base_declarations)
    for model in _proxied_models():
        if model not in members:
            print(
                f"ERROR: no model named {model} in {MODELS.relative_to(ROOT)}",
                file=sys.stderr,
            )
            sys.exit(1)
        # The mixin renders the model's own body only, so it would silently miss
        # members inherited from another model.
        if other := [base for base in bases[model] if base != BASE_MODEL]:
            print(
                f"ERROR: proxied model {model} ({symbols[model]}) derives from "
                f"{', '.join(other)}; its field mixin would lack the inherited "
                f"members. Derive it from {BASE_MODEL} only.",
                file=sys.stderr,
            )
            sys.exit(1)
        own = [decl for decl in members[model] if not _is_private_member(decl)]
        declared.extend(own)
        blocks.append(_mixin_block(model, own, f"{BASE_MODEL}Fields"))

    needed = {name for decl in declared for name in _referenced_names(decl)}
    imports = sorted({(symbols[name], name) for name in needed if name in symbols})
    import_block = "\n".join(
        f"    from {module} import {name}" for module, name in imports
    )
    header = FIELDS_HEADER
    if import_block:
        header += f"\nif TYPE_CHECKING:\n{import_block}\n"
    return header + "\n\n" + "\n\n".join(blocks)


class AsyncToSyncTransformer(ast.NodeTransformer):
    """Convert async Python AST to sync Python AST."""

    def __init__(self, path: str = "<string>") -> None:
        # Models whose field declarations the generated module must import.
        self.field_mixins: list[str] = []
        self._path = path
        self._scope: list[str] = []
        # Lines of the ASYNC directives without else removed so far.
        self._removed: list[int] = []

    def generic_visit(self, node: ast.AST) -> ast.AST:
        # ast.NodeTransformer.generic_visit, plus scope tracking, docstring
        # rewording and a check that removing a directive never empties a block.
        depth = len(self._scope)
        if isinstance(node, _SCOPES):
            self._scope.append(node.name)
        if isinstance(node, (ast.Module, *_SCOPES)):
            self._sync_docstring_of(node)
        for field, old_value in ast.iter_fields(node):
            if isinstance(old_value, list):
                removed = len(self._removed)
                had_code = _has_statement(old_value)
                new_values: list[object] = []
                for value in old_value:
                    # Non-node entries (the None in ``kw_defaults``) stay as they are.
                    if not isinstance(value, ast.AST):
                        new_values.append(value)
                        continue
                    visited = self.visit(value)
                    if isinstance(visited, list):
                        new_values.extend(visited)
                    elif visited is not None:
                        new_values.append(visited)
                old_value[:] = new_values
                if (
                    had_code
                    and _needs_statement(node, field)
                    and not _has_statement(old_value)
                ):
                    _fail(
                        self._path,
                        self._removed[removed],
                        self._scope,
                        "ASYNC directive without else is the only statement of "
                        "its body, and removing it would leave the body empty; "
                        "add an else branch with the sync code",
                    )
            elif isinstance(old_value, ast.AST):
                setattr(node, field, self.visit(old_value))
        del self._scope[depth:]
        return node

    def _sync_docstring_of(
        self, node: ast.Module | ast.ClassDef | ast.FunctionDef | ast.AsyncFunctionDef
    ) -> None:
        statements = [s for s in node.body if not isinstance(s, ast_comments.Comment)]
        docstring = _docstring_of(statements[0]) if statements else None
        if docstring is None:
            return
        source = docstring
        if len(statements) > 1 and (
            replacement := _replacement_docstring_of(statements[1])
        ):
            # The directive's else holds the sync docstring: it takes the place
            # of the async one instead of following it as a stray string.
            node.body.remove(statements[1])
            source = replacement
        text = source.value
        assert isinstance(text, str)  # _docstring_of returns string constants only
        doc = _sync_docstring(text)
        if leftover := _DOC_ASYNC_LEFTOVER.search(doc):
            _fail(
                self._path,
                source.lineno + doc.count("\n", 0, leftover.start()),
                self._scope,
                f"docstring still reads as async ({leftover.group()!r}); "
                "word it so that it holds for the sync client too",
            )
        docstring.value = doc

    def visit_Assign(self, node: ast.Assign) -> ast.Assign:
        self.generic_visit(node)
        exports = any(
            isinstance(target, ast.Name) and target.id == "__all__"
            for target in node.targets
        )
        if exports and isinstance(node.value, (ast.List, ast.Tuple)):
            for entry in node.value.elts:
                if isinstance(entry, ast.Constant) and isinstance(entry.value, str):
                    entry.value = NAME_MAP.get(entry.value, entry.value)
        return node

    def visit_AsyncFor(self, node: ast.AsyncFor) -> ast.For:
        self.generic_visit(node)
        new_node = ast.For(
            target=node.target,
            iter=node.iter,
            body=node.body,
            orelse=node.orelse,
            type_comment=getattr(node, "type_comment", None),
        )
        return ast.copy_location(new_node, node)

    def visit_AsyncFunctionDef(self, node: ast.AsyncFunctionDef) -> ast.FunctionDef:
        self.generic_visit(node)
        new_name = NAME_MAP.get(node.name, node.name)
        new_node = ast.FunctionDef(
            name=new_name,
            args=node.args,
            body=node.body,
            decorator_list=node.decorator_list,
            returns=node.returns,
            type_comment=getattr(node, "type_comment", None),
        )
        return ast.copy_location(new_node, node)

    def visit_AsyncWith(self, node: ast.AsyncWith) -> ast.With:
        self.generic_visit(node)
        new_node = ast.With(
            items=node.items,
            body=node.body,
            type_comment=getattr(node, "type_comment", None),
        )
        return ast.copy_location(new_node, node)

    def visit_Attribute(self, node: ast.Attribute) -> ast.Attribute:
        self.generic_visit(node)
        new_attr = NAME_MAP.get(node.attr, node.attr)
        if new_attr != node.attr:
            node.attr = new_attr
        return node

    def visit_Await(self, node: ast.Await) -> ast.AST:
        self.generic_visit(node)
        return node.value

    def visit_ClassDef(self, node: ast.ClassDef) -> ast.ClassDef:
        self.generic_visit(node)
        new_name = NAME_MAP.get(node.name, node.name)
        if new_name != node.name:
            node.name = new_name
        # A sync proxy resolves on attribute access, so it exposes the model's
        # fields directly. Mix in their declarations; the async proxy must not,
        # because its data is only reachable after an explicit await.
        if model := _lazy_model_of(node):
            mixin = f"{model}Fields"
            node.bases.append(ast.Name(id=mixin, ctx=ast.Load()))
            self.field_mixins.append(mixin)
        return node

    def visit_Constant(self, node: ast.Constant) -> ast.Constant:
        if (
            isinstance(node.value, str)
            and self._scope[-1:] == ["__repr__"]
            and node.value in REPR_RENAMES
        ):
            node.value = REPR_RENAMES[node.value]
        return node

    def visit_FunctionDef(self, node: ast.FunctionDef) -> ast.FunctionDef:
        self.generic_visit(node)
        new_name = NAME_MAP.get(node.name, node.name)
        if new_name != node.name:
            node.name = new_name
        return node

    def visit_If(self, node: ast.If) -> ast.AST | list[ast.AST]:
        if _is_async_branch(node):
            # _sync_docstring_of consumes the directive right behind a
            # docstring, so one reaching this point is misplaced, and splicing
            # it would skip the rewording and the async-prose check.
            if _replacement_docstring_of(node) is not None:
                _fail(
                    self._path,
                    node.lineno,
                    self._scope,
                    "ASYNC directive whose else is a single string must directly "
                    "follow a docstring, which it replaces in the sync code",
                )
            if node.orelse:
                # Splice in the else body, visiting each node recursively.
                result = []
                for child in node.orelse:
                    visited = self.visit(child)
                    if isinstance(visited, list):
                        result.extend(visited)
                    elif visited is not None:
                        result.append(visited)
                return result
            else:
                # No else branch: remove entirely.
                self._removed.append(node.lineno)
                return []

        # Normal if statement — visit children as usual.
        self.generic_visit(node)
        return node

    def visit_Import(self, node: ast.Import) -> ast.Import:
        for alias in node.names:
            alias.name = NAME_MAP.get(alias.name, alias.name)
            if alias.asname:
                alias.asname = NAME_MAP.get(alias.asname, alias.asname)
        return node

    def visit_ImportFrom(self, node: ast.ImportFrom) -> ast.ImportFrom:
        if node.module:
            node.module = node.module.replace("discogs_sdk._async", "discogs_sdk._sync")
        for alias in node.names:
            alias.name = NAME_MAP.get(alias.name, alias.name)
            if alias.asname:
                alias.asname = NAME_MAP.get(alias.asname, alias.asname)
        return node

    def visit_Name(self, node: ast.Name) -> ast.Name:
        new_id = NAME_MAP.get(node.id, node.id)
        if new_id != node.id:
            node.id = new_id
        return node


def _build(tmp: Path) -> tuple[Path, Path, int]:
    """Generate and format all output under *tmp*, writing nothing else.

    Return the sync package directory, the field-mixin module and the file count.
    """
    tmp_dst = tmp / "_sync"
    count = _generate(tmp_dst)
    tmp_fields = tmp / "_lazy_fields.py"
    tmp_fields.write_text(_render_field_mixins())
    _ruff_format(tmp_dst, tmp_fields)
    return tmp_dst, tmp_fields, count


def _check() -> None:
    """Regenerate into a temp dir and compare against the existing generated files."""
    with tempfile.TemporaryDirectory() as tmp:
        tmp_dst, tmp_fields, count = _build(Path(tmp))

        if not DST.exists():
            print(
                f"ERROR: {DST.relative_to(ROOT)} does not exist. "
                "Run `just generate-sync`.",
                file=sys.stderr,
            )
            sys.exit(1)

        stale = _find_differences(filecmp.dircmp(str(tmp_dst), str(DST)))
        if (
            not FIELDS_MODULE.exists()
            or FIELDS_MODULE.read_text() != tmp_fields.read_text()
        ):
            stale.append(str(FIELDS_MODULE.relative_to(ROOT)))

        if stale:
            print(
                "ERROR: generated code is out of date. Run `just generate-sync`.",
                file=sys.stderr,
            )
            for path in sorted(stale):
                print(f"  {path}", file=sys.stderr)
            sys.exit(1)

        print(f"OK: generated code is up to date ({count + 1} files)")


def _find_differences(cmp: filecmp.dircmp[str], prefix: str = "") -> list[str]:
    """Recursively collect differing/missing file paths."""
    diffs: list[str] = []
    for name in cmp.left_only:
        diffs.append(f"{prefix}{name} (missing in _sync/)")
    for name in cmp.right_only:
        diffs.append(f"{prefix}{name} (extra in _sync/)")
    for name in cmp.diff_files:
        diffs.append(f"{prefix}{name}")
    for sub_dir, sub_cmp in cmp.subdirs.items():
        diffs.extend(_find_differences(sub_cmp, prefix=f"{sub_dir}/"))
    return diffs


def _generate(dst: Path) -> int:
    """Generate sync files into the new directory *dst*. Return file count."""
    count = 0
    for src_file in sorted(SRC.rglob("*.py")):
        rel = src_file.relative_to(SRC)
        dst_file = dst / rel
        dst_file.parent.mkdir(parents=True, exist_ok=True)

        content = src_file.read_text()
        dst_file.write_text(transform(content, _display(src_file)))
        count += 1

    return count


def _ruff_format(*targets: Path) -> None:
    # `format` runs first: ast_comments.unparse emits f-strings that reuse the outer
    # quote (3.12+ syntax only), and formatting normalizes them. `check` then sorts the
    # single unseparated import block unparse produces (I001), and `format` runs again
    # to tidy what the import fixes moved.
    for args, label in (
        (["format"], "ruff format"),
        (["check", "--select", "I", "--fix", "--quiet"], "ruff check"),
        (["format"], "ruff format"),
    ):
        # The output lives in a temp dir outside the project, where ruff takes its
        # settings (and first-party detection for import sorting) from the cwd.
        result = subprocess.run(
            [sys.executable, "-m", "ruff", *args, *map(str, targets)],
            cwd=ROOT,
            capture_output=True,
            text=True,
            check=False,
        )
        if result.returncode != 0:
            print(f"{label} failed:\n{result.stderr}", file=sys.stderr)
            sys.exit(1)


def _import_insertion_point(body: list[ast.stmt]) -> int:
    """First index that may hold a regular import.

    ``from __future__`` statements must stay ahead of every other statement, and
    a module docstring ahead of those, so return the index right after the last
    of them. ``ast_comments`` puts comments in the body as statements, so look
    past those: a string that follows only comments is still the module
    docstring. An inline comment stays on the line it ends; any other comment
    after the last of them stays with what follows it.
    """
    end = 0
    for index, statement in enumerate(body):
        if isinstance(statement, ast_comments.Comment):
            if statement.inline and index == end and end > 0:
                end = index + 1
            continue
        is_docstring = (
            end == 0
            and isinstance(statement, ast.Expr)
            and isinstance(statement.value, ast.Constant)
        )
        is_future = (
            isinstance(statement, ast.ImportFrom) and statement.module == "__future__"
        )
        if not (is_docstring or is_future):
            break
        end = index + 1
    return end


def transform(source: str, path: str = "<string>") -> str:
    """Transform async source code to sync using AST.

    *path* names the source in error messages.
    """
    tree = ast_comments.parse(source)
    _check_directives(tree, path, [])
    transformer = AsyncToSyncTransformer(path)
    tree = transformer.visit(tree)
    if transformer.field_mixins:
        names = [
            ast.alias(name=mixin) for mixin in sorted(set(transformer.field_mixins))
        ]
        import_node = ast.ImportFrom(module=FIELDS_IMPORT, names=names, level=0)
        tree.body.insert(_import_insertion_point(tree.body), import_node)
    ast.fix_missing_locations(tree)
    result = ast_comments.unparse(tree)
    if not result:
        return HEADER
    return HEADER + "\n" + result + "\n"


def main() -> None:
    parser = argparse.ArgumentParser(
        description="Generate sync client from async source."
    )
    parser.add_argument(
        "--check",
        action="store_true",
        help="Check that generated code is up to date (no writes)",
    )
    args = parser.parse_args()

    if args.check:
        _check()
        return

    with tempfile.TemporaryDirectory() as tmp:
        tmp_dst, tmp_fields, count = _build(Path(tmp))
        # Replace the committed output only once every file has been generated
        # and formatted, so a failed run leaves it as it was.
        if DST.exists():
            shutil.rmtree(DST)
        shutil.copytree(tmp_dst, DST)
        shutil.copyfile(tmp_fields, FIELDS_MODULE)

    for src_file in sorted(SRC.rglob("*.py")):
        print(f"  {src_file.relative_to(SRC)}")

    print(f"\nGenerated {count} files in {DST.relative_to(ROOT)}")
    print(f"Generated {FIELDS_MODULE.relative_to(ROOT)}")


if __name__ == "__main__":
    main()

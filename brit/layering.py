import ast
import os
from collections.abc import Mapping
from dataclasses import dataclass, field
from pathlib import Path


@dataclass(frozen=True)
class LayeringContract:
    layers: Mapping[str, int]
    independent_apps: set[str] = field(default_factory=set)
    app_packages: Mapping[str, str] = field(default_factory=dict)
    ignored_path_parts: set[str] = field(
        default_factory=lambda: {"migrations", "tests", "__pycache__"}
    )

    def layer_owner(self, module: str) -> str:
        """A product nested inside a domain can belong to a higher layer."""
        while "." in module and module not in self.layers:
            module = module.rpartition(".")[0]
        return module


def find_layering_violations(
    repo_root: Path,
    contract: LayeringContract,
) -> list[str]:
    violations: list[str] = []
    packages = contract.independent_apps.union(contract.layers)

    for path in _iter_python_files(repo_root, contract):
        relative_path = path.relative_to(repo_root)
        if _should_ignore_path(relative_path, contract):
            continue

        source_module = ".".join(relative_path.with_suffix("").parts)
        importer = contract.layer_owner(source_module)
        importer_layer = contract.layers.get(importer)
        if importer_layer is None:
            continue

        try:
            tree = ast.parse(path.read_text(), filename=str(path))
        except SyntaxError as error:
            violations.append(
                f"{relative_path}:{error.lineno or 1} syntax error: {error.msg}"
            )
            continue

        for imported_module, line_number in _iter_imports(
            tree, relative_path, packages, contract.app_packages
        ):
            imported_root = contract.layer_owner(imported_module)
            imported_layer = contract.layers.get(imported_root)
            if imported_layer is None:
                continue
            if relative_path.parts[0] == imported_module.partition(".")[0]:
                source = ".".join(relative_path.parts[:2])
                target = ".".join(imported_module.split(".")[:2])
                if target in contract.independent_apps and source != target:
                    violations.append(
                        f"{relative_path}:{line_number} imports {imported_module} "
                        f"(independent apps: {source} -> {target})"
                    )
            if imported_layer <= importer_layer:
                continue
            violations.append(
                f"{relative_path}:{line_number} imports {imported_module} "
                f"(L{importer_layer} {importer} -> "
                f"L{imported_layer} {imported_root})"
            )

    return violations


def _iter_python_files(repo_root: Path, contract: LayeringContract) -> list[Path]:
    """Collect scan candidates with pruning before descent.

    Only directories named in ``contract.layers`` are entered at the repo
    root; ``contract.ignored_path_parts`` directories are pruned at every
    level so unrelated trees are never traversed.  Root-level ``.py`` files
    are still collected.  The result is globally sorted for deterministic
    ordering.
    """
    layer_dirs = {name.partition(".")[0] for name in contract.layers}
    ignored_dirs = contract.ignored_path_parts
    paths: list[Path] = []
    for dirpath, dirnames, filenames in os.walk(repo_root):
        depth = len(Path(dirpath).relative_to(repo_root).parts)
        dirnames[:] = [
            name
            for name in dirnames
            if name not in ignored_dirs and (depth > 0 or name in layer_dirs)
        ]
        for filename in filenames:
            if filename.endswith(".py"):
                paths.append(Path(dirpath) / filename)
    return sorted(paths)


def _should_ignore_path(relative_path: Path, contract: LayeringContract) -> bool:
    return any(part in contract.ignored_path_parts for part in relative_path.parts)


def _iter_imports(
    tree: ast.AST,
    relative_path: Path,
    packages: set[str],
    app_packages: Mapping[str, str],
) -> list[tuple[str, int]]:
    imports: list[tuple[str, int]] = []

    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for alias in node.names:
                imports.append((alias.name, node.lineno))
        elif isinstance(node, ast.ImportFrom):
            package = relative_path.parts[: -node.level] if node.level else ()
            module = ".".join((*package, node.module or "")).rstrip(".")
            imports.append((module, node.lineno))
            # "from parent import sibling" also imports a sibling app.
            for alias in node.names:
                candidate = f"{module}.{alias.name}"
                if candidate in packages:
                    imports.append((candidate, node.lineno))
        elif isinstance(node, ast.Call):
            for module in _literal_dependencies(node, app_packages):
                imports.append((module, node.lineno))

    # ast.walk is breadth-first, so calls may follow later import statements.
    return sorted(imports, key=lambda item: item[1])


def _literal_dependencies(call, app_packages):
    """Django relations and literal paths bind apps just like Python imports."""
    if not isinstance(call.func, (ast.Name, ast.Attribute)):
        return
    name = call.func.id if isinstance(call.func, ast.Name) else call.func.attr
    if name in {"ForeignKey", "OneToOneField", "ManyToManyField"}:
        targets = [*call.args[:1]]
        targets.extend(kw.value for kw in call.keywords if kw.arg in {"to", "through"})
        for target in targets:
            if isinstance(target, ast.Constant) and isinstance(target.value, str):
                label, separator, _ = target.value.partition(".")
                if separator:
                    yield app_packages.get(label, label)
        return
    if not call.args or not isinstance(call.args[0], ast.Constant):
        return
    path = call.args[0].value
    if not isinstance(path, str):
        return
    function = ast.unparse(call.func)
    if function == "apps.get_model":
        label = path.partition(".")[0]
        yield app_packages.get(label, label)
    elif function in {
        "import_module",
        "importlib.import_module",
        "import_string",
        "include",
    }:
        yield path

import os
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import mock

from django.apps import apps
from django.test import SimpleTestCase

from brit.layering import LayeringContract, find_layering_violations


class LayeringContractTests(SimpleTestCase):
    def test_scanner_reports_upward_imports(self):
        with TemporaryDirectory() as directory:
            repo_root = Path(directory)
            package_dir = repo_root / "utils"
            package_dir.mkdir()
            offender = package_dir / "offender.py"
            offender.write_text(
                "from sources.registry import get_source_domain_plugins\n"
            )

            violations = find_layering_violations(
                repo_root,
                LayeringContract(layers={"utils": 0, "sources": 4}),
            )

        self.assertEqual(
            violations,
            [("utils/offender.py:1 imports sources.registry (L0 utils -> L4 sources)")],
        )

    def test_scanner_ignores_relative_imports(self):
        with TemporaryDirectory() as directory:
            repo_root = Path(directory)
            package_dir = repo_root / "utils"
            package_dir.mkdir()
            internal_import = package_dir / "internal_import.py"
            internal_import.write_text("from .sources import helper\n")

            violations = find_layering_violations(
                repo_root,
                LayeringContract(layers={"utils": 0, "sources": 4}),
            )

        self.assertEqual(violations, [])

    def test_scanner_reports_syntax_errors(self):
        with TemporaryDirectory() as directory:
            repo_root = Path(directory)
            package_dir = repo_root / "utils"
            package_dir.mkdir()
            broken_file = package_dir / "broken.py"
            broken_file.write_text("def broken(:\n")

            violations = find_layering_violations(
                repo_root,
                LayeringContract(layers={"utils": 0}),
            )

        self.assertEqual(
            violations,
            ["utils/broken.py:1 syntax error: invalid syntax"],
        )

    def test_scanner_reports_literal_dynamic_dependencies(self):
        with TemporaryDirectory() as directory:
            repo_root = Path(directory)
            (repo_root / "utils").mkdir()
            (repo_root / "utils" / "hooks.py").write_text(
                'import_module("sources.example.hooks")\n'
                'importlib.import_module("sources.example")\n'
                'apps.get_model("bibliography", "Author")\n'
                'import_string("sources.example.Model")\n'
                "import_module(provider.module)\n"
            )
            violations = find_layering_violations(
                repo_root,
                LayeringContract(layers={"utils": 0, "bibliography": 1, "sources": 4}),
            )

        self.assertEqual(
            [violation.split(" (")[0] for violation in violations],
            [
                "utils/hooks.py:1 imports sources.example.hooks",
                "utils/hooks.py:2 imports sources.example",
                "utils/hooks.py:3 imports bibliography",
                "utils/hooks.py:4 imports sources.example.Model",
            ],
        )

    def test_scanner_reports_cross_domain_imports_and_allows_shared_contracts(self):
        with TemporaryDirectory() as directory:
            repo_root = Path(directory)
            domain = repo_root / "sources" / "one"
            domain.mkdir(parents=True)
            (domain / "hooks.py").write_text(
                "from sources.contracts import Plugin\n"
                "from .models import Local\n"
                "from sources.two.models import Other\n"
                "from ..two import views\n"
                "from sources import two\n"
            )
            violations = find_layering_violations(
                repo_root,
                LayeringContract(
                    layers={"sources": 4},
                    independent_apps={"sources.one", "sources.two"},
                ),
            )

        self.assertEqual(
            [violation.split(" (")[0] for violation in violations],
            [
                "sources/one/hooks.py:3 imports sources.two.models",
                "sources/one/hooks.py:4 imports sources.two",
                "sources/one/hooks.py:5 imports sources.two",
            ],
        )

    def test_model_lookups_use_the_package_for_the_django_app_label(self):
        with TemporaryDirectory() as directory:
            repo_root = Path(directory)
            (repo_root / "utils").mkdir()
            (repo_root / "utils" / "hooks.py").write_text(
                'apps.get_model("one", "Item")\n'
                'apps.get_model("one.Item")\n'
                'apps.get_model("properties.Unit")\n'
            )
            violations = find_layering_violations(
                repo_root,
                LayeringContract(
                    layers={"utils": 0, "sources": 4},
                    app_packages={
                        "one": "sources.one",
                        "properties": "utils.properties",
                    },
                ),
            )
        self.assertEqual(
            [violation.split(" (")[0] for violation in violations],
            [
                "utils/hooks.py:1 imports sources.one",
                "utils/hooks.py:2 imports sources.one",
            ],
        )

    def test_django_relation_strings_are_dependencies(self):
        with TemporaryDirectory() as directory:
            repo_root = Path(directory)
            (repo_root / "shared").mkdir()
            (repo_root / "shared" / "models.py").write_text(
                'models.ForeignKey("pilot.Showcase", on_delete=SET_NULL)\n'
                'OneToOneField(to="pilot.Data", on_delete=CASCADE)\n'
                'models.ManyToManyField("self", through="pilot.Assignment")\n'
                'ForeignKey("Local", on_delete=CASCADE)\n'
                "models.ForeignKey(link.model, on_delete=SET_NULL)\n"
            )
            violations = find_layering_violations(
                repo_root,
                LayeringContract(
                    layers={"shared": 0, "products": 1},
                    app_packages={"pilot": "products.pilot"},
                ),
            )
        self.assertEqual(
            [violation.split(" (")[0] for violation in violations],
            [f"shared/models.py:{line} imports products.pilot" for line in (1, 2, 3)],
        )

    def test_nested_product_cannot_be_required_by_its_parent_app(self):
        with TemporaryDirectory() as directory:
            repo_root = Path(directory)
            domain = repo_root / "sources" / "one"
            domain.mkdir(parents=True)
            (domain / "urls.py").write_text(
                'include("sources.one.product.urls")\n'
                "from . import product\n"
                "from .product.views import Example\n"
            )
            violations = find_layering_violations(
                repo_root,
                LayeringContract(layers={"sources": 4, "sources.one.product": 5}),
            )

        self.assertEqual(
            [violation.split(" (")[0] for violation in violations],
            [
                "sources/one/urls.py:1 imports sources.one.product.urls",
                "sources/one/urls.py:2 imports sources.one.product",
                "sources/one/urls.py:3 imports sources.one.product.views",
            ],
        )

    def test_non_test_code_only_imports_same_or_lower_layers(self):
        repo_root = Path(__file__).resolve().parents[2]

        violations = find_layering_violations(
            repo_root,
            LayeringContract(
                layers={
                    "utils": 0,
                    "users": 0,
                    "brit": 0,
                    "bibliography": 1,
                    "distributions": 1,
                    "maps": 1,
                    "materials": 2,
                    "processes": 2,
                    "inventories": 3,
                    "layer_manager": 3,
                    "sources": 4,
                    "sources.waste_collection.waste_atlas": 5,
                    "case_studies": 5,
                    "interfaces": 5,
                },
                independent_apps={
                    f"sources.{path.parent.name}"
                    for path in (repo_root / "sources").glob("*/apps.py")
                },
                app_packages={app.label: app.name for app in apps.get_app_configs()},
            ),
        )

        self.assertEqual(violations, [])


class LayeringScannerPruningTests(SimpleTestCase):
    """The scanner must prune ignored/unrelated trees before descending."""

    contract = LayeringContract(layers={"utils": 0, "sources": 4})
    expected = [
        "utils/offender.py:1 imports sources.registry (L0 utils -> L4 sources)",
        "utils/subpkg/deep.py:1 imports sources.registry (L0 utils -> L4 sources)",
    ]

    def _build_repo(self, repo_root):
        package_dir = repo_root / "utils"
        package_dir.mkdir()
        (package_dir / "offender.py").write_text(
            "from sources.registry import get_source_domain_plugins\n"
        )
        nested_dir = package_dir / "subpkg"
        nested_dir.mkdir()
        (nested_dir / "deep.py").write_text("import sources.registry\n")
        (nested_dir / "clean.py").write_text("import utils.helpers\n")
        for ignored in ("migrations", "tests", "__pycache__"):
            ignored_dir = package_dir / ignored
            ignored_dir.mkdir()
            (ignored_dir / "ignored.py").write_text("import sources.registry\n")
        for unrelated in (".venv", "node_modules", "other_pkg"):
            unrelated_dir = repo_root / unrelated
            unrelated_dir.mkdir()
            (unrelated_dir / "bad.py").write_text("import sources.registry\n")
        deep_unrelated = repo_root / ".venv" / "lib" / "site-packages"
        deep_unrelated.mkdir(parents=True)
        (deep_unrelated / "bad.py").write_text("import sources.registry\n")
        return package_dir, nested_dir

    def test_scan_results_match_whole_repo_scan(self):
        with TemporaryDirectory() as directory:
            package_dir, _ = self._build_repo(Path(directory))
            violations = find_layering_violations(Path(directory), self.contract)
            again = find_layering_violations(Path(directory), self.contract)

        self.assertEqual(violations, self.expected)
        self.assertEqual(again, self.expected)

    def test_scandir_never_enters_ignored_or_unrelated_dirs(self):
        with TemporaryDirectory() as directory:
            repo_root = Path(directory)
            package_dir, nested_dir = self._build_repo(repo_root)
            with mock.patch("os.scandir", wraps=os.scandir) as scandir_spy:
                violations = find_layering_violations(repo_root, self.contract)

        scanned_dirs = {str(call.args[0]) for call in scandir_spy.call_args_list}
        self.assertIn(str(package_dir), scanned_dirs)
        self.assertIn(str(nested_dir), scanned_dirs)
        for scanned in scanned_dirs:
            parts = Path(scanned).parts
            for forbidden in (
                "migrations",
                "tests",
                "__pycache__",
                ".venv",
                "node_modules",
                "other_pkg",
            ):
                self.assertNotIn(forbidden, parts, scanned)
        self.assertEqual(violations, self.expected)

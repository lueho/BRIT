from unittest.mock import patch

from django.test import SimpleTestCase, TestCase, TransactionTestCase
from django.test.runner import iter_test_cases

from utils.tests.testrunner import SerialAwareTestRunner


class SingleDatabaseOrderTests(SimpleTestCase):
    def test_serial_cases_see_seed_data_before_a_transaction_test_flushes_it(self):
        class Flush(TransactionTestCase):
            pass

        class Seeded(TestCase):
            pass

        class Restore(TransactionTestCase):
            serialized_rollback = True

        flush, seeded, restore = Flush(), Seeded(), Restore()
        # Even a parallel run shares one database when only one case can fork.
        for workers in (1, 4):
            runner = SerialAwareTestRunner(parallel=workers, verbosity=0)
            with (
                self.subTest(workers=workers),
                patch("utils.tests.testrunner.SERIAL_TESTS", {Seeded, Restore}),
                patch.object(
                    runner,
                    "load_tests_for_label",
                    return_value=[flush, restore, seeded],
                ),
            ):
                suite = runner.build_suite(["example"])
                self.assertEqual(list(iter_test_cases(suite)), [seeded, restore, flush])

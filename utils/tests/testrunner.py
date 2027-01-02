"""
Custom Django test runner that ensures all initial data is created before running tests.
"""

import logging
import statistics
import time
import unittest

from django.apps import AppConfig
from django.conf import settings
from django.contrib.contenttypes.models import ContentType
from django.core.management import call_command
from django.db import connections
from django.db.models.signals import post_migrate
from django.dispatch import receiver
from django.test import TestCase, TransactionTestCase
from django.test.runner import (
    DiscoverRunner,
    ParallelTestSuite,
    _init_worker,
    filter_tests_by_tags,
    iter_test_cases,
    partition_suite_by_case,
    reorder_tests,
)

# Module-level flag to ensure we only run ensure_initial_data once per test run
_initial_data_loaded = False


# Signal handler to ensure initial data is loaded for parallel test databases
@receiver(post_migrate)
def ensure_test_initial_data(sender: AppConfig, **kwargs):
    """
    Run ensure_initial_data after migrations complete during test setup.
    This runs once for the first database, then gets mirrored to parallel workers.

    Uses a module-level flag to prevent multiple executions even though this
    signal fires for each app's migrations.
    """
    global _initial_data_loaded

    # Only run during testing
    if not getattr(settings, "TESTING", False):
        return

    # Only run once per test session
    if _initial_data_loaded:
        return

    _initial_data_loaded = True

    # Run ensure_initial_data to create default owner and other initial data
    # Permissions are handled by the post_migrate signal in signals.py
    try:
        call_command("ensure_initial_data")
    except Exception as e:
        # Log the error but don't fail the test setup
        print(f"Warning: Failed to run ensure_initial_data: {e}")


class StopwatchTestResult(unittest.TextTestResult):
    """
    Times test runs and formats the result
    """

    # Collection shared between all result instaces to calculate statistics
    timings = {}

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.start_time = 0
        self.stop_time = 0
        self.elapsed = 0

    def startTest(self, test):
        self.start_time = time.time()
        super().startTest(test)

    def stopTest(self, test):
        super().stopTest(test)
        self.stop_time = time.time()
        self.elapsed = self.stop_time - self.start_time
        self.timings[test] = self.elapsed

    def getDescription(self, test):
        """
        Format test result with timing info
        e.g. `test_add [0.1s]`
        """
        description = super().getDescription(test)
        return f"{description} [{self.elapsed:0.4f}s]"

    @classmethod
    def print_stats(cls):
        """
        Calculate and print timings
        These data are likely skewed, as is normal for reaction time data,
        therefore mean and standard deviation are difficult to interpret. Thus,
        the IQR is used to identify outliers.
        """
        timings = StopwatchTestResult.timings.values()
        count = len(timings)
        mean = statistics.mean(timings)
        stdev = statistics.stdev(timings)
        slowest = max(timings)
        q1, median, q3 = statistics.quantiles(timings)
        fastest = min(timings)
        total = sum(timings)

        print()
        print("Statistics")
        print("==========")
        print("")
        print(f"count: {count:.0f}")
        print(f" mean: {mean:.4f}s")
        print(f"  std: {stdev:.4f}s")
        print(f"  min: {fastest:.4f}s")
        print(f"  25%: {q1:.4f}s")
        print(f"  50%: {median:.4f}s")
        print(f"  75%: {q3:.4f}s")
        print(f"  max: {slowest:.4f}s")
        print(f"total: {total:.4f}s")

        # https://en.wikipedia.org/wiki/Interquartile_range
        iqr = q3 - q1
        q1 - 1.5 * iqr
        slow_threshold = q3 + 1.5 * iqr

        slow_tests = [
            (test, elapsed)
            for test, elapsed in StopwatchTestResult.timings.items()
            if elapsed >= slow_threshold
        ]

        if not slow_tests:
            return
        print()
        print("Outliers")
        print("========")
        print("These were particularly slow:")
        print()
        for test, elapsed in slow_tests:
            print(" ", test, f"[{elapsed:0.4f}s]")


"""
Custom Django test runner that ensures all initial data is created before running tests.

Includes @serial_test decorator: mark test classes or methods for serial execution even when parallel is enabled.
Usage:
    from utils.tests.testrunner import serial_test

    @serial_test
    class MySerialTest(TestCase):
        ...

    or
    class MyTest(TestCase):
        @serial_test
        def test_something(self): ...

With multiple workers, tests marked with @serial_test run after the parallel suite.
"""


SERIAL_TESTS = set()


def serial_test(obj):
    """
    Decorator to mark a test method or class as serial-only.
    Can be used on test classes or test methods.
    """
    SERIAL_TESTS.add(obj)
    return obj


def _clean_cache_init_worker(counter, *args, **kwargs):
    """Worker initializer that drops caches inherited from the parent process.

    Forked workers inherit the parent's ContentType cache. Its entries may be
    keyed to a differently-numbered database under the same ``default`` alias,
    which made e.g. ``get_for_model`` return the wrong row and silently link
    permissions to an unrelated content type in some worker partitions.
    """
    _init_worker(counter, *args, **kwargs)
    ContentType.objects.clear_cache()


class CleanCacheParallelTestSuite(ParallelTestSuite):
    init_worker = _clean_cache_init_worker


class FreshConnectionSuite(unittest.TestSuite):
    """Drop connections the parallel phase may have invalidated.

    Parallel workers are forked while the parent holds open database
    connections. When a worker exits, its interpreter teardown closes the
    shared socket (sending a Terminate to the backend), leaving the parent's
    wrapper with a silently dead connection that reports the next query as
    "server closed the connection unexpectedly". Closing every connection
    before the serial suite discards such zombies; the next use reconnects.
    """

    def run(self, result, debug=False):
        connections.close_all()
        return super().run(result, debug=debug)


def _flushes_without_restore(test):
    return (
        isinstance(test, TransactionTestCase)
        and not isinstance(test, TestCase)
        and not test.serialized_rollback
    )


class SerialAwareTestRunner(DiscoverRunner):
    """
    Django test runner with serial test support and initial data loading.
    - Runs tests marked with @serial_test outside the worker pool.
    - Loads initial data before running tests.
    - Prints timing statistics if --stats is passed.
    """

    def __init__(self, *args, **kwargs):
        self._stats = kwargs.pop("stats", False)
        super().__init__(*args, **kwargs)

    @classmethod
    def add_arguments(cls, parser):
        DiscoverRunner.add_arguments(parser)
        parser.add_argument(
            "--stats",
            action="store_true",
            help="Print timing statistics",
        )

    def get_resultclass(self):
        return StopwatchTestResult

    def setup_databases(self, **kwargs):
        return super().setup_databases(**kwargs)

    def _is_serial_test(self, test):
        test_method = getattr(test, "_testMethodName", None)
        test_class = test.__class__
        if test_class in SERIAL_TESTS:
            return True
        if test_method and hasattr(test_class, test_method):
            method = getattr(test_class, test_method)
            if method in SERIAL_TESTS:
                return True
        return False

    def build_suite(self, test_labels=None, extra_tests=None, **kwargs):
        test_labels = test_labels or ["."]

        discover_kwargs = {}
        if self.pattern is not None:
            discover_kwargs["pattern"] = self.pattern
        if self.top_level is not None:
            discover_kwargs["top_level_dir"] = self.top_level
        self.setup_shuffler()

        all_tests = []
        for label in test_labels:
            tests = self.load_tests_for_label(label, discover_kwargs)
            all_tests.extend(iter_test_cases(tests))
        if extra_tests is None:
            extra_tests = getattr(self, "_extra_tests", None)
        if extra_tests:
            all_tests.extend(iter_test_cases(self.test_suite(extra_tests)))

        if self.tags or self.exclude_tags:
            if self.tags:
                self.log(
                    f"Including test tag(s): {', '.join(sorted(self.tags))}.",
                    level=logging.DEBUG,
                )
            if self.exclude_tags:
                self.log(
                    f"Excluding test tag(s): {', '.join(sorted(self.exclude_tags))}.",
                    level=logging.DEBUG,
                )
            all_tests = filter_tests_by_tags(all_tests, self.tags, self.exclude_tags)

        test_types = (unittest.loader._FailedTest, *self.reorder_by)
        all_tests = list(
            reorder_tests(
                all_tests,
                test_types,
                shuffler=self._shuffler,
                reverse=self.reverse,
            )
        )
        self.log(f"Found {len(all_tests)} test(s).")

        parallel_tests = []
        serial_tests = []
        for test in all_tests:
            if self._is_serial_test(test):
                serial_tests.append(test)
            else:
                parallel_tests.append(test)

        if self.parallel > 1 and parallel_tests:
            subsuites = partition_suite_by_case(self.test_suite(parallel_tests))
            self.parallel = min(self.parallel, len(subsuites))
            if self.parallel > 1:
                parallel_suite = CleanCacheParallelTestSuite(
                    subsuites,
                    self.parallel,
                    self.failfast,
                    self.debug_mode,
                    self.buffer,
                )
                if serial_tests:
                    return self.test_suite(
                        [parallel_suite, FreshConnectionSuite(serial_tests)]
                    )
                return parallel_suite

        # Without worker clones all cases share the seeded database. An ordinary
        # TransactionTestCase flushes it and recreates content types with new IDs,
        # breaking both later TestCases and serialized fixture restoration.
        self.parallel = 1
        return self.test_suite(sorted(all_tests, key=_flushes_without_restore))

    def run_tests(self, test_labels, extra_tests=None, **kwargs):
        self._extra_tests = extra_tests
        try:
            result = super().run_tests(test_labels, **kwargs)
        finally:
            self._extra_tests = None
        if self._stats:
            StopwatchTestResult.print_stats()
        return result

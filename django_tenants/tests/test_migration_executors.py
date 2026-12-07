"""Unit tests for the migration executors, focused on SubprocessExecutor.

These tests mock ``subprocess.run`` at the system boundary so no real
``migrate_schemas`` child processes are spawned. They assert on how the
executor selects parallelism, builds the child argv, and propagates failures.
"""

import io
from unittest import mock

from django.conf import settings
from django.core.management.base import OutputWrapper
from django.test import SimpleTestCase, override_settings

from django_tenants.management.commands.migrate_schemas import MigrateSchemasCommand
from django_tenants.migration_executors import get_executor
from django_tenants.migration_executors.base import LinePrefixStream
from django_tenants.migration_executors.multiproc import MultiprocessingExecutor
from django_tenants.migration_executors.subproc import SubprocessExecutor


SUBPROC = "django_tenants.migration_executors.subproc"


def _contains_subsequence(seq, sub):
    """Return True if ``sub`` appears as a contiguous slice of ``seq``."""
    n = len(sub)
    return any(list(seq[i:i + n]) == list(sub) for i in range(len(seq) - n + 1))


def make_executor(args=(), **options):
    options.setdefault("verbosity", 1)
    return SubprocessExecutor(list(args), options)


class SubprocessExecutorRegistrationTests(SimpleTestCase):
    def test_codename_is_subprocess(self):
        self.assertEqual(SubprocessExecutor.codename, "subprocess")

    def test_get_executor_resolves_subprocess(self):
        self.assertIs(get_executor("subprocess"), SubprocessExecutor)


class SubprocessExecutorPublicSchemaTests(SimpleTestCase):
    def test_public_schema_runs_in_process_not_subprocess(self):
        executor = make_executor()
        public = executor.PUBLIC_SCHEMA_NAME

        with mock.patch(f"{SUBPROC}.run_migrations") as run_migrations, \
                mock.patch(f"{SUBPROC}.subprocess.run") as subprocess_run:
            executor.run_migrations(tenants=[public])

        run_migrations.assert_called_once_with(
            executor.args, executor.options, executor.codename, public
        )
        subprocess_run.assert_not_called()


class SubprocessExecutorArgvTests(SimpleTestCase):
    def test_one_subprocess_per_tenant_with_expected_argv(self):
        executor = make_executor(
            args=("myapp",),
            interactive=False,
            fake=True,
            verbosity=2,
            database="default",
        )

        completed = mock.Mock(returncode=0)
        with mock.patch.object(executor, "_close_connections"), \
                mock.patch(f"{SUBPROC}.subprocess.run", return_value=completed) as run:
            executor.run_migrations(tenants=["tenant_a", "tenant_b"])

        self.assertEqual(run.call_count, 2)
        first_cmd = run.call_args_list[0].args[0]
        second_cmd = run.call_args_list[1].args[0]

        for cmd, schema in ((first_cmd, "tenant_a"), (second_cmd, "tenant_b")):
            self.assertIn("migrate_schemas", cmd)
            self.assertIn("--executor=standard", cmd)
            self.assertIn(f"--schema={schema}", cmd)
            self.assertIn("myapp", cmd)
            self.assertIn("--noinput", cmd)
            self.assertIn("--fake", cmd)
            self.assertTrue(_contains_subsequence(cmd, ["--verbosity", "2"]))
            self.assertTrue(_contains_subsequence(cmd, ["--database", "default"]))

    def test_schema_starting_with_dash_is_one_argument(self):
        executor = make_executor()
        completed = mock.Mock(returncode=0)
        with mock.patch.object(executor, "_close_connections"), \
                mock.patch(f"{SUBPROC}.subprocess.run", return_value=completed) as run:
            executor.run_migrations(tenants=["-legacy"])
        cmd = run.call_args.args[0]
        self.assertIn("--schema=-legacy", cmd)
        self.assertNotIn("-legacy", cmd)

    def test_parallel_flag_not_forwarded_to_child(self):
        executor = make_executor(parallel=5)

        completed = mock.Mock(returncode=0)
        with mock.patch(f"{SUBPROC}.subprocess.run", return_value=completed) as run:
            executor._run_in_subprocess("tenant_a")

        cmd = run.call_args.args[0]
        self.assertNotIn("--parallel", cmd)
        self.assertNotIn("5", cmd)

    def test_settings_and_pythonpath_are_forwarded(self):
        # These decide which settings the child loads at all. Dropping them means a parent run
        # with --settings=... spawns children that fall back to DJANGO_SETTINGS_MODULE, and
        # migrate against a different database than the one asked for.
        executor = make_executor(
            settings="myproject.settings.production", pythonpath="/srv/app"
        )

        completed = mock.Mock(returncode=0)
        with mock.patch(f"{SUBPROC}.subprocess.run", return_value=completed) as run:
            executor._run_in_subprocess("tenant_a")

        cmd = run.call_args.args[0]
        self.assertTrue(
            _contains_subsequence(cmd, ["--settings", "myproject.settings.production"])
        )
        self.assertTrue(_contains_subsequence(cmd, ["--pythonpath", "/srv/app"]))

    def test_settings_and_pythonpath_are_omitted_when_unset(self):
        executor = make_executor()

        completed = mock.Mock(returncode=0)
        with mock.patch(f"{SUBPROC}.subprocess.run", return_value=completed) as run:
            executor._run_in_subprocess("tenant_a")

        cmd = run.call_args.args[0]
        self.assertNotIn("--settings", cmd)
        self.assertNotIn("--pythonpath", cmd)


class ManagePyLookupTests(SimpleTestCase):
    """``_manage_py()`` must fail loudly rather than hand subprocess a path that isn't there.

    Without this the executor spawns a missing file once per tenant, and the operator sees an
    opaque interpreter error instead of being told which executor to use.
    """

    def test_uses_sys_argv_when_run_through_manage_py(self):
        from django_tenants.migration_executors.subproc import _manage_py

        with mock.patch(f"{SUBPROC}.sys.argv", ["/srv/app/manage.py", "migrate_schemas"]), \
                mock.patch(f"{SUBPROC}.Path.is_file", return_value=True):
            self.assertTrue(_manage_py().endswith("manage.py"))

    def test_raises_when_no_manage_py_can_be_found(self):
        from django.core.exceptions import ImproperlyConfigured

        from django_tenants.migration_executors.subproc import _manage_py

        with mock.patch(f"{SUBPROC}.sys.argv", ["django-admin", "migrate_schemas"]), \
                mock.patch(f"{SUBPROC}.Path.is_file", return_value=False):
            with self.assertRaises(ImproperlyConfigured) as ctx:
                _manage_py()

        message = str(ctx.exception)
        self.assertIn("manage.py", message)
        # Must point at the way out, not just report the failure.
        self.assertIn("--executor=standard", message)


class SubprocessExecutorMaxParallelTests(SimpleTestCase):
    def test_cli_value_takes_precedence(self):
        executor = make_executor(parallel=4)
        with override_settings(TENANT_SUBPROCESS_PARALLEL=3):
            self.assertEqual(executor._max_parallel(), 4)

    def test_setting_used_when_no_cli_value(self):
        executor = make_executor(parallel=None)
        with override_settings(TENANT_SUBPROCESS_PARALLEL=3):
            self.assertEqual(executor._max_parallel(), 3)

    def test_default_is_one(self):
        executor = make_executor(parallel=None)
        self.assertEqual(executor._max_parallel(), 1)

    def test_values_are_clamped_to_at_least_one(self):
        self.assertEqual(make_executor(parallel=0)._max_parallel(), 1)
        self.assertEqual(make_executor(parallel=-5)._max_parallel(), 1)
        with override_settings(TENANT_SUBPROCESS_PARALLEL=0):
            self.assertEqual(make_executor(parallel=None)._max_parallel(), 1)


class SubprocessExecutorFailureTests(SimpleTestCase):
    def test_failing_child_raises_systemexit_and_stops(self):
        executor = make_executor()

        failing = mock.Mock(returncode=1)
        with mock.patch.object(executor, "_close_connections"), \
                mock.patch(f"{SUBPROC}.subprocess.run", return_value=failing) as run:
            with self.assertRaises(SystemExit) as ctx:
                executor.run_migrations(tenants=["tenant_a", "tenant_b"])

        self.assertEqual(ctx.exception.code, 1)
        self.assertEqual(run.call_count, 1)


class SubprocessExecutorParallelTests(SimpleTestCase):
    def test_parallel_failure_cancels_pending_and_propagates(self):
        executor = make_executor(parallel=2)
        tenants = ["fail", "slow1", "slow2", "slow3", "slow4", "slow5"]
        started = []
        lock = __import__("threading").Lock()

        def fake_run(schema_name):
            with lock:
                started.append(schema_name)
            if schema_name == "fail":
                raise SystemExit(1)
            import time
            time.sleep(0.3)

        with mock.patch.object(executor, "_close_connections"), \
                mock.patch.object(executor, "_run_in_subprocess", side_effect=fake_run):
            with self.assertRaises(SystemExit) as ctx:
                executor.run_migrations(tenants=tenants)

        self.assertEqual(ctx.exception.code, 1)
        self.assertIn("fail", started)
        # Cancellation must prevent at least some not-yet-started tenants from
        # ever launching.
        self.assertLess(len(started), len(tenants))


class MigrateSchemasParallelArgumentTests(SimpleTestCase):
    def _parse(self, argv):
        command = MigrateSchemasCommand()
        parser = command.create_parser("manage.py", "migrate_schemas")
        return parser.parse_args(argv)

    def test_parallel_defaults_to_none(self):
        namespace = self._parse([])
        self.assertIsNone(namespace.parallel)

    def test_parallel_parsed_as_int(self):
        namespace = self._parse(["--parallel", "4"])
        self.assertEqual(namespace.parallel, 4)


class SubprocessExecutorMultiTypeTests(SimpleTestCase):
    def test_run_multi_type_migrations_not_implemented(self):
        executor = make_executor()
        with self.assertRaises(NotImplementedError):
            executor.run_multi_type_migrations(tenants=[("schema", "type1")])


class LinePrefixStreamTests(SimpleTestCase):
    """
    migrate writes "  Applying x..." with no ending, flushes, then writes
    " OK". That has to come out as one prefixed line. #1216
    """

    def setUp(self):
        self.out = io.StringIO()
        # Django wraps the stream it is given, as migrate does.
        self.stdout = OutputWrapper(LinePrefixStream(self.out, lambda msg: "[p] " + msg))

    def test_applying_and_ok_are_one_prefixed_line(self):
        self.stdout.write("  Applying a...", ending="")
        self.stdout.flush()
        self.stdout.write(" OK")

        self.assertEqual(self.out.getvalue(), "[p]   Applying a... OK\n")

    def test_a_partial_line_is_shown_on_flush(self):
        self.stdout.write("  Applying a...", ending="")
        self.stdout.flush()

        self.assertEqual(self.out.getvalue(), "[p]   Applying a...")

    def test_each_line_is_prefixed(self):
        self.stdout.write("one\ntwo")

        self.assertEqual(self.out.getvalue(), "[p] one\n[p] two\n")

    def test_a_stream_that_is_not_a_tty_is_still_prefixed(self):
        # OutputWrapper's style_func only ran on a tty, so piped output went
        # unprefixed and sent no schema_migrate_message.
        self.assertFalse(self.out.isatty())
        self.stdout.write("piped")

        self.assertEqual(self.out.getvalue(), "[p] piped\n")


MULTIPROC = "django_tenants.migration_executors.multiproc"


class MultiprocessingExecutorMaxTasksPerChildTests(SimpleTestCase):
    """TENANT_MULTIPROCESSING_MAX_TASKS_PER_CHILD reaches the worker pool."""

    def pool_kwargs(self, multi_type=False):
        executor = MultiprocessingExecutor([], {})
        with mock.patch(f"{MULTIPROC}.multiprocessing.get_context") as get_context, \
                mock.patch("django.db.connections"):
            if multi_type:
                executor.run_multi_type_migrations(tenants=[("s1", "type1"), ("s2", "type2")])
            else:
                executor.run_migrations(tenants=["tenant1", "tenant2"])
        return get_context.return_value.Pool.call_args.kwargs

    def test_default_is_none(self):
        with override_settings():
            del settings.TENANT_MULTIPROCESSING_MAX_TASKS_PER_CHILD
            self.assertIsNone(self.pool_kwargs()["maxtasksperchild"])

    @override_settings(TENANT_MULTIPROCESSING_MAX_TASKS_PER_CHILD=5)
    def test_setting_is_passed_to_the_pool(self):
        self.assertEqual(self.pool_kwargs()["maxtasksperchild"], 5)

    def test_default_is_none_multi_type(self):
        with override_settings():
            del settings.TENANT_MULTIPROCESSING_MAX_TASKS_PER_CHILD
            self.assertIsNone(self.pool_kwargs(multi_type=True)["maxtasksperchild"])

    @override_settings(TENANT_MULTIPROCESSING_MAX_TASKS_PER_CHILD=3)
    def test_setting_is_passed_to_the_pool_multi_type(self):
        self.assertEqual(self.pool_kwargs(multi_type=True)["maxtasksperchild"], 3)


class MultiprocessingExecutorPoolCleanupTests(SimpleTestCase):
    """The worker pool is closed and joined once the migrations have run. #1280

    Without this its worker processes stay alive until the pool is
    garbage-collected, which Python reports as a ResourceWarning.
    """

    def run_executor(self, pool, multi_type=False):
        executor = MultiprocessingExecutor([], {})
        with mock.patch(f"{MULTIPROC}.get_pool", return_value=pool), \
                mock.patch("django.db.connections"):
            if multi_type:
                executor.run_multi_type_migrations(tenants=[("s1", "type1"), ("s2", "type2")])
            else:
                executor.run_migrations(tenants=["tenant1", "tenant2"])

    def pool_calls(self, pool):
        return [name for name, args, kwargs in pool.method_calls]

    def test_pool_is_closed_and_joined(self):
        pool = mock.Mock()
        self.run_executor(pool)
        self.assertEqual(self.pool_calls(pool), ["map", "close", "join"])

    def test_pool_is_closed_and_joined_multi_type(self):
        pool = mock.Mock()
        self.run_executor(pool, multi_type=True)
        self.assertEqual(self.pool_calls(pool), ["map", "close", "join"])

    def test_pool_is_closed_and_joined_when_a_migration_fails(self):
        pool = mock.Mock()
        pool.map.side_effect = RuntimeError("migration failed")
        with self.assertRaisesMessage(RuntimeError, "migration failed"):
            self.run_executor(pool)
        self.assertEqual(self.pool_calls(pool), ["map", "close", "join"])

    def test_pool_is_closed_and_joined_when_a_migration_fails_multi_type(self):
        pool = mock.Mock()
        pool.map.side_effect = RuntimeError("migration failed")
        with self.assertRaisesMessage(RuntimeError, "migration failed"):
            self.run_executor(pool, multi_type=True)
        self.assertEqual(self.pool_calls(pool), ["map", "close", "join"])

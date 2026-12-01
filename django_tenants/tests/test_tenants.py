import uuid
from contextlib import contextmanager
from unittest import mock

from django.conf import settings
from django.contrib.auth.models import User
from django.core.exceptions import PermissionDenied, ValidationError
from django.core.management import call_command
from django.core.management.base import CommandError
from django.db import connection, transaction
from django.test.utils import override_settings

from django_tenants.clone import CloneSchema
from django_tenants.signals import post_schema_sync, schema_migrated, schema_migrate_message, schema_pre_migration
from dts_test_app.models import DummyModel, ModelWithFkToPublicUser

from django_tenants.management.commands import InteractiveTenantOption
from django_tenants.migration_executors import get_executor
from django_tenants.test.cases import TenantTestCase
from django_tenants.tests.testcases import BaseTestCase
from django_tenants.utils import tenant_context, schema_context, schema_exists, get_tenant_model, \
    get_public_schema_name, get_tenant_domain_model, schema_rename, quote_schema_name


@contextmanager
def catch_signal(signal):
    """
    Catch django signal and return the mocked call.
    """
    handler = mock.Mock()
    signal.connect(handler)
    yield handler
    signal.disconnect(handler)


class TenantDataAndSettingsTest(BaseTestCase):
    """
    Tests if the tenant model settings work properly and if data can be saved
    and persisted to different tenants.
    """

    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        settings.SHARED_APPS = ('django_tenants',
                                'customers')
        settings.TENANT_APPS = ('dts_test_app',
                                'django.contrib.contenttypes',
                                'django.contrib.auth', )
        settings.INSTALLED_APPS = settings.SHARED_APPS + settings.TENANT_APPS
        cls.sync_shared()

        cls.public_tenant = get_tenant_model()(schema_name=get_public_schema_name())
        cls.public_tenant.save()
        cls.public_domain = get_tenant_domain_model()(tenant=cls.public_tenant, domain='test.com')
        cls.public_domain.save()

    @classmethod
    def tearDownClass(cls):
        cls.public_domain.delete()
        cls.public_tenant.delete()

        super().tearDownClass()

    def setUp(self):
        self.created = []

        super().setUp()

    def tearDown(self):
        from django_tenants.models import TenantMixin

        connection.set_schema_to_public()

        for c in self.created:
            if isinstance(c, TenantMixin):
                c.delete(force_drop=True)
            else:
                c.delete()

        super().tearDown()

    def test_tenant_schema_is_created(self):
        """
        When saving a tenant, it's schema should be created.
        """
        tenant = get_tenant_model()(schema_name='test')
        tenant.save()

        domain = get_tenant_domain_model()(tenant=tenant, domain='something.test.com')
        domain.save()

        self.assertTrue(schema_exists(tenant.schema_name))

        self.created = [domain, tenant]

    def test_tenant_schema_is_created_atomically(self):
        """
        When saving a tenant, it's schema should be created.
        This should work in atomic transactions too.
        """
        executor = get_executor()
        Tenant = get_tenant_model()

        schema_name = 'test'

        @transaction.atomic()
        def atomically_create_tenant():
            t = Tenant(schema_name=schema_name)
            t.save()

            self.created = [t]

        if executor == 'simple':
            atomically_create_tenant()

            self.assertTrue(schema_exists(schema_name))
        elif executor == 'multiprocessing':
            # Unfortunately, it's impossible for the multiprocessing executor
            # to assert atomic transactions when creating a tenant
            with self.assertRaises(transaction.TransactionManagementError):
                atomically_create_tenant()

    def test_non_auto_sync_tenant(self):
        """
        When saving a tenant that has the flag auto_create_schema as
        False, the schema should not be created when saving the tenant.
        """

        tenant = get_tenant_model()(schema_name='test')
        tenant.auto_create_schema = False
        tenant.save()

        domain = get_tenant_domain_model()(tenant=tenant, domain='something.test.com')
        domain.save()

        self.assertFalse(schema_exists(tenant.schema_name))

        self.created = [domain, tenant]

    def test_sync_tenant(self):
        """
        When editing an existing tenant, all data should be kept.
        """
        tenant = get_tenant_model()(schema_name='test')
        tenant.save()

        domain = get_tenant_domain_model()(tenant=tenant, domain='something.test.com')
        domain.save()

        # go to tenant's path
        connection.set_tenant(tenant)

        # add some data
        DummyModel(name="Schemas are").save()
        DummyModel(name="awesome!").save()

        # edit tenant
        connection.set_schema_to_public()
        tenant.domain_urls = ['example.com']
        tenant.save()

        connection.set_tenant(tenant)

        # test if data is still there
        self.assertEqual(DummyModel.objects.count(), 2)

        self.created = [domain, tenant]

    def test_switching_search_path(self):
        """
        IMPORTANT: using schema_name with underscore here. See
        https://github.com/django-tenants/django-tenants/pull/829
        """
        tenant1 = get_tenant_model()(schema_name='tenant`1')
        tenant1.save()

        domain1 = get_tenant_domain_model()(tenant=tenant1, domain='something.test.com')
        domain1.save()

        connection.set_schema_to_public()

        tenant2 = get_tenant_model()(schema_name='Tenant_2')
        tenant2.save()

        domain2 = get_tenant_domain_model()(tenant=tenant2, domain='example.com')
        domain2.save()

        # go to tenant1's path
        connection.set_tenant(tenant1)

        # add some data, 2 DummyModels for tenant1
        DummyModel(name="Schemas are").save()
        DummyModel(name="awesome!").save()

        # switch temporarily to tenant2's path.
        # TENANT_LIMIT_SET_CALLS is off, so each of the 3 inserts is preceded by its
        # own `SET search_path` -- 6 statements, not 3. The SET was always issued;
        # it is now run on the caller's cursor on every driver, so it is counted.
        with self.assertNumQueries(6):
            with tenant_context(tenant2):
                # add some data, 3 DummyModels for tenant2
                DummyModel(name="Man,").save()
                DummyModel(name="testing").save()
                DummyModel(name="is great!").save()

        # we should be back to tenant1's path, test what we have (SET + COUNT)
        with self.assertNumQueries(2):
            self.assertEqual(2, DummyModel.objects.count())

        # switch back to tenant2's path (SET + COUNT)
        with self.assertNumQueries(2):
            with tenant_context(tenant2):
                self.assertEqual(3, DummyModel.objects.count())

        self.created = [domain2, domain1, tenant2, tenant1]

    @override_settings(TENANT_LIMIT_SET_CALLS=True)
    def test_switching_search_path_limited_calls(self):
        tenant1 = get_tenant_model()(schema_name='tenant1')
        tenant1.save()

        domain1 = get_tenant_domain_model()(tenant=tenant1, domain='something.test.com')
        domain1.save()

        connection.set_schema_to_public()

        tenant2 = get_tenant_model()(schema_name='tenant2')
        tenant2.save()

        domain2 = get_tenant_domain_model()(tenant=tenant2, domain='example.com')
        domain2.save()

        # set path is not executed when setting tenant so 0 queries expected
        with self.assertNumQueries(0):
            connection.set_tenant(tenant1)

        # switch temporarily to tenant2's path.
        # TENANT_LIMIT_SET_CALLS is on, so the SET runs once for the first cursor
        # after set_tenant cleared the cache, then the 3 inserts: 4 statements.
        with self.assertNumQueries(4):
            with tenant_context(tenant2):
                DummyModel(name="Man,").save()
                DummyModel(name="testing").save()
                DummyModel(name="is great!").save()

        # 0 queries as search path not set here
        with self.assertNumQueries(0):
            connection.set_tenant(tenant1)

        # set_tenant cleared the cache, so this re-issues the SET (SET + COUNT)
        with self.assertNumQueries(2):
            self.assertEqual(0, DummyModel.objects.count())

        # 0 queries as search path not set here
        with self.assertNumQueries(0):
            connection.set_tenant(tenant2)

        # as above: SET + COUNT
        with self.assertNumQueries(2):
            self.assertEqual(3, DummyModel.objects.count())

        self.created = [domain2, domain1, tenant2, tenant1]

    @override_settings(TENANT_LIMIT_SET_CALLS=True)
    def test_savepoint_rollback_reissues_search_path(self):
        """ROLLBACK TO SAVEPOINT reverts a SET issued after the savepoint; the cached
        search_path must not outlive it."""
        tenant1 = get_tenant_model()(schema_name='tenant1')
        tenant1.save()

        domain1 = get_tenant_domain_model()(tenant=tenant1, domain='something.test.com')
        domain1.save()

        connection.set_schema_to_public()

        tenant2 = get_tenant_model()(schema_name='tenant2')
        tenant2.save()

        domain2 = get_tenant_domain_model()(tenant=tenant2, domain='example.com')
        domain2.save()
        # Set before anything can fail, so a failure here doesn't leave the
        # schemas behind for the tests that follow.
        self.created = [domain2, domain1, tenant2, tenant1]

        connection.set_tenant(tenant1)
        DummyModel(name="tenant1 row").save()

        with transaction.atomic():
            with self.assertRaises(ValueError):
                with transaction.atomic():          # savepoint
                    connection.set_tenant(tenant2)  # SET is issued after the savepoint
                    DummyModel(name="tenant2 row").save()
                    raise ValueError

            # search_path is back on tenant1. Without clearing the cache this reads
            # tenant1's row while the connection says tenant2.
            self.assertEqual(0, DummyModel.objects.count())

    def test_switching_tenant_without_previous_tenant(self):
        tenant = get_tenant_model()(schema_name='test')
        tenant.save()

        domain = get_tenant_domain_model()(tenant=tenant, domain='something.test.com')
        domain.save()

        connection.tenant = None
        with tenant_context(tenant):
            DummyModel(name="No exception please").save()

        connection.tenant = None
        with schema_context(tenant.schema_name):
            DummyModel(name="Survived it!").save()

        self.created = [domain, tenant]

    def test_tenant_schema_behaves_as_decorator(self):
        tenant = get_tenant_model()(schema_name='test')
        tenant.save()

        domain = get_tenant_domain_model()(tenant=tenant, domain='something.test.com')
        domain.save()

        connection.tenant = None

        @tenant_context(tenant)
        def test_tenant_func():
            DummyModel(name='No exception please').save()

        test_tenant_func()

        connection.tenant = None

        @schema_context(tenant.schema_name)
        def test_schema_func():
            DummyModel(name='Survived it!').save()

        test_schema_func()

        self.created = [domain, tenant]

    def test_tenant_schema_creation_with_sql_keyword_name(self):
        tenant = get_tenant_model()(schema_name='select')
        tenant.save()

        self.assertTrue(schema_exists(tenant.schema_name))

        self.created = [tenant]

    def test_tenant_schema_creation_with_only_numbers_name(self):
        tenant = get_tenant_model()(schema_name='123')
        tenant.save()

        self.assertTrue(schema_exists(tenant.schema_name))

        self.created = [tenant]

    def test_tenant_schema_creation_with_special_chars(self):
        """Tests using special characters in schema name."""
        schema_names = ('test-hyphen', 'test@at', 'test`backtick', 'country_BD')

        Client = get_tenant_model()
        for schema_name in schema_names:
            tenant = Client(schema_name=schema_name)
            tenant.save()
            self.assertTrue(schema_exists(tenant.schema_name))


class BaseSyncTest(BaseTestCase):
    """
    Tests if the shared apps and the tenant apps get synced correctly
    depending on if the public schema or a tenant is being synced.
    """
    MIGRATION_TABLE_SIZE = 1

    SHARED_APPS = ('django_tenants',  # 2 tables
                   'customers',
                   'django.contrib.auth',  # 6 tables
                   'django.contrib.contenttypes', )  # 1 table
    TENANT_APPS = ('django.contrib.sessions', )

    def setUp(self):
        super().setUp()
        # Django calls syncdb by default for the test database, but we want
        # a blank public schema for this set of tests.
        connection.set_schema_to_public()
        with connection.cursor() as cursor:
            cursor.execute('DROP SCHEMA %s CASCADE; CREATE SCHEMA %s;'
                           % (get_public_schema_name(), get_public_schema_name(), ))

        self.sync_shared()


class TenantSyncTest(BaseSyncTest):
    def test_shared_apps_does_not_sync_tenant_apps(self):
        """
        Tests that if an app is in SHARED_APPS, it does not get synced to
        the a tenant schema.
        """
        shared_tables = self.get_tables_list_in_schema(get_public_schema_name())
        self.assertEqual(2 + 6 + 1 + self.MIGRATION_TABLE_SIZE, len(shared_tables))
        self.assertNotIn('django_session', shared_tables)

    def test_tenant_apps_does_not_sync_shared_apps(self):
        """
        Tests that if an app is in TENANT_APPS, it does not get synced to
        the public schema.
        """
        tenant = get_tenant_model()(schema_name='test')
        tenant.save()

        domain = get_tenant_domain_model()(tenant=tenant, domain='arbitrary.test.com')
        domain.save()

        tenant_tables = self.get_tables_list_in_schema(tenant.schema_name)
        self.assertEqual(1 + self.MIGRATION_TABLE_SIZE, len(tenant_tables))
        self.assertIn('django_session', tenant_tables)

        connection.set_schema_to_public()
        domain.delete()
        tenant.delete(force_drop=True)


class TestSyncTenantsWithAuth(BaseSyncTest):
    SHARED_APPS = ('django_tenants',  # 2 tables
                   'customers',
                   'django.contrib.auth',  # 6 tables
                   'django.contrib.contenttypes',  # 1 table
                   'django.contrib.sessions', )  # 1 table
    TENANT_APPS = ('django.contrib.sessions', )  # 1 table

    @classmethod
    def _pre_setup(cls):
        cls.sync_shared()
        super()._pre_setup()

    def test_tenant_apps_and_shared_apps_can_have_the_same_apps(self):
        """
        Tests that both SHARED_APPS and TENANT_APPS can have apps in common.
        In this case they should get synced to both tenant and public schemas.
        """
        tenant = get_tenant_model()(schema_name='test')
        tenant.save()

        domain = get_tenant_domain_model()(tenant=tenant, domain='arbitrary.test.com')
        domain.save()

        shared_tables = self.get_tables_list_in_schema(get_public_schema_name())
        tenant_tables = self.get_tables_list_in_schema(tenant.schema_name)
        self.assertEqual(2 + 6 + 1 + 1 + self.MIGRATION_TABLE_SIZE, len(shared_tables))
        self.assertIn('django_session', shared_tables)
        self.assertEqual(1 + self.MIGRATION_TABLE_SIZE, len(tenant_tables))
        self.assertIn('django_session', tenant_tables)


class TestSyncTenantsNoAuth(BaseSyncTest):
    SHARED_APPS = ('django_tenants',  # 2 tables
                   'customers',
                   'django.contrib.contenttypes', )  # 1 table
    TENANT_APPS = ('django.contrib.sessions', )  # 1 table

    def test_content_types_is_not_mandatory(self):
        """
        Tests that even if content types is in SHARED_APPS, it's
        not required in TENANT_APPS.
        """
        tenant = get_tenant_model()(schema_name='test')
        tenant.save()
        domain = get_tenant_domain_model()(tenant=tenant, domain='something.test.com')
        domain.save()

        shared_tables = self.get_tables_list_in_schema(get_public_schema_name())
        tenant_tables = self.get_tables_list_in_schema(tenant.schema_name)
        self.assertEqual(2 + 1 + self.MIGRATION_TABLE_SIZE, len(shared_tables))
        self.assertIn('django_session', tenant_tables)
        self.assertEqual(1 + self.MIGRATION_TABLE_SIZE, len(tenant_tables))
        self.assertIn('django_session', tenant_tables)


class SharedAuthTest(BaseTestCase):
    def setUp(self):
        super().setUp()

        settings.SHARED_APPS = ('django_tenants',
                                'customers',
                                'django.contrib.auth',
                                'django.contrib.contenttypes', )
        settings.TENANT_APPS = ('dts_test_app', )
        settings.INSTALLED_APPS = settings.SHARED_APPS + settings.TENANT_APPS
        self.sync_shared()
        self.public_tenant = get_tenant_model()(schema_name=get_public_schema_name())
        self.public_tenant.save()
        self.public_domain = get_tenant_domain_model()(tenant=self.public_tenant, domain='test.com')
        self.public_domain.save()

        # Create a tenant
        self.tenant = get_tenant_model()(schema_name='tenant')
        self.tenant.save()
        self.domain = get_tenant_domain_model()(tenant=self.tenant, domain='tenant.test.com')
        self.domain.save()

        # Create some users
        with schema_context(get_public_schema_name()):  # this could actually also be executed inside a tenant
            self.user1 = User(username='arbitrary-1', email="arb1@test.com")
            self.user1.save()
            self.user2 = User(username='arbitrary-2', email="arb2@test.com")
            self.user2.save()

        # Create instances on the tenant that point to the users on public
        with tenant_context(self.tenant):
            self.d1 = ModelWithFkToPublicUser(user=self.user1)
            self.d1.save()
            self.d2 = ModelWithFkToPublicUser(user=self.user2)
            self.d2.save()

    def tearDown(self):
        connection.set_schema_to_public()
        self.public_domain.delete()
        self.public_tenant.delete()
        self.domain.delete()
        self.tenant.delete(force_drop=True)

        super().tearDown()

    def test_cross_schema_constraint_gets_created(self):
        """
        Tests that a foreign key constraint gets created even for cross schema references.
        """
        sql = """
        SELECT
            tc.constraint_name, tc.table_name, kcu.column_name,
            ccu.table_name AS foreign_table_name,
            ccu.column_name AS foreign_column_name
        FROM
            information_schema.table_constraints AS tc
            JOIN information_schema.key_column_usage AS kcu
              ON tc.constraint_schema = kcu.constraint_schema AND tc.constraint_name = kcu.constraint_name
            JOIN information_schema.constraint_column_usage AS ccu
              ON tc.constraint_schema = ccu.constraint_schema AND ccu.constraint_name = tc.constraint_name
        WHERE
            constraint_type = 'FOREIGN KEY' AND
            tc.table_name=%s AND
            ccu.table_schema=%s AND
            ccu.constraint_schema=%s
        """
        cursor = connection.cursor()
        cursor.execute(
            sql,
            (
                ModelWithFkToPublicUser._meta.db_table,
                self.public_tenant.schema_name,
                self.tenant.schema_name
            )
        )
        fk_constraints = cursor.fetchall()
        self.assertEqual(1, len(fk_constraints))

        # The foreign key should reference the primary key of the user table
        fk = fk_constraints[0]
        self.assertEqual(User._meta.db_table, fk[3])
        self.assertEqual('id', fk[4])

    def test_direct_relation_to_public(self):
        """
        Tests that a forward relationship through a foreign key to public from a model inside TENANT_APPS works.
        """
        with tenant_context(self.tenant):
            self.assertEqual(User.objects.get(pk=self.user1.id),
                             ModelWithFkToPublicUser.objects.get(pk=self.d1.id).user)
            self.assertEqual(User.objects.get(pk=self.user2.id),
                             ModelWithFkToPublicUser.objects.get(pk=self.d2.id).user)

    def test_reverse_relation_to_public(self):
        """
        Tests that a reverse relationship through a foreign keys to public from a model inside TENANT_APPS works.
        """
        with tenant_context(self.tenant):
            users = User.objects.all().select_related().order_by('id')
            self.assertEqual(ModelWithFkToPublicUser.objects.get(pk=self.d1.id),
                             users[0].modelwithfktopublicuser_set.all()[:1].get())
            self.assertEqual(ModelWithFkToPublicUser.objects.get(pk=self.d2.id),
                             users[1].modelwithfktopublicuser_set.all()[:1].get())


class TenantTestCaseTest(BaseTestCase, TenantTestCase):
    """
    Tests that the tenant created inside TenantTestCase persists on
    all functions.
    """

    def test_tenant_survives_after_method1(self):
        # There is one tenant with schema name 'test' in the database, the one created by TenantTestCase
        self.assertEqual(1, get_tenant_model().objects.filter(
            schema_name=TenantTestCase.get_test_schema_name()
        ).count())

    def test_tenant_survives_after_method2(self):
        # The same tenant still exists even after the previous method call
        self.assertEqual(1, get_tenant_model().objects.filter(
            schema_name=TenantTestCase.get_test_schema_name()
        ).count())


class TenantManagerMethodsTestCaseTest(BaseTestCase):
    """
    Tests manager's delete method.
    """
    def test_manager_method_deletes_schema(self):
        Client = get_tenant_model()
        Client.auto_drop_schema = True
        tenant = Client(schema_name='test')
        tenant.save()
        self.assertTrue(schema_exists(tenant.schema_name))

        domain = get_tenant_domain_model()(tenant=tenant, domain='something.test.com')
        domain.save()

        Client.objects.filter(pk=tenant.pk).delete()
        self.assertFalse(schema_exists(tenant.schema_name))


class TenantRenameSchemaTest(BaseTestCase):

    def test_rename_schema_ok(self):
        Client = get_tenant_model()
        tenant = Client(schema_name='test')
        tenant.save()
        self.assertTrue(schema_exists(tenant.schema_name))
        domain = get_tenant_domain_model()(tenant=tenant, domain='something.test.com')
        domain.save()
        schema_rename(tenant=Client.objects.filter(pk=tenant.pk).first(), new_schema_name='new_name')
        self.assertFalse(schema_exists('test'))
        self.assertTrue(schema_exists('new_name'))

    def test_rename_schema_numbers(self):
        Client = get_tenant_model()
        tenant = Client(schema_name='1234_test')
        tenant.save()
        self.assertTrue(schema_exists(tenant.schema_name))
        domain = get_tenant_domain_model()(tenant=tenant, domain='something.test.com')
        domain.save()
        schema_rename(tenant=Client.objects.filter(pk=tenant.pk).first(), new_schema_name='4321_new_name')
        self.assertFalse(schema_exists('1234_test'))
        self.assertTrue(schema_exists('4321_new_name'))

    def test_rename_schema_rejects_quotes(self):
        Client = get_tenant_model()
        tenant = Client(schema_name='rename_quotes')
        tenant.save()
        domain = get_tenant_domain_model()(tenant=tenant, domain='something.test.com')
        domain.save()
        with self.assertRaises(ValidationError):
            schema_rename(tenant=Client.objects.filter(pk=tenant.pk).first(),
                          new_schema_name='new_name" RENAME TO "other')
        self.assertTrue(schema_exists('rename_quotes'))

        connection.set_schema_to_public()
        domain.delete()
        tenant.delete(force_drop=True)


class SchemaNameInjectionTest(BaseTestCase):

    def test_tenant_with_legacy_invalid_name_can_be_saved_and_renamed(self):
        # Names that later versions reject (here one containing '/') must not
        # lock the tenant out of unrelated saves, and rename_schema must still
        # work as the documented way to recover.
        tenant = get_tenant_model()(schema_name='legacy_slash')
        tenant.save()
        cursor = connection.cursor()
        cursor.execute('ALTER SCHEMA "legacy_slash" RENAME TO "legacy/slash"')
        get_tenant_model().objects.filter(pk=tenant.pk).update(schema_name='legacy/slash')
        tenant.refresh_from_db()
        try:
            tenant.name = 'unrelated change'
            tenant.save()
            schema_rename(tenant, 'legacy_fixed')
            self.assertTrue(schema_exists('legacy_fixed'))
            self.assertFalse(schema_exists('legacy/slash'))
            self.assertEqual(get_tenant_model().objects.get(pk=tenant.pk).schema_name, 'legacy_fixed')
        finally:
            connection.set_schema_to_public()
            tenant.delete(force_drop=True)

    def test_copy_made_by_clearing_pk_checks_case_insensitive_uniqueness(self):
        tenant = get_tenant_model()(schema_name='casecopy')
        tenant.save()
        try:
            copy = get_tenant_model().objects.get(pk=tenant.pk)
            copy.pk = None
            copy.schema_name = 'CASECOPY'
            copy.auto_create_schema = False
            with self.assertRaises(ValidationError):
                copy.save()
            self.assertEqual(get_tenant_model().objects.filter(schema_name__iexact='casecopy').count(), 1)
        finally:
            connection.set_schema_to_public()
            tenant.delete(force_drop=True)

    def test_multibyte_name_truncating_to_existing_schema_is_rejected(self):
        # PostgreSQL truncates identifiers to 63 bytes. 'victim' + 'b' is 64
        # bytes and would truncate to 'victim', giving the new tenant the
        # existing tenant's schema.
        victim_name = '\u00e9' * 31 + 'a'
        victim = get_tenant_model()(schema_name=victim_name)
        victim.save()
        domain = get_tenant_domain_model()(tenant=victim, domain='victim.test.com')
        domain.save()
        try:
            with self.assertRaises(ValidationError):
                get_tenant_model()(schema_name=victim_name + 'b').save()
            self.assertFalse(get_tenant_model().objects.filter(schema_name=victim_name + 'b').exists())
            # Rejecting the new tenant must not drop the existing tenant's schema.
            self.assertTrue(schema_exists(victim_name))

            # A tenant row that already has such a name (e.g. created before
            # upgrading) must not be able to drop the existing tenant's schema.
            attacker = get_tenant_model()(schema_name='placeholder')
            attacker.auto_create_schema = False
            attacker.save()
            get_tenant_model().objects.filter(pk=attacker.pk).update(schema_name=victim_name + 'b')
            attacker.refresh_from_db()
            with self.assertRaises(ValidationError):
                attacker.delete(force_drop=True)
            self.assertTrue(schema_exists(victim_name))
            get_tenant_model().objects.filter(pk=attacker.pk).delete()

            # Nor rename it: ALTER SCHEMA on the truncated name would rename
            # the existing tenant's schema to the attacker's new name.
            attacker = get_tenant_model()(schema_name='placeholder2')
            attacker.auto_create_schema = False
            attacker.save()
            get_tenant_model().objects.filter(pk=attacker.pk).update(schema_name=victim_name + 'b')
            attacker.refresh_from_db()
            with self.assertRaises(ValidationError):
                schema_rename(attacker, 'attacker_new_name')
            self.assertTrue(schema_exists(victim_name))
            self.assertFalse(schema_exists('attacker_new_name'))
            get_tenant_model().objects.filter(pk=attacker.pk).delete()

            # Copying a tenant row by clearing pk (clone_tenant
            # --clone_tenant_fields) is an insert and must be validated too.
            copy = get_tenant_model().objects.get(pk=victim.pk)
            copy.pk = None
            copy.schema_name = victim_name + 'b'
            copy.auto_create_schema = False
            with self.assertRaises(ValidationError):
                copy.save()

            # Renaming an existing tenant's schema_name through save() is
            # validated, and so is cloning into an invalid name.
            renamed = get_tenant_model().objects.get(pk=victim.pk)
            renamed.schema_name = victim_name + 'b'
            with self.assertRaises(ValidationError):
                renamed.save()
            with self.assertRaises(ValidationError):
                CloneSchema().clone_schema(victim_name, victim_name + 'b')
            self.assertTrue(schema_exists(victim_name))
        finally:
            connection.set_schema_to_public()
            domain.delete()
            victim.delete(force_drop=True)


    def test_search_path_rejects_injected_schema(self):
        tenant = get_tenant_model()(schema_name='tenant1')
        tenant.save()
        domain = get_tenant_domain_model()(tenant=tenant, domain='something.test.com')
        domain.save()

        # Previously interpolated as SET search_path = 'tenant1', 'public', ...
        connection.set_schema("tenant1', 'public")
        try:
            with self.assertRaises(ValidationError):
                DummyModel.objects.count()
        finally:
            connection.set_schema_to_public()

    def test_create_schema_rejects_injected_sql(self):
        tenant = get_tenant_model()(schema_name='tenant1"; CREATE SCHEMA "injected')
        with self.assertRaises(ValidationError):
            tenant.save()
        self.assertFalse(schema_exists('injected'))


class TenantSchemaNameCaseTest(BaseTestCase):
    """
    Schema names that differ only in case must not produce two tenants. #846
    """

    def test_tenant_differing_only_in_case_is_rejected(self):
        Client = get_tenant_model()
        tenant = Client(schema_name='case_test')
        tenant.save()

        with self.assertRaises(ValidationError):
            Client(schema_name='CASE_TEST').save()

        self.assertEqual(Client.objects.filter(schema_name__iexact='case_test').count(), 1)

    def test_saving_an_existing_tenant_does_not_collide_with_itself(self):
        Client = get_tenant_model()
        tenant = Client(schema_name='case_test')
        tenant.save()

        # The check runs on insert only, so re-saving must not see the tenant's
        # own row as a duplicate of itself.
        tenant.save()

        self.assertEqual(Client.objects.filter(schema_name='case_test').count(), 1)

    def test_tenants_that_already_collide_can_still_be_saved(self):
        Client = get_tenant_model()
        Client(schema_name='case_test').save()

        # Simulate a database that already holds a colliding pair from before the
        # check existed -- upgrading must not lock anyone out of their own tenant.
        other = Client(schema_name='case_test_2')
        other.save()
        Client.objects.filter(pk=other.pk).update(schema_name='CASE_TEST')

        other = Client.objects.get(pk=other.pk)
        other.auto_create_schema = False
        other.save()

        self.assertEqual(Client.objects.filter(schema_name__iexact='case_test').count(), 2)

    def test_schema_exists_is_case_sensitive_by_default(self):
        Client = get_tenant_model()
        Client(schema_name='case_test').save()

        # PostgreSQL created "case_test", not "CASE_TEST" -- they are distinct
        # schemas, so the default comparison must not conflate them.
        self.assertTrue(schema_exists('case_test'))
        self.assertFalse(schema_exists('CASE_TEST'))
        self.assertTrue(schema_exists('CASE_TEST', case_sensitive=False))

    def test_rename_schema_to_name_differing_only_in_case_is_rejected(self):
        Client = get_tenant_model()
        tenant = Client(schema_name='case_test')
        tenant.save()

        with self.assertRaisesRegex(ValidationError, 'New schema name already exists'):
            schema_rename(tenant=Client.objects.filter(pk=tenant.pk).first(),
                          new_schema_name='CASE_TEST')

        self.assertTrue(schema_exists('case_test'))


class CloneSchemaTest(BaseTestCase):
    def test_clone_schema(self):
        Client = get_tenant_model()
        tenant = Client(schema_name='source')
        tenant.save()
        self.assertTrue(schema_exists(tenant.schema_name))

        domain = get_tenant_domain_model()(tenant=tenant, domain='source.test.com')
        domain.save()
        clone_schema = CloneSchema()
        clone_schema.clone_schema(base_schema_name='source', new_schema_name='destination')

        self.assertTrue(schema_exists('source'))
        self.assertTrue(schema_exists('destination'))

    def test_clone_schema_with_existing_records_and_add_new_records_to_resulting_schema(self):
        """
        Exercises the scenario where the source schema contains records in a shared app which
        get cloned in the destination schema but the value of the PK column remains at 1 which
        causes duplicate key errors.
        See https://github.com/django-tenants/django-tenants/issues/831
        """
        Client = get_tenant_model()
        tenant = Client(schema_name='s1')
        tenant.save()

        domain = get_tenant_domain_model()(tenant=tenant, domain='s1.test.com')
        domain.save()
        self.assertTrue(schema_exists(tenant.schema_name))

        # add some records to the source schema
        with tenant_context(tenant):
            self.assertFalse(DummyModel.objects.filter(name='Administrator').exists())
            self.assertFalse(DummyModel.objects.filter(name='Tester').exists())
            DummyModel(name='Administrator').save()
            DummyModel(name='Tester').save()

        clone_schema = CloneSchema()
        clone_schema.clone_schema(base_schema_name='s1', new_schema_name='d1')
        self.assertTrue(schema_exists('destination'))

        # add some records to the destination schema
        with schema_context('d1'):
            self.assertTrue(DummyModel.objects.filter(name='Administrator').exists())
            self.assertTrue(DummyModel.objects.filter(name='Tester').exists())

            DummyModel(name='Moderator').save()

    def test_clone_schema_where_an_identity_sequence_name_does_not_match_its_table(self):
        """
        Exercises the scenario where a table's IDENTITY sequence is not named after the table
        that owns it. Postgres derives the sequence name when the column is created and never
        revisits it, so ``ALTER TABLE ... RENAME`` -- i.e. any Django ``RenameModel`` -- leaves
        the sequence behind under the table's old name.

        The destination's sequences are created fresh by ``CREATE TABLE ... (LIKE ...
        INCLUDING ALL)``, so they are named after the *current* table. Assuming the source's
        sequence name also exists in the destination therefore fails with
        ``relation "<dest>.<old name>_id_seq" does not exist``.
        """
        Client = get_tenant_model()
        tenant = Client(schema_name='s2')
        tenant.save()

        domain = get_tenant_domain_model()(tenant=tenant, domain='s2.test.com')
        domain.save()

        with tenant_context(tenant):
            DummyModel(name='Administrator').save()
            DummyModel(name='Tester').save()

        table = DummyModel._meta.db_table
        with connection.cursor() as cursor:
            # Reproduce the state a historical RenameModel leaves behind: the identity
            # sequence keeps the name it was given under the model's old table name.
            cursor.execute(
                "ALTER SEQUENCE s2.%s RENAME TO legacy_dummy_id_seq" % (table + '_id_seq')
            )

        clone_schema = CloneSchema()
        clone_schema.clone_schema(base_schema_name='s2', new_schema_name='d2')

        self.assertTrue(schema_exists('d2'))

        # The clone's sequence must carry the source's last value over, otherwise inserting
        # into the clone re-uses primary keys that the cloned rows already occupy.
        with schema_context('d2'):
            self.assertEqual(DummyModel.objects.count(), 2)
            moderator = DummyModel(name='Moderator')
            moderator.save()
            self.assertEqual(moderator.pk, 3)

    def test_clone_schema_inside_an_atomic_block(self):
        """``clone_schema`` must be callable from inside ``transaction.atomic()``.

        It used to call ``transaction.commit()``, which raises
        ``TransactionManagementError`` inside an atomic block -- so cloning was impossible
        from anything that wraps its work in a transaction: the Django admin's
        ``save_model``, a view under ``ATOMIC_REQUESTS``, or a plain ``TestCase``.
        See issues #1155 and #694.
        """
        Client = get_tenant_model()
        tenant = Client(schema_name='s3')
        tenant.save()

        domain = get_tenant_domain_model()(tenant=tenant, domain='s3.test.com')
        domain.save()

        with tenant_context(tenant):
            DummyModel(name='Administrator').save()

        with transaction.atomic():
            CloneSchema().clone_schema(base_schema_name='s3', new_schema_name='d3')

        self.assertTrue(schema_exists('d3'))
        with schema_context('d3'):
            self.assertTrue(DummyModel.objects.filter(name='Administrator').exists())

    def test_clone_schema_owned_by_a_role_whose_name_needs_quoting(self):
        """Role names are interpolated into DDL and must be quoted.

        A role containing a hyphen is a syntax error unquoted, so cloning a schema owned by
        one failed on ``CREATE SCHEMA ... AUTHORIZATION``. See issue #1189.
        """
        role = 'dts-role-with-hyphen'
        with connection.cursor() as cursor:
            try:
                cursor.execute('CREATE ROLE "%s"' % role)
            except Exception as e:  # noqa: BLE001 - needs CREATEROLE, which not every CI user has
                self.skipTest('cannot create a test role: %s' % e)
        self.addCleanup(self._drop_role, role)

        Client = get_tenant_model()
        tenant = Client(schema_name='s4')
        tenant.save()
        get_tenant_domain_model()(tenant=tenant, domain='s4.test.com').save()

        with tenant_context(tenant):
            DummyModel(name='Administrator').save()

        with connection.cursor() as cursor:
            cursor.execute('ALTER SCHEMA s4 OWNER TO "%s"' % role)
            # A standalone sequence too: seqowner comes back unquoted from pg_get_userbyid,
            # where tblowner is already double-quoted by its SELECT. An identity sequence
            # cannot be reowned separately from its table, hence a free-standing one.
            cursor.execute('CREATE SEQUENCE s4.standalone_seq')
            cursor.execute('ALTER SEQUENCE s4.standalone_seq OWNER TO "%s"' % role)

        CloneSchema().clone_schema(base_schema_name='s4', new_schema_name='d4')

        self.assertTrue(schema_exists('d4'))
        with schema_context('d4'):
            self.assertTrue(DummyModel.objects.filter(name='Administrator').exists())

    def test_clone_schema_whose_name_needs_quoting_with_a_partial_index(self):
        """A partial index in a schema whose name needs quoting.

        pg_get_tabledef() -- used for a table with a column CREATE TABLE LIKE cannot copy, such as a
        user-defined type -- decided whether an index was partial by comparing
        ``relnamespace::regnamespace::text``, which quotes a hyphenated name, with the raw schema
        name. It never matched, the index's TABLESPACE was put after its WHERE, and the clone failed
        with: syntax error at or near "TABLESPACE".
        """
        Client = get_tenant_model()
        tenant = Client(schema_name='s5-hyphen')
        tenant.save()
        get_tenant_domain_model()(tenant=tenant, domain='s5.test.com').save()

        with connection.cursor() as cursor:
            # An enum is information_schema's USER-DEFINED, which sends the table through pg_get_tabledef().
            cursor.execute('CREATE TYPE "s5-hyphen".flag_kind AS ENUM (\'a\', \'b\')')
            cursor.execute(
                'CREATE TABLE "s5-hyphen".flagged (id serial PRIMARY KEY, kind "s5-hyphen".flag_kind, flag boolean)'
            )
            cursor.execute('CREATE UNIQUE INDEX flagged_one_flag ON "s5-hyphen".flagged (flag) WHERE flag')

        CloneSchema().clone_schema(base_schema_name='s5-hyphen', new_schema_name='d5-hyphen')

        with connection.cursor() as cursor:
            cursor.execute(
                "SELECT indexdef FROM pg_indexes WHERE schemaname = 'd5-hyphen' AND indexname = 'flagged_one_flag'"
            )
            row = cursor.fetchone()
        self.assertIsNotNone(row)
        self.assertIn('WHERE flag', row[0])

    @staticmethod
    def _row_security(schema):
        """Each table's name with its ENABLE and FORCE ROW LEVEL SECURITY flags."""
        with connection.cursor() as cursor:
            cursor.execute(
                "SELECT c.relname, c.relrowsecurity, c.relforcerowsecurity FROM pg_class c "
                "JOIN pg_namespace n ON n.oid = c.relnamespace "
                "WHERE n.nspname = %s AND c.relkind IN ('r', 'p') ORDER BY 1", [schema]
            )
            return cursor.fetchall()

    def test_clone_schema_keeps_row_level_security(self):
        """A clone's tables have row-level security enabled, and forced, exactly where the source's do.

        clone_schema() enabled it only from inside its loop over the source's policies, for a table it then
        looked up by ``quote_ident()`` of its name and with relkind 'r'. So the clone's table was left with
        row-level security off, and its policies not enforced, when the source table's name needs quoting,
        when it is partitioned, or when it has row-level security on and no policies (which denies every row to
        everyone but its owner). FORCE ROW LEVEL SECURITY was never copied.
        """
        Client = get_tenant_model()
        tenant = Client(schema_name='s13')
        tenant.save()
        get_tenant_domain_model()(tenant=tenant, domain='s13.test.com').save()

        with connection.cursor() as cursor:
            cursor.execute('CREATE TABLE s13.plain (id int, owner text)')
            cursor.execute('ALTER TABLE s13.plain ENABLE ROW LEVEL SECURITY')
            cursor.execute('CREATE POLICY own ON s13.plain USING (owner = current_user)')

            cursor.execute('CREATE TABLE s13."Secret" (id int, owner text)')
            cursor.execute('ALTER TABLE s13."Secret" ENABLE ROW LEVEL SECURITY')
            cursor.execute('CREATE POLICY own ON s13."Secret" USING (owner = current_user)')

            cursor.execute('CREATE TABLE s13.no_policies (id int)')
            cursor.execute('ALTER TABLE s13.no_policies ENABLE ROW LEVEL SECURITY')

            cursor.execute('CREATE TABLE s13.forced (id int, owner text)')
            cursor.execute('ALTER TABLE s13.forced ENABLE ROW LEVEL SECURITY')
            cursor.execute('ALTER TABLE s13.forced FORCE ROW LEVEL SECURITY')
            cursor.execute('CREATE POLICY own ON s13.forced USING (owner = current_user)')

            cursor.execute('CREATE TABLE s13.parted (id int NOT NULL, owner text) PARTITION BY RANGE (id)')
            cursor.execute('CREATE TABLE s13.parted_low PARTITION OF s13.parted FOR VALUES FROM (0) TO (100)')
            cursor.execute('ALTER TABLE s13.parted ENABLE ROW LEVEL SECURITY')
            cursor.execute('CREATE POLICY own ON s13.parted USING (owner = current_user)')

            cursor.execute("INSERT INTO s13.forced VALUES (1, current_user)")

        CloneSchema().clone_schema(base_schema_name='s13', new_schema_name='d13')

        expected = [('Secret', True, False), ('forced', True, True), ('no_policies', True, False),
                    ('parted', True, False), ('parted_low', False, False), ('plain', True, False)]
        tables = [table for table, _, _ in expected]
        self.assertEqual([row for row in self._row_security('s13') if row[0] in tables], expected)
        self.assertEqual([row for row in self._row_security('d13') if row[0] in tables], expected)
        with connection.cursor() as cursor:
            cursor.execute('SELECT id FROM d13.forced')
            self.assertEqual(cursor.fetchall(), [(1,)])

    @staticmethod
    def _policies(schema, table):
        """Each policy's name, roles, USING and WITH CHECK, read with the search path at public."""
        connection.set_schema_to_public()
        with connection.cursor() as cursor:
            cursor.execute(
                "SELECT p.polname, ARRAY(SELECT rolname::text FROM pg_roles WHERE oid = ANY (p.polroles) ORDER BY 1), "
                "pg_get_expr(p.polqual, p.polrelid), pg_get_expr(p.polwithcheck, p.polrelid) "
                "FROM pg_policy p JOIN pg_class c ON c.oid = p.polrelid JOIN pg_namespace n ON n.oid = c.relnamespace "
                "WHERE n.nspname = %s AND c.relname = %s ORDER BY 1", [schema, table]
            )
            return cursor.fetchall()

    @staticmethod
    def _drop_policy_role(role):
        connection.set_schema_to_public()
        with connection.cursor() as cursor:
            cursor.execute('DROP OWNED BY "%s"' % role)
            cursor.execute('DROP ROLE IF EXISTS "%s"' % role)

    def test_clone_schema_policies_refer_to_the_clone_tables(self):
        """A cloned policy reads the clone's tables, keeps its text and roles, and applies to the clone's table.

        clone_schema() built CREATE POLICY from pg_policies with the search path empty, so a table of the source
        schema the policy reads came out as ``s14.members`` and the clone's rows were filtered by the source
        tenant's data. Its role list was not quoted, so a mixed-case role folded to another role's name.
        """
        role = 'Rls_Mixed_%s' % uuid.uuid4().hex[:8]  # roles are cluster-wide: keep concurrent runs apart
        with connection.cursor() as cursor:
            cursor.execute('CREATE ROLE "%s"' % role)
        self.addCleanup(self._drop_policy_role, role)

        Client = get_tenant_model()
        tenant = Client(schema_name='s14')
        tenant.save()
        get_tenant_domain_model()(tenant=tenant, domain='s14.test.com').save()

        with connection.cursor() as cursor:
            cursor.execute('CREATE TABLE s14.members (name text)')
            cursor.execute('CREATE TABLE s14.docs (id int, owner text)')
            cursor.execute('ALTER TABLE s14.docs ENABLE ROW LEVEL SECURITY')
            cursor.execute(
                'CREATE POLICY members_only ON s14.docs TO "%s" '
                "USING (owner IN (SELECT name FROM s14.members) AND owner <> 's14.secret') "
                'WITH CHECK (owner IN (SELECT name FROM s14.members))' % role
            )
            cursor.execute("COMMENT ON POLICY members_only ON s14.docs IS 'members see their own'")

        CloneSchema().clone_schema(base_schema_name='s14', new_schema_name='d14')

        [(name, roles, using, check)] = self._policies('d14', 'docs')
        self.assertEqual((name, roles), ('members_only', [role]))
        for expression in (using, check):
            self.assertIn('d14.members', expression)
            self.assertNotIn('s14.members', expression)
        self.assertIn("'s14.secret'", using)
        with connection.cursor() as cursor:
            cursor.execute(
                "SELECT obj_description(p.oid, 'pg_policy') FROM pg_policy p JOIN pg_class c ON c.oid = p.polrelid "
                "JOIN pg_namespace n ON n.oid = c.relnamespace WHERE n.nspname = 'd14' AND c.relname = 'docs'"
            )
            self.assertEqual(cursor.fetchone()[0], 'members see their own')

    def test_clone_schema_policy_that_reads_a_materialized_view(self):
        """A policy reading a materialized view is cloned, reading the clone's materialized view.

        With data copied, the materialized views are only created as the rows are, so the policies are created
        after that.
        """
        Client = get_tenant_model()
        tenant = Client(schema_name='s17')
        tenant.save()
        get_tenant_domain_model()(tenant=tenant, domain='s17.test.com').save()

        with connection.cursor() as cursor:
            cursor.execute('CREATE TABLE s17.members (name text)')
            cursor.execute('CREATE MATERIALIZED VIEW s17.member_names AS SELECT name FROM s17.members')
            cursor.execute('CREATE TABLE s17.docs (id int, owner text)')
            cursor.execute('ALTER TABLE s17.docs ENABLE ROW LEVEL SECURITY')
            cursor.execute('CREATE POLICY members_only ON s17.docs USING (owner IN (SELECT name FROM s17.member_names))')

        CloneSchema().clone_schema(base_schema_name='s17', new_schema_name='d17')

        [(name, _, using, _)] = self._policies('d17', 'docs')
        self.assertEqual(name, 'members_only')
        self.assertIn('d17.member_names', using)

    def test_clone_schema_refuses_a_policy_that_would_still_read_the_source(self):
        """A clone whose policy would still read the source schema is refused, not finished.

        A source table named like a catalogue relation is hidden by pg_catalog when the policy is read, so it
        comes out qualified with the source schema and the clone's policy would read the source tenant's table.
        The source schema's name needs quoting: pg_identify_object() returns schema names quoted.
        """
        Client = get_tenant_model()
        tenant = Client(schema_name='s16-hyphen')
        tenant.save()
        get_tenant_domain_model()(tenant=tenant, domain='s16-hyphen.test.com').save()

        with connection.cursor() as cursor:
            cursor.execute('CREATE TABLE "s16-hyphen".pg_class (name text)')
            cursor.execute('CREATE TABLE "s16-hyphen".docs (id int, owner text)')
            cursor.execute('ALTER TABLE "s16-hyphen".docs ENABLE ROW LEVEL SECURITY')
            cursor.execute('CREATE POLICY members_only ON "s16-hyphen".docs USING (owner IN (SELECT name FROM "s16-hyphen".pg_class))')

        with self.assertRaisesMessage(Exception, 'still refer to objects in source schema'):
            CloneSchema().clone_schema(base_schema_name='s16-hyphen', new_schema_name='d16')
        self.assertFalse(schema_exists('d16'))

    def test_clone_schema_functions_search_the_clone_not_the_source(self):
        """A function pinned to the source schema with SET search_path is pinned to the clone instead.

        Otherwise the clone's function, and every view, default or policy using it, reads the source tenant's
        tables. Other schemas in the path are kept, in order, and schema names that need quoting work. A routine
        hardened with an empty search_path is left alone.
        """
        Client = get_tenant_model()
        tenant = Client(schema_name='s18-hyphen')
        tenant.save()
        get_tenant_domain_model()(tenant=tenant, domain='s18-hyphen.test.com').save()

        with connection.cursor() as cursor:
            cursor.execute('CREATE TABLE "s18-hyphen".notes (body text)')
            cursor.execute("INSERT INTO \"s18-hyphen\".notes VALUES ('source secret')")
            cursor.execute('CREATE FUNCTION "s18-hyphen".all_notes() RETURNS SETOF text LANGUAGE sql '
                           'SET search_path = "s18-hyphen", public AS $$ SELECT body FROM notes $$')
            cursor.execute('CREATE FUNCTION "s18-hyphen".note_count(n int) RETURNS bigint LANGUAGE plpgsql '
                           'SET search_path = pg_catalog, "s18-hyphen" '
                           'AS $$ BEGIN RETURN (SELECT count(*) + n FROM notes); END $$')
            cursor.execute('CREATE PROCEDURE "s18-hyphen".add_note(b text) LANGUAGE sql '
                           'SET search_path = "s18-hyphen" AS $$ INSERT INTO notes VALUES (b) $$')
            cursor.execute('CREATE FUNCTION "s18-hyphen".hardened() RETURNS int LANGUAGE sql '
                           "SET search_path = '' AS $$ SELECT 1 $$")

        CloneSchema().clone_schema(base_schema_name='s18-hyphen', new_schema_name='d18')

        with connection.cursor() as cursor:
            cursor.execute("""SELECT p.proname, p.proconfig FROM pg_proc p JOIN pg_namespace n ON n.oid = p.pronamespace
                              WHERE n.nspname = 'd18' ORDER BY p.proname""")
            self.assertEqual(cursor.fetchall(), [
                ('add_note', ['search_path=d18']),
                ('all_notes', ['search_path=d18, public']),
                ('hardened', ['search_path=""']),
                ('note_count', ['search_path=pg_catalog, d18']),
            ])
            cursor.execute("INSERT INTO \"s18-hyphen\".notes VALUES ('added to the source after the clone')")
            cursor.execute('SELECT * FROM d18.all_notes()')
            self.assertEqual(cursor.fetchall(), [('source secret',)])
            cursor.execute("CALL d18.add_note('clone note')")
            cursor.execute('SELECT * FROM d18.notes ORDER BY body')
            self.assertEqual(cursor.fetchall(), [('clone note',), ('source secret',)])
            cursor.execute('SELECT count(*) FROM "s18-hyphen".notes')
            self.assertEqual(cursor.fetchone(), (2,))

    def test_clone_schema_routines_bind_to_the_clone_when_created(self):
        """What Postgres binds when a routine is created binds to the clone's objects, not the source's.

        That is SQL-standard bodies (BEGIN ATOMIC and RETURN), argument defaults and an aggregate's transition
        function: none of them looks at the search path again when called. A function calling one created after
        it is cloned too. An unqualified name in a routine finds the clone's object even when public has one of
        the same name, while a name only public has still finds public's. A routine taking one of the schema's own
        types keeps its privileges and comment, and one taking or returning a view's row type is cloned too, as is
        an aggregate whose sort operator is in public.
        """
        self.addCleanup(self._drop_public_functions)
        Client = get_tenant_model()
        tenant = Client(schema_name='s21-hyphen')
        tenant.save()
        get_tenant_domain_model()(tenant=tenant, domain='s21-hyphen.test.com').save()

        with connection.cursor() as cursor:
            cursor.execute('CREATE TABLE "s21-hyphen".notes (body text)')
            cursor.execute("INSERT INTO \"s21-hyphen\".notes VALUES ('source secret')")
            cursor.execute('CREATE FUNCTION "s21-hyphen".atomic_count() RETURNS bigint LANGUAGE sql '
                           'BEGIN ATOMIC SELECT count(*) FROM "s21-hyphen".notes; END')
            cursor.execute('CREATE FUNCTION "s21-hyphen".return_count() RETURNS bigint LANGUAGE sql '
                           'RETURN (SELECT count(*) FROM "s21-hyphen".notes)')
            cursor.execute('CREATE FUNCTION "s21-hyphen".with_default(n bigint DEFAULT "s21-hyphen".atomic_count()) '
                           'RETURNS bigint LANGUAGE sql RETURN n')
            # Replacing it moves its pg_proc row after with_default's, which needs it to exist when created.
            cursor.execute('CREATE OR REPLACE FUNCTION "s21-hyphen".atomic_count() RETURNS bigint LANGUAGE sql '
                           'BEGIN ATOMIC SELECT count(*) FROM "s21-hyphen".notes; END')
            cursor.execute('CREATE FUNCTION "s21-hyphen".add_up(acc bigint, x bigint) RETURNS bigint LANGUAGE sql '
                           'RETURN acc + x')
            cursor.execute('CREATE AGGREGATE "s21-hyphen".total(bigint) (sfunc = "s21-hyphen".add_up, stype = bigint)')
            cursor.execute('CREATE FUNCTION "s21-hyphen".z_callee() RETURNS int LANGUAGE sql AS $$ SELECT 1 $$')
            cursor.execute('CREATE FUNCTION "s21-hyphen".a_caller() RETURNS int LANGUAGE sql '
                           'AS $$ SELECT "s21-hyphen".z_callee() $$')
            cursor.execute('CREATE TYPE "s21-hyphen".mood AS ENUM (\'happy\', \'sad\')')
            cursor.execute('CREATE FUNCTION "s21-hyphen".is_happy(m "s21-hyphen".mood) RETURNS boolean LANGUAGE sql '
                           "RETURN m = 'happy'")
            cursor.execute('COMMENT ON FUNCTION "s21-hyphen".is_happy("s21-hyphen".mood) IS \'mood check\'')
            cursor.execute("CREATE FUNCTION public.dt_clone_test_helper() RETURNS text LANGUAGE sql RETURN 'public'")
            cursor.execute("CREATE FUNCTION public.dt_clone_test_public_only() RETURNS text LANGUAGE sql "
                           "RETURN 'public only'")
            cursor.execute("CREATE FUNCTION \"s21-hyphen\".dt_clone_test_helper() RETURNS text LANGUAGE sql RETURN 'tenant'")
            cursor.execute('CREATE FUNCTION "s21-hyphen".helped() RETURNS text LANGUAGE sql '
                           'BEGIN ATOMIC SELECT "s21-hyphen".dt_clone_test_helper() || public.dt_clone_test_public_only(); END')
            # Replacing it moves its pg_proc row after helped's, so helped is created first, when public already
            # has a function of that name and the clone does not yet.
            cursor.execute("CREATE OR REPLACE FUNCTION \"s21-hyphen\".dt_clone_test_helper() RETURNS text LANGUAGE sql "
                           "RETURN 'tenant'")
            cursor.execute('CREATE VIEW "s21-hyphen".note_view AS SELECT body FROM "s21-hyphen".notes')
            cursor.execute('CREATE FUNCTION "s21-hyphen".body_of(n "s21-hyphen".note_view) RETURNS text LANGUAGE sql '
                           'RETURN n.body')
            cursor.execute('CREATE FUNCTION "s21-hyphen".viewed() RETURNS SETOF "s21-hyphen".note_view '
                           'LANGUAGE plpgsql AS $$ BEGIN RETURN QUERY SELECT * FROM note_view; END $$')
            cursor.execute('CREATE FUNCTION public.dt_clone_test_gt(bigint, bigint) RETURNS boolean LANGUAGE sql '
                           'RETURN $1 > $2')
            cursor.execute('CREATE OPERATOR public.>>> (leftarg = bigint, rightarg = bigint, '
                           'function = public.dt_clone_test_gt)')
            cursor.execute('CREATE AGGREGATE "s21-hyphen".biggest(bigint) '
                           '(sfunc = "s21-hyphen".add_up, stype = bigint, sortop = OPERATOR(public.>>>))')

        CloneSchema().clone_schema(base_schema_name='s21-hyphen', new_schema_name='d21')

        with connection.cursor() as cursor:
            cursor.execute("INSERT INTO \"s21-hyphen\".notes VALUES ('added to the source after the clone')")
            cursor.execute('SELECT d21.atomic_count(), d21.return_count(), d21.with_default(), d21.a_caller()')
            self.assertEqual(cursor.fetchone(), (1, 1, 1, 1))
            cursor.execute("SELECT aggtransfn::regprocedure::text FROM pg_aggregate "
                           "WHERE aggfnoid = 'd21.total(bigint)'::regprocedure")
            self.assertEqual(cursor.fetchone(), ('d21.add_up(bigint,bigint)',))
            cursor.execute("SELECT d21.helped(), d21.is_happy('happy'), "
                           "obj_description('d21.is_happy(d21.mood)'::regprocedure, 'pg_proc')")
            self.assertEqual(cursor.fetchone(), ('tenantpublic only', True, 'mood check'))
            cursor.execute('SELECT d21.body_of(v) FROM d21.note_view v')
            self.assertEqual(cursor.fetchall(), [('source secret',)])
            cursor.execute("SELECT 'd21.viewed()'::regprocedure IS NOT NULL, "
                           "'d21.biggest(bigint)'::regprocedure IS NOT NULL")
            self.assertEqual(cursor.fetchone(), (True, True))

    @staticmethod
    def _drop_public_functions():
        with connection.cursor() as cursor:
            cursor.execute('DROP OPERATOR IF EXISTS public.>>> (bigint, bigint) CASCADE')
            cursor.execute('DROP FUNCTION IF EXISTS public.dt_clone_test_helper(), public.dt_clone_test_public_only(), '
                           'public.dt_clone_test_gt(bigint, bigint) CASCADE')

    def test_clone_schema_views_keep_their_security_options(self):
        """Views keep security_invoker, security_barrier and check_option.

        Without security_invoker a view checks row-level security as its owner, usually a superuser or the table
        owner, so it would show every row. security_invoker is new in PostgreSQL 15.
        """
        has_security_invoker = connection.pg_version >= 150000
        Client = get_tenant_model()
        tenant = Client(schema_name='s19')
        tenant.save()
        get_tenant_domain_model()(tenant=tenant, domain='s19.test.com').save()

        with connection.cursor() as cursor:
            cursor.execute('CREATE TABLE s19.docs (id int, owner text)')
            if has_security_invoker:
                cursor.execute('CREATE VIEW s19.invoker WITH (security_invoker = true) AS SELECT * FROM s19.docs')
            cursor.execute('CREATE VIEW s19.barrier WITH (security_barrier) AS SELECT * FROM s19.docs')
            cursor.execute('CREATE VIEW s19.checked AS SELECT * FROM s19.docs WHERE id > 0 WITH LOCAL CHECK OPTION')
            cursor.execute('CREATE VIEW s19.plain AS SELECT * FROM s19.docs')

        CloneSchema().clone_schema(base_schema_name='s19', new_schema_name='d19')

        with connection.cursor() as cursor:
            cursor.execute("""SELECT c.relname, c.reloptions FROM pg_class c JOIN pg_namespace n ON n.oid = c.relnamespace
                              WHERE n.nspname = 'd19' AND c.relkind = 'v' ORDER BY c.relname""")
            expected = [
                ('barrier', ['security_barrier=true']),
                ('checked', ['check_option=local']),
                ('plain', None),
            ]
            if has_security_invoker:
                expected.insert(2, ('invoker', ['security_invoker=true']))
            self.assertEqual(cursor.fetchall(), expected)

    def test_clone_schema_policies_when_the_clone_name_ends_with_the_source_name(self):
        """A clone named like its source with a prefix (``demo15`` to ``mydemo15``) gets its policies.

        Rewriting the source schema's name in the CREATE POLICY text would also rewrite the clone's own name in it.
        """
        Client = get_tenant_model()
        tenant = Client(schema_name='demo15')
        tenant.save()
        get_tenant_domain_model()(tenant=tenant, domain='demo15.test.com').save()

        with connection.cursor() as cursor:
            cursor.execute('CREATE TABLE demo15.members (name text)')
            cursor.execute('CREATE TABLE demo15.docs (id int, owner text)')
            cursor.execute('ALTER TABLE demo15.docs ENABLE ROW LEVEL SECURITY')
            cursor.execute('CREATE POLICY members_only ON demo15.docs USING (owner IN (SELECT name FROM demo15.members))')

        CloneSchema().clone_schema(base_schema_name='demo15', new_schema_name='mydemo15')

        [(name, _, using, _)] = self._policies('mydemo15', 'docs')
        self.assertEqual(name, 'members_only')
        self.assertIn('mydemo15.members', using)
        self.assertNotIn(' demo15.members', using)

    def test_clone_schema_whose_name_needs_quoting_keeps_a_mixed_case_column(self):
        """A mixed-case column, in a table pg_get_tabledef() writes, in a schema whose name needs quoting.

        pg_get_tabledef() decided whether to quote a column by looking it up in information_schema.columns
        under ``quote_ident(in_schema)``, which quotes a hyphenated name, so it found nothing there: the
        column went into the CREATE TABLE unquoted, folded to lower case, and copying the rows failed with:
        column "FlagName" of relation "flagged" does not exist.
        """
        Client = get_tenant_model()
        tenant = Client(schema_name='s8-hyphen')
        tenant.save()
        get_tenant_domain_model()(tenant=tenant, domain='s8.test.com').save()

        with connection.cursor() as cursor:
            # An enum is information_schema's USER-DEFINED, which sends the table through pg_get_tabledef().
            cursor.execute('CREATE TYPE "s8-hyphen".flag_kind AS ENUM (\'a\', \'b\')')
            cursor.execute(
                'CREATE TABLE "s8-hyphen".flagged (id serial PRIMARY KEY, kind "s8-hyphen".flag_kind, "FlagName" text)'
            )
            cursor.execute('INSERT INTO "s8-hyphen".flagged (kind, "FlagName") VALUES (\'a\', \'first\')')

        CloneSchema().clone_schema(base_schema_name='s8-hyphen', new_schema_name='d8-hyphen')

        with connection.cursor() as cursor:
            cursor.execute(
                "SELECT column_name FROM information_schema.columns "
                "WHERE table_schema = 'd8-hyphen' AND table_name = 'flagged' ORDER BY ordinal_position"
            )
            self.assertEqual([row[0] for row in cursor.fetchall()], ['id', 'kind', 'FlagName'])
            cursor.execute('SELECT "FlagName" FROM "d8-hyphen".flagged')
            self.assertEqual(cursor.fetchall(), [('first',)])

    def test_clone_schema_quotes_table_and_column_names_that_need_it(self):
        """Table and column names pg_get_tabledef() writes are quoted whenever they need to be.

        It quoted a name only if it had a capital letter or was a reserved keyword, so a name with a hyphen, one
        that starts with a digit, or a type/function-name keyword such as ``left`` went into the CREATE TABLE bare
        and the clone failed with a syntax error; a name with a double quote in it was not escaped. Constraint
        names were not quoted at all, so a mixed-case CHECK constraint came out in lower case.
        """
        Client = get_tenant_model()
        tenant = Client(schema_name='s9-hyphen')
        tenant.save()
        get_tenant_domain_model()(tenant=tenant, domain='s9.test.com').save()

        columns = ['id', 'kind', 'FlagName', 'my-col', '1st', 'left', 'user', 'say"hi']
        quoted = ', '.join('"%s"' % c.replace('"', '""') for c in columns[2:])
        with connection.cursor() as cursor:
            # An enum is information_schema's USER-DEFINED, which sends the table through pg_get_tabledef().
            cursor.execute('CREATE TYPE "s9-hyphen".flag_kind AS ENUM (\'a\', \'b\')')
            cursor.execute(
                'CREATE TABLE "s9-hyphen"."Flag-Items" (id serial PRIMARY KEY, kind "s9-hyphen".flag_kind, %s)'
                % ', '.join('%s text' % c for c in quoted.split(', '))
            )
            cursor.execute('ALTER TABLE "s9-hyphen"."Flag-Items" ADD CONSTRAINT "Chk_MyCol" CHECK ("my-col" <> \'\')')
            cursor.execute(
                'INSERT INTO "s9-hyphen"."Flag-Items" (kind, %s) VALUES (\'a\', %s)'
                % (quoted, ', '.join(['%s'] * 6)), ['f', 'm', '1', 'l', 'u', 's']
            )

        CloneSchema().clone_schema(base_schema_name='s9-hyphen', new_schema_name='d9-hyphen')

        with connection.cursor() as cursor:
            cursor.execute(
                "SELECT column_name FROM information_schema.columns "
                "WHERE table_schema = 'd9-hyphen' AND table_name = 'Flag-Items' ORDER BY ordinal_position"
            )
            self.assertEqual([row[0] for row in cursor.fetchall()], columns)
            cursor.execute('SELECT %s FROM "d9-hyphen"."Flag-Items"' % quoted)
            self.assertEqual(cursor.fetchall(), [('f', 'm', '1', 'l', 'u', 's')])
            cursor.execute(
                "SELECT co.conname FROM pg_constraint co JOIN pg_class c ON c.oid = co.conrelid "
                "JOIN pg_namespace n ON n.oid = c.relnamespace "
                "WHERE n.nspname = 'd9-hyphen' AND c.relname = 'Flag-Items' AND co.contype IN ('c', 'p') ORDER BY 1"
            )
            self.assertEqual([row[0] for row in cursor.fetchall()], ['Chk_MyCol', 'Flag-Items_pkey'])

    def test_clone_schema_copies_rows_of_a_mixed_case_table_with_an_identity_column(self):
        """Rows of a table whose name needs quoting and which has a GENERATED ALWAYS identity column are copied.

        The check for identity columns compared pg_class.relname with quote_ident(tblname), which never matches a
        name that needs quoting, so OVERRIDING SYSTEM VALUE was left off the INSERT and copying the rows failed with:
        cannot insert a non-DEFAULT value into column "id".
        """
        Client = get_tenant_model()
        tenant = Client(schema_name='s12')
        tenant.save()
        get_tenant_domain_model()(tenant=tenant, domain='s12.test.com').save()

        with connection.cursor() as cursor:
            cursor.execute('CREATE TABLE s12."IdOnly" (id int GENERATED ALWAYS AS IDENTITY PRIMARY KEY, note text)')
            cursor.execute('INSERT INTO s12."IdOnly" (note) VALUES (\'first\'), (\'second\')')

        CloneSchema().clone_schema(base_schema_name='s12', new_schema_name='d12')

        with connection.cursor() as cursor:
            cursor.execute('SELECT id, note FROM d12."IdOnly" ORDER BY id')
            self.assertEqual(cursor.fetchall(), [(1, 'first'), (2, 'second')])

    def test_clone_schema_keeps_unique_constraint_names(self):
        """A clone's unique constraints carry their source's names.

        ``CREATE TABLE ... (LIKE ... INCLUDING ALL)`` names a copied index after the default rules, and
        clone_schema() put the source's names back on every index except a unique constraint's. A clone's
        unique constraints were therefore all named differently from its source's, and a later migration
        dropping one by name -- Django's ``RemoveConstraint`` -- failed on the clone alone with
        ``constraint ... does not exist``.

        Every index must also keep its own name: indexes are paired with the source's by definition, and
        a definition does not say whether an index backs a constraint.
        """
        Client = get_tenant_model()
        tenant = Client(schema_name='s7')
        tenant.save()
        get_tenant_domain_model()(tenant=tenant, domain='s7.test.com').save()

        table = DummyModel._meta.db_table
        with connection.cursor() as cursor:
            cursor.execute('ALTER TABLE s7.%s ADD CONSTRAINT dummy_named_unique UNIQUE (name)' % table)
            # Indexes on the same column that the comparison of index definitions cannot tell from the
            # constraint's: a plain index differs only in UNIQUE, and a standalone unique index not at all.
            # The constraint's name sorts first, the order in which the two used to swap names
            # (pg-clone-schema Issue#133).
            cursor.execute('CREATE INDEX dummy_plain_name ON s7.%s (name)' % table)
            cursor.execute('CREATE UNIQUE INDEX zz_unique_name ON s7.%s (name)' % table)
            # A primary key left with a name its table no longer gives it (as after a table rename), and a
            # unique constraint on the same column, named to sort after it, the order in which they swap.
            cursor.execute('ALTER INDEX s7.%s_pkey RENAME TO legacy_dummy_pkey' % table)
            cursor.execute('ALTER TABLE s7.%s ADD CONSTRAINT zz_dummy_id_unique UNIQUE (id)' % table)

        CloneSchema().clone_schema(base_schema_name='s7', new_schema_name='d7')

        def indexes(schema):
            """Each index's name, whether it is unique, and the kind of constraint it backs."""
            with connection.cursor() as cursor:
                cursor.execute(
                    "SELECT ic.relname, x.indisunique, co.conname, co.contype::text FROM pg_index x "
                    "JOIN pg_class ic ON ic.oid = x.indexrelid JOIN pg_namespace n ON n.oid = ic.relnamespace "
                    "LEFT JOIN pg_constraint co ON co.conindid = x.indexrelid AND co.contype IN ('p', 'u', 'x') "
                    "WHERE n.nspname = %s ORDER BY 1", [schema]
                )
                return cursor.fetchall()

        source = indexes('s7')
        self.assertIn(('dummy_named_unique', True, 'dummy_named_unique', 'u'), source)
        self.assertIn(('zz_unique_name', True, None, None), source)
        self.assertIn(('legacy_dummy_pkey', True, 'legacy_dummy_pkey', 'p'), source)
        self.assertEqual(indexes('d7'), source)

    def test_clone_schema_restores_index_names_when_other_schemas_have_the_same_table(self):
        """The cloned indexes get the source's names, matched only against the source schema.

        CREATE TABLE ... LIKE ... INCLUDING ALL gives the copied indexes generated names, and
        clone_schema() renames them back by pairing the source and destination indexes of each table.
        With many schemas holding a table of the same name (one per tenant), that pairing has to be
        narrowed to the two schemas before it compares index definitions.
        """
        Client = get_tenant_model()
        tenant = Client(schema_name='s6')
        tenant.save()
        get_tenant_domain_model()(tenant=tenant, domain='s6.test.com').save()

        with connection.cursor() as cursor:
            for schema, prefix in (('s6', 'src'), ('other6', 'other')):
                cursor.execute('CREATE SCHEMA IF NOT EXISTS %s' % schema)
                cursor.execute('CREATE TABLE %s.widget (id serial PRIMARY KEY, a int, b text)' % schema)
                cursor.execute('CREATE INDEX %s_widget_a ON %s.widget (a)' % (prefix, schema))
                cursor.execute('CREATE UNIQUE INDEX %s_widget_ab ON %s.widget (a, b)' % (prefix, schema))

        CloneSchema().clone_schema(base_schema_name='s6', new_schema_name='d6')

        with connection.cursor() as cursor:
            cursor.execute(
                "SELECT indexname FROM pg_indexes WHERE schemaname = 'd6' AND tablename = 'widget' ORDER BY 1"
            )
            names = [row[0] for row in cursor.fetchall()]
            cursor.execute('DROP SCHEMA other6 CASCADE')
        self.assertEqual(names, ['src_widget_a', 'src_widget_ab', 'widget_pkey'])

    @staticmethod
    def _drop_role(role):
        connection.set_schema_to_public()
        with connection.cursor() as cursor:
            for schema in ('s4', 'd4'):
                cursor.execute('DROP SCHEMA IF EXISTS %s CASCADE' % schema)
            cursor.execute('REASSIGN OWNED BY "%s" TO CURRENT_USER' % role)
            cursor.execute('DROP OWNED BY "%s"' % role)
            cursor.execute('DROP ROLE IF EXISTS "%s"' % role)


class TenantBaseSchemaTest(BaseTestCase):
    """Creating a tenant by cloning a template schema, with TENANT_CREATION_FAKES_MIGRATIONS."""

    def setUp(self):
        super().setUp()
        self.created = []
        self.template = self.create_tenant('template')

    def tearDown(self):
        connection.set_schema_to_public()
        for tenant in reversed(self.created):
            tenant.delete(force_drop=True)

        super().tearDown()

    def create_tenant(self, schema_name):
        tenant = get_tenant_model()(schema_name=schema_name)
        tenant.save(verbosity=0)
        self.created.append(tenant)
        return tenant

    def test_tenant_is_cloned_from_the_template(self):
        with tenant_context(self.template):
            DummyModel(name='from the template').save()

        with override_settings(TENANT_CREATION_FAKES_MIGRATIONS=True, TENANT_BASE_SCHEMA='template'):
            tenant = self.create_tenant('cloned')

        with tenant_context(tenant):
            self.assertTrue(DummyModel.objects.filter(name='from the template').exists())

    def test_tenant_runs_its_migrations_when_the_template_does_not_exist(self):
        with override_settings(TENANT_CREATION_FAKES_MIGRATIONS=True,
                               TENANT_BASE_SCHEMA='no_such_template'):
            self.create_tenant('migrated')

        self.assertIn('dts_test_app_dummymodel', self.get_tables_list_in_schema('migrated'))

    def test_the_public_schema_is_not_cloned_from_a_tenant_template(self):
        """The public schema holds the shared apps, so no tenant template matches it."""
        public_tenant = get_tenant_model()(schema_name=get_public_schema_name())

        with override_settings(TENANT_CREATION_FAKES_MIGRATIONS=True, TENANT_BASE_SCHEMA='template'):
            self.assertFalse(public_tenant.get_base_schema())


class SchemaMigratedSignalTest(BaseTestCase):

    def setUp(self):
        self.created = []
        super().setUp()
        self.sync_shared()

    def tearDown(self):
        from django_tenants.models import TenantMixin

        connection.set_schema_to_public()

        for c in self.created:
            if isinstance(c, TenantMixin):
                c.delete(force_drop=True)
            else:
                c.delete()

        super().tearDown()

    def test_signal_on_sync_shared(self):
        """
        Public schema always gets migrated in the current process,
        even with executor multiprocessing.
        """
        with catch_signal(schema_migrated) as handler_post, catch_signal(schema_pre_migration) as handler_pre:
            self.sync_shared()

        handler_pre.assert_called_once_with(
            schema_name=get_public_schema_name(),
            sender=mock.ANY,
            signal=schema_pre_migration,
        )
        handler_post.assert_called_once_with(
            schema_name=get_public_schema_name(),
            sender=mock.ANY,
            signal=schema_migrated,
        )

    def test_signal_on_tenant_create(self):
        """
        Since migrate gets called on creating of a tenant, check
        the signal gets sent.
        """
        executor = get_executor()

        tenant = get_tenant_model()(schema_name='test')
        with catch_signal(schema_migrated) as handler_post, catch_signal(schema_pre_migration) as handler_pre:
            tenant.save()

        if executor == 'simple':
            handler_pre.assert_called_once_with(
                schema_name='test',
                sender=mock.ANY,
                signal=schema_pre_migration
            )
            handler_post.assert_called_once_with(
                schema_name='test',
                sender=mock.ANY,
                signal=schema_migrated
            )
        elif executor == 'multiprocessing':
            # migrations run in a different process, therefore signal
            # will get sent in a different process as well
            handler_post.assert_not_called()
            handler_pre.assert_not_called()

        domain = get_tenant_domain_model()(tenant=tenant, domain='something.test.com')
        domain.save()
        self.created = [domain, tenant]

    def test_signal_on_migrate_schemas(self):
        """
        Check signals are sent on running of migrate_schemas.
        """
        executor = get_executor()
        tenant = get_tenant_model()(schema_name='test')
        tenant.save()
        domain = get_tenant_domain_model()(tenant=tenant, domain='something.test.com')
        domain.save()

        # test the signal gets called when running migrate
        with catch_signal(schema_migrated) as handler_post, catch_signal(schema_pre_migration) as handler_pre:
            call_command('migrate_schemas', interactive=False, verbosity=0)

        if executor == 'simple':
            handler_pre.assert_has_calls([
                mock.call(
                    schema_name=get_public_schema_name(),
                    sender=mock.ANY,
                    signal=schema_pre_migration,
                ),
                mock.call(
                    schema_name='test',
                    sender=mock.ANY,
                    signal=schema_pre_migration)
            ])
            handler_post.assert_has_calls([
                mock.call(
                    schema_name=get_public_schema_name(),
                    sender=mock.ANY,
                    signal=schema_migrated,
                ),
                mock.call(
                    schema_name='test',
                    sender=mock.ANY,
                    signal=schema_migrated)
            ])
        elif executor == 'multiprocessing':
            # public schema gets migrated in the current process, always
            handler_pre.assert_called_once_with(
                schema_name=get_public_schema_name(),
                sender=mock.ANY,
                signal=schema_pre_migration,
            )
            handler_post.assert_called_once_with(
                schema_name=get_public_schema_name(),
                sender=mock.ANY,
                signal=schema_migrated,
            )


class MigrationOrderTestTest(BaseTestCase):
    def setUp(self):
        self.created = []
        super().setUp()

        settings.TENANT_MIGRATION_ORDER = ["-schema_name"]

        self.sync_shared()

    def tearDown(self):
        from django_tenants.models import TenantMixin

        connection.set_schema_to_public()

        for c in self.created:
            if isinstance(c, TenantMixin):
                c.delete(force_drop=True)
            else:
                c.delete()

        settings.TENANT_MIGRATION_ORDER = None

        super().tearDown()

    def test_migrate_schemas_order(self):
        """
        Test the migrate schemas is determined by TENANT_MIGRATION_ORDER.
        """
        executor = get_executor()
        if executor.codename != "standard":  # can only test in standard executor
            return

        tenant1 = get_tenant_model().objects.create(schema_name="test")
        tenant2 = get_tenant_model().objects.create(schema_name="xtest")
        get_tenant_domain_model().objects.create(
            tenant=tenant1, domain="something1.test.com"
        )
        get_tenant_domain_model().objects.create(
            tenant=tenant2, domain="something2.test.com"
        )

        # test the signal gets called when running migrate
        with catch_signal(schema_migrated) as handler_post, catch_signal(schema_pre_migration) as handler_pre:
            call_command("migrate_schemas", interactive=False, verbosity=0)

        handler_pre.assert_has_calls(
            [
                mock.call(
                    schema_name=get_public_schema_name(),
                    sender=mock.ANY,
                    signal=schema_pre_migration,
                ),
                mock.call(schema_name="xtest", sender=mock.ANY, signal=schema_pre_migration),
                mock.call(schema_name="test", sender=mock.ANY, signal=schema_pre_migration),
            ]
        )

        handler_post.assert_has_calls(
            [
                mock.call(
                    schema_name=get_public_schema_name(),
                    sender=mock.ANY,
                    signal=schema_migrated,
                ),
                mock.call(schema_name="xtest", sender=mock.ANY, signal=schema_migrated),
                mock.call(schema_name="test", sender=mock.ANY, signal=schema_migrated),
            ]
        )


class SchemaAdoptionTest(BaseTestCase):
    """A tenant must not be able to take over a schema that isn't its own."""

    def _drop(self, tenant):
        connection.set_schema_to_public()
        get_tenant_model()._base_manager.filter(pk=tenant.pk).delete()

    def _create_plain_schema(self, name):
        cursor = connection.cursor()
        cursor.execute('CREATE SCHEMA %s' % quote_schema_name(name))
        cursor.execute('CREATE TABLE %s.secret (value text)' % quote_schema_name(name))
        self.addCleanup(lambda: connection.cursor().execute(
            'DROP SCHEMA IF EXISTS %s CASCADE' % quote_schema_name(name)))

    def test_information_schema_is_reserved(self):
        for schema_name in ('information_schema', 'Information_Schema'):
            with self.subTest(schema_name=schema_name):
                with self.assertRaisesRegex(ValidationError, 'reserved'):
                    get_tenant_model()(schema_name=schema_name).save()
                self.assertFalse(get_tenant_model().objects.filter(schema_name=schema_name).exists())
        self.assertTrue(schema_exists('information_schema'))

    def test_extra_search_path_schema_is_reserved(self):
        self._create_plain_schema('shared_ext')
        with override_settings(PG_EXTRA_SEARCH_PATHS=['shared_ext']):
            with self.assertRaisesRegex(ValidationError, 'reserved'):
                get_tenant_model()(schema_name='shared_ext').save()

            # Nor can an existing tenant be renamed to it by saving.
            tenant = get_tenant_model()(schema_name='adopt_rename')
            tenant.auto_create_schema = False
            tenant.save()
            self.addCleanup(self._drop, tenant)
            tenant.schema_name = 'shared_ext'
            with self.assertRaisesRegex(ValidationError, 'reserved'):
                tenant.save()

            # And a tenant row that already has the name cannot drop it: the
            # delete is refused and nothing is deleted.
            get_tenant_model().objects.filter(pk=tenant.pk).update(schema_name='shared_ext')
            tenant.refresh_from_db()
            with self.assertRaisesRegex(ValidationError, 'never dropped'):
                tenant.delete(force_drop=True)
            self.assertTrue(get_tenant_model().objects.filter(pk=tenant.pk).exists())
            self.assertTrue(schema_exists('shared_ext'))
            # Deleting only the row, without dropping, still works.
            tenant.delete()
            self.assertFalse(get_tenant_model().objects.filter(pk=tenant.pk).exists())
        self.assertTrue(schema_exists('shared_ext'))

    def test_reject_existing_schema_setting(self):
        self._create_plain_schema('other_app')

        # Off by default: a tenant can still be created for an existing schema
        # (e.g. one restored from a backup).
        tenant = get_tenant_model()(schema_name='other_app')
        tenant.auto_create_schema = False
        tenant.save()
        self._drop(tenant)

        with override_settings(TENANT_REJECT_EXISTING_SCHEMA=True):
            for schema_name in ('other_app', 'OTHER_APP'):
                with self.subTest(schema_name=schema_name):
                    with self.assertRaisesRegex(ValidationError, 'already exists'):
                        get_tenant_model()(schema_name=schema_name).save()

            tenant = get_tenant_model()(schema_name='adopt_by_save')
            tenant.save()
            self.addCleanup(lambda: get_tenant_model().objects.get(pk=tenant.pk).delete(force_drop=True))
            tenant.schema_name = 'other_app'
            with self.assertRaisesRegex(ValidationError, 'already exists'):
                tenant.save()
        self.assertTrue(schema_exists('other_app'))
        self.assertEqual(get_tenant_model().objects.get(pk=tenant.pk).schema_name, 'adopt_by_save')

    def test_rename_by_save_checks_case_insensitive_uniqueness(self):
        first = get_tenant_model()(schema_name='casefirst')
        first.auto_create_schema = False
        first.save()
        self.addCleanup(self._drop, first)
        second = get_tenant_model()(schema_name='casesecond')
        second.auto_create_schema = False
        second.save()
        self.addCleanup(self._drop, second)

        second.schema_name = 'CASEFIRST'
        with self.assertRaisesRegex(ValidationError, 'already exists'):
            second.save()

        # Changing only the case of its own name by saving is rejected too: the
        # row would point at a schema that doesn't exist.
        second.schema_name = 'CaseSecond'
        with self.assertRaisesRegex(ValidationError, 'already exists'):
            second.save()

        # Saving a tenant without changing its name is still allowed, even if
        # it already collides (so upgrading doesn't lock anyone out).
        get_tenant_model().objects.filter(pk=second.pk).update(schema_name='CASEFIRST')
        second.refresh_from_db()
        second.name = 'unrelated change'
        second.save()

    def test_schema_rename_works_with_reject_existing_schema(self):
        tenant = get_tenant_model()(schema_name='rename_setting_a')
        tenant.save()
        self.addCleanup(lambda: get_tenant_model().objects.get(pk=tenant.pk).delete(force_drop=True))
        with override_settings(TENANT_REJECT_EXISTING_SCHEMA=True):
            schema_rename(tenant, 'rename_setting_b')
        self.assertEqual(get_tenant_model().objects.get(pk=tenant.pk).schema_name, 'rename_setting_b')
        self.assertTrue(schema_exists('rename_setting_b'))
        self.assertFalse(schema_exists('rename_setting_a'))

    def test_schema_rename_to_reserved_name_is_rejected_before_renaming(self):
        tenant = get_tenant_model()(schema_name='rename_reserved')
        tenant.save()
        self.addCleanup(lambda: get_tenant_model().objects.get(pk=tenant.pk).delete(force_drop=True))
        with override_settings(PG_EXTRA_SEARCH_PATHS=['not_created_yet']):
            for save in (True, False):
                with self.subTest(save=save):
                    with self.assertRaisesRegex(ValidationError, 'reserved'):
                        schema_rename(tenant, 'not_created_yet', save=save)
        self.assertTrue(schema_exists('rename_reserved'))
        self.assertFalse(schema_exists('not_created_yet'))
        self.assertEqual(tenant.schema_name, 'rename_reserved')

    def test_schema_rename_is_rolled_back_if_save_fails(self):
        tenant = get_tenant_model()(schema_name='rename_rollback')
        tenant.save()
        self.addCleanup(lambda: get_tenant_model().objects.get(pk=tenant.pk).delete(force_drop=True))
        with mock.patch.object(tenant, 'save', side_effect=ValidationError('boom')):
            with self.assertRaises(ValidationError):
                schema_rename(tenant, 'rename_rollback_new')
        self.assertEqual(tenant.schema_name, 'rename_rollback')
        self.assertFalse(hasattr(tenant, '_renamed_to_schema_name'))
        self.assertTrue(schema_exists('rename_rollback'))
        self.assertFalse(schema_exists('rename_rollback_new'))

    def test_public_tenant_name_is_allowed_with_reject_existing_schema(self):
        with override_settings(TENANT_REJECT_EXISTING_SCHEMA=True):
            self.assertIsNone(
                get_tenant_model()(schema_name=get_public_schema_name())._check_schema_name_is_available())

    def test_public_schema_is_never_dropped_or_renamed_through_a_tenant(self):
        tenant = get_tenant_model()(schema_name='holds_public')
        tenant.auto_create_schema = False
        tenant.save()
        self.addCleanup(self._drop, tenant)
        get_tenant_model().objects.filter(pk=tenant.pk).update(schema_name=get_public_schema_name())
        tenant.refresh_from_db()
        with self.assertRaisesRegex(ValidationError, 'reserved'):
            schema_rename(tenant, 'moved_public', save=False)
        self.assertFalse(schema_exists('moved_public'))
        # Deleting it with force_drop, or via a queryset with
        # auto_drop_schema, is refused and deletes nothing.
        with self.assertRaisesRegex(ValidationError, 'never dropped'):
            tenant.delete(force_drop=True)
        self.assertTrue(get_tenant_model().objects.filter(pk=tenant.pk).exists())
        self.assertTrue(schema_exists(get_public_schema_name()))
        with mock.patch.object(get_tenant_model(), 'auto_drop_schema', True):
            with self.assertRaisesRegex(ValidationError, 'never dropped'):
                with transaction.atomic():
                    get_tenant_model().objects.filter(pk=tenant.pk).delete()
        self.assertTrue(get_tenant_model().objects.filter(pk=tenant.pk).exists())
        self.assertTrue(schema_exists(get_public_schema_name()))
        # Deleting only the row, without dropping, still works.
        tenant.delete()
        self.assertFalse(get_tenant_model().objects.filter(pk=tenant.pk).exists())

        # A case variant is a different schema in PostgreSQL and is dropped
        # normally.
        variant = get_tenant_model()(schema_name='Public')
        variant.save()
        self.assertTrue(schema_exists('Public'))
        variant.delete(force_drop=True)
        self.assertFalse(schema_exists('Public'))

    def test_dollar_user_schema_name_is_rejected(self):
        with self.assertRaisesRegex(ValidationError, 'Invalid string'):
            get_tenant_model()(schema_name='$user').save()
        self.assertFalse(get_tenant_model().objects.filter(schema_name='$user').exists())
        self.assertFalse(schema_exists('$user'))

        tenant = get_tenant_model()(schema_name='rename_to_dollar_user')
        tenant.save()
        self.addCleanup(lambda: get_tenant_model().objects.filter(
            schema_name='rename_to_dollar_user').first().delete(force_drop=True))
        with self.assertRaises(ValidationError):
            schema_rename(tenant, '$user')
        tenant.refresh_from_db()
        self.assertEqual(tenant.schema_name, 'rename_to_dollar_user')
        self.assertTrue(schema_exists('rename_to_dollar_user'))

    def test_failed_migration_on_create_cleans_up_from_public(self):
        # A failure while migrating leaves the connection on the new schema
        # (without public); the cleanup must still delete the tenant's row.
        def migrate_then_fail(*args, **kwargs):
            connection.set_schema(kwargs['schema_name'], include_public=False)
            raise RuntimeError('original failure')

        tenant = get_tenant_model()(schema_name='failed_migration')
        with mock.patch('django_tenants.models.call_command', side_effect=migrate_then_fail):
            with self.assertRaisesRegex(RuntimeError, 'original failure'):
                tenant.save()
        self.assertEqual(connection.schema_name, get_public_schema_name())
        self.assertFalse(get_tenant_model().objects.filter(schema_name='failed_migration').exists())
        self.assertFalse(schema_exists('failed_migration'))

    def test_failed_public_tenant_create_keeps_schema_and_original_error(self):
        # Cleaning up after a failed create must not drop the public schema,
        # nor hide the original error by refusing.
        get_tenant_model().objects.filter(schema_name=get_public_schema_name()).update(
            schema_name='public_was_here')
        self.addCleanup(lambda: get_tenant_model().objects.filter(
            schema_name='public_was_here').update(schema_name=get_public_schema_name()))

        def fail(**kwargs):
            raise RuntimeError('original failure')
        post_schema_sync.connect(fail, dispatch_uid='test_failed_public_create')
        self.addCleanup(post_schema_sync.disconnect, dispatch_uid='test_failed_public_create')

        tenant = get_tenant_model()(schema_name=get_public_schema_name())
        with self.assertRaisesRegex(RuntimeError, 'original failure'):
            tenant.save()
        self.assertFalse(get_tenant_model().objects.filter(schema_name=get_public_schema_name()).exists())
        self.assertTrue(schema_exists(get_public_schema_name()))
        self.assertFalse(hasattr(tenant, '_in_failed_create_cleanup'))

    def test_failed_create_never_drops_a_schema_it_did_not_create(self):
        self._create_plain_schema('adopted_then_failed')

        def fail(**kwargs):
            raise RuntimeError('original failure')
        post_schema_sync.connect(fail, dispatch_uid='test_failed_adopt')
        self.addCleanup(post_schema_sync.disconnect, dispatch_uid='test_failed_adopt')

        # The schema already existed: the row is removed, the schema is kept.
        tenant = get_tenant_model()(schema_name='adopted_then_failed')
        with self.assertRaisesRegex(RuntimeError, 'original failure'):
            tenant.save()
        self.assertFalse(get_tenant_model().objects.filter(schema_name='adopted_then_failed').exists())
        self.assertTrue(schema_exists('adopted_then_failed'))
        self.assertFalse(hasattr(tenant, '_in_failed_create_cleanup'))

        # A schema this save created is still cleaned up.
        tenant = get_tenant_model()(schema_name='created_then_failed')
        with self.assertRaisesRegex(RuntimeError, 'original failure'):
            tenant.save()
        self.assertFalse(get_tenant_model().objects.filter(schema_name='created_then_failed').exists())
        self.assertFalse(schema_exists('created_then_failed'))

    def test_delete_tenant_command_refuses_the_public_tenant(self):
        tenant = get_tenant_model()(schema_name='cmd_holds_public')
        tenant.auto_create_schema = False
        tenant.save()
        self.addCleanup(self._drop, tenant)
        get_tenant_model().objects.filter(pk=tenant.pk).update(schema_name=get_public_schema_name())
        with self.assertRaisesRegex(CommandError, 'never dropped'):
            call_command('delete_tenant', schema_name=get_public_schema_name(), interactive=False)
        self.assertTrue(get_tenant_model().objects.filter(pk=tenant.pk).exists())
        self.assertTrue(schema_exists(get_public_schema_name()))

    def test_dash_names_are_rejected_for_new_tenants(self):
        for name in ('-1', '-x', '--schema'):
            with self.subTest(name=name):
                with self.assertRaisesRegex(ValidationError, "start with '-'"):
                    get_tenant_model()(schema_name=name).save()
                self.assertFalse(get_tenant_model().objects.filter(schema_name=name).exists())
                self.assertFalse(schema_exists(name))
        # Numbers, and names that merely contain a dash, are fine.
        for name in ('1', '42', 't1', 'a-b', 'x1-2'):
            with self.subTest(name=name):
                tenant = get_tenant_model()(schema_name=name)
                tenant.auto_create_schema = False
                tenant.save()
                self._drop(tenant)

    def test_existing_dash_tenant_keeps_working(self):
        tenant = get_tenant_model()(schema_name='was_dash')
        tenant.auto_create_schema = False
        tenant.save()
        self.addCleanup(self._drop, tenant)
        get_tenant_model().objects.filter(pk=tenant.pk).update(schema_name='-old')
        tenant.refresh_from_db()
        tenant.save()  # unchanged name: no new-name checks
        tenant.schema_name = '-new'
        with self.assertRaisesRegex(ValidationError, "start with '-'"):
            tenant.save()
        tenant.schema_name = '-old'
        with self.assertRaisesRegex(ValidationError, "start with '-'"):
            schema_rename(tenant, '-x', save=False)

    def _command_tenants(self, names):
        tenants = []
        for name in names:
            t = get_tenant_model()(schema_name=name)
            t.auto_create_schema = False
            t.save()
            tenants.append(t)
            self.addCleanup(self._drop, t)
        command = InteractiveTenantOption()
        command.stdout = mock.Mock()
        command.style = mock.Mock()
        return tenants, command

    def test_commands_select_tenant_by_position_when_no_name_is_a_number(self):
        tenants, command = self._command_tenants(['cmd_first', 'cmd_second'])
        listed = list(get_tenant_model().objects.order_by('pk'))
        self.assertFalse(any(t.schema_name.isdigit() for t in listed))
        with mock.patch('builtins.input', return_value='0'):
            self.assertEqual(command.get_tenant_from_options_or_interactive().pk, listed[0].pk)
        with mock.patch('builtins.input', return_value='cmd_second'):
            self.assertEqual(command.get_tenant_from_options_or_interactive().pk, tenants[1].pk)
        with mock.patch('builtins.input', return_value='999'):
            with self.assertRaises(CommandError):
                command.get_tenant_from_options_or_interactive()
        # --schema is always an exact name, never a position.
        with self.assertRaises(CommandError):
            command.get_tenant_from_options_or_interactive(schema_name='0')

    def test_commands_select_only_by_exact_name_when_a_name_is_a_number(self):
        tenants, command = self._command_tenants(['cmd_first', '1'])
        self.assertEqual(command.get_tenant_from_options_or_interactive(schema_name='1').pk, tenants[1].pk)
        with mock.patch('builtins.input', return_value='1'):
            self.assertEqual(command.get_tenant_from_options_or_interactive().pk, tenants[1].pk)
        # Positions are switched off, so '0' is just an unknown name...
        with mock.patch('builtins.input', return_value='0'):
            with self.assertRaises(CommandError):
                command.get_tenant_from_options_or_interactive()
        # ...and the '?' list doesn't number the tenants.
        with mock.patch('builtins.input', side_effect=['?', 'cmd_first']), \
                mock.patch('builtins.print') as printed:
            self.assertEqual(command.get_tenant_from_options_or_interactive().pk, tenants[0].pk)
        listing = printed.call_args_list[0].args[0]
        self.assertIn('cmd_first - ', listing)
        self.assertNotIn(') cmd_first', listing)

    def test_schema_rename_from_reserved_name_is_rejected(self):
        self._create_plain_schema('shared_ext2')
        tenant = get_tenant_model()(schema_name='holds_ext')
        tenant.auto_create_schema = False
        tenant.save()
        self.addCleanup(self._drop, tenant)
        get_tenant_model().objects.filter(pk=tenant.pk).update(schema_name='shared_ext2')
        tenant.refresh_from_db()
        with override_settings(PG_EXTRA_SEARCH_PATHS=['shared_ext2']):
            with self.assertRaisesRegex(ValidationError, 'reserved'):
                schema_rename(tenant, 'moved_ext')
        self.assertTrue(schema_exists('shared_ext2'))
        self.assertFalse(schema_exists('moved_ext'))

    def test_schema_rename_without_save_then_save_with_reject_existing_schema(self):
        tenant = get_tenant_model()(schema_name='rename_nosave_a')
        tenant.save()
        self.addCleanup(lambda: get_tenant_model().objects.get(pk=tenant.pk).delete(force_drop=True))
        with override_settings(TENANT_REJECT_EXISTING_SCHEMA=True):
            schema_rename(tenant, 'rename_nosave_b', save=False)
            tenant.save()
        self.assertEqual(get_tenant_model().objects.get(pk=tenant.pk).schema_name, 'rename_nosave_b')



class TenantDataChangeGuardTest(BaseTestCase):
    """From a tenant's schema (e.g. a tenant's own admin), other tenants and
    their domains can't be deleted or taken over."""

    def setUp(self):
        super().setUp()
        connection.set_schema_to_public()
        Tenant, Domain = get_tenant_model(), get_tenant_domain_model()
        self.t1 = Tenant(schema_name='guard_one')
        self.t2 = Tenant(schema_name='guard_two')
        for tenant in (self.t1, self.t2):
            tenant.auto_create_schema = False
            tenant.save()
        self.d1 = Domain.objects.create(domain='guard-one.test.com', tenant=self.t1)
        self.d2 = Domain.objects.create(domain='guard-two.test.com', tenant=self.t2)
        self.addCleanup(self._cleanup)

    def _cleanup(self):
        connection.set_schema_to_public()
        get_tenant_domain_model().objects.filter(tenant__schema_name__in=['guard_one', 'guard_two']).delete()
        get_tenant_model().objects.filter(schema_name__in=['guard_one', 'guard_two']).delete()

    def _as_t1(self):
        connection.set_schema(self.t1.schema_name)

    def test_other_tenant_cannot_be_deleted(self):
        self._as_t1()
        with self.assertRaises(Exception):
            self.t2.delete()
        with self.assertRaises(PermissionDenied):
            with transaction.atomic():
                get_tenant_model().objects.filter(pk=self.t2.pk).delete()
        connection.set_schema_to_public()
        public = get_tenant_model()(schema_name=get_public_schema_name())
        public.save()
        self.addCleanup(lambda: get_tenant_model().objects.filter(pk=public.pk).delete())
        self._as_t1()
        with self.assertRaises(PermissionDenied):
            with transaction.atomic():
                get_tenant_model().objects.filter(pk=public.pk).delete()
        connection.set_schema_to_public()
        self.assertTrue(get_tenant_model().objects.filter(pk=public.pk).exists())
        self.assertTrue(get_tenant_model().objects.filter(pk=self.t2.pk).exists())
        self.assertTrue(get_tenant_domain_model().objects.filter(pk=self.d2.pk).exists())

    def test_other_tenants_domains_cannot_be_taken_over(self):
        Domain = get_tenant_domain_model()
        self._as_t1()
        # Move another tenant's domain to this tenant.
        hijack = Domain.objects.get(pk=self.d2.pk)
        hijack.tenant = self.t1
        with self.assertRaises(PermissionDenied):
            hijack.save()
        # Add or change a domain for another tenant.
        with self.assertRaises(PermissionDenied):
            Domain(domain='new-for-two.test.com', tenant=self.t2).save()
        other = Domain.objects.get(pk=self.d2.pk)
        other.domain = 'renamed-two.test.com'
        with self.assertRaises(PermissionDenied):
            other.save()
        # Delete another tenant's domain.
        with self.assertRaises(PermissionDenied):
            Domain.objects.get(pk=self.d2.pk).delete()
        with self.assertRaises(PermissionDenied):
            with transaction.atomic():
                Domain.objects.filter(pk=self.d2.pk).delete()
        connection.set_schema_to_public()
        d2 = Domain.objects.get(pk=self.d2.pk)
        self.assertEqual((d2.domain, d2.tenant_id), ('guard-two.test.com', self.t2.pk))

    def test_own_domains_can_be_managed_from_own_schema(self):
        Domain = get_tenant_domain_model()
        self._as_t1()
        extra = Domain.objects.create(domain='extra-one.test.com', tenant=self.t1, is_primary=False)
        own = Domain.objects.get(pk=self.d1.pk)
        own.domain = 'renamed-one.test.com'
        own.save()
        extra.delete()
        connection.set_schema_to_public()
        self.assertEqual(Domain.objects.get(pk=self.d1.pk).domain, 'renamed-one.test.com')

    def test_everything_is_allowed_from_public(self):
        Domain = get_tenant_domain_model()
        connection.set_schema_to_public()
        moved = Domain.objects.get(pk=self.d2.pk)
        moved.tenant = self.t1
        moved.is_primary = False
        moved.save()
        get_tenant_model().objects.filter(pk=self.t2.pk).delete()
        self.assertFalse(get_tenant_model().objects.filter(pk=self.t2.pk).exists())


    def test_deletes_work_without_a_domain_model_setting(self):
        Domain = get_tenant_domain_model()
        self._as_t1()
        with override_settings(TENANT_DOMAIN_MODEL=None):
            with self.assertRaises(PermissionDenied):
                Domain.objects.filter(pk=self.d2.pk).delete()
            Domain.objects.filter(pk=self.d1.pk).delete()
        connection.set_schema_to_public()
        self.assertFalse(get_tenant_domain_model().objects.filter(pk=self.d1.pk).exists())


class TenantAdminMixinTest(BaseTestCase):
    def setUp(self):
        super().setUp()
        from django_tenants.admin import TenantAdminMixin

        class Base:
            def get_queryset(self, request):
                return get_tenant_model().objects.all()

            def has_add_permission(self, request):
                return True

            def has_delete_permission(self, request, obj=None):
                return True

        class ClientAdmin(TenantAdminMixin, Base):
            pass

        self.admin = ClientAdmin()
        connection.set_schema_to_public()
        self.t1 = get_tenant_model()(schema_name='admin_one')
        self.t2 = get_tenant_model()(schema_name='admin_two')
        for tenant in (self.t1, self.t2):
            tenant.auto_create_schema = False
            tenant.save()
        self.addCleanup(lambda: (connection.set_schema_to_public(), get_tenant_model().objects.filter(
            schema_name__in=['admin_one', 'admin_two']).delete()))

    def test_public_admin_is_unchanged(self):
        names = set(self.admin.get_queryset(None).values_list('schema_name', flat=True))
        self.assertTrue({'admin_one', 'admin_two'} <= names)
        self.assertTrue(self.admin.has_add_permission(None))
        self.assertTrue(self.admin.has_delete_permission(None))
        self.assertTrue(self.admin.has_delete_permission(None, self.t2))

    def test_tenant_admin_sees_and_deletes_only_itself(self):
        connection.set_schema('admin_one')
        self.assertEqual(list(self.admin.get_queryset(None).values_list('schema_name', flat=True)), ['admin_one'])
        self.assertFalse(self.admin.has_add_permission(None))
        self.assertFalse(self.admin.has_delete_permission(None))  # no bulk "delete selected"
        self.assertFalse(self.admin.has_delete_permission(None, self.t2))
        self.assertTrue(self.admin.has_delete_permission(None, self.t1))

=====
Tests
=====
Running the tests
-----------------
Run these tests from the project ``dts_test_project``, it comes prepacked with the correct settings file and extra apps to enable tests to ensure different apps can exist in ``SHARED_APPS`` and ``TENANT_APPS``.

.. code-block:: bash

    ./manage.py test django_tenants.tests

If you want to run with custom migration executor then do

.. code-block:: bash

    EXECUTOR=multiprocessing ./manage.py test django_tenants.tests

You can also run the tests with docker-compose

.. code-block:: bash

    docker-compose run django-tenants-test

Updating your app's tests to work with django_tenants
-----------------------------------------------------
Because Django will not create tenants for you during your tests, we have packed some custom test cases and other utilities. If you want a test to happen at any of the tenant's domains, you can use the test case ``TenantTestCase``. It will automatically create a tenant for you, set the connection's schema to the tenant's schema and make it available at ``self.tenant``. We have also included a ``TenantRequestFactory`` and a ``TenantClient`` so that your requests will all take place at the tenant's domain automatically. Here's an example:

.. code-block:: python

    from django_tenants.test.cases import TenantTestCase
    from django_tenants.test.client import TenantClient

    class BaseSetup(TenantTestCase):

        def setUp(self):
            super().setUp()
            self.c = TenantClient(self.tenant)

        def test_user_profile_view(self):
            response = self.c.get(reverse('user_profile'))
            self.assertEqual(response.status_code, 200)


A request built by ``TenantRequestFactory`` is never passed through the middleware, so the factory sets what
``TenantMainMiddleware`` would: ``request.tenant`` is the factory's tenant, and its ``domain_url`` is the host the
request was made to (the tenant's primary domain unless you pass ``HTTP_HOST``).

.. code-block:: python

    from django_tenants.test.client import TenantRequestFactory

    request = TenantRequestFactory(self.tenant).get('/')
    assert request.tenant.domain_url == self.tenant.get_primary_domain().domain


Additional information
----------------------

You may have other fields on your tenant or domain model which are required fields.
In that case there are two routines to look at: ``setup_tenant`` and ``setup_domain``

.. code-block:: python

    from django_tenants.test.cases import TenantTestCase
    from django_tenants.test.client import TenantClient

    class BaseSetup(TenantTestCase):

        @classmethod
        def setup_tenant(cls, tenant):
            """
            Add any additional setting to the tenant before it gets saved. This is necessary if you have
            required fields.
            """
            tenant.required_value = "Value"
            return tenant

        def setup_domain(self, domain):
            """
            Add any additional setting to the domain before it gets saved. This is necessary if you have
            required fields.
            """
            domain.ssl = True
            return domain

        def setUp(self):
            super().setUp()
            self.c = TenantClient(self.tenant)

        def test_user_profile_view(self):
            response = self.c.get(reverse('user_profile'))
            self.assertEqual(response.status_code, 200)



You can also change the test domain name and the test schema name by using ``get_test_schema_name`` and ``get_test_tenant_domain``.
By default the domain name is ``tenant.test.com`` and the schema name is ``test``.

.. code-block:: python

    from django_tenants.test.cases import TenantTestCase
    from django_tenants.test.client import TenantClient

    class BaseSetup(TenantTestCase):
        @staticmethod
        def get_test_tenant_domain():
            return 'tenant.my_domain.com'


        @staticmethod
        def get_test_schema_name():
            return 'tester'


You can set the the verbosity by overriding the ``get_verbosity`` method.


Using pytest-django
-------------------
For function-based tests, configure ``pytest-django`` with your project's
``DJANGO_SETTINGS_MODULE``. Its ``db`` fixture gives you database access, but
doesn't create a tenant. Add a fixture to ``conftest.py`` that saves a tenant
and keeps its schema active for the duration of the test.

.. code-block:: python

    import pytest

    from django_tenants.test.client import TenantClient
    from django_tenants.utils import (
        get_tenant_domain_model, get_tenant_model, tenant_context,
    )


    @pytest.fixture
    def tenant(db):
        tenant = get_tenant_model()(schema_name="pytest_tenant")
        tenant.save(verbosity=0)
        get_tenant_domain_model().objects.create(tenant=tenant, domain="testserver")
        with tenant_context(tenant):
            yield tenant


    @pytest.fixture
    def tenant_client(tenant):
        return TenantClient(tenant)


Supply any other required fields on your tenant and domain models. The example
assumes ``auto_create_schema=True`` and uses Django's default test host,
``testserver``, so the middleware can resolve requests to this tenant.

Request ``tenant`` for ORM queries or ``tenant_client`` to make HTTP requests.
Other fixtures that need the tenant schema should also depend on ``tenant``.

.. code-block:: python

    from django.db import connection


    def test_tenant_schema(tenant):
        assert connection.schema_name == tenant.schema_name


When the test finishes, ``tenant_context`` restores the previous schema. The
default ``db`` fixture rolls back both the tenant records and the PostgreSQL
schema. This keeps tests isolated, but each test that requests ``tenant``
creates the schema and runs the tenant migrations again.

The rollback also means that ``transaction.on_commit()`` callbacks won't run
automatically. To test a callback, use pytest-django's
``django_capture_on_commit_callbacks`` fixture around the code that registers
it. Tests using ``transactional_db`` or ``@pytest.mark.django_db(transaction=True)``
need to clean up the schema explicitly.


Running tests faster
--------------------
Using the ``TenantTestCase`` can make running your tests really slow quite early in your project. This is due to the fact that it drops, recreates the test schema and runs migrations for every ``TenantTestCase`` you have. If you want to gain speed, there's a ``FastTenantTestCase`` where the test schema will be created and migrations ran only once. The gain in speed is noticeable but be aware that by using this you will be perpetrating state between your test cases. Please make sure they won't be affected by this.

Running tests using ``TenantTestCase`` can start being a bottleneck once the number of tests grows. If you do not care that the state between tests is kept, an alternative is to use the class ``FastTenantTestCase``. Unlike ``TenantTestCase``, the test schema and its migrations will only be created and ran once. This is a significant improvement in speed coming at the cost of shared state.

.. code-block:: python

    from django_tenants.test.cases import FastTenantTestCase

There are some extra methods that you can use for ``FastTenantTestCase``. They are:

.. function:: flush_data

    default is ``True`` which means it will empty the table after each run. ``False`` will keep the data.

    .. code-block:: python

        class FastTenantTestCase(TenantTestCase):

            @classmethod
            def flush_data(cls):
                return True

.. function:: use_existing_tenant

    Gets run if the setup doesn't need to create a new database

.. function:: use_new_tenant

    Gets run if a new database is created

    .. code-block:: python

        class FastTenantTestCase(TenantTestCase):
            @classmethod
            def use_existing_tenant(cls):
                pass

            @classmethod
            def use_new_tenant(cls):
                pass


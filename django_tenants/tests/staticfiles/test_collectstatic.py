from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch

from django.core.management import call_command
from django.test import SimpleTestCase

from django_tenants.utils import get_tenant_model


class CollectStaticSchemasTest(SimpleTestCase):
    @patch('django_tenants.management.commands.collectstatic_schemas.get_tenant_model')
    def test_all_schemas_copies_shared_file_for_each_tenant(self, tenant_model):
        tenants = [get_tenant_model()(schema_name=name) for name in ('first', 'second')]
        tenant_model.return_value.objects.all.return_value = tenants

        with TemporaryDirectory() as directory:
            source = Path(directory) / 'source'
            source.mkdir()
            (source / 'shared.css').write_text('body {}')
            root = Path(directory) / 'collected'
            with self.settings(
                STATIC_ROOT=str(root),
                STATICFILES_DIRS=[str(source)],
                STATICFILES_FINDERS=['django.contrib.staticfiles.finders.FileSystemFinder'],
            ):
                call_command('collectstatic_schemas', all_schemas=True, interactive=False, verbosity=0)

            for tenant in tenants:
                self.assertEqual((root / tenant.schema_name / 'shared.css').read_text(), 'body {}')

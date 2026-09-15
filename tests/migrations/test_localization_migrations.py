"""Exercise an upgrade against an isolated historical database."""

import os
import subprocess
import sys
import textwrap


def test_upgrade_preserves_identifiers_amounts_settings_and_published_documents(tmp_path):
    script = textwrap.dedent("""
        import django
        from django.conf import settings
        settings.DATABASES['default']['NAME'] = TASK_DATABASE
        django.setup()
        from django.db import connection
        from django.db.migrations.executor import MigrationExecutor
        from decimal import Decimal
        executor = MigrationExecutor(connection)
        old = [('core','0014_release_record_protection'), ('governance','0014_alter_changeassessment_external_reference')]
        executor.migrate(old)
        apps = executor.loader.project_state(old).apps
        supplier = apps.get_model('governance','Supplier').objects.create(legal_name='Preserved supplier', cnpj='12345678000190')
        unit = apps.get_model('core','OrganizationUnit').objects.create(code='IT', name='Original unit')
        contract = apps.get_model('governance','Contract').objects.create(number='1',year=2026,object='Original content',supplier=supplier,unit=unit,sei_url='https://example.org/document')
        instrument = apps.get_model('governance','ContractInstrument').objects.create(contract=contract,instrument_type='ORIGINAL',sequence=0,value=Decimal('123456.78'),sei_url='https://example.org/instrument')
        profile = apps.get_model('governance','GovernanceSettings').objects.create(organization_name='Original organization')
        user = apps.get_model('auth','User').objects.create(username='migration-test')
        publication = apps.get_model('governance','Publication').objects.create(resource_type='SUPPLIER',resource_id=supplier.pk,slug='original',title='Original title',created_by=user,updated_by=user)
        payload = {'cnpj':'12345678000190','description':'Conteúdo original','sei_url':'https://example.org/history'}
        snapshot = apps.get_model('governance','PublishedSnapshot').objects.create(publication=publication,revision=1,slug='original',title='Título original',payload=payload,search_text='original',checksum='original-checksum',approved_by=user)
        export = apps.get_model('governance','ExportRequest').objects.create(requested_by=user,format='PDF',status='READY',parameters={'original':True},content=b'original document bytes')
        notification = apps.get_model('core','Notification').objects.create(recipient=user,title='Título antigo',message='Mensagem antiga',dedup_key='original')
        executor = MigrationExecutor(connection)
        executor.migrate(executor.loader.graph.leaf_nodes())
        from governance.models import Supplier,Contract,ContractInstrument,GovernanceSettings,PublishedSnapshot,ExportRequest
        from core.models import Notification
        current = Supplier.objects.get(pk=supplier.pk)
        assert (current.tax_id,current.tax_country) == ('12345678000190','BR')
        assert Contract.objects.get(pk=contract.pk).document_url == 'https://example.org/document'
        current = ContractInstrument.objects.get(pk=instrument.pk)
        assert current.document_url == 'https://example.org/instrument'
        assert current.value == Decimal('123456.78')
        profile = GovernanceSettings.load()
        assert profile.organization_name == 'Original organization'
        assert profile.currency == 'BRL' and profile.default_language == 'en'
        assert profile.time_zone == settings.TIME_ZONE
        assert all([profile.require_tax_id,profile.require_procurement_reference,profile.require_technical_reviewer,profile.require_administrative_reviewer])
        snapshot = PublishedSnapshot.objects.get(pk=snapshot.pk)
        assert snapshot.payload == payload and snapshot.checksum == 'original-checksum'
        assert snapshot.title == 'Título original'
        export = ExportRequest.objects.get(pk=export.pk)
        assert export.parameters == {'original':True} and bytes(export.content) == b'original document bytes'
        assert Notification.objects.get(pk=notification.pk).message == 'Mensagem antiga'
    """).replace("TASK_DATABASE", repr(str(tmp_path / "upgrade.sqlite3")))
    result = subprocess.run(
        [sys.executable, "-c", script],
        cwd=os.getcwd(),
        env={**os.environ, "DJANGO_SETTINGS_MODULE": "tests.settings.sqlite"},
        capture_output=True,
        text=True,
        timeout=600,
    )
    assert result.returncode == 0, result.stdout + result.stderr

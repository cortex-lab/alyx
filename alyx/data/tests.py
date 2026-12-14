from unittest import mock
from pathlib import PurePosixPath
from uuid import uuid4
from datetime import datetime, timedelta

from django.test import TestCase
from django.core.exceptions import ValidationError
from django.db import transaction
from django.db.utils import IntegrityError
from django.db.models import ProtectedError
from rest_framework.response import Response
from one.alf.path import add_uuid_string

from data.management.commands import files
from data.models import Dataset, DatasetType, Tag, Revision, DataRepository, FileRecord, DataNotice
from subjects.models import Subject
from actions.models import Session
from misc.models import Lab
from data import transfers
from data.transfers import get_dataset_type


class TestModel(TestCase):
    def test_model_methods(self):
        (dset, _) = Dataset.objects.get_or_create(name='toto.npy')

        self.assertIs(dset.is_online, False)
        self.assertIs(dset.is_public, False)
        self.assertIs(dset.is_protected, False)

    def test_generic_foreign_key(self):
        # Attempt to associate a dataset with a subject
        self.lab = Lab.objects.create(name='test_lab')
        subj = Subject.objects.create(nickname='foo', birth_date='2018-09-01', lab=self.lab)
        dset = Dataset(name='toto.npy', content_object=subj)

        self.assertIs(dset.content_object, subj)

    def test_validation(self):
        # Expect raises when using special characters
        self.assertRaises(ValidationError, Dataset.objects.create,
                          name='toto.npy', collection='~alf/.*')

    def test_delete(self):
        (dset, _) = Dataset.objects.get_or_create(name='foo.npy')
        (tag, _) = Tag.objects.get_or_create(name='protected_tag', protected=True)
        dset.tags.set([tag])
        assert dset.is_protected is True

        # Individual object delete
        with transaction.atomic():
            self.assertRaises(ProtectedError, dset.delete)

        # As queryset
        qs = Dataset.objects.filter(tags__name='protected_tag')
        with transaction.atomic():
            self.assertRaises(ProtectedError, qs.delete)
        with self.assertLogs('data.models', 'WARNING'):
            qs.delete(force=True)

    def test_data_url(self):
        """Test that data_url prefers existing files on Globus non-personal repositories."""
        dset = Dataset.objects.create(name='data-url.npy')
        self.assertIsNone(dset.data_url)
        repos = {  # name: (globus_is_personal, data_url)
            'a_server': (False, 'https://a.org/'),
            'b_server': (False, 'https://b.org/'),
            'c_server': (False, None),
            'd_personal': (True, 'https://d.org/'),
            'e_unknown': (None, 'https://e.org/'),
        }
        for name, (personal, url) in repos.items():
            repo = DataRepository.objects.create(
                name=name, globus_is_personal=personal, data_url=url)
            FileRecord.objects.create(
                dataset=dset, data_repository=repo, exists=True,
                relative_path=f'{name}/data-url.npy')

        # Non-personal first, then reverse name order; NULL personal flag last
        for expected in ('b_server', 'a_server', 'd_personal', 'e_unknown'):
            path = add_uuid_string(f'{expected}/data-url.npy', dset.pk).as_posix()
            url = repos[expected][1] + path
            self.assertEqual(url, Dataset.objects.get(pk=dset.pk).data_url)
            FileRecord.objects.filter(data_repository__name=expected).update(exists=False)
        # c_server has no data URL
        self.assertIsNone(Dataset.objects.get(pk=dset.pk).data_url)

    def test_data_url_num_queries(self):
        """Test that data_url uses prefetched file records."""
        dset = Dataset.objects.create(name='data-url.npy')
        repo = DataRepository.objects.create(name='server', data_url='https://a.org/')
        FileRecord.objects.create(
            dataset=dset, data_repository=repo, exists=True, relative_path='data-url.npy')
        dset = Dataset.objects.get(pk=dset.pk)
        with self.assertNumQueries(1):
            self.assertIsNotNone(dset.data_url)
        dset = Dataset.objects.prefetch_related('file_records').get(pk=dset.pk)
        with self.assertNumQueries(0):
            self.assertIsNotNone(dset.data_url)


class TestDatasetTypeModel(TestCase):
    def test_model_methods(self):
        dtype, _ = DatasetType.objects.get_or_create(
            name='obj.attr', description='thing', filename_pattern=None)
        dtype2, _ = DatasetType.objects.get_or_create(
            name='foo.bar', description='foo bar', filename_pattern='*FOO.b?r*')
        dtype3, _ = DatasetType.objects.get_or_create(
            name='bar.baz', description='.', filename_pattern=None)
        dtype4, _ = DatasetType.objects.get_or_create(
            name='some_file', description='.', filename_pattern="some_file.*")
        with self.assertRaises(IntegrityError):
            DatasetType.objects.get_or_create(name='objFoo.bar', filename_pattern='*foo.b?r*')
        with self.assertRaises(IntegrityError):
            DatasetType.objects.get_or_create(name='obj.attr', filename_pattern='-')
        filename_typename = (
            ('foo.bar.npy', 'foo.bar'),
            ('foo.bir.npy', 'foo.bar'),
            ('_ns_obj.attr_clock.extra.npy', 'obj.attr'),
            ('bar.baz.ext', 'bar.baz'),
            ('some_file.ext', 'some_file')
        )

        dtypes = DatasetType.objects.values('name', 'filename_pattern')
        for filename, dataname in filename_typename:
            with self.subTest(filename=filename):
                self.assertEqual(get_dataset_type(filename, dtypes).name, dataname)


class TestRevisionModel(TestCase):
    def test_validation(self):
        # Expect raises when using special characters
        self.assertRaises(ValidationError, Revision.objects.create, name='#2022-01-01.#')


class TestTagModel(TestCase):
    def test_resolve(self):
        q1, q2 = (Tag.objects.create(name=f'2026_Q{i}_X') for i in (1, 2))
        q3 = Tag.objects.create(name='2026_Q3_X', json={'members': [q1.name, q2.name]})
        Tag.objects.create(name='X', json={'latest': q3.name})
        self.assertEqual(Tag.objects.resolve(q1.name), [q1.name])
        self.assertEqual(Tag.objects.resolve(q3.name), [q3.name, q1.name, q2.name])
        self.assertEqual(Tag.objects.resolve('X'), [q3.name, q1.name, q2.name])
        self.assertIsNone(Tag.objects.resolve('2026'))
        # members and targets must exist and not be aliases, and a tag is either one or the other
        for js in ({'members': ['no_such_tag']}, {'latest': 'X'}, {'members': ['X']},
                   {'latest': q3.name, 'members': [q1.name]}):
            with self.subTest(json=js):
                self.assertRaises(ValidationError, Tag.objects.create, name='bad', json=js)


class TestDataNoticeModel(TestCase):
    def test_defaults_and_relations(self):
        dataset = Dataset.objects.create(name='mydataset.npy')
        notice = DataNotice.objects.create(name='notice-a')

        self.assertEqual(notice.importance, DataNotice.IMPORTANCE.INSIGNIFICANT)
        self.assertEqual(str(notice), 'notice-a')

        notice.datasets.add(dataset)
        self.assertEqual(notice.datasets.count(), 1)
        self.assertEqual(dataset.data_notices.count(), 1)

    def test_str_without_name(self):
        notice = DataNotice.objects.create(name='')
        self.assertEqual(str(notice), str(notice.id))


class TestManagementFiles(TestCase):
    """Tests for the files management command."""

    def setUp(self) -> None:
        """Create some data repositories and file records to clean up"""
        # Two of these are 'large' datasets that will be removed
        dtypes = ['ephysData.raw.ap', 'imaging.frames', 'foo.bar.baz']
        self.dtypes = [DatasetType.objects.create(name=name) for name in dtypes]
        # Create two labs
        self.labs = [Lab.objects.create(name=f'lab{i}') for i in range(2)]
        # Create four repos
        repo1 = DataRepository.objects.create(
            name='lab0_local0', lab=self.labs[0], globus_is_personal=True,
            globus_endpoint_id=uuid4(), globus_path='/mnt/foo/')
        repo2 = DataRepository.objects.create(
            name='lab0_local1', lab=self.labs[0], globus_is_personal=True,
            globus_endpoint_id=uuid4(), globus_path='/mnt/foo/')
        repo3 = DataRepository.objects.create(
            name='lab1_local', lab=self.labs[1], globus_is_personal=True,
            globus_endpoint_id=uuid4(), globus_path='/mnt/foo/')
        # NB: name must contain 'flatiron'!
        repo_main = DataRepository.objects.create(
            name='flatiron', globus_is_personal=False,
            globus_endpoint_id=uuid4(), globus_path='/mnt/foo/')
        # Create one session per lab
        self.subjects = [
            Subject.objects.create(
                nickname=f'subject{i}', lab=lab) for i, lab in enumerate(self.labs)]
        sessions = [Session.objects.create(
            subject=sub, number=1, lab=lab) for lab, sub in zip(self.labs, self.subjects)]
        # Create datasets and file records
        self.dset_names = ['ephysData.raw.ap.bin', 'imaging.frames.tar.bz2', 'foo.bar.baz']
        self.dsets = []
        for session in sessions:  # for one session in each lab, create one of each dataset
            self.dsets.extend(
                Dataset.objects.create(name=name, session=session,
                                       dataset_type=next(x for x in self.dtypes if x.name in name))
                for name in self.dset_names)

        # Create file record on each lab's local server and main repo
        session = 'subject/2020-01-01/001'
        self.records = []  # All file records
        for d in self.dsets:
            for repo in (repo1, repo2, repo3, repo_main):
                if repo.globus_is_personal is False:
                    rel_path = f'{session}/{self._dataset_uuid_name(d)}'
                elif repo.lab != d.session.lab:
                    continue  # Don't create file record for dataset if session lab different
                else:
                    rel_path = f'{session}/{d.name}'
                self.records.append(
                    FileRecord.objects.create(
                        relative_path=rel_path, exists=True, dataset=d, data_repository=repo)
                )
        self.command = files.Command()
        self.delete_clients = []

    @mock.patch('data.transfers.globus_transfer_client')
    @mock.patch('data.transfers.globus_sdk.DeleteData')
    def test_removelocal(self, delete_data_mock, client_mock):
        """Test for removelocal action."""
        # Delete datasets created before tomorrow
        before_date = (datetime.now() + timedelta(days=1)).date()

        # Mock delete client to return dict-like MagicMock
        delete_data_mock.side_effect = self._new_delete_client
        # Mock globus list method to return list of all datasets (with and without uuid in name)
        dsets = [self._dataset_uuid_name(d) for d in self.dsets] + self.dset_names
        client_mock().operation_ls.return_value = {'DATA': [dict(name=d, size=0) for d in dsets]}

        # First run in dry mode, expect submit_delete to not be called
        self.command.handle(action='removelocal', lab='lab1',
                            before=str(before_date), y=True, dry=True)
        client_mock().operation_ls.assert_called()
        client_mock().submit_delete.assert_not_called()
        # All file records should still exist
        self.assertEqual(len(self.records), FileRecord.objects.count())

        # Without dry flag, submit_delete should be called
        self.command.handle(action='removelocal', lab='lab1', before=str(before_date), y=True)
        client_mock().submit_delete.assert_called()
        delete_clients = [x.args[0] for x in client_mock().submit_delete.call_args_list]
        # This check is a little convoluted...
        # Expect to add delete items for only one endpoint
        delete_clients = [x for x in delete_clients if x.add_item.called]
        self.assertEqual(1, len(delete_clients))
        # The endpoint should match the lab ('lab1')
        repo = DataRepository.objects.get(globus_endpoint_id=delete_clients[0]['endpoint'])
        self.assertEqual('lab1_local', repo.name)
        deleted_files = [x.args[0] for x in delete_clients[0].add_item.call_args_list]
        expected = ['/mnt/foo/subject/2020-01-01/001/imaging.frames.tar.bz2',
                    '/mnt/foo/subject/2020-01-01/001/ephysData.raw.ap.bin']
        self.assertEqual(set(deleted_files), set(expected))
        # Check files deleted
        fr = list(
            (FileRecord
                .objects
                .filter(data_repository__name='lab1_local')
                .values_list('relative_path', flat=True))
        )
        self.assertEqual(['subject/2020-01-01/001/foo.bar.baz'], fr)

    def _new_delete_client(self, endpoint, **kwargs):
        """Upon calling DeleteData, return dict-like mock"""
        d = {'DATA': kwargs, 'endpoint': str(endpoint)}
        self.delete_clients.append(mock.MagicMock(name=f'delete_obj_{endpoint}'))
        self.delete_clients[-1].__getitem__.side_effect = d.__getitem__
        return self.delete_clients[-1]

    @staticmethod
    def _dataset_uuid_name(dataset):
        return add_uuid_string(dataset.name, dataset.pk).as_posix()


class TestTransfers(TestCase):
    """Tests for the data.transfers module."""

    def setUp(self):
        """Create some data repositories and file records to clean up."""
        # Two of these are 'large' datasets that will be removed
        dtypes = ['ephysData.raw.ap', 'imaging.frames', 'foo.bar.baz']
        self.dtypes = [DatasetType.objects.create(name=name) for name in dtypes]
        # Create two labs
        self.labs = [Lab.objects.create(name=f'lab{i}') for i in range(2)]
        # Create four repos
        repo1 = DataRepository.objects.create(
            name='lab0_local0', lab=self.labs[0], globus_is_personal=True,
            globus_endpoint_id=uuid4(), globus_path='/mnt/foo/')
        repo2 = DataRepository.objects.create(
            name='lab0_local1', lab=self.labs[0], globus_is_personal=True,
            globus_endpoint_id=uuid4(), globus_path='/mnt/foo/')
        repo3 = DataRepository.objects.create(
            name='lab1_local', lab=self.labs[1], globus_is_personal=True,
            globus_endpoint_id=uuid4(), globus_path='/mnt/foo/')
        # NB: name must contain 'flatiron'!
        repo_main = DataRepository.objects.create(
            name='flatiron', globus_is_personal=False,
            globus_endpoint_id=uuid4(), globus_path='/mnt/foo/')
        # Create one session per lab
        self.subjects = [
            Subject.objects.create(
                nickname=f'subject{i}', lab=lab) for i, lab in enumerate(self.labs)]
        sessions = [Session.objects.create(
            subject=sub, number=1, lab=lab) for lab, sub in zip(self.labs, self.subjects)]
        # Create datasets and file records
        self.dset_names = ['ephysData.raw.ap.bin', 'imaging.frames.tar.bz2', 'foo.bar.baz']
        self.dsets = []
        for session in sessions:  # for one session in each lab, create one of each dataset
            self.dsets.extend(
                Dataset.objects.create(name=name, session=session,
                                       dataset_type=next(x for x in self.dtypes if x.name in name))
                for name in self.dset_names)

        # Create file record on each lab's local server and main repo
        session = 'subject/2020-01-01/001'
        self.records = []  # All file records
        for d in self.dsets:
            for i, repo in enumerate((repo1, repo2, repo3, repo_main)):
                if repo.globus_is_personal is False:
                    rel_path = f'{session}/{TestManagementFiles._dataset_uuid_name(d)}'
                elif repo.lab != d.session.lab:
                    continue  # Don't create file record for dataset if session lab different
                else:
                    rel_path = f'{session}/{d.name}'
                    if i == 0:
                        rel_path = 'Data2/' + rel_path
                    if i == 1:
                        rel_path = '/' + rel_path
                self.records.append(
                    FileRecord.objects.create(
                        relative_path=rel_path, exists=True, dataset=d, data_repository=repo)
                )

    def test_get_absolute_path(self):
        expected = '/mnt/foo/subject/2020-01-01/001/ephysData.raw.ap.bin'
        self.assertEqual(expected, transfers._get_absolute_path(self.records[0]))
        expected = '/mnt/foo/subject/2020-01-01/001/ephysData.raw.ap.bin'
        self.assertEqual(expected, transfers._get_absolute_path(self.records[1]))

    def test_get_name_collection_revision(self):
        relative_path = PurePosixPath(self.records[0].relative_path)
        info, resp = transfers._get_name_collection_revision(
            relative_path.name, relative_path.parent.as_posix())
        self.assertIsNone(resp)
        expected = {
            'lab': '', 'subject': 'subject', 'date': '2020-01-01', 'number': '001',
            'collection': '', 'revision': '', 'filename': 'ephysData.raw.ap.bin',
            'full_path': 'Data2/subject/2020-01-01/001/ephysData.raw.ap.bin',
            'rel_dir_path': 'subject/2020-01-01/001'}
        self.assertDictEqual(info, expected)
        relative_path = relative_path.parent / 'alf' / '#2020-10-01#' / relative_path.name
        expected.update(
            {'collection': 'alf', 'revision': '2020-10-01',
             'full_path': relative_path.as_posix()}
        )
        info, resp = transfers._get_name_collection_revision(
            relative_path.name, relative_path.parent.as_posix())
        self.assertIsNone(resp)
        self.assertDictEqual(info, expected)

        relative_path = relative_path.parent / 'invalid' / relative_path.name
        info, resp = transfers._get_name_collection_revision(
            relative_path.name, relative_path.parent.as_posix())
        self.assertIsNone(info)
        self.assertIsInstance(resp, Response)
        self.assertEqual(resp.status_code, 400)
        self.assertIn('Invalid ALF path', resp.data['detail'])
        info, resp = transfers._get_name_collection_revision(
            relative_path.name, 'subject/1-1-03/1/@lf')
        self.assertIsNone(info)
        self.assertIsInstance(resp, Response)
        self.assertEqual(resp.status_code, 400)
        self.assertIn('Invalid ALF path', resp.data['detail'])

    def test_get_aggregate_collection_revision(self):
        # For example: Subjects/cortexlab/SP044/#2020-01-01#/obj.attr.ext
        #              Tags/2026_Q1_Wang_Yu_et_al/obj.attr.ext
        f = transfers.get_aggregate_collection_revision
        # Check processes revisions in filenames list
        # Check parses identifier and relation parts
        relative_path = 'Subjects/cortexlab/SP044'
        filenames =[
            'obj.attr.ext',
            '#2020-01-01#/obj.attr.ext'
        ]
        dataset_path_parsed, resp = f(filenames, relative_path)
        self.assertIsNone(resp) # should be no error response
        self.assertEqual(len(dataset_path_parsed), 2)
        expected = {
            'full_path': 'Subjects/cortexlab/SP044/obj.attr.ext',
            'filename': filenames[0],
            'rel_dir_path': '',  # entire dir path captured by collection and revision
            'collection': relative_path,
            'revision': None,
            'relation': 'Subjects',
            'identifier': 'cortexlab/SP044'
        }
        self.assertDictEqual(dataset_path_parsed[0], expected)
        self.assertEqual(dataset_path_parsed[1]['revision'], '2020-01-01')

        # Check handles no collection and no revision
        dataset_path_parsed, resp = f(filenames, '')
        expected = [
            {
                'full_path': filenames[0],
                'filename': filenames[0],
                'rel_dir_path': '',
                'collection': None,
                'revision': None,
                'identifier': None,
                'relation': None
            },
            {
                'full_path': filenames[1],
                'filename': filenames[0],
                'rel_dir_path': '',
                'collection': None,
                'revision': '2020-01-01',
                'identifier': None,
                'relation': None
            }
        ]
        self.assertIsNone(resp)
        self.assertDictEqual(dataset_path_parsed[0], expected[0])
        self.assertDictEqual(dataset_path_parsed[1], expected[1])

        # Check handles single collection (shouldn't error parsing identifier and relation)
        dataset_path_parsed, resp = f(filenames, 'foo')
        self.assertIsNone(resp)
        self.assertEqual(dataset_path_parsed[0]['collection'], 'foo')
        self.assertIsNone(dataset_path_parsed[0]['identifier'])
        self.assertIsNone(dataset_path_parsed[0]['relation'])

        # Check error on repeated revisions
        dataset_path_parsed, resp = f(filenames, '#rev1a#')
        self.assertIsInstance(resp, Response)
        self.assertEqual(resp.status_code, 400)

        # Check error on unsupported characters
        dataset_path_parsed, resp = f(filenames[:1], 'foo/b+r/baz')
        self.assertIsInstance(resp, Response)
        self.assertEqual(resp.status_code, 400)

import logging
import markdown as _markdown
from one.alf.spec import QC

from django.core.exceptions import ValidationError
from django.core.validators import RegexValidator
from django.db import models
from django.db.models import Q
from django.conf import settings
from django.utils import timezone
from django.contrib.contenttypes.fields import GenericForeignKey
from django.contrib.contenttypes.models import ContentType

from actions.models import Session
from alyx.base import BaseModel, modify_fields, BaseManager, CharNullField, BaseQuerySet, ALF_SPEC

logger = logging.getLogger(__name__)


def _related_string(field):
    return "%(app_label)s_%(class)s_" + field + "_related"


def default_timezone():
    return settings.TIME_ZONE


# Data repositories
# ------------------------------------------------------------------------------------------------

class NameManager(models.Manager):
    def get_by_natural_key(self, name):
        return self.get(name=name)


class DataRepositoryType(BaseModel):
    """
    A type of data repository, e.g. local SAMBA file server; web archive; LTO tape
    """
    objects = NameManager()

    name = models.CharField(max_length=255, unique=True)

    class Meta:
        ordering = ('name',)

    def __str__(self):
        return "<DataRepositoryType '%s'>" % self.name


class DataRepository(BaseModel):
    """
    A data repository e.g. a particular local drive, specific cloud storage
    location, or a specific tape.

    Stores an absolute path to the repository root as a URI (e.g. for SMB
    file://myserver.mylab.net/Data/ALF/; for web
    https://www.neurocloud.edu/Data/). Additional information about the
    repository can stored in JSON  in a type-specific manner (e.g. which
    cardboard box to find a tape in)
    """
    objects = NameManager()

    name = models.CharField(max_length=255, unique=True)
    repository_type = models.ForeignKey(
        DataRepositoryType, null=True, blank=True, on_delete=models.CASCADE)
    hostname = models.CharField(
        max_length=200, blank=True,
        validators=[RegexValidator(r'^[a-zA-Z0-9\.\-\_]+$',
                                   message='Invalid hostname',
                                   code='invalid_hostname')],
        help_text="Host name of the network drive")
    data_url = models.URLField(
        blank=True, null=True,
        help_text="URL of the data repository, if it is accessible via HTTP")
    timezone = models.CharField(
        max_length=64, blank=True, default=default_timezone,
        help_text="Timezone of the server "
        "(see https://en.wikipedia.org/wiki/List_of_tz_database_time_zones)")
    globus_path = models.CharField(
        max_length=1000, blank=True,
        help_text="absolute path to the repository on the server e.g. /mnt/something/")
    globus_endpoint_id = models.UUIDField(
        blank=True, null=True, help_text="UUID of the globus endpoint")
    globus_is_personal = models.BooleanField(
        null=True, blank=True, help_text="whether the Globus endpoint is personal or not. "
        "By default, Globus cannot transfer a file between two personal endpoints.")

    def __str__(self):
        return "<DataRepository '%s'>" % self.name

    class Meta:
        verbose_name_plural = "data repositories"
        ordering = ('name',)


# Datasets
# ------------------------------------------------------------------------------------------------

class DataFormat(BaseModel):
    """
    A descriptor to accompany a Dataset or DataCollection, saying what sort of information is
    contained in it. E.g. "Neuropixels raw data, formatted as flat binary file" "eye camera
    movie as mj2", etc. Normally each DatasetType will correspond to a specific 3-part alf name
    (for individual files) or the first word of the alf names (for DataCollections)
    """

    objects = NameManager()

    name = models.CharField(
        max_length=255, unique=True,
        help_text="short identifying name, e.g. 'npy'")

    description = models.CharField(
        max_length=255, blank=True,
        help_text="Human-readable description of the file format e.g. 'npy-formatted square "
        "numerical array'.")

    file_extension = models.CharField(
        max_length=255,
        validators=[RegexValidator(r'^\.[^\.]+$',
                                   message='Invalid file extension, should start with a dot',
                                   code='invalid_file_extension')],
        help_text="file extension, starting with a dot.")

    matlab_loader_function = models.CharField(
        max_length=255, blank=True,
        help_text="Name of MATLAB loader function'.")

    python_loader_function = models.CharField(
        max_length=255, blank=True,
        help_text="Name of Python loader function'.")

    class Meta:
        verbose_name_plural = "data formats"
        ordering = ('name',)

    def __str__(self):
        return "<DataFormat '%s'>" % self.name


class DatasetType(BaseModel):
    """
    A descriptor to accompany a Dataset or DataCollection, saying what sort of information is
    contained in it. E.g. "Neuropixels raw data, formatted as flat binary file" "eye camera
    movie as mj2", etc. Normally each DatasetType will correspond to a specific 3-part alf name
    (for individual files) or the first word of the alf names (for DataCollections)
    """

    objects = NameManager()

    name = models.CharField(
        max_length=255, unique=True, blank=True, null=False,
        help_text="Short identifying nickname, e.g. 'spikes.times'")

    created_by = models.ForeignKey(
        settings.AUTH_USER_MODEL, blank=True, null=True,
        on_delete=models.CASCADE,
        related_name=_related_string('created_by'),
        help_text="The creator of the data.")

    description = models.CharField(
        max_length=1023, blank=True,
        help_text="Human-readable description of data type. Should say what is in the file, and "
        "how to read it. For DataCollections, it should list what Datasets are expected in the "
        "the collection. E.g. 'Files related to spike events, including spikes.times.npy, "
        "spikes.clusters.npy, spikes.amps.npy, spikes.depths.npy")

    filename_pattern = CharNullField(
        max_length=255, unique=True, null=True, blank=True,
        help_text="File name pattern (with wildcards) for this file in ALF naming convention. "
        "E.g. 'spikes.times.*' or '*.timestamps.*', or 'spikes.*.*' for a DataCollection, which "
        "would include all files starting with the word 'spikes'. NB: Case-insensitive matching."
        "If null, the name field must match the object.attribute part of the filename."
    )

    class Meta:
        ordering = ('name',)

    def __str__(self):
        return "<DatasetType %s>" % self.name

    def save(self, *args, **kwargs):
        """Ensure filename_pattern is lower case."""
        if self.filename_pattern:
            self.filename_pattern = self.filename_pattern.lower()
        return super().save(*args, **kwargs)


class BaseExperimentalData(BaseModel):
    """
    Abstract base class for all data acquisition models. Never used directly.

    Contains an Session link, to provide information about who did the experiment etc. Note that
    sessions can be organized hierarchically, and this can point to any level of the hierarchy
    """
    session = models.ForeignKey(
        Session, blank=True, null=True,
        on_delete=models.CASCADE,
        related_name=_related_string('session'),
        help_text="The Session to which this data belongs")

    created_by = models.ForeignKey(
        settings.AUTH_USER_MODEL, blank=True, null=True,
        on_delete=models.CASCADE,
        related_name=_related_string('created_by'),
        help_text="The creator of the data.")

    created_datetime = models.DateTimeField(
        blank=True, null=True, default=timezone.now,
        help_text="The creation datetime.")

    generating_software = models.CharField(
        max_length=255, blank=True,
        help_text="e.g. 'ChoiceWorld 0.8.3'")

    provenance_directory = models.ForeignKey(
        'data.Dataset', blank=True, null=True,
        on_delete=models.CASCADE,
        related_name=_related_string('provenance'),
        help_text="link to directory containing intermediate results")

    class Meta:
        abstract = True


def default_dataset_type():
    return DatasetType.objects.get_or_create(name='unknown')[0].pk


def default_data_format():
    return DataFormat.objects.get_or_create(name='unknown')[0].pk


class TagManager(NameManager):
    def resolve(self, name):
        """Return the tag names a tag stands for, or None if no tag has this exact name.

        An alias (json {"latest": <tag>}) stands for its target, and a tag stands for itself
        plus the tags listed in its json "members".
        """
        tag = self.filter(name=name).first()
        if tag and (latest := (tag.json or {}).get('latest')):
            tag = self.get(name=latest)
        return tag and [tag.name, *(tag.json or {}).get('members', [])]

    def lookup(self, value, field='tags__name', default='icontains'):
        """Q object on the resolved names of tag `value`, or on `field__default` if no such tag."""
        names = self.resolve(value)
        return Q(**{f'{field}__in': names}) if names else Q(**{f'{field}__{default}': value})


class Tag(BaseModel):
    """A named set of datasets, typically a data release.

    A tag holds direct links to its datasets. Its json field can make it stand for other tags too:

    - ``{"members": ["2026_Q1_X", "2026_Q2_X"]}``: a dated release that adds datasets to earlier
      ones. It resolves to its own datasets plus those of every member. The list is complete:
      members' own members are not followed.
    - ``{"latest": "2026_Q2_X"}``: an alias, for example a project tag with no date prefix that
      always points at the latest release. It resolves to what its target resolves to, and has no
      datasets of its own.

    The REST ``tag`` filters (sessions, insertions, fields-of-view, datasets, data-notices),
    ``cache/info/<tag>`` and the ``one_cache --tag`` command resolve tags this way. The generic
    ``django`` filter and ORM lookups such as ``tags__name`` only match direct links.
    """
    objects = TagManager()
    name = models.CharField(max_length=255, blank=True, help_text="Long name", unique=True)
    description = models.CharField(max_length=1023, blank=True)
    protected = models.BooleanField(default=False)
    public = models.BooleanField(default=False)
    hash = models.CharField(blank=True, null=True, max_length=64,
                            help_text=("Hash of the data buffer, SHA-1 is 40 hex chars, while md5"
                                       "is 32 hex chars"))

    class Meta:
        ordering = ('name',)

    def __str__(self):
        return "<Tag %s>" % self.name

    def clean(self):
        """Members and alias targets must be existing tags that are not aliases themselves."""
        js = self.json or {}
        names = set(js.get('members', [])) | ({js['latest']} if 'latest' in js else set())
        targets = Tag.objects.filter(name__in=names)
        if ('latest' in js and 'members' in js) or targets.count() != len(names) or any(
                'latest' in (t.json or {}) for t in targets):
            raise ValidationError(f'Invalid tag json {js}: use either "members" or "latest", '
                                  'naming existing tags that are not aliases')

    def save(self, *args, **kwargs):
        self.clean()
        return super().save(*args, **kwargs)


class Revision(BaseModel):
    """
    Dataset revision information
    """
    objects = NameManager()
    name_validator = RegexValidator(f"^{ALF_SPEC['revision']}$",
                                    "Revisions must only contain letters, "
                                    "numbers, hyphens, underscores and forward slashes.")
    name = models.CharField(max_length=255, blank=True, help_text="Long name",
                            unique=True, null=False, validators=[name_validator])
    description = models.CharField(max_length=1023, blank=True)
    created_datetime = models.DateTimeField(blank=True, null=True, default=timezone.now,
                                            help_text="created date")

    class Meta:
        ordering = ('name',)

    def __str__(self):
        return "<Revision %s>" % self.name

    def save(self, *args, **kwargs):
        self.clean_fields()
        return super(Revision, self).save(*args, **kwargs)


class DatasetQuerySet(BaseQuerySet):
    """A Queryset that checks for protected datasets before deletion"""

    def delete(self, force=False):
        if (protected := self.filter(tags__protected=True)).exists():
            if force:
                logger.warning('The following protected datasets will be deleted:\n%s',
                               '\n'.join(map(str, protected.values_list('name', 'session_id'))))
            else:
                logger.error(
                    'The following protected datasets cannot be deleted without force=True:\n%s',
                    '\n'.join(map(str, protected.values_list('name', 'session_id'))))
                raise models.ProtectedError(
                    f'Failed to delete {protected.count()} dataset(s) due to protected tags',
                    protected)
        super().delete()


class DatasetManager(BaseManager):
    def get_queryset(self):
        qs = DatasetQuerySet(self.model, using=self._db)
        qs = qs.select_related('dataset_type', 'data_format')
        return qs


@modify_fields(name={
    'blank': False,
})
class Dataset(BaseExperimentalData):
    """
    A chunk of data that is stored outside the database, most often a rectangular binary array.
    There can be multiple FileRecords for one Dataset, which will be different physical files,
    all containing identical data, with the same MD5.

    Note that by convention, binary arrays are stored as .npy and text arrays as .tsv
    """
    objects = DatasetManager()

    # Generic foreign key to arbitrary model instances allows polymorphic relationships
    content_type = models.ForeignKey(ContentType, on_delete=models.CASCADE, null=True, blank=True)
    object_id = models.UUIDField(help_text="UUID of an object whose type matches content_type.",
                                 null=True, blank=True)
    content_object = GenericForeignKey()

    file_size = models.BigIntegerField(blank=True, null=True, help_text="Size in bytes")

    md5 = models.UUIDField(blank=True, null=True,
                           help_text="MD5 hash of the data buffer")

    hash = models.CharField(blank=True, null=False, max_length=64,
                            help_text=("Hash of the data buffer, SHA-1 is 40 hex chars, while md5"
                                       "is 32 hex chars"))

    # here we usually refer to version as an algorithm version such as ibllib-1.4.2
    version = models.CharField(blank=True, null=False, max_length=64,
                               help_text="version of the algorithm generating the file")

    # the collection comprises session sub-folders
    collection_validator = RegexValidator(f"^{ALF_SPEC['collection']}$",
                                          "Collections must only contain letters, "
                                          "numbers, hyphens, underscores and forward slashes.")
    collection = models.CharField(blank=True, null=False, max_length=255,
                                  help_text='file subcollection or subfolder',
                                  validators=[collection_validator])

    dataset_type = models.ForeignKey(
        DatasetType, blank=False, null=False, on_delete=models.SET_DEFAULT,
        default=default_dataset_type)

    data_format = models.ForeignKey(
        DataFormat, blank=False, null=False, on_delete=models.SET_DEFAULT,
        default=default_data_format)

    revision = models.ForeignKey(
        Revision, blank=True, null=True, on_delete=models.SET_NULL)

    tags = models.ManyToManyField('data.Tag', blank=True, related_name='datasets')

    auto_datetime = models.DateTimeField(auto_now=True, blank=True, null=True,
                                         verbose_name='last updated')

    default_dataset = models.BooleanField(default=True,
                                          help_text="Whether this dataset is the default "
                                                    "latest revision")

    QC_CHOICES = [(e.value, e.name) for e in QC]
    qc = models.IntegerField(default=QC.NOT_SET, choices=QC_CHOICES,
                             help_text=' / '.join([str(q[0]) + ': ' + q[1] for q in QC_CHOICES]))

    class Meta:
        indexes = [
            # `?datasets=` on the sessions, insertions and fields-of-view REST endpoints looks
            # datasets up by name. Deduplication keeps this small (~23 MB for 3.2M rows) as the
            # same few hundred names repeat throughout the table.
            models.Index(fields=['name'], name='data_dataset_name_idx'),
        ]

    @property
    def is_online(self):
        fr = self.file_records.filter(data_repository__globus_is_personal=False)
        return bool(fr.count() and any(fr.values_list('exists', flat=True)))

    @property
    def is_protected(self):
        return bool(self.tags.filter(protected=True).count())

    @property
    def is_public(self):
        return bool(self.tags.filter(public=True).count())

    @property
    def data_url(self):
        # Select in Python rather than filtering the queryset so that prefetched records are used
        records = sorted(
            (fr for fr in self.file_records.all()
             if fr.exists and fr.data_repository.data_url is not None),
            key=lambda fr: fr.data_repository.name, reverse=True)
        if records:
            # returns preferentially globus non-personal endpoint (NULL last, as in PostgreSQL)
            rank = {False: 0, True: 1, None: 2}
            return min(records, key=lambda fr: rank[fr.data_repository.globus_is_personal]).data_url

    def __str__(self):
        date = self.created_datetime.strftime('%d/%m/%Y at %H:%M')
        return "<Dataset %s %s '%s' by %s on %s>" % (
            str(self.pk)[:8], getattr(self.dataset_type, 'name', ''),
            self.name, self.created_by, date)

    def save(self, *args, **kwargs):
        # when a dataset is saved / created make sure the probe insertion is set in the reverse m2m
        super(Dataset, self).save(*args, **kwargs)
        if not self.collection:
            return
        self.clean_fields()  # Validate collection field
        from experiments.models import ProbeInsertion, FOV
        parts = self.collection.rsplit('/')
        if len(parts) > 1:
            name = parts[1]
            pis = ProbeInsertion.objects.filter(session=self.session, name=name)
            if len(pis):
                self.probe_insertion.set(pis.values_list('pk', flat=True))
            fovs = FOV.objects.filter(session=self.session, name=name)
            if len(fovs):
                self.field_of_view.set(fovs.values_list('pk', flat=True))

    def delete(self, *args, force=False, **kwargs):
        # If a dataset is protected and force=False, raise an exception
        # NB This is not called when bulk deleting or in cascading deletes
        if self.is_protected and not force:
            tags = self.tags.filter(protected=True).values_list('name', flat=True)
            tags_str = '"' + '", "'.join(tags) + '"'
            logger.error(f'Dataset {self.name} is protected by tag(s); use force=True.')
            raise models.ProtectedError(
                f'Failed to delete dataset {self.name} due to protected tag(s) {tags_str}', self)
        super().delete(*args, **kwargs)


# Files
# ------------------------------------------------------------------------------------------------
class FileRecordManager(models.Manager):
    def get_queryset(self):
        qs = super(FileRecordManager, self).get_queryset()
        qs = qs.select_related('data_repository')
        return qs


class FileRecord(BaseModel):
    """
    A single file on disk or tape. Normally specified by a path within an archive. If required,
    more details can be in the JSON
    """

    objects = FileRecordManager()

    dataset = models.ForeignKey(Dataset, related_name='file_records', on_delete=models.CASCADE)

    data_repository = models.ForeignKey(
        'DataRepository', on_delete=models.CASCADE)

    relative_path = models.CharField(
        max_length=1000,
        validators=[RegexValidator(r'^[a-zA-Z0-9\_][^\\\:]+$',
                                   message='Invalid path',
                                   code='invalid_path')],
        help_text="path name within repository")

    exists = models.BooleanField(
        default=False, help_text="Whether the file exists in the data repository", )

    class Meta:
        unique_together = (('data_repository', 'relative_path'),)

    @property
    def data_url(self):
        root = self.data_repository.data_url
        if not root:
            return None
        from one.alf.path import add_uuid_string
        return root + add_uuid_string(self.relative_path, self.dataset_id).as_posix()

    def save(self, *args, **kwargs):
        """this is to trigger the update of the auto-date field"""
        super(FileRecord, self).save(*args, **kwargs)
        # Save the dataset as well to make sure the auto datetime in the dateset is updated when
        # associated file record is saved
        self.dataset.save()

    def __str__(self):
        return "<FileRecord '%s' by %s>" % (self.relative_path, self.dataset.created_by)


# Download table
# ------------------------------------------------------------------------------------------------

class Download(BaseModel):
    user = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.CASCADE)
    dataset = models.ForeignKey(Dataset, on_delete=models.CASCADE)
    first_download = models.DateTimeField(auto_now_add=True)
    last_download = models.DateTimeField(auto_now=True)
    count = models.IntegerField(default=0)
    projects = models.ManyToManyField('subjects.Project', blank=True)

    class Meta:
        unique_together = (('user', 'dataset'),)

    def increment(self):
        self.count += 1
        self.save()

    def __str__(self):
        return '<Download of %s dataset by %s (%d)>' % (
            self.dataset.dataset_type.name, self.user.username, self.count)


def new_download(dataset, user, projects=()):
    d, _ = Download.objects.get_or_create(user=user, dataset=dataset)
    d.projects.add(*projects)
    d.increment()
    return d


class DataNotice(BaseModel):
    """A notice about data quality issues that may affect one or more datasets."""

    class IMPORTANCE(models.IntegerChoices):
        CRITICAL = 50
        MAJOR = 40
        MINOR = 30
        INSIGNIFICANT = 20

    description = models.TextField(blank=True)
    importance = models.IntegerField(
        default=IMPORTANCE.INSIGNIFICANT, choices=IMPORTANCE,
        help_text=' / '.join([f'{q.value}: {q.name}' for q in IMPORTANCE]))

    datasets = models.ManyToManyField(
        Dataset, blank=True, related_name='data_notices')
    created_by = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        null=True,
        blank=True,
        on_delete=models.SET_NULL,
        related_name='data_notices',
    )
    created_datetime = models.DateTimeField(auto_now_add=True)
    version_affected = models.CharField(max_length=64, blank=True)
    affected_date_start = models.DateField(null=True, blank=True)
    affected_date_end = models.DateField(null=True, blank=True)

    def description_html(self):
        """Render description as safe HTML via markdown."""
        if not self.description:
            return ''
        return _markdown.markdown(self.description, extensions=['extra'])

    def importance_panel_class(self):
        """Bootstrap panel class for this notice's importance level."""
        return {
            self.IMPORTANCE.CRITICAL: 'danger',
            self.IMPORTANCE.MAJOR: 'warning',
            self.IMPORTANCE.MINOR: 'info',
            self.IMPORTANCE.INSIGNIFICANT: 'default',
        }.get(self.importance, 'default')

    def importance_badge_color(self):
        """Hex color for the importance badge."""
        return {
            self.IMPORTANCE.CRITICAL: '#c9302c',
            self.IMPORTANCE.MAJOR: '#ec971f',
            self.IMPORTANCE.MINOR: '#31b0d5',
            self.IMPORTANCE.INSIGNIFICANT: '#6c757d',
        }.get(self.importance, '#6c757d')

    class Meta:
        ordering = ('-importance', '-created_datetime', 'name')

    def __str__(self):
        return self.name or str(self.id)

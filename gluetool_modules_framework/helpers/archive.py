# Copyright Contributors to the Testing Farm project.
# SPDX-License-Identifier: Apache-2.0

import fnmatch
import gzip
import os
import re
import shutil
import stat
from glob import glob
import tempfile

import gluetool
from gluetool.glue import GlueError
from gluetool.log import log_dict
from gluetool.utils import Command, normalize_bool_option, render_template
from gluetool.result import Result
from gluetool_modules_framework.libs.file_stat import FileStat, settled_file_stat
from gluetool_modules_framework.libs.threading import RepeatTimer
from gluetool_modules_framework.libs.pipeline_stages import PIPELINE_ARCHIVING_STARTED, PIPELINE_ARCHIVING_FINISHED

from typing import Any, Dict, List, Optional, Set, Tuple

DEFAULT_RETRY_TIMEOUT = 30
DEFAULT_RETRY_TICK = 10
DEFAULT_PARALLEL_ARCHIVING_TICK = 30
DEFAULT_RSYNC_TIMEOUT = 120
DEFAULT_VERIFY_TICK = 5
DEFAULT_VERIFY_TIMEOUT = 1800
DEFAULT_PARALLEL_ARCHIVING_FINISH_TICK = 5
DEFAULT_PARALLEL_ARCHIVING_FINISH_TIMEOUT = 1800
DEFAULT_BATCH_MAX_FILES = 0
DEFAULT_BATCH_MAX_SIZE = 256

ARCHIVE_STAGES = ['execute', 'progress', 'destroy']
# Stages which use a copy for syncing
ARCHIVE_STAGES_USING_COPY = ['execute', 'progress']
SOURCE_DESTINATION_ENTRY_KEYS = ['source', 'exclude', 'destination', 'permissions', 'verify', 'compression']

# Layout of a batch staging directory, see `prepare_batch_tree`. The file list deliberately lives
# next to the transfer root, never inside it - `hide_secrets` runs `sed -i` over everything under
# its search path, so a secret value appearing in a path would otherwise rewrite the list itself.
BATCH_TREE_DIR_NAME = 'tree'
BATCH_LIST_FILE_NAME = 'files-from.txt'
# Scratch directory of `rsync_filter_names`, also next to the transfer root.
BATCH_FILTER_DIR_NAME = 'filter'

# rsync options adding filter rules, see `rsync_filter_options`. The first group takes a value, either
# as `--option=value` or as the next argument, the second one does not.
RSYNC_FILTER_VALUE_OPTIONS = ['--exclude', '--include', '--filter', '--exclude-from', '--include-from', '-f']
RSYNC_FILTER_FLAG_OPTIONS = ['--cvs-exclude', '-C', '-F', '-FF']

# rsync exit codes tolerated for a batched transfer:
# * 24 - source files vanished, expected against logs which are still being written to
# * 23 - partial transfer due to an error, a single unreadable file must not cost the whole batch
RSYNC_VANISHED_EXIT_CODE = 24
RSYNC_PARTIAL_EXIT_CODE = 23
RSYNC_PARTIAL_EXIT_CODES = [RSYNC_PARTIAL_EXIT_CODE, RSYNC_VANISHED_EXIT_CODE]


class Archive(gluetool.Module):
    """
    The module is used to archive artifacts from the testing farm to a remote location.

    The module supports SOURCE_DESTINATION_MAP environment variable which can be used to specify
    additional source-destination mappings. The variable is a string of the following format:
    <SOURCE>:[<EXCLUDE1>,<EXCLUDE2>]:[<DESTINATION>]:[<PERMISSIONS>]:[<STAGE>]#...

    For example:
    example-directory/*:^excluded-file1$,^excluded-file2$:example-destination:777:destroy

    The ``SOURCE`` is a path to the directory that should be archived. It is a glob.
    The ``EXCLUDE`` is a list of patterns used to exclude files from the archive. The entries are regexes.
    The ``DESTINATION`` is a path to the destination directory.
    The ``PERMISSIONS`` defines the permissions for the destination directory.
    The ``STAGE`` specifies when the archive should be performed. See ARCHIVE_STAGES for available stages.

    The ``archive-mode`` option supports four modes: ``daemon``, ``ssh``, ``local`` and ``s3``:
    * The ``daemon`` mode uses the rsync daemon to with rsync protocol
    * The ``ssh`` mode uses rsync with ssh protocol
    * The ``local`` mode copies files locally with rsync. It should be used only for testing and development.
    * The ``s3`` mode uses the AWS cli to sync files to S3 bucket.

    Multiple modes can be selected with a comma-separated list or by repeating ``archive-mode``.
    For example, ``--archive-mode daemon,s3`` archives artifacts with both rsync and S3.

    Use the ``verify`` flag to verify given path on the artifact location provided by the ``coldstore`` module.
    Verification checks only that location, not every selected archive mode, and is skipped if any mode fails
    or only ``local`` mode is selected.

    Source-destination map entries can enable gzip compression with ``compression: true``. For example::

        destroy:
          - source: "work-*/**/*.log"
            compression: true

    Compression is disabled by default and is intended for the ``destroy`` stage. It is supported in other
    stages, but each progress tick recompresses the full snapshot, even for unchanged files. Compressed rsync
    transfers also read and checksum same-sized files on both sides on every tick, including on the shared
    artifacts host. Prefer uncompressed progress uploads and enable compression only for final artifacts.
    Regular files are copied, redacted and compressed before uploading, without modifying the originals.
    The uploaded filename gets a ``.gz`` suffix, including when ``destination`` renames it. Explicit directory
    destinations should end with ``/``.
    With only per-entry compression, directories and symlinks are uploaded without compression, with a debug message.
    Already compressed files are not detected: selecting ``file.gz`` produces ``file.gz.gz``. Compression failures
    warn, report to Sentry when configured, and upload the redacted, uncompressed copy instead.
    Redaction failures still prevent upload. An existing ``.gz`` sibling prevents compression, with a warning.

    The ``compress-files-with-suffixes`` option selects regular files by case-sensitive suffix, including
    files nested inside archived directories, in all stages. Specify leading dots, for example
    ``.txt, .xml, .json, .yaml, .log``. A filename equal to the suffix (such as ``.log``) is not matched.
    Symlinks are never compressed or traversed. Per-entry ``compression: false`` opts out, including for a
    directory's contents; ``compression: true`` forces single-file compression regardless of suffix.
    Omitted or empty per-entry values fall back to suffix matching.

    Compression applies per entry: another entry can still upload the original representation by disabling
    compression. Previous remote files are not deleted. Report links and machine consumers are not updated
    automatically; select files whose consumers support the changed filename and format.
    The ``SOURCE_DESTINATION_MAP`` environment variable follows ``compress-files-with-suffixes`` but has no
    per-entry compression flag.
    Rsync filters still match the original filename, and compressed rsync transfers use checksums to detect
    changed contents even when their size and timestamp match an earlier upload.

    The ``enable-batched-archiving`` option makes the copy based stages transfer all their files with a
    single ``rsync --files-from`` invocation per rsync archive mode instead of one invocation per file.
    A stage globbing hundreds of files therefore opens one connection to the artifacts host instead of
    hundreds, and runs ``hide_secrets`` once over the staged tree instead of once per file. The ``s3``
    mode, if selected, uploads the same staged and redacted files one by one.

    Files are batched only when nothing about them needs a whole invocation rsync option or a per file
    step of its own, see :py:meth:`is_batchable`. Anything else, and the whole ``destroy`` stage, keeps
    using the per file code path, which is also the fallback when a batched transfer fails. Compressed
    files always use this per file path.

    Filter rules passed via ``rsync-options``, like ``--exclude``, keep their per file behaviour. A per
    file transfer of a copy based stage shows rsync only the file name, while a batched one shows the
    whole relative path, so the batched invocation leaves the rules out and the module evaluates them
    against the file names instead, see :py:meth:`rsync_filter_names`. Use the per entry ``exclude``
    regexes to keep files out of the archive by their path, and ``batch-exclude`` to archive files one
    by one instead of in a batch.
    """

    name = 'archive'
    description = 'Archive artifacts from the testing farm to a remote location.'
    shared_functions = ['publish_before_final_report']

    options = {
        'disable-archiving': {
            'help': 'Disable archiving.',
            'action': 'store_true',
        },
        'artifacts-host': {
            'help': 'Host of the machine where artifacts will be stored. It can also contain user i.e. user@host.',
            'type': str,
        },
        'artifacts-rsync-host': {
            'help': 'Rsync daemon host where artifacts will be stored.',
            'type': str,
        },
        'artifacts-root': {
            'help': 'Root directory where artifacts will be stored.',
            'type': str,
        },
        'artifacts-local-root': {
            'help': 'Root directory where artifacts will be stored locally.',
            'type': str,
        },
        'source-destination-map': {
            'help': 'Mapping of source to destination paths and permissions.',
            'metavar': 'FILE'
        },
        'archive-mode': {
            'help': 'Archive modes to use (daemon, ssh, local, s3). Can be specified multiple times or as a '
                    'comma-separated list. Artifacts are archived using every selected mode.',
            'action': 'append',
            'default': [],
        },
        'rsync-options': {
            'help': 'Rsync options to use.',
            'action': 'append',
            'default': []
        },
        'retry-tick': {
            'help': 'Timeout between retries for failed rsync operations. (default: %(default)s)',
            'metavar': 'RETRY_TICK',
            'type': int,
            'default': DEFAULT_RETRY_TICK,
        },
        'retry-timeout': {
            'help': 'Timeout for rsync retries in seconds. (default: %(default)s)',
            'metavar': 'RETRY_TIMEOUT',
            'type': int,
            'default': DEFAULT_RETRY_TIMEOUT,
        },
        'verify-tick': {
            'help': 'Timeout between archive verification retries. (default: %(default)s)',
            'metavar': 'VERIFY_TICK',
            'type': int,
            'default': DEFAULT_VERIFY_TICK,
        },
        'verify-timeout': {
            'help': 'Timeout for archive verification in seconds. (default: %(default)s)',
            'metavar': 'VERIFY_TIMEOUT',
            'type': int,
            'default': DEFAULT_VERIFY_TIMEOUT,
        },
        'rsync-timeout': {
            'help': 'Timeout for the rsync command. (default: %(default)s)',
            'metavar': 'RCYNC_TIMEOUT',
            'type': int,
            'default': DEFAULT_RSYNC_TIMEOUT,
        },
        'enable-parallel-archiving': {
            'help': 'Enable archiving which runs in parallel with the pipeline execution.',
            'action': 'store_true',
        },
        'parallel-archiving-tick': {
            'help': 'Archive artifacts every PIPELINE_CANCELLATION_TICK seconds (default: %(default)s)',
            'metavar': 'PARALLEL_ARCHIVING_TICK',
            'type': int,
            'default': DEFAULT_PARALLEL_ARCHIVING_TICK
        },
        'parallel-archiving-finish-timeout': {
            'help': 'Timeout for parallel archiving to finish in seconds. (default: %(default)s)',
            'metavar': 'PARALLEL_ARCHIVING_FINISH_TIMEOUT',
            'type': int,
            'default': DEFAULT_PARALLEL_ARCHIVING_FINISH_TIMEOUT,
        },
        'parallel-archiving-finish-tick': {
            'help': 'Timeout between parallel archiving finish checks. (default: %(default)s)',
            'metavar': 'PARALLEL_ARCHIVING_FINISH_TICK',
            'type': int,
            'default': DEFAULT_PARALLEL_ARCHIVING_FINISH_TICK,
        },
        'enable-batched-archiving': {
            'help': """
                    Transfer the copy based stages ({}) with a single batched rsync invocation per stage
                    and rsync archive mode instead of one invocation per file. (default: %(default)s)
                    """.format(', '.join(ARCHIVE_STAGES_USING_COPY)),
            'metavar': 'yes|no',
            'default': 'no',
        },
        'batch-max-files': {
            'help': 'Maximum number of files in a single batched rsync invocation, 0 means unlimited. '
                    '(default: %(default)s)',
            'metavar': 'BATCH_MAX_FILES',
            'type': int,
            'default': DEFAULT_BATCH_MAX_FILES,
        },
        'batch-max-size': {
            'help': """
                    Maximum total size, in MiB, of the files staged for a single batched rsync invocation,
                    0 means unlimited. A batch keeps a copy of all its files in the temporary directory at
                    once, this bounds how much space that takes. (default: %(default)s)
                    """,
            'metavar': 'MIB',
            'type': int,
            'default': DEFAULT_BATCH_MAX_SIZE,
        },
        'batch-exclude': {
            'help': """
                    Glob patterns, matched against the transfer relative path, of files to archive one by
                    one instead of in a batch. (default: none)
                    """,
            'action': 'append',
            'default': [],
        },
        'aws-region': {
            'help': 'AWS region to use for S3 archiving.',
            'type': str,
        },
        'aws-s3-bucket': {
            'help': 'AWS S3 bucket to use for archiving.',
            'type': str,
        },
        'aws-access-key-id': {
            'help': 'AWS access key ID to use for archiving.',
            'type': str,
        },
        'aws-secret-access-key': {
            'help': 'AWS secret access key to use for archiving.',
            'type': str,
        },
        'aws-options': {
            'help': 'AWS cli options to use.',
            'action': 'append',
            'default': []
        },
        'compress-files-with-suffixes': {
            'help': 'Case-sensitive file suffixes (including the leading dot, e.g. .txt, .log) to compress with '
                    'gzip before archiving. Can be specified multiple times or as a comma-separated list. '
                    '(default: none)',
            'action': 'append',
            'default': [],
        },
    }

    required_options = ('source-destination-map', 'artifacts-root', 'archive-mode',)

    def __init__(self, *args: Any, **kwargs: Any) -> None:
        super(Archive, self).__init__(*args, **kwargs)

        self._archive_timer: Optional[RepeatTimer] = None
        self._request_id: Optional[str] = None
        # List of (archive mode, path) tuples for created directories.
        # We need to keep track of them to avoid creating them multiple times.
        self._created_directories: List[Tuple[str, str]] = []

    @property
    def archive_modes(self) -> List[str]:
        return list(dict.fromkeys(gluetool.utils.normalize_multistring_option(self.option('archive-mode'))))

    @property
    def compress_file_suffixes(self) -> List[str]:
        return list(dict.fromkeys(
            gluetool.utils.normalize_multistring_option(self.option('compress-files-with-suffixes'))
        ))

    def entry_compression(self, entry: Dict[str, Any]) -> Optional[bool]:
        """Parse per-entry ``compression`` as tri-state: ``True``, ``False``, or ``None``."""
        value = entry.get('compression')
        if value is None or (isinstance(value, str) and not value.strip()):
            return None

        return bool(normalize_bool_option(value))

    def has_compressible_suffix(self, path: str) -> bool:
        """Return whether the basename of ``path`` case-sensitively matches ``compress-files-with-suffixes``."""
        name = os.path.basename(path)
        return any(
            bool(suffix) and name.endswith(suffix) and len(name) > len(suffix)
            for suffix in self.compress_file_suffixes
        )

    def should_compress_file(self, entry: Dict[str, Any], source: str) -> bool:
        """Return whether a single file entry should be compressed."""
        explicit = self.entry_compression(entry)
        if explicit is not None:
            return explicit

        return self.has_compressible_suffix(source)

    def should_compress_directory(self, entry: Dict[str, Any], source: str) -> bool:
        """Return whether a directory entry should compress matching regular files inside it."""
        return (
            bool(self.compress_file_suffixes)
            and self.entry_compression(entry) is not False
            and not os.path.islink(source.rstrip('/') or source)
            and os.path.isdir(source)
        )

    def _directory_has_compressible_files(self, source: str) -> bool:
        for dirpath, _, filenames in os.walk(source, followlinks=False):
            for filename in filenames:
                if not self.has_compressible_suffix(filename):
                    continue

                filepath = os.path.join(dirpath, filename)
                try:
                    if stat.S_ISREG(os.lstat(filepath).st_mode):
                        return True
                except OSError:
                    continue

        return False

    def publish_before_final_report(self) -> None:
        """Finish progress syncing, then publish logs before final analysis.

        Reuse the configured destroy-stage map so the same artifacts are uploaded
        before analysis and again after final results.xml has been written. The
        second sync uploads the final report and any files produced during teardown.
        """
        if self.option('disable-archiving') or not self._request_id:
            return

        if not self.stop_parallel_archiving():
            raise GlueError('Parallel archiving is still active; cannot safely publish before the final report')
        self.archive_stage('destroy', source_copy=True)

    def stop_parallel_archiving(self) -> bool:
        """Cancel the progress timer and report whether it has finished."""
        if not self._archive_timer:
            return True

        self.info('Stopping parallel archiving')
        self._archive_timer.cancel()

        def _wait_for_timer() -> Result[bool, bool]:
            if self._archive_timer and self._archive_timer.is_alive():
                return Result.Error(True)
            return Result.Ok(True)

        try:
            gluetool.utils.wait(
                'wait for parallel archiving to finish',
                _wait_for_timer,
                timeout=self.option('parallel-archiving-finish-timeout'),
                tick=self.option('parallel-archiving-finish-tick')
            )
        except GlueError:
            self.error('Parallel archiving did not finish in time', sentry=True)
            return False

        self._archive_timer = None
        return True

    @property
    def rsync_archive_modes(self) -> List[str]:
        return [mode for mode in self.archive_modes if mode != 's3']

    def sanity(self) -> None:
        modes = self.archive_modes
        invalid = [mode for mode in modes if mode not in ('daemon', 'ssh', 'local', 's3')]
        if not modes or invalid:
            raise GlueError('invalid archive modes: {}'.format(', '.join(invalid) or '(none)'))

        if 'daemon' in self.archive_modes and not self.option('artifacts-rsync-host'):
            raise GlueError('rsync daemon host must be specified when using rsync daemon mode')

        if 'ssh' in self.archive_modes and not self.option('artifacts-host'):
            raise GlueError('artifacts host must be specified when using ssh mode')

        if 'local' in self.archive_modes and not self.option('artifacts-local-root'):
            raise GlueError('artifacts local root must be specified when using local mode')

        if 's3' in self.archive_modes:
            for option in ['aws-region', 'aws-s3-bucket', 'aws-access-key-id', 'aws-secret-access-key']:
                if not self.option(option):
                    raise GlueError('{} option must be specified when using s3 mode'.format(option))

    def source_destination_map(self) -> Any:
        source_destination_map = gluetool.utils.load_yaml(
            gluetool.utils.normalize_path(self.option('source-destination-map')),
        )

        additional_map_var = os.environ.get('SOURCE_DESTINATION_MAP', None)
        if additional_map_var:
            for entry in additional_map_var.split('#'):

                source, exclude, destination, permissions, stage = entry.split(':')
                exclude_split = [entry for entry in exclude.split(',') if entry]

                if stage not in ARCHIVE_STAGES:
                    raise GlueError('Invalid stage "{}" in SOURCE_DESTINATION_MAP env'.format(stage))

                source_destination_map[stage].append({
                    'source': source,
                    'exclude': exclude_split or [],
                    'destination': destination or '',
                    'permissions': permissions or None
                })

        # Render all templates in the map
        # and check everything is set correct
        context = self.shared('eval_context')

        for stage_name, map_stage in source_destination_map.items():
            if stage_name not in ARCHIVE_STAGES:
                raise GlueError('Invalid stage "{}" in source-destination-map'.format(stage_name))

            for dict_entry in map_stage:
                if dict_entry.get('source') is None:
                    raise GlueError('Source path must be specified in source-destination-map entry')

                for key, value in dict_entry.items():
                    if key not in SOURCE_DESTINATION_ENTRY_KEYS:
                        raise GlueError('Invalid key "{}" in source-destination-map entry'.format(key))

                    # Native YAML booleans are not templates. Strings still support templating.
                    if isinstance(value, bool):
                        continue

                    # Render possible templates in the value
                    if value is not None:
                        # Exclude value is a list of strings
                        if isinstance(value, list):
                            dict_entry[key] = [
                                render_template(
                                    sub_entry,
                                    logger=self.logger,
                                    **context
                                )
                                for sub_entry in value
                            ]
                        else:
                            dict_entry[key] = render_template(
                                value, logger=self.logger, **context
                            )

        return source_destination_map

    @gluetool.utils.cached_property
    def artifacts_host(self) -> str:
        return render_template(
            self.option('artifacts-host'),
            logger=self.logger,
            **self.shared('eval_context')
        )

    @gluetool.utils.cached_property
    def artifacts_rsync_host(self) -> str:
        return render_template(
            self.option('artifacts-rsync-host'),
            logger=self.logger,
            **self.shared('eval_context')
        )

    @gluetool.utils.cached_property
    def artifacts_root(self) -> str:
        return render_template(
            self.option('artifacts-root'),
            logger=self.logger,
            **self.shared('eval_context')
        )

    @gluetool.utils.cached_property
    def artifacts_local_root(self) -> str:
        return render_template(
            self.option('artifacts-local-root'),
            logger=self.logger,
            **self.shared('eval_context')
        )

    @gluetool.utils.cached_property
    def rsync_options(self) -> List[str]:

        options = gluetool.utils.normalize_multistring_option(self.option('rsync-options'))

        rendered_options = [
            render_template(option, logger=self.logger, **self.shared('eval_context'))
            for option in options
        ]

        rendered_options.append('--timeout={}'.format(self.option('rsync-timeout')))

        return rendered_options

    @gluetool.utils.cached_property
    def batched_archiving(self) -> bool:
        """
        Whether the copy based stages transfer their files with a single batched rsync invocation.
        """

        return normalize_bool_option(self.option('enable-batched-archiving'))

    @gluetool.utils.cached_property
    def batch_excludes(self) -> List[str]:
        return gluetool.utils.normalize_multistring_option(self.option('batch-exclude'))

    @gluetool.utils.cached_property
    def _rsync_option_groups(self) -> Tuple[List[str], List[str]]:
        """
        Split ``rsync-options`` into the options adding filter rules and all the others, both in their
        original order.

        Bundled short options, like ``-aC``, are not recognized and stay with the others.
        """

        filter_options: List[str] = []
        other_options: List[str] = []
        options = iter(self.rsync_options)

        for option in options:
            if option in RSYNC_FILTER_FLAG_OPTIONS:
                filter_options.append(option)

            elif option in RSYNC_FILTER_VALUE_OPTIONS:
                filter_options += [option, next(options, '')]

            elif any(option.startswith('{}='.format(name)) for name in RSYNC_FILTER_VALUE_OPTIONS):
                filter_options.append(option)

            elif option.startswith('-f') and not option.startswith('--'):
                filter_options.append(option)

            else:
                other_options.append(option)

        return filter_options, other_options

    @property
    def rsync_filter_options(self) -> List[str]:
        """
        The ``rsync-options`` which add filter rules. :py:meth:`rsync_filter_names` applies them to
        batched files.
        """

        return self._rsync_option_groups[0]

    @property
    def rsync_transfer_options(self) -> List[str]:
        """
        The ``rsync-options`` of a batched transfer, without any filter rules.

        A batched transfer matches filter rules against the whole relative path, while a per file one
        matches them against the file name. :py:meth:`rsync_filter_names` has applied the rules to the
        file names already, so the transfer leaves them out entirely. Keeping them and neutralizing them
        with a leading ``--include=*`` would not do: a rule like ``--filter=!`` clears the list,
        including that include.
        """

        return self._rsync_option_groups[1]

    @property
    def rsync_file_list_options(self) -> List[str]:
        """Keep a configured file list and its delimiter when selecting directory entries."""
        file_list_options: List[str] = []
        options = iter(self.rsync_options)
        for option in options:
            if option == '--files-from':
                file_list_options += [option, next(options, '')]
            elif option.startswith('--files-from=') or option in ('--from0', '-0'):
                file_list_options.append(option)

        return file_list_options if any(option.startswith('--files-from') for option in file_list_options) else []

    @gluetool.utils.cached_property
    def aws_options(self) -> List[str]:

        options = gluetool.utils.normalize_multistring_option(self.option('aws-options'))

        rendered_options = [
            render_template(option, logger=self.logger, **self.shared('eval_context'))
            for option in options
        ]

        return rendered_options

    def create_archive_directory_ssh(self, directory: Optional[str] = None) -> None:
        """
        Creates directory on the host with ssh where artifacts will be stored.
        If directory is not set, it will create the root directory.
        """
        assert self._request_id is not None

        path = os.path.join(self.artifacts_root, self._request_id)
        if directory:
            path = os.path.join(path, directory)

        if ('ssh', path) in self._created_directories:
            return

        cmd: List[str] = [
            'ssh',
            self.artifacts_host,
            'mkdir',
            '-p',
            path
        ]

        def _run_ssh() -> Result[bool, bool]:
            try:
                Command(cmd, logger=self.logger).run()
            except gluetool.GlueCommandError as exc:
                self.warn('ssh command "{}" failed, retrying: {}'.format(" ".join(cmd), exc))
                return Result.Error(False)
            return Result.Ok(True)

        gluetool.utils.wait(
            "creating '{}' directory with ssh".format(path),
            _run_ssh,
            timeout=self.option('retry-timeout'),
            tick=self.option('retry-tick')
        )

        self._created_directories.append(('ssh', path))

    def create_archive_directory_rsync(self, directory: Optional[str] = None) -> None:
        """
        Creates directory on the host with rsync where artifacts will be stored.
        If directory is not set, it will create the root directory.
        """
        assert self._request_id is not None

        path = self._request_id

        if directory:
            path = os.path.join(path, directory)

        if ('daemon', path) in self._created_directories:
            return

        cmd = ['rsync']

        cmd += self.rsync_options

        cmd.append('--mkpath')

        cmd.append('/dev/null')

        cmd.append('rsync://{}/{}/'.format(
                self.artifacts_rsync_host,
                path
        ))

        def _run_rsync() -> Result[bool, bool]:
            try:
                Command(cmd, logger=self.logger).run()
            except gluetool.GlueCommandError as exc:
                self.warn('rsync command "{}" failed, retrying: {}'.format(" ".join(cmd), exc))
                return Result.Error(False)
            return Result.Ok(True)

        gluetool.utils.wait(
            "creating '{}' directory with rsync".format(path),
            _run_rsync,
            timeout=self.option('retry-timeout'),
            tick=self.option('retry-tick')
        )

        self._created_directories.append(('daemon', path))

    def create_archive_directory_local(self, directory: Optional[str] = None) -> None:
        """
        Creates directory on the local host.
        """
        assert self._request_id is not None

        path = os.path.join(self.artifacts_local_root, self._request_id)

        if directory:
            path = os.path.join(path, directory)

        if ('local', path) in self._created_directories:
            return

        cmd = [
            'mkdir',
            '-p',
            path
        ]

        Command(cmd, logger=self.logger).run()

        self._created_directories.append(('local', path))

    def prepare_source_copy(self, original_source: str) -> Tuple[str, str, Dict[str, FileStat]]:
        """
        Copy `original_source` to a temporary directory.

        Returns the copy, the original, and the stat of each original file which did not change
        while we copied it, for the `source_stats` argument of `hide_secrets`. `shutil.copy2`
        copies the data first and the metadata after, so the stat of a copy says nothing about
        which bytes it holds.

        Both stats come from the descriptor we copy the data from. Statting the path before and
        after says nothing about what we read, when someone swaps its parent directories in
        between and back.
        """
        source_stats: Dict[str, FileStat] = {}

        def _stat(fd: int) -> Optional[FileStat]:
            try:
                return settled_file_stat(fd)

            # No stat, no proof.
            except OSError:
                return None

        def _open_regular_file(path: str, follow_symlinks: bool) -> Optional[int]:
            # `O_NONBLOCK` keeps a FIFO from blocking the open, `O_NOFOLLOW` makes it fail for
            # a symlink we are to copy as one.
            flags = os.O_RDONLY | os.O_NONBLOCK | (0 if follow_symlinks else os.O_NOFOLLOW)

            try:
                fd = os.open(path, flags)

            except OSError:
                return None

            if stat.S_ISREG(os.fstat(fd).st_mode):
                return fd

            os.close(fd)
            return None

        def _copy_file(src: str, dst: str, follow_symlinks: bool = True) -> str:
            fd = _open_regular_file(src, follow_symlinks)

            # A symlink, a special file, or one we cannot open. `shutil.copy2` copies it, or
            # fails, as it always did, and we have no proof of what it read.
            if fd is None:
                shutil.copy2(src, dst, follow_symlinks=follow_symlinks)
                return dst

            try:
                before = _stat(fd)

                with open(fd, 'rb', closefd=False) as src_file, open(dst, 'wb') as dst_file:
                    shutil.copyfileobj(src_file, dst_file)

                shutil.copystat(src, dst, follow_symlinks=follow_symlinks)

                if before is not None and before == _stat(fd):
                    source_stats[src] = before

            finally:
                os.close(fd)

            return dst

        # Preserve the original path for destination selection. A trailing slash on a directory
        # tells rsync to copy its contents, so carry it onto the staged source as well.
        temp_dir = tempfile.mkdtemp()
        try:
            source = os.path.join(temp_dir, os.path.basename(original_source.rstrip('/')))
            if os.path.isdir(original_source):
                shutil.copytree(
                    original_source, source,
                    # preserve symlinks
                    symlinks=True,
                    # ignore dangling symlinks, if they would exist
                    ignore_dangling_symlinks=True,
                    # this should not be needed, but rather setting it to mitigate certain corner cases
                    dirs_exist_ok=True,
                    copy_function=_copy_file
                )
                if original_source.endswith('/'):
                    source += '/'
            else:
                _copy_file(original_source, source, follow_symlinks=False)
        except BaseException:
            shutil.rmtree(temp_dir, ignore_errors=True)
            raise

        return source, original_source, source_stats

    def delete_source_copy(self, source: str) -> None:
        self.debug('removing source copy {}'.format(source))
        # Strip the rsync-only slash before finding the temporary directory to remove.
        shutil.rmtree(os.path.dirname(source.rstrip('/')))

    def compress_source(self, source: str) -> str:
        """Gzip a redacted temporary source, keeping the plain copy available for fallback."""

        compressed_source = source + '.gz'
        with open(source, 'rb') as input_file, open(compressed_source, 'wb') as output_file:
            # Do not embed temporary names or timestamps in the gzip header.
            with gzip.GzipFile(filename='', mode='wb', fileobj=output_file, mtime=0) as compressed_file:
                shutil.copyfileobj(input_file, compressed_file)

        shutil.copystat(source, compressed_source)
        return compressed_source

    def compress_directory(
        self,
        staged_dir: str,
        original_dir: str,
        included_relpaths: Optional[Set[str]] = None
    ) -> Set[str]:
        """
        Gzip matching regular non-symlink files inside a redacted temporary directory tree.

        :returns: compressed file paths relative to ``staged_dir.rstrip('/')``.
        """
        root = staged_dir.rstrip('/')
        orig_root = original_dir.rstrip('/')
        compressed_relpaths: Set[str] = set()

        for dirpath, _, filenames in os.walk(root, followlinks=False):
            for name in sorted(filenames):
                if not self.has_compressible_suffix(name):
                    continue

                file_path = os.path.join(dirpath, name)
                try:
                    st = os.lstat(file_path)
                except OSError:
                    continue

                if not stat.S_ISREG(st.st_mode):
                    continue

                relpath = os.path.relpath(file_path, root)
                if included_relpaths is not None and relpath not in included_relpaths:
                    continue

                orig_file = os.path.join(orig_root, relpath)
                gz_path = file_path + '.gz'
                if os.path.lexists(gz_path) or os.path.lexists(orig_file + '.gz'):
                    self.warn(f'Cannot compress {orig_file}: {orig_file}.gz already exists, uploading uncompressed')
                    continue

                try:
                    self.compress_source(file_path)
                    os.unlink(file_path)
                except Exception as error:
                    try:
                        if os.path.lexists(gz_path):
                            os.unlink(gz_path)
                    except OSError:
                        pass
                    self.warn(f'Failed to compress {orig_file}, uploading uncompressed: {error}', sentry=True)
                else:
                    compressed_relpaths.add(relpath)

        return compressed_relpaths

    def rsync_filter_directory(self, source: str) -> List[str]:
        """Select directory entries using their original names, before compression renames them."""
        selection_options = self.rsync_filter_options + self.rsync_file_list_options
        with tempfile.TemporaryDirectory() as filter_root:
            output = Command(['rsync', '--recursive', '--links'] + selection_options + [
                '--dry-run', '--out-format=RSYNC_ENTRY:%n', '--8-bit-output',
                source, os.path.join(filter_root, 'destination'),
            ], logger=self.logger).run()

        prefix = 'RSYNC_ENTRY:'
        return [
            line[len(prefix):] for line in (output.stdout or '').splitlines()
            if line.startswith(prefix) and line[len(prefix):] != './'
        ]

    def _archiving_cancelled(self, stage: str) -> bool:
        """
        Whether parallel archiving has been cancelled and the ``progress`` stage should stop.
        """

        return bool(stage == 'progress' and self._archive_timer and self._archive_timer.finished.is_set())

    def batch_relpath(self, source: str) -> str:
        """
        Transfer relative path of ``source``.

        This is deliberately identical to the destination :py:meth:`run_rsync` derives for a source
        copy, where ``destination`` is overwritten with the original source. Together with the
        ``--relative`` of a batched transfer it makes the file land at exactly the same remote path as
        a per file one.
        """

        return os.path.normpath(source).lstrip('/')

    def is_batchable(self, stage: str, entry: Dict[str, Any], source: str) -> bool:
        """
        Whether a single glob match can travel inside a batched rsync invocation.

        The predicate is deliberately conservative. Anything which needs a whole invocation rsync
        option of its own, or a per file step after the transfer, stays on the per file code path.
        """

        if not self.batched_archiving:
            return False

        # Batching saves rsync invocations, without an rsync archive mode there are none to save.
        if not self.rsync_archive_modes:
            return False

        # Only the copy based stages ignore the configured destination and derive it from the source,
        # which is what makes a batched transfer destination identical to a per file one. The
        # `destroy` stage also carries the upload ordering contract and recursive directory syncs.
        if stage not in ARCHIVE_STAGES_USING_COPY:
            return False

        # Verification polls the artifacts location for one particular file after its transfer.
        if normalize_bool_option(entry.get('verify') or False):
            return False

        # Compression needs a redacted per-file snapshot and its own upload filename.
        if self.should_compress_file(entry, source):
            return False

        # `--chmod` applies to the whole invocation, including the directories implied by
        # `--relative`, so batching an entry with permissions would also chmod its parents.
        if entry.get('permissions'):
            return False

        # `--recursive` applies to the whole invocation as well.
        if os.path.isdir(source):
            return False

        # A parent relative source, like `../outside.log`, would be staged outside of the batch tree.
        relpath = self.batch_relpath(source)
        if relpath == os.pardir or relpath.startswith(os.pardir + os.sep):
            return False

        if any(fnmatch.fnmatch(relpath, pattern) for pattern in self.batch_excludes):
            self.debug('archiving {} on its own because it matches a batch-exclude pattern'.format(relpath))
            return False

        return True

    def rsync_filter_names(self, filter_root: str, names: List[str]) -> List[str]:
        """
        Evaluate the ``rsync-options`` filter rules against file names, the way a per file transfer
        does.

        A per file transfer of a source copy shows rsync only the file name, so a rule like
        ``work-*/**/discover/**`` never matches there. A ``--files-from`` transfer matches the rules
        against the whole relative path instead. To keep the per file result, a local dry run asks
        rsync itself which of the names it would transfer, with the very same rules.

        ``filter_root`` must not exist yet, it is created and filled with empty files named
        ``names``.

        :returns: names rsync would transfer.
        """

        source_root = os.path.join(filter_root, 'source')
        os.makedirs(source_root)

        for name in names:
            open(os.path.join(source_root, name), 'wb').close()

        list_file = self.write_batch_list(filter_root, names)

        cmd = ['rsync'] + self.rsync_filter_options + [
            '--dry-run',
            '--files-from={}'.format(list_file),
            '--from0',
            # Every name sits in the transfer root, as it does in a per file transfer.
            '--no-relative',
            '--out-format=%n',
            # Without this rsync escapes every non-ASCII byte as `\#ooo` under a non-UTF-8 locale, and
            # such a name would never match. Control characters stay escaped, see `rsync_filter_relpaths`.
            '--8-bit-output',
            source_root + os.sep,
            os.path.join(filter_root, 'destination') + os.sep,
        ]

        output = Command(cmd, logger=self.logger).run()

        transferred = set((output.stdout or '').splitlines())

        return [name for name in names if name in transferred]

    def rsync_filter_relpaths(self, batch_root: str, relpaths: List[str]) -> Tuple[List[str], List[str]]:
        """
        Apply the ``rsync-options`` filter rules to the file names of ``relpaths``, see
        :py:meth:`rsync_filter_names`.

        :returns: tuple of the relative paths a batched transfer carries, and those whose name the dry
            run cannot evaluate. The latter are transferred one by one, where rsync applies the rules
            itself. Relative paths the rules exclude are in neither.
        """

        if not self.rsync_filter_options:
            return relpaths, []

        evaluable: List[str] = []
        single: List[str] = []

        for relpath in relpaths:
            name = os.path.basename(relpath)

            # rsync escapes control characters in its `%n` output, such a name would never match.
            if name.isprintable() and '\\' not in name:
                evaluable.append(relpath)

            else:
                single.append(relpath)

        if not evaluable:
            return [], single

        kept_names = set(self.rsync_filter_names(
            os.path.join(batch_root, BATCH_FILTER_DIR_NAME),
            sorted(set(os.path.basename(relpath) for relpath in evaluable))
        ))

        kept: List[str] = []

        for relpath in evaluable:
            if os.path.basename(relpath) in kept_names:
                kept.append(relpath)

            else:
                self.debug('skipping {} because rsync-options filter rules exclude it'.format(relpath))

        return kept, single

    def prepare_batch_tree(
        self,
        batch_root: str,
        chunk: List[Tuple[str, Dict[str, Any]]]
    ) -> Tuple[str, Dict[str, Tuple[str, Dict[str, Any]]], List[Tuple[str, Dict[str, Any]]]]:
        """
        Stage copies of the ``chunk`` sources into a single temporary tree, preserving their relative
        paths.

        Replaces N :py:meth:`prepare_source_copy` calls, and therefore N temporary directories, with
        a single one. Sources which cannot be copied are dropped, a file disappearing between the
        glob and the copy is expected for logs which are still being written to.

        ``batch_root`` is created by the caller, so that a failure in here cannot leak it.

        :param chunk: pairs of a source and its map entry.
        :returns: tuple of the transfer root, the staged sources and their map entries keyed by their
            transfer relative path, and the sources the caller has to archive one by one instead.
        """

        tree_root = os.path.join(batch_root, BATCH_TREE_DIR_NAME)
        real_tree_root = os.path.realpath(tree_root)

        candidates: Dict[str, Tuple[str, Dict[str, Any]]] = {}
        fallback: List[Tuple[str, Dict[str, Any]]] = []

        for source, entry in chunk:
            relpath = self.batch_relpath(source)

            if not relpath:
                continue

            # Sources sharing a transfer relative path land at the same remote path, like
            # `/tmp/example.log` and `tmp/example.log`. One by one, the source globbed last overwrites
            # the others, so it is the one to stage.
            candidates[relpath] = (source, entry)

        staged: Dict[str, Tuple[str, Dict[str, Any]]] = {}

        for relpath, (source, entry) in candidates.items():
            target = os.path.join(tree_root, relpath)

            # `is_batchable` keeps parent relative sources out, but a symlink staged earlier could still
            # redirect a later copy. `realpath` resolves whatever part of the target exists already.
            real_target = os.path.realpath(target)

            if os.path.commonpath([real_tree_root, real_target]) != real_tree_root:
                self.warn('{} would be staged outside of the batch tree, archiving it on its own'.format(source))
                fallback.append((source, entry))
                continue

            try:
                # `exist_ok` alone is not enough, it suppresses the error only when `os.path.isdir`
                # agrees the path is a directory, which also makes it racy against a concurrent
                # `makedirs` of a shared parent.
                try:
                    os.makedirs(os.path.dirname(target), exist_ok=True)
                except FileExistsError:
                    pass

                shutil.copy2(source, target, follow_symlinks=False)

            except OSError as error:
                self.debug('skipping {}, it could not be staged for a batched transfer: {}'.format(source, error))
                continue

            staged[relpath] = (source, entry)

        return tree_root, staged, fallback

    def write_batch_list(self, batch_root: str, relpaths: List[str]) -> str:
        """
        Write the ``--files-from`` list into ``batch_root``, next to and never inside the transfer
        root, so that neither the transfer itself nor ``hide_secrets`` can touch it.

        The entries are NUL separated, to be read back with ``--from0``, which keeps the list correct
        even for a path containing a newline. Written as bytes on purpose: text mode would translate
        such a newline and corrupt the entry, and ``os.fsencode`` round trips whatever encoding the
        paths came from.
        """

        list_file = os.path.join(batch_root, BATCH_LIST_FILE_NAME)

        with open(list_file, 'wb') as f:
            for relpath in relpaths:
                f.write(os.fsencode(relpath) + b'\0')

        return list_file

    def batch_destination(self, archive_mode: str) -> str:
        """
        Destination root of a batched transfer, the request directory. The per file paths under it
        come from the ``--files-from`` list.
        """

        assert self._request_id is not None

        if archive_mode == 'daemon':
            return 'rsync://{}/{}/'.format(self.artifacts_rsync_host, self._request_id)

        if archive_mode == 'ssh':
            return '{}:{}/'.format(self.artifacts_host, os.path.join(self.artifacts_root, self._request_id))

        return os.path.join(self.artifacts_local_root, self._request_id) + os.sep

    def run_rsync_batch(self, archive_mode: str, list_file: str, tree_root: str, relpaths: List[str]) -> bool:
        """
        Transfer all ``relpaths`` under ``tree_root`` with a single rsync invocation.

        :returns: ``True`` if the transfer finished, ``False`` if it exhausted its retries and the
            caller has to transfer the files one by one instead.
        """

        destination = self.batch_destination(archive_mode)

        cmd = ['rsync'] + self.rsync_transfer_options + [
            '--files-from={}'.format(list_file),
            '--from0',
            # `--files-from` implies `--relative`, but an explicit `--no-relative` in `rsync-options`
            # would override that, flatten the paths and let files sharing a name overwrite each other.
            '--relative',
            # The staged files cannot vanish under rsync, but a future non-copy batch could.
            '--ignore-missing-args',
            # Let rsync create the missing parent directories with default attributes instead of
            # copying them from the freshly created staging tree. Without this `--times` would
            # rewrite the mtime of every remote directory on every progress tick, and we would
            # still need the `ssh mkdir -p` round trips.
            '--no-implied-dirs',
            tree_root + os.sep,
            destination,
        ]

        def _run_rsync() -> Result[bool, bool]:
            try:
                Command(cmd, logger=self.logger).run()

            except gluetool.GlueCommandError as exc:
                if exc.output.exit_code in RSYNC_PARTIAL_EXIT_CODES:
                    self.warn(
                        'batched rsync of {} files finished with exit code {}, some files were not '
                        'transferred: {}'.format(len(relpaths), exc.output.exit_code, exc),
                        # Vanishing sources are expected for logs which are still being written to,
                        # a partial transfer due to an error is not.
                        sentry=exc.output.exit_code != RSYNC_VANISHED_EXIT_CODE
                    )
                    return Result.Ok(True)

                self.warn('rsync command "{}" failed, retrying: {}'.format(" ".join(cmd), exc))
                return Result.Error(False)

            return Result.Ok(True)

        try:
            gluetool.utils.wait(
                "batched rsync of {} files to '{}'".format(len(relpaths), destination),
                _run_rsync,
                timeout=self.option('retry-timeout'),
                tick=self.option('retry-tick')
            )

        except GlueError as error:
            self.warn(
                'Batched rsync using {} failed, falling back to per-file archiving: {}'.format(archive_mode, error),
                sentry=True
            )
            return False

        return True

    def archive_staged_source(
        self,
        tree_root: str,
        relpath: str,
        source: str,
        entry: Dict[str, Any],
        archive_mode: str
    ) -> None:
        """
        Archive a single staged and already redacted file of a batch, with the very arguments the per
        file path would use for its own copy of ``source``.
        """

        staged_source = os.path.join(tree_root, relpath)
        destination = entry.get('destination', '')

        try:
            if archive_mode == 's3':
                self.run_aws(staged_source, destination, original_source=source)

            else:
                self.run_rsync(staged_source, destination, archive_mode, original_source=source)

        except Exception as error:
            # A failed destination must not prevent archiving to the remaining ones.
            self.error(f'Failed to sync {source} using {archive_mode}: {error}', sentry=True)

    def run_batch(
        self,
        stage: str,
        chunk: List[Tuple[str, Dict[str, Any]]]
    ) -> List[Tuple[str, Dict[str, Any]]]:
        """
        Stage and redact the ``chunk`` sources once, then archive them with every selected mode: one
        rsync invocation per rsync mode, and one upload per file for ``s3``.

        :param chunk: pairs of a source and its map entry.
        :returns: sources the caller has to archive one by one on the per file path instead. All of
            them when preparing the batch fails, otherwise those :py:meth:`prepare_batch_tree` could
            not stage safely.
        """

        batch_root = tempfile.mkdtemp()

        try:
            # An exception in here leaves before any transfer: no mode ever sees a batch whose staging,
            # filtering or redaction failed, and the per file path makes a fresh copy of each source
            # and runs its own `hide_secrets`.
            try:
                tree_root, staged, fallback = self.prepare_batch_tree(batch_root, chunk)

                if not staged:
                    self.debug('no files staged for a batched transfer')
                    return fallback

                relpaths = sorted(staged)

                log_dict(self.debug, 'batched files', relpaths)

                rsync_relpaths, single_relpaths = self.rsync_filter_relpaths(batch_root, relpaths)

                list_file = self.write_batch_list(batch_root, rsync_relpaths)

                # A single pass over the staged tree, instead of one `find | xargs sed` and one `sync`
                # per file.
                self.shared('hide_secrets', search_path=tree_root)

            except Exception as error:
                self.warn(
                    'Preparing batched archiving failed, falling back to per-file archiving: {}'.format(error),
                    sentry=True
                )
                return chunk

            for archive_mode in self.archive_modes:
                if self._archiving_cancelled(stage):
                    self.debug('Archiving cancelled, stopping batched archiving')
                    return []

                # S3 does not apply the rsync filter rules, it gets every staged file.
                if archive_mode == 's3':
                    one_by_one = relpaths

                elif not rsync_relpaths or self.run_rsync_batch(archive_mode, list_file, tree_root, rsync_relpaths):
                    one_by_one = single_relpaths

                # The staged files are redacted already, a failed batch falls back to them rather than
                # to fresh copies.
                else:
                    one_by_one = rsync_relpaths + single_relpaths

                for relpath in one_by_one:
                    if self._archiving_cancelled(stage):
                        self.debug('Archiving cancelled, stopping batched archiving')
                        return []

                    source, entry = staged[relpath]
                    self.archive_staged_source(tree_root, relpath, source, entry, archive_mode)

        finally:
            shutil.rmtree(batch_root, ignore_errors=True)

        return fallback

    def batch_chunks(self, batch: List[Tuple[str, Dict[str, Any]]]) -> List[List[Tuple[str, Dict[str, Any]]]]:
        """
        Split ``batch`` into chunks of at most ``batch-max-files`` files and ``batch-max-size`` MiB, to
        bound how much a single failed batch can cost and how much temporary space its staged copies
        take. Zero means no limit. A file larger than the size limit forms a chunk of its own, which is
        then archived on the per file path.
        """

        max_files = self.option('batch-max-files') or 0
        max_bytes = (self.option('batch-max-size') or 0) * 1024 * 1024

        chunks: List[List[Tuple[str, Dict[str, Any]]]] = []
        chunk: List[Tuple[str, Dict[str, Any]]] = []
        chunk_bytes = 0

        for item in batch:
            try:
                size = os.lstat(item[0]).st_size

            # Staging drops a file which vanished, it takes no space.
            except OSError:
                size = 0

            if chunk and (
                (max_files > 0 and len(chunk) >= max_files)
                or (max_bytes > 0 and chunk_bytes + size > max_bytes)
            ):
                chunks.append(chunk)
                chunk, chunk_bytes = [], 0

            chunk.append(item)
            chunk_bytes += size

        if chunk:
            chunks.append(chunk)

        return chunks

    def run_rsync(
        self,
        source: str,
        destination: str,
        archive_mode: str,
        options: Optional[List[str]] = None,
        original_source: Optional[str] = None,
        filters_applied: bool = False
    ) -> None:
        """Upload a source, leaving out filters already evaluated against its uncompressed name."""

        options = options or []

        cmd = ['rsync'] + (self.rsync_transfer_options if filters_applied else self.rsync_options)

        if options:
            cmd += options

        cmd.append(source)

        # Reuse source directory name as destination if destination is not set
        # This is useful when we want to sync particular files
        # from the source directory without losing the directory structure
        implicit_destination = not destination
        if not destination:
            destination = os.path.dirname(original_source or source)
            destination = destination.lstrip('/')

        if os.path.isdir(destination) and destination not in ['/', '.']:
            if archive_mode == 'daemon':
                self.create_archive_directory_rsync(destination)
            elif archive_mode == 'ssh':
                self.create_archive_directory_ssh(destination)
            else:
                self.create_archive_directory_local(destination)

        # Keep the original parent as the destination for copied directories.
        # Rsync adds the directory name for sources without a trailing slash;
        # with a trailing slash, the parent path already ends in that name.
        if original_source is not None and implicit_destination and not os.path.isdir(source):
            destination = original_source
            destination = destination.lstrip('/')

        assert self._request_id is not None

        if archive_mode == 'daemon':
            full_destination = 'rsync://{}/{}'.format(
                self.artifacts_rsync_host,
                os.path.join(self._request_id, destination)
            )

        elif archive_mode == 'ssh':
            full_destination = '{}:{}'.format(
                self.artifacts_host,
                os.path.join(self.artifacts_root, self._request_id, destination)
            )

        else:
            full_destination = os.path.join(self.artifacts_local_root, self._request_id, destination)

        cmd.append(full_destination)

        # Check if source file or directory still exists
        if not os.path.exists(source):
            self.warn('source {} does not exist, skipping rsync'.format(source))
            return

        self.debug('syncing {} to {}'.format(source, full_destination))

        def _run_rsync() -> Result[bool, bool]:
            try:
                Command(cmd, logger=self.logger).run()
            except gluetool.GlueCommandError as exc:
                # The source disappeared while rsync was reading it, which is expected for logs still
                # being written to. Retrying cannot bring it back, and each retry costs another
                # connection to the artifacts host.
                if exc.output.exit_code == RSYNC_VANISHED_EXIT_CODE:
                    self.warn('source {} vanished during rsync, skipping'.format(source))
                    return Result.Ok(True)

                self.warn('rsync command "{}" failed, retrying: {}'.format(" ".join(cmd), exc))
                return Result.Error(False)
            return Result.Ok(True)

        gluetool.utils.wait(
            "rsync '{}' to '{}'".format(source, destination),
            _run_rsync,
            timeout=self.option('retry-timeout'),
            tick=self.option('retry-tick')
        )

    def run_aws(
        self,
        source: str,
        destination: str,
        options: Optional[List[str]] = None,
        original_source: Optional[str] = None
    ) -> None:
        options = options or []

        env = os.environ.copy()
        env.update({
            'AWS_REGION': self.option('aws-region'),
            'AWS_ACCESS_KEY_ID': self.option('aws-access-key-id'),
            'AWS_SECRET_ACCESS_KEY': self.option('aws-secret-access-key'),
        })

        cmd = ['aws', 's3']

        if os.path.isdir(source):
            cmd.append('sync')
        else:
            cmd.append('cp')

        cmd += self.aws_options

        if options:
            cmd += options

        cmd.append(source)

        # Reuse source directory name as destination if destination is not set
        # This is useful when we want to sync particular files
        # from the source directory without losing the directory structure

        # An implicit destination follows the original source path, never the temporary copy.
        # An explicit destination keeps the mapping selected by the caller.
        if not destination:
            destination = original_source or source
            destination = destination.lstrip('/').lstrip('./')

        assert self._request_id is not None

        full_destination = 's3://{}{}'.format(
            self.option('aws-s3-bucket'),
            os.path.join(self.artifacts_root, self._request_id, destination)
        )

        cmd.append(full_destination)

        # Check if source file or directory still exists
        if not os.path.exists(source):
            self.warn('source {} does not exist, skipping aws'.format(source))
            return

        self.debug('syncing {} to {}'.format(source, full_destination))

        def _run_aws() -> Result[bool, bool]:
            try:
                Command(cmd, logger=self.logger).run(env=env)
            except gluetool.GlueCommandError as exc:
                self.warn('aws command "{}" failed, retrying: {}'.format(" ".join(cmd), exc))
                return Result.Error(False)
            return Result.Ok(True)

        gluetool.utils.wait(
            "s3 sync '{}' to '{}'".format(source, destination),
            _run_aws,
            timeout=self.option('retry-timeout'),
            tick=self.option('retry-tick')
        )

    # The stage is default to progress because we want to use the function
    # in the parallel archiving timer without calling it
    def archive_stage(self, stage: str = 'progress', source_copy: bool = False) -> None:
        """Sync one stage, optionally redacting temporary source copies."""

        if not self._request_id:
            self.warn('No testing farm request found, skipping archiving', sentry=True)
            return

        # Before archiving in progress, let's regenerate results.xml
        if stage == 'progress':
            # Refresh results from results.yaml for running schedule entries
            # This allows partial test results to be shown during progress
            schedule = self.shared('test_schedule')
            if schedule and self.get_shared('refresh_test_schedule_entry_results'):
                for entry in schedule:
                    self.shared('refresh_test_schedule_entry_results', entry)

            self.shared('generate_results', 'test execution running', generate_xunit=False, report_results=False)

        map_stage = self.source_destination_map().get(stage, [])

        # Glob matches deferred to batched transfers, flushed once the whole map has been walked. Pairs
        # of a source and its map entry.
        batch: List[Tuple[str, Dict[str, Any]]] = []

        for entry in map_stage:
            if entry.get('source') is None:
                raise GlueError('Source path must be specified in source-destination-map')

            sources = entry['source']
            excludes = entry.get('exclude')
            verify = normalize_bool_option(entry.get('verify'))

            if verify:
                self.require_shared('artifacts_location')

            # If the entry['source'] is a wildcard, we need to use glob to find all the files
            for source in glob(sources, recursive=True):

                if self._archiving_cancelled(stage):
                    self.debug('Archiving cancelled, stopping progress sync')
                    return

                try:
                    if excludes is not None and any(re.search(exclude_entry, source) for exclude_entry in excludes):
                        self.debug('Skipping {} because it matches exclude pattern {}'.format(source, excludes))
                        continue

                    if self.is_batchable(stage, entry, source):
                        batch.append((source, entry))
                        continue

                except Exception as error:
                    # Log error and continue with another item
                    self.error(f'Failed to sync {sources}: {error}', sentry=True)
                    continue

                self.archive_source(stage, entry, source, source_copy=source_copy)

        for chunk in self.batch_chunks(batch):
            if self._archiving_cancelled(stage):
                self.debug('Archiving cancelled, dropping the remaining batched files')
                return

            # A batch of one is never a win, it only adds a list file to an otherwise identical transfer.
            fallback = self.run_batch(stage, chunk) if len(chunk) > 1 else chunk

            # Whatever the batch could not archive goes through the very same code path a non-batched
            # pipeline uses.
            for source, entry in fallback:
                if self._archiving_cancelled(stage):
                    self.debug('Archiving cancelled, stopping progress sync')
                    return

                self.archive_source(stage, entry, source, source_copy=source_copy)

    def archive_source(
        self, stage: str, entry: Dict[str, Any], source: str, source_copy: bool = False
    ) -> None:
        """
        Archive a single glob match of a map ``entry`` with every selected archive mode.
        """

        destination = entry.get('destination', '')
        permissions = entry.get('permissions')
        verify = normalize_bool_option(entry.get('verify') or False)
        compress_dir = False
        if self.should_compress_directory(entry, source):
            compress_dir = self._directory_has_compressible_files(source)
            compression = False
        else:
            compression = self.should_compress_file(entry, source)
        verify_source = source
        archive_modes = self.archive_modes
        verify_archive = any(mode != 'local' for mode in archive_modes)
        filters_applied = False
        compressed = False

        source_copy_path: Optional[str] = None
        dir_list_root: Optional[str] = None
        dir_list_file: Optional[str] = None
        try:
            if compression and (os.path.islink(source) or not os.path.isfile(source)):
                self.debug(f'Cannot compress {source}: only regular files are supported, uploading unchanged')
                compression = False

            archive_source = source
            original_source: Optional[str] = None
            source_stats: Dict[str, FileStat] = {}
            # hide-secrets uses 'sed -i', which changes the inode and breaks writing to live logs.
            # Compression always needs a snapshot, including directory contents at destroy.
            if source_copy or stage in ARCHIVE_STAGES_USING_COPY or compression or compress_dir:
                source_copy_path, original_source, source_stats = self.prepare_source_copy(source)
                archive_source = source_copy_path

            # A copy is thrown away right after, so let hide-secrets file what it learns about it
            # under the original instead: the next tick copies the same original again, and can then
            # skip whatever has not changed.
            if original_source is not None:
                self.shared(
                    'hide_secrets',
                    search_path=archive_source,
                    cache_path=original_source,
                    source_stats=source_stats
                )
            else:
                self.shared('hide_secrets', search_path=archive_source)

            contents_copy = False
            if compress_dir:
                # --files-from paths are relative to the source directory, even without a trailing slash.
                file_list_options = self.rsync_file_list_options
                contents_copy = (
                    archive_source.endswith('/') or os.path.basename(archive_source) == '.' or bool(file_list_options)
                )
                base_prefix = '' if contents_copy else os.path.basename(archive_source) + '/'
                rsync_selected_entries: Optional[List[str]] = None
                if self.rsync_archive_modes and (self.rsync_filter_options or file_list_options):
                    try:
                        rsync_selected_entries = self.rsync_filter_directory(archive_source)
                    except Exception as error:
                        self.error(f'Failed to filter {source} for rsync: {error}', sentry=True)
                        archive_modes = [mode for mode in archive_modes if mode == 's3']
                        verify_archive = False
                    else:
                        if not rsync_selected_entries:
                            self.debug('skipping {} because rsync-options filter rules exclude it'.format(source))
                            archive_modes = [mode for mode in archive_modes if mode == 's3']
                            verify_archive = False

                if not archive_modes:
                    return

                dir_included_relpaths: Optional[Set[str]] = None
                if rsync_selected_entries is not None and 's3' not in archive_modes:
                    dir_included_relpaths = {
                        item[len(base_prefix):] for item in rsync_selected_entries if not item.endswith('/')
                    }

                dir_compressed_relpaths = self.compress_directory(
                    archive_source,
                    source,
                    included_relpaths=dir_included_relpaths
                )
                compressed = bool(dir_compressed_relpaths)

                if rsync_selected_entries is not None and any(mode != 's3' for mode in archive_modes):
                    mapped_entries = [
                        item.rstrip('/') + ('.gz' if item[len(base_prefix):] in dir_compressed_relpaths else '')
                        for item in rsync_selected_entries if item.rstrip('/')
                    ]
                    dir_list_root = tempfile.mkdtemp()
                    dir_list_file = self.write_batch_list(dir_list_root, mapped_entries)
            elif compression:
                destination_is_directory = bool(destination) and (
                    destination.endswith('/') or os.path.isdir(destination)
                )
                if destination_is_directory:
                    # AWS also needs the slash to distinguish a directory prefix from a filename.
                    destination = os.path.join(destination, '')
                    verify_source = os.path.join(destination, os.path.basename(source))
                else:
                    verify_source = destination or source

                # Never follow a link substituted while snapshotting: its target may not be redacted.
                if os.path.islink(archive_source) or not os.path.isfile(archive_source):
                    self.debug(f'Cannot compress {source}: only regular files are supported, uploading unchanged')
                elif os.path.lexists(source + '.gz'):
                    self.warn(f'Cannot compress {source}: {source}.gz already exists, uploading uncompressed')
                else:
                    if self.rsync_archive_modes and self.rsync_filter_options:
                        # S3 does not use rsync filters and still needs its own upload.
                        try:
                            with tempfile.TemporaryDirectory() as filter_root:
                                output = Command(['rsync'] + self.rsync_filter_options + [
                                    '--dry-run', '--out-format=%n',
                                    archive_source, os.path.join(filter_root, 'destination'),
                                ], logger=self.logger).run()
                        except Exception as error:
                            self.error(f'Failed to filter {source} for rsync: {error}', sentry=True)
                            rsync_included = False
                        else:
                            rsync_included = bool(output.stdout)
                            if not rsync_included:
                                self.debug('skipping {} because rsync-options filter rules exclude it'.format(source))

                        filters_applied = True
                        if not rsync_included:
                            archive_modes = [mode for mode in archive_modes if mode == 's3']
                            verify_archive = False

                    if not archive_modes:
                        return

                    try:
                        compressed_source = self.compress_source(archive_source)
                    except Exception as error:
                        self.warn(f'Failed to compress {source}, uploading uncompressed: {error}', sentry=True)
                    else:
                        compressed = True
                        archive_source = compressed_source
                        # Both backends use this logical name for implicit destinations, not the temp path.
                        original_source = source + '.gz'
                        if destination and not destination_is_directory:
                            destination += '.gz'
                        verify_source += '.gz'

            rsync_source = archive_source
            if dir_list_file is not None:
                rsync_source = archive_source if contents_copy else os.path.dirname(archive_source) + os.sep
                filters_applied = True

            for archive_mode in archive_modes:
                try:
                    options: List[str] = []

                    if archive_mode != 's3':
                        # An append can leave gzip size and integer-second mtime unchanged.
                        if compressed:
                            options.append('--checksum')

                        if dir_list_file is not None:
                            options += [
                                '--files-from={}'.format(dir_list_file),
                                '--from0',
                                '--relative',
                                '--no-recursive',
                                '--dirs',
                            ]
                        elif os.path.isdir(source):
                            options.append('--recursive')

                        if permissions:
                            options.append('--chmod={}'.format(permissions))

                    if archive_mode == 's3':
                        self.run_aws(
                            archive_source, destination,
                            options=options or None,
                            original_source=original_source
                        )
                    else:
                        self.run_rsync(
                            rsync_source, destination, archive_mode,
                            options=options or None,
                            original_source=original_source,
                            filters_applied=filters_applied
                        )

                except Exception as error:
                    # A failed destination must not prevent archiving to the remaining ones.
                    verify_archive = False
                    self.error(f'Failed to sync {source} using {archive_mode}: {error}', sentry=True)

            if not verify or not verify_archive:
                return

            # Verify only the coldstore location, not all archive destinations.
            # Skip verification after any upload failure: the failed mode may serve this URL.
            target = self.shared('artifacts_location', verify_source.lstrip('/'))

            def _verify_archivation() -> Result[bool, bool]:
                with gluetool.utils.requests() as request:
                    # For HEAD method we need to enable redirects explicitely
                    # https://requests.readthedocs.io/en/latest/user/quickstart/#redirection-and-history
                    # gluetool's head() wrapper reads and logs response.text.
                    response = request.request('HEAD', target, stream=True, allow_redirects=True)
                    try:
                        available = response.status_code == 200
                    finally:
                        response.close()

                    if available:
                        return Result.Ok(True)

                    return Result.Error(True)

            self.info("Verifying archivation of '{}'".format(target))

            gluetool.utils.wait(
                "verify archivation of '{}'".format(target),
                _verify_archivation,
                timeout=self.option('verify-timeout'),
                tick=self.option('verify-tick')
            )

        except Exception as error:
            # Log error and continue with another item
            self.error(f'Failed to sync {entry["source"]}: {error}', sentry=True)
        finally:
            if dir_list_root is not None:
                shutil.rmtree(dir_list_root, ignore_errors=True)
            if source_copy_path is not None:
                # A failed cleanup must not stop archiving of the remaining sources.
                try:
                    self.delete_source_copy(source_copy_path)
                except OSError as error:
                    self.warn(f'Failed to remove source copy {source_copy_path}: {error}', sentry=True)

    def _safe_archive_stage(self, stage: str = 'progress') -> None:
        """
        A wrapper around archive_stage that catches all exceptions to prevent thread from getting stuck.
        """

        self.debug('Parallel archiving started')
        try:
            self.archive_stage(stage)
        except Exception as exc:
            # Log the exception but don't let it propagate and crash the thread
            self.error(f"Error during parallel archiving: {exc}", sentry=True)
        self.debug('Parallel archiving finished')

    def execute(self) -> None:
        if self.option('disable-archiving'):
            self.info('Archiving is disabled, skipping')
            return

        if not self.get_shared('testing_farm_request') or not self.shared('testing_farm_request'):
            self.warn('No testing farm request found, skipping archiving', sentry=True)
            return

        self._request_id = self.shared('testing_farm_request').id

        # Only needed for mypy, it can't be None at this point
        assert self._request_id is not None

        for archive_mode in self.archive_modes:
            if archive_mode == 'ssh':
                self.create_archive_directory_ssh()
            elif archive_mode == 'daemon':
                self.create_archive_directory_rsync()
            elif archive_mode == 'local':
                self.create_archive_directory_local()
            # S3 does not need to create directories

        self.archive_stage('execute')

        if self.option('enable-parallel-archiving'):
            self.info('Starting parallel archiving')

            parallel_archiving_tick = self.option('parallel-archiving-tick')
            self._archive_timer = RepeatTimer(
                parallel_archiving_tick,
                self._safe_archive_stage
            )

            self.debug('Starting parallel archiving, run every {} seconds'.format(parallel_archiving_tick))

            self._archive_timer.start()

    def destroy(self, failure: Optional[gluetool.Failure] = None) -> None:
        if self.option('disable-archiving'):
            self.info('Archiving is disabled, skipping')
            return

        self.stop_parallel_archiving()

        # Gracefully catch errors, so other destroy functions can get a chance.
        # Send the error to Sentry so we know this is happening.
        self.shared('trigger_event', PIPELINE_ARCHIVING_STARTED)
        try:
            self.archive_stage('destroy')
        except GlueError as error:
            self.error(str(error), sentry=True)
        except Exception as error:
            self.error('Unexpected error during destroy stage archiving: {}'.format(error), sentry=True)
        self.shared('trigger_event', PIPELINE_ARCHIVING_FINISHED)

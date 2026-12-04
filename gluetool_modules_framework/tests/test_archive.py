# Copyright Contributors to the Testing Farm project.
# SPDX-License-Identifier: Apache-2.0

import os
import glob
import gzip
import time
import pytest
import logging
import shutil
import tempfile
from pathlib import Path
from mock import ANY, MagicMock, call, patch

import gluetool
import gluetool_modules_framework.helpers.archive
import gluetool_modules_framework.libs.file_stat
from gluetool_modules_framework.helpers.archive import Archive
from gluetool_modules_framework.helpers.hide_secrets import HideSecrets

from . import create_module, check_loadable, patch_shared

ASSETS_DIR = os.path.join('gluetool_modules_framework', 'tests', 'assets', 'archive')


@pytest.fixture(name='module')
def fixture_module(monkeypatch):
    module = create_module(Archive)[1]

    module._config['artifacts-host'] = 'https://artifacts.example.com'
    module._config['artifacts-rsync-host'] = 'artifacts-rsync.example.com'
    module._config['artifacts-root'] = '/artifacts-root'
    module._config['artifacts-local-root'] = '/artifacts-root'
    module._config['source-destination-map'] = '{}/source-destination-map.yaml'.format(ASSETS_DIR)
    module._config['archive-mode'] = 'ssh'
    module._config['rsync-options'] = '--rsync-option'
    module._config['retry-tick'] = 1
    module._config['retry-timeout'] = 5
    module._config['verify-tick'] = 1
    module._config['verify-timeout'] = 1
    module._config['rsync-timeout'] = 10
    module._config['aws-access-key-id'] = 'aws-access-key-id'
    module._config['aws-secret-access-key'] = 'aws-secret'
    module._config['aws-region'] = 'aws-region'
    module._config['aws-s3-bucket'] = 'aws-s3-bucket'
    module._config['aws-options'] = '--aws-option'
    module._config['parallel-archiving-finish-tick'] = 1
    module._config['parallel-archiving-finish-timeout'] = 5

    patch_shared(monkeypatch, module, {}, callables={
        'testing_farm_request': lambda: MagicMock(id='request-id'),
        'artifacts_location': lambda path: 'https://artifacts.example.com/{}'.format(path)
    })

    os.environ['SOURCE_DESTINATION_MAP'] = '/env-archive-source::env-dest:666:destroy#/env-archive-source2::::execute'

    return module


def _mock_glob(path, recursive=False):
    if 'archive-excludes' in path:
        return ['/archive-excludes/exclude-1', '/archive-excludes/exclude-2']
    if '*' in path:
        return ['/dir-archive-source/1', '/dir-archive-source/2', '/dir-archive-source/3']
    if 'archive-source' in path:
        return [path]
    if 'batch-source' in path or 'batch-relative' in path:
        return [path]

    return glob.glob(path, recursive=recursive)


def _rsync_calls(mock_command_init):
    """
    All rsync argv lists passed to ``Command``, in call order.

    ``assert_has_calls`` cannot prove the absence of a call, and the whole point of batching is that
    N invocations became one, so the batched tests assert on exact lists instead.
    """

    return [
        c.args[0] for c in mock_command_init.call_args_list
        if c.args and c.args[0][:1] == ['rsync']
    ]


def _batched_rsync_calls(mock_command_init):
    return [
        argv for argv in _rsync_calls(mock_command_init)
        if any(arg.startswith('--files-from=') for arg in argv)
    ]


def _mkdir_calls(mock_command_init):
    return [
        c.args[0] for c in mock_command_init.call_args_list
        if c.args and c.args[0][:1] == ['ssh'] and 'mkdir' in c.args[0]
    ]


def _patch_transfer(monkeypatch, module, mkdtemp):
    """
    The monkeypatching every transfer test shares. Returns the ``Command.__init__`` mock, which is
    what the argv assertions are made against.
    """

    mock_command_init = MagicMock(return_value=None)
    mock_command_run = MagicMock(return_value='Ok')
    mock_requests = MagicMock()
    mock_requests.return_value.__enter__.return_value.head.return_value.status_code = 200

    monkeypatch.setattr(gluetool.utils.Command, '__init__', mock_command_init)
    monkeypatch.setattr(gluetool.utils.Command, 'run', mock_command_run)
    monkeypatch.setattr(gluetool.utils, 'requests', mock_requests)
    monkeypatch.setattr(shutil, 'copytree', MagicMock())
    monkeypatch.setattr(shutil, 'copy2', MagicMock())
    monkeypatch.setattr(shutil, 'rmtree', MagicMock())
    monkeypatch.setattr(tempfile, 'mkdtemp', mkdtemp)
    monkeypatch.setattr(os.path, 'exists', lambda _: True)

    def _isdir(path):
        if path in ['/dir-archive-source', 'dir-archive-source']:
            return True

        return False

    monkeypatch.setattr(os.path, 'isdir', _isdir)
    monkeypatch.setattr(gluetool_modules_framework.helpers.archive, 'glob', _mock_glob)

    return mock_command_init


@pytest.fixture(name='batched_module')
def fixture_batched_module(monkeypatch, module):
    module._config['source-destination-map'] = '{}/source-destination-map-batched.yaml'.format(ASSETS_DIR)
    module._config['enable-batched-archiving'] = 'yes'
    module._config['enable-parallel-archiving'] = False

    # The environment variable map would add entries to the very stages under test.
    monkeypatch.delenv('SOURCE_DESTINATION_MAP', raising=False)

    return module


def test_sanity(module):
    check_loadable(module.glue, 'gluetool_modules_framework/helpers/archive.py', 'Archive')

    module._config['archive-mode'] = 'invalid'

    with pytest.raises(gluetool.GlueError, match='invalid archive modes: invalid'):
        module.sanity()

    module._config['archive-mode'] = 'daemon'
    module._config['artifacts-rsync-host'] = None
    with pytest.raises(gluetool.GlueError, match='rsync daemon host must be specified when using rsync daemon mode'):
        module.sanity()

    module._config['archive-mode'] = 'ssh'
    module._config['artifacts-host'] = None
    with pytest.raises(gluetool.GlueError, match='artifacts host must be specified when using ssh mode'):
        module.sanity()

    module._config['archive-mode'] = 'local'
    module._config['artifacts-local-root'] = None
    with pytest.raises(gluetool.GlueError, match='artifacts local root must be specified when using local mode'):
        module.sanity()


@pytest.mark.parametrize('value, expected', [
    ('ssh', ['ssh']),
    ('daemon,s3', ['daemon', 's3']),
    ('daemon, s3', ['daemon', 's3']),
    (['ssh', 's3'], ['ssh', 's3']),
    (['daemon,ssh', 's3'], ['daemon', 'ssh', 's3']),
    ('ssh,ssh', ['ssh']),
    (['daemon,s3', 'daemon', 's3,ssh'], ['daemon', 's3', 'ssh']),
])
def test_archive_modes(module, value, expected):
    module._config['archive-mode'] = value

    assert module.archive_modes == expected
    module.sanity()


@pytest.mark.parametrize('args, expected', [
    (['--archive-mode', 'ssh'], ['ssh']),
    (['--archive-mode', 'daemon,s3'], ['daemon', 's3']),
    (['--archive-mode', 'ssh', '--archive-mode', 's3'], ['ssh', 's3']),
    (['--archive-mode', 'daemon,ssh', '--archive-mode', 's3'], ['daemon', 'ssh', 's3']),
    (['--archive-mode', 'ssh,ssh', '--archive-mode', 'ssh'], ['ssh']),
])
def test_archive_modes_cli(module, args, expected):
    module.parse_args(args)

    assert module.archive_modes == expected


@pytest.mark.parametrize('key', ['compression', 'verify'])
@pytest.mark.parametrize('value, expected', [
    ('', False),
    ('true', True),
    ('false', False),
    ('null', False),
    ('"true"', True),
    ('"false"', False),
    ('"{{ ENABLED }}"', True),
    ('"{{ DISABLED }}"', False),
])
def test_source_destination_map_booleans(module, monkeypatch, tmp_path, key, value, expected):
    map_file = tmp_path / 'map.yaml'
    setting = f'    {key}: {value}\n' if value else ''
    map_file.write_text('destroy:\n  - source: input.log\n' + setting)
    module._config['source-destination-map'] = str(map_file)
    monkeypatch.delenv('SOURCE_DESTINATION_MAP', raising=False)
    patch_shared(monkeypatch, module, {'eval_context': {'ENABLED': True, 'DISABLED': False}})

    entry = module.source_destination_map()['destroy'][0]

    assert entry['source'] == 'input.log'
    assert gluetool.utils.normalize_bool_option(entry.get(key) or False) is expected


@pytest.mark.parametrize('stage, source_copy', [
    ('execute', False), ('progress', False), ('destroy', False), ('destroy', True)
])
@pytest.mark.parametrize('archive_mode', ['ssh', 'daemon', 'local', 's3'])
@pytest.mark.parametrize('compression_entry, suffixes', [({'compression': True}, []), ({}, '.log')])
@pytest.mark.parametrize('destination, expected', [
    ('', 'work/input.log.gz'),
    ('renamed.log', 'renamed.log.gz'),
    ('remote/', 'remote/'),
    ('existing', 'existing/'),
])
def test_archive_compression(
        module, monkeypatch, tmp_path, stage, source_copy, archive_mode, destination, expected,
        compression_entry, suffixes):
    monkeypatch.chdir(tmp_path)
    source = Path('work/input.log')
    source.parent.mkdir()
    source.write_text('TOKEN\nlog contents')
    source.chmod(0o600)
    inode = source.stat().st_ino
    Path('existing').mkdir()
    module._request_id = 'request-id'
    module._config['archive-mode'] = archive_mode
    module._config['compress-files-with-suffixes'] = suffixes
    uploads = []

    def hide_secrets(search_path, cache_path=None, source_stats=None):
        path = Path(search_path)
        path.write_text(path.read_text().replace('TOKEN', 'HIDDEN'))

    def upload(cmd, **kwargs):
        if cmd[0] not in ['rsync', 'aws'] or cmd[-2] == '/dev/null':
            return
        path = Path(cmd[-2])
        assert path.name == 'input.log.gz'
        assert path.stat().st_mode & 0o777 == 0o600
        with gzip.open(path, 'rb') as stream:
            contents = stream.read()
        uploads.append((cmd, path, contents))

    patch_shared(monkeypatch, module, {'test_schedule': None, 'generate_results': None}, callables={
        'hide_secrets': hide_secrets,
    })
    monkeypatch.setattr(gluetool.utils.Command, '__init__', MagicMock(side_effect=upload))
    monkeypatch.setattr(gluetool.utils.Command, 'run', MagicMock())
    monkeypatch.setattr(module, 'source_destination_map', lambda: {
        stage: [{'source': str(source), 'destination': destination, **compression_entry}]
    })

    module.archive_stage(stage, source_copy=source_copy)

    assert len(uploads) == 1
    cmd, snapshot, contents = uploads[0]
    prefix = {
        'ssh': 'https://artifacts.example.com:/artifacts-root/request-id/',
        'daemon': 'rsync://artifacts-rsync.example.com/request-id/',
        'local': '/artifacts-root/request-id/',
        's3': 's3://aws-s3-bucket/artifacts-root/request-id/',
    }[archive_mode]
    assert cmd[-1] == prefix + expected
    assert ('--checksum' in cmd) is (archive_mode != 's3')
    assert contents == b'HIDDEN\nlog contents'
    assert not snapshot.parent.exists()
    assert source.read_text() == 'TOKEN\nlog contents'
    assert source.stat().st_ino == inode
    assert not Path(str(source) + '.gz').exists()


@pytest.mark.parametrize('stage', ['execute', 'progress', 'destroy'])
@pytest.mark.parametrize('failing_mode', [None, 'ssh', 's3'])
def test_archive_compression_reuses_snapshot(module, monkeypatch, tmp_path, stage, failing_mode):
    source = tmp_path / 'input.log'
    source.write_text('original')
    module._config['archive-mode'] = ['ssh', 's3', 'local', 'daemon']
    compressed = MagicMock(wraps=module.compress_source)
    uploads = []

    def upload(path, destination, archive_mode='s3', **kwargs):
        with gzip.open(path, 'rb') as stream:
            uploads.append((path, stream.read()))
        source.write_text('changed after snapshot')
        if archive_mode == failing_mode:
            raise gluetool.GlueError('upload failed')

    patch_shared(monkeypatch, module, {}, callables={'hide_secrets': MagicMock()})
    monkeypatch.setattr(module, 'compress_source', compressed)
    monkeypatch.setattr(module, 'run_rsync', upload)
    monkeypatch.setattr(module, 'run_aws', upload)

    module.archive_source(stage, {'source': str(source), 'compression': True}, str(source))

    compressed.assert_called_once()
    assert len(uploads) == 4
    assert all(uploaded == uploads[0] for uploaded in uploads)
    assert uploads[0][1] == b'original'
    assert not Path(uploads[0][0]).parent.exists()
    assert source.read_text() == 'changed after snapshot'


@pytest.mark.parametrize('failure', ['open', 'write', 'close'])
@pytest.mark.parametrize('stage', ['execute', 'progress', 'destroy'])
@pytest.mark.parametrize('compression_entry, suffixes', [({'compression': True}, []), ({}, '.log')])
def test_archive_compression_failure_uploads_redacted_copy(
    module, monkeypatch, tmp_path, stage, failure, compression_entry, suffixes
):
    source = tmp_path / 'input.log'
    source.write_text('TOKEN')
    module._config['archive-mode'] = ['ssh', 's3']
    module._config['compress-files-with-suffixes'] = suffixes
    mock_gzip = MagicMock()
    error = OSError('gzip failed')
    if failure == 'open':
        mock_gzip.side_effect = error
    elif failure == 'write':
        mock_gzip.return_value.__enter__.return_value.write.side_effect = error
    else:
        mock_gzip.return_value.__exit__.side_effect = error
    warn = MagicMock()
    uploads = []

    def hide_secrets(search_path, cache_path=None, source_stats=None):
        Path(search_path).write_text('HIDDEN')

    def upload(path, destination, *args, **kwargs):
        assert Path(path + '.gz').exists()
        uploads.append((path, destination, Path(path).read_text()))

    patch_shared(monkeypatch, module, {}, callables={'hide_secrets': hide_secrets})
    monkeypatch.setattr(gluetool_modules_framework.helpers.archive.gzip, 'GzipFile', mock_gzip)
    monkeypatch.setattr(module, 'warn', warn)
    monkeypatch.setattr(module, 'run_rsync', upload)
    monkeypatch.setattr(module, 'run_aws', upload)

    module.archive_source(stage, {
        'source': str(source), 'destination': 'renamed.log', **compression_entry,
    }, str(source))

    assert len(uploads) == 2
    assert uploads[0] == uploads[1]
    assert uploads[0][1:] == ('renamed.log', 'HIDDEN')
    assert source.read_text() == 'TOKEN'
    assert not Path(uploads[0][0]).parent.exists()
    mock_gzip.assert_called_once()
    warn.assert_called_once_with(
        f'Failed to compress {source}, uploading uncompressed: gzip failed', sentry=True
    )


@pytest.mark.parametrize('stage', ['execute', 'progress', 'destroy'])
@pytest.mark.parametrize('compression_entry, suffixes', [({'compression': True}, []), ({}, '.log')])
def test_archive_compression_redaction_failure_skips_upload(
    module, monkeypatch, tmp_path, stage, compression_entry, suffixes
):
    source = tmp_path / 'input.log'
    source.write_text('TOKEN')
    module._config['compress-files-with-suffixes'] = suffixes
    snapshot = MagicMock(wraps=module.prepare_source_copy)
    cleanup = MagicMock(wraps=module.delete_source_copy)
    compress = MagicMock()
    uploads = MagicMock()
    patch_shared(monkeypatch, module, {}, callables={
        'hide_secrets': MagicMock(side_effect=gluetool.GlueError('redaction failed')),
    })
    monkeypatch.setattr(module, 'prepare_source_copy', snapshot)
    monkeypatch.setattr(module, 'delete_source_copy', cleanup)
    monkeypatch.setattr(module, 'compress_source', compress)
    monkeypatch.setattr(module, 'run_rsync', uploads)
    monkeypatch.setattr(module, 'run_aws', uploads)

    module.archive_source(stage, {'source': str(source), **compression_entry}, str(source))

    snapshot.assert_called_once_with(str(source))
    cleanup.assert_called_once()
    compress.assert_not_called()
    uploads.assert_not_called()
    assert not Path(cleanup.call_args[0][0]).parent.exists()
    assert source.read_text() == 'TOKEN'


@pytest.mark.parametrize('kind', ['directory', 'file-link', 'directory-link', 'broken-link'])
def test_archive_compression_unsupported_sources(module, monkeypatch, tmp_path, kind):
    target = tmp_path / 'target'
    source = tmp_path / 'source'
    if kind == 'directory':
        source.mkdir()
    else:
        if kind == 'file-link':
            target.write_text('TOKEN')
        elif kind == 'directory-link':
            target.mkdir()
        source.symlink_to(target)
    compress = MagicMock()
    snapshot = MagicMock()
    upload = MagicMock()
    warn = MagicMock()
    debug = MagicMock()
    patch_shared(monkeypatch, module, {}, callables={'hide_secrets': MagicMock()})
    monkeypatch.setattr(module, 'compress_source', compress)
    monkeypatch.setattr(module, 'prepare_source_copy', snapshot)
    monkeypatch.setattr(module, 'run_rsync', upload)
    monkeypatch.setattr(module, 'warn', warn)
    monkeypatch.setattr(module, 'debug', debug)

    module.archive_source('destroy', {'source': str(source), 'compression': True}, str(source))

    compress.assert_not_called()
    snapshot.assert_not_called()
    upload.assert_called_once_with(
        str(source), '', 'ssh', options=['--recursive'] if source.is_dir() else None,
        original_source=None, filters_applied=False
    )
    debug.assert_called_once_with(f'Cannot compress {source}: only regular files are supported, uploading unchanged')
    warn.assert_not_called()
    if kind == 'file-link':
        assert target.read_text() == 'TOKEN'


def test_archive_compression_does_not_follow_snapshot_symlink(module, monkeypatch, tmp_path):
    source = tmp_path / 'input.log'
    source.write_text('original')
    target = tmp_path / 'secret.log'
    target.write_text('TOKEN')
    snapshot = tmp_path / 'snapshot' / source.name
    snapshot.parent.mkdir()
    snapshot.symlink_to(target)
    compress = MagicMock()
    warn = MagicMock()
    debug = MagicMock()
    uploads = []

    def upload(path, *args, **kwargs):
        assert Path(path).is_symlink()
        uploads.append(path)

    patch_shared(monkeypatch, module, {}, callables={'hide_secrets': MagicMock()})
    monkeypatch.setattr(module, 'prepare_source_copy', lambda path: (str(snapshot), path, {}))
    monkeypatch.setattr(module, 'compress_source', compress)
    monkeypatch.setattr(module, 'run_rsync', upload)
    monkeypatch.setattr(module, 'warn', warn)
    monkeypatch.setattr(module, 'debug', debug)

    module.archive_source('destroy', {'source': str(source), 'compression': True}, str(source))

    compress.assert_not_called()
    assert uploads == [str(snapshot)]
    assert not snapshot.parent.exists()
    assert target.read_text() == 'TOKEN'
    debug.assert_any_call(f'Cannot compress {source}: only regular files are supported, uploading unchanged')
    warn.assert_not_called()


@pytest.mark.parametrize('compression, suffixes', [
    (None, []), (False, []), ('false', []), (False, '.log'), ('false', '.log'),
])
def test_archive_compression_disabled(module, monkeypatch, tmp_path, compression, suffixes):
    source = tmp_path / 'input.log'
    source.write_text('contents')
    module._config['compress-files-with-suffixes'] = suffixes
    compress = MagicMock()
    snapshot = MagicMock()
    upload = MagicMock()
    patch_shared(monkeypatch, module, {}, callables={'hide_secrets': MagicMock()})
    monkeypatch.setattr(module, 'prepare_source_copy', snapshot)
    monkeypatch.setattr(module, 'compress_source', compress)
    monkeypatch.setattr(module, 'run_rsync', upload)

    module.archive_source('destroy', {'source': str(source), 'compression': compression}, str(source))

    compress.assert_not_called()
    snapshot.assert_not_called()
    upload.assert_called_once_with(str(source), '', 'ssh', options=None, original_source=None, filters_applied=False)


@pytest.mark.parametrize('destination, expected', [
    ('', 'input.log'), ('renamed.log', 'renamed.log'), ('remote/', 'remote/input.log')
])
@pytest.mark.parametrize('failure', [False, True, 'sibling'])
@pytest.mark.parametrize('compression_entry, suffixes', [({'compression': True}, []), ({}, '.log')])
def test_archive_compression_verifies_selected_path(
    module, monkeypatch, tmp_path, destination, expected, failure, compression_entry, suffixes
):
    monkeypatch.chdir(tmp_path)
    source = Path('input.log')
    source.write_text('contents')
    module._config['archive-mode'] = ['ssh', 's3']
    module._config['compress-files-with-suffixes'] = suffixes
    requests = MagicMock()
    head = requests.return_value.__enter__.return_value.request
    head.return_value.status_code = 200
    patch_shared(monkeypatch, module, {}, callables={'hide_secrets': MagicMock()})
    monkeypatch.setattr(gluetool.utils, 'requests', requests)
    monkeypatch.setattr(module, 'run_rsync', MagicMock())
    monkeypatch.setattr(module, 'run_aws', MagicMock())
    if failure == 'sibling':
        Path(str(source) + '.gz').touch()
    elif failure:
        monkeypatch.setattr(module, 'compress_source', MagicMock(side_effect=OSError('gzip failed')))

    module.archive_source('destroy', {
        'source': str(source), 'verify': 'true', 'destination': destination, **compression_entry,
    }, str(source))

    suffix = '' if failure else '.gz'
    head.assert_called_once_with(
        'HEAD', f'https://artifacts.example.com/{expected}{suffix}', stream=True, allow_redirects=True
    )
    head.return_value.close.assert_called_once_with()


@pytest.mark.parametrize('destination, expected', [
    ('', 'work/live.log'), ('renamed.log', 'renamed.log'), ('logs/', 'logs/live.log'),
])
@pytest.mark.parametrize('failure', [False, True])
def test_local_rsync_compression_preserves_live_log(module, monkeypatch, tmp_path, destination, expected, failure):
    monkeypatch.chdir(tmp_path)
    source = Path('work/live.log')
    source.parent.mkdir()
    source.write_text('TOKEN')
    inode = source.stat().st_ino
    suffix = '' if failure else '.gz'
    published = tmp_path / 'published' / 'request-id' / (expected + suffix)
    published.parent.mkdir(parents=True)
    module._request_id = 'request-id'
    module._config['archive-mode'] = 'local'
    module._config['rsync-options'] = '--archive'
    module._config['artifacts-local-root'] = str(tmp_path / 'published')
    _, hide_secrets = create_module(HideSecrets)
    hide_secrets._config['implementation'] = 'stream'
    hide_secrets._config['retry-tick'] = 1
    hide_secrets._config['retry-timeout'] = 5
    hide_secrets.add_secrets('TOKEN')
    patch_shared(monkeypatch, module, {'test_schedule': None, 'generate_results': None}, callables={
        'hide_secrets': hide_secrets.hide_secrets,
    })
    entry = {'source': str(source), 'destination': destination, 'compression': True}
    monkeypatch.setattr(module, 'source_destination_map', lambda: {'progress': [entry], 'destroy': [entry]})
    if failure:
        monkeypatch.setattr(module, 'compress_source', MagicMock(side_effect=OSError('gzip failed')))

    def published_contents():
        contents = published.read_bytes()
        return contents if failure else gzip.decompress(contents)

    with source.open('a') as writer:
        module.archive_stage('progress')
        assert published_contents() == b'hidden'
        module.publish_before_final_report()
        assert published_contents() == b'hidden'
        assert source.stat().st_ino == inode
        writer.write('\nTOKEN continued')
        writer.flush()
        module.destroy()
        assert published_contents() == b'hidden\nhidden continued'
        assert source.stat().st_ino == inode

    assert source.read_text() == 'TOKEN\nTOKEN continued'
    assert not Path(str(source) + '.gz').exists()
    if not failure:
        assert not published.with_suffix('').exists()


@pytest.mark.parametrize('stage', ['execute', 'progress', 'destroy'])
@pytest.mark.parametrize('compression', ['disabled', 'enabled', 'failed'])
@pytest.mark.parametrize('source_name, filters, expected', [
    ('input.log', ['--include=*.log', '--exclude=*'], True),
    ('input.tmp', ['--exclude=*.tmp'], False),
    ('line\nbreak.log', ['--include=*.log', '--exclude=*'], True),
])
def test_local_rsync_compression_preserves_filters(
        module, monkeypatch, tmp_path, stage, compression, source_name, filters, expected):
    monkeypatch.chdir(tmp_path)
    source = Path('work') / source_name
    source.parent.mkdir()
    source.write_text('contents')
    published_root = tmp_path / 'published'
    (published_root / 'request-id').mkdir(parents=True)
    module._request_id = 'request-id'
    module._config['archive-mode'] = 'local'
    module._config['artifacts-local-root'] = str(published_root)
    module._config['rsync-options'] = ['--archive'] + filters
    patch_shared(monkeypatch, module, {}, callables={'hide_secrets': MagicMock()})
    if compression == 'failed':
        monkeypatch.setattr(module, 'compress_source', MagicMock(side_effect=OSError('gzip failed')))
    errors = MagicMock()
    monkeypatch.setattr(module, 'error', errors)

    module.archive_source(stage, {
        'source': str(source), 'destination': 'renamed', 'compression': compression != 'disabled',
    }, str(source))

    suffix = '.gz' if compression == 'enabled' else ''
    published = published_root / 'request-id' / ('renamed' + suffix)
    assert published.exists() is expected
    if expected:
        contents = published.read_bytes()
        assert (gzip.decompress(contents) if suffix else contents) == b'contents'
    errors.assert_not_called()


@pytest.mark.parametrize('compression', [False, True])
@pytest.mark.parametrize('first_stage, source_copy', [('progress', False), ('destroy', True)])
def test_local_rsync_compression_publishes_same_second_append(
        module, monkeypatch, tmp_path, compression, first_stage, source_copy):
    monkeypatch.chdir(tmp_path)
    source = Path('live.log')
    source.write_bytes(b'A' * 1000)
    os.utime(source, ns=(1700000000100000000, 1700000000100000000))
    published_root = tmp_path / 'published'
    (published_root / 'request-id').mkdir(parents=True)
    module._request_id = 'request-id'
    module._config['archive-mode'] = 'local'
    module._config['artifacts-local-root'] = str(published_root)
    module._config['rsync-options'] = '--archive'
    patch_shared(monkeypatch, module, {}, callables={'hide_secrets': MagicMock()})
    entry = {'source': str(source), 'compression': compression}
    published = published_root / 'request-id' / ('live.log.gz' if compression else 'live.log')

    module.archive_source(first_stage, entry, str(source), source_copy=source_copy)
    first = published.read_bytes()
    assert (gzip.decompress(first) if compression else first) == b'A' * 1000
    with source.open('ab') as writer:
        writer.write(b'A')
    os.utime(source, ns=(1700000000200000000, 1700000000200000000))
    if compression:
        # Same compressed size and integer-second mtime, despite the appended byte.
        assert len(gzip.compress(source.read_bytes(), mtime=0)) == len(first)
    assert int(source.stat().st_mtime) == int(published.stat().st_mtime)

    module.archive_source('destroy', entry, str(source))

    final = published.read_bytes()
    assert (gzip.decompress(final) if compression else final) == source.read_bytes()


@pytest.mark.parametrize('archive_modes', [['local', 's3'], ['s3', 'local']])
def test_compression_rsync_filters_do_not_filter_s3(module, monkeypatch, tmp_path, archive_modes):
    monkeypatch.chdir(tmp_path)
    source = Path('input.tmp')
    source.write_text('contents')
    published_root = tmp_path / 'published'
    (published_root / 'request-id').mkdir(parents=True)
    module._request_id = 'request-id'
    module._config['archive-mode'] = archive_modes
    module._config['artifacts-local-root'] = str(published_root)
    module._config['rsync-options'] = ['--archive', '--exclude=*.tmp']
    patch_shared(monkeypatch, module, {}, callables={'hide_secrets': MagicMock()})
    uploads = []

    def upload(path, destination, **kwargs):
        uploads.append(gzip.decompress(Path(path).read_bytes()))

    monkeypatch.setattr(module, 'run_aws', upload)
    errors = MagicMock()
    monkeypatch.setattr(module, 'error', errors)

    module.archive_source('destroy', {'source': str(source), 'compression': True}, str(source))

    assert uploads == [b'contents']
    assert not (published_root / 'request-id' / 'input.tmp.gz').exists()
    errors.assert_not_called()


@pytest.mark.parametrize('archive_modes', [
    ['daemon', 'local'], ['daemon', 's3', 'local'], ['s3', 'local', 'daemon'], ['s3'],
])
@pytest.mark.parametrize('included', [False, True])
@pytest.mark.parametrize('compression_fails', [False, True])
def test_compression_filters_once_before_compressing(
        module, monkeypatch, tmp_path, archive_modes, included, compression_fails):
    source = tmp_path / 'input.log'
    source.write_text('contents')
    module._request_id = 'request-id'
    module._config['archive-mode'] = archive_modes
    module._config['rsync-options'] = ['--archive', '--exclude=*.tmp']
    events = []
    commands = []
    uploads = []
    compress_source = module.compress_source

    def compress(path):
        events.append('compress')
        if compression_fails:
            raise OSError('gzip failed')
        return compress_source(path)

    def upload(path, destination, **kwargs):
        contents = Path(path).read_bytes()
        assert (contents if compression_fails else gzip.decompress(contents)) == b'contents'
        uploads.append(Path(path))

    def command(argv, **kwargs):
        commands.append(argv)
        if '--dry-run' in argv:
            events.append('filter')
            assert Path(argv[-2]).name == 'input.log'
            return MagicMock(run=MagicMock(return_value=MagicMock(stdout='input.log\n' if included else '')))

        assert '--exclude=*.tmp' not in argv
        assert ('--checksum' in argv) is not compression_fails
        upload(argv[-2], argv[-1])
        return MagicMock()

    patch_shared(monkeypatch, module, {}, callables={'hide_secrets': MagicMock()})
    monkeypatch.setattr(gluetool_modules_framework.helpers.archive, 'Command', command)
    monkeypatch.setattr(module, 'compress_source', compress)
    monkeypatch.setattr(module, 'run_aws', upload)
    errors = MagicMock()
    monkeypatch.setattr(module, 'error', errors)

    module.archive_source('destroy', {
        'source': str(source), 'destination': 'renamed.log', 'compression': True,
    }, str(source))

    rsync_modes = [mode for mode in archive_modes if mode != 's3']
    needs_upload = included or 's3' in archive_modes
    assert events == (['filter'] if rsync_modes else []) + (['compress'] if needs_upload else [])
    assert len(commands) == (1 + len(rsync_modes) * included if rsync_modes else 0)
    assert len(uploads) == len(rsync_modes) * included + ('s3' in archive_modes)
    assert all(path == uploads[0] and not path.parent.exists() for path in uploads)
    errors.assert_not_called()


@pytest.mark.parametrize('archive_modes', [
    ['ssh'], ['daemon'], ['local'], ['daemon', 'local'], ['daemon', 's3', 'local'], ['s3', 'local', 'daemon'],
])
def test_compression_rsync_filter_failure_skips_transfer(module, monkeypatch, tmp_path, archive_modes):
    source = tmp_path / 'input.log'
    source.write_text('contents')
    module._request_id = 'request-id'
    module._config['archive-mode'] = archive_modes
    module._config['rsync-options'] = ['--archive', '--exclude=*.tmp']
    patch_shared(monkeypatch, module, {}, callables={'hide_secrets': MagicMock()})
    command_run = MagicMock(side_effect=gluetool.GlueError('filter failed'))
    monkeypatch.setattr(gluetool.utils.Command, 'run', command_run)
    errors = MagicMock()
    monkeypatch.setattr(module, 'error', errors)
    requests = MagicMock()
    monkeypatch.setattr(gluetool.utils, 'requests', requests)
    compress = MagicMock(wraps=module.compress_source)
    monkeypatch.setattr(module, 'compress_source', compress)
    uploads = []

    def upload(path, destination, **kwargs):
        assert gzip.decompress(Path(path).read_bytes()) == b'contents'
        uploads.append(Path(path))

    monkeypatch.setattr(module, 'run_aws', upload)

    module.archive_source('destroy', {'source': str(source), 'compression': True, 'verify': True}, str(source))

    # Only the local filter probe ran, never an unfiltered transfer to the artifacts host.
    command_run.assert_called_once()
    errors.assert_called_once_with(f'Failed to filter {source} for rsync: filter failed', sentry=True)
    requests.assert_not_called()
    if 's3' in archive_modes:
        compress.assert_called_once()
        assert len(uploads) == 1
        assert not uploads[0].parent.exists()
    else:
        compress.assert_not_called()
        assert not uploads


def test_compress_source_does_not_detect_existing_gzip(module, tmp_path):
    source = tmp_path / 'input.gz'
    original = gzip.compress(b'contents')
    source.write_bytes(original)
    source.chmod(0o640)
    os.utime(source, (1000000000, 1000000000))

    compressed = Path(module.compress_source(str(source)))
    first = compressed.read_bytes()

    assert compressed.name == 'input.gz.gz'
    assert gzip.decompress(first) == original
    assert source.read_bytes() == original
    assert compressed.stat().st_mode & 0o777 == 0o640
    assert compressed.stat().st_mtime_ns == source.stat().st_mtime_ns
    assert first[3] & 8 == 0  # No temporary filename in the gzip header.
    assert int.from_bytes(first[4:8], 'little') == 0
    module.compress_source(str(source))
    assert compressed.read_bytes() == first


@pytest.mark.parametrize('compression, expected', [(None, True), (False, True), ('false', True), (True, False)])
def test_compression_not_batchable(batched_module, compression, expected):
    assert batched_module.is_batchable('progress', {'compression': compression}, 'input.log') is expected


@pytest.mark.parametrize('archive_modes, invalid', [
    ('ssh,invalid', 'invalid'),
    (['daemon', 'invalid'], 'invalid'),
    ('ssh,invalid,unknown', 'invalid, unknown'),
    ([], r'\(none\)'),
    ('', r'\(none\)'),
])
def test_sanity_invalid_modes(module, archive_modes, invalid):
    module._config['archive-mode'] = archive_modes

    with pytest.raises(gluetool.GlueError, match='invalid archive modes: {}'.format(invalid)):
        module.sanity()


@pytest.mark.parametrize('archive_modes, missing_option, message', [
    (['s3', 'daemon'], 'artifacts-rsync-host', 'rsync daemon host'),
    (['s3', 'ssh'], 'artifacts-host', 'artifacts host'),
    (['s3', 'local'], 'artifacts-local-root', 'artifacts local root'),
    (['daemon', 's3'], 'aws-region', 'aws-region option'),
    (['daemon', 's3'], 'aws-s3-bucket', 'aws-s3-bucket option'),
    (['daemon', 's3'], 'aws-access-key-id', 'aws-access-key-id option'),
    (['daemon', 's3'], 'aws-secret-access-key', 'aws-secret-access-key option'),
])
def test_sanity_multiple_modes(module, archive_modes, missing_option, message):
    module._config['archive-mode'] = archive_modes
    module._config[missing_option] = None

    with pytest.raises(gluetool.GlueError, match=message):
        module.sanity()


@pytest.mark.parametrize('stage', ['execute', 'progress', 'destroy'])
@pytest.mark.parametrize('archive_modes', [
    ['daemon', 's3'], ['s3', 'ssh'], ['local', 's3'], ['ssh', 'local'], ['local']
])
def test_archive_stage_multiple_modes(monkeypatch, module, stage, archive_modes):
    module._config['archive-mode'] = archive_modes
    module._request_id = 'request-id'
    transfers = MagicMock()
    monkeypatch.setattr(module, 'prepare_source_copy', lambda source: ('/snapshot/archive-source', source, {}))
    monkeypatch.setattr(module, 'delete_source_copy', MagicMock())
    transfers.verify.return_value.status_code = 200
    mock_requests = MagicMock()
    mock_requests.return_value.__enter__.return_value.request = transfers.verify

    monkeypatch.setattr(module, 'run_rsync', transfers.rsync)
    monkeypatch.setattr(module, 'run_aws', transfers.aws)
    monkeypatch.setattr(gluetool.utils, 'requests', mock_requests)
    monkeypatch.setattr(gluetool_modules_framework.helpers.archive, 'glob', _mock_glob)
    monkeypatch.setattr(module, 'source_destination_map', lambda: {
        stage: [{'source': '/archive-source', 'destination': 'dest', 'permissions': '666', 'verify': 'true'}]
    })

    module.archive_stage(stage)

    source = '/archive-source' if stage == 'destroy' else '/snapshot/archive-source'
    original_source = None if stage == 'destroy' else '/archive-source'
    expected = []
    for archive_mode in archive_modes:
        if archive_mode == 's3':
            expected.append(call.aws(source, 'dest', options=None, original_source=original_source))
        else:
            expected.append(call.rsync(
                source, 'dest', archive_mode, options=['--chmod=666'], original_source=original_source,
                filters_applied=False
            ))

    if archive_modes != ['local']:
        expected.append(call.verify(
            'HEAD', 'https://artifacts.example.com/archive-source', stream=True, allow_redirects=True
        ))
        expected.append(call.verify().close())

    assert transfers.mock_calls == expected


@pytest.mark.parametrize('archive_modes', [
    ['daemon', 's3'], ['s3', 'daemon'], ['ssh', 's3'], ['s3', 'ssh'], ['local', 's3'], ['s3', 'local']
])
@pytest.mark.parametrize('failing_mode', ['rsync', 's3'])
def test_archive_stage_mode_failure(monkeypatch, module, log, archive_modes, failing_mode):
    module._config['archive-mode'] = archive_modes
    module._request_id = 'request-id'
    rsync_mode = next(mode for mode in archive_modes if mode != 's3')
    mock_rsync = MagicMock(side_effect=gluetool.GlueError('upload failed') if failing_mode == 'rsync' else None)
    mock_aws = MagicMock(side_effect=gluetool.GlueError('upload failed') if failing_mode == 's3' else None)
    mock_requests = MagicMock()
    monkeypatch.setattr(gluetool.utils, 'requests', mock_requests)

    monkeypatch.setattr(module, 'run_rsync', mock_rsync)
    monkeypatch.setattr(module, 'run_aws', mock_aws)
    monkeypatch.setattr(gluetool_modules_framework.helpers.archive, 'glob', _mock_glob)
    monkeypatch.setattr(module, 'source_destination_map', lambda: {
        'destroy': [{'source': '/archive-source', 'destination': 'dest', 'verify': 'true'}]
    })

    module.archive_stage('destroy')

    mock_rsync.assert_called_once_with(
        '/archive-source', 'dest', rsync_mode, options=None, original_source=None, filters_applied=False
    )
    mock_aws.assert_called_once_with('/archive-source', 'dest', options=None, original_source=None)
    mock_requests.assert_not_called()
    errors = [record.message for record in log.records if record.levelno == logging.ERROR]
    assert errors == ['Failed to sync /archive-source using {}: upload failed'.format(
        rsync_mode if failing_mode == 'rsync' else 's3'
    )]


@pytest.mark.parametrize('stage', ['execute', 'progress', 'destroy'])
@pytest.mark.parametrize('archive_modes', [['daemon', 's3'], ['s3', 'ssh'], ['local', 's3']])
@pytest.mark.parametrize('failing_mode', [None, 'rsync', 's3', 'all'])
def test_archive_stage_prepares_source_once(monkeypatch, module, tmp_path, stage, archive_modes, failing_mode):
    module._config['archive-mode'] = archive_modes
    module._request_id = 'request-id'
    source = tmp_path / 'progress.log'
    source.write_text('secret')
    snapshots = []
    mock_command = MagicMock()
    copy_source = MagicMock(wraps=module.prepare_source_copy)
    delete_source = MagicMock(wraps=module.delete_source_copy)

    def hide_secrets(search_path, cache_path=None, source_stats=None):
        path = Path(search_path)
        path.write_text(path.read_text().replace('secret', 'hidden'))

    mock_hide = MagicMock(side_effect=hide_secrets)

    def upload(cmd, **kwargs):
        if cmd[0] not in ['rsync', 'aws']:
            return
        path = Path(cmd[-2])
        snapshots.append((path, path.read_text()))
        # A live log changes after the first upload, but the snapshot must stay unchanged.
        if stage != 'destroy':
            source.write_text('secret appended')
        if failing_mode == 'all' or (failing_mode == 's3' and cmd[0] == 'aws') or (
            failing_mode == 'rsync' and cmd[0] == 'rsync'
        ):
            raise gluetool.GlueError('upload failed')

    mock_command.side_effect = upload
    patch_shared(monkeypatch, module, {}, callables={'hide_secrets': mock_hide})
    monkeypatch.setattr(module, 'prepare_source_copy', copy_source)
    monkeypatch.setattr(module, 'delete_source_copy', delete_source)
    monkeypatch.setattr(module, 'source_destination_map', lambda: {
        stage: [{'source': str(source), 'destination': 'dest'}]
    })
    monkeypatch.setattr(gluetool.utils.Command, '__init__', mock_command)
    monkeypatch.setattr(gluetool.utils.Command, 'run', MagicMock())

    module.archive_stage(stage)

    assert len(snapshots) == 2
    assert snapshots[0] == snapshots[1]
    assert snapshots[0][1] == 'hidden'
    if stage == 'destroy':
        mock_hide.assert_called_once_with(search_path=str(snapshots[0][0]))
        copy_source.assert_not_called()
        delete_source.assert_not_called()
    else:
        mock_hide.assert_called_once_with(search_path=str(snapshots[0][0]), cache_path=str(source), source_stats=ANY)
        copy_source.assert_called_once_with(str(source))
        delete_source.assert_called_once_with(str(snapshots[0][0]))
        assert not snapshots[0][0].parent.exists()
        assert source.read_text() == 'secret appended'


@pytest.mark.parametrize('stage', ['execute', 'progress'])
def test_archive_stage_redaction_failure(monkeypatch, module, tmp_path, stage):
    module._config['archive-mode'] = ['daemon', 's3']
    module._request_id = 'request-id'
    source = tmp_path / 'progress.log'
    source.write_text('secret')
    copy_source = MagicMock(wraps=module.prepare_source_copy)
    delete_source = MagicMock(wraps=module.delete_source_copy)
    mock_rsync = MagicMock()
    mock_aws = MagicMock()
    patch_shared(monkeypatch, module, {}, callables={
        'hide_secrets': MagicMock(side_effect=gluetool.GlueError('redaction failed'))
    })
    monkeypatch.setattr(module, 'prepare_source_copy', copy_source)
    monkeypatch.setattr(module, 'delete_source_copy', delete_source)
    monkeypatch.setattr(module, 'run_rsync', mock_rsync)
    monkeypatch.setattr(module, 'run_aws', mock_aws)
    monkeypatch.setattr(module, 'source_destination_map', lambda: {stage: [{'source': str(source)}]})

    module.archive_stage(stage)

    copy_source.assert_called_once_with(str(source))
    delete_source.assert_called_once()
    assert not Path(delete_source.call_args[0][0]).parent.exists()
    assert source.read_text() == 'secret'
    mock_rsync.assert_not_called()
    mock_aws.assert_not_called()


@pytest.mark.parametrize('stage', ['execute', 'progress'])
def test_archive_stage_cleanup_failure(monkeypatch, module, tmp_path, stage):
    module._config['archive-mode'] = ['daemon', 's3']
    module._request_id = 'request-id'
    sources = [tmp_path / 'first.log', tmp_path / 'second.log']
    for source in sources:
        source.write_text('log')
    mock_rsync = MagicMock()
    mock_aws = MagicMock()
    mock_warn = MagicMock()
    real_delete = module.delete_source_copy

    def delete_source(source_copy):
        real_delete(source_copy)
        raise PermissionError('permission denied')

    patch_shared(monkeypatch, module, {}, callables={'hide_secrets': MagicMock()})
    monkeypatch.setattr(module, 'delete_source_copy', delete_source)
    monkeypatch.setattr(module, 'run_rsync', mock_rsync)
    monkeypatch.setattr(module, 'run_aws', mock_aws)
    monkeypatch.setattr(module, 'warn', mock_warn)
    monkeypatch.setattr(module, 'source_destination_map', lambda: {
        stage: [{'source': str(source)} for source in sources]
    })

    module.archive_stage(stage)

    assert mock_rsync.call_count == 2
    assert mock_aws.call_count == 2
    assert mock_warn.call_count == 2
    assert 'Failed to remove source copy' in mock_warn.call_args[0][0]


@pytest.mark.parametrize('archive_modes', [['ssh', 'local', 'daemon'], ['local', 'daemon', 'ssh']])
def test_create_directories_multiple_modes(monkeypatch, module, archive_modes):
    module._config['archive-mode'] = archive_modes
    mock_command_init = MagicMock(return_value=None)
    monkeypatch.setattr(gluetool.utils.Command, '__init__', mock_command_init)
    monkeypatch.setattr(gluetool.utils.Command, 'run', MagicMock())
    monkeypatch.setattr(module, 'archive_stage', MagicMock())

    module.execute()

    mock_command_init.assert_has_calls([
        call(['ssh', 'https://artifacts.example.com', 'mkdir', '-p', '/artifacts-root/request-id'],
             logger=module.logger),
        call(['mkdir', '-p', '/artifacts-root/request-id'], logger=module.logger),
        call(['rsync', '--rsync-option', '--timeout=10', '--mkpath', '/dev/null',
              'rsync://artifacts-rsync.example.com/request-id/'], logger=module.logger),
    ], any_order=True)

    mock_command_init.reset_mock()
    module.create_archive_directory_ssh()
    module.create_archive_directory_local()
    module.create_archive_directory_rsync()
    mock_command_init.assert_not_called()


def test_publish_before_final_report_stops_progress_then_syncs(module, monkeypatch):
    """The existing destroy map publishes logs before Log Detective checks their URLs."""
    module._request_id = 'request-id'
    events = []

    def stop_progress():
        events.append('stop-progress')
        return True

    monkeypatch.setattr(module, 'stop_parallel_archiving', stop_progress)
    monkeypatch.setattr(module, 'archive_stage',
                        lambda stage, source_copy=False: events.append((stage, source_copy)))

    module.publish_before_final_report()

    assert events == ['stop-progress', ('destroy', True)]


def test_stop_parallel_archiving_cancels_active_timer(module):
    timer = MagicMock()
    timer.is_alive.return_value = False
    module._archive_timer = timer

    module.stop_parallel_archiving()

    timer.cancel.assert_called_once_with()
    assert module._archive_timer is None


def test_publish_before_final_report_skips_sync_while_progress_is_active(module, monkeypatch):
    module._request_id = 'request-id'
    timer = MagicMock()
    module._archive_timer = timer
    monkeypatch.setattr(gluetool.utils, 'wait', MagicMock(side_effect=gluetool.GlueError('timeout')))
    sync = MagicMock()
    monkeypatch.setattr(module, 'archive_stage', sync)

    with pytest.raises(gluetool.GlueError, match='still active'):
        module.publish_before_final_report()

    sync.assert_not_called()
    assert module._archive_timer is timer


def test_pre_report_copy_preserves_open_log_and_explicit_destination(module, monkeypatch, tmp_path):
    """Redacting the early upload must not replace the inode used by an open log writer."""
    source = tmp_path / 'live.log'
    source.write_text('TOKEN', encoding='utf-8')
    module._request_id = 'request-id'
    module._config['archive-mode'] = 'local'
    module._config['artifacts-local-root'] = str(tmp_path / 'published')
    monkeypatch.setattr(module, 'source_destination_map', lambda: {
        'destroy': [{'source': str(source), 'destination': 'logs/live.log'}]
    })

    def hide_secrets(search_path, cache_path=None, source_stats=None):
        with open(search_path, 'r', encoding='utf-8') as stream:
            content = stream.read()
        fd, replacement = tempfile.mkstemp(dir=os.path.dirname(search_path))
        with os.fdopen(fd, 'w', encoding='utf-8') as stream:
            stream.write(content.replace('TOKEN', 'REDACTED'))
        os.replace(replacement, search_path)

    class CopyCommand:
        def __init__(self, cmd, logger):
            self.cmd = cmd

        def run(self):
            destination = self.cmd[-1]
            os.makedirs(os.path.dirname(destination), exist_ok=True)
            shutil.copy2(self.cmd[-2], destination)

    patch_shared(monkeypatch, module, {}, callables={'hide_secrets': hide_secrets})
    monkeypatch.setattr(gluetool_modules_framework.helpers.archive, 'Command', CopyCommand)
    published = tmp_path / 'published' / 'request-id' / 'logs' / 'live.log'

    with source.open('a', encoding='utf-8') as writer:
        original_inode = os.stat(source).st_ino
        module.publish_before_final_report()
        assert os.stat(source).st_ino == original_inode
        assert published.read_text(encoding='utf-8') == 'REDACTED'
        writer.write('\ncontinued')
        writer.flush()
        assert source.read_text(encoding='utf-8') == 'TOKEN\ncontinued'

    module.destroy()
    assert published.read_text(encoding='utf-8') == 'REDACTED\ncontinued'


@pytest.mark.parametrize('trailing_slash,expected_path', [
    (True, 'logs/testout.log'),
    (False, 'logs/logs/testout.log'),
])
def test_local_rsync_directory_copy_preserves_source_layout(
        module, monkeypatch, tmp_path, trailing_slash, expected_path):
    """Early copied and final direct syncs must apply the same rsync slash semantics."""
    source = tmp_path / 'logs'
    source.mkdir()
    (source / 'testout.log').write_text('test log', encoding='utf-8')
    published = tmp_path / 'published' / 'request-id' / 'logs'
    published.mkdir(parents=True)
    module._request_id = 'request-id'
    module._config['archive-mode'] = 'local'
    module._config['artifacts-local-root'] = str(tmp_path / 'published')
    module._config['rsync-options'] = '--archive'
    source_path = str(source) + ('/' if trailing_slash else '')
    monkeypatch.setattr(module, 'source_destination_map', lambda: {
        'destroy': [{'source': source_path, 'destination': 'logs/'}]
    })
    patch_shared(monkeypatch, module, {}, callables={
                 'hide_secrets': lambda search_path, cache_path=None, source_stats=None: None})
    staged = []
    make_temp = tempfile.mkdtemp

    def tracked_tempdir():
        path = make_temp(dir=tmp_path)
        staged.append(path)
        return path

    monkeypatch.setattr(gluetool_modules_framework.helpers.archive.tempfile, 'mkdtemp', tracked_tempdir)
    expected = tmp_path / 'published' / 'request-id' / expected_path

    module.publish_before_final_report()
    assert expected.read_text(encoding='utf-8') == 'test log'
    if trailing_slash:
        assert not (published / 'logs' / 'testout.log').exists()
    assert staged and all(not os.path.exists(path) for path in staged)

    module.destroy()
    assert expected.read_text(encoding='utf-8') == 'test log'
    assert all(not os.path.exists(path) for path in staged)


@pytest.mark.parametrize('source_pattern', ['./*', './work-*/'])
def test_pre_report_implicit_directory_destination_matches_final_sync(
        module, monkeypatch, tmp_path, source_pattern):
    """Ranch's wildcard directories must publish at the normal destroy URLs."""
    workspace = tmp_path / 'workspace'
    workspace.mkdir()
    monkeypatch.chdir(workspace)
    for name in ('work-example', 'guest-setup-localhost'):
        source = workspace / name
        source.mkdir()
        (source / 'tmt-run.log').write_text('test log', encoding='utf-8')
    published = tmp_path / 'published' / 'request-id'
    published.mkdir(parents=True)

    module._request_id = 'request-id'
    module._config['archive-mode'] = 'local'
    module._config['artifacts-local-root'] = str(tmp_path / 'published')
    module._config['rsync-options'] = '--archive'
    monkeypatch.setattr(module, 'source_destination_map', lambda: {
        'destroy': [{'source': source_pattern}]
    })
    patch_shared(monkeypatch, module, {}, callables={
                 'hide_secrets': lambda search_path, cache_path=None, source_stats=None: None})
    archived_names = ('work-example', 'guest-setup-localhost') if source_pattern == './*' else ('work-example',)

    module.publish_before_final_report()
    for name in archived_names:
        assert (published / name / 'tmt-run.log').read_text(encoding='utf-8') == 'test log'
        assert not (published / name / name / 'tmt-run.log').exists()

    module.destroy()
    for name in archived_names:
        assert (published / name / 'tmt-run.log').read_text(encoding='utf-8') == 'test log'
        assert not (published / name / name / 'tmt-run.log').exists()


@pytest.mark.parametrize('archive_modes', ['ssh', 'ssh,s3', 's3,ssh'])
def test_execute_destroy_ssh(monkeypatch, module, archive_modes):
    module._config['archive-mode'] = archive_modes
    module._config['enable-parallel-archiving'] = False

    mock_command_init = MagicMock(return_value=None)
    mock_command_run = MagicMock(return_value='Ok')
    mock_shutil_copytree = MagicMock()
    mock_shutil_copy2 = MagicMock()
    mock_shutil_rmtree = MagicMock()
    mock_requests = MagicMock()
    mock_requests_head = mock_requests.return_value.__enter__.return_value.request
    mock_requests_head.return_value.status_code = 200

    monkeypatch.setattr(gluetool.utils.Command, '__init__', mock_command_init)
    monkeypatch.setattr(gluetool.utils.Command, 'run', mock_command_run)
    monkeypatch.setattr(gluetool.utils, 'requests', mock_requests)
    monkeypatch.setattr(shutil, 'copytree', mock_shutil_copytree)
    monkeypatch.setattr(shutil, 'copy2', mock_shutil_copy2)
    monkeypatch.setattr(shutil, 'rmtree', mock_shutil_rmtree)
    monkeypatch.setattr(tempfile, 'mkdtemp', lambda: '/tmp/dir')

    monkeypatch.setattr(os.path, 'exists', lambda _: True)

    def _isdir(path):
        if path in ['/dir-archive-source', 'dir-archive-source']:
            return True

        return False

    monkeypatch.setattr(os.path, 'isdir', _isdir)

    monkeypatch.setattr(gluetool_modules_framework.helpers.archive, 'glob', _mock_glob)

    # run execute to test directory creation
    module.execute()

    module.destroy()

    calls = [
        call(['ssh', 'https://artifacts.example.com', 'mkdir', '-p',
              '/artifacts-root/request-id'], logger=module.logger),

        call(['rsync', '--rsync-option', '--timeout=10', '/tmp/dir/archive-source-execute',
              'https://artifacts.example.com:/artifacts-root/request-id/archive-source-execute'], logger=module.logger),

        call(['rsync', '--rsync-option', '--timeout=10', '/archive-source',
              'https://artifacts.example.com:/artifacts-root/request-id/dest'], logger=module.logger),

        call(['rsync', '--rsync-option', '--timeout=10', '/archive-source',
              'https://artifacts.example.com:/artifacts-root/request-id/'], logger=module.logger),

        call(['rsync', '--rsync-option', '--timeout=10', '--chmod=666', '/archive-source',
              'https://artifacts.example.com:/artifacts-root/request-id/dest'], logger=module.logger),

        call(['rsync', '--rsync-option', '--timeout=10', '--recursive', '/dir-archive-source',
              'https://artifacts.example.com:/artifacts-root/request-id/'], logger=module.logger),

        call(['ssh', 'https://artifacts.example.com', 'mkdir', '-p',
              '/artifacts-root/request-id/dir-archive-source'], logger=module.logger),

        call(['rsync', '--rsync-option', '--timeout=10', '/dir-archive-source/1',
              'https://artifacts.example.com:/artifacts-root/request-id/dir-archive-source'], logger=module.logger),

        call(['rsync', '--rsync-option', '--timeout=10', '/dir-archive-source/2',
              'https://artifacts.example.com:/artifacts-root/request-id/dir-archive-source'], logger=module.logger),

        call(['rsync', '--rsync-option', '--timeout=10', '/dir-archive-source/3',
              'https://artifacts.example.com:/artifacts-root/request-id/dir-archive-source'], logger=module.logger),

        call(['rsync', '--rsync-option', '--timeout=10', '--chmod=666', '/env-archive-source',
              'https://artifacts.example.com:/artifacts-root/request-id/env-dest'], logger=module.logger),

        call(['rsync', '--rsync-option', '--timeout=10', '/tmp/dir/env-archive-source2',
              'https://artifacts.example.com:/artifacts-root/request-id/env-archive-source2'], logger=module.logger),

        call(['rsync', '--rsync-option', '--timeout=10', '/archive-excludes/exclude-2',
              'https://artifacts.example.com:/artifacts-root/request-id/archive-excludes'], logger=module.logger),
    ]

    mock_command_init.assert_has_calls(calls, any_order=True)
    mock_requests_head.assert_called_once_with(
        'HEAD', 'https://artifacts.example.com/archive-source-execute',
        stream=True,
        allow_redirects=True
    )
    mock_requests_head.return_value.close.assert_called_once_with()


@pytest.mark.parametrize('archive_modes', ['daemon', 'daemon,s3', 's3,daemon'])
def test_destroy_daemon(monkeypatch, module, archive_modes):
    module._config['archive-mode'] = archive_modes

    mock_command_init = MagicMock(return_value=None)
    mock_command_run = MagicMock(return_value='Ok')
    mock_shutil_copytree = MagicMock()
    mock_shutil_copy2 = MagicMock()
    mock_shutil_rmtree = MagicMock()
    mock_requests = MagicMock()
    mock_requests_head = mock_requests.return_value.__enter__.return_value.request
    mock_requests_head.return_value.status_code = 200

    monkeypatch.setattr(gluetool.utils.Command, '__init__', mock_command_init)
    monkeypatch.setattr(gluetool.utils.Command, 'run', mock_command_run)
    monkeypatch.setattr(gluetool.utils, 'requests', mock_requests)
    monkeypatch.setattr(shutil, 'copytree', mock_shutil_copytree)
    monkeypatch.setattr(shutil, 'copy2', mock_shutil_copy2)
    monkeypatch.setattr(shutil, 'rmtree', mock_shutil_rmtree)
    monkeypatch.setattr(tempfile, 'mkdtemp', lambda: '/tmp/dir')

    monkeypatch.setattr(os.path, 'exists', lambda _: True)

    def _isdir(path):
        if path in ['/dir-archive-source', 'dir-archive-source']:
            return True

        return False

    monkeypatch.setattr(os.path, 'isdir', _isdir)

    monkeypatch.setattr(gluetool_modules_framework.helpers.archive, 'glob', _mock_glob)

    module.execute()

    module.destroy()

    calls = [
        call(['rsync', '--rsync-option', '--timeout=10', '--mkpath', '/dev/null',
              'rsync://artifacts-rsync.example.com/request-id/'], logger=module.logger),

        call(['rsync', '--rsync-option', '--timeout=10', '/archive-source',
              'rsync://artifacts-rsync.example.com/request-id/dest'], logger=module.logger),

        call(['rsync', '--rsync-option', '--timeout=10', '/archive-source',
              'rsync://artifacts-rsync.example.com/request-id/'], logger=module.logger),

        call(['rsync', '--rsync-option', '--timeout=10', '--chmod=666', '/archive-source',
              'rsync://artifacts-rsync.example.com/request-id/dest'], logger=module.logger),

        call(['rsync', '--rsync-option', '--timeout=10', '--recursive', '/dir-archive-source',
              'rsync://artifacts-rsync.example.com/request-id/'], logger=module.logger),

        call(['rsync', '--rsync-option', '--timeout=10', '--mkpath', '/dev/null',
              'rsync://artifacts-rsync.example.com/request-id/dir-archive-source/'], logger=module.logger),

        call(['rsync', '--rsync-option', '--timeout=10', '/dir-archive-source/1',
              'rsync://artifacts-rsync.example.com/request-id/dir-archive-source'], logger=module.logger),

        call(['rsync', '--rsync-option', '--timeout=10', '/dir-archive-source/2',
              'rsync://artifacts-rsync.example.com/request-id/dir-archive-source'], logger=module.logger),

        call(['rsync', '--rsync-option', '--timeout=10', '/dir-archive-source/3',
              'rsync://artifacts-rsync.example.com/request-id/dir-archive-source'], logger=module.logger),

        call(['rsync', '--rsync-option', '--timeout=10', '--chmod=666', '/env-archive-source',
              'rsync://artifacts-rsync.example.com/request-id/env-dest'], logger=module.logger),

        call(['rsync', '--rsync-option', '--timeout=10', '/archive-excludes/exclude-2',
              'rsync://artifacts-rsync.example.com/request-id/archive-excludes'], logger=module.logger),
    ]

    mock_command_init.assert_has_calls(calls, any_order=True)


@pytest.mark.parametrize('archive_modes', ['local', 'local,s3', 's3,local'])
def test_execute_destroy_local(monkeypatch, module, archive_modes):
    module._config['enable-parallel-archiving'] = False
    module._config['archive-mode'] = archive_modes

    mock_command_init = MagicMock(return_value=None)
    mock_command_run = MagicMock(return_value='Ok')
    mock_shutil_copytree = MagicMock()
    mock_shutil_copy2 = MagicMock()
    mock_shutil_rmtree = MagicMock()
    mock_requests = MagicMock()
    mock_requests_head = mock_requests.return_value.__enter__.return_value.request
    mock_requests_head.return_value.status_code = 200

    monkeypatch.setattr(gluetool.utils.Command, '__init__', mock_command_init)
    monkeypatch.setattr(gluetool.utils.Command, 'run', mock_command_run)
    monkeypatch.setattr(gluetool.utils, 'requests', mock_requests)
    monkeypatch.setattr(shutil, 'copytree', mock_shutil_copytree)
    monkeypatch.setattr(shutil, 'copy2', mock_shutil_copy2)
    monkeypatch.setattr(shutil, 'rmtree', mock_shutil_rmtree)
    monkeypatch.setattr(tempfile, 'mkdtemp', lambda: '/tmp/dir')

    monkeypatch.setattr(os.path, 'exists', lambda _: True)

    def _isdir(path):
        if path in ['/dir-archive-source', 'dir-archive-source']:
            return True

        return False

    monkeypatch.setattr(os.path, 'isdir', _isdir)

    monkeypatch.setattr(gluetool_modules_framework.helpers.archive, 'glob', _mock_glob)

    # run execute to test directory creation
    module.execute()

    module.destroy()

    calls = [
        call(['mkdir', '-p', '/artifacts-root/request-id'], logger=module.logger),

        call(['rsync', '--rsync-option', '--timeout=10', '/archive-source',
              '/artifacts-root/request-id/dest'], logger=module.logger),

        call(['rsync', '--rsync-option', '--timeout=10', '/archive-source',
              '/artifacts-root/request-id/'], logger=module.logger),

        call(['rsync', '--rsync-option', '--timeout=10', '--chmod=666', '/archive-source',
              '/artifacts-root/request-id/dest'], logger=module.logger),

        call(['rsync', '--rsync-option', '--timeout=10', '--recursive', '/dir-archive-source',
              '/artifacts-root/request-id/'], logger=module.logger),

        call(['mkdir', '-p', '/artifacts-root/request-id/dir-archive-source'], logger=module.logger),

        call(['rsync', '--rsync-option', '--timeout=10', '/dir-archive-source/1',
              '/artifacts-root/request-id/dir-archive-source'], logger=module.logger),

        call(['rsync', '--rsync-option', '--timeout=10', '/dir-archive-source/2',
              '/artifacts-root/request-id/dir-archive-source'], logger=module.logger),

        call(['rsync', '--rsync-option', '--timeout=10', '/dir-archive-source/3',
              '/artifacts-root/request-id/dir-archive-source'], logger=module.logger),

        call(['rsync', '--rsync-option', '--timeout=10', '--chmod=666', '/env-archive-source',
              '/artifacts-root/request-id/env-dest'], logger=module.logger),

        call(['rsync', '--rsync-option', '--timeout=10', '/archive-excludes/exclude-2',
              '/artifacts-root/request-id/archive-excludes'], logger=module.logger),
    ]

    mock_command_init.assert_has_calls(calls, any_order=True)


@pytest.mark.parametrize('archive_modes', ['s3', 'daemon,s3', 'ssh,s3', 'local,s3'])
def test_execute_destroy_s3(monkeypatch, module, archive_modes):
    module._config['enable-parallel-archiving'] = False
    module._config['archive-mode'] = archive_modes

    mock_command_init = MagicMock(return_value=None)
    mock_command_run = MagicMock(return_value='Ok')
    mock_shutil_copytree = MagicMock()
    mock_shutil_copy2 = MagicMock()
    mock_shutil_rmtree = MagicMock()
    mock_requests = MagicMock()
    mock_requests_head = mock_requests.return_value.__enter__.return_value.request
    mock_requests_head.return_value.status_code = 200

    monkeypatch.setattr(gluetool.utils.Command, '__init__', mock_command_init)
    monkeypatch.setattr(gluetool.utils.Command, 'run', mock_command_run)
    monkeypatch.setattr(gluetool.utils, 'requests', mock_requests)
    monkeypatch.setattr(shutil, 'copytree', mock_shutil_copytree)
    monkeypatch.setattr(shutil, 'copy2', mock_shutil_copy2)
    monkeypatch.setattr(shutil, 'rmtree', mock_shutil_rmtree)
    monkeypatch.setattr(tempfile, 'mkdtemp', lambda: '/tmp/dir')

    monkeypatch.setattr(os.path, 'exists', lambda _: True)

    def _isdir(path):
        if path in ['/dir-archive-source', 'dir-archive-source']:
            return True

        return False

    monkeypatch.setattr(os.path, 'isdir', _isdir)

    monkeypatch.setattr(gluetool_modules_framework.helpers.archive, 'glob', _mock_glob)

    # run execute to test directory creation
    module.execute()

    module.destroy()

    calls = [
        call(['aws', 's3', 'cp', '--aws-option', '/archive-source',
              's3://aws-s3-bucket/artifacts-root/request-id/dest'], logger=module.logger),

        call(['aws', 's3', 'cp', '--aws-option', '/archive-source',
              's3://aws-s3-bucket/artifacts-root/request-id/archive-source'], logger=module.logger),

        call(['aws', 's3', 'cp', '--aws-option', '/archive-source',
              's3://aws-s3-bucket/artifacts-root/request-id/dest'], logger=module.logger),

        call(['aws', 's3', 'sync', '--aws-option', '/dir-archive-source',
              's3://aws-s3-bucket/artifacts-root/request-id/dir-archive-source'], logger=module.logger),

        call(['aws', 's3', 'cp', '--aws-option', '/dir-archive-source/1',
              's3://aws-s3-bucket/artifacts-root/request-id/dir-archive-source/1'], logger=module.logger),

        call(['aws', 's3', 'cp', '--aws-option', '/dir-archive-source/2',
              's3://aws-s3-bucket/artifacts-root/request-id/dir-archive-source/2'], logger=module.logger),

        call(['aws', 's3', 'cp', '--aws-option', '/dir-archive-source/3',
              's3://aws-s3-bucket/artifacts-root/request-id/dir-archive-source/3'], logger=module.logger),

        call(['aws', 's3', 'cp', '--aws-option', '/env-archive-source',
              's3://aws-s3-bucket/artifacts-root/request-id/env-dest'], logger=module.logger),

        call(['aws', 's3', 'cp', '--aws-option', '/tmp/dir/archive-source-execute',
              's3://aws-s3-bucket/artifacts-root/request-id/archive-source-execute'], logger=module.logger),

        call(['aws', 's3', 'cp', '--aws-option', '/tmp/dir/env-archive-source2',
              's3://aws-s3-bucket/artifacts-root/request-id/env-archive-source2'], logger=module.logger),
    ]

    mock_command_init.assert_has_calls(calls, any_order=True)


@pytest.mark.parametrize('archive_modes', ['ssh', 'ssh,s3'])
def test_parallel_archiving(monkeypatch, module, log, archive_modes):
    module._config['archive-mode'] = archive_modes
    mock_command_init = MagicMock(return_value=None)
    mock_command_run = MagicMock(return_value='Ok')
    mock_shutil_copytree = MagicMock()
    mock_shutil_copy2 = MagicMock()
    mock_shutil_rmtree = MagicMock()
    mock_requests = MagicMock()
    mock_requests_head = mock_requests.return_value.__enter__.return_value.head
    mock_requests_head.return_value.status_code = 200

    monkeypatch.setattr(gluetool.utils.Command, '__init__', mock_command_init)
    monkeypatch.setattr(gluetool.utils.Command, 'run', mock_command_run)
    monkeypatch.setattr(gluetool.utils, 'requests', mock_requests)
    monkeypatch.setattr(shutil, 'copytree', mock_shutil_copytree)
    monkeypatch.setattr(shutil, 'copy2', mock_shutil_copy2)
    monkeypatch.setattr(shutil, 'rmtree', mock_shutil_rmtree)
    monkeypatch.setattr(tempfile, 'mkdtemp', lambda: '/tmp/dir')

    monkeypatch.setattr(os.path, 'exists', lambda _: True)

    def _isdir(path):
        if path in [
            '/dir-archive-source',
            '/archive-source-another-progress/',
            '/tmp/dir/archive-source-another-progress/'
        ]:
            return True

        return False

    monkeypatch.setattr(os.path, 'isdir', _isdir)

    monkeypatch.setattr(gluetool_modules_framework.helpers.archive, 'glob', _mock_glob)

    module._config['enable-parallel-archiving'] = True
    module._config['parallel-archiving-tick'] = 0.1

    # pipeline cancellation is started in execute
    module.execute()
    assert log.records[-1].message == 'Starting parallel archiving, run every 0.1 seconds'

    # make sure the timer runs
    time.sleep(0.5)

    module.destroy()

    assert log.match(levelno=logging.INFO, message='Stopping parallel archiving')
    assert log.match(
        levelno=logging.DEBUG,
        message='syncing /tmp/dir/archive-source-progress to '
                'https://artifacts.example.com:/artifacts-root/request-id/archive-source-progress'
    )
    assert log.match(
        levelno=logging.DEBUG,
        message='syncing /tmp/dir/archive-source-another-progress/ to '
                'https://artifacts.example.com:/artifacts-root/request-id/archive-source-another-progress'
    )

    if 's3' in module.archive_modes:
        assert log.match(
            levelno=logging.DEBUG,
            message='syncing /tmp/dir/archive-source-progress to '
                    's3://aws-s3-bucket/artifacts-root/request-id/archive-source-progress'
        )

    mock_shutil_copytree.assert_called_with(
        '/archive-source-another-progress/', '/tmp/dir/archive-source-another-progress',
        symlinks=True, ignore_dangling_symlinks=True, dirs_exist_ok=True, copy_function=ANY
    )
    mock_shutil_rmtree.assert_called_with('/tmp/dir')

    mock_shutil_copy2.assert_called_with(
        '/archive-source-progress', '/tmp/dir/archive-source-progress', follow_symlinks=False
    )


# The four batchable entries of the batched asset, sorted. `archive-excludes/exclude-2` is in here
# and `exclude-1` is not, which is what proves the per entry exclude regexes are applied before
# batching rather than after it.
BATCH_LIST = (
    b'archive-excludes/exclude-2\x00'
    b'batch-relative/nested-3\x00'
    b'batch-source-1\x00'
    b'batch-source-2\x00'
)


def test_batched_archiving_ssh(monkeypatch, batched_module, tmp_path):
    module = batched_module

    mock_hide_secrets = MagicMock()
    patch_shared(monkeypatch, module, {}, callables={
        'testing_farm_request': lambda: MagicMock(id='request-id'),
        'artifacts_location': lambda path: 'https://artifacts.example.com/{}'.format(path),
        'hide_secrets': mock_hide_secrets,
    })

    mock_command_init = _patch_transfer(monkeypatch, module, lambda: str(tmp_path))

    module.execute()

    # Exactly one batched invocation, carrying the three batchable entries.
    batched = _batched_rsync_calls(mock_command_init)
    assert len(batched) == 1
    assert batched[0] == [
        'rsync', '--rsync-option', '--timeout=10',
        '--files-from={}/files-from.txt'.format(tmp_path), '--from0', '--relative',
        '--ignore-missing-args', '--no-implied-dirs',
        '{}/tree/'.format(tmp_path),
        'https://artifacts.example.com:/artifacts-root/request-id/',
    ]

    # The list contents are invisible to the argv assertion, assert them directly. Sorted, so the
    # non-alphabetical order in the asset is normalised.
    assert (tmp_path / 'files-from.txt').read_bytes() == BATCH_LIST

    # The non-batchable entries keep their per-file invocations, unchanged.
    per_file = [argv for argv in _rsync_calls(mock_command_init) if argv not in batched]
    assert per_file == [
        ['rsync', '--rsync-option', '--timeout=10', '--chmod=666', '{}/batch-source-permissions'.format(tmp_path),
         'https://artifacts.example.com:/artifacts-root/request-id/batch-source-permissions'],
        ['rsync', '--rsync-option', '--timeout=10', '--recursive', '{}/dir-archive-source'.format(tmp_path),
         'https://artifacts.example.com:/artifacts-root/request-id/dir-archive-source'],
        ['rsync', '--rsync-option', '--timeout=10', '{}/batch-source-verify'.format(tmp_path),
         'https://artifacts.example.com:/artifacts-root/request-id/batch-source-verify'],
    ]

    # `--no-implied-dirs` lets rsync create the parents, so the batch adds no `mkdir -p` round trips
    # beyond the request root.
    assert _mkdir_calls(mock_command_init) == [
        ['ssh', 'https://artifacts.example.com', 'mkdir', '-p', '/artifacts-root/request-id'],
    ]

    # One pass over the staged tree rather than one per file.
    mock_hide_secrets.assert_any_call(search_path='{}/tree'.format(tmp_path))
    assert mock_hide_secrets.call_args_list.count(
        call(search_path='{}/tree'.format(tmp_path))
    ) == 1


@pytest.mark.parametrize('mode, destination', [
    ('daemon', 'rsync://artifacts-rsync.example.com/request-id/'),
    ('local', '/artifacts-root/request-id/'),
])
def test_batched_archiving_destination(monkeypatch, batched_module, tmp_path, mode, destination):
    module = batched_module
    module._config['archive-mode'] = mode

    mock_command_init = _patch_transfer(monkeypatch, module, lambda: str(tmp_path))

    module.execute()

    batched = _batched_rsync_calls(mock_command_init)
    assert len(batched) == 1
    assert batched[0][-1] == destination
    assert (tmp_path / 'files-from.txt').read_bytes() == BATCH_LIST


def test_batched_archiving_skips_s3(monkeypatch, batched_module, tmp_path):
    module = batched_module
    module._config['archive-mode'] = 's3'

    mock_command_init = _patch_transfer(monkeypatch, module, lambda: str(tmp_path))

    module.execute()

    # S3 does not go through rsync at all, batching must not touch it.
    assert _batched_rsync_calls(mock_command_init) == []
    assert not (tmp_path / 'files-from.txt').exists()
    assert [c.args[0][:2] for c in mock_command_init.call_args_list if c.args] == [['aws', 's3']] * 7


def test_batched_archiving_single_file_not_batched(monkeypatch, module, tmp_path):
    # The default asset yields no multi-file batch, so nothing may be batched even with the flag on.
    module._config['enable-batched-archiving'] = 'yes'
    module._config['enable-parallel-archiving'] = False

    mock_command_init = _patch_transfer(monkeypatch, module, lambda: str(tmp_path))

    module.execute()

    assert _batched_rsync_calls(mock_command_init) == []
    assert not (tmp_path / 'files-from.txt').exists()


def test_batched_archiving_fallback(monkeypatch, batched_module, tmp_path, log):
    module = batched_module

    mock_command_init = _patch_transfer(monkeypatch, module, lambda: str(tmp_path))

    # Fail only the batched invocation, so the fallback has something to fall back to.
    def _mock_run(*args, **kwargs):
        argv = mock_command_init.call_args.args[0]
        if any(str(arg).startswith('--files-from=') for arg in argv):
            raise gluetool.GlueCommandError(argv, MagicMock(exit_code=1, stdout='', stderr=''))
        return 'Ok'

    monkeypatch.setattr(gluetool.utils.Command, 'run', _mock_run)

    module.execute()

    batched = _batched_rsync_calls(mock_command_init)
    assert batched

    # Every batched source is retried on the per-file path, on top of the three entries which were
    # never batchable in the first place. The retries reuse the staged, already redacted copies.
    per_file = [argv for argv in _rsync_calls(mock_command_init) if argv not in batched]
    assert len(per_file) == 3 + 4
    assert ['rsync', '--rsync-option', '--timeout=10', '{}/tree/batch-relative/nested-3'.format(tmp_path),
            'https://artifacts.example.com:/artifacts-root/request-id/batch-relative/nested-3'] in per_file

    # The message carries the underlying error, so match on a substring rather than the whole line.
    assert any(
        record.levelno == logging.WARNING
        and 'Batched rsync using ssh failed, falling back to per-file archiving' in record.message
        for record in log.records
    )


@pytest.mark.parametrize('exit_code', [23, 24])
def test_batched_archiving_tolerates_partial(monkeypatch, batched_module, tmp_path, exit_code):
    module = batched_module

    mock_command_init = _patch_transfer(monkeypatch, module, lambda: str(tmp_path))

    def _mock_run(*args, **kwargs):
        argv = mock_command_init.call_args.args[0]
        if any(str(arg).startswith('--files-from=') for arg in argv):
            raise gluetool.GlueCommandError(argv, MagicMock(exit_code=exit_code, stdout='', stderr=''))
        return 'Ok'

    monkeypatch.setattr(gluetool.utils.Command, 'run', _mock_run)

    module.execute()

    # Tolerated: a single attempt, no retry and no per-file fallback.
    assert len(_batched_rsync_calls(mock_command_init)) == 1

    fallback = [
        argv for argv in _rsync_calls(mock_command_init)
        if not any(str(arg).startswith('--files-from=') for arg in argv)
        and any('batch-source-1' in str(arg) or 'nested-3' in str(arg) for arg in argv)
    ]
    assert fallback == []


def test_batched_archiving_copy_failure(monkeypatch, batched_module, tmp_path):
    module = batched_module

    mock_command_init = _patch_transfer(monkeypatch, module, lambda: str(tmp_path))

    def _mock_copy2(source, target, **kwargs):
        if 'batch-source-1' in source:
            raise FileNotFoundError(source)

    monkeypatch.setattr(shutil, 'copy2', _mock_copy2)

    module.execute()

    # The file which could not be staged is dropped, the rest still transfers.
    assert (tmp_path / 'files-from.txt').read_bytes() == (
        b'archive-excludes/exclude-2\x00batch-relative/nested-3\x00batch-source-2\x00'
    )
    assert len(_batched_rsync_calls(mock_command_init)) == 1


def test_batched_archiving_exclude(monkeypatch, batched_module, tmp_path):
    module = batched_module
    module._config['batch-exclude'] = '*nested-3'

    mock_command_init = _patch_transfer(monkeypatch, module, lambda: str(tmp_path))

    module.execute()

    assert (tmp_path / 'files-from.txt').read_bytes() == (
        b'archive-excludes/exclude-2\x00batch-source-1\x00batch-source-2\x00'
    )
    assert len(_batched_rsync_calls(mock_command_init)) == 1

    # Kept out of the batch, not out of the archive.
    assert ['rsync', '--rsync-option', '--timeout=10', '{}/nested-3'.format(tmp_path),
            'https://artifacts.example.com:/artifacts-root/request-id/batch-relative/nested-3'] \
        in _rsync_calls(mock_command_init)


def test_batched_archiving_exclude_fallback(monkeypatch, batched_module, tmp_path):
    module = batched_module
    module._config['batch-exclude'] = '*nested-3'

    mock_command_init = _patch_transfer(monkeypatch, module, lambda: str(tmp_path))

    def _mock_run(*args, **kwargs):
        argv = mock_command_init.call_args.args[0]
        if any(str(arg).startswith('--files-from=') for arg in argv):
            raise gluetool.GlueCommandError(argv, MagicMock(exit_code=1, stdout='', stderr=''))
        return 'Ok'

    monkeypatch.setattr(gluetool.utils.Command, 'run', _mock_run)

    module.execute()

    # A failed batch must not change what a batch-exclude pattern means: the file is archived exactly
    # once, on its own, whether the batch succeeds or not.
    destinations = [argv[-1] for argv in _rsync_calls(mock_command_init)]
    assert destinations.count('https://artifacts.example.com:/artifacts-root/request-id/batch-relative/nested-3') == 1


def test_batched_archiving_max_files(monkeypatch, batched_module, tmp_path):
    module = batched_module
    module._config['batch-max-files'] = 2

    mock_command_init = _patch_transfer(monkeypatch, module, lambda: str(tmp_path))

    module.execute()

    # Four batchable files, chunked into two batches of two.
    assert len(_batched_rsync_calls(mock_command_init)) == 2


def test_batched_archiving_cancelled(monkeypatch, batched_module, tmp_path):
    module = batched_module

    mock_command_init = _patch_transfer(monkeypatch, module, lambda: str(tmp_path))

    timer = MagicMock()
    timer.finished.is_set.return_value = True
    module._archive_timer = timer

    module.archive_stage('progress')

    assert _batched_rsync_calls(mock_command_init) == []


@pytest.mark.parametrize('enabled', ['no', 'yes'])
def test_batched_archiving_equivalence(monkeypatch, module, tmp_path, enabled):
    """
    The default asset produces no multi-file batch, so the flag must not change a single argv.
    """

    module._config['enable-batched-archiving'] = enabled
    module._config['enable-parallel-archiving'] = False

    mock_command_init = _patch_transfer(monkeypatch, module, lambda: '/tmp/dir')

    module.execute()
    module.destroy()

    assert _rsync_calls(mock_command_init) == [
        ['rsync', '--rsync-option', '--timeout=10', '/tmp/dir/archive-source-execute',
         'https://artifacts.example.com:/artifacts-root/request-id/archive-source-execute'],
        ['rsync', '--rsync-option', '--timeout=10', '/tmp/dir/env-archive-source2',
         'https://artifacts.example.com:/artifacts-root/request-id/env-archive-source2'],
        ['rsync', '--rsync-option', '--timeout=10', '/archive-source',
         'https://artifacts.example.com:/artifacts-root/request-id/dest'],
        ['rsync', '--rsync-option', '--timeout=10', '/archive-source',
         'https://artifacts.example.com:/artifacts-root/request-id/'],
        ['rsync', '--rsync-option', '--timeout=10', '--chmod=666', '/archive-source',
         'https://artifacts.example.com:/artifacts-root/request-id/dest'],
        ['rsync', '--rsync-option', '--timeout=10', '--recursive', '/dir-archive-source',
         'https://artifacts.example.com:/artifacts-root/request-id/'],
        ['rsync', '--rsync-option', '--timeout=10', '/dir-archive-source/1',
         'https://artifacts.example.com:/artifacts-root/request-id/dir-archive-source'],
        ['rsync', '--rsync-option', '--timeout=10', '/dir-archive-source/2',
         'https://artifacts.example.com:/artifacts-root/request-id/dir-archive-source'],
        ['rsync', '--rsync-option', '--timeout=10', '/dir-archive-source/3',
         'https://artifacts.example.com:/artifacts-root/request-id/dir-archive-source'],
        ['rsync', '--rsync-option', '--timeout=10', '/archive-excludes/exclude-2',
         'https://artifacts.example.com:/artifacts-root/request-id/archive-excludes'],
        ['rsync', '--rsync-option', '--timeout=10', '--chmod=666', '/env-archive-source',
         'https://artifacts.example.com:/artifacts-root/request-id/env-dest'],
    ]


def test_batched_archiving_deduplicates(monkeypatch, batched_module, tmp_path):
    # Two map entries globbing the same file must stage and list it once.
    def _dup_glob(path, recursive=False):
        if 'batch-source-1' in path or 'batch-source-2' in path:
            return ['/batch-source-1', '/batch-source-1']

        return _mock_glob(path, recursive=recursive)

    mock_command_init = _patch_transfer(monkeypatch, batched_module, lambda: str(tmp_path))
    monkeypatch.setattr(gluetool_modules_framework.helpers.archive, 'glob', _dup_glob)

    batched_module.execute()

    assert (tmp_path / 'files-from.txt').read_bytes() == (
        b'archive-excludes/exclude-2\x00batch-relative/nested-3\x00batch-source-1\x00'
    )
    assert len(_batched_rsync_calls(mock_command_init)) == 1


def test_batch_list_survives_newline_in_path(module, tmp_path):
    # Text mode would translate the newline and split the entry in two.
    relpaths = ['work-1/od\nd/output.txt', 'work-1/plain.txt']

    list_file = module.write_batch_list(str(tmp_path), relpaths)

    assert open(list_file, 'rb').read() == b'work-1/od\nd/output.txt\x00work-1/plain.txt\x00'
    # Splitting on NUL, as --from0 does, recovers both entries intact.
    assert open(list_file, 'rb').read().split(b'\0')[:-1] == [
        b'work-1/od\nd/output.txt', b'work-1/plain.txt'
    ]


@pytest.mark.parametrize('source, batchable', [
    ('../../outside.log', False),
    ('..', False),
    ('work-1/../../outside.log', False),
    ('work-1/../inside.log', True),
    ('/abs/../inside.log', True),
])
def test_batched_archiving_parent_relative_not_batchable(batched_module, source, batchable):
    # A source escaping the working directory would be staged outside of the batch tree, it stays on
    # the per-file path.
    assert batched_module.is_batchable('execute', {}, source) is batchable


def test_prepare_batch_tree_stays_inside(monkeypatch, batched_module, tmp_path):
    batch_root = tmp_path / 'batch'
    batch_root.mkdir()

    workdir = tmp_path / 'work' / 'a' / 'b'
    workdir.mkdir(parents=True)
    monkeypatch.chdir(workdir)

    # `../../outside.log` from `batch/tree` is `tmp_path/outside.log`, an unrelated file.
    (tmp_path / 'work' / 'outside.log').write_text('source')
    (tmp_path / 'outside.log').write_text('victim')

    # A symlink inside the tree, pointing out of it, must not redirect a later copy either.
    elsewhere = tmp_path / 'elsewhere'
    elsewhere.mkdir()
    (batch_root / 'tree').mkdir()
    (batch_root / 'tree' / 'link').symlink_to(elsewhere)
    (workdir / 'link').mkdir()
    (workdir / 'link' / 'file.log').write_text('source')

    (workdir / 'inside.log').write_text('inside')

    tree_root, staged, fallback = batched_module.prepare_batch_tree(
        str(batch_root), [(source, {}) for source in ['../../outside.log', 'link/file.log', 'inside.log']]
    )

    assert list(staged) == ['inside.log']
    assert fallback == [('../../outside.log', {}), ('link/file.log', {})]
    assert (tmp_path / 'outside.log').read_text() == 'victim'
    assert list(elsewhere.iterdir()) == []
    assert (batch_root / 'tree' / 'inside.log').read_text() == 'inside'


def test_batched_archiving_redaction_failure(monkeypatch, batched_module, tmp_path, log):
    module = batched_module

    def _hide_secrets(search_path, cache_path=None, source_stats=None):
        # Fail the redaction of the whole batch tree, and of one file on the per-file path.
        if search_path == '{}/tree'.format(tmp_path) or 'batch-source-1' in search_path:
            raise gluetool.GlueError('redaction failed')

    patch_shared(monkeypatch, module, {}, callables={
        'testing_farm_request': lambda: MagicMock(id='request-id'),
        'artifacts_location': lambda path: 'https://artifacts.example.com/{}'.format(path),
        'hide_secrets': _hide_secrets,
    })

    mock_command_init = _patch_transfer(monkeypatch, module, lambda: str(tmp_path))

    # Must not raise out of the stage.
    module.execute()

    # The batch whose redaction failed never reached rsync.
    assert _batched_rsync_calls(mock_command_init) == []

    # Every batched file went through the per-file path instead, where only the file whose own
    # redaction failed is missing.
    transferred = [argv[-1] for argv in _rsync_calls(mock_command_init)]
    assert 'https://artifacts.example.com:/artifacts-root/request-id/batch-source-1' not in transferred
    for destination in ['batch-source-2', 'batch-relative/nested-3', 'archive-excludes/exclude-2']:
        assert 'https://artifacts.example.com:/artifacts-root/request-id/{}'.format(destination) in transferred

    assert any(
        record.levelno == logging.WARNING
        and 'Preparing batched archiving failed, falling back to per-file archiving' in record.message
        for record in log.records
    )
    assert any(
        record.levelno == logging.ERROR and 'Failed to sync /batch-source-1' in record.message
        for record in log.records
    )


def test_rsync_filter_options(module):
    module._config['rsync-options'] = [
        '--links', '--exclude=work-*/**/tree/', '--include', 'tests.yaml', '-C', '--filter=- *.tmp',
        '-f', '- *.bak', '-f- *.old', '--times',
    ]

    assert module.rsync_filter_options == [
        '--exclude=work-*/**/tree/', '--include', 'tests.yaml', '-C', '--filter=- *.tmp',
        '-f', '- *.bak', '-f- *.old',
    ]
    assert module.rsync_transfer_options == ['--links', '--times', '--timeout=10']


# The production `rsync-options`, see `citool-config/config/archive` in the infrastructure repository,
# plus a rule which matches a file name, so the test also proves the batch still applies such rules.
PRODUCTION_RSYNC_OPTIONS = [
    '--links', '--times', '--verbose', '--compress', '--checksum',
    '--exclude=work-*/**/tree/',
    '--include=work-*/**/discover/tests.yaml',
    '--exclude=work-*/**/discover/**',
    '--exclude=*.tmp',
]

REAL_RSYNC_TREE = {
    'pipeline.log': 'pipeline',
    'work-1/plan/discover/output.txt': 'discover',
    'work-1/plan/discover/tests.yaml': 'tests',
    'work-1/plan/execute/data/guest/default-0/test-1/output.txt': 'execute',
    'work-1/plan/tree/output.txt': 'tree',
    'work-1/plan/execute/output.tmp': 'excluded by name',
}


def _archived_files(root):
    return {
        os.path.relpath(os.path.join(dirpath, name), root): open(os.path.join(dirpath, name)).read()
        for dirpath, _, names in os.walk(root)
        for name in names
    }


@pytest.mark.skipif(shutil.which('rsync') is None, reason='requires rsync')
@pytest.mark.parametrize('enabled', ['no', 'yes'])
@pytest.mark.parametrize('rsync_options, excluded_suffix', [
    (PRODUCTION_RSYNC_OPTIONS, '.tmp'),
    # Flattening the batched paths would also let the `output.txt` files overwrite each other.
    (PRODUCTION_RSYNC_OPTIONS + ['--no-relative'], '.tmp'),
    # `!` clears every rule before it, the path based exclude after it still matches nothing by name.
    (['--links', '--times', '--exclude=*.tmp', '--filter=!', '--exclude=work-*/**/discover/**'], None),
], ids=['production', 'no-relative', 'filter-clear'])
def test_batched_archiving_real_rsync_filters(
    monkeypatch, batched_module, tmp_path, enabled, rsync_options, excluded_suffix
):
    """
    With a real rsync and the given rules, batching must archive exactly the files the per-file path
    archives. The per-file path matches the rules against the file name only, so the path based rules
    never exclude anything there, while `*.tmp` does.
    """

    module = batched_module

    source_root = tmp_path / 'source'
    for relpath, content in REAL_RSYNC_TREE.items():
        (source_root / relpath).parent.mkdir(parents=True, exist_ok=True)
        (source_root / relpath).write_text(content)

    map_file = tmp_path / 'map.yaml'
    map_file.write_text(
        'execute:\n'
        '  - source: "*.log"\n'
        '  - source: "work-*/**/output.txt"\n'
        '  - source: "work-*/**/tests.yaml"\n'
        '  - source: "work-*/**/*.tmp"\n'
    )

    module._config['source-destination-map'] = str(map_file)
    module._config['archive-mode'] = 'local'
    module._config['artifacts-local-root'] = str(tmp_path / 'artifacts')
    module._config['rsync-options'] = rsync_options
    module._config['enable-batched-archiving'] = enabled

    commands = []
    original_command_init = gluetool.utils.Command.__init__

    def _command_init(self, executable, *args, **kwargs):
        commands.append(executable)
        original_command_init(self, executable, *args, **kwargs)

    monkeypatch.setattr(gluetool.utils.Command, '__init__', _command_init)
    monkeypatch.chdir(source_root)

    module.execute()

    expected = {
        relpath: content for relpath, content in REAL_RSYNC_TREE.items()
        if excluded_suffix is None or not relpath.endswith(excluded_suffix)
    }

    assert _archived_files(str(tmp_path / 'artifacts' / 'request-id')) == expected

    batched = [argv for argv in commands if any(arg.startswith('--files-from=') for arg in argv)]
    # The filter dry run, and the transfer itself.
    assert len(batched) == (2 if enabled == 'yes' else 0)


@pytest.mark.skipif(shutil.which('rsync') is None, reason='requires rsync')
def test_rsync_filter_names_non_ascii(monkeypatch, module, tmp_path):
    # Under a non-UTF-8 locale rsync escapes non-ASCII bytes in `%n`, unless told otherwise.
    monkeypatch.setenv('LC_ALL', 'C')
    module._config['rsync-options'] = '--exclude=*.tmp'

    assert module.rsync_filter_names(
        str(tmp_path / 'filter'), ['plain.txt', 'v\u00fdstup.txt', 'drop.tmp']
    ) == ['plain.txt', 'v\u00fdstup.txt']


def test_prepare_batch_tree_last_source_wins(monkeypatch, batched_module, tmp_path):
    # `/<tmp>/example.log` and `<tmp>/example.log` read different files, but share a destination. Per
    # file, the source globbed last overwrites the other one, a batch must stage that one.
    absolute = tmp_path / 'example.log'
    absolute.write_text('first')

    workdir = tmp_path / 'cwd'
    relative = Path(str(absolute).lstrip('/'))
    (workdir / relative).parent.mkdir(parents=True)
    (workdir / relative).write_text('second')
    monkeypatch.chdir(workdir)

    batch_root = tmp_path / 'batch'
    batch_root.mkdir()

    tree_root, staged, fallback = batched_module.prepare_batch_tree(
        str(batch_root), [(str(absolute), {}), (str(relative), {})]
    )

    assert staged == {str(relative): (str(relative), {})}
    assert fallback == []
    assert (Path(tree_root) / relative).read_text() == 'second'


def test_batched_archiving_s3(monkeypatch, batched_module, tmp_path):
    module = batched_module
    module._config['archive-mode'] = 'ssh,s3'

    mock_hide_secrets = MagicMock()
    patch_shared(monkeypatch, module, {}, callables={
        'testing_farm_request': lambda: MagicMock(id='request-id'),
        'artifacts_location': lambda path: 'https://artifacts.example.com/{}'.format(path),
        'hide_secrets': mock_hide_secrets,
    })

    mock_command_init = _patch_transfer(monkeypatch, module, lambda: str(tmp_path))

    module.execute()

    # One batch for the rsync mode, and the same staged, redacted files uploaded one by one to S3.
    assert len(_batched_rsync_calls(mock_command_init)) == 1
    assert mock_hide_secrets.call_args_list.count(call(search_path='{}/tree'.format(tmp_path))) == 1

    aws = [c.args[0] for c in mock_command_init.call_args_list if c.args and c.args[0][:2] == ['aws', 's3']]
    for relpath in ['archive-excludes/exclude-2', 'batch-relative/nested-3', 'batch-source-1', 'batch-source-2']:
        assert ['aws', 's3', 'cp', '--aws-option', '{}/tree/{}'.format(tmp_path, relpath),
                's3://aws-s3-bucket/artifacts-root/request-id/{}'.format(relpath)] in aws


def test_batch_chunks_max_size(module, tmp_path):
    module._config['batch-max-size'] = 1

    sources = []
    for name in ['a', 'b', 'c']:
        (tmp_path / name).write_bytes(b'x' * 400 * 1024)
        sources.append((str(tmp_path / name), {}))

    # 400 KiB each, two of them fit into 1 MiB, the third does not.
    assert module.batch_chunks(sources) == [sources[:2], sources[2:]]

    module._config['batch-max-size'] = 0
    module._config['batch-max-files'] = 0

    assert module.batch_chunks(sources) == [sources]


@pytest.mark.parametrize('archive_mode', ['ssh', 's3'])
@pytest.mark.parametrize('stage, source_copy, cached', [
    # A copy is redacted on behalf of the original it was taken from, so that hide-secrets can
    # recognise the original's unchanged files the next time the same source is copied.
    ('progress', False, True),
    ('execute', False, True),
    ('destroy', True, True),
    ('destroy', False, False),
])
def test_hide_secrets_cache_path(monkeypatch, module, tmp_path, archive_mode, stage, source_copy, cached):
    module._config['archive-mode'] = archive_mode
    module._request_id = 'request-id'
    source = tmp_path / 'archive-source'
    source.write_text('secret')

    mock_hide_secrets = MagicMock()

    patch_shared(monkeypatch, module, {}, callables={
        'hide_secrets': mock_hide_secrets,
    })
    monkeypatch.setattr(module, 'run_rsync', MagicMock())
    monkeypatch.setattr(module, 'run_aws', MagicMock())
    monkeypatch.setattr(module, 'source_destination_map', lambda: {
        stage: [{'source': str(source), 'destination': 'dest', 'verify': False}]
    })

    module.archive_stage(stage, source_copy=source_copy)

    mock_hide_secrets.assert_called_once()
    if cached:
        assert mock_hide_secrets.call_args.kwargs['cache_path'] == str(source)
        assert mock_hide_secrets.call_args.kwargs['search_path'] != str(source)
        # The source was just written, so it is not settled yet and nothing vouches for its copy.
        assert mock_hide_secrets.call_args.kwargs['source_stats'] == {}
    else:
        assert mock_hide_secrets.call_args.kwargs == {'search_path': str(source)}


@pytest.fixture(name='settled')
def fixture_settled(monkeypatch):
    # Files a test has just written count as settled, so that hide-secrets caches them at all.
    monkeypatch.setattr(gluetool_modules_framework.libs.file_stat, 'CACHE_SETTLE_TIME', 0)


def _rewrite_during_copy(path, contents):
    """
    Rewrite `path` with `contents`, of the same size, and advance its mtime, right after its data
    is copied and before its metadata is.
    """
    real_copystat = shutil.copystat

    def _copystat(src, dst, *args, **kwargs):
        if src == path:
            stat_result = os.stat(path)

            with open(path, 'w') as f:
                f.write(contents)

            os.utime(path, ns=(stat_result.st_atime_ns, stat_result.st_mtime_ns + 1000000000))

        return real_copystat(src, dst, *args, **kwargs)

    return patch.object(shutil, 'copystat', side_effect=_copystat)


def test_prepare_source_copy_source_stats(module, settled):
    with tempfile.TemporaryDirectory() as tmpdir:
        original = os.path.join(tmpdir, 'work-dir')
        os.makedirs(os.path.join(original, 'sub'))

        quiet = os.path.join(original, 'sub', 'quiet.log')
        with open(quiet, 'w') as f:
            f.write('quiet\n')

        live = os.path.join(original, 'live.log')
        with open(live, 'w') as f:
            f.write('public\n')

        os.symlink('live.log', os.path.join(original, 'link.log'))

        with _rewrite_during_copy(live, 'secret\n'):
            source, original_source, source_stats = module.prepare_source_copy(original + '/')

        try:
            assert original_source == original + '/'

            # The copy of `live.log` holds bytes the original no longer has, so it gets no stat.
            assert source_stats == {quiet: gluetool_modules_framework.libs.file_stat.settled_file_stat(quiet)}

            with open(os.path.join(source, 'live.log')) as f:
                assert f.read() == 'public\n'

        finally:
            module.delete_source_copy(source)


def test_prepare_source_copy_skips_unsettled_files(module):
    # A write in the same clock tick as the previous one would not change the stat.
    with tempfile.TemporaryDirectory() as tmpdir:
        original = os.path.join(tmpdir, 'fresh.log')
        with open(original, 'w') as f:
            f.write('just written\n')

        source, _, source_stats = module.prepare_source_copy(original)

        try:
            assert source_stats == {}

        finally:
            module.delete_source_copy(source)


@pytest.mark.parametrize('archive_mode', ['ssh', 's3'])
def test_source_changing_while_copied_is_redacted_next_tick(monkeypatch, module, settled, archive_mode):
    # The original changes between `shutil.copy2` copying its data and its metadata. The first
    # copy then holds the old clean bytes with the new mtime. If hide-secrets remembered that
    # as clean, it would skip the next copy, which holds the secret with the same stat.
    module._config['archive-mode'] = archive_mode

    _, hide_secrets = create_module(HideSecrets)
    hide_secrets._config['implementation'] = 'stream'
    hide_secrets._config['retry-tick'] = 1
    hide_secrets._config['retry-timeout'] = 5
    hide_secrets.add_secrets('SECRET')

    patch_shared(monkeypatch, module, {}, callables={
        'hide_secrets': hide_secrets.hide_secrets,
    })

    uploads = []

    def _upload(cmd, logger=None):
        uploads.append(cmd)

    def _run(*args, **kwargs):
        with open(uploads[-1][-2]) as f:
            uploads[-1] = f.read()

    monkeypatch.setattr(gluetool.utils.Command, '__init__', lambda self, cmd, logger=None: _upload(cmd))
    monkeypatch.setattr(gluetool.utils.Command, 'run', _run)

    module._request_id = 'request-id'

    with tempfile.TemporaryDirectory() as tmpdir:
        original = os.path.join(tmpdir, 'console.log')
        with open(original, 'w') as f:
            f.write('CLEAN!')

        monkeypatch.setattr(module, 'source_destination_map', lambda: {
            'progress': [{'source': original, 'destination': '', 'verify': False}]
        })

        with _rewrite_during_copy(original, 'SECRET'):
            module.archive_stage('progress')

        module.archive_stage('progress')
        module.archive_stage('progress')

    assert uploads == ['CLEAN!', 'hidden', 'hidden']


@pytest.mark.parametrize('archive_mode', ['ssh', 's3'])
def test_directory_swap_while_copied_is_redacted_next_tick(monkeypatch, module, settled, archive_mode):
    # Renaming the parent directories leaves the stat of the file inside them as it was. A swap
    # around the open lets the copy read another file, whose clean bytes must not vouch for the
    # original the next time it is copied.
    module._config['archive-mode'] = archive_mode

    _, hide_secrets = create_module(HideSecrets)
    hide_secrets._config['implementation'] = 'stream'
    hide_secrets._config['retry-tick'] = 1
    hide_secrets._config['retry-timeout'] = 5
    hide_secrets.add_secrets('SECRET')

    patch_shared(monkeypatch, module, {}, callables={
        'hide_secrets': hide_secrets.hide_secrets,
    })

    uploads = []

    def _upload(cmd, logger=None):
        uploads.append(cmd)

    def _run(*args, **kwargs):
        with open(uploads[-1][-2]) as f:
            uploads[-1] = f.read()

    monkeypatch.setattr(gluetool.utils.Command, '__init__', lambda self, cmd, logger=None: _upload(cmd))
    monkeypatch.setattr(gluetool.utils.Command, 'run', _run)

    module._request_id = 'request-id'

    with tempfile.TemporaryDirectory() as tmpdir:
        current = os.path.join(tmpdir, 'current')
        aside = os.path.join(tmpdir, 'aside')
        replacement = os.path.join(tmpdir, 'replacement')
        original = os.path.join(current, 'console.log')

        for directory, contents in ((current, 'SECRET'), (replacement, 'CLEAN!')):
            os.mkdir(directory)

            with open(os.path.join(directory, 'console.log'), 'w') as f:
                f.write(contents)

        def _swapping(real_open):
            def _open(path, *args, **kwargs):
                if path != original:
                    return real_open(path, *args, **kwargs)

                os.rename(current, aside)
                os.rename(replacement, current)

                try:
                    return real_open(path, *args, **kwargs)

                finally:
                    os.rename(current, replacement)
                    os.rename(aside, current)

            return _open

        monkeypatch.setattr(module, 'source_destination_map', lambda: {
            'progress': [{'source': original, 'destination': '', 'verify': False}]
        })

        # Whichever way the copy opens the original, it gets the replacement.
        with patch.object(os, 'open', side_effect=_swapping(os.open)), \
                patch('builtins.open', side_effect=_swapping(open)):
            module.archive_stage('progress')

        module.archive_stage('progress')

    assert uploads == ['CLEAN!', 'hidden']


def _read_tree_bytes(root):
    return {
        str(path.relative_to(root)): path.read_bytes()
        for path in Path(root).rglob('*') if path.is_file() and not path.is_symlink()
    }


@pytest.fixture(name='compression_workspace')
def fixture_compression_workspace(module, monkeypatch, tmp_path):
    workspace = tmp_path / 'workspace'
    workspace.mkdir()
    monkeypatch.chdir(workspace)
    source = Path('work-1')
    source.mkdir()
    published = tmp_path / 'published' / 'request-id'
    published.mkdir(parents=True)
    module._request_id = 'request-id'
    module._config['archive-mode'] = 'local'
    module._config['artifacts-local-root'] = str(published.parent)
    module._config['rsync-options'] = '--archive'
    module._config['compress-files-with-suffixes'] = '.log'
    _, hide_secrets = create_module(HideSecrets)
    hide_secrets._config['implementation'] = 'stream'
    hide_secrets._config['retry-tick'] = 1
    hide_secrets._config['retry-timeout'] = 5
    hide_secrets.add_secrets('TOKEN')
    patch_shared(monkeypatch, module, {'test_schedule': None, 'generate_results': None}, callables={
        'hide_secrets': hide_secrets.hide_secrets,
    })
    return source, published, hide_secrets


@pytest.mark.parametrize('args, expected', [
    ([], []),
    (['--compress-files-with-suffixes', '.log, .txt'], ['.log', '.txt']),
    (['--compress-files-with-suffixes', '.log,.txt', '--compress-files-with-suffixes', '.txt'], ['.log', '.txt']),
])
def test_compress_file_suffixes_cli(module, args, expected):
    module.parse_args(args)

    assert module.compress_file_suffixes == expected


@pytest.mark.parametrize('entry, source, expected', [
    ({'compression': False}, 'app.log', False),
    ({'compression': 'false'}, 'app.log', False),
    ({'compression': True}, 'data.bin', True),
    ({'compression': 'true'}, 'data.bin', True),
    ({'compression': None}, 'app.log', True),
    ({}, 'app.log', True),
    ({'compression': ''}, 'app.log', True),
    ({}, 'app.log.gz', False),
    ({}, 'app.LOG', False),
    ({}, '.log', False),
])
def test_should_compress_file_precedence(module, entry, source, expected):
    module._config['compress-files-with-suffixes'] = '.log,.yaml'

    assert module.should_compress_file(entry, source) is expected


@pytest.mark.parametrize('suffix', ['', '/', '///'])
def test_directory_compression_skips_symlink_roots(module, tmp_path, suffix):
    target = tmp_path / 'target'
    target.mkdir()
    link = tmp_path / 'link'
    link.symlink_to(target, target_is_directory=True)
    module._config['compress-files-with-suffixes'] = '.log'
    assert not module.should_compress_directory({}, str(link) + suffix)


@pytest.mark.skipif(shutil.which('rsync') is None, reason='requires rsync')
@pytest.mark.parametrize('stage', ['progress', 'destroy'])
@pytest.mark.parametrize('source_arg', ['work-1', 'work-1/'])
@pytest.mark.parametrize('compression', [None, False])
@pytest.mark.parametrize('filters', [[], ['--exclude=*.tmp', '--exclude=*.gz']])
def test_suffix_directory_compression(
    module, compression_workspace, stage, source_arg, compression, filters
):
    source, published, _ = compression_workspace
    (source / 'nested').mkdir()
    names = ['nested/app.log', 'data.bin', '.log', 'UPPER.LOG', 'skip.tmp']
    for name in names:
        (source / name).write_text('TOKEN')
    (source / 'link.log').symlink_to('nested/app.log')
    module._config['rsync-options'] = ['--archive'] + filters

    module.archive_source(stage, {'source': source_arg, 'compression': compression}, source_arg)

    archived = _read_tree_bytes(published / source)
    log_name = 'nested/app.log.gz' if compression is None else 'nested/app.log'
    expected = {log_name, 'data.bin', '.log', 'UPPER.LOG'} | (set() if filters else {'skip.tmp'})
    assert set(archived) == expected
    if compression is None:
        assert gzip.decompress(archived.pop(log_name)) == b'hidden'
    assert all(contents == b'hidden' for contents in archived.values())
    assert (published / source / 'link.log').is_symlink()
    original = b'TOKEN' if compression is None or stage == 'progress' else b'hidden'
    assert _read_tree_bytes(source) == dict.fromkeys(names, original)


@pytest.mark.skipif(shutil.which('rsync') is None, reason='requires rsync')
def test_directory_compression_single_file_failure(module, monkeypatch, compression_workspace):
    source, published, _ = compression_workspace
    (source / 'fail.log').write_text('TOKEN fail')

    def flaky_compress(path):
        Path(path + '.gz').write_bytes(b'partial-corrupt-gzip')
        raise OSError('disk full')

    monkeypatch.setattr(module, 'compress_source', flaky_compress)
    module.archive_source('destroy', {'source': str(source)}, str(source))

    assert _read_tree_bytes(published / source) == {'fail.log': b'hidden fail'}
    assert (source / 'fail.log').read_text() == 'TOKEN fail'


@pytest.mark.skipif(shutil.which('rsync') is None, reason='requires rsync')
def test_compressed_files_bypass_batching_and_reprocess_progress(module, monkeypatch, compression_workspace):
    source, published, hide_secrets = compression_workspace
    for name in ['a.log', 'b.bin', 'c.bin']:
        (source / name).write_text('public LATER')
    module._config['enable-batched-archiving'] = True
    monkeypatch.setattr(module, 'source_destination_map', lambda: {'progress': [{'source': str(source / '*')}]})
    batch = MagicMock(wraps=module.run_rsync_batch)
    compress = MagicMock(wraps=module.compress_source)
    monkeypatch.setattr(module, 'run_rsync_batch', batch)
    monkeypatch.setattr(module, 'compress_source', compress)
    for tick, expected in enumerate([b'public LATER', b'public LATER', b'public hidden'], start=1):
        if tick == 3:
            hide_secrets.add_secrets('LATER')
        module.archive_stage('progress')
        assert gzip.decompress((published / source / 'a.log.gz').read_bytes()) == expected
        assert compress.call_count == tick
        assert batch.call_args.args[3] == ['work-1/b.bin', 'work-1/c.bin']
    assert (source / 'a.log').read_text() == 'public LATER'


@pytest.mark.skipif(shutil.which('rsync') is None, reason='requires rsync')
@pytest.mark.parametrize('list_format', ['equals', 'separate', 'null'])
@pytest.mark.parametrize('filters', [[], ['--exclude=*.tmp']])
@pytest.mark.parametrize('source_arg', ['work-1', 'work-1/'])
def test_directory_compression_respects_files_from(
    module, tmp_path, compression_workspace, list_format, filters, source_arg
):
    source, published, _ = compression_workspace
    (source / 'nested').mkdir()
    (source / 'nested/allowed.log').write_text('TOKEN allowed')
    (source / 'private.log').write_text('private')
    allowlist = tmp_path / 'allowlist'
    allowlist.write_bytes(b'nested/allowed.log' + (b'\0' if list_format == 'null' else b'\n'))
    options = ['--files-from', str(allowlist)] if list_format == 'separate' else [f'--files-from={allowlist}']
    if list_format == 'null':
        options.append('--from0')
    module._config['rsync-options'] = ['--archive'] + options + filters

    module.archive_source('destroy', {'source': source_arg, 'destination': 'selected/'}, source_arg)

    archived = _read_tree_bytes(published / 'selected')
    assert set(archived) == {'nested/allowed.log.gz'}
    assert gzip.decompress(archived['nested/allowed.log.gz']) == b'hidden allowed'
    assert (source / 'nested/allowed.log').read_text() == 'TOKEN allowed'

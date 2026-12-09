#!/usr/bin/env python3
#
## @file
# test_submodule.py
#
# Copyright (c) 2026, Intel Corporation. All rights reserved.<BR>
# SPDX-License-Identifier: BSD-2-Clause-Patent
#

from types import SimpleNamespace
from unittest.mock import MagicMock, call, patch

import git
import pytest

from edkrepo.common import git_retry
from edkrepo.common.git_retry import GIT_RETRY_COUNT, GIT_RETRY_DELAY_SECONDS, GIT_RETRY_ERROR_LINES
from project_utils import submodule


@pytest.mark.parametrize('mode', ['all', 'recursive', 'selected'])
@pytest.mark.parametrize('failures', range(GIT_RETRY_COUNT + 1))
def test_update_retries_only_update_command(mode, failures):
    repo = MagicMock()
    selected = [SimpleNamespace(path='dependency', recursive=True)] if mode == 'selected' else None
    sync_cmd = ['git', 'submodule', 'sync']
    update_cmd = ['git', 'submodule', 'update', '--init']
    if mode != 'all':
        sync_cmd.append('--recursive')
        update_cmd.append('--recursive')
    if selected:
        sync_cmd.extend(['--', 'dependency'])
        update_cmd.extend(['--', 'dependency'])
    else:
        update_cmd.append('--filter=tree:0')
    failure = git.GitCommandError(update_cmd, 128, stderr='Could not connect to proxy')
    success = (0, 'Submodule checked out', '')
    repo.git.execute.side_effect = [
        '' if selected else 'tree:0', (0, '', ''),
    ] + [failure] * failures + [success]

    with patch.object(git_retry.time, 'sleep') as sleep, \
         patch.object(submodule.ui_functions, 'print_info_msg') as info, \
         patch.object(submodule.ui_functions, 'display_git_output') as display:
        if failures == GIT_RETRY_COUNT:
            with pytest.raises(git.GitCommandError) as raised:
                submodule._update(repo, selected, verbose=True, recursive=mode == 'recursive')
            assert raised.value is failure
            assert display.call_args_list == [call((0, '', ''), True)]
        else:
            submodule._update(repo, selected, verbose=True, recursive=mode == 'recursive')
            assert display.call_args_list == [call((0, '', ''), True), call(success, True)]

        attempts = min(failures + 1, GIT_RETRY_COUNT)
        assert repo.git.execute.call_args_list == [
            call(['git', 'config', 'remote.origin.partialclonefilter']),
            call(sync_cmd, with_extended_output=True, with_stdout=True),
        ] + [call(update_cmd, with_extended_output=True, with_stdout=True)] * attempts
        assert sleep.call_args_list == [call(GIT_RETRY_DELAY_SECONDS)] * (attempts - 1)
        # Each retry shows why the attempt failed, then the number of the attempt that is about to start
        assert info.call_args_list == [
            message
            for retry_attempt in range(2, attempts + 1)
            for message in (call('Could not connect to proxy', header=False),
                            call(submodule.strings.SUBMOD_UPDATE_RETRY.format(
                                GIT_RETRY_DELAY_SECONDS, retry_attempt, GIT_RETRY_COUNT), header=False))]


@pytest.mark.parametrize('failure', [KeyboardInterrupt(), OSError('process could not start')])
def test_update_retry_preserves_other_exceptions(failure):
    repo = MagicMock()
    repo.git.execute.side_effect = failure
    cmd = ['git', 'submodule', 'update', '--init']

    with patch.object(git_retry.time, 'sleep') as sleep:
        with pytest.raises(type(failure)) as raised:
            submodule._update_with_retry(repo, cmd)
        assert raised.value is failure
        repo.git.execute.assert_called_once_with(cmd, with_extended_output=True, with_stdout=True)
        sleep.assert_not_called()


def test_update_does_not_retry_sync_failure():
    repo = MagicMock()
    failure = git.GitCommandError(['git', 'submodule', 'sync'], 128, stderr='sync failed')
    repo.git.execute.side_effect = ['tree:0', failure]

    with patch.object(git_retry.time, 'sleep') as sleep:
        with pytest.raises(git.GitCommandError) as raised:
            submodule._update(repo)
        assert raised.value is failure
        assert repo.git.execute.call_count == 2
        sleep.assert_not_called()


@pytest.mark.parametrize('stderr', [
    "fatal: Authentication failed for 'https://example.com/dependency.git/'",
    "fatal: remote error: upload-pack: not our ref 0123456789abcdef0123456789abcdef01234567",
    "remote: Repository not found.\nfatal: repository 'https://example.com/dependency.git/' not found",
    'fatal: something git has never said before',
    '',
])
def test_update_does_not_retry_permanent_failure(stderr):
    repo = MagicMock()
    cmd = ['git', 'submodule', 'update', '--init']
    failure = git.GitCommandError(cmd, 128, stderr=stderr)
    repo.git.execute.side_effect = failure

    with patch.object(git_retry.time, 'sleep') as sleep, \
         patch.object(submodule.ui_functions, 'print_info_msg') as info:
        with pytest.raises(git.GitCommandError) as raised:
            submodule._update_with_retry(repo, cmd)
        assert raised.value is failure
        repo.git.execute.assert_called_once_with(cmd, with_extended_output=True, with_stdout=True)
        sleep.assert_not_called()
        info.assert_not_called()


@pytest.mark.parametrize('verbose', [False, True])
def test_update_retry_shows_error_output(verbose):
    repo = MagicMock()
    cmd = ['git', 'submodule', 'update', '--init']
    error_lines = ['noise {}'.format(number) for number in range(GIT_RETRY_ERROR_LINES + 2)]
    error_lines.append('fatal: unable to access x: Could not resolve host: example.com')
    failure = git.GitCommandError(cmd, 128, stderr='\n'.join(error_lines))
    success = (0, 'Submodule checked out', '')
    repo.git.execute.side_effect = [failure, success]

    with patch.object(git_retry.time, 'sleep'), \
         patch.object(submodule.ui_functions, 'print_info_msg') as info:
        assert submodule._update_with_retry(repo, cmd, verbose) == success

    # Only the end of the output is shown unless verbose, and git's own text is shown without GitPython's wrapper
    shown_lines = error_lines if verbose else error_lines[-GIT_RETRY_ERROR_LINES:]
    assert info.call_args_list[0] == call('\n'.join(shown_lines), header=False)
    assert 'stderr:' not in info.call_args_list[0].args[0]


def test_update_retry_budget_is_per_submodule():
    repo = MagicMock()
    submodules = [SimpleNamespace(path='first', recursive=False), SimpleNamespace(path='second', recursive=False)]
    failure_output = 'Could not connect to proxy'
    success = (0, 'Submodule checked out', '')
    execute_results = ['']
    expected_calls = [call(['git', 'config', 'remote.origin.partialclonefilter'])]
    for sub in submodules:
        sync_cmd = ['git', 'submodule', 'sync', '--', sub.path]
        update_cmd = ['git', 'submodule', 'update', '--init', '--', sub.path]
        # Every submodule fails all but its last attempt, so together they fail more times than one budget allows
        execute_results += [(0, '', '')] + [git.GitCommandError(update_cmd, 128, stderr=failure_output)] * (GIT_RETRY_COUNT - 1)
        execute_results.append(success)
        expected_calls.append(call(sync_cmd, with_extended_output=True, with_stdout=True))
        expected_calls += [call(update_cmd, with_extended_output=True, with_stdout=True)] * GIT_RETRY_COUNT
    repo.git.execute.side_effect = execute_results

    with patch.object(git_retry.time, 'sleep') as sleep, \
         patch.object(submodule.ui_functions, 'print_info_msg'), \
         patch.object(submodule.ui_functions, 'display_git_output') as display:
        submodule._update(repo, submodules)

    assert repo.git.execute.call_args_list == expected_calls
    assert sleep.call_args_list == [call(GIT_RETRY_DELAY_SECONDS)] * (GIT_RETRY_COUNT - 1) * len(submodules)
    assert display.call_args_list[-1] == call(success, False)
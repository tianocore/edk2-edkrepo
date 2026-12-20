#!/usr/bin/env python3
#
## @file
# test_common_repo_functions.py
#
# Copyright (c) 2026, Intel Corporation. All rights reserved.<BR>
# SPDX-License-Identifier: BSD-2-Clause-Patent
#

import os
import sys
from types import SimpleNamespace
from unittest.mock import call, patch

import pytest

sys.path.insert(0, os.path.abspath(os.path.join(os.path.dirname(__file__), "../../..")))
from edkrepo.common import common_repo_functions
from edkrepo.common import git_retry
from edkrepo.common.git_retry import GIT_RETRY_COUNT, GIT_RETRY_DELAY_SECONDS

NotFound = common_repo_functions.edkrepo_exception.EdkrepoNotFoundException

TRANSIENT_FAILURE = "fatal: unable to access 'https://example.com/repo.git/': Could not resolve host: example.com"
PERMANENT_FAILURE = 'fatal: Remote branch main not found in upstream origin'
UNRECOGNIZED_FAILURE = 'fatal: something git has never said before'
# Output of git 2.53.0 on Windows when a repository was cloned but its files could not be checked out
CHECKOUT_FAILURE = ("Cloning into 'repo'...\ndone.\nerror: invalid path 'aux'\nfatal: unable to checkout working tree\n"
                    "warning: Clone succeeded, but checkout failed.")

ALL_ATTEMPTS_FAIL = [(128, TRANSIENT_FAILURE)] * GIT_RETRY_COUNT
LAST_ATTEMPT_SUCCEEDS = [(128, TRANSIENT_FAILURE)] * (GIT_RETRY_COUNT - 1) + [(0, '')]

@pytest.mark.parametrize('clone_results, destination_state, expected_attempts, expected_error', [
    ([(0, '')], 'absent', 1, None),
    (LAST_ATTEMPT_SUCCEEDS, 'absent', GIT_RETRY_COUNT, None),
    (LAST_ATTEMPT_SUCCEEDS, 'empty', GIT_RETRY_COUNT, None),
    (ALL_ATTEMPTS_FAIL, 'absent', GIT_RETRY_COUNT, NotFound),
    (ALL_ATTEMPTS_FAIL, 'empty', GIT_RETRY_COUNT, NotFound),
    ([(128, TRANSIENT_FAILURE)], 'nonempty', 1, NotFound),
    ([(128, TRANSIENT_FAILURE)], 'file', 1, NotFound),
    ([(128, PERMANENT_FAILURE)], 'absent', 1, NotFound),
    ([(128, UNRECOGNIZED_FAILURE)], 'absent', 1, NotFound),
    ([(128, '')], 'absent', 1, NotFound),
    ([KeyboardInterrupt()], 'absent', 1, KeyboardInterrupt),
])
def test_clone_single_repository_retries(tmp_path, clone_results, destination_state, expected_attempts, expected_error):
    source = SimpleNamespace(root='repo', remote_url='https://example.com/repo.git',
                             branch='main', commit=None, tag=None, patch_set=None)
    destination = tmp_path / source.root
    if destination_state in ('empty', 'nonempty'):
        destination.mkdir()
    if destination_state == 'nonempty':
        (destination / 'existing.txt').write_text('preserve me')
    elif destination_state == 'file':
        destination.write_text('preserve me')
    results = iter(clone_results)

    def run_clone(command):
        result = next(results)
        if isinstance(result, BaseException):
            raise result
        return_code, output = result
        if return_code == 0:
            destination.mkdir(exist_ok=True)
        return return_code, output

    with patch.object(common_repo_functions, 'run_with_live_output', side_effect=run_clone) as run, \
         patch.object(git_retry.time, 'sleep') as sleep, \
         patch.object(common_repo_functions, 'Repo') as repo, \
         patch.object(common_repo_functions.ui_functions, 'print_info_msg') as info:
        if expected_error:
            with pytest.raises(expected_error) as raised:
                common_repo_functions.clone_single_repository(None, source, str(tmp_path), None)
            repo.assert_not_called()
            last_output = clone_results[-1][1] if isinstance(clone_results[-1], tuple) else ''
            assert last_output in str(raised.value)
        else:
            common_repo_functions.clone_single_repository(None, source, str(tmp_path), None)
            repo.assert_called_once_with(str(destination))
        assert run.call_count == expected_attempts
        assert sleep.call_count == expected_attempts - 1
        assert all(call.args == (GIT_RETRY_DELAY_SECONDS,) for call in sleep.call_args_list)
        assert all(call == run.call_args_list[0] for call in run.call_args_list)
        # The first message announces the clone; every retry after that reports the attempt about to start
        assert info.call_args_list[1:] == [
            call(common_repo_functions.humble.CLONE_RETRY.format(source.root, GIT_RETRY_DELAY_SECONDS, attempt, GIT_RETRY_COUNT),
                 header=False)
            for attempt in range(2, expected_attempts + 1)]
    if destination_state == 'nonempty':
        assert (destination / 'existing.txt').read_text() == 'preserve me'
    elif destination_state == 'file':
        assert destination.read_text() == 'preserve me'


def test_nonzero_exit_fails_the_clone_even_though_the_destination_directory_exists(tmp_path):
    # Before the retry mechanism only a missing directory failed the clone. Now git's exit code decides, so a
    # clone that leaves a repository behind but exits non-zero (clone succeeded, checkout failed) is an error.
    source = SimpleNamespace(root='repo', remote_url='https://example.com/repo.git',
                             branch='main', commit=None, tag=None, patch_set=None)
    (tmp_path / source.root / '.git').mkdir(parents=True)

    with patch.object(common_repo_functions, 'run_with_live_output', return_value=(128, CHECKOUT_FAILURE)) as run, \
         patch.object(git_retry.time, 'sleep') as sleep, \
         patch.object(common_repo_functions, 'Repo') as repo, \
         patch.object(common_repo_functions.ui_functions, 'print_info_msg'):
        with pytest.raises(NotFound) as raised:
            common_repo_functions.clone_single_repository(None, source, str(tmp_path), None)

    assert 'Clone succeeded, but checkout failed' in str(raised.value)
    run.assert_called_once()
    sleep.assert_not_called()
    repo.assert_not_called()

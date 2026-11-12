#!/usr/bin/env python3
#
## @file
# test_git_retry.py
#
# Copyright (c) 2026, Intel Corporation. All rights reserved.<BR>
# SPDX-License-Identifier: BSD-2-Clause-Patent
#

import io
import os
import re
import subprocess
import sys
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import pytest

sys.path.insert(0, os.path.abspath(os.path.join(os.path.dirname(__file__), "../../..")))
from edkrepo.common import git_retry
from edkrepo.common.git_retry import (GIT_OUTPUT_TAIL_LENGTH, TRANSIENT_GIT_ERROR_PATTERNS, is_transient_git_error,
                                      retry_git_operation, run_with_live_output, summarize_git_output)


def fake_git_process(chunks, return_code=0):
    '''Returns a stand-in for the Popen object of a running command. Each item of chunks is returned by
    one read of its output; an exception in chunks is raised by that read.'''
    remaining = list(chunks)

    def read1(size):
        if not remaining:
            return b''
        chunk = remaining.pop(0)
        if isinstance(chunk, BaseException):
            raise chunk
        return chunk

    process = MagicMock()
    process.stdout = SimpleNamespace(read1=read1)
    process.wait.return_value = return_code
    return process


def run_fake(chunks, return_code=0):
    '''Runs run_with_live_output against a fake process and returns (result, text echoed to stderr, process)'''
    process = fake_git_process(chunks, return_code)
    with patch.object(git_retry.subprocess, 'Popen', return_value=process), \
         patch.object(git_retry.sys, 'stderr', io.StringIO()) as echoed:
        result = run_with_live_output('git clone')
    return result, echoed.getvalue(), process


class TestRunWithLiveOutput:
    def test_progress_is_echoed_unchanged_and_in_order(self):
        chunks = [b"Cloning into 'repo'...\n", b'Receiving objects:  10% (1/10)\r', b'Receiving objects:  50% (5/10)\r',
                  b'Receiving objects: 100% (10/10), done.\n']
        _, echoed, _ = run_fake(chunks)
        assert echoed == b''.join(chunks).decode()

    def test_exit_code_and_output_are_returned(self):
        (return_code, tail), _, _ = run_fake([b'fatal: ', b'early EOF\n'], return_code=128)
        assert return_code == 128
        assert tail == 'fatal: early EOF\n'

    def test_tail_is_capped_to_the_end_of_the_output(self):
        chunks = [b'x' * 5000, b'y' * 5000, b'end of output']
        (_, tail), echoed, _ = run_fake(chunks)
        assert len(tail) == GIT_OUTPUT_TAIL_LENGTH
        assert tail.endswith('end of output')
        assert echoed == b''.join(chunks).decode()

    def test_multibyte_character_split_across_reads_is_decoded(self):
        euro_sign = '\u20ac'.encode('utf-8')
        (_, tail), echoed, _ = run_fake([b'a' + euro_sign[:2], euro_sign[2:] + b'b'])
        assert tail == 'a\u20acb'
        assert echoed == 'a\u20acb'

    @pytest.mark.parametrize('read_error', [KeyboardInterrupt(), OSError('read failed')])
    def test_error_while_reading_kills_the_child_and_propagates(self, read_error):
        process = fake_git_process([b'Cloning...\n', read_error])
        with patch.object(git_retry.subprocess, 'Popen', return_value=process), \
             patch.object(git_retry.sys, 'stderr', io.StringIO()):
            with pytest.raises(type(read_error)) as raised:
                run_with_live_output('git clone')
        assert raised.value is read_error
        process.kill.assert_called_once_with()
        process.wait.assert_called_once_with()

    def test_command_runs_in_a_shell_with_merged_untranslated_output(self):
        process = fake_git_process([])
        with patch.object(git_retry.subprocess, 'Popen', return_value=process) as popen, \
             patch.object(git_retry.sys, 'stderr', io.StringIO()):
            run_with_live_output('git clone https://example.com/repo.git repo --progress')
        assert popen.call_args.args == ('git clone https://example.com/repo.git repo --progress',)
        kwargs = popen.call_args.kwargs
        assert kwargs['shell'] is True
        assert kwargs['stdout'] == subprocess.PIPE
        assert kwargs['stderr'] == subprocess.STDOUT
        assert kwargs['env']['LC_ALL'] == 'C'
        assert kwargs['env']['LANGUAGE'] == 'C'


# Failed git output that should be retried. The first four are real output captured from git 2.53.0 on
# Windows; the rest use the wording git and libcurl print for each failure. The last two entries are
# libcurl's Windows wording and have not been checked against real output.
TRANSIENT_FAILURES = [
    "fatal: unable to access 'https://nonexistent-host.invalid/x.git/': Could not resolve host: nonexistent-host.invalid",
    "fatal: unable to access 'https://localhost:1/x.git/': Failed to connect to localhost port 1 after 2323 ms: Could not connect to server",
    "fatal: unable to access 'https://github.com/org/repo.git/': Failed to connect to github.com port 443 after 21090 ms: Timed out",
    "fatal: unable to access 'https://github.com/org/repo.git/': Could not connect to proxy",
    "fatal: unable to access 'https://github.com/org/repo.git/': Proxy CONNECT aborted",
    "ssh: connect to host github.com port 22: Connection timed out",
    "error: RPC failed; curl 56 Recv failure: Connection reset by peer",
    "fatal: early EOF\nfatal: fetch-pack: invalid index-pack output",
    "error: RPC failed; curl 18 transfer closed with outstanding read data remaining",
    "fatal: the remote end hung up unexpectedly",
    "error: RPC failed; curl 92 HTTP/2 stream 5 was not closed cleanly: CANCEL (err 8)",
    "fatal: unable to access 'https://github.com/org/repo.git/': OpenSSL SSL_connect: SSL_ERROR_SYSCALL in connection to github.com:443",
    "fatal: unable to access 'https://github.com/org/repo.git/': The requested URL returned error: 502",
    "fatal: unable to access 'https://github.com/org/repo.git/': The requested URL returned error: 503",
    "fatal: unable to access 'https://github.com/org/repo.git/': The requested URL returned error: 504",
    "error: RPC failed; curl 56 Recv failure: Connection was reset",
    "fatal: unable to access 'https://github.com/org/repo.git/': Operation timed out after 300001 milliseconds with 0 bytes received",
]

# Failed git output that will not be fixed by trying again. The first three are real output captured from git 2.53.0 on Windows.
PERMANENT_FAILURES = [
    "remote: Repository not found.\nfatal: repository 'https://github.com/tianocore/this-repo-does-not-exist-xyz.git/' not found",
    "fatal: Remote branch nope not found in upstream origin",
    "fatal: repository './missing' does not exist",
    "fatal: Authentication failed for 'https://github.com/org/repo.git/'",
    "remote: Invalid username or password.\nfatal: Authentication failed for 'https://github.com/org/repo.git/'",
    "fatal: unable to access 'https://github.com/org/repo.git/': The requested URL returned error: 403",
    "fatal: unable to access 'https://github.com/org/repo.git/': The requested URL returned error: 404",
    "fatal: unable to access 'https://github.com/org/repo.git/': SSL certificate problem: unable to get local issuer certificate",
    "fatal: unable to access 'https://github.com/org/repo.git/': Received HTTP code 407 from proxy after CONNECT",
    "fatal: remote error: upload-pack: not our ref 0123456789abcdef0123456789abcdef01234567",
    "fatal: destination path 'repo' already exists and is not an empty directory.",
    'fatal: something git has never said before',
]


class TestIsTransientGitError:
    @pytest.mark.parametrize('git_output', TRANSIENT_FAILURES)
    def test_transient_failure_is_retried(self, git_output):
        assert is_transient_git_error(git_output)

    @pytest.mark.parametrize('git_output', TRANSIENT_FAILURES)
    def test_transient_failure_is_found_in_the_middle_of_other_output(self, git_output):
        assert is_transient_git_error("Cloning into 'repo'...\nremote: Counting objects: 5\n{}\n".format(git_output))

    @pytest.mark.parametrize('pattern', TRANSIENT_GIT_ERROR_PATTERNS)
    def test_every_catalog_pattern_has_a_transient_failure_example(self, pattern):
        assert any(re.search(pattern, failure, re.IGNORECASE) for failure in TRANSIENT_FAILURES)

    @pytest.mark.parametrize('git_output', PERMANENT_FAILURES)
    def test_permanent_failure_is_not_retried(self, git_output):
        assert not is_transient_git_error(git_output)

    @pytest.mark.parametrize('git_output', ['', None])
    def test_empty_output_is_not_retried(self, git_output):
        assert not is_transient_git_error(git_output)


class TestSummarizeGitOutput:
    def test_progress_updates_are_reduced_to_their_final_state(self):
        output = 'Receiving objects:  10% (1/10)\rReceiving objects: 100% (10/10), done.\nfatal: boom\n'
        assert summarize_git_output(output) == 'Receiving objects: 100% (10/10), done.\nfatal: boom'

    def test_windows_line_endings_and_blank_lines_are_handled(self):
        assert summarize_git_output('first\r\n\r\n  second  \r\n') == 'first\nsecond'

    def test_empty_output_stays_empty(self):
        assert summarize_git_output('') == ''


class TestRetryGitOperation:
    def test_interrupt_while_waiting_to_retry_propagates_without_another_attempt(self):
        operation = MagicMock(side_effect=subprocess.CalledProcessError(128, 'git', output=TRANSIENT_FAILURES[0]))
        on_retry = MagicMock()
        with patch.object(git_retry.time, 'sleep', side_effect=KeyboardInterrupt):
            with pytest.raises(KeyboardInterrupt):
                retry_git_operation(operation, on_retry, subprocess.CalledProcessError, lambda error: error.output)
        operation.assert_called_once_with()
        on_retry.assert_called_once()

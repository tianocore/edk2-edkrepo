#!/usr/bin/env python3
#
## @file
# git_retry.py
#
# Copyright (c) 2026, Intel Corporation. All rights reserved.<BR>
# SPDX-License-Identifier: BSD-2-Clause-Patent
#

import codecs
import os
import re
import subprocess
import sys
import time

# Maximum number of times a git network operation is attempted, including the first attempt
GIT_RETRY_COUNT = 3
# Number of seconds to wait between attempts
GIT_RETRY_DELAY_SECONDS = 5
# Number of bytes read from a running git command at a time
GIT_OUTPUT_READ_SIZE = 4096
# Number of characters of git output kept for error reporting and transient error detection
GIT_OUTPUT_TAIL_LENGTH = 8192
# Number of lines of a failed git command's error output shown to the user before a retry
GIT_RETRY_ERROR_LINES = 5

# Catalog of git/libcurl error messages that indicate a transient network failure worth retrying.
# Anything not listed here (bad branch, repository not found, authentication or certificate
# problems, HTTP 4xx, ...) is treated as permanent and is not retried.
# git is run with LC_ALL=C so these messages are not localized.
# The exact wording depends on the libcurl TLS backend (OpenSSL, Schannel, GnuTLS, SecureTransport)
# rather than the operating system, so every pattern is checked on every platform.
TRANSIENT_GIT_ERROR_PATTERNS = (
    r'Could not resolve host',
    r'Failed to connect to',
    r'Could not connect to (server|proxy)',
    r'Proxy CONNECT aborted',
    r'Connection (timed out|reset)',
    r'early EOF',
    r'RPC failed',
    r'The remote end hung up unexpectedly',
    r'invalid index-pack output',
    r'HTTP/2 stream .* not closed cleanly',
    r'SSL_ERROR_SYSCALL',
    r'returned error: 50[234]',
    # Wording used by libcurl on Windows; not verified against real output
    r'Connection was reset',
    r'Operation timed out',
)
_TRANSIENT_GIT_ERROR_REGEX = re.compile('|'.join(TRANSIENT_GIT_ERROR_PATTERNS), re.IGNORECASE)

def is_transient_git_error(git_output):
    '''Returns True if the output of a failed git command matches a known transient network error.

    Arguments:
    git_output - the stderr (and/or stdout) text of the failed git command. Empty or unrecognized
                 output is never considered transient.
    '''
    return bool(git_output) and _TRANSIENT_GIT_ERROR_REGEX.search(git_output) is not None

def run_with_live_output(cmd):
    '''Runs a shell command, echoing its output to stderr as it is produced (so git's live progress
    reporting is preserved) while also capturing the end of the output.

    Returns a tuple of (exit code, tail of the combined stdout/stderr output).

    Arguments:
    cmd - the command string to run in a shell
    '''
    decoder = codecs.getincrementaldecoder('utf-8')('replace')
    tail = ''
    # Force untranslated git messages so they can be matched against the transient error catalog
    proc = subprocess.Popen(cmd, shell=True, stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                            env=dict(os.environ, LANGUAGE='C', LC_ALL='C'))
    try:
        while True:
            # read1 returns whatever is available instead of waiting for a full buffer or a full line
            chunk = proc.stdout.read1(GIT_OUTPUT_READ_SIZE)
            if not chunk:
                break
            text = decoder.decode(chunk)
            sys.stderr.write(text)
            sys.stderr.flush()
            tail = (tail + text)[-GIT_OUTPUT_TAIL_LENGTH:]
    except BaseException:
        proc.kill()
        proc.wait()
        raise
    return proc.wait(), tail

def summarize_git_output(git_output):
    '''Condenses captured git output for use in an error message. Progress updates that overwrite
    each other with carriage returns are reduced to their final state and blank lines are dropped.
    '''
    lines = (line.split('\r')[-1].strip() for line in git_output.replace('\r\n', '\n').split('\n'))
    return '\n'.join(line for line in lines if line)

def git_command_error_output(error):
    '''Returns the stderr text of a GitPython GitCommandError, summarized and without the
    "stderr: '...'" wrapper that GitPython puts around it.
    '''
    output = (error.stderr or '').strip()
    if output.startswith("stderr: '") and output.endswith("'"):
        output = output[len("stderr: '"):-1]
    return summarize_git_output(output)

def retry_git_operation(operation, on_retry, error_type, get_error_output, can_retry=None):
    '''Runs a git operation, retrying it when it fails with a transient network error.

    Returns the result of the operation. If the operation fails permanently, or still fails after
    GIT_RETRY_COUNT attempts, the exception it raised is re-raised unchanged.

    Arguments:
    operation        - callable that performs the git operation, returns its result, and raises
                       error_type when it fails
    on_retry         - callable(error_output, attempt) that reports a retry to the user. attempt is
                       the number of the attempt that is about to start.
    error_type       - the exception type (or tuple of types) that operation raises when it fails
    get_error_output - callable that returns the git output text from a caught error_type exception
    can_retry        - optional callable that returns False when the state left behind by the failed
                       attempt makes it unsafe to try again
    '''
    for attempt in range(1, GIT_RETRY_COUNT + 1):
        try:
            return operation()
        except error_type as error:
            error_output = get_error_output(error)
            if (attempt == GIT_RETRY_COUNT or not is_transient_git_error(error_output) or
                    (can_retry is not None and not can_retry())):
                raise
            on_retry(error_output, attempt + 1)
            time.sleep(GIT_RETRY_DELAY_SECONDS)

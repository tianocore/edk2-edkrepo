#!/usr/bin/env python3
#
## @file
# remote_ref_recovery.py
#
# Copyright (c) 2026, Intel Corporation. All rights reserved.<BR>
# SPDX-License-Identifier: BSD-2-Clause-Patent
#

import os
import sys
import time

import git

import edkrepo.common.humble as humble
import edkrepo.common.repo_case_conflict_solver as repo_case_conflict_solver
import edkrepo.common.ui_functions as ui_functions

def _is_case_insensitive_fs():
    """Returns True on filesystems that are case-insensitive by default (Windows, macOS)."""
    return os.name == 'nt' or sys.platform == 'darwin'

def _get_fetch_error_output(e):
    return (e.stdout or '') + (e.stderr or '')

def _fetch_error_needs_prune(e):
    combined = _get_fetch_error_output(e)
    return ('error: some local refs could not be updated' in combined or
            'error: cannot lock ref' in combined or
            'unable to update local ref' in combined or
            'unable to resolve reference' in combined or
            'cannot update the ref' in combined)

def _fetch_error_needs_repack(e):
    combined = _get_fetch_error_output(e)
    return 'incorrect old value provided' in combined

def _fetch_error_needs_retry(e):
    # Server-side race: a ref moved or a replica lagged between the ref listing and the fetch.
    return 'not our ref' in _get_fetch_error_output(e)

def _run_with_remote_ref_recovery(repo, remote, operation, _repack_attempted=False, _prune_attempted=False, _retry_attempted=False):
    """
    Run a callable that fetches/pulls from a remote, automatically
    pruning stale remote-tracking refs on failure.

    On case-insensitive filesystems, if the prune itself fails due to
    case-conflicting ref names in the local .git directory,
    scrub_repo_case_conflicts() is called before retrying the prune.

    Args:
        repo:      GitPython Repo object
        remote:    GitPython Remote object (Ex: repo.remotes.origin)
        operation: Callable with no arguments that performs the fetch or pull
    """
    try:
        return operation()
    except git.GitCommandError as fetch_error:
        if _fetch_error_needs_repack(fetch_error):
            if _repack_attempted:
                raise
            # Refs exist in both loose and packed forms with conflicting values.
            # Pack all refs to consolidate them, then retry via a recursive call
            # so that a potential subsequent prune error is also handled
            # automatically.
            ui_functions.print_info_msg(humble.AUTOMATIC_REFS_REPACK, header=False)
            # Give the OS time to release file handles Git has open
            time.sleep(1.0)
            repo.git.pack_refs('--all')
            time.sleep(1.0)
            return _run_with_remote_ref_recovery(repo, remote, operation, _repack_attempted=True, _prune_attempted=_prune_attempted, _retry_attempted=_retry_attempted)
        elif _fetch_error_needs_retry(fetch_error):
            if _retry_attempted:
                raise
            ui_functions.print_info_msg(humble.AUTOMATIC_FETCH_RETRY, header=False)
            time.sleep(2.0)
            return _run_with_remote_ref_recovery(repo, remote, operation, _repack_attempted=_repack_attempted, _prune_attempted=_prune_attempted, _retry_attempted=True)
        elif _fetch_error_needs_prune(fetch_error):
            if _prune_attempted:
                raise
            ui_functions.print_info_msg(humble.AUTOMATIC_REMOTE_PRUNE, header=False)
            # Give the OS time to release file handles Git has open
            time.sleep(1.0)
            try:
                repo.git.remote('prune', remote.name)
            except git.GitCommandError:
                if _is_case_insensitive_fs():
                    time.sleep(1.0)
                    repo_case_conflict_solver.scrub_repo_case_conflicts(repo, verbose=True)
                    time.sleep(1.0)
                    ui_functions.print_info_msg(humble.AUTOMATIC_REMOTE_PRUNE, header=False)
                    repo.git.remote('prune', remote.name)
                else:
                    raise
            time.sleep(1.0)
            if _is_case_insensitive_fs():
                repo_case_conflict_solver.scrub_stale_remote_reflogs(repo, verbose=True)
                time.sleep(1.0)
            return _run_with_remote_ref_recovery(repo, remote, operation, _repack_attempted=_repack_attempted, _prune_attempted=True, _retry_attempted=_retry_attempted)
        else:
            raise

def fetch_from_remote(repo, remote, *args, **kwargs):
    """
    Fetch from a remote, automatically recovering from stale or conflicting refs.

    Args:
        repo:     GitPython Repo object
        remote:   GitPython Remote object (Ex: repo.remotes.origin)
        *args:    Optional refspec arguments forwarded to remote.fetch()
        **kwargs: Optional keyword arguments forwarded to remote.fetch() (Ex: progress=)
    """
    return _run_with_remote_ref_recovery(repo, remote, lambda: remote.fetch(*args, **kwargs))

def pull_from_remote(repo, remote, *args, **kwargs):
    """
    Pull from a remote, automatically recovering from stale or conflicting refs.

    Args:
        repo:     GitPython Repo object
        remote:   GitPython Remote object (Ex: repo.remotes.origin)
        *args:    Optional refspec arguments forwarded to remote.pull()
        **kwargs: Optional keyword arguments forwarded to remote.pull()
    """
    return _run_with_remote_ref_recovery(repo, remote, lambda: remote.pull(*args, **kwargs))

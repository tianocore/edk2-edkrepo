#!/usr/bin/env python3
#
## @file
# common_repo_functions.py
#
# Copyright (c) 2017 - 2026, Intel Corporation. All rights reserved.<BR>
# SPDX-License-Identifier: BSD-2-Clause-Patent
#

import json
import os
import re
import shutil
import sys
import urllib.request
import subprocess
import traceback
import hashlib
import time
import datetime as dt

import git
from git import Repo
import colorama

import edkrepo.common.clone_utilities as clone_utils
import edkrepo.common.edkrepo_exception as edkrepo_exception
import edkrepo.common.progress_handler as progress_handler
import edkrepo.common.humble as humble
import edkrepo.common.pathfix as pathfix
import edkrepo.common.git_version as git_version
from edkrepo.common.git_retry import GIT_RETRY_COUNT, GIT_RETRY_DELAY_SECONDS
from edkrepo.common.git_retry import retry_git_operation, run_with_live_output, summarize_git_output
import edkrepo.common.repo_case_conflict_solver as repo_case_conflict_solver
import project_utils.sparse as sparse
import edkrepo.config.config_factory as config_factory
import edkrepo.config.tool_config as tool_config
import edkrepo_manifest_parser.edk_manifest as edk_manifest
import edkrepo.common.workspace_maintenance.workspace_maintenance as workspace_maintenance
import edkrepo.common.workspace_maintenance.git_exclude_maintenance as git_exclude_maintenance
import edkrepo.common.ui_functions as ui_functions
import edkrepo_manifest_parser.edk_manifest_validation as edk_manifest_validation
import project_utils.submodule as submodule_utils

CLEAR_LINE = '\x1b[K'
DEFAULT_REMOTE_NAME = 'origin'
PRIMARY_REMOTE_NAME = 'primary'
PATCH = "Patch"
REVERT = "Revert"
PATCHSET_CIRCULAR_DEPENDENCY_ERROR = "The PatchSet {} has a circular dependency with another PatchSet"

def clone_single_repository(manifest, repo_to_clone, workspace_dir, global_manifest_path, args=None, reference_path_map=None, dissociate=False):
    '''Clones a single repository and checks it out onto the ref defined in the project manifest file.

    Arguments:
    manifest - the EdkManifest object representing the full project
    repo_to_clone - a repo_source tuple describing the repository to be cloned
    workspace_dir - the workspace directory into which the repository will be cloned
    global_manifest_path - the path to the global manifest dir
    args - all command line arguments
    '''
    if repo_to_clone.patch_set:
        patchset = manifest.get_patchset(repo_to_clone.patch_set, repo_to_clone.remote_name)
    elif not repo_to_clone.branch and not repo_to_clone.tag and not repo_to_clone.commit:
        raise edkrepo_exception.EdkrepoManifestInvalidException(humble.MISSING_BRANCH_COMMIT)

    ui_functions.print_info_msg('Cloning {} Repository from: {}'.format(repo_to_clone.root, str(repo_to_clone.remote_url)), header=False)

    reference_path = reference_path_map.get(repo_to_clone.remote_url.lower()) if reference_path_map else None
    clone_cmd = clone_utils.generate_clone_cmd(repo_to_clone, workspace_dir, args, reference_path=reference_path, dissociate=dissociate)
    local_repo_path = os.path.join(workspace_dir, repo_to_clone.root)

    def clone():
        returncode, output = run_with_live_output(clone_cmd)
        if returncode != 0:
            raise subprocess.CalledProcessError(returncode, clone_cmd, output=output)
        return output

    def destination_is_clean():
        return not (os.path.lexists(local_repo_path) and
                    (not os.path.isdir(local_repo_path) or os.listdir(local_repo_path)))

    def report_retry(error_output, attempt):
        ui_functions.print_info_msg(humble.CLONE_RETRY.format(
            repo_to_clone.root, GIT_RETRY_DELAY_SECONDS, attempt, GIT_RETRY_COUNT), header=False)

    try:
        clone_output = retry_git_operation(clone, report_retry, subprocess.CalledProcessError,
                                           lambda error: error.output, can_retry=destination_is_clean)
    except subprocess.CalledProcessError as error:
        raise edkrepo_exception.EdkrepoNotFoundException(
            humble.CLONE_FAIL.format(repo_to_clone.root, summarize_git_output(error.output)))
    if not os.path.isdir(local_repo_path):
        raise edkrepo_exception.EdkrepoNotFoundException(
            humble.CLONE_FAIL.format(repo_to_clone.root, summarize_git_output(clone_output)))
    repo = Repo(local_repo_path)

    if repo_to_clone.patch_set:
        create_local_branch(repo_to_clone.patch_set, patchset, global_manifest_path, manifest, repo)
    elif repo_to_clone.commit:
        if args.verbose and (repo_to_clone.branch or repo_to_clone.tag):
                ui_functions.print_info_msg(humble.MULTIPLE_SOURCE_ATTRIBUTES_SPECIFIED.format(repo_to_clone.root))
        repo.git.checkout(repo_to_clone.commit)
    elif repo_to_clone.tag and repo_to_clone.commit is None:
            if args.verbose and repo_to_clone.branch:
                ui_functions.print_info_msg(humble.TAG_AND_BRANCH_SPECIFIED.format(repo_to_clone.root))
            repo.git.checkout(repo_to_clone.tag)

def clone_repos(args, workspace_dir, repos_to_clone, project_client_side_hooks, config, manifest, global_manifest_path, reference_path_map=None, dissociate=False):
    global_manifest_directory = clone_utils.calculate_source_manifest_repo_directory(args, config, manifest)
    clone_order = clone_utils.generate_clone_order(manifest, repos_to_clone)
    clone_times = []
    for repo_to_clone in clone_order:
        start = time.perf_counter()
        clone_single_repository(manifest, repo_to_clone, workspace_dir, global_manifest_path, args, reference_path_map=reference_path_map, dissociate=dissociate)
        duration = time.perf_counter() - start
        clone_times.append((repo_to_clone.root, dt.timedelta(seconds=duration)))
        try:
            parent = manifest.get_parent_of_nested_repo(clone_order, repo_to_clone.root)
        except ValueError:
            parent = None
        if parent:
            parent_path = os.path.join(workspace_dir, parent.root)
            nested_path = os.path.join(workspace_dir, repo_to_clone.root)
            git_exclude_maintenance.write_git_exclude(parent_path, git_exclude_maintenance.generate_exclude_pattern(parent_path, nested_path))
        if global_manifest_directory:
            repo = Repo(os.path.join(workspace_dir, repo_to_clone.root))
            # Install git hooks if there is a manifest repo associated with the manifest being cloned
            install_hooks(project_client_side_hooks, os.path.join(workspace_dir, repo_to_clone.root), repo_to_clone, config, global_manifest_directory)
            # Add the commit template if it exists.
            update_repo_commit_template(workspace_dir, repo, repo_to_clone, global_manifest_directory)
    return clone_times

def write_included_config(remotes, submodule_alt_remotes, repo_directory):
    included_configs = []
    for remote in remotes:
        included_config_name = os.path.join(repo_directory, humble.INCLUDED_FILE_NAME.format(remote.name))
        included_config_name = pathfix.get_actual_path(included_config_name)
        remote_alts = [submodule for submodule in submodule_alt_remotes if submodule.remote_name == remote.name]
        if remote_alts:
            with open(included_config_name, mode='w') as f:
                for alt in remote_alts:
                    url = f.write(humble.INCLUDED_URL_LINE.format(alt.alternate_url))
                    instead_of = f.write(humble.INCLUDED_INSTEAD_OF_LINE.format(alt.original_url))
                    if url == 0 or instead_of == 0:
                        raise edkrepo_exception.EdkrepoGitConfigSetupException(humble.ERROR_WRITING_INCLUDE.format(remote.name))
            included_configs.append((remote.name, included_config_name))
    return included_configs

def remove_included_config(remotes, submodule_alt_remotes, repo_directory):
    includes_to_remove = []
    for remote in remotes:
        include_to_remove = os.path.join(repo_directory, humble.INCLUDED_FILE_NAME.format(remote.name))
        remote_alts = [submodule for submodule in submodule_alt_remotes if submodule.remote_name == remote.name]
        if remote_alts:
            includes_to_remove.append(include_to_remove)
    for include_to_remove in includes_to_remove:
        if os.path.isfile(include_to_remove):
            os.remove(include_to_remove)

def write_conditional_include(workspace_path, repo_sources, included_configs):
    gitconfigpath = os.path.normpath(pathfix.expanduser("~/.gitconfig"))
    prefix_required = find_git_version() >= git_version.GitVersion('2.34.0')
    for source in repo_sources:
        for included_config in included_configs:
            if included_config[0] == source.remote_name:
                gitdir = str(os.path.normpath(os.path.join(workspace_path, source.root)))
                gitdir = pathfix.get_actual_path(gitdir)
                gitdir = gitdir.replace('\\', '/')
                if sys.platform == "win32":
                    gitdir = '/{}'.format(gitdir)
                    path = '/{}'.format(included_config[1])
                else:
                    path = included_config[1]
                path = path.replace('\\', '/')
                if prefix_required:
                    path = '%(prefix){}'.format(path)
                    section = 'includeIf "gitdir:%(prefix){}/"'.format(gitdir)
                else:
                    section = 'includeIf "gitdir:{}/"'.format(gitdir)
                with git.GitConfigParser(gitconfigpath, read_only=False) as gitglobalconfig:
                    gitglobalconfig.add_section(section)
                    gitglobalconfig.set(section, 'path', path)

# Matches a shebang that generically resolves to "whatever python is on this
# system", either via "env" or a hardcoded common system path. Does not match a
# shebang that pins to a specific interpreter (Ex: '/usr/bin/python3.12'), which
# is left alone since that's a deliberate choice by whoever wrote the hook.
_GENERIC_PYTHON_SHEBANG_RE = re.compile(
    r'^#!\s*(?:/usr/bin/env\s+|/usr/bin/|/usr/local/bin/|/bin/)python3?(\s.*)?$')

def _edkrepo_hook_interpreter():
    """
    Returns the path that a repinned hook's shebang should point at.

    Prefers the 'edkrepo_python' launcher created by the installer in
    ~/.edkrepo, which is a small script that execs the interpreter EdkRepo is
    currently installed on.

    Falls back to sys.executable if the launcher is missing (Ex: an
    installation from before this launcher existed).
    """
    shim_path = os.path.join(pathfix.expanduser('~/.edkrepo'), 'edkrepo_python')
    if os.path.isfile(shim_path) and os.access(shim_path, os.X_OK):
        return shim_path
    return sys.executable

def _repin_hook_shebang(hook_file_name):
    """
    Rewrites a generic Python shebang line in an installed git hook script to
    instead point at the Python interpreter currently running EdkRepo.

    A '/usr/bin/env python3' shebang resolves to whatever 'python3' happens to
    be first on the invoking shell's PATH at the moment the hook runs. Pinning
    the shebang removes that ambiguity and keeps the hook in sync with whichever
    interpreter is currently in use.

    Linux & macOS only. Windows has a different mechanism, see InstallWorker.cs.
    """
    if not (sys.platform.startswith('linux') or sys.platform == 'darwin'):
        return
    try:
        with open(hook_file_name, 'r', errors='ignore') as handle:
            lines = handle.readlines()
    except (OSError, UnicodeError):
        return
    if not lines:
        return
    match = _GENERIC_PYTHON_SHEBANG_RE.match(lines[0])
    if not match:
        return
    trailing_args = match.group(1) or ''
    lines[0] = '#!{}{}\n'.format(_edkrepo_hook_interpreter(), trailing_args)
    try:
        with open(hook_file_name, 'w') as handle:
            handle.writelines(lines)
    except OSError:
        pass

def install_hooks(hooks, local_repo_path, repo_for_install, config, global_manifest_directory):
    # Determine the which hooks are for the repo in question and which are from a URL based source or are in a global
    # manifest repo relative path
    hooks_url = []
    hooks_path = []
    for hook in hooks:
        if repo_for_install.remote_url == hook.remote_url:
            if str(hook.source).startswith('http'):
                hooks_url.append(hook)
            else:
                hooks_path.append(hook)

    # Download and install any URL sourced hooks
    for hook in hooks_url:
        if hook.dest_file:
            destination_path = os.path.join(local_repo_path, os.path.dirname(str(hook.dest_path)))
            hook_file_name = os.path.join(destination_path, str(hook.dest_name))
        else:
            destination = os.path.join(local_repo_path, hook.dest_path)
            hook_file_name = os.path.join(destination, hook.source.split('/')[-1])
        if not os.path.exists(destination):
            os.makedirs(destination)
        with urllib.request.urlopen(hook.source) as response, open(hook_file_name, 'wb') as out_file:
            data = response.read()
            out_file.write(data)
        _repin_hook_shebang(hook_file_name)

    # Copy any global manifest repository relative path source based hooks
    for hook in hooks_path:
        man_dir_rel_hook_path = os.path.join(global_manifest_directory, hook.source)
        if not os.path.exists(man_dir_rel_hook_path):
            raise edkrepo_exception.EdkrepoHookNotFoundException(humble.HOOK_NOT_FOUND_ERROR.format(hook.source, repo_for_install.root))
        if hook.dest_file:
            destination_path = os.path.join(local_repo_path, os.path.dirname(str(hook.dest_path)))
            hook_file_name = os.path.join(destination_path, str(hook.dest_file))
        else:
            destination_path = os.path.join(local_repo_path, hook.dest_path)
            hook_file_name = os.path.join(destination_path, (os.path.basename(str(hook.source))))
        if not os.path.exists(destination_path):
            os.makedirs(destination_path)
        shutil.copy(man_dir_rel_hook_path, hook_file_name)
        _repin_hook_shebang(hook_file_name)
        if os.name == 'posix':
            # Need to make sure the script is executable or it will not run on Linux
            os.chmod(hook_file_name, os.stat(hook_file_name).st_mode | 0o111)

def uninstall_hooks(hooks, local_repo_path, repo_for_uninstall):
    for hook in hooks:
        if repo_for_uninstall.remote_url == hook.remote_url:
            if str(hook.source).startswith('http'):
                if hook.dest_file:
                    destination_path = os.path.join(local_repo_path, os.path.dirname(str(hook.dest_path)))
                    hook_file = os.path.join(destination_path, str(hook.dest_file))
                else:
                    destination = os.path.join(local_repo_path, hook.dest_path)
                    hook_file = os.path.join(destination, hook.source.split('/')[-1])
            else:
                if os.path.basename(str(hook.source)) == 'hook-dispatcher':
                    destination_path = os.path.join(local_repo_path, os.path.dirname(str(hook.dest_path)))
                    hook_file = os.path.join(destination_path, (os.path.basename(str(hook.dest_path))))
                else:
                    destination = os.path.join(local_repo_path, hook.dest_path)
                    hook_file = os.path.join(destination, (os.path.basename(str(hook.source))))
            os.remove(hook_file)

def update_hooks (hooks_add, hooks_update, hooks_uninstall, local_repo_path, repo, config, global_manifest_directory):
    if hooks_add:
        install_hooks(hooks_add, local_repo_path, repo, config, global_manifest_directory)
    if hooks_update:
        install_hooks(hooks_update, local_repo_path, repo, config, global_manifest_directory)
    if hooks_uninstall:
        uninstall_hooks(hooks_uninstall, local_repo_path, repo)

def sparse_checkout_enabled(workspace_dir, repo_list):
    repo_dirs = [os.path.join(workspace_dir, os.path.normpath(x.root)) for x in repo_list]
    if repo_dirs:
        build_info = sparse.BuildInfo(repo_dirs)
        if build_info.find_sparse_checkout():
            return True
    return False


def get_sparse_folder_list(repo):
    with repo.config_reader() as cr:
        if cr.has_option(section='core', option='sparsecheckout'):
            if not cr.get_value(section='core', option='sparsecheckout'):
                return None
    sparse_file_name = os.path.join('.git', 'info', 'sparse-checkout')
    sparse_file = os.path.normpath(os.path.join(repo.working_tree_dir, sparse_file_name))
    if not os.path.isfile(sparse_file):
        return []
    with open(sparse_file) as f:
        sparse_list = f.readlines()
    sparse_list = [x[1:].strip() for x in sparse_list]
    try:
        sparse_list.remove('*.*')
    except ValueError:
        pass
    try:
        sparse_list.remove('*')
    except ValueError:
        pass
    return sparse_list


def reset_sparse_checkout(workspace_dir, repo_list, disable=False):
    # Determine what repositories are targeted for sparse checkout
    repo_dirs = [workspace_dir]
    repo_dirs.extend([os.path.join(workspace_dir, os.path.normpath(x.root)) for x in repo_list])
    if repo_dirs:
        # Create sparse checkout object without DSC information and reset
        build_info = sparse.BuildInfo(repo_dirs)
        build_info.reset_sparse_checkout(disable)


def sparse_checkout(workspace_dir, repo_list, manifest):
    current_combo = manifest.general_config.current_combo
    try:
        sparse.process_sparse_checkout(workspace_dir, repo_list, current_combo, manifest)
    except RuntimeError as msg:
        print(msg)


def check_dirty_repos(manifest, workspace_path):
    combo = manifest.general_config.current_combo or manifest.general_config.default_combo
    repos = manifest.get_repo_sources(combo)
    for repo_to_check in repos:
        local_repo_path = os.path.join(workspace_path, repo_to_check.root)
        repo = Repo(local_repo_path)
        if repo.is_dirty(untracked_files=True, submodules=False):
            raise edkrepo_exception.EdkrepoUncommitedChangesException(humble.UNCOMMITED_CHANGES.format(repo_to_check.root))


def check_branches(sources, workspace_path):
    # check that the branches listed in the combination exist
    for repo_to_check in sources:
        repo = Repo(os.path.join(workspace_path, repo_to_check.root))
        if not repo_to_check.branch:
            continue
        if repo_to_check.branch not in repo.remotes['origin'].refs:
            try:
               fetch_from_remote(repo, repo.remotes.origin, "refs/heads/{0}:refs/remotes/origin/{0}".format(repo_to_check.branch), progress=progress_handler.GitProgressHandler())
            except:
                raise edkrepo_exception.EdkrepoManifestInvalidException(humble.CHECKOUT_NO_REMOTE.format(repo_to_check.root))

def checkout_repos(verbose, override, repos_to_checkout, workspace_path, manifest, global_manifest_path):
    if not override:
        try:
            check_dirty_repos(manifest, workspace_path)
        except edkrepo_exception.EdkrepoUncommitedChangesException:
            raise edkrepo_exception.EdkrepoUncommitedChangesException(humble.CHECKOUT_UNCOMMITED_CHANGES)
    #check_branches(repos_to_checkout, workspace_path)
    for repo_to_checkout in repos_to_checkout:
        if verbose:
            if repo_to_checkout.patch_set:
                print(humble.CHECKING_OUT_PATCHSET.format(repo_to_checkout.patch_set, repo_to_checkout.root))
            elif repo_to_checkout.branch is not None and repo_to_checkout.commit is None:
                print(humble.CHECKING_OUT_BRANCH.format(repo_to_checkout.branch, repo_to_checkout.root))
            elif repo_to_checkout.commit is not None:
                print(humble.CHECKING_OUT_COMMIT.format(repo_to_checkout.commit, repo_to_checkout.root))
        local_repo_path = os.path.join(workspace_path, repo_to_checkout.root)
        repo = Repo(local_repo_path)

        # Checkout the repo onto the correct patchset/branch/commit/tag if multiple attributes are provided in
        # the source section for the manifest the order of priority is the followiwng 1)patchset 2)commit
        # 3) tag 4)branch with the highest priority attribute provided beinng checked out
        if repo_to_checkout.patch_set:
            try:
                patchset_branch_creation_flow(repo_to_checkout, repo, workspace_path, manifest, global_manifest_path, override)
            except edkrepo_exception.EdkrepoLocalBranchExistsException:
                raise
        else:
            if repo_to_checkout.commit:
                if verbose and (repo_to_checkout.branch or repo_to_checkout.tag):
                    print(humble.MULTIPLE_SOURCE_ATTRIBUTES_SPECIFIED.format(repo_to_checkout.root))
                if override:
                    repo.git.checkout(repo_to_checkout.commit, '--force')
                else:
                    repo.git.checkout(repo_to_checkout.commit)
            elif repo_to_checkout.tag and repo_to_checkout.commit is None:
                if verbose and (repo_to_checkout.branch):
                    print(humble.TAG_AND_BRANCH_SPECIFIED.format(repo_to_checkout.root))
                if override:
                    repo.git.checkout(repo_to_checkout.tag, '--force')
                else:
                    repo.git.checkout(repo_to_checkout.tag)
            elif repo_to_checkout.branch and (repo_to_checkout.commit is None and repo_to_checkout.tag is None):
                branch_name = repo_to_checkout.branch
                if branch_name in repo.heads:
                    local_branch = repo.heads[branch_name]
                else:
                    local_branch = repo.create_head(branch_name, repo.remotes['origin'].refs[branch_name])
                #check to see if the branch being checked out has a tracking branch if not set one up
                if repo.heads[local_branch.name].tracking_branch() is None:
                    repo.heads[local_branch.name].set_tracking_branch(repo.remotes['origin'].refs[branch_name])
                if override:
                    repo.heads[local_branch.name].checkout(force=True)
                else:
                    repo.heads[local_branch.name].checkout()
            else:
                raise edkrepo_exception.EdkrepoManifestInvalidException(humble.MISSING_BRANCH_COMMIT)

def patchset_branch_creation_flow(repo, repo_obj, workspace_path, manifest, global_manifest_path, override):
    json_path = os.path.join(workspace_path, "repo")
    json_path = os.path.join(json_path, "patchset_{}.json".format(os.path.basename(repo_obj.working_dir)))
    patchset = manifest.get_patchset(repo.patch_set, repo.remote_name)
    operations_list = manifest.get_patchset_operations(patchset.name, patchset.remote)
    ops = []
    for operations in operations_list:
        for operation in operations:
            ops.append(operation._asdict())

    if repo.patch_set in repo_obj.branches:
        try:
            COLLISION = is_branch_name_collision(json_path, patchset, repo_obj, global_manifest_path, ops, override)
        except edkrepo_exception.EdkrepoLocalBranchExistsException:
            raise
        if COLLISION:
            ui_functions.print_info_msg(humble.COLLISION_DETECTED.format(repo.patch_set))
            create_local_branch(repo.patch_set, patchset, global_manifest_path, manifest, repo_obj)
        else:
            repo_obj.git.checkout(repo.patch_set)
    else:
        create_local_branch(repo.patch_set, patchset, global_manifest_path, manifest, repo_obj)

def is_branch_name_collision(json_path, patchset_obj, repo, global_manifest_path, operations, override):
    repo_name = os.path.basename(repo.working_dir)
    patchset_name = patchset_obj.name
    COLLISION = False
    BRANCH_IN_JSON = False
    for branch in repo.branches:
        if str(branch) == patchset_name:
            if not os.path.isfile(json_path):
                break
            with open(json_path, 'r+') as f:
                data = json.load(f)
                patchset_data = data[repo_name]
                for patchset in patchset_data:
                    if patchset_name == patchset['parent_sha']:
                        # Do not match a patchset branch name against a daisy-chained-patchset parent_sha value
                        continue
                    if patchset_name in patchset.values():
                        BRANCH_IN_JSON = True

                        # detect change in branch
                        head = repo.git.execute(['git', 'rev-parse', patchset_name])
                        if patchset['head_sha'] != head:
                            COLLISION = True

                        # detect change in patch file
                        if patchset['patch_file']:
                            for patch in patchset['patch_file']:
                                patch_file = patch['file_name']
                                hash_of_patch_file = get_hash_of_file(os.path.normpath(os.path.join(global_manifest_path, patch_file)))
                                if patch['hash'] != hash_of_patch_file:
                                    COLLISION = True

                        # detect change in local manifest
                        if patchset['remote'] != patchset_obj.remote or patchset['parent_sha'] != patchset_obj.parent_sha \
                             or patchset['fetch_branch'] != patchset_obj.fetch_branch or operations != patchset['patchset_operations']:
                            COLLISION = True

                        if COLLISION:
                            branch.rename(patchset_name + '_' + time.strftime("%Y/%m/%d_%H_%M_%S"))
                            patchset[patchset_name] = patchset_name + '_' + time.strftime("%Y/%m/%d_%H_%M_%S")
                            f.seek(0)
                            json.dump(data, f, indent=4)
                            return True
    if not BRANCH_IN_JSON:
        if not override:
            raise edkrepo_exception.EdkrepoLocalBranchExistsException(humble.LOCAL_BRANCH_EXISTS.format(patchset_name))
        else:
            return False
    else:
        return False

def patchset_operations_similarity(initial_patchset, new_patchset, initial_manifest, new_manifest):
    return initial_manifest.get_patchset_operations(initial_patchset.name, initial_patchset.remote) \
            == new_manifest.get_patchset_operations(new_patchset.name, new_patchset.remote)

def create_repos(repos_to_create, workspace_path, manifest, global_manifest_path):
    for repo_to_create in repos_to_create:
        local_repo_path = os.path.join(workspace_path, repo_to_create.root)
        repo = Repo(local_repo_path)
        json_path = os.path.join(workspace_path, "repo")
        json_path = os.path.join(json_path, "patchset_{}.json".format(os.path.basename(repo.working_dir)))
        repo_name = os.path.basename(repo.working_dir)
        patch_set = repo_to_create.patch_set
        for branch in repo.branches:
            if str(branch) == patch_set:
                COLLISION = False
                with open(json_path, 'r+') as f:
                    data = json.load(f)
                    patchset_data = data[repo_name]
                    for patch_data in patchset_data:
                        if patch_set in patch_data.values():
                            branch.rename(patch_set + '_' + time.strftime("%Y/%m/%d_%H_%M_%S"))
                            patch_data[patch_set] = patch_set + '_' + time.strftime("%Y/%m/%d_%H_%M_%S")
                            f.seek(0)
                            json.dump(data, f, indent=4)
                            COLLISION = True
                            break
                if COLLISION:
                    patchset = manifest.get_patchset(repo_to_create.patch_set, repo_to_create.remote_name)
                    create_local_branch(patch_set, patchset, global_manifest_path, manifest, repo)

def validate_manifest_repo(manifest_repo, verbose=False, archived=False):
    print(humble.VERIFY_GLOBAL)
    if archived:
        print(humble.VERIFY_ARCHIVED)
    manifest_validation_data = edk_manifest_validation.validate_manifestrepo(manifest_repo, archived)
    manifest_repo_error = edk_manifest_validation.get_manifest_validation_status(manifest_validation_data)
    if manifest_repo_error:
        print(humble.VERIFY_GLOBAL_FAIL)
        if verbose:
            edk_manifest_validation.print_manifest_errors(manifest_validation_data)

def verify_single_manifest(cfg_file, manifest_repo, manifest_path, verbose=False):
    manifest = edk_manifest.ManifestXml(manifest_path)
    print(humble.VERIFY_PROJ.format(manifest.project_info.codename))
    index_path = os.path.join(cfg_file.manifest_repo_abs_path(manifest_repo), tool_config.CI_INDEX_FILE_NAME)
    proj_val_data = edk_manifest_validation.validate_manifestfiles([manifest_path])
    proj_val_error = edk_manifest_validation.get_manifest_validation_status(proj_val_data)
    if proj_val_error:
        if verbose:
            edk_manifest_validation.print_manifest_errors(proj_val_data)
        raise edkrepo_exception.EdkrepoManifestInvalidException(humble.VERIFY_PROJ_FAIL.format(manifest.project_info.codename))

def sort_commits(manifest, workspace_path, max_commits=None):
    colorama.init()
    repo_sources_to_log = manifest.get_repo_sources(manifest.general_config.current_combo)

    commit_dictionary = {}
    for repo_to_log in repo_sources_to_log:
        local_repo_path = os.path.join(workspace_path, repo_to_log.root)
        repo = Repo(local_repo_path)
        print("Processing {} log...".format(repo_to_log.root), end='\r')
        if max_commits:
            commit_generator = repo.iter_commits(max_count=max_commits)
        else:
            commit_generator = repo.iter_commits()
        for commit in commit_generator:
            commit_dictionary[commit] = commit.committed_date
        print(CLEAR_LINE, end='')

    sorted_commit_list = sorted(commit_dictionary, key=commit_dictionary.get, reverse=True)
    if max_commits:
        sorted_commit_list = sorted_commit_list[:max_commits]
    return sorted_commit_list


def combinations_in_manifest(manifest):
    combination_names = [c.name for c in manifest.combinations]
    combination_names.extend([c.name for c in manifest.archived_combinations])
    return combination_names


def combination_is_in_manifest(combination, manifest):
    combination_names = combinations_in_manifest(manifest)
    return combination in combination_names


def checkout(combination, global_manifest_path, verbose=False, override=False, log=None):
    workspace_path = config_factory.get_workspace_path()
    manifest = config_factory.get_workspace_manifest()

    # Create combo so we have original input and do not introduce any
    # unintended behavior by messing with parameters.
    # If no combination is provided, use the current combo.
    combo = combination if combination else manifest.general_config.current_combo
    submodule_combo = manifest.general_config.current_combo
    try:
        # Try to handle normalize combo name to match the manifest file.
        combo = workspace_maintenance.case_insensitive_single_match(combo, combinations_in_manifest(manifest))
        submodule_combo = combo
    except:
        raise edkrepo_exception.EdkrepoInvalidParametersException(humble.CHECKOUT_INVALID_COMBO)

    repo_sources = manifest.get_repo_sources(combo)
    initial_repo_sources = manifest.get_repo_sources(manifest.general_config.current_combo)

    # Disable sparse checkout
    current_repos = initial_repo_sources
    sparse_enabled = sparse_checkout_enabled(workspace_path, initial_repo_sources)

    # Determine if there is a difference in the sparse states of the two combos
    # sparse_diff = True if there is a difference in sparse enable or if there
    # is a statically defined sparse list for the combo
    sparse_diff = False
    sources_to_check = [(x, y) for x in initial_repo_sources for y in repo_sources if x.root == y.root]
    for source in sources_to_check:
        if source[0].sparse != source[1].sparse:
            sparse_diff = True
        if sparse_diff:
            break
    if set([combo, manifest.general_config.current_combo]).isdisjoint(set([data.combination for data in manifest.sparse_data])) == False :
        if combo != manifest.general_config.current_combo:
            sparse_diff =  True

    # Recompute the sparse checkout if the dynamic sparse list is being used or
    # there is a difference in the sparse settings / static sparse definition
    # between the two combos
    if sparse_enabled:
        sparse_settings = manifest.sparse_settings
        if sparse_settings is not None:
            sparse_enabled = False
    if sparse_enabled or sparse_diff:
        print(humble.SPARSE_RESET)
        reset_sparse_checkout(workspace_path, current_repos)

    # Deinit all submodules due to the potential for issues when switching
    # branches.
    if combo != manifest.general_config.current_combo:
        try:
            submodule_utils.deinit_full(workspace_path, manifest, verbose)
        except Exception as e:
            print(humble.SUBMODULE_DEINIT_FAILED)
            if verbose:
                print(e)

    print(humble.CHECKING_OUT_COMBO.format(combo))

    try:
        checkout_repos(verbose, override, repo_sources, workspace_path, manifest, global_manifest_path)
        current_repos = repo_sources
        # Update the current checkout combo in the manifest only if this
        # combination exists in the manifest
        if combination_is_in_manifest(combo, manifest):
            manifest.write_current_combo(combo)
    except edkrepo_exception.EdkrepoException as e:
        if verbose:
            traceback.print_exc()
        ui_functions.print_error_msg(e)
        print (humble.CHECKOUT_COMBO_UNSUCCESSFULL.format(combo))
        # Return to the initial combo, since there was an issue with cheking out the selected combo
        checkout_repos(verbose, override, initial_repo_sources, workspace_path, manifest, global_manifest_path)
    finally:
        submodule_utils.maintain_submodules(workspace_path, manifest, submodule_combo, verbose)
        if sparse_enabled or sparse_diff:
            print(humble.SPARSE_CHECKOUT)
            sparse_checkout(workspace_path, current_repos, manifest)

def get_latest_sha(repo, branch, remote_or_url='origin'):
    if repo is None:
        try:
            ls_remote_output = subprocess.run('git ls-remote {} refs/heads/{}'.format(remote_or_url, branch),
                                               stdout=subprocess.PIPE, universal_newlines=True, shell=True).stdout
        except:
            return None
    else:
        try:
            ls_remote_output = repo.git.ls_remote(remote_or_url, 'refs/heads/{}'.format(branch))
        except:
            return None
    if ls_remote_output == '':
        return None
    output_split = ls_remote_output.split()
    (latest_sha, ref_name) = (output_split[0], output_split[1])
    if ref_name == 'refs/heads/{}'.format(branch):
        return latest_sha
    else:
        return None

def get_full_path(file_name):
    paths = os.environ['PATH'].split(os.pathsep)
    if sys.platform == "win32":
        if os.environ['SystemRoot'] not in paths:
            paths.append(os.environ['SystemRoot'])
        if os.environ['windir'] not in paths:
            paths.append(os.environ['windir'])
    for path in paths:
        file_path = os.path.join(path, file_name)
        if os.path.isfile(file_path):
            return file_path
    return None

def update_repo_commit_template(workspace_dir, repo, repo_info, global_manifest_directory):
    # Open the local manifest and get any templates
    manifest = edk_manifest.ManifestXml(os.path.join(workspace_dir, 'repo', 'Manifest.xml'))
    templates = manifest.commit_templates

    #Check for the presence of a globally defined commit template
    global_template_in_use = False
    global_gitconfig_path = os.path.normpath(pathfix.expanduser("~/.gitconfig"))
    with git.GitConfigParser(global_gitconfig_path, read_only=False) as gitglobalconfig:
        if gitglobalconfig.has_option(section='commit', option='template'):
            gitglobalconfig.get_value(section='commit', option='template')
            global_template_in_use = True
            print(humble.COMMIT_TEMPLATE_CUSTOM_VALUE.format(repo_info.remote_name))

    # Apply the template based on current manifest
    with repo.config_writer() as cw:
        if not global_template_in_use:
            if cw.has_option(section='commit', option='template'):
                current_template = cw.get_value(section='commit', option='template').replace('"', '')
                if not current_template.startswith(os.path.normpath(global_manifest_directory).replace('\\', '/')):
                    if os.path.isfile(current_template):
                        print(humble.COMMIT_TEMPLATE_CUSTOM_VALUE.format(repo_info.remote_name))
                        return
                    else:
                        print(humble.COMMIT_TEMPLATE_NOT_FOUND.format(current_template))
                        print(humble.COMMIT_TEMPLATE_RESETTING_VALUE)

            if repo_info.remote_name in templates:
                template_path = os.path.normpath(os.path.join(global_manifest_directory, templates[repo_info.remote_name]))
                if not os.path.isfile(template_path):
                    print(humble.COMMIT_TEMPLATE_NOT_FOUND.format(template_path))
                    return
                template_path = template_path.replace('\\', '/')    # Convert to git approved path
                cw.set_value(section='commit', option='template', value='"{}"'.format(template_path))
            else:
                if cw.has_option(section='commit', option='template'):
                    cw.remove_option(section='commit', option='template')
        else:
            if cw.has_option(section='commit', option='template'):
                cw.remove_option(section='commit', option='template')

def update_editor_config(config, global_manifest_directory):
    return


def check_single_remote_connection(remote_url):
    """
    Checks the connection to a single remote using git ls-remote remote_url -q invoked via subprocess
    instead of gitpython to ensure that ssh errors are caught and handled properly on both git bash
    and windows command line"""
    print(humble.CHECKING_CONNECTION.format(remote_url))
    check_output = subprocess.Popen('git ls-remote {} -q'.format(remote_url), shell=True)
    check_output.communicate()

def find_project_in_index(project, ci_index_file, global_manifest_dir, except_message):
    """
    Finds a project in the CiIndexFile and returns the path to it within the global manifest repository.
    Raises and EdkrepoInvalidParametersException if not found"""
    try:
        proj_name = workspace_maintenance.case_insensitive_single_match(project, ci_index_file.project_list)
    except:
        proj_name = None
    if proj_name:
        ci_index_xml_rel_path = os.path.normpath(ci_index_file.get_project_xml(proj_name))
        global_manifest_path = os.path.join(global_manifest_dir, ci_index_xml_rel_path)
    elif os.path.isabs(project):
        global_manifest_path = project
    else:
        if os.path.isfile(os.path.join(os.getcwd(), project)):
            global_manifest_path = os.path.join(os.getcwd(), project)
        elif os.path.isfile(os.path.join(global_manifest_dir, project)):
            global_manifest_path = os.path.join(global_manifest_dir, project)
        elif not os.path.dirname(project):
            for dirpath, _, filenames in os.walk(global_manifest_dir):
                if project in filenames:
                    global_manifest_path = os.path.join(dirpath, project)
                    break
            else:
                raise edkrepo_exception.EdkrepoInvalidParametersException(except_message)
        else:
            raise edkrepo_exception.EdkrepoInvalidParametersException(except_message)

    return global_manifest_path

def find_less():
    use_less = False
    if sys.platform == 'win32':
        git_path = get_full_path('git.exe')
        if git_path is not None:
            less_path = os.path.join(os.path.dirname(os.path.dirname(git_path)), 'usr', 'bin', 'less.exe')
            if os.path.isfile(less_path):
                use_less = True
                return less_path, use_less
            less_path = os.path.join(os.path.dirname(os.path.dirname(os.path.dirname(git_path))), 'usr', 'bin', 'less.exe')
            if os.path.isfile(less_path):
                use_less = True
                return less_path, use_less
        return None, use_less
    else:
        use_less = False
        less_path = get_full_path('less')
        if less_path:
            use_less = True
        return less_path, use_less


def find_curl():
    if sys.platform == 'win32':
        git_path = get_full_path('git.exe')
        if git_path is not None:
            curl_path = os.path.join(os.path.dirname(os.path.dirname(git_path)), 'mingw64', 'bin', 'curl.exe')
            if os.path.isfile(curl_path):
                return curl_path
            curl_path = os.path.join(os.path.dirname(os.path.dirname(os.path.dirname(git_path))), 'mingw64', 'bin', 'curl.exe')
            if os.path.isfile(curl_path):
                return curl_path
        return None
    else:
        curl_path = get_full_path('curl')
        return curl_path

def find_git_version():
    git_version_output = subprocess.run('git --version', stdout=subprocess.PIPE, universal_newlines=True, shell=True)
    cur_git_ver_string = git_version_output.stdout
    cur_git_version = git_version.GitVersion(cur_git_ver_string)

    return cur_git_version

def get_unique_branch_name(branch_name_prefix, repo):
    branch_names = [x.name for x in repo.heads]
    if branch_name_prefix not in branch_names:
        return branch_name_prefix
    index = 1
    while True:
        branch_name = "{}-{}".format(branch_name_prefix, index)
        if branch_name not in branch_names:
            return branch_name


def get_hash_of_file(file):
    sha256 = hashlib.sha256()
    with open(file, 'rb') as f:
        while True:
            chunk = f.read(65536)
            if not chunk:
                break
            sha256.update(chunk)

        return sha256.hexdigest()

def create_local_branch(name, patchset, global_manifest_path, manifest_obj, repo):
    for branch in repo.branches:
        if name == str(branch):
            raise edkrepo_exception.EdkrepoBranchExistsException(humble.BRANCH_EXISTS.format(name))

    path = repo.working_tree_dir
    repo_path = os.path.dirname(path)
    path = os.path.join(repo_path, "repo")
    json_path = os.path.join(path, "patchset_{}.json".format(os.path.basename(repo.working_dir)))
    remote_list = manifest_obj.remotes
    operations_list = manifest_obj.get_patchset_operations(patchset.name, patchset.remote)
    REMOTE_IN_REMOTE_LIST = False
    for remote in remote_list:
        if patchset.remote == remote.name:
            REMOTE_IN_REMOTE_LIST = True
            try:
                fetch_from_remote(repo, repo.remotes.origin, patchset.fetch_branch, progress=progress_handler.GitProgressHandler())
            except:
                raise edkrepo_exception.EdkrepoFetchBranchNotFoundException(humble.FETCH_BRANCH_DOES_NOT_EXIST.format(patchset.fetch_branch))
            parent_patchsets = _list_patchset_ancestors(manifest_obj, patchset)
            _checkout_parent(patchset, name, repo, parent_patchsets)
            try:
                apply_patchset_operations(repo, operations_list, global_manifest_path, remote_list)
                head_sha = repo.git.execute(['git', 'rev-parse', 'HEAD'])
            except (edkrepo_exception.EdkrepoPatchFailedException, edkrepo_exception.EdkrepoRevertFailedException, git.GitCommandError, edkrepo_exception.EdkrepoCherryPickFailedException, edkrepo_exception.EdkrepoFetchBranchNotFoundException) as exception:
                print(exception)
                print(humble.CHECKING_OUT_DEFAULT)
                repo.git.checkout(os.path.basename(repo.git.execute(['git', 'symbolic-ref', 'refs/remotes/origin/HEAD'])))
                repo.git.execute(['git', 'branch', '-D', '{}'.format(name)])
                raise exception

    if not REMOTE_IN_REMOTE_LIST:
        raise edkrepo_exception.EdkrepoRemoteNotFoundException(humble.REMOTE_NOT_FOUND.format(patchset.remote))

    ops_list = []
    for operations in operations_list:
        for operation in operations:
            ops_list.append(operation._asdict())

    json_str = {
        patchset.name: name,
        "head_sha": head_sha,
        "remote": patchset.remote,
        "parent_sha": patchset.parent_sha,
        "fetch_branch": patchset.fetch_branch,
        "patchset_operations": ops_list,
        "patch_file": []
    }

    for operations in operations_list:
        for operation in operations:
            if operation.type == "Patch":
                json_str["patch_file"].append({
                        "file_name": operation.file,
                        "hash": get_hash_of_file(os.path.normpath(os.path.join(global_manifest_path, operation.file)))
                    })

    if not os.path.isfile(json_path):
        with open(json_path, 'w') as f:
            json.dump({os.path.basename(repo.working_dir): [json_str]}, f, indent=4)
        f.close()
    else:
        with open(json_path, "r+") as f:
            data = json.load(f)
            data[os.path.basename(repo.working_dir)].append(json_str)
            f.seek(0)
            json.dump(data, f, indent=4)
        f.close()

def _list_patchset_ancestors(manifest, patchset):
    parent_patchsets = []
    try:
        parent_patchsets.append(manifest.get_patchset(patchset.parent_sha, patchset.remote))
        while True:
            # Allow daisy-chaining PatchSet.  Continue until KeyError is caught.
            parent_patchsets.append(manifest.get_patchset(parent_patchsets[-1].parent_sha, parent_patchsets[-1].remote))
            if parent_patchsets.count(parent_patchsets[-1]) > 1:
                # Do not continue to branch creation step if a circular dependency is detected between multiple PatchSet.
                raise ValueError(PATCHSET_CIRCULAR_DEPENDENCY_ERROR.format(parent_patchsets[-1]))
    except KeyError:
        return parent_patchsets

def _checkout_parent(patchset, name, repo, parent_patchsets):
    if parent_patchsets:
        base_parent_sha = parent_patchsets[-1].parent_sha
    else:
        base_parent_sha = patchset.parent_sha

    if base_parent_sha in repo.tags:
        # tag names are prioritized over branch names
        repo.git.checkout("refs/tags/{}".format(base_parent_sha), b=name)
    elif base_parent_sha in repo.heads:
        # PatchSet should not use a branch name as the base parent_sha.
        raise edkrepo_exception.EdkrepoBranchCollidesWithParentShaException(humble.BRANCH_COLLIDES_WITH_PARENT_SHA)
    else:
        repo.git.checkout(base_parent_sha, b=name)

def is_merge_conflict(repo):
    status = repo.git.status(porcelain=True).split()
    return True if 'UU' in status else False

def apply_patchset_operations(repo, operations_list, global_manifest_path, remote_list):
    for operations in operations_list:
        for operation in operations:
            if operation.type == PATCH:
                path = os.path.normpath(os.path.join(global_manifest_path, operation.file))
                if os.path.isfile(path):
                    try:
                        repo.git.execute(['git', 'am', path, '--ignore-whitespace'])
                    except:
                        repo.git.execute(['git', 'am', '--abort'])
                        raise edkrepo_exception.EdkrepoPatchFailedException(humble.APPLYING_PATCH_FAILED.format(operation.file))
                else:
                    raise edkrepo_exception.EdkrepoPatchNotFoundException(humble.PATCHFILE_DOES_NOT_EXIST.format(operation.file))
            elif operation.type == REVERT:
                revert_command = ['git', 'revert', operation.sha, '--no-edit']
                if operation.merge_strategy == "ort_ignore-all-space":
                    revert_command.extend(['--strategy', 'ort', '--strategy-option', 'ignore-all-space'])
                elif operation.merge_strategy == "ort_theirs":
                    revert_command.extend(['--strategy', 'ort', '--strategy-option', 'theirs'])
                elif operation.merge_strategy == "ort_ours":
                    revert_command.extend(['--strategy', 'ort', '--strategy-option', 'ours'])
                try:
                    repo.git.execute(revert_command)
                except:
                    if is_merge_conflict(repo):
                        repo.git.execute(['git', 'revert', '--abort'])
                    raise edkrepo_exception.EdkrepoRevertFailedException(humble.APPLYING_REVERT_FAILED.format(operation.sha))
            else:
                cherrypick_command = ['git', 'cherry-pick', operation.sha, '-x']
                if operation.merge_strategy == "ort_ignore-all-space":
                    cherrypick_command.extend(['--strategy', 'ort', '--strategy-option', 'ignore-all-space'])
                elif operation.merge_strategy == "ort_theirs":
                    cherrypick_command.extend(['--strategy', 'ort', '--strategy-option', 'theirs'])
                elif operation.merge_strategy == "ort_ours":
                    cherrypick_command.extend(['--strategy', 'ort', '--strategy-option', 'ours'])
                if operation.source_remote:
                    REMOTE_FOUND = False
                    for remote in remote_list:
                        if operation.source_remote == remote.name:
                            REMOTE_FOUND = True
                            try:
                                repo.git.execute(['git', 'remote', 'add', operation.source_remote, remote.url])
                            except :
                                raise edkrepo_exception.EdkrepoRemoteAddException(humble.REMOTE_CREATION_FAILED.format(operation.source_remote))
                            try:
                                repo.git.execute(['git', 'fetch', operation.source_remote, operation.source_branch])
                            except:
                                try:
                                    repo.git.execute(['git', 'remote', 'remove', operation.source_remote])
                                except:
                                    pass
                                raise edkrepo_exception.EdkrepoFetchBranchNotFoundException(humble.FETCH_BRANCH_DOES_NOT_EXIST.format(operation.source_branch))
                            try:
                                repo.git.execute(cherrypick_command)
                            except:
                                if is_merge_conflict(repo):
                                    repo.git.execute(['git', 'cherry-pick', '--abort'])
                                raise edkrepo_exception.EdkrepoCherryPickFailedException(humble.APPLYING_CHERRY_PICK_FAILED.format(operation.sha))
                            finally:
                                try:
                                    repo.git.execute(['git', 'remote', 'remove', operation.source_remote])
                                except:
                                    raise edkrepo_exception.EdkrepoRemoteRemoveException(humble.REMOVE_REMOTE_FAILED.format(operation.source_remote))
                    if not REMOTE_FOUND:
                        raise edkrepo_exception.EdkrepoRemoteNotFoundException(humble.REMOTE_NOT_FOUND.format(operation.source_remote))
                else:
                    try:
                        fetch_from_remote(repo, repo.remotes.origin, operation.source_branch)
                    except:
                        raise edkrepo_exception.EdkrepoFetchBranchNotFoundException(humble.FETCH_BRANCH_DOES_NOT_EXIST.format(operation.source_branch))
                    try:
                        repo.git.execute(cherrypick_command)
                    except:
                        if is_merge_conflict(repo):
                            repo.git.execute(['git', 'cherry-pick', '--abort'])
                        raise edkrepo_exception.EdkrepoCherryPickFailedException(humble.APPLYING_CHERRY_PICK_FAILED.format(operation.sha))


def get_git_config_email():
    git_email_output = subprocess.run('git config user.email', stdout=subprocess.PIPE, universal_newlines=True, shell=True)
    return git_email_output.stdout


def get_netrc_path():
    netrc_path = None
    home_dir = pathfix.expanduser('~')
    if os.path.isfile(os.path.join(home_dir, '.netrc')):
        netrc_path = os.path.join(home_dir, '.netrc')
    elif os.path.isfile(os.path.join(home_dir, '_netrc')):
        netrc_path = os.path.join(home_dir, '_netrc')
    if not netrc_path:
        raise edkrepo_exception.EdkrepoWarningException(humble.NETRC_NOT_FOUND)
    return netrc_path

def get_touched_files(repo, rev1, rev2):
    touched = set()
    commit = repo.commit(rev1)
    for node in commit.diff(rev2):
        if node.a_path:
            touched.add(node.a_path)
        if node.b_path:
            touched.add(node.b_path)
    return touched

def get_commits_ahead(repo, rev1, rev2):
    return repo.iter_commits(
        "{}..{}".format(
            rev1,
            rev2))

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

def fetch_from_remote(repo, remote, *args, _repack_attempted=False, _prune_attempted=False, **kwargs):
    """
    Fetch from a remote, automatically pruning stale remote-tracking refs on failure.

    On case-insensitive filesystems, if the prune itself fails due to
    case-conflicting ref names in the local .git directory,
    scrub_repo_case_conflicts() is called before retrying the prune.

    Args:
        repo:     GitPython Repo object
        remote:   GitPython Remote object (e.g. repo.remotes.origin)
        *args:    Optional refspec arguments forwarded to remote.fetch()
        **kwargs: Optional keyword arguments forwarded to remote.fetch() (e.g. progress=)
    """
    try:
        return remote.fetch(*args, **kwargs)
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
            return fetch_from_remote(repo, remote, *args, _repack_attempted=True, _prune_attempted=_prune_attempted, **kwargs)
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
            return fetch_from_remote(repo, remote, *args, _repack_attempted=_repack_attempted, _prune_attempted=True, **kwargs)
        else:
            raise

def get_proxy_str():
    proxy_out = subprocess.run('git config --global --get-urlmatch http https://github.com',
                                        stdout=subprocess.PIPE, universal_newlines=True, shell=True)
    proxy_dict = dict(line.split(' ', 1) for line in proxy_out.stdout.split('\n')[:-1])
    try:
        proxy_str = proxy_dict['http.proxy']
    except KeyError:
        raise edkrepo_exception.EdkrepoProxyNotSetException(humble.PROXY_STR_NOT_FOUND)
    return proxy_str
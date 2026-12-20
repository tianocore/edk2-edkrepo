#!/usr/bin/env python3
#
## @file
# manifest_repo_list.py
#
# Copyright (c) 2026, Intel Corporation. All rights reserved.<BR>
# SPDX-License-Identifier: BSD-2-Clause-Patent
#

def detect_manifest_repo_conflicts_duplicates(edkrepo_cfg, edkrepo_user_cfg):
    '''
    Determines whether there is are conflicting or duplicated manifest
    repositories listed in the edkrepo.cfg and the edkrepo_user.cfg.
    '''
    conflicts = []
    duplicates = []
    if not edkrepo_user_cfg.manifest_repo_list:
        return conflicts, duplicates
    else:
        config_repos = set(edkrepo_cfg.manifest_repo_list)
        user_cfg_repos = set(edkrepo_user_cfg.manifest_repo_list)
    if config_repos.isdisjoint(user_cfg_repos):
        return conflicts, duplicates
    else:
        for repo in config_repos.intersection(user_cfg_repos):
            if edkrepo_cfg.get_manifest_repo_url(repo) != edkrepo_user_cfg.get_manifest_repo_url(repo):
                conflicts.append(repo)
            elif edkrepo_cfg.get_manifest_repo_branch(repo) != edkrepo_user_cfg.get_manifest_repo_branch(repo):
                conflicts.append(repo)
            elif edkrepo_cfg.get_manifest_repo_local_path(repo) != edkrepo_user_cfg.get_manifest_repo_local_path(repo):
                conflicts.append(repo)
            else:
                duplicates.append(repo)
    return conflicts, duplicates

def list_available_manifest_repos(edkrepo_cfg, edkrepo_user_cfg):
    '''
    Checks for conflicts/duplicates within all manifest repositories defined in
    both the edkrepo.cfg and the edkrepo_user.cfg and returns a list of available
    manifest_repos for each and a list of conflicting manifest repository entries.
    '''
    cfg_man_repos = []
    user_cfg_man_repos = []
    conflicts, duplicates = detect_manifest_repo_conflicts_duplicates(edkrepo_cfg, edkrepo_user_cfg)
    if not conflicts and not duplicates:
        cfg_man_repos.extend(edkrepo_cfg.manifest_repo_list)
        user_cfg_man_repos.extend(edkrepo_user_cfg.manifest_repo_list)
    elif conflicts:
        for conflict in conflicts:
            # In the case of a conflict do not pull conflicting repo
            cfg_man_repos.extend(edkrepo_cfg.manifest_repo_list)
            cfg_man_repos.remove(conflict)
            user_cfg_man_repos.extend(edkrepo_user_cfg.manifest_repo_list)
            user_cfg_man_repos.remove(conflict)
    elif duplicates:
        for duplicate in duplicates:
            # the duplicate needs to be ignored in on of the repo lists so it is
            # not cloned/pulled twice
            cfg_man_repos.extend(edkrepo_cfg.manifest_repo_list)
            user_cfg_man_repos.extend(edkrepo_user_cfg.manifest_repo_list)
            user_cfg_man_repos.remove(duplicate)
    return cfg_man_repos, user_cfg_man_repos, conflicts

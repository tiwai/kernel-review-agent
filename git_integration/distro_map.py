"""Map distro commits (e.g. kernel-source.git) to the commits of the reviewed tree.

With --key-by distro the commits to review are given as distro commits, IDs or
ranges of the patch repository.  The reviewed (expanded) tree carries the
distro commit of each of its commits as a 'suse-commit:' trailer, so the
mapping is read from the history of the target branch of that tree.
"""

import os
import subprocess
from typing import Dict, List, Optional, Tuple

from .branch_ref import resolve_branch_ref

TRAILER_KEY = 'suse-commit'


class DistroResolver:
    def __init__(self, tree_dir: str, patch_repo: str, target_branch: str):
        self.tree_dir = tree_dir or '.'
        self.patch_repo = os.path.expanduser(patch_repo)
        self.target_branch = target_branch

    def _patch_git(self, args: List[str]) -> Optional[str]:
        try:
            r = subprocess.run(['git', '-C', self.patch_repo] + args,
                               capture_output=True, text=True)
        except OSError as e:
            raise ValueError(f"cannot run git in {self.patch_repo}: {e}")
        return r.stdout if r.returncode == 0 else None

    def expand(self, arg: str) -> Tuple[List[str], bool]:
        """(distro commit IDs, was a range) of a ref or range of the patch repo.

        Ranges are listed oldest first, without merge commits.
        """
        if '..' in arg:
            out = self._patch_git(['rev-list', '--reverse', '--no-merges', arg])
            if out is None:
                raise ValueError(f"invalid range {arg!r} in {self.patch_repo}")
            return [line.strip() for line in out.split('\n') if line.strip()], True
        out = self._patch_git(['rev-parse', '--verify', '--quiet', arg + '^{commit}'])
        if not out or not out.strip():
            raise ValueError(f"{arg!r} is not a commit of {self.patch_repo}")
        return [out.strip()], False

    def tree_ref(self) -> str:
        ref = resolve_branch_ref(self.tree_dir, self.target_branch)
        if not ref:
            raise ValueError(
                f"target branch {self.target_branch!r} (or origin/{self.target_branch}) "
                f"not found in {os.path.abspath(self.tree_dir)}")
        return ref

    def to_tree(self, ids: List[str]) -> Tuple[Dict[str, str], List[str]]:
        """({distro commit: tree commit}, [distro commits without a tree commit]).

        Scans the target branch newest first and stops once all are found.
        """
        wanted = set(ids)
        found: Dict[str, str] = {}
        if wanted:
            proc = subprocess.Popen(
                ['git', '-C', self.tree_dir, 'log',
                 f'--format=%H %(trailers:key={TRAILER_KEY},valueonly,separator=%x20)',
                 self.tree_ref()],
                stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, text=True)
            try:
                for line in proc.stdout:
                    parts = line.split()
                    for distro in parts[1:]:
                        if distro in wanted and distro not in found:
                            found[distro] = parts[0]
                    if len(found) == len(wanted):
                        break
            finally:
                proc.stdout.close()
                if proc.poll() is None:
                    proc.terminate()
                proc.wait()
        return found, [i for i in ids if i not in found]

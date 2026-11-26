"""Resolve a user-given branch name to a ref of a repository."""

import subprocess
from typing import Optional


def _exists(repo: str, ref: str) -> bool:
    try:
        r = subprocess.run(
            ['git', '-C', repo, 'rev-parse', '--verify', '--quiet', ref + '^{commit}'],
            capture_output=True, text=True)
    except OSError:
        return False
    return r.returncode == 0


def resolve_branch_ref(repo: str, name: Optional[str]) -> Optional[str]:
    """Ref for a branch name of the repository, or None if it has none.

    The name is used as given when it exists (e.g. a local test branch, or an
    explicit origin/SL-16.0); otherwise origin/<name> is tried as a fallback.
    """
    if not name:
        return None
    name = name.strip()
    if name.startswith('refs/remotes/'):
        name = name[len('refs/remotes/'):]
    candidates = [name]
    if not name.startswith('origin/'):
        candidates.append('origin/' + name)
    for ref in candidates:
        if _exists(repo or '.', ref):
            return ref
    return None

"""Which commit ID a review is filed under (--key-by).

'commit' (default): reviews are keyed by the reviewed commit itself.
'distro': reviews are keyed by the commit named by the commit's distro-commit
tag (for an expanded SUSE tree: the kernel-source.git commit); the reviewed
commit's own ID is kept only as the secondary 'tree-commit'.

Shared by the agent, the DB converter and list-open-reviews.
"""

import os
import re
from typing import Callable, Dict, List, Optional, Union

KEY_BY_CHOICES = ('commit', 'distro')
TREE_COMMIT_KEY = 'tree-commit'

_HEX_TOKEN_RE = re.compile(r'(?<![0-9A-Za-z])[0-9a-f]{7,40}(?![0-9A-Za-z])')
MIN_ABBREV = 12


class MissingDistroCommit(Exception):
    """--key-by distro, but the commit has no distro-commit tag"""


def resolve_review_id(commit, key_by: str) -> Optional[str]:
    """Set commit.review_id according to key_by and return it (None in 'commit' mode)."""
    if key_by != 'distro':
        commit.review_id = None
        return None
    if not getattr(commit, 'distro_commit', None):
        raise MissingDistroCommit(
            f"commit {commit.sha[:12]} has no distro-commit tag "
            "(needed by --key-by distro)")
    commit.review_id = commit.distro_commit
    return commit.review_id


def review_id_of(commit) -> str:
    return getattr(commit, 'review_id', None) or commit.sha


def review_dir(output_dir: str, commit) -> str:
    """<output-dir>/<id[:2]>/<id>"""
    rid = review_id_of(commit)
    return os.path.join(output_dir, rid[:2], rid)


def tree_sha(data: Dict) -> Optional[str]:
    """Git object ID (in the reviewed tree) of a stored review dict."""
    return data.get(TREE_COMMIT_KEY) or data.get('sha') or data.get('commit')


Mapping = Union[Dict[str, str], Callable[[str], Optional[str]]]


def _lookup(mapping: Mapping, token: str) -> Optional[str]:
    if callable(mapping):
        return mapping(token)
    for full, new in mapping.items():
        if full.startswith(token):
            return new
    return None


def remap_ids(text, mapping: Mapping):
    """Replace commit IDs (7+ hex chars, full or abbreviated) found in mapping.

    mapping is {full-old-id: new-id} or a callable(token) -> new-id or None.
    The result keeps the token length, but at least MIN_ABBREV characters.
    """
    if not isinstance(text, str) or not text:
        return text

    def sub(m):
        token = m.group(0)
        new = _lookup(mapping, token)
        if not new:
            return token
        return new[:max(len(token), MIN_ABBREV)]

    return _HEX_TOKEN_RE.sub(sub, text)


def _remap_value(value, mapping):
    if isinstance(value, str):
        return remap_ids(value, mapping)
    if isinstance(value, list):
        return [_remap_value(v, mapping) for v in value]
    return value


def remap_findings(findings: List[Dict], summary: Optional[str], mapping: Mapping):
    """Copies of findings/summary with commit IDs in the text fields remapped."""
    out = []
    for f in findings or []:
        g = dict(f)
        for key in ('message', 'evidence', 'reason'):
            if key in g:
                g[key] = _remap_value(g[key], mapping)
        out.append(g)
    return out, remap_ids(summary, mapping) if summary else summary


def stored_ids(inline: Optional[Dict], pre: Optional[Dict]):
    """(tree_sha, review_id) of a stored review.

    review_id is None for reviews keyed by the commit itself.  inline is a
    review-inline.json style dict, pre a review-pre-verification.json dict.
    """
    inline = inline or {}
    pre = pre or {}
    tree = inline.get(TREE_COMMIT_KEY) or pre.get(TREE_COMMIT_KEY)
    if tree:
        return tree, (inline.get('commit') or pre.get('sha'))
    return (inline.get('commit') or pre.get('sha') or ''), None

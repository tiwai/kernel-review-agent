"""Git integration module for kernel review agent."""

from .commit_extractor import CommitExtractor, Commit, MultiRepoExtractor
from .source_utils import git_ref_for_commit, extract_function
from .branch_ref import resolve_branch_ref

__all__ = ['CommitExtractor', 'Commit', 'MultiRepoExtractor',
           'git_ref_for_commit', 'extract_function', 'resolve_branch_ref']

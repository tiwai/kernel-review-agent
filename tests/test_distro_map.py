#!/usr/bin/env python3
"""Tests for distro commits as input of --key-by distro (git_integration/distro_map.py)."""

import os
import sys
import tempfile
import unittest
from types import SimpleNamespace

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

import kernel_review_agent as agent
from git_integration import DistroResolver
from test_fix_checker import commit_file, git, make_repo


class DistroMapTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        root = self.tmp.name
        self.patch = make_repo(os.path.join(root, 'ks'))
        self.tree = make_repo(os.path.join(root, 'tree'))
        self.base = commit_file(self.patch, 'f', '0\n', 'base')
        # distro commits d1..d3 on the patch repo, d3 has no tree commit
        self.d = [commit_file(self.patch, 'f', f'{i}\n', f'patch {i}') for i in (1, 2, 3)]
        self.other = commit_file(self.tree, 'g', 'x\n', 'tree base')
        self.t = [commit_file(self.tree, 'g', f'{i}\n', f'patch {i}\n\nsuse-commit: {self.d[i - 1]}')
                  for i in (1, 2)]
        git(self.tree, 'update-ref', 'refs/remotes/origin/B', 'HEAD')
        self.r = DistroResolver(self.tree, self.patch, 'B')

    def tearDown(self):
        self.tmp.cleanup()

    def test_expand(self):
        self.assertEqual(self.r.expand(f'{self.base}..master'), (self.d, True))
        self.assertEqual(self.r.expand(self.d[1]), ([self.d[1]], False))
        self.assertEqual(self.r.expand('master'), ([self.d[2]], False))
        with self.assertRaises(ValueError):
            self.r.expand('nonexistent')
        with self.assertRaises(ValueError):
            self.r.expand('nonexistent..master')

    def test_expand_drops_merges(self):
        git(self.patch, 'checkout', '-q', '-b', 'side', self.base)
        side = commit_file(self.patch, 'h', '1\n', 'side')
        git(self.patch, 'checkout', '-q', 'master')
        git(self.patch, 'merge', '-q', '--no-ff', '-m', 'merge', 'side')
        ids, _ = self.r.expand(f'{self.base}..master')
        self.assertIn(side, ids)
        self.assertEqual(len(ids), 4)           # 3 patches + side, no merge commit

    def test_to_tree(self):
        m, missing = self.r.to_tree(self.d)
        self.assertEqual(m, {self.d[0]: self.t[0], self.d[1]: self.t[1]})
        self.assertEqual(missing, [self.d[2]])
        self.assertEqual(self.r.to_tree([self.d[1]]), ({self.d[1]: self.t[1]}, []))
        self.assertEqual(self.r.to_tree([]), ({}, []))

    def test_missing_branch(self):
        with self.assertRaises(ValueError):
            DistroResolver(self.tree, self.patch, 'nope').to_tree(self.d)

    def test_plain_branch_name_as_given(self):
        git(self.tree, 'branch', 'testing')
        git(self.tree, 'update-ref', '-d', 'refs/remotes/origin/B')
        self.assertEqual(DistroResolver(self.tree, self.patch, 'testing').to_tree([self.d[0]])[0],
                         {self.d[0]: self.t[0]})

    def args(self, commits, key_by='distro'):
        return SimpleNamespace(commit=commits, key_by=key_by, verbose=False,
                               distro_resolver=self.r if key_by == 'distro' else None)

    def test_expand_commit_args_distro(self):
        git_ = SimpleNamespace(expand_range=None)
        out = agent.expand_commit_args(self.args([f'{self.base}..master']), git_)
        self.assertEqual(out, self.t)            # d3 skipped
        self.assertEqual(agent.expand_commit_args(self.args([f'{self.base}..master']), git_,
                                                  need_tree=False), self.d)
        self.assertEqual(agent.expand_commit_args(self.args([self.d[0], self.d[1]]), git_), self.t)
        with self.assertRaises(ValueError):      # named explicitly, no tree commit
            agent.expand_commit_args(self.args([self.d[2]]), git_)

    def test_expand_commit_args_commit_mode(self):
        git_ = SimpleNamespace(expand_range=lambda a: [a, a + '!'])
        self.assertEqual(agent.expand_commit_args(self.args(['x'], 'commit'), git_), ['x', 'x!'])


if __name__ == '__main__':
    unittest.main()

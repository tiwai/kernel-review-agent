import os
import sys
import unittest
from unittest import mock

sys.path.insert(0, os.path.join(os.path.dirname(__file__), '..'))

from analysis.workflow import ReviewWorkflow
from analysis.hybrid_workflow import HybridReviewWorkflow


class SkipStepsTest(unittest.TestCase):
    def _bare(self, cls, skip_steps=None, skip_verification=False):
        # Bypass __init__ side effects; only exercise the skip-set logic
        with mock.patch.object(cls, '__init__', lambda self, *a, **k: None):
            wf = cls()
        ReviewWorkflow.__init__(
            wf, mock.Mock(), mock.Mock(), mock.Mock(),
            skip_verification=skip_verification, skip_steps=skip_steps)
        return wf

    def test_skip_verification_implies_verify(self):
        wf = self._bare(ReviewWorkflow, skip_verification=True)
        self.assertIn('verify', wf.skip_steps)
        self.assertTrue(wf.skip_verification)

    def test_verify_step_sets_skip_verification(self):
        wf = self._bare(ReviewWorkflow, skip_steps={'verify'})
        self.assertTrue(wf.skip_verification)

    def test_other_steps_keep_verification(self):
        wf = self._bare(ReviewWorkflow, skip_steps={'skeptic'})
        self.assertFalse(wf.skip_verification)

    def test_skeptic_skipped_in_reverify_hook(self):
        wf = self._bare(HybridReviewWorkflow, skip_steps={'skeptic'})
        wf.verbose = False
        wf._free_form_skeptic_pass = mock.Mock()
        wf._check_later_fixes = mock.Mock()
        result = mock.Mock(findings=[{'type': 'x'}])
        wf._post_verify_hook(mock.Mock(), result)
        wf._free_form_skeptic_pass.assert_not_called()
        wf._check_later_fixes.assert_called_once()


if __name__ == '__main__':
    unittest.main()

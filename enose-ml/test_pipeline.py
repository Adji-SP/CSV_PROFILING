import unittest

import numpy as np
import torch

from model import TCN
from pipeline import split, windows


class PipelineTests(unittest.TestCase):
    def setUp(self):
        self.seconds = np.arange(30 * 600)
        self.sensors = np.broadcast_to(self.seconds[:, None], (len(self.seconds), 16))
        self.targets = np.zeros((len(self.seconds), 2))
        self.targets[2400:2490, 0] = 550

    def test_extrapolation_excludes_high_targets_and_protects_reference(self):
        _, owners = split(self.seconds, self.targets, "C", 42, 600, 60, 500)
        self.assertTrue(np.all(owners[2400:2460] == -1))
        self.assertTrue(np.all(owners[2460:2490] == 2))
        self.assertFalse(np.any(self.targets[np.isin(owners, [0, 1]), 0] >= 500))
        for method in ("A", "B"):
            _, other = split(self.seconds, self.targets, method, 42, 600, 60, 500)
            np.testing.assert_array_equal(other == 3, owners == 3)

    def test_windows_respect_embargo_and_gaps(self):
        keep = self.seconds != 2450
        seconds = self.seconds[keep]
        sensors = self.sensors[keep]
        targets = self.targets[keep]
        _, owners = split(seconds, targets, "C", 42, 600, 60, 500)
        data, _, ends = windows(seconds, sensors, targets, owners, 2, 1)
        np.testing.assert_array_equal(data[:, :, 0], ends[:, None] - np.arange(62, -1, -1))
        self.assertTrue(np.all(data[:, 0, 0] >= 2460))

    def test_temporal_stack_has_no_future_dependency_during_inference(self):
        torch.set_num_threads(2)
        model = TCN().eval()
        a = torch.randn(1, 16, 63)
        b = a.clone()
        b[:, :, 40:] += 100
        with torch.no_grad():
            torch.testing.assert_close(model.temporal(a)[:, :, :40], model.temporal(b)[:, :, :40])


if __name__ == "__main__":
    unittest.main()

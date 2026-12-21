"""Which GPU torch can use is read from torch itself (core/ai/compute_device)."""

from __future__ import annotations

from unittest.mock import patch

import pytest

from core.ai import compute_device

torch = pytest.importorskip("torch")


def test_an_amd_gpu_through_rocm_is_seen_as_a_gpu():
    # ROCm builds set torch.version.hip and leave torch.version.cuda empty.
    with patch("torch.version.cuda", None), patch("torch.version.hip", "7.2.0", create=True), \
            patch("torch.cuda.is_available", return_value=True), \
            patch("torch.cuda.get_device_name", return_value="AMD Radeon Graphics"):
        assert compute_device._torch_view()["cuda"] == [True, "AMD Radeon Graphics", None]


def test_a_cpu_build_reports_no_gpu_support():
    with patch("torch.version.cuda", None), patch("torch.version.hip", None, create=True):
        assert compute_device._torch_view()["cuda"] == [False, None, "cpu_image"]

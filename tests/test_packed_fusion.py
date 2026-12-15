"""PackedVoxelFusion must reproduce the reference VoxelFusion exactly."""
import numpy as np
import pytest

from rt_mapping.alignment.estimators import AlignmentError
from rt_mapping.fusion.packed import PackedVoxelFusion
from rt_mapping.fusion.voxel import VoxelFusion


@pytest.mark.parametrize("voxel_size", [0.01, 0.02, 0.1])
def test_matches_reference_over_many_batches(voxel_size):
    rng = np.random.default_rng(0)
    reference, packed = VoxelFusion(voxel_size), PackedVoxelFusion(voxel_size)
    for size in (500, 1, 0, 2000, 800):
        points = rng.uniform(-0.5, 0.5, (size, 3))
        reference.add(points)
        packed.add(points)
    for minimum in (1, 2, 5):
        expected, expected_counts = reference.cloud(minimum)
        actual, actual_counts = packed.cloud(minimum)
        np.testing.assert_array_equal(actual, expected)
        np.testing.assert_array_equal(actual_counts, expected_counts)
    assert packed.input_points == reference.input_points
    assert len(packed) == len(reference.cloud()[0])


def test_colour_is_averaged_per_voxel_and_slots_are_stable():
    fusion = PackedVoxelFusion(1.0)
    first = fusion.add(np.array([[5.5, 0.5, 0.5]]), np.array([[10, 20, 30]]))
    fusion.add(np.array([[-5.5, 0.5, 0.5]]), np.array([[1, 2, 3]]))
    again = fusion.add(np.array([[5.6, 0.5, 0.5]]), np.array([[30, 40, 50]]))
    assert first.tolist() == again.tolist() == [0]
    points, colors, counts = fusion.voxels(first)
    np.testing.assert_allclose(points, [[5.55, 0.5, 0.5]])
    np.testing.assert_array_equal(colors, [[20, 30, 40]])
    assert counts.tolist() == [2]
    # cloud() is ordered by voxel coordinate, not by insertion.
    np.testing.assert_array_equal(fusion.colored_cloud()[1], [[1, 2, 3], [20, 30, 40]])


def test_capacity_error_leaves_map_unchanged():
    fusion = PackedVoxelFusion(1.0, max_voxels=1)
    fusion.add(np.zeros((1, 3)))
    with pytest.raises(AlignmentError, match="voxel limit"):
        fusion.add(np.array([[0.0, 0, 0], [3.0, 0, 0]]))
    assert len(fusion) == 1 and fusion.cloud()[1].tolist() == [1]


@pytest.mark.parametrize("bad", [np.zeros((3, 2)), np.full((1, 3), np.nan), np.full((1, 3), 1e9)])
def test_rejects_invalid_points(bad):
    with pytest.raises(ValueError):
        PackedVoxelFusion().add(bad)

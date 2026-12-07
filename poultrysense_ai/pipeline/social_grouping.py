"""Body-size-normalized spatial grouping and isolation analysis.

Adapted from Saman-Asghari/Poultry-Detection-Tracking-Behavioral-Analysis
(`compute_grouping_per_frame` using scipy cKDTree + connected_components) and
optimized for real-time per-frame inference without pandas overhead.
"""

from collections import Counter
import numpy as np
from scipy.spatial import cKDTree
from scipy.sparse import coo_matrix
from scipy.sparse.csgraph import connected_components


def compute_flock_grouping(
    display_items,
    frame_width=640,
    distance_multiplier=2.0,
    min_threshold_px=None,
):
    """Compute per-bird cluster size, isolation flag, and nearest-neighbor distance.

    Args:
        display_items: Sequence of dicts containing ``cx``, ``cy``, and ``box`` ([x1, y1, x2, y2]).
        frame_width: Frame width in pixels used as fallback when box widths are unavailable.
        distance_multiplier: Multiple of mean bird bounding-box width defining neighbor links.
        min_threshold_px: Optional minimum link radius in pixels.

    Returns:
        List of dicts aligned 1:1 with ``display_items``:
        ``{"group_size": int, "is_alone": bool, "nearest_neighbor_dist": float | None}``.
    """
    n = len(display_items)
    if n == 0:
        return []
    if n == 1:
        # Single bird in view: never falsely flag as isolated.
        return [{"group_size": 1, "is_alone": False, "nearest_neighbor_dist": None}]

    coords = np.array(
        [[float(item["cx"]), float(item["cy"])] for item in display_items],
        dtype=np.float64,
    )

    widths = []
    for item in display_items:
        box = item.get("box")
        if box is not None and len(box) >= 4:
            w = float(box[2]) - float(box[0])
            if w > 0.0:
                widths.append(w)

    if widths:
        threshold = float(distance_multiplier) * float(np.mean(widths))
    else:
        threshold = 0.25 * float(max(1, frame_width))

    if min_threshold_px is not None:
        threshold = max(threshold, float(min_threshold_px))

    tree = cKDTree(coords)
    dists, _ = tree.query(coords, k=2)
    nearest_dists = dists[:, 1]

    pairs = tree.query_pairs(r=threshold, output_type="ndarray")
    if len(pairs) > 0:
        row = np.concatenate([pairs[:, 0], pairs[:, 1]])
        col = np.concatenate([pairs[:, 1], pairs[:, 0]])
        adjacency = coo_matrix((np.ones(len(row)), (row, col)), shape=(n, n))
        _, labels = connected_components(adjacency, directed=False)
    else:
        labels = np.arange(n)

    counts = Counter(labels.tolist())
    results = []
    for idx in range(n):
        gsize = int(counts[int(labels[idx])])
        results.append(
            {
                "group_size": gsize,
                "is_alone": gsize == 1,
                "nearest_neighbor_dist": round(float(nearest_dists[idx]), 1),
            }
        )
    return results

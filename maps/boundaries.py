"""Helpers for applying user-drawn boundary masks to rendered map grids."""

from hashlib import blake2b

import numpy as np


def get_boundary_mask_alpha(mask_image, grid_x, grid_y):
    if mask_image is None:
        return None

    width = grid_x.shape[0]
    height = grid_x.shape[1]
    alpha_image = mask_image.convert("RGBA").getchannel("A")
    alpha_image = alpha_image.resize((width, height))
    alpha = np.asarray(alpha_image, dtype=float).T / 255.0
    return np.clip(alpha, 0.0, 1.0)


def boundary_mask_fingerprint(mask_image):
    if mask_image is None:
        return None

    alpha = mask_image.convert("RGBA").getchannel("A")
    return alpha.size, blake2b(alpha.tobytes(), digest_size=16).digest()

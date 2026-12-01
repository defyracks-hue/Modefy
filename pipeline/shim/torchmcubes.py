import numpy as np
import torch
import mcubes


def marching_cubes(volume, level):
    if isinstance(volume, torch.Tensor):
        arr = volume.detach().cpu().numpy()
    else:
        arr = np.asarray(volume)
    arr = np.ascontiguousarray(arr, dtype=np.float32)
    verts, faces = mcubes.marching_cubes(arr, float(level))
    verts = verts[:, [2, 1, 0]]
    return torch.from_numpy(verts.astype(np.float32)), torch.from_numpy(faces.astype(np.int64))

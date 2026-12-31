"""小さなテストデータ (箱の周りの流れ。外側はOpenFOAMと同じ多面体セルを含む) を作る。"""
import sys
from pathlib import Path

import numpy as np
from vtkmodules.util.numpy_support import numpy_to_vtk, vtk_to_numpy
from vtkmodules.vtkCommonCore import vtkIdList, vtkPoints
from vtkmodules.vtkCommonDataModel import VTK_HEXAHEDRON, VTK_POLYHEDRON, vtkUnstructuredGrid
from vtkmodules.vtkIOXML import vtkXMLUnstructuredGridWriter

HEX_FACES = ((0, 3, 2, 1), (4, 5, 6, 7), (0, 1, 5, 4), (1, 2, 6, 5), (2, 3, 7, 6), (3, 0, 4, 7))


def make_grid(n=24, phase=0.0, polyhedra=True):
    """領域 [0,4]x[0,2]x[0,2]、中央付近に箱 [1,1.5]x[0.75,1.25]x[0,0.5] の穴。"""
    nx, ny, nz = 2 * n, n, n
    x, y, z = np.meshgrid(np.linspace(0, 4, nx + 1), np.linspace(0, 2, ny + 1),
                          np.linspace(0, 2, nz + 1), indexing="ij")
    xyz = np.stack([x, y, z], axis=-1).reshape(-1, 3)
    pid = lambda i, j, k: (i * (ny + 1) + j) * (nz + 1) + k
    grid = vtkUnstructuredGrid()
    pts = vtkPoints()
    pts.SetData(numpy_to_vtk(xyz, deep=True))
    grid.SetPoints(pts)
    for i in range(nx):
        for j in range(ny):
            for k in range(nz):
                cx, cy, cz = (i + .5) * 4 / nx, (j + .5) * 2 / ny, (k + .5) * 2 / nz
                if 1 < cx < 1.5 and .75 < cy < 1.25 and cz < .5:
                    continue
                c = [pid(i, j, k), pid(i+1, j, k), pid(i+1, j+1, k), pid(i, j+1, k),
                     pid(i, j, k+1), pid(i+1, j, k+1), pid(i+1, j+1, k+1), pid(i, j+1, k+1)]
                ids = vtkIdList()
                if polyhedra and cx > 2:
                    ids.InsertNextId(6)
                    for f in HEX_FACES:
                        ids.InsertNextId(4)
                        for q in f:
                            ids.InsertNextId(c[q])
                    grid.InsertNextCell(VTK_POLYHEDRON, ids)
                else:
                    for q in c:
                        ids.InsertNextId(q)
                    grid.InsertNextCell(VTK_HEXAHEDRON, ids)
    u = np.stack([1 + 0 * xyz[:, 0], 0.4 * np.sin(2 * xyz[:, 0] + phase), 0.2 * np.cos(2 * xyz[:, 0])], axis=1)
    eps = 1e-9
    wall = ((xyz[:, 0] > 1 - eps) & (xyz[:, 0] < 1.5 + eps) & (xyz[:, 1] > .75 - eps)
            & (xyz[:, 1] < 1.25 + eps) & (xyz[:, 2] < .5 + eps))
    u[wall] = 0
    for name, v in (("U", u), ("p", xyz[:, 0] * 10 + phase)):
        a = numpy_to_vtk(np.ascontiguousarray(v, dtype=np.float32), deep=True)
        a.SetName(name)
        grid.GetPointData().AddArray(a)
    return grid


def write(grid, path):
    w = vtkXMLUnstructuredGridWriter()
    w.SetFileName(str(path))
    w.SetInputData(grid)
    w.Write()


def make_pipe(n=20):
    """断面が円の管 (内部流れ)。"""
    grid = make_grid(n, polyhedra=False)
    full = vtkUnstructuredGrid()
    xyz = vtk_to_numpy(grid.GetPoints().GetData()).copy()
    a, b = xyz[:, 1] - 1, xyz[:, 2] - 1  # 正方形 -> 円
    xyz[:, 1], xyz[:, 2] = a * np.sqrt(1 - b * b / 2), b * np.sqrt(1 - a * a / 2)
    pts = vtkPoints()
    pts.SetData(numpy_to_vtk(xyz, deep=True))
    full.SetPoints(pts)
    nx, m = 2 * n, n + 1
    for i in range(nx):
        for j in range(n):
            for k in range(n):
                p = lambda di, dj, dk: ((i + di) * m + j + dj) * m + k + dk
                full.InsertNextCell(VTK_HEXAHEDRON, 8, [p(0, 0, 0), p(1, 0, 0), p(1, 1, 0), p(0, 1, 0),
                                                       p(0, 0, 1), p(1, 0, 1), p(1, 1, 1), p(0, 1, 1)])
    r2 = xyz[:, 1] ** 2 + xyz[:, 2] ** 2
    u = np.stack([1 - r2, -0.3 * xyz[:, 2] * (1 - r2), 0.3 * xyz[:, 1] * (1 - r2)], axis=1)
    for name, v in (("U", u), ("p", -xyz[:, 0])):
        arr = numpy_to_vtk(np.ascontiguousarray(v, dtype=np.float32), deep=True)
        arr.SetName(name)
        full.GetPointData().AddArray(arr)
    return full


def write_foam(root, times=(1, 2), n=(4, 3, 3), x0=0, neighbours=(None, None), pressure="[0 2 -2 0 0 0 0]", shift=0):
    """OpenFOAMの箱型ケース (ASCII)。幅1のセルが並び、U=(時刻,0,x)、p=10x。壁では U=0。

    neighbours: 左右が別の領域につながる場合の (名前, 名前)。shift: 2番目以降の時刻でメッシュをずらす量。
    """
    nx, ny, nz = n
    head = "FoamFile\n{{\n    version 2.0;\n    format ascii;\n    class {};\n    object {};\n}}\n"
    pid = lambda i, j, k: i + (nx + 1) * (j + (ny + 1) * k)
    cid = lambda i, j, k: i + nx * (j + ny * k)
    inner, sides = [], {"left": [], "right": [], "wall": []}
    for k in range(nz):
        for j in range(ny):
            for i in range(nx):
                c = cid(i, j, k)
                xf = lambda a: [pid(a, j, k), pid(a, j+1, k), pid(a, j+1, k+1), pid(a, j, k+1)]
                yf = lambda b: [pid(i, b, k), pid(i, b, k+1), pid(i+1, b, k+1), pid(i+1, b, k)]
                zf = lambda d: [pid(i, j, d), pid(i+1, j, d), pid(i+1, j+1, d), pid(i, j+1, d)]
                for face, last, step, high, low in ((xf, nx, 1, "right", "left"), (yf, ny, nx, "wall", "wall"),
                                                    (zf, nz, nx * ny, "wall", "wall")):
                    at = {xf: i, yf: j, zf: k}[face]
                    if at + 1 < last:
                        inner.append((c, c + step, face(at + 1)))
                    else:
                        sides[high].append((c, face(at + 1)))
                    if at == 0:
                        sides[low].append((c, face(0)[::-1]))
    names = {"left": neighbours[0] or "inlet", "right": neighbours[1] or "outlet", "wall": "wall"}
    order = sorted(sides, key=lambda s: names[s].startswith("proc"))
    faces = [f for *_, f in inner] + [f for s in order for _, f in sides[s]]
    owner = [o for o, *_ in inner] + [o for s in order for o, _ in sides[s]]

    def listing(rows):
        return f"{len(rows)}\n(\n" + "\n".join(rows) + "\n)\n"

    def put(path, kind, body):
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(head.format(kind, path.name) + body, encoding="ascii")

    def points(dy):
        return listing([f"({x0 + i} {j + dy} {k})" for k in range(nz + 1) for j in range(ny + 1) for i in range(nx + 1)])

    mesh = Path(root) / "constant" / "polyMesh"
    put(mesh / "points", "vectorField", points(0))
    put(mesh / "faces", "faceList", listing([f"4({' '.join(map(str, f))})" for f in faces]))
    put(mesh / "owner", "labelList", listing([str(o) for o in owner]))
    put(mesh / "neighbour", "labelList", listing([str(b) for _, b, _ in inner]))
    start, rows = len(inner), []
    for s in order:
        kind = "processor" if names[s].startswith("proc") else "wall" if s == "wall" else "patch"
        rows.append(f"{names[s]} {{ type {kind}; nFaces {len(sides[s])}; startFace {start}; }}")
        start += len(sides[s])
    put(mesh / "boundary", "polyBoundaryMesh", listing(rows))
    xs = [x0 + i + .5 for k in range(nz) for j in range(ny) for i in range(nx)]
    for number, t in enumerate(times):
        folder = Path(root) / f"{t:g}"
        if shift and number:
            put(folder / "polyMesh" / "points", "vectorField", points(shift))
        for name, kind, dims, value in (("U", "vector", "[0 1 -1 0 0 0 0]", lambda x: f"({t} 0 {x})"),
                                        ("p", "scalar", pressure, lambda x: f"{10 * x}")):
            def patch(s):
                if s == "wall" and name == "U":
                    return f"{names[s]} {{ type noSlip; }}" if t == 0 else \
                        f"{names[s]} {{ type fixedValue; value uniform (0 0 0); }}"
                values = listing([value(xs[o]) for o, _ in sides[s]])
                return f"{names[s]} {{ type calculated; value nonuniform List<{kind}> {values}; }}"
            put(folder / name, f"vol{kind.capitalize()}Field",
                f"dimensions {dims};\ninternalField nonuniform List<{kind}> {listing([value(x) for x in xs])};\n"
                "boundaryField\n{\n" + "\n".join(patch(s) for s in order) + "\n}\n")


if __name__ == "__main__":
    out = Path(sys.argv[1])
    out.mkdir(parents=True, exist_ok=True)
    for i in range(4):
        write(make_grid(24, phase=i * .5), out / f"box_{i:03d}.vtu")
    write(make_pipe(), out / "pipe.vtu")

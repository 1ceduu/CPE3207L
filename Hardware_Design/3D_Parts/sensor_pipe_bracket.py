"""
Ultrasonic sensor <-> PVC pipe-outlet bracket (water refill system).

Two snap-on C-clips joined by a web:
  - left clip grips the PVC pipe end (OD ~20.32 mm)
  - right clip holds the ultrasonic sensor body (OD ~21.0 mm)
Both openings face outward (pipe opening -X, sensor opening +X), like the sketch.
A zip-tie channel runs around each clip for extra clamping force.

Prints flat on the bed (Z = clip axis), no supports.

Usage:  python sensor_pipe_bracket.py        -> writes sensor_pipe_bracket.stl
Requires: pip install manifold3d trimesh
"""
from pathlib import Path
import numpy as np
from manifold3d import Manifold, CrossSection
import trimesh

# ---------------- parameters (mm) ----------------
PIPE_OD        = 20.32   # measured PVC pipe outer diameter
SENSOR_OD      = 21.00   # measured ultrasonic sensor body diameter
PIPE_CLEAR     = 0.20    # bore = OD + clearance (printed holes come out ~0.1-0.2 small)
SENSOR_CLEAR   = 0.10    # tighter: friction is what keeps the sensor from sliding down
WALL           = 3.5     # ring wall thickness
HEIGHT         = 15.0    # clip height (along pipe axis)
GAP            = 8.0     # outer-wall to outer-wall distance between the two rings
WEB_WIDTH      = 10.0    # web thickness (Y)
SNAP_RATIO     = 0.80    # opening chord / bore diameter (0.75 tighter .. 0.85 easier)
LEAD_IN        = 1.5     # extra flare per side at the mouth of each opening
ZIP_W          = 4.2     # zip-tie channel width  (fits up to ~3.6 mm ties)
ZIP_DEPTH      = 1.3     # zip-tie channel depth into the ring wall
ZIP_ENABLE     = True
SEGMENTS       = 160

# ---------------- derived ----------------
rp_in  = (PIPE_OD + PIPE_CLEAR) / 2
rs_in  = (SENSOR_OD + SENSOR_CLEAR) / 2
rp_out = rp_in + WALL
rs_out = rs_in + WALL
CENTER_DIST = rp_out + GAP + rs_out
SX = CENTER_DIST  # sensor center X

def cyl(r, h, z0=0.0, x=0.0):
    return Manifold.cylinder(h, r, r, SEGMENTS).translate((x, 0, z0))

def opening(cx, r_in, r_out, direction):
    """Snap opening: parallel-sided slot at the bore, flaring outward."""
    half = SNAP_RATIO * r_in            # half chord = SNAP_RATIO * diameter / 2
    far = r_out + 2.0
    # local coords pointing +X: straight slot through the bore, flare beyond it
    pts = [(0.0, -half), (r_in, -half), (far, -half - LEAD_IN - 0.5),
           (far, half + LEAD_IN + 0.5), (r_in, half), (0.0, half)]
    if direction < 0:
        pts = [(-x, y) for x, y in reversed(pts)]
    cs = CrossSection([pts])
    return Manifold.extrude(cs, HEIGHT + 2).translate((cx, 0, -1))

def zip_groove(cx, r_out):
    z0 = (HEIGHT - ZIP_W) / 2
    return cyl(r_out + 5, ZIP_W, z0, cx) - cyl(r_out - ZIP_DEPTH, ZIP_W, z0, cx)

body = (cyl(rp_out, HEIGHT) + cyl(rs_out, HEIGHT, x=SX)
        + Manifold.cube((SX, WEB_WIDTH, HEIGHT)).translate((0, -WEB_WIDTH / 2, 0)))
body = body - cyl(rp_in, HEIGHT + 2, -1) - cyl(rs_in, HEIGHT + 2, -1, SX)
body = body - opening(0, rp_in, rp_out, -1) - opening(SX, rs_in, rs_out, +1)
if ZIP_ENABLE:
    body = body - zip_groove(0, rp_out) - zip_groove(SX, rs_out)

mesh = body.to_mesh()
verts = np.asarray(mesh.vert_properties)[:, :3]
faces = np.asarray(mesh.tri_verts)
tm = trimesh.Trimesh(verts, faces, process=True)
out = Path(__file__).with_suffix(".stl")
tm.export(out)

print(f"wrote {out.name}")
print(f"  watertight={tm.is_watertight}  volume={tm.volume/1000:.2f} cm^3")
print(f"  bbox = {np.round(tm.extents, 2)} mm")
print(f"  pipe bore = {2*rp_in:.2f} mm, sensor bore = {2*rs_in:.2f} mm")
print(f"  center-to-center = {CENTER_DIST:.2f} mm")
print(f"  snap openings: pipe {2*SNAP_RATIO*rp_in:.2f} mm, sensor {2*SNAP_RATIO*rs_in:.2f} mm")

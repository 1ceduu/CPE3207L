"""
Feeder sweeper drive train: stepper motor -> PVC shaft -> sweeper blade.

Generates three STLs:
  motor_pvc_coupler.stl    5 mm motor shaft (2x M3 set screw + nut trap) -> PVC socket
  pvc_sweeper_coupler.stl  PVC socket -> hex spigot that keys into the sweeper hub
  sweeper_79mm.stl         4-blade twisted sweeper, 79 mm dia, hex-socket hub

Both couplers slip OVER the PVC (OD 20.32) and are pinned with an M3 bolt
through a 3.4 mm hole drilled across the pipe. All parts print in the
orientation they are generated in, no supports (socket ceilings are 45 deg cones).

Usage:  python feeder_drive_parts.py
Requires: pip install manifold3d trimesh
"""
from pathlib import Path
import math
import numpy as np
from manifold3d import Manifold, CrossSection
import trimesh

SEG = 128

# ---------------- shared measurements (mm) ----------------
SHAFT_D       = 5.0
SHAFT_CLEAR   = 0.30    # 5.3 mm bore: slip fit, set screws do the gripping
PIPE_OD       = 20.32
PIPE_CLEAR    = 0.30
M3_CLEAR      = 3.4     # through holes for M3 bolts / set screws
M3_PILOT      = 2.6     # self-tapping M3 into plastic
M3_NUT_AF     = 5.5     # M3 hex nut across flats
M3_NUT_T      = 2.4     # M3 hex nut thickness

# ---------------- coupler body ----------------
BODY_OD       = 28.0
SOCKET_DEPTH  = 20.0    # how far the PVC goes into each coupler
PIN_Z         = 10.0    # height of the cross-bolt hole in the socket
BODY_TOP      = 28.0    # top of the solid body (socket + 45 deg cone + cap)

# ---------------- motor coupler ----------------
BOSS_OD       = 18.0
BOSS_H        = 18.0    # shaft engagement ~ BOSS_H + 2 mm (motor rod is 22 mm)

# ---------------- sweeper interface ----------------
HEX_AF        = 12.0    # spigot hex across flats
HEX_CLEAR     = 0.30
HUB_SOCKET_D  = 15.0    # hex socket depth in sweeper hub
SPIGOT_LEN    = HUB_SOCKET_D - 0.5

# ---------------- sweeper ----------------
SWEEP_D       = 79.0    # overall diameter (spec 78-80)
SWEEP_H       = 20.0
HUB_OD        = 24.0
BLADES        = 4
BLADE_T       = 3.2
TWIST_DEG     = 45.0    # same sense as sweeper_improved.stl (CCW going up)
HEAD_D, HEAD_H = 6.2, 3.0   # counterbore for M3 socket-head screw under the hub

out_dir = Path(__file__).parent


def cyl(r, h, z0=0.0, r_top=None):
    return Manifold.cylinder(h, r, r if r_top is None else r_top, SEG).translate((0, 0, z0))


def hex_prism(af, h, z0=0.0):
    r = af / math.sqrt(3)
    return Manifold.extrude(CrossSection.circle(r, 6), h).translate((0, 0, z0))


def cross_hole(d, z, length=60.0):
    """Horizontal hole along Y at height z."""
    return Manifold.cylinder(length, d / 2, d / 2, 48, True).rotate((90, 0, 0)).translate((0, 0, z))


def pipe_socket_body(extra_top=None):
    r_sock = (PIPE_OD + PIPE_CLEAR) / 2
    body = cyl(BODY_OD / 2, BODY_TOP)
    cavity = cyl(r_sock, SOCKET_DEPTH + 0.01, -0.01)
    cone_h = r_sock - 1.0
    cavity = cavity + cyl(r_sock, cone_h, SOCKET_DEPTH, r_top=1.0)  # 45 deg self-supporting roof
    if extra_top is not None:
        body = body + extra_top
    return body, cavity


def motor_coupler():
    boss = cyl(BOSS_OD / 2, BOSS_H, BODY_TOP)
    body, cavity = pipe_socket_body(boss)
    top = BODY_TOP + BOSS_H
    shaft = cyl((SHAFT_D + SHAFT_CLEAR) / 2, top, 1.0)       # runs into the cone void
    cut = cavity + shaft + cross_hole(M3_CLEAR, PIN_Z)
    screw_z = BODY_TOP + BOSS_H / 2 + 1.0
    nut_w = M3_NUT_AF + 0.4
    nut_t = M3_NUT_T + 0.4
    nut_r = (SHAFT_D / 2 + BOSS_OD / 2) / 2 + 0.3          # radial centre of nut slot
    nut_bottom = screw_z - (M3_NUT_AF / math.sqrt(3)) - 0.2
    for ang in (0, 90):
        screw = Manifold.cylinder(BOSS_OD, M3_CLEAR / 2, M3_CLEAR / 2, 48).rotate((0, 90, 0))
        slot = Manifold.cube((nut_t, nut_w, top - nut_bottom + 1)).translate(
            (nut_r - nut_t / 2, -nut_w / 2, nut_bottom))
        cut = cut + (screw.translate((0, 0, screw_z)) + slot).rotate((0, 0, ang))
    return body - cut


def pvc_sweeper_coupler():
    spigot = hex_prism(HEX_AF, SPIGOT_LEN, BODY_TOP)
    body, cavity = pipe_socket_body(spigot)
    top = BODY_TOP + SPIGOT_LEN
    pilot = cyl(M3_PILOT / 2, 12.0, top - 12.0)
    return body - cavity - cross_hole(M3_CLEAR, PIN_Z) - pilot


def sweeper():
    R = SWEEP_D / 2
    r0 = HUB_OD / 2 - 1.0
    blade_cs = CrossSection.square((R - r0, BLADE_T)).translate((r0, -BLADE_T / 2))
    blade = Manifold.extrude(blade_cs, SWEEP_H, 48, TWIST_DEG)
    part = cyl(HUB_OD / 2, SWEEP_H)
    for i in range(BLADES):
        part = part + blade.rotate((0, 0, i * 360 / BLADES))
    floor = SWEEP_H - HUB_SOCKET_D
    part = part - hex_prism(HEX_AF + HEX_CLEAR, HUB_SOCKET_D + 1, floor)
    part = part - cyl(M3_CLEAR / 2, floor + 1, -0.5)
    part = part - cyl(HEAD_D / 2, HEAD_H, -0.01)
    return part


def export(man, name):
    mesh = man.to_mesh()
    tm = trimesh.Trimesh(np.asarray(mesh.vert_properties)[:, :3], np.asarray(mesh.tri_verts), process=True)
    tm.export(out_dir / name)
    print(f"{name:26s} watertight={tm.is_watertight}  bbox={np.round(tm.extents, 2)}  vol={tm.volume/1000:.1f} cm^3")


if __name__ == "__main__":
    export(motor_coupler(), "motor_pvc_coupler.stl")
    export(pvc_sweeper_coupler(), "pvc_sweeper_coupler.stl")
    export(sweeper(), "sweeper_79mm.stl")

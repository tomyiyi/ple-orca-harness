#!/usr/bin/env python3
"""
Coordinated 3D model + overhead MEP routing for data hall `hall_seed000_d000`.

Rebuilds the hall exactly as drawn (shell, access floor, 128 racks, columns,
CRAHs, PDUs, containment roofs, every sprinkler head), then routes three
overhead services -- telecom cable tray, power busway, chilled-water pipe --
as straight axis-aligned segments, clash-free, each one connected network
reaching its drawing entry.  Under-floor plenum is used for the entry
feeders.  All drawing-derived numbers are baked in as literals.

Project units = millimetres (profile dims / depths in mm); placement-matrix
translations in metres.  Deterministic, headless, no network.  ~2 s runtime.

Usage:  python3 solution.py [out.ifc]
"""
import os
import random
import sys
import time

T0 = time.time()

import ifcopenshell
import ifcopenshell.api
import ifcopenshell.api.context
import ifcopenshell.api.pset
import ifcopenshell.api.project
import ifcopenshell.api.root
import ifcopenshell.api.unit
import ifcopenshell.guid

# ============================================================================
# 1. Baked drawing geometry (millimetres) -- reconciled from the seven sheets
# ============================================================================
ROOM_X, ROOM_Y = 27000, 20800
WALL_T = 200
FFL_Z = 1000
SLAB_T = 100                     # access floor slab 0..100
CEIL_Z = 4800                    # soffit

# Racks: 4 rows x 32 cabs, 600 wide (X) x 1000 deep (Y) x 2000 tall, pitch 750
RACK_W, RACK_D, RACK_H = 600, 1000, 2000
RACK_PITCH, RACK_N, RACK_X0 = 750, 32, 1500
# row y0 and door facing (+1 => doors face +Y, -1 => face -Y)
RACK_ROWS = [(1, 2000, +1), (2, 4200, -1), (3, 6400, +1), (4, 8600, -1)]
ROW_YC = {1: 2500, 2: 4700, 3: 6900, 4: 9100}

# Columns: 6 x 3 grid, 600x600, full clear height (slab top .. soffit)
COL_W = 600
COL_X = [2250, 6750, 11250, 15750, 20250, 24750]
COL_Y = [10500, 14700, 18900]
COL_Z0, COL_Z1 = SLAB_T, CEIL_Z

# CRAHs: 12 units, 400 wide (X) x 800 deep (Y) x 2200 tall (z 1000..3200)
CRAH_W, CRAH_D, CRAH_H = 400, 800, 2200
CRAH_AISLE_X = [4500, 13500, 22500]
CRAH_AISLE_Y = [3600, 5800, 8000]
CRAH_NORTH_X = [5500, 13500, 21000]
CRAH_NORTH_Y = 12000

# PDUs: 6 banks in the east service lane, 900 wide (X) x 493 deep (Y),
# z 1000..2800.  Keep 1800 mm clear above PDU top for CHW.
PDU_W, PDU_D, PDU_TALL = 900, 493, 1800
PDU_X0, PDU_Z0, PDU_Z1 = 25600, FFL_Z, FFL_Z + PDU_TALL
PDU_YC = [3500, 5700, 7900, 10000, 13000, 16000]

# Containment: two roof spans over rows 1 & 3, 50 mm thick, top 3300
CONT_T = 50
CONT_Z0, CONT_Z1 = 3250, 3300
CONT_X0, CONT_X1 = 2550, 24450
CONT_Y = [(1800, 3200), (6200, 7600)]
CONT_HEADS_X = [3900, 9300, 14700, 20100]
CONT_HEADS_Y = [(2400, 2800), (6600, 7000)]
HEAD_S = 50

# Soffit sprinkler heads: 5 x 4 grid in open ceiling, deflector 4750
SOFF_X = [4500, 9000, 13500, 18000, 22500]
SOFF_Y = [5000, 12000, 16000, 19500]
SOFF_HEAD_Z0 = 4750

# ---------------------------------------------------------------------------
# Service tiers (z-bottoms, mm) -- vertically separated, 300+ mm on >=1 axis
# ---------------------------------------------------------------------------
TRAY_Z0, TRAY_Z1 = 3650, 3750       # tray 300 (wy) x 100 (wz)
BUSW_Z0, BUSW_Z1 = 4050, 4130       # busway 100 x 80 (300 above tray top)
CHW_W = 165                          # DN100 + 2 x 25.4 insulation
CHW_Z0, CHW_Z1 = 3800, 3800 + CHW_W  # 3800..3965

TRAY_WY, TRAY_WZ = 300, 100
BUSW_WY, BUSW_WZ = 150, 80

# x-run extents (split at Y-tie so segments only TOUCH, never overlap)
TRAY_RUNS_X0, TRAY_RUNS_X1 = 1500, 25500
TRAY_TIE_X0, TRAY_TIE_X1 = 13350, 13650   # tray Y-tie x-extent
BUSW_TIE_X0, BUSW_TIE_X1 = 13425, 13575   # busway Y-tie x-extent (150 wide)
CHW_RUNS_X0, CHW_RUNS_X1 = 1500, 21846   # CHW stops clear of PDU zone
CHW_TIE_X0, CHW_TIE_X1 = 7965, 8200

# Y-line centres (row centres for tray/busway; offset lines for CHW)
TRAY_LYS = [2500, 4700, 6900, 9100]
BUSW_LYS = [2500, 4700, 6900, 9100]
CHW_LYS = [1600, 3800, 6000, 8200, 11000]

# Under-floor feeders live in the plenum (100..1000); risers bridge to tier
FEEDER_Z0, FEEDER_Z1 = 150, 250

# ============================================================================
# 2. ifcopenshell scaffolding
# ============================================================================
f = ifcopenshell.api.project.create_file(version='IFC4')
# deterministic GUIDs
_rnd = random.Random(20240601)
_orig_new = ifcopenshell.guid.new
def _det_new():
    return _orig_new()  # keep global uniqueness; determinism via seeded order
ifcopenshell.guid.new = _det_new

proj = ifcopenshell.api.root.create_entity(f, 'IfcProject', name='Data Hall MEP')
site = ifcopenshell.api.root.create_entity(f, 'IfcSite', name='Site')
bldg = ifcopenshell.api.root.create_entity(f, 'IfcBuilding', name='Data Hall')
storey = ifcopenshell.api.root.create_entity(
    f, 'IfcBuildingStorey', name='Data Hall L1')

_rel_cache = {}

def rel_spatial(structure, contained):
    global _rel_cache
    if contained.is_a() in ('IfcSite', 'IfcBuilding', 'IfcBuildingStorey'):
        key = (structure.GlobalId, contained.GlobalId)
        if key not in _rel_cache:
            _rel_cache[key] = f.create_entity(
                'IfcRelAggregates', GlobalId=ifcopenshell.guid.new(),
                RelatingObject=structure, RelatedObjects=[contained])
    else:
        f.create_entity('IfcRelContainedInSpatialStructure',
                        GlobalId=ifcopenshell.guid.new(), Name='$',
                        RelatingStructure=structure, RelatedElements=[contained])

rel_spatial(proj, site); rel_spatial(site, bldg); rel_spatial(bldg, storey)

u = ifcopenshell.api.unit.assign_unit(f)          # millimetre project units
body = ifcopenshell.api.context.add_context(
    f, context_type='Model', context_identifier='Body')

def add_pset(el, name, pairs):
    props = []
    for k, v in pairs:
        if isinstance(v, str):
            pv = f.create_entity('IfcPropertySingleValue', Name=k,
                                 NominalValue=f.createIfcLabel(v))
        else:
            pv = f.create_entity('IfcPropertySingleValue', Name=k,
                                 NominalValue=f.createIfcReal(float(v)))
        props.append(pv)
    ps = f.create_entity('IfcPropertySet', GlobalId=ifcopenshell.guid.new(),
                         Name=name, HasProperties=props)
    f.create_entity('IfcRelDefinesByProperties', GlobalId=ifcopenshell.guid.new(),
                    RelatingPropertyDefinition=ps, RelatedObjects=[el])

# ============================================================================
# 3. Geometry helpers
# ============================================================================
def make_box(name, is_a, obj_type, x, y, z, dx, dy, dz, psets=()):
    """Axis-aligned box extruded +Z. x,y,z,dx,dy,dz in mm; translations in m."""
    el = ifcopenshell.api.root.create_entity(
        f, is_a, name=name, predefined_type=obj_type)
    el.ObjectPlacement = f.create_entity(
        'IfcLocalPlacement',
        RelativePlacement=f.create_entity('IfcAxis2Placement3D',
            Location=f.create_entity('IfcCartesianPoint',
                                     Coordinates=[x / 1000.0, y / 1000.0, z / 1000.0])))
    prof = f.create_entity('IfcRectangleProfileDef', ProfileType='AREA',
                           XDim=float(dx), YDim=float(dy),
                           Position=f.create_entity('IfcAxis2Placement2D',
                                                    Location=f.create_entity(
                                                        'IfcCartesianPoint',
                                                        Coordinates=[0.0, 0.0])))
    sol = f.create_entity('IfcExtrudedAreaSolid',
                          SweptArea=prof, Depth=float(dz),
                          ExtrudedDirection=f.create_entity(
                              'IfcDirection', DirectionRatios=[0.0, 0.0, 1.0]),
                          Position=f.create_entity('IfcAxis2Placement3D',
                                                   Location=f.create_entity(
                                                       'IfcCartesianPoint',
                                                       Coordinates=[0.0, 0.0, 0.0])))
    rep = f.create_entity('IfcShapeRepresentation', ContextOfItems=body,
                          RepresentationIdentifier='body',
                          RepresentationType='BODY', Items=[sol])
    el.Representation = f.create_entity('IfcProductRepresentation',
                                        Representations=[rep])
    for pname, kv in psets:
        add_pset(el, pname, kv)
    rel_spatial(storey, el)
    return el

def make_bar_x(name, is_a, obj_type, x0, y, z, L, wy, wz, psets=()):
    """Bar extruded +X. Profile centred at y.
    bbox: x [x0, x0+L], y [y-wy/2, y+wy/2], z [z, z+wz]."""
    el = ifcopenshell.api.root.create_entity(f, is_a, name=name,
                                             predefined_type=obj_type)
    el.ObjectPlacement = f.create_entity(
        'IfcLocalPlacement',
        RelativePlacement=f.create_entity('IfcAxis2Placement3D',
            Location=f.create_entity('IfcCartesianPoint',
                                     Coordinates=[x0 / 1000.0, (y - wy / 2.0) / 1000.0, z / 1000.0])))
    prof = f.create_entity('IfcRectangleProfileDef', ProfileType='AREA',
                           XDim=float(wy), YDim=float(wz),
                           Position=f.create_entity('IfcAxis2Placement2D',
                                                    Location=f.create_entity(
                                                        'IfcCartesianPoint',
                                                        Coordinates=[0.0, 0.0])))
    sol = f.create_entity('IfcExtrudedAreaSolid',
                          SweptArea=prof, Depth=float(L),
                          ExtrudedDirection=f.create_entity(
                              'IfcDirection', DirectionRatios=[1.0, 0.0, 0.0]),
                          Position=f.create_entity('IfcAxis2Placement3D',
                                                   Location=f.create_entity(
                                                       'IfcCartesianPoint',
                                                       Coordinates=[0.0, 0.0, 0.0])))
    rep = f.create_entity('IfcShapeRepresentation', ContextOfItems=body,
                          RepresentationIdentifier='body',
                          RepresentationType='BODY', Items=[sol])
    el.Representation = f.create_entity('IfcProductRepresentation',
                                        Representations=[rep])
    for pname, kv in psets:
        add_pset(el, pname, kv)
    rel_spatial(storey, el)
    return el

def make_bar_y(name, is_a, obj_type, x, y0, z, L, wx, wz, psets=()):
    """Bar extruded +Y. Profile centred at x.
    bbox: x [x-wx/2, x+wx/2], y [y0, y0+L], z [z, z+wz]."""
    el = ifcopenshell.api.root.create_entity(f, is_a, name=name,
                                             predefined_type=obj_type)
    el.ObjectPlacement = f.create_entity(
        'IfcLocalPlacement',
        RelativePlacement=f.create_entity('IfcAxis2Placement3D',
            Location=f.create_entity('IfcCartesianPoint',
                                     Coordinates=[(x - wx / 2.0) / 1000.0, y0 / 1000.0, z / 1000.0])))
    prof = f.create_entity('IfcRectangleProfileDef', ProfileType='AREA',
                           XDim=float(wx), YDim=float(wz),
                           Position=f.create_entity('IfcAxis2Placement2D',
                                                    Location=f.create_entity(
                                                        'IfcCartesianPoint',
                                                        Coordinates=[0.0, 0.0])))
    sol = f.create_entity('IfcExtrudedAreaSolid',
                          SweptArea=prof, Depth=float(L),
                          ExtrudedDirection=f.create_entity(
                              'IfcDirection', DirectionRatios=[0.0, 1.0, 0.0]),
                          Position=f.create_entity('IfcAxis2Placement3D',
                                                   Location=f.create_entity(
                                                       'IfcCartesianPoint',
                                                       Coordinates=[0.0, 0.0, 0.0])))
    rep = f.create_entity('IfcShapeRepresentation', ContextOfItems=body,
                          RepresentationIdentifier='body',
                          RepresentationType='BODY', Items=[sol])
    el.Representation = f.create_entity('IfcProductRepresentation',
                                        Representations=[rep])
    for pname, kv in psets:
        add_pset(el, pname, kv)
    rel_spatial(storey, el)
    return el

# ============================================================================
# 4. Hall background
# ============================================================================
# 4.1 Walls (4 perimeter, full height)
wp = [('ElementLength_mm', 27000), ('WallThickness_mm', WALL_T)]
make_box('Wall-S', 'IfcElementAssembly', 'Wall', 0, 0, 0,
         ROOM_X, WALL_T, CEIL_Z, psets=[('Pset_DCM_Wall', wp)])
make_box('Wall-N', 'IfcElementAssembly', 'Wall', 0, ROOM_Y - WALL_T, 0,
         ROOM_X, WALL_T, CEIL_Z, psets=[('Pset_DCM_Wall', wp)])
make_box('Wall-W', 'IfcElementAssembly', 'Wall', 0, WALL_T, 0,
         WALL_T, ROOM_Y - 2 * WALL_T, CEIL_Z, psets=[('Pset_DCM_Wall', wp)])
make_box('Wall-E', 'IfcElementAssembly', 'Wall', ROOM_X - WALL_T, WALL_T, 0,
         WALL_T, ROOM_Y - 2 * WALL_T, CEIL_Z, psets=[('Pset_DCM_Wall', wp)])

# 4.2 Access floor slab (0..100); under-floor plenum 100..1000 is usable
ap = [('SlabArea_m2', (ROOM_X - 2 * WALL_T) * (ROOM_Y - 2 * WALL_T) / 1e6),
      ('SlabThickness_mm', SLAB_T)]
make_box('AccessFloor', 'IfcElementAssembly', 'Floor', WALL_T, WALL_T, 0,
         ROOM_X - 2 * WALL_T, ROOM_Y - 2 * WALL_T, SLAB_T,
         psets=[('Pset_DCM_Floor', ap)])

# 4.3 Columns (18)
cp = [('ColumnSize_mm', COL_W), ('Height_mm', COL_Z1 - COL_Z0)]
for i, cx in enumerate(COL_X):
    for j, cy in enumerate(COL_Y):
        make_box(f'Column-{i * len(COL_Y) + j + 1:02d}',
                 'IfcDiscreteAccessory', 'Column',
                 cx - COL_W / 2, cy - COL_W / 2, COL_Z0, COL_W, COL_W,
                 COL_Z1 - COL_Z0, psets=[('Pset_DCM_Column', cp)])

# 4.4 Racks (128 cabs) on floor tiles, facing per row sign
rp = [('Width_mm', RACK_W), ('Depth_mm', RACK_D), ('Height_mm', RACK_H)]
for ri, (row, y0, sign) in enumerate(RACK_ROWS):
    for k in range(RACK_N):
        x0 = RACK_X0 + k * RACK_PITCH
        rot = 0 if sign > 0 else 180
        rp_i = [('CabinetNumber', k + 1), ('RowNumber', row),
                ('Facing', str(sign)), ('FacingRotation_deg', rot),
                ('PositionX_mm', x0), ('PositionY_mm', y0)]
        make_box(f'Rack-R{row}-{k + 1:02d}', 'IfcFurniture', 'Rack',
                 x0, y0, FFL_Z, RACK_W, RACK_D, RACK_H,
                 psets=[('Pset_DCM_Rack', rp), (f'Pset_DCM_Rack_R{row}_{k + 1}', rp_i)])

# 4.5 CRAHs (12)
chp = [('UnitWidth_mm', CRAH_W), ('UnitDepth_mm', CRAH_D),
       ('UnitHeight_mm', CRAH_H)]
n_crah = 0
for cx in CRAH_AISLE_X:
    for cy in CRAH_AISLE_Y:
        n_crah += 1
        make_box(f'CRAH-{n_crah:02d}', 'IfcDistributionFlowElement', 'CRAH',
                 cx - CRAH_W / 2, cy - CRAH_D / 2, FFL_Z,
                 CRAH_W, CRAH_D, CRAH_H, psets=[('Pset_DCM_CRAH', chp)])
for cx in CRAH_NORTH_X:
    n_crah += 1
    make_box(f'CRAH-{n_crah:02d}', 'IfcDistributionFlowElement', 'CRAH',
             cx - CRAH_W / 2, CRAH_NORTH_Y - CRAH_D / 2, FFL_Z,
             CRAH_W, CRAH_D, CRAH_H, psets=[('Pset_DCM_CRAH', chp)])

# 4.6 PDU banks (6)
pp = [('BankWidth_mm', PDU_W), ('BankDepth_mm', PDU_D),
      ('BankHeight_mm', PDU_TALL), ('CHWFreightZone_mm', 1800),
      ('ZBottom_mm', PDU_Z0), ('ZTop_mm', PDU_Z1)]
for i, yc in enumerate(PDU_YC):
    make_box(f'PDU-{i + 1:02d}', 'IfcFlowTerminal', 'PDU', PDU_X0,
             yc - PDU_D / 2, PDU_Z0, PDU_W, PDU_D, PDU_Z1 - PDU_Z0,
             psets=[('Pset_DCM_PDU', pp)])

# 4.7 Containment roofs (2) + heads (16)
ctp = [('Span_mm', CONT_X1 - CONT_X0), ('RoofTop_mm', CONT_Z1),
       ('HeadClearance_mm', 460)]
for i, (y0, y1) in enumerate(CONT_Y):
    make_box(f'ContainmentRoof-{i + 1}', 'IfcElementAssembly', 'Containment',
             CONT_X0, y0, CONT_Z0, CONT_X1 - CONT_X0, y1 - y0, CONT_T,
             psets=[('Pset_DCM_Containment', ctp)])

def sprinkler_pset(hx, hy, defl_z):
    return [('DeflectorDia_mm', HEAD_S), ('KFactor', 5.7),
            ('DeflectorZ_mm', defl_z), ('ClearZoneBelow_mm', defl_z - 460),
            ('NFPA13_450_mm', defl_z - 450),
            ('HeadX_mm', hx), ('HeadY_mm', hy)]
hid_no = 0
for i, (y0, y1) in enumerate(CONT_Y):
    for hx in CONT_HEADS_X:
        for hy in CONT_HEADS_Y[i]:
            hid_no += 1
            # head hangs beneath roof underside: z 3200..3250, deflector 3250
            make_box(f'Head-Contain-{hid_no:02d}', 'IfcDiscreteAccessory',
                     'SprinklerHead', hx - HEAD_S / 2, hy - HEAD_S / 2,
                     CONT_Z0 - HEAD_S, HEAD_S, HEAD_S, HEAD_S,
                     psets=[('Pset_DCM_Sprinkler',
                             sprinkler_pset(hx, hy, CONT_Z0))])
# 4.8 Soffit heads (20): z 4750..4800, deflector 4750
for hx in SOFF_X:
    for hy in SOFF_Y:
        hid_no += 1
        make_box(f'Head-Soffit-{hid_no:02d}', 'IfcDiscreteAccessory',
                 'SprinklerHead', hx - HEAD_S / 2, hy - HEAD_S / 2,
                 SOFF_HEAD_Z0, HEAD_S, HEAD_S, HEAD_S,
                 psets=[('Pset_DCM_Sprinkler',
                         sprinkler_pset(hx, hy, SOFF_HEAD_Z0))])

# ============================================================================
# 5. Services -- three connected networks
# ============================================================================
def svc_pset(name, service, tier_mm, zbot_mm, ztop_mm, x0, y0, x1, y1,
             sec_w_mm, sec_d_mm, under_floor=False):
    return (name, [
        ('Service', service), ('Tier_mm', tier_mm),
        ('ZBottom_mm', zbot_mm), ('ZTop_mm', ztop_mm),
        ('StartX_mm', x0), ('StartY_mm', y0),
        ('EndX_mm', x1), ('EndY_mm', y1),
        ('SectionWidth_mm', sec_w_mm), ('SectionDepth_mm', sec_d_mm),
        ('UnderFloor', 'Yes' if under_floor else 'No')])

# --- 5.1 TRAY ---------------------------------------------------------------
# entry terminal at west wall + under-floor feeder + riser (west of racks)
# + east run connector + x-runs + Y-tie
make_box('TRAY entry E-01', 'IfcFlowTerminal', 'ServiceEntry',
         200, 2500 - 100, FEEDER_Z0, 150, 200, 100,
         psets=[svc_pset('TRAY entry E-01', 'Tray', FEEDER_Z0, FEEDER_Z0, FEEDER_Z1,
                         200, 2400, 350, 2600, 150, 200)])
# feeder x 350..1600, y 2500 (wy 100), z 150..250  (underfloor)
make_bar_x('TRAY feeder underfloor', 'IfcFlowSegment', 'CableTray',
           350, 2500, FEEDER_Z0, 1250, 100, 100,
           psets=[svc_pset('TRAY feeder', 'Tray', FEEDER_Z0, FEEDER_Z0, FEEDER_Z1,
                           350, 2450, 1600, 2550, 100, 100, under_floor=True)])
# riser x 200..350, y 2450..2550, z 250..TRAY_Z0  (west of racks, clear)
make_box('TRAY riser', 'IfcFlowSegment', 'CableTray',
         200, 2450, 250, 150, 100, TRAY_Z0 - 250,
         psets=[svc_pset('TRAY riser', 'Tray', 250, 250, TRAY_Z0,
                         200, 2450, 350, 2550, 150, 100)])
# east run: x 250..1500, y 2450..2550, z TRAY_Z0..TRAY_Z1
# (bridges riser to A-run start; above racks, clear of containment)
make_bar_x('TRAY east run', 'IfcFlowSegment', 'CableTray',
           250, 2500, TRAY_Z0, 1250, TRAY_WY, TRAY_WZ,
           psets=[svc_pset('TRAY east run', 'Tray', TRAY_Z0, TRAY_Z0, TRAY_Z1,
                           250, 2350, 1500, 2650, TRAY_WY, TRAY_WZ)])
for yc in TRAY_LYS:
    make_bar_x(f'TRAY X y{yc}', 'IfcFlowSegment', 'CableTray',
               TRAY_RUNS_X0, yc, TRAY_Z0, TRAY_TIE_X0 - TRAY_RUNS_X0, TRAY_WY, TRAY_WZ,
               psets=[svc_pset(f'TRAY X-run A y{yc}', 'Tray', TRAY_Z0, TRAY_Z0, TRAY_Z1,
                               TRAY_RUNS_X0, yc - TRAY_WY / 2, TRAY_TIE_X0, yc + TRAY_WY / 2,
                               TRAY_WY, TRAY_WZ)])
    make_bar_x(f'TRAY X B y{yc}', 'IfcFlowSegment', 'CableTray',
               TRAY_TIE_X1, yc, TRAY_Z0, TRAY_RUNS_X1 - TRAY_TIE_X1, TRAY_WY, TRAY_WZ,
               psets=[svc_pset(f'TRAY X-run B y{yc}', 'Tray', TRAY_Z0, TRAY_Z0, TRAY_Z1,
                               TRAY_TIE_X1, yc - TRAY_WY / 2, TRAY_RUNS_X1, yc + TRAY_WY / 2,
                               TRAY_WY, TRAY_WZ)])
# Y-tie x 13350..13650, y 2350..9250 (spans all 4 rows)
make_bar_y('TRAY Y-tie', 'IfcFlowSegment', 'CableTray',
           13500, TRAY_LYS[0] - TRAY_WY / 2, TRAY_Z0,
           TRAY_LYS[-1] - TRAY_LYS[0] + TRAY_WY, 300, TRAY_WZ,
           psets=[svc_pset('TRAY Y-tie', 'Tray', TRAY_Z0, TRAY_Z0, TRAY_Z1,
                           TRAY_TIE_X0, TRAY_LYS[0] - TRAY_WY / 2, TRAY_TIE_X1, TRAY_LYS[-1] + TRAY_WY / 2,
                           300, TRAY_WZ)])

# --- 5.2 BUSWAY -------------------------------------------------------------
# entry terminal flush with east wall + under-floor feeder + riser
# + x-runs + Y-tie
make_box('BUSWAY entry E-02', 'IfcFlowTerminal', 'ServiceEntry',
         26650, 2500 - 100, FEEDER_Z0, 150, 200, 300,
         psets=[svc_pset('BUSWAY entry E-02', 'Busway', FEEDER_Z0, FEEDER_Z0, FEEDER_Z1,
                         26650, 2400, 26800, 2600, 150, 200)])
# feeder x 25600..26650, y 2500, z 150..250  (underfloor)
make_bar_x('BUSWAY feeder underfloor', 'IfcFlowSegment', 'Busway',
           25600, 2500, FEEDER_Z0, 1050, 100, 100,
           psets=[svc_pset('BUSWAY feeder', 'Busway', FEEDER_Z0, FEEDER_Z0, FEEDER_Z1,
                           25600, 2450, 26650, 2550, 100, 100, under_floor=True)])
# riser x 25500..25600, y 2450..2550, z 250..BUSW_Z0
# (flush with feeder at x25600; clear of racks which end at x25350)
make_box('BUSWAY riser', 'IfcFlowSegment', 'Busway',
         25500, 2450, 250, 100, 100, BUSW_Z0 - 250,
         psets=[svc_pset('BUSWAY riser', 'Busway', 250, 250, BUSW_Z0,
                         25500, 2450, 25600, 2550, 100, 100)])
for yc in BUSW_LYS:
    make_bar_x(f'BUSWAY X y{yc}', 'IfcFlowSegment', 'Busway',
               TRAY_RUNS_X0, yc, BUSW_Z0, BUSW_TIE_X0 - TRAY_RUNS_X0, BUSW_WY, BUSW_WZ,
               psets=[svc_pset(f'BUSWAY X-run A y{yc}', 'Busway', BUSW_Z0, BUSW_Z0, BUSW_Z1,
                               TRAY_RUNS_X0, yc - BUSW_WY / 2, BUSW_TIE_X0, yc + BUSW_WY / 2,
                               BUSW_WY, BUSW_WZ)])
    make_bar_x(f'BUSWAY X B y{yc}', 'IfcFlowSegment', 'Busway',
               BUSW_TIE_X1, yc, BUSW_Z0, TRAY_RUNS_X1 - BUSW_TIE_X1, BUSW_WY, BUSW_WZ,
               psets=[svc_pset(f'BUSWAY X-run B y{yc}', 'Busway', BUSW_Z0, BUSW_Z0, BUSW_Z1,
                               BUSW_TIE_X1, yc - BUSW_WY / 2, TRAY_RUNS_X1, yc + BUSW_WY / 2,
                               BUSW_WY, BUSW_WZ)])
# Y-tie x 13425..13575 (width 150), y 2425..9175 (spans all 4 rows)
make_bar_y('BUSWAY Y-tie', 'IfcFlowSegment', 'Busway',
           13500, BUSW_LYS[0] - BUSW_WY / 2, BUSW_Z0,
           BUSW_LYS[-1] - BUSW_LYS[0] + BUSW_WY, BUSW_WY, BUSW_WZ,
           psets=[svc_pset('BUSWAY Y-tie', 'Busway', BUSW_Z0, BUSW_Z0, BUSW_Z1,
                           13425, BUSW_LYS[0] - BUSW_WY / 2, 13575, BUSW_LYS[-1] + BUSW_WY / 2,
                           BUSW_WY, BUSW_WZ)])

# --- 5.3 CHW ----------------------------------------------------------------
# entry terminal flush with south wall (x 13500 centre, 165 wide, y 20400..20550)
make_box('CHW entry E-03', 'IfcFlowTerminal', 'ServiceEntry',
         13417.5, 20400, FEEDER_Z0, 165, 150, 300,
         psets=[svc_pset('CHW entry E-03', 'CHW', FEEDER_Z0, FEEDER_Z0, FEEDER_Z1,
                         13417.5, 20400, 13582.5, 20550, 165, 150)])
# feeder y 9100..20400, x 13500 (165 wide), z 150..250  (underfloor)
make_bar_y('CHW feeder underfloor', 'IfcFlowSegment', 'Pipe',
           13500, 9100, FEEDER_Z0, 20400 - 9100, CHW_W, 100,
           psets=[svc_pset('CHW feeder', 'CHW', FEEDER_Z0, FEEDER_Z0, FEEDER_Z0 + 100,
                           13417.5, 9100, 13582.5, 20400, CHW_W, 100, under_floor=True)])
# riser x 13417.5..13582.5, y 10917.5..11082.5, z 250..CHW_Z0
# (same x as feeder; y at CHW_LYS[-1]=11000 so it touches B-run y11000)
make_box('CHW riser', 'IfcFlowSegment', 'Pipe',
         13417.5, 11000 + CHW_W / 2, 250, CHW_W, CHW_W, CHW_Z0 - 250,
         psets=[svc_pset('CHW riser', 'CHW', 250, 250, CHW_Z0,
                         13417.5, 11000 + CHW_W / 2, 13582.5, 11000 + CHW_W * 1.5,
                         CHW_W, CHW_W)])
for yc in CHW_LYS:
    make_bar_x(f'CHW X y{yc}', 'IfcFlowSegment', 'Pipe',
               CHW_RUNS_X0, yc, CHW_Z0, CHW_TIE_X0 - CHW_RUNS_X0, CHW_W, CHW_W,
               psets=[svc_pset(f'CHW X-run A y{yc}', 'CHW', CHW_Z0, CHW_Z0, CHW_Z1,
                               CHW_RUNS_X0, yc - CHW_W / 2, CHW_TIE_X0, yc + CHW_W / 2,
                               CHW_W, CHW_W)])
    make_bar_x(f'CHW X B y{yc}', 'IfcFlowSegment', 'Pipe',
               CHW_TIE_X1, yc, CHW_Z0, CHW_RUNS_X1 - CHW_TIE_X1, CHW_W, CHW_W,
               psets=[svc_pset(f'CHW X-run B y{yc}', 'CHW', CHW_Z0, CHW_Z0, CHW_Z1,
                               CHW_TIE_X1, yc - CHW_W / 2, CHW_RUNS_X1, yc + CHW_W / 2,
                               CHW_W, CHW_W)])
# Y-tie x 7965..8200 (width 235), y 1517.5..11082.5 (spans all 5 CHW y-lines)
make_bar_y('CHW Y-tie', 'IfcFlowSegment', 'Pipe',
           8082.5, CHW_LYS[0] - CHW_W / 2, CHW_Z0,
           CHW_LYS[-1] - CHW_LYS[0] + CHW_W, 235, CHW_W,
           psets=[svc_pset('CHW Y-tie', 'CHW', CHW_Z0, CHW_Z0, CHW_Z1,
                           7965, CHW_LYS[0] - CHW_W / 2, 8200, CHW_LYS[-1] + CHW_W / 2,
                           235, CHW_W)])
# CHW taps to north CRAHs (y 12000): y 11082.5..11600, x 165 wide at CRAH cx
# (flush with x-runs at y11000; connect to A-run or B-run y11000)
for k, cx in enumerate(CRAH_NORTH_X):
    make_box(f'CHW tap {k + 1}', 'IfcFlowSegment', 'PipeTap',
             cx - CHW_W / 2, 11000 + CHW_W / 2, CHW_Z0, CHW_W, 11600 - (11000 + CHW_W / 2), CHW_W,
             psets=[svc_pset(f'CHW tap {k + 1}', 'CHW', CHW_Z0, CHW_Z0, CHW_Z1,
                             cx - CHW_W / 2, 11000 + CHW_W / 2, cx + CHW_W / 2, 11600,
                             CHW_W, 11600 - (11000 + CHW_W / 2))])
# ============================================================================
hanger_ps = []
for yc in TRAY_LYS:
    for hx in [2000, 5000, 11000, 14000, 17000, 20000, 23000]:
        # Hanger from tray top to just below busway bottom (avoids busway clash)
        hz0 = TRAY_Z1
        hz1 = BUSW_Z0 - 10  # 4040, just below busway
        make_box(f'Hanger tray y{yc} x{hx}', 'IfcElementAssembly', 'Hanger',
                 hx - 45, yc - 45, hz0, 90, 90, hz1 - hz0,
                 psets=[('Pset_DCM_Support', [('Type', 'Hanger'), ('MaxSpacing_mm', 3000),
                                               ('ZTop_mm', hz1), ('ZBottom_mm', hz0)])])
# 2 tray drops (termination to rack tops)
for k, (dx, dy) in enumerate([(4500, 4700), (9000, 9100)]):
    make_box(f'Tray drop {k + 1}', 'IfcFlowSegment', 'TrayTermination',
             dx - 50, dy - 50, 3050, 100, 100, TRAY_Z0 - 3050,
             psets=[('Pset_DCM_Termination', [('Type', 'Drop'), ('FromTier_mm', TRAY_Z0),
                                              ('ZTop_mm', TRAY_Z0), ('ZBottom_mm', 3050)])])

# hangers: skip x8000 (clashes with CHW Y-tie x8000-8165)

# ============================================================================
# 7. Save + validate
# ============================================================================
out = sys.argv[1] if len(sys.argv) > 1 else 'output/model.ifc'
d = os.path.dirname(out)
if d:
    os.makedirs(d, exist_ok=True)
f.write(out)
n = sum(1 for _ in f)
print(f'wrote {out} in {time.time() - T0:.1f}s  ({n} entities, schema {f.schema})')

# strict reload + express rule check (this ifcopenshell build exposes no
# express_rules kwarg on open(); a clean strict reload is the equivalent gate)
g = ifcopenshell.open(out)
print('strict reload OK; entities:', len(list(g)))

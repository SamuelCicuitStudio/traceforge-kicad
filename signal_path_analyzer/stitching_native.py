"""Stitching operations executed exclusively on KiCad's GUI thread."""
from __future__ import annotations

import secrets
import time
import uuid
from collections import Counter, defaultdict

import pcbnew
import wx

from .cancellation import checker
from .native_selection import current_selection
from .stitching import (
    MAX_CANDIDATES,
    fence_gaps,
    grid,
    inside,
    load_store,
    perimeter_points,
    polygon,
    rectangle,
    save_store,
    settings,
)

COMMIT_LABEL = 'TraceForge: Apply Stitching Changes'
PREFIX = 'TraceForge stitching: '
_pending = None
_preview = None


def uid(item):
    return item.m_Uuid.AsString()


def point_mm(point):
    return [point.x / 1e6, point.y / 1e6]


def contours(poly):
    result = []
    for i in range(poly.OutlineCount()):
        lines = [poly.Outline(i)] + [poly.Hole(i, j) for j in range(poly.HoleCount(i))]
        result.append([[point_mm(line.CPoint(j)) for j in range(line.PointCount())]
                       for line in lines])
    return result


def outline(board):
    poly = pcbnew.SHAPE_POLY_SET()
    if not board.GetBoardPolygonOutlines(poly, False) or not poly.OutlineCount():
        raise ValueError('The board needs a valid closed Edge.Cuts outline.')
    return poly


def inset_centers(poly, radius):
    """Precompute legal via-center copper instead of scanning every contour per site."""
    result = pcbnew.SHAPE_POLY_SET(poly)
    if radius:
        result.Inflate(-radius, pcbnew.CORNER_STRATEGY_ROUND_ALL_CORNERS, 1000)
    result.BuildBBoxCaches()
    return result


def fits(poly, point, setback):
    """Return whether a copper center is inside a polygon and clear of its edges."""
    if not poly.Contains(point, -1, 0, True):
        return False
    for i in range(poly.OutlineCount()):
        for ring in [poly.Outline(i)] + [poly.Hole(i, j)
                                          for j in range(poly.HoleCount(i))]:
            if any(ring.CSegment(k).Distance(point) <= setback
                   for k in range(ring.SegmentCount())):
                return False
    return True


def region_item(board, identity):
    return next((item for item in list(board.Zones()) + list(board.Drawings())
                 if uid(item) == identity), None)


def item_region(board, item):
    if isinstance(item, pcbnew.ZONE) and not item.GetIsRuleArea():
        return dict(kind='zone', uuid=uid(item), net=item.GetNetname(),
                    points=contours(item.Outline())[0][0])
    if isinstance(item, pcbnew.PCB_SHAPE):
        if item.GetLayer() in board.GetEnabledLayers().CuStack():
            raise ValueError('Choose a rectangle/polygon on a non-copper drawing layer.')
        if item.GetShape() == pcbnew.SHAPE_T_RECT:
            a, b = point_mm(item.GetStart()), point_mm(item.GetEnd())
            points = rectangle(a, b)
        elif item.GetShape() == pcbnew.SHAPE_T_POLY:
            poly = item.GetPolyShape()
            if poly.OutlineCount() != 1 or poly.HoleCount(0):
                raise ValueError('Select a single closed polygon without holes.')
            points = contours(poly)[0][0]
        else:
            raise ValueError('Select a copper zone, rectangle or closed polygon.')
        return dict(kind='shape', uuid=uid(item), points=polygon(points))
    raise ValueError('Select one copper zone, rectangle or polygon in PCB Editor.')


def catalog(board, store=None):
    store = store or load_store(board.GetFileName())
    live = {uid(v): v for v in board.GetTracks() if isinstance(v, pcbnew.PCB_VIA)}
    result = []
    for key, record in store['records'].items():
        owned = {k: live[k] for k in record['vias'] if k in live}
        if not owned:
            continue
        offset = common_translation(owned, record['vias'])
        modified = sum(not unchanged(v, record['vias'][k], record['settings']['net'], offset)
                       for k, v in owned.items())
        display_record = record
        region = record['region']
        if offset != (0, 0) and region['kind'] == 'polygon':
            points = [[round(x + offset[0] / 1e6, 6), round(y + offset[1] / 1e6, 6)]
                      for x, y in region['points']]
            display_record = dict(record, region=dict(region, points=points))
        result.append(dict(id=key, name=record['name'],
                           net=next(iter(owned.values())).GetNetname(), count=len(owned),
                           status='Managed' if not modified else
                           f'{modified} manually edited vias will be preserved',
                           removable=len(owned) - modified, extra=0,
                           points=[point_mm(v.GetPosition()) for v in owned.values()],
                           record=display_record))
    return result


def scene(board, trace_mode=False):
    ds = board.GetDesignSettings()
    active_preset = ds.GetViaSizeIndex()
    if not 0 <= active_preset < len(ds.m_ViasDimensionsList):
        active_preset = 0
    nets = {}
    for net in board.GetNetsByNetcode().values():
        if net.GetNetname():
            nc = ds.m_NetSettings.GetEffectiveNetClass(net.GetNetname())
            nets[net.GetNetname()] = [nc.GetViaDiameter() / 1e6, nc.GetViaDrill() / 1e6]
    selected = [item for item in current_selection()
                if isinstance(item, (pcbnew.ZONE, pcbnew.PCB_SHAPE))]
    selection, selection_error = None, None
    if len(selected) == 1:
        try:
            selection = item_region(board, selected[0])
        except ValueError as exc:
            selection_error = str(exc)
    trace, trace_error = None, None
    if trace_mode:
        from .trace_fence_native import read_trace

        try:
            trace = read_trace(board)
        except ValueError as exc:
            trace_error = str(exc)
    sets = [g for g in catalog(board) if bool(
        g['record']['region']['kind'] == 'trace') == trace_mode]
    last = load_store(board.GetFileName()).get('last', {})
    if bool(last.get('region', {}).get('kind') == 'trace') != trace_mode:
        last = {}
    if trace_mode and last:
        live_ids = {uid(t) for t in board.GetTracks()}
        if any(k not in live_ids for k in last.get('region', {}).get('tracks', [])):
            last = {}
    return dict(board=board.GetFileName(), outline=contours(outline(board)), nets=nets,
                presets=[[v.m_Diameter / 1e6, v.m_Drill / 1e6]
                         for v in ds.m_ViasDimensionsList], active_preset=active_preset,
                selected_region=selection, selection_error=selection_error,
                selected_trace=trace, trace_error=trace_error, sets=sets, last=last)


def resolve(board, values):
    values = dict(values)
    net = board.FindNet(values.get('net', ''))
    if net is None or not net.GetNetCode():
        raise ValueError('The chosen net no longer exists on this board.')
    ds = board.GetDesignSettings()
    source = values.get('size_source', 'board')
    if source not in ('board', 'netclass', 'custom') and not source.startswith('preset:'):
        raise ValueError('Choose a board preset, netclass or custom via size.')
    index = ds.GetViaSizeIndex() if source == 'board' else 0
    if source == 'board' and not 0 <= index < len(ds.m_ViasDimensionsList):
        index = 0
    if source.startswith('preset:'):
        index = int(source.split(':')[1])
        if not 0 < index < len(ds.m_ViasDimensionsList):
            raise ValueError('The board via preset no longer exists.')
    if source != 'custom':
        if index:
            v = ds.m_ViasDimensionsList[index]
            values['diameter'], values['drill'] = v.m_Diameter / 1e6, v.m_Drill / 1e6
        else:
            nc = ds.m_NetSettings.GetEffectiveNetClass(net.GetNetname())
            values['diameter'], values['drill'] = nc.GetViaDiameter() / 1e6, nc.GetViaDrill() / 1e6
    values = settings(values)
    if (values['diameter'] * 1e6 < ds.m_ViasMinSize or
        values['drill'] * 1e6 < ds.m_MinThroughDrill or
        (values['diameter'] - values['drill']) * 5e5 < ds.m_ViasMinAnnularWidth):
        raise ValueError('Via dimensions violate board minimum diameter, drill or annular ring.')
    if min(values['pitch_x'], values['pitch_y']) * 1e6 < (
            values['diameter'] * 1e6 + ds.m_MinClearance):
        raise ValueError('Spacing would violate clearance between generated vias.')
    return values, net


def common_translation(live, saved):
    # Accept a board/set move only when every surviving UUID has the same
    # displacement and there are at least two distinct original positions.
    offsets = set()
    originals = set()
    for key, via in live.items():
        x, y = (round(value * 1e6) for value in saved[key][:2])
        position = via.GetPosition()
        offsets.add((position.x - x, position.y - y))
        if len(offsets) > 1:
            return (0, 0)
        originals.add((x, y))
    return offsets.pop() if len(originals) >= 2 else (0, 0)


def unchanged(via, old, net, offset=(0, 0)):
    position = via.GetPosition()
    return (via.GetNetname() == net and not via.IsLocked() and
            via.GetViaType() == pcbnew.VIATYPE_THROUGH and
            abs(position.x - round(old[0] * 1e6) - offset[0]) <= 1 and
            abs(position.y - round(old[1] * 1e6) - offset[1]) <= 1 and
            abs(via.GetDrillValue() / 1e6 - old[3]) <= 1e-6 and
            all(abs(via.GetWidth(layer) / 1e6 - old[2]) <= 1e-6
                for layer in via.GetBoard().GetEnabledLayers().CuStack()))


def ownership(board, identities, store, select=False):
    live = {uid(v): v for v in board.GetTracks() if isinstance(v, pcbnew.PCB_VIA)}
    chosen = []
    for key in set(identities):
        record = store['records'].get(key)
        if record is None:
            raise ValueError('Stitching ownership is missing; refresh the set list.')
        owned = {k: live[k] for k in record['vias'] if k in live}
        offset = common_translation(owned, record['vias'])
        vias = [v for k, v in owned.items() if
                select or unchanged(v, record['vias'][k], record['settings']['net'], offset)]
        chosen.append((key, vias))
    return chosen


def plan(board, request):
    cancel = checker(request.get('cancel_file'))
    started = time.monotonic()
    values, net = resolve(board, request['settings'])
    region = dict(request['region'])
    trace = region['kind'] == 'trace'
    if trace:
        from .trace_fence_native import read_trace

        region = read_trace(board, region['tracks'])
        if region['net'] == values['net']:
            raise ValueError('Choose a separate fence net, normally GND; '
                             'do not use the RF signal net.')
        if values['pattern'] != 'trace':
            raise ValueError('Choose Via Fencing in the Via Tools selector for trace fences.')
    if region['kind'] in ('zone', 'shape'):
        item = region_item(board, region['uuid'])
        if item is None:
            raise ValueError('The selected region was deleted; select it again.')
        region = item_region(board, item)
        if region.get('net', values['net']) != values['net']:
            raise ValueError('The region zone belongs to another net.')
    board_poly = outline(board)
    rings = contours(board_poly)
    points = ([p for ring in rings for p in ring[0]] if region['kind'] == 'board' else
              region['points'] if trace else polygon(region['points']))
    xs, ys = zip(*points)
    radius = round(values['diameter'] * 5e5)
    ds = board.GetDesignSettings()
    clearance = max(ds.m_MinClearance,
                    ds.m_NetSettings.GetEffectiveNetClass(net.GetNetname()).GetClearance())
    boundary = round(values['boundary'] * 1e6)
    board_edge = max(round(values['edge'] * 1e6), ds.m_CopperEdgeClearance)
    candidate_paths, path_lengths = [], []
    fence = values['pattern'] in ('fence', 'trace')
    if trace:
        import math

        from .trace_fence import offset_path, sample_open

        gap = float(values.get('trace_gap', .3))
        if not math.isfinite(gap) or gap < 0:
            raise ValueError('Trace copper gap must be finite and non-negative.')
        values['trace_gap'] = gap
        side = values.get('side', 'both')
        if side not in ('left', 'right', 'both'):
            raise ValueError('Choose left, right or both sides of the trace.')
        distance = region['width_mm'] / 2 + values['diameter'] / 2 + gap
        candidates = []
        for direction in ([1, -1] if side == 'both' else [1] if side == 'left' else [-1]):
            locations, length = sample_open(offset_path(points, distance, direction),
                                            values['pitch_x'])
            candidate_paths.extend((len(path_lengths), station) for _, station in locations)
            path_lengths.append(length)
            candidates.extend(point for point, _ in locations)
        if len(candidates) > MAX_CANDIDATES:
            raise ValueError('Trace fence exceeds the candidate limit; increase spacing.')
    elif fence:
        if region['kind'] == 'board':
            source = board_poly
            inset = radius + max(boundary, board_edge) + 2000
        elif region['kind'] == 'zone':
            source = region_item(board, region['uuid']).Outline()
            inset = radius + boundary + 2000
        else:
            source = pcbnew.SHAPE_POLY_SET()
            source.NewOutline()
            for x, y in points:
                source.Append(round(x * 1e6), round(y * 1e6))
            inset = radius + boundary + 2000
        contour = pcbnew.SHAPE_POLY_SET(source)
        contour.Inflate(-inset, pcbnew.CORNER_STRATEGY_ROUND_ALL_CORNERS, 1000)
        if not contour.OutlineCount():
            raise ValueError('The fence inset consumes this region; reduce setback/diameter.')
        candidates = []
        for loops in contours(contour):
            # Include cutout/hole boundaries, offset toward the permitted copper side.
            for loop in loops:
                locations, length = perimeter_points(loop, values['pitch_x'])
                path_id = len(path_lengths)
                path_lengths.append(length)
                candidates.extend(p for p, _ in locations)
                candidate_paths.extend((path_id, distance) for _, distance in locations)
                if len(candidates) > MAX_CANDIDATES:
                    raise ValueError('Fence exceeds the candidate limit. Increase spacing.')
    else:
        candidates = grid((min(xs), min(ys), max(xs), max(ys)), values)
    layers = list(board.GetEnabledLayers().CuStack())
    zones, keepouts, foreign = [], [], []
    for zone in board.Zones():
        cancel()
        if zone.GetIsRuleArea():
            if (zone.GetDoNotAllowVias() and
                    any(layer in layers for layer in zone.GetLayerSet().Seq())):
                keepouts.append(zone.Outline())
        elif any(layer in layers for layer in zone.GetLayerSet().Seq()):
            if not zone.IsFilled() or zone.NeedRefill():
                raise ValueError('Copper fills are missing/stale. Refill zones in KiCad, '
                                 'then request a new preview.')
            for layer in zone.GetLayerSet().CuStack():
                poly = zone.GetFilledPolysList(layer)
                if zone.GetNetCode() == net.GetNetCode():
                    zones.append((layer, poly, uid(zone)))
                else:
                    nc = ds.m_NetSettings.GetEffectiveNetClass(zone.GetNetname())
                    foreign.append((poly, max(clearance, nc.GetClearance())))
    if len({layer for layer, _, _ in zones}) < 2:
        raise ValueError('The chosen net needs filled copper on at least two copper layers.')
    board_centers = inset_centers(board_poly, radius + board_edge)
    copper_centers = [(layer, inset_centers(poly, radius + boundary), key)
                      for layer, poly, key in zones]
    excluded = set()
    if request.get('replace'):
        for _, vias in ownership(board, [request['replace']], load_store(board.GetFileName())):
            excluded.update(uid(v) for v in vias)
    # Conservative obstacle checks: even same-net pads/tracks are avoided. Index
    # bounding boxes so full-board grids do not scan every item for every candidate.
    buckets = defaultdict(list)
    same_net_smt_pads = []
    cell = 5_000_000
    items = list(board.GetTracks())
    for fp in board.GetFootprints():
        items.extend(fp.Pads())
        items.extend(g for g in fp.GraphicalItems() if g.GetLayer() in layers)
    for drawing in board.Drawings():
        if drawing.GetLayer() in layers:
            items.append(drawing)
    for item in items:
        cancel()
        if uid(item) in excluded:
            continue
        if (not values.get('avoid_pad', True) and isinstance(item, pcbnew.PAD)
                and item.GetAttribute() == pcbnew.PAD_ATTRIB_SMD
                and item.GetNetCode() == net.GetNetCode()):
            same_net_smt_pads.append(item)
            continue
        box = item.GetBoundingBox()
        shape_layers = [layer for layer in layers if item.IsOnLayer(layer)]
        item_clearance = clearance
        if isinstance(item, pcbnew.BOARD_CONNECTED_ITEM):
            nc = ds.m_NetSettings.GetEffectiveNetClass(item.GetNetname())
            item_clearance = max(clearance, nc.GetClearance())
        if isinstance(item, (pcbnew.PAD, pcbnew.PCB_TRACK, pcbnew.PCB_SHAPE)):
            shapes = [(item.GetEffectiveShape(layer), item_clearance) for layer in shape_layers]
            shapes = [(shape, gap) for shape, gap in shapes if shape]
        else:
            # Text and other copper graphics use a conservative box; some legacy
            # classes assert rather than providing an effective-shape implementation.
            shape = pcbnew.SHAPE_POLY_SET()
            shape.NewOutline()
            for x, y in ((box.GetX(), box.GetY()), (box.GetRight(), box.GetY()),
                         (box.GetRight(), box.GetBottom()), (box.GetX(), box.GetBottom())):
                shape.Append(x, y)
            shapes = [(shape, item_clearance)]
        if isinstance(item, (pcbnew.PAD, pcbnew.PCB_VIA)):
            hole = item.GetEffectiveHoleShape()
            if hole:
                shapes.append((hole, max(ds.m_HoleClearance, ds.m_HoleToHoleMin)))
        if not shapes:
            continue
        margin = max(item_clearance, ds.m_HoleClearance, ds.m_HoleToHoleMin) + radius
        x0, y0 = box.GetX() - margin, box.GetY() - margin
        x1, y1 = box.GetRight() + margin, box.GetBottom() + margin
        for iy in range(y0 // cell, y1 // cell + 1):
            for ix in range(x0 // cell, x1 // cell + 1):
                buckets[ix, iy].extend(shapes)
    from .stitching_protection_native import protection_shapes

    guards = defaultdict(list)
    protection_regions = []
    for shape, gap, reason in protection_shapes(board, values):
        box = shape.BBox()
        margin = radius + gap
        for iy in range((box.GetY()-margin)//cell, (box.GetBottom()+margin)//cell+1):
            for ix in range((box.GetX()-margin)//cell, (box.GetRight()+margin)//cell+1):
                guards[ix, iy].append((shape, gap, reason))
        protection_regions.append(dict(reason=reason,
            bounds_mm=[(box.GetX()-gap)/1e6, (box.GetY()-gap)/1e6,
                       (box.GetRight()+gap)/1e6, (box.GetBottom()+gap)/1e6]))
    accepted, rejected = [], []
    strict = values.get('connection', 'two') == 'all'
    accepted_paths = defaultdict(list)
    for candidate_index, (x, y) in enumerate(candidates):
        cancel()
        if fence and time.monotonic() - started > 12:
            raise ValueError('Preview exceeded its time budget; increase spacing '
                             'or narrow the region.')
        point = pcbnew.VECTOR2I(round(x * 1e6), round(y * 1e6))
        circle = pcbnew.SHAPE_CIRCLE(point, radius)
        reason = None
        if not board_centers.Contains(point, -1, 0, True):
            reason = 'board edge / cutout'
        elif region['kind'] not in ('board', 'trace') and not inside((x, y), points,
                                                     (radius + boundary) / 1e6):
            reason = 'region boundary'
        elif any(poly.Collide(circle) for poly in keepouts):
            reason = 'via keepout'
        elif (protected := next((why for shape, gap, why in
                                 guards[point.x//cell, point.y//cell]
                                 if shape.Collide(circle, gap) and not (
                                     not values.get('avoid_pad', True)
                                     and why.startswith('component courtyard:')
                                     and any(pad.GetParent().GetReference() == why.split(': ', 1)[1]
                                             and any(pad.GetEffectiveShape(layer).Collide(circle)
                                                     for layer in pad.GetLayerSet().CuStack())
                                             for pad in same_net_smt_pads))), None)):
            reason = protected
        elif any(poly.Collide(circle, gap) for poly, gap in foreign):
            reason = 'other-net copper'
        elif any(shape.Collide(circle, gap)
                 for shape, gap in buckets[point.x // cell, point.y // cell]):
            reason = 'pad / track / via clearance'
        elif fence and any((x - px) ** 2 + (y - py) ** 2 <
                           (max(values['diameter'] + clearance / 1e6,
                                values['drill'] + ds.m_HoleToHoleMin / 1e6)) ** 2
                           for px, py in accepted):
            reason = 'fence corner / via spacing'
        else:
            contacts = {layer for layer, poly, _ in copper_centers
                        if poly.Contains(point, -1, 0, True)}
            in_selected = region['kind'] != 'zone' or any(
                key == region['uuid'] and poly.Contains(point, -1, 0, True)
                for _, poly, key in copper_centers)
            if not in_selected or len(contacts) < (len(layers) if strict else 2):
                reason = 'insufficient copper contact'
        if reason:
            rejected.append([x, y, reason])
        else:
            accepted.append([x, y])
            if fence:
                path_id, distance = candidate_paths[candidate_index]
                accepted_paths[path_id].append(distance)
    from .trace_fence import open_gap

    gap_fn = open_gap if trace else fence_gaps
    return dict(settings=values, region=region, accepted=accepted, rejected=rejected,
                protection_regions=protection_regions,
                reasons=dict(Counter(p[2] for p in rejected)), clearance_mm=clearance / 1e6,
                replace=request.get('replace'), name=request.get('name') or 'Ground stitching',
                fence=(dict(spacing_mm=values['pitch_x'], contours=len(path_lengths),
                            largest_gap_mm=max(gap_fn(length, accepted_paths[i])
                                               for i, length in enumerate(path_lengths)))
                       if fence else None))


def menu_item(menu, label):
    for item in menu.GetMenuItems():
        if item.GetItemLabelText() == label:
            return item
        if item.GetSubMenu():
            found = menu_item(item.GetSubMenu(), label)
            if found:
                return found
    return None


def editor_frame():
    for window in wx.GetTopLevelWindows():
        if not isinstance(window, wx.Frame):
            continue
        bar = window.GetMenuBar()
        if bar and any(menu_item(menu, COMMIT_LABEL) for menu, _ in bar.GetMenus()):
            return window
    return None


def transaction(board, job):
    global _pending
    if _pending is not None:
        raise RuntimeError('Another board-edit transaction is in progress.')
    frame = editor_frame()
    item = next((found for menu, _ in frame.GetMenuBar().GetMenus()
                 if (found := menu_item(menu, COMMIT_LABEL))), None) if frame else None
    if item is None:
        raise RuntimeError('Restart PCB Editor to load the native board-edit commit action.')
    _pending = dict(board=board.GetFileName(), job=job)
    try:
        event = wx.CommandEvent(wx.EVT_MENU.typeId, item.GetId())
        frame.GetEventHandler().ProcessEvent(event)
        if 'error' in _pending:
            # Native action wrapper has now captured the complete partial change.
            undo_item = next((found for menu, _ in frame.GetMenuBar().GetMenus()
                              if (found := menu_item(menu, wx.GetTranslation('Undo')))), None)
            undo = wx.CommandEvent(wx.EVT_MENU.typeId, undo_item.GetId()) if undo_item else None
            if undo is None or not frame.GetEventHandler().ProcessEvent(undo):
                raise RuntimeError('Board edit failed; use Edit > Undo before proceeding: '
                                   + _pending['error'])
            raise RuntimeError('Board edit failed and was undone: ' + _pending['error'])
        if not _pending.get('ran'):
            raise RuntimeError('KiCad did not execute the board-edit action.')
        return _pending['result']
    finally:
        _pending = None


def commit_pending():
    """Called only by KiCad's ActionPlugin.Run, inside its native undo wrapper."""
    if _pending is None:
        return
    _pending['ran'] = True
    try:
        board = pcbnew.GetBoard()
        if board.GetFileName() != _pending['board']:
            raise RuntimeError('The open board changed before the transaction.')
        _pending['result'] = _pending['job'](board)
    except Exception as exc:
        _pending['error'] = str(exc)


def remove_members(board, chosen):
    for _, vias in chosen:
        for via in vias:
            board.RemoveNative(via)  # Native undo buffer owns removed objects.


def dispatch(board, operation, payload):
    global _preview
    if operation == 'stitch_loose_scan':
        from .stitching_cleanup_native import scan

        return scan(board, payload)
    if operation == 'stitch_net_path':
        from .trace_fence_native import read_trace

        name = str(payload.get('net', '')).strip()
        tracks = [uid(t) for t in board.GetTracks() if not isinstance(t, pcbnew.PCB_VIA) and
                  t.GetNetname().replace('{slash}', '/') == name]
        if not tracks:
            raise ValueError('No routed tracks found for that signal net. Check the exact name.')
        try:
            return read_trace(board, tracks)
        except ValueError as exc:
            raise ValueError(f'{exc} Select the intended same-layer trace section in PCB Editor '
                             'and use Use selected trace instead.') from exc
    if operation == 'stitch_stackup':
        from .rf_guidance import saved_dielectrics

        return saved_dielectrics(board.GetFileName())
    if operation == 'stitch_scene':
        return scene(board, payload.get('trace_mode', False))
    if operation == 'stitch_preview':
        result = plan(board, payload)
        token = secrets.token_hex(16)
        _preview = (board.GetFileName(), token, result)
        return dict(result, token=token)
    store = load_store(board.GetFileName())
    if operation == 'stitch_select':
        chosen = ownership(board, payload['ids'], store, select=True)
        for item in current_selection():
            item.ClearSelected()
            if isinstance(item, pcbnew.PCB_GROUP):
                for child in item.GetItems():
                    child.ClearSelected()
        for _, vias in chosen:
            for via in vias:
                via.SetSelected()
        pcbnew.Refresh()  # Synchronizes flags with the actual native selection tool.
        return sum(len(vias) for _, vias in chosen)
    if operation == 'stitch_remove':
        chosen = ownership(board, payload['ids'], store)
        count = sum(len(vias) for _, vias in chosen)
        if not count:
            raise ValueError('No unchanged, unlocked stitching vias remain. Manually edited '
                             'or locked vias are preserved.')

        def remove(live):
            remove_members(live, chosen)
            # A removal cannot create a new copper short. Defer expensive zone
            # fill so several cleanup actions can be batched before one refill.
            live.BuildConnectivity()
            pcbnew.Refresh()
            return count

        _preview = None
        return transaction(board, remove)
    if operation != 'stitch_apply':
        raise ValueError('Unsupported stitching operation.')
    if (_preview is None or _preview[:2] != (board.GetFileName(), payload.get('token'))):
        raise ValueError('Preview expired. Request a fresh preview before applying.')
    old = _preview[2]
    current = plan(board, old)
    if any(current[k] != old[k] for k in ('settings', 'region', 'accepted')):
        _preview = None
        raise ValueError('Board geometry/defaults changed. Request a fresh preview.')
    if not current['accepted']:
        raise ValueError('There are no accepted locations to place.')
    replace = ownership(board, [old['replace']], store) if old.get('replace') else []
    identity = str(uuid.uuid4())
    vias = []
    net = board.FindNet(current['settings']['net'])
    values = current['settings']
    for x, y in current['accepted']:
        via = pcbnew.PCB_VIA(board)
        via.SetPosition(pcbnew.VECTOR2I(round(x * 1e6), round(y * 1e6)))
        via.SetViaType(pcbnew.VIATYPE_THROUGH)
        via.SetLayerPair(pcbnew.F_Cu, pcbnew.B_Cu)
        via.SetWidth(round(values['diameter'] * 1e6))
        via.SetDrill(round(values['drill'] * 1e6))
        via.SetNetCode(net.GetNetCode())
        via.SetIsFree(True)
        vias.append(via)
    record = dict(name=current['name'], region=current['region'], settings=values,
                  vias={uid(v): [*point_mm(v.GetPosition()), v.GetWidth(pcbnew.F_Cu) / 1e6,
                                 v.GetDrillValue() / 1e6] for v in vias})
    # Journal before touching the board; retained records also allow undo/redo recovery.
    store['records'][identity] = record
    store['last'] = dict(settings=values, region=current['region'], name=current['name'])
    save_store(board.GetFileName(), store)

    def apply(live):
        remove_members(live, replace)
        for via in vias:
            live.Add(via)
        # Preview checks existing copper. Final zone connectivity depends on
        # the user's next KiCad refill.
        live.BuildConnectivity()
        return dict(id=identity, count=len(vias))

    _preview = None  # A mutation token is single-use, including on failure.
    return transaction(board, apply)

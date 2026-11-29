"""Conservative redundant-copper detection using exact integer geometry."""
from collections import Counter, defaultdict
from math import gcd, hypot


def _inside_wider_track(narrow, wide):
    """A straight segment's capsule fits in a wider straight capsule.

    A capsule is convex, so containing both eroded endpoint disks contains the
    whole narrow segment. Squared integer comparisons avoid rounding a marginal
    overlap into a deletion.
    """
    difference = wide['width'] - narrow['width']
    if difference <= 0:
        return False
    ax, ay = wide['start']
    bx, by = wide['end']
    dx, dy = bx - ax, by - ay
    length_squared = dx * dx + dy * dy
    if not length_squared:
        return False
    for px, py in (narrow['start'], narrow['end']):
        ux, uy = px - ax, py - ay
        projection = ux * dx + uy * dy
        if projection <= 0:
            distance_squared = ux * ux + uy * uy
            if 4 * distance_squared > difference * difference:
                return False
        elif projection >= length_squared:
            vx, vy = px - bx, py - by
            distance_squared = vx * vx + vy * vy
            if 4 * distance_squared > difference * difference:
                return False
        elif 4 * (ux * dy - uy * dx) ** 2 > difference * difference * length_squared:
            return False
    return True


def analyze(rows, check=None):
    """Only remove copper fully covered by retained, identical-property copper.

    No snapping tolerance, via removal or branch pruning.
    Locked/grouped objects can cover other copper but are never removed.
    """
    lines, arcs = defaultdict(list), defaultdict(list)
    mixed_width_tracks = defaultdict(list)
    if check:
        check()
    endpoints = Counter((row['net'], row['layer'], tuple(point))
                        for row in rows for point in (row['start'], row['end']))
    anchored = {tuple(point) for row in rows for point in row.get('anchored', ())}
    for row in rows:
        if check:
            check()
        if row['net'] <= 0:
            continue  # Unassigned copper has no common electrical-net contract.
        base = (row['net'], row['layer'], row['width'], tuple(row['mask']))
        a, b = tuple(row['start']), tuple(row['end'])
        if row['kind'] == 'arc':
            arcs[base + (tuple(sorted((a, b))), tuple(row['mid']))].append(row)
            continue
        dx, dy = b[0] - a[0], b[1] - a[1]
        factor = gcd(dx, dy)
        if not factor:
            continue
        dx, dy = dx // factor, dy // factor
        if dx < 0 or (dx == 0 and dy < 0):
            dx, dy = -dx, -dy
        start, end = sorted((a[0] * dx + a[1] * dy, b[0] * dx + b[1] * dy))
        offset = a[0] * dy - a[1] * dx
        lines[base + (dx, dy, offset)].append((start, end, row))
        mixed_width_tracks[(row['net'], row['layer'], tuple(row['mask']))].append(row)
    redundant, partial, fusions = [], [], []

    def result(row, keep, reason):
        return dict(id=row['id'], net=row['name'], layer=row['layer'],
                    length_mm=row['length_mm'], reason=reason, keep=keep)

    for group in arcs.values():
        if check:
            check()
        group.sort(key=lambda row: (not row['protected'], row['id']))
        keeper = group[0]
        for row in group[1:]:
            if not row['protected']:
                redundant.append(result(row, [keeper['id']], 'Duplicate arc'))
    for key, intervals in lines.items():
        if check:
            check()
        if len(intervals) > 2000:
            raise ValueError('Too many collinear tracks for one cleanup preview. '
                             'Narrow the scan to an individual net.')
        intervals.sort(key=lambda entry: (not entry[2]['protected'],
                                          -(entry[1] - entry[0]), entry[2]['id']))
        retained = []
        for start, end, row in intervals:
            if check:
                check()
            cursor, keep = start, []
            for left, right, other in sorted(retained, key=lambda entry: entry[0]):
                if check:
                    check()
                if left > cursor:
                    break
                if right > cursor:
                    cursor = right
                    keep.append(other['id'])
                if cursor >= end:
                    break
            if cursor >= end and not row['protected']:
                redundant.append(result(row, keep, 'Fully covered straight track'))
            else:
                retained.append((start, end, row))
        # Remaining overlaps need review; neither member is safe to delete whole.
        retained.sort(key=lambda entry: entry[0])
        for i, (start, end, row) in enumerate(retained):
            if check:
                check()
            for left, right, other in retained[i + 1:]:
                if left >= end:
                    break
                if min(end, right) > max(start, left):
                    partial.append(result(row, [other['id']], 'Retained overlap: review'))
        # Join overlapping intervals and exact end-to-end continuations.
        # Keep shared endpoints where other tracks, pads or vias need a junction.
        ordered = sorted(intervals, key=lambda entry: (entry[0], entry[1]))
        components, component, edge = [], [], None
        joined = False
        dx, dy = key[4:6]

        def at(entry, value, dx=dx, dy=dy):
            row = entry[2]
            return (row['start'] if row['start'][0] * dx + row['start'][1] * dy == value
                    else row['end'])

        for entry in ordered:
            start, _, row = entry
            point = tuple(at(entry, start))
            touches = (bool(component) and start == edge and point not in anchored
                       and endpoints[row['net'], row['layer'], point] == 2
                       and not row['protected'] and not component[-1][2]['protected'])
            if component and start >= edge and not touches:
                components.append((component, joined))
                component = []
                joined = False
            joined |= touches
            component.append(entry)
            edge = max(edge, entry[1]) if edge is not None and len(component) > 1 else entry[1]
        if component:
            components.append((component, joined))
        for component, joined in components:
            if check:
                check()
            if len(component) < 2 or any(row['protected'] for _, _, row in component):
                continue
            def crossings(members):
                for a, b, _ in members:
                    for c, d, _ in members:
                        if check:
                            check()
                        yield a < c < b < d

            if not joined and not any(crossings(component)):
                continue
            first = min(component, key=lambda entry: entry[0])
            last = max(component, key=lambda entry: entry[1])
            begin, finish = at(first, first[0]), at(last, last[1])
            fusions.append(dict(ids=sorted(row['id'] for _, _, row in component),
                                net=first[2]['name'], layer=first[2]['layer'],
                                start=begin, end=finish,
                                saved_mm=sum(row['length_mm'] for _, _, row in component)
                                - hypot(finish[0]-begin[0],finish[1]-begin[1]) / 1e6))
    fused = {identity for item in fusions for identity in item['ids']}
    redundant = [row for row in redundant if row['id'] not in fused]
    removed = {row['id'] for row in redundant}
    unavailable = removed | fused
    # A narrow straight copper capsule completely inside a retained wider one
    # adds no copper, including when the centerlines have a small offset or a
    # different angle. Preserve the wider shape and remove only the narrow one.
    cell = 10_000_000
    for group in mixed_width_tracks.values():
        if check:
            check()
        if len({row['width'] for row in group}) < 2:
            continue
        buckets = defaultdict(list)
        for row in group:
            if check:
                check()
            ax, ay = row['start']
            bx, by = row['end']
            radius = (row['width'] + 1) // 2
            for x in range((min(ax, bx) - radius) // cell,
                           (max(ax, bx) + radius) // cell + 1):
                for y in range((min(ay, by) - radius) // cell,
                               (max(ay, by) + radius) // cell + 1):
                    buckets[x, y].append(row)
        for row in sorted(group, key=lambda item: -item['width']):
            if check:
                check()
            if row['protected'] or row['id'] in unavailable:
                continue
            x, y = row['start']
            keeper = next((other for other in buckets[x // cell, y // cell]
                           if other['width'] > row['width'] and other['id'] not in unavailable
                           and _inside_wider_track(row, other)), None)
            if keeper is not None:
                redundant.append(result(row, [keeper['id']],
                                        'Fully covered by wider straight track'))
                unavailable.add(row['id'])
    partial = [row for row in partial if row['id'] not in fused]
    return dict(redundant=redundant, partial=partial, fusions=fusions,
                removed_length_mm=sum(row['length_mm'] for row in redundant))

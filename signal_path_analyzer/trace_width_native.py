"""Preview and apply layer-specific widths to routed copper."""
import math
import re
import secrets
from collections import Counter
from fnmatch import fnmatchcase

import pcbnew

from .cancellation import checker
from .stitching_native import transaction

_preview = None


def _layers(board):
    copper = (pcbnew.F_Cu, *range(pcbnew.In1_Cu, pcbnew.In30_Cu + 1, 2), pcbnew.B_Cu)
    return {pcbnew.LayerName(layer): layer for layer in copper if board.IsLayerEnabled(layer)}


def _settings(board, supplied):
    minimum = board.GetDesignSettings().m_TrackMinWidth
    result = {}
    for name, layer in _layers(board).items():
        for category, raw in supplied.get(name, {}).items():
            if category not in ('signal', 'power', 'ground') or not str(raw).strip():
                continue
            try:
                mm = float(str(raw).replace(',', '.'))
            except ValueError as exc:
                raise ValueError(f'{name} {category}: enter a width in mm or leave blank.') from exc
            if not math.isfinite(mm) or not 0 < mm <= 100 or pcbnew.FromMM(mm) < minimum:
                raise ValueError(f'{name} {category}: width must be at least the board minimum '
                                 f'({pcbnew.ToMM(minimum):g} mm) and at most 100 mm.')
            result[layer, category] = pcbnew.FromMM(mm)
    return result


def _category(name, netclass, names, protected):
    leaf = name.rsplit('/', 1)[-1].upper()
    kind = netclass.GetName().upper()
    if netclass.GetTuningProfile() or any(fnmatchcase(name.upper(), glob) for glob in protected):
        return 'protected'
    if any(name.endswith(end) and name[:-1] + mate in names
           for end, mate in (('_P', 'N'), ('_N', 'P'), ('+', '-'), ('-', '+'))):
        return 'protected'
    if 'GND' in kind or re.search(r'(?:^|_)(?:[ADP]GND|GND[A-Z]*|VSS)(?:_|$)', leaf):
        return 'ground'
    if ('POWER' in kind or 'SUPPLY' in kind or re.search(
            r'(?:^|_)(?:PWR|VBUS|VBAT|VIN|VOUT|VCC[A-Z0-9]*|VDD[A-Z0-9]*|'
            r'\+?\d+V\d*)(?:_|$)', leaf)):
        return 'power'
    return 'signal'


def _plan(board, settings, protected, minimum_only, check):
    net_settings = board.GetDesignSettings().m_NetSettings
    names = {net.GetNetname() for net in board.GetNetsByNetcode().values()}
    categories = {}
    enabled_targets = {layer for layer, _ in settings}
    objects, changes, counts, skipped = {}, {}, Counter(), Counter()
    for index, item in enumerate(board.GetTracks()):
        if index % 128 == 0:
            check()
            yield
        if isinstance(item, pcbnew.PCB_VIA):
            continue
        layer = item.GetLayer()
        if layer not in enabled_targets:
            skipped['Layer left blank'] += 1
            continue
        if item.IsLocked() or item.GetNetCode() <= 0:
            skipped['Locked or unassigned'] += 1
            continue
        name = item.GetNetname()
        if name not in categories:
            categories[name] = _category(name, net_settings.GetEffectiveNetClass(name),
                                         names, protected)
        category = categories[name]
        target = settings.get((layer, category))
        old = item.GetWidth()
        if target is None or target == old or (minimum_only and target < old):
            skipped[category] += 1
            continue
        key = item.m_Uuid.AsString()
        objects[key] = item
        changes[key] = (name, layer, old, target)
        counts[pcbnew.LayerName(layer), category, old, target] += 1
    return objects, changes, counts, skipped


def dispatch(board, operation, payload):
    if operation == 'width_info':
        return {'layers': list(_layers(board)),
                'minimum_mm': pcbnew.ToMM(board.GetDesignSettings().m_TrackMinWidth)}
    steps = width_steps(board, operation, payload)
    while True:
        try:
            next(steps)
        except StopIteration as finished:
            return finished.value


def width_steps(board, operation, payload, before_commit=lambda: None):
    global _preview
    check = checker(payload.get('cancel_file'))
    if operation == 'width_preview':
        _preview = None
        settings = _settings(board, payload['widths'])
        protected = tuple(s.strip().upper() for s in payload.get('protected', '').split(',')
                          if s.strip())
        minimum_only = payload.get('minimum_only', False)
        _, changes, counts, skipped = yield from _plan(
            board, settings, protected, minimum_only, check)
        check()
        token = secrets.token_hex(16)
        _preview = (board.GetFileName(), token, settings, protected, minimum_only, changes)
        return dict(token=token, changed=len(changes), skipped=skipped,
                    rows=[dict(layer=layer, category=category, old=pcbnew.ToMM(old),
                               new=pcbnew.ToMM(new), count=count)
                          for (layer, category, old, new), count in sorted(counts.items())])
    if operation != 'width_apply':
        raise ValueError('Unknown trace width operation.')
    if not _preview or _preview[:2] != (board.GetFileName(), payload.get('token')):
        raise ValueError('Preview this board before applying trace widths.')
    _, _, settings, protected, minimum_only, expected = _preview
    objects, changes, _, _ = yield from _plan(board, settings, protected, minimum_only, check)
    if changes != expected or not changes:
        raise ValueError('Tracks or their rules changed. Preview again before applying.')

    def edit(_live):
        for key, (_, _, _, width) in changes.items():
            objects[key].SetWidth(width)
        return {'changed': len(changes), 'committed': True}

    from .cancellation import check_payload

    # Check the marker again without throttling at the atomic commit boundary.
    check_payload(payload)
    before_commit()
    result = transaction(board, edit)
    pcbnew.Refresh()
    _preview = None
    return result

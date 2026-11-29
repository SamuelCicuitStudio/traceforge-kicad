"""KiCad 10 in-process helper. All board access executes on KiCad's wx main thread."""
from __future__ import annotations

import atexit
import hmac
import json
import os
import re
import secrets
import socket
import threading
from pathlib import Path

import pcbnew
import wx

from signal_path_analyzer.native_selection import current_selection
from signal_path_analyzer.native_timeout import editor_timeout

LIMIT = 32 * 1024 * 1024
REGISTRY = Path(os.environ.get('LOCALAPPDATA', Path.home())) / 'TraceForge' / 'native-bridge'


def board_path(board):
    return os.path.normcase(os.path.abspath(board.GetFileName()))


class TransientHighlight:
    """Keep UUIDs and previous flags, never pointers to potentially deleted board items."""
    def __init__(self):
        self.board = None
        self.previous = {}
        self.selection = set()
        self.dim = True
        self.dim_active = False
        self.exact_vias = False

    def clear(self, board, items, restore_selection=True):
        native_selection = ({it.m_Uuid.AsString() for it in current_selection()}
                            if not restore_selection else set())
        if (self.dim_active or self.exact_vias) and self.board == board_path(board):
            if self.exact_vias:
                from .net_focus import clear_exact

                clear_exact(board)
            else:
                from .net_focus import run

                run('clearHighlight')
            board.ResetNetHighLight()
        self.dim_active = False
        if self.board == board_path(board):
            for item in items:
                old = self.previous.get(item.m_Uuid.AsString())
                if old is not None:
                    if restore_selection:
                        if old[0]:
                            item.SetSelected()
                        else:
                            item.ClearSelected()
                    elif item.m_Uuid.AsString() not in native_selection:
                        # Direct SetSelected flags on pads can outlive KiCad's native
                        # selection container. Release our stale flags, keep new picks.
                        item.ClearSelected()
                    if old[1]:
                        item.SetBrightened()
                    else:
                        item.ClearBrightened()
        self.board, self.previous = None, {}
        self.selection = set()
        self.exact_vias = False

    def apply(self, board, items, nets, refs, identities=None):
        self.clear(board, items)
        self.board = board_path(board)
        chosen = []
        for item in items:
            match = (item.m_Uuid.AsString() in identities if identities is not None else
                     item.GetReference() in refs if isinstance(item, pcbnew.FOOTPRINT) else
                     item.GetNetname().replace('{slash}', '/') in nets)
            if match:
                self.previous[item.m_Uuid.AsString()] = (item.IsSelected(), item.IsBrightened())
                item.SetSelected()
                item.SetBrightened()
                chosen.append(item)
        self.selection = {item.m_Uuid.AsString() for item in items if item.IsSelected()}
        self.apply_dimming(board, chosen)
        return chosen

    def apply_dimming(self, board, chosen):
        codes = sorted({it.GetNetCode() for it in chosen if hasattr(it, 'GetNetCode') and
                        not isinstance(it, pcbnew.FOOTPRINT) and it.GetNetCode() > 0})
        if self.dim and codes:
            from .net_focus import run, shortcut

            shortcut('highlightNet')
            shortcut('clearHighlight')
            board.ResetNetHighLight()
            for index, code in enumerate(codes):
                board.SetHighLightNet(code, index > 0)
            board.HighLightON()
            # Restrict the action to this chain, even if unrelated user items were
            # selected beforehand. Restore those flags after the renderer has its nets.
            live = board_items(board)
            selected = {it.m_Uuid.AsString() for it in live if it.IsSelected()}
            wanted = {it.m_Uuid.AsString() for it in chosen if hasattr(it, 'GetNetCode') and
                      not isinstance(it, pcbnew.FOOTPRINT) and it.GetNetCode() > 0}
            if selected == wanted:
                pcbnew.Refresh()
                if not run('highlightNet'):
                    board.ResetNetHighLight()
                    raise ValueError('KiCad did not handle the native Highlight Selection action.')
                self.dim_active = True
                return
            for item in live:
                if item.m_Uuid.AsString() in wanted:
                    item.SetSelected()
                else:
                    item.ClearSelected()
            try:
                pcbnew.Refresh()  # Synchronize copper flags with the native selection tool.
                if not run('highlightNet'):
                    board.ResetNetHighLight()
                    raise ValueError('KiCad did not handle the native Highlight Selection action.')
            finally:
                for item in live:
                    if item.m_Uuid.AsString() in selected:
                        item.SetSelected()
                    else:
                        item.ClearSelected()
                pcbnew.Refresh()
            self.dim_active = True
        elif self.dim_active:
            from .net_focus import run

            run('clearHighlight')
            board.ResetNetHighLight()
            self.dim_active = False


_highlights = TransientHighlight()
_zoom_calibration = None


def board_items(board):
    result = list(board.GetTracks())
    for fp in board.GetFootprints():
        result.extend(fp.Pads())
        result.append(fp)
    return result


class CanvasInteractionFilter(wx.EventFilter):
    def __init__(self):
        super().__init__()
        self.left_start = None

    def FilterEvent(self, event):
        from .picker import observe

        observe(event)
        kinds = (wx.EVT_LEFT_DOWN.typeId, wx.EVT_LEFT_UP.typeId, wx.EVT_KEY_UP.typeId)
        kind = event.GetEventType()
        if _highlights.previous and kind in kinds:
            window = event.GetEventObject()
            if isinstance(window, wx.Window):
                frame = wx.GetTopLevelParent(window)
                if isinstance(frame, wx.Frame) and (
                        frame.GetTitle().endswith('PCB Editor') or
                        (_highlights.exact_vias and _highlights.board and
                         Path(_highlights.board).stem in frame.GetTitle())):
                    if kind == wx.EVT_LEFT_DOWN.typeId:
                        self.left_start = event.GetPosition()
                    else:
                        dragged = False
                        escape = False
                        if kind == wx.EVT_LEFT_UP.typeId:
                            p, start = event.GetPosition(), self.left_start
                            dragged = start is not None and (
                                abs(p.x - start.x) > 4 or abs(p.y - start.y) > 4)
                            self.left_start = None
                        else:
                            escape = event.GetKeyCode() == wx.WXK_ESCAPE
                        # Let KiCad process selection first; navigation alone must not clear it.
                        generation = _highlights.previous
                        # Native via-group selection can settle after the first
                        # 100 ms callback (activation/disambiguation). Recheck a
                        # bounded number of times; never poll continuously or
                        # let an old click clear a newer TraceForge selection.
                        delays = (100, 350, 800) if _highlights.exact_vias else (100,)
                        for delay in delays:
                            wx.CallLater(delay, self.after_interaction, generation,
                                         dragged, escape)
        return wx.EventFilter.Event_Skip

    def after_interaction(self, generation, dragged, escape):
        if not generation or _highlights.previous is not generation:
            return
        board = pcbnew.GetBoard()
        if board is None or board_path(board) != _highlights.board:
            return
        current = {it.m_Uuid.AsString() for it in current_selection()}
        if dragged and not escape and (not current or current == _highlights.selection):
            _highlights.selection = current
            return
        if (escape or current != _highlights.selection or
                (_highlights.exact_vias and not dragged and not current)):
            # Native selection is authoritative. Do not restore the original selection
            # over the user's new one; only release the visual flags owned by Forge.
            _highlights.clear(board, board_items(board), restore_selection=False)
            pcbnew.Refresh()


def zoom_to_items(board, chosen, force=False):
    """Fit once, then preserve magnification unless a larger selection needs more room.

    FocusOnItem already keeps the view still for visible points and pans only when
    necessary. Explicit Zoom selection can always request a fresh fit with force=True.
    """
    global _zoom_calibration
    if not chosen:
        return False
    frame = next((w for w in wx.GetTopLevelWindows() if isinstance(w, wx.Frame)
                  and w.GetTitle().endswith('PCB Editor')), None)
    if frame is None:
        return False
    control = frame.FindWindowById(pcbnew.ID_ON_ZOOM_SELECT)
    if control is None or not hasattr(control, 'SetSelection'):
        return False

    def preset(index):
        control.SetSelection(index)
        event = wx.CommandEvent(wx.EVT_CHOICE.typeId, control.GetId())
        event.SetEventObject(control)
        control.GetEventHandler().ProcessEvent(event)

    box = chosen[0].GetBoundingBox()
    for item in chosen[1:]:
        box.Merge(item.GetBoundingBox())
    extents = board.ComputeBoundingBox(True)
    if not extents.GetWidth() or not extents.GetHeight():
        extents = board.ComputeBoundingBox()
    size = frame.GetClientSize()
    width, height = max(size.width, 1), max(size.height, 1)
    before = max(extents.GetWidth() / width, extents.GetHeight() / height)
    after = max(box.GetWidth() / width, box.GetHeight() / height, 1e6 / min(width, height))
    key = (board_path(board), frame.GetHandle(), width, height,
           extents.GetWidth(), extents.GetHeight())
    fresh = _zoom_calibration is None or _zoom_calibration[0] != key
    # Zoom Auto changes both scale and camera position. Calibrate only once per
    # board/window size, rather than jumping to the whole board on every row click.
    if fresh:
        preset(0)
    match = re.search(r'[0-9]+(?:[.,][0-9]+)?', frame.GetStatusBar().GetStatusText(1))
    if not match:
        return False
    scale = float(match.group().replace(',', '.'))
    if fresh:
        _zoom_calibration = (key, scale * before)
    desired = _zoom_calibration[1] / (after * 1.5)
    options = []
    for index in range(1, control.GetCount()):
        value = re.search(r'[0-9]+(?:[.,][0-9]+)?', control.GetString(index))
        if value:
            value = float(value.group().replace(',', '.'))
            if value <= desired:
                options.append((value, index))
    if options:
        fit, index = max(options)
        # Automatic selection never zooms in again just because another chain is
        # shorter. Keep nearby traces steady; zoom out only when more room is needed.
        if (force or fresh or scale > desired * 1.1) and abs(fit - scale) > 0.005:
            preset(index)
    # An unregistered pad provides a focus point; it is never added to the board.
    point = pcbnew.PAD(None)
    point.SetPosition(box.GetCenter())
    pcbnew.FocusOnItem(point)
    return True


def dispatch(board, operation, payload):
    """Called only on the editor thread; no IPC API or file reload is involved."""
    if operation.startswith('unrouted_'):
        from signal_path_analyzer import unrouted_native

        if operation == 'unrouted_scan':
            return unrouted_native.scan(board, payload)
        if operation == 'unrouted_clear':
            _highlights.clear(board, board_items(board))
            pcbnew.Refresh()
            return dict(cleared=True)
        if operation == 'unrouted_focus':
            result = unrouted_native.focus(board, payload)
            if result['resolved']:
                return result
            nets = {result['net']} if payload.get('whole_net') else set()
            chosen = _highlights.apply(board, board_items(board), nets, set(), set(result['ids']))
            points = []
            for xy in result['points']:
                point = pcbnew.PAD(None)
                point.SetPosition(pcbnew.VECTOR2I(*(pcbnew.FromMM(v) for v in xy)))
                points.append(point)
            result['zoomed'] = zoom_to_items(board, points, force=True)
            result['highlighted'] = len(chosen)
            pcbnew.Refresh()
            return result
        raise ValueError('Unknown unrouted operation: ' + operation)

    if operation.startswith('text_layout_'):
        from signal_path_analyzer.traceforge_auto_text import native_dispatch

        return native_dispatch(board, operation, payload)

    if operation.startswith('layout_clone_'):
        from signal_path_analyzer.traceforge_layout_clone import dispatch as clone_dispatch

        result = clone_dispatch(board, operation, payload)
        if operation in ('layout_clone_apply', 'layout_clone_grid'):
            from .exact_selection import select_cloned_items

            identities = result.pop('selection_ids')
            try:
                count, exact = select_cloned_items(board, identities)
                result['selection_note'] = (f'Selected {count} cloned items.' if exact else
                    f'KiCad selected {count} of {len(identities)} cloned items.')
            except Exception as exc:
                result['selection_note'] = f'Clone applied. Selection update failed: {exc}'
        return result

    if operation.startswith('teardrop_'):
        from signal_path_analyzer.teardrop_native import dispatch as teardrop_dispatch

        return teardrop_dispatch(board, operation, payload)

    if operation.startswith('fillet_'):
        from signal_path_analyzer.trace_fillet_native import dispatch as fillet_dispatch

        return fillet_dispatch(board, operation, payload)

    if operation == 'graphics_dissolve_groups':
        from signal_path_analyzer.graphics_native import dissolve_groups

        return dissolve_groups(board)

    if operation == 'graphics_apply':
        from signal_path_analyzer.graphics_native import apply as graphics_apply

        return graphics_apply(board, payload.get('mode'), payload.get('setback_mm'))

    if operation.startswith('rotate_'):
        from signal_path_analyzer.board_rotate_native import dispatch as rotate_dispatch

        return rotate_dispatch(board, operation, payload)

    if operation.startswith('visual_'):
        from signal_path_analyzer.visualization_native import dispatch as visual_dispatch

        return visual_dispatch(board, operation, payload)

    def footprints():
        return list(board.GetFootprints())

    def items():
        result = list(board.GetTracks())
        for fp in footprints():
            result.extend(fp.Pads())
            result.append(fp)
        return result

    if operation == 'endpoint_detect':
        from signal_path_analyzer.endpoint_path_native import detect

        result = detect(board, payload)
        if 'choices' in result:
            return result
        chosen = _highlights.apply(board, board_items(board), set(), set(), set(result['ids']))
        pcbnew.Refresh()
        result['highlighted'] = len(chosen)
        result['zoomed'] = zoom_to_items(board, chosen, force=True)
        return result

    if operation.startswith('width_'):
        from signal_path_analyzer.trace_width_native import dispatch as width_dispatch

        return width_dispatch(board, operation, payload)

    if operation.startswith('cleanup_'):
        from signal_path_analyzer import trace_cleanup_native

        if operation == 'cleanup_highlight':
            identities = trace_cleanup_native.focus_ids(board, payload)
            chosen = _highlights.apply(board, board_items(board), set(), set(), identities)
            pcbnew.Refresh()
            return dict(highlighted=len(chosen), zoomed=zoom_to_items(board, chosen))
        if operation == 'cleanup_remove':
            _highlights.clear(board, board_items(board))
        return trace_cleanup_native.dispatch(board, operation, payload)

    if operation.startswith('fanout_'):
        from signal_path_analyzer.fanout_native import dispatch as fanout_dispatch

        if operation in ('fanout_apply', 'fanout_remove'):
            _highlights.clear(board, board_items(board))
        return fanout_dispatch(board, operation, payload)

    if operation.startswith('via_manage_'):
        from signal_path_analyzer.via_manager_native import dispatch as via_manager_dispatch

        if operation in ('via_manage_apply', 'via_manage_delete'):
            _highlights.clear(board, board_items(board))
        result = via_manager_dispatch(board, operation, payload)
        if operation in ('via_manage_select', 'via_manage_focus'):
            from .exact_selection import dim_other_copper, replace

            _highlights.clear(board, board_items(board))
            chosen = replace(board, result['ids'])
            # Inspector row clicks need only exact selection and zoom. Renderer
            # dimming invokes several additional full-canvas refreshes, which
            # repaint large zone fills even though no copper has changed.
            fast_focus = operation == 'via_manage_focus' and payload.get('fast') is True
            result['dimmed'] = False
            if not fast_focus:
                try:
                    result['dimmed'] = (dim_other_copper(board, result['ids'])
                                        if _highlights.dim else False)
                except Exception as error:
                    # A renderer/hotkey failure must not block exact via selection,
                    # zoom or native property editing. Recheck the real selection.
                    chosen = replace(board, result['ids'])
                    result['dim_warning'] = str(error)
                pcbnew.Refresh()
            result['zoomed'] = zoom_to_items(board, chosen, force=True) if chosen else False
            # Only publish ownership after temporary dimming/selection operations
            # finish. Never restore visual flags inherited from a preceding wire.
            _highlights.board = board_path(board)
            _highlights.previous = {item.m_Uuid.AsString(): (False, False) for item in chosen}
            _highlights.selection = set(result['ids'])
            _highlights.exact_vias = bool(chosen)
            _highlights.dim_active = result['dimmed']
            # Return the native selection count, not a predicted filter count.
            actual = list(current_selection())
            if {item.m_Uuid.AsString() for item in actual} != set(result['ids']):
                raise RuntimeError('KiCad selection changed while focusing vias. Select again.')
            result['count'] = len(actual)
        return result

    if operation.startswith('via_array_'):
        from signal_path_analyzer.via_array_native import dispatch as via_array_dispatch

        return via_array_dispatch(board, operation, payload)

    if operation.startswith(('stitch_', 'tracefence_')):
        from signal_path_analyzer.stitching_native import dispatch as stitch_dispatch

        if operation.startswith('tracefence_'):
            payload = dict(payload, trace_mode=True)
            operation = operation.replace('tracefence_', 'stitch_', 1)
        if operation in ('stitch_select', 'stitch_apply', 'stitch_remove'):
            _highlights.clear(board, board_items(board))
        return stitch_dispatch(board, operation, payload)

    if operation == 'component_info_focus':
        from signal_path_analyzer.component_info_native import footprints

        selected = footprints(board, payload.get('refs', []))
        refs = {fp.GetReference() for fp in selected}
        chosen = _highlights.apply(board, board_items(board), set(), refs)
        pcbnew.Refresh()
        zoomed = zoom_to_items(board, chosen, force=True)
        return dict(selected=sorted(refs), highlighted=len(chosen), zoomed=bool(zoomed))

    if operation.startswith('component_info_'):
        from signal_path_analyzer.component_info_native import dispatch as info_dispatch

        from .revision import signature

        return info_dispatch(board, operation, payload, lambda: signature(board))

    if operation == 'bom_snapshot':
        from signal_path_analyzer.bom_cost_native import snapshot

        return snapshot(board)

    if operation.startswith('component_update_'):
        from signal_path_analyzer.component_update_native import dispatch as update_dispatch

        from .revision import signature

        return update_dispatch(board, operation, payload, lambda: signature(board))

    if operation == 'info':
        from signal_path_analyzer import NATIVE_BUILD_ID, __version__

        return {'board': board.GetFileName(), 'protocol': 2,
                'traceforge_version': __version__,
                'native_build_id': NATIVE_BUILD_ID,
                'helper_path': str(Path(__file__).resolve()),
                'features': ['transient_highlight', 'native_zoom', 'streaming_stitch_grid']}
    if operation == 'snapshot':
        wanted = set(payload['nets'])
        geometry = {}
        for n in board.GetNetsByNetcode().values():
            name = n.GetNetname().replace('{slash}', '/')
            if name in wanted:
                geometry[name] = dict(netclass=n.GetNetClassName(), tracks=[], vias=[], die_mm=[])
        for tr in board.GetTracks():
            name = tr.GetNetname().replace('{slash}', '/')
            geo = geometry.get(name)
            if geo is None:
                continue
            if isinstance(tr, pcbnew.PCB_VIA):
                geo['vias'].append([pcbnew.LayerName(tr.TopLayer()),
                                    pcbnew.LayerName(tr.BottomLayer())])
            else:
                geo['tracks'].append([pcbnew.LayerName(tr.GetLayer()), tr.GetLength() / 1e6])
        for fp in footprints():
            for pad in fp.Pads():
                geo = geometry.get(pad.GetNetname().replace('{slash}', '/'))
                if geo is not None and pad.GetPadToDieLength():
                    geo['die_mm'].append(pad.GetPadToDieLength() / 1e6)
        return geometry
    if operation == 'revision':
        from .revision import signature

        return dict(board=board_path(board), revision=signature(board),
                    dim_enabled=_highlights.dim,
                    selection=sorted(it.m_Uuid.AsString() for it in current_selection()))
    if operation == 'selection':
        selected = {it.m_Uuid.AsString(): it for it in current_selection()
                    if it.IsSelected()}
        selected.update({it.m_Uuid.AsString(): it for it in items() if it.IsSelected()})
        return [dict(ref=it.GetReference()) if isinstance(it, pcbnew.FOOTPRINT) else
                dict(net=it.GetNetname().replace('{slash}', '/'))
                for it in selected.values() if hasattr(it, 'GetNetname') or
                isinstance(it, pcbnew.FOOTPRINT)]
    if operation == 'highlight_dimming':
        if payload.get('enabled', False):
            from .net_focus import shortcut

            shortcut('highlightNet')
            shortcut('clearHighlight')
        old = _highlights.dim
        _highlights.dim = bool(payload.get('enabled', False))
        chosen = [it for it in items() if it.m_Uuid.AsString() in _highlights.previous]
        try:
            _highlights.apply_dimming(board, chosen)
        except Exception:
            _highlights.dim = old
            raise
        pcbnew.Refresh()
        return dict(enabled=_highlights.dim, active=_highlights.dim_active)
    if operation in ('clear', 'highlight', 'zoom'):
        live = items()
        if operation == 'clear':
            _highlights.clear(board, live)
            pcbnew.Refresh()
            return 0
        if operation == 'zoom':
            chosen = [it for it in live if it.m_Uuid.AsString() in _highlights.previous]
            if not chosen:
                chosen = [it for it in live if it.IsSelected()]
            return zoom_to_items(board, chosen, force=True)
        chosen = _highlights.apply(board, live, set(payload.get('nets', [])),
                                   set(payload.get('refs', [])))
        if not _highlights.dim_active:
            pcbnew.Refresh()
        if payload.get('zoom', False) and chosen:
            pcbnew.FocusOnItem(chosen[len(chosen) // 2])
        return len(chosen)
    if operation == 'parts':
        return [(fp.GetReference(), fp.GetValue(),
                 {p.GetNumber(): p.GetNetname().replace('{slash}', '/') for p in fp.Pads()})
                for fp in footprints()]
    if operation == 'positions':
        pads, parts = {}, {}
        for fp in footprints():
            ref = fp.GetReference()
            parts[ref] = [fp.GetPosition().x / 1e6, fp.GetPosition().y / 1e6]
            for pad in fp.Pads():
                pads[f'{ref}.{pad.GetNumber()}'] = [pad.GetPosition().x / 1e6,
                                                  pad.GetPosition().y / 1e6]
        return [pads, parts]
    if operation == 'netclasses':
        return {n.GetNetname().replace('{slash}', '/'): n.GetNetClassName()
                for n in board.GetNetsByNetcode().values()}
    if operation == 'names':
        return {n.GetNetname().replace('{slash}', '/'): n.GetNetname()
                for n in board.GetNetsByNetcode().values()}
    raise ValueError(f'Unsupported native operation: {operation}')


class Server:
    def __init__(self):
        self.filter = CanvasInteractionFilter()
        wx.EvtHandler.AddFilter(self.filter)
        self.token = secrets.token_hex(32)
        self.socket = socket.socket()
        if hasattr(socket, 'SO_EXCLUSIVEADDRUSE'):
            self.socket.setsockopt(socket.SOL_SOCKET, socket.SO_EXCLUSIVEADDRUSE, 1)
        self.socket.bind(('127.0.0.1', 0))
        self.socket.listen(2)
        self.socket.settimeout(0.5)
        self.stop_event = threading.Event()
        REGISTRY.mkdir(parents=True, exist_ok=True)
        self.file = REGISTRY / f'{os.getpid()}.json'
        self.file.write_text(json.dumps({'port': self.socket.getsockname()[1], 'token': self.token,
                                        'pid': os.getpid()}), encoding='utf-8')
        self.thread = threading.Thread(target=self.serve, name='traceforge-native', daemon=True)
        self.thread.start()
        atexit.register(self.stop)

    def serve(self):
        while not self.stop_event.is_set():
            try:
                conn, _ = self.socket.accept()
            except socket.timeout:
                continue
            except OSError:
                return
            try:
                with conn:
                    conn.settimeout(3)
                    with conn.makefile('rb') as stream:
                        raw = stream.readline(LIMIT + 1)
                    if len(raw) > LIMIT or not raw.endswith(b'\n'):
                        continue
                    request = json.loads(raw)
                    if not hmac.compare_digest(str(request.get('token', '')), self.token):
                        continue
                    done = threading.Event()
                    state = {'cancelled': False}
                    wx.CallAfter(self.execute, request, state, done)
                    timeout = editor_timeout(request.get('operation', ''))
                    if not done.wait(timeout):
                        state['cancelled'] = True
                        reply = {'error': 'PCB Editor did not service the native request in time'}
                    else:
                        reply = state['reply']
                    conn.sendall(json.dumps(reply).encode('utf-8') + b'\n')
            except (OSError, ValueError):
                continue

    def execute(self, request, state, done):
        if state['cancelled'] or self.stop_event.is_set():
            return
        try:
            board = pcbnew.GetBoard()
            if board is None or not board.GetFileName():
                raise ValueError('No saved board is open')
            if request.get('board') and board_path(board) != os.path.normcase(
                    os.path.abspath(request['board'])):
                state['reply'] = {'wrong_board': True}
            else:
                if request['operation'] == 'pick_item':
                    from .picker import begin

                    def reply(result):
                        if not state['cancelled']:
                            state['reply'] = result
                            done.set()
                    _highlights.clear(board, board_items(board))
                    begin(board, request.get('payload', {}), reply)
                    return
                operation = request['operation']
                if operation in ('cleanup_scan', 'unrouted_scan', 'width_preview', 'width_apply'):
                    self.scan_in_slices(board, operation, request.get('payload', {}), state, done)
                    return
                state['reply'] = {'result': dispatch(board, operation,
                                                     request.get('payload', {}))}
        except Exception as exc:
            state['reply'] = {'error': str(exc)}
        done.set()

    def scan_in_slices(self, board, operation, payload, state, done):
        from time import monotonic

        from signal_path_analyzer.stitching_native import editor_frame

        # Keep the live copper and connectivity stable while yielding for repaint.
        frame = editor_frame()
        restore = frame is not None and frame.IsEnabled()

        def enable_editor():
            nonlocal restore
            if restore and frame:
                frame.Enable()
            restore = False

        if operation.startswith('width_'):
            from signal_path_analyzer.trace_width_native import width_steps

            steps = width_steps(board, operation, payload, before_commit=enable_editor)
        elif operation == 'cleanup_scan':
            from signal_path_analyzer.trace_cleanup_native import scan_steps

            steps = scan_steps(board, payload)
        else:
            from signal_path_analyzer.unrouted_native import scan_steps

            steps = scan_steps(board, payload)

        if restore:
            frame.Disable()

        def advance():
            try:
                if state['cancelled'] or self.stop_event.is_set():
                    raise RuntimeError('PCB scan stopped.')
                deadline = monotonic() + .020
                while monotonic() < deadline:
                    next(steps)
                wx.CallLater(10, advance)
                return
            except StopIteration as finished:
                state['reply'] = {'result': finished.value}
            except Exception as exc:
                state['reply'] = {'error': str(exc)}
            finally:
                if 'reply' in state:
                    steps.close()
                    enable_editor()
                    done.set()

        advance()

    def stop(self):
        self.stop_event.set()
        if wx.IsMainThread() and self.filter is not None:
            wx.EvtHandler.RemoveFilter(self.filter)
            self.filter = None
        self.socket.close()
        self.file.unlink(missing_ok=True)


_server = None


def start():
    global _server
    if _server is None:
        _server = Server()
    return _server

"""Apply bulk graphics edits through KiCad's undoable board transaction."""

import math

import pcbnew

from .native_selection import current_selection
from .stitching_native import transaction


def dissolve_groups(board):
    """Remove board-level group containers while retaining their members."""
    groups = list(board.Groups())
    if not groups:
        return {"dissolved": 0}

    def dissolve(live):
        # Detach all members before removing any containers, including when
        # a group contains another group.
        for group in groups:
            for item in list(group.GetItems()):
                group.RemoveItem(item)
        for group in groups:
            live.RemoveNative(group)
        pcbnew.Refresh()
        return {"dissolved": len(groups)}

    return transaction(board, dissolve)


def _chamfer_outline(item, inset):
    start, end = item.GetStart(), item.GetEnd()
    left, right = sorted((start.x, end.x))
    top, bottom = sorted((start.y, end.y))
    if 2 * inset >= min(right - left, bottom - top):
        raise ValueError(
            "Chamfer setback must be less than half the shortest side of every selected rectangle."
        )
    polygon = pcbnew.SHAPE_POLY_SET()
    polygon.NewOutline()
    for x, y in (
        (left + inset, top),
        (right - inset, top),
        (right, top + inset),
        (right, bottom - inset),
        (right - inset, bottom),
        (left + inset, bottom),
        (left, bottom - inset),
        (left, top + inset),
    ):
        polygon.Append(x, y)
    return polygon


def apply(board, mode, setback_mm):
    if mode not in ("filled", "outline", "chamfer"):
        raise ValueError("Unknown graphics edit.")
    inset = 0
    if mode == "chamfer":
        try:
            distance = float(setback_mm)
        except (ValueError, TypeError) as exc:
            raise ValueError("Enter a positive chamfer setback in mm.") from exc
        if not math.isfinite(distance) or not 0.000001 <= distance <= 1000:
            raise ValueError("Enter a chamfer setback between 0.000001 and 1000 mm.")
        inset = pcbnew.FromMM(distance)

    supported = (
        (pcbnew.SHAPE_T_RECT,)
        if inset
        else (
            pcbnew.SHAPE_T_RECT,
            pcbnew.SHAPE_T_CIRCLE,
            pcbnew.SHAPE_T_POLY,
        )
    )
    edits = []
    skipped = 0
    for item in current_selection():
        if (
            not isinstance(item, pcbnew.PCB_SHAPE)
            or item.IsLocked()
            or item.GetShape() not in supported
            or (mode == "filled" and item.GetLayer() == pcbnew.Edge_Cuts)
        ):
            skipped += 1
            continue
        edits.append((item, _chamfer_outline(item, inset) if inset else None))
    if not edits:
        raise ValueError(
            "Select unlocked rectangles for chamfering or unlocked rectangles, circles, or polygons for fill."  # noqa: E501
        )

    def edit(_live_board):
        for item, polygon in edits:
            if polygon is None:
                item.SetFilled(mode == "filled")
            else:
                item.SetShape(pcbnew.SHAPE_T_POLY)
                item.SetPolyShape(polygon)
        pcbnew.Refresh()
        return dict(edited=len(edits), skipped=skipped)

    return transaction(board, edit)

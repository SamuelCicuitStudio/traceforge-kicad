"""Read the PCB editor selection across KiCad's SWIG drawing converters."""
from itertools import chain


def current_selection():
    import pcbnew

    try:
        return list(pcbnew.GetCurrentSelection())
    except RuntimeError as exc:
        if str(exc) != "Unsupported drawing class: PCB_FIELD":
            raise
        # KiCad cannot convert the entire selection if it contains a footprint
        # field. Read selected flags from typed containers instead.
        board = pcbnew.GetBoard()
        if board is None:
            raise
        footprints = list(board.GetFootprints())
        children = (item for footprint in footprints for item in chain(
            footprint.Pads(), footprint.GraphicalItems(), footprint.Zones(),
            footprint.GetFields(), footprint.Groups()
        ))
        return [item for item in chain(
            footprints, board.GetTracks(), board.Drawings(), board.Zones(),
            board.Groups(), children
        ) if item.IsSelected()]

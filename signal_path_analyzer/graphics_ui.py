"""Bulk fill and chamfer controls for selected PCB graphics."""

import wx


class GraphicsPanel(wx.Panel):
    def __init__(self, parent, host, native):
        super().__init__(parent)
        self.host, self.native = host, native
        outer = wx.BoxSizer(wx.VERTICAL)
        outer.Add(
            wx.StaticText(
                self, label="Select graphics in PCB Editor. Apply one edit to the selection."
            ),
            0,
            wx.ALL,
            8,
        )
        for mode, label in (
            ("filled", "Set solid fill"),
            ("outline", "Set outline only"),
            ("chamfer", "Chamfer rectangle corners"),
        ):
            row = wx.BoxSizer(wx.HORIZONTAL)
            button = wx.Button(self, label=label)
            button.Enable(native is not None)
            button.Bind(wx.EVT_BUTTON, lambda event, mode=mode: self.apply(mode))
            row.Add(button, 0, wx.RIGHT, 8)
            if mode == "chamfer":
                row.Add(
                    wx.StaticText(self, label="Setback (mm)"),
                    0,
                    wx.ALIGN_CENTER_VERTICAL | wx.RIGHT,
                    6,
                )
                self.setback = wx.TextCtrl(self, value="0.25", size=(70, -1))
                row.Add(self.setback)
            outer.Add(row, 0, wx.LEFT | wx.RIGHT | wx.BOTTOM, 8)
        outer.Add(
            wx.StaticText(
                self,
                label="Fill applies to rectangles, circles and polygons.\n"
                "Chamfer converts each rectangle into a polygon and keeps its fill.",
            ),
            0,
            wx.LEFT | wx.RIGHT | wx.BOTTOM,
            8,
        )
        dissolve = wx.Button(self, label="Dissolve all board groups (Ctrl+Shift+U)")
        dissolve.Enable(native is not None)
        dissolve.Bind(wx.EVT_BUTTON, self.dissolve_groups)
        outer.Add(dissolve, 0, wx.LEFT | wx.RIGHT | wx.BOTTOM, 8)
        self.status = wx.StaticText(self)
        outer.Add(self.status, 0, wx.LEFT | wx.RIGHT | wx.BOTTOM, 8)
        self.SetSizer(outer)

    def message(self, text, state="pending"):
        self.status.SetForegroundColour(self.host.colors[state])
        self.status.SetLabel(text)
        self.Layout()

    def dissolve_groups(self, _event=None):
        if self.native is None:
            return
        self.host.notebook.SetSelection(self.host.notebook.FindPage(self.host.layout_workspace))
        workspace = self.host.layout_workspace
        workspace.select(workspace.selector.FindString("Graphics"))

        def done(result):
            count = result["dissolved"]
            if count:
                self.host.refresh_policy.invalidate()
                self.message(
                    f"Dissolved {count} board groups. Use KiCad Undo to restore them.", "ok"
                )
            else:
                self.message("There are no board groups to dissolve.", "ok")

        self.host.submit_stitching(lambda: self.native("graphics_dissolve_groups"), done, self)

    def apply(self, mode):
        setback = self.setback.GetValue()

        def done(result):
            self.host.refresh_policy.invalidate()
            self.message(
                f"Edited {result['edited']} graphics. Skipped {result['skipped']} selected items. "
                "Use KiCad Undo to revert.",
                "ok",
            )

        self.host.submit_stitching(
            lambda: self.native("graphics_apply", mode=mode, setback_mm=setback), done, self
        )

"""Layer-based width cleanup controls."""

import wx


class TraceWidthPanel(wx.Panel):
    def __init__(self, parent, host, native):
        super().__init__(parent)
        self.host, self.native = host, native
        self.token = None
        self.fields = {}
        outer = wx.BoxSizer(wx.VERTICAL)
        commands = wx.BoxSizer(wx.HORIZONTAL)
        for label, handler in (
            ("Read copper layers", self.on_refresh),
            ("Set signals to 0.160 outer / 0.127 inner", self.defaults),
            ("Preview width changes", self.preview),
            ("Apply widths", self.apply),
        ):
            button = wx.Button(self, label=label)
            button.Bind(wx.EVT_BUTTON, handler)
            button.Enable(native is not None)
            commands.Add(button, 0, wx.RIGHT, 6)
        self.apply_button = button
        self.apply_button.Disable()
        outer.Add(commands, 0, wx.ALL, 8)
        modes = wx.BoxSizer(wx.HORIZONTAL)
        self.minimum_only = wx.CheckBox(self, label="Minimum only (keep wider traces)")
        self.minimum_only.Bind(wx.EVT_CHECKBOX, self.invalidate)
        modes.Add(self.minimum_only, 0, wx.ALIGN_CENTER_VERTICAL | wx.RIGHT, 8)
        outer_min = wx.Button(self, label="Set 0.160 mm outer minimum for signal, power and ground")
        outer_min.Enable(native is not None)
        outer_min.Bind(wx.EVT_BUTTON, self.outer_minimum)
        modes.Add(outer_min)
        outer.Add(modes, 0, wx.LEFT | wx.RIGHT | wx.BOTTOM, 8)
        outer.Add(
            wx.StaticText(
                self, label="Widths in mm. Leave a cell blank to keep its routed widths."
            ),
            0,
            wx.LEFT | wx.RIGHT | wx.BOTTOM,
            8,
        )
        columns = wx.BoxSizer(wx.HORIZONTAL)
        self.layers = wx.ScrolledWindow(self)
        self.layers.SetScrollRate(0, 12)
        self.layers.SetMinSize((345, 130))
        columns.Add(self.layers, 0, wx.EXPAND | wx.RIGHT, 8)
        self.summary = wx.TextCtrl(self, style=wx.TE_MULTILINE | wx.TE_READONLY)
        columns.Add(self.summary, 1, wx.EXPAND)
        outer.Add(columns, 1, wx.EXPAND | wx.LEFT | wx.RIGHT, 8)
        filter_row = wx.BoxSizer(wx.HORIZONTAL)
        filter_row.Add(
            wx.StaticText(self, label="Preserve additional nets (comma-separated globs)"),
            0,
            wx.ALIGN_CENTER_VERTICAL | wx.RIGHT,
            6,
        )
        self.protected = wx.TextCtrl(self)
        self.protected.Bind(wx.EVT_TEXT, self.invalidate)
        filter_row.Add(self.protected, 1)
        outer.Add(filter_row, 0, wx.EXPAND | wx.ALL, 8)
        self.status = wx.StaticText(self, label="Read the open board’s layers to begin.")
        outer.Add(self.status, 0, wx.LEFT | wx.RIGHT | wx.BOTTOM, 8)
        self.SetSizer(outer)

    def message(self, text, state="pending"):
        self.status.SetForegroundColour(self.host.colors[state])
        self.status.SetLabel(text)
        self.Layout()

    def invalidate(self, _event=None):
        self.token = None
        self.apply_button.Disable()

    def on_refresh(self, _event=None):
        if self.native is None:
            return
        self.invalidate()
        self.host.submit_stitching(lambda: self.native("width_info"), self.load_layers, self)

    def load_layers(self, result):
        previous = {key: field.GetValue() for key, field in self.fields.items()}
        old = self.layers.GetSizer()
        if old is not None:
            old.Clear(delete_windows=True)
        self.fields = {}
        grid = wx.FlexGridSizer(cols=4, vgap=4, hgap=8)
        for label in ("Layer", "Signal", "Power", "Ground"):
            grid.Add(wx.StaticText(self.layers, label=label), 0, wx.ALIGN_CENTER_VERTICAL)
        for layer in result["layers"]:
            grid.Add(wx.StaticText(self.layers, label=layer), 0, wx.ALIGN_CENTER_VERTICAL)
            for category in ("signal", "power", "ground"):
                key = (layer, category)
                field = wx.TextCtrl(self.layers, size=(64, -1), value=previous.get(key, ""))
                field.Bind(wx.EVT_TEXT, self.invalidate)
                grid.Add(field)
                self.fields[key] = field
        self.layers.SetSizer(grid)
        self.layers.FitInside()
        self.message(
            f"Board minimum: {result['minimum_mm']:g} mm. "
            "Impedance-profile nets and differential pairs are preserved."
        )

    def defaults(self, _event=None):
        for (layer, category), field in self.fields.items():
            if category == "signal":
                field.SetValue("0.160" if layer in ("F.Cu", "B.Cu") else "0.127")

    def outer_minimum(self, _event=None):
        if not self.fields:
            self.message("Read copper layers first.", "warning")
            return
        self.minimum_only.SetValue(True)
        self.invalidate()
        for (layer, _category), field in self.fields.items():
            if layer in ("F.Cu", "B.Cu"):
                field.SetValue("0.160")
        self.message("Outer minimum set for signal, power and ground. Preview before applying.")

    def preview(self, _event=None):
        if not self.fields:
            self.message("Read copper layers first.", "warning")
            return
        self.invalidate()
        widths = {}
        for (layer, category), field in self.fields.items():
            widths.setdefault(layer, {})[category] = field.GetValue()
        protected = self.protected.GetValue()
        minimum_only = self.minimum_only.GetValue()

        def done(result):
            self.token = result["token"]
            self.apply_button.Enable(bool(result["changed"]))
            lines = [
                f"{r['layer']}  {r['category']}  {r['old']:g} → {r['new']:g} mm  ({r['count']})"
                for r in result["rows"]
            ]
            lines.extend(f"{name}: {count} unchanged" for name, count in result["skipped"].items())
            self.summary.SetValue("\n".join(lines))
            self.message(
                f"{result['changed']} tracks/arcs would change. Review clearances with KiCad DRC.",
                "ok" if result["changed"] else "warning",
            )

        self.host.submit_stitching(
            lambda cancel: self.native(
                "width_preview",
                widths=widths,
                protected=protected,
                minimum_only=minimum_only,
                cancel_file=cancel.path,
            ),
            done,
            self,
            cancellable=True,
        )

    def apply(self, _event=None):
        token = self.token
        if not token:
            return
        self.invalidate()

        def done(result):
            self.host.refresh_policy.invalidate()
            self.message(f"Resized {result['changed']} tracks/arcs. KiCad Undo is available.", "ok")

        self.host.submit_stitching(
            lambda cancel: self.native("width_apply", token=token, cancel_file=cancel.path),
            done,
            self,
            cancellable=True,
            atomic_apply=True,
        )

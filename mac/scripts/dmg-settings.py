# dmgbuild settings for NanitNotch.dmg: porcelain window, app on the left, Applications on the right.
# Usage: dmgbuild -s scripts/dmg-settings.py -D app="build/Nanit Notch.app" "Nanit Notch" build/NanitNotch.dmg
import os.path

app = defines.get("app", "build/Nanit Notch.app")  # noqa: F821 (provided by dmgbuild)
branding = os.path.join(os.path.dirname(os.path.abspath(app)), "..", "Branding")

format = "UDZO"
files = [app]
symlinks = {"Applications": "/Applications"}
icon = os.path.join(branding, "NanitMac.icns")
background = os.path.join(branding, "dmg-background.tiff")

show_status_bar = False
show_tab_view = False
show_toolbar = False
show_pathbar = False
show_sidebar = False
window_rect = ((200, 160), (660, 400))
default_view = "icon-view"
show_icon_preview = False
arrange_by = None
icon_size = 112
text_size = 13
label_pos = "bottom"
icon_locations = {
    os.path.basename(app): (182, 176),
    "Applications": (478, 176),
}
hide_extensions = [os.path.basename(app)]

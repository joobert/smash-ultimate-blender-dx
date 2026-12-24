"""Edit the bone, visibility and material tracks of a whole folder of .nuanmb files.

``transforms`` keeps child bones in place when a bone goes back to rest.
``core`` reads folders, plans an edit and applies it to one file. No UI.
``ui`` holds the panel, its lists and the operators.
"""

from . import ui


def register():
    ui.register()


def unregister():
    ui.unregister()

"""Open the same files in Ultimate Studio and Blender with one button, in either direction."""
import atexit

import bpy

from . import receive, send

classes = receive.classes + send.classes


def register():
    for cls in classes:
        bpy.utils.register_class(cls)
    send.load_icon()
    bpy.types.TOPBAR_HT_upper_bar.append(send.draw_top_bar)
    receive.start()
    atexit.register(receive.stop)


def unregister():
    atexit.unregister(receive.stop)
    receive.stop()
    bpy.types.TOPBAR_HT_upper_bar.remove(send.draw_top_bar)
    send.free_icon()
    for cls in reversed(classes):
        bpy.utils.unregister_class(cls)

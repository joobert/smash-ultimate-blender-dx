"""Preview and resize the active Ultimate material's texture images.

Downsampling halves dimensions; upscaling doubles or quadruples them, optionally
through the Real-ESRGAN model (see ``ai_upscale``).
"""
import bpy
from bpy.props import BoolProperty, CollectionProperty, EnumProperty, IntProperty, StringProperty

from . import ai_upscale
from ....core.progress import BatchOperator, Progress
from .default_textures import generated_default_texture_name_value


def target_dimensions(size, steps):
    return tuple(max(1, int(value) // (2 ** steps)) for value in size)


def skip_reason(image):
    if image.name in generated_default_texture_name_value:
        return "Built-in default texture"
    if image.library:
        return "Linked image is read-only"
    if image.source not in {'FILE', 'GENERATED'} or image.type not in {'IMAGE', 'UV_TEST'} or image.is_multiview:
        return "Only single still images are supported"
    if not all(image.size):
        return "Image data unavailable"
    return ""


ROLE_LABELS = {
    ai_upscale.COLOR: "Color",
    ai_upscale.NORMAL: "Normal map",
    ai_upscale.DATA: "Data map",
}


class SUB_PG_texture_optimization(bpy.types.PropertyGroup):
    image_name: StringProperty()
    role: StringProperty(default=ai_upscale.COLOR)

    @property
    def image(self):
        # Operator properties cannot contain ID pointers, even inside collections.
        return bpy.data.images.get(self.image_name)
    selected: BoolProperty(name="Resize", default=True)
    mode: EnumProperty(
        name="Mode",
        items=(
            ('DOWN', "Downsample", "Halve width and height one or more times"),
            ('UP', "Upscale", "Double or quadruple width and height"),
        ),
        default='DOWN',
    )
    steps: IntProperty(
        name="Halving Steps", default=1, min=0, max=16,
        description="Halve width and height for each step; 0 keeps the current size",
    )
    factor: EnumProperty(
        name="Factor",
        items=(('2', "2x", "Double width and height"), ('4', "4x", "Quadruple width and height")),
        default='2',
    )

    def target(self):
        image = self.image
        if image is None or not self.selected or skip_reason(image):
            return tuple(image.size) if image else (0, 0)
        if self.mode == 'UP':
            return tuple(int(v) * int(self.factor) for v in image.size)
        return target_dimensions(image.size, self.steps)

    def problem(self):
        image = self.image
        reason = skip_reason(image) if image else "Image missing"
        if reason:
            return reason
        if self.mode == 'DOWN' and tuple(image.size) == (1, 1):
            return "Already 1 x 1"
        if self.mode == 'UP' and max(self.target()) > ai_upscale.MAX_SIZE:
            return f"Result would exceed {ai_upscale.MAX_SIZE} pixels"
        return ""


def _texture_roles(material):
    slots, images = {}, {}
    for texture in material.sub_matl_data.textures:
        image = texture.image
        if image is None:
            continue
        images.setdefault(image.as_pointer(), image)
        slots.setdefault(image.as_pointer(), set()).add(texture.param_id_name or texture.name)
    return [(image, ai_upscale.texture_role(slots[key], image.colorspace_settings.name))
            for key, image in images.items()]


class SUB_OP_install_ai_upscaler(bpy.types.Operator):
    bl_idname = "sub.install_ai_upscaler"
    bl_label = "Install AI Upscaler"
    bl_description = ("Download the official Real-ESRGAN NCNN package (about 45 MB, checksum verified) "
                      "into the add-on's local upscaler folder")

    @classmethod
    def poll(cls, context):
        if ai_upscale.install_unavailable_reason():
            cls.poll_message_set(ai_upscale.install_unavailable_reason())
            return False
        return not ai_upscale.installed()

    def execute(self, context):
        try:
            with Progress(context, label='Installing AI upscaler', cursor_badge=False) as progress:
                ai_upscale.install(progress.set_fraction)
        except Exception as error:
            self.report({'ERROR'}, f"Could not install the AI upscaler: {error}")
            return {'CANCELLED'}
        self.report({'INFO'}, f"AI upscaler installed to {ai_upscale.runtime_dir()}")
        return {'FINISHED'}


class SUB_OP_optimize_textures(BatchOperator, bpy.types.Operator):
    bl_idname = "sub.optimize_textures"
    bl_label = "Resize Textures"
    bl_description = "Preview and downsample or upscale the textures of the active Ultimate material"
    bl_options = {'UNDO'}

    textures: CollectionProperty(type=SUB_PG_texture_optimization)
    use_ai: BoolProperty(
        name="AI Upscaling", default=True,
        description="Upscale colour textures with Real-ESRGAN instead of a plain resize",
    )
    model: EnumProperty(
        name="Model",
        items=[(identifier, label, description) for identifier, label, description in ai_upscale.MODELS],
    )
    wrap: BoolProperty(
        name="Seamless Edges", default=False,
        description="Treat the texture as tiling so the model sees wrapped edges (for repeating textures)",
    )
    ai_on_data: BoolProperty(
        name="AI on Normal/Data Maps", default=False,
        description="Also send normal and data maps through the model. It invents detail, "
                    "which usually corrupts normals and packed channels",
    )

    @classmethod
    def poll(cls, context):
        material = getattr(context.object, 'active_material', None)
        return bool(material and material.sub_matl_data.shader_label)

    def prepare(self, context):
        self.textures.clear()
        for image, role in _texture_roles(context.object.active_material):
            item = self.textures.add()
            item.image_name = image.name
            item.role = role
            item.selected = not item.problem()

    def invoke(self, context, event):
        self.prepare(context)
        if not self.textures:
            self.report({'WARNING'}, "This material has no assigned texture images")
            return {'CANCELLED'}
        return context.window_manager.invoke_props_dialog(self, width=640)

    def check(self, context):
        return True

    def _uses_ai(self, item):
        return (item.mode == 'UP' and self.use_ai
                and (item.role == ai_upscale.COLOR or self.ai_on_data))

    def draw(self, context):
        layout = self.layout
        before = after = 0
        any_up = False
        for item in self.textures:
            image = item.image
            if image is None:
                continue
            reason = skip_reason(image)
            box = layout.box()
            row = box.row(align=True)
            row.enabled = not reason
            row.prop(item, 'selected', text=image.name)
            controls = row.row(align=True)
            controls.enabled = item.selected
            controls.prop(item, 'mode', text="")
            controls.prop(item, 'factor' if item.mode == 'UP' else 'steps',
                          expand=item.mode == 'UP')
            width, height = image.size
            target = item.target()
            method = ""
            if item.selected and not reason and item.mode == 'UP':
                any_up = True
                method = "  (AI)" if self._uses_ai(item) and ai_upscale.installed() else "  (resize)"
            box.label(text=f"{ROLE_LABELS[item.role]}:  {width} x {height}  ->  {target[0]} x {target[1]}{method}")
            problem = item.problem()
            if problem:
                box.label(text=problem, icon='ERROR' if not reason else 'INFO')
            elif item.selected:
                before += width * height
                after += target[0] * target[1]
        if before:
            change = 100 * (after / before - 1)
            layout.label(text=f"Selected texture pixels: {abs(change):.1f}% {'more' if change > 0 else 'fewer'}")
        if any_up:
            self.draw_ai(layout)
        layout.label(text="Shared images also change in other materials.", icon='INFO')
        layout.label(text="Results are packed; save the blend file to keep them.")

    def draw_ai(self, layout):
        box = layout.box()
        box.prop(self, 'use_ai')
        if not self.use_ai:
            return
        if not ai_upscale.installed():
            reason = ai_upscale.install_unavailable_reason()
            box.label(text=reason or "The AI upscaler is not installed; upscaling falls back to a plain resize.",
                      icon='INFO')
            if not reason:
                box.label(text="Install it, then reopen this dialog:")
                box.operator(SUB_OP_install_ai_upscaler.bl_idname, icon='IMPORT')
            return
        column = box.column()
        column.prop(self, 'model')
        column.prop(self, 'wrap')
        column.prop(self, 'ai_on_data')
        column.label(text="Normal and data maps get a plain resize unless included above.", icon='INFO')

    def batch_steps(self, context):
        if not self.textures:
            self.prepare(context)
        use_ai = self.use_ai and ai_upscale.installed()
        work = []
        seen = set()
        for item in self.textures:
            image = item.image
            if not item.selected or image is None or image.as_pointer() in seen or item.problem():
                continue
            seen.add(image.as_pointer())
            if item.target() != tuple(image.size):
                work.append((item, image))
        changed = ai_count = 0
        with Progress(context, total=len(work), label='Resizing textures', cursor_badge=False,
                      cancellable=True, modal=getattr(self, '_batch_timer', None) is not None) as progress:
            for index, (item, image) in enumerate(work):
                if not (yield from progress.before_item(index, image.name)):
                    break
                try:
                    if item.mode == 'UP':
                        ai_count += ai_upscale.upscale_image(
                            image, int(item.factor), item.role, use_ai, self.model, self.wrap, self.ai_on_data)
                    else:
                        image.scale(*item.target())
                    changed += 1
                    image.update()
                    image.pack()
                except Exception as error:
                    self.report({'WARNING'}, f"{image.name}: {error}")
                progress.update(index + 1)
        if not changed:
            self.report({'WARNING'}, "No textures were resized")
            return {'CANCELLED'}
        if context.screen:
            for area in context.screen.areas:
                area.tag_redraw()
        ai_note = f" ({ai_count} with AI)" if ai_count else ""
        self.report({'INFO'}, f"Resized {changed} texture(s){ai_note}. Save the blend file to keep changes.")
        return {'FINISHED'}


classes = (SUB_PG_texture_optimization, SUB_OP_install_ai_upscaler, SUB_OP_optimize_textures)


def register():
    for cls in classes:
        bpy.utils.register_class(cls)


def unregister():
    for cls in reversed(classes):
        bpy.utils.unregister_class(cls)
